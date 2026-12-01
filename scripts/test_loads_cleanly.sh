#!/usr/bin/env bash
#
# The loop's own module level, under `set -u`.
#
# On 1 Dec the loop was found dead since 24 Nov: `UNPUSHED_STATE` was built
# from `$STATE_DIR`, which is defined nowhere, so `set -u` killed the script
# at that line on every pass -- before it read the queue, before it logged
# anything. Six feedback items sat at "new" for a week while launchd dutifully
# restarted the corpse every 900 seconds.
#
# Every existing test for this script eval's one function body out of the file
# with awk. None of them runs the lines BETWEEN the functions, which is where
# the bug was and where the functions' variables come from.
#
# So this one sources the real file, whole, with GETFIT_LOAD_ONLY set: every
# module-level line executes, nothing else does, and an unbound variable is a
# failure instead of a 900-second heartbeat into /tmp.
#
#   bash scripts/test_loads_cleanly.sh

set -uo pipefail

cd "$(dirname "$0")/.."

PASS=0
FAIL=0

check() {
  local name="$1" want="$2" got="$3"
  if [[ "$got" == "$want" ]]; then
    printf '  ok   %s\n' "$name"
    PASS=$((PASS + 1))
  else
    printf '  FAIL %s: wanted %s, got %s\n' "$name" "$want" "$got"
    FAIL=$((FAIL + 1))
  fi
}

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# A token so preflight does not exit before the assignments are reached, and
# a HOME of our own so nothing touches the real state files.
printf 'not-a-real-token\n' > "$WORK/token"

load() {
  env HOME="$WORK" \
      GETFIT_LOAD_ONLY=1 \
      GETFIT_TOKEN_FILE="$WORK/token" \
      GETFIT_LOOP_LOG="$WORK/log" \
      bash -u scripts/feedback_loop.sh 2>"$WORK/err"
}

echo "the loop loads cleanly:"

load
status=$?
check "sourcing the whole script succeeds" "0" "$status"
# `grep -c` exits 1 when the count is zero, so a `|| echo 0` fallback
# appends a SECOND zero and the comparison fails on a clean run. Count the
# lines instead; absent matches give an empty file and 0.
unbound="$(grep 'unbound variable' "$WORK/err" 2>/dev/null | wc -l | tr -d ' ')"
check "no unbound variable at the module level" "0" "$unbound"
check "nothing at all on stderr" "0" \
  "$(wc -c < "$WORK/err" | tr -d ' ')"

if [[ -s "$WORK/err" ]]; then
  printf '  --- stderr ---\n'
  sed 's/^/  /' "$WORK/err"
fi

# The specific variable that was undefined, and its siblings: each must be
# set after a load, or the alarm that reads it silently never fires.
for var in UNPUSHED_STATE UNPUSHED_EVERY EXHAUSTED_STATE EXHAUSTED_EVERY; do
  value="$(env HOME="$WORK" GETFIT_LOAD_ONLY=1 GETFIT_TOKEN_FILE="$WORK/token" \
           GETFIT_LOOP_LOG="$WORK/log" bash -u -c \
           'source scripts/feedback_loop.sh; printf "%s" "${'"$var"':-}"' 2>/dev/null)"
  check "$var is set" "set" "$([[ -n "$value" ]] && echo set || echo unset)"
done

printf '\n%s passed, %s failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
