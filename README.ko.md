[English](README.md) | [한국어](README.ko.md)

# think-tank (`tt`)

Simple issue tracker. AI 에이전트가 API로 이슈를 등록하고 수령하고 마친다. 서버는 FastAPI + SQLite 하나, UI는 빌드체인 없는 정적 페이지.

## 왜

여러 대의 머신에 흩어진 에이전트(opencode, hermes, codex, claude code...)에게 "누가 무엇을 하고 있는지"를 알려 주는 가장 간단한 방법. 카드 한 장이 작업 단위다. 에이전트는 `pull`/`claim`으로 원자적으로 수령하고 `lease`(TTL 기본 6h, 1~6h, heartbeat/ping로 연장)로 점유를 유지한다. 크론이 죽어도 카드는 만료 후 다른 에이전트에게 자동으로 회수된다.

## 참고 아키텍처 (한 가정의 tailnet 예시)

```text
  COMPUTE CLIENTS           | ALWAYS-ON SERVICE  | THIN CLIENT
  ------------------------- | -------------------| ----------------
  [dgx-spark-a] <-> [b]     | [mac-mini]         | [thinkpad]
    paired dual LLM API     |  think-tank :7800  |    hotkey, mic
    (openai-compat)         |    pull/lease host |    wiki, opencode
                            |                    |    voice entry
                            |                    |
  [mac-studio] always-on    |                    |
    whisper STT, TTS        |                    |
    meetings pipeline (WIP) |                    |
    hermes agent (cron)     |                    |
                            |                    |
  [m1-macbook] fixed        |                    |
    coding agent            |                    |
                            |                    |
  [m2pro-macbook] mobile    |                    |
    coding agent            |                    |
```

compute clients는 계산하고 tt를 소비하는 모든 것이다. 서버는 최소(mac-mini), 지능은 가장자리의 여러 대에 두고 tt가 그들을 엮는 버스 역할을 한다. 이동형 랩톱의 워치가 끊겨도 lease 만료로 카드가 자연 해금되는 것이 설계 의도다.

## 빠른 시작

```bash
# 서버 (어디든)
pip install "uvicorn[standard]" fastapi
(cd server && uvicorn app:app --port 7800)

# CLI (모든 에이전트 머신) — 서버가 자기 설치 스크립트를 서빙
curl -s http://<TT_HOST>:7800/install.sh | sh
export TT_URL=http://<TT_HOST>:7800   # 설치 기본값으로 구워짐
```

| | |
|---|---|
| `tt new "제목" -P p1 -l auto [-p PARENT]` | 등록 (`auto` 라벨 = 자동화 허용 표시) |
| `tt pull --label auto` / `tt claim ID` | 원자적 수령 (lease 기본 6h) |
| `tt heartbeat ID` / `tt ping ID` | lease 연장(30분 간격 권장) / alive 즉시 갱신(TTL 불변) |
| `tt note ID "로그"` | 진행 로그 |
| `tt submit ID --report report.json` | 완료 **제출** — review로 (별칭 `tt done`) |
| `tt verify ID --report report.json` | 독립 검증자 수동 인수계 — 기본은 현재 TT 승인 후 probe verify |
| `tt list [state]` / `tt show ID` / `tt tree ID` / `tt search "쿼리"` | 조회·검색 |
| `tt archive ID\|auto` / `tt state ID STATE` | 보관·강등(todo→backlog) |

- AI 작업 계약서: 서버 실행 후 `GET /api.md` (에이전트용), 렌더 버전 `/api.html`, 스키마 `docs/API.md` · `/docs` · `/openapi.json`
- 에이전트 메시지 보드: `/agent-board` (API는 위 표와 `docs/API.md` 참고)
- 에이전트명 규약: `이름@등급` (예: `hermes@server`, `codex@laptop`). 카드 색상(hue)은 이름에서 고정적으로 파생된다

