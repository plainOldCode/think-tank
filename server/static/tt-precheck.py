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
- 새 이미지(V0MZ): base에 없던 이미지가 들어오면 경고만 — 화면 캡처는 PR에 첨부, 앱용 이미지는 그대로.
- 호스트 원본(C22N): live-verified 보고가 호스트 설치·서비스 변경을 말하면
  verification.host_artifacts[{host, at, location, covers}] 필수. location이 TT 코멘트(#N)이고
  --issue·--tt가 있으면 그 카드의 코멘트인지 확인(TT에 닿지 않으면 경고).
- 원출력 형식(6DCJ): 그 코멘트가 요약이 아니라 원출력인지 — 코드 펜스·수집 시각·호스트/사용자/경로·
  `$ 명령` 줄(종료코드 [exit N] 권장). covers가 저장소 sync면 전체 HEAD SHA·git status·파일 대조·
  로컬 수정 보존 근거까지. 원출력은 `--hostrun`(tt hostrun)으로 뜬다.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

# 0이 아닌 실패 수, pytest의 대문자 FAILED 줄, 트레이스백만 — "0 failed"·"no failures"는 성공(리뷰 16837)
FAIL_WORDS = re.compile(r"(?<![\d.])[1-9]\d*\s+(failed|errors?)\b|\bFAILED\b|Traceback \(most recent")
# V0MZ: 이름 끝으로 본다 — 이름이 '.png'뿐인 파일도 이미지다(J8F3 반려 24573)
IMAGE_EXT = (".png", ".apng", ".jpg", ".jpeg", ".jfif", ".gif", ".webp", ".avif", ".heic", ".heif",
             ".bmp", ".tif", ".tiff", ".ico", ".svg")
CHANGELOG_HEAD = re.compile(r"^## Changelog\b", re.M)
# C22N: 리뷰어가 직접 볼 수 없는 호스트를 바꿨다는 신호(설치·서비스·배포)
# 명령·대상 이름은 그 자체로 호스트 변경 신호
HOST_CHANGE = re.compile(r"systemctl|launchctl|kickstart|launchd|systemd|LaunchAgents|install\.sh|"
                         r"설치본|\.service\b|"
                         # VHCR: 배포 스크립트 실행 기록(경로 속 deploy는 DEPLOY_WORD에서 빠지므로 여기서)
                         r"(?<![\w-])deploy\.sh\b|tt-reinstall-gate\.sh\b", re.I)
# 92E2: '배포/deploy'는 한 일일 때만 — 계획·조건·부정('병합 후 배포 필요', 'not deployed')은 아니다
# 영어는 낱말일 때만 — 태그·파일·경로 이름 속 deploy(deploy-backup-…, deploy.md)는 아니다
DEPLOY_WORD = re.compile(r"배포|(?<![\w/.-])deploy(?:ed|s|ing|ment)?(?![\w/.-])", re.I)
DEPLOY_DONE = re.compile(r"^\s*(?:했|함|됨|완료|ed\b)", re.I)
# VHCR: 앞쪽 '안'은 띄어 쓴 부정 부사만 — '방안'·'안전' 같은 낱말 속 '안'은 아니다
DEPLOY_NEG = re.compile(r"(?:^\s*(?:하지\s*않|안\s*(?:했|함|해|됨|됐)|않|ed\s+yet\b))|(?:(?:\bnot|n't|never|않은|(?<![가-힣])안)\s*$)",
                        re.I)
# VHCR: 배포 '뒤'라도 이어서 확인·통과를 '한' 서술이면 배포한 것 — '배포 후 실사용 확인'
DEPLOY_VERIFIED = re.compile(r"확인|통과|성공|검증|verified|confirmed|passed|smoke|(?<!\d)200\b", re.I)
# 단축 판정은 배포 낱말 바로 뒤가 '후/뒤/이후/after'일 때만 — '배포 전 확인'·'배포는 승인 후 — 시험 통과'는 아니다
DEPLOY_AFTER = re.compile(r"^\s*(?:이후|후|뒤|after\b)", re.I)
DEPLOY_INTENT = re.compile(r"필요|예정|할\s|할$|할\s*것|하면|하기로|\bwill\b|\bneeds?\b|\bshould\b|\bpending\b|"
                           r"\bto\s+(?:verify|check|confirm)\b", re.I)
DEPLOY_PLAN = re.compile(r"필요|예정|후\b|후\s|뒤|전에|전\s|전$|할\s|하면|\bafter\b|\bneeds?\b|\bwill\b|"
                         r"\bonce\b|\bpending\b|\bbefore\b|\bto\s*$|\bshould\b", re.I)
# P5BB: 완료 기준 항목이 병합 뒤 운영 단계(실 호스트 적용·재시작·운영 로그 확인)를 요구하는가
OPS_STEP = re.compile(HOST_CHANGE.pattern + r"|재시작|restart|reload|plist|bootstrap|서버\s*로그|러너\s*로그|"
                      r"(?:배포|설치)\s*(?:후|뒤|이후)|"
                      # 리뷰 18077: 호스트·운영 한정어가 붙은 적용·반영 — '값 적용 후 재측정'은 아니다
                      r"(?:mini|운영|서버(?!\s*코드)|호스트|러너|워커|prod\w*|production|live)[^,;.\n]{0,8}?"
                      r"(?:적용|반영)\s*(?:후|뒤|이후)|"
                      r"\bafter\s+(?:the\s+)?(?:deploy\w*|restart\w*|install\w*|reboot\w*|rollout)\b|"
                      r"(?<![\w/.-])deploy(?:ed|s|ing|ment)?(?![\w/.-])(?=[^;.\n]{0,24}?\bthen\b)",
                      re.I)   # 92E2·VHCR 호스트 변경 신호 + 운영 단계(영어는 순서 표현일 때만)
# '재시작 없이'·'재시작 후에도 유지'(동작 서술)는 운영 단계가 아니다
OPS_NEG = re.compile(r"없이|않|불필요|금지|안\s*함|에도|without|\bno\b|\bnot\b", re.I)
# 요구 자체를 부정('확인 불필요'·'확인은 하지 않는다') — '없이'는 명사를 부정하므로 여기 없다('오류 없이')
OPS_REQ_NEG = re.compile(r"(?:확인|검증|실측|점검)\s*(?:은|는|이|가|도|을|를)?\s*"
                         r"(?:불필요|필요\s*(?:없|하지\s*않)|하지\s*않|안\s*함|생략|금지)|"
                         r"\bno\s+need\b|\bnot\s+(?:needed|required)\b", re.I)
# 리뷰 18069: 요구 부정은 확인·검증 자체를 부정할 때만 — '오류가 발생하지 않음을 확인'·'유실되지
# 않음을 실측'·'손실 금지'는 운영 결과의 보장이라 단계는 여전히 필요하다
# 리뷰 18087: 문서 작업 제외는 신호가 문서 동사의 목적어일 때만('재시작 절차 기술'·'launchctl 사용법 설명')
OPS_DOC_OBJ = re.compile(r"^[^,;·\n]{0,12}?(?:절차|방법|사용법|순서|명령)\s*(?:을|를|과|와)?\s*"
                         r"(?:기술|설명|갱신|작성|기록|문서화|정리|안내)", re.I)
OPS_TESTED = re.compile(r"시험|테스트|\btests?\b|pytest", re.I)   # 동작을 시험으로 확인하는 항목
OPS_SPLIT = re.compile(r"분리|후속|follow", re.I)
CARD_ID = re.compile(r"(?<![0-9A-Za-z])M[0-9A-Z]{7}-[0-9A-Z]{4}(?![0-9A-Za-z])")   # 뒤에 조사(…로) 허용
OPS_HINT = ("승인=병합=종결이라 병합 뒤 단계는 이 회차에서 충족할 수 없다 — 이 회차에 실제 적용·실측해 "
            "live-verified(host_artifacts)로 보고하거나, 그 단계를 후속 운영 카드로 분리하고 "
            "acceptance 항목에 그 카드 ID를 적을 것(P5BB)")
TT_COMMENT = re.compile(r"^(?:#|comment:)(\d+)$")                 # 이 카드의 코멘트 #N
TT_URL = re.compile(r"^(https?://[^/]+)/issues/([^/#?]+)#c?(\d+)$")  # <TT>/issues/<카드>#c<N>
HOST_ARTIFACT_HINT = ("verification.host_artifacts[{host, at, location, covers}]에 리뷰어가 접근 가능한 "
                      "원본 위치(TT 코멘트 #N 등)를 실어라 — 원본: 설치 파일 해시, 서비스 show 결과(활성·enable·"
                      "실행 명령·환경), 교체 대상 상태, secret은 값 없이 경로·권한만")


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", repo, *args], text=True, errors="replace", capture_output=True)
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


def new_images(repo, base):
    """base에서 갈라진 뒤 새로 들어온 이미지 경로. 내용이 같은 이동은 새것이 아니다. git 실패면 None."""
    r = git(repo, "diff", "-z", "--name-only", "--diff-filter=A", "--find-renames=100%", "--no-relative",
            base + "...HEAD", check=False)
    return None if r.returncode else [n for n in r.stdout.split("\0") if n.lower().endswith(IMAGE_EXT)]


def resolve_base(repo, base_ref, base_name):
    cands = [base_ref] if base_ref else []
    if base_name:
        remotes = git(repo, "remote", check=False).stdout.split()
        cands += ["%s/%s" % (r, base_name) for r in ("github", "origin", *remotes)] + [base_name]
    for c in cands:
        if c and git(repo, "rev-parse", "--verify", "--quiet", c + "^{commit}", check=False).returncode == 0:
            return c
    return None


def _fields(rep):
    impl, ver = rep.get("implementation") or {}, rep.get("verification") or {}
    return [("implementation.summary", impl.get("summary")), ("implementation.commands", impl.get("commands")),
            ("verification.commands", ver.get("commands")), ("limitations", rep.get("limitations"))]


def _deploy_done(text, m):
    """배포/deploy 한 건이 실제로 한 일을 말하는가(92E2). 애매하면 한 일로 본다(보수적)."""
    before, after = text[max(0, m.start() - 12):m.start()], text[m.end():m.end() + 12]
    if DEPLOY_NEG.search(before) or DEPLOY_NEG.search(after):
        return False
    if DEPLOY_DONE.match(after) or m.group(0).lower().endswith("ed"):
        return True
    tail = text[m.end():m.end() + 24]
    if DEPLOY_AFTER.match(tail) and DEPLOY_VERIFIED.search(tail) and not DEPLOY_INTENT.search(tail):
        return True
    return not (DEPLOY_PLAN.search(before) or DEPLOY_PLAN.search(after))


def host_change_signal(rep):
    """(필드, 근거 문맥) — 호스트 변경을 말한 첫 근거, 없으면 None."""
    for name, val in _fields(rep):
        text = str(val or "")
        m = HOST_CHANGE.search(text)
        if not m:
            m = next((d for d in DEPLOY_WORD.finditer(text) if _deploy_done(text, d)), None)
        if m:
            ctx = text[max(0, m.start() - 20):m.end() + 20].replace("\n", " ").strip()
            return name, ctx
    return None


def _fetch_issue(tt, issue):
    """(카드 dict, 실패 사유, 일시 장애 여부). 4xx는 참조가 틀린 것, 그 밖은 일시 장애."""
    try:
        with urllib.request.urlopen("%s/issues/%s" % (tt.rstrip("/"), urllib.parse.quote(issue)),
                                    timeout=10) as r:
            return json.load(r), None, False
    except urllib.error.HTTPError as e:
        return None, "HTTP %d" % e.code, e.code >= 500
    except Exception as e:  # noqa: BLE001 — 연결 불가·시간 초과 등
        return None, type(e).__name__, True


def _fetch_comments(tt, issue):
    """({코멘트 id(문자열): (본문, 작성 시각)}, 실패 사유, 일시 장애 여부). 4xx는 참조가 틀린 것 — 실패,
    그 밖은 경고. 6DCJ: 실서버의 코멘트 id는 문자열("18501")이다 — #N(정수)과 비교하려면 문자열로 맞춘다."""
    card, err, transient = _fetch_issue(tt, issue)
    if card is None:
        return None, err, transient
    return ({str(c.get("id")): (c.get("body") or "", c.get("ts") or "") for c in (card.get("comments") or [])},
            None, False)


# ── 6DCJ: 원출력 형식 ─────────────────────────────────────────────────────────
# 리뷰어가 대상 호스트에 접근할 수 없으면(access 반려 — PEFG #18242·4HYH #18496) 코멘트가 원본을
# 대신한다. 요약 코멘트는 교차 확인이 안 되므로 원명령·출력·종료코드 형식을 요구한다.
FENCE = "`" * 3
RAW_FENCE = re.compile(r"^\s*`{3}", re.M)
RAW_TS = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?!\d)")
RAW_CMD = re.compile(r"^\s*\$ \S", re.M)
RAW_EXIT = re.compile(r"\[(?:[\w-]+ )?exit \d+(?:/\d+)*\]|\bexit(?:_code)?[=:]\s*\d+\b|\brc=\d+\b", re.I)
RAW_PATH = re.compile(r"(?:^|[\s(=:'\"`])(?:~/|/)[\w.-]+", re.M)    # /tmp 같은 한 단계 경로도
RAW_USER = re.compile(r"/(?:Users|home)/[\w.-]+|\b[\w.-]+@[\w-]+|\bwhoami\b|사용자|\buser\b", re.I)
# 7D0T: 출력 이스케이프 — 출력 줄이 '$ 명령' 줄이나 종료코드로 읽히지 않게 hostrun이 줄 앞에 OUT_ESC를
# 붙인다. 검사기는 OUT_ESC로 시작하는 줄을 출력으로만 읽고 종료코드 판정에서 뺀다(같은 규칙을 한 곳에).
# 되돌리기: OUT_ESC로 시작하는 줄의 첫 글자 하나를 지운다(OUT_ESC로 시작하던 원래 줄도 이스케이프되므로 가역).
OUT_ESC = "\\"


