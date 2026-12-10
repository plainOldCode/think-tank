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
         - Notification/PreCompact 등: 상태 기록.
         - PermissionRequest(작업 중): TT decision(kind=permission)을 올리고 답을 훅 출력
           (allow/deny)으로 반영 → applied 보고. 사람 입력 중·답 없음·TT 오류면 평소 프롬프트(DSZA).
         - 모든 훅 = heartbeat(last_hook_at). 진행 중 job이 있으면 서버 last_progress_at 갱신
           (생존 판정 KQJR — pane 무음이 아니라 에이전트 이벤트).

서버 계약 재사용: POST /issues/{id}/dispatches/{did}/progress {state, machine, session, ts,
comment}. 인증(리뷰 16800): 수신은 TT_ADAPTER_SECRET_FILE(0600, TT 에이전트 등록 secret과 같은 값)
과 Bearer를 비교해 키 입력 전에 거절하고, 파일이 없으면 모든 dispatch를 거절한다(fail-closed).
보고도 같은 파일 값으로 인증한다 — 요청의 Bearer를 상태 파일에 저장하지 않는다.

pane 예약(리뷰 16800): 바쁨·사람 제어 확인과 예약을 한 잠금 안에서 하고, 예약은 수령 훅
(ack)·미제출 판정·만료(TT_ADAPTER_RESERVE_S)까지 유지한다 — 수령 전 두 번째 입력 없음.
Enter 재전송은 직전에 예약 소유와 사람 제어를 다시 확인하고, 사람이 끼어들면 취소 보고한다.
"""
import fcntl
import hashlib
import hmac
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
SECRET_FILE = os.path.expanduser(os.environ.get("TT_ADAPTER_SECRET_FILE",
                                                "~/.config/tt-claude-adapter/secret"))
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


def _private_dir():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)


def _open_private(path, mode):
    """0600으로 열기(기존 파일도 0600으로 맞춘다)."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, mode)


def log(msg):
    try:
        _private_dir()
        with _open_private(LOG, "a") as f:
            f.write(time.strftime("%F %T ") + msg + "\n")
    except OSError:
        pass


