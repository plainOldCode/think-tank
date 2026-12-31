"""SCKM(MB4S5TQP-SCKM) — 구현·리뷰·수정 지시문에 시험과 누락을 잡는 다섯 문장.
FEZW(MB671RX1-FEZW) — 확인은 그대로 다 하되, 저장소에 남길 시험은 싸고 겹치지 않게 쓰는 규칙.

문구를 소스에서 찾지 않고, 에이전트가 실제로 받는 계약과 발령 메시지를 검사한다."""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import db
import service
from app import create_app
from probe import core
from test_fm5k_review_repro import SUBJECT, _claimed, _fix_message, sent  # noqa: F401
from test_tt_lifecycle import snap, submitted

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client(tmp_path, monkeypatch):
    """운영과 같은 v2.2 계약을 쓰는 서버."""
    monkeypatch.setenv("TT_CONTRACT_VERSION", "2.2")
    return TestClient(create_app(str(tmp_path / "sckm.db")))


def _submitted(client):
    """제출까지 마친 카드. 공용 도우미의 보고에 v2.2가 요구하는 검증 수준만 더한다."""
    patch = client.patch

    def with_level(url, json):
        json["completion_report"]["verification"]["verification_level"] = "unit-test-verified"
        return patch(url, json=json)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(client, "patch", with_level)
        return submitted(client)


def _rule(text, name, card="SCKM", end="\n\n"):
    """계약에서 '**<이름> (<카드>).**' 문단 하나."""
    head = f"**{name} ({card}).**"
    assert head in text, f"{name} 문단이 없다"
    return " ".join(text.split(head, 1)[1].split(end, 1)[0].split())


# --- 기준 1: 구현 계약 ---

def test_새로_수령한_계약은_시험이_결함을_잡는지_확인하게_한다(client):
    rule = _rule(_claimed(client)["instructions"], "Tests that can fail")
    assert re.search(r"break one key condition .*on purpose.*tests fail.*restore", rule), rule
    assert "not evidence" in rule
    assert re.search(r"expected value.*same way the implementation", rule), rule
    assert re.search(r"[Oo]nly the related tests", rule)  # 전체 시험을 다시 돌리게 하지 않는다


def test_새로_수령한_계약은_완료_기준마다_들어가는_길을_모두_확인하게_한다(client):
    rule = _rule(_claimed(client)["instructions"], "Every way in")
    assert re.search(r"each acceptance item.*every (way|path)", rule), rule
    for case in ("missing value", "rejection", "failure", "reopening"):
        assert case in rule, case
    assert re.search(r"Checking a way in does not mean keeping a test for it", rule), rule


def test_새로_수령한_계약은_남길_시험을_싸고_겹치지_않게_쓰게_한다(client):
    text = _claimed(client)["instructions"]
    rule = _rule(text, "Tests you keep", "FEZW", end="\n\n**")
    missing = [name for name, pattern in {
        "1 가장 싼 층": r"cheapest layer that fails.*unit tests.*API tests.*real browser.*browser tests",
        "1 층마다 되풀이하지 않는다": r"not repeat the same check in another layer",
        "2 기존 시험에 더한다": r"existing test of the same screen or rule.*add the case there",
        "2 카드마다 파일을 만들지 않는다": r"not create a test file per card.*differ only in input.*one table",
        "3 준비를 함께 쓴다": r"[Rr]ead-only checks share.*change data stay isolated",
        "4 남길 것만 남긴다": r"[Cc]heck everything.*can break again and that no existing test catches.*commands and results",
        "4 고친 결함의 회귀 시험은 남긴다": r"[Aa]lways keep the regression test for a defect you fixed",
        "5 작게 둔다": r"a fifth of its time limit.*every combination.*why",
        "6 보고에 적는다": r"how many tests you added or changed.*layer.*added time.*why.*new",
        "저장소 규칙을 따른다": r"repository has its own test rules.*follow them",
        "합칠 때 대조표": r"not ask you to delete or merge existing tests.*where each old check now lives",
    }.items() if not re.search(pattern, rule)]
    assert not missing, (missing, rule)
    # 결함을 잡는 규칙은 새 규칙과 함께 그대로 전달된다
    assert re.search(r"run it unchanged before and after your fix", _rule(text, "Reviewer reproductions", "FM5K"))


def test_두_api_문서의_내용이_같다():
    assert (ROOT / "server/static/api.md").read_bytes() == \
        (ROOT / "skills/tt/references/api.md").read_bytes()


# --- 기준 2·3: 리뷰 계약 ---

def _connect(client, monkeypatch, mode):
    """수신 방식별 리뷰어를 등록하고, 그 리뷰어가 실제로 받은 발령을 돌려주는 함수를 준다."""
    received = []
    monkeypatch.setattr(service, "deliver",
                        lambda url, secret, payload: (received.append(payload), (200, "s"))[1])
    where = {"poll": {"runner_name": "r"}, "hook": {"base_url": "http://127.0.0.1:9"}}[mode]
    r = client.post("/agents", json={"name": "codex", "secret": "s", "receive_mode": mode, **where})
    assert r.status_code == 201, r.text

    def api(url, path, method="GET", body=None):
        r = client.request(method, path, json=body)
        assert r.status_code < 400, r.text
        return r.json()

    monkeypatch.setattr(core, "api", api)

    def inbox():
        if mode == "hook":
            return received
        assert not received
        r = client.get("/agents/r/pending", headers={"authorization": "Bearer s"})
        assert r.status_code == 200, r.text
        return r.json()
    return inbox


