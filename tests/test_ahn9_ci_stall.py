"""MB4Z06HD-AHN9: CI가 도는 동안은 review-not-issued를 알리지 않는다.

probe 한 주기(run_once: 관측 → 판정 → 실행 → 정체 판정)를 실제 서버 API로 돌리고 gh만 흉내 낸다.
시간은 서버에 남은 시각을 뒤로 밀어(age) 흘려보낸다."""
import itertools
import random
import re
import sqlite3
import time
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import db
import probe.cards as cards
import probe.core as core
import stalls
from app import create_app
from delivery import ci_state, readiness
from probe.providers import inspect_delivery
from test_dksh_stalls import _hook_agent
from test_pr_delivery import HEAD, SPEC, observation, resubmit
from test_tt_lifecycle import approve, submitted

NOT_ISSUED, SLOW = "review-not-issued", "ci-running-long"
RUN, OK, BAD = ["SUCCESS", "IN_PROGRESS"], ["SUCCESS", "SUCCESS"], ["SUCCESS", "FAILURE"]
ENDED_BADLY = ["CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE", "ERROR"]


@pytest.fixture(autouse=True)
def no_background_judging(monkeypatch):
    """client가 띄우는 알림 워커를 끈다. 워커는 5초마다 정체를 판정하므로, age()와 cycle() 사이에
    끼면 결과가 달라진다. 워커가 필요한 시험은 ProbeDown으로 켜고, 끼어드는 판정은 watch_once로
    자리를 정해 부른다."""
    monkeypatch.setenv("TT_NOTIFY_WORKER", "0")


@pytest.fixture(autouse=True)
def fresh_probe(monkeypatch):
    """probe가 기억하는 관측 순서는 프로세스에 남는다 — 시험마다 새로 시작한다."""
    monkeypatch.setattr(core, "_last_at", 0.0, raising=False)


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
        if path == "/stalls/sweep":
            self.check_open(r.json())
        return r.json()

    def check_open(self, answer):
        """판정 직후에는 응답·GET /stalls의 열린 수가 같고, 열린 CI 정체는 모두 현재 제출물의 것이다."""
        now = self.client.get("/stalls").json()
        assert answer["open"] == now["metrics"]["open"] == len(now["items"])
        for s in now["items"]:
            if s["rule"] in (NOT_ISSUED, SLOW):
                assert s["key"].endswith(":" + self.get({"id": s["issue_id"]})["review_subject"][-12:]), s["key"]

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


def fixer_is_the_assignee(client, monkeypatch):
    """담당자가 CI 수정 에이전트 자신이면 수정 발령이 나간다(G7VQ)."""
    _hook_agent(client, "worker")
    monkeypatch.setenv("TT_CI_FIX_AGENT", "worker")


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


def auto_linked(client, world, monkeypatch):
    """보고에 PR이 없어 브랜치로 자동 연결되는 카드. lists: 저장소 → PR 목록, None이면 목록 조회 실패."""
    issue = submitted(client)
    gh = world.gh
    lists = {"example/project": [
        {"number": 124, "headRefName": f"tt/{issue['id']}-x", "headRefOid": HEAD, "baseRefName": "main",
         "title": "PR", "isDraft": False, "labels": [], "statusCheckRollup": []}], "example/other": []}

    def listed(*a):
        repo = a[a.index("--repo") + 1] if "--repo" in a else None
        if a[:2] != ("pr", "list") or repo not in lists:
            return gh(*a)
        if lists[repo] is None:
            raise RuntimeError("gh pr list 실패")
        return lists[repo]
    monkeypatch.setattr(core, "gh_json", listed)
    monkeypatch.setattr(cards, "gh_json", listed)
    monkeypatch.setattr(core, "_repos_default", lambda: list(lists))
    return issue, lists


def record(client, issue):
    con = sqlite3.connect(client.app.state.db_path)
    try:
        return con.execute("SELECT state, unknown_since IS NOT NULL FROM ci_states WHERE issue_id=?",
                           (issue["id"],)).fetchone()
    finally:
        con.close()


def test_failed_pr_list_is_not_a_missing_pr(client, world, monkeypatch):
    """자동 연결된 PR의 목록 조회가 한 번 실패해도 알리지 않고 진행 시계도 지킨다(리뷰 22376)."""
    issue, lists = auto_linked(client, world, monkeypatch)
    pr = lists["example/project"]
    world.cycle(RUN)
    world.age(10)
    world.cycle()
    lists["example/project"] = None
    world.cycle()
    assert world.alerts(issue) == [] and record(client, issue) == ("pending", 1)
    lists["example/project"] = pr
    world.cycle()
    assert record(client, issue) == ("pending", 0)
    world.age(21)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_lasting_pr_list_failure_is_a_lookup_failure(client, world, monkeypatch):
    issue, lists = auto_linked(client, world, monkeypatch)
    world.cycle(RUN)
    world.age(10)
    lists["example/project"] = None
    world.cycle()
    world.age(6)
    world.cycle()
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


def test_pr_gone_from_a_readable_list_ends_the_ci_wait(client, world, monkeypatch):
    """목록을 제대로 읽었는데 PR이 없어졌으면 CI를 기다리는 것이 아니다. 전과 같이 제출 때부터 센다."""
    issue, lists = auto_linked(client, world, monkeypatch)
    world.cycle(RUN)
    world.age(10)
    lists["example/project"] = []
    world.cycle()
    assert record(client, issue) == ("other", 0) and world.alerts(issue) == [NOT_ISSUED]


def test_other_repo_list_failure_does_not_hide_a_linked_pr(client, world, monkeypatch):
    issue, lists = auto_linked(client, world, monkeypatch)
    lists["example/other"] = None
    world.cycle(RUN)
    assert record(client, issue) == ("pending", 0)
    world.cycle(OK)
    assert record(client, issue) == ("passed", 0)


def test_unreadable_patch_id_does_not_reset_the_ci_clock(client, world, monkeypatch):
    """rebase로 head가 바뀐 PR에서 patch-id를 못 읽은 것도 조회 실패다. 'PR 대상 변경'이 아니다."""
    issue = card(client)
    world.head = "b" * 40
    ids = {HEAD: "same", world.head: "same"}
    monkeypatch.setattr(core, "patch_ids_for",
                        lambda repo, base, shas: {(repo, s): ids[s] for s in shas if ids.get(s)})
    world.cycle(RUN)
    world.age(10)
    ids[world.head] = None
    world.cycle()
    assert world.alerts(issue) == [] and record(client, issue) == ("pending", 1)
    ids[world.head] = "different"  # 읽어 보니 정말 다른 변경이면 CI 대기가 아니다
    world.cycle()
    assert record(client, issue) == ("other", 0) and world.alerts(issue) == [NOT_ISSUED]


def test_auto_linked_pr_is_treated_the_same(client, world, monkeypatch):
    """보고에 PR이 없어 브랜치로 자동 연결된 카드도 같은 CI 상태로 판단한다."""
    issue, _ = auto_linked(client, world, monkeypatch)
    world.cycle()
    world.age(10)
    world.cycle()
    assert world.alerts(issue) == []
    world.cycle(OK)
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


