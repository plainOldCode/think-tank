"""SCKM(MB4S5TQP-SCKM) — 구현·리뷰·수정 지시문에 시험과 누락을 잡는 다섯 문장.
FEZW(MB671RX1-FEZW) — 확인은 그대로 다 하되, 저장소에 남길 시험은 싸고 겹치지 않게 쓰는 규칙.
V0MZ(MBB9HSJB-V0MZ) — 화면 캡처는 커밋하지 않고 PR에 첨부하고, 리뷰어는 토큰으로 받아 연다.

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


# --- 기준 1: 구현 계약 ---

# 문단 전체를 대조한다. 조각만 보면 more than을 less than으로 바꾸거나 Never를 빼도 통과한다(#23079).
RULES = {
    "Test scope (FY4K)": (
        "During a round run the tests that exercise what you changed (the changed modules' tests, "
        "the new regression tests with their red run, and the contract/doc parity tests) — those "
        "executed blocks are the behavioral evidence above. Do not re-run the whole suite on "
        "every resubmission: the full regression is carried by the CI run on the **same head** "
        '(`pytest -n auto` on every code PR). Cite it as an evidence block, e.g. `{"command": "CI '
        'run <run-id> tests @<head sha8>", "exit_code": 0, "output_snippet": "<N> passed"}`. Run '
        "the full suite yourself only when CI is unavailable for that head or you changed shared "
        "fixtures/test infrastructure."
    ),
    "Tests that can fail (SCKM)": (
        "Before submitting, break one key condition you changed on purpose, confirm that its tests "
        "fail, then restore it. A test that still passes is not evidence. Run only the related tests "
        "for this. Never compute an expected value the same way the implementation does."
    ),
    "Every way in (SCKM)": (
        "For each acceptance item, list every way to reach it and check each one, including missing "
        "values, rejection, failure and reopening. Checking a way in does not mean keeping a test for "
        "it; the next rule decides that."
    ),
    "Tests you keep (FEZW)": (
        "Check everything, but keep in the repository only tests for what can break again and that no "
        "existing test catches; report the other checks as commands and results. Always keep the "
        "regression test for a defect you fixed. 1. Write each test in the cheapest layer that fails "
        "when the defect appears: calculations and wording in unit tests, permissions and API "
        "responses in API tests, and only what needs a real browser (layout, focus, navigation) in "
        "browser tests. Do not repeat the same check in another layer. 2. First look for an existing "
        "test of the same screen or rule and add the case there. Do not create a test file per card. "
        "Put cases that differ only in input in one table. 3. Read-only checks share login, open "
        "page, app and database setup. Tests that change data stay isolated. 4. Split a test that "
        "takes more than a fifth of its time limit when run alone. If it runs every combination, say "
        "why. 5. Report how many tests you added or changed, their layer, the added time, and why "
        "each new test or file was needed. If the repository has its own test rules, follow them. "
        "This does not ask you to delete or merge existing tests; if you do, report where each old "
        "check now lives."
    ),
    "Screen captures (V0MZ)": (
        "Do not commit screen captures to the repository: attach only a few representative ones to "
        "the PR and put the comment URL in the report. If the repository has its own rule, follow that."
    ),
    "Reviewer reproductions (FM5K)": (
        "When a request-changes verdict includes a reproduction (command, test or input), run it "
        "unchanged before and after your fix and put both results in evidence blocks. Changing its "
        "conditions (timing, batching, input values) does not count as a rerun. If you cannot run it, "
        "state why and what you verified instead in `limitations`."
    ),
    "Destructive or revert scripts (FM5K)": (
        "A script that deletes or reverts data must be tested to confirm that it refuses and changes "
        "nothing in each of these cases: 1. a value it loaded was edited after the load; 2. a new "
        "reference or attachment now points at a row it loaded; 3. scripts that depend on each other "
        "are applied or reverted in the wrong order; 4. it was never applied, and existing data "
        "happens to use the same identifiers. If a case cannot occur for the script, say why in "
        "`limitations`."
    ),
}


def test_새로_수령한_계약은_시험_규칙_문단을_그대로_담는다(client):
    text = " ".join(_claimed(client)["instructions"].split())
    assert [name for name, rule in RULES.items() if f"**{name}.** {rule}" not in text] == []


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
    assert review_contract["version"] == "review-v7"
    text = review_contract["instructions"]
    for rule in ("호출자에서 멈추지 말고 API 응답, DB 열, 같은 계산을 하는 다른 언어의 코드, "
                 "여러 단계 뒤의 화면까지 본다. ",
                 "시험 범위(FY4K): 보고 head와 일치하는 CI 성공을 전체 회귀 증거로 인정한다 — "
                 "독립 실행은 변경 관련 시험과 경계 재현에 쓰고, 전체 시험 재실행은 그 head의 CI가 "
                 "없거나 실패·불일치일 때만 한다. ",
                 "지적마다 실행한 명령, 실제 출력, 있어야 할 출력을 적는다. ",
                 "확인하지 않은 것은 의견으로 나누고 그것만으로 반려하지 않는다. ",
                 # FEZW: 겹치거나 비싼 시험도 보되 의견으로만 남긴다
                 "빠진 시험과 함께, 기존 시험과 겹치거나 더 싼 층으로 옮길 수 있는 시험도 본다. "
                 "겹침이나 층 선택만으로는 반려하지 않고 의견으로 남긴다. "
                 "저장소가 정한 시험 상한을 이유 없이 넘었을 때만 반려한다. ",
                 # V0MZ: 비공개 저장소의 첨부를 여는 명령을 그대로 준다
                 "비공개 저장소의 PR에 첨부된 화면 캡처는 로그인 없이는 404이므로 토큰으로 받아서 본다: "
                 # 고정 경로에 받으면 동시에 도는 리뷰가 서로의 그림을 덮어쓴다
                 '`d=$(mktemp -d) && curl -fsSL -H "Authorization: Bearer $(gh auth token)" '
                 '-o "$d/capture.png" https://github.com/user-attachments/assets/<id> '
                 '&& echo "$d/capture.png"`. '):
        assert rule in text, rule


def test_리뷰_계약은_확인된_필수_조건_위반을_그대로_반려하게_한다(review_contract):
    text = review_contract["instructions"]
    assert ("충돌, head 불일치, 접근 불가, 필수 증거 누락, 사용자 확인 기록 누락은 "
            "확인한 명령과 결과를 적으면 반려할 수 있다. ") in text
    assert "접근 불가·미검증을 승인하지 않는다" in text  # 기존 규칙 유지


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
