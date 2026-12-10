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
| dispatch 수신 | 사람 입력 중(human-in-control) → 503, 훅상 작업 중·다른 job이 pane 예약 중 → 503 | 서버 재시도 |
| 입력 후 `UserPromptSubmit`에 `[job:N]` | 진짜 수령 | `progress running` |
| 입력 후 수령 훅 없음 | 예약·사람 제어 재확인 후 Enter 1회 재전송 → 그래도 없으면 `ENTER-LOST` | `progress failed` + 미제출 코멘트 |
| 수령 전 사람 입력 | 자동 키 입력 중단(`HUMAN-CANCEL`) | `progress failed` + 취소 코멘트 |
| 태그 없는 `UserPromptSubmit` | 사람 입력 | 자동 입력 정지 `TT_ADAPTER_HUMAN_HOLD_S`(기본 1800초) |
| `Stop` | 작업 완료 | `progress finished` + 마지막 응답 요약 |
| 도구 훅(`PostToolUse` 등) | 생존 신호 | 진행 중 job의 `progress running`(최대 `TT_ADAPTER_HEARTBEAT_S`=60초에 1회) |
| `Notification` | 선택 대기 | 상태 `waiting` 기록 |
| `PermissionRequest` | 권한 요청 | 작업(job) 중이면 TT decision(`kind=permission`, allow/deny)을 올리고 답을 기다려 훅 출력으로 허용·거부를 반영한 뒤 `applied` 보고(DSZA). 등급은 서버가 정한다 — L0 정책은 즉시, L1은 hermes, L2(기본·파괴적 표현)는 사람이 `tt decide ID XID allow|deny` + 암구호. 사람 입력 중이거나 `TT_ADAPTER_DECISION_WAIT_S`(기본 540s, 훅 timeout 600s) 안에 답이 없거나 TT 오류면 아무것도 출력하지 않아 평소 권한 프롬프트가 뜬다(기본값 진행 없음) |

훅은 `TMUX_PANE`이 대상 pane일 때만 동작한다. 같은 호스트의 다른 claude 세션에는 영향이 없다.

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
- claude는 실행 중에 바뀐 훅을 바로 쓰지 않을 수 있다 — `/hooks`에서 확인하거나 세션을 재시작한다.
  설치 후 `curl http://<bind>:<port>/health`의 `hooks_seen`이 0이면 훅이 아직 안 붙은 것이다.

## 관측

- 로그 `~/.local/state/tt-claude-adapter/adapter.log`: `relayed`, `hook … -> ack:N|finished:N|human`,
  `ENTER-RETRY`, `ENTER-LOST`, `HUMAN`, `busy`.
- 성공 기준(카드): Enter 유실·미제출 재발 0(`ENTER-LOST` 0), hermes 릴레이 0.
