"""MB4S5SAC-0420: 여러 카드가 같이 쓰는 PR은 모두 승인된 뒤에만 probe가 병합한다.

시험의 카드·PR 모양은 HiCARES 실측(#762·#763·#772·#783)을 따른다."""
import copy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
import random
import sqlite3
import urllib.error

import pytest

import db
import failure_rules
import probe.core as core
from probe import cards as probe_cards, tt_lifecycle
from conftest import mk
from delivery import requirement
from test_pr_delivery import HEAD, SPEC, observation, resubmit
from test_srjy import pr_join
from test_tt_lifecycle import approve, snap, submitted

OLD_PR = {**SPEC, "number": 99}
OLD_HEAD = {**SPEC, "head_sha": "c" * 40}
HOLD = "[tt-bundle-hold"


class World:
    """gh와 TT API를 흉내 낸다. 병합은 merges에 남고, fail에 넣은 경로의 조회는 실패한다."""

    def __init__(self, client, monkeypatch):
        self.client, self.merges, self.fail = client, [], {}
        self.title, self.branch, self.merged, self.gets = "", "feature-x", False, []
        self.head, self.ci = HEAD, "SUCCESS"
        monkeypatch.setattr(core, "gh_json", self.gh)
        monkeypatch.setattr(core, "gh_exec", self.merge)
        monkeypatch.setattr(core, "api", self.api)

    def titled(self, *cards, sep=", "):
        self.title = "화면 고치기 (TT " + sep.join(
            c if isinstance(c, str) else c["id"] for c in cards) + ")"

    def gh(self, *args):
        if args[:2] == ("pr", "checks"):
            return [{"name": "ci", "state": self.ci}]
        info = {"state": "MERGED" if self.merged else "OPEN", "headRefOid": self.head,
                "baseRefName": "main", "isDraft": False, "title": self.title,
                "headRefName": self.branch,
                "mergeCommit": {"oid": "b" * 40} if self.merged else None,
                "mergedAt": "2026-12-31T01:00:00Z" if self.merged else None}
        return {k: v for k, v in info.items() if k in args[-1].split(",")}  # 요청한 항목만 준다

    def merge(self, *args):
        assert not self.merged, "두 번 병합"
        self.merges.append(args)
        self.merged = True

    def api(self, url, path, method="GET", body=None):
        if method == "GET":
            self.gets.append(path)
            for part, code in self.fail.items():
                if part in path:
                    raise urllib.error.HTTPError(path, code, "x", {}, None)
        r = self.client.request(method, path, json=body)
        if r.status_code >= 400:
            raise urllib.error.HTTPError(path, r.status_code, r.text, {}, None)
        return r.json()

    def get(self, card):
        return self.client.get(f"/issues/{card['id']}").json()

    def turn(self, card):
        """그 카드 차례의 probe 한 주기(계획과 실행)."""
        card = self.get(card)
        state = "MERGED" if self.merged else "OPEN"
        for a in core.decide({**snap(card), "delivery_context": {card["id"]: observation(state)}}):
            core.execute("http://tt", a)
        return self.get(card)

    def holds(self, card):
        return [c["body"] for c in self.get(card)["comments"]
                if c["author"] == "probe" and c["body"].startswith(HOLD)]


@pytest.fixture
def world(client, monkeypatch):
    return World(client, monkeypatch)


def card(client, verdict=None, delivery=SPEC):
    issue = resubmit(client, submitted(client), delivery)
    return approve(client, issue, verdict) if verdict else issue


def held(world, issue, *waiting):
    """병합하지 않고 대기 코멘트에 기다리는 카드를 적었는지 확인하고 코멘트를 돌려준다."""
    got = world.turn(issue)
    assert not world.merges
    assert got["state"] == "review"
    notes = world.holds(issue)
    assert len(notes) == 1
    for w in waiting:
        assert w["id"] in notes[0]
    return notes[0]


# --- 기준 1~4: 병합하지 않는 경우 ---

def test_783_rejected_sibling_blocks_merge(client, world):
    ok = card(client, "approve")
    bad1, bad2 = card(client, "request-changes"), card(client, "request-changes")
    world.titled(ok, bad1, bad2)
    assert held(world, ok, bad1, bad2).count("반려") == 2


@pytest.mark.parametrize("claimed", [False, True])
def test_772_sibling_not_submitted_blocks_merge(client, world, claimed):
    ok, todo = card(client, "approve"), mk(client, title="아직 시작 전")
    if claimed:
        client.post(f"/issues/{todo['id']}/claim", json={"agent": "worker"})
    world.titled(ok, todo)
    assert ("in_progress" if claimed else "todo") in held(world, ok, todo)


