"""DKSH(M8XW3NR8-DKSH) — 정체(stall) 감지: 규칙 테이블 · 판정 · 기록 · 알림 이벤트.

병목 대부분은 hermes(운영자)나 다른 에이전트가 투입되어 풀었다. 지연의 큰 몫은
해소 작업이 아니라 *감지까지의 시간*이었다(hermes watcher 15분 순회, lease 만료 1h).
TT는 정체 신호(판정은 보였는데 상태 불변 등)를 이미 갖고 있었으나 아무에게도
전달하지 않았다. 여기서 그 신호를 규칙으로 판정하고, 새 정체는 stall.detected
이벤트(→ notify_hook 에이전트 즉시 웹훅)와 카드 코멘트로 알린다.

규칙은 데이터 테이블(RULES)이다. 각 행 = id · 심각도 · 유예(분, env로 덮음) ·
설명 · 판정 함수. 판정 함수는 카드 하나(맥락 포함)를 보고 Finding을 낸다 —
진단 문구와 바로 실행할 권장 명령(tt CLI)을 함께 담는다.

수명주기(stalls 테이블, 키 = 규칙·카드·대상):
  onset_at     정체 조건이 시작된 시각(데이터에서 추정 — 판정 코멘트, 제출, lease 만료…)
  stall_at     onset + 유예 — 규칙상 "정체"로 성립한 시각
  detected_at  sweep이 처음 판정한 시각(= stall.detected 이벤트)
  notified_at  notify 워커가 웹훅을 보낸 시각
  resolved_at  조건이 사라진 시각(= stall.resolved 이벤트)
감지 지연 = notified_at − stall_at, 해소 지연 = resolved_at − onset_at.
"""
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import config
import db as dbmod
from delivery import ci_fail_noted
from review_subject import principal, subject, verdict
from verdicts import first_line_verdict, is_machine_author

REVIEW_PREFIX = "[auto review]"  # service.REVIEW_DISPATCH_PREFIX와 동일
OCCUPY_STATES = tuple(sorted(config.PROBE_ACTIVE_RUN_STATES))
SUBMIT_MARK = "보고 접수"          # 제출 접수 시스템 코멘트 머리(tt-server)
STALL_COMMENT = "[stall:"         # 정체 알림 코멘트 머리 — 규칙 판정에서 자기 자신을 무시

SCHEMA = """
CREATE TABLE IF NOT EXISTS stalls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL,
  rule TEXT NOT NULL,
  issue_id TEXT NOT NULL,
  severity TEXT NOT NULL,
  onset_at TEXT NOT NULL,
  stall_at TEXT NOT NULL,
  detected_at TEXT NOT NULL,
  notified_at TEXT,
  notify_tried_at TEXT,
  resolved_at TEXT,
  last_seen_at TEXT NOT NULL,
  diagnosis TEXT NOT NULL DEFAULT '',
  commands TEXT NOT NULL DEFAULT '[]'
);
CREATE UNIQUE INDEX IF NOT EXISTS stalls_open_key ON stalls(key) WHERE resolved_at IS NULL;
CREATE INDEX IF NOT EXISTS stalls_issue ON stalls(issue_id);
-- AHN9: probe가 본 현재 제출물의 CI 상태. since는 그 상태가 시작된 때. 조회 실패는 상태를
-- 바꾸지 않고 unknown_since에만 남긴다. state ''는 아직 한 번도 읽지 못한 것.
-- observed는 이 카드에서 받은 관측의 순서(at) 가운데 가장 큰 값, past는 앞서 기록했던
-- 제출물들(JSON). 둘로 늦게 온 옛 관측을 거른다.
CREATE TABLE IF NOT EXISTS ci_states (
  issue_id TEXT PRIMARY KEY,
  subject TEXT NOT NULL,
  state TEXT NOT NULL,
  since TEXT NOT NULL,
  unknown_since TEXT,
  observed REAL,
  past TEXT NOT NULL DEFAULT '[]'
);
"""


# ── 시간 ────────────────────────────────────────────────────────────────────

def parse_ts(s):
    """서버 시각(%Y-%m-%dT%H:%M:%S%z)·SQLite datetime('now')(UTC, 공백 구분) 모두 수용."""
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).strip().replace(" ", "T", 1))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def fmt_ts(t):
    return t.astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


# ── 규칙 테이블 ──────────────────────────────────────────────────────────────

class Finding(dict):
    """규칙 판정 결과 1건. key 구분자(target)는 같은 카드의 같은 규칙에서 대상(제출물·
    dispatch·자식 카드)을 가른다 — 대상이 바뀌면 다른 정체다."""

    def __init__(self, rule, issue_id, target, onset, diagnosis, commands):
        super().__init__(rule=rule, issue_id=issue_id, target=str(target),
                         onset=onset, diagnosis=diagnosis, commands=list(commands))
        self["key"] = f"{rule}:{issue_id}:{target}"


def _verdict_comments(issue, token):
    """현재 제출물(token)에 대한 판정 형식 코멘트(기계 author 제외), 오래된 순."""
    out = []
    for c in issue["comments"]:
        lines = (c.get("body") or "").strip().splitlines()
        if len(lines) < 2 or lines[1].strip() != token or is_machine_author(c.get("author")):
            continue
        if first_line_verdict(lines[0]):
            out.append(c)
    return out


def _review_markers(issue):
    """[tt-review TOKEN] reviewer=X 요청 마커(probe/tt-server) → [(token, reviewer, ts)]."""
    out = []
    for c in issue["comments"]:
        if c.get("author") not in ("probe", "tt-server"):
            continue
        m = re.match(r"\[tt-review (\S+)\] reviewer=(\S+)", (c.get("body") or "").strip())
        if m:
            out.append((m[1], m[2], c.get("ts")))
    return out


def _last_entry_ts(issue):
    """review 진입 시각 — 유효 보고 접수(SUBMIT_MARK) 또는 DONE_GATE(비성공 보고) 안내 중 최신."""
    gate = config.DONE_GATE_MSG.split(" — ")[0]
    for c in reversed(issue["comments"]):
        b = c.get("body") or ""
        if c.get("author") == "tt-server" and (b.startswith(SUBMIT_MARK) or b.startswith(gate)):
            return c.get("ts")
    return issue.get("updated_at")


def _last_submit_ts(issue):
    for c in reversed(issue["comments"]):
        if c.get("author") == "tt-server" and (c.get("body") or "").startswith(SUBMIT_MARK):
            return c.get("ts")
    return issue.get("updated_at")


def _probe_note_since(issue, since):
    """제출 뒤 probe의 마지막 코멘트(보류 사유 등) — 첫 줄 요약. 마커 토큰은 줄인다."""
    t0 = parse_ts(since)
    for c in reversed(issue["comments"]):
        if c.get("author") != "probe":
            continue
        if t0 and (parse_ts(c.get("ts")) or t0) < t0:
            break
        line = (c.get("body") or "").strip().splitlines()[0]
        return re.sub(r"TT#\S+@a\d+/([0-9a-f]{8})[0-9a-f]+", r"…\1", line)[:160]
    return ""


