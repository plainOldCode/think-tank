"""MB3FH6NG-00DM: STALL-killed 세션에서 숫자로 끝나는 에이전트 이름을 끝까지 읽는다."""
from datetime import datetime, timedelta

import pytest

import probe.core as core
import service as svc
from probe import tt_lifecycle
from test_m59b import _api, _no_webhook_wait, kill_ts, review_round  # noqa: F401
from test_tt_lifecycle import snap, submitted

REVIEWERS = ("codex-m2max", "codex-m2max-2", "claude-m2max")
# review_round는 session=tt-<이 값>-608 을 쓴다. 재회차 세션은 그 뒤에 접미가 더 붙는다.
SUFFIXES = ("", "-abcdef12-r2", "-12345678-r10")


def killed(client, tmp_path, reviewer, session_agent, suffix=""):
    """현재 리뷰어 reviewer의 라운드에 session_agent 세션의 STALL-killed 기록을 남긴다."""
    issue = review_round(client, tmp_path, submitted(client), reviewer,
                         session_agent=session_agent)
    for c in issue["comments"]:
        if "STALL-killed" in c["body"]:
            c["body"] += suffix
    return issue


def plan(issue, minutes):
    s = snap(issue)
    s["agents"] = [{"name": n, "enabled": True, "receive_mode": "hook",
                    "base_url": f"http://{n}/hook"} for n in REVIEWERS]
    s["now"] = (datetime.fromisoformat(kill_ts(issue)) + timedelta(minutes=minutes)).isoformat()
    return [a for a in core.decide(s) if a["action"] == "tt-review"]


@pytest.mark.parametrize("suffix", SUFFIXES)
@pytest.mark.parametrize("reviewer", REVIEWERS)
def test_killed_reviewer_is_replaced_after_grace(client, tmp_path, reviewer, suffix):
    issue = killed(client, tmp_path, reviewer, reviewer, suffix)
    assert plan(issue, 9) == []
    acts = plan(issue, 10)
    assert len(acts) == 1
    assert acts[0]["release_lease"] == reviewer
    assert acts[0]["agent"] in set(REVIEWERS) - {reviewer}


@pytest.mark.parametrize("suffix", SUFFIXES)
@pytest.mark.parametrize("reviewer,other", [("codex-m2max", "codex-m2max-2"),
                                            ("codex-m2max-2", "codex-m2max")])
def test_kill_of_similar_name_leaves_reviewer_alone(client, tmp_path, reviewer, other, suffix):
    assert plan(killed(client, tmp_path, reviewer, other, suffix), 12) == []


def test_execute_releases_numbered_reviewer(client, monkeypatch, tmp_path):
    """실제 실행까지: codex-m2max-2의 점유가 풀리고 다음 리뷰어가 점유한다."""
    issue = killed(client, tmp_path, "codex-m2max-2", "codex-m2max-2")
    for name in REVIEWERS:
        assert client.post("/agents", json={"name": name, "receive_mode": "hook",
                                            "base_url": f"http://{name}/hook"}).status_code in (200, 201)
    acts = plan(issue, 12)
    assert len(acts) == 1
    monkeypatch.setattr(core, "api", _api(client))
    monkeypatch.setattr(svc, "deliver", lambda url, secret, payload: (200, ""))
    core.execute("http://tt", acts[0])
    got = client.get(f"/issues/{issue['id']}").json()
    assert got["reviewer"] == got["lease_by"] == acts[0]["agent"] != "codex-m2max-2"


@pytest.mark.parametrize("session,agent", [
    ("tt-codex-128", "codex"),  # 옛 기록: dispatch#129인데 세션 번호는 128
    ("tt-cursor-review-485", "cursor-review"),
    ("tt-omarchy-tp13-2213", "omarchy-tp13"),
    ("tt-codex-m2max-2-2207", "codex-m2max-2"),
])
def test_session_agent_from_recorded_names(session, agent):
    issue = {"review_subject": "S", "reviewer": agent, "comments": [
        {"author": "probe", "body": f"{tt_lifecycle.marker({'review_subject': 'S'}, 'tt-review')} r",
         "ts": "2026-12-30T10:00:00+0900"},
        {"author": "runner@m2max", "ts": "2026-12-30T10:20:00+0900",
         "body": "runner:m2max dispatch#129 STALL-killed — 1201s 이상 진행 신호 없음"
                 f"(exit과 무관) session={session}"}]}
    assert tt_lifecycle._stalled_reviewer(issue) == (agent, "2026-12-30T10:20:00+0900")
