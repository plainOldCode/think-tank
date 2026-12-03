"""Provider-independent review identity and verdict parsing (Q614).

This identifies a submitted report, not the truth of its evidence. Reviewers
must inspect the referenced artifacts; submitting new artifacts requires a new
report even within the same execution attempt.
"""
import hashlib
import json
import re

from verdicts import first_line_verdict as _shared_first_line_verdict  # 71NK 단일 소스


def subject(issue):
    report = issue.get("completion_report")
    if not isinstance(report, dict) or not issue.get("execution_attempt"):
        return None
    keys = ("id", "execution_attempt", "submission_revision", "title", "body",
            "acceptance", "assignee", "work_contract", "completion_report")
    raw = json.dumps({k: issue.get(k) for k in keys}, sort_keys=True,
                     ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return f"TT#{issue['id']}@a{issue['execution_attempt']}/{digest}"


def principal(name):
    """P4A5 F3 — 신원 비교용 주체 이름: `@host` 접미사를 떼고 공백 정리.

    러너·세션이 같은 리뷰어를 `cursor-review@local`, `cursor-review@m2max`처럼
    host를 붙여 게시한다. 신뢰 네트워크 모델(claim-review와 동일)에서 host는
    신원을 가르지 않으므로 비교는 주체 이름으로 한다. 자기 리뷰 가드도 같은
    규칙이라 `worker@laptop`이 worker 카드를 승인할 수는 없다."""
    return (name or "").strip().partition("@")[0]


def verdict(issue):
    """Latest exact-subject verdict by the assigned/requested independent reviewer.

The trusted-network identity model matches claim-review; a random comment or
PR-only approval cannot authorize TT verification. Request markers bind a
reviewer to a subject even after their lease is released. Identities compare by
principal() (P4A5 F3), so a reviewer posting as `name@host` still binds.
"""
    token = subject(issue)
    if not token:
        return None
    owner = principal(issue.get("assignee"))
    reviewers = {principal(issue.get("reviewer"))} - {"", owner}
    result = None
    for c in issue.get("comments") or []:
        body = c.get("body") or ""
        request = re.fullmatch(r"\[tt-review " + re.escape(token) + r"\] reviewer=(\S+)",
                               body.splitlines()[0] if body else "")
        if c.get("author") in ("probe", "tt-server") and request:
            if principal(request[1]) != owner:
                reviewers.add(principal(request[1]))
        author = principal(c.get("author"))
        lines = body.strip().splitlines()
        if len(lines) < 2 or lines[1].strip() != token or author not in reviewers:
            continue
        # 71NK(M568PHFZ-71NK) — 판정어 인식은 공유 파서와 동일(같은 줄 사유·
        # 대소문자 무시). 둘째 줄 정확 일치(리뷰 신원 바인딩)는 기존 규약 유지.
        if _shared_first_line_verdict(lines[0]):
            result = _shared_first_line_verdict(lines[0])
    return result
