"""D4GF(MB2SX7AG-D4GF): 모델 자리 부족으로 끝난 리뷰의 짧은 대기 후 재발령."""
import sqlite3
from datetime import datetime, timedelta

import pytest

import failure_rules
import probe.core as core
from probe import tt_lifecycle
from test_m59b import _api, _no_webhook_wait  # noqa: F401 (autouse fixture)
from test_tt_lifecycle import snap, submitted

T0 = datetime.fromisoformat("2026-12-30T15:00:00+09:00")
FAMILY = [{"name": n, "enabled": True, "receive_mode": "hook", "base_url": f"http://{n}/hook"}
          for n in ("codex-m2max", "codex-m2max-2", "claude-m2max")]


def fail_body(agent, did, reason=" reason=model-capacity"):
    return (f"runner:m2max dispatch#{did} failed exit=1 session=tt-{agent}-{did}{reason}\n"
            "모델 자리 부족으로 판정 없이 끝남")


class Card:
    """발령·실패를 원하는 시각에 기록하는 실제 카드."""

    def __init__(self, client, tmp_path, assignee=None, report_first=False):
        self.client, self.db = client, tmp_path / "tt.db"
        self.report_first = report_first
        self.issue = submitted(client)
        self.base = f"/issues/{self.issue['id']}"
        if assignee:
            self.sql("UPDATE issues SET assignee=? WHERE id=?", assignee, self.issue["id"])
            self.issue = self.get()
        self.subject = self.issue["review_subject"]
        self.did = 2200

    def sql(self, q, *args):
        con = sqlite3.connect(self.db)
        con.execute(q, args)
        con.commit()
        con.close()

    def get(self):
        return self.client.get(self.base).json()

    def post(self, author, body, at):
        r = self.client.post(self.base + "/comments", json={"author": author, "body": body})
        assert r.status_code < 300, r.text
        self.sql("UPDATE comments SET ts=? WHERE id=(SELECT MAX(id) FROM comments)", at.isoformat())

    def claim(self, agent, at):
        r = self.client.post(self.base + "/claim-review", json={"agent": agent, "hours": 1})
        assert r.status_code == 200, r.text
        self.sql("UPDATE issues SET lease_expires=? WHERE id=?",
                 (at + timedelta(hours=1)).isoformat(), self.issue["id"])

    def round(self, agent, at, reason=" reason=model-capacity", took=3, body=None):
        """probe 발령 1회 + took분 뒤 실패. 실패 시각을 돌려준다.

        report_first면 실패 보고를 발령 마커보다 먼저 접수한다: 마커는 /dispatch 응답 뒤에
        쓰이므로 바로 끝난 실행의 보고가 앞설 수 있다(리뷰 20984)."""
        self.client.patch(self.base, json={"reviewer": ""})
        self.claim(agent, at)
        self.did += 1
        end = at + timedelta(minutes=took)
        posts = [("probe", f"[tt-review {self.subject}] reviewer={agent}", at),
                 ("runner@m2max", body or fail_body(agent, self.did, reason), end)]
        for p in reversed(posts) if self.report_first else posts:
            self.post(*p)
        return end

    def plan(self, at, agents=FAMILY, others=(), **extra):
        issue = {**self.get(), **extra}
        s = snap(issue)
        s["agents"], s["now"] = agents, at.isoformat()
        s["issues"] = [issue, *others]
        s["review_routing"] = {"review_fallback": ["claude-m2max", "codex-m2max", "codex-m2max-2"],
                               "review_map": {"omarchy": "codex-m2max", "claude": "codex-m2max"}}
        return [a for a in core.decide(s) if a["action"].startswith("tt-")]


@pytest.fixture(params=[False, True], ids=["marker-first", "report-first"])
def report_first(request):
    """재시도 시험은 모두 두 접수 순서로 돈다."""
    return request.param


@pytest.fixture
def card(client, tmp_path, report_first):
    return Card(client, tmp_path, report_first=report_first)


def mins(n):
    return timedelta(minutes=n)


# --- 완료 기준 3: 기본 3분, 환경변수, 대기 전 무발령 ---

def test_retries_same_reviewer_after_three_minutes(card):
    end = card.round("codex-m2max-2", T0)
    assert card.plan(end + timedelta(seconds=179)) == []
    acts = card.plan(end + mins(3))
    assert [(a["action"], a["agent"], a["retry"], a["release_lease"]) for a in acts] == \
        [("tt-review", "codex-m2max-2", 1, "codex-m2max-2")]


def test_wait_is_configurable(card, monkeypatch):
    monkeypatch.setenv("TT_CAPACITY_RETRY_MIN", "7")
    end = card.round("codex-m2max", T0)
    assert card.plan(end + mins(6)) == []
    assert len(card.plan(end + mins(7))) == 1