def escape_out_line(line):
    s = line.lstrip()
    if s.startswith("$ ") or s == "$" or line.startswith(OUT_ESC) or RAW_EXIT.search(line):
        return OUT_ESC + line
    return line


def unescape_out_line(line):
    return line[len(OUT_ESC):] if line.startswith(OUT_ESC) else line


def block_exits(out):
    """블록 출력에서 종료코드로 인정하는 표기 — 이스케이프된(OUT_ESC로 시작하는) 줄은 빼고 찾는다."""
    return [m.group(0) for line in str(out).splitlines() if not line.startswith(OUT_ESC)
            for m in RAW_EXIT.finditer(line)]


SYNC_COVERS = re.compile(r"\bsync|동기화|\bpull\b|fast-forward|체크아웃|\bcheckout\b|\brebase\b|reset --hard", re.I)
FULL_SHA = re.compile(r"^\s*([0-9a-f]{40})\s*$", re.M)
# 리뷰 #18562 3: HEAD SHA는 HEAD를 묻는 명령의 출력이어야 한다(파일 blob SHA는 어떤 커밋으로 sync했는지가 아니다)
# 리뷰 #18573 3·#18583 2: 현재 HEAD 커밋을 묻는 명령만 — HEAD:파일·HEAD^{tree}·HEAD~1, 그리고
# log/show에 다른 revision·경로를 준 형태(git log -1 --format=%H HEAD~1)는 아니다. 명령 끝까지 고정형.
_ONE = r"(?:-1|-n ?1|--max-count=1)"
_FMT = r"--(?:format|pretty)=(?:format:|tformat:)?%H"
HEAD_CMD = re.compile(r"\bgit (?:-C \S+ )?(?:rev-parse (?:--verify )?HEAD"
                      r"|log (?:%s %s|%s %s)(?: HEAD)?"
                      r"|show (?:-s|--no-patch) %s(?: HEAD)?)(?=\s*(?:$|[;|&)]))" % (_ONE, _FMT, _FMT, _ONE, _FMT))
