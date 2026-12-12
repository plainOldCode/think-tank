"""92E2(M9MK5JVS-92E2): '배포/deploy'를 앞으로의 계획·조건으로만 말한 live 보고는 호스트 변경이 아니다.

C22N 리뷰 #17707 비차단 지적: HOST_CHANGE가 보고 서술 전체에서 배포/deploy를 잡아, 실제 호스트를
바꾸지 않고 '병합 후 배포 필요'라고만 쓴 live-verified 보고도 host_artifacts를 요구받았다.
실제 변경 서술(명령·설치본·'배포했다')은 계속 잡고, 실패 메시지에 근거(필드·표현)를 보인다.
"""
import pytest

from test_4en8_rework import precheck, repo, report  # noqa: F401 (fixture)
from test_c22n_host_artifacts import ART, _live


def _rep(repo, summary="파서 리팩터", limitations="", **v):
    return report(repo, implementation={"summary": summary, "commands": "git show --stat HEAD"},
                  verification=_live(**v), limitations=limitations)


@pytest.mark.parametrize("field,text", [
    ("limitations", "서버 코드라 병합 후 mini 배포 필요 — 운영 반영은 배포 뒤"),
    ("limitations", "배포 전에는 운영 서버가 새 필드를 거부한다"),
    ("limitations", "배포 예정, 이 보고는 브라우저 실사용 검증까지"),
    ("summary", "UI 문구 수정 — needs deploy after merge"),
    ("limitations", "will deploy once approved; not deployed yet"),
])
def test_계획·조건으로만_말한_배포는_요구하지_않는다(repo, field, text):
    kw = {"summary": text} if field == "summary" else {"limitations": text}
    rc, out = precheck(repo, _rep(repo, **kw))
    assert rc == 0, out


@pytest.mark.parametrize("summary", [
    "mini에 배포했다: git pull --ff-only",
    "병합 후 mini에 배포 완료",
    "deployed to the worker host",
    "설치본에 복사(cmp 동일)",
    "launchctl kickstart -k 로 재시작",
    "systemctl --user restart tt-claude-adapter.service",
])
def test_실제_호스트_변경_서술은_계속_실패(repo, summary):
    rc, out = precheck(repo, _rep(repo, summary=summary))
    assert rc == 1 and "host_artifacts" in out, out


def test_실패_메시지는_근거_필드와_표현을_보인다(repo):
    rc, out = precheck(repo, _rep(repo, limitations="되돌리기 불필요",
                                  summary="문서 정리 후 mini에 배포했다"))
    assert rc == 1
    assert "implementation.summary" in out and "배포했" in out


def test_산출물이_있으면_여전히_통과(repo):
    rc, out = precheck(repo, _rep(repo, summary="mini에 배포했다", host_artifacts=[ART]))
    assert rc == 0, out


@pytest.mark.parametrize("text", ["롤백용 백업 태그 deploy-backup-20261211 확인",
                                  "workflow deploy_preview.yml 은 변경 없음", "docs/deploy.md 참고"])
def test_이름·경로_속_deploy는_배포가_아니다(repo, text):
    rc, out = precheck(repo, _rep(repo, limitations=text))
    assert rc == 0, out
