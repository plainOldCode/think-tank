"""M9FTYWMA-NEDZ — claude 워커 어댑터: 훅으로 수신(ack)·완료 판정, [job] 태그, human-in-control.

가짜 tmux(호출 기록 + pane id 응답)와 가짜 TT(progress 수신)로 실제 HTTP 수신 →
pane 입력 → 훅(UserPromptSubmit/Stop) → progress 보고 전 과정을 검증한다.
"""
import importlib.util
import json
import os
import pathlib
import stat
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "adapters" / "claude" / "tt_claude_adapter.py"
PANE = "%4"


class TT(BaseHTTPRequestHandler):
    posts = []

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        TT.posts.append((self.path, dict(self.headers), json.loads(self.rfile.read(n) or b"{}")))
        self.send_response(200)
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_PATCH = do_POST

    def log_message(self, *a):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    calls = tmp_path / "tmux.calls"
    fake = tmp_path / "tmux"
    fake.write_text("#!/bin/bash\n"
                    f"printf '%s\\n' \"$*\" >> {calls}\n"
                    "if [[ \"$*\" == *pane_current_command* ]]; then\n"
                    f"  cat {tmp_path}/pane.cmd 2>/dev/null || echo claude\n"
                    "elif [[ \"$1\" == display-message ]]; then echo '%4'; fi\n"
                    "if [[ \"$1\" == capture-pane ]]; then echo '> '; fi\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    TT.posts = []
    secret = tmp_path / "secret"
    secret.write_text("s3\n")
    secret.chmod(0o600)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), TT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for k, v in {"TT_ADAPTER_TMUX": str(fake), "TT_ADAPTER_TARGET": "0:3",
                 "TT_ADAPTER_STATE_DIR": str(tmp_path / "state"),
                 "TT_URL": f"http://127.0.0.1:{srv.server_address[1]}",
                 "TT_ADAPTER_PORT": "0", "TT_ADAPTER_AGENT": "claude-mbp",
                 "TT_ADAPTER_ACK_WAIT_S": "0.6", "TT_ADAPTER_ENTER_DELAY_S": "0",
                 "TT_ADAPTER_BUSY_WAIT_S": "0.3",
                 "TT_ADAPTER_SECRET_FILE": str(secret)}.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("tt_claude_adapter", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with mod.state() as st:
        st["hooks_seen"] = 1                    # 훅 연결된 호스트(기본 시나리오)
    httpd = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/hook"
    yield mod, url, calls
    httpd.shutdown()
    srv.shutdown()


def _deliver(url, did=11, iid="T-1", msg="작업해 주세요", auth="Bearer s3"):
    req = urllib.request.Request(url, method="POST",
                                 data=json.dumps({"dispatch_id": did, "issue_id": iid,
                                                  "message": msg}).encode(),
                                 headers={"content-type": "application/json", "authorization": auth})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _progress(state=None):
    return [b for p, h, b in TT.posts if p.endswith("/progress") and (state is None or b["state"] == state)]


def _wait(pred, t=3.0):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_job_태그를_붙여_입력하고_수령_훅에서만_running을_보고한다(env):
    mod, url, calls = env
    code, body = _deliver(url)
    assert code == 200 and body["context"] == "claude-mbp@0:3"
    sent = calls.read_text()
    assert "send-keys -t 0:3 -l [job:11] 작업해 주세요" in sent
    assert not _progress()                                   # 키 입력만으로는 수령 아님
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit",
                        "prompt": "[job:11] 작업해 주세요"}, pane=PANE) == "ack:11"
    run = _progress("running")
    assert len(run) == 1 and run[0]["session"] == "claude-mbp@0:3"
    auth = [h for p, h, b in TT.posts if b.get("state") == "running"][0]
    assert auth.get("Authorization") == "Bearer s3"         # deliver Bearer 재사용