@pytest.mark.parametrize("verdict", ["approve", "request-changes", None])
@pytest.mark.parametrize("old", [OLD_PR, OLD_HEAD], ids=["old-pr", "old-head"])
def test_763_sibling_report_for_old_target_blocks_merge(client, world, old, verdict):
    ok, stale = card(client, "approve"), card(client, verdict, old)
    world.titled(ok, stale)
    held(world, ok, stale)


def test_sibling_awaiting_verdict_blocks_merge(client, world):
    ok, waiting = card(client, "approve"), card(client)
    world.titled(ok, waiting)
    held(world, ok, waiting)


def test_sibling_missing_from_title_is_found_by_its_report(client, world):
    ok, hidden, other = card(client, "approve"), card(client), card(client, None, OLD_PR)
    world.titled(ok)
    assert other["id"] not in held(world, ok, hidden)


def test_report_repo_case_does_not_hide_sibling(client, world):
    ok = card(client, "approve")
    hidden = card(client, None, {**SPEC, "repo": SPEC["repo"].title()})
    world.titled(ok)
    held(world, ok, hidden)


def test_title_ids_joined_with_korean_particles_are_found(client, world):
    ok, bad = card(client, "approve"), card(client, "request-changes")
    world.title = f"{ok['id']}와 {bad['id']}를 함께 고친다"
    held(world, ok, bad)


def test_report_only_delivery_sibling_blocks_merge(client, world):
    """보고에 PR이 없는 카드의 승인은 이 PR의 승인이 아니다."""
    ok, other = card(client, "approve"), card(client, "approve", {"mode": "report"})
    world.titled(ok, other)
    held(world, ok, other)


def test_same_family_approval_of_sibling_does_not_count(client, world, monkeypatch):
    """구현자와 같은 계열의 승인은 자기 차례에서도 병합하지 않는다 — 형제로 볼 때도 같다."""
    ok, own = card(client, "approve"), card(client, "approve")
    world.titled(ok, own)
    monkeypatch.setattr(tt_lifecycle, "_same_family_review",
                        lambda core, issue: issue["id"] == own["id"])
    assert "같은 계열" in held(world, ok, own)


def cycle(world, monkeypatch, *cards, branch=None, head=HEAD, listed=True, run=None):
    """run_once와 같은 순서(자동 연결·patch-id 준비 → 계획 → 실행)로 카드들을 한 주기 돌린다."""
    monkeypatch.setattr(core, "patch_ids_for",
                        lambda repo, base, shas: {(repo, s): "e" * 40 for s in shas})
    cards = [world.get(c) for c in cards]
    world.branch = branch or world.branch  # PR의 브랜치는 주기가 바뀌어도 그대로다
    prs = [pr_join(cards[0], title=world.title, branch=world.branch, base="main", head_sha=head)]
    ctx = {**snap(cards[0], prs if listed else []), "issues": cards}
    core._prepare_delivery_context(ctx, requirement, core.gh_json)
    for act in core.decide(ctx)[:run]:
        core.execute("http://tt", act)


@pytest.mark.parametrize("verdict", ["approve", "request-changes"])
def test_archived_sibling_in_review_blocks_merge(client, world, verdict):
    """보관은 완료가 아니다 — 목록 기본값(archived=no)에 가려도 찾는다."""
    ok, hidden = card(client, "approve"), card(client, verdict)
    client.patch(f"/issues/{hidden['id']}", json={"archived": True})
    world.titled(ok)
    assert "보관" in held(world, ok, hidden)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_rebased_head_is_not_reused_in_a_bundle(client, world, monkeypatch, order):
    """patch-id가 같아도 묶음에서는 모든 카드가 현재 head로 승인돼야 한다(실행 순서 무관)."""
    cards = [card(client, "approve"), card(client, "approve", OLD_HEAD)]
    world.titled(*cards)
    cycle(world, monkeypatch, *(cards[i] for i in order))
    assert not world.merges
    for c in cards:
        assert world.get(c)["state"] == "review"
        assert cards[1]["id"] in world.holds(c)[0] and "cccccccc" in world.holds(c)[0]


@pytest.mark.parametrize("other", [None, "done"])
def test_rebased_single_card_still_merges(client, world, monkeypatch, other):
    """기다릴 카드가 없으면 기존 patch-id 재사용을 유지한다."""
    ok = card(client, "approve", OLD_HEAD)
    finished = mk(client, title="취소한 카드")
    client.patch(f"/issues/{finished['id']}", json={"state": "cancelled"})
    world.titled(*([ok, finished] if other else [ok]))
    cycle(world, monkeypatch, ok)
    assert world.get(ok)["state"] == "done" and len(world.merges) == 1


def bundle_with_linked(client, world):
    """명시 제출 카드와, 보고에 PR이 없어 자동 연결되는 승인 카드."""
    explicit, linked = card(client, "approve"), approve(client, submitted(client))
    world.titled(linked, explicit)
    return explicit, linked