def _occupying(issue):
    """이 카드를 점유 중인 dispatch — probe _occupies_card와 같은 규칙."""
    att = issue.get("execution_attempt") or 0
    return [d for d in issue["dispatches"]
            if d.get("run_state") in OCCUPY_STATES
            and not (d.get("attempt") is not None and d["attempt"] < att)]


def _current_review_rows(issue):
    """현재 회차·현재 제출물에 대한 [auto review] 발령 행. 지난 회차(attempt <
    execution_attempt)나 지난 제출물(메시지에 현재 토큰 없음)의 행은 뺀다."""
    att = issue.get("execution_attempt") or 0
    token = subject(issue) or ""
    out = []
    for d in issue["dispatches"]:
        msg = d.get("message") or ""
        if not msg.startswith(REVIEW_PREFIX):
            continue
        if d.get("attempt") is not None and d["attempt"] < att:
            continue
        if "TT#" in msg and token and token not in msg:
            continue
        out.append(d)
    return out


def _release_cmd(iid):
    return (f"curl -s -X PATCH $TT_URL/issues/{iid} -H 'content-type: application/json' "
            f"-d '{{\"reviewer\":\"\"}}'")


def _bind_cmds(issue, who):
    """판정자 who를 리뷰어로 바인딩하는 명령. 다른 리뷰어가 유효 lease를 잡고 있으면
    claim-review가 409이므로 먼저 점유 해제(PATCH reviewer="" — lease도 함께 풀림)."""
    cur = principal(issue.get("reviewer"))
    held = cur and cur != who and (issue.get("lease_expires") or "") > dbmod.now()
    return ([_release_cmd(issue["id"])] if held else []) + [_claim_cmd(issue["id"], who)]


def _claim_cmd(iid, agent):
    return f"TT_AGENT={agent} tt claim-review {iid} --hours 1"


def rule_verdict_unbound(issue, ctx):
    """판정 코멘트는 있는데 바인딩되지 않음 — 그대로 두면 영원히 판정 없음."""
    if issue["state"] != "review":
        return []
    token = subject(issue)
    vcs = _verdict_comments(issue, token) if token else []
    if not vcs or verdict(issue):
        return []
    last = vcs[-1]
    who = principal(last.get("author"))
    owner = principal(issue.get("assignee"))
    reviewer = issue.get("reviewer") or ""
    if not reviewer and who != owner and _was_reviewer(issue, who):
        return []  # reviewer-cleared가 맡는다(재제출로 reviewer가 지워진 경우)
    if who == owner:
        diag = (f"구현자 {last['author']}의 자기 판정이라 무효다. "
                f"독립 리뷰어의 판정이 필요하다(현 reviewer={reviewer or '없음'}).")
        cmds = [f"tt show {issue['id']}"]
    else:
        diag = (f"{last['author']}의 '{first_line_verdict(last['body'].strip().splitlines()[0])}' "
                f"판정이 현재 제출물에 바인딩되지 않았다: 판정자 주체 '{who}' ≠ "
                f"reviewer '{reviewer or '없음'}'이고 요청 마커도 없다.")
        cmds = _bind_cmds(issue, who)
    return [Finding("verdict-unbound", issue["id"], token[-12:], last["ts"], diag, cmds)]


def _was_reviewer(issue, who):
    return any(principal(r) == who for _, r, _ in _review_markers(issue))


def rule_reviewer_cleared(issue, ctx):
    """재제출로 reviewer가 비었고, 직전 리뷰어가 새 제출물에 판정했지만 바인딩 안 됨."""
    if issue["state"] != "review" or issue.get("reviewer"):
        return []
    token = subject(issue)
    vcs = _verdict_comments(issue, token) if token else []
    if not vcs or verdict(issue):
        return []
    last = vcs[-1]
    who = principal(last.get("author"))
    if who == principal(issue.get("assignee")) or not _was_reviewer(issue, who):
        return []
    diag = (f"재제출로 reviewer가 비었다. 직전 리뷰어 {who}가 현재 제출물에 "
            f"'{first_line_verdict(last['body'].strip().splitlines()[0])}' 판정을 남겼지만 "
            f"바인딩이 없어 무시되고 있다.")
    return [Finding("reviewer-cleared", issue["id"], token[-12:], last["ts"], diag,
                    [_claim_cmd(issue["id"], who)])]


def _current_subject(c, issue_id):
    row = c.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
    return subject(dbmod.to_dict(row)) if row else None


def record_ci(c, observed, now=None, at=None):
    """AHN9 — probe가 이번 주기에 본 CI 상태를 기록한다. 같은 상태가 이어지면 시작 시각을 지킨다.

    제출물(subject)이 바뀌면 새로 시작한다. 조회 실패(unknown)는 앞의 상태를 지우지 않는다 —
    도는 중에 한 번 실패했다고 오래 걸리는 CI를 세는 시계가 되돌아가면 안 된다.

    관측은 카드를 읽고 한참 뒤에 도착하고, 늦거나 거듭 올 수도 있다. 그래서 쓰기 직전에 대조해
    현재 제출물의 관측만, 이미 받은 것보다 뒤의 것(at)일 때만 받는다. 순서는 이 카드에서
    기록한 적 있는 제출물에만 따진다. 새 제출물의 첫 관측을 앞 제출물 때의 빨랐던 시계로 막으면
    안 된다. at이 없는 관측은 순서를 모르므로
    받되, 알고 있던 순서를 지우지 않는다."""
    ts = fmt_ts(now or datetime.now(timezone.utc))
    for iid, o in observed.items():
        current = _current_subject(c, iid)
        row = c.execute("SELECT * FROM ci_states WHERE issue_id=?", (iid,)).fetchone()
        known = bool(row) and row["subject"] == current
        last, past = (row["observed"], json.loads(row["past"])) if row else (None, [])
        # 담당자를 바꿨다 되돌리면 subject도 되돌아온다 — 앞서 기록했던 제출물도 본 적 있는 것이다
        late = (known or current in past) and None not in (at, last) and at <= last
        if late or o["subject"] != current:
            continue
        if row and not known and row["subject"] not in past:
            past.append(row["subject"])
        row = dict(row) if known else {"state": "", "since": ts, "unknown_since": None}
        if o["state"] == "unknown":
            row["unknown_since"] = row["unknown_since"] or ts
        else:
            row["unknown_since"] = None
            if row["state"] != o["state"]:
                row["state"], row["since"] = o["state"], ts
        c.execute("INSERT OR REPLACE INTO ci_states "
                  "(issue_id, subject, state, since, unknown_since, observed, past) VALUES (?,?,?,?,?,?,?)",
                  (iid, current, row["state"], row["since"], row["unknown_since"],
                   max((t for t in (at, last) if t is not None), default=None), json.dumps(past)))