def test_Stop_훅이_완료와_마지막_응답을_보고한다(env):
    mod, url, _ = env
    _deliver(url)
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:11] x"}, pane=PANE)
    assert mod.on_hook({"hook_event_name": "Stop", "last_assistant_message": "PR #9 올렸습니다"},
                       pane=PANE) == "finished:11"
    fin = _progress("finished")
    assert len(fin) == 1 and "PR #9 올렸습니다" in fin[0]["comment"]
    assert fin[0]["author"] == "adapter:claude-mbp"
    # 같은 job의 두 번째 Stop은 다시 보고하지 않는다
    mod.on_hook({"hook_event_name": "Stop"}, pane=PANE)
    assert len(_progress("finished")) == 1


def test_Stop에_마지막_응답이_없으면_transcript에서_읽는다(env, tmp_path):
    mod, url, _ = env
    tr = tmp_path / "t.jsonl"
    tr.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant",
                  "content": [{"type": "text", "text": "끝났습니다"}]}}) + "\n")
    _deliver(url)
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:11] x"}, pane=PANE)
    mod.on_hook({"hook_event_name": "Stop", "transcript_path": str(tr)}, pane=PANE)
    assert "끝났습니다" in _progress("finished")[0]["comment"]


def test_태그_없는_프롬프트는_사람_입력이라_자동_입력을_멈춘다(env):
    mod, url, calls = env
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "이거 좀 봐줘"},
                       pane=PANE) == "human"
    mod.on_hook({"hook_event_name": "Stop"}, pane=PANE)
    before = calls.read_text() if calls.exists() else ""
    code, body = _deliver(url)
    assert code == 503 and body["error"] == "human-in-control" and body.get("until")
    after = calls.read_text() if calls.exists() else ""
    assert "send-keys" not in after[len(before):]            # 사람 세션에 끼어들지 않는다


def test_작업_중이면_503(env):
    mod, url, _ = env
    _deliver(url)
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:11] x"}, pane=PANE)
    code, body = _deliver(url, did=12)
    assert code == 503 and body["error"] == "claude busy"


def test_다른_pane의_훅은_무시한다(env):
    mod, url, _ = env
    _deliver(url)
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:11] x"},
                       pane="%9") == "ignored:other-pane"
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "개인 작업"},
                       pane="") == "ignored:other-pane"
    assert not mod.read_state()["human_until"]


def test_수령_훅이_없으면_Enter를_한_번_더_보내고_그래도_없으면_미제출_보고(env):
    mod, url, calls = env
    _deliver(url)
    assert _wait(lambda: _progress("failed"), t=4)
    lines = calls.read_text().splitlines()
    assert sum(1 for l in lines if l == "send-keys -t 0:3 Enter") == 2   # 원래 1 + 재전송 1
    assert "미제출" in _progress("failed")[0]["comment"]


def test_재전송_Enter로_수령되면_실패를_보고하지_않는다(env):
    mod, url, calls = env
    _deliver(url)
    assert _wait(lambda: sum(1 for l in calls.read_text().splitlines()
                             if l == "send-keys -t 0:3 Enter") == 2, t=3)
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:11] x"}, pane=PANE)
    time.sleep(1.0)
    assert not _progress("failed") and len(_progress("running")) == 1


def test_진행_중_job의_도구_훅은_heartbeat로_보고된다(env, monkeypatch):
    mod, url, _ = env
    monkeypatch.setenv("TT_ADAPTER_HEARTBEAT_S", "0")
    _deliver(url)
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:11] x"}, pane=PANE)
    assert mod.on_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash"},
                       pane=PANE) == "heartbeat:11"
    assert len(_progress("running")) == 2
    assert mod.read_state()["last_hook"] == "PostToolUse"


def test_health는_훅_상태를_보여준다(env):
    mod, url, _ = env
    mod.on_hook({"hook_event_name": "Notification", "notification_type": "permission_prompt",
                 "message": "Claude needs your permission"}, pane=PANE)
    with urllib.request.urlopen(url.replace("/hook", "/health"), timeout=5) as r:
        h = json.loads(r.read())
    assert h["waiting"]["type"] == "permission_prompt" and h["hooks_seen"] == 2


