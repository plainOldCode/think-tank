"""TT MCP 브리지 (MA5TTVK4-C4YH) — stdio JSON-RPC MCP 서버가 TT REST를 래핑한다.

브리지에 httpx.Client를 주입할 수 있으므로 TestClient(create_app(tmp))를 넘겨
실제 서버 코드에 대해 네트워크 없이 종단 검증한다. 프로토콜 프레이밍(줄 단위 JSON)은
subprocess 테스트 하나로 확인한다.
"""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "mcp_bridge"))

import tt_mcp  # noqa: E402


@pytest.fixture
def bridge(client):
    return tt_mcp.Bridge(http=client, agent="mcp-tester")


def rpc(bridge, method, params=None, id_=1):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return bridge.handle(msg)


def call(bridge, name, **args):
    r = rpc(bridge, "tools/call", {"name": name, "arguments": args})
    assert "result" in r, r
    return r["result"]


def text_json(result):
    return json.loads(result["content"][0]["text"])


def test_initialize_handshake(bridge):
    r = rpc(bridge, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}})
    res = r["result"]
    assert r["id"] == 1 and r["jsonrpc"] == "2.0"
    assert res["protocolVersion"] == "2025-06-18"  # 지원 버전이면 그대로 회신
    assert "tools" in res["capabilities"]
    assert res["serverInfo"]["name"] == "think-tank"


def test_initialize_unknown_version_falls_back_to_latest(bridge):
    r = rpc(bridge, "initialize", {"protocolVersion": "1999-01-01", "capabilities": {}})
    assert r["result"]["protocolVersion"] == tt_mcp.SUPPORTED_VERSIONS[0]


def test_notification_gets_no_reply(bridge):
    assert bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_ping_and_unknown_method(bridge):
    assert rpc(bridge, "ping")["result"] == {}
    r = rpc(bridge, "nope/x")
    assert r["error"]["code"] == -32601


def test_tools_list_schemas(bridge):
    tools = {t["name"]: t for t in rpc(bridge, "tools/list")["result"]["tools"]}
    assert {"tt_list", "tt_show", "tt_search", "tt_new", "tt_claim", "tt_note",
            "tt_state", "tt_submit", "tt_contract"} <= set(tools)
    assert "acceptance" in tools["tt_new"]["inputSchema"]["required"]
    for t in tools.values():
        assert t["inputSchema"]["type"] == "object" and t["description"]


def test_new_show_search_list_roundtrip(bridge, client):
    created = text_json(call(bridge, "tt_new", title="MCP 래핑 카드", acceptance="도구 호출 성공",
                             body="본문 xyzzy"))
    iid = created["id"]
    shown = text_json(call(bridge, "tt_show", id=iid))
    assert shown["title"] == "MCP 래핑 카드" and shown["acceptance"] == "도구 호출 성공"
    found = text_json(call(bridge, "tt_search", query="xyzzy"))
    assert [i["id"] for i in found] == [iid]
    listed = text_json(call(bridge, "tt_list", state="todo"))
    assert iid in [i["id"] for i in listed]
    # 목록 응답은 요약 필드만 — 본문·코멘트 덤프로 컨텍스트를 채우지 않는다
    assert set(listed[0]) <= set(tt_mcp.SUMMARY_FIELDS)


def _age(client, iid, created_at, state=None):
    import sqlite3
    con = sqlite3.connect(client.app.state.ctx.db_path)
    con.execute("UPDATE issues SET created_at=?" + (", state=?" if state else "") + " WHERE id=?",
                (created_at, state, iid) if state else (created_at, iid))
    con.commit()
    con.close()


def test_list_default_filters_closed_before_limit(bridge, client, monkeypatch):
    """리뷰 지적(C4YH a2): 최근 종료 카드가 REST 페이지를 채워도 이전 열린 카드가 나와야 한다.

    state 생략 시 done/cancelled 제외를 limit보다 먼저 적용 — REST가 created_at DESC
    LIMIT을 먼저 걸기 때문에 브리지가 페이지를 넘겨 가며 열린 카드를 모은다.
    """
    monkeypatch.setattr(tt_mcp.Bridge, "LIST_PAGE", 2, raising=False)  # 다중 페이지 경로를 작은 데이터로 강제
    a = text_json(call(bridge, "tt_new", title="old open A", acceptance="a"))["id"]
    b = text_json(call(bridge, "tt_new", title="older open B", acceptance="a"))["id"]
    _age(client, a, "2026-01-02T00:00:00+0900")
    _age(client, b, "2026-01-01T00:00:00+0900")
    closed = []
    for i, st in enumerate(("cancelled", "done", "cancelled", "done", "cancelled")):
        cid = text_json(call(bridge, "tt_new", title="closed %d" % i, acceptance="a"))["id"]
        _age(client, cid, "2026-02-%02dT00:00:00+0900" % (i + 1), state=st)
        closed.append(cid)
    # 경계: limit=1 — 최근 5건이 모두 종료여도 가장 최신 열린 카드 A
    assert [r["id"] for r in text_json(call(bridge, "tt_list", limit=1))] == [a]
    assert [r["id"] for r in text_json(call(bridge, "tt_list"))] == [a, b]
    # offset은 열린 카드 기준 — 누락된 열린 카드를 이어서 조회할 수 있다
    assert [r["id"] for r in text_json(call(bridge, "tt_list", limit=1, offset=1))] == [b]
    assert text_json(call(bridge, "tt_list", offset=2)) == []
    # state 명시 시는 서버 필터 그대로(종료 상태도 조회 가능), offset 전달
    assert [r["id"] for r in text_json(call(bridge, "tt_list", state="cancelled", limit=1,
                                            offset=1))] == [closed[2]]
    tools = {t["name"]: t for t in rpc(bridge, "tools/list")["result"]["tools"]}
    assert "offset" in tools["tt_list"]["inputSchema"]["properties"]


