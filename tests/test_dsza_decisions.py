"""M9FTYWWJ-DSZA — 작업 중 선택(decision) 프로토콜 (QF89 §4.2), 서버 측.

에이전트가 작업 중 선택(권한·질문·메뉴)에 걸리면 어댑터가 decision을 올린다. 서버는 등급을
매긴다: L0 정책 파일 자동 응답 / L1 hermes / L2 사람. 파괴적·비가역 표현은 정책과 무관하게
L2. L2는 타임아웃 기본값으로 진행하지 않고, 사람 암구호(P34D) 없이는 답할 수 없다(hermes
대리 응답 금지). 응답은 에이전트 수신기로 전달되고, 어댑터가 반영 확인(applied)한다. 같은
L2 질문에 같은 응답이 3회 이어지면 L0 규칙 후보로 제안한다.
"""
import json

import pytest

import approval
from conftest import Hook, mk

PASS = "correct horse battery staple"
SECRET = "agent-secret-dsza"
AUTH = {"authorization": f"Bearer {SECRET}"}


@pytest.fixture
def hashfile(tmp_path, monkeypatch):
    path = str(tmp_path / "approval.hash")
    monkeypatch.setenv("TT_APPROVAL_HASH_FILE", path)
    approval.write_hash(PASS, path)
    return path


@pytest.fixture
def policy(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"rules": [
        {"name": "pg-gate-zero-mounts", "match": "pg-gate.*마운트 0개", "answer": "1", "level": "L0"},
        {"name": "lint-fix", "match": "lint 경고를 고칠까요", "level": "L1"},
        {"name": "bad-rule-destructive", "match": "rm -rf", "answer": "1", "level": "L0"},
    ]}))
    monkeypatch.setenv("TT_DECISION_POLICY", str(path))
    return path


def _agent(client, url, name="worker"):
    r = client.post("/agents", json={"name": name, "base_url": url, "receive_mode": "hook",
                                     "secret": SECRET})
    assert r.status_code in (200, 201), r.text


def _hermes(client, url):
    client.post("/agents", json={"name": "hermes", "base_url": url,
                                 "receive_mode": "hook", "notify_hook": True})


def _raise(client, iid, question, options=("1", "2"), kind="menu", headers=AUTH, **kw):
    return client.post(f"/issues/{iid}/decisions", headers=headers,
                       json={"agent": "worker", "kind": kind, "question": question,
                             "options": list(options), **kw})


def _received(cmd):
    return [p for h, p in Hook.received if p.get("command") == cmd or h.get("x-tt-command") == cmd]


def test_에이전트_secret_없이는_decision을_올릴_수_없다(client, hook_server):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    assert _raise(client, iid, "계속할까요?", headers={}).status_code == 403
    assert _raise(client, iid, "계속할까요?", headers={"authorization": "Bearer x"}).status_code == 403


def test_L0_정책_일치는_즉시_자동_응답되어_에이전트에_전달된다(client, hook_server, policy):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    Hook.received.clear()
    r = _raise(client, iid, "pg-gate 결과 마운트 0개 — 진행 방식을 고르세요", options=("1", "2", "3"))
    assert r.status_code == 201, r.text
    d = r.json()
    assert (d["level"], d["status"], d["answer"]) == ("L0", "answered", "1")
    assert d["answered_via"] == "policy:pg-gate-zero-mounts"
    got = _received("decision")
    assert got and got[-1]["decision_id"] == d["id"] and got[-1]["answer"] == "1"


def test_파괴적_표현은_정책이_L0여도_L2다(client, hook_server, policy):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    d = _raise(client, iid, "빌드 디렉터리를 rm -rf 할까요?", options=("1", "2")).json()
    assert (d["level"], d["status"]) == ("L2", "open")
    assert "파괴" in d["level_reason"]


def test_L2는_사람에게_알리고_hermes_대리_응답을_거부한다(client, hook_server, hashfile):
    _agent(client, hook_server)
    _hermes(client, hook_server)
    iid = mk(client)["id"]
    Hook.received.clear()
    d = _raise(client, iid, "운영 DB 마이그레이션을 지금 적용할까요?", options=("적용", "보류"),
               recommended="보류").json()
    assert d["level"] == "L2"
    notes = [p for p in _received("notify") if p.get("kind") == "decision"]
    assert notes and notes[-1]["level"] == "L2" and f"tt decide {iid} {d['id']}" in notes[-1]["text"]
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/answer", json={"answer": "적용", "author": "hermes"})
    assert r.status_code == 403
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/answer",
                    json={"answer": "적용", "author": "hermes", "passphrase": "guess"})
    assert r.status_code == 403
    assert client.get(f"/issues/{iid}/decisions").json()[0]["status"] == "open"   # 기본값 진행 없음


