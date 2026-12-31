"""정체(stall) 라우터 — DKSH(M8XW3NR8-DKSH): 판정 sweep·현재 정체·지표."""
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
    state: Literal["pending", "passed", "failed", "skipped", "unknown", "other"]


class SweepIn(BaseModel):
    ci: dict[str, CiObservation] = {}
    at: float | None = None  # 이 관측을 시작한 때(epoch 초)


@router.post("/stalls/sweep", summary="Evaluate stall rules now (probe calls this every cycle)",
             description="정체 규칙 테이블을 지금 판정해 stalls 기록을 동기화한다. 새 정체는 "
                         "stall.detected 이벤트(notify_hook 에이전트 즉시 웹훅, kind=stall)와 카드 "
                         "코멘트, 사라진 정체는 stall.resolved 이벤트. 같은 정체는 키로 중복 억제. "
                         "본문 ci(선택): probe가 이번 주기에 본 카드별 CI 상태 {카드: {subject, state}} — "
                         "상태가 시작된 시각을 기록해 review-not-issued·ci-running-long 판정에 쓴다(AHN9). "
                         "현재 제출물의 관측만 받고, at(관측을 시작한 때, epoch 초)이 기록보다 앞서면 버린다.")
def sweep(body: SweepIn | None = None, ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        c.execute("BEGIN IMMEDIATE")
        body = body or SweepIn()
        out = stalls.observe(c, {k: v.model_dump() for k, v in body.ci.items()}, at=body.at)
        stalls.swept(ctx.db_path)  # 커밋 전에 남긴다 — 잠금을 기다리던 알림 워커가 이 판정을 보게
    return {"detected": [f["key"] for f in out["detected"]],
            "resolved": [r["key"] for r in out["resolved"]], "open": out["open"]}


@router.get("/stalls", summary="Current stalls with diagnosis and recommended commands",
            description="기본: 열린 정체(경과 분·진단·권장 명령). all=true면 최근 days일 기록 "
                        "(해소 포함). metrics: 감지 지연(stall_at→알림)·해소 지연 중앙값, 규칙별 건수.")
def list_stalls(all: bool = Query(False), days: int = Query(14, ge=1, le=365),
                issue: str | None = Query(None), ctx: Ctx = Depends(get_ctx)):
    with ctx.con() as c:
        return stalls.listing(c, include_resolved=all, days=days, issue_id=issue)