def _review_missing(issue, ctx):
    """현재 제출물에 리뷰 발령도 판정도 없다."""
    if issue["state"] != "review" or not ctx["eligible"](issue):
        return False
    token = subject(issue)
    if not token or verdict(issue) or _verdict_comments(issue, token):
        return False
    if any(t == token for t, _, _ in _review_markers(issue)):
        return False
    # 8DEP: 같은 회차 재제출은 reviewer를 유지하므로 reviewer만으로는 '발령됨'이 아니다 —
    # 현재 제출물 마커(claim-review가 남김) 또는 그 리뷰어의 유효 lease가 있어야 한다.
    rv = issue.get("reviewer")
    exp = parse_ts(issue.get("lease_expires"))
    if rv and issue.get("lease_by") == rv and exp and exp > ctx["now"]:
        return False
    # 원인이 더 구체적인 reviewer-unreachable이 맡는다(같은 정체 중복 알림 방지)
    return not rule_reviewer_unreachable(issue, ctx)


def _ci_record(issue, ctx):
    """현재 제출물의 CI 기록. 앞 제출물의 기록은 쓰지 않는다."""
    row = ctx["ci"].get(issue["id"])
    return row if row and row["subject"] == subject(issue) else None


def _due(ts, rule):
    """ts에 시작한 대기가 그 규칙의 유예를 다 쓰는 시각. ts가 없으면 None."""
    start = parse_ts(ts)
    return start and start + timedelta(minutes=grace_min(RULES_BY_ID[rule]))


def _lookup_owns_wait(issue, ctx):
    """CI가 도는 중에 조회가 끊긴 대기를 어느 규칙이 알릴지 — True면 review-not-issued, 아니면
    ci-running-long. 하나의 대기에 둘이 겹치지 않게 두 규칙이 이 답을 함께 쓴다.

    기한(조회 실패 유예, 진행 상한)이 먼저 끝난 쪽이 맡는다. 판정이 늦어 둘 다 지난 뒤에 봐도
    같다. 관측은 주기 단위라 1분 안의 선후는 알 수 없으므로 같은 때로 보고 조회 실패가 맡는다.
    이미 열린 ci-running-long은 그대로 둔다. 조회가 되살아났다 다시 끊겨도, 같은 진행 구간에서는 조회 실패를 한 번만 알리고
    그 뒤는 ci-running-long의 상한에 맡긴다."""
    ci = _ci_record(issue, ctx)
    due = _due(ci["unknown_since"], "review-not-issued")
    if not due or due > ctx["now"] or \
            due > _due(ci["since"], "ci-running-long") + timedelta(minutes=1):
        return False
    target = f"{issue['id']}:{ci['subject'][-12:]}"
    if any(not s["resolved_at"] for s in ctx["stalls"].get(f"ci-running-long:{target}", ())):
        return False
    told = ctx["stalls"].get(f"review-not-issued:{target}", ())
    return any(not s["resolved_at"] for s in told) or not any(
        parse_ts(s["onset_at"]) >= parse_ts(ci["since"]) for s in told)


def _ci_wait(issue, ctx):
    """review-not-issued를 언제부터 셀지 — (시작 시각, 진단에 붙일 CI 설명). 알리지 않을 때는 None."""
    submitted, ci = _last_submit_ts(issue), _ci_record(issue, ctx)
    state, gap = (ci["state"], ci["unknown_since"]) if ci else ("other", None)
    if gap:
        why = f" CI 조회 실패가 {gap}부터 이어지고 있다."
        if state in ("", "other"):
            return submitted, why
        if state == "pending":
            return (gap, why) if _lookup_owns_wait(issue, ctx) else None
        # CI가 끝났거나 실패가 알려지지 않은 채였으면 그때부터, 아니면 조회가 안 된 때부터
        ended = state in ("passed", "skipped") or (state == "failed" and not ci_fail_noted(issue))
        return (ci["since"] if ended else gap), why
    if state == "pending":
        return None  # 정상 대기. 오래 걸리면 ci-running-long이 알린다
    if state == "failed-told":
        return None  # 같은 head의 실패를 앞 제출물이나 in_progress에서 담당자에게 이미 알렸다(G7VQ)
    if state == "failed":
        if ci_fail_noted(issue):
            return None  # 담당자에게 이미 나갔다
        return ci["since"], f" CI 실패({ci['since']}부터)인데 [CI:fail] 알림이 나가지 않았다."
    if state in ("passed", "skipped"):
        done = "통과했다" if state == "passed" else "끝났지만 건너뛴 체크가 있어 보류됐다"
        return ci["since"], f" CI는 {ci['since']}에 {done}."
    return submitted, ""


def rule_ci_running_long(issue, ctx):
    """AHN9 — 리뷰를 기다리는 제출물의 CI가 계속 '진행 중'. probe가 멈춰 기록이 남은 경우도 잡는다."""
    ci = _ci_record(issue, ctx)
    if not ci or ci["state"] != "pending" or not _review_missing(issue, ctx) \
            or _lookup_owns_wait(issue, ctx):
        return []
    spec = (issue.get("completion_report") or {}).get("delivery") or {}
    return [Finding("ci-running-long", issue["id"], ci["subject"][-12:], ci["since"],
                    f"CI가 {ci['since']}부터 계속 진행 중으로 기록돼 있어 리뷰가 나가지 않는다. "
                    "CI가 밀렸거나 멈췄는지, probe가 멈춰 기록만 남았는지 확인한다.",
                    [f"gh pr checks {spec['number']} --repo {spec['repo']}"
                     if spec.get("mode") == "pr" else f"tt show {issue['id']}"])]


def rule_review_not_issued(issue, ctx):
    """제출 후 유예 안에 리뷰 발령(요청 마커)도 판정도 없음. CI를 기다린 시간은 세지 않는다(AHN9)."""
    wait = _ci_wait(issue, ctx)
    if not wait or not _review_missing(issue, ctx):
        return []
    onset, ci_note = wait
    token = subject(issue)
    occ = _occupying(issue)
    if occ:
        busy = ", ".join(f"#{d['id']} {d['agent']} {d['run_state']} a{d.get('attempt')}"
                         for d in occ)
        diag = (f"제출 후 리뷰가 발령되지 않았다. 이 카드를 점유한 dispatch 때문에 "
                f"probe가 발령을 보류하고 있다: {busy}.")
        cmds = [_close_cmd(issue["id"], d) for d in occ]
    else:
        fails = [d for d in _current_review_rows(issue) if d.get("status") == "error"]
        diag = ("제출 후 리뷰가 발령되지 않았다. 점유 dispatch는 없다"
                + (f"; 최근 리뷰 전달 실패: {', '.join(sorted({d['agent'] for d in fails}))}"
                   if fails else "; 가용 리뷰어가 없거나 probe가 꺼져 있는지 확인")
                + ".")
        cands = ctx["fallback"](issue, {d["agent"] for d in fails})
        cmds = ([_claim_cmd(issue["id"], cands[0]),
                 f'tt dispatch {issue["id"]} -A {cands[0]} "{REVIEW_PREFIX} 리뷰 요청 {token}"']
                if cands else [f"tt agents"])
    diag += ci_note
    note = _probe_note_since(issue, _last_submit_ts(issue))
    if note:
        diag += f" probe 최근 기록: {note}"
    return [Finding("review-not-issued", issue["id"], token[-12:], onset, diag, cmds)]


