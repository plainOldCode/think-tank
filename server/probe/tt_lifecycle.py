"""TT owns submission/review/verification; providers supply optional context."""
from datetime import datetime
import hashlib
import re
import urllib.error

from review_subject import subject, verdict
from verification import CompletionReport
from delivery import CI_HOLDS, TARGET_KEYS, ci_fail_noted, ci_fail_told, ci_fix_done, readiness, requirement
from . import providers
from .cards import title_card_ids


def eligible(issue):
    if issue.get("state") != "review" or issue.get("archived"):
        return False
    report = issue.get("completion_report")
    contract = issue.get("work_contract") or {}
    if not report or not subject(issue):
        return False
    try:
        proof = CompletionReport.model_validate(report)
    except (ValueError, TypeError):
        return False
    return (proof.result == "passed" and proof.attempt == issue.get("execution_attempt")
            and proof.contract_version == contract.get("version"))


def marker(issue, kind):
    return f"[{kind} {subject(issue)}]"


def marked(issue, key):
    return any(c.get("author") == "probe" and (c.get("body") or "").startswith(key)
               for c in issue.get("comments") or [])


# 러너 세션 이름 tt-<에이전트>-<발령 번호>[-<sha8>-r<회차>]. 에이전트 이름이 숫자로 끝날 수
# 있어(codex-m2max-2) 끝에서부터 읽는다. 아래 두 정규식이 함께 쓴다(MB3FH6NG-00DM).
_SESSION = r"session=tt-(?P<agent>\S+)-\d+(?:-[0-9a-f]{8}-r\d+)?(?!\S)"
_STALL_KILL_RE = re.compile(_SESSION)


def _stall_grace_sec(core):
    """M59BE4HD-ME5W — STALL-kill 확인 후 재발령 유예(분, 기본 10)."""
    try:
        return max(0, int(core.os.getenv("TT_STALL_REDISPATCH_GRACE_MIN", "10"))) * 60
    except ValueError:
        return 600


def _stalled_reviewer(issue):
    """STALL-kill로 확인된 현재 리뷰어 — (agent, kill_ts) 또는 None.

    기계적 조건: 마지막 [tt-review] 발령 마커 이후의 runner:* STALL-killed
    코멘트이고, 코멘트 session의 에이전트가 현재 reviewer와 일치할 것."""
    key = marker(issue, "tt-review")
    marks = [c.get("ts") or "" for c in issue.get("comments") or []
             if c.get("author") == "probe" and (c.get("body") or "").startswith(key)]
    if not marks:
        return None
    last = max(marks)
    for c in reversed(issue.get("comments") or []):
        if (c.get("ts") or "") <= last:
            continue
        body = c.get("body") or ""
        if not str(c.get("author") or "").startswith("runner@") or "STALL-killed" not in body:
            continue
        m = _STALL_KILL_RE.search(body)
        if m and m["agent"] == issue.get("reviewer"):
            return (m["agent"], c.get("ts") or "")
    return None


# D4GF(MB2SX7AG-D4GF) — 러너가 이유를 적은 실패 코멘트의 첫 줄.
_CAPACITY_RE = re.compile(
    r"runner:\S+ dispatch#(?P<dispatch>\d+) failed exit=[1-9]\d* "
    + _SESSION + r" reason=model-capacity[ \t]*(?:\n|$)")
CAPACITY_MAX_RETRIES = 2  # 제출물 하나의 자동 재발령 상한


def _env_minutes(core, name, default):
    try:
        return max(0, int(core.os.getenv(name, str(default)))) * 60
    except ValueError:
        return default * 60


def _capacity_failures(issue):
    """현재 제출물의 자리 부족 실패 — ([실패 에이전트], 지금 재시도할 실패 또는 None).

    재시도할 실패는 마지막 발령의 가장 최근 러너 보고여야 하고, 그 리뷰어가 아직 현재
    리뷰어이거나 점유가 비어 있어야 한다. 발령 한 번은 점유(tt-server 요청 마커) → /dispatch
    → probe 마커 순서로 기록되고, 실패 보고는 probe 마커보다 먼저 접수될 수 있다. 그래서
    발령의 시작은 probe 마커가 아니라 그 앞의 점유다. 실패 뒤 점유만 있고 아직 리뷰어가
    있으면 누가 이어받은 것이므로 손대지 않고, 점유가 풀렸으면(전달 실패) 다시 시도한다."""
    key = marker(issue, "tt-review")
    agents = []
    latest = before_claim = None  # before_claim: 마지막 점유 전에 끝난 실패
    started = claimed = False
    for c in issue.get("comments") or []:
        author, body = str(c.get("author") or ""), c.get("body") or ""
        if author == "tt-server" and body.startswith(key):
            started = claimed = True
            latest, before_claim = None, latest or before_claim
        elif author == "probe" and body.startswith(key):
            if not claimed:
                latest = None
            started, claimed, before_claim = True, False, None
        elif started and author.startswith("runner@"):
            m = _CAPACITY_RE.match(body)
            latest = {**m.groupdict(), "ts": c.get("ts") or ""} if m else None
            before_claim = None
            if m:
                agents.append(m["agent"])
    if not issue.get("reviewer"):
        latest = latest or before_claim
    if latest and issue.get("reviewer") not in (None, "", latest["agent"]):
        latest = None
    return agents, latest


