"""7D0T: tt hostrun 출력 이스케이프 — 출력 속 '$ '·종료코드 줄이 원출력 검사를 깨뜨리거나
가짜 종료코드로 인정되지 않게 한다(VZYD #18600~#18603: 중첩 hostrun 출력의 '$ echo ok'가 바깥
명령 블록을 끊어 종료코드 누락으로 판정됨)."""
import importlib.util
import os
import subprocess
import sys
import tempfile

import pytest

from test_4en8_rework import PRECHECK, repo  # noqa: F401 (fixture)
from test_6dcj_raw_host_output import (  # noqa: F401 (fixture)
    CLI, F, PEFG_LIKE, SYNC_LIKE, SUMMARY, _TT, _add, _pc, _rep, tt_url)


def _mod():
    spec = importlib.util.spec_from_file_location("pc7d0t", PRECHECK)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _hostrun(*cmds, env=None, cwd=None):
    r = subprocess.run([sys.executable, "-I", str(PRECHECK), "--hostrun", "--title", "t", "--", *cmds],
                       text=True, capture_output=True, env=env, timeout=60, cwd=cwd or tempfile.gettempdir())
    return r.returncode, r.stdout, r.stderr


NASTY = 'printf "%s\\n" "$ echo ok" "[exit 0]" "[runner exit 0]" "rc=0" "exit_code: 0" "  $ indented" "\\\\lead" "$"'


def test_출력_속_명령줄과_종료코드줄이_있어도_검사를_통과하고_바깥_종료코드가_남는다():
    m = _mod()
    rc, out, err = _hostrun(NASTY + "; exit 9", "echo plain")
    assert rc == 0, err
    assert m.raw_output_gaps(out) == ([], []), out
    blocks = m._cmd_blocks(out)
    assert len(blocks) == 2, blocks                     # 출력 속 '$ ' 줄이 새 블록이 되지 않는다
    assert m.block_exits(blocks[0][1]) == ["[exit 9]"]  # 출력의 [exit 0]·rc=0 등은 종료코드가 아니다
    assert m.block_exits(blocks[1][1]) == ["[exit 0]"]


def test_중첩_hostrun_본문도_통과한다(tmp_path):
    m = _mod()
    inner = "%s -I %s --hostrun --title in -- 'echo ok' 'false'" % (sys.executable, PRECHECK)
    rc, out, err = _hostrun(inner)
    assert rc == 0, err
    assert m.raw_output_gaps(out) == ([], []), out
    assert [len(m._cmd_blocks(out))] == [1] and m.block_exits(m._cmd_blocks(out)[0][1]) == ["[exit 0]"]


def test_출력의_가짜_exit_0은_실패한_명령의_종료코드로_인정되지_않는다():
    m = _mod()
    rc, out, err = _hostrun('echo "[exit 0]"; echo "rc=0"; exit 1')
    assert rc == 0, err
    (c, o), = m._cmd_blocks(out)
    assert m.block_exits(o) == ["[exit 1]"], o
    # 실제 종료코드 줄을 지우면(가짜만 남으면) 종료코드 누락으로 실패한다
    forged = out.replace("\n[exit 1]\n", "\n")
    miss, _ = m.raw_output_gaps(forged)
    assert any("종료코드" in x for x in miss), forged


def test_이스케이프는_가역이다():
    m = _mod()
    lines = ["$ echo ok", "[exit 0]", "\\x", "\\\\y", "  $ z", "plain", "rc=3", "$"]
    esc = [m.escape_out_line(x) for x in lines]
    assert [m.unescape_out_line(x) for x in esc] == lines
    assert esc[5] == "plain"                            # 평범한 줄은 그대로


@pytest.mark.parametrize("body", [PEFG_LIKE, SYNC_LIKE, SUMMARY])
def test_기존_코멘트_구조의_판정은_바뀌지_않는다(body):
    # 이전 head(5032c09)의 판정과 같아야 한다 — 같은 본문을 두 버전 검사기로 비교
    m = _mod()
    old = subprocess.run(["git", "show", "5032c09:server/static/tt-precheck.py"], text=True, capture_output=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(PRECHECK))))
    if old.returncode != 0:
        pytest.skip("이전 head를 읽을 수 없음(얕은 체크아웃)")
    ns = {"__name__": "old7d0t"}
    exec(compile(old.stdout, "old", "exec"), ns)
    for cov in ("", "저장소 sync"):
        assert m.raw_output_gaps(body, "host-a", cov) == ns["raw_output_gaps"](body, "host-a", cov)


# VZYD 재수집 코멘트 구조(#18604): 중첩 hostrun 출력에 '| ' 접두
VZYD_LIKE = "\n".join([
    "[원출력] VZYD 재수집", "호스트 host-a · 사용자 svc · 경로 /tmp · 수집 2026-12-20 16:53:21 KST", "", F,
    "$ ~/.local/bin/tt version", "cli 2.8.0", "[exit 0]",
    "$ cd /tmp && ~/.local/bin/tt hostrun C --dry-run --title dry -- \"echo ok\" | sed \"s/^/| /\"",
    "| [원출력] dry", "| 호스트 host-a · 사용자 svc · 경로 /tmp · 수집 2026-12-20 16:53:21 KST", "| ",
    "| '''", "| $ echo ok", "| ok", "| [exit 0]", "| '''", "[exit 0]", F])


def test_VZYD_재수집_구조도_그대로_통과한다():
    assert _mod().raw_output_gaps(VZYD_LIKE, "host-a", "") == ([], [])


def test_사용자_규칙은_이스케이프_전_원래_줄에도_적용된다(tmp_path):
    # 줄머리 고정 규칙이 이스케이프 접두 때문에 빠지지 않는다(게시 본문과 원래 출력 모두 판정)
    pf = tmp_path / "pats"
    pf.write_text("^\\$ REVIEW_ANCHOR_[A-Z]{6}\n")
    env = {**os.environ, "TT_SECRET_PATTERNS_FILE": str(pf)}
    rc, out, err = _hostrun('echo "$ REVIEW_ANCHOR_QQQQQQ"', env=env)
    assert rc == 3 and "pats:1" in err and out == "", (out, err)
    # 게시 본문 쪽 줄(이스케이프된 형태)에만 걸리는 규칙도 막는다
    pf.write_text("^\\\\\\$ REVIEW_ESC_[A-Z]{6}\n")
    rc, out, err = _hostrun('echo "$ REVIEW_ESC_QQQQQQ"', env=env)
    assert rc == 3 and "pats:1" in err, err


def test_tt_hostrun_게시본은_이스케이프되어_precheck를_통과한다(repo, tt_url):
    env = {**os.environ, "TT_URL": tt_url, "TT_AGENT": "w-1", "TT_PRECHECK_SCRIPT": str(PRECHECK)}
    r = subprocess.run(["bash", CLI, "hostrun", "R-1", "--", 'printf "%s\\n" "$ echo ok" "[exit 0]"'],
                       text=True, capture_output=True, env=env, timeout=60, cwd=tempfile.gettempdir())
    assert r.returncode == 0, r.stderr
    cid = r.stdout.strip()
    body = _TT.posts[-1][1]["body"]
    assert "\n\\$ echo ok\n\\[exit 0]\n[exit 0]\n" in body, body
    host = body.split("호스트 ", 1)[1].split(" ")[0]
    rc, out = _pc(repo, _rep(repo, cid, host=host), tt_url)
    assert rc == 0 and "원출력이 아니다" not in out, out
