"""TT 서버 /mcp — MCP Streamable HTTP 엔드포인트 (MA63W3MB-2X7C, C4YH 후속).

원격 MCP 클라이언트가 URL(`http://<tt>/mcp`)로 붙는다. 도구 9종은 stdio 브리지
(mcp_bridge/tt_mcp.py)의 Bridge·TOOLS를 그대로 쓴다 — 도구 정의·인자 검사·오류 매핑의 단일 소스.
REST 호출은 네트워크 대신 같은 앱에 인프로세스 ASGI 요청으로 전달하므로 REST 가드·검증이
그대로 걸린다(포트 루프백·TestClient 없음, httpx 무의존).

전송(Streamable HTTP, 2025-03-26/2025-06-18): stateless JSON 응답 모드.
- POST: JSON-RPC 메시지 1건 또는 배열. 요청이 있으면 200 application/json(배열이면 배열),
  알림·클라이언트 응답만이면 202 빈 본문. 파싱 실패 400(-32700).
- GET·DELETE: 405 — 서버발 SSE 스트림·세션 없음(Mcp-Session-Id 미발급).
- Origin 헤더가 있으면 요청 자신의 출처(scheme + Host의 host + 유효 포트, 기본 포트 80/443 보정)와
  같을 때만 허용(DNS rebinding 방지, 스펙 MUST). `null`·비 http(s)·형식 오류 Origin은 403.
- MCP-Protocol-Version 헤더가 있으면 tt_mcp.SUPPORTED_VERSIONS 중 하나여야 한다 — 미지원·무효(빈 값
  포함)는 도구 실행 전에 400(-32600). 헤더 없음은 스펙대로 2025-03-26 가정(허용).

인증(decisions._agent_auth와 같은 에이전트 secret 규약): `X-TT-Agent: <등록 이름>` +
`Authorization: Bearer <그 에이전트 secret>`. 헤더 누락 401, 미등록·secret 없음·불일치 403.
인증된 이름이 작성자·수령자(Bridge.agent)가 된다 — 클라이언트가 author를 바꿀 수 없다.
"""
import hmac
import json
import os
import sys
from urllib.parse import urlencode, urlsplit

import anyio
import anyio.from_thread
import anyio.to_thread
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

_BRIDGE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mcp_bridge")
if _BRIDGE_DIR not in sys.path:
    sys.path.append(_BRIDGE_DIR)
import tt_mcp  # noqa: E402

PATHS = ("/mcp", "/mcp/")
# /mcp 처리 스레드 상한. 처리 중인 /mcp 요청은 워커 스레드 하나를 쥔 채 REST(동기 라우트)를
# 재진입해 같은 기본 스레드풀(40)에서 또 하나를 쓴다 — 상한이 없으면 /mcp 동시 폭주가
# 풀을 다 잡아 REST·보드까지 멈출 수 있다. 8로 묶어 REST에 최소 32개를 남긴다.
MCP_CONCURRENCY = 8
_MCP_LIMITER = anyio.CapacityLimiter(MCP_CONCURRENCY)
_INTERNAL_HOST = b"tt-mcp.internal"


class _Resp:
    """Bridge._req가 쓰는 응답 면(status_code·json()·text)만 제공."""

    def __init__(self, status: int, body: bytes):
        self.status_code, self._body = status, body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self._body) if self._body else None


class InProcessHttp:
    """Bridge용 동기 HTTP 클라이언트 면 — 요청을 같은 ASGI 앱에 직접 넣는다.

    워커 스레드(run_in_threadpool)에서 호출되며 anyio.from_thread로 이벤트 루프에 넘긴다.
    """

    def __init__(self, app, agent: str):
        self.app, self.agent = app, agent

    def get(self, path, params=None):
        return self._call("GET", path, params=params)

    def post(self, path, json=None, params=None):
        return self._call("POST", path, params=params, payload=json)

    def patch(self, path, json=None, params=None):
        return self._call("PATCH", path, params=params, payload=json)

    def _call(self, method, path, params=None, payload=None):
        return anyio.from_thread.run(self._acall, method, path, params, payload)

    async def _acall(self, method, path, params, payload):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        headers = [(b"host", _INTERNAL_HOST), (b"content-length", str(len(body)).encode()),
                   (b"x-tt-via", b"mcp"), (b"x-tt-mcp-agent", self.agent.encode())]
        if payload is not None:
            headers.append((b"content-type", b"application/json"))
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": method, "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": urlencode(params or {}, doseq=True).encode(),
                 "headers": headers, "client": ("127.0.0.1", 0),
                 "server": (_INTERNAL_HOST.decode(), 80), "state": {}}
        sent_body = False
        status, chunks, done = None, [], anyio.Event()

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()  # 응답 완료 전엔 대기, 완료 뒤엔 연결 종료로 알린다
            return {"type": "http.disconnect"}

        async def send(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))
                if not msg.get("more_body"):
                    done.set()

        try:
            await self.app(scope, receive, send)
        except Exception as e:  # 처리기 예외 — ServerErrorMiddleware가 500을 보냈으면 그대로
            if status is None:
                return _Resp(500, ("internal error: %r" % e).encode())
        return _Resp(status or 500, b"".join(chunks))


