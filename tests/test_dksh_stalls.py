"""DKSH(M8XW3NR8-DKSH): 정체 감지 — 규칙 7종(+N5NX submission-not-reviewable) 재현·즉시 알림·중복 억제·해소.

각 규칙마다: 정체 조건 생성 → 한 번의 sweep(= probe 한 주기)으로 stall.detected 이벤트 +
카드 코멘트(진단·권장 명령) → 다시 sweep해도 중복 없음 → 권장 조치로 조건 해소 →
stall.resolved. notify_hook 에이전트에게는 x-tt-command: notify, kind=stall로 전달된다.
"""
import json
import sqlite3
import time

import pytest

import probe.core as core
from conftest import Hook, mk
from test_tt_lifecycle import submitted

ZERO_GRACE = ("REVIEW_NOT_ISSUED", "ZOMBIE_IN_PROGRESS", "STALE_DISPATCH")


@pytest.fixture(autouse=True)
def _no_grace(monkeypatch):
    for k in ZERO_GRACE:
        monkeypatch.setenv(f"TT_STALL_GRACE_{k}", "0")


def _db(client):
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.row_factory = sqlite3.Row
    return con


def _sql(client, q, args=()):
    con = _db(client)
    cur = con.execute(q, args)
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


def sweep(client):
    r = client.post("/stalls/sweep")
    assert r.status_code == 200, r.text
    return r.json()


def _events(client, kind, iid):
    con = _db(client)
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM events WHERE kind=? AND entity_id=? ORDER BY seq", (kind, iid))]
    con.close()
    return [{**r, "payload": json.loads(r["payload"])} for r in rows]


def _stall_comments(client, iid):
    cs = client.get(f"/issues/{iid}").json()["comments"]
    return [c for c in cs if c["author"] == "tt-server" and c["body"].startswith("[stall:")]


def assert_lifecycle_detect(client, iid, rule, *, cmd_part):
    """감지 1회 + 이벤트 + 코멘트(권장 명령 포함) + 재sweep 중복 없음."""
    out = sweep(client)
    keys = [k for k in out["detected"] if k.startswith(f"{rule}:{iid}:")]
    assert len(keys) == 1, out
    ev = _events(client, "stall.detected", iid)
    assert [e["payload"]["rule"] for e in ev] == [rule]
    assert cmd_part in ev[0]["payload"]["text"]
    cm = _stall_comments(client, iid)
    assert len(cm) == 1 and cm[0]["body"].startswith(f"[stall:{rule}]")
    assert "권장:" in cm[0]["body"] and cmd_part in cm[0]["body"]
    again = sweep(client)                                    # 중복 억제
    assert not [k for k in again["detected"] if k.startswith(f"{rule}:{iid}:")]
    assert len(_events(client, "stall.detected", iid)) == 1
    items = [s for s in client.get("/stalls").json()["items"] if s["issue_id"] == iid]
    assert [s["rule"] for s in items] == [rule]
    return keys[0]


def assert_resolved(client, iid, key):
    out = sweep(client)
    assert key in out["resolved"], out
    ev = _events(client, "stall.resolved", iid)
    assert [e["payload"]["key"] for e in ev] == [key]
    assert not [s for s in client.get("/stalls").json()["items"] if s["key"] == key]
    hist = client.get("/stalls", params={"all": "true"}).json()["items"]
    assert any(s["key"] == key and s["resolved_at"] for s in hist)


def _verdict(client, issue, author, word="approve"):
    client.post(f"/issues/{issue['id']}/comments", json={
        "author": author, "body": f"review: {word}\n{issue['review_subject']}\nchecked"})


def _hook_agent(client, name, url="http://unused/hook"):
    r = client.post("/agents", json={"name": name, "base_url": url, "receive_mode": "hook"})
    assert r.status_code in (200, 201), r.text


# ── 규칙 1: verdict-unbound ─────────────────────────────────────────────────

def test_verdict_unbound_감지_권장명령으로_해소(client):
    issue = submitted(client)
    client.post(f"/issues/{issue['id']}/claim-review", json={"agent": "codex"})
    _verdict(client, issue, "cursor-review@local")           # reviewer가 아닌 판정자
    key = assert_lifecycle_detect(client, issue["id"], "verdict-unbound",
                                  cmd_part="TT_AGENT=cursor-review tt claim-review")
    # 권장 명령을 그대로 실행한다: codex가 lease를 잡고 있으므로 해제 → claim-review.
    cmds = [s for s in client.get("/stalls").json()["items"] if s["key"] == key][0]["commands"]
    assert len(cmds) == 2 and "-X PATCH" in cmds[0] and '"reviewer":""' in cmds[0]
    assert client.patch(f"/issues/{issue['id']}", json={"reviewer": ""}).status_code == 200
    r = client.post(f"/issues/{issue['id']}/claim-review", json={"agent": "cursor-review"})
    assert r.status_code == 200, r.text                       # 409 없이 바인딩
    assert_resolved(client, issue["id"], key)