# --- 기준 1·4: 끝난 체크와 도는 체크가 섞였을 때(리뷰 22442) ---

CHECKS = {"pending": ["IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED", "EXPECTED"],
          "failed": ["FAILURE", *ENDED_BADLY], "unknown": ["모르는값"],
          "skipped": ["SKIPPED", "SKIPPING", "NEUTRAL"], "passed": ["SUCCESS"]}


@pytest.mark.parametrize("rollup", [False, True])
def test_every_mix_of_checks_is_running_until_the_last_one_ends(world, rollup):
    """체크 상태 1~3개의 모든 조합. 하나라도 돌면 '진행 중'이고, 모두 성공일 때만 보류가 없다."""
    world.rollup = rollup
    kind = {s: k for k, states in CHECKS.items() for s in states}
    for n in (1, 2, 3):
        for states in itertools.combinations_with_replacement(kind, n):
            world.ci = list(states)
            seen = inspect_delivery(SPEC, world.gh)
            kinds = {kind[s] for s in states}
            assert ci_state(SPEC, seen) == next(k for k in CHECKS if k in kinds), states
            assert (readiness(SPEC, seen) is None) == (kinds == {"passed"}), states
            if "failed" in kinds:  # 보류 사유는 전과 같이 실패가 먼저다
                assert readiness(SPEC, seen) == "CI 실패 — 완료 보류", states


@pytest.mark.parametrize("rollup", [False, True])
@pytest.mark.parametrize("ended", ["CANCELLED", "TIMED_OUT", "SKIPPED", "FAILURE", "FAILURE-noted"])
def test_ci_is_running_while_any_check_runs(client, world, monkeypatch, ended, rollup):
    if ended == "FAILURE":
        monkeypatch.setenv("TT_CI_FIX_AGENT", "")
    noted, ended, world.rollup = ended == "FAILURE-noted", ended.split("-")[0], rollup
    issue = card(client)
    world.cycle(RUN)
    world.age(10)
    world.cycle([ended, "IN_PROGRESS"])
    assert len(world.probe_notes(issue, "[CI:fail]")) == noted  # 실패를 알리는 시점은 그대로
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(15)
    world.cycle()
    world.cycle()
    assert world.alerts(issue) == [SLOW]
    # 마지막 체크가 끝난 때부터 다시 5분을 센다. [CI:fail]이 나갔으면 알리지 않는다
    world.cycle([ended, "SUCCESS"])
    world.age(4)
    world.cycle()
    assert world.alerts(issue) == [SLOW] and world.stalls(issue, SLOW)[0]["resolved_at"]
    world.age(2)
    world.cycle()
    assert world.alerts(issue) == ([SLOW] if noted else [SLOW, NOT_ISSUED])


@pytest.mark.parametrize("seed", range(4))
def test_random_ci_timelines_follow_the_criteria(client, world, seed):
    """1분마다 관측하는 무작위 CI 흐름에서, 원래 체크 목록만으로 완료 기준을 다시 계산해 비교한다."""
    rng = random.Random(seed)
    issue = card(client)
    kind = {s: k for k, states in CHECKS.items() for s in states}
    ends = ["SUCCESS", "SUCCESS", "SKIPPED", "CANCELLED", "TIMED_OUT"]
    checks, left, blind, kind_now, since, gap = [], 0, 0, None, 0, None
    for t in range(60):
        if left == 0:  # 다음 구간: 도는 구간은 길게, 끝난 구간은 짧게
            running = kind_now != "pending" or rng.random() < 0.3
            checks = [rng.choice(ends) for _ in range(2)] + (["IN_PROGRESS"] if running else [])
            left = rng.choice([8, 20, 40]) if running else rng.choice([3, 8])
        left -= 1
        if blind == 0 and rng.random() < 0.08:
            blind = rng.choice([1, 3, 7])
        world.rollup = rng.random() < 0.5
        world.cycle(None if blind else checks)
        if blind:
            blind -= 1
            gap = t if gap is None else gap
        else:
            now_kind = next(k for k in CHECKS if k in {kind[s] for s in checks})
            if now_kind != kind_now:
                kind_now, since, told = now_kind, t, len(world.alerts(issue))
            gap = None
        opened = [s["rule"] for s in client.get("/stalls").json()["items"]]
        where = (seed, t, checks, kind_now, since, gap, opened)
        assert len(opened) <= 1, where
        if kind_now == "pending":
            if gap is None:
                assert opened == ([SLOW] if t - since >= 30 else []), where
            elif t - gap < 5:
                assert NOT_ISSUED not in opened, where
            if t - since >= 30 or (gap is not None and t - gap >= 5):
                assert len(world.alerts(issue)) > told, where  # 기한이 지난 대기는 꼭 알렸다
        elif kind_now:
            assert opened == ([NOT_ISSUED] if t - since >= 5 else []), where
        world.age(1)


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

@pytest.mark.parametrize("who,delegated", [("owner", False), ("nobody", True), ("fixer", True)])
def test_failed_ci_of_a_submission_is_delegated_only_without_an_owner(client, world, monkeypatch, who, delegated):
    """G7VQ: 담당자가 있는 review 카드의 CI 실패는 담당자에게만 알린다."""
    issue = card(client)
    if who == "nobody":
        assert client.patch(f"/issues/{issue['id']}", json={"assignee": ""}).status_code == 200
    elif who == "fixer":
        fixer_is_the_assignee(client, monkeypatch)
    for _ in range(3):
        world.cycle(BAD)
    con = sqlite3.connect(client.app.state.ctx.db_path)
    sent = [r[0] for r in con.execute("SELECT message FROM dispatches WHERE issue_id=? AND message LIKE '%CI 실패%'",
                                      (issue["id"],))]
    con.close()
    assert len(sent) == delegated
    note, = [c["body"] for c in world.get(issue)["comments"] if "[tt-ci-fix " in c["body"]]
    assert note.startswith("[CI:fail] @worker #") == (who != "nobody")
    assert ("위임" in note) == delegated


def ci_notices(world, issue):
    return len(world.probe_notes(issue, "[CI:fail]"))


