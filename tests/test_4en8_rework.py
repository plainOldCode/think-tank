"""M9FTYX4K-4EN8 — 재작업률: 반려 사유 분류·제출 전 사전 체크·공유 변경 기록 충돌.

1) 반려 분류: 기존 분류는 첫 일치 키워드 하나라 거의 모든 리뷰의 검증 절('pytest …')에
   걸려 'test'로 몰렸다(운영 60일 198건 중 140). 명시 '사유:' 줄 우선, 없으면 검증·한계
   절을 뺀 차단 항목 본문만, 실제 반려 원인 순서(head·충돌·증거·완료 기준…)로 분류한다.
2) 사전 체크(tt precheck): 반려 단골(보고 head ≠ 실제 head, 커밋 안 된 변경, base 충돌,
   실패 실행을 exit 0으로 기재, api.md 사본 불일치, 공유 변경 기록 추가)을 제출 전에 잡는다.
3) 공유 변경 기록(TS-21): docs/API.md Changelog에 매 PR이 같은 위치에 덧붙여 거의 모든
   rebase가 충돌 — 새 기록은 docs/changelog.d/ 조각 파일로.
"""
import json
import os
import pathlib
import subprocess
import sys

import pytest

import verdicts
from conftest import mk

ROOT = pathlib.Path(__file__).resolve().parents[1]
PRECHECK = ROOT / "server" / "static" / "tt-precheck.py"
SUBJ = "TT#X-1@a1/" + "a" * 64


def _rc(*lines):
    return "\n".join(["review: request-changes", SUBJ, *lines])


# ── 1) 분류 ────────────────────────────────────────────────────────────────

def test_명시_사유_줄이_키워드보다_우선하고_다중_분류를_준다():
    body = _rc("사유: head, evidence", "테스트가 없다 — 회귀 커버 안 됨")
    assert verdicts.classify_rejection(body) == "head"
    assert verdicts.rejection_labels(body) == ["head", "evidence"]


def test_한글_별칭과_알_수_없는_값():
    assert verdicts.rejection_labels(_rc("사유: 완료기준·충돌")) == ["acceptance", "conflict"]
    assert verdicts.rejection_labels(_rc("사유: 무엇인가")) == ["general"]


def test_검증_절의_pytest는_분류에_쓰지_않는다():
    body = _rc("승인을 막는 항목:",
               "1. [P1 / 완료 기준] acceptance는 2주 운영 관측인데 보고가 관측 미시작을 인정한다.",
               "독립 검증:",
               "- python -m pytest -q tests/test_x.py → 13 passed",
               "검증 한계: 가짜 tmux 기반")
    assert verdicts.classify_rejection(body) == "acceptance"


@pytest.mark.parametrize("text,bucket", [
    ("보고 head_sha와 PR 실제 head가 다르다 — 재제출 필요", "head"),
    ("PR이 CONFLICTING — main 위로 rebase 필요", "conflict"),
    ("증거 블록이 실패한 실행을 exit_code 0으로 기재했다", "evidence"),
    ("수신 인증이 없다 — Bearer를 비교하지 않는다", "security"),
    ("동시 요청 두 건이 모두 주입되는 경합(race)이 있다", "correctness"),
    ("체크아웃 위치 불명 — 접근 불가", "access"),
])
def test_실제_반려_원인별_분류(text, bucket):
    assert verdicts.classify_rejection(_rc(text)) == bucket


def test_요약에_다중_분류_집계가_있다(client):
    iid = mk(client)["id"]
    for body in (_rc("사유: head, evidence"), _rc("보고 head_sha와 PR head 불일치"),
                 _rc("완료 기준 미충족", "독립 검증:", "- pytest 3 passed")):
        client.post(f"/issues/{iid}/comments", json={"author": "codex-r", "body": body})
    d = client.get("/rejections/summary", params={"days": 30}).json()
    assert {b["bucket"]: b["count"] for b in d["buckets"]} == {"head": 2, "acceptance": 1}
    labels = {x["label"]: x["count"] for x in d["labels"]}
    assert labels == {"head": 2, "evidence": 1, "acceptance": 1}
    assert d["explicit"] == 1 and d["total"] == 3


def test_리뷰_지시문이_사유_줄을_요구한다():
    import service
    from probe import tt_lifecycle
    msg = tt_lifecycle._review_dispatch_message({"issue": "X-1", "subject": SUBJ}, "codex-r")
    for text in (msg, service.REVIEW_CONTRACT["instructions"]):
        assert "사유:" in text
        for b in ("head", "conflict", "evidence", "acceptance"):
            assert b in text


