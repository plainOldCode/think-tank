"""MB4Z06HD-AHN9: CI가 도는 동안은 review-not-issued를 알리지 않는다.

probe 한 주기(run_once: 관측 → 판정 → 실행 → 정체 판정)를 실제 서버 API로 돌리고 gh만 흉내 낸다.
시간은 서버에 남은 시각을 뒤로 밀어(age) 흘려보낸다."""
import json
import re
import sqlite3
import urllib.error
from pathlib import Path

import pytest

import probe.cards as cards
import probe.core as core
from delivery import readiness
from probe.providers import inspect_delivery
from test_dksh_stalls import _hook_agent
from test_pr_delivery import HEAD, SPEC, observation, resubmit
from test_tt_lifecycle import approve, submitted

NOT_ISSUED, SLOW = "review-not-issued", "ci-running-long"
RUN, OK, BAD = ["SUCCESS", "IN_PROGRESS"], ["SUCCESS", "SUCCESS"], ["SUCCESS", "FAILURE"]
ENDED_BADLY = ["CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE", "ERROR"]


class World:
    """ci: 체크 상태 목록, None이면 체크 조회 실패. rollup=True면 gh pr checks가 실패해 rollup으로 읽는다."""

    def __init__(self, client, monkeypatch):
        self.client, self.ci, self.rollup, self.pr_down, self.draft = client, RUN, False, False, False
        self.head, self.fail_dispatch, self.merges = HEAD, False, []
        monkeypatch.setattr(core, "gh_json", self.gh)
        monkeypatch.setattr(cards, "gh_json", self.gh)
        monkeypatch.setattr(core, "gh_exec", lambda *a: self.merges.append(a))
        for mod in (core, __import__("probe.exec_rules", fromlist=["x"])):
            monkeypatch.setattr(mod, "api", self.api)
            monkeypatch.setattr(mod, "gh_json", self.gh, raising=False)
        monkeypatch.setenv("TT_AUTO_DISPATCH", "1")
        monkeypatch.setenv("TT_CI_FIX_AGENT", "fixer")
        _hook_agent(client, "fixer")

    def gh(self, *args):
        if self.pr_down:
            raise RuntimeError("gh: 연결 실패")
        if args[:2] == ("pr", "list"):
            return []
        if args[:2] == ("pr", "checks"):
            if self.ci is None or self.rollup:
                raise RuntimeError("gh pr checks 실패")
            return [{"name": f"c{n}", "state": s} for n, s in enumerate(self.ci)]
        running = ("IN_PROGRESS", "QUEUED", "PENDING")
        return {"state": "OPEN", "title": "PR", "headRefName": "x", "headRefOid": self.head,
                "baseRefName": "main", "isDraft": self.draft, "mergedAt": None, "mergeCommit": None,
                "statusCheckRollup": None if self.ci is None else [
                    {"name": f"c{n}", "status": s if s in running else "COMPLETED",
                     "conclusion": "" if s in running else s} for n, s in enumerate(self.ci)]}

    def api(self, url, path, method="GET", body=None):
        if self.fail_dispatch and method == "POST" and path.endswith("/dispatch"):
            raise urllib.error.HTTPError(path, 404, "수신자 없음", {}, None)
        r = self.client.request(method, path, json=body)
        if r.status_code >= 400:
            raise urllib.error.HTTPError(path, r.status_code, r.text, {}, None)
        return r.json()

    def cycle(self, ci="same"):
        if ci != "same":
            self.ci = ci
        return core.run_once("http://tt")

    def sweep(self):
        """probe 관측 없이 정체 판정만 — probe가 멈춘 뒤의 기록으로 판단한다."""
        assert self.client.post("/stalls/sweep").status_code == 200

    def age(self, minutes):
        con = sqlite3.connect(self.client.app.state.ctx.db_path)
        con.row_factory = sqlite3.Row
        for table in [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]:
            for col in [r["name"] for r in con.execute(f"PRAGMA table_info({table})")]:
                if not re.search(r"(^ts|_at|since|_expires)$", col):
                    continue
                for rowid, v in con.execute(f"SELECT rowid, {col} FROM {table} WHERE {col}!=''").fetchall():
                    from datetime import datetime, timedelta
                    t = datetime.fromisoformat(v) - timedelta(minutes=minutes)
                    con.execute(f"UPDATE {table} SET {col}=? WHERE rowid=?",
                                (t.strftime("%Y-%m-%dT%H:%M:%S%z"), rowid))
        con.commit()
        con.close()

    def stalls(self, issue, rule=NOT_ISSUED):
        """이 카드의 그 규칙 정체 기록(해소된 것 포함)."""
        return [s for s in self.client.get("/stalls", params={"all": "true"}).json()["items"]
                if s["issue_id"] == issue["id"] and s["rule"] == rule]

    def alerts(self, issue):
        """카드에 남은 정체 알림의 규칙 이름, 오래된 순."""
        return [re.match(r"\[stall:([\w-]+)\]", c["body"])[1] for c in self.get(issue)["comments"]
                if c["body"].startswith("[stall:")]

    def get(self, issue):
        return self.client.get(f"/issues/{issue['id']}").json()

    def probe_notes(self, issue, head):
        return [c["body"] for c in self.get(issue)["comments"]
                if c["author"] in ("probe", "tt-server") and c["body"].startswith(head)]


