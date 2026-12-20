"""6DCJ(MA9257P9-6DCJ): 리뷰어가 접근할 수 없는 호스트의 실측은 원출력 코멘트로 — 형식을 기계로 검사한다.

RPXH access 반복(최근 30일 20회, 카드 18장). PEFG #18242·4HYH #18496은 리뷰어가 대상 호스트에
SSH할 수 없는데 host_artifacts가 가리키는 코멘트가 요약뿐이라 반려됐고, 둘 다 원명령·출력 코멘트
(#18245·#18501)로 보완해 승인됐다. 그 보완을 제출 전 검사와 수집 명령으로 옮긴다:
- precheck: host_artifacts 위치 코멘트가 원출력 형식(코드 펜스·수집 시각·호스트/사용자/경로·$ 명령)이
  아니면 실패하고 빠진 항목을 나열. 종료코드만 없으면 경고. covers가 저장소 sync면 HEAD 전체 SHA·
  git status·파일 대조·로컬 수정 보존 근거까지 요구.
- tt hostrun: 명령을 실행해 그 형식 그대로 코멘트를 남기고 #id를 출력, 비밀값이 보이면 게시하지 않는다.
아래 원출력 표본은 #18245·#18501과 같은 구조로 만든 가공본이다(실제 호스트·사용자명 없음).
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_4en8_rework import PRECHECK, precheck, repo, report  # noqa: F401 (fixture)

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = os.environ.get("TT_CLI_UNDER_TEST") or str(ROOT / "cli" / "tt")
F = "`" * 3
SHA = "e6541a9c5ff8da92952cc86ee3a3ee2fb2317e19"

# #18245 구조: 판독 요약 + 펜스 안 '$ 명령'과 출력, 종료코드 표기는 없음
PEFG_LIKE = "\n".join([
    "[PEFG 원출력 · 리뷰 대응] host-a(TT server) 실행 명령·출력 원본. 토큰·전체 환경 미포함.",
    "", "판독: 실행 중 프로세스가 ~/svc/server에서 실행 중이며 환경에 설정이 있다.", "", F,
    "$ date", "2026-12-14 09:50:16 KST",
    "$ ps -o pid,lstart,command -p 20307", "20307 Sun Dec 13 20:16:06 2026 /Users/YOU/app/.venv/bin/uvicorn",
    "$ shasum -a 256 server/probe/http.py", "97904e20  server/probe/http.py", F])

# #18501 구조: 호스트·사용자·경로 머리말, '$ 명령'·[exit N], sync 최소 항목
SYNC_LIKE = "\n".join([
    "[4HYH 원출력] host-a(사용자 svc, 저장소 /Users/YOU/app)에서 실행. 수집 2026-12-19 11:48:55 KST.", "", F,
    "$ date \"+%Y-%m-%d %H:%M:%S %Z\"", "2026-12-19 11:48:55 KST", "[exit 0]",
    "$ hostname -s; whoami; pwd", "host-a", "svc", "/Users/YOU/app", "[exit 0]",
    "$ git rev-parse HEAD", SHA, "[exit 0]",
    "$ git status --short", " M server/probe/cards.py", "[exit 0]",
    "$ git hash-object mcp_bridge/tt_mcp.py; git rev-parse e6541a9:mcp_bridge/tt_mcp.py",
    "c90f13fe0805", "c90f13fe0805", "[exit 0]",
    "$ git diff --stat -- server/probe/cards.py", " server/probe/cards.py | 4 ++--", "[exit 0]", F])

# #18236·#18490 구조: 요약만
SUMMARY = ("[sync 결과 · 2026-12-19 11:42 KST] host-a ~/app → main e6541a9\n"
           "- sync: db401ee → e6541a9, 로컬 수정 보존, pytest 15 passed, stdio 스모크 통과.")


class _TT(BaseHTTPRequestHandler):
    cards = {}    # 카드 → [{id(문자열, 실서버와 같게), author, body}]
    posts = []

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        iid = self.path.split("?")[0].rsplit("/", 1)[-1]
        if iid not in self.cards:
            return self._send(404, {"detail": "no"})
        self._send(200, {"id": iid, "comments": self.cards[iid]})

    def do_POST(self):
        parts = self.path.strip("/").split("/")          # issues/ID/comments
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))
        _TT.posts.append((parts[1], data))
        cs = self.cards.setdefault(parts[1], [])
        cs.append({"id": str(30000 + len(_TT.posts)), "author": data["author"], "body": data["body"]})
        self._send(201, {"ok": True})

    def log_message(self, *a):
        pass


@pytest.fixture
def tt_url():
    _TT.cards = {"R-1": [{"id": "18245", "author": "w", "body": PEFG_LIKE, "ts": "2026-12-14T09:55:00+0900"},
                         {"id": "18501", "author": "w", "body": SYNC_LIKE, "ts": "2026-12-19T11:49:30+0900"},
                         {"id": "18490", "author": "w", "body": SUMMARY, "ts": "2026-12-19T11:42:30+0900"}]}
    _TT.posts = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


def _rep(repo, loc, covers=("설치본 sha256", "서비스 상태"), host="host-a", at="2026-12-19T11:49:07+09:00"):
    return report(repo,
                  implementation={"summary": "launchctl kickstart -k로 재시작", "commands": "git show --stat HEAD"},
                  verification={"commands": "c", "verification_level": "live-verified",
                                "evidence": [{"command": "pytest -q", "exit_code": 0, "output_snippet": "3 passed"}],
                                "host_artifacts": [{"host": host, "at": at, "location": loc,
                                                    "covers": list(covers)}]})


def _pc(repo, rep, tt_url):
    return precheck(repo, rep, "--issue", "R-1", "--tt", tt_url)


# ── 1) 요약 코멘트는 실패, 원출력은 통과 ────────────────────────────────────────

def test_요약_코멘트를_가리키면_실패하고_빠진_항목을_나열한다(repo, tt_url):
    rc, out = _pc(repo, _rep(repo, "#18490"), tt_url)
    assert rc == 1, out
    for item in ("코드 펜스", "수집 시각", "호스트·사용자·경로", "'$ 명령' 줄", "종료코드", "tt hostrun"):
        assert item in out, (item, out)


def test_PEFG_구조_원출력은_통과하고_종료코드_없음만_경고(repo, tt_url):
    # 이 검사 이전(12-14)에 남긴 원출력만 호환 — 종료코드 누락은 경고
    rc, out = _pc(repo, _rep(repo, "#18245"), tt_url)
    assert rc == 0, out
    assert "종료코드" in out and "경고" in out


def _add(cid, body, ts="2026-12-20T16:00:00+0900"):
    _TT.cards["R-1"].append({"id": cid, "author": "w", "body": body, "ts": ts})


def test_18562_새_원출력은_종료코드가_없으면_실패(repo, tt_url):
    _add("18610", PEFG_LIKE)                                    # 같은 본문이라도 새 코멘트면 실패
    rc, out = _pc(repo, _rep(repo, "#18610"), tt_url)
    assert rc == 1 and "종료코드" in out, out
    minimal = "\n".join(["host-a 사용자 svc /Users/YOU/app 2026-12-20 16:00:00 KST", F, "$ true", F])
    _add("18611", minimal)                                      # 리뷰 재현: 시각·호스트·펜스·'$ true'만
    rc, out = _pc(repo, _rep(repo, "#18611"), tt_url)
    assert rc == 1 and "종료코드" in out, out


def test_18562_종료코드는_명령마다_있어야_한다(repo, tt_url):
    body = SYNC_LIKE.replace("$ git status --short\n M server/probe/cards.py\n[exit 0]",
                             "$ git status --short\n M server/probe/cards.py")
    _add("18612", body)
    rc, out = _pc(repo, _rep(repo, "#18612"), tt_url)
    assert rc == 1 and "없는 명령 1개" in out and "git status --short" in out, out


def test_4HYH_구조_원출력은_sync_covers까지_통과(repo, tt_url):
    rc, out = _pc(repo, _rep(repo, "#18501", covers=["sync db401ee→e6541a9", "로컬 수정 보존"]), tt_url)
    assert rc == 0 and "원출력이 아니다" not in out, out


def test_실서버처럼_문자열_코멘트_id도_위치_확인된다(repo, tt_url):
    # C22N 검사는 정수 #N을 문자열 id 집합에서 찾아 실서버에선 늘 '없다'였다(이 카드에서 발견)
    rc, out = _pc(repo, _rep(repo, "#18501"), tt_url)
    assert rc == 0 and "카드 R-1에 없다" not in out, out


def test_TT_URL_위치도_원출력_검사(repo, tt_url):
    rc, out = _pc(repo, _rep(repo, tt_url + "/issues/R-1#c18490"), tt_url)
    assert rc == 1 and "원출력이 아니다" in out, out


# ── 2) sync covers의 최소 항목 ──────────────────────────────────────────────────

@pytest.mark.parametrize("drop,item", [
    (SHA, "전체 HEAD SHA"),
    ("$ git status --short", "git status"),
    ("$ git hash-object mcp_bridge/tt_mcp.py; git rev-parse e6541a9:mcp_bridge/tt_mcp.py", "대상 파일 대조"),
    (None, "로컬 수정 보존"),
])
def test_sync_covers는_최소_항목이_빠지면_실패(repo, tt_url, drop, item):
    body = SYNC_LIKE
    if drop is None:   # 보존 근거: status 줄과 git diff -- 파일 둘 다 없앤다
        body = body.replace(" M server/probe/cards.py", "").replace("$ git diff --stat -- server/probe/cards.py",
                                                                    "$ git log --oneline -1")
    else:
        body = body.replace(drop, "$ true" if drop.startswith("$") else "(생략)")
    _add("18600", body)
    rc, out = _pc(repo, _rep(repo, "#18600", covers=["sync db401ee→e6541a9"]), tt_url)
    assert rc == 1 and item in out, out


def test_18562_파일_blob_SHA만으로는_HEAD_SHA가_아니다(repo, tt_url):
    blob = "a" * 40
    body = "\n".join(["host-a 사용자 svc /Users/YOU/app 2026-12-20 16:00:00 KST", F,
                      "$ git status --short", " M app.py", "[exit 0]",
                      "$ git hash-object app.py", blob, "[exit 0]",
                      "$ git diff -- app.py", "+x", "[exit 0]", F])
    _add("18613", body)
    rc, out = _pc(repo, _rep(repo, "#18613", covers=["저장소 sync"]), tt_url)
    assert rc == 1 and "전체 HEAD SHA" in out, out
    _add("18614", body.replace("$ git status --short", "$ git rev-parse HEAD\n%s\n[exit 0]\n$ git status --short"
                               % SHA))
    rc, out = _pc(repo, _rep(repo, "#18614", covers=["저장소 sync"]), tt_url)
    assert rc == 0, out


def test_sync가_아닌_covers엔_sync_항목을_요구하지_않는다(repo, tt_url):
    rc, out = _pc(repo, _rep(repo, "#18245", covers=["설치본 sha256"]), tt_url)
    assert rc == 0 and "sync:" not in out, out


# ── 위치 필드 ───────────────────────────────────────────────────────────────────

def test_at에_코멘트를_적은_보고도_그_코멘트로_검사하고_경고(repo, tt_url):
    rep = _rep(repo, "/Users/YOU/app", at="#18490")
    rc, out = _pc(repo, rep, tt_url)
    assert rc == 1 and "at=#18490" in out and "원출력이 아니다" in out, out
    rc, out = _pc(repo, _rep(repo, "/Users/YOU/app", at="#18501"), tt_url)
    assert rc == 0 and "at=#18501" in out, out


def test_TT_밖_위치의_live_보고는_원출력_권장_경고(repo, tt_url):
    rc, out = _pc(repo, _rep(repo, "/Users/YOU/app/logs"), tt_url)
    assert rc == 0 and "원출력 형식을 확인하지 못한다" in out, out


# ── 3) 수집: --hostrun · tt hostrun ─────────────────────────────────────────────

def _hostrun(*cmds, env=None, cwd=None):
    r = subprocess.run([sys.executable, "-I", str(PRECHECK), "--hostrun", "--title", "t", "--", *cmds],
                       text=True, capture_output=True, env=env, timeout=60, cwd=cwd or tempfile.gettempdir())
    return r.returncode, r.stdout, r.stderr


def _gaps(body, host="", covers=""):
    import importlib.util
    spec = importlib.util.spec_from_file_location("pc", PRECHECK)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m.raw_output_gaps(body, host, covers)


def test_hostrun_본문은_원출력_검사를_통과하고_종료코드를_남긴다():
    rc, out, err = _hostrun("echo hello", "false")
    assert rc == 0, err
    assert "$ echo hello\nhello\n[exit 0]" in out and "$ false\n[exit 1]" in out
    assert out.count(F) == 2 and "수집 " in out and "사용자 " in out
    host = out.split("호스트 ", 1)[1].split(" ")[0]
    assert _gaps(out, host) == ([], [])


def test_hostrun_출력의_펜스는_깨지지_않게_바꾼다():
    rc, out, _ = _hostrun("printf '%s\\n' '" + F + "x'")
    assert rc == 0 and out.count(F) == 2


@pytest.mark.parametrize("leak", [
    "GH_TOKEN=ghp_" + "a" * 36, "api_key: sk-" + "b" * 24, "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    "password=hunter2hunter2"])
def test_hostrun은_비밀값이_보이면_본문을_내지_않는다(leak):
    rc, out, err = _hostrun("echo '%s'" % leak)
    assert rc == 3 and out == "" and "비밀값 의심" in err
    assert leak not in err                                  # 값은 되풀이하지 않는다


def test_hostrun은_경로·변수_이름은_막지_않는다():
    rc, out, _ = _hostrun("echo 'TT_RUNNER_SECRET_FILE=$HOME/.config/tt/secret'; echo 'token: <redacted>'")
    assert rc == 0, out


def test_hostrun_ssh는_원격에서_실행한다(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "ssh").write_text('#!/bin/bash\necho "$3" >> "%s/hosts"\nexec bash -c "${@: -1}"\n' % tmp_path)
    (fake / "ssh").chmod(0o755)
    env = {**os.environ, "PATH": "%s:%s" % (fake, os.environ["PATH"])}
    r = subprocess.run([sys.executable, str(PRECHECK), "--hostrun", "--ssh", "host-z", "--cd", str(tmp_path),
                        "--", "pwd"], text=True, capture_output=True, env=env, timeout=60, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "ssh host-z" in r.stdout and "$ pwd\n%s\n[exit 0]" % tmp_path in r.stdout
    assert set((tmp_path / "hosts").read_text().split()) == {"host-z"}


def _cli(tt_url, *args, cwd=None):
    env = {**os.environ, "TT_URL": tt_url, "TT_AGENT": "w-1", "TT_PRECHECK_SCRIPT": str(PRECHECK)}
    return subprocess.run(["bash", CLI, *args], text=True, capture_output=True, env=env, timeout=60,
                          cwd=cwd or tempfile.gettempdir())


def test_tt_hostrun은_원출력_코멘트를_남기고_id를_출력한다(repo, tt_url):
    r = _cli(tt_url, "hostrun", "R-1", "--title", "sync", "--", "echo hi")
    assert r.returncode == 0, r.stderr
    cid = r.stdout.strip()
    assert cid.startswith("#") and len(_TT.posts) == 1
    card, data = _TT.posts[0]
    assert card == "R-1" and data["author"] == "w-1" and "$ echo hi\nhi\n[exit 0]" in data["body"]
    # 남긴 코멘트를 그대로 위치로 쓴 보고는 precheck를 통과한다
    host = data["body"].split("호스트 ", 1)[1].split(" ")[0]
    rc, out = _pc(repo, _rep(repo, cid, host=host), tt_url)
    assert rc == 0 and "원출력이 아니다" not in out, out


def test_tt_hostrun_dry_run은_게시하지_않는다(tt_url):
    r = _cli(tt_url, "hostrun", "R-1", "--dry-run", "--", "echo hi")
    assert r.returncode == 0 and "$ echo hi" in r.stdout and _TT.posts == []


def test_tt_hostrun은_비밀값이_보이면_게시하지_않는다(tt_url):
    r = _cli(tt_url, "hostrun", "R-1", "--", "echo ghp_" + "c" * 36)
    assert r.returncode == 3 and "게시하지 않았다" in r.stderr and _TT.posts == []


@pytest.mark.parametrize("args", [(), ("R-1",), ("R-1", "--ssh"), ("R-1", "--bogus", "--", "x"), ("--", "x")])
def test_tt_hostrun_사용법_오류(tt_url, args):
    r = _cli(tt_url, "hostrun", *args)
    assert r.returncode == 1 and "usage: tt hostrun" in r.stderr and _TT.posts == []


# ── 리뷰 #18562 1: 사용자 지정 차단 규칙(scripts/secret-patterns.local) ─────────────

@pytest.fixture
def leaky_repo(tmp_path):
    r = tmp_path / "proj"
    (r / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "scripts" / "secret-patterns.local").write_text("# 환경 고유\nREVIEW_DUMMY_[A-Z]{12}\n")
    (r / "artifact.txt").write_text("value REVIEW_DUMMY_" + "Q" * 12 + "\n")
    return r


def test_tt_hostrun은_저장소의_secret_patterns_local_적중이면_게시하지_않는다(tt_url, leaky_repo):
    r = _cli(tt_url, "hostrun", "R-1", "--", "cat artifact.txt", cwd=leaky_repo)
    assert r.returncode == 3 and "사용자 규칙 secret-patterns.local:2" in r.stderr, r.stderr
    assert _TT.posts == [] and "Q" * 12 not in r.stderr + r.stdout


def test_hostrun_cd_저장소의_규칙과_환경변수_규칙도_읽는다(tmp_path, leaky_repo):
    r = subprocess.run([sys.executable, "-I", str(PRECHECK), "--hostrun", "--cd", str(leaky_repo), "--",
                        "cat artifact.txt"], text=True, capture_output=True, cwd=str(tmp_path), timeout=60)
    assert r.returncode == 3 and r.stdout == "", r.stdout
    pf = tmp_path / "pats"
    pf.write_text("OTHER_SECRET_[0-9]{6}\n")
    env = {**os.environ, "TT_SECRET_PATTERNS_FILE": str(pf)}
    rc, out, err = _hostrun("echo OTHER_SECRET_123456", env=env)
    assert rc == 3 and "사용자 규칙 pats:1" in err and out == ""


def test_18583_사용자_규칙은_머리말을_포함한_본문_전체에_적용된다(tmp_path):
    # premise 재검토(369Y): 머리말 값 가림 예외가 두 번 구멍이 됐다 — 예외 없이 secret-scan과 같은 판정
    import getpass
    pf = tmp_path / "pats"
    pf.write_text("\\b%s\\b\nhost-zz-ident\n" % getpass.getuser())
    env = {**os.environ, "TT_SECRET_PATTERNS_FILE": str(pf)}
    rc, out, err = _hostrun("echo hi", env=env)                 # 머리말의 사용자 이름도 규칙에 걸린다
    assert rc == 3 and "pats:1" in err and out == "", err
    rc, out, err = _hostrun("echo host-zz-ident", env=env)
    assert rc == 3 and "pats:2" in err


def test_컴파일할_수_없는_사용자_규칙이면_게시하지_않는다(tmp_path):
    pf = tmp_path / "pats"
    pf.write_text("(unclosed\n")
    rc, out, err = _hostrun("echo hi", env={**os.environ, "TT_SECRET_PATTERNS_FILE": str(pf)})
    assert rc == 3 and "컴파일 불가" in err and out == ""


# ── 리뷰 #18573 ────────────────────────────────────────────────────────────────

def _fake_host(tmp_path, name="REVIEWNODE"):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "hostname").write_text("#!/bin/sh\necho %s\n" % name)
    (fake / "hostname").chmod(0o755)
    return {**os.environ, "PATH": "%s:%s" % (fake, os.environ["PATH"])}


def test_18573_출력과_머리말의_식별자_포함_차단값을_막는다(tmp_path):
    env = _fake_host(tmp_path)
    (tmp_path / "artifact.txt").write_text("REVIEW_DUMMY_REVIEWNODE_" + "Q" * 12 + "\n")
    pf = tmp_path / "pats"
    pf.write_text("REVIEW_DUMMY_REVIEWNODE_[A-Z]{12}\n\\bREVIEWNODE\\b\n")
    env["TT_SECRET_PATTERNS_FILE"] = str(pf)
    rc, out, err = _hostrun("cat artifact.txt", env=env, cwd=str(tmp_path))
    assert rc == 3 and "pats:1" in err and out == "", (out, err)
    rc, out, err = _hostrun("echo hi", env=env, cwd=str(tmp_path))       # 머리말의 호스트명도 예외 없음
    assert rc == 3 and "pats:2" in err, err
    pf.write_text("REVIEW_DUMMY_REVIEWNODE_[A-Z]{12}\n")
    rc, out, err = _hostrun("echo hi", env=env, cwd=str(tmp_path))       # 걸리지 않으면 게시
    assert rc == 0 and "호스트 REVIEWNODE" in out, err


def test_18583_여러_줄_제목의_차단값도_POST하지_않는다(tt_url, tmp_path):
    env = _fake_host(tmp_path)
    (tmp_path / "pats").write_text("REVIEW_DUMMY_REVIEWNODE_[A-Z]{12}\n")
    env.update(TT_URL=tt_url, TT_AGENT="w-1", TT_PRECHECK_SCRIPT=str(PRECHECK),
               TT_SECRET_PATTERNS_FILE=str(tmp_path / "pats"))
    title = "diagnostic\nREVIEW_DUMMY_REVIEWNODE_" + "Q" * 12
    r = subprocess.run(["bash", CLI, "hostrun", "R-1", "--title", title, "--", "echo hi"], text=True,
                       capture_output=True, env=env, cwd=str(tmp_path), timeout=60)
    assert r.returncode == 3 and _TT.posts == [], (r.stdout, r.stderr)


def test_18583_제목의_줄바꿈은_한_줄로_접는다(tmp_path):
    r = subprocess.run([sys.executable, "-I", str(PRECHECK), "--hostrun", "--title", "a\nb\tc", "--", "true"],
                       text=True, capture_output=True, cwd=str(tmp_path), timeout=60)
    assert r.returncode == 0 and r.stdout.splitlines()[0] == "[원출력] a b c"
    assert r.stdout.splitlines()[1].startswith("호스트 ")


def _scan_body(tmp_path, body, rules):
    """secret-scan.sh가 같은 본문을 막는지 — 임시 저장소에 본문을 커밋하고 사용자 규칙으로 스캔."""
    r = tmp_path / "scanrepo"
    (r / "scripts").mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "scripts" / "secret-patterns.local").write_text("".join(x + "\n" for x in rules))
    (r / "body.txt").write_text(body + "\n")
    subprocess.run(["git", "-C", str(r), "add", "body.txt"], check=True)
    return subprocess.run(["bash", str(ROOT / "scripts" / "secret-scan.sh"), str(r)], text=True,
                          capture_output=True).returncode == 1


@pytest.mark.parametrize("site", ["output", "command", "title", "hostname"])
def test_18583_구조_체크_hostrun은_secret_scan이_막을_본문을_내지_않는다(tmp_path, site):
    # 369Y security 3회 → 계약 체크: 값이 어느 구역(출력·명령·제목·머리말)에 있든
    # secret-scan.sh가 막을 본문이면 hostrun도 막는다(사용자 규칙 판정의 동치)
    val = "REVIEW_DUMMY_REVIEWNODE_" + "Q" * 12
    rules = ["REVIEW_DUMMY_REVIEWNODE_[A-Z]{12}"]
    env = _fake_host(tmp_path, val if site == "hostname" else "plainnode")
    (tmp_path / "pats").write_text(rules[0] + "\n")
    env["TT_SECRET_PATTERNS_FILE"] = str(tmp_path / "pats")
    cmd = {"output": "echo %s" % val, "command": "true # %s" % val}.get(site, "true")
    title = "t\n" + val if site == "title" else "t"
    probe = subprocess.run([sys.executable, "-I", str(PRECHECK), "--hostrun", "--title", title, "--", cmd],
                           text=True, capture_output=True, cwd=str(tmp_path), timeout=60,
                           env={k: v for k, v in env.items() if k != "TT_SECRET_PATTERNS_FILE"})
    assert probe.returncode == 0                                  # 규칙 없이 만든 본문
    assert _scan_body(tmp_path, probe.stdout, rules)              # secret-scan은 이 본문을 막는다
    r = subprocess.run([sys.executable, "-I", str(PRECHECK), "--hostrun", "--title", title, "--", cmd],
                       text=True, capture_output=True, cwd=str(tmp_path), timeout=60, env=env)
    assert r.returncode == 3 and r.stdout == "", (site, r.stdout, r.stderr)


def test_18573_tt_hostrun도_식별자_포함_차단값이면_POST하지_않는다(tt_url, tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "hostname").write_text("#!/bin/sh\necho REVIEWNODE\n")
    (fake / "hostname").chmod(0o755)
    (tmp_path / "artifact.txt").write_text("REVIEW_DUMMY_REVIEWNODE_" + "Q" * 12 + "\n")
    (tmp_path / "pats").write_text("REVIEW_DUMMY_REVIEWNODE_[A-Z]{12}\n")
    env = {**os.environ, "TT_URL": tt_url, "TT_AGENT": "w-1", "TT_PRECHECK_SCRIPT": str(PRECHECK),
           "PATH": "%s:%s" % (fake, os.environ["PATH"]), "TT_SECRET_PATTERNS_FILE": str(tmp_path / "pats")}
    r = subprocess.run(["bash", CLI, "hostrun", "R-1", "--", "cat artifact.txt"], text=True, capture_output=True,
                       env=env, cwd=str(tmp_path), timeout=60)
    assert r.returncode == 3 and _TT.posts == [], r.stderr


PARITY = [  # (규칙, 출력 줄) — secret-scan.sh(perl)와 판정이 같아야 한다
    ("REVIEW_DIGITS_[[:digit:]]{6}", "REVIEW_DIGITS_123456"),
    ("REVIEW_DIGITS_[[:digit:]]{6}", "REVIEW_DIGITS_12345x"),
    ("(?i)review_case_[a-z]+", "REVIEW_CASE_ABC"),
    ("^(?!skip/me:).*\\bREVIEWWORD\\b", "line with REVIEWWORD here"),
    ("REVIEW_\\d{3}\\b", "REVIEW_1234"),
]


@pytest.mark.parametrize("rule,line", PARITY)
def test_18573_사용자_규칙_판정은_secret_scan과_같다(tmp_path, rule, line):
    r = tmp_path / "scan"
    (r / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "scripts" / "secret-patterns.local").write_text(rule + "\n")
    (r / "sample.txt").write_text(line + "\n")
    subprocess.run(["git", "-C", str(r), "add", "sample.txt"], check=True)
    scan = subprocess.run(["bash", str(ROOT / "scripts" / "secret-scan.sh"), str(r)], text=True, capture_output=True)
    rc, out, err = _hostrun("cat sample.txt", cwd=str(r))
    assert (scan.returncode == 1) == (rc == 3), (scan.stdout, rc, err)


def test_18573_perl이_없으면_사용자_규칙이_있을_때_게시하지_않는다(tmp_path):
    pf = tmp_path / "pats"
    pf.write_text("NEVER_MATCHES_[0-9]{9}\n")
    env = {**os.environ, "TT_SECRET_PATTERNS_FILE": str(pf), "TT_PERL": str(tmp_path / "no-perl")}
    rc, out, err = _hostrun("echo hi", env=env)
    assert rc == 3 and "판정 불가" in err and out == ""
    rc, out, err = _hostrun("echo hi", env={**os.environ, "TT_PERL": str(tmp_path / "no-perl")})
    assert rc == 0, err                                           # 사용자 규칙이 없으면 perl 불필요


@pytest.mark.parametrize("cmd,ok", [
    ("git rev-parse HEAD:artifact.txt", False), ("git rev-parse HEAD^{tree}", False),
    ("git rev-parse HEAD~1", False), ("git rev-parse HEAD", True), ("git rev-parse --verify HEAD", True),
    ("git -C /srv/app rev-parse HEAD", True), ("git log -1 --format=%H", True),
    ("git log -1 --format=%H HEAD", True), ("git show -s --format=%H", True), ("git show -s --format=%H HEAD", True),
    ("git log -1 --format=%H HEAD~1", False), ("git show -s --format=%H HEAD~1", False),   # 리뷰 #18583
    ("git log -1 --format=%H main", False), ("git log -1 --format=%H -- artifact.txt", False),
])
def test_18573_HEAD_조회만_HEAD_SHA로_인정한다(repo, tt_url, cmd, ok):
    body = "\n".join(["host-a 사용자 svc /Users/YOU/app 2026-12-20 16:30:00 KST", F,
                      "$ " + cmd, "b" * 40, "[exit 0]",
                      "$ git hash-object artifact.txt", "c" * 40, "[exit 0]",
                      "$ git status --short", " M artifact.txt", "[exit 0]",
                      "$ git diff -- artifact.txt", "+x", "[exit 0]", F])
    _add("18700", body)
    rc, out = _pc(repo, _rep(repo, "#18700", covers=["저장소 sync"]), tt_url)
    assert (rc == 0) == ok, out
    if not ok:
        assert "전체 HEAD SHA" in out
