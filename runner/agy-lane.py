#!/usr/bin/env python3
"""agy-lane — 상주 agy TUI 레인(tmux) 위에서 원샷 계약을 에뮬레이트하는 래퍼.

배경: agy 1.5.20 자동 업데이트 후 headless --print 원샷이 항상 OAuth 인증 요구로
실패한다(TUI 로그인 크리덴셜과 무관, AGY_ACCOUNT 지정·--sandbox 제거와 무관 —
2026-11-29 실증). TUI 세션은 인증이 유지되므로, tt-runner plain 드라이버의 계약을
상주 TUI 레인으로 에뮬레이트해 러너 코드 변경 없이 리뷰 레인을 살린다.

계약 (tt-runner.py run_agent의 plain 드라이버):
  - 호출: agy-lane [무시되는 플래그...] "<메시지>"   (메시지는 마지막 argv)
  - stdout: 에이전트 응답 전문 (러너가 .log로 수집 — 순수 응답만 출력)
  - stderr: 실패 시에만 진단 (성공 시 무출력 — .log 오염 방지)
  - exit: 0 성공 / 1 레인 상태 실패 / 3 타임아웃

동작: 메시지를 파일로 레인에 전달(멀티라인 타이핑 리스크 회피) → agy가 응답 전문을
출력 파일에 쓰고 완료 마커를 대화에 출력 → 래퍼가 파일을 수령해 stdout으로 내보낸다.
동시 dispatch는 flock으로 직렬화한다(레인 1개).
"""
import fcntl
import glob
import os
import subprocess
import sys
import time
import uuid
from typing import NoReturn

TMUX = "/opt/homebrew/bin/tmux"
LANE_TARGET = os.environ.get("AGY_LANE_TARGET", "0:0")
LANE_DIR = os.path.expanduser(os.environ.get("AGY_LANE_DIR", "~/Work/.agy-lane"))
LOCK_PATH = os.environ.get("AGY_LANE_LOCK",
                           os.path.expanduser("~/.local/state/agy-lane.lock"))
TIMEOUT_S = int(os.environ.get("AGY_LANE_TIMEOUT", "1500"))
POLL_S = 2
STABLE_POLLS = 2          # 출력 파일 크기 안정 판정 폴링 수
STABLE_MIN_AGE = 8        # 안정 수용 전 최소 경과(초) — 마커 분실 대비 폴백
PRUNE_AGE_S = 48 * 3600


def die(msg, code=1) -> NoReturn:
    sys.stderr.write("agy-lane: %s\n" % msg)
    sys.exit(code)


def tmux(*args, check=False):
    try:
        r = subprocess.run([TMUX, *args], capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        die("tmux 바이너리 없음: %s" % TMUX)
    except subprocess.TimeoutExpired:
        die("tmux 명령 타임아웃: %s" % " ".join(args[:2]))
    if check and r.returncode != 0:
        die("tmux %s 실패: %s" % (" ".join(args[:2]), (r.stderr or "").strip()[:200]))
    return r


def lane_session():
    return LANE_TARGET.split(":")[0]


def input_line_clean():
    """레인 입력줄이 비어 있는지 — 마지막 '>' 줄(구분선·상태바 제외)로 판정."""
    r = tmux("capture-pane", "-p", "-t", LANE_TARGET, "-S", "-40")
    lines = [ln.rstrip() for ln in (r.stdout or "").splitlines()]
    for ln in reversed(lines):
        s = ln.strip()
        if not s or set(s) == {"─"} or s.startswith("?"):
            continue
        if s.startswith(">"):
            # agy 업데이트(1.5.20+) 후 빈 입력줄이 "> Auto mode: …"로 렌더링됨 — 빈 입력으로 인정
            return s in (">",) or s.startswith("> Auto mode:")
        return False  # '>' 없이 다른 텍스트가 먼저 나오면 비정상
    return False


def pane_text():
    r = tmux("capture-pane", "-p", "-J", "-t", LANE_TARGET, "-S", "-160")
    return r.stdout or ""


def prune_old():
    now = time.time()
    for pat in ("msg-*.md", "out-*.md", "wrap-*.log"):
        for p in glob.glob(os.path.join(LANE_DIR, pat)):
            try:
                if now - os.path.getmtime(p) > PRUNE_AGE_S:
                    os.remove(p)
            except OSError:
                pass


def main():
    if len(sys.argv) < 2:
        die("usage: agy-lane [flags] <message>")
    message = sys.argv[-1]

    if tmux("has-session", "-t", lane_session()).returncode != 0:
        die("레인 세션 '%s' 없음 — agy TUI 세션 기동 필요" % lane_session())

    os.makedirs(LANE_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)

    lock = open(LOCK_PATH, "w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # 직렬화 — 이전 dispatch 완료까지 대기

    if not input_line_clean():
        die("레인 입력줄이 비어 있지 않음 — 수동 확인 필요 (capture로 잔존 텍스트 점검)")

    run_id = uuid.uuid4().hex[:12]
    msg_path = os.path.join(LANE_DIR, "msg-%s.md" % run_id)
    out_path = os.path.join(LANE_DIR, "out-%s.md" % run_id)
    wrap_log = os.path.join(LANE_DIR, "wrap-%s.log" % run_id)
    marker = "AGY_LANE_DONE_%s" % run_id

    def diag(line):
        with open(wrap_log, "a") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), line))

    prune_old()

    with open(msg_path, "w") as f:
        f.write(message)
    os.chmod(msg_path, 0o600)

    typed = ("지시 파일을 먼저 읽어라: %s — 파일 내용이 이번 작업 지시다. "
             "수행 후 응답 전문(최종 판정·보고 텍스트 전체)을 파일 %s 에 저장하라. "
             "저장 후 대화 마지막 줄에는 다음 문자열만 출력하라: %s"
             % (msg_path, out_path, marker))

    r = tmux("send-keys", "-t", LANE_TARGET, "-l", typed)
    if r.returncode != 0:
        die("send-keys 실패: %s" % (r.stderr or "").strip()[:200])
    tmux("send-keys", "-t", LANE_TARGET, "Enter")
    diag("sent run_id=%s msg=%dB" % (run_id, len(message)))

    started = time.time()
    deadline = started + TIMEOUT_S
    last_size = -1
    stable_count = 0
    while time.time() < deadline:
        time.sleep(POLL_S)
        dead = tmux("display-message", "-p", "-t", LANE_TARGET, "#{pane_dead}")
        if (dead.stdout or "").strip() == "1":
            die("레인 pane 종료 — agy TUI 세션 확인 필요")
        pane = pane_text()
        if os.path.exists(out_path):
            size = os.path.getsize(out_path)
            if marker in pane:
                content = open(out_path, errors="replace").read()
                if content.strip():
                    diag("done marker+file (%dB, %.0fs)" % (size, time.time() - started))
                    sys.stdout.write(content)
                    sys.exit(0)
            if size > 0 and size == last_size:
                stable_count += 1
                if stable_count >= STABLE_POLLS and time.time() - started >= STABLE_MIN_AGE:
                    content = open(out_path, errors="replace").read()
                    if content.strip():
                        diag("done stable-file 폴백 (%dB, %.0fs, 마커 미관측)"
                             % (size, time.time() - started))
                        sys.stdout.write(content)
                        sys.exit(0)
            else:
                stable_count = 0
            last_size = size
    die("타임아웃 %ds — out 파일 미생성/미완료 (wrap 로그: %s)" % (TIMEOUT_S, wrap_log), 3)


if __name__ == "__main__":
    main()
