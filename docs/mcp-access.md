# MCP 접근 가이드 — 에이전트가 TT 보드를 MCP 도구로 조작하기

TT 서버는 MCP 클라이언트가 보드를 도구로 다룰 수 있게 두 경로를 제공한다. 둘은 **같은 도구 9종**
(`mcp_bridge/tt_mcp.py` `TOOLS` 단일 소스)을 노출한다.

- **서버 내장 `POST /mcp`** (MCP Streamable HTTP) — 원격 클라이언트가 URL 하나로 붙는다. 권장.
- **stdio 브리지** `mcp_bridge/tt_mcp.py` — 클라이언트가 로컬 프로세스로 띄운다. 인증 없음(네트워크 trusted 가정).

## 1. 도구 9종

| 도구 | 필수 인자 | 선택 인자 |
|---|---|---|
| `tt_list` | – | `state` `label` `assignee` `limit` `offset` |
| `tt_show` | `id` | – |
| `tt_search` | `query` | `limit` |
| `tt_new` | `title` `acceptance` | `body` `parent_id` `priority` `labels` `state` |
| `tt_claim` | `id` | `hours` |
| `tt_note` | `id` `body` | – |
| `tt_state` | `id` `state` | – |
| `tt_submit` | `id` `report` | – |
| `tt_contract` | – | – |

정의·인자 검사·오류 매핑은 `mcp_bridge/tt_mcp.py` 한 곳에 있고 서버 `/mcp`가 그대로 재사용한다.

## 2. 서버 내장 `/mcp` — MCP Streamable HTTP

- URL: `POST http://<TT_HOST>:7800/mcp` (`/mcp/` 동일).
  MagicDNS 도메인 권장: `http://<magicdns>.<tailnet>.ts.net:7800/mcp` (docs/network-address-policy.md — 레포 문서에 운영 주소는 적지 않는다).
- 전송: Streamable HTTP, **stateless JSON 모드**. 세션 없음(`Mcp-Session-Id` 미발급), 서버발 SSE 스트림 없음.
- 요청 헤더: `Content-Type: application/json`, `Accept: application/json, text/event-stream`.
  - `MCP-Protocol-Version`은 선택. 있으면 지원 버전(`2025-06-18`·`2025-03-26`·`2024-11-05`)이어야 하고
    미지원·무효(빈 값 포함)는 도구 실행 전 400(`-32600`). 없으면 스펙대로 `2025-03-26` 가정.
  - `Origin`이 있으면 요청 자신의 origin(scheme+host+port)과 같을 때만 허용, 아니면 403. 브라우저가 아닌 클라이언트는 생략.
- 응답: 요청이 있으면 200 `application/json`(요청이 배열이면 배열), 알림·클라이언트 응답만이면 202 빈 본문, JSON 파싱 실패 400(`-32700`).
  GET·DELETE는 405.

### 인증 — 등록 에이전트의 secret

```
X-TT-Agent: <등록된 에이전트 이름>
Authorization: Bearer <그 에이전트의 secret>
```

- 헤더 누락 → **401**, 미등록·secret 없음·불일치 → **403**.
- 인증된 이름이 작성자·수령자(`Bridge.agent`)가 된다 — 클라이언트가 author를 바꿀 수 없다(decisions와 같은 규약, `server/routers/decisions.py` `_agent_auth`).
- secret 발급·회전: `GET /agents`(CLI `tt agents`)로 등록 상태를 확인하고 `PATCH /agents/{name}`으로 설정한다.
  새 에이전트는 `tt agent add NAME URL [secret]`(CLI) 또는 `POST /agents`.

```bash
NEW=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')
curl -s -X PATCH "http://<TT_HOST>:7800/agents/<name>" \
  -H 'content-type: application/json' -d "{\"secret\": \"$NEW\"}"
```

값은 클라이언트 환경변수(`${TT_AGENT_SECRET}` 등)로만 참조하고 레포·명령줄 리터럴에 남기지 않는다.

