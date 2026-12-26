#!/bin/bash
# TT claude 워커 어댑터 설치(macOS launchd·Linux systemd --user, 워커 호스트에서 실행) — M9FTYWMA-NEDZ, 5JF5
#
#   adapters/claude/install.sh --target %4 --bind <worker-ip> --port 7797 \
#       --tt http://<tt-server>:7800 [--agent claude-mbp] [--replace LABEL|UNIT] [--human-hold SEC]
#
# 1) 어댑터를 ~/.local/share/tt-claude-adapter/ 로 복사
# 2) ~/.claude/settings.json 에 훅 등록(백업 후, 기존 hooks 보존·중복 등록 방지)
#    훅은 지정 pane(TMUX_PANE)에서만 동작 — 같은 호스트의 다른 claude 세션은 무동작.
# 3) 수신 secret(~/.config/tt-claude-adapter/secret, 0600) — 없으면 생성, TT 에이전트 등록
#    (PATCH /agents/<agent>)이 끝나지 않았으면 같은 값으로 재등록. 값은 화면·argv에 나오지 않는다.
#    어댑터는 secret 없으면 모두 거절.
# 4) macOS: launchd com.tt.claude-adapter / Linux: systemd --user tt-claude-adapter.service 등록
#    (--replace로 기존 수신기 — launchd 라벨 또는 systemd 유닛 — 을 내리고 대체)
#    tmux 경로는 설치 시점 PATH에서 찾아 서비스 환경(TT_ADAPTER_TMUX)에 싣는다.
set -euo pipefail
TARGET="" BIND="127.0.0.1" PORT=7797 TTURL="" AGENT="claude-mbp" REPLACE="" HOLD=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --target) TARGET="$2"; shift 2;; --bind) BIND="$2"; shift 2;;
    --port) PORT="$2"; shift 2;; --tt) TTURL="$2"; shift 2;;
    --agent) AGENT="$2"; shift 2;; --replace) REPLACE="$2"; shift 2;;
    --human-hold) HOLD="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[[ -n "$TARGET" && -n "$TTURL" ]] || { echo "usage: install.sh --target PANE --tt URL [...]" >&2; exit 2; }
[[ -z "$HOLD" || "$HOLD" =~ ^[0-9]+$ ]] || { echo "--human-hold: 초 단위 정수" >&2; exit 2; }
SRC="$(cd "$(dirname "$0")" && pwd)/tt_claude_adapter.py"
DEST="$HOME/.local/share/tt-claude-adapter"
PY=/usr/bin/python3
TS=$(date +%Y%m%d-%H%M%S)
OS=$(uname -s)
# 5JF5: 서비스 환경은 로그인 PATH가 아니다 — tmux 절대경로를 찾아 넘긴다(Homebrew 고정 아님)
TMUXBIN=$(command -v tmux || true)
[[ -n "$TMUXBIN" ]] || { echo "tmux not found on PATH — install tmux first" >&2; exit 1; }
mkdir -p "$DEST"
install -d -m 700 "$HOME/.local/state/tt-claude-adapter" "$HOME/.config/tt-claude-adapter"
cp "$SRC" "$DEST/tt_claude_adapter.py"

SECRET="$HOME/.config/tt-claude-adapter/secret"
# 값 유지·미완료 등록 재시도(등록 실패면 설치 중단 — 다시 실행하면 같은 값으로 재등록)
"$PY" "$DEST/tt_claude_adapter.py" register-secret "$SECRET" "$TTURL" "$AGENT" || exit 1

SETTINGS="$HOME/.claude/settings.json"
mkdir -p "$HOME/.claude"
[[ -f "$SETTINGS" ]] && cp "$SETTINGS" "$SETTINGS.bak-tt-adapter-$TS"
"$PY" - "$SETTINGS" "$PY $DEST/tt_claude_adapter.py hook" <<'EOF'
import json, os, sys
path, cmd = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(path))
except (OSError, ValueError):
    d = {}
hooks = d.setdefault("hooks", {})
for ev in ("UserPromptSubmit", "Stop", "Notification", "PermissionRequest",
           "PostToolUse", "PreCompact"):
    groups = hooks.setdefault(ev, [])
    # PermissionRequest는 TT decision의 답을 기다린다(PQP9) — 어댑터 대기(540초)보다 길게
    tmo = 600 if ev == "PermissionRequest" else 15
    mine = [h for g in groups for h in g.get("hooks", []) if h.get("command") == cmd]
    if mine:
        for h in mine:
            h["timeout"] = tmo
        continue
    entry = {"hooks": [{"type": "command", "command": cmd, "timeout": tmo}]}
    if ev in ("PostToolUse", "PermissionRequest"):
        entry["matcher"] = "*"
    groups.append(entry)
