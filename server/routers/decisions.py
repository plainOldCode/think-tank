"""작업 중 선택(decision) API — M9FTYWWJ-DSZA (QF89 §4.2). 규칙은 server/decisions.py."""
import hmac
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

import approval
import db as dbmod
import decisions
import service
from service import Ctx

router = APIRouter()


def get_ctx(request: Request) -> Ctx:
    return request.app.state.ctx


class DecisionIn(BaseModel):
    agent: str
    kind: str = "question"
    question: str
    options: list[str]
    recommended: str = ""
    dispatch_id: int | None = None
    context: str = ""


class WithdrawIn(BaseModel):
    reason: str = ""


class AnswerIn(BaseModel):
    answer: str
    author: str = ""
    passphrase: str = ""


def _agent_auth(c, name, request):
    """에이전트 secret Bearer 필수 — decision은 작업 중인 에이전트(어댑터)만 올린다."""
    ag = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
    if ag is None:
        raise HTTPException(404, f"agent {name} 미등록")
    sec = ag["secret"] or ""
    got = (request.headers.get("authorization") or "").replace("Bearer ", "", 1)
    if not sec or not hmac.compare_digest(got.encode(), sec.encode()):
        raise HTTPException(403, "agent secret 불일치(또는 secret 없는 에이전트)")
    return ag


def _deliver(c, d):
    """응답을 에이전트 수신기로 전달하고 결과를 행에 남긴다 — 실패해도 answered로 남아
    pending 목록·why-blocked에 보이고, 같은 응답 재시도나 /redeliver로 다시 보낸다(리뷰 16879).
    어댑터가 반영 후 applied를 보낸다."""
    ag = c.execute("SELECT * FROM agents WHERE name=?", (d["agent"],)).fetchone()
    if ag is None or not ag["base_url"]:
        res = "no-receiver"
    else:
        status, detail = service.send_command(
            ag, "decision", d["issue_id"], "decision:%s" % d["level"], dispatch_id=d.get("dispatch_id"),
            extra={"decision_id": d["id"], "answer": d["answer"], "kind": d["kind"],
                   "options": d["options"], "level": d["level"]})
        res = status if status == "ok" else "error: " + (detail or "")[:80]
    c.execute("UPDATE decisions SET delivery=?, delivery_attempts=delivery_attempts+1 WHERE id=?",
              (res, d["id"]))
    c.commit()
    return _get(c, d["issue_id"], d["id"])


def _notify(c, d):
    """L1·L2 — notify_hook 에이전트(hermes 등)에게 선택지 알림. L2는 사람에게 전달할 몫."""
    rows = c.execute("SELECT * FROM agents WHERE enabled=1 AND notify_hook=1 ORDER BY name").fetchall()
    out = []
    for ag in rows:
        status, _ = service.send_command(
            ag, "notify", d["issue_id"], "decision:%s" % d["level"], text=decisions.render(d),
            extra={"kind": "decision", "level": d["level"], "decision_id": d["id"],
                   "options": d["options"], "human_only": d["level"] == "L2"})
        out.append("%s:%s" % (ag["name"], status))
    return out


def _get(c, issue_id, xid):
    d = decisions.to_dict(c.execute("SELECT * FROM decisions WHERE id=? AND issue_id=?",
                                    (xid, issue_id)).fetchone())
    if d is None:
        raise HTTPException(404, f"decision {xid} not found on {issue_id}")
    return d


@router.post("/issues/{issue_id}/decisions", status_code=201,
             summary="DSZA: 작업 중 선택을 올린다(어댑터) — L0 정책 자동 / L1 hermes / L2 사람")
