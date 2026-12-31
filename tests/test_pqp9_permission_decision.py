"""PQP9(MASCC0K5-PQP9) — 작업 중 PermissionRequest ↔ TT decision (닫힌 PR #226 재구현).

실제 claude 2.1.358 확인(2026-12-26): 권한 창은 훅이 기다리는 동안에도 떠 있다. 화면(또는 원격)에서
먼저 허용하면 훅은 계속 돌고 늦은 출력은 무시된다. 먼저 거부하면 훅이 SIGTERM을 받는다."""
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app import create_app
from test_nedz_claude_adapter import SRC, env  # noqa: F401 — 공용 fixture

SID = "sess-main"


class Board(BaseHTTPRequestHandler):
    """decision을 흉내 내는 TT. mode: answer(None=답 없음) · fail(POST 500)."""
    answer, fail, log, rows = None, False, [], {}

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        Board.log.append((self.path, body, self.headers.get("authorization")))
        if self.path.endswith("/decisions"):
            if Board.fail:
                return self._send(500, {})
            xid = len(Board.rows) + 1
            Board.rows[xid] = {"id": xid, "level": "L2", "status": "open", "answer": None}
            return self._send(201, Board.rows[xid])
        for end in ("applied", "withdraw"):
            if self.path.endswith("/" + end):
                Board.rows[int(self.path.split("/")[-2])]["status"] = end
        return self._send(200, {})

    def do_GET(self):
        for r in Board.rows.values():
            if Board.answer and r["status"] == "open":
                r.update(status="answered", answer=Board.answer, answered_via="human")
        self._send(200, list(Board.rows.values()))

    def log_message(self, *a):
        pass


@pytest.fixture
def perm(env, monkeypatch):  # noqa: F811
    mod, url, calls = env
    Board.answer, Board.fail, Board.log, Board.rows = None, False, [], {}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Board)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(mod, "TT", base)
    monkeypatch.setenv("TT_URL", base)
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.setenv("TT_ADAPTER_DECISION_POLL_S", "0.05")
    monkeypatch.setenv("TT_ADAPTER_DECISION_WAIT_S", "0.6")
    with mod.state() as st:
        st["pane_id"] = "%4"
        st["jobs"]["11"] = {"issue_id": "T-1", "sent_at": time.time(), "acked_at": time.time()}
        st["current"], st["busy"] = "11", True
    yield mod, url, calls
    srv.shutdown()


def _ev(name="PermissionRequest", cmd="touch a", sid=SID, tool="Bash", **kw):
    return {"hook_event_name": name, "session_id": sid, "tool_name": tool,
            "tool_input": {"command": cmd}, **kw}


def _hook(mod, monkeypatch, ev):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(ev)))
    monkeypatch.setattr(sys, "stdout", out)
    assert mod.hook_main() == 0
    return json.loads(out.getvalue()) if out.getvalue() else None


def _raised():
    return [b for p, b, _ in Board.log if p.endswith("/decisions")]


def _closed(end):
    return [b for p, b, _ in Board.log if p.endswith("/" + end)]


# ── 답 반영 ──

def test_허용_답은_훅_출력으로_나간_뒤에_applied를_보고한다(perm, monkeypatch):
    mod, _, _ = perm
    Board.answer = "allow"
    seen = {}
    real = mod._tt_json

    def spy(method, path, *a, **k):
        if path.endswith("/applied"):
            seen["out"] = sys.stdout.getvalue()
        return real(method, path, *a, **k)
    monkeypatch.setattr(mod, "_tt_json", spy)
    out = _hook(mod, monkeypatch, _ev())
    assert out["hookSpecificOutput"] == {"hookEventName": "PermissionRequest",
                                         "decision": {"behavior": "allow"}}
    assert json.loads(seen["out"]) == out, "applied 보고 시점에 출력이 이미 나가 있어야 한다"
    d = _raised()[0]
    assert d["agent"] == "claude-mbp" and d["kind"] == "permission" and d["dispatch_id"] == 11
    assert d["options"] == ["allow", "deny"] and "touch a" in d["question"]
    assert [a for p, _, a in Board.log if p.endswith("/decisions")] == ["Bearer s3"]