def _plan_capacity_retry(core, issue, agents, busy, now, rmap, fallback, failed, latest):
    """자리 부족 재발령 대상 — (리뷰어 또는 None, 아직 기다리는 중인가).

    첫 실패는 같은 리뷰어도 된다. 두 번째부터는 실패한 계열을 뺀 리뷰어를 먼저 고르고,
    없으면 더 기다렸다가 같은 계열로 보낸다. busy에는 이 카드의 점유를 넣지 않는다."""
    try:
        waited = (datetime.fromisoformat(now)
                  - datetime.fromisoformat(latest["ts"])).total_seconds()
    except (ValueError, TypeError):
        return None, True
    if waited < _env_minutes(core, "TT_CAPACITY_RETRY_MIN", 3):
        return None, True
    # 자격 검사는 끝난 리뷰의 점유를 해제한 것으로 본다(ME5W와 같다).
    free = {**issue, "lease_by": "", "lease_expires": ""}

    def ok(name):
        return bool(name) and core.policy.review_eligible(free, now=now, agent=name)[0]

    if len(failed) >= 2:
        families = {core.agent_family(a) for a in failed} - {None}
        same = set(failed) | {a["name"] for a in agents
                              if core.agent_family(a.get("name")) in families}
        other = _pick(core, issue, agents, set(busy) | same, rmap, fallback)
        if ok(other):
            return other, False
        if waited < _env_minutes(core, "TT_CAPACITY_RETRY_SAME_FAMILY_MIN", 10):
            return None, True
    name = core._resolve_agent(latest["agent"], agents)
    own = core._impl_family(issue.get("assignee"))
    if (name and name not in set(busy) | set(issue.get("unreachable_agents") or ())
            and not (own and core.agent_family(name) == own) and ok(name)):
        return name, False
    target = _pick(core, issue, agents, set(busy), rmap, fallback)
    return (target if ok(target) else None), False


def _stalled_notice(issue, common):
    notice = marker(issue, "tt-review-stalled")
    if marked(issue, notice):
        return []
    return [{**common, "action": "tt-review-stalled", "marker": notice}]


def _pick(core, issue, agents, busy, rmap, fallback):
    """리뷰어 선정 — 이 카드에서 최근 전달 실패한 리뷰어는 피한다(P4A5 F1).

    전달 실패한 리뷰어를 다시 고르면 hook이 살아날 때까지 점유 만료마다 같은
    실패를 반복한다(ES7D 01:40~07:42, 7회). 폴백 체인의 다음 후보로 넘긴다.
    피할 후보를 빼면 아무도 없을 때는 기존 동작(바쁘지 않은 후보 재시도)으로
    돌아간다 — 전원 일시 장애에도 교착하지 않고 TPRQ backoff·실패 통보 경로가 산다.
    unreachable_agents는 snapshot이 [auto review] 실패 + 쿨다운 창으로 한정한다."""
    busy = set(busy or ())
    avoid = busy | set(issue.get("unreachable_agents") or ())
    target = core.pick_reviewer(issue.get("assignee"), agents, avoid, rmap or {}, fallback)
    if target is None and avoid != busy:
        target = core.pick_reviewer(issue.get("assignee"), agents, busy, rmap or {}, fallback)
    return target


def _kept_reviewer(core, issue, agents, busy, now):
    """8DEP — 같은 회차 재제출로 유지된 직전 리뷰어. 새 제출물의 첫 리뷰는 그에게 먼저.

    등록·활성(스냅샷 해석 가능)·한가함·이 카드에서 최근 전달 실패 아님·리뷰 자격을
    모두 만족할 때만. 아니면 None — 라우팅(_pick)이 고른다."""
    kept = issue.get("reviewer")
    if not kept:
        return None
    name = core._resolve_agent(kept, agents)
    avoid = set(busy or ()) | set(issue.get("unreachable_agents") or ())
    if not name or name in avoid:
        return None
    if not core.policy.review_eligible(issue, now=now, agent=name)[0]:
        return None
    return name


def _same_family_review(core, issue):
    reviewer = issue.get("reviewer")
    return bool(reviewer and core._impl_family(issue.get("assignee"))
                and core.agent_family(reviewer) == core._impl_family(issue.get("assignee")))


