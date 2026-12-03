"""P4A5(M8XTTW89-P4A5): 릴레이 지연 수정 — 리뷰 흐름이 사람/hermes 개입 없이 이어지게.

운영 데이터(11-24~12-03 done 100장)에서 submit→done p90 72분·최대 690분을 만든
네 원인을 재현한다.
  F1 리뷰어 hook 전달 실패 시 점유가 1시간 남고, 만료 후 같은 리뷰어를 다시 고른다(ES7D).
  F2 같은 회차 재제출 후 지난 리뷰 발령 행이 running으로 남아 재리뷰를 막는다(1JF9·W0C9).
  F3 판정자 이름에 @host가 붙으면 판정으로 인식하지 않는다(3CKC·9NV6·21S5).
  F4 판정이 나와도 리뷰어 lease가 1시간 남아 다른 카드 리뷰가 밀린다(355F).
"""
import sqlite3

import probe.core as core
from probe.cards import _occupies_card
from review_subject import verdict
from test_tt_lifecycle import approve, snap, submitted


def _db(client):
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.row_factory = sqlite3.Row
    return con


def _review_row(client, issue, agent, *, run_state="running", status="ok"):
    """probe의 tt-review 발령 행(러너가 종료 보고를 하지 않은 상주 세션)을 만든다."""
    con = _db(client)
    cur = con.execute(
        "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, "
        "started_at, attempt) VALUES (?,?,?,?,?,?,datetime('now'),datetime('now'),?)",
        (issue["id"], agent, "probe",
         f"[auto review] TT 카드 {issue['id']}, 제출물 {issue['review_subject']}, 재시도=0.",
         status, run_state, issue["execution_attempt"]))
    con.commit()
    did = cur.lastrowid
    con.close()
    return did


def _row(client, did):
    con = _db(client)
    row = dict(con.execute("SELECT * FROM dispatches WHERE id=?", (did,)).fetchone())
    con.close()
    return row


def _resubmit(client, issue):
    r = client.patch(f"/issues/{issue['id']}", json={
        "state": "done", "completion_report": issue["completion_report"]})
    assert r.status_code == 200, r.text
    return client.get(f"/issues/{issue['id']}").json()


def _api(client, deliver):
    def api(url, path, method="GET", body=None):
        if path.endswith("/dispatch"):
            return deliver(body)
        r = client.request(method, path, json=body)
        assert r.status_code < 400, r.text
        return r.json()
    return api


# ── F1 ──────────────────────────────────────────────────────────────────────

def test_f1_전달_실패하면_리뷰_점유를_즉시_푼다(client, monkeypatch):
    issue = submitted(client)
    act = core.decide(snap(issue))[0]
    assert act["action"] == "tt-review" and act["agent"] == "codex"
    monkeypatch.setattr(core, "api", _api(client, lambda b: {"status": "error",
                                                            "detail": "Connection refused"}))
    core.execute("http://tt", act)
    cur = client.get(f"/issues/{issue['id']}").json()
    assert cur["state"] == "review"
    assert not cur["reviewer"]           # 1시간 점유가 남지 않는다
    assert not cur["lease_by"]
    assert not any(c["author"] == "probe" for c in cur["comments"])  # 성공 마커 없음(기존 계약)


def test_f1_전달_실패한_리뷰어는_다음_사이클에_건너뛰고_폴백을_고른다(client):
    issue = submitted(client)
    issue["unreachable_agents"] = ["codex"]
    s = snap(issue)
    s["agents"].append({"name": "cursor-review", "enabled": True,
                        "base_url": "http://y/hook", "receive_mode": "hook"})
    acts = core.decide(s)
    assert [a["action"] for a in acts] == ["tt-review"]
    assert acts[0]["agent"] == "cursor-review"