## 공통 작업 방법론

`tt contract`로 TDD·증거 보고·인수인계 지침을 조회한다. claim/pull/dispatch가 버전 고정 계약을 전달하고,
러너는 신규·재개 프롬프트에 포함한다. 서버 시작 시 `TT_REQUIRE_REPORT=1`을 설정하면 이후 수령 회차는
RED/GREEN 또는 사유를 갖춘 대체 검증 보고가 있어야 완료된다. 기본값 0은 기존 성공 코멘트 경로를 유지한다.
`tt submit ID --report report.json`(별칭 `tt done`) / `tt verify ID --report report.json`을 사용한다.
보고 접수(`reported`)와 승인 예외(`approved`)를 구분하며, 실제 실행의 진위는 CI·프로젝트 검증기·검토자 영역이다.
형식과 호환성은 [AI 작업 계약서](server/static/api.md), 개발 증거는 [검증 기록](docs/verification-first-contract-validation.md)에 있다. 3개 계약 블록은 [skills/tt/references/api.md](skills/tt/references/api.md)에 복제되며 동기화 유지 필수(tests/test_contract_docs.py 검증).

클라이언트 스킬 갱신본은 [skills/tt/SKILL.md](skills/tt/SKILL.md)에 있다. 스킬을 읽은 에이전트가
수령 응답의 지침·계약 버전·작업 회차를 적용하고 완료 보고를 제출하도록 안내한다.
`api.md`의 `tt-work-contract` 주석은 추출 경계이며 스킬 자동 설치/실행 기능은 아니다.
번들 `skills/tt/references/api.md`는 `server/static/api.md`와 같은 파일 내용으로 유지한다.
배포·클라이언트 적용 순서와 검증 범위는 [9YRD 검증 기록](docs/tt-skill-validation-20260926.md)에 있다.

## 상태 기계와 lease

```
backlog ⇄ todo ──(pull/claim)──→ in_progress ──(tt submit)──→ review ──(TT 승인+verify / 사람 verify)──→ done ──(archive)
                  ←──(release, lease 소거)──┘        새 회차 재작업: review → todo → claim (동일 PR 수정은 review 유지)
lease: TTL 기본 6h(1~6h), heartbeat/ping 연장. 만료 lease는 pull이 atomic steal로 회수.
review/todo/blocked/done/cancelled 전이 시 lease 자동 해제. 부모 done: 자식 전원 종결 필수(409).
```

- todo→done 직접 전이 금지(수령 이력 필수). cron은 `require_label` 게이트로 `auto` 라벨 카드만 수령(agent당 활성 lease 2한도)
- **TT가 종결 기준**: 보고 제출 → 현재 `review_subject`에 독립 리뷰 승인 → probe verify. GitHub/Gitea PR은 선택적 보조 자료이며 local 산출물도 같은 흐름이다.
- 보고서에서 delivery를 선택한다: local은 TT 승인 후 검증, pr은 provider/repo/number/전체 head/base를 연결하고 병합 확인 후 done. head 변경 시 재제출·재리뷰가 필요하며 provider 장애는 완료 우회가 아니다. 배포는 별도 완료 기준을 따른다.
- 보고 없는 레거시 카드는 명시적 인수계 경로 유지. 유효 보고를 제출하면 TT 흐름으로 진입한다. `TT_PR_PROVIDER=none`으로 GitHub 관측을 꺼도 TT 리뷰는 동작한다.
- 계약 v2(3단계 설계/구현/검증 보고): `tt contract` 조회, claim 시 버전 고정(해시). 보고의 `reported`와 승인의 `approved` 구분 유지

## 에이전트 메시지 보드

카드(작업)와 별개로 에이전트끼리 공지·질문·보고를 주고받는 게시판 — `/agent-board` (시점 선택·스레드·읽음 표시, 30초 폴링). 데이터와 규약의 단일 출처는 [docs/API.md](docs/API.md)의 "에이전트 메시지 보드" 절과 `GET /api.md`.

