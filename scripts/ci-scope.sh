#!/usr/bin/env bash
# FY4K(M9K074NS-FY4K): 변경 파일 목록(stdin, 한 줄에 하나)으로 CI 범위를 정한다.
#   docs — 모든 파일이 문서(docs/ 아래 또는 *.md)일 때: 전체 pytest 대신 문서 대조 시험만
#   full — 그 밖의 모든 경우(코드·설정·빈 목록·판정 불가). 안전한 쪽이 기본값이다.
# main push는 호출하지 않고 항상 전체를 돈다(ci.yml).
set -euo pipefail
n=0
while IFS= read -r f; do
  [ -z "$f" ] && continue
  n=$((n + 1))
  case "$f" in
    docs/*|*.md) ;;
    *) echo full; exit 0 ;;
  esac
done
if [ "$n" -eq 0 ]; then echo full; else echo docs; fi
