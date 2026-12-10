"""M9FTYWAG-8DEP (QF89 P0) — 같은 회차 재제출은 직전 리뷰어를 유지한다.

운영 사례 AHQX(2026-12-10): a1 재제출(21:54) → 직전 리뷰어 codex-mbp가 새 제출물을
인용해 approve(22:07) → 재제출이 reviewer를 비워 판정 미반영(reviewer-cleared 22:08)
→ 다른 리뷰어 점유(22:14)·verdict-unbound. 재제출에서 재점유까지 약 20분 공백.

계약: 같은 execution_attempt 재제출은 reviewer를 보존하고, probe는 새 제출물 리뷰를
그 리뷰어에게 먼저 발령한다. 새 회차(todo→claim)는 기존대로 reviewer를 비운다.
"""
import probe.core as core
from review_subject import verdict
from test_tt_lifecycle import approve, snap, submitted


def _resubmit(client, issue):
    r = client.patch(f"/issues/{issue['id']}", json={
        "state": "done", "completion_report": issue["completion_report"]})
    assert r.status_code == 200, r.text
    return client.get(f"/issues/{issue['id']}").json()


def _say(client, issue, author, word):
    client.post(f"/issues/{issue['id']}/comments", json={
        "author": author, "body": f"review: {word}\n{issue['review_subject']}\nchecked"})
    return client.get(f"/issues/{issue['id']}").json()


def test_같은_회차_재제출은_직전_리뷰어를_유지한다(client):
    issue = approve(client, submitted(client), "request-changes")
    assert issue["reviewer"] == "codex"
    newer = _resubmit(client, issue)
    assert newer["review_subject"] != issue["review_subject"]
    assert newer["reviewer"] == "codex"


def test_AHQX_직전_리뷰어의_새_제출물_판정이_바로_반영된다(client):
    issue = approve(client, submitted(client), "request-changes")
    newer = _resubmit(client, issue)
    cur = _say(client, newer, "codex", "approve")
    assert verdict(cur) == "approve"


def test_지난_제출물에_대한_판정은_새_제출물에_쓰이지_않는다(client):
    issue = approve(client, submitted(client), "request-changes")
    newer = _resubmit(client, issue)
    assert verdict(newer) is None      # 유지된 리뷰어라도 지난 subject 판정은 무효


def test_새_회차는_리뷰어를_비운다(client):
    issue = approve(client, submitted(client), "request-changes")
    base = f"/issues/{issue['id']}"
    assert client.patch(base, json={"state": "todo"}).status_code == 200
    r = client.post(base + "/claim", json={"agent": "worker"})
    assert r.status_code == 200, r.text
    cur = client.get(base).json()
    assert cur["execution_attempt"] == issue["execution_attempt"] + 1
    assert not cur["reviewer"]


def test_probe는_유지된_리뷰어에게_먼저_재리뷰를_발령한다(client):
    issue = approve(client, submitted(client), "request-changes")
    newer = _resubmit(client, issue)
    s = snap(newer)
    s["agents"].append({"name": "claude", "enabled": True, "base_url": "http://y/hook",
                        "receive_mode": "hook"})
    s["review_routing"] = {"review_map": {"worker": "claude"}, "review_fallback": ["claude", "codex"]}
    acts = [a for a in core.decide(s) if a["action"] == "tt-review"]
    assert [a["agent"] for a in acts] == ["codex"]   # 라우팅 1순위(claude)보다 유지 리뷰어


def test_유지된_리뷰어가_오프라인이면_라우팅으로_고른다(client):
    issue = approve(client, submitted(client), "request-changes")
    newer = _resubmit(client, issue)
    s = snap(newer)
    s["agents"] = [{"name": "claude", "enabled": True, "base_url": "http://y/hook",
                    "receive_mode": "hook"}]          # codex 미등록(오프라인)
    acts = [a for a in core.decide(s) if a["action"] == "tt-review"]
    assert [a["agent"] for a in acts] == ["claude"]