def test_verdict_unbound_점유가_없으면_claim_review_하나만_권한다(client):
    issue = submitted(client)
    _verdict(client, issue, "cursor-review@local")
    sweep(client)
    cmds = client.get("/stalls").json()["items"][0]["commands"]
    assert cmds == [f"TT_AGENT=cursor-review tt claim-review {issue['id']} --hours 1"]


def test_verdict_unbound_구현자_자기판정도_정체로_진단한다(client):
    issue = submitted(client)
    _verdict(client, issue, "worker@laptop")
    out = sweep(client)
    assert any(k.startswith(f"verdict-unbound:{issue['id']}:") for k in out["detected"])
    assert "자기 판정" in _stall_comments(client, issue["id"])[0]["body"]


# ── 규칙 2: reviewer-cleared ───────────────────────────────────────────────

def test_reviewer_cleared_감지_재바인딩으로_해소(client):
    issue = submitted(client)
    base = f"/issues/{issue['id']}"
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    _verdict(client, issue, "codex", "request-changes")
    r = client.patch(base, json={"state": "done",
                                 "completion_report": issue["completion_report"]})
    assert r.status_code == 200
    # 8DEP 이후 같은 회차 재제출은 reviewer를 유지한다 — 다른 경로(수동 해제 등)로
    # 비워진 경우를 재현한다.
    assert client.patch(base, json={"reviewer": ""}).status_code == 200
    newer = client.get(base).json()
    assert not newer["reviewer"]
    _verdict(client, newer, "codex")                        # 직전 리뷰어가 새 제출물에 승인
    key = assert_lifecycle_detect(client, issue["id"], "reviewer-cleared",
                                  cmd_part="TT_AGENT=codex tt claim-review")
    assert client.post(base + "/claim-review", json={"agent": "codex"}).status_code == 200
    assert_resolved(client, issue["id"], key)


# ── 규칙 3: review-not-issued ──────────────────────────────────────────────

def test_review_not_issued_점유_dispatch를_진단하고_닫는_명령을_준다(client):
    issue = submitted(client)
    did = _sql(client,
               "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, "
               "attempt) VALUES (?,?,?,?,?,?,?,?)",
               (issue["id"], "helper", "hermes", "참고 자료", "ok", "running",
                "2026-12-03T10:00:00+0900", issue["execution_attempt"]))
    key = assert_lifecycle_detect(client, issue["id"], "review-not-issued",
                                  cmd_part=f"/dispatches/{did}/progress")
    assert f"#{did} helper running" in _stall_comments(client, issue["id"])[0]["body"]
    assert client.post(f"/issues/{issue['id']}/claim-review",
                       json={"agent": "codex"}).status_code == 200
    assert_resolved(client, issue["id"], key)


def test_review_not_issued_유예_안에서는_감지하지_않는다(client, monkeypatch):
    monkeypatch.setenv("TT_STALL_GRACE_REVIEW_NOT_ISSUED", "5")
    issue = submitted(client)
    assert not [k for k in sweep(client)["detected"] if issue["id"] in k]


# ── 규칙 4: reviewer-unreachable ───────────────────────────────────────────

def test_reviewer_unreachable_폴백_후보를_제시한다(client):
    _hook_agent(client, "codex")
    _hook_agent(client, "agy")
    issue = submitted(client)
    did = _sql(client,
               "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, "
               "attempt, fail_count, last_fail_at, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (issue["id"], "codex", "probe",
                f"[auto review] TT 카드 {issue['id']}, 제출물 {issue['review_subject']}, 재시도=0.",
                "error", "", "2026-12-03T10:00:00+0900", issue["execution_attempt"], 3,
                "2026-12-03T10:05:00+0900", "URLError: Connection refused"))
    key = assert_lifecycle_detect(client, issue["id"], "reviewer-unreachable",
                                  cmd_part="TT_AGENT=agy tt claim-review")
    assert "Connection refused" in _stall_comments(client, issue["id"])[0]["body"]
    _sql(client, "UPDATE dispatches SET status='ok', fail_count=0 WHERE id=?", (did,))
    assert_resolved(client, issue["id"], key)


def _review_fail_row(client, issue, agent, attempt=None, token=None):
    return _sql(client,
                "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, "
                "attempt, fail_count, last_fail_at, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (issue["id"], agent, "probe",
                 f"[auto review] TT 카드 {issue['id']}, 제출물 {token or issue['review_subject']}.",
                 "error", "", "2026-12-03T10:00:00+0900",
                 attempt if attempt is not None else issue["execution_attempt"], 3,
                 "2026-12-03T10:05:00+0900", "URLError: Connection refused"))


