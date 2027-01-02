#!/usr/bin/env python3
"""TT dispatch -> tmux agent runner (TT issue M3B6TNYJ-JJCM, spec t_27ca1582).

tt-dispatch-adapter.py의 수신 골격(Bearer+X-Tt-Dispatch 검증, 즉시 200, idempotency
장부)을 그대로 계승하되, dispatch의 처리 대상을 Kanban 카드 생성/steer에서
tmux agent 실행으로 바꾼 단일 파일 러너다. 표준 라이브러리만 쓴다.

규칙 요약 (RUNTIME-SPEC 기준):
- secret 파일(~/.hermes/tt-runner.secret) 부재 = 기동 실패 (fail-closed, 어댑터와 다르게).
- 바인딩: tailnet IP 또는 127.0.0.1만. 0.0.0.0 거부.
- 장부 키 "<issue_id>#<dispatch_id>" 단일 실행 게이트 — webhook/polling 공통 진입점,
  선점 실패는 DUP-SKIP. 단 done 런에 동일 키 재전송이 오면 message 첫 줄의 리뷰 대상
  sha(PR #n @ sha8)를 비교해 달라졌을 때만 새 회차로 재실행한다(think-tank#46).
- message는 셸 인자로 절대 interpolate하지 않는다: 첫 실행은 stdin 파일, 계속 재지시는
  메시지 파일을 쓰고 Pane 안에서 "$(cat 파일)" 형태로만 읽는다.
- 파괴적 패턴이면 실행 보류(held) + TT 승인 요청 코멘트. 서버가 사람 승인 암구호를
  확인한 승인(payload human_approval, `tt approve`)까지 시작하지 않는다(P34D).
- 로그/코멘트에 secret 값 미기재(mask 처리).
"""
import fcntl
import hashlib
import glob
import json
import os
import queue
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_state  # 상태기계 — 전이표 유일 결정 지점 (TT 개선#1)

STATE_DIR = os.path.expanduser(os.environ.get("TT_RUNNER_STATE",
                                              "~/.local/state/tt-runner"))
RUNS_PATH = os.path.join(STATE_DIR, "runs.json")
RUNTIME_DIR = os.path.join(STATE_DIR, "runs")
INBOX_DIR = os.path.join(STATE_DIR, "inbox")
LOG_PATH = os.path.join(STATE_DIR, "runner.log")
SECRET_PATH = os.path.expanduser(os.environ.get("TT_RUNNER_SECRET",
                                                "~/.hermes/tt-runner.secret"))
REGISTRY_PATH = os.path.expanduser(os.environ.get("TT_RUNNER_REGISTRY",
                                                  "~/.config/tt-runner/agents.json"))
BIND = os.environ.get("TT_RUNNER_BIND", "127.0.0.1")
PORT = int(os.environ.get("TT_RUNNER_PORT", "7796"))
TT = os.environ.get("TT_URL", "").rstrip("/")
# 6C4D: 에이전트 세션 PATH에 보장할 tt CLI 설치 위치(install.sh 기본 ~/.local/bin)
TT_CLI_DIR = os.environ.get("TT_CLI_DIR") or os.path.expanduser("~/.local/bin")
# 코멘트 본문 상한 — 서버(service.record_progress)도 같은 길이로 자른다
COMMENT_MAX = 4000
RUNNER_NAME = os.environ.get("TT_RUNNER_NAME", "runner")
RUNNER_SELF = os.environ.get("TT_RUNNER_SELF", os.path.abspath(__file__))
PY = sys.executable or "/usr/bin/python3"
POLL_INTERVAL_S = int(os.environ.get("TT_RUNNER_POLL", "60"))
WATCH_INTERVAL_S = 5
# 진행 투영 주기 (TT M3EREF97-FXWQ): 지문 변경 시에는 즉시, 그 외에는 이 주기로 POST.
PROGRESS_S = int(os.environ.get("TT_RUNNER_PROGRESS_S", "30"))
DEFAULT_TIMEOUT_S = 1800
OVERRIDE_KEYS = {"model", "reasoning", "workspace", "continue_session"}
APPROVE_WORDS = {"승인", "approve"}
# notify 전달 (TT M8Y40HQ7-J53H): 서버가 notify_hook 에이전트 base_url(=이 러너)로 보내는
# x-tt-command: notify(정체·Level4)를 Hermes API 서버(OpenAI 호환 chat/completions) 턴으로
# 넘긴다. URL 미설정 머신은 501 — 받지도 않은 알림을 받은 척하지 않는다.
NOTIFY_URL = os.environ.get("TT_RUNNER_NOTIFY_URL", "").rstrip("/")
NOTIFY_KEY_FILE = os.path.expanduser(os.environ.get("TT_RUNNER_NOTIFY_KEY_FILE",
                                                    "~/.hermes/api_server_key"))
NOTIFY_MODEL = os.environ.get("TT_RUNNER_NOTIFY_MODEL", "hermes-agent")
NOTIFY_TIMEOUT_S = int(os.environ.get("TT_RUNNER_NOTIFY_TIMEOUT_S", "900"))
NOTIFY_DEDUP_S = int(os.environ.get("TT_RUNNER_NOTIFY_DEDUP_S", "300"))
NOTIFY_MAX_PER_HOUR = int(os.environ.get("TT_RUNNER_NOTIFY_MAX_PER_HOUR", "12"))
NOTIFY_QUEUE_MAX = 20
# 서버가 dispatch message 뒤에 붙이는 섹션 마커 — 원본 지시문 복원 경계(2NHN).
_ATTACH_MARKERS = ("\n\n[standing orders]", "\n\n[brief]")


def instruction_of(p):
    """게이트·승인 판정 대상 지시문 — 서버 첨부(standing orders·brief) 제외(2NHN).

    서버는 dispatch payload에 instruction(첨부 전 원본)을 실어준다. 구 서버처럼
    필드가 없으면 본문 첫 섹션으로 폴백한다. 에이전트 전달 본문은 기존대로
    message 전체다 — 이 함수는 판정에만 쓴다."""
    if p.get("instruction") is not None:
        return p.get("instruction") or ""
    msg = p.get("message") or ""
    cut = len(msg)
    for marker in _ATTACH_MARKERS:
        i = msg.find(marker)
        if i != -1:
            cut = min(cut, i)
    return msg[:cut]


def is_approval(message):
    """승인 판정 — 첫 줄 정확 일치만(2NHN).

    서버가 모든 발령에 brief를 붙이므로 전문 일치('승인')는 달성 불가능했다 —
    첫 줄이 '승인'/'approve'(대소문자 무시)이거나 '승인 #<dispatch_id>' 형태면
    승인으로 본다. 접두 일치는 금지 — "approve the PR…" 같은 일반 지시가 해제로
    오판된다. 반환: (승인 여부, 지정 dispatch_id|None)."""
    first = (message or "").strip().split("\n", 1)[0].strip()
    m = re.match(r"^(?:승인|approve)(?:\s+#(\d+))?$", first, re.IGNORECASE)
    if not m:
        return False, None
    return True, int(m.group(1)) if m.group(1) else None
# 파괴적 패턴 게이트는 지시문 원본(instruction — 서버 첨부 제외)만 검사한다(2NHN).
# 아래는 진성 파괴적 지시 패턴 목록. 카드 brief 본문은 검사 대상이 아니다(에이전트는
# 카드를 읽는다) — brief VERIFY의 생성물 정리 명령까지 보류하지 않는다(8G41 실측).
DESTRUCTIVE = [
    r"rm\s+(-[a-z]*\s+)*-?[rRf]", r"\bgit\s+push\b", r"\bsudo\b",
    r"\bdrop\s+(table|database|schema)\b", r"\bmkfs\b", r"\bkillall\b",
    r"\blaunchctl\s+(unload|remove|bootout)\b", r"\bgit\s+reset\s+--hard\b",
    r"\bgit\s+clean\s+-[a-z]*f", r">\s*/dev/disk", r"\bshutdown\b", r"\breboot\b",
    r"\bchmod\s+-R\s+777\b", r"\bDELETE\s+FROM\b", r"\bdocker\s+(system\s+prune|volume\s+prune)\b",
]
# 입력/승인 요구 시그니처 (M3BZS1G3-VNQH ①): exit!=0일 때만 판정 — 성공 출력에
# 단어가 그냥 등장하는 오검지를 막는다. 기본값 초안: 사용자 승인 후 확정.
INPUT_SIGNATURES = [
    r"\brequires? (your )?approval\b",
    r"\bapproval (required|needed)\b",
    r"\bwaiting for (your )?(input|approval|response|answer)\b",
    r"\bneeds? (your )?(input|approval|confirmation)\b",
    r"\bpermission (required|needed)\b",
    r"\bdo you want to (allow|proceed|continue)\b",
    r"\bplease (approve|confirm|respond|answer)\b",
    r"\[[Yy]/[Nn]\]|\([Yy]/[Nn]\)|\[[Yy]es/[Nn]o\]",
    r"\bpress (any key|enter) to (continue|proceed)\b",
    r"\bneeds_input\b|\bneeds_approval\b|\bexternal_permission\b",
]
# stall 무음 임계 (M3BZS1G3-VNQH ②): wall-clock TIMEOUT과 별개.
# 기본 600s 무음 → STALL 코멘트(+pane tail), 거기서 600s 더 무음 → kill.
HEARTBEAT_DIR = os.path.join(RUNTIME_DIR, "heartbeats")
STALL_SILENCE_S = int(os.environ.get("TT_STALL_SILENCE_S", "600"))
STALL_KILL_AFTER_S = int(os.environ.get("TT_STALL_KILL_AFTER_S", "600"))
# KQJR: 에이전트 도구 실행 중(PreToolUse 후 PostToolUse 전) pane 무음을 STALL로 세지 않는 상한
AGENT_TOOL_MAX_S = int(os.environ.get("TT_AGENT_TOOL_MAX_S", "3600"))
# credential 격리 (M3BZS1G3-VNQH ④): agent CLI 자식 env에서 제거할 이름 패턴 —
# 기본값 초안. 특정 CLI가 실제로 필요로 하는 키는 레지스트리 env_extra로 opt-in.
SECRET_ENV_RE = re.compile(r"(SECRET|TOKEN|PASSWORD|CREDENTIAL|API_?KEY|ACCESS_KEY|PRIVATE_KEY)", re.I)
SECRET_ENV_DROP_PREFIX = ("TT_RUNNER_",)
# tmux 서버 socket 분리(smoke가 실 서버 세션과 충돌하지 않게); 미설정=기본 서버.
TMUX_SOCK = os.environ.get("TT_TMUX_SOCKET") or ""
_secret_cache = None


def tmux_cmd(*args):
    return ["tmux"] + (["-L", TMUX_SOCK] if TMUX_SOCK else []) + [str(a) for a in args]


def tmux_run(*args, **kw):
    return subprocess.run(tmux_cmd(*args), **kw)


# ---------- 기본 유틸 ----------

def ensure_dirs():
    for d in (STATE_DIR, RUNTIME_DIR, INBOX_DIR):
        os.makedirs(d, exist_ok=True)


def load_secret(fail_closed=True):
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache
    try:
        with open(SECRET_PATH) as f:
            v = f.read().strip()
    except FileNotFoundError:
        v = ""
    if not v and fail_closed:
        log("FATAL secret missing at %s — refusing to start (fail-closed)" % SECRET_PATH)
        sys.exit(3)
    _secret_cache = v
    return v


def mask(text):
    """어떤 출력에도 secret 값을 남기지 않는다."""
    sec = load_secret(fail_closed=False)
    if sec and text and sec in text:
        text = text.replace(sec, "***")
    return text


def log(msg):
    line = "%s %s" % (time.strftime("%F %T"), mask(str(msg)))
    try:
        ensure_dirs()
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def machine_name():
    try:
        return load_registry().get("machine") or socket.gethostname().split(".")[0]
    except Exception:
        return socket.gethostname().split(".")[0]


# ---------- TT 클라이언트 (브리지 미import, 자체 최소) ----------

def tt_http(method, path, payload=None, timeout=15, auth=False):
    if not TT:
        raise RuntimeError("TT_URL not set")
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    headers = {"content-type": "application/json"}
    if auth:
        # M3B5JHGP: pending inbox 등 소유 채널은 Bearer 러너 시크릿 — 공개 읽기와 구분
        headers["authorization"] = "Bearer " + load_secret()
    req = urllib.request.Request(TT + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body) if body else None


def tt_http_raw(method, path, payload=None, auth=False):
    try:
        return tt_http(method, path, payload, auth=auth)
    except urllib.error.HTTPError as e:
        return {"HTTP": e.code, "detail": e.read().decode("utf-8", "replace")[:200]}
    except Exception as e:
        return {"HTTP": 0, "detail": "%s: %s" % (type(e).__name__, e)}


def _status_comment(issue_id, body):
    """VMS0(M53PBEWX-VMS0) — 반복 상태 댓글은 카드 타임라인 대신 러너 로그로.
    시작/계속 같은 정기 상태는 progress 투영(dispatches 레코드)이 이미 기록한다.
    실패 등 종단 상태는 여전히 tt_comment로 카드에 남긴다. 되돌림: TT_RUNNER_STATUS_COMMENTS=1"""
    if os.environ.get("TT_RUNNER_STATUS_COMMENTS", "0") == "1":
        return tt_comment(issue_id, body)
    log("CARD-COMMENT-SUPPRESSED %s" % mask(body)[:160])
    return None


def tt_comment(issue_id, body):
    author = os.environ.get("TT_AGENT", "runner@" + machine_name())
    r = tt_http_raw("POST", "/issues/%s/comments" % issue_id,
                    {"author": author, "body": mask(body)[:COMMENT_MAX]})
    if isinstance(r, dict) and r.get("HTTP") not in (None, 0):
        log("TT-COMMENT-FAIL #%s HTTP %s" % (issue_id, r["HTTP"]))
    return r


def tt_progress(issue_id, dispatch_id, payload):
    """진행 투영 POST (TT M3EREF97-FXWQ): dispatch 레코드만 갱신하는 쓰기.
    deliver()의 헤더 규약 상속(X-Tt-Dispatch + Bearer 자기 secret). best-effort —
    200만 성공으로 보고 나머지(HTTP 4xx/타임아웃/오프라인)는 조용히 무시·무재시도."""
    if not TT:
        return False
    try:
        data = json.dumps(payload, ensure_ascii=False).encode()
        req = urllib.request.Request(
            TT + "/issues/%s/dispatches/%s/progress" % (issue_id, dispatch_id),
            data=data, method="POST",
            headers={"content-type": "application/json",
                     "x-tt-dispatch": str(dispatch_id)})
        sec = load_secret(fail_closed=False)
        if sec:
            req.add_header("authorization", "Bearer " + sec)
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return True
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return "stale"  # 서버 attempt CAS 거부 — 이전 회차 보고 (TT 개선#1 요구 2)
        return False  # 기타 4xx/5xx — best-effort 무시(기존 규약)
    except Exception:
        return False  # 타임아웃·오프라인 — 무재시도(기존 규약)