def test_L2는_사람_암구호로_답하고_어댑터_반영_확인으로_닫힌다(client, hook_server, hashfile):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    d = _raise(client, iid, "운영 DB 마이그레이션을 지금 적용할까요?", options=("적용", "보류")).json()
    Hook.received.clear()
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/answer",
                    json={"answer": "보류", "author": "human@laptop", "passphrase": PASS})
    assert r.status_code == 200, r.text
    a = r.json()
    assert (a["status"], a["answer"], a["answered_via"]) == ("answered", "보류", "human")
    assert _received("decision")[-1]["answer"] == "보류"
    assert client.post(f"/issues/{iid}/decisions/{d['id']}/answer",
                       json={"answer": "적용", "passphrase": PASS}).status_code == 409
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/applied", headers=AUTH, json={})
    assert r.status_code == 200 and r.json()["status"] == "applied"


def test_선택지_밖_응답은_거부(client, hook_server, hashfile):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    d = _raise(client, iid, "운영 배포할까요?", options=("예", "아니오")).json()
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/answer",
                    json={"answer": "글쎄", "passphrase": PASS})
    assert r.status_code == 422


def test_L1은_hermes가_답할_수_있다(client, hook_server, policy):
    _agent(client, hook_server)
    _hermes(client, hook_server)
    iid = mk(client)["id"]
    Hook.received.clear()
    d = _raise(client, iid, "lint 경고를 고칠까요?", options=("예", "아니오")).json()
    assert d["level"] == "L1"
    assert [p for p in _received("notify") if p.get("kind") == "decision" and p.get("level") == "L1"]
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/answer", json={"answer": "예", "author": "hermes"})
    assert r.status_code == 200 and r.json()["answered_via"] == "hermes"


def test_정책_없는_질문은_L2_기본(client, hook_server):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    assert _raise(client, iid, "어느 쪽으로 갈까요?").json()["level"] == "L2"


def test_같은_L2_질문에_같은_응답_3회면_L0_규칙_후보(client, hook_server, hashfile):
    _agent(client, hook_server)
    for n in range(3):
        iid = mk(client)["id"]
        d = _raise(client, iid, f"pg-gate 마운트 {n}개 — 진행?", options=("1", "2")).json()
        assert client.post(f"/issues/{iid}/decisions/{d['id']}/answer",
                           json={"answer": "1", "passphrase": PASS}).status_code == 200
    cands = client.get("/decisions/rule-candidates").json()
    assert len(cands) == 1 and cands[0]["answer"] == "1" and cands[0]["count"] == 3
    assert cands[0]["suggested_rule"]["level"] == "L0"


def test_열린_decision_목록과_why에_표시(client, hook_server):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    d = _raise(client, iid, "어느 쪽으로 갈까요?").json()
    assert [x["id"] for x in client.get("/decisions", params={"status": "open"}).json()] == [d["id"]]
    why = client.get(f"/issues/{iid}/why-blocked").json()
    assert any(x["id"] == d["id"] for x in why.get("open_decisions", []))


# ── 리뷰 16879 반영 ─────────────────────────────────────────────────────────

def test_전달_실패한_응답은_같은_응답_재시도로_재전달된다(client, hook_server, hashfile):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    d = _raise(client, iid, "운영 배포할까요?", options=("예", "아니오")).json()
    Hook.mode = "fail"
    a = client.post(f"/issues/{iid}/decisions/{d['id']}/answer",
                    json={"answer": "아니오", "passphrase": PASS}).json()
    assert a["status"] == "answered" and a["delivery"].startswith("error")
    # 전달 실패 + 미반영 = 여전히 대기 — 목록과 why-blocked에서 보인다
    assert [x["id"] for x in client.get("/decisions", params={"status": "pending"}).json()] == [d["id"]]
    why = client.get(f"/issues/{iid}/why-blocked")
    assert why.status_code == 200 and why.json()["open_decisions"][0]["delivery"].startswith("error")
    Hook.mode = "ok"
    Hook.received.clear()
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/answer", json={"answer": "아니오"})
    assert r.status_code == 200, r.text                 # 같은 응답 = 멱등 재전달(암구호 재입력 불요)
    assert r.json()["delivery"] == "ok" and r.json()["delivery_attempts"] == 2
    assert _received("decision")[-1]["answer"] == "아니오"
    assert client.post(f"/issues/{iid}/decisions/{d['id']}/answer",
                       json={"answer": "예", "passphrase": PASS}).status_code == 409   # 다른 응답은 불가
    r = client.post(f"/issues/{iid}/decisions/{d['id']}/redeliver")
    assert r.status_code == 200 and r.json()["delivery_attempts"] == 3
    client.post(f"/issues/{iid}/decisions/{d['id']}/applied", headers=AUTH, json={})
    assert client.get("/decisions", params={"status": "pending"}).json() == []
    assert client.post(f"/issues/{iid}/decisions/{d['id']}/redeliver").status_code == 409


