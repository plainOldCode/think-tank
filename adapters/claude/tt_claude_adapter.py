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
         - pane에서 claude가 실행 중이 아니면 503(P8BK) — 셸에 지시문을 입력하지 않는다.
         - 응답 후 백그라운드로 수령 확인을 기다리고, 없으면 Enter를 한 번 더(Enter 유실 복구).
           그래도 없으면 ENTER-LOST 기록 + progress failed(수령 미확인) — 조용히 사라지지 않는다.
  hook   claude 훅 명령(settings.json hooks). stdin JSON. 지정 pane(TMUX_PANE)이 아니면 무동작
         (건수·사유·세션 출처는 상태·/health의 ignored). 단, pane의 대화가 백그라운드로 넘어가면 훅에
         TMUX_PANE이 없다 — 우리가 입력한 [job:N]을 받은 세션만 session_id로 연결한다(KGX3).
         - UserPromptSubmit: [job:N] → progress running(진짜 수령 ack). 태그 없음 → 사람 입력,
           TT_ADAPTER_HUMAN_HOLD_S(기본 1800초) 동안 자동 입력 정지.
         - Stop: 진행 중 job → progress finished + 마지막 응답 요약 코멘트.
         - Notification/PreCompact 등: 상태 기록.
         - PermissionRequest(작업 중): TT decision을 올리고 답을 훅 출력(allow/deny)으로 반영한다
           (DSZA/PQP9). 사람 입력 중·답 없음·TT 오류면 출력이 없어 평소 권한 창이 남는다.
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
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 5JF5: 설치기가 TT_ADAPTER_TMUX를 싣는다. 없으면 PATH에서(Linux /usr/bin), 그것도 없으면 Homebrew.
TMUX = os.environ.get("TT_ADAPTER_TMUX") or shutil.which("tmux") or "/opt/homebrew/bin/tmux"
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


HUMAN_HOLD_DEFAULT_S = 1800


def _f(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


HUMAN_HOLD_S = _f("TT_ADAPTER_HUMAN_HOLD_S", HUMAN_HOLD_DEFAULT_S)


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
         "pane_id": None, "config": {}, "reserved": None,
         "bg_session": None,    # KGX3: pane에서 백그라운드로 넘어간 세션의 session_id
         "ignored": None,       # KGX3: 무시한 훅 집계(ignore_hook)
         "perms": {}}           # PQP9: 결말을 아직 보고하지 않은 권한 decision(id → 상태)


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


# P8BK: claude의 실행 이름 — 설치 방식에 따라 "claude" 또는 버전("2.1.358")으로 보인다.
PANE_CLAUDE_RE = re.compile(r"claude|\d+\.\d+\.\d+")


def pane_command():
    """대상 pane에서 실행 중인 명령 이름. pane이 없거나 tmux가 답하지 않으면 None."""
    try:
        r = tmux("display-message", "-p", "-t", TARGET, "#{pane_current_command}")
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def pane_ready(cmd):
    """이 명령이 실행 중인 pane에 키를 보내도 되는가(P8BK). claude가 끝났거나 /background로 pane이
    셸로 돌아오면 지시문과 Enter가 셸 명령으로 실행된다 — claude가 아니거나 모르면 보내지 않는다.
    다른 실행 이름은 TT_ADAPTER_PANE_COMMANDS(쉼표 구분)로 더한다."""
    extra = [c.strip() for c in os.environ.get("TT_ADAPTER_PANE_COMMANDS", "").split(",")]
    return bool(cmd) and bool(PANE_CLAUDE_RE.fullmatch(cmd) or cmd in extra)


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