def restart(monkeypatch):
    """서버 재시작 — probe가 프로세스에 들고 있는 것은 patch-id 캐시뿐이다."""
    monkeypatch.setattr(probe_cards, "_PATCH_ID_CACHE", {})


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
@pytest.mark.parametrize("in_title", [True, False])
@pytest.mark.parametrize("verdict", ["approve", None])
def test_auto_linked_card_waits_until_it_names_the_commit(
        client, world, monkeypatch, order, in_title, verdict):
    """보고에 PR이 없는 카드의 승인은 어느 커밋에 대한 것인지 남지 않는다.

    어느 카드부터 처리해도 기다리고, 커밋을 적어 다시 승인받으면 한 번만 병합한다."""
    explicit, linked = card(client, "approve"), submitted(client)
    if verdict:
        approve(client, linked)
    world.titled(*([linked, explicit] if in_title else [explicit]))
    cards = [[explicit, linked][i] for i in order]
    branch = "feature-x" if in_title else f"tt/{linked['id']}-x"
    cycle(world, monkeypatch, *cards, branch=branch)
    assert not world.merges
    assert f"{linked['id']}: 보고에 PR과 커밋이" in world.holds(explicit)[0]
    assert bool(world.holds(linked)) == bool(verdict)  # 승인된 카드의 차례에도 같은 이유를 남긴다
    approve(client, resubmit(client, world.get(linked), SPEC))
    # 병합 직후 주기가 끊기고 PR이 열린 목록에서 사라져도 나머지 카드가 병합 기록과 함께 끝난다
    cycle(world, monkeypatch, *cards, branch=branch, run=1)
    assert len(world.merges) == 1 and world.get(cards[1])["state"] == "review"
    cycle(world, monkeypatch, cards[1], branch=branch, listed=False)
    for c in cards:
        got = world.get(c)
        assert got["state"] == "done" and got["delivery_receipt"]["head_sha"] == HEAD
    assert len(world.merges) == 1


def test_auto_linked_single_card_merges_as_before(client, world, monkeypatch):
    ok = approve(client, submitted(client))
    cycle(world, monkeypatch, ok, branch=f"tt/{ok['id']}-x")
    assert world.get(ok)["state"] == "done" and len(world.merges) == 1


def test_branch_card_with_its_own_target_is_not_waited_for(client, world, monkeypatch):
    """브랜치 이름의 카드는 자동 연결될 때만 묶인 것으로 본다."""
    ok, other = card(client, "approve"), card(client, None, OLD_PR)
    world.titled(ok)
    world.branch = f"tt/{other['id']}-x"
    assert world.turn(ok)["state"] == "done"


# --- 기준 5: 모두 승인되면 한 번만 병합하고 카드마다 완료 ---

@pytest.mark.parametrize("first", [0, 1])
def test_all_approved_merges_once_and_finishes_each(client, world, first):
    cards = [card(client, "approve"), card(client, "approve")]
    world.titled(*cards)
    for c in (cards[first], cards[1 - first]):
        got = world.turn(c)
        assert got["state"] == "done"
        assert got["delivery_receipt"]["number"] == SPEC["number"]
        assert got["delivery_receipt"]["merge_commit"] == "b" * 40
    assert len(world.merges) == 1
    assert not world.holds(cards[0]) and not world.holds(cards[1])


def test_merges_after_the_last_sibling_is_approved(client, world):
    ok, late = card(client, "approve"), card(client)
    world.titled(ok, late)
    held(world, ok, late)
    approve(client, world.get(late))
    assert world.turn(late)["state"] == "done"
    assert world.turn(ok)["state"] == "done"
    assert len(world.merges) == 1


@pytest.mark.parametrize("state", ["done", "cancelled"])
def test_finished_siblings_are_not_waited_for(client, world, state):
    ok = card(client, "approve")
    if state == "done":
        other = card(client, "approve", {"mode": "report"})
        client.post(f"/issues/{other['id']}/verify", json={
            "verifier": "probe", "completion_report": other["completion_report"],
            "review_subject": other["review_subject"]})
    else:
        other = mk(client, title="취소한 카드")
        client.patch(f"/issues/{other['id']}", json={"state": "cancelled"})
    assert world.get(other)["state"] == state
    world.titled(ok, other)
    assert world.turn(ok)["state"] == "done"
    assert len(world.merges) == 1


# --- 기준 6: 조회 실패 ---

@pytest.mark.parametrize("what", ["title-card", "reported-card", "review-list"])
@pytest.mark.parametrize("code", [500, 403])
def test_lookup_failure_never_merges_and_is_retried(client, world, what, code):
    ok, other = card(client, "approve"), card(client, "approve")
    world.titled(*([ok, other] if what == "title-card" else [ok]))
    key = "/issues?" if what == "review-list" else f"/issues/{other['id']}"
    world.fail[key] = code
    assert world.turn(ok)["state"] == "review"
    assert not world.merges and not world.holds(ok)
    world.fail.clear()
    assert world.turn(ok)["state"] == "done"
    assert len(world.merges) == 1