@pytest.mark.parametrize("how", ["resubmit", "submitted-after-in-progress-notice", "auto-linked"])
def test_same_failed_head_is_told_once_across_submissions(client, world, monkeypatch, how):
    """리뷰 23413: 제출물이 바뀌어도 같은 PR head의 실패는 담당자에게 한 번만 알린다. 정체 알림과
    보류 코멘트도 겹치지 않는다. 새 head와 새 담당자에게는 다시 알린다."""
    if how == "auto-linked":
        issue, lists = auto_linked(client, world, monkeypatch)
    else:
        issue = card(client)
    if how == "submitted-after-in-progress-notice":  # 제출 전에 in_progress에서 이미 알린 head
        note = f"[CI:fail] @worker #124 — c1 확인하라\n[ci-fix-ip a1 #124/{HEAD[:8]}] PR#124 CI 실패"
        client.post(f"/issues/{issue['id']}/comments", json={"author": "probe", "body": note})
    for commands in (None, "v2", "v3"):
        if commands:
            resubmit(client, world.get(issue), commands=commands)
        for _ in range(3):
            world.cycle(BAD)
            world.age(6)
        assert ci_notices(world, issue) == 1, commands
    assert world.alerts(issue) == [] and not world.probe_notes(issue, "[tt-delivery-hold-")
    client.patch(f"/issues/{issue['id']}", json={"assignee": "other"})
    world.cycle()
    assert ci_notices(world, issue) == 2
    world.head = HEAD[:8] + "c" * 32  # 앞 8자리가 같아도 다른 head다(리뷰 23558)
    if how == "auto-linked":
        lists["example/project"][0]["headRefOid"] = world.head
    else:
        resubmit(client, world.get(issue), dict(SPEC, head_sha=world.head))
    world.cycle()
    world.cycle()
    assert ci_notices(world, issue) == 3


@pytest.mark.parametrize("who,old,kept", [  # old: G7VQ 전의 서버가 남긴 본문. kept: 그것으로 처리가 끝났는지
    ("", "위임", True), ("fixer", "위임", True), ("worker", "위임", True),
    ("", "위임 실패", True), ("fixer", "위임 실패", False), ("worker", "위임 실패", False),
    ("worker", "자동 연결", False)])  # 제출물이 head를 정하지 않아 같은 head인지 알 수 없다
def test_comment_written_before_g7vq_still_counts_for_its_submission(client, world, monkeypatch, who, old, kept):
    """리뷰 23608: 전의 review 코멘트에는 head가 없다. 제출물에 PR head가 적혀 있으면 같은 제출물은 같은 head다."""
    issue = auto_linked(client, world, monkeypatch)[0] if old == "자동 연결" else card(client)
    if who == "fixer":
        fixer_is_the_assignee(client, monkeypatch)
    client.patch(f"/issues/{issue['id']}", json={"assignee": "worker" if who else ""})
    world.ci = BAD
    marker = f"[tt-ci-fix {world.get(issue)['review_subject']}]"
    body = (f"{marker} dispatch 실패(worker offline) — 사람 판단 대기 — 재위임 실패" if old == "위임 실패" else
            (f"[CI:fail] @worker #124 — c1 확인하라\n" if who else "") + f"{marker} PR#124 CI 실패 — x(agy) review+수정 위임")
    client.post(f"/issues/{issue['id']}/comments", json={"author": "probe", "body": body})
    for _ in range(2):
        world.cycle()
    notes = [c["body"] for c in world.get(issue)["comments"] if marker in c["body"]]
    assert len(notes) == (1 if kept else 2)
    con = sqlite3.connect(client.app.state.ctx.db_path)
    sent, = con.execute("SELECT count(*) FROM dispatches WHERE issue_id=? AND message LIKE '%CI 실패%'", (issue["id"],)).fetchone()
    con.close()
    assert sent == (not kept and who == "fixer")


@pytest.mark.parametrize("fixer_running", [False, True])
def test_failed_ci_with_notice_is_not_alerted_again(client, world, monkeypatch, fixer_running):
    issue = card(client)
    if fixer_running:
        fixer_is_the_assignee(client, monkeypatch)
    world.cycle()
    world.cycle(BAD)
    assert len(world.probe_notes(issue, "[CI:fail]")) == 1
    holds = world.probe_notes(issue, "[tt-delivery-hold-")
    if fixer_running:  # 수정 발령이 전달돼 카드를 점유한 상태
        con = sqlite3.connect(client.app.state.ctx.db_path)
        assert con.execute("UPDATE dispatches SET status='ok', run_state='running'").rowcount == 1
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
        fixer_is_the_assignee(client, monkeypatch)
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


def test_notice_for_an_older_head_does_not_silence(client, world, monkeypatch):
    issue = card(client)
    fixer_is_the_assignee(client, monkeypatch)
    world.cycle(BAD)
    assert world.probe_notes(issue, "[CI:fail]")
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.execute("UPDATE dispatches SET run_state='finished'")
    con.commit()
    con.close()
    world.fail_dispatch = True
    world.head = "c" * 40
    resubmit(client, world.get(issue), dict(SPEC, head_sha=world.head))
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


class ProbeDown:
    """같은 DB로 다시 띄운 서버. probe는 매번 실패하고, 정체 판정을 POST로 부르는 곳도 없다."""

    def __init__(self, world, monkeypatch):
        self.world, self.errors = world, []

        def boom(url):
            self.errors.append(1)
            raise RuntimeError("snapshot 실패")
        monkeypatch.setattr(core, "snapshot", boom)
        monkeypatch.setenv("TT_PROBE_INTERVAL", "1")
        monkeypatch.setenv("TT_NOTIFY_WORKER", "1")
        self.path = world.client.app.state.db_path

    def run(self, until, timeout=6):
        with TestClient(create_app(self.path)) as server:
            end = time.time() + timeout
            while time.time() < end and not (self.errors and until(server)):
                time.sleep(0.05)
            assert self.errors, "probe가 실패하지 않음 — 시험이 의도한 상황이 아니다"
            polls = server.app.state.notify_entry["polls"]
            while time.time() < end and server.app.state.notify_entry["polls"] < polls + 4:
                time.sleep(0.05)  # 몇 번 더 돌아도 늘지 않는지


def test_server_reports_slow_ci_while_the_probe_is_down(client, world, monkeypatch):
    issue = card(client)
    world.cycle()
    world.age(31)
    ProbeDown(world, monkeypatch).run(lambda _: world.alerts(issue))
    assert world.alerts(issue) == [SLOW]
    assert len(world.stalls(issue, SLOW)) == 1


def test_server_waits_for_the_limit_while_the_probe_is_down(client, world, monkeypatch):
    issue = card(client)
    world.cycle()
    world.age(29)
    ProbeDown(world, monkeypatch).run(lambda _: True)
    assert world.alerts(issue) == []


@pytest.mark.parametrize("ci", [OK, BAD, ["CANCELLED"]], ids=str)
def test_first_observation_after_a_stop_does_not_erase_the_record(client, world, ci):
    """probe가 돌아와 처음 본 CI가 끝나 있어도, 상한을 넘긴 기록은 한 번 알리고 해소한다."""
    issue = card(client)
    world.cycle()
    world.age(31)
    world.cycle(ci)
    world.cycle()
    assert world.alerts(issue) == [SLOW]
    assert world.stalls(issue, SLOW)[0]["resolved_at"]


def watch_once(client):
    con = db.connect(client.app.state.db_path)
    try:
        return stalls.watch(con, client.app.state.db_path)
    finally:
        con.close()