def progress(issue_id, did, state_name, comment=None, late=False):
    # KGX3: 서버는 (dispatch, session)마다 코멘트 있는 종료 보고를 한 번만 받는다. 수령 미확인으로
    # failed를 보고한 job이 뒤늦게 수령되면 session을 구분해야 finished가 버려지지 않는다.
    body = {"state": state_name, "machine": MACHINE,
            "session": "%s@%s%s" % (AGENT, TARGET, "+late" if late else ""), "ts": iso()}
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
    """응답 뒤 수령 확인 대기 — 없으면 Enter 1회 재전송, 그래도 없으면 수령 미확인 보고.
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
                        not (st["jobs"].get(str(did)) or {}).get("acked_at") and pane_ready(pane_command())
                if ok():
                    log("ENTER-RETRY #%s — %.0fs 동안 수령 훅 없음, Enter 재전송" % (did, wait))
                    try:
                        send_enter(guard=ok)   # 잠금 안·키 직전 재확인
                    except Exception as e:  # noqa: BLE001
                        log("enter-retry-fail #%s: %s" % (did, e))
    if _cancel(did, "ENTER-LOST", "adapter:%s dispatch#%s 수령 미확인(미제출 가능) — 입력 후 수령 훅"
               "(UserPromptSubmit) 없음, Enter 재전송 후에도 없음. 지시가 도착했는데 훅만 끊겼을 수 있다: "
               "카드에 응답이 있는지와 어댑터 /health의 ignored를 먼저 확인하고, 도착하지 않았을 때만 "
               "다시 발령한다." % (AGENT, did)):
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

    def _pane_refused(self, did, iid, cmd):
        log("PANE-NOT-CLAUDE #%s %s — pane 명령 %r, 키 미전송·503" % (did, iid, cmd))
        return self._json(503, {"error": "claude not running in pane", "pane_command": cmd})

    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/hook", "/state"):
            cmd = pane_command()                 # tmux 조회는 잠금 밖에서
            st = read_state()
            return self._json(200, {"ok": True, "target": TARGET, "agent": AGENT,
                                     "pane_command": cmd, "pane_ready": pane_ready(cmd),
                                     "busy": st["busy"], "current": st["current"],
                                     "human_in_control": human_in_control(st),
                                     "last_hook": st["last_hook"], "last_hook_at": st["last_hook_at"],
                                     "hooks_seen": st["hooks_seen"], "waiting": st["waiting"],
                                     "background_session": bool(st["bg_session"]),
                                     "ignored": ignored_summary(st)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            p = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad json"})
        did, iid, msg = p.get("dispatch_id"), p.get("issue_id"), p.get("message") or ""
        if self.headers.get("x-tt-command") == "decision":
            # PQP9: 답은 기다리는 훅이 직접 조회해 반영한다 — 전달은 확인만 하고 키를 보내지 않는다
            sec = read_secret()
            got = self.headers.get("authorization") or ""
            if not sec or not hmac.compare_digest(got.encode(), ("Bearer " + sec).encode()):
                log("REJECT decision #%s — %s" % (p.get("decision_id"), "401" if sec else "secret 미설정"))
                return self._json(401 if sec else 503, {"error": "bad secret" if sec
                                                        else "adapter secret not configured"})
            log("decision-delivered #%s %s" % (p.get("decision_id"), p.get("answer")))
            return self._json(200, {"ok": True, "decision_id": p.get("decision_id")})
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
        cmd = pane_command()
        if not pane_ready(cmd):
            return self._pane_refused(did, iid, cmd)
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
        err, gone = None, []
        with state() as st:
            def ok(st=st):
                if not owns(st, did) or human_in_control(st):
                    return False
                cur = pane_command()             # P8BK: 키마다 — 입력 중에도 셸로 돌아갈 수 있다
                if not pane_ready(cur):
                    gone.append(cur)
                return not gone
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
        if gone:
            return self._pane_refused(did, iid, gone[0])
        if not sent:
            log("HUMAN #%s %s — 입력 중 사람 제어로 전환, 키 중단·503" % (did, iid))
            return self._json(503, {"error": "human-in-control",
                                    "until": iso(read_state().get("human_until"))})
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
                        "tmux": TMUX, "secret_file": SECRET_FILE,
                        "human_hold_s": _f("TT_ADAPTER_HUMAN_HOLD_S", HUMAN_HOLD_DEFAULT_S)}
    log("listening %s:%d target=%s pane=%s" % (BIND, PORT, TARGET, pid))
    threading.Thread(target=perm_sweeper, daemon=True).start()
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


IGNORED_SESSIONS_MAX = 20                           # 세션별 집계를 남기는 수(오래된 것부터 버린다)
IGNORED_LOOKUP_S = 60                                # 세션 출처를 다시 확인하는 간격
IGNORED_ACTIVE_S = 1800                              # Stop 없이 이만큼 조용하면 작업 중으로 보지 않는다


def _known_source(d):
    """실제로 확인한 형식(2.1.346·2.1.358)일 때만 출처를 정한다. 그 밖은 추측하지 않고 unknown."""
    kind, bridge = d.get("kind"), d.get("bridgeSessionId")
    if "bridgeSessionId" in d:
        return "remote-control" if kind == "interactive" and isinstance(bridge, str) and bridge else "unknown"
    return {"interactive": "other", "bg": "background"}.get(kind, "unknown") if isinstance(kind, str) else "unknown"


def session_source(sid):
    """무시한 훅의 세션이 무엇인가: remote-control | background | other | unknown(6R78).

    claude가 남기는 세션 파일을 읽는다. 공개 계약이 아니므로 표시에만 쓰고, 없거나 형식이 다르면
    unknown이다 — 훅을 받을지는 이 값으로 정하지 않는다."""
    base = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "sessions")
    found, newest = "unknown", -1
    try:
        names = [n for n in os.listdir(base) if n.endswith(".json")]
    except OSError:
        return found
    for n in names[:200]:
        try:
            with open(os.path.join(base, n), encoding="utf-8") as f:
                d = json.loads(f.read(65536))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(d, dict) or d.get("sessionId") != sid:
            continue
        at = d.get("updatedAt")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            return "unknown"                             # 어느 파일이 최신인지 정할 수 없다
        if at > newest:
            newest, found = at, _known_source(d)
    return found


def _folder(cwd):
    """작업 폴더의 이름만(전체 경로는 남기지 않는다). 홈은 '~'."""
    if not isinstance(cwd, str):
        return ""
    if os.path.normpath(cwd or ".") == os.path.expanduser("~"):
        return "~"
    return "".join(c for c in os.path.basename(cwd.rstrip("/")) if c.isprintable())[:40]


def ignored_summary(st):
    ig = st.get("ignored") or {}
    rows = sorted((ig.get("sessions") or {}).values(), key=lambda r: -r["last_at"])
    return {"count": ig.get("count", 0), "by_reason": ig.get("by_reason", {}),
            "by_source": ig.get("by_source", {}),
            "last_at": ig.get("last_at"), "last_hook": ig.get("last_hook"),
            "last_reason": ig.get("last_reason"),
            "sessions": [{**{k: r[k] for k in ("session", "source", "folder", "count", "last_hook", "last_at")},
                          "active": bool(r["busy"] and now() - r["last_at"] < IGNORED_ACTIVE_S)} for r in rows]}


def ignore_hook(st, name, reason, ev):
    """무시한 훅을 세션별로 센다. 로그는 세션·사유마다 TT_ADAPTER_IGNORED_LOG_S(기본 600초)에 한 번 —
    같은 호스트의 다른 claude 세션이 도구를 쓸 때마다 훅이 온다. 대화 내용은 남기지 않는다."""
    ig = st["ignored"] = st.get("ignored") or {"count": 0, "by_reason": {}}
    ig.setdefault("logged", {})                          # 이전 버전으로 되돌려도 읽을 수 있게 남긴다
    ig["count"] += 1
    ig["by_reason"][reason] = ig["by_reason"].get(reason, 0) + 1
    ig["last_at"], ig["last_hook"], ig["last_reason"] = now(), name, reason
    sid = ev.get("session_id")
    sid = sid[:64] if isinstance(sid, str) else ""
    rows = ig.setdefault("sessions", {})
    r = rows.setdefault(sid, {"session": "".join(c for c in sid[:8] if c.isalnum() or c == "-"),
                              "source": "unknown", "looked_at": 0, "folder": "", "count": 0,
                              "busy": False, "logged": {}})
    if now() - r["looked_at"] >= IGNORED_LOOKUP_S:
        r["source"], r["looked_at"] = session_source(sid) if sid else "unknown", now()
    r["folder"] = _folder(ev.get("cwd")) or r["folder"]
    r["count"] += 1
    r["last_at"], r["last_hook"] = now(), name
    if name in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "PermissionRequest"):
        r["busy"] = True
    elif name in ("Stop", "SessionEnd"):
        r["busy"] = False
    by = ig.setdefault("by_source", {})
    by[r["source"]] = by.get(r["source"], 0) + 1
    while len(rows) > IGNORED_SESSIONS_MAX:
        rows.pop(min(rows, key=lambda k: rows[k]["last_at"]))
    if now() - r["logged"].get(reason, 0) >= _f("TT_ADAPTER_IGNORED_LOG_S", 600):
        r["logged"][reason] = now()
        log("hook-ignored %s — %s · %s %s %s (세션 누적 %d)"
            % (name, reason, r["session"] or "?", r["source"], r["folder"] or "?", r["count"]))


def bind_background(st, name, ev):
    """TMUX_PANE 없는 훅이 대상 pane에서 넘어간 세션의 것인가(KGX3).

    claude가 대화를 백그라운드로 넘기면 훅이 TMUX_PANE 없는 프로세스에서 돈다. 같은 agent
    이름의 다른 세션도 같은 모습이라 pane 검사를 없앨 수는 없다. 증거는 어댑터가 pane에 입력한,
    아직 수령되지 않은 job 태그로 시작하는 프롬프트를 받았다는 사실이다 — 그 session_id를 연결한다."""
    sid = ev.get("session_id")
    if not isinstance(sid, str) or not sid:
        return False
    if sid == st.get("bg_session"):
        return True
    prompt = ev.get("prompt")
    m = JOB_RE.match(prompt) if name == "UserPromptSubmit" and isinstance(prompt, str) else None
    job = st["jobs"].get(m.group(1)) if m else None
    if not job or job.get("acked_at"):
        return False
    st["bg_session"] = sid
    log("background-bound #%s — TMUX_PANE 없는 세션이 입력한 job을 수령" % m.group(1))
    return True


def on_hook(ev, pane=None):
    """훅 1건 처리. 반환: 처리 요약 문자열(테스트·로그용)."""
    pane = pane if pane is not None else os.environ.get("TMUX_PANE", "")
    name = ev.get("hook_event_name") or ""
    with state() as st:
        mine = st.get("pane_id") or target_pane_id()
        if not mine or (pane and pane != mine) or (not pane and not bind_background(st, name, ev)):
            ignore_hook(st, name, "no-target" if not mine else "other-pane" if pane else "no-pane", ev)
            return "ignored:other-pane"
        if pane and name == "UserPromptSubmit":
            st["bg_session"] = None              # pane이 다시 입력을 받는다 — 백그라운드 연결 해제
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
                hold = HUMAN_HOLD_S
                st["human_until"] = now() + hold
                st["reserved"] = None            # 소유권이 사람에게 — 대기 중 watcher는 취소
                if job and job.get("acked_at") and not job.get("finished_at"):
                    # P3R9: 수령한 job 진행 중의 태그 없는 입력(작업 알림·사람 끼어들기)은
                    # 같은 턴 체인에서 이어 처리된다 — job을 놓지 않아야 다음 Stop이 완료를 보고한다
                    action = "human:in-job:%s" % cur
                else:
                    st["current"] = None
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
        late = bool(post and (st["jobs"].get(str(post[1])) or {}).get("lost_at"))
    if post:
        progress(*post[:3], comment=post[3], late=late)
    log("hook %s -> %s" % (name, action))
    return action


# ── 작업 중 권한 요청(DSZA/PQP9) — PermissionRequest 훅 ↔ TT decision ────────

# 답에 내용이 필요한 도구 — allow/deny로 대신 답할 수 없다
PERM_SKIP_TOOLS = ("AskUserQuestion", "ExitPlanMode")
PERM_QUESTION_MAX, PERM_CONTEXT_MAX = 400, 2000     # 서버가 저장하는 맥락 길이(2000)와 같다
PERM_ORPHAN_S = 600                                 # 응답을 못 받은 생성이 서버에 나타나기를 기다리는 한도
PERM_RETRY_S = 30                                   # 결말 보고 재시도 간격

_SECRET_KEY = r"[\w.-]*(?:password|passwd|passphrase|secret|token|(?:api|private|access)[_-]?key|credential)[\w.-]*"
SECRET_KEY_RE = re.compile(_SECRET_KEY + r"|(?:proxy-)?authorization|(?:set-)?cookies?|pass|pwd|passcode", re.I)
SECRET_NAME_RE = re.compile(r"-{0,2}(?:%s):?|-u|--(?:proxy-)?user" % SECRET_KEY_RE.pattern, re.I)
# 글자 모양만으로 알아보는 토큰 — 공백·따옴표·연산자를 품지 않으므로 그 자리만 지워도 안전하다
TOKEN_RE = re.compile(r"\b(?:gh[pousr]_|github_pat_|glpat-|sk-|xox[a-z]-|AKIA)[A-Za-z0-9_-]{10,}")
PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
# 앞말로 알아보는 값: 인증·쿠키 헤더, URL 암호
SHAPE_RE = re.compile(
    r"(?P<head>(?:\b(?:proxy-)?authorization|\b(?:set-)?cookie)(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?"
    r"(?:(?:bearer|basic|token|digest)\s+)?|\bbearer\s+)|(?P<url>://[^\s/:@'\"]*:)", re.I)
# -u user:암호 · --user=… · curl -b a=b — 뒤의 셸 단어 하나를 본다
USER_FLAG_RE = re.compile(r"(?<![\w-])(?:-[a-z]*?u|--(?:proxy-)?user)(?:\s+|=|(?=\S))", re.I)
COOKIE_FLAG_RE = re.compile(r"(?<![\w-])(?:-b|--cookie)(?:\s+|=|(?=\S))")
# 이름으로 알아보는 값: KEY=값 · "key": 값 · --key 값 · sshpass -p 값
SECRET_VALUE_RE = re.compile(r"%s(?:\\?[\"'])?(?P<sep>\s*\+?[=:]\s*)|(?<![\w-])--?%s\s+|\bsshpass\s+-p\s*"
                             % (_SECRET_KEY, _SECRET_KEY), re.I)
_SUBSTITUTION = re.compile(r"\$\(|`|[<>]\(")          # 가리면 실행될 명령까지 숨는다


class Unsure(Exception):
    """비밀값의 끝을 확신할 수 없다 — 일부만 가리거나 명령을 숨기느니 TT에 올리지 않는다."""


def _close_quote(text, i, q):
    """text[i]의 따옴표 q를 닫는 위치 다음. q가 '\\"'처럼 이스케이프된 따옴표면 같은 모양으로 닫힌다."""
    m = re.compile(r"(?<!\\)" + re.escape(q)).search(text, i + len(q)) if len(q) == 2 else \
        re.compile(r"(?:\\.|[^\"\\])*\"" if q == '"' else r"[^']*'", re.S).match(text, i + 1)
    if not m:
        raise Unsure("닫히지 않은 따옴표")
    return m.end()


def _shell_quote_at(text, end):
    """text[:end]를 읽은 뒤의 따옴표 상태('' · "'" · '"')."""
    q, i = "", 0
    while i < end:
        c = text[i]
        if c == "\\" and q != "'":
            i += 2
            continue
        if c in "'\"" and q in ("", c):
            q = "" if q else c
        i += 1
    return q


def _value_end(text, i, q, loose):
    """i에서 시작하는 비밀값이 끝나는 위치. 확신할 수 없으면 Unsure."""
    def boundary(j, stop):
        if j < len(text) and not text[j].isspace() and text[j] not in stop:
            raise Unsure("값이 이어 붙어 있음")
        return j
    if text[i:i + 2] in ('\\"', "\\'"):
        return boundary(_close_quote(text, i, text[i:i + 2]), ",}])&;|" + q)
    if q:                                                # 따옴표 안의 JSON·폼·헤더·원격 명령
        if text[i:i + 1] in ("'", '"') and text[i] != q:
            return boundary(_close_quote(text, i, text[i]), ",}])&;|" + q)
        j = i
        while j < len(text) and text[j] != q and text[j] not in "&\n":
            if text[j].isspace() or text[j] in ";|":
                raise Unsure("따옴표 안에서 값의 끝이 모호함")
            j += 2 if text[j] == "\\" else 1
        if text[j:j + 1] == q:
            boundary(j + 1, ";&|)")                      # 'password=''…' 처럼 이어 붙인 값
        return j
    j = i
    while j < len(text) and not text[j].isspace() and text[j] not in ";&|<>()":
        j = _close_quote(text, j, text[j]) if text[j] in "'\"" else j + (2 if text[j] == "\\" else 1)
    if text[j:j + 1] == "(":
        raise Unsure("값 안의 괄호")
    if loose and not re.match(r"[ \t]*(?:[\n;&|]|$)", text[j:]):
        raise Unsure("값에 공백이 있을 수 있음")           # `password: a b` — 셸 대입이 아니다
    return j


def _word_end(text, i, q):
    """i가 속한 셸 단어의 끝. q는 i에서의 따옴표 상태."""
    j = i
    if q:
        m = re.compile(r"(?:\\.|[^\"\\])*\"" if q == '"' else r"[^']*'", re.S).match(text, i)
        if not m:
            raise Unsure("닫히지 않은 따옴표")
        j = m.end()
    while j < len(text) and not text[j].isspace() and text[j] not in ";&|<>()":
        j = _close_quote(text, j, text[j]) if text[j] in "'\"" else j + (2 if text[j] == "\\" else 1)
    return min(j, len(text))


def _inert_end(text, i, end, q):
    """text[i:end]가 한 덩어리 값일 때만 그 끝을 돌려준다(닫는 따옴표는 남긴다).

    공백·연산자·치환이 있으면 값이 더 이어지거나 실행될 명령이 섞인 것일 수 있다."""
    if q and text[end - 1:end] == q:
        end -= 1
    m = re.search(r"['\"]", text[i:end])
    if m and q and re.match(r"[,}\]]", text[i + m.end():end]):
        end = i + m.start()                              # 따옴표 안의 JSON — 뒤 항목은 숨기지 않는다
    elif m:
        raise Unsure("값에 따옴표가 이어 붙어 있음")
    if re.search(r"[\s;&|<>()$`\\]", text[i:end]):
        raise Unsure("값의 경계가 모호함")
    return end


def _shape_spans(text):
    """앞말·옵션으로 알아본 비밀값의 (시작, 끝)."""
    for m in SHAPE_RE.finditer(text):
        i = m.end()
        q = _shell_quote_at(text, i)
        if m.group("head") and _shell_quote_at(text, m.start()) != q:
            raise Unsure("헤더 이름과 값의 따옴표가 다름")
        if m.group("head") and not q and re.search(r"\s", m.group(0)):
            raise Unsure("따옴표 없는 헤더")
        end = _word_end(text, i, q)
        if m.group("url"):
            end = text.rfind("@", i, end)
            if end < 0:
                continue                                 # host:port
            q = ""
        yield i, _inert_end(text, i, end, q)
    flags = [(USER_FLAG_RE, ":")]
    if re.search(r"\bcurl\b", text):
        flags.append((COOKIE_FLAG_RE, "="))
    for rx, mark in flags:
        for m in rx.finditer(text):
            i = m.end()
            q = _shell_quote_at(text, i)
            end = _word_end(text, i, q)
            at = text.find(mark, i, end)
            if at < 0:
                continue                                 # sort -u · git push -u origin
            if q:
                raise Unsure("따옴표 안의 명령에 있는 암호 옵션")
            word = text[i:end]
            q = word[0] if word[0] in "'\"" and word[-1:] == word[0] else ""
            yield at + 1, _inert_end(text, at + 1, end, q)


def _value_spans(text):
    """이름으로 알아본 비밀값의 (시작, 끝)."""
    pos = 0
    for m in SECRET_VALUE_RE.finditer(text):
        if m.start() < pos:
            continue
        i, sep = m.end(), m.group("sep")
        pos = end = _value_end(text, i, _shell_quote_at(text, i), bool(sep) and sep not in ("=", "+="))
        value = text[i:end]
        name = re.match(r"[\w.-]*", m.group(0)).group(0)
        if _SUBSTITUTION.search(value):
            raise Unsure("비밀값 자리에 명령 치환")
        if re.search(r"(?:cmd|command|exec|helper|script|program)", m.group(0), re.I):
            raise Unsure("값이 실행될 명령일 수 있음")
        rest = text[:m.start()] + text[end:]
        if name and re.search(r"\$\{?!?%s\b" % re.escape(name), rest):
            raise Unsure("가린 값을 뒤에서 다시 씀")
        if re.search(r"[\s;&|<>()]", value) and re.search(r"[$`]|\beval\b|(?<!\S)-\w*c(?!\S)", rest):
            raise Unsure("가린 값이 명령으로 실행될 수 있음")
        if end > i:
            yield i, end


def mask_command(text):
    """셸 명령에서 비밀값을 가린다. 알려진 형태만 찾는다 — 모든 비밀값을 찾는다는 보장은 없다.

    모든 형태가 같은 규칙을 따른다: 값의 끝은 셸 따옴표로 정하고, 확신할 수 없으면 Unsure."""
    if PEM_RE.search(text):
        raise Unsure("개인 키 본문")
    text = TOKEN_RE.sub("***", text)
    user = any(":" in text[m.end():] for m in USER_FLAG_RE.finditer(text))
    if not (SECRET_VALUE_RE.search(text) or user or COOKIE_FLAG_RE.search(text)
            or any(m.group("head") or "@" in text[m.end():] for m in SHAPE_RE.finditer(text))):
        return text
    if "<<" in text or "$'" in text or "\\\n" in text or re.search(r"(?<!\S)#", text) \
            or _shell_quote_at(text, len(text)):
        raise Unsure("따옴표를 확실히 읽을 수 없는 명령")
    out, pos = [], 0
    for i, end in sorted([*_shape_spans(text), *_value_spans(text)]):
        if i >= pos:
            out += [text[pos:i], "***"]
        pos = max(pos, end)                              # 겹친 값은 합쳐서 모두 가린다
    return "".join(out) + text[pos:]


def mask_input(tool, value, key=""):
    """도구 입력 전체에서 비밀값을 가린 사본. JSON으로 만들기 전의 원래 값에 적용한다."""
    if SECRET_KEY_RE.fullmatch(key):
        return "***"                                     # 값이 객체·배열·숫자여도 통째로 가린다
    if isinstance(value, (dict, list)):
        # {"name": "password", "value": …} · ["--password", …] — 이름과 값이 따로 놓여 짝을 정할 수 없다
        if any(isinstance(v, str) and SECRET_NAME_RE.fullmatch(v.strip())
               for v in (value.values() if isinstance(value, dict) else value)):
            raise Unsure("비밀 항목의 이름과 값이 떨어져 있음")
        if isinstance(value, list):
            return [mask_input(tool, v) for v in value]
        return {mask_input(tool, str(k)): mask_input(tool, v, str(k)) for k, v in value.items()}
    if not isinstance(value, str):
        return value
    if tool == "Bash" and key == "command" or key.lower() in ("command", "cmd", "script"):
        return mask_command(value)
    if SECRET_VALUE_RE.search(value) or PEM_RE.search(value) or any(
            m.group("head") or "@" in value[m.end():] for m in SHAPE_RE.finditer(value)) \
            or re.search(r"\bcurl\b", value) and mask_command(value) != value:
        raise Unsure("본문에 비밀값으로 보이는 항목")       # 파일 내용 등 — 값의 끝을 정할 문법이 없다
    return TOKEN_RE.sub("***", value)


def _tt_json(method, path, body=None, timeout=10):
    headers = {"content-type": "application/json"}
    auth = bearer()
    if auth:
        headers["authorization"] = auth
    req = urllib.request.Request(TT.rstrip("/") + path, method=method, headers=headers,
                                 data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def _tool_key(ev):
    raw = json.dumps([ev.get("tool_name"), ev.get("tool_input")], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _send_close(xid, how, reason=""):
    """결말을 서버에 보내고, 서버가 확인했을 때만 기록을 지운다. 실패하면 남겨 두고 False."""
    with state() as st:
        e = st["perms"].get(str(xid))
        if e is None:
            return True
        e.setdefault("closing", {"how": how, "reason": reason})     # 먼저 정한 결말을 바꾸지 않는다
        e["tried_at"] = now()
        e = dict(e)
    how, reason = e["closing"]["how"], e["closing"]["reason"]
    base = "/issues/%s/decisions" % e["issue_id"]
    try:
        if how == "orphan":
            # 생성 응답을 못 받았다 — 서버에 만들어졌다면 아무도 기다리지 않는 decision이다
            with state() as st:
                known = set(st["perms"])
            # L0 규칙이나 빠른 답이면 이미 answered다 — 아직 반영되지 않은 것은 모두 철회한다
            lost = [r for r in _tt_json("GET", base, timeout=5)
                    if r.get("agent") == AGENT and r.get("status") in ("open", "answered")
                    and str(r.get("id")) not in known and r.get("dispatch_id") == e["dispatch_id"]
                    and r.get("question") == e["question"]]
            for r in lost:
                _tt_json("POST", "%s/%s/withdraw" % (base, r["id"]), {"reason": reason}, timeout=5)
            if not lost and now() - e["at"] < PERM_ORPHAN_S:
                return True                              # 늦게 저장될 수 있다 — 기록을 남겨 다시 찾는다
        else:
            _tt_json("POST", "%s/%s/%s" % (base, xid, how), {"reason": reason} if reason else {}, timeout=5)
    except urllib.error.HTTPError as err:
        if err.code not in (404, 409):                   # 404·409 = 서버에 이미 다른 결말이 있다
            log("decision-%s-fail #%s: %s — 뒤에 다시 보냄" % (how, xid, err))
            return False
        log("decision #%s %s — 서버 %d, 종결" % (xid, how, err.code))
    except Exception as err:  # noqa: BLE001
        log("decision-%s-fail #%s: %s — 뒤에 다시 보냄" % (how, xid, err))
        return False
    else:
        log("decision #%s %s%s" % (xid, how, " — " + reason if reason else ""))
    with state() as st:
        st["perms"].pop(str(xid), None)
    return True


def _close_perm(xid, how, reason=""):
    """decision의 결말을 정하고 보고한다. how: applied | withdraw."""
    return _send_close(xid, how, reason)


def flush_perms(force=False):
    """끝난 훅이 남긴 decision을 철회하고, 서버에 못 보낸 결말을 다시 보낸다(훅과 수신기가 함께 부른다)."""
    with state() as st:
        for e in st["perms"].values():
            if not e.get("closing") and e["phase"] in ("waiting", "writing") and not _alive(e.get("pid")):
                e["closing"] = {"how": "withdraw", "reason": "기다리던 훅이 끝남(화면에서 답했거나 중단됨)"}
        due = [x for x, e in st["perms"].items() if e.get("closing")
               and (force or now() - (e.get("tried_at") or 0) >= PERM_RETRY_S)]
    for xid in due:
        if not _send_close(xid, ""):
            break                                        # TT가 응답하지 않는 동안 훅을 오래 붙잡지 않는다


def perm_sweeper():
    while True:
        time.sleep(PERM_RETRY_S)
        try:
            flush_perms()
        except Exception as e:  # noqa: BLE001
            log("perm-sweep-error %s" % e)


def settle_permissions(ev):
    """이후 훅으로 앞선 권한 decision의 결말을 확정한다. 자기 session_id의 것만 본다.

    권한 창은 훅이 기다리는 동안에도 떠 있어 화면·원격에서 먼저 답할 수 있다. 먼저 허용되면
    claude는 훅을 끝내지 않고 늦은 출력을 버리므로, 그 도구의 PostToolUse로 알아낸다."""
    name, sid = ev.get("hook_event_name"), ev.get("session_id")
    if not read_state()["perms"]:
        return
    key = _tool_key(ev) if name == "PostToolUse" else None
    with state() as st:
        for e in st["perms"].values():
            if not sid or e.get("session_id") != sid or e.get("closing"):
                continue
            if key and e["key"] == key:
                e["closing"] = {"how": "withdraw", "reason": "화면에서 먼저 허용되어 이 답은 쓰이지 않음"}
            elif name == "Stop" and e["phase"] == "denied":
                e["closing"] = {"how": "applied", "reason": ""}   # 턴이 끝날 때까지 실행되지 않았다
            elif name == "Stop":
                e["closing"] = {"how": "withdraw", "reason": "답이 반영되지 않은 채 턴이 끝남"}
    flush_perms(force=name == "Stop")


def _permission_question(ev):
    """(질문, 맥락). 전체를 TT에 담을 수 없거나 비밀값을 확실히 가릴 수 없으면 None."""
    tool = ev.get("tool_name") or "?"
    raw = ev.get("tool_input") or {}
    if len(json.dumps(raw, ensure_ascii=False)) > 4 * PERM_CONTEXT_MAX:
        return None
    try:
        ti = mask_input(tool, raw)
    except Unsure as e:
        log("decision-unsure %s — %s" % (tool, e))
        return None
    main = str(ti.get("command") or ti.get("file_path") or ti.get("url") or ti.get("pattern") or "")
    context = json.dumps(ti, ensure_ascii=False)
    if len(context) > PERM_CONTEXT_MAX:
        return None
    q = "%s 권한 요청: %s" % (tool, main)
    if len(q) > PERM_QUESTION_MAX:
        q = q[:PERM_QUESTION_MAX] + " …(전체는 맥락)"
    return q, context


def permission_decision(ev):
    """진행 중 job의 PermissionRequest → decision을 올리고 답을 기다린다. 반환 (xid, 답) 또는 None.

    None이면 훅이 아무것도 출력하지 않아 평소 권한 창이 남는다(기본값으로 진행하지 않는다)."""
    if ev.get("tool_name") in PERM_SKIP_TOOLS:
        return None
    with state() as st:
        cur = st.get("current")
        job = st["jobs"].get(str(cur)) if cur else None
        if not job or job.get("finished_at") or human_in_control(st):
            return None
        issue_id = job["issue_id"]
    asked = _permission_question(ev)
    if asked is None:
        log("decision-skip #%s — 전체를 안전하게 보일 수 없는 요청, 평소 권한 창" % cur)
        return None
    # 올린 뒤 기록하기 전에 종료되면 decision이 열린 채 남는다 — 그 사이의 SIGTERM은 미룬다
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        d = _tt_json("POST", "/issues/%s/decisions" % issue_id,
                     {"agent": AGENT, "kind": "permission", "question": asked[0],
                      "options": ["allow", "deny"], "dispatch_id": int(cur), "context": asked[1]})
        xid = str(d["id"])
        with state() as st:
            st["perms"][xid] = {"issue_id": issue_id, "session_id": ev.get("session_id"),
                                "key": _tool_key(ev), "phase": "waiting", "pid": os.getpid(), "at": now()}
            st["waiting"] = {"hook": "PermissionRequest", "at": now(), "decision_id": d["id"],
                             "level": d.get("level"), "type": ev.get("tool_name") or "", "message": ""}
    except Exception as e:  # noqa: BLE001
        log("decision-fail #%s: %s" % (cur, e))
        if isinstance(e, urllib.error.HTTPError) and e.code < 500:
            return None                                  # 서버가 거절 — 만들어지지 않았다
        # 응답을 못 받음 — 서버에는 만들어졌을 수 있다
        with state() as st:
            st["perms"]["?%s-%d" % (cur, os.getpid())] = {
                "issue_id": issue_id, "session_id": ev.get("session_id"), "key": "", "phase": "waiting",
                "pid": os.getpid(), "at": now(), "dispatch_id": int(cur), "question": asked[0].strip(),
                "tried_at": now(), "closing": {"how": "orphan", "reason": "생성 응답을 받지 못해 기다리지 않음"}}
        return None
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)
    log("decision #%s raised (%s) #%s" % (xid, d.get("level"), cur))
    deadline, beat = now() + _f("TT_ADAPTER_DECISION_WAIT_S", 540), now()
    while d.get("status") == "open" and now() < deadline:
        time.sleep(_f("TT_ADAPTER_DECISION_POLL_S", 2))
        mine = read_state()["perms"].get(xid)
        if not mine or mine.get("closing"):
            return None                                  # 다른 훅이 결말을 확정했다
        if now() - beat >= _f("TT_ADAPTER_HEARTBEAT_S", 60):
            beat = now()                                 # 답을 기다리는 job은 멈춘 것이 아니다(KQJR)
            progress(issue_id, cur, "running")
        try:
            rows = _tt_json("GET", "/issues/%s/decisions" % issue_id)
            d = next((r for r in rows if str(r.get("id")) == xid), d)
        except Exception as e:  # noqa: BLE001 — 일시 오류는 다음 조회에서
            log("decision-poll-fail #%s: %s" % (xid, e))
    if d.get("status") != "answered" or d.get("answer") not in ("allow", "deny"):
        _close_perm(xid, "withdraw", "제한 시간 안에 답이 없어 화면의 권한 창에 맡김")
        return None
    return xid, d["answer"], d.get("level"), d.get("answered_via")


def run_permission(ev):
    """답을 받아 훅 출력으로 쓰고, 쓴 뒤에 결말을 보고한다."""
    def stop(*_):
        # claude는 화면에서 거부·중단하면 훅에 SIGTERM을 보낸다
        raise SystemExit(143)
    old = signal.signal(signal.SIGTERM, stop) if threading.current_thread() is threading.main_thread() else None
    try:
        got = permission_decision(ev)
        if got is None:
            return
        xid, answer, level, via = got
        dec = {"behavior": answer}
        if answer == "deny":
            dec["message"] = "TT decision #%s에서 거부됨(%s, %s)" % (xid, level, via or "-")
        text = json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                                  "decision": dec}}, ensure_ascii=False)
        with state() as st:
            e = st["perms"].get(xid)
            if e is None or e.get("closing"):
                return
            e["phase"] = "writing"
        # 출력에 성공한 뒤에만 반영 가능 상태로 바꾼다 — 그 사이의 SIGTERM은 미룬다
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
            with state() as st:
                if xid in st["perms"]:
                    st["perms"][xid]["phase"] = "denied" if answer == "deny" else "allowed"
        except (OSError, ValueError) as err:
            log("decision-output-fail #%s: %s" % (xid, err))
            _close_perm(xid, "withdraw", "답을 claude에 전달하지 못함")
            return
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if answer == "allow":
            _close_perm(xid, "applied")
        # 거부는 여기서 확정하지 않는다 — 화면에서 먼저 허용했을 수 있다(settle_permissions)
    except SystemExit:
        with state() as st:
            mine = {x: e["phase"] for x, e in st["perms"].items()
                    if e.get("pid") == os.getpid() and not e.get("closing")}
        for x, phase in mine.items():
            if phase == "allowed":
                _close_perm(x, "applied")
            elif phase != "denied":
                _close_perm(x, "withdraw", "화면에서 거부하거나 중단함")
        raise
    finally:
        if old is not None:
            signal.signal(signal.SIGTERM, old)


def adopt_config():
    """훅 프로세스: 환경변수로 주지 않은 설정은 수신기가 상태에 남긴 값을 쓴다."""
    global TT, TARGET, AGENT, MACHINE, TMUX, SECRET_FILE, HUMAN_HOLD_S
    cfg = read_state().get("config") or {}
    # 5JF5: 보류 시간도 수신기(서비스 환경) 값을 따른다 — 훅은 claude 프로세스 환경에서 돈다
    # 리뷰 17602: 0도 유효한 설정 — `or`로 기본값에 치환하지 않는다
    hold = cfg.get("human_hold_s")
    HUMAN_HOLD_S = _f("TT_ADAPTER_HUMAN_HOLD_S", HUMAN_HOLD_DEFAULT_S if hold is None else hold)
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
        settle_permissions(ev)
    except Exception as e:  # noqa: BLE001
        log("settle-error %s: %s" % (ev.get("hook_event_name"), e))
    try:
        action = on_hook(ev)
        if ev.get("hook_event_name") == "PermissionRequest" and not action.startswith("ignored"):
            run_permission(ev)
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
