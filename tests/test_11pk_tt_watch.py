"""M9FTYWRH-11PK: hermes 감시를 events/stream 단일 소비자로 — scripts/tt-watch.py.

hermes 본 세션이 카드마다 띄우던 백그라운드 폴링 워처(종료 알림이 본 세션 user 턴으로
주입됨)를 대체한다. 감시 목록(파일)에 카드를 올리면 SSE 소비자 1개가 변화만 모아
다이제스트로 외부 전달(hermes send — LLM·세션 없음)한다.
"""
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "tt-watch.py"
_spec = importlib.util.spec_from_file_location("tt_watch", SCRIPT)
tw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tw)


def ev(seq, kind, card, **payload):
    return {"seq": seq, "kind": kind, "entity": "issue", "entity_id": card,
            "payload": json.dumps(payload, ensure_ascii=False), "ts": "2026-12-11T10:00:00+0900"}


@pytest.fixture
def wl(tmp_path):
    return tmp_path / "watch.json"


def cli(wl, *a):
    return subprocess.run([sys.executable, str(SCRIPT), *a], capture_output=True, text=True,
                          env={**os.environ, "TT_WATCH_FILE": str(wl)}, timeout=10)


def test_감시_목록_add_list_rm(wl):
    r = cli(wl, "add", "M1-AAAA", "--until", "done", "--note", "배포 확인")
    assert r.returncode == 0, r.stderr
    assert stat.S_IMODE(wl.stat().st_mode) == 0o600
    assert "M1-AAAA" in cli(wl, "list").stdout
    assert cli(wl, "add", "M1-AAAA").returncode == 0           # 재등록은 갱신
    assert len(json.loads(wl.read_text())["cards"]) == 1
    assert cli(wl, "rm", "M1-AAAA").returncode == 0
    assert json.loads(wl.read_text())["cards"] == {}


def test_관련_이벤트만_한줄로():
    w = {"M1-AAAA": {"until": "done"}}
    line = tw.describe(ev(1, "issue.updated", "M1-AAAA", state="review", fields=["state", "completed_at"]), w)
    assert line == "M1-AAAA → review"
    line = tw.describe(ev(2, "comment.added", "M1-AAAA", author="codex-x",
                          preview="review: request-changes\nTT#M1@a1/x\n사유: head"), w)
    assert line.startswith("M1-AAAA codex-x: review: request-changes")
    # 감시 밖 카드, 상태 전이 아닌 수정, 일반 코멘트, 하트비트는 무시
    assert tw.describe(ev(3, "issue.updated", "M2-BBBB", state="done", fields=["state"]), w) is None
    assert tw.describe(ev(4, "issue.updated", "M1-AAAA", state="in_progress", fields=["lease_until"]), w) is None
    assert tw.describe(ev(5, "comment.added", "M1-AAAA", author="a", preview="진행 중 메모"), w) is None
    # 서버 경보(stall·hook 실패·blocked)는 신호
    assert tw.describe(ev(6, "comment.added", "M1-AAAA", author="tt-server",
                          preview="[stall] review-not-issued 12분"), w)
    assert tw.describe(ev(7, "comment.added", "M1-AAAA", author="runner@h",
                          preview="runner:h dispatch#9 finished rc=0"), w)


def test_다이제스트는_조용해지면_한번에(monkeypatch):
    sent = []
    d = tw.Digest(deliver=lambda text: sent.append(text) or True, quiet_s=60, max_wait_s=600)
    d.add("A → review", now=0)
    d.add("A codex: review: approve", now=10)
    d.add("A codex: review: approve", now=11)    # 중복 줄 흡수
    assert d.flush_due(now=50) is False and not sent
    assert d.flush_due(now=71) is True
    assert len(sent) == 1 and sent[0].count("\n") == 2 and "2건" in sent[0]
    # 계속 시끄러워도 max_wait에는 낸다
    for t in range(100, 800, 30):
        d.add("B %d" % t, now=t)
        d.flush_due(now=t)
    assert len(sent) == 2


def test_전달_실패면_버퍼_유지():
    calls = []

    def bad(text):
        calls.append(text)
        return False
    d = tw.Digest(deliver=bad, quiet_s=1, max_wait_s=10)
    d.add("A → done", now=0)
    assert d.flush_due(now=5) is False
    assert d.pending() == ["A → done"]