@pytest.fixture(params=["claim-review", "probe-hook", "probe-poll", "manual-hook", "manual-poll"])
def review_contract(request, client, monkeypatch):
    """리뷰어가 실제로 받는 계약 — 보낸 요청이 아니라 웹훅과 pending inbox에 도착한 내용이다."""
    issue = _submitted(client)
    sender, _, mode = request.param.partition("-")
    if sender == "claim":
        r = client.post(f"/issues/{issue['id']}/claim-review", json={"agent": "codex"})
        assert r.status_code == 200, r.text
        return r.json()["work_contract"]
    inbox = _connect(client, monkeypatch, mode)
    if sender == "probe":
        core.execute("http://tt", core.decide(snap(issue))[0])
    else:  # 정체 알림이 안내하는 명령: 계약을 싣지 않는다
        core.api("", f"/issues/{issue['id']}/dispatch", "POST", {
            "agent": "codex", "message": f"[auto review] 리뷰 요청 {issue['review_subject']}"})
    [got] = inbox()
    assert issue["review_subject"] in got["message"]
    # 카드에 고정된 구현 계약은 그대로다
    assert client.get(f"/issues/{issue['id']}").json()["work_contract"] == issue["work_contract"]
    return got["work_contract"]


@pytest.mark.parametrize("mode", ["hook", "poll"])
def test_구현과_수정_발령은_카드에_고정된_구현_계약을_받는다(client, monkeypatch, mode):
    issue = _submitted(client)
    inbox = _connect(client, monkeypatch, mode)
    for message in ("[발령] 구현", "[review-fix] 수정", "리뷰어에게 [auto review] 문구를 설명해라"):
        core.api("", f"/issues/{issue['id']}/dispatch", "POST", {"agent": "codex", "message": message})
        assert inbox()[-1]["work_contract"] == issue["work_contract"], message


def test_리뷰_계약은_호출자_너머까지_보고_지적마다_근거를_적게_한다(review_contract):
    assert review_contract["version"] == "review-v5"
    text = review_contract["instructions"]
    for place in ("API 응답", "DB 열", "다른 언어의 코드", "여러 단계 뒤의 화면"):
        assert place in text, place
    assert re.search(r"지적마다 실행한 명령, 실제 출력, 있어야 할 출력을 적는다", text)
    assert re.search(r"확인하지 않은 것은 의견으로 나누고 그것만으로 반려하지 않는다", text)


def test_리뷰_계약은_확인된_필수_조건_위반을_그대로_반려하게_한다(review_contract):
    text = review_contract["instructions"]
    rule = next(s for s in text.split(". ") if "사용자 확인 기록 누락" in s)
    for reason in ("충돌", "head 불일치", "필수 증거 누락", "접근 불가"):
        assert reason in rule, reason
    assert "확인한 명령과 결과를 적으면" in rule and "반려할 수 있다" in rule
    assert "접근 불가·미검증을 승인하지 않는다" in text  # 기존 규칙 유지
    # FEZW: 겹치거나 비싼 시험도 보되 의견으로만 남긴다
    assert "빠진 시험과 함께, 기존 시험과 겹치거나 더 싼 층으로 옮길 수 있는 시험도 본다" in text
    assert "겹침이나 층 선택만으로는 반려하지 않고 의견으로 남긴다" in text
    assert "저장소가 정한 시험 상한을 이유 없이 넘었을 때만 반려한다" in text


# --- 기준 4: 수정 발령 ---

def test_수정_발령은_같은_잘못을_함께_찾게_하되_범위를_지키게_한다(sent):  # noqa: F811
    msg = _fix_message(sent)
    assert re.search(r"지적된 곳만 고치지 말고 같은 잘못이 있는 다른 곳을 찾아 함께 고치고, "
                     r"어떻게 찾았는지 보고에 적어라", msg), msg
    assert "카드의 '하지 않는 것'은 고치지 않고 위치만 보고하라" in msg


# --- 기준 6: 이미 수령한 카드 ---

def test_이미_수령한_카드의_계약은_바뀌지_않는다(client):
    issue = _submitted(client)
    old = {"version": "tt-tdd-v2.2:" + "0" * 64, "instructions": "수령할 때 받은 계약",
           "report_required": False}
    assert old["version"] != client.get("/work-contract").json()["version"]
    with db.connect(client.app.state.db_path) as con:
        con.execute("UPDATE issues SET work_contract=?, state='in_progress', completion_report='' "
                    "WHERE id=?", (json.dumps(old), issue["id"]))
    report = {**issue["completion_report"], "contract_version": old["version"]}
    r = client.patch(f"/issues/{issue['id']}", json={"state": "done", "completion_report": report})
    assert r.status_code == 200, r.text  # 옛 계약 그대로 제출된다
    r = client.post(f"/issues/{issue['id']}/claim-review", json={"agent": "codex"})
    assert r.json()["work_contract"] == service.REVIEW_CONTRACT  # 리뷰어만 새 리뷰 계약을 본다
    got = client.get(f"/issues/{issue['id']}").json()
    assert got["work_contract"] == old
    assert got["completion_report"]["contract_version"] == old["version"]


# --- 기준 7: 문서 ---

def test_리뷰_계약_버전이_문서와_같다():
    """현재 동작을 설명하는 모든 문서. 지난 기록(changelog, archive)은 뺀다."""
    docs = [*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md"), *(ROOT / "server").rglob("*.md"),
            *(ROOT / "skills").rglob("*.md"), *(ROOT / "runner").glob("*.md")]
    found = {str(d.relative_to(ROOT)): set(re.findall(r"review-v\d+", d.read_text())) for d in docs}
    found = {name: versions for name, versions in found.items() if versions}
    assert {"README.md", "README.ko.md", "docs/tt-submission-review.md"} <= found.keys()
    assert all(v == {service.REVIEW_CONTRACT["version"]} for v in found.values()), found