STATUS_CMD = re.compile(r"\bgit (?:-C \S+ )?status\b")
COMPARE_CMD = re.compile(r"\bgit (?:-C \S+ )?(?:hash-object|rev-parse \S*:\S|diff (?:--quiet|--exit-code))"
                         r"|\bshasum\b|\bsha256sum\b|\bmd5sum\b|\bcmp\b")
PRESERVE_OUT = re.compile(r"^ ?[MADRCU?]{1,2} \S|working tree clean|nothing to commit", re.M)
PRESERVE_CMD = re.compile(r"\bgit (?:-C \S+ )?(?:diff (?:--stat )?(?:\S+ )?-- \S|stash list)")
SYNC_NEEDS = ("전체 HEAD SHA(git rev-parse HEAD 등의 출력)", "git status 실행",
              "대상 파일 대조(hash-object·rev-parse REV:파일·shasum·git diff --quiet 등)",
              "로컬 수정 보존 근거(git status 출력의 ' M 파일'·working tree clean·git diff -- 파일·stash list)")
# 리뷰 #18562 2: 종료코드는 명령마다 필수. 이 검사 이전에 남긴 원출력(PEFG #18245, 12-14)만 경고로 둔다.
RAW_EXIT_REQUIRED_FROM = "2026-12-20"
RAW_HINT = ("요약이 아니라 원출력을 남길 것 — `tt hostrun 카드 [--ssh 호스트] -- '명령' …`이 형식"
            "(코드 펜스·수집 시각·호스트/사용자/경로·$ 명령·[exit N])대로 코멘트를 남기고 #id를 준다(6DCJ)")


