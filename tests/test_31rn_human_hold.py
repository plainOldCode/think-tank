"""31RN(M9JTYQ75-31RN): 수신기 사람 제어 503을 dispatch 실패 대신 보류로.

사건(MRZ5 #1754, 2026-12-12): claude 어댑터가 사람 입력 중이라 503
{"error":"human-in-control","until":…}을 돌려줬는데 서버가 일반 실패로 보고
error·⚠ 댓글을 남겼다. 보류(deferred)로 두고 until 뒤 재전달, 그 사이 카드가
움직이면 superseded로 닫는다. "claude busy" 503은 기존 실패·backoff 그대로.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import probe.core as core
import service
from conftest import mk, Hook

MSG = {"agent": "demo", "message": "리뷰 지적 수정"}


def _ts(delta_s):
    return (datetime.now().astimezone() + timedelta(seconds=delta_s)).strftime(
        "%Y-%m-%dT%H:%M:%S%z")


def _row(client, did):
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM dispatches WHERE id=?", (did,)).fetchone()
    con.close()
    return row


def _set(client, did, **cols):
    con = sqlite3.connect(client.app.state.ctx.db_path)
    sets = ", ".join(f"{k}=?" for k in cols)
    con.execute(f"UPDATE dispatches SET {sets} WHERE id=?", (*cols.values(), did))
    con.commit()
    con.close()


def _server_comments(client, iid):
    return [c["body"] for c in client.get(f"/issues/{iid}").json()["comments"]
            if c["author"] == "tt-server" and "hook dispatch" in c["body"]]


def _held(client, hook_server, until_s=1800):
    client.post("/agents", json={"name": "demo", "base_url": hook_server})
    issue = mk(client, title="사람 제어 보류")
    Hook.mode, Hook.until = "human", _ts(until_s)
    d = client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()
    return issue, d


def test_사람_제어_503은_보류가_되고_실패로_세지_않는다(client, hook_server):
    issue, d = _held(client, hook_server)
    assert d["status"] == "deferred"
    row = _row(client, d["id"])
    assert row["retry_after"] == Hook.until
    assert row["fail_count"] == 0 and row["last_fail_at"] is None
    bodies = _server_comments(client, issue["id"])
    assert len(bodies) == 1 and bodies[0].startswith("⏸") and "실패 아님" in bodies[0]
    assert Hook.until[11:16] in bodies[0]
    ag = next(a for a in client.get("/agents").json() if a["name"] == "demo")
    assert ag["last_err"] == ""


def test_until_전_재발령은_웹훅을_치지_않는다(client, hook_server):
    issue, d = _held(client, hook_server)
    Hook.received.clear()
    Hook.mode = "ok"
    r = client.post(f"/issues/{issue['id']}/dispatch", json=MSG)
    assert r.status_code == 200 and r.json()["status"] == "deferred"
    assert Hook.received == []


def test_until_경과후_재발령은_전달되고_보류가_풀린다(client, hook_server):
    issue, d = _held(client, hook_server)
    _set(client, d["id"], retry_after=_ts(-1))
    Hook.received.clear()
    Hook.mode = "ok"
    r = client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()
    assert r["id"] == d["id"] and r["status"] == "ok"
    assert len(Hook.received) == 1
    assert _row(client, d["id"])["retry_after"] is None


def test_보류가_연장돼도_보류_댓글은_한_건이다(client, hook_server):
    issue, d = _held(client, hook_server)
    _set(client, d["id"], retry_after=_ts(-1))
    Hook.until = _ts(3600)
    r = client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()
    assert r["status"] == "deferred" and _row(client, d["id"])["retry_after"] == Hook.until
    assert len(_server_comments(client, issue["id"])) == 1


def test_보류_중_카드_상태가_바뀌면_superseded로_닫힌다(client, hook_server):
    issue, d = _held(client, hook_server)
    r = client.patch(f"/issues/{issue['id']}", json={"state": "in_progress"})
    assert r.status_code == 200, r.text
    assert _row(client, d["id"])["status"] == "superseded"
    # 닫힌 행은 until 뒤에도 되살아나지 않는다 — 같은 본문을 다시 보내면 상태가 바뀐
    # 카드에 대한 새 지시이므로 새 행으로 기록된다.
    _set(client, d["id"], retry_after=_ts(-1))
    Hook.mode = "ok"
    r = client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()
    assert r["id"] != d["id"]
    assert _row(client, d["id"])["status"] == "superseded"


def test_보류_대상이_직접_제출하면_그_에이전트_보류분만_닫힌다(client, hook_server):
    issue, d = _held(client, hook_server)
    client.post("/agents", json={"name": "other", "base_url": hook_server})
    o = client.post(f"/issues/{issue['id']}/dispatch",
                    json={"agent": "other", "message": "다른 지시"}).json()
    assert o["status"] == "deferred"
    with client.app.state.ctx.con() as c:
        service.finish_submit_dispatches(c, issue["id"], "demo")
        c.commit()
    assert _row(client, d["id"])["status"] == "superseded"
    assert _row(client, o["id"])["status"] == "deferred"


def test_작업_중_503은_기존_실패_처리를_유지한다(client, hook_server):
    client.post("/agents", json={"name": "demo", "base_url": hook_server})
    issue = mk(client, title="busy")
    Hook.mode = "busy"
    d = client.post(f"/issues/{issue['id']}/dispatch", json=MSG).json()
    assert d["status"] == "error"
    row = _row(client, d["id"])
    assert row["fail_count"] == 1 and row["retry_after"] is None
    bodies = _server_comments(client, issue["id"])
    assert len(bodies) == 1 and bodies[0].startswith("⚠")


def test_until_없거나_과도하면_기본값과_상한으로_자른다(client, hook_server):
    issue, d = _held(client, hook_server, until_s=10 * 86400)
    ra = datetime.fromisoformat(_row(client, d["id"])["retry_after"])
    left = (ra - datetime.now().astimezone()).total_seconds()
    assert service.HUMAN_HOLD_MAX_S - 5 <= left <= service.HUMAN_HOLD_MAX_S

    issue2 = mk(client, title="until 없음")
    Hook.until = ""
    d2 = client.post(f"/issues/{issue2['id']}/dispatch", json=MSG).json()
    ra = datetime.fromisoformat(_row(client, d2["id"])["retry_after"])
    left = (ra - datetime.now().astimezone()).total_seconds()
    assert service.HUMAN_HOLD_DEFAULT_S - 5 <= left <= service.HUMAN_HOLD_DEFAULT_S


def test_보류_중인_리뷰어는_until_전까지_unreachable이다():
    now = datetime.now(timezone.utc)
    rows = [
        {"agent": "codex", "status": "deferred", "message": core.REVIEW_DISPATCH_PREFIX + " x",
         "retry_after": (now + timedelta(minutes=10)).isoformat()},
        {"agent": "claude", "status": "deferred", "message": core.REVIEW_DISPATCH_PREFIX + " y",
         "retry_after": (now - timedelta(minutes=1)).isoformat()},
        {"agent": "worker", "status": "deferred", "message": "[review-fix] z",
         "retry_after": (now + timedelta(minutes=10)).isoformat()},
    ]
    assert core._unreachable_reviewers(rows, now) == ["codex"]


# ── 리뷰 17256 반영 ─────────────────────────────────────────────────────────

def test_P1_재발령_없이도_until_뒤_서버가_자동_재전달한다(client, hook_server):
    """수동 dispatch 보류분 — 발령자가 다시 POST하지 않는다. probe 사이클의 sweep이 보낸다."""
    issue, d = _held(client, hook_server)
    # 기한 전: sweep은 아무것도 보내지 않는다
    Hook.received.clear()
    Hook.mode = "ok"
    assert client.post("/dispatches/deferred/redeliver").json() == {"redelivered": []}
    assert Hook.received == []
    # 기한 뒤: 같은 행·같은 본문으로 전달
    _set(client, d["id"], retry_after=_ts(-1))
    out = client.post("/dispatches/deferred/redeliver").json()
    assert out == {"redelivered": [{"id": d["id"], "issue_id": issue["id"], "status": "ok"}]}
    assert len(Hook.received) == 1
    assert Hook.received[0][1]["dispatch_id"] == d["id"]
    assert Hook.received[0][1]["message"].startswith(MSG["message"])
    assert _row(client, d["id"])["status"] == "ok"
    # 다시 돌려도 이중 전달 없음
    assert client.post("/dispatches/deferred/redeliver").json() == {"redelivered": []}
    assert len(Hook.received) == 1


def test_P1_probe_사이클이_sweep을_호출한다(client, hook_server, monkeypatch):
    issue, d = _held(client, hook_server)
    _set(client, d["id"], retry_after=_ts(-1))
    Hook.received.clear()
    Hook.mode = "ok"

    def api(url, path, method="GET", body=None):
        r = client.request(method, path, json=body)
        assert r.status_code < 400, r.text
        return r.json()
    monkeypatch.setattr(core, "api", api)
    out = core.redeliver_deferred("http://tt")
    assert out["redelivered"][0]["status"] == "ok" and len(Hook.received) == 1


def test_P1_sweep은_리뷰_발령과_종료_카드_행을_전달하지_않는다(client, hook_server):
    client.post("/agents", json={"name": "demo", "base_url": hook_server})
    issue = mk(client, title="리뷰·종료")
    Hook.mode, Hook.until = "human", _ts(1800)
    rv = client.post(f"/issues/{issue['id']}/dispatch",
                     json={"agent": "demo", "message": core.REVIEW_DISPATCH_PREFIX + " 리뷰"}).json()
    issue2 = mk(client, title="곧 종료")
    d2 = client.post(f"/issues/{issue2['id']}/dispatch", json=MSG).json()
    assert rv["status"] == d2["status"] == "deferred"
    _set(client, rv["id"], retry_after=_ts(-1))
    _set(client, d2["id"], retry_after=_ts(-1))
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.execute("UPDATE issues SET archived=1 WHERE id=?", (issue2["id"],))
    con.commit()
    con.close()
    Hook.received.clear()
    Hook.mode = "ok"
    assert client.post("/dispatches/deferred/redeliver").json() == {"redelivered": []}
    assert Hook.received == []
    assert _row(client, rv["id"])["status"] == "deferred"      # probe가 리뷰 계약으로 재발령
    assert _row(client, d2["id"])["status"] == "superseded"


def _human_503_after(client, action):
    """전달 도중 action을 실행한 뒤 사람 제어 503을 돌려주는 가짜 deliver."""
    import io
    import json as _json
    import urllib.error

    def deliver(url, secret, payload):
        action()
        body = _json.dumps({"error": "human-in-control", "until": _ts(1800)}).encode()
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(body))
    return deliver


def test_P2_전달_중_상태가_바뀌어_닫힌_보류는_늦은_503이_되살리지_않는다(client, hook_server,
                                                                monkeypatch):
    issue, d = _held(client, hook_server)
    _set(client, d["id"], retry_after=_ts(-1))
    before = len(_server_comments(client, issue["id"]))

    def change_state():
        with client.app.state.ctx.con() as c:
            service.bump(c, issue["id"], {"state": "in_progress"})
    monkeypatch.setattr(service, "deliver", _human_503_after(client, change_state))
    out = client.post("/dispatches/deferred/redeliver").json()
    assert out["redelivered"][0]["status"] == "superseded"
    row = _row(client, d["id"])
    assert row["status"] == "superseded" and row["retry_after"] is None
    assert len(_server_comments(client, issue["id"])) == before   # 보류 댓글 추가 없음


def test_P2_전달_중_닫힌_행은_늦은_실패도_error로_되살리지_않는다(client, hook_server, monkeypatch):
    issue, d = _held(client, hook_server)
    _set(client, d["id"], retry_after=_ts(-1))

    def deliver(url, secret, payload):
        with client.app.state.ctx.con() as c:
            service.close_deferred_dispatches(c, issue["id"], "test")
            c.commit()
        raise ConnectionRefusedError("refused")
    monkeypatch.setattr(service, "deliver", deliver)
    client.post("/dispatches/deferred/redeliver")
    row = _row(client, d["id"])
    assert row["status"] == "superseded" and row["fail_count"] == 0
