"""P5BB(M9NB0BRW-P5BB): 병합 뒤 운영 단계가 든 완료 기준을 기계 검출 (RPXH acceptance 전환).

63YX 반려 #17986: 완료 기준 4 '러너 plist 적용·재시작 후 서버 로그에서 401 소멸 확인'은 병합 뒤에만
가능한데 승인=병합=종결이라 승인 전 충족할 수 없었다. precheck이 카드 acceptance를 읽어, 운영 단계
항목이 있는데 보고가 live-verified가 아니고 후속 카드로 분리한 표기도 없으면 실패한다.
tt new·tt claim은 같은 규칙으로 경고만 한다.
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_4en8_rework import PRECHECK, ROOT, precheck, repo, report  # noqa: F401 (fixture)

ORIG_63YX = ("1) TT_RUNNER_POLL=0이면 poll 스레드를 시작하지 않는다 — 시험 2) 기본(60)은 그대로 폴링 — 시험 "
             "3) 401이면 시간당 한 번 원인 로그 — 시험 4) 대상 러너 plist에 TT_RUNNER_POLL=0 적용·재시작 후 "
             "서버 로그에서 401 소멸 확인 5) changelog")
CARDS = {
    "OPS-1": ORIG_63YX,
    "SPLIT-1": ("1) poll 스레드 미기동 — 시험 2) changelog. (운영 적용 — 러너 plist 적용·재시작·서버 로그 401 "
                "소멸 확인 — 은 병합 뒤에만 가능하므로 후속 카드 M9NAZRE7-N9ZM로 분리)"),
    "TESTED-1": "1) 서버 재시작 후에도 큐가 유지된다 — 시험 2) changelog",
    "NEG-1": "1) 러너 재시작 없이 설정을 다시 읽는다 2) 배포 후 확인 불필요한 문서 변경만",
    "PLAIN-1": "1) 파서가 빈 줄을 건너뛴다 2) changelog",
    "DEPLOY-1": "1) 파서 수정 2) mini에 배포 후 /health 200 확인",
}


class _TT(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _card(self, iid):
        if iid not in CARDS:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({"id": iid, "state": "in_progress", "title": "t", "assignee": "w-1",
                           "acceptance": CARDS[iid], "comments": []}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._card(self.path.rsplit("/", 1)[-1])

    def do_POST(self):                       # /issues/<id>/claim
        n = int(self.headers.get("content-length") or 0)
        self.rfile.read(n)
        self._card(self.path.split("/")[2])


@pytest.fixture
def tt_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


def _unit(repo, **over):
    return report(repo, implementation={"summary": "파서 수정", "commands": "git show --stat HEAD"}, **over)


def test_운영_단계_기준이_있는데_unit_보고면_실패하고_항목을_보인다(repo, tt_url):
    rc, out = precheck(repo, _unit(repo), "--issue", "OPS-1", "--tt", tt_url)
    assert rc == 1, out
    assert "완료 기준 4)" in out and "plist" in out and "후속" in out


def test_후속_카드로_분리한_표기가_있으면_통과(repo, tt_url):
    rc, out = precheck(repo, _unit(repo), "--issue", "SPLIT-1", "--tt", tt_url)
    assert rc == 0, out


@pytest.mark.parametrize("card", ["TESTED-1", "NEG-1", "PLAIN-1"])
def test_시험_대상·부정·무관_기준은_통과(repo, tt_url, card):
    rc, out = precheck(repo, _unit(repo), "--issue", card, "--tt", tt_url)
    assert rc == 0, out


def test_배포_후_확인_기준도_운영_단계(repo, tt_url):
    rc, out = precheck(repo, _unit(repo), "--issue", "DEPLOY-1", "--tt", tt_url)
    assert rc == 1 and "완료 기준 2)" in out, out


def test_live_verified_보고면_이_검사는_통과(repo, tt_url):
    ver = {"commands": "pytest -q", "verification_level": "live-verified",
           "evidence": [{"command": "pytest -q", "exit_code": 0, "output_snippet": "3 passed"}]}
    rc, out = precheck(repo, _unit(repo, verification=ver), "--issue", "OPS-1", "--tt", tt_url)
    assert "완료 기준" not in out, out


def test_result가_passed가_아니면_검사하지_않는다(repo, tt_url):
    rc, out = precheck(repo, _unit(repo, result="partial"), "--issue", "OPS-1", "--tt", tt_url)
    assert "완료 기준 4)" not in out, out


def test_카드를_읽지_못하면_경고만(repo, tt_url):
    rc, out = precheck(repo, _unit(repo), "--issue", "NOPE-1", "--tt", tt_url)
    assert rc == 0 and "완료 기준" in out and "경고" in out, out


def test_issue_없이는_검사하지_않는다(repo):
    rc, out = precheck(repo, _unit(repo))
    assert rc == 0 and "완료 기준" not in out, out


# ── --acceptance 모드(tt new·claim 경고) ───────────────────────────────────

def _lint(text):
    r = subprocess.run([sys.executable, "-I", str(PRECHECK), "--acceptance", text],
                       text=True, capture_output=True)
    return r.returncode, r.stdout + r.stderr


def test_acceptance_모드는_경고만_하고_0으로_끝난다():
    rc, out = _lint(ORIG_63YX)
    assert rc == 0 and "4)" in out and "경고" in out and "후속" in out
    for card in ("SPLIT-1", "TESTED-1", "NEG-1", "PLAIN-1"):
        rc, out = _lint(CARDS[card])
        assert rc == 0 and out.strip() == "", (card, out)


def _cli(tt_url, tmp_path, *args):
    env = {**os.environ, "TT_URL": tt_url, "TT_PRECHECK_SCRIPT": str(PRECHECK), "TT_AGENT": "w-1"}
    return subprocess.run(["bash", str(ROOT / "cli" / "tt"), *args], cwd=tmp_path, env=env,
                          text=True, capture_output=True, timeout=30)


def test_tt_claim은_운영_단계_기준을_경고한다(tt_url, tmp_path):
    r = _cli(tt_url, tmp_path, "claim", "OPS-1")
    assert r.returncode == 0, r.stderr
    assert "■ OPS-1" in r.stdout and "4)" in r.stderr and "후속" in r.stderr
    r = _cli(tt_url, tmp_path, "claim", "PLAIN-1")
    assert r.returncode == 0 and "완료 기준" not in r.stderr, r.stderr


def test_tt_new는_요청_전에_경고한다(tmp_path):
    r = _cli("http://127.0.0.1:9", tmp_path, "new", "제목", "-a", ORIG_63YX)
    assert "4)" in r.stderr and "후속" in r.stderr, r.stderr


# ── 실제 카드 578장 적용에서 나온 오탐 ─────────────────────────────────────

@pytest.mark.parametrize("text", [
    "1) 카드 생성·claim 시 acceptance에 운영 적용 신호(재시작·plist·launchctl·systemctl 등)가 있으면 경고",
    "1) 공통 규칙(페이지네이션·재시작·중복 처리·보존 범위) 준수",
    "1) 설정 저장(PUT)이 DB에 반영되고 재조회·재시작 후에도 유지된다",
    "1) 탭 라벨 목표 fs(결정 카드 값) 적용 후 같은 파이프라인 재측정에서 차이 1px 이하",
    "2) HOST_CHANGE 명령 이름에 tt-reinstall-gate.sh 추가, deploy.sh 실행(./scripts/deploy.sh)은 신호",
    "1) adapters/claude/install.sh가 Linux에서 systemd user unit을 쓴다 — 시험",
])
def test_예시_나열·동작_서술·코드_값_적용은_운영_단계가_아니다(text):
    rc, out = _lint(text)
    assert rc == 0 and out.strip() == "", out


@pytest.mark.parametrize("text", [
    "4) 설치본 반영(두 호스트 어댑터) 후 실사용 확인",
    "1) 게이트웨이 재시작, 두 토픽에서 /profile 실측",
    "2) 재빌드·배포 후 브라우저 실측",
    "3) launchd 재기동이 확인된다",
    "2) 워커에서 systemctl --user restart 후 상태 확인",
])
def test_실제_운영_단계는_잡는다(text):
    rc, out = _lint(text)
    assert rc == 0 and "완료 기준 경고" in out, out


# ── 리뷰 18054 반영: 순서로 요구한 운영 단계는 제외 규칙보다 우선 ──────────

EDGES = ["1) mini 배포 후 smoke test 통과",
         "1) pytest 통과 및 mini plist 반영·재시작 후 서버 로그 확인",
         "1) mini에서 ./scripts/deploy.sh 실행 후 /health 200 확인",
         "1) 운영 적용(launchctl kickstart 후 서버 로그 확인)"]


@pytest.mark.parametrize("text", EDGES)
def test_시험_단어·스크립트·괄호가_있어도_순서로_요구한_운영_단계는_잡는다(text):
    rc, out = _lint(text)
    assert rc == 0 and "완료 기준 경고: 1)" in out, out


@pytest.mark.parametrize("text", EDGES)
def test_같은_기준에_unit_보고는_precheck_실패(repo, tt_url, text):
    CARDS["EDGE-1"] = text
    try:
        rc, out = precheck(repo, _unit(repo), "--issue", "EDGE-1", "--tt", tt_url)
    finally:
        CARDS.pop("EDGE-1")
    assert rc == 1 and "완료 기준 1)" in out, out


@pytest.mark.parametrize("text", [
    "1) 카드 생성 시 운영 적용 신호(재시작·plist·배포 후·적용 후·서버 로그 확인 등)가 있으면 경고",
    "1) 뒤 문맥에 완료 동사가 오면 신호 — '배포 후 실사용 확인'·'배포 뒤 /health 200 확인' 실패",
    "1) \"병합 후 배포 필요\" 같은 미래 서술만 있는 보고는 통과",
])
def test_인용·등으로_끝나는_예시_나열은_절차가_아니다(text):
    rc, out = _lint(text)
    assert rc == 0 and out.strip() == "", out


# ── 리뷰 18065 반영: 백틱은 명령 표기, 순서 뒤의 부정은 단계 부정이 아니다 ──────

EDGES2 = ["1) mini에서 `launchctl kickstart` 실행 후 /health 200 확인",
          "1) mini에서 `./scripts/deploy.sh` 실행 후 /health 200 확인",
          "1) mini 배포 후 오류 없이 smoke test 통과",
          "1) mini 재시작 후 오류 없이 /health 200 확인"]


@pytest.mark.parametrize("text", EDGES2)
def test_백틱_명령과_순서_뒤_부정이_있어도_운영_단계는_잡는다(text):
    rc, out = _lint(text)
    assert rc == 0 and "완료 기준 경고: 1)" in out, out


@pytest.mark.parametrize("text", EDGES2)
def test_같은_기준에_unit_보고는_precheck_실패_18065(repo, tt_url, text):
    CARDS["EDGE-2"] = text
    try:
        rc, out = precheck(repo, _unit(repo), "--issue", "EDGE-2", "--tt", tt_url)
    finally:
        CARDS.pop("EDGE-2")
    assert rc == 1 and "완료 기준 1)" in out, out


@pytest.mark.parametrize("text", ["1) 러너 재시작 없이 설정을 다시 읽는다",
                                  "1) 서버 재시작 후에도 큐가 유지된다",
                                  "1) 배포하지 않고 문서만 고친다",
                                  "1) `systemctl` 호출 없이 상태를 읽는다",
                                  "1) 재시작 후 확인은 하지 않는다",
                                  "1) 배포 후 확인 불필요한 문서 변경만"])
def test_단계_자체의_부정과_동작_서술은_여전히_제외(text):
    rc, out = _lint(text)
    assert rc == 0 and out.strip() == "", out


# ── 리뷰 18069 반영: 결과 보장의 부정은 요구 부정이 아니다 ──────────────────

EDGES3 = ["1) mini 배포 후 오류가 발생하지 않음을 확인",
          "1) mini 재시작 후 작업이 유실되지 않음을 실측",
          "1) mini 재시작 후 데이터 손실 금지 — 실측 확인"]


@pytest.mark.parametrize("text", EDGES3)
def test_결과_보장의_부정이_있어도_운영_단계는_잡는다(text):
    rc, out = _lint(text)
    assert rc == 0 and "완료 기준 경고: 1)" in out, out


@pytest.mark.parametrize("text", EDGES3)
def test_같은_기준에_unit_보고는_precheck_실패_18069(repo, tt_url, text):
    CARDS["EDGE-3"] = text
    try:
        rc, out = precheck(repo, _unit(repo), "--issue", "EDGE-3", "--tt", tt_url)
    finally:
        CARDS.pop("EDGE-3")
    assert rc == 1 and "완료 기준 1)" in out, out


@pytest.mark.parametrize("text", ["1) after deploy, verify nothing is lost",
                                  "1) deploy to mini, then confirm /health 200",
                                  "1) restart the service, then confirm no errors",
                                  "1) 재시작 후 로그에 경고가 없음을 확인",
                                  "1) 배포 후 롤백이 필요 없음을 확인"])
def test_영어_순서·결과_보장_변형도_잡는다(text):
    rc, out = _lint(text)
    assert rc == 0 and "완료 기준 경고: 1)" in out, out


@pytest.mark.parametrize("text", ["1) the deploy script handles empty input — test",
                                  "1) document how to deploy",
                                  "1) 배포 후 검증 생략 가능한 문서 변경",
                                  "1) 재시작을 요구하지 않는다"])
def test_순서_없는_영어_deploy·검증_생략·요구_안_함은_제외(text):
    rc, out = _lint(text)
    assert rc == 0 and out.strip() == "", out


# ── 리뷰 18077 반영: 호스트·운영 한정어가 붙은 '적용·반영 후' ─────────────────

EDGES4 = ["1) mini에 적용 후 /health 200 확인",
          "1) 운영 서버에 적용 후 로그 확인",
          "1) 운영 반영 후 2주 관찰",
          "1) 운영 반영 후 1주간 동작 회귀 0건"]


@pytest.mark.parametrize("text", EDGES4)
def test_호스트·운영_적용_반영_후는_잡는다(text):
    rc, out = _lint(text)
    assert rc == 0 and "완료 기준 경고: 1)" in out, out


@pytest.mark.parametrize("text", EDGES4)
def test_같은_기준에_unit_보고는_precheck_실패_18077(repo, tt_url, text):
    CARDS["EDGE-4"] = text
    try:
        rc, out = precheck(repo, _unit(repo), "--issue", "EDGE-4", "--tt", tt_url)
    finally:
        CARDS.pop("EDGE-4")
    assert rc == 1 and "완료 기준 1)" in out, out


def test_한정어_없는_값_적용_후는_여전히_제외():
    rc, out = _lint("1) 탭 라벨 목표 fs(결정 카드 값) 적용 후 같은 파이프라인 재측정에서 차이 1px 이하")
    assert rc == 0 and out.strip() == "", out


@pytest.mark.parametrize("text", ["1) changelog에 재시작 절차 기술", "1) README에 launchctl 사용법 설명"])
def test_순서_없는_신호가_문서_작업_항목이면_제외(text):
    rc, out = _lint(text)
    assert rc == 0 and out.strip() == "", out


def test_문서_단어가_있어도_순서로_요구한_단계는_잡는다():
    rc, out = _lint("1) mini 재시작 후 로그 확인, 결과를 문서에 기록")
    assert "완료 기준 경고: 1)" in out, out


# ── 리뷰 18087 반영: 문서 단어가 덧붙은 운영 항목은 잡는다 ────────────────────

EDGES5 = ["1) 러너 plist에 TT_RUNNER_POLL=0 적용, 문서에 기록",
          "1) mini plist 수정·launchctl kickstart, README 갱신",
          "1) mini 서버 재시작하고 서버 로그에서 401 소멸, 설명 추가",
          "1) 서버 로그 확인 (api.md 참조)",
          "1) launchctl bootstrap으로 에이전트 등록, 기술 노트 작성"]


@pytest.mark.parametrize("text", EDGES5)
def test_문서_작업이_덧붙은_운영_항목은_잡는다(text):
    rc, out = _lint(text)
    assert rc == 0 and "완료 기준 경고: 1)" in out, out


@pytest.mark.parametrize("text", EDGES5)
def test_같은_기준에_unit_보고는_precheck_실패_18087(repo, tt_url, text):
    CARDS["EDGE-5"] = text
    try:
        rc, out = precheck(repo, _unit(repo), "--issue", "EDGE-5", "--tt", tt_url)
    finally:
        CARDS.pop("EDGE-5")
    assert rc == 1 and "완료 기준 1)" in out, out


@pytest.mark.parametrize("text", ["1) changelog에 재시작 절차 기술", "1) README에 launchctl 사용법 설명"])
def test_신호가_문서_동사의_목적어면_제외_두_경로(repo, tt_url, text):
    rc, out = _lint(text)
    assert rc == 0 and out.strip() == "", out
    CARDS["EDGE-6"] = text
    try:
        rc, out = precheck(repo, _unit(repo), "--issue", "EDGE-6", "--tt", tt_url)
    finally:
        CARDS.pop("EDGE-6")
    assert rc == 0, out


def test_서버_코드에_패치_적용은_운영_단계가_아니다():
    rc, out = _lint("1) 서버 코드에 패치 적용 후 pytest 통과")
    assert rc == 0 and out.strip() == "", out
