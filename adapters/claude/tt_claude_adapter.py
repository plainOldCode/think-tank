#!/usr/bin/env python3
"""TT claude 워커 어댑터 — 훅으로 수신·완료 판정 (QF89 P1, M9FTYWMA-NEDZ).

기존 tt-claude-hook.py(MBP)는 tmux 키 입력 직후 running을 보고했고(실제 수령 미확인),
바쁨을 pane 글자로 추정했으며, 완료 판정이 없었다. 이 어댑터는 판정을 claude 훅으로
옮긴다. 입력은 tmux 유지(claude는 키 입력 없는 주입 경로가 문서상 없음 — QF89 §4.1).

두 모드, 같은 상태 파일(STATE, fcntl 잠금):

  serve  tt-server dispatch POST 수신기(hook 모드 에이전트의 base_url).
         - 메시지 앞에 `[job:<dispatch_id>]` 태그를 붙여 지정 pane에 입력(유일한 자동 입력자).
         - 바쁨 = 훅 상태(UserPromptSubmit~Stop 사이). 훅을 한 번도 못 본 경우만 pane 글자 보조.
         - human-in-control(태그 없는 프롬프트 = 사람 입력) 중이면 503 — 서버가 재시도한다.
         - 응답 후 백그라운드로 수령 확인을 기다리고, 없으면 Enter를 한 번 더(Enter 유실 복구).
           그래도 없으면 ENTER-LOST 기록 + progress failed(미제출) — 조용히 사라지지 않는다.
  hook   claude 훅 명령(settings.json hooks). stdin JSON. 지정 pane(TMUX_PANE)이 아니면 무동작.
         - UserPromptSubmit: [job:N] → progress running(진짜 수령 ack). 태그 없음 → 사람 입력,
           TT_ADAPTER_HUMAN_HOLD_S(기본 1800초) 동안 자동 입력 정지.
         - Stop: 진행 중 job → progress finished + 마지막 응답 요약 코멘트.
         - Notification/PermissionRequest/PreCompact 등: 상태 기록(선택 프로토콜은 DSZA).
         - 모든 훅 = heartbeat(last_hook_at). 진행 중 job이 있으면 서버 last_progress_at 갱신
           (생존 판정 KQJR — pane 무음이 아니라 에이전트 이벤트).

서버 계약 재사용: POST /issues/{id}/dispatches/{did}/progress {state, machine, session, ts,
comment}. 인증은 deliver()가 보낸 Bearer를 그대로 되돌려 쓴다(빈 secret 에이전트는 생략).
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMUX = os.environ.get("TT_ADAPTER_TMUX", "/opt/homebrew/bin/tmux")
TT = os.environ.get("TT_URL", "http://127.0.0.1:7800")
TARGET = os.environ.get("TT_ADAPTER_TARGET", "0:3")        # tmux 대상(window 또는 %pane)
PORT = int(os.environ.get("TT_ADAPTER_PORT", "7797"))
BIND = os.environ.get("TT_ADAPTER_BIND", "127.0.0.1")
MACHINE = os.environ.get("TT_ADAPTER_MACHINE", os.uname().nodename)
AGENT = os.environ.get("TT_ADAPTER_AGENT", "claude-mbp")
STATE_DIR = os.path.expanduser(os.environ.get("TT_ADAPTER_STATE_DIR", "~/.local/state/tt-claude-adapter"))
STATE = os.path.join(STATE_DIR, "state.json")
LOG = os.path.join(STATE_DIR, "adapter.log")
JOB_RE = re.compile(r"\[job:(\d+)\]")
BUSY_HINTS = ("esc to interrupt", "Enter to select")


def _f(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def now():
    return time.time()


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t or now()))


def log(msg):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG, "a") as f:
            f.write(time.strftime("%F %T ") + msg + "\n")
    except OSError:
        pass


# ── 상태 ────────────────────────────────────────────────────────────────────

EMPTY = {"jobs": {}, "current": None, "busy": False, "last_hook_at": None,
         "last_hook": None, "human_until": 0, "hooks_seen": 0, "waiting": None,
         "pane_id": None, "config": {}}


@contextmanager
def state():
    """상태 파일을 잠그고 읽어 dict를 내준다 — 블록 종료 시 원자 저장."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE + ".lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(STATE) as f:
                st = {**EMPTY, **json.load(f)}
        except (OSError, ValueError):
            st = json.loads(json.dumps(EMPTY))
        yield st
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATE)