def test_reviewer_unreachable_폴백_리뷰어가_리뷰_중이면_정체가_아니다(client):
    _hook_agent(client, "codex")
    _hook_agent(client, "agy")
    issue = submitted(client)
    _review_fail_row(client, issue, "codex")
    assert client.post(f"/issues/{issue['id']}/claim-review",
                       json={"agent": "agy"}).status_code == 200   # P4A5 F1 폴백
    assert not [k for k in sweep(client)["detected"] if issue["id"] in k]


def test_reviewer_unreachable_지난_회차나_지난_제출물_행은_보지_않는다(client):
    _hook_agent(client, "codex")
    issue = submitted(client)
    _review_fail_row(client, issue, "codex", attempt=0)
    _review_fail_row(client, issue, "codex", token=f"TT#{issue['id']}@a1/" + "0" * 64)
    out = sweep(client)
    assert not [k for k in out["detected"] if k.startswith("reviewer-unreachable")]


def test_sweep은_쓰기_트랜잭션을_끝까지_유지한다(client):
    import stalls
    issue = submitted(client)
    _verdict(client, issue, "cursor-review@local")
    con = _db(client)
    con.execute("BEGIN IMMEDIATE")
    seen = []

    class Spy:
        """sweep 도중 매 SQL 호출 시점에 트랜잭션이 살아 있는지 기록한다."""
        def __getattr__(self, name):
            attr = getattr(con, name)
            if name in ("execute", "executescript", "executemany"):
                def wrapped(*a, **k):
                    seen.append((name, con.in_transaction))
                    return attr(*a, **k)
                return wrapped
            return attr
    stalls.sweep(Spy())
    assert seen and all(alive for _, alive in seen), seen    # 중간 COMMIT(잠금 해제) 없음
    assert not any(n == "executescript" for n, _ in seen)
    con.rollback()
    con.close()


# ── 규칙 5: zombie-in-progress ─────────────────────────────────────────────

def test_zombie_in_progress_lease_만료_감지_todo로_해소(client):
    issue = mk(client, title="좀비")
    client.post(f"/issues/{issue['id']}/claim", json={"agent": "worker"})
    _sql(client, "UPDATE issues SET lease_expires='2026-12-01T00:00:00+0900' WHERE id=?",
         (issue["id"],))
    key = assert_lifecycle_detect(client, issue["id"], "zombie-in-progress",
                                  cmd_part=f"tt state {issue['id']} todo")
    assert client.patch(f"/issues/{issue['id']}", json={"state": "todo"}).status_code == 200
    assert_resolved(client, issue["id"], key)


def test_zombie_실행중_dispatch가_있으면_정체가_아니다(client):
    issue = mk(client, title="실행 중")
    client.post(f"/issues/{issue['id']}/claim", json={"agent": "worker"})
    cur = client.get(f"/issues/{issue['id']}").json()
    _sql(client, "UPDATE issues SET lease_expires='2026-12-01T00:00:00+0900' WHERE id=?",
         (issue["id"],))
    _sql(client, "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, "
                 "ts, attempt) VALUES (?,?,?,?,?,?,datetime('now'),?)",
         (issue["id"], "worker", "board", "작업", "ok", "running", cur["execution_attempt"]))
    assert not [k for k in sweep(client)["detected"] if issue["id"] in k]


# ── 규칙 6: parent-closed-open-child ───────────────────────────────────────

def test_parent_closed_open_child_감지_자식_정리로_해소(client):
    parent = mk(client, title="부모")
    child = mk(client, title="후속 자식", parent_id=parent["id"])
    _sql(client, "UPDATE issues SET state='done', completed_at='2026-12-01T00:00:00+0900' "
                 "WHERE id=?", (parent["id"],))
    key = assert_lifecycle_detect(client, parent["id"], "parent-closed-open-child",
                                  cmd_part=f"tt state {child['id']} cancelled")
    assert not _events(client, "stall.detected", parent["id"])[0]["notified"] == 0  # 알림 끔(기본)
    assert client.patch(f"/issues/{child['id']}", json={"state": "cancelled"}).status_code == 200
    assert_resolved(client, parent["id"], key)


# ── 규칙 7: stale-dispatch ─────────────────────────────────────────────────

def test_stale_dispatch_지난_회차_활성_행_감지_종료로_해소(client):
    issue = mk(client, title="회차 넘어감")
    client.post(f"/issues/{issue['id']}/claim", json={"agent": "worker"})
    _sql(client, "UPDATE issues SET execution_attempt=2 WHERE id=?", (issue["id"],))
    did = _sql(client,
               "INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, "
               "attempt) VALUES (?,?,?,?,?,?,?,1)",
               (issue["id"], "old-runner", "board", "작업", "ok", "running",
                "2026-12-02T10:00:00+0900"))
    key = assert_lifecycle_detect(client, issue["id"], "stale-dispatch",
                                  cmd_part=f"/dispatches/{did}/progress")
    r = client.post(f"/issues/{issue['id']}/dispatches/{did}/progress",
                    json={"state": "finished"})
    assert r.status_code == 200, r.text
    assert_resolved(client, issue["id"], key)


