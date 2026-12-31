"""에이전트·디스패치 라우터 — agent registry, hook dispatch, runner progress."""
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

import config
import db as dbmod
import service
import approval
from models import AgentIn, AgentPatch, ApproveIn, DispatchIn, DispatchProgress
from service import Ctx

router = APIRouter()


DELIVERY_RECOVER_S = 30
# TPRQ(M54X0XS8-TPRQ): 연속 실패 재전달 지수 backoff(30→60→… 상한)와 사람 통보 임계.
DELIVERY_BACKOFF_CAP_S = 600
DELIVERY_NOTIFY_FAILS = 5  # webhook 타임아웃(10s)의 3배 — 전달 lease 만료 기준 (R4)


def _age_s(ts, default):
    try:
        return (datetime.now().astimezone() - datetime.fromisoformat(ts)).total_seconds()
    except (TypeError, ValueError):
        return default


def _not_yet_due(row) -> bool:
    """재전달 시각 전인가 — TPRQ error backoff, 31RN deferred retry_after.

    _claim_redelivery·_redeliver_wanted 공용(두 경로가 같은 조건이어야 경합에서
    한쪽만 웹훅을 친다)."""
    keys = row.keys()
    if row["status"] == "error":
        fc = (row["fail_count"] if "fail_count" in keys else 0) or 0
        lfa = row["last_fail_at"] if "last_fail_at" in keys else None
        if fc and lfa:
            delay = min(DELIVERY_RECOVER_S * 2 ** (fc - 1), DELIVERY_BACKOFF_CAP_S)
            return _age_s(lfa, delay) < delay
    if row["status"] == "deferred":
        ra = row["retry_after"] if "retry_after" in keys else None
        return bool(ra) and _age_s(ra, 0) < 0
    return False


def _claim_redelivery(c, row):
    """복구 재전달 선점 (리뷰 R4) — 재전달 자격(status ∈ error/queued)과 전달
    lease 신선도를 조건부 갱신 하나로 원자 검사한다. 성공 시 행에 보존된 resume
    context를 반환(R5 — 이후 다른 dispatch 유입과 무관), 실패 시 None(기수락:
    이미 전달됐거나 다른 caller가 전달 진행 중). 신규·충돌·기존 모든 재전달
    진입점이 이 함수 하나를 통과해야 동일 did 이중 웹훅이 불가능하다."""
    # TPRQ: 연속 실패 error 행은 지수 backoff 경과 전에 선점하지 않는다
    # (30s→60s→120s… 상한 600s). queued(크래시 잔재)는 기존 30s 회복 그대로.
    # 31RN: deferred(사람 제어 보류)는 retry_after 전에 선점하지 않는다.
    if _not_yet_due(row):
        return None
    # 31RN 리뷰 17262 P1: 판정에 쓴 행 값(status·retry_after·last_fail_at)이 선점 시점에도
    # 그대로인지 같은 UPDATE에서 비교한다(CAS) — 읽은 뒤 다른 호출자가 보류를 연장하거나
    # 실패를 기록했으면 선점하지 않는다.
    keys = row.keys()
    cas = [k for k in ("retry_after", "last_fail_at") if k in keys]  # 행이 가진 열만(구 스키마 호환)
    res = c.execute(
        "UPDATE dispatches SET delivery_lease=? WHERE id=? AND "
        "status IN ('error','queued','deferred') AND status=? AND "
        + "".join(f"{k} IS ? AND " for k in cas) +
        "(delivery_lease IS NULL OR delivery_lease < ?)",
        (dbmod.now(), row["id"], row["status"], *(row[k] for k in cas),
         (datetime.now().astimezone() - timedelta(seconds=DELIVERY_RECOVER_S))
         .strftime("%Y-%m-%dT%H:%M:%S%z")))
    if res.rowcount != 1:
        return None
    return {"context": row["context"] or ""}


def _redeliver_wanted(row) -> bool:
    """기수락 예외 판정 (R4): 재전달 자격(status ∈ error/queued)과 전달 lease
    신선도를 함께 본다. lease는 "전달 소유권" — 신선한 lease(복구 전달 진행 중인
    error 포함)는 기수락, 무 lease·만료(전달 전 크래시 잔재)만 복구 대상이다.
    선점 UPDATE와 동일 조건이라 경합에서도 한쪽만 웹훅을 친다."""
    if row["status"] not in ("error", "queued", "deferred"):
        return False
    if _not_yet_due(row):
        return False
    lease = row["delivery_lease"]
    if not lease:
        return True
    try:
        age = (datetime.now().astimezone() - datetime.fromisoformat(lease)).total_seconds()
    except ValueError:
        return True
    return age > DELIVERY_RECOVER_S


def _idem_key(issue_id: str, agent: str, attempt: int, message: str) -> str:
    """기수락 멱등키 (TT 개선#1 요구 3): issue+agent+attempt+본문 해시.

    실행 회차 ID(execution_attempt)와 멱등키는 구분 개념이다 — 키는 attempt를
    재료로 파생할 뿐이고, attempt가 바뀌면(재회차) 동일 본문이라도 새 키가 되어
    정상 신규 dispatch로 기록된다. 서버가 파생하므로 클라이언트 합의 불필요.
    """
    digest = hashlib.sha256(message.encode("utf-8")).hexdigest()[:16]
    return f"{issue_id}:{agent}:{attempt}:{digest}"