def test_wait_holds_even_when_the_hour_and_lease_ran_out(card):
    """리뷰가 1시간 넘게 돌다 끝나도 기존 1시간 경로가 대기를 앞지르지 않는다."""
    end = card.round("codex-m2max", T0, took=70)
    assert card.plan(end + mins(1)) == []
    assert len(card.plan(end + mins(3))) == 1


def test_reviewer_busy_on_another_card_is_not_reused(card):
    end = card.round("codex-m2max", T0)
    other = {"id": "OTHER-1", "state": "review", "lease_by": "codex-m2max", "labels": [],
             "lease_expires": (end + mins(60)).isoformat()}
    acts = card.plan(end + mins(3), others=[other])
    assert [a["agent"] for a in acts] == ["claude-m2max"]


# --- 완료 기준 4: 두 번째 실패는 다른 계열 먼저, 없으면 10분 뒤 같은 계열 ---

def test_second_failure_prefers_another_family(card):
    end = card.round("codex-m2max", card.round("codex-m2max", T0) + mins(3))
    assert card.plan(end + mins(2)) == []
    acts = card.plan(end + mins(3))
    assert [(a["agent"], a["retry"]) for a in acts] == [("claude-m2max", 2)]


def test_second_failure_never_picks_implementer_family(client, tmp_path, report_first):
    card = Card(client, tmp_path, assignee="claude-mbp", report_first=report_first)
    end = card.round("codex-m2max", card.round("codex-m2max", T0) + mins(3))
    assert card.plan(end + mins(9)) == []
    acts = card.plan(end + mins(10))
    assert [(a["agent"], a["retry"]) for a in acts] == [("codex-m2max", 2)]


def test_same_family_twin_does_not_count_as_another_family(card):
    end = card.round("codex-m2max", card.round("codex-m2max", T0) + mins(3))
    assert card.plan(end + mins(9), agents=FAMILY[:2]) == []
    assert len(card.plan(end + mins(10), agents=FAMILY[:2])) == 1


# --- 완료 기준 5: 최대 2회, 그 뒤 알림 1회 ---

def exhausted(card):
    end = T0 - mins(3)
    for agent in ("codex-m2max", "codex-m2max", "claude-m2max"):
        end = card.round(agent, end + mins(3))
    return end


def test_two_retries_then_one_notice(card, client, monkeypatch):
    monkeypatch.setattr(core, "api", _api(client))
    end = exhausted(card)
    acts = card.plan(end + mins(3))
    assert [a["action"] for a in acts] == ["tt-review-stalled"]
    core.execute("http://tt", acts[0])
    core.execute("http://tt", acts[0])
    notices = [c for c in card.get()["comments"] if c["body"].startswith("[tt-review-stalled")]
    assert len(notices) == 1
    for later in (4, 30, 90, 60 * 24):
        assert card.plan(end + mins(later)) == []


def test_loop_stops_when_capacity_never_returns(card):
    """10분 간격으로 하루 동안 돌려도 자동 발령은 최초 1회 + 재시도 2회뿐이다."""
    now, sent = card.round("codex-m2max", T0), 1
    for _ in range(144):
        now += mins(10)
        for a in card.plan(now):
            if a["action"] == "tt-review":
                sent += 1
                now = card.round(a["agent"], now)
            else:
                card.post("probe", a["marker"], now)
    assert sent == 3
    assert sum(c["body"].startswith("[tt-review-stalled") for c in card.get()["comments"]) == 1


def test_stall_kill_after_two_capacity_retries_does_not_add_a_third(card):
    end = card.round("codex-m2max", card.round("codex-m2max", T0) + mins(3))
    end = card.round("claude-m2max", end + mins(3), body=(
        "runner:m2max dispatch#2299 STALL-killed — 진행 신호 없음 session=tt-claude-m2max-2299"))
    assert [a["action"] for a in card.plan(end + mins(11))] == ["tt-review-stalled"]


def test_new_submission_starts_a_new_budget(card):
    exhausted(card)
    issue = card.get()
    r = card.client.patch(card.base, json={"state": "done",
                                           "completion_report": issue["completion_report"]})
    assert r.status_code == 200, r.text
    fresh = card.get()
    assert fresh["review_subject"] != card.subject
    acts = card.plan(T0 + mins(60 * 5))
    assert [(a["action"], a["retry"]) for a in acts] == [("tt-review", 0)]


# --- 완료 기준 6: 기다리는 사이 상황이 바뀌면 보내지 않는다 ---

def ready_agents(client):
    for a in FAMILY:
        assert client.post("/agents", json={k: a[k] for k in ("name", "receive_mode", "base_url")}
                           ).status_code in (200, 201)


