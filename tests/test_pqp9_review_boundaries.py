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


def _violations(mod, cmds):
    """불변식을 어긴 (명령, 올린 것). 조합이 많아 어댑터 하나로 모두 본다."""
    bad = []
    for cmd in cmds:
        q = mod._permission_question(_ev(cmd=cmd))
        if q and (A in q[0] + q[1] or B in q[0] + q[1] or "rm -rf y" not in q[0] or "rm -rf y" not in q[1]):
            bad.append((cmd, q))
    return bad


def test_비밀값은_조각도_남지_않고_위험한_명령은_숨지_않는다(env):  # noqa: F811
    named = [k % v + " ; rm -rf y" for k, v in itertools.product(KEYS.values(), VALUES.values())]
    assert _violations(env[0], named + WRAPPED) == []
    assert all(env[0]._permission_question(_ev(cmd=c)) for c in named)      # 모두 거절해서 통과하는 것이 아니다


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


# ── 리뷰 19889: 형태로 알아보는 값(옵션·헤더·쿠키·URL)도 같은 불변식을 따른다 ──
SHAPES = ["curl -u bob:%s h", "curl -ubob:%s h", "curl -sSu bob:%s h", "curl --user=bob:%s h", "curl --proxy-user bob:%s h",
          "curl -b a=%s h", "curl --cookie a=%s h", "curl -H Cookie:a=%s h", "curl -H Cookie: a=%s", "curl https://u:%s@h/x",
          "curl -H Authorization:%s h", "curl -H Authorization: Bearer %s"]
QUOTED = [f"curl {o} {q}{h}{v}{q} h" for o, h in (("-u", "bob:"), ("-b", "a="), ("-H", "Cookie: a="), ("", "https://u:"),
                                                 ("-H", "Authorization: Basic "), ("-H", "Authorization: Own "))
          for q in "'\"" for v in (A + B, f"{A} {B}", f"{A}; b={B}", f"{A}&{B}", f"{A}@{B}")]
QUOTED = [c.replace(" h", "@h h") if "https" in c else c for c in QUOTED]
NESTED = [f"bash -c 'curl -u \"bob:{A} {B}\" h; rm -rf y'", f"ssh h \"curl -u 'bob:{A} {B}' h; rm -rf y\"",
          f"""curl -d '{{"authorization":"Bearer {A}{B}","cmd":"rm -rf y"}}' h""",
          "TOKEN='rm -rf y'; $TOKEN", "tool --token-command 'rm -rf y'", "PASSWORD='rm -rf y' sh -c 'eval \"$(env)\"'",
          f"run --password \\\n {A} {B} ; rm -rf y", f"PASSWORD+='{A} {B}' run ; rm -rf y"]


def test_형태로_찾은_값도_조각이_남거나_명령을_숨기지_않는다(env):  # noqa: F811
    cmds = [t % v + end for t in SHAPES for v in VALUES.values() for end in (" ; rm -rf y", "; rm -rf y")]
    assert _violations(env[0], cmds + [c + "; rm -rf y" for c in QUOTED] + NESTED) == []


@pytest.mark.parametrize("cmd,want", [
    ("curl -u bob:pw1 h; rm -rf y", "curl -u bob:*** h; rm -rf y"),
    ("curl -H 'Cookie: a=pw1' h", "curl -H 'Cookie: ***' h"),
    ("curl https://u:pw1@h/x", "curl https://u:***@h/x"),
    ("curl http://h:80/x && ls", "curl http://h:80/x && ls"),
    ("git push -u origin main:main", "git push -u origin main:main"), ("echo hi # it's", "echo hi # it's")])
def test_분명한_형태는_값만_가려_올린다(env, cmd, want):  # noqa: F811
    assert env[0]._permission_question(_ev(cmd=cmd))[0] == "Bash 권한 요청: " + want