# ── 알림 전달 · probe 주기 · tt why ────────────────────────────────────────

def _wait(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        got = [p for h, p in Hook.received if h.get("x-tt-command") == "notify"]
        if pred(got):
            return got
        time.sleep(0.05)
    return [p for h, p in Hook.received if h.get("x-tt-command") == "notify"]


def test_정체는_notify_hook_에이전트에게_kind_stall로_즉시_전달된다(client, hook_server):
    client.post("/agents", json={"name": "hermes", "base_url": hook_server,
                                 "receive_mode": "hook", "notify_hook": True})
    client.post("/agents", json={"name": "quiet", "base_url": hook_server,
                                 "receive_mode": "hook", "notify_hook": False})
    issue = submitted(client)
    _verdict(client, issue, "cursor-review@local")
    Hook.received.clear()
    sweep(client)
    got = _wait(lambda g: any(p.get("kind") == "stall" for p in g))
    stall = [p for p in got if p.get("kind") == "stall"]
    assert len(stall) == 1, got                               # notify_hook 에이전트만
    p = stall[0]
    assert p["issue_id"] == issue["id"] and p["rule"] == "verdict-unbound"
    assert p["reason"] == "stall:verdict-unbound"
    assert "TT_AGENT=cursor-review tt claim-review" in p["text"]
    deadline = time.time() + 3
    while time.time() < deadline:
        row = [s for s in client.get("/stalls").json()["items"] if s["issue_id"] == issue["id"]]
        if row and row[0]["notified_at"]:
            break
        time.sleep(0.05)
    assert row[0]["notified_at"]                               # 감지 지연 측정용 기록
    m = client.get("/stalls", params={"all": "true"}).json()["metrics"]
    assert m["detected"] >= 1 and m["detect_latency_s_median"] is not None
    Hook.received.clear()
    sweep(client)                                              # 중복 알림 없음
    time.sleep(0.5)
    assert not [p for h, p in Hook.received if p.get("kind") == "stall"]


def test_알림_끈_규칙은_env로_켤_수_있다(client, hook_server, monkeypatch):
    monkeypatch.setenv("TT_STALL_NOTIFY_PARENT_CLOSED_OPEN_CHILD", "1")
    client.post("/agents", json={"name": "hermes", "base_url": hook_server,
                                 "receive_mode": "hook", "notify_hook": True})
    parent = mk(client, title="부모")
    mk(client, title="자식", parent_id=parent["id"])
    _sql(client, "UPDATE issues SET state='done' WHERE id=?", (parent["id"],))
    Hook.received.clear()
    sweep(client)
    got = _wait(lambda g: any(p.get("rule") == "parent-closed-open-child" for p in g))
    assert any(p.get("rule") == "parent-closed-open-child" for p in got)


def test_probe_주기가_sweep을_부른다(client, monkeypatch):
    issue = submitted(client)
    _verdict(client, issue, "cursor-review@local")

    def api(url, path, method="GET", body=None):
        r = client.request(method, path, json=body)
        assert r.status_code < 400, r.text
        return r.json()
    monkeypatch.setattr(core, "api", api)
    out = core.sweep_stalls("http://tt")
    assert any(k.startswith(f"verdict-unbound:{issue['id']}:") for k in out["detected"])


def test_probe_sweep_실패는_주기를_깨지_않는다(monkeypatch):
    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(core, "api", boom)
    assert core.sweep_stalls("http://tt") is None


def test_why_blocked가_정체를_보여준다(client):
    issue = submitted(client)
    assert client.get(f"/issues/{issue['id']}/why-blocked").status_code == 409  # 정체 없음: 기존
    _verdict(client, issue, "cursor-review@local")
    sweep(client)
    r = client.get(f"/issues/{issue['id']}/why-blocked")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["gate"]["kind"] == "stall" and d["stalls"][0]["rule"] == "verdict-unbound"
    assert any("tt claim-review" in x for x in d["next_commands"])


def test_blocked_카드의_why에도_stalls_필드가_있다(client):
    issue = mk(client, title="막힘")
    r = client.patch(f"/issues/{issue['id']}", json={
        "state": "blocked", "waiting_for": "external", "blocked_detail": "외부 응답",
        "blocked_question": "외부 응답이 왔는가?", "blocked_options": ["왔다", "아직"],
        "blocked_default": "아직"})
    assert r.status_code == 200, r.text
    d = client.get(f"/issues/{issue['id']}/why-blocked").json()
    assert d["stalls"] == [] and d["gate"]["kind"] == "external"