def plan(core, issue, agents, busy, now, delivery_context=None, linked=False,
         discovered=None, patch_ids=None, rmap=None, fallback=None, busy_elsewhere=None):
    """No gh dependency. Only the stored submission and its TT verdict authorize done."""
    token = subject(issue)
    common = {"issue": issue["id"], "subject": token, "agent": "probe"}
    decision = verdict(issue)
    target = requirement(issue, linked)
    # SRJY(M5283M00-SRJY): 보고에 delivery를 명시하지 않았고 조인되는 open PR이
    # 정확히 1개면(run_once가 관측·검사해 전달), 그 PR을 산출물로 연결한다.
    # 명시적 delivery(report/local/pr)는 절대 덮지 않는다.
    if discovered and not (issue.get("completion_report") or {}).get("delivery"):
        target = discovered
    delivery_problem = readiness(target, delivery_context, patch_ids)
    if delivery_problem:
        # Keep the existing CI-fix delegation for a bound, unchanged open PR.
        # A failed check is repairable work, not permission to finish locally.
        observed = delivery_context or {}
        told = target["mode"] == "pr" and ci_fail_told(issue, target.get("number"), target.get("head_sha"))
        if (target["mode"] == "pr" and not told and observed.get("state") == "OPEN"
                and not observed.get("isDraft") and not issue.get("busy_agents")
                and all(target.get(k) == observed.get(k) for k in TARGET_KEYS)
                and any(c.get("state") == "FAILURE" for c in observed.get("checks") or [])
                and core.os.getenv("TT_CI_FIX_AGENT", "kanban-adapter")):
            key = marker(issue, "tt-ci-fix")
            if not ci_fix_done(issue, key, target["number"], target["head_sha"]):
                return [{**common, "action": "ci-fix", "pr": target["number"],
                         "repo": target["repo"], "head_sha": target["head_sha"],
                         "marker": key, "delivery": target,
                         "checks_failed": [c.get("name") or "?" for c in observed["checks"]
                                           if c.get("state") == "FAILURE"]}]
        if delivery_problem == CI_HOLDS["failed"] and (told or ci_fail_noted(issue)):
            return []  # AHN9 — [CI:fail]이 이미 알렸다. 보류 코멘트도 담당자를 깨우므로 겹쳐 쓰지 않는다
        tag = hashlib.sha256(delivery_problem.encode()).hexdigest()[:12]
        key = marker(issue, f"tt-delivery-hold-{tag}")
        if marked(issue, key):
            return []
        return [{**common, "action": "tt-delivery-note", "marker": key, "reason": delivery_problem}]
    # Same-family exclusion also applies to manually claimed TT reviews.
    if _same_family_review(core, issue):
        return []
    if decision == "approve":
        return [{**common, "action": "tt-deliver" if target["mode"] == "pr" else "tt-verify",
                 "reason": "current TT submission approved",
                 **({"delivery": target, "patch_ids": dict(patch_ids or {})}
                    if target["mode"] == "pr" else {})}]
    if issue.get("busy_agents"):
        return []
    if decision == "request-changes":
        key = marker(issue, "tt-review-fix")
        if marked(issue, key):
            return []
        executor = core._resolve_executor(issue.get("assignee"), agents)
        if not executor or executor in core.NON_EXECUTORS or executor in busy:
            return []
        # 90Y9(M58SPVD8-90Y9) — 리뷰 반복(request-changes 누적)은 경계 확장의 정상
        # 진행: 스킵하지 않고 경고 가설+hermes 위임을 execute에서 1건 남긴다(2회차부터).
        # 카드 전체의 review-fix 발령 수 — subject가 바뀌어도 반복은 이어진다.
        # 진전 없는 같은 동작 반복(draft_merge_loop 등)만 §6 dedup으로 소음 억제.
        rounds = sum(1 for c in issue.get("comments") or []
                     if c.get("author") == "probe"
                     and (c.get("body") or "").startswith("[tt-review-fix "))
        act = {**common, "action": "tt-review-fix", "agent": executor, "marker": key}
        if rounds:
            act["warn"], act["warn_count"] = True, rounds + 1
        return [act]
    key = marker(issue, "tt-review")
    previous = [c for c in issue.get("comments") or []
                if c.get("author") == "probe" and (c.get("body") or "").startswith(key)]
    if previous:
        # M59BE4HD-ME5W — STALL-kill fast-path: 러너가 죽음을 기록한 리뷰 라운드는
        # 1시간 경과·리스 만료를 기다리지 않는다. 유예 경과 후 직전 리뷰어를
        # 회피해 재발령하고, execute가 점유를 해제한 뒤 claim한다.
        dead = _stalled_reviewer(issue)
        # D4GF — 자리 부족으로 끝난 리뷰는 짧게 기다렸다 다시 보낸다. 상한은 여기서 먼저
        # 본다: 아래 STALL-kill 경로는 횟수를 세지 않으므로, 자리 부족이 섞인 제출물은
        # 그 경로로도 상한을 넘기지 않는다.
        failed, latest = _capacity_failures(issue)
        if failed and len(previous) > CAPACITY_MAX_RETRIES and (latest or dead):
            return _stalled_notice(issue, common)
        if latest:
            target, waiting = _plan_capacity_retry(
                core, issue, agents, busy if busy_elsewhere is None else busy_elsewhere,
                now, rmap, fallback, failed, latest)
            if target:
                return [{**common, "action": "tt-review", "agent": target, "marker": key,
                         "retry": len(previous), "release_lease": latest["agent"],
                         "capacity_dispatch": latest["dispatch"]}]
            if waiting:
                return []
        if dead:
            dead_name, killed_at = dead
            try:
                waited = (datetime.fromisoformat(now)
                          - datetime.fromisoformat(killed_at)).total_seconds()
            except (ValueError, TypeError, KeyError):
                waited = 0.0
            if waited >= _stall_grace_sec(core):
                target = _pick(core, issue, agents, set(busy or ()) | {dead_name},
                               rmap, fallback)
                if target:
                    # 자격 검사는 죽은 리뷰어 점유를 해제한 것으로 본다 — 그 외
                    # 검사(교차리뷰·계약·상태)는 그대로 적용된다.
                    probe_issue = dict(issue)
                    probe_issue["lease_by"] = ""
                    probe_issue["lease_expires"] = ""
                    if core.policy.review_eligible(probe_issue, now=now, agent=target)[0]:
                        return [{**common, "action": "tt-review", "agent": target,
                                 "marker": key, "retry": len(previous),
                                 "release_lease": dead_name}]
        # Bounded retry after a dead reviewer; no new head/PR is needed for local work.
        try:
            elapsed = (datetime.fromisoformat(now) - datetime.fromisoformat(previous[-1]["ts"])).total_seconds()
        except (ValueError, TypeError, KeyError):
            return []
        if elapsed < 3600 or (issue.get("lease_expires") or "") > now:
            return []
        if len(previous) >= 2:
            return _stalled_notice(issue, common)
    target = None if previous else _kept_reviewer(core, issue, agents, busy, now)
    target = target or _pick(core, issue, agents, busy, rmap, fallback)
    if not target:
        return []
    if not core.policy.review_eligible(issue, now=now, agent=target)[0]:
        return []
    return [{**common, "action": "tt-review", "agent": target, "marker": key,
             "retry": len(previous)}]