def test_new_without_acceptance_is_tool_error(bridge):
    r = rpc(bridge, "tools/call", {"name": "tt_new", "arguments": {"title": "x"}})
    assert r["result"]["isError"] is True
    assert "acceptance" in r["result"]["content"][0]["text"]


def test_claim_note_state_use_agent(bridge, client):
    iid = text_json(call(bridge, "tt_new", title="c", acceptance="a"))["id"]
    claimed = text_json(call(bridge, "tt_claim", id=iid))
    assert claimed["assignee"] == "mcp-tester" and claimed["state"] == "in_progress"
    call(bridge, "tt_note", id=iid, body="진행 로그")
    comments = client.get(f"/issues/{iid}").json()["comments"]
    assert any(c["author"] == "mcp-tester" and c["body"] == "진행 로그" for c in comments)
    moved = text_json(call(bridge, "tt_state", id=iid, state="todo"))
    assert moved["state"] == "todo"


def test_state_refuses_review_and_done_without_report(bridge, client):
    """bare PATCH state=review는 제출이 아니다 — 보고 없는 review/done 진입을 브리지가 막는다."""
    iid = text_json(call(bridge, "tt_new", title="r", acceptance="a"))["id"]
    call(bridge, "tt_claim", id=iid)
    tools = {t["name"]: t for t in rpc(bridge, "tools/list")["result"]["tools"]}
    assert {"review", "done"}.isdisjoint(tools["tt_state"]["inputSchema"]["properties"]["state"]["enum"])
    for st in ("review", "done"):
        r = rpc(bridge, "tools/call", {"name": "tt_state", "arguments": {"id": iid, "state": st}})
        assert r["result"]["isError"] is True and "tt_submit" in r["result"]["content"][0]["text"]
    assert client.get(f"/issues/{iid}").json()["state"] == "in_progress"


def test_rest_error_surfaces_as_tool_error(bridge):
    r = rpc(bridge, "tools/call", {"name": "tt_show", "arguments": {"id": "NOPE-0000"}})
    assert r["result"]["isError"] is True
    assert "404" in r["result"]["content"][0]["text"]


def test_submit_patches_done_with_report(bridge, client):
    iid = text_json(call(bridge, "tt_new", title="s", acceptance="a"))["id"]
    call(bridge, "tt_claim", id=iid)
    seen = {}
    orig = client.patch

    def spy(url, **kw):
        seen["url"], seen["json"] = url, kw.get("json")
        return orig(url, **kw)

    client.patch = spy
    report = {"note": "r"}
    r = rpc(bridge, "tools/call", {"name": "tt_submit", "arguments": {"id": iid, "report": report}})
    assert seen["url"] == f"/issues/{iid}"
    assert seen["json"]["state"] == "done"
    assert seen["json"]["completion_report"]["note"] == "r"
    assert seen["json"]["completion_report"]["delivery"] == {"mode": "report"}
    assert "result" in r  # 서버가 보고서를 거부하면 isError로 돌아온다(프로토콜 오류 아님)


def test_unknown_tool_is_protocol_error(bridge):
    r = rpc(bridge, "tools/call", {"name": "tt_nope", "arguments": {}})
    assert r["error"]["code"] == -32602


def test_default_url_is_localhost(monkeypatch):
    monkeypatch.delenv("TT_URL", raising=False)
    assert tt_mcp.default_url() == "http://127.0.0.1:7800"


def test_stdio_framing_subprocess():
    """실제 프로세스 — 줄 단위 JSON-RPC, stdout에는 프로토콜만."""
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-03-26", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        "not json",
    ]
    stdin = "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in msgs)
    env = {**os.environ, "TT_URL": "http://127.0.0.1:9"}  # 도구 호출 없음 — 연결 불필요
    p = subprocess.run([sys.executable, os.path.join(ROOT, "mcp_bridge", "tt_mcp.py")],
                       input=stdin, capture_output=True, text=True, timeout=20, env=env)
    lines = [json.loads(line) for line in p.stdout.splitlines()]
    assert [m.get("id") for m in lines] == [1, 2, None]
    assert lines[0]["result"]["protocolVersion"] == "2025-03-26"
    assert len(lines[1]["result"]["tools"]) >= 9
    assert lines[2]["error"]["code"] == -32700