def test_f1_스냅샷이_전달_실패_행을_unreachable로_집계한다(client, monkeypatch):
    issue = submitted(client)
    did = _review_row(client, issue, "codex", run_state="", status="error")
    assert _row(client, did)["status"] == "error"
    monkeypatch.setattr(core, "api", _api(client, lambda b: {"status": "ok"}))
    got = next(i for i in core.snapshot("http://tt")["issues"] if i["id"] == issue["id"])
    assert got["unreachable_agents"] == ["codex"]


# ── F2 ──────────────────────────────────────────────────────────────────────

def test_f2_재제출하면_지난_리뷰_발령_행을_닫아_재리뷰가_막히지_않는다(client):
    issue = approve(client, submitted(client), "request-changes")
    did = _review_row(client, issue, "codex")
    assert _occupies_card(_row(client, did), issue["execution_attempt"])

    newer = _resubmit(client, issue)
    row = _row(client, did)
    assert row["run_state"] == "finished"
    assert not _occupies_card(row, newer["execution_attempt"])
    assert newer["review_subject"] != issue["review_subject"]


def test_f2_재제출하면_미전달_리뷰_발령_행도_재전달_대상에서_뺀다(client):
    issue = approve(client, submitted(client), "request-changes")
    did = _review_row(client, issue, "codex", run_state="", status="error")
    _resubmit(client, issue)
    assert _row(client, did)["status"] == "superseded"


def test_f2_리뷰가_아닌_다른_에이전트_행은_유지한다(client):
    issue = approve(client, submitted(client), "request-changes")
    con = _db(client)
    did = con.execute(
        "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, attempt) "
        "VALUES (?,?,?,?,?,?,datetime('now'),?)",
        (issue["id"], "helper", "hermes", "참고 자료 정리", "ok", "running",
         issue["execution_attempt"])).lastrowid
    con.commit()
    con.close()
    _resubmit(client, issue)
    assert _row(client, did)["run_state"] == "running"


# ── F3 ──────────────────────────────────────────────────────────────────────

def test_f3_판정자_이름의_host_접미사를_무시하고_판정으로_인식한다(client):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    client.post(base + "/comments", json={
        "author": "codex@m2maxui-MacStudio",
        "body": f"review: approve\n{issue['review_subject']}\nchecked"})
    cur = client.get(base).json()
    assert verdict(cur) == "approve"
    assert [a["action"] for a in core.decide(snap(cur))] == ["tt-verify"]


def test_f3_구현자의_host_별칭은_판정으로_인정하지_않는다(client):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    client.post(base + "/comments", json={
        "author": "worker@laptop",
        "body": f"review: approve\n{issue['review_subject']}\nself"})
    assert verdict(client.get(base).json()) is None


# ── F4 ──────────────────────────────────────────────────────────────────────

def test_f4_현재_제출물_판정이_오면_리뷰어_lease를_푼다(client):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    assert client.get(base).json()["lease_by"] == "codex"
    client.post(base + "/comments", json={
        "author": "codex", "body": f"review: request-changes\n{issue['review_subject']}\nfix it"})
    cur = client.get(base).json()
    assert cur["lease_by"] == "" and not cur["lease_expires"]
    assert cur["reviewer"] == "codex"          # 판정 바인딩은 유지
    assert verdict(cur) == "request-changes"


def test_f4_판정이_아닌_코멘트나_지난_제출물_판정은_lease를_유지한다(client):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    client.post(base + "/comments", json={"author": "codex", "body": "리뷰 진행 중 메모"})
    client.post(base + "/comments", json={
        "author": "codex", "body": "review: approve\nTT#OTHER@a1/deadbeef\nold"})
    assert client.get(base).json()["lease_by"] == "codex"


# ── 리뷰(agy) 지적 회귀 ──────────────────────────────────────────────────────