def _exec_delivery_note(core, url, act, cur):
    if not marked(cur, act["marker"]):
        core.api(url, f"/issues/{act['issue']}/comments", "POST", {
            "author": "probe", "body": f"{act['marker']} {act['reason']}",
        })


def _exec_review_stalled(core, url, act, cur):
    if verdict(cur) is None and not marked(cur, act["marker"]):
        core.api(url, f"/issues/{act['issue']}/comments", "POST", {
            "author": "probe", "body": f"{act['marker']} 리뷰 재시도 후 무판정 — 리뷰어 인수계 필요",
        })


def _same_pr(spec, target):
    """repo는 대소문자를 가리지 않는다 — GitHub에서 같은 저장소다."""
    return (spec.get("mode") == "pr" and spec.get("provider") == target["provider"]
            and spec.get("number") == target["number"]
            and (spec.get("repo") or "").lower() == target["repo"].lower())


NO_TARGET = "보고에 PR과 커밋이 적혀 있지 않음(delivery를 적어 다시 제출)"


def _target_problem(issue, target, observed):
    """카드의 승인이 이 PR의 현재 head에 대한 것이면 None.

    보고의 delivery만 근거로 쓴다 — review_subject에 들어 있어 승인과 함께 고정된다. 자동
    연결(SRJY)은 승인이 어느 head에 대한 것인지 남지 않고, rebase의 patch-id 재사용은 현재
    head의 승인이 아니므로 묶음에서는 둘 다 인정하지 않는다."""
    spec = (issue.get("completion_report") or {}).get("delivery") or {}
    if spec.get("mode") != "pr":
        return NO_TARGET if not spec else "보고가 PR이 아닌 산출물을 가리킴"
    if not _same_pr(spec, target):
        return f"보고가 다른 PR을 가리킴({spec['repo']} {spec['number']}번)"
    if spec["head_sha"] != observed.get("head_sha") or spec["base"] != observed.get("base"):
        return f"보고의 커밋이나 base가 PR과 다름({spec['head_sha'][:8]})"
    return None


def _bundle_status(core, issue, target, observed):
    """함께 묶인 카드가 이 PR의 현재 head로 승인됐으면 None, 아니면 기다리는 이유."""
    if issue["archived"]:
        return f"완료되지 않은 채 보관됨({issue['state']})"
    if issue["state"] != "review":
        return f"제출 전 또는 중단({issue['state']})"
    if not eligible(issue):
        return "유효한 완료 보고 없음"
    decision = verdict(issue)
    if decision == "request-changes":
        return "반려"
    problem = _target_problem(issue, target, observed)
    if problem:
        return problem
    if decision != "approve":
        return "판정 전"
    if _same_family_review(core, issue):
        return "승인한 리뷰어가 구현자와 같은 계열"
    return None


def _card_rows(core, url, query=""):
    """카드 ID → review_subject. 보관된 카드도 완료가 아니므로 포함한다(목록 기본값은 제외).

    쪽을 넘기는 사이 앞쪽 카드가 목록에서 빠지면 뒤쪽 카드가 이미 읽은 자리로 당겨져 빠진다.
    그래서 다음 쪽을 직전 쪽의 마지막 카드부터 겹쳐 읽는다. 그 카드가 제자리에 있으면 뒤의
    카드는 모두 같은 응답에 들어 있다. 아니면 목록이 바뀐 것이므로 이번 주기는 보류한다."""
    out, offset, last = {}, 0, None
    while True:
        page = core.api(url, f"/issues?{query}archived=all&limit=1000&offset={offset}")
        if not isinstance(page, list):
            raise ValueError("카드 목록 응답이 불완전함 — 병합 보류")
        if last is not None and (not page or page[0]["id"] != last):
            raise ValueError("카드 목록이 읽는 사이 바뀜 — 병합 보류")
        out.update((row["id"], row["review_subject"]) for row in page)
        if not page:
            return out
        if last is not None and len(page) == 1:  # 겹친 카드 말고는 남은 것이 없다
            if len(out) == 1 and core.api(url, f"/issues?{query}archived=all&limit=1000&offset=1"):
                raise ValueError("카드 목록을 한 장씩만 받아 끝을 알 수 없음 — 병합 보류")
            return out
        offset += len(page) - 1
        last = page[-1]["id"]


def _checked(issue, iid):
    """판정에 쓸 수 있는 온전한 카드 상세만 돌려준다. 아니면 예외로 병합을 막는다.

    review_subject는 서버가 보고 전체로 계산한 해시다. 받은 내용으로 다시 계산해 맞춰 보면
    보고 안쪽의 항목 하나만 빠져도 드러난다. 판정 코멘트와 라벨은 해시 밖이라 따로 본다."""
    whole = (issue["id"] == iid and issue["state"] and subject(issue) == issue["review_subject"]
             and isinstance(issue["labels"], list)  # V1HQ — 못 읽은 라벨을 '고위험 아님'으로 보지 않는다
             and all(isinstance(label, str) for label in issue["labels"])
             and {"archived", "reviewer", "completion_report"} <= issue.keys()
             and all(isinstance(c.get(k), str) for c in issue["comments"]
                     for k in ("author", "body", "ts")))
    if not whole:
        raise ValueError(f"{iid} 카드 응답이 불완전함 — 병합 보류")
    return issue


