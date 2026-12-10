"""M9FTYWFE-N5NX (QF89 P0) — 리뷰 불가 제출(result≠passed 등)이 주인 없이 남지 않게.

운영 실측(10/09~12/10 이벤트): 비성공 제출 38건. 서버는 review로 옮기고 DONE_GATE 안내
코멘트만 남긴다. probe는 eligible(passed·현재 회차·현재 계약)만 리뷰를 발령하고, 정체 규칙
7종도 같은 조건으로 건너뛰어 아무도 알림을 받지 않았다 — 6건이 60분 넘게(최대 246분)
사람/hermes가 우연히 볼 때까지 방치됐다. 규칙 submission-not-reviewable이 이를 감지·알린다.
"""
import pytest

from conftest import mk
from test_dksh_stalls import assert_lifecycle_detect, assert_resolved, sweep, _stall_comments

RULE = "submission-not-reviewable"


@pytest.fixture(autouse=True)
def _no_grace(monkeypatch):
    for k in ("SUBMISSION_NOT_REVIEWABLE", "REVIEW_NOT_ISSUED"):
        monkeypatch.setenv(f"TT_STALL_GRACE_{k}", "0")


def _claimed(client, title="work"):
    issue = mk(client, title=title)
    return client.post(f"/issues/{issue['id']}/claim", json={"agent": "worker"}).json()


def _report(issue, result, **over):
    proof = {
        "contract_version": issue["work_contract"]["version"],
        "attempt": issue["execution_attempt"], "method": "planned", "result": result,
        "design": {"criteria": "c", "verification": "v"},
        "implementation": {"summary": "s", "commands": "c"},
        "verification": {"commands": "test", "evidence": "1 passed" if result == "passed" else "1 failed"},
    }
    proof.update(over)
    return proof


def _submit(client, issue, result, **over):
    r = client.patch(f"/issues/{issue['id']}",
                     json={"state": "done", "completion_report": _report(issue, result, **over)})
    assert r.status_code == 200, r.text
    got = client.get(f"/issues/{issue['id']}").json()
    assert got["state"] == "review"
    return got


@pytest.mark.parametrize("result", ["failed", "inconclusive"])
def test_비성공_제출을_감지하고_재제출로_해소(client, result):
    issue = _submit(client, _claimed(client), result)
    key = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part=f"tt submit {issue['id']}")
    body = _stall_comments(client, issue["id"])[0]["body"]
    assert f"result={result}" in body
    assert f"tt edit {issue['id']} --state todo" in body      # 재작업 경로
    assert f"tt verify {issue['id']} --human" in body         # 사람 판정 경로
    # 같은 회차 재제출(passed) → 리뷰 대상이 되면 해소
    _submit(client, issue, "passed")
    assert_resolved(client, issue["id"], key)


def test_재작업_todo로_해소(client):
    issue = _submit(client, _claimed(client), "failed")
    key = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part="--state todo")
    r = client.patch(f"/issues/{issue['id']}", json={"state": "todo"})
    assert r.status_code == 200, r.text
    assert_resolved(client, issue["id"], key)


def test_사람_판정으로_해소(client):
    issue = _submit(client, _claimed(client), "inconclusive")
    key = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part="--human")
    r = client.post(f"/issues/{issue['id']}/verify",
                    json={"verifier": "human@laptop", "human": True, "evidence": "사람 확인"})
    assert r.status_code == 200, r.text
    assert_resolved(client, issue["id"], key)


def test_유예_안에서는_감지하지_않는다(client, monkeypatch):
    monkeypatch.setenv("TT_STALL_GRACE_SUBMISSION_NOT_REVIEWABLE", "15")
    issue = _submit(client, _claimed(client), "failed")
    out = sweep(client)
    assert not [k for k in out["detected"] if k.startswith(f"{RULE}:")]


def test_기본_유예는_15분(monkeypatch):
    import stalls
    monkeypatch.delenv("TT_STALL_GRACE_SUBMISSION_NOT_REVIEWABLE", raising=False)
    assert stalls.grace_min(stalls.RULES_BY_ID[RULE]) == 15


def test_리뷰_대상인_제출에는_울리지_않는다(client):
    issue = _submit(client, _claimed(client), "passed")
    out = sweep(client)
    assert not [k for k in out["detected"] if k.startswith(f"{RULE}:")]


def test_재제출마다_다른_정체로_본다(client):
    # 같은 회차에서 failed → failed 재제출: 제출물이 바뀌면 새 정체(이전 것은 해소)
    claimed = _claimed(client)
    issue = _submit(client, claimed, "failed")
    k1 = assert_lifecycle_detect(client, issue["id"], RULE, cmd_part="tt submit")
    _submit(client, claimed, "failed", verification={"commands": "test2", "evidence": "2 failed"})
    out = sweep(client)
    assert k1 in out["resolved"]
    assert [k for k in out["detected"] if k.startswith(f"{RULE}:{issue['id']}:")]
