"""P8BK(MAS639GA-P8BK): 대상 pane에서 claude가 실행 중일 때만 키를 보낸다.

사건(MAS53G4S-HQTG, 2026-12-26): claude에서 /background를 실행하자 pane이 zsh로 돌아왔다.
어댑터는 pane의 실행 명령을 보지 않아, 이때 발령이 오면 지시문이 셸 명령으로 실행될 수 있었다.
"""
import json
import urllib.request

import pytest

from test_nedz_claude_adapter import PANE, _deliver, _progress, _wait, env  # noqa: F401 (fixture)


def _pane(tmp_path, cmd):
    (tmp_path / "pane.cmd").write_text(cmd + "\n")


def _keys(calls):
    return [l for l in (calls.read_text().splitlines() if calls.exists() else []) if l.startswith("send-keys")]


@pytest.mark.parametrize("cmd", ["zsh", "bash", "-zsh", "vim", "ssh", "claude-other", ""])
def test_claude가_아니면_키를_보내지_않고_503(env, tmp_path, cmd):
    mod, url, calls = env
    _pane(tmp_path, cmd)
    code, body = _deliver(url)
    assert code == 503 and body["error"] == "claude not running in pane" and body["pane_command"] == cmd
    assert not _keys(calls) and not _progress()
    st = mod.read_state()
    assert not st["jobs"] and not st["reserved"]             # 다음 발령을 막지 않는다
    with open(mod.LOG) as f:
        assert "PANE-NOT-CLAUDE #11" in f.read()


@pytest.mark.parametrize("cmd", ["claude", "2.1.358"])
def test_claude가_실행_중이면_기존대로_입력한다(env, tmp_path, cmd):
    mod, url, calls = env
    _pane(tmp_path, cmd)
    assert _deliver(url)[0] == 200
    assert len(_keys(calls)) == 3
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:11] x"}, pane=PANE) == "ack:11"


def test_허용_이름을_환경변수로_추가할_수_있다(env, tmp_path, monkeypatch):
    mod, url, calls = env
    _pane(tmp_path, "node")
    assert _deliver(url)[0] == 503
    monkeypatch.setenv("TT_ADAPTER_PANE_COMMANDS", "foo, node")
    assert _deliver(url)[0] == 200


def test_tmux가_실패하면_거절한다(env, tmp_path):
    mod, url, calls = env
    (tmp_path / "tmux").write_text("#!/bin/bash\necho \"can't find pane\" >&2; exit 1\n")
    code, body = _deliver(url)
    assert code == 503 and body["pane_command"] is None


def test_본문_입력_뒤_셸로_돌아가면_Enter를_보내지_않는다(env, tmp_path, monkeypatch):
    mod, url, calls = env
    real = mod.tmux

    def tmux(*a, **kw):
        r = real(*a, **kw)
        if "-l" in a:
            _pane(tmp_path, "zsh")
        return r
    monkeypatch.setattr(mod, "tmux", tmux)
    code, body = _deliver(url)
    assert code == 503 and body["error"] == "claude not running in pane"
    assert not any(l.endswith(" Enter") for l in _keys(calls))
    assert not mod.read_state()["reserved"]


def test_Enter_재전송_전에_셸로_돌아가면_보내지_않는다(env, tmp_path):
    mod, url, calls = env
    assert _deliver(url)[0] == 200
    _pane(tmp_path, "zsh")
    assert _wait(lambda: _progress("failed"), t=4)
    assert sum(1 for l in _keys(calls) if l.endswith(" Enter")) == 1


def test_health에_pane의_실행_명령이_보인다(env, tmp_path):
    mod, url, _ = env
    for cmd, ready in (("claude", True), ("zsh", False)):
        _pane(tmp_path, cmd)
        with urllib.request.urlopen(url.replace("/hook", "/health"), timeout=5) as r:
            h = json.loads(r.read())
        assert h["pane_command"] == cmd and h["pane_ready"] is ready