def test_until_도달하면_목록에서_빠진다(wl):
    tw.save_watch(str(wl), {"M1-AAAA": {"until": "done"}, "M3-CCCC": {}})
    sent = []
    st = tw.Watcher(str(wl), deliver=lambda t: sent.append(t) or True, quiet_s=0, max_wait_s=0)
    st.handle(ev(10, "issue.updated", "M1-AAAA", state="done", fields=["state"]), now=0)
    st.digest.flush_due(now=1)
    assert "M1-AAAA → done" in sent[0] and "감시 종료" in sent[0]
    assert set(json.loads(wl.read_text())["cards"]) == {"M3-CCCC"}


def test_SSE_파싱과_커서(tmp_path, wl):
    tw.save_watch(str(wl), {"M1-AAAA": {}})
    lines = []
    for e in (ev(41, "issue.updated", "M1-AAAA", state="blocked", fields=["state"]),
              ev(42, "issue.updated", "M9-ZZZZ", state="done", fields=["state"])):
        lines += ["id: %d" % e["seq"], "event: %s" % e["kind"], "data: " + json.dumps(e), ""]
    lines += [": ping", ""]
    sent = []
    cur = tmp_path / "seq"
    w = tw.Watcher(str(wl), deliver=lambda t: sent.append(t) or True, quiet_s=0, max_wait_s=0,
                   cursor_path=str(cur))
    w.consume(iter(lines), clock=lambda: 0.0)
    w.digest.flush_due(now=1)
    assert cur.read_text().strip() == "42"
    assert len(sent) == 1 and "M1-AAAA → blocked" in sent[0] and "M9-ZZZZ" not in sent[0]


def test_전달_명령은_stdin으로(tmp_path):
    out = tmp_path / "got.txt"
    deliver = tw.command_deliver([sys.executable, "-c",
                                  "import sys; open(%r,'w').write(sys.stdin.read())" % str(out)])
    assert deliver("가\n나") is True and out.read_text() == "가\n나"
    assert tw.command_deliver([sys.executable, "-c", "raise SystemExit(3)"])("x") is False


# ── 리뷰 16884 반영 ─────────────────────────────────────────────────────────

def test_서버의_pull·human_verify_전이도_신호다():
    w = {"M1-AAAA": {}}
    assert tw.describe(ev(1, "issue.updated", "M1-AAAA", state="in_progress", assignee="a", via="pull"), w) \
        == "M1-AAAA → in_progress"
    assert tw.describe(ev(2, "issue.updated", "M1-AAAA", state="done", via="human-verify", verifier="h"), w) \
        == "M1-AAAA → done"
    # fields가 있는데 state가 없으면 메타데이터 수정
    assert tw.describe(ev(3, "issue.updated", "M1-AAAA", state="review", fields=["lease_until"]), w) is None


def test_전송_중_추가된_줄은_유실되지_않는다():
    sent = []
    d = None

    def deliver(text):
        sent.append(text)
        if len(sent) == 1:
            import threading
            t = threading.Thread(target=d.add, args=("B", 5))   # 다른 스레드가 전송 중에 추가
            t.start()
            t.join(0.2)
        return True
    d = tw.Digest(deliver=deliver, quiet_s=0, max_wait_s=0)
    d.add("A", 0)
    d.flush_due(now=1)
    assert "A" in sent[0] and "B" not in sent[0]
    d.flush_due(now=10)
    assert d.pending() == [] and len(sent) == 2 and "B" in sent[1]


def test_전달_실패_후_재시작해도_알림이_남는다(tmp_path, wl):
    tw.save_watch(str(wl), {"M1-AAAA": {"until": "done"}})
    state = tmp_path / "st"
    w = tw.Watcher(str(wl), deliver=lambda t: False, quiet_s=0, max_wait_s=0,
                   cursor_path=str(state / "seq"))
    lines = ["id: 41", "event: issue.updated",
             "data: " + json.dumps(ev(41, "issue.updated", "M1-AAAA", state="done", fields=["state"])), ""]
    w.consume(iter(lines), clock=lambda: 0.0)
    assert (state / "seq").read_text().strip() == "41"
    sent = []
    w2 = tw.Watcher(str(wl), deliver=lambda t: sent.append(t) or True, quiet_s=0, max_wait_s=0,
                    cursor_path=str(state / "seq"))
    w2.digest.flush_due(now=1e9)
    assert sent and "M1-AAAA → done (감시 종료)" in sent[0]
    assert w2.digest.pending() == []