@pytest.mark.parametrize("in_title", [True, False])
def test_404_for_a_listed_card_is_a_lookup_failure(client, world, in_title):
    """목록에 있는 카드의 404는 없는 카드가 아니라 조회 실패다. 제목에 함께 있어도 같다."""
    ok, other = card(client, "approve"), card(client, "request-changes")
    world.titled(*([ok, other] if in_title else [ok]))
    world.fail[f"/issues/{other['id']}"] = 404
    assert world.turn(ok)["state"] == "review"
    assert not world.merges and not world.holds(ok)


@pytest.mark.parametrize("broken", [None, {}, {"detail": "x"}])
def test_malformed_review_list_never_merges(client, world, monkeypatch, broken):
    ok = card(client, "approve")
    world.titled(ok)
    api = world.api
    monkeypatch.setattr(core, "api", lambda url, path, *a: broken
                        if path.startswith("/issues?") else api(url, path, *a))
    assert world.turn(ok)["state"] == "review" and not world.merges


@pytest.mark.parametrize("key", ["title", "headRefName"])
@pytest.mark.parametrize("broken", ["missing", None])
def test_response_without_title_or_branch_never_merges(client, world, monkeypatch, broken, key):
    ok, todo = card(client, "approve"), mk(client, title="시작 전")
    world.titled(*([ok, todo] if key == "title" else [ok]))

    def gh(*args):
        info = world.gh(*args)
        if isinstance(info, dict):
            info.pop(key)
            if broken is None:
                info[key] = None
        return info

    monkeypatch.setattr(core, "gh_json", gh)
    assert world.turn(ok)["state"] == "review" and not world.merges


def test_unknown_title_id_is_ignored(client, world):
    ok = card(client, "approve")
    world.titled(ok, "MZZZZZZZ-ZZZZ")
    assert world.turn(ok)["state"] == "done"
    assert "/issues/MZZZZZZZ-ZZZZ" in world.gets  # 실제로 조회해 404를 받았다


@pytest.mark.parametrize("size", [1, 2, 3])
def test_review_list_is_read_to_the_last_page(client, world, monkeypatch, size):
    """서버의 쪽 크기가 작아도 뒤쪽 카드를 놓치지 않는다. 한 장씩만 오면 병합하지 않는다."""
    hidden, ok = card(client), card(client, "approve")
    for _ in range(3):
        card(client, None, OLD_PR)
    world.titled(ok)
    api = world.api

    def paged(url, path, method="GET", body=None):
        out = api(url, path, method, body)
        return out[:size] if method == "GET" and path.startswith("/issues?") else out

    monkeypatch.setattr(core, "api", paged)
    if size == 1:
        assert world.turn(ok)["state"] == "review" and not world.merges
    else:
        held(world, ok, hidden)


@pytest.mark.parametrize("state", ["review-other-pr", "todo"])
def test_404_for_any_known_card_is_a_lookup_failure(client, world, state):
    """제목의 카드가 TT 목록 어디에든 있으면 상세 404는 조회 실패다."""
    ok = card(client, "approve")
    other = mk(client, title="시작 전") if state == "todo" else card(client, "request-changes", OLD_PR)
    world.titled(ok, other)
    world.fail[f"/issues/{other['id']}"] = 404
    assert world.turn(ok)["state"] == "review" and not world.merges


def broken_responses(value):
    """정상 응답에서 만들 수 있는 불완전한 응답들 — 깊이와 관계없이 항목 하나를 빼거나 비운다."""
    yield "none", None
    yield "empty-object", {}

    def paths(v, at=()):
        for k in (v if isinstance(v, dict) else range(len(v)) if isinstance(v, list) else ()):
            yield (*at, k)
            yield from paths(v[k], (*at, k))

    for path in paths(value):
        for how in ("drop", "null"):
            if how == "drop" and isinstance(path[-1], int):
                continue  # 목록의 행이 통째로 빠진 것은 응답만 보고 알 수 없다
            new = copy.deepcopy(value)
            at = new
            for k in path[:-1]:
                at = at[k]
            if how == "drop":
                del at[path[-1]]
            else:
                at[path[-1]] = None
            yield f"{how}:{'.'.join(map(str, path))}", new