def test_훅_프로세스는_수신기가_남긴_설정을_쓴다(env, monkeypatch, tmp_path):
    mod, url, _ = env
    with mod.state() as st:
        st["config"] = {"tt": "http://tt.example:7800", "target": "0:7", "agent": "claude-x",
                        "machine": "box", "tmux": "/bin/tmux"}
    for k in ("TT_URL", "TT_ADAPTER_TARGET", "TT_ADAPTER_AGENT", "TT_ADAPTER_TMUX"):
        monkeypatch.delenv(k, raising=False)
    mod.adopt_config()
    assert (mod.TT, mod.TARGET, mod.AGENT, mod.MACHINE, mod.TMUX) == (
        "http://tt.example:7800", "0:7", "claude-x", "box", "/bin/tmux")


def test_hook_모드는_stdin_오류에도_0으로_끝난다(env):
    import subprocess
    import sys
    r = subprocess.run([sys.executable, str(SRC), "hook"], input="not json", text=True,
                       capture_output=True, timeout=20)
    assert r.returncode == 0
    r = subprocess.run([sys.executable, str(SRC), "hook"], text=True, capture_output=True,
                       input=json.dumps({"hook_event_name": "Stop"}), timeout=20,
                       env={**os.environ, "TMUX_PANE": "%99"})
    assert r.returncode == 0 and r.stdout == ""            # 훅 출력 없음 = claude 컨텍스트 오염 없음


def test_훅이_아직_연결되지_않았으면_기존처럼_running을_보고하고_미제출로_오판하지_않는다(env):
    mod, url, calls = env
    with mod.state() as st:
        st["hooks_seen"] = 0
    code, _ = _deliver(url)
    assert code == 200
    assert len(_progress("running")) == 1
    time.sleep(1.8)                                      # ack 대기(0.6s×2)보다 길게
    assert not _progress("failed")
    assert sum(1 for l in calls.read_text().splitlines() if l == "send-keys -t 0:3 Enter") == 1



# ── 리뷰 16800 반영 ────────────────────────────────────────────

def _sends(calls):
    return [l for l in calls.read_text().splitlines() if l.startswith("send-keys")] if calls.exists() else []


def test_비밀값이_틀린_요청은_키_입력_전에_401로_거절한다(env):
    mod, url, calls = env
    for auth in ("Bearer wrong", "", "s3"):
        code, body = _deliver(url, auth=auth)
        assert code == 401, (auth, body)
    assert not _sends(calls)
    assert not read_jobs(mod)


def read_jobs(mod):
    return mod.read_state()["jobs"]


def test_비밀값_파일이_없으면_모든_dispatch를_거절한다_fail_closed(env, tmp_path, monkeypatch):
    mod, url, calls = env
    monkeypatch.setattr(mod, "SECRET_FILE", str(tmp_path / "absent"))
    code, body = _deliver(url)
    assert code == 503 and "secret" in body["error"]
    assert not _sends(calls)


def test_수령_전_두번째_dispatch는_pane을_예약한_첫_작업_때문에_503이고_입력은_1회다(env):
    mod, url, calls = env
    assert _deliver(url, did=21)[0] == 200
    code, body = _deliver(url, did=22)
    assert code == 503 and body["error"] == "claude busy"
    assert sum("-l [job:" in l for l in _sends(calls)) == 1
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:21] x"}, pane=PANE)
    mod.on_hook({"hook_event_name": "Stop"}, pane=PANE)
    assert _deliver(url, did=23)[0] == 200                    # 수령·완료 후에는 다시 받는다


def test_동시_dispatch도_하나만_주입된다(env):
    mod, url, calls = env
    out = []
    ts = [threading.Thread(target=lambda d=d: out.append(_deliver(url, did=d)[0])) for d in (31, 32, 33)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == [200, 503, 503]
    assert sum("-l [job:" in l for l in _sends(calls)) == 1


def test_사람이_입력하면_Enter_재전송을_하지_않고_작업을_취소_보고한다(env):
    mod, url, calls = env
    assert _deliver(url, did=41)[0] == 200
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "사람이 직접 입력"}, pane=PANE)
    time.sleep(1.8)                                           # ack 대기(0.6s×2)보다 길게
    assert sum(l == "send-keys -t 0:3 Enter" for l in _sends(calls)) == 1
    failed = _progress("failed")
    assert len(failed) == 1 and "사람" in failed[0]["comment"]