def _bundle_view(core, url, act, target, observed):
    """MB4S5SAC-0420 — 병합 판정에 쓰는 카드를 모두 한 번씩 읽는다.

    (시작 카드, {카드: (version, 막는 이유, 고위험 여부)})를 돌려준다. 끝난 카드의 고위험 여부는
    None이다. 시작 카드가 더는 승인 상태가 아니면 (None, {}). 묶인 카드는 PR 제목의 카드 ID, 보고가 이 PR을 가리키는 review 카드, 브랜치
    이름으로 자동 연결되는 review 카드다(#772는 보고가, 제목에서 빠진 카드는 제목이 놓친다).
    done·cancelled는 막지 않지만, 확인하는 사이 다시 열릴 수 있어 결과에는 남긴다.

    TT 어디에도 없는 제목 ID(404)만 무시한다. 그 밖의 조회 실패나 불완전한 응답은 예외로
    올려 이번 주기의 병합을 막는다."""
    if not all(isinstance(observed.get(k), str) for k in ("title", "branch")):
        raise ValueError("PR 제목이나 브랜치를 읽지 못함 — 병합 보류")
    mine = act["issue"]
    titled = set(title_card_ids(observed["title"]))
    branch = title_card_ids(observed["branch"])
    review = _card_rows(core, url, "state=review&")
    view, shared = {}, False
    for other in sorted((titled | review.keys()) - {mine}):
        try:
            issue = _checked(core.api(url, f"/issues/{other}"), other)
        except urllib.error.HTTPError as e:
            if e.code == 404 and other not in review and other not in _card_rows(core, url):
                continue
            raise
        if other in review and issue["review_subject"] != review[other]:
            raise ValueError(f"{other} 카드가 읽는 사이 바뀜 — 병합 보류")
        spec = (issue["completion_report"] or {}).get("delivery") or {}
        if other in titled or _same_pr(spec, target) or (other in branch and not spec):
            finished = issue["state"] in ("done", "cancelled")
            shared = shared or not finished
            view[other] = (issue["version"], None, None) if finished else (
                issue["version"], _bundle_status(core, issue, target, observed),
                core.policy.is_high_risk(issue))
    start = _approved_now(core, url, act)
    if start is None:
        return None, {}
    # 시작 카드도 같은 기준이다. 기다릴 다른 카드가 없으면 기존 단일 카드 규칙을 따른다.
    view[mine] = (start["version"], _target_problem(start, target, observed) if shared else None,
                  core.policy.is_high_risk(start))
    return start, view


def _note_hold(core, url, issue, kind, text):
    """병합 대기 코멘트 — 마지막 대기 코멘트와 내용이 같으면 다시 쓰지 않는다.

    두 종류를 함께 본다. 사람에게 병합을 요청한 뒤 카드가 반려되면, 전에 쓴 것과 같은 내용이라도
    다시 알려야 마지막 코멘트가 지금 상태를 말한다."""
    key = marker(issue, kind)
    last = next((c["body"] for c in reversed(issue["comments"]) if c["author"] == "probe"
                 and c["body"].startswith(("[tt-bundle-hold-", "[tt-high-risk-hold"))), "")
    if not last.startswith(key):
        core.api(url, f"/issues/{issue['id']}/comments", "POST",
                 {"author": "probe", "body": f"{key} {text}"})


def _tag(content):
    return hashlib.sha256(repr(content).encode()).hexdigest()[:12]


def _note_bundle_hold(core, url, issue, waiting, risky):
    """승인되지 않은 카드를 기다린다. 고위험 카드가 있어도 아직 사람 병합을 요청하지 않는다."""
    after = (f"모두 이 PR의 현재 커밋으로 승인되면 고위험(risk:*) 라벨 카드({', '.join(risky)})가 있어 "
             "사람에게 병합을 요청한다. 그 전에는 병합하지 않는다. " if risky else
             "모두 이 PR의 현재 커밋으로 승인되면 자동으로 병합한다. ")
    _note_hold(core, url, issue, f"tt-bundle-hold-{_tag((waiting, risky) if risky else waiting)}",
               "여러 카드가 묶인 PR이라, 아래 카드가 풀릴 때까지 병합을 기다린다.\n"
               + "\n".join(f"- {card}: {why}" for card, why in waiting)
               + f"\n\n{after}"
                 "커밋이 다른 카드는 현재 커밋으로 다시 제출해 리뷰받는다. "
                 "참고로만 적은 카드라면 PR 제목에서 그 ID를 빼면 기다리지 않는다. "
                 "보고가 이 PR을 가리키는 카드는 제목에서 빼도 기다린다.")


def _note_high_risk_hold(core, url, issue, cards, risky):
    """FHH8·V1HQ — 함께 병합될 카드가 모두 승인됐고 그중 고위험 카드가 있어 사람의 병합을 기다린다.

    사람이 GitHub에서 직접 병합하면 다음 사이클의 MERGED 관측으로 카드마다 완결된다."""
    if cards == [issue["id"]]:  # 카드가 하나뿐인 PR은 전과 같은 안내
        _note_hold(core, url, issue, "tt-high-risk-hold",
                   "고위험(risk:*) 라벨 — probe 자동병합 휴면, 사람 병합 승인 대기")
        return
    _note_hold(core, url, issue, f"tt-high-risk-hold-{_tag((cards, risky))}",
               "고위험(risk:*) 라벨 카드가 묶인 PR — probe 자동병합 휴면, 사람 병합 승인 대기\n"
               f"- 고위험 라벨: {', '.join(risky)}\n"
               f"- 함께 병합되는 카드: {', '.join(cards)}\n\n"
               "카드는 모두 이 PR의 현재 커밋으로 승인됐다. 사람이 GitHub에서 병합하면 카드마다 병합 "
               "기록과 함께 done이 된다. 고위험 라벨을 떼면 자동으로 병합한다.")


