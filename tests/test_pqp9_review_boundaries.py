"""PQP9 리뷰 19876 — 가리기·출력 실패·결말 재전송·철회 경쟁의 경계.

가리기의 불변식: TT에 올린다면 비밀값은 한 조각도 없고 함께 실행될 명령은 보인다. 확신할 수 없으면
올리지 않는다(None → 평소 권한 창)."""
import io
import itertools
import json
import os
import sys
import threading
import urllib.error

import pytest

from test_nedz_claude_adapter import env  # noqa: F401
from test_pqp9_permission_decision import SID, Board, _closed, _ev, _hook, _raised, board, perm  # noqa: F401

A, B = "alphaQ1", "secondQ2"                                    # 비밀값의 앞·뒤 조각
VALUES = {"double": f'"{A} {B}"', "single": f"'{A} {B}'", "escaped-space": f"{A}\\ {B}",
          "concat": f"{A}\"{B} x\"", "concat2": f"'{A}'\"{B}\"", "escaped-quote": f'"{A} \\" {B}"',
          "bare": A + B, "comma": f"{A},{B}", "brace": f"{A}}}{B}"}
KEYS = {"env": "DB_PASSWORD=%s", "flag": "tool --password %s", "flag-eq": "tool --api-key=%s",
        "sshpass": "sshpass -p %s ssh h"}
WRAPPED = [f"""curl -d '{{"password":"{A} {B}","x":1}}' h ; rm -rf y""",
           f"""curl -d "{{\\"password\\": \\"{A} {B}\\"}}" h ; rm -rf y""",
           f"""curl -d "{{\\"password\\": \\"{A}\\\\\\"{B}\\"}}" h ; rm -rf y""",
           f"""curl -d 'password={A} {B}&x=1' h ; rm -rf y""", f"""curl -d 'password={A};{B}' h ; rm -rf y""",
           f"""curl -H 'X-Api-Key: {A}{B}' h ; rm -rf y""", f"""curl -H 'X-Secret: {A} {B}' h ; rm -rf y""",
           f"""curl -d 'password='"{A} {B}" h ; rm -rf y""", f"""curl -u "bob:{A}@{B}" h ; rm -rf y""",
           f"""curl -H "Authorization: token {A}{B}" h ; rm -rf y""", f"""curl https://u:{A}@{B}@h/x ; rm -rf y""",
           f"""bash -c "TOKEN='{A} {B}' rm -rf y" """, f"""bash -c "TOKEN={A}{B} rm -rf y" """,
           f"""cat > f <<X\npassword: {A} {B}\nX\nrm -rf y""", f"""echo password: {A} {B} ; rm -rf y""",
           f"""PASSWORD=$'{A}\\' {B}' run ; rm -rf y""", f"""# it's\nPASSWORD="{A} {B}" run ; rm -rf y""",
           f"""PASSWORD="{A} {B} ; rm -rf y""", f"""TOKEN="$(rm -rf y)" run""", "TOKEN=`rm -rf y` run",
           "curl -H \"Authorization: Bearer $(rm -rf y)\" h", f"""curl -H 'Cookie: a={A} b; c={B}' h ; rm -rf y"""]


@pytest.mark.parametrize("cmd", [k % v + " ; rm -rf y" for k, v in itertools.product(KEYS.values(), VALUES.values())]
                         + WRAPPED)
def test_비밀값은_조각도_남지_않고_위험한_명령은_숨지_않는다(env, cmd):  # noqa: F811
    q = env[0]._permission_question(_ev(cmd=cmd))
    if q is not None:
        assert A not in q[0] + q[1] and B not in q[0] + q[1], q
        assert "rm -rf y" in q[0] and "rm -rf y" in q[1], q


@pytest.mark.parametrize("cmd,want", [
    ('DB_PASSWORD="alpha secondhalf" curl https://example.invalid', "DB_PASSWORD=*** curl https://example.invalid"),
    ("git push -u origin main", "git push -u origin main"), ("ls 'a b' | sort -u", "ls 'a b' | sort -u"),
    ("TOKEN=$OTHER ./run --all", "TOKEN=*** ./run --all")])
def test_흔한_명령은_필요한_부분만_가려_올린다(env, cmd, want):  # noqa: F811
    q, ctx = env[0]._permission_question(_ev(cmd=cmd))
    assert q == "Bash 권한 요청: " + want and json.loads(ctx)["command"] == want


def test_다른_도구의_비밀_항목은_이름으로_가리고_본문이_모호하면_올리지_않는다(env):  # noqa: F811
    mod = env[0]
    ev = {**_ev(tool="mcp__x__login"), "tool_input": {"url": "h", "auth": {"password": f"{A} {B}"}}}
    q = mod._permission_question(ev)
    assert A not in q[1] and B not in q[1] and '"***"' in q[1]
    ev = {**_ev(tool="Write"), "tool_input": {"file_path": "/x", "content": f"password: {A} {B}\n"}}
    assert mod._permission_question(ev) is None


class _Closed(io.StringIO):
    def write(self, text):
        raise BrokenPipeError("closed")