def rule_reviewer_unreachable(issue, ctx):
    """리뷰 발령이 연속 전달 실패(fail_count≥2) — 리뷰어 hook이 죽었다."""
    if issue["state"] != "review":
        return []
    bad = [d for d in _current_review_rows(issue)
           if d.get("status") == "error" and (d.get("fail_count") or 0) >= 2]
    if not bad or verdict(issue):
        return []
    failed = {principal(d["agent"]) for d in bad}
    token = subject(issue)
    others = {principal(r) for t, r, _ in _review_markers(issue) if t == token} - failed
    if (issue.get("reviewer") and principal(issue["reviewer"]) not in failed) or others:
        return []  # 대체 리뷰어가 이미 점유·요청됨(P4A5 F1 폴백) — 정체가 아니다
    d = bad[-1]
    cands = ctx["fallback"](issue, {x["agent"] for x in bad})
    diag = (f"리뷰어 {d['agent']}에게 리뷰 발령 #{d['id']}이 {d.get('fail_count')}회 연속 "
            f"전달 실패했다({(d.get('detail') or '')[:120]}). "
            + (f"대체 후보: {', '.join(cands)}." if cands else "대체 후보가 없다."))
    cmds = ([_claim_cmd(issue["id"], cands[0]),
             f'tt dispatch {issue["id"]} -A {cands[0]} "{REVIEW_PREFIX} 리뷰 요청 {subject(issue)}"']
            if cands else ["tt agents"])
    return [Finding("reviewer-unreachable", issue["id"], f"{d['agent']}#{d['id']}",
                    d.get("last_fail_at") or d.get("ts"), diag, cmds)]


def _not_reviewable_reason(issue):
    """review 카드가 probe 리뷰 대상(eligible)이 아닌 이유 — 사람이 읽는 한 줄."""
    rep = issue.get("completion_report")
    if not rep:
        return "제출 보고 없음"
    if not isinstance(rep, dict):
        return "보고 형식 해석 불가"
    res = rep.get("result")
    if res != "passed":
        return f"result={res}"
    if rep.get("attempt") != issue.get("execution_attempt"):
        return f"보고 회차 a{rep.get('attempt')} ≠ 현재 회차 a{issue.get('execution_attempt')}"
    cv = (issue.get("work_contract") or {}).get("version")
    if rep.get("contract_version") != cv:
        return "보고 계약 버전이 카드 계약과 다름"
    return "보고 검증 실패(형식)"


def rule_submission_not_reviewable(issue, ctx):
    """N5NX — review에 있지만 probe가 리뷰를 발령할 수 없는 제출(비성공·지난 회차·계약 불일치).

    서버는 비성공 보고도 review로 옮기고 안내 코멘트만 남긴다. probe와 다른 규칙은
    eligible 카드만 보므로, 제출자가 다시 오지 않으면 주인 없이 남는다(실측 최대 246분)."""
    if issue["state"] != "review" or issue.get("archived") or ctx["eligible"](issue):
        return []
    reason = _not_reviewable_reason(issue)
    rep = issue.get("completion_report")
    target = subject(issue) or (
        "r" + hashlib.sha256(json.dumps(rep, sort_keys=True, ensure_ascii=False).encode()
                             ).hexdigest()[:12] if rep else f"a{issue.get('execution_attempt')}")
    iid = issue["id"]
    who = issue.get("assignee") or issue.get("lease_by") or "-"
    diag = (f"review에 있지만 리뷰를 발령할 수 없는 제출이다({reason}) — probe도 리뷰어도 "
            f"맡지 않는다. 제출자({who})가 성공 보고로 재제출하거나, 재작업으로 돌리거나, "
            f"사람이 판정해야 한다.")
    return [Finding("submission-not-reviewable", iid, target, _last_entry_ts(issue), diag,
                    [f"tt submit {iid} --report report.json",
                     f"tt edit {iid} --state todo",
                     f"tt verify {iid} --human \"<판정 근거>\""])]


APPROVAL_MARK = "[tt-approval]"
APPROVAL_DENIED = "승인 거부"


def _approval_window_h():
    try:
        return max(0.0, float(os.environ.get("TT_STALL_APPROVAL_DENIED_WINDOW_H", "24")))
    except ValueError:
        return 24.0


def rule_approval_denied(issue, ctx):
    """P34D 리뷰 16781 — 비사람 승인 시도(서버 암구호 불일치·러너 표식 없는 승인)는
    거부·카드 코멘트로 끝나 사람이 카드를 열어야만 알았다. 최신 거부를 정체로 올려
    기존 notify·재전송·중복 억제 경로로 알린다.

    대상은 최신 거부 코멘트 1건(키 = 코멘트 id — 같은 거부는 한 번만 알림, 새 거부는
    새 알림). 그 뒤 사람 승인으로 방출되었거나 TT_STALL_APPROVAL_DENIED_WINDOW_H(기본
    24시간)가 지나면 해소. 거부 코멘트는 누구나 쓸 수 있지만 결과는 알림뿐(방출 권한 없음)."""
    cs = issue.get("comments") or []
    denials = [c for c in cs if (c.get("body") or "").startswith(APPROVAL_MARK)
               and APPROVAL_DENIED in (c.get("body") or "")]
    if not denials:
        return []
    last = max(denials, key=lambda c: c.get("id") or 0)
    t = parse_ts(last.get("ts"))
    # 해소는 서버 상태로만(리뷰 16797): 거부 이후 서버가 암구호를 확인해 발행한 승인
    # dispatch(approves_dispatch)가 있어야 한다. 코멘트 문구는 누구나 쓸 수 있어 근거가 아니다.
    # 시각은 초 단위 — 같은 초면 선후를 알 수 없으므로 알림을 유지한다(안전 쪽).
    if t is not None and any(d.get("approves_dispatch") and (parse_ts(d.get("ts")) or t) > t
                             for d in issue.get("dispatches") or []):
        return []
    if t is None or (ctx["now"] - t).total_seconds() >= _approval_window_h() * 3600:
        return []
    iid = issue["id"]
    n = sum(1 for c in denials if (parse_ts(c.get("ts")) or t) >= t - timedelta(hours=_approval_window_h()))
    body = (last.get("body") or "").splitlines()[0][:200]
    diag = (f"사람 승인이 아닌 승인 시도가 거부됐다(최근 {n}건, 작성자 {last.get('author') or '-'}): "
            f"{body} — 에이전트의 대리 승인 시도이거나 암구호 추측일 수 있다. 시도한 주체를 "
            f"확인하고, 승인이 맞다면 사람이 직접 tt approve로 승인한다.")
    return [Finding("approval-denied", iid, f"c{last.get('id')}", last.get("ts"), diag,
                    [f"tt show {iid}", f"tt approve {iid}"])]


