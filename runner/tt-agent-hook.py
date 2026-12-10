#!/usr/bin/env python3
"""에이전트 훅 → 러너 세션 heartbeat (M9FTYX0H-KQJR).

claude·codex 훅 명령으로 등록한다(stdin JSON, hook_event_name). 러너가 에이전트를
띄울 때 넣어 준 TT_AGENT_HB_FILE에 최신 훅 이벤트를 원자적으로 기록한다. 러너는 이
파일을 생존 신호로 쓴다 — pane 화면이 멈춰도 에이전트가 생각·도구 실행 중이면 STALL이
아니다(TS-06~08 오탐). TT_AGENT_HB_FILE이 없으면(러너 밖 세션) 아무것도 하지 않는다.
출력 없음(훅 stdout은 에이전트 컨텍스트로 들어갈 수 있다), 항상 exit 0.
"""
import json
import os
import sys
import time


def main():
    path = os.environ.get("TT_AGENT_HB_FILE")
    if not path:
        return 0
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return 0
    name = ev.get("hook_event_name") or ev.get("event") or ""
    rec = {"ts": time.time(), "event": name, "tool": ev.get("tool_name") or "",
           "in_tool": name == "PreToolUse"}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, path)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
