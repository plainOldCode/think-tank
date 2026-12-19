"""TT 서버 /mcp — MCP Streamable HTTP 엔드포인트 (MA63W3MB-2X7C).

stdio 브리지(mcp_bridge/tt_mcp.py)의 도구 9종을 서버가 직접 노출한다. 도구 구현은 브리지
Bridge를 그대로 쓰고, REST 호출만 같은 앱으로 인프로세스(ASGI) 전달한다 — REST 가드·검증이
동일하게 걸린다. 인증은 decisions와 같은 에이전트 secret Bearer(+ X-TT-Agent 이름).
"""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "mcp_bridge"))

import tt_mcp  # noqa: E402

AGENT, SECRET = "mcp-http-tester", "s3cr3t-mcp-http"
ACCEPT = "application/json, text/event-stream"


@pytest.fixture
def agent(client):
    r = client.post("/agents", json={"name": AGENT, "base_url": "http://127.0.0.1:9/hook",
                                     "secret": SECRET, "receive_mode": "relay"})
    assert r.status_code in (200, 201), r.text
    return AGENT


def hdr(name=AGENT, secret=SECRET, **extra):
    h = {"accept": ACCEPT, "content-type": "application/json"}
    if name is not None:
        h["x-tt-agent"] = name
    if secret is not None:
        h["authorization"] = "Bearer " + secret
    h.update(extra)
    return h


def post(client, payload, headers=None, path="/mcp"):
    return client.post(path, content=json.dumps(payload), headers=headers or hdr())


def rpc(client, method, params=None, id_=1, **kw):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    r = post(client, msg, **kw)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in r.headers  # stateless
    return r.json()


def call(client, name, **args):
    out = rpc(client, "tools/call", {"name": name, "arguments": args})
    assert "result" in out, out
    return out["result"]


def text_json(result):
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


# ── 인증 ──

def test_missing_bearer_is_401(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=hdr(secret=None))
    assert r.status_code == 401
    assert r.headers.get("www-authenticate", "").startswith("Bearer")


def test_missing_agent_name_is_401(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=hdr(name=None))
    assert r.status_code == 401


def test_wrong_secret_is_403(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=hdr(secret="nope"))
    assert r.status_code == 403


def test_unregistered_agent_is_403(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=hdr(name="ghost", secret=SECRET))
    assert r.status_code == 403


def test_agent_without_secret_is_403(client):
    client.post("/agents", json={"name": "nosecret", "base_url": "http://127.0.0.1:9/h",
                                 "receive_mode": "relay"})
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=hdr(name="nosecret", secret=""))
    assert r.status_code in (401, 403)


def test_foreign_origin_is_403(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=hdr(origin="http://evil.example"))
    assert r.status_code == 403


def test_same_origin_is_allowed(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=hdr(origin="http://testserver"))
    assert r.status_code == 200, r.text


def test_cross_scheme_origin_is_403(client, agent):
    # 같은 host·port라도 scheme이 다르면 다른 출처 (2X7C 리뷰 #18520 지적 2)
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=hdr(origin="https://testserver"))
    assert r.status_code == 403, r.text


@pytest.mark.parametrize("origin", ["http://testserver:8080", "https://testserver:80", "null",
                                    "http://testserver.evil.example"])
def test_other_port_scheme_or_opaque_origin_is_403(client, agent, origin):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=hdr(origin=origin))
    assert r.status_code == 403, (origin, r.status_code)


def test_same_origin_with_explicit_default_port_is_allowed(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=hdr(origin="HTTP://TestServer:80"))
    assert r.status_code == 200, r.text


# 2X7C 리뷰 #18532: urlsplit이 예외를 던지는 형식 오류 Origin도 500이 아니라 403 — 인증 유무 무관
MALFORMED_ORIGINS = ["http://[", "http://[broken]", "http://[::1", "https://[::1]x"]


@pytest.mark.parametrize("authed", [True, False], ids=["auth", "noauth"])
@pytest.mark.parametrize("origin", MALFORMED_ORIGINS)
def test_malformed_origin_is_403_not_500(client, agent, origin, authed):
    h = hdr(origin=origin) if authed else hdr(name=None, secret=None, origin=origin)
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=h)
    assert r.status_code == 403, (origin, authed, r.status_code)
    assert r.json() == {"detail": "origin not allowed"}