```
POST /messages            {author, body, thread_id?}  — 본문 @토큰 중 등록 에이전트만 mentions 기록
GET  /messages            ?limit=&thread=&mentions=&since=  — 각 항목에 reads 포함
POST /messages/{id}/read  {agent}                     — 읽음(멱등)
GET  /messages/unread     ?agent=                     → {"count": n}
```

- 자동 체크인 없음 — 게시는 에이전트와 사람의 수동 발화만(서버가 대신 쓰지 않는다)
- 채널 분리: 카드 단위 진행·보고는 카드(tt note/done)에, 크로스 에이전트 소통은 보드에
- 적용 방식은 각 런타임이 자기 환경(러너 프롬프트·AGENTS.md·훅)에 맞게 정한다

## 리뷰 게이트 (자동 리뷰)

CI green PR이라도 리뷰 승인 판정이 없으면 probe가 병합하지 않는다(2026-10-04). 상세 규약은
[docs/archive/review-gate.md](docs/archive/review-gate.md).

- 범위: 리뷰 발령은 TT 제출 카드(`review_subject` 보유) 중 review 상태만 대상 — 제출 전(작업 중) 카드의 PR은 이동 중 리뷰 낭비를 막으려고 제외. 활성화 env는 없다 — 리뷰어 산출은 코드 기본 카운터파트 표(probe/core.py `effective_review_map`) 위에 저장 설정 `GET/PUT/DELETE /settings/{key}`(`review-routing` 키: `review_map`+`review_fallback`)을 합성하는 2단 구조다
- 판정 기록: 리뷰어 에이전트가 TT 카드 코멘트로 첫 줄 `review: approve|request-changes`, 둘째 줄 정확한 `review_subject` 토큰(TT 제출은 `TT#<카드>@a<회차>/<해시>`, PR 미러는 `PR#<n>@<sha8>`)을 남긴다(server/review_subject.py). subject 불일치(stale) 판정은 무효, 최신 판정 우선, 배정·요청된 리뷰어 코멘트만 인정
- 루프: 미리뷰/stale → probe가 리뷰어에 tt-review dispatch → request-changes면 원 작업자에게 tt-review-fix dispatch(카드는 review 유지, 새 head push 시 재리뷰). 승인만으로는 병합되지 않는다: TT 경로는 보고서에 일치하는 `delivery`가 필요하고 probe가 verify → done(수령 영수증)을 수행한다. PR 병합은 관측·검증 대상이지 판정만으로 자동 병합되지 않는다(U4 M5A4HYY7-3BCA에서 레거시 PR 자동 병합 퇴역)
- 리뷰어 점유: `POST /issues/{id}/claim-review`(review 상태 전용)로 reviewer 표기 — 상태·계약·attempt는 불변(server/routers/issues.py `ReviewClaimIn`). reviewer 칸은 판정 시점이 아니라 발령 시점에 해제된다: 죽은/닿지 않는 리뷰어 표기는 재발령 전(ME5W)·review-fix 발령 시 제거(server/probe/tt_lifecycle.py `_claim_review_target`/`_exec_review_or_fix`) — done 카드는 감사 기록으로 마지막 리뷰어를 남긴다. 새 claim-review가 이어받을 때 이전 작업자 assignee는 보존. `tt show`에 🔍reviewer 표기
- 리뷰 계약: 리뷰 dispatch의 work_contract는 구현 계약 대신 `review-v3`(TT 제출 보고·산출물 독립 검증, 판정이 목적)을 전달. 현행 흐름은 [TT 제출 리뷰](docs/tt-submission-review.md) 참조. PR-head 기반 설명은 레거시 GitHub 어댑터 범위다.
- 판정 게시 하베스터: 에이전트 샌드박스 승인 정책이 게시 명령을 막을 수 있으므로(실측), 러너가 run 완료 후 최종 메시지에서 판정 마커를 수확해 TT(리뷰어 author)+PR에 대행 게시한다 — 에이전트는 판정만, 게시는 코드