# ── 2) 사전 체크 ────────────────────────────────────────────────────────────

def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.invalid")
    git(r, "config", "user.name", "t")
    (r / "docs").mkdir()
    (r / "docs" / "API.md").write_text("# API\n\n## Changelog (append-only)\n\n- 2026-01-01: a\n\n## Next\n")
    (r / "a.txt").write_text("base\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    git(r, "checkout", "-qb", "feat")
    (r / "a.txt").write_text("feat\n")
    git(r, "commit", "-qam", "feat")
    return r


def report(repo, **over):
    d = {"contract_version": "tt-tdd-v2.2:x", "attempt": 1, "method": "tdd", "result": "passed",
         "delivery": {"mode": "pr", "provider": "github", "repo": "o/r", "number": 1,
                      "head_sha": git(repo, "rev-parse", "HEAD"), "base": "main"},
         "design": {"criteria": "c", "verification": "v", "evidence": "RED: 1 failed"},
         "verification": {"commands": "pytest", "verification_level": "unit-test-verified",
                          "evidence": [{"command": "pytest -q", "exit_code": 0, "output_snippet": "3 passed"}]}}
    for k, v in over.items():
        d[k] = v
    p = repo.parent / "report.json"
    p.write_text(json.dumps(d))
    return p


def precheck(repo, rep, *extra):
    r = subprocess.run([sys.executable, "-I", str(PRECHECK), "--report", str(rep), "--repo", str(repo),
                        "--base-ref", "main", *extra], text=True, capture_output=True)
    return r.returncode, r.stdout + r.stderr


def test_정상_제출물은_통과(repo):
    rc, out = precheck(repo, report(repo))
    assert rc == 0, out
    assert "통과" in out


def test_보고_head가_현재_HEAD와_다르면_실패(repo):
    rep = report(repo)
    (repo / "a.txt").write_text("more\n")
    git(repo, "commit", "-qam", "more")
    rc, out = precheck(repo, rep)
    assert rc == 1 and "head" in out


def test_커밋되지_않은_변경이_있으면_실패(repo):
    (repo / "a.txt").write_text("dirty\n")
    rc, out = precheck(repo, report(repo))
    assert rc == 1 and "커밋" in out


def test_base와_충돌하면_실패(repo):
    git(repo, "checkout", "-q", "main")
    (repo / "a.txt").write_text("main changed\n")
    git(repo, "commit", "-qam", "main")
    git(repo, "checkout", "-q", "feat")
    rc, out = precheck(repo, report(repo))
    assert rc == 1 and "충돌" in out


def test_통과_보고에_실패_실행이_있으면_실패(repo):
    rep = report(repo, verification={"commands": "pytest", "evidence": [
        {"command": "pytest -q", "exit_code": 1, "output_snippet": "1 failed"}]})
    rc, out = precheck(repo, rep)
    assert rc == 1 and "exit_code" in out


def test_실패를_뜻하는_출력을_exit_0으로_적으면_실패(repo):
    rep = report(repo, verification={"commands": "pytest", "evidence": [
        {"command": "pytest -q", "exit_code": 0, "output_snippet": "2 failed, 10 passed"}]})
    rc, out = precheck(repo, rep)
    assert rc == 1 and "failed" in out


def test_api_md_사본이_다르면_실패(repo):
    for p in ("server/static/api.md", "skills/tt/references/api.md"):
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        (repo / p).write_text("same\n")
    (repo / "skills/tt/references/api.md").write_text("drift\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "mirror")
    rc, out = precheck(repo, report(repo))
    assert rc == 1 and "api.md" in out


def test_공유_변경_기록에_덧붙이면_실패하고_조각_파일을_안내한다(repo):
    p = repo / "docs" / "API.md"
    p.write_text(p.read_text().replace("- 2026-01-01: a\n", "- 2026-01-02: new\n- 2026-01-01: a\n"))
    git(repo, "commit", "-qam", "changelog")
    rc, out = precheck(repo, report(repo))
    assert rc == 1 and "changelog.d" in out


def test_새로_들어온_이미지는_막지_않고_경고한다(repo):
    """V0MZ — 앱용 이미지일 수 있어 경고만 한다. 옮기거나 고친 이미지, base에만 있거나 base가 지운 이미지는 새것이 아니다."""
    def put(*names, data):
        for n in names:
            (repo / n).parent.mkdir(parents=True, exist_ok=True)
            (repo / n).write_bytes(data + n.encode())
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "img")

    git(repo, "checkout", "-q", "main")
    put("old/move.png", "old/edit.png", "old/gone.png", data=b"\x89PNG old ")
    git(repo, "checkout", "-q", "feat")
    git(repo, "merge", "-q", "--no-edit", "main")
    git(repo, "checkout", "-q", "main")
    git(repo, "rm", "-q", "old/gone.png")
    put("main-only.png", data=b"\x89PNG main ")
    git(repo, "checkout", "-q", "feat")
    git(repo, "mv", "old/move.png", "old/moved.png")
    put("old/edit.png", data=b"\x89PNG edited ")
    (repo / "notes.png.md").write_text("그림 아님\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "not images")
    rc, out = precheck(repo, report(repo))
    assert rc == 0 and "이미지" not in out, out

    new = ["docs/화면 1.PNG", "web/.png", "web/a.jpeg", "web/b.jfif", "web/c.ico", "web/d.webp", "web/e.svg"]
    put(*new, data=b"new ")
    rc, out = precheck(repo, report(repo))
    assert rc == 0, out
    [line] = [l for l in out.splitlines() if "이미지" in l]
    assert line.startswith("precheck 경고: ") and "7개" in line and "PR에 첨부" in line
    assert [n for n in new if n not in line] == []
    assert "old/" not in line and "main-only" not in line


def test_보고_형식_오류는_실패(repo):
    p = repo.parent / "bad.json"
    p.write_text("{not json")
    rc, out = precheck(repo, p)
    assert rc == 1


def test_PR이_아닌_제출은_작업_트리를_검사하지_않는다(repo):
    (repo / "a.txt").write_text("dirty\n")
    rep = report(repo, delivery={"mode": "report"})
    rc, out = precheck(repo, rep)
    assert rc == 0, out


def test_서버가_precheck_스크립트를_제공한다(client):
    r = client.get("/tt-precheck.py")
    assert r.status_code == 200 and "def main" in r.text


def test_cli_submit은_precheck_실패면_제출하지_않는다(repo, tmp_path):
    rep = report(repo, verification={"commands": "pytest", "evidence": [
        {"command": "pytest -q", "exit_code": 1, "output_snippet": "1 failed"}]})
    env = {**os.environ, "TT_URL": "http://127.0.0.1:9", "TT_PRECHECK_SCRIPT": str(PRECHECK),
           "TT_PRECHECK_BASE": "main"}
    r = subprocess.run(["bash", str(ROOT / "cli" / "tt"), "submit", "X-1", "note", "--report", str(rep)],
                       cwd=repo, env=env, text=True, capture_output=True)
    assert r.returncode != 0
    assert "precheck" in (r.stdout + r.stderr)
    r = subprocess.run(["bash", str(ROOT / "cli" / "tt"), "precheck", "--report", str(rep)],
                       cwd=repo, env=env, text=True, capture_output=True)
    assert r.returncode == 1 and "exit_code" in r.stdout + r.stderr


# ── 3) 공유 변경 기록 ───────────────────────────────────────────────────────

def test_변경_기록_조각_디렉터리와_안내가_있다():
    d = ROOT / "docs" / "changelog.d"
    assert (d / "README.md").exists()
    assert "docs/changelog.d/" in (ROOT / "docs" / "API.md").read_text()
    frags = [p for p in d.glob("*.md") if p.name != "README.md"]
    assert any("4EN8" in p.read_text() for p in frags)


def test_head_일치_확인_문장은_head_반려가_아니다():
    body = _rc("리뷰 대상 PR #134 head a21047ff(보고 delivery.head_sha와 일치), base main.",
               "## 판정 근거", "1. [P1] 수신 인증이 없다 — Bearer를 비교하지 않는다")
    assert verdicts.classify_rejection(body) == "security"
    assert "head" not in verdicts.rejection_labels(body)


def test_변경_기록_절의_안내문_수정은_항목_추가가_아니다(repo):
    p = repo / "docs" / "API.md"
    p.write_text(p.read_text().replace("## Changelog (append-only)\n", "## Changelog (append-only)\n> frozen\n"))
    git(repo, "commit", "-qam", "note")
    rc, out = precheck(repo, report(repo))
    assert rc == 0, out


# ── 리뷰 16837 반영 ─────────────────────────────────────────────────────────

def test_Markdown_검증_제목도_절_경계다():
    body = _rc("동시 요청 두 건이 모두 주입되는 경합(race)이 있다",
               "## 검증", "- pytest -q tests/test_x.py → 3 passed")
    assert verdicts.rejection_labels(body) == ["correctness"]
    body = _rc("수신 인증이 없다", "**독립 검증**", "- tests 12 passed")
    assert verdicts.rejection_labels(body) == ["security"]


@pytest.mark.parametrize("snippet,ok", [
    ("12 passed, 0 failed", True),
    ("3 passed, 0 errors in 1.2s", True),
    ("All tests passed; no failures", True),
    ("2 failed, 10 passed", False),
    ("1 error in 0.3s", False),
    ("FAILED tests/test_x.py::test_y", False),
    ("Traceback (most recent call last):", False),
])
def test_성공_출력의_0_failed는_실패가_아니다(repo, snippet, ok):
    rep = report(repo, verification={"commands": "pytest", "evidence": [
        {"command": "pytest -q", "exit_code": 0, "output_snippet": snippet}]})
    rc, out = precheck(repo, rep)
    assert (rc == 0) is ok, out


def _develop_conflict(repo):
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-qb", "develop")
    (repo / "a.txt").write_text("develop changed\n")
    git(repo, "commit", "-qam", "develop")
    git(repo, "checkout", "-q", "feat")


def test_cli_precheck은_지정한_base로_충돌을_검사한다(repo):
    _develop_conflict(repo)
    rep = repo.parent / "r.json"
    rep.write_text(json.dumps({"result": "passed", "verification": {"evidence": [
        {"command": "pytest", "exit_code": 0, "output_snippet": "1 passed"}]}}))
    head = git(repo, "rev-parse", "HEAD")
    env = {**os.environ, "TT_URL": "http://127.0.0.1:9", "TT_PRECHECK_SCRIPT": str(PRECHECK)}
    env.pop("TT_PRECHECK_BASE", None)

    def tt(*a):
        return subprocess.run(["bash", str(ROOT / "cli" / "tt"), *a], cwd=repo, env=env,
                              text=True, capture_output=True)
    r = tt("precheck", "--report", str(rep), "--head", head, "--base", "develop")
    assert r.returncode == 1 and "develop" in r.stderr and "충돌" in r.stderr
    r = tt("precheck", "--report", str(rep), "--head", head, "--base", "main")
    assert r.returncode == 0, r.stderr
    r = tt("submit", "X-1", "--report", str(rep), "--pr", "o/r#1", "--head", head, "--base", "develop")
    assert r.returncode != 0 and "precheck 실패" in r.stderr


# ── 리뷰 17004 반영 ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("args", [["--report"], ["--head"], ["--base"],
                                  ["--report", "r.json", "--head"], ["--bogus"]])