# ── MCP-Protocol-Version 헤더 (2025-06-18 transports: 미지원·무효 → 400) ──

@pytest.mark.parametrize("ver", tt_mcp.SUPPORTED_VERSIONS)
def test_supported_protocol_version_header_allowed(client, agent, ver):
    out = rpc(client, "ping", headers=hdr(**{"mcp-protocol-version": ver}))
    assert out == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_missing_protocol_version_header_allowed(client, agent):
    # 헤더 없음 = 2025-03-26 가정(스펙 하위 호환) — 기존 클라이언트·initialize 전 요청
    out = rpc(client, "ping")
    assert out["result"] == {}


@pytest.mark.parametrize("ver", ["1900-01-01", "2099-12-31", "", "latest"])
def test_unsupported_protocol_version_is_400_before_tool_runs(client, agent, ver):
    iid = client.post("/issues", json={"title": "pv guard", "acceptance": "완료 기준: 테스트 통과"}).json()["id"]
    before = len(client.get("/issues/" + iid).json()["comments"])
    msg = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
           "params": {"name": "tt_note", "arguments": {"id": iid, "body": "must not land"}}}
    r = post(client, msg, headers=hdr(**{"mcp-protocol-version": ver}))
    assert r.status_code == 400, (ver, r.status_code, r.text)
    body = r.json()
    assert body["error"]["code"] == -32600 and body["id"] is None
    assert "mcp-session-id" not in r.headers
    after = client.get("/issues/" + iid).json()["comments"]
    assert len(after) == before and not any("must not land" in c["body"] for c in after)


def test_protocol_version_check_does_not_bypass_auth(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=hdr(secret=None, **{"mcp-protocol-version": "2025-06-18"}))
    assert r.status_code == 401


# ── 전송 ──

def test_initialize_handshake(client, agent):
    out = rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "0"}})
    res = out["result"]
    assert out["id"] == 1 and res["protocolVersion"] == "2025-06-18"
    assert "tools" in res["capabilities"] and res["serverInfo"]["name"] == "think-tank"


