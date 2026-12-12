"""JWM2(M9KZSA69-JWM2): 보류(deferred) 재전달 중 수신기 busy 503이면 error 대신 보류 유지.

사건(HBEB #1764, 2026-12-12): human-in-control 보류 3회가 정상 재전달된 뒤 04:10
재전달에서 어댑터가 {"error":"claude busy"} 503 → status=error. error 행은 probe가
다시 보내지 않아 지시가 조용히 멈췄다. 보류 중 busy는 짧은 기한으로 보류를 유지하고,
누적 상한을 넘으면 그때 error·⚠로 확정한다. 첫 전달의 busy는 기존 실패 그대로.
"""
from datetime import datetime

import service
from conftest import Hook
from test_31rn_human_hold import MSG, _held, _row, _server_comments, _set, _ts


def _redeliver_due(client, did):
    _set(client, did, retry_after=_ts(-1))
    return client.post("/dispatches/deferred/redeliver").json()


def test_보류_재전달_중_busy는_짧은_기한으로_보류를_유지한다(client, hook_server):
    issue, d = _held(client, hook_server)
    Hook.mode = "busy"
    out = _redeliver_due(client, d["id"])
    assert out == {"redelivered": [{"id": d["id"], "issue_id": issue["id"], "status": "deferred"}]}
    row = _row(client, d["id"])
    assert row["status"] == "deferred"
    assert row["fail_count"] == 0 and row["last_fail_at"] is None
    assert row["busy_holds"] == 1
    ra = datetime.fromisoformat(row["retry_after"])
    left = (ra - datetime.now().astimezone()).total_seconds()
    assert service.BUSY_RETRY_S - 10 <= left <= service.BUSY_RETRY_S + 5
    bodies = _server_comments(client, issue["id"])
    assert len(bodies) == 1 and bodies[0].startswith("⏸")        # 첫 보류 댓글만, ⚠ 없음


def test_busy_보류_뒤_수신기가_비면_전달되고_카운터가_풀린다(client, hook_server):
    issue, d = _held(client, hook_server)
    Hook.mode = "busy"
    _redeliver_due(client, d["id"])
    Hook.mode = "ok"
    out = _redeliver_due(client, d["id"])
    assert out["redelivered"][0]["status"] == "ok"
    row = _row(client, d["id"])
    assert row["status"] == "ok" and row["busy_holds"] == 0 and row["retry_after"] is None


def test_busy_보류가_상한을_넘으면_error와_경고로_확정한다(client, hook_server):
    issue, d = _held(client, hook_server)
    Hook.mode = "busy"
    for i in range(service.BUSY_HOLD_MAX):
        assert _redeliver_due(client, d["id"])["redelivered"][0]["status"] == "deferred", i
    assert _row(client, d["id"])["busy_holds"] == service.BUSY_HOLD_MAX
    out = _redeliver_due(client, d["id"])                          # 상한 초과
    assert out["redelivered"][0]["status"] == "error"
    row = _row(client, d["id"])
    assert row["status"] == "error" and row["fail_count"] == 1 and row["retry_after"] is None
    bodies = _server_comments(client, issue["id"])
    assert bodies[0].startswith("⏸") and bodies[-1].startswith("⚠") and len(bodies) == 2
    assert str(service.BUSY_HOLD_MAX) in bodies[-1]                 # 왜 확정됐는지 남긴다


def test_첫_전달의_busy는_기존대로_error다(client, hook_server):
    from conftest import mk
    client.post("/agents", json={"name": "demo", "base_url": hook_server})
    issue = mk(client, title="busy first")
    Hook.mode = "busy"
    d = client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()
    assert d["status"] == "error"
    row = _row(client, d["id"])
    assert row["fail_count"] == 1 and (row["busy_holds"] or 0) == 0


def test_busy_보류도_낡은_지시면_폐기한다(client, hook_server):
    """31RN DEFERRABLE_SQL 그대로 — 발령 뒤 카드 상태가 바뀌었으면 보류로 남기지 않는다."""
    issue, d = _held(client, hook_server)
    import sqlite3
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.execute("UPDATE dispatches SET issue_state='review' WHERE id=?", (d["id"],))  # 실제 카드 상태와 다름
    con.commit(); con.close()
    Hook.mode = "busy"
    _set(client, d["id"], retry_after=_ts(-1))
    client.post("/dispatches/deferred/redeliver")
    assert _row(client, d["id"])["status"] == "superseded"


def test_human_보류는_busy_카운터를_올리지_않는다(client, hook_server):
    issue, d = _held(client, hook_server)
    Hook.mode, Hook.until = "human", _ts(600)
    assert _redeliver_due(client, d["id"])["redelivered"][0]["status"] == "deferred"
    assert (_row(client, d["id"])["busy_holds"] or 0) == 0


def test_17558_기존_실패_이력이_있어도_busy_상한_초과는_경고를_남긴다(client, hook_server):
    """리뷰 17558: 최초 500(fail_count=1) → 재전달 중 사람 제어 보류(fail_count 유지) →
    busy 상한 → 초과 시점에 fail_n이 1이 아니어도 상한 사유를 담은 ⚠가 한 번 남아야 한다."""
    from conftest import mk
    client.post("/agents", json={"name": "demo", "base_url": hook_server})
    issue = mk(client, title="fail then hold then busy")
    Hook.mode = "fail"
    d = client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()
    assert d["status"] == "error" and _row(client, d["id"])["fail_count"] == 1
    _set(client, d["id"], last_fail_at="2000-01-01T00:00:00+0000")   # backoff 경과
    Hook.mode, Hook.until = "human", _ts(1800)
    assert client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()["status"] == "deferred"
    assert _row(client, d["id"])["fail_count"] == 1
    Hook.mode = "busy"
    for i in range(service.BUSY_HOLD_MAX):
        assert _redeliver_due(client, d["id"])["redelivered"][0]["status"] == "deferred", i
    before = _server_comments(client, issue["id"])
    assert _redeliver_due(client, d["id"])["redelivered"][0]["status"] == "error"
    after = _server_comments(client, issue["id"])
    assert len(after) == len(before) + 1, after                      # 정확히 한 건 추가
    assert after[-1].startswith("⚠") and str(service.BUSY_HOLD_MAX) in after[-1]
    # 같은 error 행의 이후 일반 재시도는 상한 경고를 다시 남기지 않는다
    _set(client, d["id"], last_fail_at="2000-01-01T00:00:00+0000")
    client.post(f"/issues/{issue['id']}/dispatch", json=MSG)
    again = _server_comments(client, issue["id"])
    assert sum(str(service.BUSY_HOLD_MAX) in b and "busy" in b for b in again) == 1
