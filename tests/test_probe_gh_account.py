"""probe gh 계정 선택 — 저장소(프로젝트)별 계정(2026-12-10 운영 장애).

mini의 gh 활성 계정은 seungkun-shim(hicares 등)이고 think-tank는 plainOldCode라,
probe 자동 병합이 'seungkun-shim does not have the correct permissions to execute
MergePullRequest'로 매 주기 실패했다(PR #218). 전역 gh auth switch는 사람의 동시
gh 작업과 경합하므로, 호출마다 저장소에 맞는 계정의 토큰을 GH_TOKEN으로 준다.
"""
import subprocess

import pytest

from probe import http


@pytest.fixture
def calls(monkeypatch):
    seen = []
    http._TOKENS.clear()

    def fake_run(argv, capture_output=True, text=True, timeout=None, env=None):
        if argv[1:3] == ["auth", "token"]:
            user = argv[argv.index("-u") + 1]
            seen.append(("token", user))
            return subprocess.CompletedProcess(argv, 0, f"tok-{user}\n", "")
        seen.append(("gh", argv[1:], (env or {}).get("GH_TOKEN")))
        return subprocess.CompletedProcess(argv, 0, "{}", "")
    monkeypatch.setattr(http.subprocess, "run", fake_run)
    monkeypatch.setenv("TT_GH_ACCOUNTS", "plainOldCode/*=plainOldCode, *=seungkun-shim")
    return seen


def _gh_calls(seen):
    return [c for c in seen if c[0] == "gh"]


def test_think_tank_병합은_plainOldCode로(calls):
    http.gh_exec("pr", "merge", 218, "--repo", "plainOldCode/think-tank", "--squash")
    assert _gh_calls(calls)[0][2] == "tok-plainOldCode"


def test_다른_저장소는_기본_계정으로(calls):
    http.gh_json("pr", "view", 3, "--repo", "someorg/hicares", "--json", "state")
    assert _gh_calls(calls)[0][2] == "tok-seungkun-shim"


def test_api_경로에서도_저장소를_읽는다(calls):
    http.gh_json("api", "repos/plainOldCode/think-tank/compare/main...abc")
    assert _gh_calls(calls)[0][2] == "tok-plainOldCode"


def test_구체적인_패턴이_우선한다(calls, monkeypatch):
    monkeypatch.setenv("TT_GH_ACCOUNTS", "plainOldCode/*=plainOldCode,plainOldCode/x=seungkun-shim")
    http.gh_exec("pr", "view", 1, "--repo", "plainOldCode/x")
    http.gh_exec("pr", "view", 1, "--repo", "plainOldCode/think-tank")
    assert [c[2] for c in _gh_calls(calls)] == ["tok-seungkun-shim", "tok-plainOldCode"]


def test_토큰은_계정별로_캐시된다(calls):
    for _ in range(3):
        http.gh_exec("pr", "view", 1, "--repo", "plainOldCode/think-tank")
    assert [c for c in calls if c[0] == "token"] == [("token", "plainOldCode")]


def test_설정이_없으면_기존처럼_활성_계정(calls, monkeypatch):
    monkeypatch.delenv("TT_GH_ACCOUNTS")
    http.gh_exec("pr", "view", 1, "--repo", "plainOldCode/think-tank")
    assert _gh_calls(calls)[0][2] is None and not [c for c in calls if c[0] == "token"]


def test_토큰은_오류_메시지에_새지_않는다(calls, monkeypatch):
    def failing(argv, capture_output=True, text=True, timeout=None, env=None):
        if argv[1:3] == ["auth", "token"]:
            return subprocess.CompletedProcess(argv, 0, "tok-secret\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "GraphQL: denied")
    monkeypatch.setattr(http.subprocess, "run", failing)
    with pytest.raises(RuntimeError) as e:
        http.gh_exec("pr", "merge", 1, "--repo", "plainOldCode/think-tank")
    assert "tok-secret" not in str(e.value) and "denied" in str(e.value)
    assert "plainOldCode" in str(e.value)          # 어떤 계정으로 실패했는지는 보인다