def raise_decision(issue_id: str, p: DecisionIn, request: Request, ctx: Ctx = Depends(get_ctx)):
    if p.kind not in decisions.KINDS:
        raise HTTPException(422, f"kind는 {decisions.KINDS}")
    opts = [o.strip() for o in p.options if o and o.strip()]
    if not p.question.strip() or not opts or len(set(opts)) != len(opts):
        raise HTTPException(422, "question과 서로 다른 options(1개 이상) 필요")
    if p.recommended and p.recommended not in opts:
        raise HTTPException(422, "recommended는 options 중 하나")
    with ctx.con() as c:
        decisions.ensure(c)
        service.get_issue(c, issue_id)
        _agent_auth(c, p.agent, request)
        level, why, auto, rule = decisions.classify(p.kind, p.question, opts, p.context)
        now = dbmod.now()
        cur = c.execute(
            "INSERT INTO decisions (issue_id, dispatch_id, agent, kind, question, options, recommended,"
            " context, level, level_reason, fingerprint, status, answer, answered_by, answered_via,"
            " created_at, answered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (issue_id, p.dispatch_id, p.agent, p.kind, p.question.strip(), json.dumps(opts, ensure_ascii=False),
             p.recommended, p.context[:2000], level, why, decisions.fingerprint(p.kind, p.question, opts),
             "answered" if auto else "open", auto, "policy" if auto else None,
             ("policy:%s" % rule) if auto else None, now, now if auto else None))
        d = _get(c, issue_id, cur.lastrowid)
        service.record_comment(c, issue_id, "tt-server",
                               "[decision] #%d %s %s — %s%s" % (
                                   d["id"], level, p.kind, d["question"][:200],
                                   (" → 자동 응답 %r(%s)" % (auto, d["answered_via"])) if auto else ""),
                               notify_human=False)
        c.commit()
        if auto:
            d = _deliver(c, d)
        else:
            d["notified"] = _notify(c, d)
    return d


@router.post("/issues/{issue_id}/decisions/{xid}/answer",
             summary="DSZA: decision 응답 — L2는 사람 암구호 필수(대리 응답 금지), L1은 hermes 가능")
def answer_decision(issue_id: str, xid: int, p: AnswerIn, ctx: Ctx = Depends(get_ctx)):
    author = (p.author or "").strip() or "human"
    with ctx.con() as c:
        decisions.ensure(c)
        d = _get(c, issue_id, xid)
        if d["status"] == "answered" and p.answer == d["answer"]:
            # 같은 응답 재시도 = 멱등 재전달. 이미 승인된 응답이라 암구호를 다시 받지 않는다
            return d if d.get("delivery") == "ok" else _deliver(c, d)
        if d["status"] != "open":
            raise HTTPException(409, f"decision {xid} 는 이미 {d['status']}")
        if p.answer not in d["options"]:
            raise HTTPException(422, "answer는 options 중 하나: %s" % d["options"])
        via = "hermes" if d["level"] == "L1" else "human"
        if d["level"] == "L2" or p.passphrase:
            stored = approval.load_hash()
            if not stored:
                raise HTTPException(503, "승인 암구호 미설정 — L2 decision은 사람 암구호로만 답한다")
            if approval.recent_fails(c) >= approval.max_fails():
                raise HTTPException(429, "승인 잠김 — 최근 실패 %d회" % approval.max_fails())
            ok = bool(p.passphrase) and approval.verify(p.passphrase, stored)
            approval.record(c, ok, issue_id, 0, author, "" if ok else "decision-bad-passphrase:%d" % xid)
            if not ok:
                service.record_comment(c, issue_id, "tt-server",
                                       "[tt-approval] decision#%d 승인 거부 — %s (주장 주체: %s)"
                                       % (xid, "암구호 없음" if not p.passphrase else "암구호 불일치", author),
                                       notify_human=False)
                c.commit()
                raise HTTPException(403, "L2 decision은 사람 암구호로만 답한다")
            via = "human"
        now = dbmod.now()
        n = c.execute("UPDATE decisions SET status='answered', answer=?, answered_by=?, answered_via=?,"
                      " answered_at=? WHERE id=? AND status='open'", (p.answer, author, via, now, xid)).rowcount
        if n != 1:
            raise HTTPException(409, f"decision {xid} 는 이미 답변됨")
        service.record_comment(c, issue_id, "tt-server",
                               "[decision] #%d 응답 %r (%s, %s)" % (xid, p.answer, via, author),
                               notify_human=False)
        c.commit()
        d = _deliver(c, _get(c, issue_id, xid))
    return d


