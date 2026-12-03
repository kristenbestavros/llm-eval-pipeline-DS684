#!/bin/bash
# Sourced by every job script. Do not run directly.
#
# Provides:
#   setup_env            load modules, activate the virtualenv, export HF_HOME and the
#                        offline flags, resolve STUDY_ID and the project root
#   with_model A CMD...  start a vLLM server for alias A, wait until it is ready, run CMD,
#                        and ALWAYS stop the server afterwards (even on failure or a kill)
#   log MSG              timestamped line
#   mark_done / mark_failed   write runs/<study>/status/<job>.done or .failed
#
# Module names are NOT guessed here. They are read from the `modules:` list in
# configs/scc.yaml, which scripts/00_setup.sh fills in from `module avail` on a login node.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCC_YAML="$PROJECT_ROOT/configs/scc.yaml"
JOB_NAME="${JOB_NAME:-${JOB_NAME_DEFAULT:-job}}"

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
die() { log "FATAL: $*"; exit 1; }

# Read one top-level scalar from configs/scc.yaml without needing Python (which is only
# available after the modules are loaded).
scc_value() {
  local key="$1" value
  value="$(sed -n "s/^${key}:[[:space:]]*//p" "$SCC_YAML" | head -1 | sed -e 's/[[:space:]]*#.*$//' -e 's/^["'"'"']//' -e 's/["'"'"']$//')"
  printf '%s' "$value"
}

# Read one top-level YAML list of scalars, one item per line. A trailing comment is stripped
# and a comment-only line is ignored, so `- python3/3.12.4   # 3.13 has no vLLM wheel` works.
scc_list() {
  local key="$1"
  sed -n "/^${key}:[[:space:]]*\$/,/^[^[:space:]#-]/p" "$SCC_YAML" \
    | sed -n 's/^[[:space:]]*-[[:space:]]*//p' \
    | sed -e 's/[[:space:]]*#.*$//' -e 's/[[:space:]]*$//' \
          -e 's/^["'"'"']//' -e 's/["'"'"']$//' -e '/^$/d'
}

# The `module` command is a shell function from /etc/profile.d, and a non-login shell does not
# always have it even though MODULESHOME is inherited. Job scripts use `#!/bin/bash -l`, so
# this is belt and braces -- but a missing `module` must never be mistaken for a successful
# load (see load_modules).
ensure_module_cmd() {
  if command -v module >/dev/null 2>&1; then return 0; fi
  local init
  for init in "${MODULESHOME:-}/init/bash" "${MODULESHOME:-}/init/profile.sh" \
              /etc/profile.d/modules.sh /usr/share/Modules/init/bash; do
    [ -r "$init" ] || continue
    # Every branch is spelled out with `if`: the last command of a `&&` list is still subject
    # to `set -e`, so a sourced-but-still-missing `module` would kill the job here instead of
    # reaching the explicit `return 1`.
    # shellcheck disable=SC1090
    . "$init" 2>/dev/null || true
    if command -v module >/dev/null 2>&1; then return 0; fi
  done
  return 1
}

load_modules() {
  local names name
  names="$(scc_list modules)"
  if [ -z "$names" ]; then
    die "configs/scc.yaml has an empty 'modules:' list.
Run 'bash scripts/00_setup.sh --detect-modules' on a login node to fill it in."
  fi
  if printf '%s' "$names" | grep -q 'TODO'; then
    die "configs/scc.yaml 'modules:' still contains TODO.
Run 'bash scripts/00_setup.sh --detect-modules' on a login node to fill it in."
  fi
  ensure_module_cmd || die "no 'module' command on this node, so $(printf '%s' "$names" | tr '\n' ' ')
cannot be loaded. Job scripts must start with '#!/bin/bash -l'."
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    # A failed load is fatal: carrying on would build or activate against the wrong Python
    # and fail much later, somewhere that does not name the cause.
    module load "$name" || die "module load $name failed. Check the name with 'module avail' on a
login node, then rerun 'bash scripts/00_setup.sh --detect-modules'."
    log "module: $name"
  done <<< "$names"
}