def rule_zombie_in_progress(issue, ctx):
    """in_progress인데 lease가 만료됐고 실행 중 dispatch도 없음."""
    if issue["state"] != "in_progress" or _occupying(issue):
        return []
    exp = issue.get("lease_expires")
    if not exp or parse_ts(exp) is None or parse_ts(exp) > ctx["now"]:
        return []
    diag = (f"in_progress지만 lease({issue.get('lease_by') or '-'})가 {exp}에 만료됐고 "
            f"실행 중 dispatch도 없다 — 작업자가 사라졌다.")
    return [Finding("zombie-in-progress", issue["id"], f"a{issue.get('execution_attempt')}",
                    exp, diag, [f"tt show {issue['id']}", f"tt state {issue['id']} todo"])]


def rule_parent_closed_open_child(issue, ctx):
    """done 부모 아래 열린 자식 — 부모 완료가 자식 작업을 가린다."""
    if issue["state"] != "done":
        return []
    out = []
    for ch in ctx["children"].get(issue["id"], []):
        if ch["state"] in ("done", "cancelled") or ch.get("archived"):
            continue
        diag = (f"부모 {issue['id']}는 done인데 자식 {ch['id']}({ch['state']}, "
                f"'{(ch.get('title') or '')[:40]}')가 열려 있다.")
        out.append(Finding("parent-closed-open-child", issue["id"], ch["id"],
                           issue.get("completed_at") or issue.get("updated_at"), diag,
                           [f"tt show {ch['id']}", f"tt state {ch['id']} cancelled",
                            f"tt state {issue['id']} todo"]))
    return out


def rule_stale_dispatch(issue, ctx):
    """카드 회차·제출물과 맞지 않는 활성 dispatch — 점유만 남은 유령."""
    att = issue.get("execution_attempt") or 0
    token = subject(issue)
    terminal = issue["state"] in ("done", "cancelled") or issue.get("archived")
    out = []
    for d in issue["dispatches"]:
        if d.get("run_state") not in OCCUPY_STATES:
            continue
        msg = d.get("message") or ""
        why = None
        if terminal:
            why = f"카드가 {issue['state']}{'(archived)' if issue.get('archived') else ''}"
        elif d.get("attempt") is not None and d["attempt"] < att:
            why = f"dispatch 회차 a{d['attempt']} < 카드 회차 a{att}"
        elif msg.startswith(REVIEW_PREFIX) and token and "TT#" in msg and token not in msg:
            why = "지난 제출물에 대한 리뷰 발령"
        if not why:
            continue
        diag = (f"dispatch #{d['id']}({d['agent']}, {d['run_state']})가 아직 활성이다: {why}.")
        out.append(Finding("stale-dispatch", issue["id"], d["id"],
                           d.get("last_progress_at") or d.get("started_at") or d.get("ts"),
                           diag, [_close_cmd(issue["id"], d)]))
    return out


def _close_cmd(iid, d):
    return (f"curl -s -X POST $TT_URL/issues/{iid}/dispatches/{d['id']}/progress "
            f"-H 'content-type: application/json' -d '{{\"state\":\"finished\"}}'")


def _rule(rid, severity, grace_min, title, fn, notify=True):
    return {"id": rid, "severity": severity, "grace_min": grace_min, "title": title,
            "check": fn, "notify": notify}


# 규칙 테이블 — 유예는 TT_STALL_GRACE_<ID 대문자·밑줄>(분)로 덮는다.
# 판정 코멘트 계열은 개입 없이 풀릴 수 없으므로 유예 0(다음 probe 주기에 바로 알림).
RULES = [
    _rule("verdict-unbound", "high", 0,
          "판정 코멘트가 바인딩되지 않음", rule_verdict_unbound),
    _rule("reviewer-cleared", "high", 0,
          "reviewer가 비어 직전 리뷰어 판정이 무시됨(8DEP 이후 같은 회차 재제출은 유지)", rule_reviewer_cleared),
    _rule("review-not-issued", "high", 5,
          "제출 후 리뷰 발령 없음", rule_review_not_issued),
    # AHN9: 유예가 곧 상한이다. 2026-12-31 실측에서 끝까지 돈 PR CI는 가장 긴 것이 22.6분.
    _rule("ci-running-long", "medium", 30,
          "CI가 오래 걸려 리뷰가 나가지 않음", rule_ci_running_long),
    _rule("reviewer-unreachable", "high", 0,
          "리뷰어 hook 연속 전달 실패", rule_reviewer_unreachable),
    _rule("submission-not-reviewable", "medium", 15,
          "review에 있지만 리뷰 발령 불가 제출(비성공·지난 회차·계약 불일치)",
          rule_submission_not_reviewable),
    _rule("approval-denied", "high", 0,
          "비사람 승인 시도 거부(암구호 불일치·표식 없는 승인)", rule_approval_denied),
    _rule("zombie-in-progress", "medium", 10,
          "lease 만료 + 실행 dispatch 없는 in_progress", rule_zombie_in_progress),
    # 후속 카드를 일부러 done 부모 아래 두는 운영 관행이 있어(실측 7건 전부 후속·결정
    # 카드) 즉시 알림은 끄고 목록·보드·카드 코멘트로만 드러낸다(TT_STALL_NOTIFY_…=1로 켬).
    _rule("parent-closed-open-child", "low", 0,
          "done 부모 아래 열린 자식", rule_parent_closed_open_child, notify=False),
    _rule("stale-dispatch", "medium", 10,
          "회차·제출물과 맞지 않는 활성 dispatch", rule_stale_dispatch),
]
RULES_BY_ID = {r["id"]: r for r in RULES}


def _env_key(rule):
    return rule["id"].upper().replace("-", "_")


def notify_on(rule):
    v = os.environ.get("TT_STALL_NOTIFY_" + _env_key(rule))
    return rule["notify"] if v is None else v not in ("0", "", "false", "no")


def grace_min(rule):
    env = "TT_STALL_GRACE_" + _env_key(rule)
    try:
        return max(0.0, float(os.environ.get(env, rule["grace_min"])))
    except ValueError:
        return float(rule["grace_min"])