@pytest.mark.parametrize("found_by", ["title", "report", "branch", "high-risk"])
def test_no_single_bad_response_opens_the_gate(client, world, monkeypatch, found_by):
    """병합 판정이 읽는 모든 응답을 하나씩 망가뜨려도, 막아야 할 병합은 열리지 않는다.

    판정에 새 조회가 생기면 이 시험이 자동으로 함께 망가뜨려 본다."""
    ok = card(client, "approve")
    if found_by == "branch":
        bad = approve(client, submitted(client), "request-changes")
        world.branch = f"tt/{bad['id']}-x"
    elif found_by == "high-risk":  # V1HQ — 승인된 고위험 카드. 라벨만 읽지 못해도 병합되면 안 된다
        bad = card(client, "approve")
        client.patch(f"/issues/{bad['id']}", json={"labels": ["risk:security"]})
    else:
        # 승인했다가 반려로 바꾼 카드 — 마지막 판정만 읽지 못해도 병합되면 안 된다
        bad = card(client, "approve", OLD_PR if found_by == "title" else SPEC)
        approve(client, bad, "request-changes")
    world.titled(*([ok, bad] if found_by == "title" else [ok]))
    act = next(a for a in core.decide({**snap(world.get(ok)),
                                       "delivery_context": {ok["id"]: observation()}})
               if a["action"] == "tt-deliver")
    api, gh, cache = world.api, world.gh, {}

    def run(at=None, change=None):
        """n번째 조회만 바꿔 실행하고 [(조회, 응답)]을 돌려준다. 읽은 값은 다시 쓴다."""
        log = []

        def read(name, call):
            if name not in cache:
                cache[name] = call()
            log.append((name, cache[name]))
            value = copy.deepcopy(cache[name])
            return change(value) if len(log) - 1 == at else value

        monkeypatch.setattr(core, "gh_json", lambda *a: read(" ".join(map(str, a[:2])), lambda: gh(*a)))
        monkeypatch.setattr(core, "api", lambda url, path, method="GET", body=None: (
            read(path, lambda: api(url, path)) if method == "GET" else None))
        core.execute("http://tt", act)
        return log

    def fail(error):
        def change(_):
            raise error
        return change

    reads = run()
    assert not world.merges and any(bad["id"] in name for name, _ in reads)
    tried = 0
    for n, (name, value) in enumerate(reads):
        cases = [("404", fail(urllib.error.HTTPError(name, 404, "x", {}, None))),
                 ("500", fail(urllib.error.HTTPError(name, 500, "x", {}, None)))]
        cases += [(label, lambda _, v=v: v) for label, v in broken_responses(value)]
        for label, change in cases:
            run(n, change)
            tried += 1
            assert not world.merges, f"{name} {label}: 병합됨"
    assert tried > 500
    # 대조: 막던 카드가 끝나면 같은 액션으로 병합된다(시험이 늘 막힌 상태가 아님)
    client.patch(f"/issues/{bad['id']}", json={"state": "cancelled"})
    assert world.get(bad)["state"] == "cancelled"
    cache.clear()
    run()
    assert len(world.merges) == 1


def patched(name, **body):
    def change(client, world, cards):
        r = client.patch(f"/issues/{cards[name]['id']}", json=body)
        assert r.status_code == 200, r.text
    return change


# 판정이 끝나기 전에 일어날 수 있는 변경 — (바꾸는 일, 마지막으로 읽는 곳). 읽는 곳은 카드 이름이나 조회 이름이다.
CHANGES = {
    "start-resubmit": (lambda c, w, x: resubmit(c, w.get(x["start"]), SPEC), "start"),
    "start-reject": (lambda c, w, x: approve(c, w.get(x["start"]), "request-changes"), "start"),
    "start-archive": (patched("start", archived=True), "start"),
    "start-reopen": (patched("start", state="todo"), "start"),
    "start-high-risk": (patched("start", labels=["risk:security"]), "start"),
    "sibling-high-risk": (patched("sibling", labels=["risk:security"]), "sibling"),
    "sibling-resubmit": (lambda c, w, x: resubmit(c, w.get(x["sibling"]), SPEC), "sibling"),
    "sibling-reject": (lambda c, w, x: approve(c, w.get(x["sibling"]), "request-changes"), "sibling"),
    "sibling-archive": (patched("sibling", archived=True), "sibling"),
    "sibling-reopen": (patched("sibling", state="todo"), "sibling"),
    "cancelled-reopen": (patched("cancelled", state="todo"), "cancelled"),
    "done-reopen": (patched("done", state="todo"), "done"),
    "new-card": (lambda c, w, x: card(c, "request-changes"), "review-list"),
    "retitled": (lambda c, w, x: w.titled(*x.values()), "pr-view"),
    "branch": (lambda c, w, x: setattr(w, "branch", f"tt/{x['linked']['id']}-x"), "pr-view"),
    "push": (lambda c, w, x: setattr(w, "head", OLD_HEAD["head_sha"]), "pr-view"),
    "human-merge": (lambda c, w, x: setattr(w, "merged", True), "pr-view"),
    "ci-red": (lambda c, w, x: setattr(w, "ci", "FAILURE"), "pr-checks"),
}