setup_env() {
  cd "$PROJECT_ROOT"
  : "${STUDY_ID:?STUDY_ID is not set. Jobs are submitted with 'qsub -v STUDY_ID=...'; see scripts/submit_all.sh}"

  local env_dir hf_home project
  env_dir="$(scc_value env_dir)"; hf_home="$(scc_value hf_home)"; project="$(scc_value project)"
  for pair in "env_dir=$env_dir" "hf_home=$hf_home" "project=$project"; do
    case "$pair" in
      *=|*=TODO) die "configs/scc.yaml: ${pair%%=*} is not set. Fill it in before submitting." ;;
    esac
  done

  log "host $(hostname)  job ${JOB_ID:-local}.${SGE_TASK_ID:-0}  study $STUDY_ID"
  log "project $project"
  load_modules

  if [ -f "$env_dir/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$env_dir/bin/activate"
  elif [ -d "$env_dir" ] && command -v conda >/dev/null 2>&1; then
    conda activate "$env_dir"
  else
    die "no Python environment at $env_dir. Run scripts/00_setup.sh on a login node first."
  fi
  log "python $(python -V 2>&1) at $(command -v python)"

  export HF_HOME="$hf_home"
  export HUGGINGFACE_HUB_CACHE="$hf_home/hub"
  # Compute nodes may have no internet. Weights and datasets are downloaded on a login node
  # by scripts/00_setup.sh, so a job that needs the network has a setup problem, and failing
  # loudly here is better than a job that silently hangs on a DNS timeout.
  export HF_HUB_OFFLINE=1
  export TRANSFORMERS_OFFLINE=1
  export TOKENIZERS_PARALLELISM=false
  export PYTHONUNBUFFERED=1
  export OMP_NUM_THREADS="${NSLOTS:-4}"

  STATUS_DIR="$PROJECT_ROOT/runs/$STUDY_ID/status"
  LOG_DIR="$PROJECT_ROOT/runs/$STUDY_ID/logs"
  mkdir -p "$STATUS_DIR" "$LOG_DIR"
  log "HF_HOME=$HF_HOME  HF_HUB_OFFLINE=1  OMP_NUM_THREADS=$OMP_NUM_THREADS"
  nvidia-smi --query-gpu=index,name,memory.total --format=csv,noheader 2>/dev/null \
    | while IFS= read -r g; do log "gpu: $g"; done || log "gpu: nvidia-smi not available"
}

# Each writes its own marker and removes the opposite one, so a job that failed and was then
# resubmitted successfully is not still reported as failed.
mark_done()   { rm -f "$STATUS_DIR/$1.failed"; : > "$STATUS_DIR/$1.done";   log "wrote status/$1.done"; }
mark_failed() { rm -f "$STATUS_DIR/$1.done";   : > "$STATUS_DIR/$1.failed"; log "wrote status/$1.failed"; }

# Any exit path records the outcome, so scripts/status.sh and the report can tell a finished
# job from one the queue killed at its wall-clock limit.
finish() {
  local code=$?
  if [ "$code" -eq 0 ]; then mark_done "$JOB_NAME"; else mark_failed "$JOB_NAME"; fi
  log "exit $code"
  exit "$code"
}

model_field() {  # model_field <alias> <field>
  python - "$1" "$2" <<'PY'
import sys, yaml, pathlib
alias, field = sys.argv[1], sys.argv[2]
root = pathlib.Path.cwd()          # setup_env cd's to the project root
cfg = yaml.safe_load(open(root / "configs/roles.yaml"))
for m in cfg.get("models") or []:
    if m["alias"] == alias:
        value = m.get(field)
        print("" if value is None else value)
        break
else:
    sys.exit(f"configs/roles.yaml has no model with alias {alias!r}")
PY
}

