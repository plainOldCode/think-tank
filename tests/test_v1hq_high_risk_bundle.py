"""MB4XQ3B8-V1HQ: 묶인 PR에 고위험(risk:*) 카드가 있으면 probe가 병합하지 않고 사람을 기다린다.

병합 직전의 응답이 깨지거나 도중에 라벨이 붙는 경우는 test_0420_bundle_hold.py의
test_no_single_bad_response_opens_the_gate와 test_change_during_the_check_is_never_missed가 함께 본다."""
from pathlib import Path

import pytest

import db
import policy
import probe.core as core
from conftest import mk
from test_0420_bundle_hold import OLD_HEAD, card, held, world  # noqa: F401 (world는 fixture)
from test_pr_delivery import HEAD, resubmit
from test_tt_lifecycle import approve

ASK = "[tt-high-risk-hold"
SINGLE = "고위험(risk:*) 라벨 — probe 자동병합 휴면, 사람 병합 승인 대기"


def label(client, issue, *labels):
    r = client.patch(f"/issues/{issue['id']}", json={"labels": list(labels)})
    assert r.status_code == 200, r.text


def asks(world, issue):
    """사람에게 병합을 요청한 코멘트."""
    return [c["body"] for c in world.get(issue)["comments"]
            if c["author"] == "probe" and c["body"].startswith(ASK)]


def pair(client, world, verdict="approve"):
    """승인된 고위험 카드와, 같은 PR의 일반 카드."""
    risky, plain = card(client, "approve"), card(client, verdict)
    label(client, risky, "Risk:Security")
    world.titled(risky, plain)
    return risky, plain


def finish(client, issue, state):
    with db.connect(client.app.state.db_path) as con:
        con.execute("UPDATE issues SET state=? WHERE id=?", (state, issue["id"]))


# --- 기준 1·2 ---

@pytest.mark.parametrize("found_by", ["title", "report"])
@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_no_turn_merges_a_bundle_with_a_high_risk_card(client, world, order, found_by):
    cards = pair(client, world)
    if found_by == "report":  # 고위험 카드가 제목에서 빠져도 보고로 찾는다
        world.titled(cards[1])
    for i in order * 3:
        assert world.turn(cards[i])["state"] == "review"
    assert not world.merges
    for c in cards:
        note, = asks(world, c)  # 여러 주기를 돌아도 한 번
        assert f"고위험 라벨: {cards[0]['id']}\n" in note
        assert cards[1]["id"] in note and "사람 병합 승인 대기" in note
        assert not world.holds(c)


def test_ask_names_every_high_risk_card_and_repeats_only_on_change(client, world):
    risky, plain = pair(client, world)
    third = card(client, "approve")
    world.titled(risky, plain, third)
    world.turn(plain)
    label(client, third, "risk:data-loss")
    world.turn(plain)
    world.turn(plain)
    first, second = asks(world, plain)
    assert f"고위험 라벨: {risky['id']}\n" in first
    assert f"고위험 라벨: {', '.join(sorted([risky['id'], third['id']]))}\n" in second
    assert not world.merges


@pytest.mark.parametrize("state", ["done", "cancelled"])
def test_finished_high_risk_card_does_not_hold(client, world, state):
    risky, plain = pair(client, world)
    finish(client, risky, state)
    assert world.turn(plain)["state"] == "done"
    assert len(world.merges) == 1 and not asks(world, plain)


# --- 기준 3 ---

@pytest.mark.parametrize("verdict,why", [(None, "판정 전"), ("request-changes", "반려")])
def test_human_is_asked_only_after_every_card_is_approved(client, world, verdict, why):
    risky, plain = pair(client, world, verdict)
    note = held(world, risky, plain)
    assert why in note and not asks(world, risky)
    # 모두 승인돼도 자동 병합은 하지 않으므로 대기 안내도 그렇게 적는다
    assert "자동으로 병합한다" not in note and "사람에게 병합을 요청한다" in note
    if verdict:
        resubmit(client, world.get(plain))
    approve(client, world.get(plain))
    for c in (risky, plain):
        world.turn(c)
        assert len(asks(world, c)) == 1
    assert not world.merges


def test_unapproved_high_risk_card_is_waited_for_first(client, world):
    """일반 카드 차례에 기다리는 카드가 고위험 카드여도 같다."""
    risky, plain = card(client), card(client, "approve")
    label(client, risky, "risk:security")
    world.titled(risky, plain)
    assert "사람에게 병합을 요청한다" in held(world, plain, risky)
    assert not asks(world, plain)


def test_high_risk_card_with_other_commit_is_not_offered_to_human(client, world):
    risky, stale = card(client, "approve"), card(client, "approve", OLD_HEAD)
    label(client, risky, "risk:security")
    world.titled(risky, stale)
    held(world, risky, stale)
    assert not asks(world, risky)