### 최소 핸드셰이크 (curl)

```bash
H=(-H 'content-type: application/json' -H 'accept: application/json, text/event-stream'
   -H 'X-TT-Agent: <name>' -H "Authorization: Bearer $TT_AGENT_SECRET")

curl -s http://<TT_HOST>:7800/mcp "${H[@]}" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"<client>","version":"0.1"}}}'
# → {"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{"listChanged":false}},
#              "serverInfo":{"name":"think-tank","version":"0.1.0"}, ...}}

curl -s http://<TT_HOST>:7800/mcp "${H[@]}" -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
curl -s http://<TT_HOST>:7800/mcp "${H[@]}" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"tt_show","arguments":{"id":"<CARD>"}}}'
```

stateless라 매 요청에 인증 헤더를 붙인다. `notifications/initialized` 알림은 202 빈 본문이며 보내도 무해하다.

## 3. 클라이언트 설정

### Hermes (`mcp_servers`)

```yaml
mcp_servers:
  think-tank:
    url: http://127.0.0.1:7780/mcp
    headers:
      X-TT-Agent: <name>
      Authorization: Bearer ${TT_MCP_SECRET}
```

- Hermes는 원격 평문 `http://`를 거부한다(https 또는 loopback만 허용) — tailnet 내부라도 마찬가지.
  VPN 안에서 쓰려면 **루프백 포워더**를 둔다: `127.0.0.1:7780 → <TT_HOST>:7800`을 상주 프로세스(tmux 세션 등)로 띄우고 위처럼 루프백 URL을 등록한다.
- secret은 `~/.hermes/.env`에 `TT_MCP_SECRET=<값>`으로 두고 `${TT_MCP_SECRET}`으로 참조한다.
- 도구는 `mcp__think_tank__<도구>`로 등록된다(예: `mcp__think_tank__tt_show`).
- 서버·터널이 죽으면 도구 호출이 실패한다 — 터널 워치독(10분 주기 크론 등)을 두는 게 좋다.

### Claude Code / 일반 MCP HTTP 클라이언트

```json
{"mcpServers": {"think-tank": {"type": "http", "url": "http://<TT_HOST>:7800/mcp",
  "headers": {"X-TT-Agent": "<name>", "Authorization": "Bearer ${TT_AGENT_SECRET}"}}}}
```

### stdio 브리지 (대안 — 인증 없음)

```json
{"mcpServers": {"think-tank": {"command": "uv",
  "args": ["run", "--quiet", "--no-project", "--with", "httpx", "python", "/path/to/think-tank/mcp_bridge/tt_mcp.py"],
  "env": {"TT_URL": "http://<TT_HOST>:7800", "TT_AGENT": "<name>"}}}}
```

## 4. 오류 대응

- **401** → `X-TT-Agent`·`Authorization` 헤더 누락.
- **403** `agent secret 불일치` → 미등록 이름·secret 없음·값 불일치(회전 후 옛 값 포함).
- **400 `-32600`** → `MCP-Protocol-Version`이 지원 버전이 아님(빈 값 포함).
- **400 `-32700`** → JSON 파싱 실패(본문 1건 또는 배열).
- **405** → GET/DELETE는 스트림·세션 미지원.
- **403 (Origin)** → 브라우저가 아닌 클라이언트는 Origin 헤더를 뺀다.
- 도구 오류는 JSON-RPC 오류가 아니라 `isError` 도구 결과로 돌아온다(REST 오류 문구 그대로).

## 5. 관련 파일

- `server/mcp_http.py` — `POST /mcp` 구현·인증·전송 규칙
- `mcp_bridge/tt_mcp.py` — `TOOLS` 단일 소스(도구 정의·인자 검사)
- `tests/test_mcp_http.py` — 인증·전송·도구 동등·무회귀 시험
- `docs/API.md` `POST /mcp` 행, README "Remote: `/mcp` on the server (2X7C)"
