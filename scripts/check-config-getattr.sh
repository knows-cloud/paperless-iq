#!/usr/bin/env bash
# Fails on getattr(config, ...): defaults live only in PaperlessIQConfig.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

# -z reads each file as one string, so a call wrapped over several lines is found too.
status=0
grep -rPzl --include='*.py' 'getattr\(\s*([\w.]*[._])?config\s*,' backend || status=$?
case $status in
  1) exit 0 ;;
  0)
    echo "getattr() on the config in the files above: read config.x, defaults belong in PaperlessIQConfig." >&2
    exit 1
    ;;
  *) exit "$status" ;;
esac