def _approved_now(core, url, act):
    """지금 읽은 카드가 계획한 제출물 그대로 승인돼 있으면 그 카드, 아니면 None."""
    fresh = _checked(core.api(url, f"/issues/{act['issue']}"), act["issue"])
    if not eligible(fresh) or subject(fresh) != act["subject"] or verdict(fresh) != "approve" \
            or _same_family_review(core, fresh):
        return None
    return fresh


def _exec_verify_or_deliver(core, url, act, cur):
    """tt-verify/tt-deliver — 승인 판정만 verify한다. tt-deliver는 병합을 먼저 한다."""
    iid = act["issue"]
    if verdict(cur) != "approve":
        return
    target = act.get("delivery") or requirement(cur)
    receipt = None
    if act["action"] == "tt-deliver":
        if target["mode"] != "pr":
            return
        observed = providers.inspect_delivery(target, core.gh_json)
        pids = act.get("patch_ids") or {}  # SRJY — decide가 모은 patch-id 재사용
        if readiness(target, observed, pids):
            return
        # Fresh TT approval before the external write, then provider head CAS.
        fresh = _approved_now(core, url, act)
        if fresh is None:
            return
        if observed["state"] == "OPEN":
            # 0420 — 차례로 읽는 동안 앞서 읽은 것이 바뀔 수 있다. PR과 카드를 모두 두 번 읽어
            # 결과가 같을 때만 병합하거나 사람에게 병합을 요청한다. 그러면 첫 번째를 다 읽은
            # 순간에 조건이 모두 맞았다.
            first = None
            for _ in range(2):
                if first is not None:
                    observed = providers.inspect_delivery(target, core.gh_json)
                    if readiness(target, observed, pids) or observed["state"] != "OPEN":
                        return
                fresh, view = _bundle_view(core, url, act, target, observed)
                if fresh is None:
                    return
                waiting = sorted((card, why) for card, (_, why, _) in view.items() if why)
                risky = sorted(card for card, (_, _, high) in view.items() if high)
                if waiting:
                    _note_bundle_hold(core, url, fresh, waiting, risky)
                    return
                if first is not None and view != first:
                    raise ValueError("확인하는 사이 묶인 카드가 바뀜 — 병합 보류")
                first = view
            if risky:
                _note_high_risk_hold(core, url, fresh, sorted(
                    card for card, (_, _, high) in view.items() if high is not None), risky)
                return
            providers.merge_delivery(target, core.gh_exec, head=observed.get("head_sha"))
            observed = providers.inspect_delivery(target, core.gh_json)
        if observed.get("state") != "MERGED" or readiness(target, observed, pids):
            return  # queued/failed merge is not delivery evidence
        receipt = {k: observed[k] for k in (*TARGET_KEYS, "merge_commit", "merged_at")}
        cur = core.api(url, f"/issues/{iid}")
        if not eligible(cur) or subject(cur) != act["subject"] or verdict(cur) != "approve":
            return
    elif target["mode"] not in ("report", "local"):
        return
    core.api(url, f"/issues/{iid}/verify", "POST", {
        "verifier": "probe", "completion_report": cur["completion_report"],
        "review_subject": act["subject"], "expected_version": cur["version"],
        **({"delivery_receipt": receipt} if receipt else {}),
        # SRJY — 자동 연결 병합: 보고에 delivery가 없으므로 병합 대상을 증거로 제시
        **({"delivery": target} if receipt and target.get("mode") == "pr" else {}),
        **({"patch_ids": [{"repo": k[0], "sha": k[1], "patch_id": v}
                          for k, v in (act.get("patch_ids") or {}).items()]}
           if receipt and act.get("patch_ids") else {}),
    })


def _review_repo(core, url, cur):
    """리뷰 지시문 위치 표기용 저장소(AXXW) — 카드 마커 → 부모 카드 → PR 제출물.

    report 모드 제출물의 delivery에는 위치가 없다(실측 #666: 리뷰어가 $HOME 전체
    find로 들어가 26분+ 무음 → STALL → TIMEOUT kill). 순서: 카드 첫 줄
    `repo: owner/name` 마커(card_repo 라벨 폴백 포함) → 부모 카드 마커 →
    completion_report.delivery.repo(PR 제출물). 어느 경로든 프로브 틱이 죽지
    않게 부모 페치 실패는 흡수한다(agy RC1 — api는 url+path를 직접 조립한다)."""
    repo = core.card_repo(cur)
    if not repo and cur.get("parent_id"):
        try:
            parent = core.api(url, "/issues/%s" % cur["parent_id"])
        except Exception:
            parent = None
        if isinstance(parent, dict):
            repo = core.card_repo(parent)
    if not repo:
        _d = ((cur.get("completion_report") or {}).get("delivery") or {})
        if isinstance(_d, dict) and _d.get("repo"):
            repo = _d["repo"]
    return repo or None


# 4EN8: 반려 사유 분류 — verdicts.rejection_labels가 이 줄을 우선 판독한다
REASON_HINT = "request-changes면 셋째 줄에 '사유: <분류,...>'를 쓴다 — 분류: head(보고·PR head 불일치) conflict(base 충돌) access(위치·접근 불가) evidence(증거·실행 기록) acceptance(완료 기준) security migration contract(문서·계약) test correctness(구현 결함) style. "