def _dispatch_payload(issue, ag, p, did, issue_id, request, ctx, prev, tail,
                      agent_name=None, approves=None):
    contract = p.work_contract
    if contract is None and p.message.startswith(service.REVIEW_DISPATCH_PREFIX):
        # SCKM — 발령 행에는 계약이 저장되지 않아, poll 수령처럼 행에서 다시 조립하면 리뷰
        # 계약이 빠진다. 계약 없이 손으로 보낸 리뷰 발령도 같다. 리뷰어는 늘 리뷰 계약을 받는다.
        contract = service.REVIEW_CONTRACT
    if contract is None:
        contract = json.loads(issue["work_contract"]) if issue["work_contract"] else ctx.contract
    return {
        "dispatch_id": did, "issue_id": issue_id, "issue_title": issue["title"],
        # 러너가 페이로드의 agent로 프로필을 정확 매칭한다 — 등록명(폴백 해석 후)을
        # 실어 보내야 codex@m2max → codex 폴백이 실제 세션을 연다(WGT4 리뷰 R1).
        "agent": agent_name or p.agent, "author": p.author, "message": p.message,
        # 2NHN: 게이트·승인 판정용 원본 지시문 — 러너는 첨부물을 판정에 쓰지 않는다.
        "instruction": service.original_instruction(p.message),
        "context": "" if p.fresh else (prev["context"] if prev else ""),
        "comments": tail,
        "tt_url": str(request.base_url).rstrip("/"),
        "model": ag["model"] or "",  # RZ20: 감사 추적 — 이 회차가 어떤 모델로 실행되는지 선언값
        "work_contract": contract,
        "execution_attempt": issue["execution_attempt"],
        # P34D: 서버가 승인 암구호를 확인해 발행한 승인일 때만 실린다. 러너는 이 표식이
        # 있고 대상 dispatch가 일치하는 승인만 held 런을 방출한다(자기신고 author 불신).
        "human_approval": {"dispatch_id": int(approves)} if approves else None,
    }


def get_ctx(request: Request) -> Ctx:
    return request.app.state.ctx


def _agent_out(r):
    """K4Q7(M53XP2ZA-K4Q7) — 에이전트 직렬화에서 secret을 완전히 제거.

    webhook secret은 소유자(에이전트·러너 설정)만 보유한다. 읽기 경로가 없으므로
    마스킹이 아니라 키 자체를 뺀다 — 오탈 유출·로그·캐시 경로를 동시에 끊는다."""
    d = {**dict(r), "aliases": _aliases_out(r)}
    d.pop("secret", None)
    # M3B5JHGP: poll 에이전트의 빈 base_url은 '없음'으로 직렬화(구 스키마 NOT NULL 호환)
    if d.get("base_url") == "":
        d["base_url"] = None
    return d


