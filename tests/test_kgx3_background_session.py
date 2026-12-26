"""KGX3(MAS3ZGKG-KGX3): 백그라운드로 넘어간 claude 세션의 훅을 알아보고, 무시한 훅을 드러낸다.

사건(WSAK, 2026-12-12~26): claude-mbp 대화가 백그라운드 작업으로 넘어가 훅이 TMUX_PANE 없이
실행됐다. 어댑터는 다른 pane의 훅으로 보고 기록 없이 버렸고, 도착한 지시 35건이 모두
ENTER-LOST/failed로 남았다. 연결 증거는 어댑터가 방금 입력한 `[job:N]`이 그 세션의
프롬프트로 돌아오는 것이다(claude 내부 파일 형식에 기대지 않는다).
"""
import json
import sqlite3
import urllib.request

from test_api import make_dispatch, progress_post, reg_agent
from test_nedz_claude_adapter import PANE, _deliver, _progress, _wait, env  # noqa: F401 (fixture)

BG = "058ad64e-bg"


def _hook(mod, name, sid=BG, pane="", **kw):
    return mod.on_hook({"hook_event_name": name, "session_id": sid, **kw}, pane=pane)


def _health(url):
    with urllib.request.urlopen(url.replace("/hook", "/health"), timeout=5) as r:
        return json.loads(r.read())


def _bind(mod, url, did=11):
    assert _deliver(url, did=did)[0] == 200
    assert _hook(mod, "UserPromptSubmit", prompt="[job:%d] 작업" % did) == "ack:%d" % did


def test_백그라운드_세션이_입력한_job을_받으면_ack와_finished를_기록한다(env):
    mod, url, _ = env
    _bind(mod, url)
    assert len(_progress("running")) == 1
    assert _hook(mod, "Stop", last_assistant_message="끝") == "finished:11"
    assert len(_progress("finished")) == 1 and not _progress("failed")
    assert _health(url)["background_session"] is True


def test_연결된_세션의_사람_입력은_자동_입력을_멈춘다(env):
    mod, url, _ = env
    _bind(mod, url)
    _hook(mod, "Stop")
    assert _hook(mod, "UserPromptSubmit", prompt="사람 질문") == "human"
    _hook(mod, "Stop")
    code, body = _deliver(url, did=12)
    assert code == 503 and body["error"] == "human-in-control"


def test_다른_백그라운드_세션은_연결된_뒤에도_무시한다(env):
    mod, url, _ = env
    _bind(mod, url)
    assert _hook(mod, "Stop", sid="other") == "ignored:other-pane"
    assert _hook(mod, "UserPromptSubmit", sid="other", prompt="개인 작업") == "ignored:other-pane"
    st = mod.read_state()
    assert st["current"] == "11" and not st["human_until"] and not _progress("finished")


def test_입력한_적_없는_job이나_본문_속_태그로는_연결되지_않는다(env):
    mod, url, _ = env
    _deliver(url)
    for prompt in ("[job:999] x", "로그에 [job:11] 이라고 나옵니다", ""):
        assert _hook(mod, "UserPromptSubmit", prompt=prompt) == "ignored:other-pane"
    assert not _progress("running") and _health(url)["background_session"] is False


def test_이미_수령된_job의_태그로는_다른_세션이_연결되지_않는다(env):
    mod, url, _ = env
    _bind(mod, url)
    assert _hook(mod, "UserPromptSubmit", sid="other", prompt="[job:11] 작업") == "ignored:other-pane"
    assert _hook(mod, "Stop", sid="other") == "ignored:other-pane"


def test_session_id가_없거나_형식이_다르면_무시하고_사유를_남긴다(env):
    mod, url, _ = env
    _deliver(url)
    for sid in ("", None, 7, {"id": BG}):
        assert _hook(mod, "UserPromptSubmit", sid=sid, prompt="[job:11] 작업") == "ignored:other-pane"
    ig = _health(url)["ignored"]
    assert ig["count"] == 4 and ig["by_reason"] == {"no-pane": 4}
    assert not _progress("running")


def test_다른_pane의_세션은_job_태그가_있어도_연결되지_않는다(env):
    mod, url, _ = env
    _deliver(url)
    assert _hook(mod, "UserPromptSubmit", pane="%9", prompt="[job:11] 작업") == "ignored:other-pane"
    assert _health(url)["ignored"]["by_reason"] == {"other-pane": 1}


def test_pane에서_다시_입력을_받으면_백그라운드_연결을_푼다(env):
    mod, url, _ = env
    _bind(mod, url)
    _hook(mod, "Stop")
    _hook(mod, "Notification", sid="fg", pane=PANE)            # 넘겨준 pane 쪽 알림은 유지
    assert _health(url)["background_session"] is True
    _hook(mod, "UserPromptSubmit", sid="fg", pane=PANE, prompt="돌아왔다")
    assert _health(url)["background_session"] is False
    assert _hook(mod, "Stop") == "ignored:other-pane"


def test_무시한_훅은_health에_세고_로그는_사유마다_제한한다(env):
    mod, url, _ = env
    assert _health(url)["ignored"]["count"] == 0
    for _ in range(5):
        _hook(mod, "PostToolUse", sid="x")
    _hook(mod, "Stop", sid="y", pane="%9")
    ig = _health(url)["ignored"]
    assert ig["count"] == 6 and ig["by_reason"] == {"no-pane": 5, "other-pane": 1}
    assert ig["last_hook"] == "Stop" and ig["last_reason"] == "other-pane" and ig["last_at"]
    with open(mod.LOG) as f:
        lines = [l for l in f if "hook-ignored" in l]
    assert len(lines) == 2


def test_수령_훅이_없으면_수령_미확인으로_적고_재발령을_바로_권하지_않는다(env):
    mod, url, _ = env
    _deliver(url)
    assert _wait(lambda: _progress("failed"), t=4)
    c = _progress("failed")[0]["comment"]
    assert "수령 미확인" in c and "재발령 필요" not in c


def test_수령_미확인_뒤_늦게_도착한_job도_완료까지_서버에_기록된다(env, client):
    """서버는 (dispatch, session)마다 코멘트 있는 종료 보고를 한 번만 받는다 — 같은 session으로
    failed 뒤 finished를 보내면 버려져 running으로 남는다."""
    mod, url, _ = env
    reg_agent(client, "http://127.0.0.1:9/hook", "claude-mbp")
    iid = client.post("/issues", json={"title": "t", "acceptance": "a"}).json()["id"]
    did = make_dispatch(client, iid, "claude-mbp")
    _deliver(url, did=did, iid=iid)
    assert _wait(lambda: _progress("failed"), t=4)
    assert _hook(mod, "UserPromptSubmit", prompt="[job:%d] 작업" % did) == "ack:%d" % did
    assert _hook(mod, "Stop", last_assistant_message="늦었지만 끝") == "finished:%d" % did
    for b in _progress():
        assert progress_post(client, iid, did, b).status_code == 200
    with sqlite3.connect(client.app.state.db_path) as c:
        assert c.execute("SELECT run_state FROM dispatches WHERE id=?", (did,)).fetchone()[0] == "finished"
    assert any("늦었지만 끝" in x["body"] for x in client.get(f"/issues/{iid}").json()["comments"])