def ready(card, client, monkeypatch):
    """재발령 직전 상태와 그 act — 이후 변화를 execute가 다시 확인해야 한다."""
    import service as svc
    monkeypatch.setattr(core, "api", _api(client))
    monkeypatch.setattr(svc, "deliver", lambda url, secret, payload: (200, ""))
    ready_agents(client)
    end = card.round("codex-m2max", T0)
    return end, card.plan(end + mins(3))[0]


def sent(card):
    return card.client.get(card.base + "/dispatches").json()


def test_execute_releases_and_redispatches_same_reviewer(card, client, monkeypatch):
    _, act = ready(card, client, monkeypatch)
    core.execute("http://tt", act)
    assert [d["agent"] for d in sent(card)] == ["codex-m2max"]
    assert card.get()["reviewer"] == "codex-m2max"
    core.execute("http://tt", act)  # 같은 act를 다시 실행해도 한 번만
    assert len(sent(card)) == 1


def test_verdict_during_wait_stops_retry(card, client, monkeypatch):
    end, act = ready(card, client, monkeypatch)
    card.post("codex-m2max", f"review: request-changes\n{card.subject}\nx", end + mins(1))
    assert not [a for a in card.plan(end + mins(3)) if a["action"] == "tt-review"]
    core.execute("http://tt", act)
    assert sent(card) == []


def test_resubmission_during_wait_stops_retry(card, client, monkeypatch):
    _, act = ready(card, client, monkeypatch)
    issue = card.get()
    assert client.patch(card.base, json={"state": "done", "completion_report":
                                         issue["completion_report"]}).status_code == 200
    core.execute("http://tt", act)
    assert sent(card) == []


def test_leaving_review_during_wait_stops_retry(card, client, monkeypatch):
    end, act = ready(card, client, monkeypatch)
    card.sql("UPDATE issues SET state='todo' WHERE id=?", card.issue["id"])
    assert card.plan(end + mins(3)) == []
    core.execute("http://tt", act)
    assert sent(card) == []


def test_running_dispatch_during_wait_stops_retry(card, client, monkeypatch):
    end, act = ready(card, client, monkeypatch)
    assert card.plan(end + mins(3), busy_agents=["codex-m2max"]) == []
    r = client.post(card.base + "/dispatch", json={"agent": "codex-m2max", "message": "손 재발령"})
    assert r.status_code < 300, r.text
    card.sql("UPDATE dispatches SET run_state='running'")
    core.execute("http://tt", act)
    assert len(sent(card)) == 1


def test_manual_claim_during_wait_stops_retry(card, client, monkeypatch):
    end, act = ready(card, client, monkeypatch)
    card.claim("codex-m2max", end + mins(1))  # 같은 이름으로 사람이 직접 점유
    assert card.plan(end + mins(3)) == []
    core.execute("http://tt", act)
    assert sent(card) == []


def test_later_run_result_replaces_the_capacity_failure(card):
    """손으로 다시 보낸 리뷰가 다른 이유로 끝났으면 옛 자리 부족으로 재시도하지 않는다."""
    end = card.round("codex-m2max", T0)
    card.post("runner@m2max", "runner:m2max dispatch#2300 done exit=0 "
              "session=tt-codex-m2max-2300\n끝", end + mins(1))
    assert card.plan(end + mins(5)) == []


@pytest.mark.parametrize("race", ["verdict", "dispatch"])
def test_change_between_claim_and_dispatch_stops_retry(card, client, monkeypatch, race):
    """점유 뒤 발령 직전에 끼어든 판정·발령도 다시 확인한다."""
    end, act = ready(card, client, monkeypatch)
    real = _api(client)

    def api(url, path, method="GET", body=None):
        r = real(url, path, method, body)
        if path.endswith("/claim-review"):
            if race == "verdict":
                card.post("codex-m2max", f"review: approve\n{card.subject}\nok", end + mins(2))
            else:
                real(url, card.base + "/dispatch", "POST",
                     {"agent": "codex-m2max", "message": "손 재발령"})
                card.sql("UPDATE dispatches SET run_state='running'")
        return r

    monkeypatch.setattr(core, "api", api)
    core.execute("http://tt", act)
    assert len(sent(card)) == (0 if race == "verdict" else 1)


def test_failed_delivery_is_tried_again_without_the_hour(card, client, monkeypatch):
    end, act = ready(card, client, monkeypatch)
    import service as svc
    monkeypatch.setattr(svc, "deliver", lambda url, secret, payload: (500, "down"))
    core.execute("http://tt", act)
    acts = card.plan(end + mins(4), unreachable_agents=["codex-m2max"])
    assert [(a["action"], a["retry"]) for a in acts] == [("tt-review", 1)]
    assert acts[0]["agent"] != "codex-m2max"