@router.get("/agents")
def list_agents(ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        rows = c.execute("SELECT * FROM agents ORDER BY created_at").fetchall()
    return [_agent_out(r) for r in rows]


def _validate_receive_mode(mode, interval, current_interval=None, runner_name=None):
    """RQRT(M4MGV3CM) — 수신 계약 선언 검증. mode가 None이면 판정도 없다."""
    if mode is None:
        return
    m = (mode or "").strip().lower()
    if m and m not in ("hook", "watcher", "relay", "poll"):
        raise HTTPException(422, "receive_mode은 hook|watcher|relay|poll 중 하나")
    if m == "watcher" and not ((interval and interval >= 1) or (current_interval and current_interval >= 1)):
        raise HTTPException(422, "watcher 모드는 watcher_interval(분) 필수 — 주기 폴링 계약의 명시 의무(RQRT)")
    if m == "poll" and not (runner_name or "").strip():
        raise HTTPException(422, "poll 모드는 runner_name 필수 — pending inbox를 폴링할 소속 러너 선언(M3B5JHGP)")


def _normalize_aliases(aliases):
    """Z1HP(M4CKEJGX) — 별칭 형식 검증. 값 자체만 판정(충돌은 con 있는 callers에서).
    DX88(M5283J3A-DX88): 내부 @는 허용(codex@m2pro류 수령자 표기→등록명 매핑용).
    공백·쉼표·선행 @만 금지 — 멘션 토큰(@word)과의 충돌 방지가 원래 취지."""
    out = []
    for a in aliases or []:
        a = a.strip()
        if not a:
            raise HTTPException(422, "별칭은 비어 있을 수 없다")
        if a.startswith("@") or re.search(r"[\s,]", a):
            raise HTTPException(422, f"별칭 '{a}' — 공백·쉼표·선행 @는 사용할 수 없다")
        if a in out:
            raise HTTPException(422, f"별칭 '{a}' 중복")
        out.append(a)
    return out


def _check_alias_conflicts(c, aliases, self_name=None):
    """다른 에이전트의 이름·별칭과 충돌하는 별칭은 422 — 사전 매핑의 결정론 보장.
    자기 이름과 동일한 별칭도 중복으로 거부(등록명이 언제나 후보라 중복 선언은 노이즈)."""
    for a in aliases:
        if self_name is not None and a == self_name:
            raise HTTPException(422, f"별칭 '{a}'은(는) 자기 이름과 동일하다")
        row = c.execute("SELECT name FROM agents WHERE name=?", (a,)).fetchone()
        if row:
            raise HTTPException(422, f"별칭 '{a}'은(는) 이미 에이전트 이름이다")
        # 전수 디코딩 비교 — LIKE 사전필터는 JSON 이스케이프(따옴표·역슬래시) 값에서
        # 후보 행을 놓친다(리뷰 P2). agents 테이블은 소규모라 전수 스캔 비용이 무의미.
        for r in c.execute("SELECT name, aliases FROM agents").fetchall():
            if a in _aliases_out(r) and (self_name is None or r["name"] != self_name):
                raise HTTPException(422, f"별칭 '{a}'은(는) {r['name']}의 별칭이다")


def _aliases_out(row):
    try:
        return json.loads(row["aliases"] or "[]")
    except ValueError:
        return []


@router.post("/agents", status_code=201, summary="Register a webhook agent (receives dispatch POSTs at base_url)", description="base_url must be a reachable HTTP endpoint (hook mode). Agents without a listener cannot receive dispatch — see /api.md integration table. release_hook=true 선언 시 카드 terminalize 시 release 명령(x-tt-command: release)도 수신 — runner류만 켠다. notify_hook=true 시 blocked(waiting_for=human) Level4 알림(x-tt-command: notify) 수신 — 알림 주입 어댑터(Hermes)용. RQRT: receive_mode 필수 선언(hook|watcher+watcher_interval|relay) — 미선언 claim 409.")
def add_agent(p: AgentIn, ctx: Ctx = Depends(get_ctx)):
    name = p.name.strip()
    _validate_receive_mode(p.receive_mode, p.watcher_interval, runner_name=p.runner_name)
    # M3B5JHGP: poll 에이전트는 base_url이 없다(러너 inbox로 수령).
    is_poll = ((p.receive_mode or "").strip().lower() == "poll")
    if not name or (not is_poll and not service.valid_url(p.base_url)) or (p.base_url and not service.valid_url(p.base_url)):
        raise HTTPException(422, "name 필수, base_url은 http(s)만 허용(poll 모드는 생략)")
    with ctx.con() as c:
        if c.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone():
            raise HTTPException(409, f"agent {name} 이미 등록됨")
        # 새 등록명도 기존 별칭과 충돌하면 거부(리뷰 P2) — 안 거부하면 별칭 소유자가
        # 멘션을 계속 가져가 새 에이전트 본명 멘션이 다른 에이전트로 간다.
        for r in c.execute("SELECT name, aliases FROM agents").fetchall():
            if name in _aliases_out(r):
                raise HTTPException(422, f"이름 '{name}'은(는) {r['name']}의 별칭이다")
        aliases = _normalize_aliases(p.aliases)
        _check_alias_conflicts(c, aliases, self_name=name)
        c.execute("INSERT INTO agents (name, base_url, secret, enabled, release_hook, notify_hook, model, reasoning, tier, receive_mode, watcher_interval, runner_name, aliases, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (name, p.base_url or ("" if is_poll else None), p.secret, 1 if p.enabled else 0, 1 if p.release_hook else 0,
                   1 if p.notify_hook else 0, p.model, p.reasoning, p.tier,
                   (p.receive_mode or "").strip().lower() or None, p.watcher_interval,
                   (p.runner_name or "").strip() or None,
                   json.dumps(aliases, ensure_ascii=False) if aliases else "", dbmod.now()))
        c.commit()
        row = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
    # K4Q7(M53XP2ZA-K4Q7): 등록 응답도 직렬화 관문 — secret 원문 반환 차단
    return _agent_out(row)