@pytest.mark.parametrize("change", CHANGES)
def test_change_during_the_check_is_never_missed(client, world, monkeypatch, change):
    """판정이 읽는 모든 시점에 PR과 카드를 바꿔 본다. 마지막으로 읽기 전의 변경은 놓치지 않는다."""
    cards = {"start": card(client, "approve"), "sibling": card(client, "approve"),
             "cancelled": mk(client, title="취소"), "done": mk(client, title="끝남")}
    world.titled(*cards.values())
    cards |= {"linked": submitted(client), "untitled": mk(client, title="제목에 없음")}
    path = client.app.state.db_path
    with db.connect(path) as con:
        for name in ("cancelled", "done"):
            con.execute("UPDATE issues SET state=? WHERE id=?", (name, cards[name]["id"]))
    act = next(a for a in core.decide({**snap(world.get(cards["start"])), "delivery_context": {
        cards["start"]["id"]: observation()}}) if a["action"] == "tt-deliver")
    pr = dict(title=world.title, branch=world.branch, head=world.head, ci=world.ci, merged=False)
    saved = sqlite3.connect(":memory:")
    with db.connect(path) as con:
        con.backup(saved)
    names = {f"/issues/{c['id']}": name for name, c in cards.items()}
    api, gh, (apply, last_read) = world.api, world.gh, CHANGES[change]

    def attempt(at=None):
        """처음 상태로 되돌리고 at번째 조회 직전에 바꾼 뒤 (읽은 순서, 병합 횟수)를 돌려준다."""
        with db.connect(path) as con:
            saved.backup(con)
        vars(world).update(pr, merges=[])
        reads = []

        def read(name):
            if len(reads) == at:
                apply(client, world, cards)
            reads.append(name)

        def tt(url, p, method="GET", body=None):
            if method == "GET":
                read(names.get(p, "review-list" if "state=review" in p else p))
            return api(url, p, method, body)

        def github(*args):
            read("-".join(args[:2]))
            return gh(*args)

        def merge(*args):  # 병합은 세기만 한다. 병합 뒤의 조회는 판정이 아니므로 뺀다
            world.merges.append(list(reads))

        monkeypatch.setattr(core, "api", tt)
        monkeypatch.setattr(core, "gh_json", github)
        monkeypatch.setattr(core, "gh_exec", merge)
        core.execute("http://tt", act)
        return world.merges[0] if world.merges else reads, len(world.merges)

    reads, merged = attempt()
    assert merged == 1  # 대조: 바뀌지 않으면 병합한다
    once = {r for r in reads if reads.count(r) < 2}
    assert not once, f"한 번만 읽고 병합함: {once}"
    second = len(reads) - 1 - reads[::-1].index("pr-view")  # 두 번째로 읽기 시작한 때
    assert set(reads[:second]) == set(reads[second:]) and reads[-1] == "start"
    last = len(reads) - 1 - reads[::-1].index(last_read)
    for at in range(last + 1):
        assert attempt(at)[1] == 0, f"{at}번째 조회({reads[at]}) 전 {change}: 병합됨"


@pytest.mark.parametrize("final", ["cancelled", "approve"])
def test_reopened_title_card_waits_then_merges_once(client, world, monkeypatch, final):
    """취소된 제목 카드를 읽은 직후 다시 열면 기다리고, 끝나거나 승인되면 한 번 병합한다."""
    ok, other = card(client, "approve"), mk(client, title="배포")
    client.patch(f"/issues/{other['id']}", json={"state": "cancelled"})
    world.titled(ok, other)
    api, reopened = world.api, []

    def reopen_after_first_read(url, path, method="GET", body=None):
        out = api(url, path, method, body)
        if method == "GET" and path == f"/issues/{other['id']}" and not reopened:
            assert out["state"] == "cancelled"
            reopened.append(client.patch(path, json={"state": "todo"}).status_code)
        return out

    monkeypatch.setattr(core, "api", reopen_after_first_read)
    for _ in range(2):
        assert world.turn(ok)["state"] == "review" and not world.merges
    [hold] = world.holds(ok)
    assert reopened == [200] and f"{other['id']}: 제출 전" in hold
    if final == "cancelled":
        client.patch(f"/issues/{other['id']}", json={"state": "cancelled"})
    else:
        with patch("test_tt_lifecycle.mk", lambda *a, **k: other):  # 그 카드를 수령해 제출한다
            approve(client, resubmit(client, submitted(client), SPEC))
        assert world.get(other)["state"] == "review"
    assert world.turn(ok)["state"] == "done" and len(world.merges) == 1
    if final == "approve":
        assert world.turn(other)["state"] == "done" and len(world.merges) == 1


def small_pages(world, size, before_page=lambda path: None):
    """실제 /issues를 작은 쪽으로 나눠 읽게 한다. 쪽마다 읽기 직전에 before_page를 부른다."""
    def api(url, path, method="GET", body=None):
        if path.startswith("/issues?"):
            before_page(path)
            path = path.replace("limit=1000", f"limit={size}")
        return world.api(url, path, method, body)
    return api


