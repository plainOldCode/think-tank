# TT claude 워커 어댑터 (QF89 P1 — M9FTYWMA-NEDZ)

claude 대화형 세션(tmux)을 TT dispatch 워커로 쓰되, **수신·완료를 화면이 아니라 claude 훅으로 판정**한다.
입력은 tmux를 유지한다(claude는 키 입력 없는 주입 경로가 문서상 없다 — QF89 §4.1).

```
tt-server ─POST /hook─▶ serve (launchd)  ── [job:<did>] 메시지 ──▶ tmux pane (claude)
                         ▲                                            │ 훅
                         └──────── state.json ◀── hook (settings.json) ┘
                                                  └─ progress running / finished / failed ─▶ tt-server
```

| 사건 | 판정 | TT 반영 |
|---|---|---|
| dispatch 수신 | Bearer ≠ secret → 401, secret 파일 없음 → 503(fail-closed) — 키 입력 전에 거절 | 서버 재시도 |
| dispatch 수신 | 사람 입력 중 → 503 `{"error":"human-in-control","until"}` | 서버가 `deferred`로 보류, `until` 뒤 재전달(실패 아님, 31RN) |
| dispatch 수신 | 훅상 작업 중·다른 job이 pane 예약 중 → 503 `claude busy` | 첫 전달이면 서버 재시도(backoff); 보류 행 재전달이면 5분 뒤로 보류 유지, 6회 초과 시 실패(JWM2) |
| dispatch 수신 | pane에서 claude가 실행 중이 아님(셸·다른 프로그램·pane 없음) → 503 `claude not running in pane`, 로그 `PANE-NOT-CLAUDE`. 키마다 직전에 다시 확인(P8BK) | 서버 재시도(backoff), 계속되면 실패로 표시 |
| 입력 후 `UserPromptSubmit`에 `[job:N]` | 진짜 수령 | `progress running` |
| 입력 후 수령 훅 없음 | 예약·사람 제어 재확인 후 Enter 1회 재전송 → 그래도 없으면 `ENTER-LOST` | `progress failed` + 수령 미확인 코멘트(도착했을 수 있으니 확인 뒤 재발령) |
| 수령 미확인 뒤 늦은 수령 훅 | 실제 수령 — session에 `+late`를 붙여 구분(서버는 dispatch·session마다 종료 보고를 한 번만 받는다) | `progress running` → `finished` |
| 수령 전 사람 입력 | 자동 키 입력 중단(`HUMAN-CANCEL`) | `progress failed` + 취소 코멘트 |
| 태그 없는 `UserPromptSubmit` | 사람 입력 | 자동 입력 정지 `TT_ADAPTER_HUMAN_HOLD_S`(기본 1800초) |
| 수령한 job 진행 중 태그 없는 `UserPromptSubmit`(작업 알림·사람 끼어들기) | 같은 턴 체인(`human:in-job:N`) — job 유지 | 자동 입력 정지는 같고, 다음 `Stop`이 그 job의 `finished`(P3R9) |
| `Stop` | 작업 완료 | `progress finished` + 마지막 응답 요약 |
| 도구 훅(`PostToolUse` 등) | 생존 신호 | 진행 중 job의 `progress running`(최대 `TT_ADAPTER_HEARTBEAT_S`=60초에 1회) |
| `Notification` | 선택 대기 | 상태 `waiting` 기록 |
| `PermissionRequest` | 진행 중 job의 권한 요청 | TT decision(allow/deny)을 올리고 답을 훅 출력으로 반영(아래 "권한 요청") |

훅은 `TMUX_PANE`이 대상 pane일 때만 동작한다. 같은 호스트의 다른 claude 세션에는 영향이 없다.

**백그라운드로 넘어간 세션(KGX3)**: pane의 대화를 백그라운드로 넘기면 키 입력은 계속 전달되지만 훅은
`TMUX_PANE` 없이 실행된다. 어댑터가 입력한 미수령 `[job:N]`으로 시작하는 프롬프트를 받은 세션만
`session_id`로 연결하고, 이후 그 세션의 훅을 pane의 훅처럼 처리한다. pane이 다시 프롬프트를 받으면 연결을 푼다.
- 연결은 다음 dispatch가 도착할 때 이뤄진다. 그 전의 백그라운드 훅(사람 입력 포함)은 무시로 집계된다.
- 작업 도중에 넘기면 진행 중이던 job의 `Stop`은 받지 못해 `busy`가 남는다 — pane에서 다시 입력하면 풀린다.