@router.patch("/agents/{name}")
def patch_agent(name: str, p: AgentPatch, ctx: Ctx = Depends(get_ctx)):
    fields: dict = {}
    if p.base_url is not None:
        if not service.valid_url(p.base_url):
            raise HTTPException(422, "base_url은 http(s)만 허용")
        fields["base_url"] = p.base_url
    if p.secret is not None:
        fields["secret"] = p.secret
    if p.enabled is not None:
        fields["enabled"] = 1 if p.enabled else 0
    if p.release_hook is not None:
        fields["release_hook"] = 1 if p.release_hook else 0
    if p.notify_hook is not None:
        fields["notify_hook"] = 1 if p.notify_hook else 0

    # M3ER6G3S-RZ20: model/reasoning은 자유 문자열, tier는 모델에서 정규화 완료.
    # RZ20-F1: model_fields_set으로 미지정과 명시적 삭제를 구분 — ""/null은 NULL 기록.
    for k in ("model", "reasoning", "tier"):
        if k in p.model_fields_set:
            fields[k] = getattr(p, k) or None
    # Z1HP: aliases — None=유지, []=전면 삭제(빈 목록이 유효한 '클리어'라 fields_set 불필요)
    new_aliases = _normalize_aliases(p.aliases) if p.aliases is not None else None
    with ctx.con() as c:
        if not c.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone():
            raise HTTPException(404, f"agent {name} not found")
        if new_aliases is not None:
            _check_alias_conflicts(c, new_aliases, self_name=name)
            fields["aliases"] = json.dumps(new_aliases, ensure_ascii=False) if new_aliases else ""
        # RQRT(M4MGV3CM): 수신 계약 — watcher로 바꿀 때 기존 간격이 있으면 유지.
        # 명시적 삭제는 fields_set으로 구분(RZ20-F1 패턴) — None PATCH = 선언 취소.
        if p.receive_mode is not None or "receive_mode" in p.model_fields_set \
                or p.watcher_interval is not None or "runner_name" in p.model_fields_set:
            row = c.execute("SELECT watcher_interval FROM agents WHERE name=?",
                            (name,)).fetchone()
            _validate_receive_mode(p.receive_mode, p.watcher_interval,
                                   current_interval=(row or {}).get("watcher_interval")
                                   if isinstance(row, dict) else
                                   (row["watcher_interval"] if row else None),
                                   runner_name=(p.runner_name if "runner_name" in p.model_fields_set
                                                else None) or "")
            if "receive_mode" in p.model_fields_set:
                fields["receive_mode"] = (p.receive_mode or "").strip().lower() or None
            if p.watcher_interval is not None:
                if p.watcher_interval < 1:
                    raise HTTPException(422, "watcher_interval은 1분 이상")
                fields["watcher_interval"] = p.watcher_interval
            if "runner_name" in p.model_fields_set:
                fields["runner_name"] = (p.runner_name or "").strip() or None
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            c.execute(f"UPDATE agents SET {sets} WHERE name=?", (*fields.values(), name))
            c.commit()
        row = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
    # K4Q7(M53XP2ZA-K4Q7): PATCH 응답도 직렬화 관문 — 비-secret 변경만으로도
    # 저장된 secret 원문이 응답에 실리는 우회를 막는다(agy P1).
    return _agent_out(row)


