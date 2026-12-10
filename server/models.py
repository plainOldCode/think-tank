"""API 스키마 — pydantic 모델 (라우팅/로직과 분리)."""
from pydantic import BaseModel, field_validator, model_validator

from verification import CompletionReport
from delivery import Delivery, MergeReceipt


class IssueCreate(BaseModel):
    title: str
    body: str = ""
    # TT 개선#3a: 완료 기준 필수 — 자율 pull의 전제(기계가 '끝낼 조건'을 읽어야 함)
    acceptance: str
    parent_id: str | None = None
    priority: int | None = None
    labels: list[str] = []
    state: str = "todo"
    # TT 개선#3d: 자기발의(label=self) 카드의 발의자 — WIP 1 산정과 배정에 쓰인다
    nominee: str | None = None
    # P8MN(M5283KGX-P8MN): brief 필드 — SCOPE·VERIFY·FORBIDDEN·TIMEBOX (acceptance 옆).
    # auto 라벨 카드는 brief_verify가 필수다("missing fields are refuse-to-spawn").
    brief_scope: str | None = None
    brief_verify: str | None = None
    brief_forbidden: str | None = None
    brief_timebox: str | None = None

    @field_validator("acceptance")
    @classmethod
    def _acceptance_nonempty(cls, v):
        if not v or not v.strip():
            raise ValueError("acceptance(완료 기준)는 필수다 — 자율 pull 전제 (TT 개선#3a)")
        return v.strip()


class ClaimIn(BaseModel):
    agent: str
    require_label: str | None = None
    hours: int = 6

    def safe_hours(self):
        return max(1, min(6, self.hours))


class ReviewClaimIn(BaseModel):
    """리뷰어 claim — review 상태 카드에 판정자 점유 표기. 상태·계약·attempt 불변."""

    agent: str
    hours: int = 2

    def safe_hours(self):
        return max(1, min(6, self.hours))


class LeaseIn(BaseModel):
    agent: str
    hours: int = 6

    def safe_hours(self):
        return max(1, min(6, self.hours))


class IssuePatch(BaseModel):
    acceptance: str | None = None
    # TT 개선#3d: self 카드의 todo 승격은 사람/트리아지만 — 명시 플래그가 없으면 409
    promoted: bool | None = None
    title: str | None = None
    body: str | None = None
    state: str | None = None
    parent_id: str | None = None
    clear_parent: bool = False
    priority: int | None = None
    clear_priority: bool = False
    labels: list[str] | None = None
    assignee: str | None = None
    # M42KC1XR-2DD1: 리뷰어 점유 해제 — probe가 판정 기록 후 반납
    reviewer: str | None = None
    expected_version: int | None = None
    archived: bool | None = None
    # blocked 사족 (M3BZS1FS-5722 ①): 미입력 시 기존 동작 유지
    waiting_for: str | None = None
    waiting_actor: str | None = None
    blocked_detail: str | None = None
    # HDPB(M5283MWX-HDPB): blocked 전이 필수 게이트 필드 — 질문·선택지·무응답 기본값
    # (pstack gates.md 형식). blocked_options는 저장 시 JSON 배열 문자열.
    blocked_question: str | None = None
    blocked_options: list[str] | None = None
    blocked_default: str | None = None
    # P8MN(M5283KGX-P8MN): brief 필드 갱신 — auto 라벨 추가 시 brief_verify 필요
    brief_scope: str | None = None
    # RPXH(M53PBDWJ-RPXH): 반려 3회+ premise 재검토 상태 — probe가 설정, 소거는 서버
    premise_rework: bool | None = None
    brief_verify: str | None = None
    brief_forbidden: str | None = None
    brief_timebox: str | None = None
    # 폐기된 승인 우회. true면 422. 종결 승인은 human verify만.
    force_done: bool = False
    completion_report: CompletionReport | None = None


class VerifyIn(BaseModel):
    verifier: str
    evidence: str = ""
    completion_report: CompletionReport | None = None
    expected_version: int | None = None
    review_subject: str | None = None  # Q614: atomic current-submission + TT verdict check
    delivery_receipt: MergeReceipt | None = None
    human: bool = False  # THNJ 약한 합의: 사람 자기선언 — 감사 표시 전용, 인증 아님
    # SRJY(M5283M00-SRJY): rebase 허용 증거 — [{repo, sha, patch_id}] 목록.
    # 보고 head와 병합 head의 patch-id가 같으면 같은 산출물(rebase만으론 재검사 아님).
    patch_ids: list[dict] | None = None
    # SRJY: 자동 연결 병합의 완료 증거 — 보고에 delivery가 없어도 probe가 병합한
    # PR 대상을 제시하면 이것으로 receipt를 대조한다(신뢰 자동화, receipt 필수).
    delivery: Delivery | None = None


