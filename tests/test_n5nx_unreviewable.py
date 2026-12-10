"""M9FTYWFE-N5NX (QF89 P0) — 리뷰 불가 제출(result≠passed 등)이 주인 없이 남지 않게.

운영 실측(10/09~12/10 이벤트): 비성공 제출 38건. 서버는 review로 옮기고 DONE_GATE 안내
코멘트만 남긴다. probe는 eligible(passed·현재 회차·현재 계약)만 리뷰를 발령하고, 정체 규칙
7종도 같은 조건으로 건너뛰어 아무도 알림을 받지 않았다 — 6건이 60분 넘게(최대 246분)
사람/hermes가 우연히 볼 때까지 방치됐다. 규칙 submission-not-reviewable이 이를 감지·알린다.
"""
import pytest

from conftest import mk
from test_dksh_stalls import assert_lifecycle_detect, assert_resolved, sweep, _stall_comments

RULE = "submission-not-reviewable"


@pytest.fixture(autouse=True)
def _no_grace(monkeypatch):
    for k in ("SUBMISSION_NOT_REVIEWABLE", "REVIEW_NOT_ISSUED"):
        monkeypatch.setenv(f"TT_STALL_GRACE_{k}", "0")


def _claimed(client, title="work"):
    issue = mk(client, title=title)
    return client.post(f"/issues/{issue['id']}/claim", json={"agent": "worker"}).json()


def _report(issue, result, **over):
    proof = {
        "contract_version": issue["work_contract"]["version"],
        "attempt": issue["execution_attempt"], "method": "planned", "result": result,
        "design": {"criteria": "c", "verification": "v"},
        "implementation": {"summary": "s", "commands": "c"},
        "verification": {"commands": "test", "evidence": "1 passed" if result == "passed" else "1 failed"},
    }
    proof.update(over)
    return proof


def _submit(client, issue, result, **over):
    r = client.patch(f"/issues/{issue['id']}",
                     json={"state": "done", "completion_report": _report(issue, result, **over)})
    assert r.status_code == 200, r.text
    got = client.get(f"/issues/{issue['id']}").json()
    assert got["state"] == "review"
    return got


@pytest.mark.parametrize("result", ["failed", "inconclusive"])
def test_비성공_제출을_감지하고_재제출로_해소(client, result):
    issue = _submit(client, _claimed(client), result)
    key = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part=f"tt submit {issue['id']}")
    body = _stall_comments(client, issue["id"])[0]["body"]
    assert f"result={result}" in body
    assert f"tt edit {issue['id']} --state todo" in body      # 재작업 경로
    assert f"tt verify {issue['id']} --human" in body         # 사람 판정 경로
    # 같은 회차 재제출(passed) → 리뷰 대상이 되면 해소
    _submit(client, issue, "passed")
    assert_resolved(client, issue["id"], key)


def test_재작업_todo로_해소(client):
    issue = _submit(client, _claimed(client), "failed")
    key = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part="--state todo")
    r = client.patch(f"/issues/{issue['id']}", json={"state": "todo"})
    assert r.status_code == 200, r.text
    assert_resolved(client, issue["id"], key)


def test_사람_판정으로_해소(client):
    issue = _submit(client, _claimed(client), "inconclusive")
    key = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part="--human")
    r = client.post(f"/issues/{issue['id']}/verify",
                    json={"verifier": "human@laptop", "human": True, "evidence": "사람 확인"})
    assert r.status_code == 200, r.text
    assert_resolved(client, issue["id"], key)


def test_유예_안에서는_감지하지_않는다(client, monkeypatch):
    monkeypatch.setenv("TT_STALL_GRACE_SUBMISSION_NOT_REVIEWABLE", "15")
    issue = _submit(client, _claimed(client), "failed")
    out = sweep(client)
    assert not [k for k in out["detected"] if k.startswith(f"{RULE}:")]


def test_기본_유예는_15분(monkeypatch):
    import stalls
    monkeypatch.delenv("TT_STALL_GRACE_SUBMISSION_NOT_REVIEWABLE", raising=False)
    assert stalls.grace_min(stalls.RULES_BY_ID[RULE]) == 15


def test_리뷰_대상인_제출에는_울리지_않는다(client):
    issue = _submit(client, _claimed(client), "passed")
    out = sweep(client)
    assert not [k for k in out["detected"] if k.startswith(f"{RULE}:")]


def test_재제출마다_다른_정체로_본다(client):
    # 같은 회차에서 failed → failed 재제출: 제출물이 바뀌면 새 정체(이전 것은 해소)
    claimed = _claimed(client)
    issue = _submit(client, claimed, "failed")
    k1 = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part="tt submit")
    _submit(client, claimed, "failed", verification={"commands": "test2", "evidence": "2 failed"})
    out = sweep(client)
    assert k1 in out["resolved"]
    assert [k for k in out["detected"] if k.startswith(f"{RULE}:{issue['id']}:")]


# ---------- 리뷰 반려(16739) 회귀 ----------

import time  # noqa: E402

from conftest import Hook  # noqa: E402