# ── 판정 ────────────────────────────────────────────────────────────────────

def _load(c):
    """판정에 필요한 카드 묶음 — 열린 카드 + done 부모(자식 검사) + 활성 dispatch가 있는
    종료 카드. comments·dispatches를 붙인다."""
    ph = ",".join("?" * len(OCCUPY_STATES))
    rows = c.execute(
        f"SELECT * FROM issues WHERE (archived=0 AND state IN ('review','in_progress')) "
        f"OR id IN (SELECT DISTINCT issue_id FROM dispatches WHERE run_state IN ({ph})) "
        f"OR (archived=0 AND state='done' AND id IN (SELECT parent_id FROM issues "
        f"     WHERE parent_id IS NOT NULL AND parent_id!='' AND archived=0 "
        f"     AND state NOT IN ('done','cancelled'))) "
        # P34D 16781: 승인 거부 기록이 있는 카드(상태 무관) — approval-denied 규칙
        f"OR (archived=0 AND id IN (SELECT issue_id FROM comments "
        f"     WHERE body LIKE '{APPROVAL_MARK}%'))",
        OCCUPY_STATES).fetchall()
    issues = [dbmod.to_dict(r) for r in rows]
    ids = [i["id"] for i in issues]
    by = {i: [] for i in ids}
    dis = {i: [] for i in ids}
    children = {}
    if ids:
        q = ",".join("?" * len(ids))
        for r in c.execute(f"SELECT id, issue_id, author, body, ts FROM comments "
                           f"WHERE issue_id IN ({q}) ORDER BY id", ids):
            by[r["issue_id"]].append(dict(r))
        for r in c.execute(f"SELECT * FROM dispatches WHERE issue_id IN ({q}) ORDER BY id", ids):
            dis[r["issue_id"]].append(dict(r))
        for r in c.execute(f"SELECT id, parent_id, state, title, archived FROM issues "
                           f"WHERE parent_id IN ({q})", ids):
            children.setdefault(r["parent_id"], []).append(dict(r))
    for i in issues:
        i["comments"] = by[i["id"]]
        i["dispatches"] = dis[i["id"]]
    # probe 후보 집합과 같게: 활성 + 전달 주소(base_url) 보유. 별칭은 가족·별칭 해석용.
    agents = []
    for r in c.execute("SELECT name, enabled, base_url, receive_mode, aliases FROM agents "
                       "WHERE enabled=1 AND COALESCE(base_url,'')!=''"):
        a = dict(r)
        try:
            a["aliases"] = json.loads(a.get("aliases") or "[]")
        except ValueError:
            a["aliases"] = []
        agents.append(a)
    return issues, children, agents


def _fallback_factory(c, agents):
    """대체 리뷰어 후보 — probe와 같은 선정 함수(pick_reviewer)·같은 라우팅 설정
    (저장 settings/review-routing가 기본 표를 덮음)으로 고른다. exclude는 매번
    busy로 넘겨 다음 후보를 이어 뽑는다(자기 리뷰·구현 가족·오프라인 제외 동일)."""
    from probe.routing import DEFAULT_REVIEW_MAP, REVIEW_FALLBACK, pick_reviewer
    rmap, fallback = dict(DEFAULT_REVIEW_MAP), list(REVIEW_FALLBACK)
    try:
        row = c.execute("SELECT value FROM settings WHERE key='review-routing'").fetchone()
        stored = json.loads(row[0]) if row else {}
        rmap.update(stored.get("review_map") or {})
        fallback = stored.get("review_fallback") or fallback
    except Exception:
        pass

    def candidates(issue, exclude, limit=3):
        out, busy = [], set(exclude or ())
        while len(out) < limit:
            name = pick_reviewer(issue.get("assignee"), agents, busy, rmap, fallback)
            if not name:
                break
            out.append(name)
            busy.add(name)
        return out
    return candidates


def _eligible(issue):
    try:
        from probe.tt_lifecycle import eligible
        return eligible(issue)
    except Exception:
        return False


def evaluate(c, now=None, only=None, cards=None):
    """현재 정체 목록(순수 판독). now: aware datetime. 각 항목은 Finding + 규칙 메타.
    only: 판정할 규칙 id들, cards: 판정할 카드 id들(기본 전부)."""
    now = now or datetime.now(timezone.utc)
    issues, children, agents = _load(c)
    ctx = {"now": now, "children": children, "fallback": _fallback_factory(c, agents),
           "eligible": _eligible,
           "ci": {r["issue_id"]: dict(r) for r in c.execute("SELECT * FROM ci_states")},
           "stalls": {}}
    for r in c.execute("SELECT key, onset_at, resolved_at FROM stalls "
                       "WHERE rule IN ('review-not-issued', 'ci-running-long')"):
        ctx["stalls"].setdefault(r["key"], []).append(dict(r))
    found = []
    for issue in issues:
        if cards is not None and issue["id"] not in cards:
            continue
        for rule in RULES:
            if only and rule["id"] not in only:
                continue
            for f in rule["check"](issue, ctx):
                onset = parse_ts(f["onset"]) or now
                stall_at = onset + timedelta(minutes=grace_min(rule))
                if stall_at > now:
                    continue  # 아직 유예 안
                f.update(severity=rule["severity"], title=rule["title"], notify=notify_on(rule),
                         onset_at=fmt_ts(onset), stall_at=fmt_ts(stall_at),
                         elapsed_min=round((now - onset).total_seconds() / 60, 1))
                found.append(f)
    return found


# ── 기록(sweep) ─────────────────────────────────────────────────────────────

def notify_text(f):
    cmds = "\n".join(f"  $ {x}" for x in f["commands"])
    return (f"[stall:{f['rule']}] {f['issue_id']} — {f['title']} ({f['severity']}, "
            f"{f['elapsed_min']}분째)\n진단: {f['diagnosis']}\n권장:\n{cmds}")


def _renotify_retry_s():
    try:
        return max(0.0, float(os.environ.get("TT_STALL_NOTIFY_RETRY_MIN", "10"))) * 60
    except ValueError:
        return 600.0


def _claim_stale_s():
    """notify 선점(notified=2)이 이 시간 넘게 마감되지 않으면 전송 직전 종료로 본다.
    정상 전송은 수신기당 HTTP 타임아웃 안에 끝난다(기본 10분 — 느린 전송 중복 억제)."""
    try:
        return max(0.0, float(os.environ.get("TT_STALL_NOTIFY_CLAIM_STALE_MIN", "10"))) * 60
    except ValueError:
        return 600.0