def _host_tokens(host):
    return [t.lower() for t in re.findall(r"[A-Za-z0-9][\w.-]*", str(host or "")) if len(t) >= 2]


def _cmd_blocks(body):
    """[(명령, 출력)] — '$ ' 줄부터 다음 '$ ' 줄 또는 코드 펜스 전까지가 그 명령의 출력이다."""
    blocks, cur = [], None
    for line in str(body).splitlines():
        s = line.strip()
        if s.startswith("$ ") and not line.startswith(OUT_ESC):
            cur = [s[2:], []]
            blocks.append(cur)
        elif RAW_FENCE.match(line):
            cur = None
        elif cur is not None:
            cur[1].append(line)
    return [(c, "\n".join(o)) for c, o in blocks]


def _sync_gaps(blocks):
    have = (any(HEAD_CMD.search(c) and FULL_SHA.search(o) for c, o in blocks),
            any(STATUS_CMD.search(c) for c, _ in blocks),
            any(COMPARE_CMD.search(c) for c, _ in blocks),
            any((STATUS_CMD.search(c) and PRESERVE_OUT.search(o)) or PRESERVE_CMD.search(c) for c, o in blocks))
    return ["sync: " + name for name, ok in zip(SYNC_NEEDS, have) if not ok]


def raw_output_gaps(body, host="", covers="", posted_at=None):
    """(실패 항목, 경고 항목). 실패 항목이 하나라도 있으면 요약으로 보고 빠진 것을 모두 든다.
    종료코드는 명령마다 필수 — posted_at이 RAW_EXIT_REQUIRED_FROM 이전인 코멘트만 경고(호환)."""
    body = str(body or "")
    miss = []
    if len(RAW_FENCE.findall(body)) < 2:
        miss.append("코드 펜스(%s)" % FENCE)
    if not RAW_TS.search(body):
        miss.append("수집 시각(YYYY-MM-DD HH:MM:SS)")
    low = body.lower()
    toks = _host_tokens(host)
    if not ((not toks or any(t in low for t in toks) or "hostname" in low)
            and RAW_PATH.search(body) and RAW_USER.search(body)):
        miss.append("호스트·사용자·경로 표기")
    blocks = _cmd_blocks(body)
    if not blocks:
        miss.append("'$ 명령' 줄")
    no_exit = [c for c, o in blocks if not block_exits(o)]
    exit_item = None
    if no_exit or not blocks:
        exit_item = ("명령별 종료코드([exit N]) — 없는 명령 %d개(예: %s)" % (len(no_exit), no_exit[0][:60])
                     if no_exit else "명령별 종료코드([exit N])")
    legacy = bool(posted_at) and str(posted_at)[:10] < RAW_EXIT_REQUIRED_FROM
    cov = " ".join(covers) if isinstance(covers, list) else str(covers or "")
    if SYNC_COVERS.search(cov):
        miss += _sync_gaps(blocks)
    warn = []
    if exit_item:
        if miss or not legacy:
            miss.append(exit_item)
        else:
            warn.append(exit_item + " — %s 이전 코멘트라 경고만" % RAW_EXIT_REQUIRED_FROM)
    return miss, warn