model_revision() {  # resolved HF commit SHA for <alias>, or "main"
  python - "$1" <<'PY'
import json, pathlib, sys, yaml
alias = sys.argv[1]
root = pathlib.Path.cwd()
cfg = yaml.safe_load(open(root / "configs/roles.yaml"))
hf_id = next((m["hf_id"] for m in cfg["models"] if m["alias"] == alias), None)
path = root / "configs/resolved_revisions.json"
sha = None
if path.exists():
    try:
        sha = ((json.loads(path.read_text()).get("models") or {}).get(hf_id) or {}).get("sha")
    except ValueError:
        sha = None
print(sha or "main")
PY
}

free_port() {
  python - <<'PY'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PY
}

wait_for_server() {  # wait_for_server <base_url> <timeout_s> <server_pid>
  local base="$1" timeout="$2" pid="$3" waited=0
  while [ "$waited" -lt "$timeout" ]; do
    if ! kill -0 "$pid" 2>/dev/null; then
      log "vLLM server exited while starting up; see the log above"
      return 1
    fi
    if python - "$base" <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1] + "/models", timeout=5) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
    then
      log "vLLM ready at $base after ${waited}s"
      return 0
    fi
    sleep 5
    waited=$((waited + 5))
    [ $((waited % 60)) -eq 0 ] && log "  still waiting for vLLM (${waited}s of ${timeout}s)"
  done
  log "vLLM did not become ready within ${timeout}s"
  return 1
}

# with_model <alias> <command...>
#
# Starts one vLLM server for one model, runs the command against it, and always stops the
# server. Models are loaded ONE AT A TIME: three 8B models will not fit on one GPU together,
# and loading them in sequence is what lets a single GPU request cover the whole job.
with_model() {
  local alias="$1"; shift
  local hf_id revision max_len quant gpus port base server_pid log_file rc=0

  hf_id="$(model_field "$alias" hf_id)"
  [ -n "$hf_id" ] && [ "$hf_id" != "TODO" ] || die "configs/roles.yaml: model $alias has no hf_id"
  revision="$(model_revision "$alias")"
  max_len="$(model_field "$alias" max_model_len)"
  quant="$(model_field "$alias" quant)"
  gpus="$(model_field "$alias" gpus)"
  port="$(free_port)"
  base="http://127.0.0.1:$port/v1"
  log_file="$LOG_DIR/vllm_${alias}_${JOB_ID:-local}_$port.log"

  local -a cmd=(vllm serve "$hf_id" --revision "$revision" --served-model-name "$alias"
                --port "$port" --host 127.0.0.1 --dtype bfloat16
                --tensor-parallel-size "${gpus:-1}")
  [ -n "$max_len" ] && [ "$max_len" != "TODO" ] && cmd+=(--max-model-len "$max_len")
  [ -n "$quant" ] && [ "$quant" != "None" ] && [ "$quant" != "null" ] && cmd+=(--quantization "$quant")

  log "starting vLLM for $alias ($hf_id @ ${revision:0:12}) on port $port"
  log "  ${cmd[*]}"
  log "  server log: $log_file"
  "${cmd[@]}" > "$log_file" 2>&1 &
  server_pid=$!

  # The trap covers every way out of this function's scope, including the queue sending
  # SIGTERM at the wall-clock limit: a leaked vLLM process would hold the GPU.
  stop_server() {
    if kill -0 "$server_pid" 2>/dev/null; then
      log "stopping vLLM for $alias (pid $server_pid)"
      kill "$server_pid" 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        kill -0 "$server_pid" 2>/dev/null || break
        sleep 2
      done
      kill -9 "$server_pid" 2>/dev/null || true
      wait "$server_pid" 2>/dev/null || true
    fi
  }
  trap stop_server RETURN INT TERM

  if ! wait_for_server "$base" "${VLLM_STARTUP_TIMEOUT:-1800}" "$server_pid"; then
    log "----- last 40 lines of $log_file -----"
    tail -40 "$log_file" || true
    stop_server
    trap - RETURN INT TERM
    return 1
  fi

  VLLM_BASE_URL="$base" "$@" || rc=$?
  stop_server
  trap - RETURN INT TERM
  return "$rc"
}