def _needs_renotify(c, row, now):
    """N5NX 리뷰 16739 — 열린 정체의 알림이 아무에게도 도착하지 않았으면 다시 보낸다.

    notify 워커는 수신 성공과 무관하게 이벤트를 처리 완료로 마감하므로, 첫 감지 때
    수신기가 없거나 모두 실패한 정체는 그대로 묻혔다. 조건: notified_at 없음 · 활성
    notify_hook 수신기 있음 · 이 정체의 전송 대기 이벤트 없음 · (수신 시도 실패 기록이
    있으면) 재시도 간격 경과. 수신기가 없어 시도조차 없었던 경우는 복구 즉시 보낸다.
    한 번 도착하면(notified_at) 끝.

    전송 대기 판정(16764): notified=0은 대기, notified=2는 선점 시각(claimed_at)이
    TT_STALL_NOTIFY_CLAIM_STALE_MIN 안이면 전송 중, 넘었거나 시각이 없으면 워커가 전송
    직전에 죽은 버려진 선점이다 — 재발행하면서 조건부로 퇴역시킨다."""
    if row.get("notified_at"):
        return False
    if not c.execute("SELECT 1 FROM agents WHERE enabled=1 AND notify_hook=1 LIMIT 1").fetchone():
        return False
    stale = []
    for e in c.execute("SELECT seq, notified, claimed_at FROM events WHERE kind='stall.detected' "
                       "AND notified<>1 AND json_extract(payload, '$.stall_id')=?", (row["id"],)):
        if e["notified"] == 0:
            return False                                   # 워커가 곧 가져간다
        claimed = parse_ts(e["claimed_at"])
        if claimed and (now - claimed).total_seconds() < _claim_stale_s():
            return False                                   # 전송 중 — 중복 억제
        stale.append(e["seq"])                             # 선점 후 종료(16764) — 회수 대상
    tried = parse_ts(row.get("notify_tried_at"))
    if tried and (now - tried).total_seconds() < _renotify_retry_s():
        return False
    for seq in stale:                                      # 버려진 선점 퇴역(조건부 — 경합 안전)
        c.execute("UPDATE events SET notified=1 WHERE seq=? AND notified=2", (seq,))
    return True


def sweep(c, now=None, only=None, cards=None, unseen=None):
    """판정 → stalls 테이블 동기화. 새 정체 = 행 추가 + stall.detected 이벤트(notify 대상)
    + 카드 코멘트, 사라진 정체 = resolved_at + stall.resolved 이벤트. 같은 키의 열린
    정체는 갱신만 한다(중복 억제). 호출부가 트랜잭션·커밋을 책임진다.
    only·cards를 주면 그 규칙과 카드만 판정하고 나머지 열린 정체는 건드리지 않는다.
    unseen {카드: 현재 제출물}은 CI를 아직 모르는 카드다. 그 제출물의 CI_RULES는 이번에 판정하지
    않는다(다음 관측에 맡긴다). 앞 제출물의 열린 정체는 이미 끝난 일이므로 미루지 않고 해소한다.
    open은 이번에 찾은 수가 아니라 실제로 열려 있는 정체의 수다."""
    from service import log_event, record_comment
    now = now or datetime.now(timezone.utc)
    ts = fmt_ts(now)
    waiting = {f"{rule}:{iid}:{current[-12:]}" for iid, current in (unseen or {}).items() for rule in CI_RULES}
    found = {f["key"]: f for f in evaluate(c, now, only, cards) if f["key"] not in waiting}
    open_rows = {r["key"]: dict(r) for r in
                 c.execute("SELECT * FROM stalls WHERE resolved_at IS NULL")
                 if (not only or r["rule"] in only)
                 and (cards is None or r["issue_id"] in cards)
                 and r["key"] not in waiting}
    detected, resolved = [], []
    for key, f in found.items():
        if key in open_rows:
            row = open_rows[key]
            c.execute("UPDATE stalls SET last_seen_at=?, diagnosis=?, commands=? WHERE id=?",
                      (ts, f["diagnosis"], json.dumps(f["commands"], ensure_ascii=False),
                       row["id"]))
            if f["notify"] and _needs_renotify(c, row, now):
                log_event(c, "stall.detected", "issue", f["issue_id"],
                          {"stall_id": row["id"], "key": key, "rule": f["rule"],
                           "severity": f["severity"], "onset_at": f["onset_at"],
                           "notify": f["notify"], "text": notify_text(f), "renotify": True})
            continue
        cur = c.execute(
            "INSERT INTO stalls (key, rule, issue_id, severity, onset_at, stall_at, detected_at, "
            "last_seen_at, diagnosis, commands) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, f["rule"], f["issue_id"], f["severity"], f["onset_at"], f["stall_at"], ts, ts,
             f["diagnosis"], json.dumps(f["commands"], ensure_ascii=False)))
        f["stall_id"] = cur.lastrowid
        log_event(c, "stall.detected", "issue", f["issue_id"],
                  {"stall_id": cur.lastrowid, "key": key, "rule": f["rule"],
                   "severity": f["severity"], "onset_at": f["onset_at"],
                   "notify": f["notify"], "text": notify_text(f)})
        record_comment(c, f["issue_id"], "tt-server", notify_text(f), notify_human=False)
        detected.append(f)
    for key, row in open_rows.items():
        if key in found:
            continue
        c.execute("UPDATE stalls SET resolved_at=? WHERE id=?", (ts, row["id"]))
        log_event(c, "stall.resolved", "issue", row["issue_id"],
                  {"stall_id": row["id"], "key": key, "rule": row["rule"]})
        resolved.append({**row, "resolved_at": ts})
    left = c.execute("SELECT COUNT(*) FROM stalls WHERE resolved_at IS NULL").fetchone()[0]
    return {"detected": detected, "resolved": resolved, "open": left}


CI_RULES = ("review-not-issued", "ci-running-long")  # CI 기록(ci_states)으로 판정하는 규칙


def _recorded_waits(c, now, states=()):
    """기록만으로 기한이 지난 것을 아는 카드 id들 — 상한을 넘긴 '진행 중', 유예를 넘긴
    조회 실패, 그리고 states의 상태로 유예를 넘긴 것.

    앞 제출물의 기록은 빼고 본다. 넣으면 새 제출물이 앞 제출물의 기한 때문에 판정된다."""
    out = set()
    for r in c.execute("SELECT s.* FROM ci_states s JOIN issues i ON i.id=s.issue_id "
                       "WHERE i.state='review' AND i.archived=0").fetchall():
        dues = [_due(r["unknown_since"], "review-not-issued"),
                _due(r["since"], "ci-running-long") if r["state"] == "pending" else None,
                _due(r["since"], "review-not-issued") if r["state"] in states else None]
        if any(d and d <= now for d in dues) and r["subject"] == _current_subject(c, r["issue_id"]):
            out.add(r["issue_id"])
    return out