**권한 요청(PQP9)**: 진행 중인 job에서 claude가 권한을 물으면 decision을 올리고 답을 기다린다. 등급은 서버가
정한다(L0 정책, L1 hermes, L2 사람이 `tt decide`로 암구호와 함께). 기본값으로 진행하지 않는다.
- 권한 창은 기다리는 동안에도 떠 있다. 화면이나 원격 제어에서 먼저 답하면 그 답이 쓰이고 decision은 `withdrawn`이 된다.
- 허용은 훅 출력을 쓴 뒤 `applied`를 보고한다. 출력에 실패하면 철회한다. 거부는 그 도구가 실행되지 않은 채 턴이 끝나야 `applied`다.
- 아무것도 하지 않는 경우(평소 권한 창): job이 없음, 사람 입력 중, TT 오류, `AskUserQuestion`·`ExitPlanMode`,
  전체를 TT에 보일 수 없는 긴 요청(2000자 초과). `TT_ADAPTER_DECISION_WAIT_S`(기본 540초) 안에 답이 없으면 철회한다.
- 토큰·암호 형태의 값은 따옴표·이스케이프를 포함해 통째로 `***`로 가려 올린다. 헤더·쿠키·URL·`-u`의
  값에 공백이나 연산자가 있거나, 값이 어디서 끝나는지 확신할 수 없거나, 명령으로 실행될 수 있으면 올리지 않는다(로그 `decision-unsure`, 평소 권한 창). 알려진 형태만 찾으므로
  모든 비밀값을 막지는 못한다.
- 결말(`applied`·`withdraw`)은 서버가 확인할 때까지 상태 파일에 남겨 두고 이후 훅과 수신기가 30초 간격으로 다시 보낸다.
- pane과 별개로 연 원격 제어 세션(`claude remote-control`)은 TT가 지시를 넣는 세션이 아니므로 대상이 아니다.
- 훅 제한 시간은 600초여야 한다. 설치기를 다시 실행하면 기존 항목도 갱신된다.

## 설치 (워커 호스트)

```bash
adapters/claude/install.sh --target %4 --bind <워커 tailnet IP> --port 7797 \
  --tt http://<tt-server host>:7800 --agent claude-mbp \
  --replace <기존 수신기 launchd 라벨>
```

