"""M9FTYWWJ-DSZA 어댑터 측 — claude PermissionRequest 훅 ↔ TT decision.

작업(job) 중 claude가 권한을 물으면 훅이 TT에 decision(kind=permission, allow/deny)을
올리고, 답(L0 정책 즉시 / L1 hermes / L2 사람 암구호)을 기다려 훅 출력으로 그대로 반영한
뒤 applied를 보고한다. 키 입력이 없으므로 pane 잠금이 필요 없다. job이 아니면(사람 입력)
관여하지 않고, 답이 없거나 TT 오류면 출력 없이 끝내 평소 권한 프롬프트로 돌아간다.
"""
import importlib.util
import io
import json
import pathlib
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "adapters" / "claude" / "tt_claude_adapter.py"


class FakeTT(BaseHTTPRequestHandler):
    posts, answer_after, answer, level, fail = [], 0, "allow", "L2", False
    polls = 0

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _dec(self, status):
        return {"id": 7, "issue_id": "T-1", "level": FakeTT.level, "status": status,
                "answer": FakeTT.answer if status != "open" else None}

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        FakeTT.posts.append((self.path, dict(self.headers), json.loads(self.rfile.read(n) or b"{}")))
        if FakeTT.fail:
            return self._send(500, {"detail": "down"})
        if self.path == "/issues/T-1/decisions":
            return self._send(201, self._dec("answered" if FakeTT.answer_after == 0 else "open"))
        self._send(200, self._dec("applied") if self.path.endswith("/applied") else {})

    def do_GET(self):
        FakeTT.polls += 1
        st = "answered" if FakeTT.polls >= FakeTT.answer_after else "open"
        self._send(200, [self._dec(st)])

    def log_message(self, *a):
        pass


@pytest.fixture
def ad(tmp_path, monkeypatch):
    fake = tmp_path / "tmux"
    fake.write_text("#!/bin/bash\nif [[ \"$1\" == display-message ]]; then echo '%4'; fi\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    secret = tmp_path / "secret"
    secret.write_text("s3\n")
    FakeTT.posts, FakeTT.answer_after, FakeTT.answer, FakeTT.level, FakeTT.fail, FakeTT.polls = \
        [], 0, "allow", "L2", False, 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeTT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for k, v in {"TT_ADAPTER_TMUX": str(fake), "TT_ADAPTER_TARGET": "0:3",
                 "TT_ADAPTER_STATE_DIR": str(tmp_path / "state"),
                 "TT_URL": f"http://127.0.0.1:{srv.server_address[1]}",
                 "TT_ADAPTER_AGENT": "claude-mbp", "TT_ADAPTER_SECRET_FILE": str(secret),
                 "TT_ADAPTER_DECISION_WAIT_S": "3", "TT_ADAPTER_DECISION_POLL_S": "0.05",
                 "TMUX_PANE": "%4"}.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("tt_claude_adapter_dsza", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    srv.shutdown()


def _job(mod):
    with mod.state() as st:
        st["pane_id"] = "%4"
        st["hooks_seen"] = 1
        st["jobs"]["11"] = {"issue_id": "T-1", "acked_at": 1}
        st["current"] = "11"


EV = {"hook_event_name": "PermissionRequest", "tool_name": "Bash",
      "tool_input": {"command": "rm -rf build/", "description": "clean"}}


def _run_hook(mod, monkeypatch, ev):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(ev)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert mod.hook_main() == 0
    return json.loads(out.getvalue()) if out.getvalue().strip() else None


def _decision_posts():
    return [(h, b) for p, h, b in FakeTT.posts if p == "/issues/T-1/decisions"]


def test_job_중_권한_요청은_decision으로_올라가고_즉시_답이면_허용(ad, monkeypatch):
    _job(ad)
    out = _run_hook(ad, monkeypatch, EV)
    [(h, body)] = _decision_posts()
    assert {k.lower(): v for k, v in h.items()}.get("authorization") == "Bearer s3"
    assert body["agent"] == "claude-mbp" and body["kind"] == "permission"
    assert body["options"] == ["allow", "deny"] and body["dispatch_id"] == 11
    assert "Bash" in body["question"] and "rm -rf build/" in body["question"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PermissionRequest"
    assert out["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert any(p == "/issues/T-1/decisions/7/applied" for p, _, _ in FakeTT.posts)


def test_답을_기다렸다가_거부를_반영(ad, monkeypatch):
    _job(ad)
    FakeTT.answer_after, FakeTT.answer = 3, "deny"
    out = _run_hook(ad, monkeypatch, EV)
    d = out["hookSpecificOutput"]["decision"]
    assert d["behavior"] == "deny" and "TT decision #7" in d["message"]
    assert FakeTT.polls >= 3


def test_사람_입력_중이면_관여하지_않는다(ad, monkeypatch):
    with ad.state() as st:
        st["pane_id"] = "%4"
    assert _run_hook(ad, monkeypatch, EV) is None
    assert _decision_posts() == []


def test_답이_없으면_출력_없이_평소_프롬프트로(ad, monkeypatch):
    _job(ad)
    monkeypatch.setenv("TT_ADAPTER_DECISION_WAIT_S", "0.3")
    FakeTT.answer_after = 10**6
    assert _run_hook(ad, monkeypatch, EV) is None
    assert ad.read_state()["waiting"]["decision_id"] == 7


def test_TT_오류면_출력_없이_평소_프롬프트로(ad, monkeypatch):
    _job(ad)
    FakeTT.fail = True
    assert _run_hook(ad, monkeypatch, EV) is None


def test_다른_pane의_훅은_무시(ad, monkeypatch):
    _job(ad)
    monkeypatch.setenv("TMUX_PANE", "%9")
    assert _run_hook(ad, monkeypatch, EV) is None
    assert _decision_posts() == []