def read_state():
    with state() as st:
        return json.loads(json.dumps(st))


# ── tmux ────────────────────────────────────────────────────────────────────

def tmux(*args, timeout=10):
    return subprocess.run([TMUX, *args], capture_output=True, text=True, timeout=timeout)


def target_pane_id():
    r = tmux("display-message", "-p", "-t", TARGET, "#{pane_id}")
    return r.stdout.strip() if r.returncode == 0 else None


def pane_text_busy():
    r = tmux("capture-pane", "-t", TARGET, "-p", "-S", "-5")
    return r.returncode == 0 and any(h in r.stdout for h in BUSY_HINTS)


def send_prompt(text):
    """입력줄 비우고(C-u) 문자 그대로 입력 후 Enter. 실패는 예외."""
    for args in (("send-keys", "-t", TARGET, "C-u"), ("send-keys", "-t", TARGET, "-l", text)):
        r = tmux(*args, timeout=15)
        if r.returncode != 0:
            raise RuntimeError("tmux %s: %s" % (args[0], r.stderr.strip()[:200]))
    time.sleep(_f("TT_ADAPTER_ENTER_DELAY_S", 0.3))
    send_enter()


def send_enter():
    r = tmux("send-keys", "-t", TARGET, "Enter")
    if r.returncode != 0:
        raise RuntimeError("tmux Enter: %s" % r.stderr.strip()[:200])


# ── TT ──────────────────────────────────────────────────────────────────────