def test_거부는_그_도구가_실행되지_않고_턴이_끝나야_applied다(perm, monkeypatch):
    mod, _, _ = perm
    Board.answer = "deny"
    out = _hook(mod, monkeypatch, _ev())
    assert out["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert not _closed("applied")
    _hook(mod, monkeypatch, _ev("PostToolUse", cmd="ls"))      # 병렬로 돌던 다른 도구
    assert not _closed("applied")
    _hook(mod, monkeypatch, {"hook_event_name": "Stop", "session_id": SID})
    assert len(_closed("applied")) == 1 and not _closed("withdraw")


def test_거부보다_화면_허용이_먼저였으면_applied가_아니라_철회다(perm, monkeypatch):
    mod, _, _ = perm
    Board.answer = "deny"
    _hook(mod, monkeypatch, _ev())
    _hook(mod, monkeypatch, _ev("PostToolUse"))                # 같은 도구가 실행됐다
    _hook(mod, monkeypatch, {"hook_event_name": "Stop", "session_id": SID})
    assert not _closed("applied") and len(_closed("withdraw")) == 1


# ── 답이 없거나 관여하지 않는 경우: 무출력 ──

def test_답이_없으면_출력하지_않고_철회한다(perm, monkeypatch):
    mod, _, _ = perm
    assert _hook(mod, monkeypatch, _ev()) is None
    assert len(_raised()) == 1 and len(_closed("withdraw")) == 1 and not _closed("applied")


def _wait_recorded(mod):
    """훅이 decision을 올려 상태에 적을 때까지 기다린다. 그 전에는 허용하거나 종료해도 정리할 것이 없다."""
    end = time.time() + 8
    while not mod.read_state()["perms"]:
        assert time.time() < end, "decision이 상태에 기록되지 않음"
        time.sleep(0.05)


def test_기다리는_동안_화면에서_허용하면_즉시_그만두고_철회한다(perm, monkeypatch):
    mod, _, _ = perm
    monkeypatch.setenv("TT_ADAPTER_DECISION_WAIT_S", "10")

    def allow_on_screen():
        _wait_recorded(mod)
        mod.settle_permissions(_ev("PostToolUse"))
    t = threading.Thread(target=allow_on_screen, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        out = _hook(mod, monkeypatch, _ev())
        took = time.monotonic() - t0            # decision을 올리는 시간까지 포함한 훅 전체
        assert out is None and took < 5
        t.join(5)                               # 훅은 철회가 정해지면 바로 끝난다 — 전송은 이 스레드가 마친다
        assert not t.is_alive(), "전송이 끝나지 않아 철회 수를 셀 수 없음"
        assert len(_closed("withdraw")) == 1
    finally:
        t.join(30)                              # 실패해도 가짜 TT를 닫기 전에 전송을 끝낸다


def _spawn():
    p = subprocess.Popen([sys.executable, str(SRC), "hook"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, env={**os.environ, "TT_ADAPTER_DECISION_WAIT_S": "20"})
    p.stdin.write(json.dumps(_ev()).encode())
    p.stdin.close()
    return p


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
def test_훅이_종료되면_decision이_열린_채_남지_않는다(perm, monkeypatch, sig):
    mod, _, _ = perm
    p = _spawn()
    try:
        _wait_recorded(mod)
        assert len(_raised()) == 1
        p.send_signal(sig)
        assert p.wait(8) is not None and p.stdout.read() == b""
    finally:
        p.kill()
        p.wait()
    if sig == signal.SIGKILL:                                   # 정리 못 한 경우 다음 훅이 정리한다
        assert not _closed("withdraw")
        _hook(mod, monkeypatch, _ev("PostToolUse", cmd="ls"))
    assert len(_closed("withdraw")) == 1


def test_TT_오류면_출력하지_않는다(perm, monkeypatch):
    mod, _, _ = perm
    Board.fail = True
    assert _hook(mod, monkeypatch, _ev()) is None
    assert len(_raised()) == 1


@pytest.mark.parametrize("case", ["no-job", "human", "question", "too-long", "other-session"])
def test_관여하지_않는_경우는_decision도_만들지_않는다(perm, monkeypatch, case):
    mod, _, _ = perm
    Board.answer = "allow"
    ev = _ev()
    with mod.state() as st:
        if case == "no-job":
            st["current"] = None
        if case == "human":
            st["human_until"] = time.time() + 60
    if case == "question":
        ev = _ev(tool="AskUserQuestion")
    if case == "too-long":
        ev = _ev(cmd="ls " + "x" * 3000)                        # 사람이 전체를 볼 수 없는 요청
    if case == "other-session":
        monkeypatch.setenv("TMUX_PANE", "")                     # 원격 제어 등 pane 밖 세션
    assert _hook(mod, monkeypatch, ev) is None
    assert not _raised()


def test_백그라운드로_넘어간_작업_세션은_처리한다(perm, monkeypatch):
    mod, _, _ = perm
    Board.answer = "allow"
    monkeypatch.setenv("TMUX_PANE", "")
    with mod.state() as st:
        st["bg_session"] = SID
    assert _hook(mod, monkeypatch, _ev(sid="sess-other")) is None and not _raised()
    assert _hook(mod, monkeypatch, _ev())["hookSpecificOutput"]["decision"]["behavior"] == "allow"


def test_비밀값은_가리고_위험한_명령_표현은_남긴다(perm, monkeypatch):
    mod, _, _ = perm
    secrets = ["ghp_" + "a" * 36, "sk-" + "b" * 30, "hunter2pw", "tok3nvalue", "p4ssw0rd"]
    _hook(mod, monkeypatch, _ev(cmd=(
        f"rm -rf x; GH={secrets[0]} K={secrets[1]} DB_PASSWORD={secrets[2]} "
        f"curl -H 'Authorization: Bearer {secrets[3]}' https://u:{secrets[4]}@h/x")))
    text = json.dumps(_raised()[0], ensure_ascii=False)
    assert not [s for s in secrets if s in text], text
    assert "rm -rf x" in _raised()[0]["question"]


def test_긴_명령의_뒷부분도_등급_판정에_들어간다(perm, monkeypatch):
    mod, _, _ = perm
    _hook(mod, monkeypatch, _ev(cmd="echo " + "a" * 900 + " ; rm -rf y"))
    d = _raised()[0]
    assert "rm -rf y" in d["context"] and d["question"].endswith("…(전체는 맥락)")


# ── 서버의 decision 전달 ──

@pytest.mark.parametrize("auth,code", [("Bearer s3", 200), ("Bearer no", 401)])
def test_decision_전달은_인증만_하고_키를_보내지_않는다(perm, auth, code):
    _, url, calls = perm
    before = calls.read_text() if calls.exists() else ""
    req = urllib.request.Request(url, method="POST", data=json.dumps(
        {"command": "decision", "issue_id": "T-1", "decision_id": 3, "answer": "allow"}).encode(),
        headers={"content-type": "application/json", "authorization": auth, "x-tt-command": "decision"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            got = r.status
    except urllib.error.HTTPError as e:
        got = e.code
    assert got == code
    assert "send-keys" not in (calls.read_text() if calls.exists() else "")[len(before):]


def test_설치기는_권한_훅의_제한_시간을_대기보다_길게_둔다():
    s = (SRC.parent / "install.sh").read_text()
    assert '600 if ev == "PermissionRequest" else 15' in s and 'h["timeout"] = tmo' in s


# ── 서버: 철회 ──

@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("TT_DECISION_POLICY", str(tmp_path / "none.json"))
    c = TestClient(create_app(str(tmp_path / "d.db")))
    c.post("/agents", json={"name": "w", "secret": "s", "base_url": "http://127.0.0.1:9/hook"})
    i = c.post("/issues", json={"title": "t", "acceptance": "완료 기준: 확인"}).json()["id"]
    d = c.post(f"/issues/{i}/decisions", headers={"authorization": "Bearer s"},
               json={"agent": "w", "kind": "permission", "question": "q", "options": ["allow", "deny"]})
    assert d.status_code == 201, d.text
    return c, f"/issues/{i}/decisions/{d.json()['id']}"


def test_철회한_decision은_대기_목록에서_빠지고_답할_수_없다(board):
    c, url = board
    assert c.post(url + "/withdraw", json={"reason": "x"}).status_code == 403
    r = c.post(url + "/withdraw", json={"reason": "화면에서 답함"}, headers={"authorization": "Bearer s"})
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"
    assert c.get("/decisions?status=pending").json() == []
    assert c.post(url + "/answer", json={"answer": "allow"}).status_code == 409
    assert c.post(url + "/applied", headers={"authorization": "Bearer s"}).status_code == 409
    bodies = [x["body"] for x in c.get(url.split("/decisions")[0]).json()["comments"]]
    assert any("철회" in b and "화면에서 답함" in b for b in bodies)
