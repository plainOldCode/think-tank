"""Selected delivery is part of the reviewed report; PRs remain optional."""
import json
import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from review_subject import subject


REPORT_MODES = frozenset({"report", "local"})


class Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    mode: Literal["report", "local", "pr"]
    provider: Literal["github", "gitea"] | None = None
    repo: str | None = Field(default=None, pattern=r"^[\w.-]+/[\w.-]+$")
    number: int | None = Field(default=None, ge=1)
    head_sha: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    base: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def selected_target(self):
        fields = (self.provider, self.repo, self.number, self.head_sha, self.base)
        if self.mode == "pr" and not all(fields):
            raise ValueError("PR delivery requires provider, repo, number, full head_sha and base")
        if self.mode in REPORT_MODES and any(v is not None for v in fields):
            raise ValueError("report delivery must not include a PR target")
        return self


class MergeReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["github", "gitea"]
    repo: str
    number: int = Field(ge=1)
    head_sha: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    base: str
    merge_commit: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    merged_at: datetime


TARGET_KEYS = ("provider", "repo", "number", "head_sha", "base")


def requirement(issue, linked=False):
    report = issue.get("completion_report") or {}
    spec = report.get("delivery")
    if spec:
        return spec
    # A legacy PR reference is not evidence of local-only intent. Require an
    # explicit selection rather than guessing a head from prose/old comments.
    text = json.dumps(report, ensure_ascii=False) + "\n" + (issue.get("body") or "")
    text += "\n" + "\n".join(c.get("body") or "" for c in issue.get("comments") or [])
    if linked or re.search(r"https?://[^\s\"<>]+/(?:pull|pulls)/\d+|\bPR\s*#\d+", text):
        return {"mode": "unbound-pr"}
    return {"mode": "local"}


# AHN9 — GitHub 체크 상태의 뜻. 표에 없는 값은 '진행 중'으로 짐작하지 않고 조회 실패로 본다.
_CHECK_RUNNING = frozenset({"PENDING", "IN_PROGRESS", "QUEUED", "WAITING", "REQUESTED", "EXPECTED"})
_CHECK_FAILED = frozenset({"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED",
                           "STARTUP_FAILURE", "STALE"})
_CHECK_SKIPPED = frozenset({"SKIPPED", "SKIPPING", "NEUTRAL"})
# 통과가 아닌 CI 상태 → 보류 이유. 넷 다 리뷰와 병합을 보류한다.
CI_HOLDS = {"pending": "CI 진행 중 — 완료 보류", "failed": "CI 실패 — 완료 보류",
            "unknown": "CI 조회 실패 — 완료 보류", "skipped": "CI 건너뜀 — 완료 보류"}


def _checks_state(checks):
    """체크 목록 → passed 또는 CI_HOLDS의 키. 모두 SUCCESS(0개 포함)일 때만 passed."""
    if checks is None:
        return "unknown"
    states = {c.get("state") for c in checks} - {"SUCCESS"}
    if not states:
        return "passed"
    if states & _CHECK_FAILED:
        return "failed"
    if states & _CHECK_RUNNING:
        return "pending"
    return "skipped" if states <= _CHECK_SKIPPED else "unknown"


def ci_state(spec, observed, patch_ids=None):
    """정체 판정에 넘길 CI 상태. CI가 아닌 이유로 보류됐거나 PR이 없으면 'other'.

    보류 사유는 막힌 까닭 하나만 고른다. 한 체크가 실패·취소됐어도 다른 체크가 돌고 있으면
    사유는 'CI 실패'지만 CI는 아직 도는 중이다. 그래서 진행 여부는 체크 목록에서 직접 본다."""
    if spec.get("mode") != "pr":
        return "other"
    if not observed or observed.get("state") == "UNKNOWN":
        return "unknown"
    if {k for k in TARGET_KEYS if spec.get(k) != observed.get(k)} == {"head_sha"} and not all(
            (patch_ids or {}).get((spec.get("repo"), o.get("head_sha"))) for o in (spec, observed)):
        return "unknown"  # head가 바뀌었는데 같은 변경인지 비교할 patch-id를 못 읽었다
    reason = readiness(spec, observed, patch_ids)
    if reason in CI_HOLDS.values() and any(
            c.get("state") in _CHECK_RUNNING for c in observed.get("checks") or []):
        return "pending"
    return "passed" if reason is None else next(
        (state for state, hold in CI_HOLDS.items() if hold == reason), "other")


