#!/usr/bin/env python3
"""TT 제출 전 사전 체크 (M9FTYX4K-4EN8) — 반려 단골 원인을 제출 전에 잡는다.

  python3 tt-precheck.py --report report.json [--repo DIR] [--base-ref REF]

서버가 /tt-precheck.py로 제공하고 `tt precheck`·`tt submit --report`가 내려받아 실행한다
(표준 라이브러리만, 어떤 저장소에서도 동작). 실패 항목이 있으면 exit 1, 경고만이면 0.

검사(실패) — 서버가 하지 않는 것만. 보고 형식·필수 필드는 서버가 검증하므로 경고만 한다.
- result=passed인데 exit_code≠0 실행, 또는 exit 0인데 출력이 실패를 말하는 실행
  (N5NX 사고: 실패 실행을 exit 0으로 기재).
- git 검사는 PR 제출(delivery.mode=pr 또는 --head)에만: head_sha = 현재 HEAD, 커밋 안 된 변경 없음.
- base와 병합 충돌 없음(git merge-tree, base는 --base-ref 또는 <remote>/<delivery.base>).
- server/static/api.md와 skills/tt/references/api.md가 둘 다 있으면 동일.
- 공유 변경 기록(TS-21): base 대비 docs/API.md Changelog 절에 줄 추가 → docs/changelog.d/ 조각으로.
"""
import argparse
import json
import os
import re
import subprocess
import sys

# 0이 아닌 실패 수, pytest의 대문자 FAILED 줄, 트레이스백만 — "0 failed"·"no failures"는 성공(리뷰 16837)
FAIL_WORDS = re.compile(r"(?<![\d.])[1-9]\d*\s+(failed|errors?)\b|\bFAILED\b|Traceback \(most recent")
CHANGELOG_HEAD = re.compile(r"^## Changelog\b", re.M)


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", repo, *args], text=True, capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(args), r.stderr.strip()[:200]))
    return r


def changelog_section(text):
    m = CHANGELOG_HEAD.search(text or "")
    if not m:
        return []
    rest = text[m.end():]
    n = re.search(r"^## ", rest, re.M)
    return [l for l in (rest[:n.start()] if n else rest).splitlines() if l.strip()]


def resolve_base(repo, base_ref, base_name):
    cands = [base_ref] if base_ref else []
    if base_name:
        remotes = git(repo, "remote", check=False).stdout.split()
        cands += ["%s/%s" % (r, base_name) for r in ("github", "origin", *remotes)] + [base_name]
    for c in cands:
        if c and git(repo, "rev-parse", "--verify", "--quiet", c + "^{commit}", check=False).returncode == 0:
            return c
    return None


