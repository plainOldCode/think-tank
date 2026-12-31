"""이슈 라우터 — 생성/조회/claim/pull/patch/verify/comments/why-blocked."""
import json
import re
import shlex

from fastapi import APIRouter, Depends, HTTPException, Request

import config
import db as dbmod
import service
import stalls
import policy
import verdicts  # 9WWK — 판정 파서 단일 소스
from models import ClaimIn, CommentIn, IssueCreate, IssuePatch, LeaseIn, ReviewClaimIn, VerifyIn
from service import Ctx
from verification import legacy_result

router = APIRouter()


def get_ctx(request: Request) -> Ctx:
    return request.app.state.ctx


@router.post("/issues", status_code=201)
def create_issue(p: IssueCreate, ctx: Ctx = Depends(get_ctx)):
    if p.state not in {"todo", "backlog"}:
        raise HTTPException(422, "new issues must start in todo or backlog")
    iid = dbmod.new_id()
    ts = dbmod.now()
    nominee = ""
    # P8MN(M5283KGX-P8MN): auto 라벨 = 자율 pull 승격 — VERIFY(정확한 명령) 없는
    # 승격은 거부한다("missing fields are a refuse-to-spawn condition").
    if "auto" in p.labels and not (p.brief_verify or "").strip():
        raise HTTPException(422, "auto 라벨 카드는 brief_verify(정확한 검증 명령)가 필요합니다 "
                            "(P8MN — 자율 pull 전제)")
    # TT 개선#3d: 자기발의 규약 — label=self는 backlog에서 시작, WIP 1,
    # 승격은 사람/트리아지만(패치 게이트). 발의자는 nominee로 기록해 배정.
    if "self" in p.labels:
        if not p.nominee or not p.nominee.strip():
            raise HTTPException(422, "self 카드는 nominee(발의자)가 필요하다 (TT 개선#3d)")
        nominee = p.nominee.strip()
        p.state = "backlog"
    with ctx.con() as c:
        c.execute("BEGIN IMMEDIATE")  # TT 개선#3d R3: WIP 검사와 INSERT 직렬화
        if p.parent_id:
            service.get_issue(c, p.parent_id)
        if nominee:
            held = c.execute(
                "SELECT COUNT(*) n FROM issues WHERE archived=0 AND state NOT IN ('done','cancelled') "
                "AND nominee=? AND (labels LIKE ? OR labels LIKE ? OR labels LIKE ? OR labels=?)",
                (nominee, "%,self,%", "self,%", "%,self", "self")).fetchone()["n"]
            if held >= 1:
                raise HTTPException(
                    409, f"self WIP 1: {nominee}의 열린 자기발의 카드가 이미 있다 — "
                         "종료 후 재발의 (TT 개선#3d)")
        c.execute(
            "INSERT INTO issues (id,title,body,acceptance,state,priority,labels,assignee,nominee,parent_id,created_at,updated_at,todo_since,"
            "brief_scope,brief_verify,brief_forbidden,brief_timebox) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (iid, p.title, p.body, p.acceptance, p.state, p.priority, ",".join(p.labels),
             nominee, nominee, p.parent_id, ts, ts, ts if p.state == "todo" else None,
             (p.brief_scope or "").strip(), (p.brief_verify or "").strip(),
             (p.brief_forbidden or "").strip(), (p.brief_timebox or "").strip()),
        )
        service.log_event(c, "issue.created", "issue", iid,
                          {"title": p.title[:80], "state": p.state, "parent": p.parent_id,
                           "has_acceptance": bool(p.acceptance.strip())})
        c.commit()
        row = service.get_issue(c, iid)
    return dbmod.to_dict(row)


@router.get("/issues")
def list_issues(state: str | None = None, parent: str | None = None, label: str | None = None,
                assignee: str | None = None, q: str | None = None, limit: int = 200,
                archived: str = "no", completed_before: str | None = None,
                offset: int = 0,
                ctx: Ctx = Depends(get_ctx)):
    sql = "SELECT * FROM issues WHERE 1=1"
    args: list = []
    if archived == "no":
        sql += " AND archived=0"
    elif archived == "only":
        sql += " AND archived=1"
    if completed_before:
        # 자동 아카이브 후보 직접 질의(M3ZRGTSF-N95X) — created_at DESC 페이지에
        # 가려진 오래된 done이 영구 기아하지 않게 한다(리뷰 R4).
        sql += " AND completed_at IS NOT NULL AND completed_at < ?"
        args.append(completed_before)
    if state:
        sql += " AND state=?"
        args.append(state)
    if parent == "none":
        sql += " AND parent_id IS NULL"
    elif parent:
        sql += " AND parent_id=?"
        args.append(parent)
    if label:
        sql += " AND (labels LIKE ? OR labels LIKE ? OR labels LIKE ? OR labels= ?)"
        args += [f"%,{label},%", f"{label},%", f"%,{label}", label]
    if assignee is not None:
        sql += " AND assignee=?"
        args.append(assignee)
    if q:
        sql += " AND (title LIKE ? OR body LIKE ?)"
        args += [f"%{q}%", f"%{q}%"]
    # 같은 초에 생긴 카드의 순서도 고정한다 — 쪽을 나눠 읽을 때 빠지거나 겹치지 않게(0420)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
    args.append(max(0, min(limit, 1000)))
    args.append(max(0, offset))
    with ctx.con() as c:
        rows = c.execute(sql, args).fetchall()
        return [service.enrich_blocked(c, dbmod.to_dict(r)) for r in rows]