def test_이미_blocked인_카드의_why에도_decision이_실린다(client, hook_server):
    _agent(client, hook_server)
    iid = mk(client)["id"]
    r = client.patch(f"/issues/{iid}", json={"state": "blocked", "waiting_for": "human",
                                              "blocked_detail": "다른 사유",
                                              "blocked_question": "진행할까?",
                                              "blocked_options": ["예", "아니오"], "blocked_default": "아니오"})
    assert r.status_code == 200, r.text
    assert client.get(f"/issues/{iid}").json()["state"] == "blocked"
    d = _raise(client, iid, "어느 쪽으로 갈까요?").json()
    why = client.get(f"/issues/{iid}/why-blocked").json()
    assert why["waiting_for"] == "human"
    assert [x["id"] for x in why["open_decisions"]] == [d["id"]]
    assert f"tt decide {iid} {d['id']} <선택지>" in why["next_commands"]


# ── 리뷰 17006 반영 ─────────────────────────────────────────────────────────

def test_상대경로_알림_수신기도_TT_NOTIFY_BASE로_해석되고_실패가_생성을_막지_않는다(
        client, hook_server, monkeypatch):
    base, path = hook_server.rsplit("/", 1)
    monkeypatch.setenv("TT_NOTIFY_BASE", base)
    _agent(client, hook_server)
    # 이름순으로 먼저 오는 상대경로 수신기 + 깨진 수신기 + 정상 수신기
    client.post("/agents", json={"name": "a-rel", "base_url": "/" + path, "receive_mode": "hook",
                                 "notify_hook": True})
    client.post("/agents", json={"name": "b-hermes", "base_url": hook_server, "receive_mode": "hook",
                                 "notify_hook": True})
    monkeypatch.delenv("TT_NOTIFY_BASE")          # 등록 후 접두어가 사라져도 생성은 성공해야 한다
    iid = mk(client)["id"]
    Hook.received.clear()
    r = _raise(client, iid, "운영 배포할까요?", options=("예", "아니오"))
    assert r.status_code == 201, r.text
    assert any(n.startswith("a-rel:") and not n.endswith(":ok") for n in r.json()["notified"])
    assert "b-hermes:ok" in r.json()["notified"]
    monkeypatch.setenv("TT_NOTIFY_BASE", base)
    Hook.received.clear()
    r = _raise(client, iid, "운영 배포할까요?", options=("예", "아니오"))
    assert "a-rel:ok" in r.json()["notified"]
    assert len([p for p in _received("notify") if p.get("kind") == "decision"]) == 2


def test_재전달_권장_명령은_공백·인용부호_선택지를_보존한다(client, hook_server, policy):
    import shlex
    _agent(client, hook_server)
    _hermes(client, hook_server)
    iid = mk(client)["id"]
    opt = "keep \"working\" now"
    d = _raise(client, iid, "lint 경고를 고칠까요?", options=(opt, "stop")).json()
    Hook.mode = "fail"
    client.post(f"/issues/{iid}/decisions/{d['id']}/answer", json={"answer": opt, "author": "hermes"})
    Hook.mode = "ok"
    cmds = [c for c in client.get(f"/issues/{iid}/why-blocked").json()["next_commands"]
            if c.startswith("tt decide")]
    argv = shlex.split(cmds[0], comments=True)
    assert argv[:4] == ["tt", "decide", iid, str(d["id"])] and argv[4] == opt


# ── CLI ────────────────────────────────────────────────────────────────────

def test_cli_decisions와_decide(tmp_path, monkeypatch, policy, hook_server):
    import os
    import socket
    import subprocess
    import threading
    import time
    import pathlib
    import uvicorn
    from app import create_app
    app = create_app(str(tmp_path / "cli.db"))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    cli = pathlib.Path(__file__).resolve().parents[1] / "cli" / "tt"
    env = {**os.environ, "TT_URL": url, "TT_AGENT": "hermes"}

    def run(*a):
        # start_new_session(setsid 시스템콜, macOS 포함): 제어 터미널 없음 — /dev/tty를 열 수 없는 에이전트 환경과 같다
        return subprocess.run(["bash", str(cli), *a], env=env, capture_output=True, text=True,
                              timeout=15, stdin=subprocess.DEVNULL, start_new_session=True)
    import urllib.request

    def post(path, body, headers=None):
        req = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json", **(headers or {})})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    post("/agents", {"name": "worker", "base_url": hook_server, "receive_mode": "hook", "secret": SECRET})
    iid = post("/issues", {"title": "t", "acceptance": "a"})["id"]
    l1 = post(f"/issues/{iid}/decisions", {"agent": "worker", "kind": "question",
                                           "question": "lint 경고를 고칠까요?", "options": ["예", "아니오"]}, AUTH)
    l2 = post(f"/issues/{iid}/decisions", {"agent": "worker", "kind": "question",
                                           "question": "운영 배포할까요?", "options": ["예", "아니오"]}, AUTH)
    out = run("decisions")
    assert out.returncode == 0 and f"#{l1['id']} [L1 open]" in out.stdout and f"#{l2['id']} [L2 open]" in out.stdout
    r = run("decide", iid, str(l1["id"]), "예")
    assert r.returncode == 0, r.stderr
    assert "hermes" in r.stdout
    r = run("decide", iid, str(l2["id"]), "예")
    assert r.returncode != 0 and "대리 응답 금지" in r.stderr
    server.should_exit = True