@pytest.fixture
def world(client, monkeypatch):
    return World(client, monkeypatch)


def card(client, delivery=SPEC):
    return resubmit(client, submitted(client), delivery)


# --- 기준 1: CI가 도는 동안 ---

@pytest.mark.parametrize("state", ["IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED", "EXPECTED"])
def test_no_alert_while_ci_runs(client, world, state):
    issue = card(client)
    for _ in range(4):
        world.cycle(["SUCCESS", state])
        world.age(6)
    world.cycle()
    assert world.alerts(issue) == []


def test_no_alert_while_ci_runs_seen_through_rollup(client, world):
    issue = card(client)
    world.rollup = True
    world.cycle()
    world.age(10)
    world.cycle()
    assert world.alerts(issue) == []


def test_auto_linked_pr_is_treated_the_same(client, world, monkeypatch):
    """보고에 PR이 없어 브랜치로 자동 연결된 카드도 같은 CI 상태로 판단한다."""
    issue = submitted(client)
    gh = world.gh
    pr = [{"number": 124, "headRefName": f"tt/{issue['id']}-x", "headRefOid": HEAD, "baseRefName": "main",
           "title": "PR", "isDraft": False, "labels": [], "statusCheckRollup": []}]
    listed = lambda *a: pr if a[:2] == ("pr", "list") and "example/project" in a else gh(*a)
    monkeypatch.setattr(core, "gh_json", listed)
    monkeypatch.setattr(cards, "gh_json", listed)
    monkeypatch.setattr(core, "_repos_default", lambda: ["example/project"])
    world.cycle()
    world.age(10)
    world.cycle()
    assert world.alerts(issue) == []
    world.cycle(OK)
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


# --- 기준 2: CI가 끝난 뒤 ---

@pytest.mark.parametrize("ended", [OK, ["SUCCESS", "SKIPPED"], ["NEUTRAL"]], ids=str)
def test_alert_counts_from_the_end_of_ci(client, world, ended):
    """리뷰어가 없어 리뷰가 안 나간다. 건너뛴 체크는 지금처럼 보류하고, 끝난 CI로 센다."""
    issue = card(client)
    world.cycle()
    world.age(20)
    world.cycle(ended)
    world.age(4)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(2)
    for _ in range(3):
        world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]
    stall, = world.stalls(issue)
    assert 5.5 < stall["elapsed_min"] < 7  # 제출(26분 전)이 아니라 CI가 끝난 때부터


def test_no_alert_when_review_goes_out_after_ci(client, world):
    issue = card(client)
    world.cycle()
    world.age(20)
    _hook_agent(client, "codex")
    world.cycle(OK)
    assert world.probe_notes(issue, "[tt-review ")
    world.age(6)
    world.cycle()
    assert NOT_ISSUED not in world.alerts(issue)


# --- 기준 3: CI 실패 ---

@pytest.mark.parametrize("fixer_running", [False, True])
def test_failed_ci_with_notice_is_not_alerted_again(client, world, fixer_running):
    issue = card(client)
    world.cycle()
    world.cycle(BAD)
    assert len(world.probe_notes(issue, "[CI:fail]")) == 1
    holds = world.probe_notes(issue, "[tt-delivery-hold-")
    if fixer_running:  # 수정 발령이 전달돼 카드를 점유한 상태
        con = sqlite3.connect(client.app.state.ctx.db_path)
        con.execute("UPDATE dispatches SET status='ok', run_state='running'")
        con.commit()
        con.close()
    for _ in range(3):
        world.age(15)
        world.cycle()
    assert world.alerts(issue) == []
    # 같은 실패를 보류 코멘트로도 다시 알리지 않는다(보류 코멘트는 담당자를 깨운다)
    assert world.probe_notes(issue, "[tt-delivery-hold-") == holds