def _review_dispatch_message(act, target, repo=None):
    """tt-review 지시문 — 리뷰어 점유 후 발송 본문."""
    if repo:
        loc = (f"제출물/카드의 저장소는 {repo}다. 체크아웃은 ~/Work/<저장소명> 또는 "
               "~/Work/reviews/<카드>-a<회차>-<sha8> 컨벤션을 먼저 확인하고, "
               "$HOME 전체 find·탐색은 금지한다. 위치를 못 찾으면 승인 대신 "
               "request-changes로 '위치 불명'을 보고하라. ")
    else:
        loc = ("저장소 미지정 — 카드 본문/코멘트에서 확인하라. "
               "$HOME 전체 find·탐색은 금지한다. ")
    return (
        f"[auto review] TT 카드 {act['issue']}, 제출물 {act['subject']}, 재시도={act.get('retry', 0)}. "
        + loc +
        f"리뷰어 점유 완료(agent={target}). GET /issues/{act['issue']}의 completion_report와 "
        "acceptance를 읽고 보고가 가리키는 커밋/문서/로컬 산출물 및 실행 증거를 독립 검증하라. "
        "GitHub/Gitea PR은 있으면 보조 자료로 사용한다. 자료 접근 불가를 승인으로 간주하지 말라. "
        "delivery.mode=pr이면 보고의 head_sha와 실제 PR head가 같아야 한다. "
        "다른 head를 검사했다면 승인 대신 보고 재제출을 요구하라. 승인 후 probe가 병합을 확인한다. "
        "구현 코드는 수정하지 않는다. 판정 정본은 TT 카드 코멘트이며 PR 코멘트는 선택적 미러다. "
        f"author={target}, 첫 줄 'review: approve' 또는 'review: request-changes', "
        f"둘째 줄은 정확히 '{act['subject']}'. "
        + REASON_HINT +
        "근거와 검증 한계를 덧붙이고 종료하라."
    )


def _fix_dispatch_extras(core, url, cur, act):
    """tt-review-fix 지시문 부속 — 369Y 반복 구조화 + RPXH 전환 권장."""
    iid = act["issue"]
    extras = []
    # 369Y(M5283JJH-369Y): 반복 지적 구조화 + 3회 반려 premise 재검토 강제
    _secs = core._correct_loop_sections(cur)
    if _secs:
        extras.append("\n\n".join(_secs))
        _att = cur.get("execution_attempt") or 0
        act["loop_notes"] = [
            ("[correct-loop premise a%s]" % _att if "premise 재검토" in s
             else "[correct-loop structure a%s]" % _att, s)
            for s in _secs]
        # RPXH(M53PBDWJ-RPXH): 3회+ 반려는 상태로 남긴다 — best-effort 기록,
        # 실패해도 dispatch는 계속(지시문 섹션이 1차 방어).
        if any("premise 재검토" in s for s in _secs):
            try:
                core.api(url, f"/issues/{iid}", "PATCH", {"premise_rework": True})
            except Exception:
                pass
    # RPXH — 카드 간 반복 유형 전환 권장(실패·미배포 서버는 조용히 생략)
    _cs = core._conversion_section(core._rejection_summary(url), cur)
    if _cs:
        extras.append(_cs)
    return extras


def _fix_dispatch_message(core, url, cur, act):
    """tt-review-fix 지시문 — 반려 수정 재제출 지시."""
    iid = act["issue"]
    message = (
        f"[review-fix] TT 카드 {iid}, 제출물 {act['subject']} request-changes. "
        "TT 카드의 리뷰 지적을 수정하고 검증한 뒤 같은 회차에서 "
        f"tt submit {iid} --report report.json 으로 재제출하라. "
        "리뷰에 재현(명령·시험·입력)이 있으면 고치기 전과 후에 조건을 바꾸지 말고 그대로 실행해 "
        "두 결과를 verification.evidence에 넣어라. "
        "실행할 수 없으면 그 이유와 대체 검증을 limitations에 적어라. "
        "지적된 곳만 고치지 말고 같은 잘못이 있는 다른 곳을 찾아 함께 고치고, "
        "어떻게 찾았는지 보고에 적어라. "
        "카드의 '하지 않는 것'은 고치지 않고 위치만 보고하라. "
        "새 review_subject가 발급되므로 이전 승인은 재사용되지 않는다. "
        "PR은 선택적 보조 수단이며 저장소별 절차를 따른다. 제출 후 기다리지 말고 종료하라."
    )
    for extra in _fix_dispatch_extras(core, url, cur, act):
        message = message + "\n\n" + extra
    return message


def _claim_review_target(core, url, act, cur):
    """tt-review — 사망 리뷰어 점유 해제(ME5W) 후 claim. 실패 시 None.

    ME5W: reviewer 반납이 조건부 lease 해제(R5)다. 해제 실패 시 예외 상승으로
    발령 없음 — 다음 사이클이 재시도한다. claim-review는 응답 work_contract를
    리뷰 계약으로 교체한다; 서버 산출 subject는 여전히 구현자를 가리킨다."""
    iid = act["issue"]
    target = act["agent"]
    dead = act.get("release_lease")
    if dead and cur.get("reviewer") == dead:
        core.api(url, f"/issues/{iid}", "PATCH",
                 {"reviewer": "", "expected_version": cur["version"]})
        cur = core.api(url, f"/issues/{iid}")
        if not eligible(cur) or subject(cur) != act["subject"] or verdict(cur) is not None:
            return None
    claim = core.api(url, f"/issues/{iid}/claim-review",
                     "POST", {"agent": target, "hours": 1})  # 리뷰 리스 단축(기본 2h→1h)
    if claim.get("review_subject") != act["subject"]:
        return None
    return cur