@router.delete("/agents/{name}")
def delete_agent(name: str, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        res = c.execute("DELETE FROM agents WHERE name=?", (name,))
        c.commit()
        if res.rowcount != 1:
            raise HTTPException(404, f"agent {name} not found")
    return {"ok": True}


DEFERRED_SWEEP_LIMIT = 20


@router.post("/dispatches/deferred/redeliver",
             summary="31RN: redeliver human-hold deferred dispatches whose retry_after has passed "
                     "(probe calls this every cycle)",
             description="status='deferred'(수신기 사람 제어 보류) 행 중 retry_after가 지난 것을 같은 "
                         "행·같은 본문으로 다시 보낸다 — 발령자가 다시 POST하지 않아도 until 뒤 전달된다. "
                         "선점은 POST /dispatch 재전달과 같은 _claim_redelivery(이중 웹훅 불가). "
                         "리뷰 발령([auto review])은 probe가 리뷰 계약을 실어 다시 발령하므로 제외. "
                         "종료·이전 회차 카드의 행은 전달하지 않고 superseded로 닫는다.")
def redeliver_deferred(request: Request, ctx: Ctx = Depends(get_ctx)):
    out = []
    with ctx.con() as c:
        rows = c.execute(
            "SELECT * FROM dispatches WHERE status='deferred' AND retry_after IS NOT NULL "
            "AND message NOT LIKE ? ORDER BY retry_after LIMIT ?",
            (service.REVIEW_DISPATCH_PREFIX + "%", DEFERRED_SWEEP_LIMIT * 5)).fetchall()
    for row in rows:
        if len(out) >= DEFERRED_SWEEP_LIMIT:
            break
        if _not_yet_due(row):
            continue
        with ctx.con() as c:
            # 리뷰 17262: 종료·이전 회차·발령 뒤 상태가 바뀐 카드의 행은 전달하지 않고 닫는다
            if service.supersede_stale_deferrable(c, row["id"], "deferred-sweep"):
                c.commit()
                continue
            issue = c.execute("SELECT * FROM issues WHERE id=?", (row["issue_id"],)).fetchone()
            ag = c.execute("SELECT * FROM agents WHERE name=?", (row["agent"],)).fetchone()
            if issue is None or not ag or not ag["enabled"]:
                continue
            claimed = _claim_redelivery(c, row)
            if claimed is None:
                continue
            tail = dbmod.comments_of(c, row["issue_id"])[-20:]
            c.commit()
        p = SimpleNamespace(agent=row["agent"], author=row["author"], message=row["message"],
                            fresh=False, work_contract=None)
        payload = _dispatch_payload(issue, ag, p, row["id"], row["issue_id"], request, ctx,
                                    claimed, tail, agent_name=row["agent"],
                                    approves=row["approves_dispatch"])
        service.dispatch_delivery_projection(ctx, ag, p, row["id"], row["issue_id"], payload,
                                             False, DELIVERY_NOTIFY_FAILS)
        with ctx.con() as c:
            st = c.execute("SELECT status FROM dispatches WHERE id=?", (row["id"],)).fetchone()
        out.append({"id": row["id"], "issue_id": row["issue_id"], "status": st["status"]})
    return {"redelivered": out}


@router.post("/issues/{issue_id}/dispatch", status_code=201,
             summary="Dispatch: deliver an instruction to a registered agent via webhook (agent needs a listening base_url; poll-only agents should use todo+comments instead)",
             description="Records message as a comment, POSTs the payload to the agent webhook (10s timeout), stores optional resume context, and files a tt-server system comment on delivery failure. Never changes issue state.")
def dispatch(issue_id: str, p: DispatchIn, request: Request, ctx: Ctx = Depends(get_ctx)):
    return _dispatch_impl(issue_id, p, request, ctx)


def _dispatch_impl(issue_id, p, request, ctx, approves=None):
    """dispatch 발행 — 입출력만. 해석·멱등·행 생성·배달·투영은 service/helpers로.

    9PDD: 종료 카드 dispatch 차단 / W0DF: 별칭 정본 해석 / WGT4: 본명@호스트 폴백 /
    TT 개선#1: 기수락 멱등키 / R4·R5: 재전달 단일 선점 경로 / TPRQ: 실패 카운터."""
    if not p.message.strip():
        raise HTTPException(422, "message 비어 있음")
    _rm = service.reserved_marker_in(p.message)
    if _rm:
        # P34D 리뷰 16797: 첨부 표식은 서버 전용 — 사용자 입력에 있으면 게이트 판정 대상이
        # 표식 앞에서 잘려 뒷부분(예: rm -rf)이 판정을 피한다.
        raise HTTPException(422, f"message에 서버 예약 첨부 표식 {_rm} 사용 불가 — 문단 앞 빈 줄을 없애거나 다른 제목을 쓰세요")
    with ctx.con() as c:
        issue = service.get_issue(c, issue_id)
        if issue["state"] in ("done", "cancelled") or issue["archived"]:
            raise HTTPException(409, f"issue {issue_id} 종료 상태 — dispatch 불가")
        ag = _resolve_dispatch_agent(c, p)
        if not ag:
            raise HTTPException(404, f"agent {p.agent} 미등록 — POST /agents")
        if not ag["enabled"]:
            raise HTTPException(409, f"agent {p.agent} 비활성")
        # 기수락 멱등키 (TT 개선#1 요구 3): 동일 issue+agent+attempt+본문 재전송은
        # 코멘트·dispatch 행 없이 기존 행을 반환한다. error 상태 행은 재전달 대상 —
        # 동일 did로 재시도(러너 장부 키 안정성 유지), 신규 코멘트는 다시 만들지 않는다.
        agent_name = ag["name"]  # 폴백 해석 후 실제 등록명 — 장부·이벤트는 등록명 기준
        idem = _idem_key(issue_id, p.agent, issue["execution_attempt"], p.message)
        existing = c.execute("SELECT * FROM dispatches WHERE idem_key=? "
                             "ORDER BY id DESC LIMIT 1", (idem,)).fetchone()
        if existing is not None and not _redeliver_wanted(existing):
            return JSONResponse(status_code=200, content=dict(existing))
        redeliver = existing is not None
        if not redeliver:
            # DW0P(M5283NC3-DW0P): 부모 epic의 standing orders를 메시지에 그대로
            # 첨부 — 코멘트와 러너 payload가 같은 본문을 받는다(재전송 멱등키는
            # 원본 메시지 기준 유지).
            _so = service.standing_orders(c, issue)
            if _so:
                p.message = p.message + "\n\n[standing orders]\n" + _so
            # Y5EG(M53PBECP-Y5EG): brief 4칸도 지시문에 — 멱등키는 원본 메시지 기준
            _bf = service.brief_block(issue)
            if _bf:
                p.message = p.message + "\n\n" + _bf
            # resume context는 신규 행 INSERT 전에 조회해야 이전 회차를 가리킨다
            # (INSERT 후 조회하면 방금 만든 빈 context 행이 최신이 되어버림).
            prev = c.execute("SELECT context FROM dispatches WHERE issue_id=? AND agent=? "
                             "ORDER BY id DESC LIMIT 1", (issue_id, agent_name)).fetchone()
            # R5: 행 생성 시점부터 resume context를 상속해 둔다 — 전달 실패(error)나
            # 전달 전 크래시로 끝나도 재전달 payload가 원래 context를 잃지 않는다.
            # 전달 성공 시에만 웹훅 응답 token으로 갱신된다.
            # 12MZ 리뷰 R5: fresh=True면 상속을 끊는다 — 세션 사망 재발령이 죽은/과거
            # 세션을 계속(reuse)하지 않게(러너는 빈 context에서 신규 세션으로 폴백).
            inh_ctx = (prev["context"] if prev else "") if not p.fresh else ""
            try:
                did = service.insert_dispatch_row(c, issue_id, p, ag, agent_name, idem,
                                                  issue["execution_attempt"], inh_ctx)
                if approves:
                    # P34D: 공개 API(DispatchIn)로는 설정 불가 — approve 엔드포인트 전용
                    c.execute("UPDATE dispatches SET approves_dispatch=? WHERE id=?",
                              (int(approves), did))
            except sqlite3.IntegrityError:
                # 동시 중복 POST — 유니크 인덱스가 원자적으로 승자를 결정한다.
                c.rollback()
                row = c.execute("SELECT * FROM dispatches WHERE idem_key=? "
                                "ORDER BY id DESC LIMIT 1", (idem,)).fetchone()
                if row is None:
                    raise HTTPException(409, "dispatch idempotency race")
                if not _redeliver_wanted(row):
                    return JSONResponse(status_code=200, content=dict(row))
                # 충돌 승자 행도 동일 선점 경로로 (5차 리뷰 R4): lease 선점 없이
                # 진행하면 다른 caller의 신선한 복구 lease를 우회해 이중 웹훅이 된다.
                claimed = _claim_redelivery(c, row)
                if claimed is None:
                    row = c.execute("SELECT * FROM dispatches WHERE id=?",
                                    (row["id"],)).fetchone()
                    return JSONResponse(status_code=200, content=dict(row))
                prev = claimed
                did = row["id"]  # 크래시 잔재 queued — 재전달 경로로 계속
        else:
            did = existing["id"]
            # R4/R5: 재전달 선점은 _claim_redelivery 단일 경로 — 자격(status)과
            # lease 신선도를 원자 검사하고, resume context는 이 행에 보존된 접수
            # 시점 값(이후 다른 dispatch 유입과 무관). 선점 실패 = 이미 전달됐거나
            # 전달 진행 중 → 현재 행으로 기수락 200.
            claimed = _claim_redelivery(c, existing)
            if claimed is None:
                row = c.execute("SELECT * FROM dispatches WHERE id=?", (did,)).fetchone()
                return JSONResponse(status_code=200, content=dict(row))
            prev = claimed
        tail = dbmod.comments_of(c, issue_id)[-20:]
        # P34D: 재전달도 행에 저장된 승인 표식을 그대로 싣는다(요청 값 아님)
        approves_row = c.execute("SELECT approves_dispatch FROM dispatches WHERE id=?",
                                 (did,)).fetchone()["approves_dispatch"]
        c.commit()
    payload = _dispatch_payload(issue, ag, p, did, issue_id, request, ctx, prev, tail,
                                agent_name=agent_name, approves=approves_row)
    # M3B5JHGP: poll 에이전트는 훅 POST가 없다 — 큐에 남고 소속 러너의 pending
    # 폴링이 꺼내 간다(단일 채널, 이중 전달 없음).
    poll_mode = (ag["receive_mode"] or "").strip().lower() == "poll"
    service.dispatch_delivery_projection(ctx, ag, p, did, issue_id, payload, poll_mode,
                                         DELIVERY_NOTIFY_FAILS)
    with ctx.con() as c:
        row = c.execute("SELECT * FROM dispatches WHERE id=?", (did,)).fetchone()
    if redeliver:
        return JSONResponse(status_code=200, content=dict(row))
    return dict(row)


def _resolve_dispatch_agent(c, p):
    """등록 에이전트 해석 — 정확명 → 카탈로그 정본(XKRY: 정확명→별칭) → 본명@호스트 폴백(WGT4).

    본명@호스트 형식 assignee(tt CLI 기본 신원)를 등록 에이전트 단축명으로
    폴백 — probe review-fix가 assignee에 재dispatch할 때 404로 무한 실패했던
    버그(M4CJG2A5-WGT4). 정확명이 있으면 항상 우선한다. 중간 해석은
    service.resolve_agent_identity 단일 경로(U2 — rows 빌더 사본 제거)로
    통일 — 응답 계약(404/409)은 이 함수 시그니처에서 유지한다."""
    ag = c.execute("SELECT * FROM agents WHERE name=?", (p.agent,)).fetchone()
    if not ag:
        name = service.resolve_agent_identity(c, p.agent)
        if name:
            ag = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
    if not ag and "@" in p.agent:
        ag = c.execute("SELECT * FROM agents WHERE name=?",
                       (p.agent.split("@", 1)[0],)).fetchone()
    return ag


@router.post("/issues/{issue_id}/dispatches/{dispatch_id}/approve", status_code=201,
             summary="P34D: 파괴적 게이트로 held된 dispatch를 사람 승인 암구호로 방출",
             description="서버가 암구호 해시(TT_APPROVAL_HASH_FILE)로 판정한다. 통과 시 같은 "
                         "에이전트에 '승인 #<id>' dispatch를 발행하고 payload에 human_approval을 "
                         "싣는다 — 러너는 이 표식이 있는 승인만 held를 푼다. 실패는 기록되고, "
                         "창 안 실패가 상한에 닿으면 429로 잠긴다. 암구호 미설정이면 503.")
def approve_dispatch(issue_id: str, dispatch_id: int, p: ApproveIn, request: Request,
                     ctx: Ctx = Depends(get_ctx)):
    stored = approval.load_hash()
    if not stored:
        raise HTTPException(503, "승인 암구호 미설정 — 서버 호스트에서 scripts/tt-approval-passphrase 실행")
    author = (p.author or "").strip() or "human"
    with ctx.con() as c:
        if approval.recent_fails(c) >= approval.max_fails():
            raise HTTPException(429, "승인 잠김 — 최근 실패 %d회, %d분 뒤 재시도"
                                % (approval.max_fails(), approval.lock_window_min()))
        target = c.execute("SELECT * FROM dispatches WHERE id=? AND issue_id=?",
                           (dispatch_id, issue_id)).fetchone()
        if target is None:
            raise HTTPException(404, f"dispatch {dispatch_id} not found on {issue_id}")
        if target["run_state"] != "held":
            raise HTTPException(409, f"dispatch {dispatch_id} 는 held가 아님 (run_state={target['run_state'] or '-'})")
        ok = approval.verify(p.passphrase, stored)
        approval.record(c, ok, issue_id, dispatch_id, author, "" if ok else "bad-passphrase")
        if not ok:
            service.record_comment(
                c, issue_id, "tt-server",
                f"[tt-approval] dispatch#{dispatch_id} 승인 거부 — 암구호 불일치 (주장 주체: {author})",
                notify_human=False)
        c.commit()
        agent = target["agent"]
    if not ok:
        raise HTTPException(403, "승인 암구호 불일치")
    msg = f"승인 #{dispatch_id}\n사람 승인 — 암구호 확인됨 ({dbmod.now()}, {author})"
    return _dispatch_impl(issue_id, DispatchIn(agent=agent, message=msg, author=author),
                          request, ctx, approves=dispatch_id)


@router.get("/agents/{runner_name}/pending",
            summary="M3B5JHGP: poll-runner inbox — 소속 poll 에이전트의 queued dispatch를 훅 없이 꺼낸다",
            description="러너가 자기 RUNNER_NAME으로 폴링(60s). 인증은 소속 poll 에이전트의 "
                        "secret 중 하나와 일치하는 Bearer. 반환과 동시에 status=ok로 마킹해 "
                        "이중 전달을 원천 차단한다. payload는 webhook과 동일한 형태.")
def pending_inbox(runner_name: str, request: Request, ctx: Ctx = Depends(get_ctx)):
    auth = (request.headers.get("authorization") or "").replace("Bearer ", "")
    with ctx.con() as c:
        agents = c.execute("SELECT name, secret FROM agents WHERE runner_name=? "
                           "AND enabled=1 AND receive_mode='poll'", (runner_name,)).fetchall()
        if not agents or not any((a["secret"] or "") and auth == a["secret"] for a in agents):
            raise HTTPException(401, "pending inbox: 소속 러너 시크릿 불일치")
        names = [a["name"] for a in agents]
        qs = ",".join("?" * len(names))
        # 3D5T(M568PGM1-3D5T) — 낡은 queued 행 선소멸: 종료 카드·이전 회차의
        # queued 행은 poll 러너에 배달하면 안 된다(9PDD의 POST /dispatch 규약과
        # 동일 검사를 배달 경로에도). NULL attempt는 레거시로 그대로 둔다.
        stale = c.execute(
            f"SELECT d.id FROM dispatches d JOIN issues i ON i.id=d.issue_id "
            f"WHERE d.agent IN ({qs}) AND d.status='queued' AND "
            f"(i.state IN ('done','cancelled') OR i.archived=1 OR "
            f"(d.attempt IS NOT NULL AND d.attempt < i.execution_attempt)) "
            f"ORDER BY d.id", names).fetchall()
        if stale:
            ts = dbmod.now()
            for row in stale:
                c.execute("UPDATE dispatches SET status='superseded', ended_at=? WHERE id=?",
                          (ts, row["id"]))
                service.log_event(c, "dispatch.updated", "dispatch", row["id"],
                                  {"status": "superseded", "via": "poll-sweep"})
        rows = c.execute(f"SELECT * FROM dispatches WHERE agent IN ({qs}) AND status='queued' "
                         "ORDER BY id", names).fetchall()
        out = []
        for d in rows:
            issue = service.get_issue(c, d["issue_id"])
            ag = c.execute("SELECT * FROM agents WHERE name=?", (d["agent"],)).fetchone()
            tail = dbmod.comments_of(c, d["issue_id"])[-20:]
            p = SimpleNamespace(author=d["author"], message=d["message"],
                                fresh=False, work_contract=None)
            out.append(_dispatch_payload(issue, ag, p, d["id"], d["issue_id"], request,
                                         ctx, d, tail, agent_name=d["agent"],
                                         approves=d["approves_dispatch"]))
            # 3A0B(M54X0XDB-3A0B): 픽업 = 러너가 작업을 보유했다 — running으로 전환해
            # /agents/active·probe busy·stall 감시가 본다. started_at·이벤트 동시 기록.
            ts = dbmod.now()
            c.execute("UPDATE dispatches SET status='ok', detail='poll-delivered (M3B5JHGP)', "
                      "delivery_lease=NULL, run_state='running', started_at=? WHERE id=?",
                      (ts, d["id"]))
            service.log_event(c, "dispatch.updated", "dispatch", d["id"],
                              {"run_state": "running", "via": "poll-pickup"})
        if rows:
            c.execute(f"UPDATE agents SET last_ok=? WHERE name IN ({qs})", (dbmod.now(), *names))
            c.commit()
    return out


@router.get("/issues/{issue_id}/dispatches")
def list_dispatches(issue_id: str, ctx: Ctx = Depends(get_ctx)):
    """Dispatch rows for one card.

    Old-round active rows are finished in this read (M54E72RQ-SXGS). Cards already
    stuck before the round-advance close shipped are healed the next time the probe
    or the board lists dispatches — no manual edit. The response is the healed set.
    Comments and report receipts are not created.
    """
    with ctx.con() as c:
        c.execute("BEGIN IMMEDIATE")
        service.get_issue(c, issue_id)
        service.close_superseded_dispatches(c, issue_id)
        rows = c.execute("SELECT * FROM dispatches WHERE issue_id=? ORDER BY id",
                         (issue_id,)).fetchall()
        c.commit()
    return [dict(r) for r in rows]


@router.post("/issues/{issue_id}/dispatches/{dispatch_id}/progress",
             summary="Runner progress projection (dispatch-record-only, no comments)",
             description="러너→서버 진행 투영: dispatch 레코드만 갱신한다(코멘트 무생성, last-write-wins). "
                         "인증은 deliver() 규약 상속 — Bearer agent secret(secret 빈 agent는 생략 허용). "
                         "stalled 판정은 러너 stall_check 소유(서버 재계산 금지).")
def dispatch_progress(issue_id: str, dispatch_id: int, p: DispatchProgress, request: Request,
                      ctx: Ctx = Depends(get_ctx)):
    if p.state is not None and p.state not in config.RUN_STATES:
        raise HTTPException(422, f"state enum: {'|'.join(sorted(config.RUN_STATES))}")
    with ctx.con() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT d.*, a.secret AS agent_secret FROM dispatches d "
                        "LEFT JOIN agents a ON a.name=d.agent WHERE d.id=?",
                        (dispatch_id,)).fetchone()
        if not row or row["issue_id"] != issue_id:
            raise HTTPException(404, f"dispatch {dispatch_id} not found for issue {issue_id}")
        secret = row["agent_secret"] or ""
        if secret:  # deliver()의 secret 옵션 규약 동일: 빈 secret은 생략 허용
            auth = (request.headers.get("authorization") or "").replace("Bearer ", "")
            if auth != secret:
                raise HTTPException(403, "secret 불일치")
        issue = service.get_issue(c, issue_id)
        closed = issue["state"] in ("done", "cancelled") or issue["archived"]
        current_attempt = row["attempt"] is None or row["attempt"] >= issue["execution_attempt"]
        # Closed issues may accept old physical cleanup, but historical completion
        # comments must never be added to the current attempt's evidence.
        accept_comment = bool(p.comment) and current_attempt
        if closed and (p.state in config.ACTIVE_RUN_STATES or p.state == "held"):
            service.finish_issue_dispatches(c, issue_id)
            return dict(c.execute("SELECT * FROM dispatches WHERE id=?", (dispatch_id,)).fetchone())
        ts = p.ts if p.ts else dbmod.now()
        if p.state is not None:
            # 완료 전환 최종 판정은 service.project_terminal_report(서버 attempt CAS,
            # TT 개선#1 요구 2) — 비종료 진행 투영은 project_progress_fields(§2.2).
            # running/stalled 등 비종료 진행은 last-write-wins 그대로(러너 stall_check
            # 소유 — 서버 재계산 금지).
            if p.state in ("finished", "failed"):
                immediate = service.project_terminal_report(
                    c, issue_id, dispatch_id, p, row, current_attempt, accept_comment, ts)
                if immediate is not None:
                    return immediate
            else:
                service.project_progress_fields(c, row, p, ts, dispatch_id)
        elif p.tail is not None or p.ts or p.machine or p.session:
            raise HTTPException(422, "state 없이 진행/식별 갱신 불가")
        fields: dict = {}
        # machine/session: 전송 시에만 반영(공백 문자열은 전송으로 보지 않음 — 기존 값 유지)
        for k in ("machine", "session"):
            v = getattr(p, k)
            if v:
                fields[k] = v
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            c.execute(f"UPDATE dispatches SET {sets} WHERE id=?", (*fields.values(), dispatch_id))
            c.commit()
        row = c.execute("SELECT * FROM dispatches WHERE id=?", (dispatch_id,)).fetchone()
    return dict(row)