@pytest.mark.parametrize("watched", [True, False])
@pytest.mark.parametrize("back", [OK, RUN, ["CANCELLED"]], ids=str)
def test_lookup_failure_due_first_is_kept_when_the_probe_returns(client, world, monkeypatch, watched, back):
    """조회 실패 유예와 진행 상한이 probe가 멈춘 사이 모두 지났다. 먼저 끝난 조회 실패가 한 번
    남는다(리뷰 22376). 알림 워커가 먼저 보든, 돌아온 probe가 먼저 보든 같다."""
    monkeypatch.setenv("TT_PROBE_INTERVAL", "60")
    issue = card(client)
    world.cycle(RUN)
    world.age(24.75)
    world.cycle(None)
    world.age(5.5)
    if watched:
        watch_once(client)
        assert world.alerts(issue) == [NOT_ISSUED]
    world.cycle(back)
    assert world.alerts(issue)[:1] == [NOT_ISSUED]
    assert world.alerts(issue)[1:] == ([SLOW] if back is RUN else [])
    assert world.stalls(issue)[0]["resolved_at"]


@pytest.mark.parametrize("watched", [True, False])
def test_running_limit_due_first_is_kept_when_the_probe_returns(client, world, watched):
    issue = card(client)
    world.cycle(RUN)
    world.age(28)
    world.cycle(None)
    world.age(6)
    if watched:
        watch_once(client)
    world.cycle(OK)
    assert world.alerts(issue) == [SLOW] and world.stalls(issue, SLOW)[0]["resolved_at"]


@pytest.mark.parametrize("before", [OK, ["SUCCESS", "SKIPPED"]], ids=str)
def test_finished_ci_wait_is_kept_when_ci_reruns(client, world, before):
    """끝난 CI의 유예가 지난 채 probe가 돌아와 다시 도는 CI를 봐도, 지난 대기는 한 번 남는다."""
    issue = card(client)
    world.cycle(before)
    world.age(6)
    world.cycle(RUN)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED] and world.stalls(issue)[0]["resolved_at"]


def test_returning_probe_does_not_alert_unexpired_or_replaced_records(client, world):
    issue = card(client)
    world.cycle(RUN)
    world.cycle(None)
    world.age(4)
    world.cycle(RUN)
    assert world.alerts(issue) == []
    world.cycle(None)
    world.age(40)
    resubmit(client, issue, SPEC)  # 앞 제출물의 기록은 새 제출물의 대기가 아니다
    world.age(6)
    world.cycle(RUN)
    assert world.alerts(issue) == []


@pytest.mark.parametrize("ci", [RUN, None], ids=str)
@pytest.mark.parametrize("at", ["before", "right-after", "later"])
def test_watch_between_steps_does_not_use_the_previous_submission(client, world, ci, at):
    """알림 워커의 판정이 재제출 앞뒤 어디에 끼어도, 앞 제출물의 기록으로 새 제출물을 판정하지 않는다."""
    issue = card(client)
    world.cycle(RUN)
    world.cycle(ci)
    world.age(40)
    old = [SLOW] if ci else [NOT_ISSUED]
    if at == "before":  # 이때는 앞 제출물이 현재 제출물이고 기한이 지났으므로 알리는 것이 맞다
        watch_once(client)
        assert world.alerts(issue) == old
    resubmit(client, world.get(issue), commands="다시 만든 것")
    if at == "right-after":
        assert watch_once(client) is None
    world.age(6)
    if at == "later":
        assert watch_once(client) is None
    world.cycle(RUN)
    assert world.alerts(issue) == (old if at == "before" else [])


def test_returning_probe_judges_only_the_cards_whose_record_expired(client, world):
    """probe가 멈춘 사이 새로 제출돼 아직 관측한 적 없는 카드를, 다른 카드의 지난 기록 때문에 알리지 않는다."""
    old = card(client)
    world.cycle(RUN)
    world.cycle(None)
    new = card(client)
    world.age(6)
    world.cycle(RUN)
    assert world.alerts(old) == [NOT_ISSUED] and world.alerts(new) == []


@pytest.mark.parametrize("seed", range(12))
def test_random_outages_never_lose_or_double_an_expired_wait(client, world, seed):
    """진행 중에 조회 실패와 probe 중단이 무작위로 겹쳐도, 기한이 먼저 지난 규칙 하나가 꼭 남는다."""
    rng = random.Random(seed)
    issue = card(client)
    gap = rng.choice([0, rng.uniform(1, 12)])
    running = rng.uniform(15, 29) if gap else rng.uniform(20, 40)
    world.cycle(RUN)
    world.age(running)
    if gap:
        world.cycle(None)
        world.age(gap)
    if rng.random() < 0.5:
        watch_once(client)
    world.cycle(OK)
    now = running + gap
    lookup, slow = gap >= 5, now >= 30
    first = NOT_ISSUED if lookup and (not slow or running + 5 <= 31) else SLOW if slow else None
    assert world.alerts(issue) == ([first] if first else []), (running, gap)


def test_stopped_and_resumed_probe_alerts_once(client, world, monkeypatch):
    issue = card(client)
    world.cycle()
    world.age(31)
    with monkeypatch.context() as down:
        ProbeDown(world, down).run(lambda _: world.alerts(issue))
    world.cycle()
    world.cycle(OK)
    assert world.alerts(issue) == [SLOW]


def test_other_rules_are_also_judged_when_the_probe_stops(client, world, monkeypatch):
    """probe가 멈추면 다른 정체도 판정되지 않던 것은 같은 잘못이다. 멈춘 것이 확실할 때만 이어받는다."""
    issue = card(client, {"mode": "report"})
    world.age(6)
    path = client.app.state.db_path
    con = db.connect(path)
    monkeypatch.setenv("TT_PROBE_INTERVAL", "30")
    try:
        stalls.swept(path)
        assert stalls.watch(con, path) is None and world.alerts(issue) == []  # probe가 방금 판정했다
        stalls._last_sweep[path] -= 299
        assert stalls.watch(con, path) is None and world.alerts(issue) == []
        stalls._last_sweep[path] -= 2
        assert stalls.watch(con, path) is not None
        assert stalls.watch(con, path) is None  # 멈춘 동안에도 전체 판정은 1분에 한 번이다
        stalls._last_sweep[path] -= 61
        assert stalls.watch(con, path) is not None
        assert world.alerts(issue) == [NOT_ISSUED]
        # probe를 쓰지 않는 서버는 전과 같이 스스로 판정하지 않는다
        other = card(client, {"mode": "report"})
        world.age(6)
        monkeypatch.setenv("TT_PROBE_INTERVAL", "0")
        stalls._last_sweep[path] -= 10000
        stalls.watch(con, path)
        assert world.alerts(other) == []
    finally:
        con.close()


def watch_with(client, change, at):
    """watch가 잠금을 얻기 전에 실행하는 SQL 가운데 at번째 직전에, 다른 연결로 change를 끝낸다.
    (판정 결과, 끼워 넣었는지)를 돌려준다. 잠금을 얻은 뒤에는 다른 연결이 쓸 수 없다."""
    con, seen = db.connect(client.app.state.db_path), []

    def trace(sql):
        if len(seen) == at:
            con.set_trace_callback(None)
            change()
        seen.append(sql)
        if sql.startswith("BEGIN"):
            con.set_trace_callback(None)
    con.set_trace_callback(trace)
    try:
        return stalls.watch(con, client.app.state.db_path), len(seen) > at
    finally:
        con.close()


