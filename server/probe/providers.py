"""Optional hosting adapter. TT review does not depend on a provider response.

Adapters return normalized PR observations, not TT verdicts. Gitea/local work
can use TT alone (provider=none); a Gitea API adapter is outside Q614's scope.
"""
import os
import re


def _rollup_checks(rollup):
    """statusCheckRollup → gh pr checks --json name,state 동형 변환(M6KNSCP9-VTX7).

    CheckRun은 conclusion이, StatusContext는 state가 판정값이다. 진행 중은
    conclusion이 비어 PENDING이 된다. 체크 0개는 [] — 관측 실패(None)와 구별."""
    out = []
    for c in rollup or []:
        state = (c.get("conclusion") or c.get("state") or "PENDING").upper()
        out.append({"name": c.get("name") or c.get("context") or "",
                    "state": state if state in ("SUCCESS", "FAILURE", "PENDING",
                                                "SKIPPING", "EXPECTED") else "PENDING"})
    return out


def collect_github(repos, query):
    out = []
    observed = {}
    for repo in dict.fromkeys(repos):
            try:
                prs = query("pr", "list", "--repo", repo, "--state", "open",
                            "--json", "number,headRefName,headRefOid,baseRefName,"
                            "title,isDraft,labels,statusCheckRollup") or []
            except Exception:
                # T3YT(M58SPT6D-T3YT): 조회 실패를 조용히 누락하면 'PR 없음'과
                # 구분이 사라진다 — 관측 결과를 repo 단위로 기록해 판정이 구분하게 한다.
                observed[repo] = "failed"
                continue
            observed[repo] = "ok"
            for p in prs:
                try:
                    checks = query("pr", "checks", p["number"], "--repo", repo, "--json", "name,state")
                    checks = list(checks) if checks is not None else []
                except Exception:
                    # M6KNSCP9-VTX7: 체크 0개 PR은 gh pr checks가 exit 1 —
                    # 조회 실패가 아니라 rollup으로 보완 관측한다.
                    checks = _rollup_checks(p.get("statusCheckRollup")) \
                        if p.get("statusCheckRollup") is not None else None
                out.append({"number": p["number"], "repo": repo, "branch": p.get("headRefName", ""),
                            "title": p.get("title", ""), "head_sha": p.get("headRefOid", ""),
                            "base": p.get("baseRefName", ""),
                            "isDraft": bool(p.get("isDraft")),
                            "labels": [l.get("name", "") for l in p.get("labels") or []],
                            "checks": checks})
    return out, observed


ADAPTERS = {"github": collect_github}


def collect(repos, query):
    """(prs, observed) 반환 — observed: {repo: 'ok'|'failed'} (T3YT).

    provider none/local은 관측 자체가 없으므로 실패로 세지 않는다(빈 observed)."""
    provider = os.getenv("TT_PR_PROVIDER", "github").strip().lower()
    adapter = ADAPTERS.get(provider)
    if adapter is None:
        if provider not in ("none", "local", ""):
            print(f"[probe] PR provider {provider!r} unavailable; TT review remains active", flush=True)
        return [], {}
    return adapter(repos, query)


def observe_linked(issues, open_prs, query):
    """Read explicit GitHub URLs absent from open PRs; failures stay UNKNOWN."""
    if os.getenv("TT_PR_PROVIDER", "github").strip().lower() != "github":
        return {}
    known = {(p.get("repo"), p.get("number")) for p in open_prs}
    observations, cache = {}, {}
    for issue in issues:
        if issue.get("state") != "review":
            continue
        text = (issue.get("body") or "") + "\n" + "\n".join(
            c.get("body") or "" for c in issue.get("comments") or [])
        links = re.findall(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)\b", text)
        for repo, number in dict.fromkeys(links):
            key = (repo, int(number))
            if key in known:
                continue
            if key not in cache:
                try:
                    p = query("pr", "view", number, "--repo", repo,
                              "--json", "state,mergedAt,headRefOid") or {}
                    state = "MERGED" if p.get("mergedAt") else p.get("state", "UNKNOWN")
                except Exception:
                    state = "UNKNOWN"
                cache[key] = {"repo": repo, "number": int(number), "state": state}
            observations.setdefault(issue["id"], []).append(cache[key])
    return observations


def inspect_delivery(spec, query):
    """Observe the exact selected delivery target; errors are never local mode."""
    unknown = {**spec, "state": "UNKNOWN", "checks": None}
    if spec.get("provider") != "github" or os.getenv("TT_PR_PROVIDER", "github") != "github":
        return unknown
    try:
        info = query("pr", "view", spec["number"], "--repo", spec["repo"], "--json",
                     "state,title,headRefName,headRefOid,baseRefName,isDraft,mergedAt,mergeCommit,statusCheckRollup") or {}
        try:
            checks = query("pr", "checks", spec["number"], "--repo", spec["repo"],
                           "--json", "name,state")
        except Exception:
            # M6KNSCP9-VTX7: 체크 0개 PR은 gh pr checks가 exit 1(빈 목록이 아닌
            # 실패) — 이를 관측 불가로 치환하면 정당한 PR이 홀드된다. rollup으로 보완.
            if info.get("statusCheckRollup") is not None:
                checks = _rollup_checks(info["statusCheckRollup"])
            else:  # 이전 gh/mock 응답엔 rollup이 없다 — 기존 계약 유지(unknown)
                checks = None
        return {**spec, "state": "MERGED" if info.get("mergedAt") else info.get("state", "UNKNOWN"),
                "title": info.get("title"), "branch": info.get("headRefName"),
                "head_sha": info.get("headRefOid"), "base": info.get("baseRefName"),
                "isDraft": info.get("isDraft", True), "checks": checks,
                "merge_commit": (info.get("mergeCommit") or {}).get("oid"),
                "merged_at": info.get("mergedAt")}
    except Exception:
        return unknown


def merge_delivery(spec, run, head=None):
    """Provider's atomic head guard closes the query→push race; no force/admin.

    head(SRJY): patch-id 재사용으로 rebase된 PR을 병할 때 CAS할 실제 head —
    기본은 보고의 head_sha다.
    """
    if spec.get("provider") != "github" or os.getenv("TT_PR_PROVIDER", "github") != "github":
        raise ValueError("selected PR provider cannot merge automatically")
    return run("pr", "merge", spec["number"], "--repo", spec["repo"],
               "--squash", "--delete-branch", "--match-head-commit",
               head or spec["head_sha"])


def patch_id_of(repo, base, sha, query):
    """SRJY — (repo, base, sha) 비교 diff의 git patch-id. 실패 시 None(보류 유지).

    GitHub compare API의 .diff 미디어 타입으로 임의 커밋의 diff를 얻는다 —
    rebase로 PR head가 움직여도 이전 커밋의 diff는 repo에 남아 있다.
    """
    import subprocess
    try:
        diff = query("api", f"repos/{repo}/compare/{base}...{sha}",
                     "-H", "Accept: application/vnd.github.diff")
        if not diff or not diff.strip():
            return None
        out = subprocess.run(["git", "patch-id", "--stable"], input=diff,
                             capture_output=True, text=True, timeout=30)
        pid = (out.stdout or "").strip().split(" ")[0]
        return pid or None
    except Exception:
        return None