@pytest.mark.parametrize("status", ["open", "answered"])
@pytest.mark.parametrize("late", [False, True])
def test_응답을_잃은_생성은_답이_먼저_왔거나_늦게_저장돼도_철회한다(env, monkeypatch, status, late):  # noqa: F811
    mod, sent = env[0], []
    row = {"id": 7, "agent": mod.AGENT, "status": status, "dispatch_id": 11, "question": "q"}
    rows = [] if late else [row]

    def tt(method, path, body=None, **kw):
        if method == "GET":
            return rows
        sent.append(path)
        return {}
    monkeypatch.setattr(mod, "_tt_json", tt)
    with mod.state() as st:
        st["perms"]["?11-1"] = {"issue_id": "T-1", "session_id": SID, "phase": "waiting", "key": "", "pid": 1, "at": mod.now(),
                                "dispatch_id": 11, "question": "q", "closing": {"how": "orphan", "reason": "x"}}
    mod.flush_perms(force=True)
    if late:
        assert sent == [] and mod.read_state()["perms"]          # 아직 없다 — 기록을 버리지 않는다
        rows.append(row)
        mod.flush_perms(force=True)
    assert sent == ["/issues/T-1/decisions/7/withdraw"] and mod.read_state()["perms"] == {}


def test_끝내_나타나지_않은_생성은_한도_뒤에_기록을_지운다(env, monkeypatch):  # noqa: F811
    mod = env[0]
    monkeypatch.setattr(mod, "_tt_json", lambda *a, **k: [])
    _entry(mod, at=mod.now() - mod.PERM_ORPHAN_S - 1, dispatch_id=11, question="q", closing={"how": "orphan", "reason": "x"})
    mod.flush_perms(force=True)
    assert mod.read_state()["perms"] == {}


@pytest.mark.parametrize("code,kept", [(422, False), (502, True)])
def test_생성_중_서버_오류는_만들어졌을_수_있는_것으로_본다(perm, monkeypatch, code, kept):  # noqa: F811
    mod, _, _ = perm

    def tt(*a, **k):
        raise urllib.error.HTTPError("u", code, "x", {}, None)
    monkeypatch.setattr(mod, "_tt_json", tt)
    assert mod.permission_decision(_ev()) is None
    assert bool(mod.read_state()["perms"]) is kept


# ── 리뷰 19900: 비밀 키로 알아본 값은 유형과 무관하게 통째로 가린다 ──
SHAPED = [A + B, f"{A} {B}", {"value": A}, {"a": {"b": [B, {"c": A}]}}, [A, B], [[A], {"x": B}], {A: B}, {"password": A, "v": B}]
FIELDS = ["password", "token", "credentials", "apiKey", "private_key", "accessKey", "Authorization", "cookies", "pwd", "X-Api-Key"]


def test_비밀_키의_값은_유형과_무관하게_통째로_가린다(env):  # noqa: F811
    for field, value in itertools.product(FIELDS, SHAPED):
        for ti in ({field: value, "url": "h"}, {"auth": {field: value}, "url": "h"}, {"items": [{"n": 1, field: value}], "url": "h"}):
            q = env[0]._permission_question({**_ev(tool="mcp__x__login"), "tool_input": ti})
            assert q and A not in q[1] and B not in q[1] and '"***"' in q[1] and '"url": "h"' in q[1], (ti, q)


@pytest.mark.parametrize("ti", [
    {"env": [{"name": "DB_PASSWORD", "value": A}]}, {"args": ["--password", A]}, {"args": ["-u", "bob:" + A]},
    {"headers": [["Authorization", A]]}, {"headers": ["Cookie: a=" + A]}, {"body": json.dumps({"password": {"v": A}})},
    {f"password={A}": 1}, {"text": f"curl -u bob:{A} h"}, {"command": f"curl -u 'bob:{A} x' h"}])
def test_이름과_값이_떨어진_입력은_올리지_않는다(env, ti):  # noqa: F811
    assert env[0]._permission_question({**_ev(tool="mcp__x__run"), "tool_input": ti}) is None
