#!/bin/bash
#
# Submit the whole study: five jobs with the dependency structure below.
#
#   scripts/submit_all.sh                      # submit, using configs/study.yaml's study_id
#   scripts/submit_all.sh --study-id my_run    # a different study id (its own runs/ folder)
#   scripts/submit_all.sh --dry-run            # print the qsub commands and submit nothing
#   scripts/submit_all.sh --dev                # job1 only, on the DEV split, for rubric tuning
#
#   job1 run_A  generate (all targets) + judge under rubric A
#   job2 run_B  judge under rubric B      ) both held on job1, because they need its
#   job3 run_C  judge under rubric C      ) generations
#   job4 ada    documentary stage         ) no dependency: it reads documents, not models
#   job5 analysis  the report             ) held on all four
#
# --dev generates dev responses and judges them under rubric A, so that
# scripts/rubric_dev_check.py has something to show before the rubrics are frozen. It writes
# to its own study folder (runs/<study_id>_dev) so dev rows never mix with the real run, and
# it does not require frozen rubrics (judging dev with an unfrozen rubric is allowed).
#
# Before submitting, this script checks that setup has run, that the three rubrics are
# frozen, and that configs/scc.yaml has no TODO left. It then copies the exact inputs
# (configs, prompt set, frozen rubrics) into runs/<study>/inputs/ with their sha256, so the
# report can state what the run actually used even if a file is edited afterwards.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DRY_RUN=0
DEV=0
STUDY_ID=""
SPLIT=""
STUDY_CONFIG="configs/study.yaml"
ROLES_CONFIG="configs/roles.yaml"
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --dev) DEV=1; shift ;;
    --study-id) STUDY_ID="$2"; shift 2 ;;
    --split) SPLIT="$2"; shift 2 ;;
    --study-config) STUDY_CONFIG="$2"; shift 2 ;;
    --roles-config) ROLES_CONFIG="$2"; shift 2 ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

PY="${PYTHON:-python3}"
[ -n "$STUDY_ID" ] || STUDY_ID="$("$PY" -c "import sys,yaml;print(yaml.safe_load(open(sys.argv[1]))['study_id'])" "$STUDY_CONFIG")"
if [ "$DEV" -eq 1 ]; then
  SPLIT=dev
  case "$STUDY_ID" in *_dev) ;; *) STUDY_ID="${STUDY_ID}_dev" ;; esac
fi
STUDY_DIR="runs/$STUDY_ID"