def read_secret():
    try:
        with open(SECRET_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def bearer():
    sec = read_secret()
    return "Bearer " + sec if sec else ""


# ── 상태 ────────────────────────────────────────────────────────────────────

EMPTY = {"jobs": {}, "current": None, "busy": False, "last_hook_at": None,
         "last_hook": None, "human_until": 0, "hooks_seen": 0, "waiting": None,
         "pane_id": None, "config": {}, "reserved": None}


_TL = threading.local()


@contextmanager
def state():
    """상태 파일을 잠그고 읽어 dict를 내준다 — 블록 종료 시 원자 저장.

    같은 스레드 안에서는 재진입(같은 dict를 공유하고 바깥 블록이 저장) — 잠금을 쥔 채
    키를 보내는 중에 같은 프로세스에서 훅을 처리해도 교착하지 않는다. 다른 스레드·
    프로세스(실제 claude 훅)는 flock에서 기다린다."""
    if getattr(_TL, "st", None) is not None:
        yield _TL.st
        return
    _private_dir()
    with _open_private(STATE + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(STATE) as f:
                st = {**EMPTY, **json.load(f)}
        except (OSError, ValueError):
            st = json.loads(json.dumps(EMPTY))
        _TL.st = st
        try:
            yield st
        finally:
            _TL.st = None
        tmp = STATE + ".tmp"
        with _open_private(tmp, "w") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATE)


def read_state():
    with state() as st:
        return json.loads(json.dumps(st))


# ── tmux ────────────────────────────────────────────────────────────────────

GUARD_RC = 199   # guard 거부 — 키를 보내지 않았다


def tmux(*args, timeout=10, guard=None):
    """guard가 있으면 실제 실행 직전에 평가해 거짓이면 보내지 않는다(사람 제어 경계)."""
    if guard is not None and not guard():
        return subprocess.CompletedProcess([TMUX, *args], GUARD_RC, "", "guard")
    return subprocess.run([TMUX, *args], capture_output=True, text=True, timeout=timeout)


def target_pane_id():
    r = tmux("display-message", "-p", "-t", TARGET, "#{pane_id}")
    return r.stdout.strip() if r.returncode == 0 else None


def pane_text_busy():
    r = tmux("capture-pane", "-t", TARGET, "-p", "-S", "-5")
    return r.returncode == 0 and any(h in r.stdout for h in BUSY_HINTS)


def send_prompt(text, guard=None):
    """입력줄 비우고(C-u) 문자 그대로 입력 후 Enter. 키마다 직전에 guard 확인.
    반환 True = 전송, False = guard 거부(이후 키 미전송). tmux 실패는 예외."""
    for args in (("send-keys", "-t", TARGET, "C-u"), ("send-keys", "-t", TARGET, "-l", text), None,
                 ("send-keys", "-t", TARGET, "Enter")):
        if args is None:
            time.sleep(_f("TT_ADAPTER_ENTER_DELAY_S", 0.3))
            continue
        r = tmux(*args, timeout=15, guard=guard)
        if r.returncode == GUARD_RC:
            return False
        if r.returncode != 0:
            raise RuntimeError("tmux %s: %s" % (args[-1], r.stderr.strip()[:200]))
    return True


def send_enter(guard=None):
    r = tmux("send-keys", "-t", TARGET, "Enter", guard=guard)
    if r.returncode == GUARD_RC:
        return False
    if r.returncode != 0:
        raise RuntimeError("tmux Enter: %s" % r.stderr.strip()[:200])
    return True


# ── TT ──────────────────────────────────────────────────────────────────────

def progress(issue_id, did, state_name, comment=None):
    body = {"state": state_name, "machine": MACHINE, "session": "%s@%s" % (AGENT, TARGET),
            "ts": iso()}
    if comment:
        body.update(comment=comment[:4000], author="adapter:%s" % AGENT)
    headers = {"content-type": "application/json", "x-tt-dispatch": str(did)}
    auth = bearer()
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


def register_secret(path, tt, agent):
    """수신 secret 준비·TT 등록(리뷰 16812). 파일이 없으면 만들고(0600), 등록 표식
    (<path>.registered = sha256(secret)@tt/agent)이 현재 값과 맞지 않으면 PATCH /agents/<agent>.
    등록 실패 시 파일은 유지하고 1 반환 — 재실행하면 같은 값으로 다시 등록한다."""
    import secrets as _secrets
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    os.chmod(os.path.dirname(path) or ".", 0o700)
    try:
        with open(path) as f:
            val = f.read().strip()
    except OSError:
        val = ""
    if not val:
        val = _secrets.token_urlsafe(32)
        with _open_private(path, "w") as f:
            f.write(val + "\n")
    os.chmod(path, 0o600)
    mark = "%s@%s/%s" % (hashlib.sha256(val.encode()).hexdigest(), tt.rstrip("/"), agent)
    try:
        with open(path + ".registered") as f:
            if f.read().strip() == mark:
                print("secret: 등록 완료 상태 — 유지")
                return 0
    except OSError:
        pass
    req = urllib.request.Request("%s/agents/%s" % (tt.rstrip("/"), agent), method="PATCH",
                                 data=json.dumps({"secret": val}).encode(),
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except Exception as e:  # noqa: BLE001
        print("secret: TT 등록 실패(%s) — 값은 유지, 설치를 다시 실행하면 재등록" % type(e).__name__,
              file=sys.stderr)
        return 1
    with _open_private(path + ".registered", "w") as f:
        f.write(mark + "\n")
    print("secret: TT 등록 %s" % agent)
    return 0


# ── serve ───────────────────────────────────────────────────────────────────

def human_in_control(st):
    return (st.get("human_until") or 0) > now()


def busy(st):
    if st.get("hooks_seen"):
        return bool(st.get("busy"))
    return pane_text_busy()  # 훅 미연결(설치 전) — 기존 휴리스틱으로 보조


def reserved_by_other(st, did=None):
    r = st.get("reserved") or {}
    return bool(r) and r.get("until", 0) > now() and r.get("did") != (str(did) if did else None)


def owns(st, did):
    r = st.get("reserved") or {}
    return r.get("did") == str(did)


def _cancel(did, why, comment):
    """예약 해제 + 미수령 job 실패 보고(서버가 재발령)."""
    with state() as st:
        job = st["jobs"].get(str(did)) or {}
        if job.get("acked_at"):
            return False
        job["lost_at"] = now()
        if owns(st, did):
            st["reserved"] = None
    log("%s #%s" % (why, did))
    progress(job.get("issue_id"), did, "failed", comment=comment)
    return True


def watch_ack(did):
    """응답 뒤 수령 확인 대기 — 없으면 Enter 1회 재전송, 그래도 없으면 미제출 보고.
    키를 보내기 직전마다 예약 소유·사람 제어를 확인한다(사람이 끼어들면 취소)."""
    wait = _f("TT_ADAPTER_ACK_WAIT_S", 8)
    for attempt in ("first", "enter-retry"):
        deadline = now() + wait
        while now() < deadline:
            st = read_state()
            if (st["jobs"].get(str(did)) or {}).get("acked_at"):
                return "acked"
            if human_in_control(st) or not owns(st, did):
                _cancel(did, "HUMAN-CANCEL", "adapter:%s dispatch#%s 취소 — 수령 전에 사람이 입력해 "
                        "pane 소유권이 사람에게 넘어감(자동 키 입력 중단). 서버 재발령 필요." % (AGENT, did))
                return "cancelled"
            time.sleep(0.2)
        if attempt == "first":
            with state() as st:
                def ok(st=st):
                    return owns(st, did) and not human_in_control(st) and \
                        not (st["jobs"].get(str(did)) or {}).get("acked_at")
                if ok():
                    log("ENTER-RETRY #%s — %.0fs 동안 수령 훅 없음, Enter 재전송" % (did, wait))
                    try:
                        send_enter(guard=ok)   # 잠금 안·키 직전 재확인
                    except Exception as e:  # noqa: BLE001
                        log("enter-retry-fail #%s: %s" % (did, e))
    if _cancel(did, "ENTER-LOST", "adapter:%s dispatch#%s 미제출 — 입력 후 수령 훅(UserPromptSubmit) 없음, "
               "Enter 재전송 후에도 없음. 서버 재발령 필요." % (AGENT, did)):
        return "lost"
    return "acked"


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
        sec = read_secret()
        if not sec:
            log("REJECT #%s — secret 미설정(%s), fail-closed" % (did, SECRET_FILE))
            return self._json(503, {"error": "adapter secret not configured"})
        got = self.headers.get("authorization") or ""
        if not hmac.compare_digest(got.encode(), ("Bearer " + sec).encode()):
            log("REJECT 401 #%s from %s" % (did, self.client_address[0]))
            return self._json(401, {"error": "bad secret"})
        if "dry=1" in self.path:
            return self._json(200, {"context": "dry-run", "would_relay": True})
        wait_s = _f("TT_ADAPTER_BUSY_WAIT_S", 5)
        deadline = now() + wait_s
        hooks = bool(read_state().get("hooks_seen"))
        pane_busy = (lambda: False) if hooks else pane_text_busy
        while True:
            pb = pane_busy()                     # tmux 조회는 잠금 밖에서
            with state() as st:
                if human_in_control(st):
                    log("HUMAN #%s %s — 사람 입력 중, 503" % (did, iid))
                    return self._json(503, {"error": "human-in-control",
                                            "until": iso(st["human_until"])})
                free = not reserved_by_other(st) and not (st.get("busy") if hooks else pb)
                if free:
                    # 확인과 예약을 한 잠금 안에서 — 동시 요청은 하나만 통과
                    reserve_s = _f("TT_ADAPTER_RESERVE_S", 2 * _f("TT_ADAPTER_ACK_WAIT_S", 8) + 5)
                    st["reserved"] = {"did": str(did), "until": now() + reserve_s}
                    st["jobs"][str(did)] = {"issue_id": iid, "sent_at": now()}
                    for k in sorted(st["jobs"], key=lambda k: st["jobs"][k].get("sent_at") or 0)[:-50]:
                        st["jobs"].pop(k, None)
                    break
            if now() >= deadline:
                log("busy #%s %s — 503" % (did, iid))
                return self._json(503, {"error": "claude busy"})
            time.sleep(0.2)
        # 최초 입력도 잠금 안에서, 키마다 직전에 예약 소유·사람 제어 재확인(리뷰 16812).
        # 실제 claude 훅(다른 프로세스)은 입력이 끝날 때까지 잠금에서 기다린다.
        err = None
        with state() as st:
            def ok(st=st):
                return owns(st, did) and not human_in_control(st)
            try:
                sent = ok() and send_prompt("[job:%s] %s" % (did, msg), guard=ok)
            except Exception as e:  # noqa: BLE001
                sent, err = False, e
            if not sent:
                st["jobs"].pop(str(did), None)
                if owns(st, did):
                    st["reserved"] = None
        if err is not None:
            log("relay-fail #%s: %s" % (did, err))
            return self._json(500, {"error": "tmux relay failed"})
        if not sent:
            log("HUMAN #%s %s — 입력 중 사람 제어로 전환, 키 중단·503" % (did, iid))
            return self._json(503, {"error": "human-in-control"})
        log("relayed #%s %s -> %s (%dB)" % (did, iid, TARGET, len(msg)))
        if read_state().get("hooks_seen"):
            threading.Thread(target=watch_ack, args=(did,), daemon=True).start()
        else:
            # 훅 미연결(설치 직후 claude 미재시작) — 수령 판정 불가. 기존 수신기와 같이
            # 입력 직후 running을 보고하고, 미제출 오판(failed)은 하지 않는다.
            log("NO-HOOKS #%s — 훅 미연결, 입력 직후 running(기존 방식)" % did)
            progress(iid, did, "running")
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
                        "tmux": TMUX, "secret_file": SECRET_FILE}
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
                if owns(st, did):
                    st["reserved"] = None        # 수령 확인 — 이후 바쁨은 훅 busy가 담당
                post = (j["issue_id"], did, "running", None)
                action = "ack:%s" % did
            else:
                hold = _f("TT_ADAPTER_HUMAN_HOLD_S", 1800)
                st["human_until"] = now() + hold
                st["current"] = None
                st["reserved"] = None            # 소유권이 사람에게 — 대기 중 watcher는 취소
                action = "human"
        elif name == "Stop":
            st["busy"] = False
            st["waiting"] = None
            if job and not job.get("finished_at"):
                job["finished_at"] = now()
                text = last_assistant_text(ev).strip()
                post = (job["issue_id"], cur, "finished",
                        "adapter:%s dispatch#%s 완료(Stop 훅)\n\n%s" % (AGENT, cur, text[:3000] or "(응답 본문 없음)"))
                action = "finished:%s" % cur
            st["current"] = None
        elif name in ("Notification", "PermissionRequest"):
            st["waiting"] = {"hook": name, "at": now(),
                             "type": ev.get("notification_type") or ev.get("tool_name") or "",
                             "message": (ev.get("message") or "")[:500]}
            action = "waiting"
            if job:
                post = (job["issue_id"], cur, "running", None)
        elif job:
            # PreToolUse/PostToolUse/PreCompact 등 — 진행 중 job의 생존 신호(KQJR)
            last = job.get("hb_at") or 0
            if now() - last >= _f("TT_ADAPTER_HEARTBEAT_S", 60):
                job["hb_at"] = now()
                post = (job["issue_id"], cur, "running", None)
                action = "heartbeat:%s" % cur
    if post:
        progress(*post[:3], comment=post[3])
    log("hook %s -> %s" % (name, action))
    return action


# ── 작업 중 선택(DSZA) — PermissionRequest 훅 ↔ TT decision ─────────────────

def _tt_json(method, path, body=None, timeout=10):
    headers = {"content-type": "application/json"}
    auth = bearer()
    if auth:
        headers["authorization"] = auth
    req = urllib.request.Request(TT.rstrip("/") + path, method=method, headers=headers,
                                 data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def _permission_question(ev):
    tool = ev.get("tool_name") or "?"
    ti = ev.get("tool_input") or {}
    main = ti.get("command") or ti.get("file_path") or ti.get("url") or ti.get("pattern") or ""
    rest = json.dumps(ti, ensure_ascii=False)[:600]
    return ("%s 권한 요청: %s" % (tool, main))[:400], rest


def permission_decision(ev, pane=None):
    """작업(job) 중 PermissionRequest → TT decision(kind=permission)을 올리고 답을 기다려
    훅 출력 dict로 돌려준다. 키 입력 없이 훅 출력으로 반영하므로 pane 잠금이 필요 없다.

    None(관여 안 함 → claude 평소 권한 프롬프트): 다른 pane, 진행 중 job 없음(사람 입력),
    TT 오류, 기다림 초과(TT_ADAPTER_DECISION_WAIT_S — 훅 timeout보다 짧게). L2는 사람
    암구호로만 답이 나므로 기다림이 끝나면 사람이 화면에서 직접 고른다(기본값 진행 없음)."""
    pane = pane if pane is not None else os.environ.get("TMUX_PANE", "")
    with state() as st:
        mine = st.get("pane_id") or target_pane_id()
        cur = st.get("current")
        job = st["jobs"].get(str(cur)) if cur else None
        if not pane or pane != mine or not job or job.get("finished_at"):
            return None
        issue_id = job["issue_id"]
    question, context = _permission_question(ev)
    try:
        d = _tt_json("POST", "/issues/%s/decisions" % issue_id,
                     {"agent": AGENT, "kind": "permission", "question": question,
                      "options": ["allow", "deny"], "dispatch_id": int(cur), "context": context})
    except Exception as e:  # noqa: BLE001
        log("decision-fail #%s: %s" % (cur, e))
        return None
    xid = d.get("id")
    with state() as st:
        st["waiting"] = {"hook": "PermissionRequest", "at": now(), "decision_id": xid,
                         "level": d.get("level"), "type": ev.get("tool_name") or ""}
    deadline = now() + _f("TT_ADAPTER_DECISION_WAIT_S", 540)
    poll = _f("TT_ADAPTER_DECISION_POLL_S", 2)
    while d.get("status") == "open" and now() < deadline:
        time.sleep(poll)
        try:
            rows = _tt_json("GET", "/issues/%s/decisions" % issue_id)
            d = next((r for r in rows if r.get("id") == xid), d)
        except Exception as e:  # noqa: BLE001 — 일시 오류는 다음 폴링에서
            log("decision-poll-fail #%s: %s" % (xid, e))
    if d.get("status") not in ("answered", "applied") or d.get("answer") not in ("allow", "deny"):
        log("decision #%s 답 없음(%s) — 평소 권한 프롬프트로" % (xid, d.get("status")))
        return None
    try:
        _tt_json("POST", "/issues/%s/decisions/%s/applied" % (issue_id, xid), {})
    except Exception as e:  # noqa: BLE001 — 반영은 훅 출력으로 이미 됨, 보고만 실패
        log("decision-applied-fail #%s: %s" % (xid, e))
    with state() as st:
        st["waiting"] = None
    dec = {"behavior": d["answer"]}
    if d["answer"] == "deny":
        dec["message"] = "TT decision #%s: 거부됨(%s, %s)" % (xid, d.get("level"), d.get("answered_via") or "-")
    log("decision #%s -> %s" % (xid, d["answer"]))
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": dec}}


def adopt_config():
    """훅 프로세스: 환경변수로 주지 않은 설정은 수신기가 상태에 남긴 값을 쓴다."""
    global TT, TARGET, AGENT, MACHINE, TMUX, SECRET_FILE
    cfg = read_state().get("config") or {}
    SECRET_FILE = os.environ.get("TT_ADAPTER_SECRET_FILE") or cfg.get("secret_file") or SECRET_FILE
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
        if ev.get("hook_event_name") == "PermissionRequest":
            out = permission_decision(ev)
            if out:
                sys.stdout.write(json.dumps(out, ensure_ascii=False))
                sys.stdout.flush()
    except Exception as e:  # noqa: BLE001 — 훅 실패가 claude를 막으면 안 된다
        log("hook-error %s: %s" % (ev.get("hook_event_name"), e))
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if mode == "hook":
        sys.exit(hook_main())
    if mode == "register-secret":     # register-secret FILE TT_URL AGENT
        sys.exit(register_secret(*sys.argv[2:5]))
    serve()