def progress_projection(ent, state, tail=None, session=None, comment=None):
    """장부 ent → 서버 진행 투영 한 발. 코멘트 경로와 완전 분리(코멘트 수 변화 0).

    comment는 종료 상태(finished/failed) 전용 완료 보고 본문(R3) — 서버가 attempt
    CAS와 같은 트랜잭션에서 코멘트로 접수한다. 409면 코멘트도 기록되지 않는다.

    반환: True(2xx) | "stale"(409 — 서버 attempt CAS가 이전 회차 보고로 거부) |
    False(기타 실패 — 기존 best-effort 규약). 종료 상태 보고 전 CAS 게이트로
    쓰려면 반환값을 존중할 것."""
    payload = {"state": state, "machine": machine_name(),
               "session": session or ent.get("session") or "",
               "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    if tail is not None:
        payload["tail"] = tail
    if comment is not None:
        # tt_comment와 동일한 마스킹·절단·작성자 규약 (시크릿 미기재 불변식)
        payload["comment"] = mask(comment)[:COMMENT_MAX]
        payload["author"] = os.environ.get("TT_AGENT", "runner@" + machine_name())
    return tt_progress(ent["issue_id"], ent["dispatch_id"], payload)


def _project_with_retry(ent, state, comment):
    """통합 종료 접수 재시도(R3 후속) — 완료 코멘트는 반드시 CAS 경유 접수를 우선
    시도한다. 순단성 통신 실패가 claim 창을 만들지 않게 3회까지 재시도하고, 모두
    실패(서버 다운)했을 때만 기존 best-effort 코멘트로 폴백한다. 서버 다운 구간에는
    claim도 불가하므로 폴백이 증거를 오염할 창은 서버가 그 사이 정확히 회복되는
    경우뿐이다(문서화된 잔여 위험)."""
    proj = False
    for i in range(3):
        proj = progress_projection(ent, state, comment=comment)
        if proj is not False:
            return proj
        if i < 2:
            time.sleep(0.5)
    return proj


def _pending_path(key, session=None):
    """pending 보고 경로 — 회차(세션)별 불변 파일 (리뷰 R12). issue#dispatch만으로
    묶으면 이전 보고 flush의 늦은 성공이 다음 회차 보관 파일을 덮어쓰거나 지운다.
    세션명은 회차 고유(재회차 접미 포함)라 파일이 겹치지 않는다."""
    base = key.replace("#", "_")
    if session:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(session))
        return os.path.join(RUNTIME_DIR, "%s.%s.pending.json" % (base, safe))
    return os.path.join(RUNTIME_DIR, base + ".pending.json")


def _store_pending_report(key, state, comment, ent):
    """종료 보고 접수 실패 시 로컬 보관 (리뷰 R3) — 기존 best-effort /comments
    폴백은 CAS를 우회해 이전 회차 보고를 새 회차에 접수할 수 있다(403/404/5xx도
    False에 포함). 대신 대상 식별자(issue/dispatch/session)를 파일로 보존하고
    watch_once가 CAS 경유(progress)로 재전송한다. 접수되거나(200) 회차 이동으로
    거부되면(409) 파일을 정리한다. 장부 엔트리와 독립 — 소실·재회차와 무관하게
    서버 CAS가 유일 판정이다."""
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    with open(_pending_path(key, ent.get("session")), "w") as f:
        json.dump({"key": key, "state": state, "comment": comment,
                   "issue_id": ent.get("issue_id"),
                   "dispatch_id": ent.get("dispatch_id"),
                   "session": ent.get("session") or "",
                   "ts": time.time()}, f, ensure_ascii=False)
    log("REPORT-PENDING key=%s — 종료 보고 접수 실패, CAS 재전송 대기" % key)


def _flush_pending_reports():
    """보관된 종료 보고 재전송 (리뷰 R3) — 반드시 progress(CAS) 경로로만.
    200(접수) 또는 409(stale — 회차 이동, 억제가 옳음)면 파일 정리,
    여전히 실패면 다음 순회에 재시도한다."""
    for path in glob.glob(os.path.join(RUNTIME_DIR, "*.pending.json")):
        try:
            with open(path) as f:
                p = json.load(f)
            ent = {"issue_id": p.get("issue_id"), "dispatch_id": p.get("dispatch_id"),
                   "session": p.get("session") or ""}
            if not ent["issue_id"] or not ent["dispatch_id"]:
                os.remove(path)
                continue
            proj = progress_projection(ent, p["state"], comment=p["comment"])
            if proj is True or proj == "stale":
                os.remove(path)
                log("REPORT-FLUSH key=%s proj=%s" % (p["key"], proj))
        except Exception as e:
            log("REPORT-FLUSH-ERROR %s: %s" % (os.path.basename(path), type(e).__name__))


def _terminal_recorded(ent, state):
    """종료 투영이 서버에 기록됐는지 재확인(R3) — 응답 유실(타임아웃 후 커밋) 시
    완료 코멘트 중복 발행을 막는다. 서버 200 + run_state 일치 시 True."""
    try:
        r = tt_http_raw("GET", "/issues/%s/dispatches" % ent["issue_id"])
        rows = r if isinstance(r, list) else (r or {}).get("dispatches") or []
        for row in rows:
            # 리뷰 R11 — 보고 접수 회차 일치까지 대조: 이전 회차 terminal 기록을 새
            # 회차 접수 성공으로 오인하면 새 회차 보고가 영구 소실된다.
            if (row.get("id") == ent.get("dispatch_id")
                    and row.get("run_state") == state
                    and (row.get("report_session") or "") == (ent.get("session") or "")):
                return True
    except Exception:
        pass
    return False


# ---------- 레지스트리 ----------

def load_registry():
    with open(REGISTRY_PATH) as f:
        reg = json.load(f)
    if not isinstance(reg.get("agents"), dict) or not reg["agents"]:
        raise RuntimeError("registry has no agents: " + REGISTRY_PATH)
    return reg


_tailnet_cache = None


def tailscale_ok():
    """permission all 승인용 tailnet 소속 검사(결과 캐시). tailscale 없는 머신=비-tailnet."""
    global _tailnet_cache
    if _tailnet_cache is not None:
        return _tailnet_cache
    ok = False
    if shutil.which("tailscale"):
        r = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10)
        ok = r.returncode == 0 and any(l.strip().startswith("100.") for l in r.stdout.splitlines())
    _tailnet_cache = ok
    return ok


def resolve_profile(payload):
    """dispatch.payload.agent -> 레지스트리 프로필. 미등록이면 None.
    permission all은 tailnet 확인 머신에서만 성립, 아니면 ask(auto)로 강등."""
    reg = load_registry()
    name = str(payload.get("agent") or "")
    prof = reg["agents"].get(name)
    if prof is None:
        return None
    prof = dict(prof)
    prof["profile_name"] = name
    if prof.get("binary") and not shutil.which(os.path.expanduser(prof["binary"])):
        log("NO-BINARY profile=%s binary=%s (미설치 CLI는 실행 금지)" % (name, prof["binary"]))
        return None
    if prof.get("permission_mode") == "all" and not tailscale_ok():
        prof["permission_mode"] = "auto"
        log("PERM-DOWNGRADED profile=%s all->auto (tailnet 미확인)" % name)
    return prof


CODEX_PERM_ARGS = {
    "read": ["-s", "read-only"],
    # codex>=0.159: --approve-for-me가 workspace-write 샌드박스를 내포 → -s와 병용 불가 (충돌 exit=2)
    "auto": ["--approve-for-me"],
    "all": ["-s", "danger-full-access", "--dangerously-bypass-approvals-and-sandbox"],
}


# codex는 첫 "=" 앞을 앞뒤 공백만 떼고 점에서 나눈다(따옴표는 보지 않는다). 첫 이름은 정해진 설정 이름이고
# 뒤 이름과 값에는 어떤 글자든 올 수 있다. codex 0.180.0에 직접 넣어 맞춘 규칙이다(리뷰 24701·24727·24738).
CODEX_FIRST_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
# 탭을 뺀 제어문자(TOML이 금지, 줄바꿈 포함)와 인자로 넘길 수 없는 반쪽 서로게이트
CODEX_BAD_CHAR_RE = re.compile("[\\x00-\\x08\\x0a-\\x1f\\x7f\\ud800-\\udfff]")


def codex_override_ok(v):
    if not isinstance(v, str) or "=" not in v or CODEX_BAD_CHAR_RE.search(v):
        return False
    first, *rest = v.split("=", 1)[0].strip().split(".")
    return bool(CODEX_FIRST_NAME_RE.fullmatch(first)) and all(map(_codex_name_ok, rest))


def _codex_name_ok(name):
    """비지 않았고, 따옴표로 시작하거나 끝나면 그 이름 안에서 같은 따옴표로 닫힌다.
    a."b.c"는 점에서 `"b`와 `c"`로 잘려 codex가 멈춘다."""
    ends = {name[:1], name[-1:]} & {'"', "'"}
    return bool(name.strip()) and (not ends or (len(name) > 1 and name[0] == name[-1]))


def codex_override_args(prof):
    """WMJY: 레지스트리 codex_overrides(["key=value", …]) → ["-c", "key=value", …].

    못 쓰는 값은 빼고 로그에 남긴다(값은 적지 않는다). 실행은 계속한다."""
    if prof.get("driver", "codex") != "codex" or "codex_overrides" not in prof:
        return []
    vals = prof["codex_overrides"]                   # 명시적 null도 잘못된 형식이다
    name = prof.get("profile_name")
    if not isinstance(vals, list):
        log("CODEX-OVERRIDE agent=%s codex_overrides 무시: 목록이 아님(%s)" % (name, type(vals).__name__))
        return []
    args = []
    for i, v in enumerate(vals):
        if codex_override_ok(v):
            args += ["-c", v]
        else:
            log("CODEX-OVERRIDE agent=%s codex_overrides[%d] 무시: 한 줄 key=value 문자열이 아님" % (name, i))
    return args


def build_argv(prof, opts, out_file):
    """message는 argv에 넣지 않는다(stdin 파일 또는 pane 파일 읽기). 반환: argv 리스트."""
    binary = os.path.expanduser(prof.get("binary", ""))
    driver = prof.get("driver", "codex")
    argv = [binary]
    if driver == "codex":
        argv += ["exec", "-"]  # prompt는 stdin('-')으로 — 셸 interpolate 없음
        perm = prof.get("permission_mode", "read")
        argv += CODEX_PERM_ARGS.get(perm, CODEX_PERM_ARGS["read"])
        argv += codex_override_args(prof)  # 모델·reasoning보다 앞: 발령의 #opts가 이긴다
        if opts.get("model") or prof.get("model"):
            argv += ["-m", str(opts.get("model") or prof["model"])]
        rs = opts.get("reasoning") or prof.get("reasoning")
        if rs:
            argv += ["-c", "model_reasoning_effort=%s" % rs]
        if out_file:
            argv += ["--output-last-message", out_file]
        argv += ["--skip-git-repo-check"]
    else:  # plain/opencode류: auto_args + stdin 파일은 미지원 → 메시지는 마지막 argv(무셸)
        argv += list(prof.get("auto_args", []))
    return argv


# ---------- 장부 (원자적 check-and-set) ----------

