#!/usr/bin/env python3
"""러너 호스트의 에이전트 훅 등록 (M9FTYX0H-KQJR).

codex(~/.codex/hooks.json)·claude(~/.claude/settings.json)에 tt-agent-hook.py를
PreToolUse/PostToolUse/UserPromptSubmit/Stop 훅으로 병합 등록한다. 백업 후 원자 교체,
기존 훅 보존, 중복 등록 없음. 훅은 TT_AGENT_HB_FILE(러너가 넣는 env)이 없으면 무동작이라
러너 밖 대화형 세션에는 영향이 없다.

codex는 새 훅을 사람이 신뢰해야 실행한다(config.toml의 hook trusted_hash) — 등록 후
codex TUI에서 /hooks로 검토·신뢰할 것. 신뢰 전에는 훅이 돌지 않고 러너는 기존 pane 무음
판정을 그대로 쓴다(안전한 기본값). 신뢰를 자동화하거나 우회 플래그를 쓰지 않는다.

  python3 runner/install-agent-hooks.py [--hook PATH] [--codex FILE] [--claude FILE]
"""
import argparse
import json
import os
import shutil
import sys
import time

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop")


def merge(path, cmd):
    try:
        with open(path) as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {}
    if os.path.exists(path):
        shutil.copy2(path, "%s.bak-tt-hooks-%s" % (path, time.strftime("%Y%m%d-%H%M%S")))
    hooks = d.setdefault("hooks", {})
    added = []
    for ev in EVENTS:
        groups = hooks.setdefault(ev, [])
        if any(h.get("command") == cmd for g in groups for h in g.get("hooks", [])):
            continue
        entry = {"hooks": [{"type": "command", "command": cmd, "timeout": 10}]}
        if ev in ("PreToolUse", "PostToolUse"):
            entry["matcher"] = "*"
        groups.append(entry)
        added.append(ev)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return added


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser()
    ap.add_argument("--hook", default=os.path.join(here, "tt-agent-hook.py"))
    ap.add_argument("--codex", default=os.path.expanduser("~/.codex/hooks.json"))
    ap.add_argument("--claude", default=os.path.expanduser("~/.claude/settings.json"))
    a = ap.parse_args(argv)
    py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else (sys.executable or "python3")
    cmd = "%s %s" % (py, a.hook)
    for name, path in (("codex", a.codex), ("claude", a.claude)):
        print("%s %s: +%s" % (name, path, ",".join(merge(path, cmd)) or "(이미 등록)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