@pytest.mark.parametrize("change", ["assignee", "acceptance", "resubmit", "passed", "reviewed"])
@pytest.mark.parametrize("ci", [RUN, None], ids=str)
def test_change_before_the_lock_is_judged_as_it_is_now(client, world, change, ci):
    """알림 워커가 판정할 카드를 고르는 중에 카드나 CI 기록이 바뀌면, 바뀐 것으로 판정한다(리뷰 22597)."""
    def apply(issue):
        if change == "resubmit":
            resubmit(client, world.get(issue), commands="v2")
        elif change == "passed":  # probe가 먼저 판정했다 — 지난 대기는 그쪽이 한 번 알린다
            world.cycle(OK)
        elif change == "reviewed":
            client.post(f"/issues/{issue['id']}/claim-review", json={"agent": "codex"})
        else:
            client.patch(f"/issues/{issue['id']}",
                         json={change: {"assignee": "other", "acceptance": "완료 기준: 바뀜"}[change]})
    if change == "reviewed":
        _hook_agent(client, "codex")
    at, injected = 0, True
    while injected:
        issue = card(client)
        world.ci = RUN
        world.cycle()
        world.cycle(ci)
        world.age(31)
        _, injected = watch_with(client, lambda: apply(issue), at)
        if injected:
            assert world.alerts(issue) == ([] if change != "passed" else [SLOW if ci else NOT_ISSUED]), at
        client.patch(f"/issues/{issue['id']}", json={"state": "cancelled"})
        at += 1
    assert at >= 3  # 잠금 전 SQL이 적어도 둘(카드 고르기, BEGIN)은 있었다


def test_probe_coming_back_before_the_lock_stops_the_takeover(client, world, monkeypatch):
    """probe가 멈춘 줄 알고 전체를 판정하려는 순간 probe가 돌아왔으면, 이어받지 않는다."""
    monkeypatch.setenv("TT_PROBE_INTERVAL", "30")
    issue, path = card(client), client.app.state.db_path
    world.cycle(RUN)
    world.age(10)
    stalls._last_sweep[path] = time.monotonic() - 1000

    def back():
        world.cycle(RUN)
        client.patch(f"/issues/{issue['id']}", json={"assignee": "other"})
    out, injected = watch_with(client, back, 0)
    assert injected and out is None and world.alerts(issue) == []


def test_probe_sweep_is_marked_before_it_commits(client, world, monkeypatch):
    """probe의 판정이 커밋되면 곧바로 잠금을 얻는 워커가 있으므로, 표시는 커밋 전에 남아야 한다."""
    locked = []

    def swept(path):
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            locked.append(path)
        finally:
            other.close()
    monkeypatch.setattr(stalls, "swept", swept)
    world.cycle()
    assert locked == [client.app.state.db_path]


def test_probe_sweep_tells_the_server_it_is_alive(client, world):
    path = client.app.state.db_path
    stalls._last_sweep[path] = 0.0
    world.cycle()
    assert time.monotonic() - stalls._last_sweep[path] < 30