def test_cli_precheck_옵션_값_누락은_즉시_사용법_오류(tmp_path, args):
    env = {**os.environ, "TT_URL": "http://127.0.0.1:9", "TT_PRECHECK_SCRIPT": str(PRECHECK)}
    r = subprocess.run(["bash", str(ROOT / "cli" / "tt"), "precheck", *args], cwd=tmp_path, env=env,
                       text=True, capture_output=True, timeout=5)
    assert r.returncode != 0 and "usage: tt precheck" in r.stderr


# ── 리뷰 17016 반영 ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("line,labels", [
    ("사유: 완료 기준", ["acceptance"]),
    ("사유: 완료  기준, 충돌", ["acceptance", "conflict"]),
    ("사유: 완료기준", ["acceptance"]),
    ("사유: head conflict", ["head", "conflict"]),
    ("사유: 완료 기준 테스트", ["acceptance", "test"]),
])
def test_공백_포함_별칭도_한_사유로(line, labels):
    assert verdicts.rejection_labels(_rc(line, "본문")) == labels


def test_공백_별칭_반려가_summary와_반복_체크에_acceptance로(client):
    from probe import markers
    iid = mk(client)["id"]
    for _ in range(2):
        client.post(f"/issues/{iid}/comments", json={"author": "rev", "body": _rc("사유: 완료 기준", "기준 미충족")})
    s = client.get("/rejections/summary", params={"days": 30}).json()
    assert [b["bucket"] for b in s["buckets"]] == ["acceptance"]
    assert {x["label"] for x in s["labels"]} == {"acceptance"}
    cur = {"comments": [{"author": "rev", "body": _rc("사유: 완료 기준", "기준 미충족")}] * 2}
    assert any("acceptance" in sec for sec in markers._correct_loop_sections(cur))
