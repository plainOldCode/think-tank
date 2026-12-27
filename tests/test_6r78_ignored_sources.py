"""6R78(MATPPPN8-6R78): 무시한 훅이 어느 세션에서 왔는지 보인다.

사건(2026-12-26~27, MBP): `/health`의 ignored가 397까지 늘어 claude-mbp의 훅 유실로 읽혔지만,
실제로는 tmux 밖에 열어 둔 원격 제어 세션의 훅이었다. 세션 ID를 남기지 않아 사후 대조가 필요했다."""
import json
import os

import pytest

from test_kgx3_background_session import _bind, _health, _hook
from test_nedz_claude_adapter import PANE, env  # noqa: F401 (fixture)

RC, BG, TM = "19de57f4-aaaa-4bbb", "d9ea9556-aaaa-4bbb", "2ce311c6-aaaa-4bbb"
SECRET = "사적인-대화-내용"


@pytest.fixture
def sess(env, tmp_path, monkeypatch):  # noqa: F811
    d = tmp_path / "claude" / "sessions"
    d.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))

    def put(name, body):
        (d / ("%s.json" % name)).write_text(body if isinstance(body, str) else json.dumps(body))
    put(1, {"sessionId": RC, "kind": "interactive", "bridgeSessionId": "cse_1", "name": SECRET, "updatedAt": 2})
    put(2, {"sessionId": BG, "kind": "bg", "jobId": "d9ea9556", "updatedAt": 2})
    put(3, {"sessionId": TM, "kind": "interactive", "tmux": "x", "updatedAt": 2})
    return env[0], env[1], put, d


def _rows(url):
    return {r["session"]: r for r in _health(url)["ignored"]["sessions"]}


def test_무시한_훅을_세션별_건수와_출처로_보인다(sess):
    mod, url, _, _ = sess
    for _ in range(3):
        assert _hook(mod, "PostToolUse", sid=RC, cwd="/work/think-tank") == "ignored:other-pane"
    _hook(mod, "PostToolUse", sid=BG, cwd="/work/hicares")
    _hook(mod, "Stop", sid=TM, pane="%9", cwd="/work/etc")
    _hook(mod, "Stop", sid="ffffffff-0000")
    r = _rows(url)
    assert {k: (v["source"], v["count"], v["folder"]) for k, v in r.items()} == {
        "19de57f4": ("remote-control", 3, "think-tank"), "d9ea9556": ("background", 1, "hicares"),
        "2ce311c6": ("other", 1, "etc"), "ffffffff": ("unknown", 1, "")}
    ig = _health(url)["ignored"]
    assert ig["by_source"] == {"remote-control": 3, "background": 1, "other": 1, "unknown": 1} and ig["count"] == 6


def test_작업_중인_세션을_표시하고_끝나거나_오래되면_내린다(sess, monkeypatch):
    mod, url, _, _ = sess
    _hook(mod, "UserPromptSubmit", sid=RC)
    assert _rows(url)["19de57f4"]["active"] is True
    _hook(mod, "Notification", sid=RC)
    assert _rows(url)["19de57f4"]["active"] is True
    _hook(mod, "Stop", sid=RC)
    assert _rows(url)["19de57f4"]["active"] is False
    _hook(mod, "PostToolUse", sid=RC)
    real = mod.now
    monkeypatch.setattr(mod, "now", lambda: real() + mod.IGNORED_ACTIVE_S + 1)
    assert _rows(url)["19de57f4"]["active"] is False            # Stop 없이 끝난 세션


def test_원격_작업_중에도_발령을_미루지_않는다(sess):
    mod, url, _, _ = sess
    _hook(mod, "UserPromptSubmit", sid=RC)
    _bind(mod, url)                                              # 200으로 입력되고 ack된다


@pytest.mark.parametrize("body", ["{", "[]", "null", "\"x\"", "", {"sessionId": 5}, {"sessionId": RC},
                                  {"sessionId": RC, "kind": 3, "bridgeSessionId": ["x"], "updatedAt": "x"},
                                  "[" * 100000,
                                  # 리뷰 19942: 확인하지 않은 형식은 other로 단정하지 않는다
                                  *[{"sessionId": RC, "updatedAt": 2, **f} for f in (
                                      {"kind": ""}, {"kind": "future-kind"}, {"kind": ["bg"]}, {"kind": None}, {},
                                      *[{"kind": "interactive", "bridgeSessionId": b}
                                        for b in ({"id": "c"}, ["c"], "", None, 5, True)],
                                      {"kind": "bg", "bridgeSessionId": "c"}, {"kind": "interactive", "updatedAt": "2"},
                                      {"kind": "interactive", "updatedAt": None}, {"kind": "interactive", "updatedAt": True})]])
def test_세션_정보의_형식이_다르면_미상이고_훅은_실패하지_않는다(sess, body):
    mod, url, put, _ = sess
    put(1, body)
    assert _hook(mod, "Stop", sid=RC) == "ignored:other-pane"
    assert _rows(url)["19de57f4"]["source"] == "unknown"


def test_다른_파일이_깨져도_맞는_파일을_찾고_폴더가_없어도_동작한다(sess, monkeypatch, tmp_path):
    mod, url, put, d = sess
    put(0, "{")
    (d / "9.json").mkdir()
    _hook(mod, "Stop", sid=RC)
    assert _rows(url)["19de57f4"]["source"] == "remote-control"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "none"))
    assert _hook(mod, "Stop", sid=BG) == "ignored:other-pane"
    assert _rows(url)["d9ea9556"]["source"] == "unknown"


