"""VHCR(M9MKXT6K-VHCR): 92E2 리뷰 #17758 비차단 지적 보강.

① '배포 후 실사용 확인'·'배포 뒤 /health 200 확인'은 배포한 뒤 검증한 서술 — 신호
② ./scripts/deploy.sh·tt-reinstall-gate.sh 실행 기록 — 신호
③ '해결 방안 배포'의 '방안'은 부정('안')이 아니다
"""
import pytest

from test_4en8_rework import precheck, repo, report  # noqa: F401 (fixture)
from test_c22n_host_artifacts import _live


def _rep(repo, summary="파서 리팩터", limitations="", commands="git show --stat HEAD"):
    return report(repo, implementation={"summary": summary, "commands": commands},
                  verification=_live(), limitations=limitations)


@pytest.mark.parametrize("text", ["mini 배포 후 실사용 확인", "배포 뒤 /health 200 확인",
                                  "배포 이후 확인했다", "deploy 후 스모크 통과"])
def test_배포_뒤_확인한_서술은_신호(repo, text):
    rc, out = precheck(repo, _rep(repo, summary=text))
    assert rc == 1 and "host_artifacts" in out, out


@pytest.mark.parametrize("text", ["병합 후 배포 필요", "배포 뒤 확인 예정", "배포 후 확인 필요",
                                  "배포 뒤 실사용 확인할 것", "운영 반영은 배포 뒤"])
def test_배포_뒤_확인이라도_계획이면_통과(repo, text):
    rc, out = precheck(repo, _rep(repo, limitations=text))
    assert rc == 0, out


@pytest.mark.parametrize("cmd", ["./scripts/deploy.sh --tag v1", "ssh mini './deploy.sh'",
                                 "bash scripts/tt-reinstall-gate.sh"])
def test_배포_스크립트_실행은_신호(repo, cmd):
    rc, out = precheck(repo, _rep(repo, commands=cmd))
    assert rc == 1 and "host_artifacts" in out, out


def test_방안_속_안은_부정이_아니다(repo):
    rc, out = precheck(repo, _rep(repo, summary="해결 방안 배포 완료"))
    assert rc == 1, out
    rc, out = precheck(repo, _rep(repo, summary="해결 방안 배포"))
    assert rc == 1, out                                        # 애매 → 보수적으로 신호


def test_띄어_쓴_안은_여전히_부정(repo):
    rc, out = precheck(repo, _rep(repo, limitations="아직 안 배포 — 승인 대기"))
    assert rc == 0, out


# ── 리뷰 17784 반영 ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["배포 전 확인", "배포 전 로컬 시험 통과", "배포 전에 스모크 통과 확인",
                                  "deploy 전 smoke 통과", "배포는 리뷰어 승인 후 — 단위 시험 통과",
                                  "deploy before merge; tests passed", "배포 후 확인하기로 함"])
def test_배포_전·승인_후_서술의_검증어는_신호가_아니다(repo, text):
    rc, out = precheck(repo, _rep(repo, limitations=text))
    assert rc == 0, out


@pytest.mark.parametrize("text", ["배포 안 함", "배포 안함", "배포 안 했음", "배포하지 않음", "배포 안 됨"])
def test_뒤쪽_동사_부정은_신호가_아니다(repo, text):
    rc, out = precheck(repo, _rep(repo, limitations=text))
    assert rc == 0, out


def test_1200_passed의_200은_검증어가_아니다(repo):
    rc, out = precheck(repo, _rep(repo, limitations="배포 후 1200 passed 기록 예정"))
    assert rc == 0, out