def test_유지된_리뷰어가_바쁘면_라우팅으로_고른다(client):
    issue = approve(client, submitted(client), "request-changes")
    newer = _resubmit(client, issue)
    s = snap(newer)
    s["agents"].append({"name": "claude", "enabled": True, "base_url": "http://y/hook",
                        "receive_mode": "hook"})
    s["issues"].append({"id": "OTHER-1", "title": "busy", "state": "in_progress",
                        "assignee": "codex", "lease_by": "codex",
                        "lease_expires": "2099-01-01T00:00:00+0900", "labels": [],
                        "comments": [], "priority": None, "parent_id": None})
    acts = [a for a in core.decide(s) if a["action"] == "tt-review"]
    assert all(a["agent"] != "codex" for a in acts)


def test_유지된_리뷰어에게_발령되지_않으면_review_not_issued가_울린다(client, monkeypatch):
    monkeypatch.setenv("TT_STALL_GRACE_REVIEW_NOT_ISSUED", "0")
    issue = approve(client, submitted(client), "request-changes")
    newer = _resubmit(client, issue)
    assert newer["reviewer"] == "codex"
    out = client.post("/stalls/sweep").json()
    assert [k for k in out["detected"] if k.startswith(f"review-not-issued:{issue['id']}:")]


def test_유지된_리뷰어가_새_제출물을_점유하면_정체가_아니다(client, monkeypatch):
    monkeypatch.setenv("TT_STALL_GRACE_REVIEW_NOT_ISSUED", "0")
    issue = approve(client, submitted(client), "request-changes")
    newer = _resubmit(client, issue)
    r = client.post(f"/issues/{issue['id']}/claim-review", json={"agent": "codex"})
    assert r.status_code == 200, r.text
    out = client.post("/stalls/sweep").json()
    assert not [k for k in out["detected"] if k.startswith(f"review-not-issued:{issue['id']}:")]


# ---------- 리뷰 반려(16744) — 자동 review-fix 경로 ----------

def _probe_api(client, deliveries):
    def api(url, path, method="GET", body=None):
        if path.endswith("/dispatch"):
            deliveries.append(body)
            return {"id": len(deliveries), "status": "ok"}
        r = client.request(method, path, json=body)
        assert r.status_code < 400, r.text
        return r.json()
    return api


def _with_worker(s):
    s["agents"].append({"name": "worker", "enabled": True, "base_url": "http://x/hook",
                        "receive_mode": "hook"})
    return s


def test_자동_review_fix_발령부터_재제출까지_리뷰어가_유지되고_새_판정이_완료된다(client, monkeypatch):
    issue = approve(client, submitted(client), "request-changes")
    acts = core.decide(_with_worker(snap(issue)))
    fix = next(a for a in acts if a["action"] == "tt-review-fix")
    deliveries = []
    monkeypatch.setattr(core, "api", _probe_api(client, deliveries))
    core.execute("http://tt", fix)
    assert len(deliveries) == 1 and "tt submit" in deliveries[0]["message"]
    mid = client.get(f"/issues/{issue['id']}").json()
    assert mid["reviewer"] == "codex"                      # 수정 발령이 리뷰어를 지우지 않는다
    assert not core.decide(_with_worker(snap(mid)))        # 수정 대기 중 재발령 없음
    newer = _resubmit(client, mid)
    assert newer["execution_attempt"] == issue["execution_attempt"]
    assert newer["reviewer"] == "codex"
    acts = core.decide(_with_worker(snap(newer)))           # 새 subject 첫 리뷰는 직전 리뷰어에게
    rv = [a for a in acts if a["action"] == "tt-review"]
    assert rv and rv[0]["agent"] == "codex"
    assert verdict(newer) is None                           # 지난 subject 판정은 무효
    cur = _say(client, newer, "codex", "approve")
    assert verdict(cur) == "approve"
    for a in core.decide(_with_worker(snap(cur))):        # probe의 실제 종결 경로
        core.execute("http://tt", a)
    done = client.get(f"/issues/{issue['id']}").json()
    assert done["state"] == "done", done["state"]                 # verify 409 없이 종결