@pytest.mark.parametrize("answer", ["allow", "deny"])
def test_출력에_실패하면_applied가_아니라_철회다(perm, monkeypatch, answer):  # noqa: F811
    mod, _, _ = perm
    Board.answer = answer
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_ev())))
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", _Closed())
        assert mod.hook_main() == 0
    _hook(mod, monkeypatch, {"hook_event_name": "Stop", "session_id": SID})
    assert not _closed("applied") and len(_closed("withdraw")) == 1


def _entry(mod, **kw):
    with mod.state() as st:
        st["perms"]["7"] = {"issue_id": "T-1", "session_id": SID, "phase": "waiting", "key": "k",
                            "pid": os.getpid(), "at": mod.now(), **kw}


@pytest.mark.parametrize("how", ["applied", "withdraw"])
def test_결말_보고가_실패하면_남겨_두고_같은_결말을_다시_보낸다(env, monkeypatch, how):  # noqa: F811
    mod, calls, down = env[0], [], [True]

    def tt(method, path, body=None, **kw):
        calls.append(path.rsplit("/", 1)[1])
        if down[0]:
            raise ConnectionError("outage")
        return {}
    monkeypatch.setattr(mod, "_tt_json", tt)
    _entry(mod)
    assert mod._close_perm("7", how) is False
    mod.settle_permissions(_ev("PostToolUse"))                   # 간격 안 — 도구마다 기다리게 하지 않는다
    assert calls == [how] and "7" in mod.read_state()["perms"]
    down[0] = False
    mod.settle_permissions({"hook_event_name": "Stop", "session_id": SID})
    assert calls == [how, how] and mod.read_state()["perms"] == {}


def test_이후_훅이_없어도_수신기가_다시_보낸다(env, monkeypatch):  # noqa: F811
    mod, calls = env[0], []
    monkeypatch.setattr(mod, "_tt_json", lambda m, p, *a, **k: calls.append(p) or {})
    _entry(mod, closing={"how": "withdraw", "reason": "x"}, tried_at=mod.now() - 60)
    mod.flush_perms()
    assert calls == ["/issues/T-1/decisions/7/withdraw"] and mod.read_state()["perms"] == {}
    assert "perm_sweeper" in mod.serve.__code__.co_names


@pytest.mark.parametrize("code,kept", [(404, False), (409, False), (403, True), (500, True)])
def test_서버에_이미_결말이_있을_때만_재시도를_멈춘다(env, monkeypatch, code, kept):  # noqa: F811
    mod = env[0]

    def tt(*a, **k):
        raise urllib.error.HTTPError("u", code, "x", {}, None)
    monkeypatch.setattr(mod, "_tt_json", tt)
    _entry(mod)
    mod._close_perm("7", "withdraw", "x")
    assert ("7" in mod.read_state()["perms"]) is kept


def test_생성_응답을_못_받은_decision도_철회한다(perm, monkeypatch):  # noqa: F811
    mod, _, _ = perm
    real = mod._tt_json

    def lost(method, path, body=None, **kw):
        d = real(method, path, body, **kw)
        if path.endswith("/decisions") and method == "POST":
            Board.rows[d["id"]].update(agent=body["agent"], dispatch_id=body["dispatch_id"], question=body["question"])
            raise TimeoutError("응답 유실")
        return d
    monkeypatch.setattr(mod, "_tt_json", lost)
    assert _hook(mod, monkeypatch, _ev()) is None and len(_raised()) == 1
    _hook(mod, monkeypatch, {"hook_event_name": "Stop", "session_id": SID})
    assert len(_closed("withdraw")) == 1 and mod.read_state()["perms"] == {}


def test_철회와_겹친_applied는_철회를_덮지_않는다(board, monkeypatch):  # noqa: F811
    from routers import decisions as routes
    c, url = board
    auth = {"authorization": "Bearer s"}
    with c.app.state.ctx.con() as con:
        con.execute("UPDATE decisions SET status='answered', answer='allow'")
        con.commit()
    loaded, resume, out, real = threading.Event(), threading.Event(), {}, routes._agent_auth

    def pause(con, name, request):
        r = real(con, name, request)
        if request.url.path.endswith("/applied"):
            loaded.set()
            assert resume.wait(5)
        return r
    monkeypatch.setattr(routes, "_agent_auth", pause)
    t = threading.Thread(target=lambda: out.update(r=c.post(url + "/applied", headers=auth)))
    t.start()
    try:
        assert loaded.wait(5)
        assert c.post(url + "/withdraw", json={}, headers=auth).json()["status"] == "withdrawn"
    finally:
        resume.set()
        t.join(5)
    assert out["r"].status_code == 409
    assert c.get(url.rsplit("/", 1)[0]).json()[0]["status"] == "withdrawn"


def test_applied_재시도는_같은_결과를_돌려준다(board):  # noqa: F811
    c, url = board
    auth = {"authorization": "Bearer s"}
    with c.app.state.ctx.con() as con:
        con.execute("UPDATE decisions SET status='answered', answer='allow'")
        con.commit()
    assert [c.post(url + "/applied", headers=auth).status_code for _ in range(2)] == [200, 200]
    assert c.post(url + "/withdraw", json={}, headers=auth).status_code == 409
