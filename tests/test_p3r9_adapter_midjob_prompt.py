"""P3R9(M9MD1MHB-P3R9): 수령한 job 진행 중 태그 없는 프롬프트가 job을 놓치게 하지 않는다.

사건(5JF5 #1805, 2026-12-12): review-fix #1805 수령(ack) 뒤 같은 턴 안에서 백그라운드
작업 완료 알림이 프롬프트로 주입됐다(태그 없는 UserPromptSubmit → human). 어댑터가
current를 지워, 이어진 Stop이 'noted'로 끝나고 #1805는 running으로 남았다 — 서버는
점유 dispatch 때문에 리뷰 발령을 보류했다(stall:review-not-issued). claude는 턴 중
입력을 같은 턴 체인에서 이어 처리하므로 그 Stop이 job의 끝이다.
"""
from test_nedz_claude_adapter import PANE, _deliver, _progress, env  # noqa: F401 (fixture)


def _ack(mod, url, did=11):
    assert _deliver(url, did=did)[0] == 200
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit",
                        "prompt": "[job:%d] 작업" % did}, pane=PANE) == "ack:%d" % did


def test_수령한_job_중_태그_없는_프롬프트_뒤_Stop이_job을_완료한다(env):
    mod, url, _ = env
    _ack(mod, url)
    act = mod.on_hook({"hook_event_name": "UserPromptSubmit",
                       "prompt": "<task-notification> 테스트 완료"}, pane=PANE)
    assert mod.on_hook({"hook_event_name": "Stop", "last_assistant_message": "재제출했습니다"},
                       pane=PANE) == "finished:11"
    assert act == "human:in-job:11"                              # 로그에서 구분되게
    fin = _progress("finished")
    assert len(fin) == 1 and "재제출했습니다" in fin[0]["comment"]


def test_job_중_끼어든_입력도_사람_보류는_건다(env):
    mod, url, _ = env
    _ack(mod, url)
    t0 = mod.now()
    mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "사람이 끼어듦"}, pane=PANE)
    st = mod.read_state()
    assert st["human_until"] >= t0 + mod.HUMAN_HOLD_S - 1      # 다음 자동 입력은 기다린다
    assert st["busy"] is True


def test_완료된_job_뒤의_사람_입력은_기존대로_current를_비운다(env):
    mod, url, _ = env
    _ack(mod, url)
    mod.on_hook({"hook_event_name": "Stop"}, pane=PANE)
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "새 질문"},
                       pane=PANE) == "human"
    assert mod.read_state()["current"] is None
    mod.on_hook({"hook_event_name": "Stop"}, pane=PANE)
    assert len(_progress("finished")) == 1                     # 사람 턴의 Stop은 보고 없음


def test_수령_전_사람_입력은_기존대로_예약을_푼다(env):
    mod, url, _ = env
    assert _deliver(url, did=41)[0] == 200
    assert mod.on_hook({"hook_event_name": "UserPromptSubmit", "prompt": "사람 입력"},
                       pane=PANE) == "human"
    st = mod.read_state()
    assert st["current"] is None and st["reserved"] is None