def _authenticate(ctx, name: str, token: str):
    """(status, detail) 실패 또는 None 성공 — decisions._agent_auth 규약."""
    with ctx.con() as c:
        ag = c.execute("SELECT secret FROM agents WHERE name=?", (name,)).fetchone()
    sec = (ag["secret"] or "") if ag is not None else ""
    if not sec or not hmac.compare_digest(token.encode(), sec.encode()):
        return 403, "agent secret 불일치(미등록 또는 secret 없는 에이전트 포함)"
    return None


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_key(scheme: str, netloc: str):
    """(scheme, host, 유효 포트) — 형식 오류·비 http(s)·host 없음은 None."""
    scheme = (scheme or "").lower()
    if scheme not in _DEFAULT_PORTS or not netloc:
        return None
    try:
        u = urlsplit("%s://%s" % (scheme, netloc))
        port = u.port
    except ValueError:  # 포트 숫자 아님·범위 밖
        return None
    if not u.hostname or u.username is not None or u.path or u.query or u.fragment:
        return None
    return scheme, u.hostname.lower(), port if port is not None else _DEFAULT_PORTS[scheme]


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True  # 브라우저 밖 클라이언트(CLI·SDK)는 Origin을 보내지 않는다
    try:
        o = urlsplit(origin.strip())
    except ValueError:  # 형식 오류 authority(예: "http://[", "http://[broken]") — 500이 아니라 거부
        return False
    if o.path not in ("", "/") or o.query or o.fragment:
        return False
    got = _origin_key(o.scheme, o.netloc)
    want = _origin_key(request.url.scheme, request.headers.get("host") or "")
    return got is not None and got == want


def _protocol_version_ok(request: Request) -> bool:
    ver = request.headers.get("mcp-protocol-version")
    return ver is None or ver.strip() in tt_mcp.SUPPORTED_VERSIONS


def _is_client_response(m) -> bool:
    return isinstance(m, dict) and "method" not in m and ("result" in m or "error" in m)


def register(app: FastAPI) -> None:
    """/mcp 라우트 등록 — StaticFiles("/") 마운트보다 먼저 호출해야 한다."""

    async def mcp_endpoint(request: Request):
        if request.method != "POST":
            return Response(status_code=405, headers={"allow": "POST"})
        if not _origin_ok(request):
            return JSONResponse({"detail": "origin not allowed"}, status_code=403)
        name = (request.headers.get("x-tt-agent") or "").strip()
        auth = request.headers.get("authorization") or ""
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not name or not token:
            return JSONResponse({"detail": "X-TT-Agent + Authorization: Bearer <agent secret> 필요"},
                                status_code=401, headers={"www-authenticate": 'Bearer realm="tt-mcp"'})
        fail = await run_in_threadpool(_authenticate, request.app.state.ctx, name, token)
        if fail:
            return JSONResponse({"detail": fail[1]}, status_code=fail[0])
        if not _protocol_version_ok(request):  # 본문 읽기·도구 실행 전 — 쓰기 부작용 없음
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "unsupported MCP-Protocol-Version; supported: "
                + ", ".join(tt_mcp.SUPPORTED_VERSIONS)}}, status_code=400)

        try:
            raw = await request.body()
        except ClientDisconnect:  # 클라이언트가 본문 전송 중 끊음 — 처리할 메시지 없음
            return Response(status_code=400)
        try:
            msg = json.loads(raw)
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": "parse error"}}, status_code=400)
        batch = isinstance(msg, list)
        msgs = msg if batch else [msg]
        if batch and not msgs:
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32600, "message": "empty batch"}}, status_code=400)

        bridge = tt_mcp.Bridge(http=InProcessHttp(request.app, name), agent=name)

        def process():
            return [r for r in (None if _is_client_response(m) else bridge.handle(m) for m in msgs)
                    if r is not None]

        replies = await anyio.to_thread.run_sync(process, limiter=_MCP_LIMITER)
        if not replies:
            return Response(status_code=202)
        return JSONResponse(replies if batch else replies[0])

    for p in PATHS:
        app.add_api_route(p, mcp_endpoint, methods=["GET", "POST", "DELETE"], include_in_schema=False)
