#!/usr/bin/env bash
# run.sh [seconds] [first seed]   the real swap.py on a file system in memory: workers stopped, killed or without their lock at any call, a person who acts in between.
# "LOST EDIT ONLY" is accepted: an edit within milliseconds that keeps size and date, the video itself is still there. Everything else is a failure.
cd "$(dirname "$0")" || exit 1
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT; i=0; s=${1:-40}; n=${2:-$RANDOM}
for flags in "person" "person kill" "lost person" "lost person kill" "person second reuse kill" "lost person second reuse kill" "sneaky person kill reuse" "folder person kill reuse lost"; do
  i=$((i + 1))
  # shellcheck disable=SC2086
  python3 fuzz.py ../../swap.py "$s" "$i$n" $flags > "$t/$i" 2>&1 &
done
wait; cat "$t"/*
[ "$(grep -c ' runs ' <(cat "$t"/*))" = 8 ] && ! grep -E "^ +[0-9]+ \(|Traceback" <(cat "$t"/*) | grep -qv "LOST EDIT ONLY"