def test_failure_reported_inside_the_dispatch_call_is_retried(client, tmp_path, monkeypatch):
    """실제 발령 경로: 훅이 돌아오기 전에 러너가 실패를 접수한다(첫 발령과 재발령 모두)."""
    import service as svc
    card = Card(client, tmp_path)
    ready_agents(client)
    monkeypatch.setattr(core, "api", _api(client))

    def fails_at_once(url, secret, payload):
        if payload.get("message", "").startswith("[auto review]"):
            did, agent = payload["dispatch_id"], payload["agent"]
            r = client.post(f"{card.base}/dispatches/{did}/progress", json={
                "state": "failed", "session": f"tt-{agent}-{did}", "author": "runner@m2max",
                "comment": fail_body(agent, did), "ts": T0.isoformat()})
            assert r.status_code == 200, r.text
        return 200, ""

    monkeypatch.setattr(svc, "deliver", fails_at_once)
    now, picked = T0, []
    for _ in range(3):
        act = card.plan(now)[0]
        picked.append((act["agent"], act["retry"]))
        core.execute("http://tt", act)
        card.sql("UPDATE comments SET ts=? WHERE issue_id=?", now.isoformat(), card.issue["id"])
        assert not [a for a in card.plan(now + mins(2)) if a["action"] == "tt-review"]
        now += mins(3)
    assert picked == [("codex-m2max", 0), ("codex-m2max", 1), ("claude-m2max", 2)]
    assert [a["action"] for a in card.plan(now)] == ["tt-review-stalled"]


def test_old_failure_does_not_count_for_the_next_round(card):
    """재발령이 이미 나갔으면 그 결과가 오기 전까지 지난 실패로 또 보내지 않는다."""
    end = card.round("codex-m2max", T0)
    card.client.patch(card.base, json={"reviewer": ""})
    card.claim("codex-m2max", end + mins(3))
    card.post("probe", f"[tt-review {card.subject}] reviewer=codex-m2max", end + mins(3))
    assert card.plan(end + mins(30)) == []
    card.client.patch(card.base, json={"reviewer": ""})
    assert card.plan(end + mins(30)) == []


# --- 완료 기준 7: 기존 동작 불변 ---

@pytest.mark.parametrize("reason", ["", " reason=unknown"])
def test_other_failures_keep_the_one_hour_rule(card, reason):
    end = card.round("codex-m2max", T0, reason=reason)
    assert card.plan(end + mins(30)) == []
    acts = card.plan(T0 + mins(61))
    assert [(a["action"], a["retry"]) for a in acts] == [("tt-review", 1)]
    assert "release_lease" not in acts[0]


@pytest.mark.parametrize("author,body", [
    ("codex-m2max", fail_body("codex-m2max", 2201)),
    ("runner@m2max", "인용:\n" + fail_body("codex-m2max", 2201)),
    ("runner@m2max", fail_body("codex-m2max", 2201, "") + "\nreason=model-capacity"),
    ("runner@m2max", fail_body("claude-m2max", 2201)),
])
def test_only_the_runners_first_line_for_the_current_reviewer_counts(card, author, body):
    card.client.patch(card.base, json={"reviewer": ""})
    card.claim("codex-m2max", T0)
    card.post("probe", f"[tt-review {card.subject}] reviewer=codex-m2max", T0)
    card.post(author, body, T0 + mins(3))
    assert card.plan(T0 + mins(30)) == []


@pytest.mark.parametrize("session,agent", [
    ("tt-codex-m2max-2-2207", "codex-m2max-2"), ("tt-codex-2207", "codex"),
    ("tt-codex-m2max-2-2207-53c2f779-r2", "codex-m2max-2")])
def test_session_name_gives_the_whole_agent_name(session, agent):
    m = tt_lifecycle._CAPACITY_RE.match(
        f"runner:m2max dispatch#2207 failed exit=1 session={session} reason=model-capacity")
    assert (m["agent"], m["dispatch"]) == (agent, "2207")


# --- 완료 기준 8: 규칙 행과 문서 ---

def test_rule_row_and_doc_describe_the_new_path():
    from pathlib import Path
    row = next(r for r in failure_rules.rules() if r["code"] == "reviewer_session_failed")
    doc = next(line for line in (Path(__file__).parent.parent / "docs/gate-failure-rules.md")
               .read_text().splitlines() if line.startswith("- **reviewer_session_failed"))
    for text in (row["judgment"] + row["default"] + row["wired"], doc):
        for word in ("reason=model-capacity", "TT_CAPACITY_RETRY_MIN",
                     "TT_CAPACITY_RETRY_SAME_FAMILY_MIN", "_CAPACITY_RE"):
            assert word in text, word