@router.get("/agents/active",
            summary="Active tmux dispatches (queued/running/stalled)",
            description="실행 종료(finished/failed)·미실행('') 제외. stalled는 러너가 보낸 값 그대로 노출 "
                        "(서버 시간 계산으로 새로 판정하지 않는다). 빈 결과 = 200 + [].")
def agents_active(ctx: Ctx = Depends(get_ctx)):
    ph = ",".join("?" * len(config.ACTIVE_RUN_STATES))
    with ctx.con() as c:
        rows = c.execute(
            f"SELECT d.id, d.issue_id, i.title AS issue_title, d.agent, d.machine, d.session, "
            f"d.run_state, d.started_at, d.last_progress_at, d.last_tail, d.ts "
            f"FROM dispatches d LEFT JOIN issues i ON i.id=d.issue_id "
            f"WHERE d.run_state IN ({ph}) ORDER BY d.id", config.ACTIVE_RUN_STATES).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["dispatch_id"] = d.pop("id")
        base = config.parse_iso(d.get("started_at")) or config.parse_iso(d["ts"])
        d.pop("ts")
        if base:
            from datetime import datetime
            now_dt = datetime.now(base.tzinfo) if base.tzinfo else datetime.now()
            d["elapsed_s"] = max(0, int((now_dt - base).total_seconds()))
        out.append(d)
    return out