def check(report_path, repo, base_ref, head_override=None, base_name=None):
    fails, warns = [], []
    try:
        with open(report_path) as f:
            rep = json.load(f)
        if not isinstance(rep, dict):
            raise ValueError("객체가 아님")
    except (OSError, ValueError) as e:
        return ["보고 파일을 읽을 수 없다: %s" % e], warns

    result = rep.get("result")
    if result not in ("passed", "failed", "partial", "blocked", "inconclusive"):
        warns.append("result 값이 없거나 알 수 없다: %r (서버가 판정)" % result)
    ev = ((rep.get("verification") or {}).get("evidence")) or []
    if not ev:
        warns.append("verification.evidence 비어 있음 — 실행 증거 없이 제출")
    for i, e in enumerate(ev):
        if not isinstance(e, dict) or not e.get("command") or not isinstance(e.get("exit_code"), int):
            warns.append("evidence[%d]: command와 정수 exit_code 권장 (서버가 판정)" % i)
            continue
        if result == "passed" and e["exit_code"] != 0:
            fails.append("evidence[%d] exit_code=%d인데 result=passed — 실패 실행은 별도 기재하고 "
                         "result를 맞추거나 다시 실행" % (i, e["exit_code"]))
        if e["exit_code"] == 0 and FAIL_WORDS.search(str(e.get("output_snippet") or "")):
            fails.append("evidence[%d] exit_code 0인데 출력이 실패를 말한다(%r) — failed 실행을 0으로 적지 말 것"
                         % (i, FAIL_WORDS.search(str(e.get("output_snippet"))).group(0)))
    if not ((rep.get("design") or {}).get("evidence")):
        warns.append("design.evidence(RED 기록) 비어 있음")

    d = dict(rep.get("delivery") or {})
    if head_override:                       # tt submit --pr … --head SHA (보고 밖 delivery)
        d.update(mode="pr", head_sha=head_override)
    if base_name:                           # tt submit … --base NAME
        d["base"] = base_name
    if d.get("mode") != "pr":
        return fails, warns                 # PR 제출이 아니면 작업 트리와 무관 — git 검사 생략
    if not repo or git(repo, "rev-parse", "--git-dir", check=False).returncode != 0:
        warns.append("git 저장소 밖 — head·충돌·사본 검사 생략")
        return fails, warns
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    sha = str(d.get("head_sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        fails.append("delivery.head_sha는 전체 SHA여야 한다: %r" % sha)
    elif sha != head:
        fails.append("보고 head_sha %s ≠ 현재 HEAD %s — 커밋·rebase 후 보고 head를 갱신" % (sha[:12], head[:12]))
    dirty = git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip()
    if dirty:
        fails.append("커밋되지 않은 변경이 있다 — 제출물에 빠진다:\n  " + dirty.replace("\n", "\n  "))

    base = resolve_base(repo, base_ref, d.get("base") or "main")
    if not base:
        warns.append("base ref를 찾지 못해 충돌·변경 기록 검사 생략(--base-ref)")
    else:
        mt = git(repo, "merge-tree", "--write-tree", "--name-only", base, "HEAD", check=False)
        if mt.returncode == 1:
            files = [l for l in mt.stdout.splitlines()[1:] if l and not l.startswith(("Auto-merging", "CONFLICT"))]
            fails.append("base(%s)와 병합 충돌: %s — rebase 후 재제출" % (base, ", ".join(sorted(set(files))) or "?"))
        elif mt.returncode not in (0, 1):
            warns.append("merge-tree 실패(git ≥ 2.38 필요): %s" % mt.stderr.strip()[:120])
        old = git(repo, "show", "%s:docs/API.md" % base, check=False)
        if old.returncode == 0 and os.path.exists(os.path.join(repo, "docs", "API.md")):
            with open(os.path.join(repo, "docs", "API.md")) as f:
                new_lines = changelog_section(f.read())
            prev = set(changelog_section(old.stdout))
            added = [l for l in new_lines if l not in prev and l.lstrip().startswith("- ")]  # 항목만(안내문 제외)
            if added:
                fails.append("docs/API.md Changelog 절에 %d줄 추가 — 공유 기록은 rebase마다 충돌한다(TS-21). "
                             "docs/changelog.d/<날짜>-<카드>.md 조각 파일로 옮길 것" % len(added))

    a = os.path.join(repo, "server", "static", "api.md")
    b = os.path.join(repo, "skills", "tt", "references", "api.md")
    if os.path.exists(a) and os.path.exists(b) and open(a, "rb").read() != open(b, "rb").read():
        fails.append("server/static/api.md와 skills/tt/references/api.md가 다르다 — 사본 동기화")
    return fails, warns


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", required=True)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base-ref", default=os.environ.get("TT_PRECHECK_BASE"))
    ap.add_argument("--head", help="보고 밖에서 준 PR head(tt submit --head)")
    ap.add_argument("--base", help="보고 밖에서 준 PR base 이름(tt submit --base)")
    a = ap.parse_args(argv)
    fails, warns = check(a.report, os.path.abspath(a.repo), a.base_ref, a.head, a.base)
    for w in warns:
        print("precheck 경고: " + w)
    for f in fails:
        print("precheck 실패: " + f)
    if fails:
        print("precheck: %d건 실패 — 고친 뒤 제출(건너뛰기: tt submit … --no-precheck)" % len(fails))
        return 1
    print("precheck 통과" + (" (경고 %d)" % len(warns) if warns else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
