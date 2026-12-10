#!/usr/bin/env python3
"""TT 카드 감시 — events/stream 단일 소비자 + 변화 다이제스트 (M9FTYWRH-11PK, QF89 §6 P1).

hermes 본 세션이 카드마다 띄우던 백그라운드 폴링 워처(sleep·show 루프)를 대체한다. 그
워처들의 종료 알림이 본 세션 user 턴으로 주입돼 컨텍스트를 오염시켰다(QF89 진단: 기계
주입 63%, 컴팩션 57일 60회). 이 스크립트는

- 감시 목록 파일(TT_WATCH_FILE, 기본 ~/.config/tt-watch/watch.json, 0600)에 오른 카드만,
- GET $TT_URL/events/stream 하나로(Last-Event-ID 커서 재개),
- 신호만 골라(상태 전이, 리뷰 판정, 서버·러너 경보) 한 줄로 만들고,
- 조용해지면(quiet_s) 또는 최대 max_wait_s마다 묶어서 전달 명령의 stdin으로 넘긴다.
  기본 전달은 `hermes send -q --to telegram -f -` — LLM·에이전트 세션을 거치지 않는다.
- 카드에 --until STATE를 주면 그 상태에 도달한 뒤 목록에서 빠진다.

사용:
  tt-watch.py add CARD [--until done] [--note "왜 보는지"]
  tt-watch.py rm CARD | list
  tt-watch.py serve          # 상주(launchd/systemd). TT_URL 필요

환경변수: TT_URL, TT_WATCH_FILE, TT_WATCH_STATE_DIR(커서, 기본 ~/.local/state/tt-watch),
  TT_WATCH_DELIVER(전달 명령, shlex), TT_WATCH_QUIET_S(60), TT_WATCH_MAX_WAIT_S(600)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

DEFAULT_FILE = os.path.expanduser("~/.config/tt-watch/watch.json")
DEFAULT_STATE = os.path.expanduser("~/.local/state/tt-watch")
DEFAULT_DELIVER = "hermes send -q --to telegram -f -"
VERDICT = re.compile(r"^review:\s*(approve|request-changes)\b", re.I)
ALERT = re.compile(r"^(\[stall\]|\[tt-approval\]|⚠|runner:\S+ dispatch#\d+ (finished|STALL|TIMEOUT|held)|"
                   r"merge=|\[CI:fail\]|\[decision\]|verify → done)", re.I)


def log(msg):
    sys.stderr.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stderr.flush()


# ── 감시 목록 ──────────────────────────────────────────────────────────────

def load_watch(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("cards") or {}
    except (OSError, ValueError):
        return {}


def save_watch(path, cards):
    d = os.path.dirname(path) or "."
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".watch.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"cards": cards}, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ── 신호 판정 ──────────────────────────────────────────────────────────────

def describe(row, watch):
    """감시 카드의 신호 이벤트 → 한 줄, 아니면 None."""
    card = row.get("entity_id") or ""
    if row.get("entity") not in (None, "issue") or card not in watch:
        return None
    try:
        p = json.loads(row.get("payload") or "{}")
    except ValueError:
        return None
    kind = row.get("kind")
    if kind == "issue.updated":
        # 전이 이벤트 두 형태: PATCH {state, fields:[…state…]} / pull·human-verify {state, via}
        # (fields가 있는데 state가 없으면 lease·메타데이터 수정 — 리뷰 16884)
        fields = p.get("fields")
        if p.get("state") and (fields is None or "state" in fields):
            return "%s → %s" % (card, p["state"])
        return None
    if kind == "comment.added":
        first = (p.get("preview") or "").strip().split("\n", 1)[0][:140]
        if VERDICT.match(first) or ALERT.match(first):
            return "%s %s: %s" % (card, p.get("author") or "?", first)
    return None


class Digest:
    """변화 줄을 모아 조용해지면(quiet_s) 또는 첫 줄 뒤 max_wait_s에 한 번 전달한다.

    - 전달 실패면 버퍼를 유지해 다음 기회에 다시 낸다.
    - 소비자·ticker 두 스레드가 쓴다: 버퍼는 _lock, 전송은 _send_lock으로 직렬화하고
      전송 중 추가된 줄은 남긴 채 보낸 배치만 지운다(리뷰 16884).
    - store_path가 있으면 미전달 줄을 파일로 남긴다 — 커서는 처리 즉시 저장되므로 재시작
      뒤에도 알림이 유실되지 않는다(리뷰 16884)."""

    def __init__(self, deliver, quiet_s=60.0, max_wait_s=600.0, store_path=None):
        self.deliver, self.quiet_s, self.max_wait_s = deliver, quiet_s, max_wait_s
        self.store_path = store_path
        self._lock, self._send_lock = threading.Lock(), threading.Lock()
        self._lines, self._first, self._last = [], None, None
        if store_path:
            try:
                with open(store_path, encoding="utf-8") as f:
                    self._lines = list(json.load(f).get("lines") or [])
            except (OSError, ValueError):
                self._lines = []
            if self._lines:  # 재시작 직후 — 바로 낼 수 있게 시각을 과거로
                self._first = self._last = float("-inf")

    def _persist(self):
        if not self.store_path:
            return
        d = os.path.dirname(self.store_path) or "."
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".pending.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"lines": self._lines}, f, ensure_ascii=False)
        os.replace(tmp, self.store_path)

    def add(self, line, now):
        with self._lock:
            if line in self._lines:
                return
            self._lines.append(line)
            self._first = now if self._first is None else self._first
            self._last = now
            self._persist()

    def pending(self):
        with self._lock:
            return list(self._lines)

    def flush_due(self, now):
        with self._send_lock:
            with self._lock:
                if not self._lines:
                    return False
                if now - self._last < self.quiet_s and now - self._first < self.max_wait_s:
                    return False
                batch = list(self._lines)
            text = "[TT 감시] %d건\n%s" % (len(batch), "\n".join(batch))
            if not self.deliver(text):
                return False
            with self._lock:
                self._lines = [x for x in self._lines if x not in batch]
                if self._lines:
                    self._first = self._last = now
                else:
                    self._first = self._last = None
                self._persist()
            return True


def command_deliver(argv):
    def deliver(text):
        try:
            r = subprocess.run(argv, input=text, text=True, capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            log("deliver error: %s" % e)
            return False
        if r.returncode != 0:
            log("deliver rc=%d %s" % (r.returncode, (r.stderr or "")[-200:]))
        return r.returncode == 0
    return deliver


# ── 소비자 ─────────────────────────────────────────────────────────────────

def parse_sse(lines):
    ev_id = ev_data = None
    for raw in lines:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        line = raw.rstrip("\r\n")
        if not line:
            if ev_id and ev_data:
                try:
                    yield int(ev_id), json.loads(ev_data)
                except ValueError:
                    log("SSE parse skip id=%r" % ev_id)
            ev_id = ev_data = None
        elif line.startswith("id:"):
            ev_id = line[3:].strip()
        elif line.startswith("data:"):
            ev_data = (ev_data or "") + line[5:].strip()


class Watcher:
    def __init__(self, watch_path, deliver, quiet_s=60.0, max_wait_s=600.0, cursor_path=None):
        self.watch_path, self.cursor_path = watch_path, cursor_path
        store = os.path.join(os.path.dirname(cursor_path), "pending.json") if cursor_path else None
        self.digest = Digest(deliver, quiet_s, max_wait_s, store)
        self._watch, self._mtime = {}, None

    def watch(self):
        try:
            m = os.stat(self.watch_path).st_mtime_ns
        except OSError:
            m = None
        if m != self._mtime:
            self._watch, self._mtime = load_watch(self.watch_path), m
        return self._watch

    def handle(self, row, now):
        w = self.watch()
        line = describe(row, w)
        if not line:
            return
        card = row["entity_id"]
        until = (w.get(card) or {}).get("until")
        done = bool(until) and line == "%s → %s" % (card, until)
        self.digest.add(line + (" (감시 종료)" if done else ""), now)   # 줄을 먼저 영속화
        if done:
            cards = load_watch(self.watch_path)
            cards.pop(card, None)
            save_watch(self.watch_path, cards)

    def cursor(self):
        try:
            with open(self.cursor_path) as f:
                return int(f.read().strip() or 0)
        except (OSError, ValueError, TypeError):
            return None

    def save_cursor(self, seq):
        if self.cursor_path:
            os.makedirs(os.path.dirname(self.cursor_path), mode=0o700, exist_ok=True)
            with open(self.cursor_path, "w") as f:
                f.write(str(seq))

    def consume(self, lines, clock=time.monotonic):
        for seq, row in parse_sse(lines):
            self.handle(row, clock())
            self.save_cursor(seq)
            self.digest.flush_due(clock())


def last_seq(base):
    with urllib.request.urlopen("%s/events?after_seq=0&limit=1" % base, timeout=15) as r:
        return int(json.load(r).get("last_seq") or 0)


def serve(base, watcher, reconnect_s=5.0):
    stop = threading.Event()

    def ticker():  # 이벤트가 없어도 조용해진 다이제스트를 낸다
        while not stop.wait(5):
            watcher.digest.flush_due(time.monotonic())
    threading.Thread(target=ticker, daemon=True).start()
    while True:
        seq = watcher.cursor()
        if seq is None:  # 콜드 스타트 — 이력 재생 없이 현재부터
            try:
                seq = last_seq(base)
                watcher.save_cursor(seq)
            except Exception as e:  # noqa: BLE001
                log("last_seq fail: %s" % e)
                time.sleep(reconnect_s)
                continue
        req = urllib.request.Request("%s/events/stream?after_seq=%d" % (base, seq),
                                     headers={"Accept": "text/event-stream"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                log("stream open after_seq=%d" % seq)
                watcher.consume(r)
        except Exception as e:  # noqa: BLE001 — 끊기면 커서에서 재개
            log("stream: %s" % e)
        time.sleep(reconnect_s)


def main(argv=None):
    ap = argparse.ArgumentParser(description="TT 카드 감시(events/stream 단일 소비자)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("card")
    a.add_argument("--until")
    a.add_argument("--note", default="")
    sub.add_parser("rm").add_argument("card")
    sub.add_parser("list")
    sub.add_parser("serve")
    args = ap.parse_args(argv)
    path = os.environ.get("TT_WATCH_FILE", DEFAULT_FILE)
    cards = load_watch(path)
    if args.cmd == "add":
        cards[args.card] = {k: v for k, v in (("until", args.until), ("note", args.note),
                                              ("since", time.strftime("%Y-%m-%dT%H:%M:%S%z"))) if v}
        save_watch(path, cards)
        print("감시 %s%s" % (args.card, " (until %s)" % args.until if args.until else ""))
    elif args.cmd == "rm":
        cards.pop(args.card, None)
        save_watch(path, cards)
        print("해제 %s" % args.card)
    elif args.cmd == "list":
        for c, v in sorted(cards.items()):
            print("%s  until=%s  %s" % (c, v.get("until") or "-", v.get("note") or ""))
    else:
        base = os.environ.get("TT_URL", "").rstrip("/")
        if not base:
            ap.error("TT_URL 필요")
        state = os.environ.get("TT_WATCH_STATE_DIR", DEFAULT_STATE)
        w = Watcher(path, command_deliver(shlex.split(os.environ.get("TT_WATCH_DELIVER", DEFAULT_DELIVER))),
                    float(os.environ.get("TT_WATCH_QUIET_S", "60")),
                    float(os.environ.get("TT_WATCH_MAX_WAIT_S", "600")),
                    os.path.join(state, "seq"))
        serve(base, w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
