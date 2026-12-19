#!/usr/bin/env python3
"""think-tank MCP 브리지 (MA5TTVK4-C4YH) — stdio MCP 서버가 TT REST API를 래핑한다.

서버(:7800)는 건드리지 않는다. MCP 클라이언트(Claude Code·Hermes 등)가 이 프로세스를
stdio로 띄우면, 도구 호출은 TT_URL의 REST 엔드포인트(docs/API.md)로 그대로 전달된다.
권한·상태 가드·검증은 전부 서버 몫이다 — 브리지는 오류를 isError 결과로 돌려줄 뿐이다.

전송: 줄 단위 JSON-RPC 2.0(stdin/stdout). stdout에는 프로토콜 메시지만 쓰고, 로그는 stderr.
환경: TT_URL(기본 http://127.0.0.1:7800 — 설치본에 실 주소 금지), TT_AGENT(작성자/수령자 이름).
의존성: httpx(서버와 동일 venv). 공식 MCP SDK 불필요.
"""
import json
import os
import sys

try:
    import httpx
except ImportError:  # 서버 /mcp(2X7C)는 인프로세스 클라이언트를 주입 — 서버 venv에 httpx 불필요
    httpx = None
_HTTP_ERRORS = (httpx.HTTPError,) if httpx else ()

SERVER_NAME = "think-tank"
SERVER_VERSION = "0.1.0"
# 최신 우선. 클라이언트가 이 중 하나를 요청하면 그대로 회신, 아니면 최신으로 협상.
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
CLOSED_STATES = ("done", "cancelled")
SUMMARY_FIELDS = ("id", "title", "state", "priority", "labels", "assignee", "parent_id",
                  "updated_at", "verification_status")


def default_url() -> str:
    return os.environ.get("TT_URL") or "http://127.0.0.1:7800"


def default_agent() -> str:
    return os.environ.get("TT_AGENT") or "mcp@%s" % os.uname().nodename.split(".")[0]


def _obj(props: dict, required=()):
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


_S = {"type": "string"}
# review/done은 tt_submit 전용 — 보고 없는 상태 전이 금지 (api.md: bare PATCH state=review is NOT a submit)
_STATE_TARGETS = ("backlog", "todo", "in_progress", "cancelled")
_ID = {"type": "string", "description": "카드 ID (예: MA5TTVK4-C4YH)"}

TOOLS = [
    {"name": "tt_list", "description": "TT 카드 목록(요약 필드, 최신 생성순). state 생략 시 done/cancelled "
     "제외 — limit/offset은 열린 카드 기준. state 지정 시 해당 상태만.",
     "inputSchema": _obj({"state": {"type": "string", "enum": [
         "backlog", "todo", "in_progress", "blocked", "review", "done", "cancelled"]},
         "label": _S, "assignee": _S,
         "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
         "offset": {"type": "integer", "minimum": 0, "default": 0}})},
    {"name": "tt_show", "description": "카드 상세 — 본문·acceptance·brief·코멘트·review_subject 포함.",
     "inputSchema": _obj({"id": _ID}, ["id"])},
    {"name": "tt_search", "description": "제목+본문 검색(요약 필드).",
     "inputSchema": _obj({"query": _S, "limit": {"type": "integer", "minimum": 1,
                                                 "maximum": 500, "default": 50}}, ["query"])},
    {"name": "tt_new", "description": "카드 생성. acceptance(기계 판독 완료 기준) 필수.",
     "inputSchema": _obj({"title": _S, "acceptance": _S, "body": _S, "parent_id": _S,
                          "priority": {"type": "integer", "minimum": 1, "maximum": 4},
                          "labels": {"type": "array", "items": _S},
                          "state": {"type": "string", "enum": ["todo", "backlog"]}},
                         ["title", "acceptance"])},
    {"name": "tt_claim", "description": "todo 카드를 TT_AGENT 이름으로 수령(in_progress + lease).",
     "inputSchema": _obj({"id": _ID, "hours": {"type": "integer", "minimum": 1, "maximum": 6}},
                         ["id"])},
    {"name": "tt_note", "description": "카드에 진행 로그 코멘트(작성자=TT_AGENT).",
     "inputSchema": _obj({"id": _ID, "body": _S}, ["id", "body"])},
    {"name": "tt_state", "description": "상태 전이(서버 상태 가드 적용). review/done 진입은 보고가 저장되는 "
     "tt_submit으로만(맨 PATCH state=review는 제출이 아니다). blocked는 tt CLI의 tt block 사용.",
     "inputSchema": _obj({"id": _ID, "state": {"type": "string", "enum": list(_STATE_TARGETS)}},
                         ["id", "state"])},
    {"name": "tt_submit", "description": "완료 보고 제출(tt submit --report와 동일: PATCH state=done + "
     "completion_report). delivery 미지정 시 {mode:report}. 결과 카드의 review_subject를 확인할 것.",
     "inputSchema": _obj({"id": _ID, "report": {"type": "object",
                                                 "description": "작업 계약 형식의 completion_report"}},
                         ["id", "report"])},
    {"name": "tt_contract", "description": "현재 작업 계약(공통 방법론) 조회.",
     "inputSchema": _obj({})},
]
_TOOL_NAMES = {t["name"] for t in TOOLS}


class ToolError(Exception):
    pass