def _fail_row(client, issue, agent, *, message=None, minutes_ago=0):
    con = _db(client)
    did = con.execute(
        "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, "
        "attempt, fail_count, last_fail_at) VALUES (?,?,?,?,?,?,datetime('now'),?,1,"
        "datetime('now', ?))",
        (issue["id"], agent, "probe",
         message or f"[auto review] TT 카드 {issue['id']}, 제출물 x, 재시도=0.",
         "error", "", issue["execution_attempt"], f"-{minutes_ago} minutes")).lastrowid
    con.commit()
    con.close()
    return did


def test_r1_리뷰_외_발령_실패나_쿨다운_지난_실패는_unreachable이_아니다(client, monkeypatch):
    issue = submitted(client)
    _fail_row(client, issue, "codex", minutes_ago=45)                # 쿨다운(30분) 경과
    _fail_row(client, issue, "agy", message="참고 자료 정리")           # 리뷰 발령 아님
    _fail_row(client, issue, "cursor-review", minutes_ago=5)         # 최근 리뷰 전달 실패
    monkeypatch.setattr(core, "api", _api(client, lambda b: {"status": "ok"}))
    got = next(i for i in core.snapshot("http://tt")["issues"] if i["id"] == issue["id"])
    assert got["unreachable_agents"] == ["cursor-review"]


def test_r1_후보가_전부_unreachable이면_교착_대신_재시도한다(client):
    issue = submitted(client)
    issue["unreachable_agents"] = ["codex"]          # snap()의 유일한 리뷰어
    acts = core.decide(snap(issue))
    assert [a["action"] for a in acts] == ["tt-review"]
    assert acts[0]["agent"] == "codex"


def test_r1_발령_API_예외에도_리뷰_점유를_푼다(client, monkeypatch):
    issue = submitted(client)
    act = core.decide(snap(issue))[0]

    def boom(body):
        raise RuntimeError("HTTP 500")
    monkeypatch.setattr(core, "api", _api(client, boom))
    try:
        core.execute("http://tt", act)
    except RuntimeError:
        pass
    cur = client.get(f"/issues/{issue['id']}").json()
    assert not cur["reviewer"] and not cur["lease_by"]


def test_r2_상주_리뷰어_request_changes_직후_review_fix가_발령된다(client, monkeypatch):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    did = _review_row(client, issue, "codex")               # 종료 보고 없는 상주 세션
    client.post(base + "/comments", json={
        "author": "codex", "body": f"review: request-changes\n{issue['review_subject']}\nfix"})
    assert _row(client, did)["run_state"] == "finished"
    monkeypatch.setattr(core, "api", _api(client, lambda b: {"status": "ok"}))
    cur = next(i for i in core.snapshot("http://tt")["issues"] if i["id"] == issue["id"])
    assert cur["busy_agents"] == []
    s = snap(cur)
    s["agents"].append({"name": "worker", "enabled": True, "base_url": "http://x/hook",
                        "receive_mode": "hook"})
    assert [a["action"] for a in core.decide(s)] == ["tt-review-fix"]


def test_r2_판정은_다른_리뷰어의_발령_행을_닫지_않는다(client):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    other = _review_row(client, issue, "agy")
    client.post(base + "/comments", json={
        "author": "codex", "body": f"review: approve\n{issue['review_subject']}\nok"})
    assert _row(client, other)["run_state"] == "running"


def test_r3_재제출하면_held_리뷰_발령_행도_닫는다(client):
    issue = approve(client, submitted(client), "request-changes")
    did = _review_row(client, issue, "codex", run_state="held")
    assert _occupies_card(_row(client, did), issue["execution_attempt"])
    _resubmit(client, issue)
    assert _row(client, did)["run_state"] == "finished"


def test_f3_f4_host_접미사_판정도_lease와_발령_행을_정리한다(client):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    did = _review_row(client, issue, "codex")
    client.post(base + "/comments", json={
        "author": "codex@m2max", "body": f"review: approve\n{issue['review_subject']}\nok"})
    cur = client.get(base).json()
    assert cur["lease_by"] == "" and cur["reviewer"] == "codex"
    assert _row(client, did)["run_state"] == "finished"
    assert verdict(cur) == "approve"
