"""63YX(M9NAD2FV-63YX): poll 에이전트가 없는 러너의 pending 폴링 401 반복.

hook 전용 러너가 60초마다 /agents/<runner>/pending → 401(소속 poll 에이전트 없음).
TT_RUNNER_POLL=0이면 폴링 스레드를 띄우지 않고, 401은 원인을 1시간에 한 번 로그로 남긴다.
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "runner"


def _load(monkeypatch, tmp_path, poll=None):
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.setenv("TT_RUNNER_STATE", str(tmp_path / "runner"))
    monkeypatch.setenv("TT_RUNNER_SECRET", str(tmp_path / "secret"))
    (tmp_path / "secret").write_text("s")
    monkeypatch.setenv("TT_RUNNER_REGISTRY", str(tmp_path / "registry.json"))
    monkeypatch.setenv("TT_URL", "http://127.0.0.1:1")
    if poll is None:
        monkeypatch.delenv("TT_RUNNER_POLL", raising=False)
    else:
        monkeypatch.setenv("TT_RUNNER_POLL", poll)
    spec = importlib.util.spec_from_file_location("iso_runner_63yx", ROOT / "tt-runner.py")
    r = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(r)
    logs = []
    monkeypatch.setattr(r, "log", lambda m: logs.append(m))
    return r, logs


class _Stop:
    def is_set(self):
        return True

    def wait(self, s):
        return True


@pytest.mark.parametrize("poll", ["0", "-1"])
def test_poll_0이면_폴링_스레드를_띄우지_않는다(monkeypatch, tmp_path, poll):
    r, logs = _load(monkeypatch, tmp_path, poll)
    started = r.start_background(_Stop())
    assert "poll" not in started and "watcher" in started
    assert any("poll=off" in m for m in logs), logs


def test_기본은_폴링한다(monkeypatch, tmp_path):
    r, logs = _load(monkeypatch, tmp_path)
    started = r.start_background(_Stop())
    assert "poll" in started and "watcher" in started
    assert any("poll=60s" in m for m in logs), logs


def test_pending_401은_원인을_시간당_한_번_로그한다(monkeypatch, tmp_path):
    r, logs = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(r, "tt_http_raw", lambda *a, **k: {"HTTP": 401, "detail": "pending inbox: 소속 러너 시크릿 불일치"})
    r.poll_once()
    r.poll_once()
    hits = [m for m in logs if m.startswith("POLL-UNAUTHORIZED")]
    assert len(hits) == 1, logs
    assert r.RUNNER_NAME in hits[0] and "TT_RUNNER_POLL=0" in hits[0] and "poll" in hits[0]