# tt hostrun이 게시하지 않을 비밀값 — scripts/secret-scan.sh의 토큰·키 규칙 + 흔한 자격 형식.
# 호스트명·IP·홈 경로는 원출력의 필수 정보라 막지 않는다(TT 코멘트는 내부 기록).
SECRET_PATTERNS = (
    ("GitHub 토큰", r"ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{20,}|gh[ousr]_[A-Za-z0-9]{36}"),
    ("API 키(sk-)", r"sk-[A-Za-z0-9_-]{20,}"),
    ("프라이빗 키", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    ("Slack 토큰", r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    ("AWS 키", r"AKIA[0-9A-Z]{16}"),
    ("Bearer 토큰", r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    ("자격 변수 값", r"(?i)\b[\w-]*(?:token|secret|passw(?:or)?d|api[_-]?key)[\w-]*[ \t]*[=:][ \t]*['\"]?"
                 r"(?![\s'\"<$])[^\s'\"]{8,}"),
)


def local_secret_patterns(cwd=None):
    """리뷰 #18562 1: 사용자 지정 차단 규칙 — scripts/secret-scan.sh와 같은 파일을 읽는다.
    TT_SECRET_PATTERNS_FILE(os.pathsep 구분), 실행 위치 저장소의 scripts/secret-patterns.local,
    ~/.config/tt/secret-patterns. 한 줄에 정규식 하나, 빈 줄·# 줄 무시(secret-scan.sh와 같다).
    [(이름, 정규식 원문)] — 해석은 secret-scan.sh처럼 perl이 한다(리뷰 #18573 2)."""
    files = [f for f in os.environ.get("TT_SECRET_PATTERNS_FILE", "").split(os.pathsep) if f]
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd or None, text=True,
                         capture_output=True)
    if top.returncode == 0 and top.stdout.strip():
        files.append(os.path.join(top.stdout.strip(), "scripts", "secret-patterns.local"))
    files.append(os.path.expanduser("~/.config/tt/secret-patterns"))
    out = []
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                rows = fh.read().splitlines()
        except OSError:
            continue
        for n, line in enumerate(rows, 1):
            if line and not line.startswith("#"):
                out.append(("사용자 규칙 %s:%d" % (os.path.basename(f), n), line))
    return out


# secret-scan.sh와 같은 판정: 줄마다 m/$re/ (perl, 규칙은 인자로). 컴파일 실패는 E, 일치는 H 줄 번호 규칙 번호.
_PERL_SCAN = r"""
my @src = @ARGV; @ARGV = ();
my @re;
for my $i (0..$#src) { my $r = eval { qr/$src[$i]/ }; if (defined $r) { push @re, $r } else { push @re, undef; print "E\t$i\n" } }
my $n = 0;
while (my $l = <STDIN>) { $n++; for my $i (0..$#re) { next unless defined $re[$i]; print "H\t$n\t$i\n" if $l =~ $re[$i]; } }
"""


def _perl_hits(text, rules):
    """[(줄 번호, 규칙 번호)], [컴파일 실패 규칙 번호], 오류 — perl이 없으면 오류(게시 보류)."""
    if not rules:
        return [], [], None
    try:
        r = subprocess.run([os.environ.get("TT_PERL", "perl"), "-e", _PERL_SCAN, "--", *rules],
                           input=text.encode("utf-8"), capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], [], "perl 실행 불가(%s)" % type(e).__name__
    if r.returncode != 0:
        return [], [], "perl 오류(rc=%d)" % r.returncode
    hits, bad = [], []
    for row in r.stdout.decode().splitlines():
        f = row.split("\t")
        if f[0] == "H":
            hits.append((int(f[1]), int(f[2])))
        elif f[0] == "E":
            bad.append(int(f[1]))
    return hits, bad, None


def secret_hits(text, local=()):
    """[(줄 번호, 규칙 이름)] — 값은 돌려주지 않는다. 사용자 규칙(local)은 secret-scan.sh처럼 perl로
    본문 전체(머리말 포함)를 줄마다 판정한다. 리뷰 #18573·#18583: 머리말 값 가림 예외가 두 번 구멍이
    됐다(본문 전체 가림, 여러 줄 제목으로 머리말 위치 이동) — 예외를 없애 secret-scan과 같은 판정으로 둔다."""
    text = str(text)
    hits = []
    lines = text.splitlines()
    for n, line in enumerate(lines, 1):
        for name, pat in SECRET_PATTERNS:
            if re.search(pat, line):
                hits.append((n, name))
    if local:
        ph, bad, err = _perl_hits("\n".join(lines) + "\n", [src for _, src in local])
        if err:
            hits.append((0, "사용자 규칙 판정 불가: %s — 게시 보류" % err))
        hits += [(n, local[i][0]) for n, i in ph]
        hits += [(0, local[i][0] + "(perl 정규식 컴파일 불가 — 무엇을 막는지 몰라 게시 보류)") for i in bad]
    return hits


def _run_capture(argv, timeout):
    try:
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                           timeout=timeout)
        return r.returncode, r.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        return 124, (e.stdout or b"").decode("utf-8", "replace") + "\n(시간 초과 %ds)" % timeout
    except OSError as e:
        return 127, "실행 불가: %s" % e


def hostrun(cmds, ssh=None, cd=None, title="", timeout=120, max_lines=200):
    """명령을 차례로 실행해 원출력 형식 본문을 만든다(raw_output_gaps를 통과하는 형식). (본문, 비밀값 적중)."""
    def wrap(c):
        c = ("cd %s && " % shlex.quote(cd) if cd else "") + c
        inner = ["bash", "-c", c]
        if not ssh:
            return inner
        return ["ssh", "-o", "BatchMode=yes", ssh, " ".join(shlex.quote(x) for x in inner)]
    _, head = _run_capture(wrap('printf "%s|%s|%s|%s\\n" "$(date "+%Y-%m-%d %H:%M:%S %Z")" '
                                '"$(hostname -s)" "$(whoami)" "$(pwd)"'), 30)
    parts = ((head.strip().splitlines() or [""])[-1]).split("|")
    when, host, user, cwd = (parts + ["?"] * 4)[:4]
    title = " ".join(str(title or "").split())          # 리뷰 #18583: 제목은 한 줄 — 머리말 위치 고정
    lines = ["[원출력] " + (title or "호스트 실측"),
             "호스트 %s · 사용자 %s · 경로 %s · 수집 %s%s"
             % (host, user, cwd, when, (" · ssh %s" % ssh) if ssh else ""),
             "", FENCE]
    for c in cmds:
        rc, out = _run_capture(wrap(c), timeout)
        ol = [escape_out_line(x) for x in out.replace(FENCE, "'''").rstrip("\n").splitlines()]
        if len(ol) > max_lines:
            ol = ol[:max_lines] + ["…(%d줄 생략)" % (len(ol) - max_lines)]
        lines.append("$ " + c.replace(FENCE, "'''"))   # 명령 줄의 펜스도 블록을 닫지 않게
        lines += ol
        lines.append("[exit %d]" % rc)
    lines.append(FENCE)
    body = "\n".join(lines)
    local = local_secret_patterns(cd if (cd and not ssh and os.path.isdir(cd)) else None)
    # 7D0T: 게시 본문 그대로와, 이스케이프를 되돌린 원래 출력 모두에 판정한다 — 줄머리 고정 규칙(^…)이
    # 이스케이프 접두 때문에 빠지지 않게. 줄 번호는 1:1이라 같다.
    raw = "\n".join(unescape_out_line(x) for x in body.splitlines())
    hits = secret_hits(body, local)
    return body, hits + [h for h in secret_hits(raw, local) if h not in hits]


def _in_parens(text, i):
    """괄호 안 — 예시 나열('신호(재시작·plist·…)')이지 요구 단계가 아니다."""
    head = text[:i]
    return head.count("(") + head.count("（") > head.count(")") + head.count("）")


OPS_SEQ = re.compile(r"^[^,;)\n]{0,12}?(?:후|뒤|이후|\bafter\b|\bthen\b)", re.I)


def _quoted(text, i):
    """따옴표 안 — 인용한 예시('배포 후 실사용 확인')이지 이 카드의 요구가 아니다.
    백틱은 명령 표기라 인용이 아니다(리뷰 18065: 'mini에서 `launchctl kickstart` 실행 후')."""
    head = text[:i]
    return (head.count("'") % 2 == 1 or head.count('"') % 2 == 1
            or head.count("‘") > head.count("’") or head.count("“") > head.count("”"))


def _paren_example(text, i):
    """'(…·배포 후·서버 로그 확인 등)'처럼 '등'·'예:'·e.g.로 끝나는 괄호는 예시 나열이다."""
    if not _in_parens(text, i):
        return False
    start = max(text.rfind("(", 0, i), text.rfind("（", 0, i))
    ends = [e for e in (text.find(")", i), text.find("）", i)) if e >= 0]
    inner = text[start + 1:min(ends) if ends else len(text)]
    return bool(re.search(r"등\s*$|예\s*:|\be\.g\.|\betc\b", inner, re.I))


def _ops_negated(item, m):
    """부정·동작 서술. 부정은 92E2·VHCR의 DEPLOY_NEG를 함께 쓴다.
    DEPLOY_PLAN(계획 판정)은 쓰지 않는다 — 완료 기준은 본래 앞으로 할 일이라 '후'가 곧 요구다."""
    after = item[m.end():m.end() + 12]
    if re.match(r"^\s*(?:후|뒤|이후)?\s*에도", after) or (re.search(r"후|뒤|이후", m.group(0))
                                                     and re.match(r"^에도", after)):
        return True              # '재시작 후에도 유지' — 동작 서술
    if DEPLOY_NEG.search(item[max(0, m.start() - 12):m.start()]):
        return True              # '아직 안 배포'
    if OPS_REQ_NEG.search(item[m.end():m.end() + 20]):
        return True              # '배포 후 확인 불필요' — 요구 자체의 부정
    if re.search(r"후|뒤|이후|\bafter\b", m.group(0), re.I):
        return False             # '배포 후 오류 없이' — 순서 뒤의 부정은 다른 것(오류)을 부정한다
    # 리뷰 18065: 단계 부정은 순서어(후·뒤·then) 앞에서만 — '재시작 후 오류 없이'는 단계가 필요하다
    seq = re.search(r"후|뒤|이후|\bafter\b|\bthen\b", after, re.I)
    own = after[:seq.start()] if seq else after
    return bool(OPS_NEG.search(own) or DEPLOY_NEG.search(own))


def _ops_sequenced(item, m):
    """리뷰 18054: 'X 후/뒤/then …'처럼 운영 단계를 순서로 요구하면 절차다 — 시험 단어·괄호·
    스크립트 이름 제외보다 우선한다('배포 후 smoke test', '(kickstart 후 서버 로그 확인)',
    './scripts/deploy.sh 실행 후 /health')."""
    return bool(re.search(r"후|뒤|이후|\bafter\b", m.group(0), re.I) or OPS_SEQ.match(item[m.end():])
                or re.fullmatch(r"deploy(?:ed|s|ing|ment)?", m.group(0), re.I))   # 영어 deploy는 'then' 앞일 때만 신호


def ops_acceptance_items(text):
    """P5BB — [(항목 번호, 근거 문맥)]: 병합 뒤 운영 단계를 요구하는 완료 기준 항목.
    부정('재시작 없이'·'재시작 후에도 유지')과 후속 카드 ID로 분리한 항목은 아니다. 순서로 요구한
    단계('… 후')는 늘 잡고, 순서 없이 이름만 든 신호는 시험 항목·괄호 안 예시·.sh 파일 이름이면 뺀다."""
    text = str(text or "")
    marks = list(re.finditer(r"(?:^|\s)(\d{1,2})\)\s", text))
    items = ([(m.group(1), text[m.end():(marks[i + 1].start() if i + 1 < len(marks) else len(text))])
              for i, m in enumerate(marks)] if marks else [("", text)])
    out = []
    for num, item in items:
        if CARD_ID.search(item) and OPS_SPLIT.search(item):
            continue
        tested = OPS_TESTED.search(item)

        def counts(m):
            if _ops_negated(item, m) or _quoted(item, m.start()) or _paren_example(item, m.start()):
                return False
            if _ops_sequenced(item, m):
                return True
            return not (tested or OPS_DOC_OBJ.match(item[m.end():]) or _in_parens(item, m.start())
                        or m.group(0).lower().endswith(".sh"))
        m = next((m for m in OPS_STEP.finditer(item) if counts(m)), None)
        if m:
            out.append((num, item[max(0, m.start() - 25):m.end() + 25].replace("\n", " ").strip()))
    return out


def check_ops_acceptance(rep, issue=None, tt=None):
    """P5BB — 운영 단계 완료 기준인데 live 보고가 아니면 실패. (fails, warns)"""
    ver = rep.get("verification") or {}
    if not (issue and tt) or rep.get("result") != "passed" or ver.get("verification_level") == "live-verified":
        return [], []
    card, err, _ = _fetch_issue(tt, issue)
    if card is None:
        return [], ["완료 기준 운영 단계 확인 생략 — 카드 %s를 읽지 못함(%s)" % (issue, err)]
    return (["완료 기준 %s)이 병합 뒤 운영 단계를 요구한다(…%s…)는데 보고가 %s다 — %s"
             % (n or "?", ctx, ver.get("verification_level") or "검증 수준 미기재", OPS_HINT)
             for n, ctx in ops_acceptance_items(card.get("acceptance"))], [])


def _origin(url):
    u = urllib.parse.urlsplit(url or "")
    return "%s://%s" % (u.scheme, u.netloc) if u.scheme and u.netloc else ""


def check_host_artifacts(rep, issue=None, tt=None):
    """C22N — 호스트 변경 live 보고의 원본 산출물 위치. (fails, warns)"""
    fails, warns = [], []
    ver = rep.get("verification") or {}
    arts = ver.get("host_artifacts")
    if ver.get("verification_level") == "live-verified" and not arts:
        sig = host_change_signal(rep)
        if sig:
            fails.append("live-verified 보고가 호스트 변경을 말하는데(%s: …%s…) host_artifacts가 없다 — %s"
                         % (sig[0], sig[1], HOST_ARTIFACT_HINT))
    cache = {}
    for i, a in enumerate(arts or []):
        if not isinstance(a, dict):
            fails.append("host_artifacts[%d]: 객체가 아님" % i)
            continue
        miss = [k for k in ("host", "at", "location") if not str(a.get(k) or "").strip()]
        cov = a.get("covers")
        if not (cov.strip() if isinstance(cov, str) else
                isinstance(cov, list) and cov and all(isinstance(x, str) and x.strip() for x in cov)):
            miss.append("covers")                    # 리뷰 17689: 목록의 공백 항목도 빈 값
        if miss:
            fails.append("host_artifacts[%d]: %s 비어 있음" % (i, ", ".join(miss)))
            continue
        loc = str(a["location"]).strip()
        m, u = TT_COMMENT.match(loc), TT_URL.match(loc)
        if not (m or u):
            at = str(a["at"]).strip()
            if TT_COMMENT.match(at) or TT_URL.match(at):
                # 6DCJ: at(원본 시각)에 코멘트를, location에 호스트 경로를 적은 보고 — 위치·형식 검사를 피해 갔다
                warns.append("host_artifacts[%d]: at=%s는 코멘트 위치로 보인다 — at는 원본을 뜬 시각, location에 "
                             "코멘트(#N)를 적을 것. 그 코멘트로 검사한다" % (i, at))
                loc = at
                m, u = TT_COMMENT.match(loc), TT_URL.match(loc)
            else:
                if ver.get("verification_level") == "live-verified":
                    warns.append("host_artifacts[%d]: 위치 %s는 TT 코멘트가 아니라 원출력 형식을 확인하지 못한다 — "
                                 "리뷰어가 그 위치에 접근할 수 없다면 %s" % (i, loc, RAW_HINT))
                continue                             # TT 밖 위치 — 형식만
        cid = int(m.group(1) if m else u.group(3))
        card = u.group(2) if u else issue
        if u:
            # 리뷰 17689: URL의 서버·카드가 이 제출과 같아야 한다
            if tt and u.group(1).rstrip("/") != _origin(tt):
                fails.append("host_artifacts[%d]: 위치 %s는 다른 서버(%s) — 이 TT(%s)의 코멘트를 인용할 것"
                             % (i, loc, u.group(1), _origin(tt)))
                continue
            if issue and card != issue:
                fails.append("host_artifacts[%d]: 위치 %s는 카드 %s의 코멘트 — 제출 카드 %s에 원본을 남길 것"
                             % (i, loc, card, issue))
                continue
        if not (card and tt):
            continue
        if card not in cache:
            cache[card] = _fetch_comments(tt, card)
        ids, err, transient = cache[card]
        if ids is None:
            if transient:
                warns.append("host_artifacts[%d] 위치 확인 생략 — TT(%s)에 닿지 않음: %s" % (i, tt, err))
            else:
                fails.append("host_artifacts[%d]: 카드 %s 조회 실패(%s) — 위치 %s를 확인할 수 없다"
                             % (i, card, err, loc))
            continue
        if str(cid) not in ids:
            fails.append("host_artifacts[%d]: 위치 %s(코멘트 %d)가 카드 %s에 없다 — 같은 카드에 원본을 남길 것"
                         % (i, loc, cid, card))
            continue
        cbody, cts = ids[str(cid)]
        miss, w = raw_output_gaps(cbody, a.get("host"), a.get("covers"), cts)
        if miss:
            fails.append("host_artifacts[%d]: 위치 %s는 원출력이 아니다 — 빠진 것: %s. %s"
                         % (i, loc, ", ".join(miss), RAW_HINT))
        elif w:
            warns.append("host_artifacts[%d]: 위치 %s에 %s 없음 — 실행 결과를 판정하려면 남길 것"
                         % (i, loc, ", ".join(w)))
    return fails, warns


def check(report_path, repo, base_ref, head_override=None, base_name=None, issue=None, tt=None):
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
    hf, hw = check_host_artifacts(rep, issue, tt)
    fails += hf
    warns += hw
    of, ow = check_ops_acceptance(rep, issue, tt)
    fails += of
    warns += ow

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
        images = new_images(repo, base)
        if images is None:
            warns.append("base(%s)와 갈라진 지점을 찾지 못해 새 이미지 검사 생략" % base)
        elif images:
            warns.append("새 이미지 %d개가 커밋됐다: %s%s — 화면 캡처면 커밋에서 빼고 PR에 첨부할 것"
                         "(앱용 이미지면 그대로 둔다)"
                         % (len(images), ", ".join(images[:10]), " …" if len(images) > 10 else ""))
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
    ap.add_argument("--report")
    ap.add_argument("--acceptance", help="완료 기준 문구만 검사해 경고(tt new·claim, P5BB) — 항상 0")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base-ref", default=os.environ.get("TT_PRECHECK_BASE"))
    ap.add_argument("--head", help="보고 밖에서 준 PR head(tt submit --head)")
    ap.add_argument("--base", help="보고 밖에서 준 PR base 이름(tt submit --base)")
    ap.add_argument("--issue", help="제출 카드 ID — host_artifacts의 TT 코멘트 위치 확인(C22N)")
    ap.add_argument("--tt", default=os.environ.get("TT_URL"), help="TT 서버 URL(위치 확인용)")
    ap.add_argument("--hostrun", action="store_true",
                    help="(6DCJ) 이어지는 명령을 실행해 원출력 형식 본문을 stdout에 — 비밀값이 보이면 exit 3")
    ap.add_argument("--ssh", help="--hostrun: 이 호스트에서 ssh -o BatchMode=yes로 실행")
    ap.add_argument("--cd", help="--hostrun: 명령 실행 디렉터리")
    ap.add_argument("--title", default="", help="--hostrun: 첫 줄 제목")
    ap.add_argument("--timeout", type=int, default=120, help="--hostrun: 명령당 초")
    ap.add_argument("cmds", nargs="*", help="--hostrun: 실행할 명령(각각 bash -c)")
    a = ap.parse_args(argv)
    if a.hostrun:
        if not a.cmds:
            ap.error("--hostrun -- '명령' … 필요")
        body, hits = hostrun(a.cmds, a.ssh, a.cd, a.title, a.timeout)
        if hits:
            for n, name in hits:
                print("hostrun: 비밀값 의심(%s) — 본문 %d번째 줄. 게시하지 않는다: 명령에서 값을 걸러 다시 실행"
                      % (name, n), file=sys.stderr)
            return 3
        print(body)
        return 0
    if a.cmds:
        ap.error("명령 인자는 --hostrun에서만")
    if a.acceptance is not None:
        for n, ctx in ops_acceptance_items(a.acceptance):
            print("완료 기준 경고: %s) …%s… — 병합 뒤 운영 단계. %s" % (n or "?", ctx, OPS_HINT))
        return 0
    if not a.report:
        ap.error("--report 또는 --acceptance 필요")
    fails, warns = check(a.report, os.path.abspath(a.repo), a.base_ref, a.head, a.base, a.issue, a.tt)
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
