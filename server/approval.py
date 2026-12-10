"""P34D(M9FTYW6C-P34D) — 파괴적 게이트 사람 승인: 승인 암구호 판정.

러너의 held 런은 이전까지 첫 줄이 '승인'인 dispatch면 보낸 이를 보지 않고 풀렸다.
TT API에는 클라이언트 인증이 없고 author는 자기신고라, 에이전트(hermes 등)가
대리 승인할 수 있었다(TS-04·TS-12). 이제 승인은 사람만 아는 암구호로 판정한다.

- 서버(mini)는 암구호의 scrypt 해시만 파일로 보관한다(TT_APPROVAL_HASH_FILE).
  암구호 원문은 어디에도 저장하지 않는다 — `tt approve`가 화면 표시 없이 입력받는다.
- 판정 통과 시에만 서버가 승인 dispatch를 발행하고 payload에 human_approval을
  싣는다. 러너는 이 표식이 있는 승인만 held를 방출한다.
- 실패 시도는 approval_attempts에 기록하고, 창(TT_APPROVAL_LOCK_WINDOW_MIN) 안
  실패가 TT_APPROVAL_MAX_FAILS 이상이면 잠근다(반복 대입 차단).

한계: TT 경로의 대리 승인만 막는다. mini 셸로 해시 파일·DB를 고치거나, 러너
기기에서 장부·tmux를 직접 조작하는 우회는 이 판정 밖이다.
"""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

SCHEME = "scrypt"
N, R, P = 2 ** 14, 8, 1
MIN_LEN = 8


def hash_file():
    return os.path.expanduser(os.environ.get("TT_APPROVAL_HASH_FILE",
                                             "~/.config/tt/approval-passphrase.hash"))


def max_fails():
    try:
        return max(1, int(os.environ.get("TT_APPROVAL_MAX_FAILS", "5")))
    except ValueError:
        return 5


def lock_window_min():
    try:
        return max(1, int(os.environ.get("TT_APPROVAL_LOCK_WINDOW_MIN", "15")))
    except ValueError:
        return 15


def make_hash(passphrase, salt=None):
    if len(passphrase or "") < MIN_LEN:
        raise ValueError(f"암구호는 {MIN_LEN}자 이상")
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"{SCHEME}${N}${R}${P}${salt.hex()}${dk.hex()}"


def load_hash():
    """저장된 해시 문자열. 파일이 없거나 비면 None(승인 경로 비활성)."""
    try:
        with open(hash_file()) as f:
            s = f.read().strip()
    except OSError:
        return None
    return s or None


def verify(passphrase, stored):
    try:
        scheme, n, r, p, salt_hex, dk_hex = stored.split("$")
        if scheme != SCHEME:
            return False
        dk = hashlib.scrypt((passphrase or "").encode("utf-8"), salt=bytes.fromhex(salt_hex),
                            n=int(n), r=int(r), p=int(p), dklen=len(dk_hex) // 2)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), dk_hex)


def write_hash(passphrase, path=None):
    """새 해시를 먼저 만들고(검증 실패 시 기존 파일 무변경) 같은 디렉터리의 0600 임시
    파일에 쓴 뒤 원자적으로 교체한다 — 실패한 변경이 승인 경로를 미설정(503)으로
    만들지 않는다(리뷰 16736)."""
    path = path or hash_file()
    line = make_hash(passphrase) + "\n"          # ValueError면 여기서 끝 — 파일 무변경
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, ".%s.tmp-%d" % (os.path.basename(path), os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


SCHEMA = """
CREATE TABLE IF NOT EXISTS approval_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  ok INTEGER NOT NULL,
  issue_id TEXT NOT NULL,
  dispatch_id INTEGER NOT NULL,
  author TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT ''
);
"""


def _utc(ts=None):
    return (ts or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S+0000")


def recent_fails(c, now=None):
    """잠금 창 안의 실패 수. 마지막 성공 이후 실패만 센다."""
    now = now or datetime.now(timezone.utc)
    since = _utc(now - timedelta(minutes=lock_window_min()))
    last_ok = c.execute("SELECT MAX(id) FROM approval_attempts WHERE ok=1").fetchone()[0] or 0
    return c.execute("SELECT COUNT(*) FROM approval_attempts WHERE ok=0 AND ts>=? AND id>?",
                     (since, last_ok)).fetchone()[0]


def record(c, ok, issue_id, dispatch_id, author, reason=""):
    c.execute("INSERT INTO approval_attempts (ts, ok, issue_id, dispatch_id, author, reason) "
              "VALUES (?,?,?,?,?,?)", (_utc(), 1 if ok else 0, issue_id, dispatch_id,
                                       author or "", reason))
