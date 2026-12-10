#!/usr/bin/env python3
"""P34D(M9FTYW6C-P34D) — 파괴적 게이트 사람 승인 암구호 설정. TT 서버 호스트(mini)에서 사람이 실행.

  .venv/bin/python scripts/tt-approval-passphrase.py          # 설정·변경
  .venv/bin/python scripts/tt-approval-passphrase.py --check  # 설정 여부만

암구호는 화면 표시 없이 두 번 입력받아 scrypt 해시만 TT_APPROVAL_HASH_FILE
(기본 ~/.config/tt/approval-passphrase.hash, 0600)에 쓴다. 원문은 저장하지 않는다.
서버가 매 요청 파일을 읽으므로 재시작은 필요 없다. 에이전트 대화창에 암구호를
입력하지 말 것 — 대화 기록에 남으면 대리 승인을 막을 수 없다.
"""
import getpass
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
import approval  # noqa: E402


def main():
    if "--check" in sys.argv[1:]:
        ok = approval.load_hash() is not None
        print(("설정됨: " if ok else "미설정: ") + approval.hash_file())
        return 0 if ok else 1
    if not sys.stdin.isatty():
        print("터미널에서 사람이 직접 실행해야 한다", file=sys.stderr)
        return 2
    a = getpass.getpass("새 승인 암구호: ")
    b = getpass.getpass("한 번 더: ")
    if a != b:
        print("두 입력이 다름 — 변경 없음", file=sys.stderr)
        return 1
    try:
        path = approval.write_hash(a)
    except ValueError as e:
        print(f"거부: {e}", file=sys.stderr)
        return 1
    print(f"저장: {path} (해시만, 0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