def _stall_row(client, iid, rule=RULE):
    rows = [s for s in client.get("/stalls").json()["items"]
            if s["issue_id"] == iid and s["rule"] == rule]
    return rows[0] if rows else None


def _settle(client, iid, pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        row = _stall_row(client, iid)
        if pred(row):
            return row
        time.sleep(0.05)
    return _stall_row(client, iid)


def _pending_stall_events(client):
    # notify 워커가 이벤트를 다 처리할 때까지(전송 시도 완료) 기다린다
    import sqlite3
    db = client.app.state.db_path
    t0 = time.time()
    while time.time() - t0 < 5:
        con = sqlite3.connect(db)
        n = con.execute("SELECT COUNT(*) FROM events WHERE kind='stall.detected' "
                        "AND notified<>1").fetchone()[0]
        con.close()
        if not n:
            return
        time.sleep(0.05)
    raise AssertionError("stall 이벤트 미처리")


def test_같은_회차_재실패_정체는_수신기_복구_후_한_번_전달된다(client, hook_server):
    issue = _claimed(client)
    _submit(client, issue, "failed")
    sweep(client)
    client.post(f"/issues/{issue['id']}/comments", json={"author": "worker", "body": "고치는 중"})
    _submit(client, issue, "failed", implementation={"summary": "s2", "commands": "c2"})
    sweep(client)                                    # 새 제출물 키로 정체 1건 — 수신기 없음
    _pending_stall_events(client)
    row = _stall_row(client, issue["id"])
    assert row and not row["notified_at"]
    client.post("/agents", json={"name": "hermes", "base_url": hook_server,
                                 "receive_mode": "hook", "notify_hook": True})
    Hook.received.clear()
    sweep(client)                                    # 수신기 복구 → 미전달 건 재전송
    row = _settle(client, issue["id"], lambda r: r and r["notified_at"])
    assert row["notified_at"]
    got = [p for h, p in Hook.received if p.get("kind") == "stall" and p.get("rule") == RULE]
    assert len(got) == 1 and got[0]["stall_key"] == row["key"]
    Hook.received.clear()
    for _ in range(3):
        sweep(client)                                # 한 번만 — 전달 후 재전송 없음
    time.sleep(0.5)
    assert not [p for h, p in Hook.received if p.get("kind") == "stall"]


def test_수신기가_실패하면_재시도_간격_뒤에만_다시_보낸다(client, hook_server, monkeypatch):
    client.post("/agents", json={"name": "hermes", "base_url": hook_server,
                                 "receive_mode": "hook", "notify_hook": True})
    Hook.mode = "fail"
    issue = _submit(client, _claimed(client), "failed")
    sweep(client)
    _pending_stall_events(client)
    assert not _stall_row(client, issue["id"])["notified_at"]
    n0 = len(Hook.received)
    sweep(client)                                    # 간격(기본 10분) 안 — 재전송 없음
    _pending_stall_events(client)
    assert len(Hook.received) == n0
    monkeypatch.setenv("TT_STALL_NOTIFY_RETRY_MIN", "0")
    Hook.mode = "ok"
    sweep(client)
    assert _settle(client, issue["id"], lambda r: r and r["notified_at"])["notified_at"]


# probe 경로 — 독려(evidence-rejected)는 회차 단위, 정체는 제출물 단위

from probe import core as probe_core  # noqa: E402
from test_jxys import TS_NOW, TS_OLD, issue as _snap_issue, snap as _snap  # noqa: E402

_GATE = "done 증거 없음 또는 실패/미확정 보고 — 현재 회차의 성공 결과가 필요합니다."
_NOTE = {"author": "probe", "id": 11, "ts": TS_OLD, "body": "[evidence-rejected a1] 재제출 요청"}


def _card(*extra):
    cs = [{"author": "tt-server", "id": 10, "ts": TS_OLD, "body": _GATE}, _NOTE, *extra]
    return _snap_issue(state="review", comments=cs)


def _nh(card):
    return [a for a in probe_core.decide(_snap([card])) if a["action"] == "needs-human"]


def test_probe_첫_실패는_독려_후_무응답이면_needs_human이다():
    assert _nh(_card())


def test_probe_독려_후_작업자_활동만_있으면_승격하지_않는다():
    assert not _nh(_card({"author": "codex", "id": 12, "ts": "2026-10-11T09:00:00+0900",
                          "body": "고치는 중"}))


def test_probe_같은_회차_재실패는_그_시점부터_타이머를_다시_잰다():
    t_re = "2026-10-11T09:30:00+0900"                 # 재실패 7시간 뒤 = TS_NOW
    card = _card({"author": "codex", "id": 12, "ts": "2026-10-11T09:00:00+0900", "body": "고치는 중"},
                 {"author": "codex", "id": 13, "ts": t_re, "body": "재제출"},
                 {"author": "tt-server", "id": 14, "ts": t_re, "body": _GATE})
    nh = _nh(card)
    assert nh and "evidence_rejected" in nh[0]["note"]
    # 재실패 뒤 활동이 있으면 여전히 대기
    card2 = _card(*card["comments"][2:], {"author": "codex", "id": 15,
                                          "ts": "2026-10-11T16:00:00+0900", "body": "다시 보는 중"})
    assert not _nh(card2)
