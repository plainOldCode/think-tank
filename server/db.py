import sqlite3
import time
import os
from datetime import datetime
import secrets
import json
import threading

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32

STATES = {"backlog", "todo", "in_progress", "review", "blocked", "done", "cancelled"}
TRANSITIONS = {
    "backlog": {"todo", "cancelled"},
    "todo": {"in_progress", "blocked", "cancelled", "backlog"},
    "in_progress": {"todo", "blocked", "done", "review"},
    "review": {"todo", "blocked", "done", "cancelled"},  # done-게이트 강등 (M3BZV172-9F0S A)
    "blocked": {"todo", "in_progress", "cancelled"},
    "done": {"todo"},
    "cancelled": {"todo"},
}
# blocked 사족 (TT M3BZS1FS-5722 ①): waiting_for 종류와 책임 액터.
# 미입력 시 기존 동작 그대로(빈 값) — backwards-compatible migration.
WAITING_FOR = {"dependency", "human", "gate", "external"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS issues (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'todo',
  priority INTEGER,
  labels TEXT NOT NULL DEFAULT '',
  assignee TEXT NOT NULL DEFAULT '',
  parent_id TEXT REFERENCES issues(id),
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  started_at TEXT,
  completed_at TEXT,
  archived INTEGER NOT NULL DEFAULT 0,
  lease_by TEXT NOT NULL DEFAULT '',
  lease_expires TEXT,
  heartbeat_at TEXT,
  waiting_for TEXT NOT NULL DEFAULT '',
  waiting_actor TEXT NOT NULL DEFAULT '',
  blocked_detail TEXT NOT NULL DEFAULT '',
  blocked_question TEXT NOT NULL DEFAULT '',
  blocked_options TEXT NOT NULL DEFAULT '',
  blocked_default TEXT NOT NULL DEFAULT '',
  brief_scope TEXT NOT NULL DEFAULT '',
  brief_verify TEXT NOT NULL DEFAULT '',
  brief_forbidden TEXT NOT NULL DEFAULT '',
  brief_timebox TEXT NOT NULL DEFAULT '',
  verified INTEGER NOT NULL DEFAULT 0,
  verified_at TEXT,
  verified_evidence TEXT NOT NULL DEFAULT '',
  blocked_notified_at TEXT,
  work_contract TEXT NOT NULL DEFAULT '',
  execution_attempt INTEGER NOT NULL DEFAULT 0,
  evidence_after_comment_id INTEGER NOT NULL DEFAULT 0,
  verification_status TEXT NOT NULL DEFAULT 'unverified',
  completion_report TEXT NOT NULL DEFAULT '',
  reviewer TEXT
);
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_id TEXT NOT NULL,
  author TEXT NOT NULL,
  body TEXT NOT NULL,
  ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_issues_state ON issues(state);
CREATE INDEX IF NOT EXISTS idx_issues_parent ON issues(parent_id);
CREATE TABLE IF NOT EXISTS agents (
  name TEXT PRIMARY KEY,
  base_url TEXT,
  secret TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  last_ok TEXT,
  last_err TEXT,
  release_hook INTEGER NOT NULL DEFAULT 0,
  model TEXT,
  reasoning TEXT,
  tier TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  thread_id TEXT,
  author TEXT NOT NULL,
  body TEXT NOT NULL,
  mentions TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_reads (
  message_id TEXT NOT NULL,
  agent TEXT NOT NULL,
  ts TEXT NOT NULL,
  PRIMARY KEY (message_id, agent)
);
CREATE TABLE IF NOT EXISTS dispatches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_id TEXT NOT NULL,
  agent TEXT NOT NULL,
  author TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL,
  context TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  ts TEXT NOT NULL,
  run_state TEXT NOT NULL DEFAULT '',
  machine TEXT NOT NULL DEFAULT '',
  session TEXT NOT NULL DEFAULT '',
  started_at TEXT,
  last_progress_at TEXT,
  last_tail TEXT NOT NULL DEFAULT '',
  ended_at TEXT,
  model TEXT NOT NULL DEFAULT '',
  idem_key TEXT,
  delivery_lease TEXT,
  fail_count INTEGER NOT NULL DEFAULT 0,
  last_fail_at TEXT,
  retry_after TEXT,
  busy_holds INTEGER NOT NULL DEFAULT 0,
  issue_state TEXT,
  issue_rev INTEGER
);
CREATE TABLE IF NOT EXISTS events (
  -- 변경 이벤트 outbox (TT 개선#2): 단조 seq, 변경과 같은 트랜잭션에서 기록 —
  -- 소비자는 after_seq 커서로 재접속 시 유실 없이 이어받는다.
  -- notified: 웹훅 전달 추적(리뷰 R4a) — 저장은 트랜잭션 안, 전달은 커밋 후 워커.
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  entity TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  ts TEXT NOT NULL,
  notified INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS dispatch_reports (
  -- 종료 보고 접수 이력 (R10): (dispatch, session) 유니크 — 응답 유실 재시도
  -- 멱등 + 끼어든 세션 재시도에서도 동일 보고 재접수 방지
  dispatch_id INTEGER NOT NULL,
  session TEXT NOT NULL,
  ts TEXT NOT NULL,
  PRIMARY KEY (dispatch_id, session)
);

CREATE TABLE IF NOT EXISTS settings (
  -- 런타임 설정(XV84): 서버 재배포 없이 웹·API에서 편집. 코드 상수는 부팅 기본값.
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  updated_by TEXT NOT NULL DEFAULT ''
);
"""


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def future(hours):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() + hours * 3600))


def new_id():
    ms = int(time.time() * 1000)
    chars = []
    for _ in range(8):
        chars.append(ALPHABET[ms & 31])
        ms >>= 5
    chars.reverse()
    return "".join(chars) + "-" + "".join(ALPHABET[secrets.randbelow(32)] for _ in range(4))


# JZVB: 테이블 준비는 쓰기 잠금을 기다릴 수 있으므로 DB 파일마다 한 번만 한다. 준비를 마친 때의
# 파일(장치·inode)과 테이블 정의를 기억하고, 하나라도 다르면(지움·교체·덮어쓰기) 다시 준비한다.
_prepared = {}
_prepare_lock = threading.Lock()


def _fingerprint(con, path):
    """준비된 DB인지 가릴 값. 읽기만 하므로 다른 연결이 쓰는 중에도 기다리지 않는다."""
    try:
        st = os.stat(path)
    except OSError:  # :memory: 등 파일이 아닌 DB는 기억하지 않는다
        return None
    return (st.st_dev, st.st_ino, con.execute("PRAGMA journal_mode").fetchone()[0],
            con.execute("SELECT group_concat(type || name || coalesce(sql, '')) FROM sqlite_master").fetchone()[0])


def _is_prepared(con, path):
    fp = _fingerprint(con, path)
    return fp is not None and _prepared.get(path) == fp


def connect(path):
    path = os.fspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True) if os.path.dirname(path) else None
    con = sqlite3.connect(path)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        if not _is_prepared(con, path):
            with _prepare_lock:
                if not _is_prepared(con, path):  # 기다리는 동안 다른 스레드가 마쳤을 수 있다
                    _prepared.pop(path, None)
                    if _prepare(con):
                        _prepared[path] = _fingerprint(con, path)
    except BaseException:
        con.close()
        raise
    return con


def _add_column(con, table, col):
    """없는 열을 더한다. 잠금 등으로 더하지 못했으면 False — 다음 연결이 다시 시도한다."""
    try:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    except sqlite3.OperationalError as e:
        return "duplicate column name" in str(e)
    return True


def _backfill_claim_count(con):
    _row = con.execute("SELECT MIN(ts) FROM events").fetchone()
    _first = _row[0] if _row else None
    if not _first:
        con.execute("UPDATE issues SET claim_count=execution_attempt")
        return
    _claims = {}
    for _eid, _payload in con.execute(
            "SELECT entity_id, payload FROM events WHERE kind='issue.updated' AND entity='issue'").fetchall():
        try:
            _p = json.loads(_payload)
        except (ValueError, TypeError):
            continue
        _f = _p.get("fields") or []
        if _p.get("via") == "pull" or (_p.get("state") == "in_progress"
                                       and "lease_by" in _f and "started_at" in _f):
            _claims[_eid] = _claims.get(_eid, 0) + 1
    for _eid, _n in _claims.items():
        con.execute("UPDATE issues SET claim_count=? WHERE id=? AND created_at>=?", (_n, _eid, _first))
    con.execute("UPDATE issues SET claim_count=execution_attempt WHERE created_at<?", (_first,))


def _prepare(con):
    """테이블·열·색인·백필을 최신으로 맞춘다. 모두 마쳤으면 True."""
    ok = True
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    from stalls import SCHEMA as STALL_SCHEMA  # DKSH 정체 기록 — 지연 import(순환 회피)
    con.executescript(STALL_SCHEMA)
    # N5NX 리뷰 16739: 수신 실패 시각(재전송 간격 판정)
    ok &= _add_column(con, "stalls", "notify_tried_at TEXT")
    # N5NX 리뷰 16764: notify 선점 시각 — 전송 직전 종료로 버려진 선점 판별
    ok &= _add_column(con, "events", "claimed_at TEXT")
    from approval import SCHEMA as APPROVAL_SCHEMA  # P34D 사람 승인 시도 기록
    con.executescript(APPROVAL_SCHEMA)
    from decisions import DDL as DECISION_SCHEMA  # DSZA 작업 중 선택
    con.executescript(DECISION_SCHEMA)
    for col in ("acceptance TEXT NOT NULL DEFAULT ''",  # TT 개선#3a: 완료 기준
                "archived INTEGER NOT NULL DEFAULT 0",
                "lease_by TEXT NOT NULL DEFAULT ''",
                "lease_expires TEXT",
                "heartbeat_at TEXT",
                "waiting_for TEXT NOT NULL DEFAULT ''",
                "waiting_actor TEXT NOT NULL DEFAULT ''",
                "blocked_detail TEXT NOT NULL DEFAULT ''",
                # done≠verified 게이트 + blocked(human) 알림 (TT M3BZV172-9F0S)
                "verified INTEGER NOT NULL DEFAULT 0",
                "verified_at TEXT",
                "verified_evidence TEXT NOT NULL DEFAULT ''",
                "blocked_notified_at TEXT",
                "work_contract TEXT NOT NULL DEFAULT ''",
                "execution_attempt INTEGER NOT NULL DEFAULT 0",
                "evidence_after_comment_id INTEGER NOT NULL DEFAULT 0",
                "verification_status TEXT NOT NULL DEFAULT 'unverified'",
                "completion_report TEXT NOT NULL DEFAULT ''",
                "submission_revision INTEGER NOT NULL DEFAULT 0",
                "delivery_receipt TEXT NOT NULL DEFAULT ''",
                # HDPB(M5283MWX-HDPB): blocked 전이 필수 게이트 필드 — 질문·선택지(JSON 배열)·기본값
                "blocked_question TEXT NOT NULL DEFAULT ''",
                "blocked_options TEXT NOT NULL DEFAULT ''",
                "blocked_default TEXT NOT NULL DEFAULT ''",
                # P8MN(M5283KGX-P8MN): brief 필드 — SCOPE·VERIFY·FORBIDDEN·TIMEBOX
                "brief_scope TEXT NOT NULL DEFAULT ''",
                # RPXH(M53PBDWJ-RPXH): 369Y 후속 — 반려 3회+ 카드의 premise 재검토 상태.
                # probe가 설정, 검증 종결·새 수령에서 소거. 상태 표시+라우팅용(내용 강제 아님).
                "premise_rework INTEGER NOT NULL DEFAULT 0",
                "brief_verify TEXT NOT NULL DEFAULT ''",
                "brief_forbidden TEXT NOT NULL DEFAULT ''",
                "brief_timebox TEXT NOT NULL DEFAULT ''",
                # SRM1: 지연 표기 — todo 진입 시각(기존 todo 행은 created_at 백필)
                "todo_since TEXT",
                # M42KC1XR-2DD1: 리뷰어 점유 — review 카드에서 판정자 표기(assignee는 작업자 유지)
                "reviewer TEXT",
                # VQK1(M4TZ78S8) B안: 승인 경로 필드화 — probe 독립검증 종료 구분.
                # 회차 스코프(done 이탈 시 소거), 소급 0(기존 done은 '' 유지).
                "approval_path TEXT NOT NULL DEFAULT ''",
                # TT 개선#3d: 자기발의 원 발의자 — assignee는 가변이라 WIP 산정에 못 씀
                "nominee TEXT NOT NULL DEFAULT ''"):
        ok &= _add_column(con, "issues", col)
    # M5BNMHB7-RBQE: 예산 축을 claim 횟수로 — execution_attempt는 회차 ID로 남긴다.
    # 신설 1회만 백필(재기동마다 덮지 않음): events 시대 카드는 claim 이벤트 수
    # (pull은 via=pull 이벤트, claim은 issue.updated fields에 lease_by·started_at 동시 포함),
    # events 이전 생성 카드는 execution_attempt(보수적 — 현행 동작 보존).
    _cols = {r[1] for r in con.execute("PRAGMA table_info(issues)").fetchall()}
    if "claim_count" not in _cols:
        try:  # 열과 백필을 한 번에 — 백필이 실패하면 열도 없던 일이 되어 다음 연결이 다시 한다(JZVB)
            con.execute("BEGIN IMMEDIATE")
            # 잠금을 얻는 사이 다른 프로세스가 더했을 수 있다(CI test_api 실측 2026-10-21)
            if "claim_count" not in {r[1] for r in con.execute("PRAGMA table_info(issues)")}:
                con.execute("ALTER TABLE issues ADD COLUMN claim_count INTEGER NOT NULL DEFAULT 0")
                _backfill_claim_count(con)
            con.commit()
        except sqlite3.OperationalError:
            con.rollback()
            ok = False
    # todo_since 백필 — 진입 시각 미상 기존 todo는 생성각으로(보수적 지연 판정, 사람 판단용)
    # todo로 들어가는 경로는 모두 todo_since를 적으므로 준비할 때만 한다. 채울 행이 없으면 쓰기
    # 잠금을 얻지 않는다(JZVB — 행이 없어도 UPDATE는 잠금을 기다린다).
    _null = "state='todo' AND todo_since IS NULL"
    try:
        if con.execute(f"SELECT 1 FROM issues WHERE {_null} LIMIT 1").fetchone():
            con.execute(f"UPDATE issues SET todo_since=created_at WHERE {_null}")
            con.commit()
    except sqlite3.OperationalError:
        ok = False
    for col in ("release_hook INTEGER NOT NULL DEFAULT 0",
                "notify_hook INTEGER NOT NULL DEFAULT 0",
                # RQRT(M4MGV3CM): 수신 계약 — hook|watcher|relay, watcher는 간격(분) 필수
                "receive_mode TEXT",
                "watcher_interval INTEGER",
                # M3B5JHGP: pending inbox 폴링 수신 주체 러너 — receive_mode=poll에 필수
                "runner_name TEXT",
                # M3ER6G3S-RZ20: 모델 메타데이터 — 선언(declaration)이지 실행 보장이 아님
                "model TEXT",
                # Z1HP(M4CKEJGX): 멘션 별칭 사전 — JSON 배열 문자열('' = 미선언)
                "aliases TEXT NOT NULL DEFAULT ''",
                "reasoning TEXT",
                "tier TEXT"):
        ok &= _add_column(con, "agents", col)
    for col in ("model TEXT NOT NULL DEFAULT ''",
                "idem_key TEXT",
                "attempt INTEGER",
                "delivery_lease TEXT",
                "report_session TEXT"):
        ok &= _add_column(con, "dispatches", col)
    # 동시 중복 POST의 원자적 승자 결정용 부분 유니크 인덱스(NULL 다수 허용).
    # 기존 행은 전부 NULL이라 인덱스 생성이 안전하다.
    try:
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_dispatches_idem "
                    "ON dispatches(idem_key) WHERE idem_key IS NOT NULL")
        con.commit()
    except sqlite3.OperationalError:
        ok = False
    # dispatch 실행 상태 투영 (TT M3EREF97-FXWQ): 기존 행은 '' = 비-tmux·러너 미수신.
    # status(웹훅 전달 상태)와 층위가 다르다 — 진행 상태의 단일 소스는 러너(서버 재계산 금지).
    for col in ("fail_count INTEGER NOT NULL DEFAULT 0", "last_fail_at TEXT",
                "run_state TEXT NOT NULL DEFAULT ''",
                "machine TEXT NOT NULL DEFAULT ''",
                "session TEXT NOT NULL DEFAULT ''",
                "started_at TEXT",
                "last_progress_at TEXT",
                "last_tail TEXT NOT NULL DEFAULT ''",
                "ended_at TEXT",
                # P34D: 서버가 암구호를 확인해 발행한 승인 dispatch가 방출할 held dispatch id.
                # 일반 dispatch는 NULL — 러너는 이 값이 실린 승인만 held를 푼다.
                "approves_dispatch INTEGER",
                # 31RN: status='deferred'(수신기 사람 제어) 행의 재전달 가능 시각.
                "retry_after TEXT",
                # 31RN 리뷰 17262: 발령 당시 카드 상태 — 늦은 보류 응답의 유효성 판정용.
                "issue_state TEXT",
                # 31RN 리뷰 17268: 발령 당시 제출 개정(submission_revision) — 같은 회차 재제출 판정.
                "issue_rev INTEGER",
                # JWM2: 보류 재전달 중 수신기 busy로 다시 보류한 횟수(상한 BUSY_HOLD_MAX).
                "busy_holds INTEGER NOT NULL DEFAULT 0"):
        ok &= _add_column(con, "dispatches", col)
    # 알림 전달 추적 (리뷰 R4a): 이벤트 저장은 트랜잭션 안, 웹훅 전달은 커밋 후
    # 워커가 락 밖에서 수행 — notified=0만 미전달. 기존 행은 1(처리 완료 간주).
    ok &= _add_column(con, "events", "notified INTEGER NOT NULL DEFAULT 1")
    try:
        con.execute("CREATE INDEX IF NOT EXISTS idx_events_unnotified "
                    "ON events(seq) WHERE notified=0")
        con.commit()
    except sqlite3.OperationalError:
        ok = False
    return ok


DELAYED_AFTER_H = 24  # SRM1: todo 무수령 지연 기준


def _delayed(d):
    if d.get("state") != "todo" or not d.get("todo_since"):
        return False
    try:
        fmt = "%Y-%m-%dT%H:%M:%S%z"
        since = datetime.strptime(d["todo_since"], fmt)
        now = datetime.strptime(time.strftime(fmt), fmt)
        return (now - since).total_seconds() >= DELAYED_AFTER_H * 3600
    except ValueError:
        return False


def to_dict(row):
    d = dict(row)
    d["delayed"] = _delayed(d)
    d["labels"] = [s for s in d["labels"].split(",") if s]
    d["work_contract"] = json.loads(d["work_contract"]) if d.get("work_contract") else None
    d["completion_report"] = json.loads(d["completion_report"]) if d.get("completion_report") else None
    d["delivery_receipt"] = json.loads(d["delivery_receipt"]) if d.get("delivery_receipt") else None
    from review_subject import subject
    d["review_subject"] = subject(d)
    if d.get("verified") and d["verification_status"] == "unverified":
        d["verification_status"] = "legacy"
    return d


def comments_of(con, issue_id):
    rows = con.execute(
        "SELECT id, issue_id, author, body, ts FROM comments WHERE issue_id=? ORDER BY id",
        (issue_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def can_transition(from_state, to_state):
    return to_state in TRANSITIONS.get(from_state, set())