def progress(issue_id, did, state_name, auth="", comment=None):
    body = {"state": state_name, "machine": MACHINE, "session": "%s@%s" % (AGENT, TARGET),
            "ts": iso()}
    if comment:
        body.update(comment=comment[:4000], author="adapter:%s" % AGENT)
    headers = {"content-type": "application/json", "x-tt-dispatch": str(did)}
    if auth:
        headers["authorization"] = auth
    req = urllib.request.Request("%s/issues/%s/dispatches/%s/progress" % (TT.rstrip("/"), issue_id, did),
                                 data=json.dumps(body, ensure_ascii=False).encode(),
                                 method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return True
    except Exception as e:  # noqa: BLE001 — 보고 실패는 기록만, 훅은 claude를 막지 않는다
        log("progress-fail #%s %s: %s" % (did, state_name, e))
        return False


# ── serve ───────────────────────────────────────────────────────────────────

def human_in_control(st):
    return (st.get("human_until") or 0) > now()


def busy(st):
    if st.get("hooks_seen"):
        return bool(st.get("busy"))
    return pane_text_busy()  # 훅 미연결(설치 전) — 기존 휴리스틱으로 보조


def watch_ack(did):
    """응답 뒤 수령 확인 대기 — 없으면 Enter 1회 재전송, 그래도 없으면 미제출 보고."""
    wait = _f("TT_ADAPTER_ACK_WAIT_S", 8)
    for attempt in ("first", "enter-retry"):
        deadline = now() + wait
        while now() < deadline:
            job = read_state()["jobs"].get(str(did)) or {}
            if job.get("acked_at"):
                return "acked"
            time.sleep(0.2)
        if attempt == "first":
            log("ENTER-RETRY #%s — %.0fs 동안 수령 훅 없음, Enter 재전송" % (did, wait))
            try:
                send_enter()
            except Exception as e:  # noqa: BLE001
                log("enter-retry-fail #%s: %s" % (did, e))
    with state() as st:
        job = st["jobs"].get(str(did)) or {}
        if job.get("acked_at"):
            return "acked"
        job["lost_at"] = now()
    log("ENTER-LOST #%s — 재전송 뒤에도 수령 훅 없음(미제출)" % did)
    progress(job.get("issue_id"), did, "failed", job.get("auth", ""),
             comment="adapter:%s dispatch#%s 미제출 — 입력 후 수령 훅(UserPromptSubmit) 없음, "
                     "Enter 재전송 후에도 없음. 서버 재발령 필요." % (AGENT, did))
    return "lost"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/hook", "/state"):
            st = read_state()
            return self._json(200, {"ok": True, "target": TARGET, "agent": AGENT,
                                     "busy": st["busy"], "current": st["current"],
                                     "human_in_control": human_in_control(st),
                                     "last_hook": st["last_hook"], "last_hook_at": st["last_hook_at"],
                                     "hooks_seen": st["hooks_seen"], "waiting": st["waiting"]})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            p = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad json"})
        did, iid, msg = p.get("dispatch_id"), p.get("issue_id"), p.get("message") or ""
        if not did or not iid or not msg:
            return self._json(422, {"error": "dispatch_id/issue_id/message 필수"})
        if "dry=1" in self.path:
            return self._json(200, {"context": "dry-run", "would_relay": True})
        auth = self.headers.get("authorization") or ""
        wait_s = _f("TT_ADAPTER_BUSY_WAIT_S", 5)
        deadline = now() + wait_s
        while True:
            st = read_state()
            if human_in_control(st):
                log("HUMAN #%s %s — 사람 입력 중, 503" % (did, iid))
                return self._json(503, {"error": "human-in-control",
                                        "until": iso(st["human_until"])})
            if not busy(st):
                break
            if now() >= deadline:
                log("busy #%s %s — 503" % (did, iid))
                return self._json(503, {"error": "claude busy"})
            time.sleep(0.5)
        with state() as st:
            st["jobs"][str(did)] = {"issue_id": iid, "sent_at": now(), "auth": auth}
            # 오래된 job 정리(마지막 50개)
            for k in sorted(st["jobs"], key=lambda k: st["jobs"][k].get("sent_at") or 0)[:-50]:
                st["jobs"].pop(k, None)
        try:
            send_prompt("[job:%s] %s" % (did, msg))
        except Exception as e:  # noqa: BLE001
            log("relay-fail #%s: %s" % (did, e))
            with state() as st:
                st["jobs"].pop(str(did), None)
            return self._json(500, {"error": "tmux relay failed"})
        log("relayed #%s %s -> %s (%dB)" % (did, iid, TARGET, len(msg)))
        if read_state().get("hooks_seen"):
            threading.Thread(target=watch_ack, args=(did,), daemon=True).start()
        else:
            # 훅 미연결(설치 직후 claude 미재시작) — 수령 판정 불가. 기존 수신기와 같이
            # 입력 직후 running을 보고하고, 미제출 오판(failed)은 하지 않는다.
            log("NO-HOOKS #%s — 훅 미연결, 입력 직후 running(기존 방식)" % did)
            progress(iid, did, "running", auth)
        return self._json(200, {"context": "%s@%s" % (AGENT, TARGET)})

    def log_message(self, *a):
        pass


def serve():
    while True:
        try:
            srv = ThreadingHTTPServer((BIND, PORT), Handler)
            break
        except OSError as e:
            log("bind-retry %s:%d: %s" % (BIND, PORT, e))
            time.sleep(5)
    pid = target_pane_id()
    with state() as st:
        st["pane_id"] = pid
        # 훅은 claude 프로세스 환경에서 돈다 — 수신기 설정을 상태로 넘겨준다
        st["config"] = {"tt": TT, "target": TARGET, "agent": AGENT, "machine": MACHINE,
                        "tmux": TMUX}
    log("listening %s:%d target=%s pane=%s" % (BIND, PORT, TARGET, pid))
    srv.serve_forever()


# ── hook ────────────────────────────────────────────────────────────────────

def last_assistant_text(ev):
    msg = ev.get("last_assistant_message")
    if isinstance(msg, str) and msg.strip():
        return msg
    path = ev.get("transcript_path")
    if not path:
        return ""
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            lines = f.readlines()[-200:]
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        m = rec.get("message") or {}
        if rec.get("type") == "assistant" or m.get("role") == "assistant":
            content = m.get("content")
            if isinstance(content, str):
                return content
            texts = [c.get("text", "") for c in content or [] if isinstance(c, dict)
                     and c.get("type") == "text"]
            if any(texts):
                return "\n".join(texts)
    return ""


def on_hook(ev, pane=None):
    """훅 1건 처리. 반환: 처리 요약 문자열(테스트·로그용)."""
    pane = pane if pane is not None else os.environ.get("TMUX_PANE", "")
    name = ev.get("hook_event_name") or ""
    with state() as st:
        mine = st.get("pane_id") or target_pane_id()
        if not pane or not mine or pane != mine:
            return "ignored:other-pane"
        st["pane_id"] = mine
        st["last_hook_at"], st["last_hook"] = now(), name
        st["hooks_seen"] = (st.get("hooks_seen") or 0) + 1
        cur = st.get("current")
        job = st["jobs"].get(str(cur)) if cur else None
        action = "noted"
        post = None
        if name == "UserPromptSubmit":
            m = JOB_RE.search(ev.get("prompt") or "")
            st["busy"] = True
            st["waiting"] = None
            if m and m.group(1) in st["jobs"]:
                did = m.group(1)
                j = st["jobs"][did]
                j["acked_at"] = now()
                st["current"] = did
                st["human_until"] = 0
                post = (j["issue_id"], did, "running", j.get("auth", ""), None)
                action = "ack:%s" % did
            else:
                hold = _f("TT_ADAPTER_HUMAN_HOLD_S", 1800)
                st["human_until"] = now() + hold
                st["current"] = None
                action = "human"
        elif name == "Stop":
            st["busy"] = False
            st["waiting"] = None
            if job and not job.get("finished_at"):
                job["finished_at"] = now()
                text = last_assistant_text(ev).strip()
                post = (job["issue_id"], cur, "finished", job.get("auth", ""),
                        "adapter:%s dispatch#%s 완료(Stop 훅)\n\n%s" % (AGENT, cur, text[:3000] or "(응답 본문 없음)"))
                action = "finished:%s" % cur
            st["current"] = None
        elif name in ("Notification", "PermissionRequest"):
            st["waiting"] = {"hook": name, "at": now(),
                             "type": ev.get("notification_type") or ev.get("tool_name") or "",
                             "message": (ev.get("message") or "")[:500]}
            action = "waiting"
            if job:
                post = (job["issue_id"], cur, "running", job.get("auth", ""), None)
        elif job:
            # PreToolUse/PostToolUse/PreCompact 등 — 진행 중 job의 생존 신호(KQJR)
            last = job.get("hb_at") or 0
            if now() - last >= _f("TT_ADAPTER_HEARTBEAT_S", 60):
                job["hb_at"] = now()
                post = (job["issue_id"], cur, "running", job.get("auth", ""), None)
                action = "heartbeat:%s" % cur
    if post:
        progress(*post[:4], comment=post[4])
    log("hook %s -> %s" % (name, action))
    return action


def adopt_config():
    """훅 프로세스: 환경변수로 주지 않은 설정은 수신기가 상태에 남긴 값을 쓴다."""
    global TT, TARGET, AGENT, MACHINE, TMUX
    cfg = read_state().get("config") or {}
    TT = os.environ.get("TT_URL") or cfg.get("tt") or TT
    TARGET = os.environ.get("TT_ADAPTER_TARGET") or cfg.get("target") or TARGET
    AGENT = os.environ.get("TT_ADAPTER_AGENT") or cfg.get("agent") or AGENT
    MACHINE = os.environ.get("TT_ADAPTER_MACHINE") or cfg.get("machine") or MACHINE
    TMUX = os.environ.get("TT_ADAPTER_TMUX") or cfg.get("tmux") or TMUX


def hook_main():
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return 0
    adopt_config()
    try:
        on_hook(ev)
    except Exception as e:  # noqa: BLE001 — 훅 실패가 claude를 막으면 안 된다
        log("hook-error %s: %s" % (ev.get("hook_event_name"), e))
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if mode == "hook":
        sys.exit(hook_main())
    serve()