def _unseen(c):
    """CI를 아직 모르는 카드들 {id: 현재 제출물} — 현재 제출물의 관측이 한 번도 기록되지 않은 review 카드.

    기록이 없는 것은 'PR 없음'이 아니라 '아직 모름'이다. 관측을 버린 카드뿐 아니라, probe가 카드
    목록을 읽은 뒤 제출되어 관측에 아예 없는 카드도 있으므로 요청이 아니라 DB에서 찾는다."""
    rows = c.execute("SELECT i.id, s.subject FROM issues i LEFT JOIN ci_states s ON s.issue_id=i.id "
                     "WHERE i.state='review' AND i.archived=0").fetchall()
    current = {r["id"]: _current_subject(c, r["id"]) for r in rows}
    return {r["id"]: current[r["id"]] for r in rows if current[r["id"]] and current[r["id"]] != r["subject"]}


def last_observed(c):
    """지금까지 받은 관측 순서(at)의 최댓값. probe가 다음 관측의 at을 이보다 크게 정한다."""
    return c.execute("SELECT MAX(observed) FROM ci_states").fetchone()[0]


def observe(c, observed, now=None, at=None):
    """probe 한 주기의 관측을 기록하고 판정한다. observed가 None이면 관측 없이 부른 판정이다 —
    다음 관측이 온다고 볼 수 없으므로 미루지 않고 있는 기록으로 판정한다.

    기록하기 전에, 남아 있던 기록의 기한이 이미 지났는지부터 본다(AHN9). probe가 멈췄다 돌아온
    첫 관측이 옛 기록을 덮으면, 오래 기다린 사실이 알려지지 않은 채 사라진다."""
    now = now or datetime.now(timezone.utc)
    if observed is None:
        return sweep(c, now)
    cards = _recorded_waits(c, now, ("passed", "skipped", "failed")) & set(observed)
    late = sweep(c, now, CI_RULES, cards) if cards else {"detected": [], "resolved": []}
    record_ci(c, observed, now, at)
    out = sweep(c, now, unseen=_unseen(c))
    return {"detected": late["detected"] + out["detected"],
            "resolved": late["resolved"] + out["resolved"], "open": out["open"]}


# ── probe와 독립된 판정(AHN9) ────────────────────────────────────────────────
# 판정을 probe 사이클에만 맡기면 probe가 멈춘 동안에는 정체도 알려지지 않는다. 알림 워커가
# watch()를 불러 이어받는다. 같은 정체는 키로 합쳐지므로 probe와 겹쳐도 두 번 알리지 않는다.

WATCH_EVERY_S = 5.0          # 기한이 지난 CI 기록을 보는 간격
_last_sweep = {}             # db_path → 마지막 전체 판정 시각(monotonic)


def swept(db_path):
    _last_sweep[db_path] = time.monotonic()


def _probe_overdue_s():
    """probe가 이 시간 넘게 판정을 부르지 않으면 멈춘 것으로 본다. probe를 쓰지 않는 서버는 None."""
    interval = config.probe_interval()
    return max(300.0, 10.0 * interval) if interval > 0 else None


def _watch_scope(c, db_path, now):
    """watch가 지금 판정할 범위 (규칙들, 카드들). None은 전부. 판정할 것이 없으면 None."""
    limit = _probe_overdue_s()
    if limit is not None and time.monotonic() - _last_sweep.setdefault(db_path, time.monotonic()) >= limit:
        return None, None
    cards = _recorded_waits(c, now)
    return (CI_RULES, cards) if cards else None


def watch(c, db_path, now=None):
    """기한이 지난 '진행 중'과 조회 실패는 바로, 나머지는 probe가 멈췄을 때만 판정한다.
    사이클이 도는 중에 전체를 판정하면 probe가 곧 처리할 일을 정체로 잡기 때문이다.

    먼저 잠금 없이 보고 할 일이 없으면 그만둔다. 그때 고른 범위는 쓰지 않는다 — 잠금을 기다리는
    사이 카드가 바뀌거나 probe가 돌아올 수 있으므로, 잠금을 얻은 뒤 시각부터 다시 정한다."""
    if not _watch_scope(c, db_path, now or datetime.now(timezone.utc)):
        return None  # 쓰기 잠금을 잡지 않는다
    out = None
    try:
        c.execute("BEGIN IMMEDIATE")
        now = now or datetime.now(timezone.utc)
        scope = _watch_scope(c, db_path, now)
        if scope:
            out = sweep(c, now, *scope)
            if scope[0] is None:  # 멈춘 동안에는 1분마다 다시 본다
                _last_sweep[db_path] = time.monotonic() - _probe_overdue_s() + 60
        c.commit()
    except Exception:
        c.rollback()
        raise
    return out


def mark_notified(c, stall_id, ts=None):
    c.execute("UPDATE stalls SET notified_at=COALESCE(notified_at, ?) WHERE id=?",
              (ts or dbmod.now(), stall_id))


# ── 조회·지표 ────────────────────────────────────────────────────────────────

def _row_out(r, now):
    d = dict(r)
    d["commands"] = json.loads(d.get("commands") or "[]")
    end = parse_ts(d.get("resolved_at")) or now
    on = parse_ts(d["onset_at"])
    d["elapsed_min"] = round((end - on).total_seconds() / 60, 1) if on else None
    d["title"] = RULES_BY_ID.get(d["rule"], {}).get("title", d["rule"])
    return d


def _median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    m = len(xs) // 2
    return round(xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2, 1)


def _secs(a, b):
    ta, tb = parse_ts(a), parse_ts(b)
    return (tb - ta).total_seconds() if ta and tb else None


def listing(c, include_resolved=False, days=14, issue_id=None, now=None):
    now = now or datetime.now(timezone.utc)
    where, args = [], []
    if not include_resolved:
        where.append("resolved_at IS NULL")
    else:
        where.append("detected_at >= ?")
        args.append(fmt_ts(now - timedelta(days=days)))
    if issue_id:
        where.append("issue_id=?")
        args.append(issue_id)
    rows = c.execute(f"SELECT * FROM stalls WHERE {' AND '.join(where)} ORDER BY id",
                     args).fetchall()
    items = [_row_out(r, now) for r in rows]
    hist = c.execute("SELECT * FROM stalls WHERE detected_at >= ?",
                     (fmt_ts(now - timedelta(days=days)),)).fetchall()
    metrics = {
        "window_days": days,
        "detected": len(hist),
        "open": c.execute("SELECT COUNT(*) FROM stalls WHERE resolved_at IS NULL").fetchone()[0],
        "detect_latency_s_median": _median(_secs(r["stall_at"], r["notified_at"]) for r in hist),
        "onset_to_notify_s_median": _median(_secs(r["onset_at"], r["notified_at"]) for r in hist),
        "onset_to_resolve_min_median": _median(
            (s / 60 if s is not None else None)
            for s in (_secs(r["onset_at"], r["resolved_at"]) for r in hist)),
        "by_rule": {rid: sum(1 for r in hist if r["rule"] == rid) for rid in RULES_BY_ID},
    }
    return {"items": items, "metrics": metrics}