@router.post("/issues/{issue_id}/decisions/{xid}/redeliver",
             summary="DSZA: 답했지만 반영 전인 decision 응답을 다시 전달(수신기 일시 장애 복구)")
def redeliver_decision(issue_id: str, xid: int, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        decisions.ensure(c)
        d = _get(c, issue_id, xid)
        if d["status"] != "answered":
            raise HTTPException(409, f"decision {xid} 는 {d['status']} — 재전달은 answered(반영 전)만")
        return _deliver(c, d)


@router.post("/issues/{issue_id}/decisions/{xid}/applied",
             summary="DSZA: 어댑터가 응답 반영을 다음 훅으로 확인 → applied")
def applied_decision(issue_id: str, xid: int, request: Request, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        decisions.ensure(c)
        d = _get(c, issue_id, xid)
        _agent_auth(c, d["agent"], request)
        if d["status"] == "open":
            raise HTTPException(409, "아직 답변 전")
        # 읽은 뒤에 철회됐을 수 있다 — 상태를 조건으로 갱신하고, 재시도(이미 applied)는 그대로 돌려준다
        n = c.execute("UPDATE decisions SET status='applied', applied_at=? WHERE id=? AND status='answered'",
                      (dbmod.now(), xid)).rowcount
        c.commit()
        d = _get(c, issue_id, xid)
        if n != 1 and d["status"] != "applied":
            raise HTTPException(409, f"decision {xid} 는 {d['status']}")
        return d


@router.post("/issues/{issue_id}/decisions/{xid}/withdraw",
             summary="PQP9: 어댑터가 더 기다리지 않는 decision을 철회(화면에서 먼저 답함·시간 초과)")
def withdraw_decision(issue_id: str, xid: int, p: WithdrawIn, request: Request, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        decisions.ensure(c)
        d = _get(c, issue_id, xid)
        _agent_auth(c, d["agent"], request)
        n = c.execute("UPDATE decisions SET status='withdrawn' WHERE id=? AND status IN ('open','answered')",
                      (xid,)).rowcount
        if n != 1:
            raise HTTPException(409, f"decision {xid} 는 이미 {d['status']}")
        service.record_comment(c, issue_id, "tt-server",
                               "[decision] #%d 철회 — %s" % (xid, (p.reason or "사유 없음")[:200]),
                               notify_human=False)
        c.commit()
        return _get(c, issue_id, xid)


@router.get("/issues/{issue_id}/decisions")
def list_issue_decisions(issue_id: str, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        decisions.ensure(c)
        return [decisions.to_dict(r) for r in c.execute(
            "SELECT * FROM decisions WHERE issue_id=? ORDER BY id DESC", (issue_id,)).fetchall()]


@router.get("/decisions")
def list_decisions(status: str = "", limit: int = 100, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        decisions.ensure(c)
        q, args = "SELECT * FROM decisions", []
        if status == "pending":
            q += " WHERE status IN (%s)" % ",".join("?" * len(decisions.PENDING))
            args = list(decisions.PENDING)
        elif status:
            q, args = q + " WHERE status=?", [status]
        return [decisions.to_dict(r) for r in c.execute(q + " ORDER BY id DESC LIMIT ?",
                                                         (*args, max(1, min(limit, 500)))).fetchall()]


@router.get("/decisions/rule-candidates",
            summary="DSZA: 같은 L2 질문에 같은 사람 응답 3회 → L0 정책 규칙 후보(제안만, 자동 적용 없음)")
def decision_rule_candidates(min_count: int = 3, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        decisions.ensure(c)
        return decisions.rule_candidates(c, max(2, min_count))