@pytest.mark.parametrize("same_second", [False, True])
@pytest.mark.parametrize("size", [2, 3, 4])
def test_shrinking_review_list_never_hides_a_card(client, world, monkeypatch, size, same_second):
    """앞쪽 카드가 review를 나가 쪽 경계가 당겨져도 반려 카드를 건너뛰지 않는다."""
    ok, bad = card(client, "approve"), card(client, "request-changes")
    others = [card(client, None, OLD_PR) for _ in range(size)]
    world.titled(ok)
    with db.connect(client.app.state.db_path) as con:
        for i, c in enumerate([ok, bad, *others]):
            con.execute("UPDATE issues SET created_at=? WHERE id=?",
                        (f"2026-12-01T00:00:0{0 if same_second else i}+0900", c["id"]))
    listed = [c["id"] for c in client.get("/issues?state=review&limit=1000").json()]
    assert listed.index(bad["id"]) == size and listed[-1] == ok["id"]  # 반려 카드가 둘째 쪽 맨 앞
    left = [listed[0]]

    def leave(path):
        if "state=review" in path and "offset=0" not in path and left:
            client.patch(f"/issues/{left.pop()}", json={"state": "cancelled"})

    monkeypatch.setattr(core, "api", small_pages(world, size, leave))
    world.turn(ok)
    assert not left and not world.merges
    # 목록이 가만히 있는 다음 주기에는 기다리는 카드를 적고, 승인되면 한 번 병합한다
    assert world.turn(ok)["state"] == "review" and bad["id"] in world.holds(ok)[-1]
    approve(client, bad)
    assert world.turn(ok)["state"] == "done" and len(world.merges) == 1


def test_list_is_complete_or_refused_under_any_change():
    """쪽 사이에 카드가 아무렇게나 드나들어도, 내내 있던 카드는 빠지지 않거나 읽기를 거부한다."""
    rng = random.Random(420)
    refused = complete = 0
    for _ in range(4000):
        rows = set(rng.sample(range(40), rng.randrange(1, 25)))
        size, busy, always = rng.randrange(1, 8), rng.choice([0, 0.3, 0.8]), set(rows)

        def api(url, path):
            for _ in range(3):
                if rng.random() < busy:
                    rows.symmetric_difference_update({rng.randrange(40)})
                    always.intersection_update(rows)
            at = int(path.rsplit("=", 1)[1])
            return [{"id": r, "review_subject": f"s{r}"}
                    for r in sorted(rows, reverse=True)[at:at + size]]

        try:
            got = tt_lifecycle._card_rows(SimpleNamespace(api=api), "http://tt")
        except ValueError:
            assert busy or size == 1, "바뀌지 않은 목록을 거부함"
            refused += 1
        else:
            assert always <= got.keys()
            complete += 1
    assert refused > 1000 and complete > 1000  # 두 경우를 모두 충분히 지나갔다


@pytest.mark.parametrize("when", ["2026-12-31", "2027-12-31", "2031-01-01", "2040-01-01"])
@pytest.mark.parametrize("title", ["{a}, {b}", "{a}_{b}", "{a}/{b}", "{a}·{b}", "[{a}][{b}]",
                                   "{a}와 {b}를", "fix-{a}-{b}-x", "TT{a}{b}끝"])
def test_every_issued_id_is_found_in_a_title(when, title):
    """ID는 실제 발급 함수로 만든다 — 첫 글자는 시각에 따라 바뀐다."""
    at = datetime.fromisoformat(when + "T00:00:00+00:00").timestamp()
    with patch("db.time.time", return_value=at):
        a, b = db.new_id(), db.new_id()
    text = title.format(a=a, b=b)
    for found in (probe_cards.title_card_ids(text), probe_cards.title_card_ids(text.lower())):
        assert [i for i in found if i in (a, b)] == [a, b]


def test_an_id_is_found_whatever_surrounds_it():
    """ID 앞뒤에 무엇이 붙어도 찾는다 — 모든 13글자 구간을 직접 확인한 결과와 같아야 한다."""
    rng = random.Random(420)
    around = db.ALPHABET + db.ALPHABET.lower() + "ILOU-----__/ .,()[]#가와를"

    def is_id(s):
        return s[8] == "-" and all(ch in db.ALPHABET for ch in s[:8] + s[9:])

    for _ in range(3000):
        iid = db.new_id()
        text = "".join(rng.choices(around, k=rng.randrange(16))) + iid \
            + "".join(rng.choices(around, k=rng.randrange(16)))
        windows = [text[i:i + 13].upper() for i in range(len(text) - 12)]
        found = probe_cards.title_card_ids(text)
        assert iid in found and found == list(dict.fromkeys(filter(is_id, windows))), text


