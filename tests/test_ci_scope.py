"""FY4K(M9K074NS-FY4K): CI 범위 판정 — 문서만 바뀐 PR만 docs, 나머지는 전부 full."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci-scope.sh"


def scope(files):
    r = subprocess.run(["bash", str(SCRIPT)], input="\n".join(files) + "\n",
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def test_문서만_바뀌면_docs():
    assert scope(["docs/API.md", "docs/changelog.d/2026-12-12-FY4K.md", "README.md",
                  "server/static/api.md", "skills/tt/SKILL.md"]) == "docs"


def test_코드나_설정이_하나라도_섞이면_full():
    assert scope(["docs/API.md", "server/service.py"]) == "full"
    assert scope([".github/workflows/ci.yml"]) == "full"
    assert scope(["scripts/ci-scope.sh"]) == "full"
    assert scope(["docs/diagram.py"]) == "docs"  # docs/ 아래는 문서 트리로 본다


def test_빈_목록은_안전하게_full():
    assert scope([]) == "full"
    assert scope(["", ""]) == "full"


def test_워크플로가_PR에서만_범위를_판정하고_전체_시험은_병렬로_돈다():
    wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "scripts/ci-scope.sh" in wf and 'github.event_name }}" = "pull_request"' in wf
    assert "scope=full" in wf                      # push(main)는 항상 전체
    assert "pytest tests/ -q -n auto" in wf and "pytest-xdist" in wf
    assert "fetch-depth: 0" in wf


def test_작업_계약과_리뷰_계약이_시험_범위를_정한다(client):
    import service
    assert client.get("/work-contract").status_code == 200
    api = (ROOT / "server" / "static" / "api.md").read_text()
    v22 = api.split("<!-- tt-work-contract-v2.2:start -->", 1)[1].split("<!-- tt-work-contract-v2.2:end -->", 1)[0]
    assert "Test scope (FY4K)" in v22 and "same head" in v22 and "CI run <run-id>" in v22
    assert "CI green은 판정이 아니다" in v22          # 행동 증거는 여전히 본인 실행 블록
    rc = service.REVIEW_CONTRACT
    assert rc["version"] == "review-v3"
    assert "CI 성공을 전체 회귀 증거로 인정" in rc["instructions"]
    skill = (ROOT / "skills" / "tt" / "SKILL.md").read_text()
    assert "Test scope (FY4K)" in skill