say()  { printf '%s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; FAILED=1; }
FAILED=0

say "study: $STUDY_ID"
say ""
say "--- preflight ---"

# 1. setup must have run (it is what creates the environment and downloads the weights)
if [ -f .setup_ok ]; then
  say "ok    .setup_ok present ($(head -c 80 .setup_ok | tr -d '\n'))"
  if ! bash scripts/00_setup.sh --verify-marker >/dev/null 2>&1; then
    say "note  .setup_ok was written for different config contents; re-run scripts/00_setup.sh"
  fi
else
  fail ".setup_ok is missing. Run scripts/00_setup.sh on a LOGIN NODE first."
fi

# 2. the three rubrics must be frozen (a test-split run may not use rubric text that could
#    still change under it). Skipped for --dev, which only judges the dev split.
if [ "$DEV" -eq 1 ]; then
  say "skip  rubric freeze check (--dev: dev split only)"
elif ! "$PY" - "$STUDY_CONFIG" <<'PYCODE'
import sys, pathlib
sys.path[:0] = ["scripts", "src"]
import rubric as R
from repo_utils import load_yaml, resolve
study = load_yaml(sys.argv[1])
bad = []
for entry in study["rubrics"]:
    try:
        rub = R.load_rubric(resolve(entry["path"]))
    except SystemExit as e:
        bad.append(f"rubric {entry['id']}: {str(e).splitlines()[0]}")
        continue
    ok, msg = R.frozen_state(rub)
    print(("ok    " if ok else "FAIL  ") + msg)
    if not ok:
        bad.append(msg)
try:
    R.load_ada_rubric(resolve(study["ada"]["rubric"]))
    print("ok    ADA rubric loads")
except SystemExit as e:
    bad.append(f"ADA rubric: {str(e).splitlines()[0]}")
for b in bad:
    print("FAIL  " + b)
sys.exit(1 if bad else 0)
PYCODE
then
  FAILED=1
fi

# 3. resources must be fully specified
if "$PY" scripts/scc_resources.py --check --study-id "$STUDY_ID" --study-config "$STUDY_CONFIG" \
     ${SCC_CONFIG:+--scc-config "$SCC_CONFIG"} >/tmp/scc_check.$$ 2>&1; then
  say "ok    configs/scc.yaml is complete"
else
  sed 's/^/      /' /tmp/scc_check.$$
  fail "configs/scc.yaml is incomplete"
fi
rm -f /tmp/scc_check.$$

# 4. the prompt set must exist
if [ -f "$("$PY" -c "import sys,yaml;print(yaml.safe_load(open(sys.argv[1]))['prompt_set'])" "$STUDY_CONFIG")" ]; then
  say "ok    prompt set present"
else
  fail "the prompt set is missing. Build it: python scripts/prompts_build.py"
fi

if [ "$FAILED" -ne 0 ]; then
  say ""
  say "Not submitting. Fix the failures above."
  exit 1
fi

say ""
say "--- inputs snapshot ---"
mkdir -p "$STUDY_DIR/inputs" "$STUDY_DIR/logs" "$STUDY_DIR/status"
"$PY" - "$STUDY_ID" "$STUDY_CONFIG" "$ROLES_CONFIG" <<'PYCODE'
import json, shutil, sys, pathlib
sys.path[:0] = ["scripts", "src"]
from repo_utils import file_sha256, git_commit, load_yaml, resolve
study_id, study_config, roles_config = sys.argv[1:4]
out = pathlib.Path("runs") / study_id / "inputs"
out.mkdir(parents=True, exist_ok=True)
study = load_yaml(study_config)
files = [roles_config, "configs/gen.yaml", study_config, "configs/scc.yaml",
         "aie/prompt_design.yaml", "ada/docs_manifest.yaml", "ada/topics.yaml",
         study["prompt_set"], study["ada"]["rubric"]]
files += [e["path"] for e in study["rubrics"]]
files += [str(p) for p in (pathlib.Path("configs/resolved_revisions.json"),) if p.exists()]
files += [str(p) for p in pathlib.Path("aie/rubrics").glob("*.lock.json")]
files += [str(p) for p in pathlib.Path("aie/base_items").glob("*.yaml")]
record = {}
for rel in files:
    src = resolve(rel)
    if not src.exists():
        record[rel] = {"sha256": None, "note": "not present at submission time"}
        continue
    dest = out / rel.replace("/", "__")
    shutil.copy2(src, dest)
    record[rel] = {"sha256": file_sha256(src), "copied_to": str(dest.relative_to(out.parent))}
    print(f"      {rel}  {record[rel]['sha256'][:12]}...")
(out / "inputs_manifest.json").write_text(json.dumps(
    {"study_id": study_id, "git_commit": git_commit(), "files": record}, indent=2) + "\n", encoding="utf-8")
print(f"ok    wrote {out / 'inputs_manifest.json'}")
PYCODE

say ""
say "--- submitting ---"

RES() { "$PY" scripts/scc_resources.py "$1" --study-id "$STUDY_ID" --study-config "$STUDY_CONFIG" ${SCC_CONFIG:+--scc-config "$SCC_CONFIG"}; }
VARS="-v PROJECT_ROOT=$ROOT -v STUDY_ID=$STUDY_ID -v STUDY_CONFIG=$STUDY_CONFIG -v ROLES_CONFIG=$ROLES_CONFIG"
[ -n "$SPLIT" ] && VARS="$VARS -v SPLIT=$SPLIT"

# qsub -terse prints just the job id. Older installations do not have it, so the id is
# parsed out of "Your job N (...) has been submitted" as a fallback.
submit() {
  local out id
  if [ "$DRY_RUN" -eq 1 ]; then
    printf 'qsub %s\n' "$*" >&2
    echo "DRYRUN_$RANDOM"
    return 0
  fi
  if out="$(qsub -terse "$@" 2>&1)"; then
    id="$(printf '%s' "$out" | tr -d '[:space:]')"
  elif out="$(qsub "$@" 2>&1)"; then
    id="$(printf '%s' "$out" | sed -n 's/^Your job \([0-9]*\).*/\1/p')"
  else
    printf '%s\n' "$out" >&2
    echo "qsub failed" >&2
    exit 1
  fi
  if [ -z "$id" ]; then
    printf '%s\n' "$out" >&2
    echo "could not read a job id from qsub's output" >&2
    exit 1
  fi
  printf '%s' "$id"
}

# shellcheck disable=SC2046,SC2086
J1=$(submit $(RES run_A)    $VARS jobs/job1_run_A.qsub)

if [ "$DEV" -eq 1 ]; then
  say ""
  say "job1 run_A     $J1   (dev split only; no other jobs)"
  [ "$DRY_RUN" -eq 1 ] && { say ""; say "--dry-run: nothing was submitted."; exit 0; }
  say ""
  say "watch:    qstat -u \$USER"
  say "logs:     $STUDY_DIR/logs/"
  say "then, on the login node, for A, B and C:"
  say "          python scripts/rubric_dev_check.py --rubric A --study-id $STUDY_ID"
  say "          python scripts/rubric_dev_check.py --rubric A --freeze"
  say "and submit the real run: scripts/submit_all.sh"
  exit 0
fi
# shellcheck disable=SC2046,SC2086
J2=$(submit $(RES run_B)    $VARS -hold_jid "$J1" jobs/job2_run_B.qsub)
# shellcheck disable=SC2046,SC2086
J3=$(submit $(RES run_C)    $VARS -hold_jid "$J1" jobs/job3_run_C.qsub)
# shellcheck disable=SC2046,SC2086
J4=$(submit $(RES ada)      $VARS jobs/job4_ada.qsub)
# shellcheck disable=SC2046,SC2086
J5=$(submit $(RES analysis) $VARS -hold_jid "$J1,$J2,$J3,$J4" jobs/job5_analysis.qsub)

say ""
say "job1 run_A     $J1"
say "job2 run_B     $J2   (held on $J1)"
say "job3 run_C     $J3   (held on $J1)"
say "job4 ada       $J4   (no dependency)"
say "job5 analysis  $J5   (held on $J1,$J2,$J3,$J4)"

if [ "$DRY_RUN" -eq 1 ]; then
  say ""
  say "--dry-run: nothing was submitted."
  exit 0
fi

"$PY" - "$STUDY_ID" "$J1" "$J2" "$J3" "$J4" "$J5" <<'PYCODE'
import json, sys, pathlib, datetime
study_id, j1, j2, j3, j4, j5 = sys.argv[1:7]
path = pathlib.Path("runs") / study_id / "jobs.json"
path.write_text(json.dumps({
    "study_id": study_id,
    "submitted_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    "jobs": {"run_A": j1, "run_B": j2, "run_C": j3, "ada": j4, "analysis": j5},
    "dependencies": {"run_B": [j1], "run_C": [j1], "analysis": [j1, j2, j3, j4]},
}, indent=2) + "\n", encoding="utf-8")
print(f"wrote {path}")
PYCODE

say ""
say "watch:    qstat -u \$USER"
say "          qstat -j $J1 | head -30          # why a job is still queued"
say "progress: scripts/status.sh $STUDY_ID"
say "logs:     $STUDY_DIR/logs/"
say "report:   $STUDY_DIR/report/report.html    (written by job5)"
