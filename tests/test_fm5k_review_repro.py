"""FM5K(MASADVBM-FM5K) — 반려 수정 때 리뷰어 재현 재실행 + 삭제·되돌리기 스크립트 거부 시험.

B21P 2주차 분석: 두 번째 이후 반려 10건 중 5건이 덜 고친 재제출이었고, 데이터를 지우거나
되돌리는 스크립트에서 반려 7건이 나왔다. 실제 발령 메시지와 실제 제공되는 계약을 검사한다."""
import re

import pytest
from fastapi.testclient import TestClient

from app import create_app
from probe import core, tt_lifecycle

SUBJECT = "TT#M-S@a1/x"


@pytest.fixture
def sent(monkeypatch):
    """execute()가 /dispatch로 보낸 본문을 모은다(네트워크 없음)."""
    cur = {"id": "M-S", "state": "review", "assignee": "worker", "version": 1,
           "execution_attempt": 1, "comments": []}
    out = []

    def api(url, path, method="GET", body=None):
        if path.endswith("/dispatch"):
            out.append(body)
            return {"status": "ok", "id": 1}
        return dict(cur)
    monkeypatch.setattr(core, "api", api)
    monkeypatch.setattr(tt_lifecycle, "eligible", lambda _c: True)
    monkeypatch.setattr(tt_lifecycle, "subject", lambda _c: SUBJECT)
    monkeypatch.setattr(tt_lifecycle, "verdict", lambda _c: "request-changes")
    return out


def _fix_message(sent):
    tt_lifecycle.execute(core, "http://tt", {
        "issue": "M-S", "agent": "worker", "subject": SUBJECT,
        "action": "tt-review-fix", "marker": f"[tt-review-fix {SUBJECT}]"})
    assert len(sent) == 1, sent
    return sent[0]["message"]


def test_반려_수정_발령은_리뷰어_재현을_전후로_다시_실행하게_한다(sent):
    msg = _fix_message(sent)
    assert "고치기 전과 후" in msg and "조건을 바꾸지 말고" in msg
    assert "verification.evidence" in msg


def test_반려_수정_발령은_실행할_수_없을_때의_기록을_안내한다(sent):
    msg = _fix_message(sent)
    assert re.search(r"실행할 수 없으면[^.]*이유[^.]*대체 검증[^.]*limitations", msg), msg


def test_기존_재제출_안내는_유지된다(sent):
    msg = _fix_message(sent)
    assert msg.startswith(f"[review-fix] TT 카드 M-S, 제출물 {SUBJECT} request-changes.")
    assert "tt submit M-S --report report.json" in msg and "기다리지 말고 종료" in msg


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TT_CONTRACT_VERSION", "2.2")
    return TestClient(create_app(str(tmp_path / "fm5k.db")))


def _claimed(client):
    i = client.post("/issues", json={"title": "t", "acceptance": "완료 기준: 시험 통과"}).json()
    return client.post(f"/issues/{i['id']}/claim", json={"agent": "worker"}).json()["work_contract"]


@pytest.mark.parametrize("source", ["endpoint", "claim"])
def test_계약은_되돌리기_스크립트의_네_가지_거부_시험을_요구한다(client, source):
    c = client.get("/work-contract").json() if source == "endpoint" else _claimed(client)
    assert c["version"].startswith("tt-tdd-v2.2:")
    text = c["instructions"]
    assert "Destructive or revert scripts (FM5K)" in text
    rule = text.split("Destructive or revert scripts (FM5K)", 1)[1].split("\n\nFlat top-level", 1)[0]
    assert "refuses and changes nothing" in rule
    for n, key in enumerate(("edited after", "new reference or attachment", "wrong order",
                             "never applied"), 1):
        assert re.search(rf"^{n}\. .*{key}", rule, re.M), (n, key)


@pytest.mark.parametrize("source", ["endpoint", "claim"])
def test_계약은_리뷰어_재현_재실행을_요구한다(client, source):
    c = client.get("/work-contract").json() if source == "endpoint" else _claimed(client)
    assert "Reviewer reproductions (FM5K)" in c["instructions"]
