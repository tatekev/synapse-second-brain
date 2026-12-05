#!/usr/bin/env bash
# All six suites. No API keys or network needed.
set -e
cd "$(dirname "$0")"
fail=0
for t in test_smoke test_llm_paths test_telegram test_security test_checks test_reliability; do
  echo "── $t ──"
  python3 -m "tests.$t" || fail=1
done
exit $fail
