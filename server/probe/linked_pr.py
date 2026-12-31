"""자동 연결된 카드(보고에 delivery 없음)의 PR 관측 기록 — MB4S5SAC-0420.

자동 연결 카드의 review_subject에는 PR head가 들어 있지 않다. 그래서 승인만 보고는 어느
커밋을 승인했는지 알 수 없다. 여러 카드가 묶인 PR에서는 제출 뒤 관측한 PR·head가 한 번도
바뀌지 않았을 때만 그 승인을 현재 head의 승인으로 본다. 기록은 프로세스 메모리에 둔다.
probe가 다시 시작돼 리뷰가 시작된 뒤를 처음 보면 확인할 수 없으므로 묶음 병합을 보류한다.

병합 직전에는 자동 연결 카드에 PR을 코멘트로 남긴다. 병합된 PR은 열린 PR 목록에서
사라지므로, 다음 사이클이나 재시작 뒤에도 이 기록으로 병합 영수증을 찾는다."""
from datetime import datetime
import json
import time

from review_subject import subject
from .cards import pr_card_id, title_card_ids

STARTED = int(time.time())  # 코멘트 ts는 초 단위
_SEEN = {}  # subject → {"targets": {(repo, number, head)|None}, "bundle": spec|None}


def _review_started(issue):
    """이 제출물의 리뷰 기록(점유·발령·판정)이 처음 남은 시각. 없으면 None."""
    token = subject(issue)
    for c in issue.get("comments") or []:
        body = c.get("body") or ""
        if body.startswith(f"[tt-review {token}]") or token in body.splitlines()[1:2]:
            try:
                return datetime.fromisoformat(c["ts"]).timestamp()
            except (KeyError, TypeError, ValueError):
                return 0
    return None


def merge_key(issue):
    return f"[tt-bundle-merge {subject(issue)}]"


def _bound(seen):
    """제출 뒤 관측한 PR·head가 하나뿐이다."""
    return len(seen["targets"]) == 1 and None not in seen["targets"]


def _remembered(issue, seen):
    """묶음 PR로 연결됐던 기록 — 병합 직전 코멘트, 없으면 메모리(승인 커밋이 확실할 때만)."""
    key = merge_key(issue)
    for c in reversed(issue.get("comments") or []):
        if c.get("author") == "probe" and (c.get("body") or "").startswith(key):
            try:
                return json.loads(c["body"].splitlines()[1])
            except (IndexError, ValueError):
                break
    return seen["bundle"] if _bound(seen) else None


def _is_bundle(issues, pr, iid):
    ids = set(title_card_ids(pr.get("title"))) | {pr_card_id(pr)}
    for i in issues:
        d = (i.get("completion_report") or {}).get("delivery") or {}
        if (d.get("mode") == "pr" and d.get("number") == pr["number"]
                and (d.get("repo") or "").lower() == pr["repo"].lower()):
            ids.add(i["id"])
    return bool(ids - {iid, None})


def observe(snap, joiners):
    """자동 연결 대상(discovered_delivery)과 묶음 판정 재료(linked_cards)를 snap에 채운다."""
    issues = snap.get("issues") or []
    listed = "failed" not in set((snap.get("pr_observed") or {}).values())
    found, linked, live = {}, {}, set()
    for i in issues:
        token = subject(i)
        if i.get("state") != "review" or (i.get("completion_report") or {}).get("delivery"):
            continue
        live.add(token)
        seen = _SEEN.setdefault(token, {"targets": set(), "bundle": None}) if token \
            else {"targets": set(), "bundle": None}
        started = _review_started(i) if token else None
        if not seen["targets"] and started is not None and started < STARTED:
            seen["targets"].add(None)  # 리뷰가 시작된 뒤를 처음 봤다 — 그 사이를 알 수 없다
        cand = joiners.get(i["id"]) or []
        if len(cand) == 1 and cand[0].get("head_sha"):
            p = cand[0]
            spec = {"mode": "pr", "provider": "github", "repo": p["repo"],
                    "number": p["number"], "head_sha": p["head_sha"], "base": p.get("base") or ""}
            seen["targets"].add((p["repo"], p["number"], p["head_sha"]))
            seen["bundle"] = spec if _is_bundle(issues, p, i["id"]) else None
        else:
            spec = None if cand else _remembered(i, seen)
            if spec is None:
                if listed and started is not None:
                    seen["targets"].add(None)  # 리뷰 중에 연결된 PR이 없었다
                continue
        found[i["id"]] = spec
        linked[i["id"]] = {"delivery": spec, "bound": _bound(seen)}
    for token in set(_SEEN) - live:
        del _SEEN[token]
    snap["discovered_delivery"], snap["linked_cards"] = found, linked
