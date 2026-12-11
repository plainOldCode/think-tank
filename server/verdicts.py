"""판정(verdict) 파싱의 단일 소스 (9WWK, M54X0Y56-9WWK) — 세 소비처가 같은 규칙을 쓴다.

- `/rejections/summary` (server/routers/issues.py)
- probe 판정·반려 감지 (server/probe/core.py)
- 리뷰어 보정 지표 (scripts/metrics_collect.py)

규칙(X7DG RC 확정, 71NK 완화): 첫 줄이 `review:` + 공백 + 판정어로 **시작**하고
판정어 뒤가 단어 경계(공백·구두점·줄끝)인 댓글만 판정이다(대소문자 무시 —
리뷰어가 같은 줄에 사유를 덧붙이거나 대문자로 써도 판독된다). 본문 중간의 인용·
에코·보강 메모는 판정이 아니다(첫 줄 한정 유지). 기계 author(runner 에코·
시스템·보드)도 판정이 아니다 — 30일 창에서 27%가 비판정으로 집계됐던 원인.
"""
import re

VERDICT_LINE = re.compile(r"review:\s*(approve|request-changes)\b", re.IGNORECASE)
# head-bound 판정 표기 'PR#<n>@<sha8>' — probe review_verdict와 동일 규격
PR_SHA_RE = re.compile(r"PR#(\d+)@([0-9a-fA-F]{8})")
MACHINE_AUTHOR = re.compile(r"^(probe|tt-server|tt-embedding-daemon|board)$|^runner@")

# 반려 버킷 (RPXH → 4EN8 재정렬). 첫 일치 버킷이 대표 — 순서는 실제 반려 원인 순서:
# 제출물 불일치·충돌·증거처럼 재제출만으로 고쳐지는 것을 먼저, 구현 결함을 뒤에. 키워드는
# 소문자 부분 문자열, "re:"로 시작하면 정규식. 'test' 맨 단어는 'pytest' 검증 기록에 걸려
# 분류를 망쳤다(4EN8: 60일 198건 중 140이 test) — 단어 경계 정규식으로만 잡는다.
REJECT_BUCKETS = {
    "head": ("re:head(_sha)?[^\\n]{0,60}(불일치|다르|다른|mismatch|일치하지|어긋)",
             "re:(불일치|다른)[^\\n]{0,20}head", "제출물 불일치", "보고 재제출", "재제출을 요구"),
    "conflict": ("conflicting", "충돌", "re:\\bconflict", "rebase 필요", "병합 불가"),
    "access": ("위치 불명", "접근 불가", "체크아웃을 찾", "찾지 못"),
    "evidence": ("증거", "evidence", "exit_code", "red 기록", "red 로그", "실행 기록",
                 "재현되지 않", "로그 없"),
    "acceptance": ("완료 기준", "acceptance", "할 일", "미충족", "범위 밖", "요구사항"),
    "security": ("보안", "security", "secret", "인증", "auth", "권한", "노출", "우회"),
    "migration": ("마이그레이션", "migration", "컬럼", "column"),
    "contract": ("계약", "contract", "스키마", "schema", "api.md", "패리티",
                 "문서", "docs", "패러티"),
    "test": ("테스트", "re:\\btests?\\b", "회귀", "커버리지", "coverage", "시험"),
    "correctness": ("경합", "race", "중복", "버그", "bug", "누락", "오류", "예외", "잘못"),
    "style": ("스타일", "style", "네이밍", "naming", "컨벤션", "lint", "포맷"),
}
# 명시 사유 줄의 별칭(리뷰 지시문이 '사유: <분류,...>' 셋째 줄을 요구한다)
REASON_ALIASES = {
    "제출물": "head", "헤드": "head", "충돌": "conflict", "접근": "access", "위치": "access",
    "증거": "evidence", "완료기준": "acceptance", "완료 기준": "acceptance", "기준": "acceptance",
    "보안": "security", "마이그레이션": "migration", "계약": "contract", "문서": "contract",
    "docs": "contract", "테스트": "test", "정확성": "correctness", "결함": "correctness",
    "버그": "correctness", "스타일": "style", "기타": "other", "other": "general",
}
REASON_LINE = re.compile(r"^\s*사유\s*[:：]\s*(.+)$", re.MULTILINE)
# 검증·한계 절 — 리뷰어가 한 일을 적는 부분이라 반려 원인 분류에서 뺀다
_EVIDENCE_SECTION = re.compile(
    r"^\s*(?:#{1,6}\s*|\*\*|__)?\s*[\[(]?\s*(독립 검증|검증한 것|검증 한계|검증 내용|검증\s*:|검증\s*(?:\*\*)?\s*$|"
    r"한계|증거 위치|증거:|verification|limitations|evidence location)", re.IGNORECASE | re.MULTILINE)