def _release_review_claim(core, url, iid, target):
    """전달 실패한 리뷰어의 점유 해제 — 그 리뷰어가 아직 점유 중일 때만(조건부)."""
    try:
        cur = core.api(url, f"/issues/{iid}")
        if cur.get("reviewer") == target:
            core.api(url, f"/issues/{iid}", "PATCH",
                     {"reviewer": "", "expected_version": cur["version"]})
    except Exception:
        pass  # 해제 실패는 기존 동작(lease 만료)으로 수렴 — 발령 사이클을 깨지 않는다


def _exec_review_or_fix(core, url, act, cur, decision):
    """tt-review/tt-review-fix 발령 — 대상 가드 후 claim·dispatch·마커."""
    iid = act["issue"]
    kind = act["action"]
    target_spec = requirement(cur)
    if target_spec["mode"] == "unbound-pr":
        return
    if target_spec["mode"] == "pr" and readiness(target_spec, providers.inspect_delivery(target_spec, core.gh_json)):
        return
    if kind == "tt-review":
        previous = [c for c in cur.get("comments") or [] if c.get("author") == "probe"
                    and (c.get("body") or "").startswith(act["marker"])]
        if len(previous) != act.get("retry", 0):
            return
        if act.get("capacity_dispatch"):
            # D4GF — 계획 뒤에 누가 점유했거나 다른 실행 결과가 올라왔으면 보내지 않는다.
            latest = _capacity_failures(cur)[1]
            if not latest or latest["dispatch"] != act["capacity_dispatch"]:
                return
    if kind == "tt-review-fix" and (decision != "request-changes" or marked(cur, act["marker"])):
        return
    dispatches = core.api(url, f"/issues/{iid}/dispatches") or []
    if any(core._occupies_card(d, cur.get("execution_attempt")) for d in dispatches):
        return
    target = act["agent"]
    if kind == "tt-review":
        cur = _claim_review_target(core, url, act, cur)
        if cur is None:
            return
        message = _review_dispatch_message(act, target, repo=_review_repo(core, url, cur))
    else:
        # 8DEP 리뷰 16744: 수정 발령이 reviewer를 지우면 같은 회차 재제출 뒤 직전 리뷰어의
        # 새 subject 판정이 바인딩되지 않는다(verify 409). 수정 대기 중 중복 발령은
        # fix 마커가, 지난 판정 재사용은 review_subject 바인딩이 막는다.
        message = _fix_dispatch_message(core, url, cur, act)
    # Re-read at the dispatch boundary, not just at the planning boundary.
    fresh = core.api(url, f"/issues/{iid}")
    if not eligible(fresh) or subject(fresh) != act["subject"]:
        return
    if act.get("capacity_dispatch"):
        # D4GF — 기다리는 사이 판정이나 손 재발령이 잦다(실측 3건 모두). 발령 직전에 한 번 더 본다.
        if verdict(fresh) is not None or any(
                core._occupies_card(d, fresh.get("execution_attempt"))
                for d in core.api(url, f"/issues/{iid}/dispatches") or []):
            return
    payload = {
        "agent": target, "message": message,
    }
    if kind == "tt-review":
        payload.update(work_contract=core.REVIEW_CONTRACT, fresh=True)
    try:
        delivered = core.api(url, f"/issues/{iid}/dispatch", "POST", payload)
    except Exception:
        # 발령 API 자체 실패(409/500/타임아웃)도 전달 실패와 같이 점유를 푼다.
        if kind == "tt-review":
            _release_review_claim(core, url, iid, target)
        raise
    if (delivered or {}).get("status") in ("error", "deferred"):
        # 31RN: deferred(수신기 사람 제어 보류)도 미전달 — 마커 없이 다음 사이클에 같은
        # 발령을 다시 POST하고, 서버가 retry_after 전에는 기수락으로 막는다.
        # no success marker. P4A5 F1 — 리뷰 점유(claim-review lease 1h)를 즉시 푼다:
        # 남겨 두면 폴백 리뷰어가 review_occupied로 막히고, 만료 뒤 같은 리뷰어를
        # 다시 고른다. 다음 사이클은 unreachable_agents로 이 리뷰어를 건너뛴다.
        if kind == "tt-review":
            _release_review_claim(core, url, iid, target)
        return
    core.api(url, f"/issues/{iid}/comments", "POST", {
        "author": "probe", "body": f"{act['marker']} reviewer={target}",
    })
    if kind == "tt-review-fix" and act.get("warn"):
        # 90Y9 — 리뷰 반복 경고 가설 1건 + hermes 위임(스킵 없음, fire-and-forget).
        core.review_repeat_warn(url, iid, act.get("warn_count") or 0)
    # 369Y — 루프 신호를 카드에 기록(dedup: 같은 키는 회차당 1회). 발령 실패 시 미기록.
    for _key, _sec in act.get("loop_notes") or []:
        if not marked(cur, _key):
            core.api(url, f"/issues/{iid}/comments", "POST", {
                "author": "probe", "body": f"{_key} {_sec[:300]}"})


def execute(core, url, act):
    """Re-read before effects; /verify rechecks subject+verdict inside its transaction."""
    iid = act["issue"]
    cur = core.api(url, f"/issues/{iid}")
    if not eligible(cur) or subject(cur) != act["subject"]:
        return
    kind = act["action"]
    if kind == "tt-delivery-note":
        return _exec_delivery_note(core, url, act, cur)
    if kind == "tt-review-stalled":
        return _exec_review_stalled(core, url, act, cur)
    if kind in ("tt-verify", "tt-deliver"):
        return _exec_verify_or_deliver(core, url, act, cur)
    decision = verdict(cur)
    if kind == "tt-review" and decision is not None:
        return
    return _exec_review_or_fix(core, url, act, cur, decision)
