"""895Y(M9MK5JZV-895Y): cli/tt가 precheck에 카드·서버를 넘기는 경로의 자동 시험.

C22N 리뷰 #17707 비차단 지적 2: tt submit이 카드 ID와 서버 URL을, tt precheck --issue가 ID를
tt-precheck.py에 넘기는 경로가 코드 읽기와 bash -n으로만 확인됐다. 가짜 precheck(TT_PRECHECK_SCRIPT)가
받은 인자를 기록해 확인한다. 가짜는 exit 1 — submit은 그 자리에서 멈춰 서버로 가지 않는다.
"""
import json
import os
import pathlib
import subprocess

import pytest

CLI = os.environ.get("TT_CLI_UNDER_TEST") or str(pathlib.Path(__file__).resolve().parents[1] / "cli" / "tt")
URL = "http://127.0.0.1:9"


@pytest.fixture
def fake(tmp_path):
    log = tmp_path / "argv.json"
    script = tmp_path / "fake-precheck.py"
    script.write_text("import json, sys\n"
                      f"open({str(log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                      "print('precheck 실패: fake'); sys.exit(1)\n")
    rep = tmp_path / "r.json"
    rep.write_text("{}")

    def run(*args):
        env = {**os.environ, "TT_URL": URL, "TT_PRECHECK_SCRIPT": str(script), "TT_AGENT": "w-1"}
        if log.exists():
            log.unlink()
        r = subprocess.run(["bash", CLI, *args], cwd=tmp_path, env=env, text=True,
                           capture_output=True, timeout=20)
        return r, (json.loads(log.read_text()) if log.exists() else None)
    return run, str(rep)


def _pair(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def test_submit은_카드와_서버를_precheck에_넘긴다(fake):
    run, rep = fake
    r, argv = run("submit", "X-1", "note", "--report", rep)
    assert r.returncode != 0 and "precheck" in r.stderr
    assert argv is not None, r.stderr
    assert _pair(argv, "--issue") == "X-1" and _pair(argv, "--tt") == URL
    assert _pair(argv, "--report") == rep


def test_submit의_head·base도_함께_넘긴다(fake):
    run, rep = fake
    _, argv = run("submit", "X-1", "--report", rep, "--pr", "o/r#1", "--head", "a" * 40, "--base", "dev")
    assert (_pair(argv, "--head"), _pair(argv, "--base"), _pair(argv, "--issue")) == ("a" * 40, "dev", "X-1")


def test_precheck_issue는_카드와_서버를_넘긴다(fake):
    run, rep = fake
    r, argv = run("precheck", "--report", rep, "--issue", "Y-2")
    assert r.returncode == 1
    assert _pair(argv, "--issue") == "Y-2" and _pair(argv, "--tt") == URL


def test_precheck에_issue가_없으면_카드·서버를_넘기지_않는다(fake):
    run, rep = fake
    _, argv = run("precheck", "--report", rep)
    assert "--issue" not in argv and "--tt" not in argv


def test_precheck_issue_값_누락은_사용법_오류(fake):
    run, rep = fake
    r, argv = run("precheck", "--report", rep, "--issue")
    assert r.returncode != 0 and "usage: tt precheck" in r.stderr and argv is None


def test_no_precheck이면_precheck을_부르지_않는다(fake):
    run, rep = fake
    _, argv = run("submit", "X-1", "--report", rep, "--no-precheck")
    assert argv is None