class Bridge:
    """MCP 메서드 처리기. http는 base_url이 TT_URL인 httpx.Client(테스트는 TestClient 주입)."""

    def __init__(self, http=None, agent=None):
        if http is None and httpx is None:
            raise RuntimeError("stdio 브리지는 httpx가 필요하다 (uv run --with httpx …)")
        self.http = http or httpx.Client(base_url=default_url(), timeout=30)
        self.agent = agent or default_agent()

    LIST_PAGE = 500  # 열린 카드 수집 시 REST 페이지 크기(서버 상한 1000 이하)

    # ── REST ──
    def _req(self, method, path, **kw):
        try:
            r = getattr(self.http, method)(path, **kw)
        except _HTTP_ERRORS as e:
            raise ToolError("TT 연결 실패: %s" % e)
        if r.status_code >= 400:
            raise ToolError("TT %d %s %s: %s" % (r.status_code, method.upper(), path, r.text[:2000]))
        return r.json()

    @staticmethod
    def _summary(rows):
        return [{k: row.get(k) for k in SUMMARY_FIELDS if k in row} for row in rows]

    # ── 도구 ──
    def tool_tt_list(self, state=None, label=None, assignee=None, limit=100, offset=0):
        base = {k: v for k, v in (("label", label), ("assignee", assignee)) if v}
        if state:
            return self._summary(self._req("get", "/issues", params={
                **base, "state": state, "limit": limit, "offset": offset}))
        # state 생략 = 열린 카드만. REST는 created_at DESC LIMIT을 먼저 걸므로 받은 페이지를
        # 거르면 최근 종료 카드가 페이지를 채울 때 이전 열린 카드가 사라진다(C4YH 리뷰 a2).
        # → 페이지를 넘겨 가며 종료 제외 후 offset/limit을 열린 카드 기준으로 적용한다.
        out, skip, page_off = [], max(0, offset), 0
        while len(out) < limit:
            page = self._req("get", "/issues", params={
                **base, "limit": self.LIST_PAGE, "offset": page_off})
            for r in page:
                if r.get("state") in CLOSED_STATES:
                    continue
                if skip:
                    skip -= 1
                    continue
                out.append(r)
                if len(out) >= limit:
                    break
            if len(page) < self.LIST_PAGE:
                break
            page_off += len(page)
        return self._summary(out)

    def tool_tt_show(self, id):
        return self._req("get", "/issues/%s" % id)

    def tool_tt_search(self, query, limit=50):
        return self._summary(self._req("get", "/issues", params={"q": query, "limit": limit}))

    def tool_tt_new(self, title, acceptance, **kw):
        if not str(acceptance).strip():
            raise ToolError("acceptance는 비어 있을 수 없다")
        return self._req("post", "/issues", json={"title": title, "acceptance": acceptance, **kw})

    def tool_tt_claim(self, id, hours=None):
        payload = {"agent": self.agent}
        if hours:
            payload["hours"] = hours
        return self._req("post", "/issues/%s/claim" % id, json=payload)

    def tool_tt_note(self, id, body):
        return self._req("post", "/issues/%s/comments" % id, json={"author": self.agent, "body": body})

    def tool_tt_state(self, id, state):
        if state not in _STATE_TARGETS:
            raise ToolError("state=%s 불가 — review/done은 tt_submit(보고 포함)으로, blocked는 tt block으로" % state)
        return self._req("patch", "/issues/%s" % id, json={"state": state})

    def tool_tt_submit(self, id, report):
        report = dict(report)
        report.setdefault("delivery", {"mode": "report"})
        return self._req("patch", "/issues/%s" % id,
                         json={"state": "done", "completion_report": report})

    def tool_tt_contract(self):
        return self._req("get", "/work-contract")

    # ── JSON-RPC ──
    def _call_tool(self, params):
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in _TOOL_NAMES:
            raise _RpcError(-32602, "unknown tool: %s" % name)
        schema = next(t["inputSchema"] for t in TOOLS if t["name"] == name)
        missing = [k for k in schema["required"] if k not in args]
        unknown = [k for k in args if k not in schema["properties"]]
        try:
            if missing or unknown:
                raise ToolError("인자 오류 — 누락: %s, 알 수 없음: %s" % (missing, unknown))
            out = getattr(self, "tool_" + name)(**args)
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}],
                "isError": False}

    def handle(self, msg):
        """메시지 1건 처리. 알림(id 없음)은 None."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        is_note = "id" not in msg
        try:
            if method == "initialize":
                want = params.get("protocolVersion")
                result = {
                    "protocolVersion": want if want in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": "think-tank(TT) 이슈 보드 도구. 카드 생성은 acceptance 필수, "
                                    "완료는 tt_submit(작업 계약 형식 보고) → review.",
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call_tool(params)
            elif method.startswith("notifications/"):
                return None
            else:
                raise _RpcError(-32601, "method not found: %s" % method)
        except _RpcError as e:
            return None if is_note else _err(mid, e.code, e.message)
        except Exception as e:  # 처리기 버그 — 프로세스는 살린다
            print("tt-mcp: internal error: %r" % e, file=sys.stderr)
            return None if is_note else _err(mid, -32603, "internal error: %s" % e)
        return None if is_note else {"jsonrpc": "2.0", "id": mid, "result": result}


class _RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def serve(stdin=None, stdout=None, bridge=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    bridge = bridge or Bridge()
    print("tt-mcp: serving %s as %s" % (default_url(), bridge.agent), file=sys.stderr)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = _err(None, -32700, "parse error")
        else:
            if isinstance(msg, list):  # 배치(2025-03-26) — 응답도 배열
                replies = [r for r in (bridge.handle(m) for m in msg) if r is not None]
                reply = replies or None
            else:
                reply = bridge.handle(msg)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve()