def test_failing_judgement_does_not_stop_notifications(client, world, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("판정 실패")
    monkeypatch.setattr(stalls, "watch", broken)
    con = sqlite3.connect(client.app.state.db_path)
    done = lambda: con.execute("SELECT COUNT(*) FROM events WHERE notified<>1").fetchone()[0] == 0
    con.execute("INSERT INTO events (kind, entity, entity_id, ts, notified) "
                "VALUES ('comment.added','issue','X',?,0)", (db.now(),))
    con.commit()
    ProbeDown(world, monkeypatch).run(lambda _: done())
    assert done()
    con.close()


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


def test_one_wait_is_not_alerted_by_both_rules(client, world):
    """조회 실패 5분과 진행 30분이 같은 때 차면 조회 실패만 알린다(리뷰 22296의 순서 그대로)."""
    issue = card(client)
    world.cycle()
    world.age(25)
    world.cycle(None)
    world.age(6)
    for _ in range(3):
        world.cycle(None)
    assert world.alerts(issue) == [NOT_ISSUED]
    # 진행 시작 시각은 남아 있어, 조회가 되살아나면 상한을 넘긴 것을 바로 안다
    world.cycle(RUN)
    assert world.alerts(issue) == [NOT_ISSUED, SLOW]
    # 같은 진행 구간에서 조회가 다시 끊겨도 또 알리지 않는다
    world.age(6)
    world.cycle(None)
    world.age(6)
    world.cycle(None)
    assert world.alerts(issue) == [NOT_ISSUED, SLOW]


def shift_gap(client, seconds):
    """조회 실패가 시작된 시각만 옮긴다 — 관측이 초 경계를 넘긴 경우를 우연에 맡기지 않는다."""
    con = sqlite3.connect(client.app.state.db_path)
    at, = con.execute("SELECT unknown_since FROM ci_states").fetchone()
    at = datetime.fromisoformat(at) + timedelta(seconds=seconds)
    con.execute("UPDATE ci_states SET unknown_since=?", (at.strftime("%Y-%m-%dT%H:%M:%S%z"),))
    con.commit()
    con.close()


@pytest.mark.parametrize("late", [-40, 0, 1, 40])
@pytest.mark.parametrize("watched", [False, True])
def test_deadlines_within_a_probe_cycle_count_as_the_same_moment(client, world, late, watched):
    issue = card(client)
    world.cycle(RUN)
    world.age(25)
    world.cycle(None)
    shift_gap(client, late)
    world.age(6)
    if watched:
        watch_once(client)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


def test_open_slow_alert_is_not_taken_over_by_a_near_deadline(client, world):
    """상한이 먼저 차서 이미 알렸으면, 몇 초 뒤 조회 실패 유예가 차도 또 알리지 않는다."""
    issue = card(client)
    world.cycle(RUN)
    world.age(25)
    world.cycle(None)
    shift_gap(client, 40)
    world.age(5)
    watch_once(client)
    assert world.alerts(issue) == [SLOW]
    world.age(1)
    watch_once(client)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_slow_alert_keeps_the_wait_when_lookup_fails_later(client, world):
    issue = card(client)
    world.cycle()
    world.age(31)
    world.cycle()
    world.cycle(None)
    world.age(10)
    world.cycle(None)
    assert world.alerts(issue) == [SLOW] and not world.stalls(issue, SLOW)[0]["resolved_at"]


def test_repeated_lookup_failure_is_told_once_per_run(client, world):
    issue = card(client)
    world.cycle()
    for _ in range(2):
        world.cycle(None)
        world.age(6)
        world.cycle(None)
        world.cycle(RUN)
    assert world.alerts(issue) == [NOT_ISSUED]
    world.cycle(["CANCELLED"])  # 다시 돌린 CI는 새 구간이다
    world.cycle(RUN)
    world.age(1)
    world.cycle(None)
    world.age(6)
    world.cycle(None)
    assert world.alerts(issue) == [NOT_ISSUED, NOT_ISSUED]


@pytest.mark.parametrize("seed", range(12))
def test_random_ci_histories_never_double_alert(client, world, seed):
    """무작위 순서로 상태와 시간을 바꿔도, 열린 정체는 늘 하나 이하이고 같은 진행 구간에서
    규칙마다 한 번만 알린다."""
    rng = random.Random(seed)
    issue = card(client)
    running, before = False, []
    for _ in range(25):
        ci = rng.choice([RUN, RUN, RUN, None, None, ["CANCELLED"]])
        world.age(rng.choice([1, 4, 6, 12]))
        world.cycle(ci)
        if ci not in (RUN, None):
            running = False
        elif ci is RUN and not running:
            running, before = True, world.alerts(issue)
        rules = [s["rule"] for s in client.get("/stalls").json()["items"] if s["issue_id"] == issue["id"]]
        assert len(rules) <= 1, rules
        if running:
            new = world.alerts(issue)[len(before):]
            assert len(new) == len(set(new)), new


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


# --- 관측은 늦거나 거듭 올 수 있다(리뷰 22550) ---

@pytest.fixture
def sent(world, monkeypatch):
    """probe가 보낸 /stalls/sweep 본문들. before에 함수를 넣으면 보내기 직전에 한 번 부른다."""
    class Sent(list):
        before = None
    out, api = Sent(), world.api

    def capture(url, path, method="GET", body=None):
        if path == "/stalls/sweep":
            out.append(body)
            hook, out.before = out.before, None
            if hook:
                hook()
        return api(url, path, method, body)
    monkeypatch.setattr(core, "api", capture)
    return out


def ci_rows(client):
    con = sqlite3.connect(client.app.state.db_path)
    try:
        return con.execute("SELECT * FROM ci_states ORDER BY issue_id").fetchall()
    finally:
        con.close()


def test_late_observation_of_the_previous_submission_is_ignored(client, world, sent):
    issue = card(client)
    world.cycle(RUN)
    resubmit(client, world.get(issue), commands="v2")
    world.cycle()
    world.age(10)
    rows = ci_rows(client)
    r = client.post("/stalls/sweep", json=sent[0])
    assert r.status_code == 200 and r.json()["detected"] == [] and ci_rows(client) == rows
    world.cycle()
    world.age(21)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


@pytest.mark.parametrize("old,new", [(RUN, OK), (OK, RUN), (None, RUN), (RUN, None)], ids=str)
def test_late_observation_of_the_same_submission_is_ignored(client, world, sent, old, new):
    card(client)
    world.cycle(old)
    world.cycle(new)
    rows = ci_rows(client)
    assert client.post("/stalls/sweep", json=sent[0]).status_code == 200
    assert ci_rows(client) == rows


@pytest.mark.parametrize("change", ["assignee", "acceptance", "resubmit"])
def test_card_changed_between_observation_and_delivery(client, world, sent, change):
    """관측한 뒤 보내기 전에 제출물이 바뀌었다. 새 제출물의 CI는 아직 모르므로 다음 관측까지 미룬다."""
    issue = card(client)
    world.cycle(RUN)
    world.age(10)

    def edit():
        if change == "resubmit":
            resubmit(client, world.get(issue), commands="v2")
        else:
            body = {change: {"assignee": "other", "acceptance": "완료 기준: 바뀜"}[change]}
            assert client.patch(f"/issues/{issue['id']}", json=body).status_code == 200
    sent.before = edit
    world.cycle()
    assert world.alerts(issue) == [] and sent[-1]["ci"][issue["id"]]["subject"] != world.get(issue)["review_subject"]
    world.cycle()
    assert world.alerts(issue) == [] and record(client, issue) == ("pending", 0)
    world.age(31)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_late_observation_is_ignored_when_the_subject_comes_back(client, world, sent):
    """담당자를 바꿨다 되돌리면 옛 관측의 제출물이 다시 현재 것이 된다. 그래도 옛 관측이다."""
    issue = card(client)
    owner = world.get(issue)["assignee"]
    world.cycle(OK)
    for name in ("other", owner):
        client.patch(f"/issues/{issue['id']}", json={"assignee": name})
        if name != owner:
            world.cycle(RUN)
    rows = ci_rows(client)
    assert sent[0]["ci"][issue["id"]]["subject"] == world.get(issue)["review_subject"]
    world.age(6)
    client.post("/stalls/sweep", json=sent[0])
    assert ci_rows(client)[0][:3] == rows[0][:3] and world.alerts(issue) == []


def test_undecided_card_closes_the_stall_of_its_old_subject_and_others_are_judged(client, world, sent):
    """담당자를 바꾸면 제출물이 달라진다. 앞 제출물의 정체는 새 관측을 기다리지 않고 해소한다(리뷰 22759)."""
    issue, other = card(client), card(client)
    world.cycle(OK)
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == world.alerts(other) == [NOT_ISSUED]
    sent.before = lambda: client.patch(f"/issues/{issue['id']}", json={"assignee": "other"})
    world.cycle(RUN)
    assert world.stalls(issue)[0]["resolved_at"] and world.stalls(other)[0]["resolved_at"]
    world.cycle()
    assert world.stalls(issue)[0]["resolved_at"] and world.alerts(issue) == [NOT_ISSUED]


@pytest.mark.parametrize("body", ["stale", "empty"])
def test_undecided_card_keeps_the_open_stall_of_its_current_subject(client, world, sent, body):
    """현재 제출물의 정체는 관측 없이 해소하지 않는다. 다음 관측이 정한다."""
    issue = card(client)
    world.cycle(RUN)
    resubmit(client, world.get(issue), commands="v2")
    world.age(6)
    world.sweep()                               # 관측 없는 수동 판정이 새 제출물의 정체를 열었다
    assert world.alerts(issue) == [NOT_ISSUED]
    r = client.post("/stalls/sweep", json={"stale": sent[0], "empty": {"ci": {}}}[body])
    assert r.json()["resolved"] == [] and not world.stalls(issue)[0]["resolved_at"]
    world.check_open(r.json())
    world.cycle()
    assert world.stalls(issue)[0]["resolved_at"]


@pytest.mark.parametrize("body", ["old-body", "empty-ci", "cycle"])
@pytest.mark.parametrize("change", ["pr", "report", "assignee", "acceptance"])
@pytest.mark.parametrize("ci,minutes,rule", [(RUN, 31, SLOW), (OK, 6, NOT_ISSUED), (None, 6, NOT_ISSUED)],
                         ids=["running", "passed", "lookup-failed"])
def test_stall_of_the_previous_submission_is_closed_before_the_first_observation(client, world, sent, ci, minutes,
                                                                                 rule, change, body):
    """앞 제출물의 정체와 권장 명령이 새 제출물에 남지 않는다(리뷰 22759)."""
    issue = card(client)
    path = f"/issues/{issue['id']}"
    world.cycle(ci)
    world.age(minutes)
    world.cycle()
    assert [s["rule"] for s in client.get("/stalls").json()["items"]] == [rule]

    def edit():
        if change == "pr":
            resubmit(client, world.get(issue), dict(SPEC, number=125), commands="v2")
        elif change == "report":
            resubmit(client, world.get(issue), commands="v2")
        else:
            client.patch(path, json={"assignee": {"assignee": "other"},
                                     "acceptance": {"acceptance": "완료 기준: 바뀜"}}[change])
    if body == "cycle":
        sent.before = edit
        world.cycle(RUN)
    else:
        edit()
        for _ in range(2):                      # 거듭 와도 한 번만 해소한다
            r = client.post("/stalls/sweep", json={"old-body": sent[0], "empty-ci": {"ci": {}}}[body])
            world.check_open(r.json())
    assert client.get("/stalls").json()["items"] == [] and client.get(path + "/why-blocked").status_code == 409
    kinds = [e["kind"] for e in client.get("/events?limit=1000").json()["events"]
             if e["entity_id"] == issue["id"] and e["kind"].startswith("stall.")]
    assert kinds == ["stall.detected", "stall.resolved"]
    world.cycle(RUN)
    assert world.alerts(issue) == [rule] and record(client, issue) == ("pending", 0)
    world.age(31)
    world.cycle()
    assert world.alerts(issue) == [rule, SLOW]
    if change == "pr":
        assert "gh pr checks 125 --repo example/project" in client.get(path + "/why-blocked").json()["next_commands"]


def test_undecided_card_is_still_judged_by_other_rules(client, world, sent):
    """CI를 모르는 카드도 CI와 상관없는 정체는 그 자리에서 판정한다."""
    issue = card(client)
    world.cycle(RUN)

    def change():
        con = sqlite3.connect(client.app.state.db_path)
        con.execute("UPDATE issues SET execution_attempt=2, assignee='other' WHERE id=?", (issue["id"],))
        con.execute("INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, attempt) "
                    "VALUES (?,'old-runner','board','작업','ok','running','2026-12-02T10:00:00+0900',1)",
                    (issue["id"],))
        con.commit()
        con.close()
    sent.before = change
    world.cycle()
    assert "stale-dispatch" in world.alerts(issue) and NOT_ISSUED not in world.alerts(issue)


def set_clock(monkeypatch, offset):
    """probe가 읽는 시계만 offset초 옮긴다."""
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: time.time() + offset, strftime=time.strftime))


