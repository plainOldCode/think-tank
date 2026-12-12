"""5JF5(M9MA33N9-5JF5): claude 어댑터를 Linux(systemd --user) 워커 호스트에도 설치.

배경: Linux 워커 에이전트 앞 dispatch(리뷰 판정 뒤 review-fix 등)가 poll 러너에서 거부돼(#1798)
사용자가 매번 손으로 전달해야 했다. macOS 워커처럼 claude 대화형 세션 pane에 어댑터로
입력하려면 설치기가 macOS(launchd) 전용이 아니어야 하고, tmux 경로가 Homebrew에 고정돼
있지 않아야 한다. 설치기는 PATH 심(uname·systemctl·launchctl·curl·tmux)으로 실행한다.
"""
import importlib.util
import json
import os
import pathlib
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
INSTALL = ROOT / "adapters" / "claude" / "install.sh"
SRC = ROOT / "adapters" / "claude" / "tt_claude_adapter.py"


class _TT(BaseHTTPRequestHandler):
    patches = []

    def do_PATCH(self):
        n = int(self.headers.get("content-length") or 0)
        _TT.patches.append((self.path, json.loads(self.rfile.read(n) or b"{}")))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def _shim(d, name, body):
    p = d / name
    p.write_text("#!/bin/bash\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


@pytest.fixture
def host(tmp_path):
    home, bin_ = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    bin_.mkdir()
    log = tmp_path / "calls.log"
    for name in ("systemctl", "launchctl", "plutil"):
        _shim(bin_, name, f'echo "{name} $*" >> {log}\n'
              # launchctl print(존재 확인)는 '없음'으로 — bootout/bootstrap 경로를 탄다
              + ('[[ "$1" == print ]] && exit 1\n' if name == "launchctl" else "") + "exit 0\n")
    _shim(bin_, "curl", f'echo "curl $*" >> {log}\necho ok\n')
    tmux = _shim(bin_, "tmux", "exit 0\n")
    _TT.patches = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # 시스템 도구는 tmux만 빼고 링크한다 — 실행 호스트에 tmux가 깔려 있어도 '없음'을 시험할 수 있게
    sysbin = tmp_path / "sysbin"
    sysbin.mkdir()
    for d in ("/usr/bin", "/bin"):
        for name in os.listdir(d):
            src, dst = os.path.join(d, name), sysbin / name
            if name != "tmux" and not dst.exists() and os.access(src, os.X_OK):
                dst.symlink_to(src)

    def run(os_name, *extra):
        _shim(bin_, "uname", f'echo {os_name}\n')
        env = {"HOME": str(home), "PATH": f"{bin_}:{sysbin}"}
        args = ["bash", str(INSTALL), "--target", "%1", "--bind", "127.0.0.1",
                "--port", "7798", "--tt", f"http://127.0.0.1:{srv.server_address[1]}",
                "--agent", "linux-worker", *extra]
        r = subprocess.run(args, env=env, capture_output=True, text=True, timeout=60)
        calls = log.read_text().splitlines() if log.exists() else []
        return r, calls

    yield type("H", (), {"home": home, "run": staticmethod(run), "tmux": tmux})
    srv.shutdown()


def _unit(home):
    return home / ".config" / "systemd" / "user" / "tt-claude-adapter.service"


def test_Linux에서는_systemd_user_유닛으로_설치하고_launchd를_건드리지_않는다(host):
    # 리뷰 17602: macOS python이 만드는 캐시를 흉내 — 어느 호스트에서 돌려도 같은 조건
    (host.home / "Library" / "Caches" / "com.apple.python").mkdir(parents=True)
    r, calls = host.run("Linux")
    assert r.returncode == 0, r.stderr
    unit = _unit(host.home)
    assert unit.exists()
    text = unit.read_text()
    dest = host.home / ".local" / "share" / "tt-claude-adapter" / "tt_claude_adapter.py"
    assert f"ExecStart=/usr/bin/python3 {dest} serve" in text
    for line in ("Environment=TT_ADAPTER_TARGET=%%1",       # systemd에서 %는 %%로 이스케이프
                 "Environment=TT_ADAPTER_BIND=127.0.0.1", "Environment=TT_ADAPTER_PORT=7798",
                 "Environment=TT_ADAPTER_AGENT=linux-worker",
                 f"Environment=TT_ADAPTER_TMUX={host.tmux}", "Restart=always",
                 "WantedBy=default.target"):
        assert line in text, line
    assert "systemctl --user daemon-reload" in calls
    assert "systemctl --user enable tt-claude-adapter.service" in calls
    assert "systemctl --user restart tt-claude-adapter.service" in calls
    assert not [c for c in calls if c.startswith(("launchctl", "plutil"))]
    # 리뷰 17602: macOS의 /usr/bin/python3는 HOME에 Library/Caches를 만든다 — launchd 산출물만 본다
    assert not (host.home / "Library" / "LaunchAgents").exists()
    # 공통 단계는 그대로: secret 0600·TT 등록, 훅 등록
    secret = host.home / ".config" / "tt-claude-adapter" / "secret"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert _TT.patches and _TT.patches[0][0] == "/agents/linux-worker"
    hooks = json.loads((host.home / ".claude" / "settings.json").read_text())["hooks"]
    assert {"UserPromptSubmit", "Stop", "PostToolUse"} <= set(hooks)


def test_Linux_replace는_기존_유닛을_내리고_되돌리는_방법을_알린다(host):
    r, calls = host.run("Linux", "--replace", "tt-poll-runner.service")
    assert r.returncode == 0, r.stderr
    assert "systemctl --user disable --now tt-poll-runner.service" in calls
    assert "systemctl --user enable --now tt-poll-runner.service" in r.stdout
    # 내린 뒤에 어댑터를 올린다(포트·수신 경로 교대)
    assert calls.index("systemctl --user disable --now tt-poll-runner.service") < \
        calls.index("systemctl --user restart tt-claude-adapter.service")


def test_macOS는_기존_launchd_경로_그대로이고_tmux_경로를_싣는다(host):
    r, calls = host.run("Darwin")
    assert r.returncode == 0, r.stderr
    plist = host.home / "Library" / "LaunchAgents" / "com.tt.claude-adapter.plist"
    text = plist.read_text()
    assert "<key>TT_ADAPTER_TMUX</key><string>%s</string>" % host.tmux in text
    assert "<key>TT_ADAPTER_TARGET</key><string>%1</string>" in text
    assert any(c.startswith("launchctl bootstrap") for c in calls)
    assert not [c for c in calls if c.startswith("systemctl")]
    assert not _unit(host.home).exists()


def test_tmux가_PATH에_없으면_설치를_멈춘다(host, tmp_path):
    host.tmux.unlink()
    r, _ = host.run("Linux")
    assert r.returncode != 0 and "tmux" in r.stderr


def test_어댑터의_tmux_기본값은_PATH에서_찾는다(tmp_path, monkeypatch):
    fake = _shim(tmp_path, "tmux", "exit 0\n")
    monkeypatch.delenv("TT_ADAPTER_TMUX", raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    spec = importlib.util.spec_from_file_location("tt_claude_adapter_5jf5", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.TMUX == str(fake)


def test_human_hold는_설치_옵션으로_정하고_서비스_환경에_싣는다(host):
    """사용자 요청(2026-12-12): 대화 중인 pane은 30분 보류가 너무 길다 — 짧게 설정 가능."""
    r, _ = host.run("Linux", "--human-hold", "60")
    assert r.returncode == 0, r.stderr
    assert "Environment=TT_ADAPTER_HUMAN_HOLD_S=60" in _unit(host.home).read_text()
    r, _ = host.run("Darwin", "--human-hold", "60")
    plist = host.home / "Library" / "LaunchAgents" / "com.tt.claude-adapter.plist"
    assert "<key>TT_ADAPTER_HUMAN_HOLD_S</key><string>60</string>" in plist.read_text()


def test_human_hold_미지정이면_서비스_환경에_싣지_않는다(host):
    r, _ = host.run("Linux")
    assert r.returncode == 0, r.stderr
    assert "TT_ADAPTER_HUMAN_HOLD_S" not in _unit(host.home).read_text()


def _hook_hold(tmp_path, monkeypatch, cfg_hold):
    import time
    fake = _shim(tmp_path, "tmux", 'if [[ "$1" == display-message ]]; then echo "%1"; fi\n')
    monkeypatch.setenv("TT_ADAPTER_TMUX", str(fake))
    monkeypatch.setenv("TT_ADAPTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TT_ADAPTER_TARGET", "%1")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.delenv("TT_ADAPTER_HUMAN_HOLD_S", raising=False)
    spec = importlib.util.spec_from_file_location("tt_claude_adapter_hold0", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with mod.state() as st:
        st["config"] = {"human_hold_s": cfg_hold}
    mod.adopt_config()
    t0 = time.time()
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "사람 입력"})
    return mod, mod.read_state()["human_until"] - t0


def test_17602_human_hold_0은_훅에서도_0이다(tmp_path, monkeypatch):
    """리뷰 17602: 설치기가 허용한 0이 훅 환경변수 없는 경로에서 기본 1800으로 바뀌면 안 된다."""
    mod, left = _hook_hold(tmp_path, monkeypatch, 0)
    assert mod.HUMAN_HOLD_S == 0
    assert left <= 1


def test_훅_프로세스는_수신기의_human_hold_설정을_쓴다(tmp_path, monkeypatch):
    """훅은 claude 프로세스 환경에서 돈다 — 서비스 환경의 보류 시간은 상태 config로 넘겨받는다."""
    import time
    fake = _shim(tmp_path, "tmux", 'if [[ "$1" == display-message ]]; then echo "%1"; fi\n')
    monkeypatch.setenv("TT_ADAPTER_TMUX", str(fake))
    monkeypatch.setenv("TT_ADAPTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TT_ADAPTER_TARGET", "%1")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.delenv("TT_ADAPTER_HUMAN_HOLD_S", raising=False)
    spec = importlib.util.spec_from_file_location("tt_claude_adapter_hold", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with mod.state() as st:
        st["config"] = {"human_hold_s": 60}
    mod.adopt_config()
    t0 = time.time()
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "사람 입력"})
    until = mod.read_state()["human_until"]
    assert t0 + 55 <= until <= time.time() + 65