@pytest.mark.parametrize("why", ["dispatch-failed", "no-assignee", "no-fixer"])
def test_failed_ci_without_notice_is_alerted(client, world, monkeypatch, why):
    issue = card(client)
    if why == "dispatch-failed":
        world.fail_dispatch = True
    elif why == "no-fixer":
        monkeypatch.setenv("TT_CI_FIX_AGENT", "")
    else:  # 담당자를 바꾸면 제출물이 달라지므로 [CI:fail]을 쓰는 순간에만 비운다
        api = world.api

        def unassigned(url, path, method="GET", body=None):
            out = api(url, path, method, body)
            return {**out, "assignee": ""} if method == "GET" and path == f"/issues/{issue['id']}" else out
        monkeypatch.setattr("probe.exec_rules.api", unassigned)
    world.cycle()
    world.cycle(BAD)
    if why == "no-assignee":
        # 담당자가 없으면 subject가 달라 ci-fix가 실행되지 않는다 — [CI:fail] 없음은 같다
        assert not world.probe_notes(issue, "[CI:fail]")
    world.age(6)
    world.cycle()
    world.cycle()
    assert not world.probe_notes(issue, "[CI:fail]")
    assert world.alerts(issue) == [NOT_ISSUED]


@pytest.mark.parametrize("rollup", [False, True])
@pytest.mark.parametrize("state", ENDED_BADLY)
def test_cancelled_or_timed_out_ci_is_not_running(client, world, state, rollup):
    issue = card(client)
    world.rollup = rollup
    world.cycle(["SUCCESS", state])
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]
    assert "CI 실패" in world.stalls(issue)[0]["diagnosis"]


def test_notice_for_an_older_submission_does_not_silence(client, world):
    issue = card(client)
    world.cycle(BAD)
    assert world.probe_notes(issue, "[CI:fail]")
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.execute("UPDATE dispatches SET run_state='finished'")
    con.commit()
    con.close()
    world.fail_dispatch = True
    resubmit(client, world.get(issue), commands="고친 것")
    world.cycle()
    world.age(6)
    world.cycle()
    assert len(world.probe_notes(issue, "[CI:fail]")) == 1
    assert world.alerts(issue) == [NOT_ISSUED]


# --- 기준 4: CI가 오래 걸림 ---

def test_slow_ci_is_alerted_once(client, world):
    issue = card(client)
    world.cycle()
    world.age(29)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(2)
    for _ in range(3):
        world.cycle()
    world.age(60)
    world.cycle()
    assert world.alerts(issue) == [SLOW]
    stall, = world.stalls(issue, SLOW)
    assert "CI" in stall["title"] and "오래" in stall["title"]
    assert stall["commands"] == ["gh pr checks 124 --repo example/project"]


def test_stopped_probe_leaves_running_record_and_is_caught(client, world):
    issue = card(client)
    world.cycle()
    world.age(10)
    world.sweep()
    assert world.alerts(issue) == []
    world.age(21)
    world.sweep()
    world.sweep()
    assert world.alerts(issue) == [SLOW]


def test_slow_limit_comes_from_env(client, world, monkeypatch):
    monkeypatch.setenv("TT_STALL_GRACE_CI_RUNNING_LONG", "12")
    issue = card(client)
    world.cycle()
    world.age(11)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(2)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_rerun_restarts_the_clock(client, world):
    """실패 뒤 다시 돌린 CI는 새로 센다. 마지막 상태가 '실패'로 남지 않는다."""
    issue = card(client)
    world.cycle()
    world.age(25)
    world.cycle(["SUCCESS", "CANCELLED"])
    world.age(2)
    world.cycle(RUN)
    world.age(20)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(11)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_slow_alert_resolves_when_ci_ends(client, world):
    issue = card(client)
    world.cycle()
    world.age(31)
    world.cycle()
    world.cycle(OK)
    assert world.stalls(issue, SLOW)[0]["resolved_at"]
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == [SLOW, NOT_ISSUED]


# --- 기준 5: 조회 실패와 PR 없는 제출 ---

@pytest.mark.parametrize("how", ["checks", "pr", "strange"])
def test_unreadable_ci_is_alerted_as_before(client, world, how):
    issue = card(client)
    world.pr_down = how == "pr"
    world.cycle({"checks": None, "pr": RUN, "strange": ["SUCCESS", "모르는값"]}[how])
    world.age(4)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(2)
    world.cycle()
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