@contextmanager
def ledger_lock():
    ensure_dirs()
    f = open(os.path.join(STATE_DIR, "runs.lock"), "a+")
    fcntl.flock(f, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def load_runs():
    try:
        with open(RUNS_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_runs(runs):
    os.makedirs(os.path.dirname(RUNS_PATH), exist_ok=True)  # 신규 상태 dir 자기충족
    tmp = RUNS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(runs, f, ensure_ascii=False, indent=1)
    os.replace(tmp, RUNS_PATH)


def run_key(p):
    return "%s#%s" % (p["issue_id"], p["dispatch_id"])


# think-tank#46 제안 A: 리뷰 대상 sha는 message 첫 줄의 'PR #n (repo) @ sha8' 계약 형식.
# harvest 마커 'PR#n@sha8'도 커버. 본문 어디든 대상이 아닌 sha(베이스·이전 판정 등)가
# 섞이므로 첫 줄로 한정한다.
TARGET_SHA_RE = re.compile(r"PR\s*#\d+[^@\n]*@\s*([0-9a-f]{7,40})(?![0-9a-f])")


def target_sha(message):
    """dispatch message의 리뷰 대상 sha. 없으면 None — 비리뷰 재전송은 기존 동작 유지."""
    first = (message or "").split("\n", 1)[0]
    m = TARGET_SHA_RE.search(first)
    return m.group(1) if m else None


def _target_note(new_sha, old_sha):
    """DUP-SKIP 사유용 대상 비교 요약 (제안 C 가시화)."""
    if new_sha and old_sha:
        return ("동일 %s" % new_sha) if new_sha == old_sha else ("불일치 %s→%s" % (old_sha, new_sha))
    if new_sha:
        return "신규 %s (기존 기록 없음)" % new_sha
    if old_sha:
        return "메시지에 대상 없음 (기존 %s)" % old_sha
    return "메시지에 대상 sha 없음"


def _clear_round_artifacts(key):
    """재검토 회차 시작 전 이전 회차 아티팩트 제거 (think-tank#46).

    장부 키를 회차 간 공유하므로 잔여 .done/.exit가 남으면 watch_once가 새 런을
    즉시 finalize해버리고 .log/.out은 회차 출력을 섞는다.
    """
    base = os.path.join(RUNTIME_DIR, key.replace("#", "_"))
    try:
        os.remove(heartbeat_path(key))
    except OSError:
        pass
    for suffix in (".done", ".exit", ".out", ".log", ".msg"):
        try:
            os.remove(base + suffix)
        except OSError:
            pass


def claim_dispatch(p, ctx_session=None, ctx_alive=False):
    """webhook/polling 공통 단일 게이트: 성공 시 (True, session, deferred).

    회차 결정(선점)은 이 함수 안에서 '한 번' 수행된다(PR#47 리뷰 R1 3차 — 응답과
    실행이 동일 선점 결과 공유): lock 안에서 장부를 읽고, 완료 감시자가 아직
    반영하지 못한 물리적 완료(.done 마커, rc=0)를 흡수한 뒤 재회차·중복을 판정하고,
    신규 키의 세션명(ctx 계속 여부)도 lock 안에서 확정한다. 반환 session은 선점에
    성공한 경로에서 확정된 장부 세션(재회차 접미 포함), 중복이면 None.

    think-tank#46: 동일 (issue, dispatch_id) 재전송이라도 기존 런이 done이고 message의
    리뷰 대상 sha가 달라졌으면 새 회차로 재실행한다(재검토 체인 정지 방지). 재회차
    세션명은 <기본명>-<sha8>-r<회차> — 회차 번호까지 붙여 sha 재방문(A→B→C→B)에서도
    keep_shell로 생존한 과거 세션과 충돌하지 않는다(PR#47 리뷰 R2). 이전 회차
    런타임 아티팩트는 지운다. 그 외 중복은 DUP-SKIP하되 사유에 대상 불일치 여부를
    명시하고(제안 C), done이 아닌 상태에서 대상 불일치 재전송이 오면 TT 코멘트로 1회
    가시화한다. 서버가 재요청마다 새 dispatch id를 발급하는 방안(제안 B)은 미구현 —
    probe가 회차별 새 id를 쓰면 이 보상 경로는 평상시 발동하지 않는다.

    deferred: 선점 결정이 미룬 네트워크 부수효과 목록(("comment", issue, body) |
    ("finalize", key, ent, rc)) — /hook 즉시 200 경로에서 TT HTTP 호출을 피하기 위해
    호출자가 200 이후에 발행한다(run_deferred). lock 점유 중 네트워크 금지.
    """
    key = run_key(p)
    deferred = []
    with ledger_lock():
        runs = load_runs()
        if key in runs:
            prev = runs[key]
            # 완료 감시자 전환 흡수: .done 마커는 이미 있으나 장부가 running이면
            # 결정 전에 done으로 전환한다 — 마커와 장부가 갈라진 창(WATCH_INTERVAL_S
            # 이하)에서 선점이 옛 상태를 읽어 응답·실행이 갈라지는 경합 제거(PR#47
            # 리뷰 R1 3차). 실패(rc!=0)는 blocked/failed 분류가 tail 분석을 필요로
            # 하므로 감시자 몫으로 남긴다 — finalize와 동일한 조건만 흡수한다.
            if prev.get("status") in run_state.REPORTABLE:
                base = key.replace("#", "_")
                if os.path.exists(os.path.join(RUNTIME_DIR, base + ".done")):
                    try:
                        with open(os.path.join(RUNTIME_DIR, base + ".exit")) as f:
                            rc = int(f.read().strip())
                    except Exception:
                        rc = 0
                    if rc == 0:
                        # 보고 소유권 claim (PR#47 리뷰 R3): 감시자가 finalize 안에서
                        # 이미 소유했다면 흡수는 전환만 하고 보고를 중복 실행하지 않는다
                        # — 같은 lock 안의 check-and-set이 유일한 결정 지점이다.
                        rid = _round_id(prev)
                        owns_report = not (rid is not None
                                           and prev.get("claimed_report") == rid)
                        # 상태기계: running/stalled → finalizing → done (흡수는 즉시
                        # 종료 보고 경로와 동일한 전이를 통과 — 전이표 유일 결정)
                        if prev.get("status") != "finalizing":
                            run_state.transition(prev, "finalizing")
                        run_state.transition(prev, "done", exit=0, ended=time.time(),
                                             detail="finalize-absorbed")
                        if owns_report and rid is not None:
                            prev["claimed_report"] = rid
                        save_runs(runs)
                        log("ABSORB-DONE dispatch#%s (key=%s) 마커 선반영 — 감시자 전환 흡수%s"
                            % (p["dispatch_id"], key,
                               "" if owns_report else " (보고는 감시자 소유)"))
                        if owns_report:
                            # 요약은 지금 포착 — 재회차 경로가 이전 회차 아티팩트를 지우기 전
                            deferred.append(("finalize", key, dict(prev), 0, _run_summary(key)))
            new_sha = target_sha(p.get("message", ""))
            old_sha = prev.get("target_sha") or target_sha(prev.get("message", ""))
            if prev.get("status") == "done" and new_sha and old_sha and new_sha != old_sha:
                round_no = (prev.get("round") or 1) + 1
                # 세션명은 new_session_name 기준으로 회차 고유하게 재계산한다(R2):
                # 전달된 ctx 세션은 이전 회차일 수 있고, 거기 접미를 붙이면 회차가
                # 거듭될수록 이름이 길어지고 재방문 시 충돌한다.
                session = round_session_name(new_session_name(p), new_sha[:8], round_no)
                log("RE-ROUND dispatch#%s (key=%s) 대상 %s→%s — 재실행"
                    % (p["dispatch_id"], key, old_sha, new_sha))
                runs[key] = {"status": "queued", "issue_id": str(p["issue_id"]),
                             "dispatch_id": p["dispatch_id"], "agent": str(p.get("agent") or ""),
                             "message": p.get("message", ""), "context_in": p.get("context", ""),
                             "instruction": instruction_of(p),
                             "work_contract": p.get("work_contract"),
                             "execution_attempt": p.get("execution_attempt", 0),
                             "opts": p.get("_opts") or {},
                             "session": session, "ts": time.time(),
                             "target_sha": new_sha, "prev_sha": old_sha, "round": round_no}
                save_runs(runs)
                _clear_round_artifacts(key)
                return True, session, deferred
            log("DUP-SKIP dispatch#%s (key=%s status=%s, 대상 %s)"
                % (p["dispatch_id"], key, prev.get("status"), _target_note(new_sha, old_sha)))
            flagged = bool(new_sha and old_sha and new_sha != old_sha)
            if flagged and not prev.get("mismatch_notified"):
                prev["mismatch_notified"] = True
                save_runs(runs)
                deferred.append(("comment", str(p["issue_id"]),
                                 "runner:%s dispatch#%s DUP-SKIP — 재전송 요청이 기존 dispatch와 대상 불일치"
                                 "(%s→%s). status=%s라 재실행하지 않음; 진행 상태 확인 필요 (장부:%s)"
                                 % (machine_name(), p["dispatch_id"], old_sha, new_sha,
                                    prev.get("status"), key)))
        else:
            session = ctx_session if ctx_alive else new_session_name(p)
            runs[key] = {"status": "queued", "issue_id": str(p["issue_id"]),
                         "dispatch_id": p["dispatch_id"], "agent": str(p.get("agent") or ""),
                         "message": p.get("message", ""), "context_in": p.get("context", ""),
                         "instruction": instruction_of(p),
                         "work_contract": p.get("work_contract"),
                         "execution_attempt": p.get("execution_attempt", 0),
                         "opts": p.get("_opts") or {},
                         "session": session, "ts": time.time(),
                         "target_sha": target_sha(p.get("message", "")), "round": 1}
            save_runs(runs)
            return True, session, deferred
    return False, None, deferred


def run_deferred(deferred):
    """선점 결정이 200 경로에서 미룬 네트워크 부수효과를 발행한다(오류 격리)."""
    for item in deferred or []:
        try:
            kind = item[0]
            if kind == "finalize":
                finalize(None, item[1], item[2], item[3], summary=item[4], write=False,
                         owns_report=True)
            elif kind == "comment":
                tt_comment(item[1], item[2])
            else:
                log("DEFERRED-UNKNOWN %r" % (item,))
        except Exception as e:
            log("DEFERRED-FAIL %s: %s: %s" % (item[0], type(e).__name__, e))


def update_run(key, **fields):
    """일반 필드 갱신. status는 전이표 경유만 허용된다(리뷰 R8 — 유일 결정 지점):
    불법 전이거나 종단 상태에서의 재지정이면 상태 변경 없이 로그만 남기고 전체
    갱신을 스킵한다. 상태 변경이 필요한 호출자는 set_status/set_status_if_round/
    update_run_if_round를 쓸 것."""
    with ledger_lock():
        runs = load_runs()
        ent = runs.get(key)
        if ent is None:
            return
        new_status = fields.pop("status", None)
        if new_status is not None:
            try:
                run_state.transition(ent, new_status)
            except run_state.IllegalTransition as e:
                log("ILLEGAL-TRANSITION key=%s %s (update_run — 갱신 스킵)" % (key, e))
                return
        if fields:
            ent.update(fields)
        if fields or new_status is not None:
            save_runs(runs)


def set_status(key, new, **fields):
    """상태기계 전이표 경유 장부 상태 갱신. 불법 전이는 쓰지 않고 로그만 남긴다.

    반환: 실제로 전이했으면 True. 호출부는 성공을 가정한 후속 네트워크 보고를
    하지 않도록 반환값을 존중할 것 (TT 개선#1 요구 1).
    """
    with ledger_lock():
        runs = load_runs()
        ent = runs.get(key)
        if ent is None:
            return False
        try:
            run_state.transition(ent, new, **fields)
        except run_state.IllegalTransition as e:
            log("ILLEGAL-TRANSITION key=%s %s (요청 무시)" % (key, e))
            return False
        save_runs(runs)
        return True


def set_status_if_round(key, snap, new, **fields):
    """회차 가드 상태 전이 — 관찰 스냅샷(snap)이 여전히 현재 회차일 때만 전이한다.

    stale 감시자의 STALL 판정이 재회차 엔트리를 오염하지 않게 한다(TT 개선#1
    요구 4 — update_run_if_round의 비종단 짝). 반환: 썼으면 True."""
    with ledger_lock():
        runs = load_runs()
        cur = runs.get(key)
        if cur is None or not _observes_round(cur, snap):
            return False
        try:
            run_state.transition(cur, new, **fields)
        except run_state.IllegalTransition as e:
            log("ILLEGAL-TRANSITION key=%s %s (요청 무시)" % (key, e))
            return False
        save_runs(runs)
        return True


def get_run(key):
    with ledger_lock():
        return load_runs().get(key)


def _round_id(ent):
    """회차 식별자 — round 우선, round 없는 구형 장부 엔트리는 session으로 대체."""
    r = ent.get("round")
    return r if r is not None else ent.get("session")


def _observes_round(cur, snap):
    """장부 현재 엔트리(cur)가 관찰 스냅샷(snap)과 같은 회차인지 (PR#47 리뷰 R3).

    finalize는 보고 네트워크 호출을 lock 밖에서 하므로 반환 시점이 늦을 수 있다 —
    그 사이 재회차 선점이 같은 키의 엔트리를 다음 회차로 교체했는지 판별한다.
    """
    if snap.get("round") is not None and cur.get("round") is not None:
        return cur.get("round") == snap.get("round")
    return (cur.get("session") or "") == (snap.get("session") or "")


def claim_report(key, snap, exit_code):
    """완료 보고 소유권 게이트 — 감시자(finalize)와 흡수 경로(claim_dispatch)가 같은
    원자적 게이트에서 소유를 결정한다 (PR#47 리뷰 R3).

    lock 안에서 관찰 회차를 재확인하고 보고 claim을 check-and-set한다. 반환 True면
    호출자만이 그 회차의 종료 보고를 낸다. 엔트리가 이미 다음 회차로 교체됐으면
    완료(rc=0) 보고는 흡수 경로가 소유(감시자 보고 스킵), 실패 보고는 감시자 몫으로
    남는다(흡수는 rc!=0를 claim하지 않는다 — tail 분석 필요). 네트워크 호출은 이
    함수 밖에서 실행된다.
    """
    with ledger_lock():
        runs = load_runs()
        cur = runs.get(key)
        if cur is None:
            return True
        if not _observes_round(cur, snap):
            return exit_code != 0
        rid = _round_id(snap)
        if rid is not None and cur.get("claimed_report") == rid:
            return False
        if rid is not None:
            cur["claimed_report"] = rid
        # 상태기계: 보고 소유 획득 = finalizing 진입 (TT 개선#1 요구 1·2).
        # 이미 finalizing/종단이면 전이 없음 — 소유 판정은 위 CAS가 담당.
        try:
            run_state.transition(cur, "finalizing")
        except run_state.IllegalTransition as e:
            log("CLAIM-REPORT state %s (key=%s) — finalizing 전이 생략" % (e, key))
        save_runs(runs)
        return True


def update_run_if_round(key, snap, **fields):
    """finalize 전환용 조건부 갱신 — 관찰 회차가 아직 현재 회차이고 상태가 보고
    가능(REPORTABLE: running/stalled/finalizing)일 때만 쓴다 (PR#47 리뷰 R3 +
    TT 개선#1 요구 1·2). 이전 회차 감시자의 늦은 반환(finalize는 보고를 lock
    밖 네트워크 호출로 하므로 반환 시점이 늦다)이 재회차 엔트리(queued/running)를
    done/failed로 덮지 않게 한다. 반환: 실제로 썼으면 True."""
    new_status = fields.get("status")
    if new_status is not None and new_status not in run_state.TERMINAL:
        raise ValueError("update_run_if_round는 종단 상태 전이 전용: %s" % new_status)
    with ledger_lock():
        runs = load_runs()
        cur = runs.get(key)
        if (cur is None or cur.get("status") not in run_state.REPORTABLE
                or not _observes_round(cur, snap)):
            return False
        try:
            run_state.transition(cur, new_status, **{k: v for k, v in fields.items()
                                                     if k != "status"})
        except run_state.IllegalTransition as e:
            log("ILLEGAL-TRANSITION key=%s %s (요청 무시)" % (key, e))
            return False
        save_runs(runs)
        return True


def latest_held(issue_id):
    with ledger_lock():
        runs = load_runs()
        cand = [k for k, r in runs.items()
                if r.get("status") == "held" and r.get("issue_id") == str(issue_id)]
        return sorted(cand)[-1] if cand else None


# ---------- 오버라이드·게이트 ----------

def parse_overrides(message):
    """선두 '#opts {json}' 한 줄만 허용 키 오버라이드로 해석, 본문에서 제거."""
    if not message:
        return {}, message
    lines = message.split("\n", 1)
    head = lines[0].strip()
    if head.startswith("#opts"):
        try:
            opts = json.loads(head[len("#opts"):].strip())
            if not isinstance(opts, dict):
                raise ValueError("not an object")
        except Exception as e:
            log("OVERRIDE-BAD %s" % e)
            return {}, message
        clean = {}
        for k, v in opts.items():
            if k in OVERRIDE_KEYS:
                clean[k] = v
            else:
                log("OVERRIDE-IGNORED k=%s" % k)
        rest = lines[1] if len(lines) > 1 else ""
        return clean, rest.lstrip("\n")
    return {}, message


def destructive_hit(message):
    for pat in DESTRUCTIVE:
        if re.search(pat, message or "", re.IGNORECASE):
            return pat
    return None


def input_needed(text):
    """실패 출력에서 '입력/승인 요구' 시그니처를 찾는다 (M3BZS1G3 ①).

    exit!=0일 때만 부르는 게 계약 — 성공 출력의 단어 우연을 오검지하지 않는다.
    hit → crashed와 구분되는 BLOCKED(waiting_for=human)로 finalize한다.
    """
    for pat in INPUT_SIGNATURES:
        if re.search(pat, text or "", re.IGNORECASE):
            return pat
    return None


# D4GF: 로그 끝에 오류 줄만 있을 때만 — 줄 전체가 일치해야 한다(인용·JSON 속 문구 제외).
CAPACITY_LINE_RE = re.compile(r"ERROR: Selected model is at capacity\..*")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
FAIL_TAIL_CHARS = 1000
REASON_TEXT = {"model-capacity": "모델 자리 부족으로 판정 없이 끝남"}


def _log_end(key, limit=65536):
    """실행 로그의 실제 끝부분(.log, 없으면 .out).

    _run_summary는 판정 줄부터 보존하므로, 로그가 옛 판정을 인용하면 끝의 오류 줄이
    빠진다(dispatch#2147). 이유 분류는 요약이 아니라 이 값을 본다."""
    base = os.path.join(RUNTIME_DIR, key.replace("#", "_"))
    for suffix in (".log", ".out"):
        try:
            with open(base + suffix, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - limit))
                text = ANSI_RE.sub("", f.read().decode("utf-8", "replace"))
        except OSError:
            continue
        if text.strip():
            return text
    return ""


def _last_line(text):
    """마지막 의미 있는 줄 — codex가 끝에 붙이는 'tokens used' + 숫자 줄은 건너뛴다."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) >= 2 and lines[-2] == "tokens used" and re.fullmatch(r"[\d,]+", lines[-1]):
        lines = lines[:-2]
    return lines[-1] if lines else ""


def failure_reason(log_end):
    """exit!=0 실행의 이유 (D4GF). 로그 중간의 같은 문구는 세지 않는다(dispatch#1761)."""
    return "model-capacity" if CAPACITY_LINE_RE.fullmatch(_last_line(log_end)) else "unknown"


def sanitize_workspace_value(ws):
    """dispatch 오버라이드 값 1차_SANITIZE: 제어문자·NUL·개행 차단 (M3BZS1G3 ③)."""
    s = str(ws or "")
    if not s or any(ord(c) < 32 or ord(c) == 127 for c in s):
        return None
    if "\u202e" in s or len(s) > 512:
        return None
    return s


def guard_workspace(prof, ws):
    """Symphony SPEC §9.5 불변식 (M3BZS1G3 ③): 실행 cwd는 허용 root 실경로 안에 있어야 한다.

    반환 (real_path, reason): reason None=통과. override allowlist와 별개로,
    symlink/`..` 어떤 경로 표기든 realpath 해석 후 root(prefix) 안에 있는지 검사.
    위반은 실행 전 거부 — run_agent 안에서도 2차로 동일 검사(방어 다층).
    """
    s = sanitize_workspace_value(ws)
    if s is None:
        return None, "bad-value"
    real = os.path.realpath(os.path.expanduser(s))
    if not os.path.isdir(real):
        return None, "not-a-dir"
    roots = [os.path.realpath(os.path.expanduser(w))
             for w in (prof.get("allowed_workspaces") or [])]
    if prof.get("workspace"):
        roots.append(os.path.realpath(os.path.expanduser(prof["workspace"])))
    if not roots:
        roots = [os.path.realpath(os.path.expanduser("~"))]
    for r in roots:
        if real == r or real.startswith(r + os.sep):
            return real, None
    return None, "outside-root"


def agent_env(prof):
    """credential 격리 (M3BZS1G3 ④): agent CLI 자식/pane 셸 env에서
    runner가 가진 자격증류를 제거한다. 이름 패턴(SECRET/TOKEN/...) +
    TT_RUNNER_* prefix + 값에 TT secret을 포함하는 어떤 키든 낙찰제거.
    특정 CLI가 꼭 필요한 키는 레지스트리 env_extra 로 opt-in (기본 없음).
    한계: same-user 파일(~/.hermes/... secret file)까지 막지는 못한다 — env 격리 범위만."""
    sec = load_secret(fail_closed=False)
    env = {}
    for k, v in os.environ.items():
        if k.startswith(SECRET_ENV_DROP_PREFIX) or SECRET_ENV_RE.search(k):
            continue
        if sec and sec in str(v):
            continue
        env[k] = v
    for k, v in (prof.get("env_extra") or {}).items():
        env[str(k)] = str(v)
    return env


def apply_workspace_override(prof, opts):
    """workspace 오버라이드는 레지스트리에 사전 등재된 allowed_workspaces 값만.
    (M3BZS1G3 ③) 값은 sanitize 후 비교 — 통과한 값도 최종 실행 전 guard_workspace가
    root 실경로 검사를 한 번 더 통과해야 한다."""
    ws = opts.get("workspace")
    if not ws:
        return os.path.expanduser(prof.get("workspace", os.path.expanduser("~")))
    ws = sanitize_workspace_value(ws)
    if ws is None:
        log("OVERRIDE-REJECT workspace (제어문자/빈값)")
        return os.path.expanduser(prof.get("workspace", os.path.expanduser("~")))
    allowed = [os.path.expanduser(w) for w in prof.get("allowed_workspaces", [])]
    if os.path.expanduser(ws) in allowed:
        return os.path.expanduser(ws)
    log("OVERRIDE-IGNORED k=workspace v=%s (미등재)" % ws)
    return os.path.expanduser(prof.get("workspace", os.path.expanduser("~")))


# ---------- tmux ----------

def sanitize(s):
    return re.sub(r"[^A-Za-z0-9_.-]", "-", str(s))[:60]


def new_session_name(payload):
    return "tt-%s-%s" % (sanitize(payload.get("agent") or "agent"),
                         sanitize(payload.get("dispatch_id")))


CTX_RE = re.compile(r"^runner:[A-Za-z0-9_.-]+:tmux:([A-Za-z0-9_.-]+)$")


def ctx_token(session):
    return "runner:%s:tmux:%s" % (machine_name(), session)


def parse_ctx(context):
    m = CTX_RE.match((context or "").strip())
    return m.group(1) if m else None


def session_alive(name):
    r = tmux_run("has-session", "-t", name, capture_output=True)
    return r.returncode == 0


def session_work_state(name):
    """missing/idle/busy/unknown, inspecting every pane; uncertainty preserves work."""
    if not name:
        return "unknown"
    try:
        r = tmux_run("list-panes", "-s", "-t", "=" + name,
                     "-F", "#{pane_pid}\t#{pane_dead}",
                     capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            err = r.stderr or ""
            if ("can't find session" in err or "no server running" in err
                    or ("error connecting" in err and "No such file" in err)):
                return "missing"
            return "unknown"
        panes = [tuple(map(int, line.split())) for line in (r.stdout or "").splitlines()]
        if not panes or any(len(p) != 2 or p[1] not in (0, 1) for p in panes):
            return "unknown"
        live = [pid for pid, dead in panes if not dead]
        if not live:
            return "idle"
        ps = subprocess.run(["ps", "-axo", "pid=,ppid=,comm="],
                            capture_output=True, text=True, timeout=5)
        if ps.returncode != 0:
            return "unknown"
        processes = {}
        for line in (ps.stdout or "").splitlines():
            pid, parent, command = line.strip().split(None, 2)
            processes[int(pid)] = (int(parent), os.path.basename(command).lstrip("-"))
        for pid in live:
            if pid not in processes:
                return "unknown"
            if processes[pid][1] not in {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh"}:
                return "busy"
            if any(parent == pid for parent, _ in processes.values()):
                return "busy"
        return "idle"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "unknown"


def cleanup_terminal_session(key, snap):
    """Only recorded runner sessions without live work or another owner may be killed."""
    session = snap.get("session") or ""
    if not session.startswith("tt-") or session_work_state(session) != "idle":
        return False
    # Serialize with preempt_round/claim_dispatch, then inspect again: a resumed
    # dispatch must not be killed between the initial observation and cleanup.
    with ledger_lock():
        runs = load_runs()
        cur = runs.get(key)
        if (cur is None or cur.get("status") not in run_state.TERMINAL
                or not _observes_round(cur, snap)):
            return False
        if any(k != key and r.get("session") == session and r.get("status") in run_state.ACTIVE
               for k, r in runs.items()):
            return False
        if session_work_state(session) != "idle":
            return False
        try:
            r = tmux_run("kill-session", "-t", "=" + session, capture_output=True, timeout=5)
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False


def session_tail(name, limit=200):
    try:
        r = tmux_run("capture-pane", "-p", "-t", name, "-S", "-80",
                     capture_output=True, text=True, errors="replace", timeout=10)
        return mask((r.stdout or "")[-limit:])
    except Exception:
        return ""


def set_runtime(state_dir=None, secret=None, registry=None, tt_url=None, cli_dir=None):
    """tmux pane는 tmux 서버 환경만 상속 — env 전파에 의존하지 않고 경로를 argv로 받는다."""
    global STATE_DIR, RUNS_PATH, RUNTIME_DIR, INBOX_DIR, LOG_PATH
    global SECRET_PATH, REGISTRY_PATH, TT, TT_CLI_DIR, _secret_cache
    if state_dir:
        STATE_DIR = state_dir
        RUNS_PATH = os.path.join(STATE_DIR, "runs.json")
        RUNTIME_DIR = os.path.join(STATE_DIR, "runs")
        INBOX_DIR = os.path.join(STATE_DIR, "inbox")
        LOG_PATH = os.path.join(STATE_DIR, "runner.log")
    if secret:
        SECRET_PATH = secret
        _secret_cache = None
    if registry:
        REGISTRY_PATH = registry
    if tt_url:
        TT = tt_url
    if cli_dir:
        TT_CLI_DIR = cli_dir
    ensure_dirs()


def task_prompt(ent):
    contract = ent.get("work_contract")
    message = ent.get("message", "")
    if not isinstance(contract, dict) or not contract.get("instructions") or not contract.get("version"):
        return message
    # Y5EG(M53PBECP-Y5EG): dispatch/claim 페이로드의 brief 4칸 렌더 — 빈 카드는 무영향
    brief = _brief_text(ent)
    return ("[TT work contract " + str(contract["version"]) + "]\n"
            + str(contract["instructions"]) + "\n\n"
            + "completion_report_required=" + str(bool(contract.get("report_required"))).lower() + "\n"
            + "issue_id=" + str(ent["issue_id"]) + " execution_attempt="
            + str(ent.get("execution_attempt", 0)) + "\n"
            + (brief + "\n" if brief else "")
            + "[Task]\n" + message)


def _brief_text(ent):
    fields = (("SCOPE", "brief_scope"), ("VERIFY", "brief_verify"),
              ("FORBIDDEN", "brief_forbidden"), ("TIMEBOX", "brief_timebox"))
    lines = [f"- {label}: {ent.get(key) or ''}" for label, key in fields]
    lines = [ln for ln in lines if ln.rsplit(": ", 1)[1].strip()]
    return "[brief]\n" + "\n".join(lines) if lines else ""


def start_session(key, prof, session, workspace):
    msgfile = os.path.join(RUNTIME_DIR, key.replace("#", "_") + ".msg")
    with open(msgfile, "w") as f:
        f.write(task_prompt(get_run(key) or {}))
    os.chmod(msgfile, 0o600)
    argv = tmux_cmd("new-session", "-d", "-s", session, "-c", workspace,
                    PY, RUNNER_SELF, "run-agent", key, STATE_DIR, SECRET_PATH, REGISTRY_PATH, TT,
                    TT_CLI_DIR)  # 6C4D 리뷰 17388: launchd env의 재정의도 argv로
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("tmux new-session rc=%d %s" % (r.returncode, mask(r.stderr)[:200]))
    return msgfile


def continue_session(prof, session, message, key=None):
    """pane의 대화형 셸에 파일 읽기 형태만으로 메시지를 전달한다.
    계속 모드도 신규 모드와 동일한 종료 마커 프로토콜을 쓴다 — pane 셸이 rc/done을
    쓰고 감시자가 이를 주시한다 (t_0d90b8eb 실측: 마커 없어 running 고립).

    DW0P(M5283NC3-DW0P): 계속 세션에는 session-pickup 규칙을 앞에 붙인다 —
    이전 기록을 먼저 읽고 신뢰하며, 이미 한 일을 다시 하지 않는다."""
    cmd = prof.get("continue_cmd")
    if not cmd:
        return False
    msgfile = os.path.join(INBOX_DIR, sanitize(session) + ".msg")
    if key:
        message = ("[session-pickup] 이 세션은 이전 기록이 있다 — 먼저 읽고 신뢰하라. "
                   "이미 한 일을 다시 하지 않는다(완료·진행 중 항목은 스킵). "
                   "이어서 아래 지시만 수행한다.\n\n" + message)
    with open(msgfile, "w") as f:
        f.write(task_prompt({**(get_run(key) or {}), "message": message}) if key else message)
    os.chmod(msgfile, 0o600)
    call = '%s "$(cat \'%s\')"' % (cmd, msgfile)
    extra = codex_override_args(prof)
    if extra:
        # 입력한 줄은 pane에 남고 STALL 알림이 그 화면을 카드에 옮긴다 — 설정값은 파일로만 넘긴다
        cmdfile = os.path.join(INBOX_DIR, sanitize(session) + ".cmd")
        with open(cmdfile, "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            f.write('%s %s "$(cat \'%s\')"' % (cmd, " ".join(map(shlex.quote, extra)), msgfile))
        call = 'eval "$(cat \'%s\')"' % cmdfile
    if key:
        base = os.path.join(RUNTIME_DIR, key.replace("#", "_"))
        line = ('%s > \'%s.log\' 2>&1; __rc=$?; '
                'printf \'%%s\' "$__rc" > \'%s.exit\'; : > \'%s.done\' '
                % (call, base, base, base))
    else:
        line = call + " "
    subprocess.run(tmux_cmd("send-keys", "-t", session, "-l", line), check=True)
    subprocess.run(tmux_cmd("send-keys", "-t", session, "Enter"), check=True)
    return True


# ---------- 실행 진입 (execute_once) ----------

def round_session_name(base, sha8, round_no):
    """재회차 세션명: <base>-<sha8>-r<round>.

    접미가 sha8뿐이면 A→B→C→B처럼 이전 sha로 돌아온 재검토(PR#47 리뷰 R2)에서
    keep_shell로 생존한 과거 회차 세션과 이름이 겹쳐 tmux new-session이 rc=1로
    실패하고, failed 런은 다시 DUP-SKIP된다. 단조 증가하는 회차 번호를 함께 붙여
    sha 재방문에도 이름을 유일하게 유지한다.
    """
    return "%s-%s-r%d" % (base, sha8, round_no)


def reround_target(p):
    """done 런에 대한 재회차 판정과 세션명. 재회차가 아니면 None.

    claim_dispatch와 동일 조건(장부 읽기만, side-effect 없음)을 decide_session —
    즉시 200의 context — 에서도 쓰기 위한 헬퍼(PR#47 리뷰 R1): 접미 세션이 장부에만
    반영되고 200이 접미 전 세션을 돌려주면 서버가 그 context를 저장해 후속
    dispatch가 이전 회차 세션으로 continue한다(실측 STALL 원인과 동일).
    """
    _, body = parse_overrides(p.get("message", ""))
    with ledger_lock():
        prev = load_runs().get(run_key(p))
    if not prev or prev.get("status") != "done":
        return None
    new_sha = target_sha(body)
    old_sha = prev.get("target_sha") or target_sha(prev.get("message", ""))
    if not (new_sha and old_sha and new_sha != old_sha):
        return None
    return round_session_name(new_session_name(p), new_sha[:8],
                              (prev.get("round") or 1) + 1)


def decide_session(p):
    """선점 없는 세션 추정 — 승인 메시지·동기 선점 실패 시의 200 context용.

    회차 선점은 preempt_round가 '한 번' 수행하고 /hook 응답은 그 결과를 공유한다
    (PR#47 리뷰 R1 3차). 이 함수는 장부를 바꾸지 않는 추정으로, 선점이 일어나지
    않는 경로(승인 메시지, 장부 I/O 장애 폴백)에서만 응답 근거가 된다: 장부에
    동일 키가 있으면 done 런의 대상 불일치 재전송은 다음 회차 세션명(reround_target),
    그 외 queued/running/done·중복 재전송은 장부에 선점된 세션 — 입력 ctx(이전
    회차)를 회수하지 않는다. 장부에 없는 신규 키만 ctx 계속(살아 있을 때) 또는
    새 세션명으로 추정한다.
    """
    rr = reround_target(p)
    if rr:
        return rr
    with ledger_lock():
        prev = load_runs().get(run_key(p))
    if prev:
        # 동일 키 재전송: 선점된 장부 세션이 응답 기준 — ctx 세션 회수 금지.
        return prev.get("session") or new_session_name(p)
    ctx_session = parse_ctx(p.get("context"))
    if ctx_session and session_alive(ctx_session):
        return ctx_session
    return new_session_name(p)


def preempt_round(p):
    """회차 선점 1회 — /hook 동기 경로. (session, fresh, deferred) 반환.

    응답(즉시 200 context)과 백그라운드 실행이 '동일한 선점 결과'를 공유한다
    (PR#47 리뷰 R1 3차): 완료 감시자의 running→done 전환이 선점과 어떤 순서로
    겹쳐도 응답은 실제 수락·선점한 회차 세션이다 — 응답 결정 이후 완료 전환/claim
    경합이 남지 않는다. deferred는 네트워크 부수효과 목록으로 호출자가 200 이후에
    발행한다(run_deferred); 장부 파일 연산만 동기 실행되므로 즉시 200 계약(10초)을
    유지한다. ctx 생존 여부(tmux 조회)는 lock 밖에서 미리 계산한다.
    """
    key = run_key(p)
    opts, body = parse_overrides(p.get("message", ""))
    payload = {**p, "message": body, "_opts": opts}
    ctx_session = parse_ctx(p.get("context"))
    ctx_alive = bool(ctx_session and session_alive(ctx_session))
    claimed, session, deferred = claim_dispatch(payload, ctx_session, ctx_alive)
    if claimed and session:
        return session, True, deferred
    # 중복(DUP-SKIP) — 장부에 선점된 세션이 응답 기준.
    with ledger_lock():
        ent = load_runs().get(key) or {}
    return ent.get("session") or new_session_name(p), bool(claimed), deferred


def prepare(p):
    """백그라운드/polling 전용: dup 판정+장부 선점. (session, fresh) 반환.

    preempt_round의 결과를 그대로 소비하되 네트워크 부수효과는 즉시 발행한다 —
    이 경로에는 즉시 200 계약이 없다. 반환 session은 선점된 장부 엔트리의 세션
    (재회차 접미 포함)이다 — 이전 구현은 접미 전 세션을 돌려줘 서버가 이전 회차
    context를 저장했다(PR#47 리뷰 R1).
    """
    session, fresh, deferred = preempt_round(p)
    run_deferred(deferred)
    return session, fresh


def execute_once(p, session):
    """백그라운드 실행: 게이트 -> (held | send-keys 계속 | tmux 신규)."""
    key = run_key(p)
    ent = get_run(key) or {}
    if ent.get("status") != "queued":
        return
    message = ent.get("message", "")
    prof = resolve_profile(p)
    if prof is None:
        set_status(key, "failed", detail="profile-unknown")
        log("REJECT dispatch#%s agent=%s (레지스트리 미등록/미설치)" % (p["dispatch_id"], p.get("agent")))
        tt_comment(ent["issue_id"], "runner:%s dispatch#%s 거부 — agent '%s' 미등록이거나 CLI 미설치 (장부:%s)"
                   % (machine_name(), p["dispatch_id"], p.get("agent"), key))
        return
    pat = destructive_hit(instruction_of(ent))
    if pat and not ent.get("approved"):
        set_status(key, "held", gate=pat)
        progress_projection(ent, "held")  # 2NHN — 보류도 점유: probe 재시도·stalled 오판 방지
        tt_comment(ent["issue_id"],
                   "runner:%s dispatch#%s 보류 — 파괴적 패턴(%s) 감지. 계속하려면 사람이 "
                   "`tt approve %s %s`로 승인(암구호). (장부:%s)"
                   % (machine_name(), p["dispatch_id"], pat, ent["issue_id"], p["dispatch_id"], key))
        log("GATE-HOLD dispatch#%s pattern=%s" % (p["dispatch_id"], pat))
        return
    workspace = apply_workspace_override(prof, ent.get("opts") or {})
    # (M3BZS1G3 ③) 1차 관문: 허용 root 밖/이상 값은 실행 시작 전 거부.
    real_ws, why = guard_workspace(prof, workspace)
    if why:
        set_status(key, "failed", detail="workspace-guard:" + why, ended=time.time())
        tt_comment(ent["issue_id"], "runner:%s dispatch#%s 거부 — 워크스페이스 불변식 위반(%s: %s) (장부:%s)"
                   % (machine_name(), p["dispatch_id"], why, workspace, key))
        log("WORKSPACE-GUARD dispatch#%s rejected=%s (%s)" % (p["dispatch_id"], workspace, why))
        return
    workspace = real_ws
    try:
        os.makedirs(workspace, exist_ok=True)
    except OSError:
        pass
    ctx_session = parse_ctx(ent.get("context_in"))
    if ctx_session and ctx_session == ent.get("session") and session_alive(ctx_session) \
            and continue_session(prof, ctx_session, message, key):
        set_status(key, "running", mode="continue", started=time.time())
        progress_projection(ent, "running")  # 계속 재지시도 실행 개시 — 동일 투영
        _status_comment(ent["issue_id"], "runner:%s dispatch#%s → tmux %s 계속 (send-keys)"
                        % (machine_name(), p["dispatch_id"], ctx_session))
        log("CONTINUE dispatch#%s session=%s" % (p["dispatch_id"], ctx_session))
        return
    # 신규 세션 (계속 실패/세션 소멸 시 자동 폴백)
    progress_projection(ent, "queued")  # 세션 준비 — machine/session 병기
    try:
        start_session(key, prof, ent["session"], workspace)
    except Exception as e:
        set_status(key, "failed", detail=str(e))
        progress_projection(ent, "failed")  # 시작 실패도 활성 목록에 남기지 않는다
        tt_comment(ent["issue_id"], "runner:%s dispatch#%s 시작 실패: %s" % (p["dispatch_id"], mask(str(e))))
        log("START-FAIL dispatch#%s %s" % (p["dispatch_id"], e))
        return
    set_status(key, "running", mode="new", started=time.time(), workspace=workspace,
               timeout_s=prof.get("timeout_s", DEFAULT_TIMEOUT_S), profile=prof.get("profile_name"))
    progress_projection(ent, "running")  # 세션 기동 확인(tmux new-session rc=0) 후
    reround = (" 재검토 재실행: 대상 %s→%s" % (ent["prev_sha"], ent["target_sha"])
               if ent.get("prev_sha") else "")
    _status_comment(ent["issue_id"], "runner:%s dispatch#%s → tmux %s (queued, ws=%s)%s"
                    % (machine_name(), p["dispatch_id"], ent["session"], workspace, reround))
    log("START dispatch#%s session=%s ws=%s" % (p["dispatch_id"], ent["session"], workspace))


def human_approved(p, ent):
    """P34D — 서버 판정(승인 암구호)을 거친 승인인지. payload의 human_approval은 서버가
    approve 엔드포인트에서만 싣는다. 대상 dispatch가 held 런과 일치해야 한다."""
    ha = p.get("human_approval")
    if not isinstance(ha, dict):
        return False
    try:
        return int(ha.get("dispatch_id")) == int(ent.get("dispatch_id"))
    except (TypeError, ValueError):
        return False


def maybe_approve_release(p):
    """held 런: 승인(첫 줄 정확 일치)이면 대기 중이던 원 메시지를 통과시킨다(2NHN).

    '승인 #<id>'는 그 dispatch의 held 런만 릴리스한다 — 다른 held는 유지.
    해제 대상이 없으면 False(호출자가 APPROVE-NOTHING 로그).
    P34D: 대상이 있어도 서버의 human_approval 표식이 없으면 방출하지 않고 거부
    코멘트만 남긴다(True — 메시지 소비)."""
    ok, target = is_approval(instruction_of(p))
    if not ok:
        return False
    if target is not None:
        held = "%s#%s" % (p["issue_id"], target)
        with ledger_lock():
            if (load_runs().get(held) or {}).get("status") != "held":
                return False
    else:
        held = latest_held(p["issue_id"])
        if not held:
            return False
    ent = get_run(held)
    if not ent:
        return False
    if not human_approved(p, ent):
        # P34D: 서버가 암구호를 확인한 승인만 방출한다 — 자기신고 author·문구만으로는
        # 풀지 않는다(TS-04 대리 승인, TS-12 우회). held 유지, 메시지는 소비(작업으로 실행 금지).
        tt_comment(ent["issue_id"],
                   "[tt-approval] runner:%s dispatch#%s 승인 거부 — 사람 승인 확인 없음(author=%s). held 유지. "
                   "사람이 `tt approve %s %s`로 승인해야 한다. (장부:%s)"
                   % (machine_name(), p.get("dispatch_id"), p.get("author") or "-",
                      ent["issue_id"], ent["dispatch_id"], held))
        log("GATE-REJECT %s by dispatch#%s author=%s (human_approval 없음/불일치)"
            % (held, p.get("dispatch_id"), p.get("author")))
        return True
    orig = {"dispatch_id": ent["dispatch_id"], "issue_id": ent["issue_id"],
            "agent": ent["agent"], "message": ent["message"], "context": ent.get("context_in", "")}
    set_status(held, "queued", gate=None, approved=True)
    tt_comment(ent["issue_id"], "runner:%s dispatch#%s 승인 — 원 메시지 실행 시작 (장부:%s)"
               % (machine_name(), ent["dispatch_id"], held))
    log("GATE-RELEASED %s by dispatch#%s" % (held, p["dispatch_id"]))
    execute_once(orig, ent["session"])
    return True


# ---------- run-agent (tmux 안의 자기 자신) ----------

def run_agent(key):
    ent = get_run(key) or {}
    try:
        prof = resolve_profile({"agent": ent.get("agent")})
    except Exception:
        prof = None
    if prof is None:
        prof = {"binary": "echo", "driver": "plain"}
    base = key.replace("#", "_")
    out_file = os.path.join(RUNTIME_DIR, base + ".out")
    log_file = os.path.join(RUNTIME_DIR, base + ".log")
    msg_file = os.path.join(RUNTIME_DIR, base + ".msg")
    opts = ent.get("opts") or {}
    workspace = ent.get("workspace") or os.path.expanduser(prof.get("workspace", "~"))
    # (M3BZS1G3 ③) 2차 방어: execute_once에서 통과한 값도 실행 직전 root 실경로 재검사.
    real_ws, why = guard_workspace(prof, workspace)
    if why:
        with open(log_file, "a") as fout:
            fout.write("workspace-guard rejected: %s (%s)\n" % (workspace, why))
        with open(os.path.join(RUNTIME_DIR, base + ".exit"), "w") as f:
            f.write("78")
        open(os.path.join(RUNTIME_DIR, base + ".done"), "w").close()
        log("WORKSPACE-GUARD key=%s rejected=%s (%s)" % (key, workspace, why))
        return 78
    workspace = real_ws
    argv = build_argv(prof, opts, out_file)
    driver = prof.get("driver", "codex")
    # (M3BZS1G3 ④) credential 격리: 이 프로세스 env 자체를 거른 뒤 자식/pane 셸로 승계.
    filtered = run_agent_env(prof, ent)
    os.environ.clear()
    os.environ.update(filtered)
    try:
        with open(msg_file) as fin, open(log_file, "ab") as fout:
            if driver == "codex":
                # prompt는 stdin 파일('-'): argv에 message 없음
                proc = subprocess.run(argv, cwd=workspace, stdin=fin,
                                      stdout=fout, stderr=subprocess.STDOUT)
            else:
                rc_argv = argv + [task_prompt(ent)]  # 리스트 전달 — 셸 없음
                proc = subprocess.run(rc_argv, cwd=workspace, stdout=fout,
                                      stderr=subprocess.STDOUT)
        rc = proc.returncode
    except Exception as e:
        with open(log_file, "a") as fout:
            fout.write("runner exec error: %s\n" % e)
        rc = 127
    with open(os.path.join(RUNTIME_DIR, base + ".exit"), "w") as f:
        f.write(str(rc))
    open(os.path.join(RUNTIME_DIR, base + ".done"), "w").close()
    if prof.get("keep_shell", driver == "codex"):
        # 관찰·계속 재지시(send-keys)를 위해 pane에 대화형 셸 유지
        shell = os.environ.get("SHELL", "/bin/zsh")
        os.execv(shell, [shell, "-i"])
    sys.exit(rc)


# ---------- 감시자 ----------

VERDICT_CUT = "\n…(중략)…\n"
# 서버 verdicts.VERDICT_LINE과 같은 판정 줄 — 줄 머리에 있을 때만(본문 속 인용은 제외)
VERDICT_LINE_RE = re.compile(r"^[ \t]*review:\s*(approve|request-changes)\b", re.I | re.M)


def _verdict_start(text):
    """판정 줄이 시작하는 위치(없으면 -1). plain CLI가 앞에 찍은 경고 줄은 건너뛴다."""
    m = VERDICT_LINE_RE.search(text or "")
    return m.start() if m else -1


def _fit_verdict(text, meta, limit=None):
    """55BB 리뷰 17437: 판정 코멘트를 COMMENT_MAX 안에 맞춘다 — runner·서버가 모두 앞에서
    COMMENT_MAX로 자르므로 넘치면 꼬리(근거 끝·러너 메타)가 사라진다. 판정 헤더(앞)와
    근거 끝(뒤)을 남기고 가운데를 줄인다. 메타는 항상 맨 끝."""
    limit = limit or COMMENT_MAX
    if len(text) + len(meta) <= limit:
        return text + meta
    room = max(0, limit - len(meta) - len(VERDICT_CUT))
    head = room * 3 // 5
    tail = room - head
    return text[:head] + VERDICT_CUT + (text[-tail:] if tail else "") + meta


def _run_summary(key):
    """run 산출 파일(.out→.log) 마지막 2000자 — finalize와 흡수 경로 공용.
    리뷰 판정 응답은 수집 경로(codex .out / plain .log)와 무관하게 판정 줄부터 보존한다."""
    base = key.replace("#", "_")
    summary = ""
    for suffix in (".out", ".log"):  # codex는 .out, plain 드라이버는 .log가 stdout 수신
        cand = os.path.join(RUNTIME_DIR, base + suffix)
        if os.path.exists(cand):
            try:
                with open(cand, errors="replace") as f:
                    text = f.read()
                # 리뷰 판정 응답(첫 줄 'review: ')은 전문 보존 — 꼬리 2000자 절단으로
                # 판정 헤더(review: approve + review_subject)가 유실되면 probe가
                # verdict 코멘트를 못 봐 영구 대기한다(2026-11-29 8G4V dispatch#1323 실증).
                at = _verdict_start(text)
                if at >= 0:
                    text = text[at:]
                    summary = (text if len(text) <= 20000
                               else text[:18000] + VERDICT_CUT + text[-1800:])
                else:
                    summary = text[-2000:]
            except OSError:
                pass
            if suffix == ".out":
                break
    return summary


def _stale_suppressed(key, ent, exit_code, status, write):
    """서버 attempt CAS 거부(409 stale) 후처리 (TT 개선#1 요구 2, 리뷰 R1).

    이 회차는 서버 기준 이미 재점유·재회차됐다 — 코멘트·투영 없이 로컬 장부만
    조용히 종결한다(물리 종료는 사실, 보고만 억제). 쓰기는 update_run_if_round의
    회차 가드를 통과한다: 재회차로 엔트리가 교체됐으면(queued든 실행 중인
    running이든) 관찰 회차 불일치로 거부 — 409 응답 대기 중인 이전 회차가 다음
    회차를 done으로 덮는 부류가 불가능하다. 관찰 회차가 생존해 있으면(finalizing)
    transition 표가 종단 전이를 결정한다."""
    if write and not update_run_if_round(key, ent, status=status, exit=exit_code,
                                         ended=time.time(), detail="stale-suppressed"):
        log("STALE-SUPPRESS-SKIP dispatch#%s — 회차 가드 거부(이미 재회차)"
            % ent.get("dispatch_id"))
    log("FINALIZE-STALE dispatch#%s — 서버 CAS 거부, 보고 억제 (장부 %s)"
        % (ent.get("dispatch_id"), status))
    return "stale"


def finalize(runs_dir_name, key, ent, exit_code, tail="", summary=None, write=True,
             owns_report=None):
    """런 종료 보고. write=False면 장부 전환 없이 보고만 — 흡수 경로(선점이 이미
    전환을 장부에 반영) 전용: 이후 재회차 엔트리를 done으로 되덮지 않게 한다.

    소유권 게이트 (PR#47 리뷰 R3): 완료 전환·보고의 소유권을 감시자와 흡수 경로가
    같은 원자적 게이트에서 결정한다 — 보고 직전 claim_report()가 lock 안에서 관찰한
    session/round가 여전히 현재 회차인지 확인하고 보고 소유를 check-and-set한다.
    finalize 내부(보고 네트워크 호출)에서 대기 중인 이전 회차 감시자의 늦은 반환은
    다음 회차 엔트리의 queued/running 상태·감시를 바꾸지 못한다. 네트워크 호출(TT
    코멘트·진행 투영)은 lock 밖에서 실행된다. owns_report=True는 소유권을 이미 가진
    흡수 경로 호출(흡수 시점 claim 승계)이다. 전환은 update_run_if_round — 관찰
    회차가 현재 회차·running일 때만 장부에 반영된다.
    """
    issue, did = ent["issue_id"], ent["dispatch_id"]
    session = ent.get("session", "?")
    if summary is None:
        summary = _run_summary(key)
    if owns_report is None:
        owns_report = claim_report(key, ent, exit_code)
    if not owns_report:
        log("FINALIZE-SKIP dispatch#%s session=%s — 보고 소유권 없음 (다음 회차 선점, 흡수 경로 보고)"
            % (did, session))
        return "skipped"
    if exit_code == 0:
        # CAS 선(先) — 완료 전환 최종 판정은 서버 attempt/version CAS (TT 개선#1
        # 요구 2). 종료 투영과 완료 보고를 한 번에 접수한다(리뷰 R3): 서버가 현재
        # 회차로 인정할 때만 갱신+코멘트가 원자적으로 기록된다. 409면 둘 다 없음.
        # 기타 실패(타임아웃·오프라인)는 기존 best-effort대로 보고 진행 — 서버 장애가
        # 완료 보고를 지우면 안 된다. 단, 응답 유실(기록 후 타임아웃)은 재확인으로
        # 중복 발행을 막는다.
        if _verdict_start(summary) == 0:
            # 리뷰 판정 응답 — 정식 verdict 형식(첫 줄 판정·둘째 줄 subject)을 코멘트
            # 선두에 유지해 probe가 판정 코멘트로 인식한다. 러너 메타는 꼬리로.
            body = _fit_verdict(mask(summary), "\n\n— runner:%s dispatch#%s done exit=0 session=%s"
                                % (machine_name(), did, session))
        else:
            body = ("runner:%s dispatch#%s done exit=0 session=%s\n%s"
                    % (machine_name(), did, session, mask(summary)))
        proj = _project_with_retry(ent, "finished", body)
        if proj == "stale":
            return _stale_suppressed(key, ent, exit_code, "done", write)
        if proj is False and _terminal_recorded(ent, "finished"):
            proj = True  # 응답 유실 — 서버 기록 확인, 코멘트 중복 발행 금지
        if proj is not True:
            # CAS 우회 폴백 제거 (리뷰 R3) — 로컬 보관 후 progress 경유 재전송
            _store_pending_report(key, "finished", body, ent)
        log("DONE dispatch#%s exit=0 session=%s" % (did, session))
        if write:
            update_run_if_round(key, ent, status="done", exit=exit_code, ended=time.time())
        return "done"
    # D4GF: 이유는 로그 끝에서 정한다. 자리 부족이면 로그 중간의 승인 문구 인용보다 우선한다.
    log_end = _log_end(key)
    reason = failure_reason(log_end)
    # (M3BZS1G3 ①) 실패 출력에서 입력/승인 요구 시그니처 → crashed가 아니라 BLOCKED.
    # 재시도 하지 않고 사람에게 결정 지점을 넘긴다(TT측 waiting_for=human 연결).
    combined = (tail or "") + "\n" + (summary or "")
    sig = input_needed(combined) if reason == "unknown" else None
    if sig:
        bbody = ("runner:%s dispatch#%s BLOCKED — 입력/승인 요구 감지(%s) exit=%s session=%s "
                 "waiting_for=human. 재지시('승인' 또는 지시)를 기다림; 자동 재시도 없음.\n%s"
                 % (machine_name(), did, sig, exit_code, session, mask(combined[-1500:])))
        proj = _project_with_retry(ent, "failed", bbody)
        if proj == "stale":
            return _stale_suppressed(key, ent, exit_code, "blocked", write)
        if proj is False and _terminal_recorded(ent, "failed"):
            proj = True
        if proj is not True:
            # CAS 우회 폴백 제거 (리뷰 R3) — 로컬 보관 후 progress 경유 재전송
            _store_pending_report(key, "failed", bbody, ent)
        log("BLOCKED dispatch#%s signature=%s exit=%s session=%s" % (did, sig, exit_code, session))
        if write:
            update_run_if_round(key, ent, status="blocked", exit=exit_code,
                                blocked_on=sig, ended=time.time())
        return "blocked"
    # 첫 줄 형식은 probe가 읽는다(tt_lifecycle._CAPACITY_RE) — reason은 session 뒤에만 붙인다.
    shown = mask(tail or log_end or summary)
    why = REASON_TEXT.get(reason) or ("이유를 분류하지 못함 — 로그 마지막 줄: %s"
                                      % (_last_line(shown)[-300:] or "(로그 없음)"))
    fbody = ("runner:%s dispatch#%s failed exit=%s session=%s reason=%s\n%s\n\n%s"
             % (machine_name(), did, exit_code, session, reason, why,
                shown[-FAIL_TAIL_CHARS:]))
    proj = _project_with_retry(ent, "failed", fbody)
    if proj == "stale":
        return _stale_suppressed(key, ent, exit_code, "failed", write)
    if proj is False and _terminal_recorded(ent, "failed"):
        proj = True
    if proj is not True:
        # CAS 우회 폴백 제거 (리뷰 R3) — 로컬 보관 후 progress 경유 재전송
        _store_pending_report(key, "failed", fbody, ent)
    log("FAILED dispatch#%s exit=%s reason=%s" % (did, exit_code, reason))
    if write:
        update_run_if_round(key, ent, status="failed", exit=exit_code, ended=time.time())
    return "failed"


def pane_fingerprint(name, key=None):
    """무음 탐지용 지문: pane 마지막 10행 텍스트 + run 산출 파일(.log/.out) mtime.
    codex exec는 pane이 아니라 파일로 진행 출력을 써서 pane만 보면 건전한 장시간
    실행도 무음으로 보인다 — 파일 mtime 진행도 liveness로 친다. 판정 없으면 None."""
    try:
        r = tmux_run("capture-pane", "-p", "-t", name, "-S", "-10",
                     capture_output=True, text=True, errors="replace", timeout=10)
        if r.returncode != 0:
            return None
        h = hashlib.md5((r.stdout or "").rstrip().encode())
        if key:
            base = os.path.join(RUNTIME_DIR, key.replace("#", "_"))
            for suffix in (".log", ".out"):
                try:
                    h.update(("%s:%d" % (suffix, int(os.path.getmtime(base + suffix)))).encode())
                except OSError:
                    pass
        return h.hexdigest()
    except Exception:
        return None


def heartbeat_path(key):
    return os.path.join(HEARTBEAT_DIR, key.replace("#", "_") + ".hb.json")


def write_heartbeat(key, rec):
    os.makedirs(HEARTBEAT_DIR, exist_ok=True)
    tmp = heartbeat_path(key) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, heartbeat_path(key))


def read_heartbeat(key):
    try:
        with open(heartbeat_path(key)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def agent_hb_path(session):
    """KQJR: 에이전트 훅(tt-agent-hook.py)이 쓰는 세션별 heartbeat — 세션 이름 기준
    (계속 지시는 같은 세션을 다른 key로 재사용한다)."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session or "")
    return os.path.join(HEARTBEAT_DIR, "agent-%s.json" % safe)


def agent_hb_env(ent):
    """run_agent가 에이전트 env에 넣는 훅 기록 위치. 세션 없으면 없음."""
    session = (ent or {}).get("session")
    return {"TT_AGENT_HB_FILE": agent_hb_path(session)} if session else {}


def run_agent_env(prof, ent):
    """run_agent가 에이전트 CLI·pane 셸에 넘기는 env 전체.

    Q7SX: run-agent는 이미 떠 있는 tmux 서버 안에서 돌아 launchd의 TT_URL 대신
    tmux 전역 env를 물려받는다 — 에이전트의 tt가 기본값(127.0.0.1)으로 빠지지 않게
    runner의 TT_URL을 넣는다. 레지스트리 env_extra에 TT_URL이 있으면 그 값이 우선.
    6C4D: PATH에 TT_CLI_DIR(기본 ~/.local/bin)이 없으면 앞에 붙인다(env_extra.PATH 우선)."""
    env = agent_env(prof)
    extra = prof.get("env_extra") or {}
    if TT and "TT_URL" not in extra:
        env["TT_URL"] = TT
    # 6C4D: 같은 상속으로 PATH에 tt 설치 위치가 빠질 수 있다 — 없을 때만 앞에 붙인다
    if TT_CLI_DIR and "PATH" not in extra:
        cli = os.path.normpath(os.path.expanduser(TT_CLI_DIR))
        path = env["PATH"] if "PATH" in env else os.defpath  # 없으면 exec 폴백 경로 유지
        parts = [p for p in path.split(os.pathsep) if p]
        if cli not in [os.path.normpath(os.path.expanduser(p)) for p in parts]:
            env["PATH"] = os.pathsep.join([cli] + parts)
    env.update(agent_hb_env(ent))  # KQJR: 에이전트 훅 → 세션 heartbeat 위치
    env.update(agent_identity_env(ent))  # PE5K: 코멘트 작성자 = 발령된 에이전트
    return env


def agent_identity_env(ent):
    """PE5K: 에이전트 세션의 TT_AGENT는 발령된 에이전트 이름 — 러너 이름(runner@…)이나
    셸 dotfile의 오케스트레이터 이름이 코멘트 작성자로 남지 않게. dotfile은
    ${TT_AGENT:-…}처럼 기본값으로만 둬야 덮어쓰지 않는다(README)."""
    agent = (ent or {}).get("agent")
    return {"TT_AGENT": str(agent)} if agent else {}


def read_agent_hb(cur):
    """현재 회차(started 이후)의 에이전트 훅 기록만. 없거나 이전 회차면 None."""
    session = cur.get("session") or ""
    if not session:
        return None
    try:
        with open(agent_hb_path(session)) as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    ts = rec.get("ts") or 0
    if ts < (cur.get("started") or cur.get("ts") or 0):
        return None
    return rec


def heartbeat_pass():
    """상태파일 heartbeat 캡처 (TT 개선#1 요구 4) — 관찰과 판정의 분리.

    라이브 런(STALLABLE)마다 관찰 레코드 {ts, round, dispatch_id, session,
    pane_fp, pane_ts}를 상태파일에 기록한다. STALL 판정(stall_check)은 감시자
    스냅샷 ent가 아니라 이 파일을 근거로 한다. 관찰은 항상 신선한 장부 재판독
    기준이므로 파일의 round가 현재 회차를 나타낸다 — 스냅샷이 낡은 감시자는
    round 불일치로 스킵되어 이전 회차가 현재 회차 세션을 STALL-kill할 수 없다
    (A→B→C→B 구조적 방어). 지문 불변이면 pane_ts를 유지해 무음을 누적하고,
    변경되면 갱신한다. 복구(stalled→running)도 이 지점에서 관찰 기준으로 판정.
    """
    for key, cur in load_runs().items():
        if cur.get("status") not in run_state.STALLABLE:
            continue
        session = cur.get("session") or ""
        fp = pane_fingerprint(session, key)
        if fp is not None and run_stall_mode(cur) == "process":
            # QN0H 결함 B: --print 계열(claude -p 등)은 종료까지 pane이 구조적으로
            # 무음 — 지문 불변을 무음으로 세는 것은 오탐(20분 주기 필연 kill). 세션
            # 생존 자체를 진행 신호로 간주해 무음을 누적하지 않는다. hang 처리는
            # wall-clock TIMEOUT이 담당하므로 여기서 판정을 늦추지 않는다.
            rec = {"ts": time.time(), "round": _round_id(cur), "ok": True,
                   "dispatch_id": cur.get("dispatch_id"), "session": session,
                   "pane_fp": "process", "pane_ts": time.time()}
            write_heartbeat(key, rec)
            continue
        prev = read_heartbeat(key) or {}
        if fp is None:
            # 관찰 불가(세션 부재 등) — 직전 관찰을 보존하되 ok=False로 기록한다(리뷰
            # R6). stall_check는 유효 관찰이 없는 순회의 판정을 스킵하므로 과거 지문이
            # 신선한 heartbeat처럼 동작해 현재 세션을 kill하는 부류가 불가능하다.
            # 이전 회차 관찰자의 늦은 쓰기 + 동일 지문 조합도 무음을 승계하지 않게
            # 회차 가드 적용 (리뷰 R7): 이전 관찰이 다른 회차/세션이면 지문·무음 폐기.
            same_round = (prev.get("round") == _round_id(cur)
                          and prev.get("session") == session)
            rec = {"ts": time.time(), "round": _round_id(cur), "ok": False,
                   "dispatch_id": cur.get("dispatch_id"), "session": session,
                   "pane_fp": prev.get("pane_fp") if same_round else None,
                   "pane_ts": prev.get("pane_ts") if same_round else None}
            write_heartbeat(key, rec)
            continue
        # 지문은 회차 ID가 아니라 회차 간 같을 수 있다(R7) — 이전 관찰이 다른
        # 회차/세션 것이면 무음 기준을 승계하지 않고 새로 시작한다.
        same_round = (prev.get("round") == _round_id(cur)
                      and prev.get("session") == session)
        changed = (not same_round) or prev.get("pane_fp") != fp
        rec = {"ts": time.time(), "round": _round_id(cur), "ok": True,
               "dispatch_id": cur.get("dispatch_id"), "session": session,
               "pane_fp": fp,
               "pane_ts": time.time() if changed else (prev.get("pane_ts") or time.time()),
               "signal": "pane" if changed else prev.get("signal", "pane")}
        # KQJR: 에이전트 훅 heartbeat가 pane보다 새로우면 그것이 진행 신호다(주 신호).
        agent = read_agent_hb(cur)
        if agent:
            rec["agent_ts"], rec["agent_event"] = agent.get("ts"), agent.get("event")
            rec["in_tool"] = bool(agent.get("in_tool"))
            if (agent.get("ts") or 0) > (rec["pane_ts"] or 0):
                if (agent.get("ts") or 0) > (prev.get("agent_ts") or 0) and same_round:
                    changed = True
                rec["pane_ts"], rec["signal"] = agent["ts"], "agent"
        write_heartbeat(key, rec)
        if changed and cur.get("status") == "stalled":
            # 복구: 진행 신호 재관찰 → running 복귀 (전이표 stalled→running, 회차 가드)
            if set_status_if_round(key, cur, "running", stall_notified=False):
                log("STALL-RECOVER dispatch#%s session=%s — 진행 신호 재관찰, running 복귀"
                    % (cur.get("dispatch_id"), session))


def run_stall_mode(ent):
    """QN0H: 에이전트 stall 판정 모드. 기본 "pane"(지문 관찰), --print 드라이버류는
    agents.json에 "stall_mode": "process"로 세션 생존을 진행 신호로 쓴다. 프로필
    미해석은 보수적으로 기본 pane."""
    try:
        prof = resolve_profile({"agent": ent.get("agent")})
    except Exception:
        return "pane"
    if not prof:
        return "pane"
    return prof.get("stall_mode") or "pane"


def stall_check(key, ent, now):
    """(M3BZS1G3 ② → TT 개선#1 요구 4) STALL 판정 — 상태파일 heartbeat 프로토콜.

    판정 근거는 감시자 스냅샷이 아니라 heartbeat_pass가 기록한 상태파일이다:
    - 파일 부재·관찰 불가(pane_fp None) → 판정 스킵(보수적).
    - 파일 round ≠ 스냅샷 round → 낡은 회차의 감시자 — 스킵(재회차 방어).
    - 무음 누적(pane_ts 기준)이 임계를 넘으면 STALL 통지(+pane tail 진단) → kill.
    모든 장부 쓰기는 회차 가드(set_status_if_round/update_run_if_round) — stale
    감시자가 재회차 엔트리를 failed로 덮는 부류가 불가능하다. wall-clock TIMEOUT과
    구분되는 이벤트. 반환 True면 이번 순회 추가 판정 생략."""
    physical = session_work_state(ent.get("session") or "")
    if physical in ("missing", "idle"):
        cur = get_run(key)
        if cur is None or not _observes_round(cur, ent) or cur.get("status") not in run_state.STALLABLE:
            return True
        finalize(None, key, ent, 143, "session %s without exit marker" % physical)
        cleanup_terminal_session(key, ent)
        return True
    if run_stall_mode(ent) == "process":
        # QN0H 리뷰 ④: process 모드(--print 드라이버)는 pane 무음 판정 자체를
        # 하지 않는다 — 관찰자가 잠시 멈춰 pane_ts가 임계를 넘어도 stale 판정으로
        # kill하지 않게 판정 지점에서 이중 차단한다. hang은 wall-clock TIMEOUT 담당.
        return False
    hb = read_heartbeat(key)
    if hb is None or not hb.get("ok", True) or hb.get("pane_fp") is None:
        return False  # 무관찰/관찰 실패 순회 — 판정 스킵 (리뷰 R6)
    if hb.get("round") is not None and hb.get("round") != _round_id(ent):
        return False
    session = hb.get("session") or ent.get("session") or ""
    silent_for = now - (hb.get("pane_ts") or ent.get("started") or now)
    if hb.get("in_tool") and now - (hb.get("agent_ts") or 0) < AGENT_TOOL_MAX_S:
        # KQJR: 에이전트가 도구 실행 중(훅상 PreToolUse 이후 PostToolUse 없음) — 화면 정지는
        # 진행 중단이 아니다(TS-06~08). 상한을 넘으면 기존 무음 판정으로 돌아간다.
        return False
    if silent_for > STALL_SILENCE_S + STALL_KILL_AFTER_S:
        try:
            tmux_run("send-keys", "-t", session, "C-c", capture_output=True)
            time.sleep(10)
            tmux_run("kill-session", "-t", session, capture_output=True)
        except Exception:
            pass
        progress_projection(ent, "failed")  # kill 사유 코멘트는 아래 tt_comment(기존 관례)
        tt_comment(ent["issue_id"], "runner:%s dispatch#%s STALL-killed — %ds 이상 진행 신호 없음(exit과 무관) session=%s"
                   % (machine_name(), ent["dispatch_id"], int(silent_for), session))
        log("STALL-KILL dispatch#%s silent=%ds session=%s" % (ent["dispatch_id"], int(silent_for), session))
        if not update_run_if_round(key, ent, status="failed", detail="stall-killed", ended=time.time()):
            log("STALL-KILL-SKIP dispatch#%s — 회차 가드 거부(이미 재회차)" % ent["dispatch_id"])
        return True
    if silent_for > STALL_SILENCE_S and not ent.get("stall_notified"):
        progress_projection(ent, "stalled")  # stalled 판정 소유권: 오직 이 지점(서버 재계산 금지)
        tt_comment(ent["issue_id"], "runner:%s dispatch#%s STALL — %ds째 pane 출력 무음(TIMEOUT 아님, %ds 더 무음 시 kill). "
                   "waiting_for=agent. pane tail:\n%s"
                   % (machine_name(), ent["dispatch_id"], int(silent_for), STALL_KILL_AFTER_S,
                      session_tail(session, 800)))
        log("STALL dispatch#%s silent=%ds session=%s" % (ent["dispatch_id"], int(silent_for), session))
        set_status_if_round(key, ent, "stalled", stall_notified=True)
        return True
    return False


def watch_once():
    heartbeat_pass()  # 관찰 선(先) — 판정은 상태파일 근거 (요구 4)
    _flush_pending_reports()  # 접수 실패 종료 보고 CAS 재전송 (리뷰 R3)
    runs = load_runs()
    for key, ent in list(runs.items()):
        if ent.get("status") in run_state.TERMINAL:
            cleanup_terminal_session(key, ent)
            continue
        if ent.get("status") not in run_state.STALLABLE:
            continue
        base = key.replace("#", "_")
        done = os.path.join(RUNTIME_DIR, base + ".done")
        session = ent.get("session", "")
        if os.path.exists(done):
            try:
                with open(os.path.join(RUNTIME_DIR, base + ".exit")) as f:
                    rc = int(f.read().strip())
            except Exception:
                rc = 0
            finalize(None, key, ent, rc)
            cleanup_terminal_session(key, ent)
            continue
        if session and stall_check(key, ent, time.time()):
            continue
        started = ent.get("started") or ent.get("ts") or 0
        timeout = ent.get("timeout_s") or DEFAULT_TIMEOUT_S
        if started and time.time() - started > timeout:
            try:
                tmux_run("send-keys", "-t", session, "C-c", capture_output=True)
                time.sleep(10)
                tmux_run("kill-session", "-t", session, capture_output=True)
            except Exception:
                pass
            progress_projection(ent, "failed")
            tt_comment(ent["issue_id"], "runner:%s dispatch#%s TIMEOUT killed at %s session=%s"
                       % (machine_name(), ent["dispatch_id"], time.strftime("%F %T"), session))
            log("TIMEOUT dispatch#%s killed session=%s" % (ent["dispatch_id"], session))
            set_status(key, "failed", detail="timeout", ended=time.time())
            continue
        # 진행 투영 tick (TT M3EREF97-FXWQ): 지문 변경 = 진행, 변경 없어도 PROGRESS_S 주기마다
        # 갱신 POST(last_progress_at 전진). 근거는 상태파일 heartbeat(요구 4) —
        # stall 임계 초과 무음에서는 스킵(같은 순회 stall_check가 선행).
        hb = read_heartbeat(key)
        if hb is None or not hb.get("ok", True) or hb.get("pane_fp") is None:
            continue
        now_ts = time.time()
        silent_for = now_ts - (hb.get("pane_ts") or now_ts)
        if silent_for > STALL_SILENCE_S:
            continue
        if hb.get("pane_fp") != ent.get("progress_fp") or now_ts - (ent.get("progress_sent") or 0) > PROGRESS_S:
            update_run(key, progress_fp=hb.get("pane_fp"), progress_sent=now_ts)
            progress_projection(ent, "running", tail=progress_tail(key, session))


def progress_tail(key, session):
    """진행 꼬리 소스: 실행 산출 파일(.out→.log, finalize와 동일 우선순위) 마지막 줄.
    codex/plain 드라이버는 stdout을 파일로 돌려 pane가 실행 내내 비어 있다 —
    파일이 실제 진행 신호다(pane_fingerprint가 mtime를 쓰는 것과 같은 근거). 파일이
    없으면 pane capture로 폴백(계속 모드 send-keys 대화형 셸 등). best-effort."""
    base = os.path.join(RUNTIME_DIR, key.replace("#", "_"))
    for suffix in (".out", ".log"):
        try:
            with open(base + suffix, errors="replace") as f:
                f.seek(max(0, os.path.getsize(base + suffix) - 4096))
                lines = [l for l in f.read().splitlines() if l.strip()]
                if lines:
                    return mask(lines[-1])[:200]
        except OSError:
            pass
    return mask((session_tail(session, 200).rstrip().splitlines() or [""])[-1])[:200]


def watcher_loop(stop):
    while not stop.is_set():
        try:
            watch_once()
        except Exception as e:
            log("WATCH-ERROR %s: %s" % (type(e).__name__, e))
        stop.wait(WATCH_INTERVAL_S)


# ---------- polling (보상 경로; M3B5JHGP 인박스 = 실측 404) ----------

_inbox_warned = [0.0]
_unauth_warned = [0.0]


def poll_once():
    r = tt_http_raw("GET", "/agents/%s/pending" % urllib.parse.quote(RUNNER_NAME), auth=True)
    if isinstance(r, dict) and r.get("HTTP") == 404:
        if time.time() - _inbox_warned[0] > 3600:
            _inbox_warned[0] = time.time()
            log("INBOX-NOT-READY /agents/%s/pending 404 — M3B5JHGP 미구현, webhook 경로만 유효" % RUNNER_NAME)
        return
    if isinstance(r, dict) and r.get("HTTP") == 401:
        # 63YX: 소속 poll 에이전트가 없거나 시크릿이 다르면 매 주기 401 — 원인을 시간당 한 번
        if time.time() - _unauth_warned[0] > 3600:
            _unauth_warned[0] = time.time()
            log("POLL-UNAUTHORIZED /agents/%s/pending 401 — runner_name=%s인 receive_mode=poll "
                "에이전트가 없거나 시크릿 불일치(%s). hook 전용 러너면 TT_RUNNER_POLL=0으로 폴링을 끈다"
                % (RUNNER_NAME, RUNNER_NAME, (r.get("detail") or "")[:80]))
        return
    if not isinstance(r, list):
        return
    for item in r:
        try:
            deliver_item(item)
        except Exception as e:
            log("POLL-ITEM-FAIL %s" % e)


def deliver_item(p):
    """polling로 들어온 dispatch도 webhook과 동일한 execute_once 게이트를 통과한다."""
    if not all(k in p for k in ("dispatch_id", "issue_id", "message")):
        return
    if is_approval(instruction_of(p))[0]:
        # webhook 경로(_safe)와 동일 — 승인 메시지는 작업으로 실행하지 않는다(P34D: 중복
        # 승인·이미 풀린 대상의 승인이 에이전트 지시로 새는 것 방지).
        if not maybe_approve_release(p):
            log("APPROVE-NOTHING dispatch#%s — 대기 중인 held 런 없음" % p.get("dispatch_id"))
        return
    session, fresh = prepare(p)
    if fresh:
        execute_once(p, session)
    # ACK 제거(M58QRREG-A00H): 서버에 ack 라우트가 없어 매 발령마다 405 노이즈.
    # 수신 확인은 poll pickup의 status=ok 마킹(이중 전달 차단)이 이미 담당한다.


def start_background(stop):
    """serve의 백그라운드 스레드. 63YX: TT_RUNNER_POLL<=0이면 pending 폴링을 띄우지 않는다
    (hook 전용 러너 — 소속 poll 에이전트가 없으면 pending은 401뿐)."""
    started = ["watcher"]
    threading.Thread(target=watcher_loop, args=(stop,), daemon=True).start()
    if POLL_INTERVAL_S > 0:
        threading.Thread(target=poll_loop, args=(stop,), daemon=True).start()
        started.append("poll")
    log("BACKGROUND %s poll=%s" % ("+".join(started),
                                  "%ds" % POLL_INTERVAL_S if POLL_INTERVAL_S > 0 else "off"))
    return started


def poll_loop(stop):
    while not stop.is_set():
        try:
            poll_once()
        except Exception as e:
            log("POLL-ERROR %s: %s" % (type(e).__name__, e))
        stop.wait(POLL_INTERVAL_S)


# ---------- HTTP 수신기 (어댑터 골격 계승) ----------

# ---------- notify → Hermes 턴 (M8Y40HQ7-J53H) ----------

_notify_lock = threading.Lock()
_notify_recent = {}   # dedup key → 수락 시각
_notify_slots = []    # 최근 1시간 수락 시각(상한)
_notify_q = queue.Queue(maxsize=NOTIFY_QUEUE_MAX)
_notify_worker = None


def _notify_reset():
    """테스트용: dedup·상한·큐 초기화."""
    global _notify_q
    with _notify_lock:
        _notify_recent.clear()
        del _notify_slots[:]
        _notify_q = queue.Queue(maxsize=NOTIFY_QUEUE_MAX)


def notify_prompt(cmd):
    head = "[TT notify] %s — %s" % (cmd.get("issue_id"), cmd.get("reason") or "")
    meta = " ".join("%s=%s" % (k, cmd[k]) for k in ("kind", "rule", "severity")
                    if cmd.get(k))
    parts = [head]
    if meta:
        parts.append("(%s)" % meta)
    if cmd.get("text"):
        parts.append(str(cmd["text"])[:1500])
    parts.append(
        "카드를 tt show %s --json / tt why %s로 확인하고 판단하라:\n"
        "- kind=stall: 지금도 정체가 남아 있는지 먼저 재확인한다. 이미 해소됐으면 아무 조치 없이 종료한다."
        " 남아 있으면 권장 명령을 검토해 직접 수행하거나 담당 에이전트에게 tt dispatch한다.\n"
        "- blocked(waiting_for=human): 사람의 결정이 필요한 카드다. 직접 결정하지 말고"
        " 요약과 선택지를 사용자에게 전달한다.\n"
        "- 범위 변경·새 카드 생성·파괴적 명령은 사용자에게 먼저 묻는다.\n"
        "- 조치 여부와 무관하게 결과를 사용자(Telegram Home)에게 한 줄 보고한다."
        % (cmd.get("issue_id"), cmd.get("issue_id")))
    return "\n".join(parts)


def notify_post(url, data, headers, timeout):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _notify_key():
    try:
        with open(NOTIFY_KEY_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def deliver_notify(cmd):
    """Hermes API로 턴 1회를 만든다. 턴이 끝날 때까지 블록되므로 워커 스레드에서만 부른다."""
    body = {"model": NOTIFY_MODEL, "stream": False,
            "messages": [{"role": "user", "content": notify_prompt(cmd)}]}
    headers = {"Content-Type": "application/json"}
    key = _notify_key()
    if key:
        headers["Authorization"] = "Bearer %s" % key
    t0 = time.time()
    try:
        resp = notify_post("%s/chat/completions" % NOTIFY_URL,
                           json.dumps(body, ensure_ascii=False).encode(), headers,
                           NOTIFY_TIMEOUT_S)
        content = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        log("NOTIFY-DELIVERED issue=%s reason=%s %.0fs reply=%d자" % (
            cmd.get("issue_id"), cmd.get("reason"), time.time() - t0, len(content)))
    except Exception as e:
        log("NOTIFY-FAIL issue=%s reason=%s: %s: %s" % (
            cmd.get("issue_id"), cmd.get("reason"), type(e).__name__, e))


def _notify_loop(q):
    while True:
        cmd = q.get()
        try:
            deliver_notify(cmd)
        except Exception as e:  # 워커는 어떤 실패에도 살아 있어야 한다
            log("NOTIFY-WORKER-ERR %s: %s" % (type(e).__name__, e))


def _ensure_notify_worker():
    global _notify_worker
    with _notify_lock:
        if _notify_worker is None or _notify_worker[1] is not _notify_q \
                or not _notify_worker[0].is_alive():
            th = threading.Thread(target=_notify_loop, args=(_notify_q,), daemon=True)
            th.start()
            _notify_worker = (th, _notify_q)


def accept_notify(cmd, now=None):
    """notify 명령 수락 판정 → (HTTP 코드, 응답 본문). 전달은 비동기(워커 큐)다.

    200은 '러너가 받아 Hermes 큐에 넣었다'는 뜻이다(dispatch의 즉시 200과 같은 계약)."""
    now = time.time() if now is None else now
    if not NOTIFY_URL:
        return 501, {"detail": "notify not configured (TT_RUNNER_NOTIFY_URL)"}
    reason = str(cmd.get("reason") or "")
    if not cmd.get("kind") and reason.startswith("멘션"):
        # 멘션은 수신 측 멘션 자동응답 크론이 소유한다 — 같은 멘션에 턴 두 개 방지
        return 200, {"notify": "ignored", "why": "mention"}
    key = "%s|%s" % (cmd.get("issue_id"), cmd.get("stall_key") or reason)
    with _notify_lock:
        for k, ts in list(_notify_recent.items()):
            if now - ts >= NOTIFY_DEDUP_S:
                del _notify_recent[k]
        if key in _notify_recent:
            return 200, {"notify": "duplicate"}
        _notify_slots[:] = [t for t in _notify_slots if now - t < 3600]
        if len(_notify_slots) >= NOTIFY_MAX_PER_HOUR:
            log("NOTIFY-RATE-LIMIT issue=%s reason=%s" % (cmd.get("issue_id"), reason))
            return 429, {"detail": "notify rate limit %d/h" % NOTIFY_MAX_PER_HOUR}
        try:
            _notify_q.put_nowait(cmd)
        except queue.Full:
            log("NOTIFY-QUEUE-FULL issue=%s" % cmd.get("issue_id"))
            return 503, {"detail": "notify queue full"}
        _notify_recent[key] = now
        _notify_slots.append(now)
    _ensure_notify_worker()
    log("NOTIFY-QUEUED issue=%s reason=%s" % (cmd.get("issue_id"), reason))
    return 200, {"notify": "queued"}


class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "name": "tt-runner", "machine": machine_name(),
                                    "bind": BIND, "port": PORT})
        return self._send(404, {"detail": "not found"})

    def do_POST(self):
        if self.path != "/hook":
            return self._send(404, {"detail": "not found"})
        sec = load_secret()  # 기동 시 이미 fail-closed 확인
        auth = (self.headers.get("authorization") or "").replace("Bearer ", "")
        if auth != sec:
            log("REJECT 401 from %s" % self.client_address[0])
            return self._send(401, {"detail": "bad secret"})
        # reconcile release 명령 (서버 M3BZS1FS-5722 ③): dispatch가 아니라 x-tt-command로 온다.
        if self.headers.get("x-tt-command") == "release":
            try:
                n = int(self.headers.get("content-length", 0))
                cmd = json.loads(self.rfile.read(n).decode())
                if cmd.get("command") != "release" or "issue_id" not in cmd:
                    raise ValueError("not a release command")
            except Exception as e:
                return self._send(400, {"detail": "bad command payload: %s" % e})
            killed = release_issue(cmd["issue_id"], cmd.get("reason", ""))
            return self._send(200, {"released": killed})
        if self.headers.get("x-tt-command") == "notify":
            try:
                n = int(self.headers.get("content-length", 0))
                cmd = json.loads(self.rfile.read(n).decode())
                if cmd.get("command") != "notify" or "issue_id" not in cmd:
                    raise ValueError("not a notify command")
            except Exception as e:
                return self._send(400, {"detail": "bad command payload: %s" % e})
            code, out = accept_notify(cmd)
            return self._send(code, out)
        if not self.headers.get("x-tt-dispatch"):
            return self._send(400, {"detail": "missing X-Tt-Dispatch header"})
        try:
            n = int(self.headers.get("content-length", 0))
            p = json.loads(self.rfile.read(n).decode())
            for k in ("dispatch_id", "issue_id", "message"):
                if k not in p:
                    raise ValueError("missing " + k)
        except Exception as e:
            return self._send(400, {"detail": "bad payload: %s" % e})
        # (PR#47 리뷰 R1 3차) 응답 결정과 선점을 동기화: 회차 결정(claim)을 한 번,
        # 동기로 수행하고 200과 백그라운드 실행이 '동일한 선점 결과'를 공유한다 —
        # 완료 감시자의 running→done 전환(.done 마커)이 선점과 어떤 순서로 겹쳐도
        # 응답 == 실제 수락·선점한 회차. 장부 파일 연산만 동기 실행하고 네트워크
        # 부수효과(TT 코멘트·흡수 finalize 보고)는 deferred로 미뤄 즉시 200 계약 유지.
        decided = None
        if not is_approval(instruction_of(p))[0]:
            try:
                decided = preempt_round(p)
            except Exception as e:
                log("PREEMPT-FAIL dispatch#%s: %s: %s" % (p.get("dispatch_id"), type(e).__name__, e))
        threading.Thread(target=self._safe, args=(p, decided), daemon=True).start()
        if decided is None:
            # 승인 메시지(선점 없음) 또는 동기 선점 실패 — 무결정 추정으로 응답
            return self._send(200, {"context": ctx_token(decide_session(p))})
        return self._send(200, {"context": ctx_token(decided[0])})

    def _safe(self, p, decided=None):
        try:
            if is_approval(instruction_of(p))[0]:
                if not maybe_approve_release(p):
                    log("APPROVE-NOTHING dispatch#%s — 대기 중인 held 런 없음" % p.get("dispatch_id"))
                return
            if decided is None:
                # 동기 선점 실패(장부 I/O 등) — 백그라운드에서 재선점(기존 경로)
                session, fresh = prepare(p)
            else:
                session, fresh, deferred = decided
                run_deferred(deferred)  # 200 이후 발행 — 흡수 finalize·가시화 코멘트
            if fresh:
                execute_once(p, session)
        except Exception as e:
            log("ERROR dispatch#%s: %s: %s" % (p.get("dispatch_id"), type(e).__name__, e))

    def log_message(self, format, *args):  # http.server access log 억제
        pass


# ---------- CLI ----------

def cmd_status(key=None):
    runs = load_runs()
    if key:
        for k, v in runs.items():
            if k == key or k.endswith("#" + str(key)):
                print(json.dumps({k: v}, ensure_ascii=False, indent=1))
        return
    for k, v in sorted(runs.items()):
        print("%s  %-8s  %s  %s" % (k, v.get("status"), v.get("session"), v.get("exit", "")))


def cmd_attach(key):
    ent = find_by_key(key)
    if not ent:
        print("run not found: %s" % key)
        return 1
    os.execv("tmux", tmux_cmd("attach", "-t", ent["session"]))


def cmd_stop(key):
    ent = find_by_key(key)
    if not ent:
        print("run not found: %s" % key)
        return 1
    tmux_run("kill-session", "-t", ent["session"], capture_output=True)
    if ent.get("status") not in run_state.TERMINAL:
        # 실행 중 런의 중지는 전이표 경유(리뷰 R8). 종단 항목(keep_shell 생존 셸 등)은
        # 셸 정리만 — 상태는 이미 확정되어 재지정하지 않는다.
        set_status(ent["_key"], "failed", detail="stopped-by-cli", ended=time.time())
    print("killed %s" % ent["session"])


def find_by_key(key):
    runs = load_runs()
    for k, v in runs.items():
        if k == key or k.endswith("#" + str(key)):
            return dict(v, _key=k)
    return None


def release_issue(issue_id, reason=""):
    """서버 reconcile release 명령(M3BZS1FS-5722 ③): 이 이슈의 살아있는 런을 중지한다.
    순서: 장부를 먼저 cancelled(execute_once의 queued 게이트가 이후 시작을 차단) →
    tmux kill-session. 없으면 no-op. 반환: 종료한 세션 목록."""
    killed = []
    with ledger_lock():
        runs = load_runs()
        targets = [k for k, r in runs.items()
                   if str(r.get("issue_id")) == str(issue_id)
                   and r.get("status") in run_state.ACTIVE]
        done_keys = []
        for k in targets:
            try:
                run_state.transition(runs[k], "cancelled", detail="release-command",
                                     ended=time.time())
                done_keys.append(k)
            except run_state.IllegalTransition as e:
                log("RELEASE-TRANSITION-FAIL key=%s %s" % (k, e))
        targets = done_keys
        if targets:
            save_runs(runs)
    for k in targets:
        ent = runs[k]
        session = ent.get("session") or ""
        if session:
            try:
                subprocess.run(["tmux", "kill-session", "-t", session], capture_output=True)
            except Exception:
                pass
            killed.append(session)
        progress_projection(ent, "finished")  # 의도적 종료 — 활성 목록에서 소멸시킨다
        tt_comment(ent["issue_id"], "runner:%s dispatch#%s cancelled — 카드 terminalize로 실행 중지"
                   " (session=%s, %s)" % (machine_name(), ent.get("dispatch_id"), session, reason))
        log("RELEASE issue=%s key=%s session=%s (%s)" % (issue_id, k, session, reason))
    return killed


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    ensure_dirs()
    if cmd == "serve":
        load_secret()  # fail-closed
        if BIND == "0.0.0.0" or BIND == "":
            log("FATAL bind=0.0.0.0 금지 (tailnet/loopback만)")
            sys.exit(3)
        if not TT:
            log("FATAL TT_URL required")
            sys.exit(3)
        stop = threading.Event()
        start_background(stop)
        log("START bind=%s:%d machine=%s name=%s" % (BIND, PORT, machine_name(), RUNNER_NAME))
        ThreadingHTTPServer((BIND, PORT), H).serve_forever()
    elif cmd == "poll":
        load_secret()
        poll_once()
    elif cmd == "status":
        cmd_status(argv[2] if len(argv) > 2 else None)
    elif cmd == "attach":
        return cmd_attach(argv[2])
    elif cmd == "stop":
        return cmd_stop(argv[2])
    elif cmd == "run-agent":
        # argv: run-agent <key> <state_dir> <secret_path> <registry> <tt_url> [<tt_cli_dir>]
        a = argv[2:8] + ["", "", "", "", "", ""]
        set_runtime(a[1] or None, a[2] or None, a[3] or None, a[4] or None, a[5] or None)
        return run_agent(a[0])
    else:
        print("usage: tt-runner.py [serve|poll|status [key]|attach <key>|stop <key>]")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv) or 0)