- 대상은 창 번호(`0:4`)가 아니라 **pane id(`%4`)** 로 준다. 창 번호는 창을 닫고 열면 바뀐다
  (2026-12-10 MBP: 창 재배치 후 `0:4`가 사라져 dispatch #1699가 계속 `relay-fail`).
- 수신 secret은 `~/.config/tt-claude-adapter/secret`(0600). 없으면 설치기가 만들고 TT 에이전트
  secret으로 등록한다(PATCH `/agents/<agent>`) — 서버가 dispatch에 같은 값을 Bearer로 싣는다.
  등록 표식(`secret.registered`)이 현재 값과 맞지 않으면 재실행 때 같은 값으로 다시 등록한다.
- 최초 입력(C-u·본문·Enter)과 Enter 재전송은 상태 잠금 안에서, 키마다 직전에 예약 소유·사람
  제어를 확인한다. 실제 claude 훅은 입력이 끝날 때까지 잠금에서 기다린다.
  상태 디렉터리 0700, 상태·로그 0600. 요청 Bearer는 저장하지 않는다.
- pane 예약: 바쁨 확인과 예약이 한 잠금 안에서 이뤄지고, 수령 훅·미제출 판정·만료
  (`TT_ADAPTER_RESERVE_S`, 기본 ack 대기×2+5초)까지 다른 dispatch는 503.
- settings.json은 백업(`settings.json.bak-tt-adapter-<ts>`) 후 기존 hooks를 보존하고 추가한다.
- **macOS / Linux (5JF5)**: 설치기가 `uname -s`로 고른다. macOS는 launchd `com.tt.claude-adapter`
  (`~/Library/LaunchAgents`), Linux는 systemd 사용자 유닛 `tt-claude-adapter.service`
  (`~/.config/systemd/user`, `Restart=always`, 로그는 macOS와 같은 `~/.local/state/tt-claude-adapter/`).
  `--replace`에는 각각 launchd 라벨 / systemd 유닛 이름을 준다 — 내린 기존 수신기의 되돌리는 명령을 출력한다.
  유닛 값의 `%`(pane id)는 `%%`로 기록된다. tmux 절대경로는 설치 시점 PATH에서 찾아
  `TT_ADAPTER_TMUX`로 싣고, PATH에 tmux가 없으면 설치를 멈춘다(어댑터 기본값도 PATH → Homebrew 순).
- `--human-hold SEC`: 사람 입력 뒤 자동 입력을 멈추는 시간(기본 1800초). 사람이 계속 대화하는 pane은
  짧게(예: 60) — claude가 작업 중이면 어차피 `busy`로 기다리므로 보류는 사람이 다음 입력을 칠 시간만 막으면 된다.
  값은 서비스 환경에 실리고 상태 config로 훅 프로세스에 전달된다.
- **poll 러너에서 바꿀 때**: 에이전트가 `receive_mode=poll`이면 서버는 webhook을 보내지 않는다.
  설치 뒤 `PATCH /agents/<agent>`로 `{"receive_mode":"hook","base_url":"http://<bind>:<port>/hook"}`
  — 기존 poll 러너 유닛은 `--replace`로 내린다(같은 secret 열을 어댑터가 덮어쓰므로 병행 불가).
  되돌리기: `PATCH {"receive_mode":"poll","runner_name":"<러너>","secret":<러너 secret>}`(poll은 runner_name 필수, pending inbox는 이 secret으로 인증), 러너 유닛 `enable --now`.
- claude는 실행 중에 바뀐 훅을 바로 쓰지 않을 수 있다 — `/hooks`에서 확인하거나 세션을 재시작한다.
  설치 후 `curl http://<bind>:<port>/health`의 `hooks_seen`이 0이면 훅이 아직 안 붙은 것이다.

## 원격 제어 세션 (6R78)

`claude remote-control`(`claude rc`)로 연 세션은 tmux 창의 세션과 별개다.

- TT 발령은 tmux 창으로만 간다. 원격 제어 세션이 작업 중이어도 발령을 미루지 않고 `/health`에 `active`로 보이기만 한다.
- TT 이름은 `claude-rc-<컴퓨터>`(예: `claude-rc-mbp`, `claude-rc-m2max`)로 tmux 세션(`claude-<컴퓨터>`)과 구분한다.
  같은 이름을 쓰면 구현한 쪽과 리뷰한 쪽이 구분되지 않는다.
- 이름은 시작할 때 준다: `TT_AGENT=claude-rc-mbp claude remote-control`. 셸 기본값(`.zshenv` 등)의 `TT_AGENT`가 있으면
  그 이름으로 기록되므로 반드시 덮어쓴다. 이미 실행 중인 세션에는 적용되지 않는다 — 다시 시작해야 한다.

## 관측

- 로그 `~/.local/state/tt-claude-adapter/adapter.log`: `relayed`, `hook … -> ack:N|finished:N|human`,
  `ENTER-RETRY`, `ENTER-LOST`, `HUMAN`, `busy`, `background-bound`, `hook-ignored`(세션·사유마다 `TT_ADAPTER_IGNORED_LOG_S`=600초에 1회).
- `/health`의 `pane_command`·`pane_ready`: `pane_ready`가 false면 발령이 거절된다. claude의 실행 이름이
  `claude`나 버전 번호가 아닌 설치(예: `node`)는 서비스 환경에 `TT_ADAPTER_PANE_COMMANDS=node`를 더한다.
  claude의 세션 목록 화면은 명령 이름이 같아 구분하지 못한다. `/background` 뒤 pane이 셸이면
  `claude attach <작업 id>`로 다시 연결한다.
- `/health`의 `ignored`와 `background_session`: 무시한 훅 수는 그 자체로 유실이 아니다. `ignored.sessions`에서 출처를 본다.
  세션마다 ID 앞 8자, 폴더 이름, 건수, 마지막 시각, 작업 중 여부(`active`)를 보인다(최근 20개, 대화 내용은 남기지 않음).
  - `remote-control`: 원격 제어 세션 — TT 발령이 가지 않으므로 정상.
  - `background`: 백그라운드 세션. 대상 창의 대화가 넘어간 것이면 다음 발령의 `[job:N]`으로 연결된다. 발령 뒤에도
    `last_hook_at`이 멈춘 채 이 건수가 늘면 유실을 의심한다.
  - `other`: 같은 호스트의 다른 claude 세션. `unknown`: 세션 파일이 없거나 형식이 다름.
  - 출처는 claude의 세션 파일(`~/.claude/sessions`, 공개 계약 아님)로 추정한 표시용 값이고, 훅을 받을지는 정하지 않는다.
- 성공 기준(카드): Enter 유실·미제출 재발 0(`ENTER-LOST` 0), hermes 릴레이 0.