def test_brief_lookup_failure_neither_alerts_nor_resets(client, world):
    """도는 중에 한 번 조회하지 못해도 알리지 않고, 오래 걸리는 CI를 세는 시계도 되돌리지 않는다."""
    issue = card(client)
    world.cycle()
    for _ in range(3):
        world.age(9)
        world.cycle(None)
        world.age(0.5)
        world.cycle(RUN)
    assert world.alerts(issue) == []
    world.age(2)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_lasting_lookup_failure_after_running_is_alerted(client, world):
    issue = card(client)
    world.cycle()
    world.age(10)
    world.cycle(None)
    assert world.alerts(issue) == []
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


@pytest.mark.parametrize("mode", ["report", "local"])
def test_submission_without_pr_is_alerted_as_before(client, world, mode):
    issue = card(client, {"mode": mode})
    world.cycle()
    world.age(4)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(2)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


@pytest.mark.parametrize("why", ["draft", "head"])
def test_hold_for_another_reason_is_alerted_as_before(client, world, why):
    """CI가 돌고 있어도 다른 이유로 보류된 카드는 지금처럼 알린다."""
    issue = card(client)
    world.draft, world.head = why == "draft", HEAD if why == "draft" else "c" * 40
    world.cycle()
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


def test_sweep_without_observation_is_as_before(client, world):
    issue = card(client)
    world.age(6)
    world.sweep()
    assert world.alerts(issue) == [NOT_ISSUED]


# --- 기준 6: 재제출 ---

def test_resubmission_starts_over(client, world):
    issue = card(client)
    world.cycle()
    world.age(28)
    world.cycle()
    resubmit(client, world.get(issue), commands="다시 만든 것")
    world.age(3)
    world.cycle()  # 앞 제출물의 28분을 이어 세면 여기서 알린다
    world.age(20)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(11)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_old_record_does_not_silence_a_new_submission(client, world):
    """재제출 뒤 probe가 새 제출물을 보지 못했으면, 앞 제출물의 '진행 중'으로 막지 않는다."""
    issue = card(client)
    world.cycle()
    resubmit(client, world.get(issue), commands="다시 만든 것")
    world.age(6)
    world.sweep()
    assert world.alerts(issue) == [NOT_ISSUED]


# --- 기준 7: 보류는 그대로, 이유만 나뉜다 ---

HOLDS = [(RUN, "CI 진행 중"), (BAD, "CI 실패"), (None, "CI 조회 실패"), (["SUCCESS", "SKIPPED"], "CI 건너뜀"),
         (["CANCELLED"], "CI 실패"), (["FAILURE", "IN_PROGRESS"], "CI 실패"),
         (["모르는값"], "CI 조회 실패"), ([None], "CI 조회 실패"), (["success"], "CI 조회 실패")]


@pytest.mark.parametrize("ci,reason", HOLDS, ids=str)
def test_review_and_merge_stay_held_with_a_specific_reason(client, world, monkeypatch, ci, reason):
    monkeypatch.setenv("TT_CI_FIX_AGENT", "")
    _hook_agent(client, "codex")
    waiting, approved = card(client), approve(client, card(client))
    checks = None if ci is None else [{"name": "c", "state": s} for s in ci]
    assert readiness(SPEC, observation(checks=checks)) == f"{reason} — 완료 보류"
    for _ in range(2):
        world.cycle(ci)
    assert not world.merges and world.get(approved)["state"] == "review"
    assert not world.probe_notes(waiting, "[tt-review ")
    for c in (waiting, approved):
        note, = world.probe_notes(c, "[tt-delivery-hold-")
        assert note.endswith(f"{reason} — 완료 보류")


@pytest.mark.parametrize("ci", [OK, []], ids=str)
def test_passing_ci_is_not_held(ci):
    assert readiness(SPEC, observation(checks=[{"state": s} for s in ci])) is None


def test_rollup_keeps_how_a_check_ended(world):
    world.rollup, world.ci = True, ["SUCCESS", "SKIPPED", "CANCELLED", "TIMED_OUT", "IN_PROGRESS"]
    states = [c["state"] for c in inspect_delivery(SPEC, world.gh)["checks"]]
    assert states == ["SUCCESS", "SKIPPED", "CANCELLED", "TIMED_OUT", "PENDING"]


# --- 기준 8: 문서 ---

def test_docs_describe_the_ci_rules():
    root = Path(__file__).resolve().parents[1]
    for name in ("server/static/api.md", "skills/tt/references/api.md", "docs/gate-failure-rules.md"):
        text = (root / name).read_text()
        assert SLOW in text and "TT_STALL_GRACE_CI_RUNNING_LONG" in text and "AHN9" in text, name