GLUED = ["20261231-{b}", "2026-12-31-{b}", "{b}-20261231", "MB4S5SAC-0420-{b}", "ABCDEFGH-{b}-ABCD",
         "20261231-{b}-1234-{b}", "v2{b}x", "a_{b}_b", "fix/20261231-{b}"]


@pytest.mark.parametrize("glued", GLUED)
@pytest.mark.parametrize("found_by", ["title-todo", "title-old-pr", "branch"])
def test_card_glued_to_other_text_still_blocks(client, world, monkeypatch, glued, found_by):
    """날짜나 다른 ID에 붙여 적은 카드도 제목과 브랜치 양쪽에서 병합을 막는다."""
    ok = card(client, "approve")
    if found_by == "branch":
        bad = submitted(client)
        world.titled(ok)
        world.branch = glued.format(b=bad["id"])
    else:
        bad = mk(client, title="미제출") if found_by == "title-todo" else \
            card(client, "request-changes", OLD_PR)
        world.titled(ok, glued.format(b=bad["id"]))
    got = world.turn(ok)
    assert not world.merges and got["state"] == "review"
    [hold] = world.holds(ok)
    assert bad["id"] in hold
    client.patch(f"/issues/{bad['id']}", json={"state": "cancelled"})  # 대조: 끝난 카드는 막지 않는다
    assert world.turn(ok)["state"] == "done" and len(world.merges) == 1


def test_gate_keeps_no_memory_between_cycles(client, world, monkeypatch):
    """판정은 지금 읽은 응답만으로 정한다 — 보관, 재시작, 목록 실패를 거쳐도 결과가 같다."""
    explicit, linked = bundle_with_linked(client, world)
    cycle(world, monkeypatch, explicit, linked)
    client.patch(f"/issues/{linked['id']}", json={"archived": True})
    cycle(world, monkeypatch, explicit)
    client.patch(f"/issues/{linked['id']}", json={"archived": False})
    restart(monkeypatch)
    cycle(world, monkeypatch, explicit, listed=False)
    cycle(world, monkeypatch, explicit, linked)
    assert not world.merges


# --- 기준 7: 대기 코멘트 ---

def test_hold_comment_once_until_status_changes(client, world):
    ok, other = card(client, "approve"), card(client)
    world.titled(ok, other)
    first = held(world, ok, other)
    assert "판정 전" in first
    assert "제목" in first and "빼" in first  # 푸는 방법
    world.turn(ok)
    assert len(world.holds(ok)) == 1
    approve(client, world.get(other), "request-changes")
    world.turn(ok)
    world.turn(ok)
    notes = world.holds(ok)
    assert len(notes) == 2 and "반려" in notes[1]
    # 예전 상태로 되돌아가도 새 변화이므로 다시 알린다
    resubmit(client, world.get(other), SPEC)
    world.turn(ok)
    world.turn(ok)
    assert len(world.holds(ok)) == 3
    assert not world.merges


def test_removing_id_from_title_releases_hold(client, world):
    ok, later = card(client, "approve"), mk(client, title="배포 카드")
    world.titled(ok, later)
    held(world, ok, later)
    world.titled(ok)
    assert world.turn(ok)["state"] == "done"


# --- 기준 8: 바뀌지 않는 동작 ---

def test_single_card_pr_merges_as_before(client, world):
    ok, elsewhere = card(client, "approve"), card(client, None, OLD_PR)
    world.titled(ok)
    assert world.turn(ok)["state"] == "done"
    assert len(world.merges) == 1 and not world.holds(ok)
    assert world.get(elsewhere)["state"] == "review"


def test_waiting_cards_come_before_high_risk_hold(client, world):
    """V1HQ — 승인 안 된 카드가 있으면 고위험 카드에도 사람 병합을 요청하지 않는다."""
    ok, bad = card(client, "approve"), card(client, "request-changes")
    client.patch(f"/issues/{ok['id']}", json={"labels": ["risk:security"]})
    world.titled(ok, bad)
    held(world, ok, bad)
    assert not any("tt-high-risk-hold" in c["body"] for c in world.get(ok)["comments"])


def test_human_merge_still_finishes_approved_card(client, world):
    ok, bad = card(client, "approve"), card(client, "request-changes")
    world.titled(ok, bad)
    world.merged = True
    assert world.turn(ok)["state"] == "done"
    assert not world.merges and not world.holds(ok)
    assert world.get(bad)["state"] == "review"


# --- 기준 9: 문서와 규칙표 ---

def test_docs_describe_bundle_hold():
    from pathlib import Path
    docs = Path(__file__).resolve().parents[1] / "docs"
    for name in ("gate-failure-rules.md", "tt-submission-review.md"):
        assert "tt-bundle-hold" in (docs / name).read_text(), name
    row = failure_rules.get("bundle_waiting")
    assert row and row["handling"] == "R" and "_bundle_view" in row["wired"]