tmp = path + ".tmp"
json.dump(d, open(tmp, "w"), ensure_ascii=False, indent=2)
os.replace(tmp, path)
print("hooks registered:", ", ".join(sorted(hooks)))
EOF

if [[ "$OS" == Linux ]]; then
  UNIT=tt-claude-adapter.service
  UDIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  mkdir -p "$UDIR"
  # systemd는 값의 %를 지정자로 읽는다 — pane id(%1)는 %%로
  esc() { printf '%s' "${1//%/%%}"; }
  {
    echo "[Unit]"
    echo "Description=TT claude worker adapter ($AGENT -> tmux $(esc "$TARGET"))"
    echo "After=network-online.target"
    echo
    echo "[Service]"
    echo "ExecStart=$PY $DEST/tt_claude_adapter.py serve"
    echo "Environment=TT_URL=$TTURL"
    echo "Environment=TT_ADAPTER_TARGET=$(esc "$TARGET")"
    echo "Environment=TT_ADAPTER_BIND=$BIND"
    echo "Environment=TT_ADAPTER_PORT=$PORT"
    echo "Environment=TT_ADAPTER_AGENT=$AGENT"
    echo "Environment=TT_ADAPTER_SECRET_FILE=$SECRET"
    echo "Environment=TT_ADAPTER_TMUX=$TMUXBIN"
    [[ -n "$HOLD" ]] && echo "Environment=TT_ADAPTER_HUMAN_HOLD_S=$HOLD"
    echo "Restart=always"
    echo "RestartSec=5"
    echo "StandardOutput=append:$HOME/.local/state/tt-claude-adapter/stdout"
    echo "StandardError=append:$HOME/.local/state/tt-claude-adapter/stderr"
    echo
    echo "[Install]"
    echo "WantedBy=default.target"
  } > "$UDIR/$UNIT"
  systemctl --user daemon-reload
  if [[ -n "$REPLACE" ]]; then
    systemctl --user disable --now "$REPLACE" || true
    echo "replaced: $REPLACE (유닛 파일 보존 — 되돌리기: systemctl --user enable --now $REPLACE)"
  fi
  systemctl --user enable "$UNIT"
  systemctl --user restart "$UNIT"
  for _ in $(seq 1 20); do curl -sf -m 2 "http://$BIND:$PORT/health" && echo && exit 0; sleep 0.5; done
  echo "adapter did not answer on $BIND:$PORT (journalctl --user -u $UNIT)" >&2; exit 1
fi

LABEL=com.tt.claude-adapter
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$DEST/tt_claude_adapter.py</string><string>serve</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>TT_URL</key><string>$TTURL</string>
    <key>TT_ADAPTER_TARGET</key><string>$TARGET</string>
    <key>TT_ADAPTER_BIND</key><string>$BIND</string>
    <key>TT_ADAPTER_PORT</key><string>$PORT</string>
    <key>TT_ADAPTER_AGENT</key><string>$AGENT</string>
    <key>TT_ADAPTER_SECRET_FILE</key><string>$SECRET</string>
    <key>TT_ADAPTER_TMUX</key><string>$TMUXBIN</string>
$([[ -n "$HOLD" ]] && echo "    <key>TT_ADAPTER_HUMAN_HOLD_S</key><string>$HOLD</string>")
  </dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/.local/state/tt-claude-adapter/stdout</string>
  <key>StandardErrorPath</key><string>$HOME/.local/state/tt-claude-adapter/stderr</string>
</dict></plist>
EOF
plutil -lint "$PLIST" >/dev/null
U="gui/$(id -u)"
if [[ -n "$REPLACE" ]] && launchctl print "$U/$REPLACE" >/dev/null 2>&1; then
  launchctl bootout "$U/$REPLACE" || true
  echo "replaced: $REPLACE (plist 보존 — 되돌리기: launchctl bootstrap $U ~/Library/LaunchAgents/$REPLACE.plist)"
fi
launchctl bootout "$U/$LABEL" 2>/dev/null || true
for _ in $(seq 1 20); do launchctl print "$U/$LABEL" >/dev/null 2>&1 || break; sleep 0.5; done
launchctl bootstrap "$U" "$PLIST"
for _ in $(seq 1 20); do curl -sf -m 2 "http://$BIND:$PORT/health" && echo && exit 0; sleep 0.5; done
echo "adapter did not answer on $BIND:$PORT" >&2; exit 1