class CommentIn(BaseModel):
    author: str
    body: str


class AgentIn(BaseModel):
    name: str
    # M3B5JHGP: poll 에이전트는 base_url 없이 등록(러너 inbox 수령)
    base_url: str | None = None
    secret: str = ""
    enabled: bool = True
    release_hook: bool = False  # reconcile release 명령 수신 능력 (M3BZS1FS-5722 ③)
    notify_hook: bool = False  # blocked(human) Level4 알림 수신 능력 (M3BZV172-9F0S B)
    # RQRT(M4MGV3CM): 수신 계약 — 등록 에이전트의 메시지 수신 방식 선언.
    # hook=webhook 직접 도달 / watcher=주기 폴링(간격 필수) / relay=사람 전달.
    # 선언 없는 등록 에이전트의 claim은 409 receive_mode_undeclared.
    # 비등록 세션은 암묵 relay(사람 전달) — 검증 대상 아님.
    receive_mode: str | None = None
    watcher_interval: int | None = None  # 분 — watcher 모드에서 필수
    # M3B5JHGP: pending inbox 폴링 수신 주체 러너 — receive_mode=poll에서 필수.
    runner_name: str | None = None
    # M3ER6G3S-RZ20: 실행 모델 메타데이터 — 선언(declaration)일 뿐 실행 보장이 아니다.
    # model/reasoning은 자유 문자열(검증 없음), tier는 정규화된 계층 enum.
    model: str | None = None
    reasoning: str | None = None
    tier: str | None = None
    # Z1HP(M4CKEJGX): 멘션 별칭 사전 — @별칭을 등록명으로 해석. 형식 검증은 라우터에서.
    aliases: list[str] = []

    @model_validator(mode="after")
    def normalize_tier(self):
        self.tier = _normalize_tier(self.tier)
        return self


TIER_ALIASES = {"판정": "sota", "실행": "exec", "구형": "impl"}
TIERS = {"sota", "exec", "impl", "human"}


def _normalize_tier(tier):
    """tier 정규화 — 한글 별칭(판정/실행/구형)→sota/exec/impl, 대소문자 무시. None 통과."""
    if tier is None:
        return None
    t = tier.strip().lower()
    if not t:
        return None
    t = TIER_ALIASES.get(t, t)
    if t not in TIERS:
        raise ValueError(f"tier는 {sorted(TIERS)} (판정|실행|구형 별칭 허용)")
    return t


class AgentPatch(BaseModel):
    base_url: str | None = None
    secret: str | None = None
    enabled: bool | None = None
    release_hook: bool | None = None
    notify_hook: bool | None = None
    receive_mode: str | None = None
    watcher_interval: int | None = None
    runner_name: str | None = None  # M3B5JHGP: poll 수신 주체 러너
    model: str | None = None
    reasoning: str | None = None
    tier: str | None = None
    # Z1HP: None=유지, []=전면 삭제, 그 외=전면 교체
    aliases: list[str] | None = None

    @model_validator(mode="after")
    def normalize_tier(self):
        # RZ20-F1: 빈 문자열은 '삭제' 의도 — None로 정규화하면 미지정과 구분이 사라져 삭제가 무시된다
        if self.tier is not None:
            t = self.tier.strip()
            self.tier = "" if t == "" else _normalize_tier(t)
        return self


class DispatchIn(BaseModel):
    agent: str
    message: str
    author: str = "board"
    # M42KC1XR-2DD1 R2: 리뷰 dispatch는 구현 계약 대신 리뷰 계약을 전달
    work_contract: dict | None = None
    # 12MZ 리뷰 R5: 세션 사망 재발령 — 이전 resume context 상속을 끊어 러너가
    # 죽은/과거 세션을 continue_session으로 재사용하지 않게 한다(새 세션 강제).
    fresh: bool = False


class ApproveIn(BaseModel):
    """P34D: 파괴적 게이트 held dispatch의 사람 승인. passphrase는 저장·로그하지 않는다."""
    passphrase: str
    author: str = ""


class DispatchProgress(BaseModel):
    """러너→서버 진행 투영 (TT M3EREF97-FXWQ). 전부 선택, unknown 필드 무시.

    comment는 종료 상태(finished/failed) 전용 완료 보고 본문 — attempt CAS 통과 시
    dispatch 갱신과 같은 트랜잭션에서 코멘트로 접수된다(R3: 투영과 보고 사이
    회차 변경 창 제거). author는 그 코멘트의 표기 주체(기본 runner)."""
    state: str | None = None
    tail: str | None = None
    ts: str | None = None
    machine: str | None = None
    session: str | None = None
    comment: str | None = None
    author: str | None = None