def _match(kw, text):
    if kw.startswith("re:"):
        return re.search(kw[3:], text) is not None
    return kw in text


_CONFIRM = re.compile(r"(일치|같다|같음|통과|양호|확인했|이상 없)")
_NEGATED = re.compile(r"(불일치|일치하지|다르|다른|않|실패|없|미충족|누락|failed)")


def _blocking_text(body):
    """판정 헤더 2줄과 검증·한계 절, 확인 문장(부정 없는 '일치·통과')을 뺀 본문 — 반려 원인 부분."""
    lines = (body or "").strip().splitlines()
    if lines and VERDICT_LINE.match(lines[0].strip()):
        lines = lines[1:]
        if lines and lines[0].strip().startswith(("TT#", "PR#")):
            lines = lines[1:]
    text = "\n".join(lines)
    m = _EVIDENCE_SECTION.search(text)
    text = text[:m.start()] if m and m.start() > 0 else text
    return "\n".join(l for l in text.splitlines()
                     if not (_CONFIRM.search(l) and not _NEGATED.search(l)))


def _explicit_labels(body):
    m = REASON_LINE.search(body or "")
    if not m:
        return None
    out = []
    # 구분자(쉼표 등)로 나눈 뒤 공백 토큰은 가장 긴 다중 단어 별칭부터 맞춘다 —
    # "완료 기준"이 "완료"+"기준"으로 쪼개져 general이 섞이지 않게(리뷰 17016)
    longest = max(len(k.split()) for k in REASON_ALIASES)
    for seg in re.split(r"[,·/|;]+", m.group(1).strip()):
        words = seg.lower().split()
        i = 0
        while i < len(words):
            for n in range(min(longest, len(words) - i), 0, -1):
                t = " ".join(words[i:i + n])
                if n == 1 or t in REASON_ALIASES:
                    break
            i += n
            lab = REASON_ALIASES.get(t, t)
            lab = lab if lab in REJECT_BUCKETS else "general"
            if lab not in out:
                out.append(lab)
    return out or None


def rejection_labels(body):
    """반려 본문 → 분류 목록(다중). 명시 '사유:' 줄 우선, 없으면 차단 본문 키워드."""
    explicit = _explicit_labels(body)
    if explicit:
        return explicit
    text = _blocking_text(body).lower()
    labs = [b for b, kws in REJECT_BUCKETS.items() if any(_match(k.lower() if not k.startswith("re:") else k, text) for k in kws)]
    return labs or ["general"]


def has_explicit_reason(body):
    return _explicit_labels(body) is not None


def first_line_verdict(body):
    """본문만으로 판정 판독 — author를 모를 때(probe review_verdict 등)."""
    lines = (body or "").strip().splitlines()
    if not lines:
        return None
    m = VERDICT_LINE.match(lines[0].strip())
    return m.group(1).lower() if m else None


def is_machine_author(author):
    return bool(author) and bool(MACHINE_AUTHOR.match(author.strip().lower()))


def verdict_of(author, body):
    """author+본문 판정 — 기계 author는 None(집계 제외)."""
    if is_machine_author(author):
        return None
    return first_line_verdict(body)


def classify_rejection(body):
    """반려 판정 본문 → 대표 버킷 하나(rejection_labels의 첫 값)."""
    return rejection_labels(body)[0]

