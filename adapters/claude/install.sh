#!/bin/bash
# TT claude 워커 어댑터 설치(macOS, 워커 호스트에서 실행) — M9FTYWMA-NEDZ
#
#   adapters/claude/install.sh --target %4 --bind <worker-ip> --port 7797 \
#       --tt http://<tt-server>:7800 [--agent claude-mbp] [--replace LABEL]
#
# 1) 어댑터를 ~/.local/share/tt-claude-adapter/ 로 복사
# 2) ~/.claude/settings.json 에 훅 등록(백업 후, 기존 hooks 보존·중복 등록 방지)
#    훅은 지정 pane(TMUX_PANE)에서만 동작 — 같은 호스트의 다른 claude 세션은 무동작.
# 3) 수신 secret(~/.config/tt-claude-adapter/secret, 0600) — 없으면 생성해 TT 에이전트에 등록
#    (PATCH /agents/<agent>). 값은 화면·argv에 나오지 않는다. 어댑터는 secret 없으면 모두 거절.
# 4) launchd com.tt.claude-adapter 등록(--replace로 기존 수신기 라벨을 내리고 대체)
set -euo pipefail
TARGET="" BIND="127.0.0.1" PORT=7797 TTURL="" AGENT="claude-mbp" REPLACE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --target) TARGET="$2"; shift 2;; --bind) BIND="$2"; shift 2;;
    --port) PORT="$2"; shift 2;; --tt) TTURL="$2"; shift 2;;
    --agent) AGENT="$2"; shift 2;; --replace) REPLACE="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[[ -n "$TARGET" && -n "$TTURL" ]] || { echo "usage: install.sh --target PANE --tt URL [...]" >&2; exit 2; }
SRC="$(cd "$(dirname "$0")" && pwd)/tt_claude_adapter.py"
DEST="$HOME/.local/share/tt-claude-adapter"
PY=/usr/bin/python3
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p "$DEST"
install -d -m 700 "$HOME/.local/state/tt-claude-adapter" "$HOME/.config/tt-claude-adapter"
cp "$SRC" "$DEST/tt_claude_adapter.py"

SECRET="$HOME/.config/tt-claude-adapter/secret"
"$PY" - "$SECRET" "$TTURL" "$AGENT" <<'EOF'
import json, os, secrets, sys, urllib.request
path, tt, agent = sys.argv[1:4]
if os.path.exists(path) and open(path).read().strip():
    os.chmod(path, 0o600)
    print("secret: 기존 파일 유지")
    sys.exit(0)
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
val = secrets.token_urlsafe(32)
os.write(fd, (val + "\n").encode()); os.close(fd)
req = urllib.request.Request("%s/agents/%s" % (tt.rstrip("/"), agent), method="PATCH",
                             data=json.dumps({"secret": val}).encode(),
                             headers={"content-type": "application/json"})
with urllib.request.urlopen(req, timeout=10) as r:
    print("secret: 생성·TT 등록 %s (HTTP %d)" % (agent, r.status))
EOF

SETTINGS="$HOME/.claude/settings.json"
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
    if any(h.get("command") == cmd for g in groups for h in g.get("hooks", [])):
        continue
    entry = {"hooks": [{"type": "command", "command": cmd, "timeout": 15}]}
    if ev in ("PostToolUse", "PermissionRequest"):
        entry["matcher"] = "*"
    groups.append(entry)
tmp = path + ".tmp"
json.dump(d, open(tmp, "w"), ensure_ascii=False, indent=2)
os.replace(tmp, path)
print("hooks registered:", ", ".join(sorted(hooks)))
EOF

LABEL=com.tt.claude-adapter
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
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
