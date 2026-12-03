#!/bin/bash
#
# What has finished, what is still going, and what failed.
#
#   scripts/status.sh                 # study_id from configs/study.yaml
#   scripts/status.sh my_study_id
#
# Reads the markers each job writes to runs/<study>/status/ (.done on success, .failed on
# any other exit) plus the row counts in the JSONL files, so progress is visible without
# reading logs.

set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${PYTHON:-python3}"
STUDY_ID="${1:-$("$PY" -c "import yaml;print(yaml.safe_load(open('configs/study.yaml'))['study_id'])")}"
DIR="runs/$STUDY_ID"

if [ ! -d "$DIR" ]; then
  echo "No study at $DIR. Submit one with scripts/submit_all.sh --study-id $STUDY_ID"
  exit 1
fi

echo "study: $STUDY_ID   ($DIR)"
echo

if [ -f "$DIR/jobs.json" ]; then
  echo "--- submitted jobs ---"
  "$PY" - "$DIR/jobs.json" <<'PYCODE'
import json, sys
d = json.load(open(sys.argv[1]))
print(f"  submitted {d.get('submitted_utc')}")
for name, jid in (d.get("jobs") or {}).items():
    print(f"  {name:<10} {jid}")
PYCODE
  echo
  if command -v qstat >/dev/null 2>&1; then
    echo "--- still in the queue (qstat) ---"
    qstat -u "$USER" 2>/dev/null | sed 's/^/  /' || echo "  (qstat returned nothing)"
    echo
  fi
fi

echo "--- markers ---"
shopt -s nullglob
found=0
for f in "$DIR"/status/*; do
  found=1
  printf '  %-26s %s\n' "$(basename "$f")" "$(date -u -r "$f" '+%Y-%m-%d %H:%M:%SZ' 2>/dev/null || echo '')"
done
[ "$found" -eq 0 ] && echo "  (none yet)"
echo

echo "--- row counts ---"
for f in "$DIR"/generations/*.jsonl "$DIR"/run_*/*.jsonl "$DIR"/ada/*.jsonl; do
  printf '  %-52s %7d rows\n' "${f#"$DIR"/}" "$(wc -l < "$f")"
done
[ -f "$DIR/ada/stage1_candidates.json" ] && echo "  ada/stage1_candidates.json                           present"
[ -f "$DIR/ada/ada_scores.json" ] && echo "  ada/ada_scores.json                                  present"
[ -f "$DIR/report/report.html" ] && echo "  report/report.html                                   present"
echo

failed=("$DIR"/status/*.failed)
if [ ${#failed[@]} -gt 0 ]; then
  echo "--- FAILED jobs ---"
  for f in "${failed[@]}"; do
    name="$(basename "$f" .failed)"
    echo "  $name"
    # markers are named job1_run_A; the queue's log files are <study>_run_A.o<jobid>
    key="${name#job[0-9]_}"
    logs_for=("$DIR"/logs/*_"$key".o*)
    log=""
    [ ${#logs_for[@]} -gt 0 ] && log=$(ls -t "${logs_for[@]}" | head -1)
    [ -n "$log" ] && echo "    last lines of $log:" && tail -5 "$log" | sed 's/^/      /'
  done
  echo
  echo "A job that failed still releases anything held on it, so check the markers above"
  echo "before trusting a later job's output."
fi

logs=("$DIR"/logs/*)
if [ ${#logs[@]} -gt 0 ]; then
  echo "logs: $DIR/logs/   (newest first)"
  ls -t "$DIR"/logs/ | head -8 | sed 's/^/  /'
fi