@pytest.mark.parametrize("ev", [{"sid": None}, {"sid": 7}, {"sid": ""}, {"sid": ["x"]}, {"sid": "x" * 5000},
                                {"sid": RC, "cwd": 5}, {"sid": RC, "cwd": "/a/" + "긴" * 500 + "\n가짜 로그"}])
def test_훅_입력의_형식이_달라도_집계하고_로그를_깨지_않는다(sess, ev):
    mod, url, _, _ = sess
    assert _hook(mod, "Stop", **ev) == "ignored:other-pane"
    rows = _health(url)["ignored"]["sessions"]
    assert len(rows) == 1 and rows[0]["count"] == 1 and len(rows[0]["session"]) <= 8 and len(rows[0]["folder"]) <= 40
    with open(mod.LOG) as f:
        assert not any(line.startswith("가짜") for line in f)


def test_대화_내용과_전체_경로는_남기지_않는다(sess):
    mod, url, _, _ = sess
    home = os.path.expanduser("~")
    _hook(mod, "UserPromptSubmit", sid=RC, prompt=SECRET, cwd=home)
    _hook(mod, "PostToolUse", sid=RC, tool_input={"command": SECRET}, tool_response=SECRET, cwd="/private/" + SECRET + "/repo")
    _hook(mod, "Notification", sid=RC, message=SECRET)
    _hook(mod, "Stop", sid=RC, last_assistant_message=SECRET, transcript_path="/x/" + SECRET)
    health = json.dumps(_health(url), ensure_ascii=False)
    with open(mod.LOG) as f, open(mod.STATE) as g:
        assert SECRET not in health + f.read() + g.read()
    assert RC not in health and _rows(url)["19de57f4"]["folder"] == "repo"


def test_로그는_세션마다_사유마다_제한하고_출처를_적는다(sess):
    mod, _, _, _ = sess
    for _ in range(4):
        _hook(mod, "PostToolUse", sid=RC, cwd="/w/repo")
        _hook(mod, "PostToolUse", sid=BG, cwd="/w/repo")
    with open(mod.LOG) as f:
        lines = [x for x in f if "hook-ignored" in x]
    assert len(lines) == 2
    assert "19de57f4 remote-control repo" in lines[0] and "d9ea9556 background repo" in lines[1]


def test_세션_수를_제한해도_총계와_출처별_건수는_줄지_않는다(sess):
    mod, url, _, _ = sess
    n = mod.IGNORED_SESSIONS_MAX + 5
    for i in range(n):
        _hook(mod, "Stop", sid="%08d-x" % i)
    ig = _health(url)["ignored"]
    assert len(ig["sessions"]) == mod.IGNORED_SESSIONS_MAX and ig["count"] == n and sum(ig["by_source"].values()) == n
    assert ig["sessions"][0]["session"] == "%08d" % (n - 1)      # 최근 것부터


def test_출처는_나중에_바뀌면_다시_확인한다(sess, monkeypatch):
    mod, url, put, _ = sess
    _hook(mod, "Stop", sid=TM, pane="%9")
    put(3, {"sessionId": TM, "kind": "interactive", "bridgeSessionId": "cse_2", "updatedAt": 3})
    real = mod.now
    monkeypatch.setattr(mod, "now", lambda: real() + mod.IGNORED_LOOKUP_S + 1)
    _hook(mod, "Stop", sid=TM, pane="%9")
    assert _rows(url)["2ce311c6"]["source"] == "remote-control"


def test_이전_버전의_상태에서도_이어서_센다(sess):
    mod, url, _, _ = sess
    with mod.state() as st:
        st["ignored"] = {"count": 397, "by_reason": {"no-pane": 397}, "logged": {"no-pane": mod.now()},
                         "last_at": mod.now(), "last_hook": "Stop", "last_reason": "no-pane"}
    assert _health(url)["ignored"]["sessions"] == []
    _hook(mod, "Stop", sid=RC)
    ig = _health(url)["ignored"]
    assert ig["count"] == 398 and ig["by_source"] == {"remote-control": 1}


def test_대상_pane의_훅은_집계하지_않는다(sess):
    mod, url, _, _ = sess
    _hook(mod, "Stop", sid=TM, pane=PANE)
    assert _health(url)["ignored"]["sessions"] == []


def test_이전_버전으로_되돌려도_상태를_읽을_수_있다(sess):
    mod, _, _, _ = sess
    _hook(mod, "Stop", sid=RC)
    ig = mod.read_state()["ignored"]                             # KGX3 버전이 바로 읽고 쓰는 키
    assert isinstance(ig["logged"], dict) and isinstance(ig["by_reason"], dict) and ig["count"] == 1


def test_같은_세션의_파일이_여럿이면_최신_형식을_따른다(sess):
    mod, _, put, _ = sess
    put(8, {"sessionId": RC, "kind": "interactive", "updatedAt": 9})
    assert mod.session_source(RC) == "other"
    put(8, {"sessionId": RC, "kind": "future-kind", "updatedAt": 9})
    assert mod.session_source(RC) == "unknown"