def test_request_is_withdrawn_when_a_card_is_rejected_again(client, world):
    """마지막 안내가 늘 지금 상태다 — 같은 내용이라도 사이에 다른 안내가 있었으면 다시 쓴다."""
    risky, plain = pair(client, world, "request-changes")
    seen = []

    def turn():
        world.turn(risky)
        world.turn(risky)
        notes = [c["body"] for c in world.get(risky)["comments"]
                 if c["author"] == "probe" and "-hold" in c["body"].split(" ")[0]]
        assert len(notes) == len(seen) + 1
        seen.append(notes[-1].split(" ")[0])

    turn()
    approve(client, world.get(plain))
    turn()
    approve(client, world.get(plain), "request-changes")
    turn()
    approve(client, world.get(plain))
    turn()
    assert seen[0] == seen[2] != seen[1] == seen[3]
    assert "bundle" in seen[0] and "high-risk" in seen[1] and not world.merges


def test_label_added_while_waiting_updates_the_notice(client, world):
    ok, other = card(client, "approve"), card(client)
    world.titled(ok, other)
    assert "자동으로 병합한다" in held(world, ok, other)
    label(client, other, "risk:security")
    world.turn(ok)
    world.turn(ok)
    notes = world.holds(ok)
    assert len(notes) == 2 and "사람에게 병합을 요청한다" in notes[1]


# --- 기준 4 ---

@pytest.mark.parametrize("bundled", [True, False])
@pytest.mark.parametrize("broken", ["missing", None, "risk:security", [None]], ids=str)
def test_unreadable_labels_never_merge_and_are_retried(client, world, monkeypatch, broken, bundled):
    """라벨을 읽지 못하면 병합도 안내도 하지 않는다. 다음 주기에 읽히면 정상으로 돌아온다."""
    ok = card(client, "approve")
    other = card(client, "approve") if bundled else ok
    world.titled(*([ok, other] if bundled else [ok]))
    api = world.api

    def unreadable(url, path, method="GET", body=None):
        out = api(url, path, method, body)
        if method == "GET" and path == f"/issues/{other['id']}":
            out.pop("labels")
            if broken != "missing":
                out["labels"] = broken
        return out

    monkeypatch.setattr(core, "api", unreadable)
    assert world.turn(ok)["state"] == "review"
    assert not world.merges and not asks(world, ok) and not world.holds(ok)
    monkeypatch.setattr(core, "api", api)
    assert world.turn(ok)["state"] == "done" and len(world.merges) == 1


# --- 기준 5 ---

@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_human_merge_finishes_every_card_with_receipt(client, world, order):
    cards = pair(client, world)
    for c in cards:
        world.turn(c)
    world.merged = True  # 사람이 GitHub에서 병합
    for i in order:
        got = world.turn(cards[i])
        assert got["state"] == "done"
        assert got["delivery_receipt"]["head_sha"] == HEAD
        assert got["delivery_receipt"]["merge_commit"] == "b" * 40
    assert not world.merges


# --- 기준 6 ---

@pytest.mark.parametrize("turn_of", [0, 1])
def test_removing_the_label_resumes_automatic_merge(client, world, turn_of):
    cards = pair(client, world)
    world.turn(cards[turn_of])
    assert not world.merges
    label(client, cards[0])
    assert world.turn(cards[turn_of])["state"] == "done"
    assert world.turn(cards[1 - turn_of])["state"] == "done"
    assert len(world.merges) == 1


def test_bundle_without_high_risk_card_merges(client, world):
    a, b = card(client, "approve"), card(client, "approve")
    label(client, b, "security", "docs")  # risk: 접두어가 아니다
    world.titled(a, b)
    assert world.turn(a)["state"] == "done" and world.turn(b)["state"] == "done"
    assert len(world.merges) == 1 and not asks(world, a) + asks(world, b)


@pytest.mark.parametrize("finished", [False, True])
def test_single_high_risk_card_keeps_its_notice(client, world, finished):
    """카드가 하나뿐이면(끝난 카드만 함께 적혀 있어도) 안내의 표식과 문장이 전과 같다."""
    risky = card(client, "approve")
    label(client, risky, "risk:security")
    old = mk(client, title="취소한 카드")
    finish(client, old, "cancelled")
    world.titled(*([risky, old] if finished else [risky]))
    for _ in range(3):
        assert world.turn(risky)["state"] == "review"
    assert asks(world, risky) == [f"{ASK} {world.get(risky)['review_subject']}] {SINGLE}"]
    label(client, risky)
    assert world.turn(risky)["state"] == "done" and len(world.merges) == 1


# --- 기준 7 ---

def test_docs_and_policy_describe_the_bundle_rule():
    docs = Path(__file__).resolve().parents[1] / "docs"
    for name in ("gate-failure-rules.md", "tt-submission-review.md"):
        text = (docs / name).read_text()
        assert "tt-high-risk-hold" in text and "V1HQ" in text, name
        assert "고위험 대기(`tt-high-risk-hold`)를 먼저 보고" not in text
    assert "묶인" in policy.LABEL_SEMANTICS["high_risk"]["used_at"]