def test_notification_and_client_response_get_202(client, agent):
    r = post(client, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202 and r.content == b""
    r = post(client, {"jsonrpc": "2.0", "id": 7, "result": {}})
    assert r.status_code == 202 and r.content == b""


def test_get_and_delete_are_405(client, agent):
    for m in ("get", "delete"):
        r = getattr(client, m)("/mcp", headers=hdr())
        assert r.status_code == 405, (m, r.status_code)
        assert "POST" in r.headers.get("allow", "")


def test_trailing_slash_path_served(client, agent):
    r = post(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, path="/mcp/")
    assert r.status_code == 200 and r.json()["result"] == {}


def test_parse_error_is_400(client, agent):
    r = client.post("/mcp", content=b"{not json", headers=hdr())
    assert r.status_code == 400
    assert r.json()["error"]["code"] == -32700


def test_batch_replies_skip_notifications(client, agent):
    r = post(client, [{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                      {"jsonrpc": "2.0", "method": "notifications/initialized"},
                      {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    assert r.status_code == 200
    out = r.json()
    assert [m["id"] for m in out] == [1, 2]


# ── 도구 동등성 ──

def test_tools_list_identical_to_bridge(client, agent):
    tools = rpc(client, "tools/list")["result"]["tools"]
    assert tools == tt_mcp.TOOLS
    assert len(tools) == 9


def test_tool_roundtrip_and_author_bound_to_authenticated_agent(client, agent):
    created = text_json(call(client, "tt_new", title="HTTP MCP 카드", acceptance="도구 호출 성공",
                             body="본문 plugh"))
    iid = created["id"]
    assert text_json(call(client, "tt_show", id=iid))["title"] == "HTTP MCP 카드"
    assert any(r["id"] == iid for r in text_json(call(client, "tt_search", query="plugh")))
    assert any(r["id"] == iid for r in text_json(call(client, "tt_list")))
    call(client, "tt_note", id=iid, body="http 노트")
    comments = client.get(f"/issues/{iid}").json()["comments"]
    assert comments[-1]["author"] == AGENT and comments[-1]["body"] == "http 노트"
    claimed = text_json(call(client, "tt_claim", id=iid))
    assert claimed["assignee"] == AGENT and claimed["state"] == "in_progress"
    assert text_json(call(client, "tt_contract"))


def test_rest_errors_become_tool_errors(client, agent):
    res = call(client, "tt_show", id="NOPE-0000")
    assert res["isError"] is True and "404" in res["content"][0]["text"]
    res = call(client, "tt_state", id="NOPE-0000", state="done")
    assert res["isError"] is True  # review/done은 tt_submit 전용 — 브리지와 같은 가드


def test_unknown_argument_cannot_spoof_author(client, agent):
    iid = client.post("/issues", json={"title": "x", "acceptance": "y"}).json()["id"]
    res = call(client, "tt_note", id=iid, body="b", author="someone-else")
    assert res["isError"] is True  # 스키마 밖 인자 거부 — author는 인증 주체로 고정


# ── 무회귀 ──

def test_rest_and_board_unaffected(client, agent):
    assert client.get("/issues?limit=1").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/health").status_code == 200


def test_mcp_threads_bounded_below_default_pool(client, agent):
    """/mcp 처리는 별도 상한 리미터로 — 기본 스레드풀(REST 동기 라우트)을 다 잡지 못한다."""
    import anyio.to_thread
    import mcp_http
    seen = []
    real = anyio.to_thread.run_sync

    async def spy(fn, *a, limiter=None, **kw):
        seen.append(limiter)
        return await real(fn, *a, limiter=limiter, **kw)

    mcp_http.anyio.to_thread.run_sync = spy
    try:
        assert rpc(client, "ping")["result"] == {}
    finally:
        mcp_http.anyio.to_thread.run_sync = real
    assert mcp_http._MCP_LIMITER in seen
    assert mcp_http._MCP_LIMITER.total_tokens < 40  # starlette 기본 스레드풀 40


def test_mcp_not_in_openapi(client):
    assert "/mcp" not in client.get("/openapi.json").json()["paths"]


def test_server_imports_without_httpx(tmp_path):
    """mini 서버 venv에 httpx가 없어도 앱 기동·/mcp 도구 호출이 된다(서버 경로는 httpx 무의존)."""
    code = r"""
import sys, json, asyncio
sys.modules['httpx'] = None  # import httpx → ImportError
sys.path.insert(0, %(server)r)
import os; os.environ['TT_NOTIFY_WORKER'] = '0'
from app import create_app
app = create_app(%(db)r)

async def asgi(method, path, body=b'', headers=()):
    sent = []
    async def receive():
        return {'type': 'http.request', 'body': body, 'more_body': False}
    async def send(m):
        sent.append(m)
    scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': method,
             'scheme': 'http', 'path': path, 'raw_path': path.encode(), 'root_path': '',
             'query_string': b'', 'headers': [(b'host', b'localhost')] + list(headers),
             'client': ('127.0.0.1', 1), 'server': ('localhost', 80)}
    await app(scope, receive, send)
    st = next(m['status'] for m in sent if m['type'] == 'http.response.start')
    return st, b''.join(m.get('body', b'') for m in sent if m['type'] == 'http.response.body')

async def main():
    st, _ = await asgi('POST', '/agents', json.dumps({'name': 'a1', 'base_url': 'http://127.0.0.1:9/h',
        'secret': 'k', 'receive_mode': 'relay'}).encode(), [(b'content-type', b'application/json')])
    assert st in (200, 201), st
    msg = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'tt_contract', 'arguments': {}}}
    st, body = await asgi('POST', '/mcp', json.dumps(msg).encode(), [
        (b'content-type', b'application/json'), (b'x-tt-agent', b'a1'), (b'authorization', b'Bearer k')])
    out = json.loads(body)
    assert st == 200 and out['result']['isError'] is False, (st, body)
    print('OK')
asyncio.run(main())
""" % {"server": os.path.join(ROOT, "server"), "db": str(tmp_path / "tt.db")}
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       cwd=os.path.join(ROOT, "server"))
    assert p.returncode == 0 and "OK" in p.stdout, p.stdout + p.stderr
