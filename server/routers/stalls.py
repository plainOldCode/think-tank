"""정체(stall) 라우터 — DKSH(M8XW3NR8-DKSH): 판정 sweep·현재 정체·지표."""
import math
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

import stalls
from service import Ctx

router = APIRouter()


def get_ctx(request: Request) -> Ctx:
    return request.app.state.ctx


class CiObservation(BaseModel):
    subject: str
    state: Literal["pending", "passed", "failed", "failed-told", "skipped", "unknown", "other"]


class SweepIn(BaseModel):
    ci: dict[str, CiObservation] = {}
    # 이 관측의 순서. 관측을 시작한 때(epoch 초)이되, 앞서 받은 응답의 at보다 커야 한다
    at: float | None = None


@router.post("/stalls/sweep", summary="Evaluate stall rules now (probe calls this every cycle)",
             description="정체 규칙 테이블을 지금 판정해 stalls 기록을 동기화한다. 새 정체는 "
                         "stall.detected 이벤트(notify_hook 에이전트 즉시 웹훅, kind=stall)와 카드 "
                         "코멘트, 사라진 정체는 stall.resolved 이벤트. 같은 정체는 키로 중복 억제. "
                         "본문 ci(선택): probe가 이번 주기에 본 카드별 CI 상태 {카드: {subject, state}} — "
                         "상태가 시작된 시각을 기록해 review-not-issued·ci-running-long 판정에 쓴다(AHN9). "
                         "ci를 보내면 현재 제출물의 기록이 아직 없는 review 카드는 ci에 없어도 두 규칙을 "
                         "다음 관측까지 미룬다. 본문 없이 부르면 있는 기록으로 바로 판정한다. "
                         "현재 제출물의 관측만 받고, 이미 받은 것보다 at(관측을 시작한 때, epoch 초)이 크지 "
                         "않으면 버린다. at이 없으면 순서를 확인하지 않고 받는다. 응답의 at은 지금까지 받은 "
                         "가장 큰 값 — 시계가 뒤로 가도 다음 관측은 이보다 큰 값을 보낸다.")
def sweep(body: SweepIn | None = None, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        c.execute("BEGIN IMMEDIATE")
        body = body or SweepIn()
        # 무한대를 순서로 남기면 그 뒤 관측을 모두 버리게 된다 — 순서 없는 관측으로 본다
        at = body.at if body.at is not None and math.isfinite(body.at) else None
        # 본문이 비었으면 관측이 아니라 수동 판정이다. ci가 빈 {}인 것은 'review 카드가 없었다'는 관측이다
        seen = {k: v.model_dump() for k, v in body.ci.items()} if body.model_fields_set else None
        out = stalls.observe(c, seen, at=at)
        last = stalls.last_observed(c)
        stalls.swept(ctx.db_path)  # 커밋 전에 남긴다 — 잠금을 기다리던 알림 워커가 이 판정을 보게
    return {"detected": [f["key"] for f in out["detected"]],
            "resolved": [r["key"] for r in out["resolved"]], "open": out["open"], "at": last}


@router.get("/stalls", summary="Current stalls with diagnosis and recommended commands",
            description="기본: 열린 정체(경과 분·진단·권장 명령). all=true면 최근 days일 기록 "
                        "(해소 포함). metrics: 감지 지연(stall_at→알림)·해소 지연 중앙값, 규칙별 건수.")
def list_stalls(all: bool = Query(False), days: int = Query(14, ge=1, le=365),
                issue: str | None = Query(None), ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        return stalls.listing(c, include_resolved=all, days=days, issue_id=issue)