def test_예약이_만료되면_다시_받는다(env, monkeypatch):
    mod, url, calls = env
    monkeypatch.setenv("TT_ADAPTER_RESERVE_S", "0.2")
    with mod.state() as st:
        st["reserved"] = {"did": "99", "until": mod.now() - 1}
    assert _deliver(url, did=51)[0] == 200


def test_상태_파일은_0600_디렉터리는_0700이고_Bearer를_저장하지_않는다(env):
    mod, url, calls = env
    old = os.umask(0o022)
    try:
        os.chmod(mod.STATE_DIR, 0o755)
        assert _deliver(url, did=61)[0] == 200
        mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "[job:61] x"}, pane=PANE)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(mod.STATE_DIR).st_mode) == 0o700
    for f in os.listdir(mod.STATE_DIR):
        assert stat.S_IMODE(os.stat(os.path.join(mod.STATE_DIR, f)).st_mode) == 0o600, f
    assert "s3" not in open(mod.STATE).read()
    auth = [h for p, h, b in TT.posts if b.get("state") == "running"][0]
    assert auth.get("Authorization") == "Bearer s3"          # 보고는 비밀값 파일에서


# ── 리뷰 16812 반영: 최초 주입 경로의 사람 제어 경계, secret 등록 재시도 ──────

def _human_at(mod, monkeypatch, trigger):
    """가짜 tmux 호출 직전(trigger가 인자에 있으면) 사람 훅을 같은 프로세스에서 처리한다."""
    real = mod.tmux
    fired = []

    def tmux(*args, **kw):
        if not fired and trigger(args):
            fired.append(args)
            mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "사람 입력"}, pane=PANE)
        return real(*args, **kw)
    monkeypatch.setattr(mod, "tmux", tmux)
    return fired


def test_예약_후_최초_키_직전에_사람이_오면_키를_보내지_않는다(env, monkeypatch):
    mod, url, calls = env
    fired = _human_at(mod, monkeypatch, lambda a: a[:1] == ("send-keys",) and "C-u" in a)
    code, body = _deliver(url, did=71)
    assert fired and code == 503 and body["error"] == "human-in-control"
    # 31RN: 입력 중 전환 경로도 until을 실어 서버가 보류 시각을 안다
    from datetime import datetime
    assert datetime.fromisoformat(body["until"]) > datetime.now().astimezone()
    assert not _sends(calls)
    assert "71" not in read_jobs(mod)


def test_본문_후_최초_Enter_직전에_사람이_오면_Enter를_보내지_않는다(env, monkeypatch):
    mod, url, calls = env
    fired = _human_at(mod, monkeypatch, lambda a: a[-1:] == ("Enter",))
    code, body = _deliver(url, did=72)
    assert fired and code == 503
    sends = _sends(calls)
    assert any("-l [job:72]" in l for l in sends)
    assert not any(l.endswith(" Enter") for l in sends)


def test_secret_등록이_실패하면_재실행에서_기존_값을_유지하며_다시_등록한다(env, tmp_path):
    mod, url, calls = env
    sec = tmp_path / "cfg" / "secret"
    tt = mod.TT
    TT.posts = []
    bad = mod.register_secret(str(sec), "http://127.0.0.1:9", "claude-mbp")   # 서버 불가
    assert bad != 0 and sec.exists()
    first = sec.read_text()
    assert mod.register_secret(str(sec), tt, "claude-mbp") == 0
    assert sec.read_text() == first                                              # 값 유지
    patches = [(p, b) for p, h, b in TT.posts if p == "/agents/claude-mbp"]
    assert len(patches) == 1 and patches[0][1]["secret"] == first.strip()
    assert mod.register_secret(str(sec), tt, "claude-mbp") == 0                # 등록 완료 — 재전송 없음
    assert len([p for p, h, b in TT.posts if p == "/agents/claude-mbp"]) == 1
    assert stat.S_IMODE(os.stat(sec).st_mode) == 0o600