@router.get("/issues/{issue_id}")
def get_issue_full(issue_id: str, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        row = service.get_issue(c, issue_id)
        children = c.execute("SELECT * FROM issues WHERE parent_id=? ORDER BY created_at", (issue_id,)).fetchall()
        out = service.enrich_blocked(c, dbmod.to_dict(row))
        out["children"] = [service.enrich_blocked(c, dbmod.to_dict(r)) for r in children]
        out["comments"] = dbmod.comments_of(c, issue_id)
    return out


@router.get("/issues/{issue_id}/tree")
def get_tree(issue_id: str, ctx: Ctx = Depends(get_ctx)):
    def build(iid, depth, c):
        row = service.get_issue(c, iid)
        node = dbmod.to_dict(row)
        node["depth"] = depth
        kids = c.execute("SELECT id FROM issues WHERE parent_id=? ORDER BY created_at", (iid,)).fetchall()
        node["tree"] = [build(k["id"], depth + 1, c) for k in kids]
        return node

    with ctx.con() as c:
        return build(issue_id, 0, c)


def _validate_gate_fields(question, options, default):
    """HDPB(M5283MWX-HDPB) — blocked 게이트 필수 필드 검증(pstack gates.md 형식).
    정규화된 {blocked_question, blocked_options(JSON 문자열), blocked_default} 반환,
    미충족 시 422."""
    q = (question or "").strip()
    opts = [o.strip() for o in (options or []) if (o or "").strip()]
    dflt = (default or "").strip()
    if not q:
        raise HTTPException(422, "blocked 전이는 질문(blocked_question)이 필요합니다 — "
                            "사람이 무엇을 판단해야 하는지 한 줄로")
    if not opts:
        raise HTTPException(422, "blocked 전이는 선택지(blocked_options)가 필요합니다 — "
                            "빈 항목 없는 목록 1개 이상")
    if not dflt:
        raise HTTPException(422, "blocked 전이는 무응답 기본값(blocked_default)이 필요합니다 — "
                            "선택지 중 하나")
    if dflt not in opts:
        raise HTTPException(422, f"blocked_default는 선택지 중 하나여야 합니다: {dflt!r} ∉ {opts}")
    return {"blocked_question": q,
            "blocked_options": json.dumps(opts, ensure_ascii=False),
            "blocked_default": dflt}


def _normalize_claim_agent(c, agent: str) -> str:
    """DX88(M5283J3A-DX88): 수령자 이름 정규화 — 공백 제거, 빈 값·숫자만 있는 값 422,
    Z1HP 별칭→등록명 치환. TT_REQUIRE_KNOWN_AGENT=1이면 미등록 이름 409.
    claim/pull/claim-review/PATCH assignee 공통 관문."""
    s = (agent or "").strip()
    if not s or s.isdigit():
        raise HTTPException(422, f"agent는 빈 값·숫자만 있는 값일 수 없습니다: {agent!r} "
                                 f"[policy: assignee_invalid]")
    resolved = service.resolve_agent_identity(c, s)
    if resolved is not None:
        return resolved
    if config.require_known_agent():
        raise HTTPException(409, f"cannot claim: agent {s!r} is not a registered agent or alias "
                                 f"[policy: assignee_unregistered] — tt agent add 또는 "
                                 f"tt agent set <name> aliases='[\"{s}\"]' 로 등록 후 시도")
    return s


def _receive_contract_guard(c, agent):
    """RQRT(M4MGV3CM): 수신 계약 — 등록 에이전트는 수신 모드 선언이 claim/pull 전제.
    비등록 세션은 암묵 relay(사람 전달)라 검증 대상 아님. claim/pull 공통 관문."""
    ar = c.execute("SELECT receive_mode FROM agents WHERE name=?", (agent,)).fetchone()
    if ar is not None and not (ar["receive_mode"] or "").strip():
        raise HTTPException(
            409, f"cannot claim: agent {agent} has no receive_mode declared "
                 f"[policy: receive_mode_undeclared] — "
                 f"수신 계약 선언 필요(hook|watcher+interval|relay), "
                 f"예: tt agent set {agent} receive_mode=hook")


@router.post("/issues/{issue_id}/claim")
def claim(issue_id: str, p: ClaimIn, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        p.agent = _normalize_claim_agent(c, p.agent)
        row = service.get_issue(c, issue_id)
        if row["state"] != "todo":
            # TT 개선#3b R2: 거부 응답에 단일 정책의 reason code를 실어 보낸다
            ok, code = policy.eligible(row, now=dbmod.now(), auto=False)
            raise HTTPException(409, f"cannot claim: state is {row['state']}"
                                + (f" [policy: {code}]" if code else ""))
        if row["assignee"] and row["assignee"] != p.agent:
            raise HTTPException(409, f"already claimed by {row['assignee']}")
        _receive_contract_guard(c, p.agent)
        held = c.execute("SELECT COUNT(*) n FROM issues WHERE lease_by=? AND lease_expires>?",
                         (p.agent, dbmod.now())).fetchone()["n"]
        if held >= config.max_leases():
            raise HTTPException(409, f"lease limit: active leases={held} (max={config.max_leases()}) — heartbeat or done first")
        service.bump(c, issue_id, {**service.reset_evidence(c, issue_id), "state": "in_progress", "assignee": p.agent,
                                   "reviewer": None,  # R6: 재작업 진입 시 이전 리뷰어 표기 제거
                                   "premise_rework": 0,  # RPXH: 새 회차는 premise 상태 초기화
                                   "started_at": dbmod.now(),
                                   "work_contract": json.dumps(ctx.contract, ensure_ascii=False),
                                   "execution_attempt": row["execution_attempt"] + 1,
                                   "claim_count": (row["claim_count"] or 0) + 1,
                                   "lease_by": p.agent, "lease_expires": dbmod.future(p.safe_hours()),
                                   "heartbeat_at": dbmod.now(),
                                   "todo_since": None}, row["version"])
        row = service.get_issue(c, issue_id)
    out = dbmod.to_dict(row)
    # DW0P(M5283NC3-DW0P): 부모 epic의 standing orders를 응답에 그대로 첨부
    out["standing_orders"] = service.standing_orders(c, out)
    return out


def _archive_days() -> int:
    import os
    try:
        return int(os.environ.get("TT_ARCHIVE_AFTER_DAYS", "0") or 0)
    except ValueError:
        return 0


def _archive_one(c, issue_id: str, days: int, cutoff: str):
    """카드 1장 검증+아카이브 — 호출자가 BEGIN IMMEDIATE 상태의 연결을 넘긴다.
    성공 시 1, 보존 사유 문자열, 미존재 None."""
    row = c.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
    if not row:
        return None
    if row["archived"]:
        return "already"
    if row["state"] != "done":
        return f"state is {row['state']}"
    if not row["completed_at"]:
        return "completed_at 없음"
    if cutoff and row["completed_at"] >= cutoff:
        return f"not aged {days}d yet"
    # 모든 조상이 done이어야 한다 — 사이클·유실은 보수적으로 보존.
    seen, pid = set(), row["parent_id"]
    while pid:
        if pid in seen:
            return f"ancestor cycle at {pid}"
        seen.add(pid)
        prow = c.execute("SELECT state, parent_id FROM issues WHERE id=?", (pid,)).fetchone()
        if not prow:
            return f"ancestor {pid} missing"
        if prow["state"] != "done":
            return f"ancestor {pid} is {prow['state']}"
        pid = prow["parent_id"]
    c.execute("UPDATE issues SET archived=1, version=version+1, updated_at=? WHERE id=?",
              (dbmod.now(), issue_id))
    service.finish_issue_dispatches(c, issue_id)
    service.log_event(c, "issue.updated", "issue", issue_id,
                      {"archived": True, "via": "auto-archive"})
    return None


@router.post("/issues/{issue_id}/archive")
def archive_issue(issue_id: str, ctx: Ctx = Depends(get_ctx)):
    days = _archive_days()
    if days <= 0:
        raise HTTPException(409, "auto-archive disabled (TT_ARCHIVE_AFTER_DAYS=0)")
    with ctx.con() as c:
        # 후보·조상 검증과 갱신을 한 쓰기 트랜잭션으로 — SELECT 사이 재개 경합을
        # 원자적으로 막는다(P77 리뷰 R2/R3: ctx.con()만으론 SELECT가 트랜잭션 밖).
        c.execute("BEGIN IMMEDIATE")
        cutoff = _archive_cutoff(days)
        why = _archive_one(c, issue_id, days, cutoff)
        if why is None:
            row = service.get_issue(c, issue_id)
        elif why == "already":
            row = service.get_issue(c, issue_id)  # 멱등
        else:
            c.rollback()  # 보존 — 변경 없음
            raise HTTPException(409, why)
    return dbmod.to_dict(row)


@router.post("/maintenance/archive-sweep",
             summary="자동 아카이브 전수 스윕 — 서버가 나이순(completed_at ASC)으로 검증",
             description="TT_ARCHIVE_AFTER_DAYS 기준. 후보를 completed_at ASC(가장 오래된 것부터)로 "
                         "전수 검증해 아카이브한다 — 보존 행이 뒤 후보를 가리지 못한다(P77 R4 최종). "
                         "카드당 독립 트랜잭션. {archived, preserved} 반환.")
def archive_sweep(ctx: Ctx = Depends(get_ctx)):
    days = _archive_days()
    if days <= 0:
        raise HTTPException(409, "auto-archive disabled (TT_ARCHIVE_AFTER_DAYS=0)")
    cutoff = _archive_cutoff(days)
    archived = preserved = 0
    cand = []
    with ctx.con() as c:
        # keyset 전수 순회 — 상한 없음. 보존 행이 몇 만 장이어도 마지막 후보까지 닿는다.
        last_ca, last_id = "", ""
        while True:
            rows = c.execute(
                "SELECT id, completed_at FROM issues WHERE state='done' AND archived=0 "
                "AND completed_at IS NOT NULL AND completed_at < ? "
                "AND (completed_at > ? OR (completed_at = ? AND id > ?)) "
                "ORDER BY completed_at ASC, id ASC LIMIT 1000",
                (cutoff, last_ca, last_ca, last_id)).fetchall()
            if not rows:
                break
            cand += [r["id"] for r in rows]
            last_ca, last_id = rows[-1]["completed_at"], rows[-1]["id"]
    for iid in cand:
        with ctx.con() as c:
            c.execute("BEGIN IMMEDIATE")
            why = _archive_one(c, iid, days, cutoff)
            if why is None:
                archived += 1
            else:
                c.rollback()
                preserved += 1
    return {"archived": archived, "preserved": preserved}


def _archive_cutoff(days: int) -> str:
    """completed_at 비교용 컷오프 — dbmod.now()와 같은 포맷(%z 붙은 ISO)."""
    import time as _t
    return _t.strftime("%Y-%m-%dT%H:%M:%S%z", _t.localtime(_t.time() - days * 86400))


@router.post("/issues/{issue_id}/claim-review")
def claim_review(issue_id: str, p: ReviewClaimIn, ctx: Ctx = Depends(get_ctx)):
    """리뷰어 claim — review 상태에서만. 상태·계약·attempt는 건드리지 않고 reviewer/lease만 기록."""
    with ctx.con() as c:
        # DX88: 리뷰어 표기도 등록명으로 — cross-review 판정·lease 집계가 정규화 기준
        p.agent = _normalize_claim_agent(c, p.agent)
        # R4: 한도 검사와 기록을 같은 write 트랜잭션으로 — 동시 claim 이중 통과 방지
        c.execute("BEGIN IMMEDIATE")
        row = service.get_issue(c, issue_id)
        if row["state"] != "review":
            raise HTTPException(409, f"claim-review is for review-state cards only (state is {row['state']})")
        # TT 개선#3c: 교차리뷰 원칙 — 본인 작업 카드는 리뷰 수령 불가(서버 강제)
        # R7Y4: 저장 assignee도 정규화 — 별칭 등록 후 등록명 수령으로 자가수령 우회 방지
        stored_assignee = service.resolve_agent_identity(c, row["assignee"]) or row["assignee"]
        if stored_assignee and stored_assignee == p.agent:
            raise HTTPException(409, "cross-review: 본인 작업 카드는 수령 불가 (TT 개선#3c)")
        if row["reviewer"] and row["reviewer"] != p.agent:
            # R3: lease가 만료된 점유는 인계 가능 — 리뷰어 교체·장애 인계 차단 방지
            if (row["lease_expires"] or "") > dbmod.now():
                raise HTTPException(409, f"already claimed by {row['reviewer']}")
        # R4: 현재 카드의 기존 리뷰어 lease는 제외 — 같은 카드 재claim이 한도로 거부되지 않게
        held = c.execute("SELECT COUNT(*) n FROM issues WHERE lease_by=? AND lease_expires>? AND id<>?",
                         (p.agent, dbmod.now(), issue_id)).fetchone()["n"]
        if held >= config.max_leases():
            raise HTTPException(409, f"lease limit: active leases={held} (max={config.max_leases()})")
        token = dbmod.to_dict(row).get("review_subject")
        if token:
            # Persist reviewer authorization for this submission after lease release.
            body = f"[tt-review {token}] reviewer={p.agent}"
            c.execute("INSERT INTO comments (issue_id, author, body, ts) VALUES (?,?,?,?)",
                      (issue_id, "tt-server", body, dbmod.now()))
            service.log_event(c, "comment.added", "issue", issue_id,
                              {"author": "tt-server", "preview": body[:120]})
        service.bump(c, issue_id, {"reviewer": p.agent, "lease_by": p.agent,
                                   "lease_expires": dbmod.future(p.safe_hours()),
                                   "heartbeat_at": dbmod.now()}, row["version"])
        row = service.get_issue(c, issue_id)
    d = dbmod.to_dict(row)
    d["work_contract"] = service.REVIEW_CONTRACT  # 리뷰어는 리뷰 계약을 본다(R2)
    return d


@router.post("/issues/{issue_id}/lease")
def heartbeat(issue_id: str, p: LeaseIn, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        # DX88: 별칭 수령 후 lease_by는 등록명 — 호출자 식별자도 같은 기준으로 비교
        p.agent = service.resolve_agent_identity(c, p.agent) or p.agent
        row = service.get_issue(c, issue_id)
        # R7Y4: 저장 lease_by도 정규화 — 별칭 등록 전 수령분이 정당 보유자에게 409로 돌아오지 않게
        held = service.resolve_agent_identity(c, row["lease_by"]) or row["lease_by"]
        if held != p.agent:
            raise HTTPException(409, f"lease held by {row['lease_by'] or 'nobody'}")
        c.execute("UPDATE issues SET lease_expires=?, heartbeat_at=?, updated_at=? WHERE id=?",
                  (dbmod.future(p.safe_hours()), dbmod.now(), dbmod.now(), issue_id))
        c.commit()
        row = service.get_issue(c, issue_id)
    return dbmod.to_dict(row)


@router.post("/issues/{issue_id}/ping", summary="Low-cost alive ping: refresh heartbeat_at only (no lease extension, no version bump). Agents: ping every ≤3min while working → green pulse on board.",
             include_in_schema=True)
def ping(issue_id: str, p: LeaseIn, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        # DX88: heartbeat와 동일 — 별칭 호출자도 등록명 기준으로 판정
        p.agent = service.resolve_agent_identity(c, p.agent) or p.agent
        row = service.get_issue(c, issue_id)
        # R7Y4: 저장 lease_by도 정규화 (heartbeat와 동일 사유)
        held = service.resolve_agent_identity(c, row["lease_by"]) or row["lease_by"]
        if held != p.agent:
            raise HTTPException(409, f"lease held by {row['lease_by'] or 'nobody'}")
        c.execute("UPDATE issues SET heartbeat_at=?, updated_at=? WHERE id=?",
                  (dbmod.now(), dbmod.now(), issue_id))
        c.commit()
        row = service.get_issue(c, issue_id)
    return dbmod.to_dict(row)


@router.post("/pull")
def pull(p: ClaimIn, ctx: Ctx = Depends(get_ctx)):
    ts = dbmod.now()
    with ctx.con() as c:
        p.agent = _normalize_claim_agent(c, p.agent)
        held = c.execute("SELECT COUNT(*) n FROM issues WHERE lease_by=? AND lease_expires>?",
                         (p.agent, ts)).fetchone()["n"]
        if held >= config.max_leases():
            raise HTTPException(409, f"lease limit: active leases={held} (max={config.max_leases()}) — heartbeat or done first")
        _receive_contract_guard(c, p.agent)
        # TT 개선#3b R1: policy가 완전한 카드를 보게 — 전체 행 + dispatch 횟수
        # (dispatches는 별도 테이블 카운트라 이슈 컬럼이 아니다 — 프로브 스냅샷과 동일 차원)
        sql = ("SELECT i.*, (SELECT COUNT(*) FROM dispatches d WHERE d.issue_id=i.id) AS dispatches "
               "FROM issues i WHERE i.archived=0 AND ("
               "(state='todo' AND assignee='') OR "
               "(state='in_progress' AND lease_expires IS NOT NULL AND lease_expires<?))")
        args: list = [ts]
        if p.require_label:
            sql += " AND (labels LIKE ? OR labels LIKE ? OR labels LIKE ? OR labels= ?)"
            args += [f"%,{p.require_label},%", f"{p.require_label},%", f"%,{p.require_label}", p.require_label]
        sql += " ORDER BY priority IS NULL, priority, created_at LIMIT 10"
        for cand in c.execute(sql, args).fetchall():
            iid = cand["id"]
            # TT 개선#3b: SQL 사전필터 뒤 policy 재판정 — busy/eligible 단일 관문 공유
            ok, _reason = policy.eligible(dict(cand), now=ts, auto=False)
            if not ok:
                continue
            if cand["state"] == "todo":
                res = c.execute(
                    "UPDATE issues SET state='in_progress', assignee=?, reviewer=NULL, premise_rework=0, started_at=?, lease_by=?, lease_expires=?, "
                    "heartbeat_at=?, updated_at=?, work_contract=?, execution_attempt=execution_attempt+1, claim_count=claim_count+1, "
                    "version=version+1 WHERE id=? AND state='todo' AND assignee=''",
                    (p.agent, ts, p.agent, dbmod.future(p.safe_hours()), ts, ts,
                     json.dumps(ctx.contract, ensure_ascii=False), iid),
                )
            else:
                res = c.execute(
                    "UPDATE issues SET assignee=?, lease_by=?, lease_expires=?, heartbeat_at=?, updated_at=?, "
                    "work_contract=?, execution_attempt=execution_attempt+1, claim_count=claim_count+1, version=version+1 "
                    "WHERE id=? AND state='in_progress' AND lease_expires<?",
                    (p.agent, p.agent, dbmod.future(p.safe_hours()), ts, ts,
                     json.dumps(ctx.contract, ensure_ascii=False), iid, ts),
                )
            if res.rowcount == 1:
                reset = service.reset_evidence(c, iid)
                c.execute("UPDATE issues SET " + ", ".join(f"{k}=?" for k in reset) + " WHERE id=?",
                          (*reset.values(), iid))
                service.close_superseded_dispatches(c, iid)
                service.log_event(c, "issue.updated", "issue", iid,
                                  {"state": "in_progress", "assignee": p.agent, "via": "pull"})
                c.commit()
                return dbmod.to_dict(service.get_issue(c, iid))
    return None


def _patch_state_transition(c, row, p, fields, issue_id, effective):
    """상태 전이 검증 — 게이트(자기발의 승격·전이 규칙)·done 증거 경로·lease 반납.

    True 반환 시 gate_warn(warn 게이트에서 무증거 done)."""
    gate = config.done_gate()
    gate_warn = False
    if not (p.state and p.state != row["state"]):
        return False
    if p.state not in dbmod.STATES:
        raise HTTPException(422, f"bad state {p.state}")
    # TT 개선#3d: 자기발의 카드의 todo 승격은 사람/트리아지만 — 명시 플래그 요구.
    # R2: 같은 요청이 labels를 바꾸면 바뀐 라벨 기준으로 판정한다.
    eff_labels = p.labels if p.labels is not None else (row["labels"] or "").split(",")
    if p.state == "todo" and "self" in [l.strip() for l in eff_labels] \
            and not p.promoted:
        raise HTTPException(
            409, "self 카드의 todo 승격은 사람/트리아지만 — promoted=true 필요 (TT 개선#3d)")
    if not dbmod.can_transition(row["state"], p.state):
        raise HTTPException(409, f"illegal transition {row['state']} -> {p.state}")
    fields["state"] = p.state
    fields["todo_since"] = dbmod.now() if p.state == "todo" else None
    if p.state == "in_progress" and not row["started_at"]:
        fields["started_at"] = dbmod.now()
    if p.state == "done":
        n_open = c.execute(
            "SELECT COUNT(*) n FROM issues WHERE parent_id=? AND state NOT IN ('done','cancelled')",
            (issue_id,)).fetchone()["n"]
        if n_open:
            raise HTTPException(409, f"child 미완료 {n_open}건 — 자식을 done/cancelled로 먼저 종결하세요")
        labels_now = p.labels if p.labels is not None else [s for s in (row["labels"] or "").split(",") if s]
        proof = p.completion_report
        ev = service.find_evidence(c, issue_id, effective) if not proof and not service.requires_report(effective) else ""
        fields.update(verified=0, verified_at=None, verified_evidence="",
                      verification_status="unverified", completed_at=None)
        if proof:
            fields["completion_report"] = proof.model_dump_json()
            fields["submission_revision"] = row["submission_revision"] + 1
            fields["delivery_receipt"] = ""
            # 8DEP(M9FTYWAG-8DEP): 같은 회차 재제출은 직전 리뷰어를 유지한다 — 비우면
            # 그 리뷰어가 새 제출물에 남긴 판정이 바인딩되지 않고 다른 리뷰어가 다시
            # 점유했다(AHQX 2026-12-10, 공백 약 20분). 새 회차(claim)는 R6대로 비운다.
            # 판정은 review_subject로 묶이므로 지난 제출물 판정은 재사용되지 않는다.
            prev_report = json.loads(row["completion_report"]) if row["completion_report"] else None
            same_round = (prev_report is not None
                          and prev_report.get("attempt") == proof.attempt
                          and proof.attempt == row["execution_attempt"])
            if not same_round:
                fields["reviewer"] = None
            if proof.result == "passed":
                fields.update(service.reported_fields(proof.evidence))
            # 제출의 종착지는 review. 현재 TT 판정에 연결된 probe verify
            # 또는 명시적 인수계/승인 경로가 종결을 담당한다.
            fields["state"] = "review"
            # 90BH(M568PH4D-90BH) — 제출자 소유 poll 행 정리: running 잔존이
            # 같은 에이전트 review-fix 재발령을 막는다(_occupies_card).
            service.finish_submit_dispatches(c, issue_id, row["assignee"])
            # P4A5 F2 — 지난 제출물의 리뷰 발령 행 정리: 상주 리뷰어의 running
            # 잔존이 새 제출물의 tt-review 발령을 막았다(busy_agents).
            service.finish_review_dispatches(c, issue_id)
        elif "close" in labels_now and not ev:
            raise HTTPException(422, "close 라벨 종결은 폐기됨. 승인은 tt verify --human \"한 줄 사유\"")
        elif ev:
            fields.update(service.reported_fields(ev))
            fields["approval_path"] = "evidence-only"
        elif gate == "gate" or service.requires_report(effective):
            fields["state"] = "review"
        else:
            gate_warn = gate == "warn"
            fields["approval_path"] = "direct"
        if fields["state"] == "done":
            fields["completed_at"] = dbmod.now()
    if p.state in ("todo", "backlog", "done", "cancelled", "blocked"):
        fields["assignee"] = "" if p.state in ("todo", "backlog") else row["assignee"]
        fields.update({"lease_by": "", "lease_expires": None})
        # blocked 사족은 blocked 이탈 시 자동 소거 (재-blocked 시 재입력)
        fields.update({"waiting_for": "", "waiting_actor": "", "blocked_detail": "",
                       "blocked_notified_at": None, "blocked_question": "",
                       "blocked_options": "", "blocked_default": ""})
    if fields.get("state") == "review":
        # review = done 강등 대기: worker lease 반납 + blocked 사족 리셋(재진입 시 재알림)
        fields.update({"lease_by": "", "lease_expires": None,
                       "waiting_for": "", "waiting_actor": "", "blocked_detail": "",
                       "blocked_notified_at": None, "blocked_question": "",
                       "blocked_options": "", "blocked_default": ""})
    return gate_warn


def _patch_auto_promotion(row, p, fields):
    """P8MN(M5283KGX-P8MN): auto 라벨 추가 = 자율 pull 승격 — VERIFY 필요.

    같은 요청의 brief_verify 또는 기존 카드 값으로 충족한다. 이미 auto인
    카드의 라벨 재설정은 재검사하지 않는다(승격 아님)."""
    # P8MN(M5283KGX-P8MN): auto 라벨 추가 = 자율 pull 승격 — VERIFY 필요.
    # 같은 요청의 brief_verify 또는 기존 카드 값으로 충족한다. 이미 auto인
    # 카드의 라벨 재설정은 재검사하지 않는다(승격 아님).
    cur_labels = [s.strip() for s in (row["labels"] or "").split(",") if s.strip()]
    if "auto" in [l.strip().lower() for l in p.labels] and "auto" not in cur_labels:
        eff_verify = p.brief_verify if p.brief_verify is not None else (row["brief_verify"] or "")
        if not eff_verify.strip():
            raise HTTPException(422, "auto 라벨 카드는 brief_verify(정확한 검증 명령)가 필요합니다 "
                                "(P8MN — 자율 pull 전제)")
def _patch_assignee_normalize(c, row, p, fields):
    """DX88: 수동 지정도 정규화 — 별칭 치환·정크 거부·게이트 적용."""
    if p.assignee == "":
        fields["assignee"] = ""
        fields.update({"lease_by": "", "lease_expires": None})
    else:
        # DX88: 수동 지정도 정규화 — 별칭 치환·정크 거부·게이트 적용
        fields["assignee"] = _normalize_claim_agent(c, p.assignee)
def _patch_field_updates(c, row, p, fields):
    """스칼라 필드 갱신 — 검증이 필요한 auto 승격(P8MN)·assignee 정규화(DX88)는 전용 함수로."""
    if p.acceptance is not None:
        # 기존 카드 점진 보완 경로 — 생성 게이트와 달리 PATCH는 강제하지 않는다
        if not p.acceptance.strip():
            raise HTTPException(422, "acceptance는 빈 값으로 되돌릴 수 없다")
        fields["acceptance"] = p.acceptance.strip()
    if p.title is not None:
        fields["title"] = p.title
    if p.body is not None:
        fields["body"] = p.body
    if p.priority is not None:
        fields["priority"] = p.priority
    if p.clear_priority:
        fields["priority"] = None
    if p.labels is not None:
        _patch_auto_promotion(row, p, fields)
        fields["labels"] = ",".join(p.labels)
    for _bf in ("brief_scope", "brief_verify", "brief_forbidden", "brief_timebox"):
        _bv = getattr(p, _bf)
        if _bv is not None:
            fields[_bf] = _bv.strip()
    if p.assignee is not None:
        _patch_assignee_normalize(c, row, p, fields)
    if p.reviewer is not None:
        # lease는 probe가 조건부로 명시(R5) — reviewer 반납이 재작업자 lease를 덮지 않게 분리
        fields["reviewer"] = p.reviewer or None
        if p.reviewer == "" and row["lease_by"] == (row["reviewer"] or ""):
            fields.update({"lease_by": "", "lease_expires": None})
    if p.archived is not None:
        fields["archived"] = 1 if p.archived else 0
    # RPXH(M53PBDWJ-RPXH): premise_rework — probe가 반려 3회+에서 설정.
    # 명시 갱신을 받고, 검증 종결(done)·새 수령(claim)에서 소거된다.
    if p.premise_rework is not None:
        fields["premise_rework"] = 1 if p.premise_rework else 0
        if p.premise_rework and (row["execution_attempt"] or 0) < 3:
            pass  # 상태는 probe 판단을 따른다 — 서버는 저장·표시·소거만 담당
def _patch_blocked_gate(c, row, p, fields):
    """blocked 사족 게이트(5722/HDPB).

    waiting_for는 4종 enum만, 상태가 blocked일 때만 유효. HDPB: blocked "전이"는
    게이트 형식(질문·선택지·무응답 기본값)이 필수 — 빈 waiting_for는 409.
    기존 blocked 카드 사족 갱신은 기존값과 병합 판정."""
    if p.state == "blocked" and row["state"] != "blocked":
        if not (p.waiting_for or "").strip():
            raise HTTPException(409, "blocked 전이는 waiting_for가 필요합니다 "
                                f"({sorted(dbmod.WAITING_FOR)} 중 하나)")
        fields.update(_validate_gate_fields(p.blocked_question, p.blocked_options,
                                            p.blocked_default))
    elif row["state"] == "blocked" and (
            p.blocked_question is not None or p.blocked_options is not None
            or p.blocked_default is not None):
        fields.update(_validate_gate_fields(
            p.blocked_question if p.blocked_question is not None else row["blocked_question"],
            p.blocked_options if p.blocked_options is not None
            else json.loads(row["blocked_options"] or "[]"),
            p.blocked_default if p.blocked_default is not None else row["blocked_default"]))
    if p.waiting_for is not None:
        wf = p.waiting_for
        if wf not in dbmod.WAITING_FOR:
            raise HTTPException(422, f"waiting_for는 {sorted(dbmod.WAITING_FOR)} 중 하나")
        if (fields.get("state") or row["state"]) != "blocked":
            raise HTTPException(409, "waiting_for는 blocked 전이/blocked 상태에서만 설정 가능")
        fields["waiting_for"] = wf
        if p.waiting_actor is not None:
            fields["waiting_actor"] = p.waiting_actor
        if p.blocked_detail is not None:
            fields["blocked_detail"] = p.blocked_detail
    else:
        if p.waiting_actor is not None:
            fields["waiting_actor"] = p.waiting_actor
        if p.blocked_detail is not None:
            fields["blocked_detail"] = p.blocked_detail
def _patch_parent_cycle(c, issue_id, p, fields):
    """부모 설정 검증 — 자기 참조·사이클 금지."""
    if p.clear_parent:
        fields["parent_id"] = None
    elif p.parent_id is not None:
        if p.parent_id == issue_id:
            raise HTTPException(422, "parent cannot be self")
        service.get_issue(c, p.parent_id)
        node = p.parent_id
        while node:
            if node == issue_id:
                raise HTTPException(422, "cycle detected")
            node = c.execute("SELECT parent_id FROM issues WHERE id=?", (node,)).fetchone()["parent_id"]
        fields["parent_id"] = p.parent_id
def _patch_done_review_note(c, p, fields, issue_id, new_state, gate_warn):
    """done→review 접수·경고 노트 — 무엇이 증거로 인정되는지 관찰 가능하게."""
    if p.state == "done" and new_state == "review":
        accepted = (fields.get("completion_report")
                    and fields.get("verification_status") == "reported")
        if accepted:
            # 유효보고 접수 = 정상 정지. 현재 제출물의 독립 리뷰를 기다린다.
            body = ("보고 접수 — review에 정지(TT 독립 리뷰 대기). 현재 review_subject에 대한 "
                     "승인 후 probe verify → done. PR은 선택적 보조 자료. "
                     f"수동 인수계: tt verify {issue_id} --report/증거. "
                     "동일 회차 수정은 보고 재제출, 새 회차는 review → todo → claim.")
            c.execute("INSERT INTO comments (issue_id, author, body, ts) VALUES (?,?,?,?)",
                      (issue_id, "tt-server", body, dbmod.now()))
            service.log_event(c, "comment.added", "issue", issue_id,
                              {"author": "tt-server", "preview": body[:120]})
        else:
            # done 강등 사유를 관찰 가능하게: 무엇이 증거로 인정되는지 안내
            body = config.DONE_GATE_MSG.format(iid=issue_id)
            c.execute("INSERT INTO comments (issue_id, author, body, ts) VALUES (?,?,?,?)",
                      (issue_id, "tt-server", body, dbmod.now()))
            service.log_event(c, "comment.added", "issue", issue_id,
                              {"author": "tt-server", "preview": body[:120]})
        c.commit()
    elif p.state == "done" and new_state == "done" and gate_warn:
        body = (f"⚠ done 됐지만 완료증거 코멘트가 없음 (TT_DONE_GATE=warn — M3BZV172-9F0S). "
                f"나중에라도: tt verify {issue_id} <증거>")
        c.execute("INSERT INTO comments (issue_id, author, body, ts) VALUES (?,?,?,?)",
                  (issue_id, "tt-server", body, dbmod.now()))
        service.log_event(c, "comment.added", "issue", issue_id,
                          {"author": "tt-server", "preview": body[:120]})
        c.commit()

@router.patch("/issues/{issue_id}")
def patch_issue(issue_id: str, p: IssuePatch, ctx: Ctx = Depends(get_ctx)):
    fields: dict = {}
    with ctx.con() as c:
        c.execute("BEGIN IMMEDIATE")
        row = service.get_issue(c, issue_id)
        if p.expected_version is not None and p.expected_version != row["version"]:
            raise HTTPException(409, "version conflict")
        scope_changed = any(value is not None and value != row[key]
                            for key, value in (("title", p.title), ("body", p.body)))
        restarting = p.state in {"todo", "backlog", "in_progress"} and p.state != row["state"]
        if scope_changed or restarting:
            fields.update(service.reset_evidence(c, issue_id))
            if scope_changed or p.state == "in_progress":
                fields.update(work_contract=json.dumps(ctx.contract, ensure_ascii=False),
                              execution_attempt=row["execution_attempt"] + 1)
        if scope_changed and row["state"] == "done" and p.state in {None, "done"}:
            fields["state"] = "review"
        effective = {**dict(row), **fields}
        if p.completion_report:
            if p.state != "done" or row["state"] not in {"in_progress", "review"}:
                raise HTTPException(422, "completion_report requires a transition to done")
            service.check_report(effective, p.completion_report)
        if p.force_done:
            raise HTTPException(422, "force_done은 폐기됨. 승인은 tt verify --human \"한 줄 사유\"")
        gate_warn = _patch_state_transition(c, row, p, fields, issue_id, effective)
        # HDPB: blocked 이탈은 목적지 무관하게 게이트 사족 소거 — blocked→in_progress
        # 재개 경로(cursor-review 지적)까지. 위 블록이 todo/backlog/done/cancelled를
        # 이미 커버하므로 여기는 누락 목적지만 실제로 걸린다.
        if row["state"] == "blocked" and fields.get("state") not in (None, "blocked"):
            fields.update({"waiting_for": "", "waiting_actor": "", "blocked_detail": "",
                           "blocked_notified_at": None, "blocked_question": "",
                           "blocked_options": "", "blocked_default": ""})
        _patch_field_updates(c, row, p, fields)
        # done 이탈(재개) 시 자동 아카이브 플래그 해제 — todo+archived 잔존 방지(P77 R2)
        new_state = fields.get("state") or row["state"]
        if new_state not in ("done", "cancelled") and row["state"] in ("done", "cancelled"):
            fields["archived"] = 0
        _patch_blocked_gate(c, row, p, fields)
        _patch_parent_cycle(c, issue_id, p, fields)
        if not fields:
            return service.enrich_blocked(c, dbmod.to_dict(row))
        service.bump(c, issue_id, fields, p.expected_version)
        new_state = fields.get("state")
        _patch_done_review_note(c, p, fields, issue_id, new_state, gate_warn)
        if new_state in ("done", "cancelled"):
            # ③ reconcile: terminalize된 카드의 실행 중인 agent에게 release 명령 (best-effort)
            service.reconcile_release(c, issue_id, f"카드 {new_state} 전이", "board")
            # ④ 이 카드를 의존하던 blocked 카드들에 '해제 가능' 알림 (자동 재dispatch 없음)
            service.notify_blocked_dependents(c, issue_id, new_state)
            c.commit()
        if new_state == "blocked" and fields.get("waiting_for") == "human":
            # blocked(waiting_for=human) → Level4 알림 주입 (M3BZV172-9F0S B)
            service.escalate_blocked_human(c, issue_id, source="field")
        elif fields.get("waiting_for") == "human" and row["state"] == "blocked":
            # 이미 blocked인 카드에 사족 보강으로 human이 된 경우에도 1회 (dedup은 필드)
            service.escalate_blocked_human(c, issue_id, source="field")
        row = service.get_issue(c, issue_id)
        return service.enrich_blocked(c, dbmod.to_dict(row))


@router.post("/issues/{issue_id}/verify")
def verify_issue(issue_id: str, p: VerifyIn, ctx: Ctx = Depends(get_ctx)):
    """Accept a completion report; this does not attest external execution."""
    with ctx.con() as c:
        c.execute("BEGIN IMMEDIATE")
        row = service.get_issue(c, issue_id)
        # DX88: verifier도 별칭→등록명 — 별칭 표기로 자기승인 가드 우회 방지.
        # 미해석 값(사람 이름 등)은 원형 보존.
        p.verifier = service.resolve_agent_identity(c, p.verifier) or p.verifier
        if p.review_subject is not None:
            from review_subject import subject, verdict
            current = dbmod.to_dict(row)
            current["comments"] = dbmod.comments_of(c, issue_id)
            if p.review_subject != subject(current):
                raise HTTPException(409, "stale review subject: re-read the current submission")
            if verdict(current) != "approve":
                raise HTTPException(409, "current TT submission requires independent review: approve")
            from verification import CompletionReport
            saved = CompletionReport.model_validate(current["completion_report"])
            if not p.completion_report or (json.loads(p.completion_report.model_dump_json(exclude_none=True)) !=
                                           json.loads(saved.model_dump_json(exclude_none=True))):
                raise HTTPException(409, "verification report differs from reviewed submission")
        if p.human and row["state"] not in ("in_progress", "review"):
            raise HTTPException(409, f"state is {row['state']} — human verify는 in_progress/review에서만")
        if not p.human and row["state"] != "review":
            raise HTTPException(409, f"state is {row['state']} — review만 verify 가능")
        # 자기승인 금지 — claim-review와 대칭 (M4S94AS4-8QY8). assignee가 자기 카드를
        # 직접 done으로 미는 종결 구멍을 막는다. human 경로는 감사 선언이라 유지.
        # R7Y4(M53PBDC0-R7Y4): 저장 assignee도 정규화해 비교 — 별칭 등록 전 원래 이름으로
        # 수령된 카드가 등록명 verify로 자기승인 우회되는 것을 막는다.
        stored_assignee = service.resolve_agent_identity(c, row["assignee"]) or row["assignee"]
        if not p.human and stored_assignee and stored_assignee == p.verifier:
            raise HTTPException(409, "cross-review: 본인 작업 카드는 verify 불가 — 자기승인 금지")
        n_open = c.execute(
            "SELECT COUNT(*) n FROM issues WHERE parent_id=? AND state NOT IN ('done','cancelled')",
            (issue_id,)).fetchone()["n"]
        if n_open:
            raise HTTPException(409, f"child 미완료 {n_open}건 — 자식을 done/cancelled로 먼저 종결하세요")
        if p.human:
            # 약한 합의(THNJ): 사람 자기선언 완료 — 토큰·보고 불요, 한 줄 노트 필수.
            # in_progress/review 모두 허용(사람은 에이전트 제출 전에도 즉시 승인 가능).
            # approved = 사람 승인. force_done/close 우회는 폐기(422).
            ev = p.evidence.strip()
            if not ev:
                raise HTTPException(422, "human verify requires a one-line attestation note")
            if p.expected_version is not None and p.expected_version != row["version"]:
                raise HTTPException(409, "version conflict")
            verify_body = (f"verify → done (사람 승인 — 자기선언). 노트: {ev[:300]} "
                           f"| 작업: @{row['assignee'] or '-'} 승인: {p.verifier}")
            c.execute("INSERT INTO comments (issue_id, author, body, ts) VALUES (?,?,?,?)",
                      (issue_id, p.verifier, verify_body, dbmod.now()))
            service.log_event(c, "comment.added", "issue", issue_id,
                              {"author": p.verifier, "preview": verify_body[:120]})
            c.execute("UPDATE issues SET verified=1, verified_at=?, verified_evidence=?, "
                      "verification_status='approved', approval_path='human', state='done', "
                      "premise_rework=0, "
                      "completed_at=?, version=version+1 "
                      "WHERE id=? AND version=?",
                      (dbmod.now(), f"사람 승인: {ev[:300]}", dbmod.now(), issue_id, row["version"]))
            # 리뷰 R2 2차: 사람 승인 분기도 상태 전이 이벤트 기록 — done 소비자가 놓치지 않게
            service.log_event(c, "issue.updated", "issue", issue_id,
                              {"state": "done", "via": "human-verify", "verifier": p.verifier})
            service.finish_issue_dispatches(c, issue_id)
            service.reconcile_release(c, issue_id, "사람 승인으로 done", p.verifier)
            service.notify_blocked_dependents(c, issue_id, "done")
            row2 = service.get_issue(c, issue_id)
            return dbmod.to_dict(row2)
        proof = p.completion_report
        from delivery import requirement, TARGET_KEYS
        current = dbmod.to_dict(row)
        current["comments"] = dbmod.comments_of(c, issue_id)
        target = requirement(current)
        if proof:
            submitted_target = requirement({**current, "completion_report": json.loads(proof.model_dump_json())})
            if target["mode"] == "pr" and submitted_target != target:
                raise HTTPException(409, "verification cannot change selected PR delivery")
            if submitted_target["mode"] == "pr":
                target = submitted_target
        if target["mode"] == "unbound-pr" and p.review_subject is not None \
                and p.delivery is None:
            raise HTTPException(409, "PR delivery must be bound in a resubmitted report")
        # SRJY(M5283M00-SRJY): 자동 연결 — 보고에 delivery가 없어도 probe가 병합한
        # PR 대상을 delivery로 제시하면 이것이 선택 대상이다(receipt와 대조 필수).
        if target["mode"] != "pr" and p.delivery is not None and p.delivery_receipt is not None:
            target = p.delivery.model_dump()
            if target["mode"] != "pr":
                raise HTTPException(422, "delivery must be a PR target when a receipt is present")
        if target["mode"] == "pr":
            receipt = p.delivery_receipt
            if receipt is None or any(getattr(receipt, k) != target[k] for k in TARGET_KEYS):
                # SRJY(M5283M00-SRJY): rebase — 보고 head와 병합 head의 patch-id가
                # 같으면 같은 산출물이다(base 동일, 동일 PR 전제 — 타 PR receipt 차단).
                attest = {(a.get("repo"), a.get("sha")): (a.get("patch_id") or "")
                          for a in (p.patch_ids or []) if isinstance(a, dict)}
                same = receipt is not None and target["base"] == receipt.base and \
                    target["provider"] == receipt.provider and \
                    target["repo"] == receipt.repo and target["number"] == receipt.number and \
                    receipt.head_sha and target["head_sha"] and \
                    attest.get((target["repo"], target["head_sha"])) and \
                    attest.get((target["repo"], target["head_sha"])) == \
                    attest.get((receipt.repo, receipt.head_sha))
                if not same:
                    raise HTTPException(409, "PR delivery requires matching merged head/base receipt")
        elif p.delivery_receipt is not None:
            raise HTTPException(409, "unexpected delivery receipt without selected PR")
        if service.requires_report(row) and not proof:
            raise HTTPException(422, "completion_report required by this attempt's work contract")
        if proof:
            service.check_report(row, proof)
            if proof.result != "passed":
                raise HTTPException(422, "completion report must pass before verify")
            ev = proof.evidence
        elif p.evidence.strip():
            ev = p.evidence.strip()
            if legacy_result(ev) != "passed":
                raise HTTPException(422, "evidence must contain a successful result; prefer completion_report")
        else:
            ev = service.find_evidence(c, issue_id, row)
            if not ev:
                raise HTTPException(422, "successful current-attempt evidence or completion_report required")
        if p.expected_version is not None and p.expected_version != row["version"]:
            raise HTTPException(409, "version conflict")
        verify_body = (f"verify → done (reported). evidence: {ev[:300]}"
                       + ("" if (proof is None or isinstance(proof.verification.evidence, str))
                           else f" [구조화 증거 {len(proof.verification.evidence)}블록]"))
        if p.delivery_receipt:
            receipt = p.delivery_receipt
            verify_body += (f"\nPR delivery: {receipt.provider}:{receipt.repo}#{receipt.number} "
                            f"head={receipt.head_sha} base={receipt.base} "
                            f"merge={receipt.merge_commit} merged_at={receipt.merged_at.isoformat()}")
        c.execute("INSERT INTO comments (issue_id, author, body, ts) VALUES (?,?,?,?)",
                  (issue_id, p.verifier, verify_body, dbmod.now()))
        service.log_event(c, "comment.added", "issue", issue_id,
                          {"author": p.verifier, "preview": verify_body[:120]})
        fields = {**service.reported_fields(ev), "state": "done", "completed_at": dbmod.now(),
                  # VQK1 B안 — 승인 경로: review_subject 검증 통과=독립검증, 없으면 증거만
                  "approval_path": ("independent-review" if p.review_subject is not None
                                    else "evidence-only"),
                  "premise_rework": 0,
                  "delivery_receipt": p.delivery_receipt.model_dump_json() if p.delivery_receipt else "",
                  "completion_report": (row["completion_report"] if p.review_subject is not None
                                        else proof.model_dump_json() if proof else ""),
                  "lease_by": "", "lease_expires": None, "waiting_for": "", "waiting_actor": "",
                  "blocked_detail": "", "blocked_notified_at": None}
        service.bump(c, issue_id, fields, row["version"])
        service.reconcile_release(c, issue_id, "verify로 done 확정", p.verifier)
        service.notify_blocked_dependents(c, issue_id, "done")
        c.commit()
        row = service.get_issue(c, issue_id)
    return service.enrich_blocked(c, dbmod.to_dict(row))


@router.post("/issues/{issue_id}/comments", status_code=201)
def add_comment(issue_id: str, p: CommentIn, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        service.get_issue(c, issue_id)
        # 접수 코어는 통합 종료 접수(progress comment)와 공유 (R9)
        service.record_comment(c, issue_id, p.author, p.body)
        c.commit()
    return {"ok": True}


@router.get("/rejections/summary")
def rejections_summary(days: int = 30, ctx: Ctx = Depends(get_ctx)):
    """RPXH(M53PBDWJ-RPXH) — 반려(request-changes) 유형의 카드 간 집계.

    369Y는 카드 하나 안의 반복만 셌다. 이 엔드포인트는 기간 내 모든 반려 판정을
    버킷 분류해 누적한다 — 재작업 발령문의 전환 권장 노트와 운영자의
    lint/테스트 전환 판단이 같은 수치를 본다."""
    if days < 0:
        raise HTTPException(422, "days는 0 이상")
    with ctx.con() as c:
        cutoff = _archive_cutoff(days)
        rows = c.execute(
            "SELECT issue_id, author, body, ts FROM comments WHERE ts>=? "
            "AND body LIKE '%review: request-changes%'",
            (cutoff,)).fetchall()
        from collections import defaultdict
        agg = defaultdict(lambda: {"count": 0, "cards": set(), "last_ts": ""})
        labels = defaultdict(int)   # 4EN8: 다중 분류(한 반려에 여러 원인) 집계
        total = explicit = 0
        for r in rows:
            # 9WWK: 첫 줄 판정 + 기계 author 제외 — 본문 인용·에코는 집계에서 뺀다
            if verdicts.verdict_of(r["author"], r["body"]) != "request-changes":
                continue
            total += 1
            explicit += 1 if verdicts.has_explicit_reason(r["body"]) else 0
            for lab in verdicts.rejection_labels(r["body"]):
                labels[lab] += 1
            b = _classify_rejection_body(r["body"])
            agg[b]["count"] += 1
            agg[b]["cards"].add(r["issue_id"])
            if r["ts"] > agg[b]["last_ts"]:
                agg[b]["last_ts"] = r["ts"]
        buckets = sorted(
            ({"bucket": b, "count": v["count"], "cards": len(v["cards"]), "last_ts": v["last_ts"]}
             for b, v in agg.items()),
            key=lambda x: (-x["count"], x["bucket"]))
    return {"days": days, "buckets": buckets, "total": total, "explicit": explicit,
            "labels": sorted(({"label": k, "count": v} for k, v in labels.items()),
                             key=lambda x: (-x["count"], x["label"]))}


def _classify_rejection_body(body: str) -> str:
    # 4EN8: 판정 헤더·검증 절 제외와 명시 '사유:' 줄은 verdicts가 처리한다
    return verdicts.classify_rejection(body)


@router.get("/issues/{issue_id}/why-blocked")
def why_blocked(issue_id: str, ctx: Ctx = Depends(get_ctx)):
    """blocked 사유의 기계 판독 투영: 게이트·기준·누락 증거·권장 명령. (②)
    자동 생성이 아니라 waiting_for/blocked_detail/코멘트 기반 투영 — 필드 없으면 legacy 코멘트."""
    with ctx.con() as c:
        row = service.get_issue(c, issue_id)
        # DKSH — 정체 규칙 결과를 함께 투영한다. blocked가 아니어도 열린 정체가 있으면
        # gate=stall로 진단·권장 명령을 돌려준다(없으면 기존대로 409).
        open_stalls = stalls.listing(c, issue_id=issue_id)["items"]
        # DSZA — 작업 중 선택 대기도 같은 투영에 싣는다(열린 decision = 에이전트가 답을 기다림)
        import decisions as _dec
        open_decisions = [_dec.to_dict(r) for r in c.execute(
            "SELECT * FROM decisions WHERE issue_id=? AND status IN ('open','answered') ORDER BY id",
            (issue_id,)).fetchall()]
        dec_cmds = [f"tt decide {issue_id} {x['id']} <선택지>" if x["status"] == "open"
                    else f"tt decide {issue_id} {x['id']} {shlex.quote(x['answer'])}  # 재전달(delivery={x.get('delivery')})"
                    for x in open_decisions]
        if row["state"] != "blocked":
            if not open_stalls and not open_decisions:
                raise HTTPException(409, f"state is {row['state']} — blocked가 아님")
            if not open_stalls:
                top = open_decisions[0]
                return {
                    "issue_id": issue_id, "gate": {"kind": "decision", "issue": issue_id,
                                                   "level": top["level"], "decision_id": top["id"]},
                    "waiting_for": ("human" if top["level"] == "L2" else "agent") if top["status"] == "open" else "agent",
                    "waiting_actor": None, "state": row["state"],
                    "criteria": "; ".join(f"[decision {x['level']}] {x['question'][:120]}" for x in open_decisions),
                    "dependencies": [], "missing": [], "release_ready": False, "evidence": "",
                    "next_commands": dec_cmds,
                    "stalls": [], "open_decisions": open_decisions,
                }
            top = open_stalls[0]
            return {
                "open_decisions": open_decisions,
                "issue_id": issue_id, "gate": {"kind": "stall", "issue": issue_id,
                                               "rule": top["rule"]},
                "waiting_for": None, "waiting_actor": None, "state": row["state"],
                "criteria": "; ".join(f"[{s['rule']}] {s['title']}" for s in open_stalls),
                "dependencies": [], "missing": [], "release_ready": False,
                "evidence": " / ".join(s["diagnosis"] for s in open_stalls),
                "next_commands": [x for s in open_stalls for x in s["commands"]] + dec_cmds,
                "stalls": open_stalls,
            }
        d = dbmod.to_dict(row)
        comments = dbmod.comments_of(c, issue_id)
        wf = d["waiting_for"]
        wf_source = "field"
        if not wf:  # legacy: runner BLOCKED/waiting_for= 코멘트에서 추정
            for cm in reversed(comments):
                m = re.search(r"waiting_for=(dependency|human|gate|external)", cm["body"])
                if m:
                    wf, wf_source = m.group(1), "comment"
                    break
        deps = service.dep_states(c, service.dep_ids(d)) if (wf == "dependency") else []
        missing = [x["id"] for x in deps if x["state"] not in ("done", "cancelled")]
        evidence = ""
        for cm in reversed(comments):
            if cm["author"] == "tt-server":  # 시스템 통보는 사유 근거에서 제외
                continue
            if any(k in cm["body"] for k in ("BLOCKED", "보류", "거부", "waiting_for")):
                evidence = f"{cm['ts']} {cm['author']}: {cm['body'][:300]}"
                break
        last_disp = c.execute("SELECT id FROM dispatches WHERE issue_id=? ORDER BY id DESC LIMIT 1",
                              (issue_id,)).fetchone()
        if wf == "human":
            crit = config.WAIT_CRITERIA[wf] + (f" (액터: {d['waiting_actor'] or '미지정'})")
            cmds = [f'tt note {issue_id} "<결정/답변>"', f"tt edit {issue_id} --state todo"]
        elif wf == "gate":
            crit = config.WAIT_CRITERIA[wf]
            cmds = [f'tt dispatch {issue_id} -A <agent> "승인"', f"tt edit {issue_id} --state todo"]
        elif wf == "dependency":
            crit = config.WAIT_CRITERIA[wf]
            cmds = [f"tt show {i}" for i in missing] + \
                   ([f"tt edit {issue_id} --state todo"] if not missing else [])
        elif wf == "external":
            crit = config.WAIT_CRITERIA[wf]
            cmds = ["blocked_detail의 외부 조건 충족 확인", f"tt edit {issue_id} --state todo"]
        else:
            crit = "waiting_for 미입력(legacy) — 마지막 사유 코멘트 참고; tt block으로 사족 입력 권장"
            cmds = [f"tt edit {issue_id} --state todo"]
        return {
            "issue_id": issue_id, "gate": {"kind": wf or "legacy", "issue": issue_id,
                                           "dispatch": last_disp["id"] if last_disp else None},
            "waiting_for": wf, "waiting_for_source": wf_source,
            "waiting_actor": d["waiting_actor"], "blocked_detail": d["blocked_detail"],
            "criteria": crit, "dependencies": deps, "missing": missing,
            "release_ready": bool(deps) and not missing,
            "evidence": evidence, "next_commands": cmds + dec_cmds,
            "stalls": open_stalls, "open_decisions": open_decisions,
        }
