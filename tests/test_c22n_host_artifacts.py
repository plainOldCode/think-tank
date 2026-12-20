"""C22N(M9MD96N0-C22N): 호스트 실설치(live-verified) 보고는 접근 가능한 원본 산출물 위치를 싣는다.

RPXH: access 반려가 최근 30일 18회(카드 16장) 반복 — 5JF5 #17617도 리뷰어가 SSH로 닿지 않는
워커 호스트의 설치 해시·서비스 상태 원본이 없어 반려했다. 리뷰 지적 대신 제출 전 검사로 옮긴다:
- 보고 계약: verification.host_artifacts[{host, at, location, covers}]
- tt precheck: live-verified 보고가 호스트 설치·서비스 변경을 말하는데 host_artifacts가 없으면 실패
- location이 TT 코멘트(#N)면 그 카드 소속인지 확인(--issue, TT 접근 가능할 때)
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from test_4en8_rework import precheck, repo, report  # noqa: F401 (fixture)
from verification import CompletionReport

ART = {"host": "worker-1", "at": "2026-12-12T14:57:43+09:00", "location": "#17620",
       "covers": ["설치본 sha256", "systemctl show", "교체 대상 상태"]}


def _live(**v):
    base = {"commands": "pytest -q",
            "verification_level": "live-verified",
            "evidence": [{"command": "pytest -q", "exit_code": 0, "output_snippet": "3 passed"}]}
    base.update(v)
    return base


def _impl(summary):
    return {"summary": summary, "commands": "git show --stat HEAD"}


# ── 계약(서버 스키마) ─────────────────────────────────────────────────────────

def _cr(verification):
    return CompletionReport(**{
        "contract_version": "tt-tdd-v2.2:" + "0" * 64, "attempt": 1, "method": "tdd",
        "result": "passed",
        "design": {"criteria": "c", "verification": "v", "evidence": "red"},
        "implementation": _impl("x"), "verification": verification})


def test_계약은_host_artifacts를_받는다():
    r = _cr(_live(host_artifacts=[ART]))
    a = r.verification.host_artifacts[0]
    assert (a.host, a.location, a.covers) == ("worker-1", "#17620", ART["covers"])


@pytest.mark.parametrize("bad", [
    {**ART, "host": ""}, {**ART, "location": " "}, {**ART, "covers": []},
    {k: v for k, v in ART.items() if k != "at"}, {**ART, "extra": 1}])
def test_계약은_빈_값과_모르는_키를_거부한다(bad):
    with pytest.raises(ValidationError):
        _cr(_live(host_artifacts=[bad]))


# ── precheck ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("summary", [
    "tp 호스트에 install.sh로 설치하고 systemctl --user restart",
    "MBP는 백업 후 교체·launchctl kickstart -k",
    "설치본에 복사(cmp 동일)",
    "mini에 배포: git pull --ff-only 후 서버 재시작",
])
def test_호스트_변경을_말하는_live_보고에_host_artifacts가_없으면_실패(repo, summary):
    rc, out = precheck(repo, report(repo, implementation=_impl(summary), verification=_live()))
    assert rc == 1, out
    assert "host_artifacts" in out and "해시" in out and "secret" in out


def test_host_artifacts가_있으면_통과(repo):
    rep = report(repo, implementation=_impl("install.sh로 설치, systemctl restart"),
                 verification=_live(host_artifacts=[ART]))
    rc, out = precheck(repo, rep)
    assert rc == 0, out


def test_호스트_변경이_없거나_live가_아니면_요구하지_않는다(repo):
    rc, out = precheck(repo, report(repo, implementation=_impl("파서 리팩터"), verification=_live()))
    assert rc == 0, out
    rc, out = precheck(repo, report(repo, implementation=_impl("systemctl 유닛 생성기 추가"),
                                    verification=_live(verification_level="unit-test-verified")))
    assert rc == 0, out


def test_host_artifacts_항목이_비면_실패(repo):
    rep = report(repo, implementation=_impl("systemctl restart"),
                 verification=_live(host_artifacts=[{**ART, "location": ""}]))
    rc, out = precheck(repo, rep)
    assert rc == 1 and "host_artifacts[0]" in out and "location" in out


# 6DCJ: 위치 코멘트는 원출력 형식이어야 한다 — 본문 형식 검사는 test_6dcj_raw_host_output.py
RAW = ("[원출력] 호스트 worker-1 · 사용자 svc · 경로 /home/YOU/app · 수집 2026-12-12 14:57:43 KST\n```\n"
       "$ systemctl --user is-active tt-adapter\nactive\n[exit 0]\n```")


class _TT(BaseHTTPRequestHandler):
    comments = {"X-1": [17620], "Y-2": [17999]}

    def do_GET(self):
        iid = self.path.rsplit("/", 1)[-1]
        if iid not in self.comments:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({"id": iid, "comments": [{"id": c, "body": RAW} for c in self.comments[iid]]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def tt_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


def test_TT_코멘트_위치는_같은_카드_소속이어야_한다(repo, tt_url):
    rep = report(repo, implementation=_impl("systemctl restart"),
                 verification=_live(host_artifacts=[ART]))
    rc, out = precheck(repo, rep, "--issue", "X-1", "--tt", tt_url)
    assert rc == 0, out
    rc, out = precheck(repo, rep, "--issue", "Y-2", "--tt", tt_url)       # 다른 카드의 코멘트가 아님
    assert rc == 1 and "#17620" in out and "Y-2" in out


def test_TT에_닿지_않으면_위치_확인은_경고만(repo):
    rep = report(repo, implementation=_impl("systemctl restart"),
                 verification=_live(host_artifacts=[ART]))
    rc, out = precheck(repo, rep, "--issue", "X-1", "--tt", "http://127.0.0.1:9")
    assert rc == 0 and "경고" in out


# ── 리뷰 17689 ───────────────────────────────────────────────────────────────

def _art_rep(repo, **a):
    return report(repo, implementation=_impl("systemctl restart"),
                  verification=_live(host_artifacts=[{**ART, **a}]))


def test_17689_TT_URL은_카드와_서버까지_맞아야_한다(repo, tt_url):
    ok = _art_rep(repo, location=tt_url + "/issues/X-1#c17620")
    rc, out = precheck(repo, ok, "--issue", "X-1", "--tt", tt_url)
    assert rc == 0, out
    other_card = _art_rep(repo, location=tt_url + "/issues/Y-2#c17620")      # 다른 카드 URL
    rc, out = precheck(repo, other_card, "--issue", "X-1", "--tt", tt_url)
    assert rc == 1 and "Y-2" in out and "X-1" in out
    other_srv = _art_rep(repo, location="http://tt.elsewhere:7800/issues/X-1#c17620")  # 다른 서버
    rc, out = precheck(repo, other_srv, "--issue", "X-1", "--tt", tt_url)
    assert rc == 1 and "tt.elsewhere" in out
    missing = _art_rep(repo, location=tt_url + "/issues/X-1#c99999")         # 없는 코멘트
    rc, out = precheck(repo, missing, "--issue", "X-1", "--tt", tt_url)
    assert rc == 1 and "99999" in out


def test_17689_카드_조회_404는_실패고_네트워크_장애만_경고다(repo, tt_url):
    rep = _art_rep(repo)
    rc, out = precheck(repo, rep, "--issue", "NOPE-9", "--tt", tt_url)       # 서버가 404
    assert rc == 1 and "404" in out
    rc, out = precheck(repo, rep, "--issue", "X-1", "--tt", "http://127.0.0.1:9")
    assert rc == 0 and "경고" in out


@pytest.mark.parametrize("covers", [["  "], ["해시", ""], "   "])
def test_17689_covers_빈_항목은_계약과_precheck_모두_거부(repo, covers):
    with pytest.raises(ValidationError):
        _cr(_live(host_artifacts=[{**ART, "covers": covers}]))
    rc, out = precheck(repo, _art_rep(repo, covers=covers))
    assert rc == 1 and "covers" in out