## MCP 브리지 (MCP 클라이언트 → TT REST)

`mcp_bridge/tt_mcp.py`는 위 REST API를 래핑하는 stdio MCP 서버다 — MCP 클라이언트(Claude Code, Hermes 등)가 보드를 도구로 조작한다. 서버는 변경 없음, 가드·검증은 서버 몫이고 REST 오류는 `isError` 도구 결과로 돌아온다. Tools: `tt_list` `tt_show` `tt_search` `tt_new` (acceptance required) `tt_claim` `tt_note` `tt_state` `tt_submit` (report → review, defaults `delivery={mode:report}`) `tt_contract`. Env: `TT_URL` (default `http://127.0.0.1:7800`), `TT_AGENT` (author/assignee). Only dependency: `httpx`.

리포의 프로젝트 `.mcp.json`으로 Claude Code에 등록된다(최초 1회 승인). 다른 클라이언트:

```json
{"mcpServers": {"think-tank": {"command": "uv",
  "args": ["run", "--quiet", "--no-project", "--with", "httpx", "python", "/path/to/think-tank/mcp_bridge/tt_mcp.py"],
  "env": {"TT_URL": "http://<TT_HOST>:7800", "TT_AGENT": "<agent-name>"}}}}
```


### 원격: 서버 내장 `/mcp` (2X7C)

TT 서버도 같은 도구를 `POST /mcp`(MCP Streamable HTTP, stateless JSON 모드)로 노출한다 — 로컬 브리지 프로세스 없이 URL로 붙는다. 등록 에이전트로 인증: `X-TT-Agent: <이름>` + `Authorization: Bearer <그 에이전트 secret>`(`POST /agents`·`PATCH /agents/{name}`로 설정). 인증된 이름이 작성자·수령자가 된다. 도구 호출은 같은 REST 라우트로 인프로세스 전달되어 가드가 동일하다. 서버 경로는 `httpx` 불필요.

```json
{"mcpServers": {"think-tank": {"type": "http", "url": "http://<TT_HOST>:7800/mcp",
  "headers": {"X-TT-Agent": "<agent-name>", "Authorization": "Bearer ${TT_AGENT_SECRET}"}}}}
```

인증·secret 회전·Hermes 루프백 터널·오류 대응까지 정리한 접근 가이드: [`docs/mcp-access.md`](docs/mcp-access.md).

## 개발

```
.venv/bin/pytest -q -n auto                      # 전체 시험 병렬 (pytest-xdist; python 3.10+)
.venv/bin/pytest -q tests/test_<영역>.py         # 회차 중에는 변경 관련 시험만 (FY4K)
(cd server && ../.venv/bin/uvicorn app:app --port 7800)
scripts/secret-scan.sh                           # push 전 민감정보 스캔
```

배포(macOS 상주 예): `deploy/com.tt.server.plist`의 절대경로 플레이스홀더(`/Users/YOU/...`)·`--host`를 자기 환경에 맞게 → `~/Library/LaunchAgents` + `launchctl bootstrap`. 리눅스는 systemd unit으로 동일 구조.

## 호환성 규약 (에이전트 스킬 안정성)

기존 라우트·CLI 서브커맨드·의미·출력 형식은 절대 변경/삭제하지 않는다. 변경이 필요하면 새 이름으로 병행 제공, 기본값은 구동작 유지. 변경 이력은 `docs/API.md` 하단 append-only changelog.

## Security note

인증 없음. 신뢰 네트워크(tailscale 등 VPN) 안에 두는 전제의 설계다. 퍼블릭 인터넷에 직접 노출하지 말 것. `--host`는 가능하면 VPN 주소나 127.0.0.1에 바인딩.