def untimed(client, issue):
    """기록된 상태 그대로를 at 없이 한 번 더 보낸다(probe가 아닌 호출자)."""
    row = record(client, issue)
    subject = client.get(f"/issues/{issue['id']}").json()["review_subject"]
    if row and ci_rows(client)[0][1] == subject:
        state = "unknown" if row[1] else row[0]
        r = client.post("/stalls/sweep", json={"ci": {issue["id"]: {"subject": subject, "state": state}}})
        assert r.status_code == 200


def test_untimed_observation_keeps_the_known_order(client, world, sent):
    """at 없는 관측이 끼어도 옛 통과 기록을 다시 받지 않고, 진행 시계도 지킨다(리뷰 22646)."""
    issue = card(client)
    world.cycle(OK)
    world.cycle(RUN)
    world.age(10)
    untimed(client, issue)
    rows = ci_rows(client)
    client.post("/stalls/sweep", json=sent[0])
    assert ci_rows(client) == rows
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == []
    world.age(15)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("delivery,ci,rule", [({"mode": "report"}, RUN, NOT_ISSUED), (SPEC, OK, NOT_ISSUED),
                                              (SPEC, RUN, SLOW)], ids=["no-pr", "passed", "running"])
def test_fast_clock_of_the_previous_submission_does_not_silence(client, world, monkeypatch, delivery, ci, rule,
                                                                restarted):
    """앞 제출물을 볼 때 시계가 한 시간 빨랐다가 돌아왔다. 새 제출물의 정상 관측은 받는다(리뷰 22646)."""
    monkeypatch.setenv("TT_PROBE_INTERVAL", "30")
    issue = card(client)
    set_clock(monkeypatch, 3600)
    world.cycle(RUN)
    issue = resubmit(client, world.get(issue), delivery)
    set_clock(monkeypatch, 0)
    if restarted:
        core._last_at = 0.0
    for minutes in (0, 6, 25, 5):
        world.age(minutes)
        world.cycle(ci)
        watch_once(client)
        assert ci_rows(client)[0][1] == issue["review_subject"]
    assert world.alerts(issue) == [rule]


def test_clock_going_back_does_not_drop_later_observations(client, world, monkeypatch):
    """같은 제출물을 보는 중에 시계가 뒤로 갔다. 상태가 바뀐 것을 그 주기에 받는다."""
    issue = card(client)
    set_clock(monkeypatch, 3600)
    world.cycle(RUN)
    set_clock(monkeypatch, 0)
    world.age(10)
    world.cycle(OK)
    assert record(client, issue) == ("passed", 0)
    world.age(6)
    world.cycle()
    assert world.alerts(issue) == [NOT_ISSUED]


def test_restarted_probe_learns_the_order_from_the_server(client, world, monkeypatch):
    issue = card(client)
    set_clock(monkeypatch, 3600)
    world.cycle(RUN)
    set_clock(monkeypatch, 0)
    core._last_at = 0.0
    world.cycle(OK)
    world.cycle(OK)
    assert record(client, issue) == ("passed", 0)


def test_order_grows_even_when_the_answer_is_lost(client, world, sent, monkeypatch):
    """서버는 받았지만 probe가 응답을 못 받았다. 시계가 뒤로 가도 다음 관측은 더 크다."""
    issue = card(client)
    set_clock(monkeypatch, 3600)
    capture = core.api

    def lost(url, path, *a):
        out = capture(url, path, *a)
        if path == "/stalls/sweep":
            raise TimeoutError
        return out
    monkeypatch.setattr(core, "api", lost)
    world.cycle(RUN)
    monkeypatch.setattr(core, "api", capture)
    set_clock(monkeypatch, 0)
    world.cycle(OK)
    assert sent[1]["at"] > sent[0]["at"] and record(client, issue) == ("passed", 0)


def test_late_observation_is_ignored_after_a_fast_clock_and_a_return(client, world, sent, monkeypatch):
    """A(시계가 빠름) → B(정상 시계) → 다시 A. A의 옛 관측은 버리고 새 관측은 받는다."""
    issue = card(client)
    owner = world.get(issue)["assignee"]
    set_clock(monkeypatch, 3600)
    world.cycle(OK)
    set_clock(monkeypatch, 0)
    client.patch(f"/issues/{issue['id']}", json={"assignee": "other"})
    core._last_at = 0.0                         # 그사이 probe가 다시 시작해 정상 시계로 보낸다
    world.cycle(RUN)
    client.patch(f"/issues/{issue['id']}", json={"assignee": owner})
    assert sent[0]["ci"][issue["id"]]["subject"] == world.get(issue)["review_subject"]
    world.age(6)
    rows = ci_rows(client)
    client.post("/stalls/sweep", json=sent[0])
    assert ci_rows(client) == rows and world.alerts(issue) == []
    world.cycle(RUN)
    assert record(client, issue) == ("pending", 0) and ci_rows(client)[0][1] == sent[0]["ci"][issue["id"]]["subject"]