def ci_fail_noted(issue):
    """현재 제출물의 CI 실패가 담당자에게 [CI:fail]로 실제로 나갔는지."""
    return any(c.get("author") == "probe" and (c.get("body") or "").startswith("[CI:fail]")
               and f"[tt-ci-fix {subject(issue)}]" in c["body"]
               for c in issue.get("comments") or [])


# 위임하지 않고 담당자에게 알리기만 한 probe 코멘트의 문구. 반복 억제는 이것을 위임으로 세지 않는다(G7VQ)
CI_TOLD_ONLY = "담당자가 고쳐 push한다"


def ci_record_head(marker, number, head_sha, assignee):
    """probe의 CI 코멘트에서 누구에게 어느 head를 처리했는지 적는 부분. `_ci_record`가 이것을 읽는다.
    이름은 JSON 문자열로 적어 어떤 이름도 미배정이나 뒤따르는 글과 섞이지 않는다(G7VQ)."""
    who = f"담당: {json.dumps(assignee, ensure_ascii=False)}" if assignee else "담당 없음"
    return f"{marker} PR#{number}@{head_sha or ''} ({who})"


def _ci_record(issue, comment, number, head_sha):
    """probe의 CI 코멘트가 이 PR head에 대한 것이면 (마커, 상대, 나머지 글), 아니면 None. 미배정 처리면 상대가 ''다.

    기록은 한 줄 `[마커] PR#번호@전체SHA (담당: "이름") 내용`이고, 담당자가 있으면 그 앞에 `[CI:fail] @이름 …`이
    붙는다. 체크 이름과 오류 문구에는 무엇이든 들어올 수 있어 이 줄의 정해진 자리만 읽는다(G7VQ).
    전의 코멘트에는 SHA와 담당이 없다. 상대는 첫 줄의 이름이고, 그것도 없으면 담당자에게 알리지 않은
    기록(미배정 위임, 위임 실패)이라 ''이다. head는 in_progress면 마커의 `#번호/sha8`로, review면 제출물로
    본다(제출물에 적힌 PR head일 때만 — 자동 연결된 PR은 같은 제출물에서도 head가 바뀐다)."""
    body = comment.get("body") or ""
    first, _, last = body.rpartition("\n") if body.startswith("[CI:fail] @") else ("", "", body)
    m = re.match(r"(\[(?:ci-fix|ci-fix-ip|tt-ci-fix) [^\]]*\])(?: PR#(\d+)@(\w*) \((?:담당: (\"(?:[^\"\\]|\\.)*\")|담당 없음)\))?(.*)", last)
    if comment.get("author") != "probe" or not m:
        return None
    marker, num, sha, who, rest = m.groups()
    head_sha = head_sha or ""
    if sha is not None:
        who = json.loads(who) if who else ""
        same = (num, sha) == (str(number), head_sha)
    else:
        told = re.match(r"\[CI:fail\] @(.+?) #\d+ — ", first)
        who = told[1] if told else ""
        spec = (issue.get("completion_report") or {}).get("delivery") or {}
        same = marker.endswith(f" #{number}/{head_sha[:8]}]") or (
            (spec.get("number"), spec.get("head_sha")) == (number, head_sha) and marker == f"[tt-ci-fix {subject(issue)}]")
    return (marker, who, rest) if same else None


def _ci_records(issue, number, head_sha, since=-1):
    found = (_ci_record(issue, c, number, head_sha) for c in issue.get("comments") or [] if (c.get("id") or 0) > since)
    return [r for r in found if r]


