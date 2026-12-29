#!/usr/bin/env bash
# run.sh [swap] [queue] [tools] [media] [web]   all tests of these groups, or of every group. web is frames and server, which can also run alone. Made for the image from the "test" stage of the Dockerfile.
# SCRATCH is the folder for temporary files, CHAOS the seconds of random kills in the queue test, SHARDS and PARALLEL how much runs side by side. PART=0/3 runs only the first third of the media group.
set -u; cd "$(dirname "$0")" || exit 1
t=$(mktemp -d -p "${SCRATCH:-/tmp}"); trap 'rm -rf "$t"' EXIT; bad=0; names=(); pids=()
start() { local n=$1; shift; "$@" > "$t/$n.log" 2>&1 & names+=("$n"); pids+=($!); }
finish() {
  local i r
  for i in "${!pids[@]}"; do
    if wait "${pids[$i]}"; then r=ok; else r=FAILED; bad=1; fi
    echo "== ${names[$i]}: $r"; if [ $r = ok ]; then tail -n 2 "$t/${names[$i]}.log"; else tail -n 60 "$t/${names[$i]}.log"; fi
  done; names=(); pids=()
}
small() { if [ "$(nproc)" -lt 8 ]; then finish; fi; }   # one after another on a small machine, the tests have time limits
[ $# = 0 ] && set -- swap queue tools media web
for group; do
  s=$SECONDS
  case $group in
  swap)
    n=${SHARDS:-$(nproc)}; for ((k = 0; k < n; k++)); do start "swap$k" python3 test_swap.py "$t" "$k/$n"; done; finish
    start parallel python3 test_parallel.py "$t" 15; start search python3 test_search.py; finish
    start sim sim/run.sh 20; finish ;;
  queue)
    A='yesterday|storage|first pub|files|date|copy|early'; B='note|reads it|looks at it|crash|broken|race'
    start queue1 env ONLY="$A" python3 test_fleet.py "$t/q1" 0; small
    start queue2 env ONLY="^(?!.*($A))(?=.*($B))" python3 test_fleet.py "$t/q2" 0; small
    start queue3 env ONLY="^(?!.*($A|$B))" python3 test_fleet.py "$t/q3" 0; small
    start queue4 env ONLY=chaos python3 test_fleet.py "$t/q4" "${CHAOS:-20}"; finish ;;
  tools)
    start tools python3 test_tools.py "$t/tools"; start watch python3 test_watch.py "$t/watch"; start compare python3 test_compare.py "$t/compare"; finish ;;
  media)
    start media python3 test_media.py "$t/media" "${ONLY:-}"; finish ;;
  web)
    start frames python3 test_web.py "$t/frames" frames; small
    start server python3 test_web.py "$t/server" server; finish ;;
  frames | server)
    start "$group" python3 test_web.py "$t/$group" "$group"; finish ;;
  *) echo "unknown group $group"; exit 2 ;;
  esac
  echo "$group took $((SECONDS - s)) s"
done
exit $bad
