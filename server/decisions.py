"""작업 중 선택(decision) 프로토콜 — QF89 §4.2 (M9FTYWWJ-DSZA), 서버 측.

에이전트가 작업 중 선택(권한 요청·질문·메뉴)에 걸리면 어댑터가 decision을 올린다.

등급(level):
- L0 자동: 정책 파일(TT_DECISION_POLICY, JSON {"rules":[{name, match(정규식), kind?, answer,
  level:"L0"|"L1"}]})의 L0 규칙이 일치하고 answer가 선택지 안이면 즉시 응답.
- L1 hermes: 정책이 L1로 지정한 질문 — notify_hook 에이전트(hermes)가 답할 수 있다.
- L2 사람: 그 밖의 모든 질문(기본), 그리고 파괴적·비가역 표현이 있는 질문은 정책과 무관하게
  L2. 사람 암구호(P34D approval)로만 답한다 — hermes 대리 응답 금지. 타임아웃 기본값으로
  진행하지 않는다(열린 채로 남고, 다른 카드는 계속).

전달: 응답은 에이전트 수신기(base_url)로 `x-tt-command: decision` {decision_id, answer, kind}.
어댑터가 형식대로 반영(메뉴=번호키, 권한=훅 응답)한 뒤 다음 훅으로 확인하고 applied를 보낸다.
예방: 같은 질문 지문(fingerprint)의 L2 응답이 최근 3회 모두 같으면 L0 규칙 후보로 제안.
"""
import hashlib
import json
import os
import re

DDL = """
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_id TEXT NOT NULL,
  dispatch_id INTEGER,
  agent TEXT NOT NULL,
  kind TEXT NOT NULL,
  question TEXT NOT NULL,
  options TEXT NOT NULL,
  recommended TEXT NOT NULL DEFAULT '',
  context TEXT NOT NULL DEFAULT '',
  level TEXT NOT NULL,
  level_reason TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL,
  status TEXT NOT NULL,
  answer TEXT,
  answered_by TEXT,
  answered_via TEXT,
  created_at TEXT NOT NULL,
  answered_at TEXT,
  applied_at TEXT,
  delivery TEXT,
  delivery_attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS decisions_issue ON decisions(issue_id);
CREATE INDEX IF NOT EXISTS decisions_status ON decisions(status);
"""

KINDS = ("permission", "question", "menu")
# 파괴적·비가역·비용 — 정책이 무엇이라 하든 L2(사람). 러너 파괴적 게이트와 같은 결.
DESTRUCTIVE = re.compile(
    r"rm\s+-[a-z]*r|rm\s+-[a-z]*f|\bdrop\s+(table|database)|\btruncate\b|force[- ]push|push\s+(-f|--force)"
    r"|reset\s+--hard|\bdelete\b|삭제|지우|초기화|운영|prod(uction)?\b|배포|deploy|마이그레이션|migrat"
    r"|결제|비용|과금|billing|되돌릴 수 없|irreversible|비가역", re.IGNORECASE)


# 대기 중 = 답이 없거나, 답했지만 어댑터 반영(applied) 전 — 전달 실패도 여기서 보인다(리뷰 16879)
PENDING = ("open", "answered")


def ensure(c):
    c.executescript(DDL)
    cols = {r[1] for r in c.execute("PRAGMA table_info(decisions)")}
    if "delivery" not in cols:
        c.execute("ALTER TABLE decisions ADD COLUMN delivery TEXT")
    if "delivery_attempts" not in cols:
        c.execute("ALTER TABLE decisions ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0")


def fingerprint(kind, question, options):
    """같은 질문 판별 — 숫자·공백 정규화(마운트 0개/1개 같은 값 차이는 같은 질문)."""
    norm = re.sub(r"\d+", "#", re.sub(r"\s+", " ", (question or "").strip().lower()))
    return hashlib.sha256(json.dumps([kind, norm, list(options)], ensure_ascii=False).encode()).hexdigest()[:16]


def load_policy():
    path = os.environ.get("TT_DECISION_POLICY") or os.path.expanduser("~/.config/tt/decision-policy.json")
    try:
        with open(path) as f:
            rules = json.load(f).get("rules") or []
    except (OSError, ValueError):
        return []
    out = []
    for r in rules:
        try:
            out.append({**r, "_re": re.compile(r["match"], re.IGNORECASE)})
        except (KeyError, re.error, TypeError):
            continue
    return out


def classify(kind, question, options, context=""):
    """(level, reason, auto_answer|None, rule_name|None)."""
    text = "%s\n%s\n%s" % (question, " / ".join(options), context or "")
    m = DESTRUCTIVE.search(text)
    if m:
        return "L2", "파괴적·비가역 표현(%r) — 정책과 무관하게 사람" % m.group(0), None, None
    for r in load_policy():
        if r.get("kind") and r["kind"] != kind:
            continue
        if not r["_re"].search(question or ""):
            continue
        lvl = r.get("level")
        if lvl == "L0" and r.get("answer") in options:
            return "L0", "정책 %s" % r.get("name"), r["answer"], r.get("name")
        if lvl == "L1":
            return "L1", "정책 %s(hermes)" % r.get("name"), None, r.get("name")
    return "L2", "정책 일치 없음 — 기본 사람", None, None


def to_dict(row):
    if row is None:
        return None
    d = dict(row)
    try:
        d["options"] = json.loads(d.get("options") or "[]")
    except ValueError:
        d["options"] = []
    return d


def render(d):
    lines = ["[decision %s] %s — %s (%s)" % (d["level"], d["issue_id"], d["agent"], d["kind"]),
             d["question"]]
    for i, o in enumerate(d["options"], 1):
        mark = " (권장)" if o == d.get("recommended") else ""
        lines.append("  %d. %s%s" % (i, o, mark))
    lines.append("응답: tt decide %s %s <선택지>%s" % (
        d["issue_id"], d["id"], " — 사람 암구호 필요(대리 응답 금지)" if d["level"] == "L2" else ""))
    lines.append("기본값으로 자동 진행하지 않는다 — 답이 올 때까지 이 작업만 대기.")
    return "\n".join(lines)


def rule_candidates(c, min_count=3):
    """같은 지문의 L2 사람 응답이 최근 min_count회 모두 같으면 L0 규칙 후보."""
    rows = c.execute("SELECT * FROM decisions WHERE level='L2' AND answered_via='human' "
                     "AND answer IS NOT NULL ORDER BY id DESC").fetchall()
    groups = {}
    for r in rows:
        groups.setdefault(r["fingerprint"], []).append(r)
    out = []
    for fp, rs in groups.items():
        recent = rs[:min_count]
        if len(recent) < min_count or len({r["answer"] for r in recent}) != 1:
            continue
        if DESTRUCTIVE.search(recent[0]["question"] + " " + recent[0]["options"]):
            continue   # 파괴적 질문은 규칙으로도 자동화하지 않는다
        q = recent[0]["question"]
        pattern = re.sub(r"\\\d\+", r"\\d+", re.escape(re.sub(r"\d+", "0", q)).replace("0", r"\d+"))
        out.append({"fingerprint": fp, "kind": recent[0]["kind"], "question": q,
                    "answer": recent[0]["answer"], "count": len(rs),
                    "decision_ids": [r["id"] for r in recent],
                    "suggested_rule": {"name": "auto-" + fp[:8], "match": pattern,
                                       "kind": recent[0]["kind"], "answer": recent[0]["answer"],
                                       "level": "L0"}})
    return out
