"""probe 공용 접근 계층 — TT API·gh CLI(TMXJ-S1 리프 모듈).

probe 내부 의존이 0인 최하위 모듈이다. 다른 probe 모듈은 이 쪽을 import한다 —
순환 방지 방향: http ← cards ← routing/markers ← decide/exec ← core."""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request


def _post_json(url, payload, timeout=5):
    """90Y9 — 외부 hook으로 JSON POST(fire-and-forget). 실패는 호출부에서 생략."""
    req = urllib.request.Request(url, method="POST",
                                 data=json.dumps(payload).encode(),
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def api(url, path, method="GET", body=None):
    req = urllib.request.Request(
        url.rstrip("/") + path, method=method,
        headers={"content-type": "application/json", "x-agent": os.getenv("TT_AGENT", "dispatchd")})
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(req, data=data, timeout=15) as r:
        raw = r.read().decode()
    return json.loads(raw) if raw else None


def get_version(url, iid):
    return api(url, f"/issues/{iid}").get("version")


GH = (shutil.which("gh")
      or next((p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh") if os.path.exists(p)), "gh"))


_TOKENS = {}          # 계정 → (토큰, 취득 시각) — 프로세스 메모리에만, 로그·파일 금지
_TOKEN_TTL_S = 600
_REPO_IN_API = re.compile(r"(?:^|/)repos/([\w.-]+/[\w.-]+)")


def _repo_of(args):
    """gh 인자에서 대상 저장소(owner/name) — --repo/-R 값, 없으면 api 경로의 repos/…"""
    for i, a in enumerate(args[:-1]):
        if a in ("--repo", "-R"):
            return args[i + 1]
    if args and args[0] == "api":
        for a in args[1:]:
            m = _REPO_IN_API.search(a)
            if m:
                return m.group(1)
    return None


def gh_account_for(repo):
    """TT_GH_ACCOUNTS='owner/name=계정,owner/*=계정,*=계정' — 가장 구체적인 패턴이 이긴다.
    미설정이거나 맞는 패턴이 없으면 None(= gh 활성 계정, 기존 동작)."""
    best = None
    for item in os.environ.get("TT_GH_ACCOUNTS", "").split(","):
        pat, _, user = item.strip().partition("=")
        pat, user = pat.strip(), user.strip()
        if not pat or not user:
            continue
        rank = None
        if repo and pat.lower() == repo.lower():
            rank = 3
        elif repo and pat.endswith("/*") and repo.lower().startswith(pat[:-1].lower()):
            rank = 2
        elif pat == "*":
            rank = 1
        if rank and (best is None or rank > best[0]):
            best = (rank, user)
    return best[1] if best else None


def _token(user):
    hit = _TOKENS.get(user)
    if hit and time.monotonic() - hit[1] < _TOKEN_TTL_S:
        return hit[0]
    r = subprocess.run([GH, "auth", "token", "-h", "github.com", "-u", user],
                       capture_output=True, text=True, timeout=30)
    tok = (r.stdout or "").strip()
    if r.returncode != 0 or not tok:
        raise RuntimeError(f"gh 계정 {user}의 토큰을 얻지 못함(gh auth login 필요)")
    _TOKENS[user] = (tok, time.monotonic())
    return tok


def _gh(args):
    """프로젝트별 gh 계정(2026-12-10): 저장소에 맞는 계정의 토큰을 GH_TOKEN으로 준다.
    전역 gh auth switch는 사람의 동시 gh 작업과 경합하므로 쓰지 않는다."""
    args = [str(a) for a in args]
    user = gh_account_for(_repo_of(args))
    env = {**os.environ, "GH_TOKEN": _token(user)} if user else None
    r = subprocess.run([GH, *args], capture_output=True, text=True, timeout=120, env=env)
    if r.returncode != 0:
        who = f" [as {user}]" if user else ""
        raise RuntimeError(f"gh {' '.join(args)}{who}: {r.stderr[:300]}")
    return r.stdout


def gh_json(*args):
    return json.loads(_gh(list(args)) or "null")


def gh_exec(*args):
    return _gh(list(args))