def ci_fix_done(issue, marker, number, head_sha):
    """이 마커로 이 PR head를 지금 담당자(없으면 미배정)에 대해 이미 처리했는지 — 알림, 위임, 위임 실패.

    자동 연결된 PR은 새로 push해도 제출물이 그대로이고, in_progress에서는 담당자가 바뀌어도 회차가
    그대로다. 마커만 보면 새 head나 새 담당자를 놓친다(G7VQ)."""
    return any((m, who) == (marker, issue.get("assignee") or "")
               for m, who, _ in _ci_records(issue, number, head_sha))


def ci_fix_delegations(issue, number, head_sha, since=0):
    """in_progress에서 이 PR head로 위임했거나 위임하려다 실패한 횟수(코멘트 id가 since보다 큰 것). 알리기만 한
    기록은 세지 않는다."""
    return sum(m.startswith("[ci-fix-ip ") and not rest.startswith(f" CI 실패 — {CI_TOLD_ONLY}")
               for m, _, rest in _ci_records(issue, number, head_sha, since))


def ci_fail_told(issue, number, head_sha):
    """지금 담당자에게 이 PR head의 CI 실패를 이미 알렸는지. 제출물·회차·상태가 바뀌어도 같은 head는 한 번만
    알린다(G7VQ)."""
    notices = [c for c in issue.get("comments") or [] if (c.get("body") or "").startswith("[CI:fail] @")]
    return bool(issue.get("assignee")) and any(
        who == issue["assignee"] for _, who, _ in _ci_records(dict(issue, comments=notices), number, head_sha))


def readiness(spec, observed, patch_ids=None):
    """None = a matching open/merged target is ready for review/delivery.

    patch_ids(SRJY): {(repo, sha): git patch-id} — rebase로 head가 바뀌어도
    patch-id가 같으면 같은 산출물이다(base 동일 전제). head만 재검사를 건너뛴다.
    """
    if spec.get("mode") == "unbound-pr":
        return "PR 연결 보고에 delivery(provider/repo/number/head_sha/base)를 명시해 재제출 필요"
    if spec.get("mode") != "pr":
        return None
    if not observed or observed.get("state") == "UNKNOWN":
        return "PR 관측 불가 — 조회 실패/미지원 provider를 report 완료로 대체하지 않음"
    if any(spec.get(k) != observed.get(k) for k in TARGET_KEYS):
        # SRJY: patch-id 우회는 head 불일치 전용 — provider/repo/number/base가
        # 하나라도 다르면 다른 대상이므로 재제출이 정답이다.
        mismatched = {k for k in TARGET_KEYS if spec.get(k) != observed.get(k)}
        if mismatched == {"head_sha"} and spec.get("base") == observed.get("base") and \
                patch_ids and spec.get("head_sha") and observed.get("head_sha") and \
                patch_ids.get((spec.get("repo"), spec.get("head_sha"))) and \
                patch_ids.get((spec.get("repo"), spec.get("head_sha"))) == \
                patch_ids.get((observed.get("repo"), observed.get("head_sha"))):
            pass  # SRJY: rebase — patch-id 동일, 같은 변경이므로 재제출 불필요
        else:
            return "PR 대상/head/base 변경 — 현재 산출물로 보고 재제출·재리뷰 필요"
    if observed.get("state") not in ("OPEN", "MERGED"):
        return "PR 미병합 폐기 — 반영 경로 확인 필요"
    if observed.get("isDraft"):
        return "draft PR — 반영 준비 대기"
    ci = _checks_state(observed.get("checks"))
    if ci != "passed":
        return CI_HOLDS[ci]
    if observed["state"] == "MERGED":
        try:
            MergeReceipt.model_validate({k: observed.get(k) for k in
                                         (*TARGET_KEYS, "merge_commit", "merged_at")})
        except ValueError:
            return "병합 receipt 미확인 — 완료 보류"
    return None