def test_infinite_order_does_not_block_later_observations(client, world):
    issue = card(client)
    body = '{"at": 1e999, "ci": {"%s": {"subject": "%s", "state": "pending"}}}' % (issue["id"], issue["review_subject"])
    r = client.post("/stalls/sweep", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 200 and r.json()["at"] is None and record(client, issue) == ("pending", 0)
    world.cycle(OK)
    assert record(client, issue) == ("passed", 0)


CYCLE_CALLS = 8  # review 카드가 하나일 때 한 주기의 API 호출 수


def submit_during_cycle(client, world, monkeypatch, at_call, submit):
    """probe 한 주기의 at_call번째 API 호출 직전에 submit()을 부르고 6분을 흘린다. 그 호출의 경로를 준다."""
    out, calls = {}, itertools.count()

    def hook(url, path, method="GET", body=None):
        if next(calls) == at_call:
            out.update(card=submit(), path=path)
            world.age(6)
        return world.api(url, path, method, body)
    monkeypatch.setattr(core, "api", hook)
    world.cycle()
    monkeypatch.setattr(core, "api", world.api)
    return out


@pytest.mark.parametrize("at_call", range(CYCLE_CALLS))
@pytest.mark.parametrize("how", ["new", "resubmit"])
def test_card_submitted_anywhere_in_a_cycle_waits_for_its_first_observation(client, world, monkeypatch, at_call, how):
    """목록을 읽은 뒤 제출된 카드는 관측에 없다. CI가 도는 중이면 알리지 않는다(리뷰 22725)."""
    first = card(client)
    world.cycle(RUN)
    got = submit_during_cycle(client, world, monkeypatch, at_call,
                              lambda: card(client) if how == "new" else resubmit(client, world.get(first), commands="v2"))
    issue = got["card"]
    assert world.alerts(issue) == [], got["path"]
    world.cycle()
    assert world.alerts(issue) == [] and record(client, issue) == ("pending", 0)
    world.age(31)
    world.cycle()
    assert world.alerts(issue) == [SLOW]


def test_cycle_call_range_covers_the_whole_cycle(client, world, monkeypatch):
    """위 시험이 마지막 호출까지 끼워 넣는지 — 호출 수가 바뀌면 CYCLE_CALLS를 맞춘다."""
    card(client)
    world.cycle(RUN)
    paths = []
    monkeypatch.setattr(core, "api", lambda url, path, *a: paths.append(path) or world.api(url, path, *a))
    world.cycle()
    assert "/stalls/sweep" in paths and len(paths) == CYCLE_CALLS


@pytest.mark.parametrize("delivery,ci", [({"mode": "report"}, RUN), (SPEC, None)], ids=["no-pr", "lookup-failed"])
def test_unlisted_card_is_told_at_its_first_observation(client, world, sent, delivery, ci):
    """미루는 것은 첫 관측까지다. PR이 없거나 조회가 안 되면 제출 때부터 센 5분이 지났으므로 알린다."""
    made = []
    sent.before = lambda: (made.append(card(client, delivery)), world.age(6))
    world.cycle(ci)                             # review 카드가 하나도 없던 주기 — ci가 빈 관측
    assert sent[0]["ci"] == {} and world.alerts(made[0]) == []
    world.cycle()
    assert world.alerts(made[0]) == [NOT_ISSUED]


def test_replayed_body_does_not_judge_a_card_it_never_saw(client, world, sent):
    card(client)
    world.cycle(RUN)
    issue = card(client)
    world.age(6)
    assert client.post("/stalls/sweep", json=sent[0]).status_code == 200
    assert world.alerts(issue) == []
    world.cycle()
    assert world.alerts(issue) == []


@pytest.mark.parametrize("kw", [{}, {"json": {}}], ids=["no-body", "empty-body"])
def test_manual_sweep_judges_a_card_without_a_record(client, world, kw):
    issue = card(client)
    world.age(6)
    assert client.post("/stalls/sweep", **kw).status_code == 200
    assert world.alerts(issue) == [NOT_ISSUED]


def test_unlisted_card_is_still_judged_by_other_rules(client, world, sent):
    made = []

    def submit():
        made.append(card(client))
        con = sqlite3.connect(client.app.state.db_path)
        con.execute("UPDATE issues SET execution_attempt=2 WHERE id=?", (made[0]["id"],))
        con.execute("INSERT INTO dispatches (issue_id, agent, author, message, status, run_state, ts, attempt) "
                    "VALUES (?,'old-runner','board','작업','ok','running','2026-12-02T10:00:00+0900',1)",
                    (made[0]["id"],))
        con.commit()
        con.close()
        world.age(6)
    sent.before = submit
    world.cycle()
    assert "stale-dispatch" in world.alerts(made[0]) and NOT_ISSUED not in world.alerts(made[0])


def test_observation_of_an_unknown_card_is_not_stored(client, world):
    body = {"ci": {"NOPE": {"subject": "TT#NOPE@a1/0", "state": "pending"}}}
    assert client.post("/stalls/sweep", json=body).status_code == 200 and ci_rows(client) == []


@pytest.mark.parametrize("seed", range(4))
def test_replaying_any_earlier_observation_changes_nothing(client, world, sent, monkeypatch, seed):
    """관측, 시간, 재제출, 담당자 변경, 시계 이동, probe 재시작, 시각 없는 중복 관측을 무작위로 섞고,
    그때까지 보낸 본문 아무것이나 다시 보낸다."""
    rng = random.Random(seed)
    issue = card(client)
    for _ in range(25):
        step = rng.choice(["cycle"] * 4 + ["resubmit", "assignee", "clock", "restart", "untimed"])
        if step == "cycle":
            world.cycle(rng.choice([RUN, RUN, OK, None, ["CANCELLED"]]))
        elif step == "resubmit":
            resubmit(client, world.get(issue), commands=f"v{rng.random()}")
        elif step == "clock":
            set_clock(monkeypatch, rng.choice([-3600, 0, 3600]))
        elif step == "restart":
            core._last_at = 0.0
        elif step == "untimed" and sent:
            untimed(client, issue)
        elif step == "assignee":
            client.patch(f"/issues/{issue['id']}", json={"assignee": rng.choice(["worker", "other"])})
        world.age(rng.choice([0, 1, 4, 12]))
        if not sent:
            continue
        world.sweep()
        rows, alerts = ci_rows(client), world.alerts(issue)
        for body in rng.sample(list(sent), min(3, len(sent))):
            r = client.post("/stalls/sweep", json=body)
            assert r.status_code == 200
            world.check_open(r.json())
            assert ci_rows(client) == rows and world.alerts(issue) == alerts, (seed, step)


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
