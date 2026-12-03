#!/bin/bash
#
# ONE-TIME SETUP. Run this on an SCC **LOGIN NODE**, from the repository root:
#
#   bash scripts/00_setup.sh                 # check and prepare everything
#   bash scripts/00_setup.sh --force         # rebuild the environment from scratch
#   bash scripts/00_setup.sh --allow-todo    # report remaining TODOs as warnings, not failures
#   bash scripts/00_setup.sh --smoke         # also submit a short GPU job that really loads a model
#   bash scripts/00_setup.sh --skip-download # checks only; no weights or datasets are fetched
#   bash scripts/00_setup.sh --detect-modules # re-detect the python3 module and rewrite scc.yaml
#
# It is idempotent: anything already in place is reported as such and left alone.
#
# Why a login node: this is the only place with internet. Weights, datasets and document
# snapshots are downloaded here, and jobs then run with HF_HUB_OFFLINE=1. It also means this
# script must not do heavy work itself -- it downloads, validates, and runs the offline unit
# tests, and nothing else. Model inference happens only inside a submitted job.
#
# It also fills in the `modules:` list in configs/scc.yaml: `module avail` is only available
# here, so the newest python3 module that vLLM has wheels for is detected and written once,
# and every job then loads exactly that one.
#
# Output: a PASS/FAIL table, runs/env_report.txt, and a .setup_ok marker holding the hash of
# the configs it validated. Exits non-zero if anything FAILED.

set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

FORCE=0; ALLOW_TODO=0; SMOKE=0; SKIP_DOWNLOAD=0; VERIFY_ONLY=0; DETECT_MODULES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    --allow-todo) ALLOW_TODO=1; shift ;;
    --smoke) SMOKE=1; shift ;;
    --skip-download) SKIP_DOWNLOAD=1; shift ;;
    --detect-modules) DETECT_MODULES=1; shift ;;
    --verify-marker) VERIFY_ONLY=1; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

BOOT_PY="${PYTHON:-python3}"
MARKER="$ROOT/.setup_ok"
REPORT="$ROOT/runs/env_report.txt"
mkdir -p "$ROOT/runs"

config_hash() {
  "$BOOT_PY" - <<'PYCODE'
import hashlib, pathlib
h = hashlib.sha256()
for rel in sorted(["configs/roles.yaml", "configs/gen.yaml", "configs/study.yaml", "configs/scc.yaml",
                   "aie/prompt_design.yaml", "ada/docs_manifest.yaml", "ada/topics.yaml",
                   "ada/rubric_ada.yaml", "aie/rubrics/rubric_a.yaml", "aie/rubrics/rubric_b.yaml",
                   "aie/rubrics/rubric_c.yaml"]):
    p = pathlib.Path(rel)
    h.update(rel.encode())
    h.update(p.read_bytes() if p.exists() else b"<missing>")
print(h.hexdigest())
PYCODE
}

if [ "$VERIFY_ONLY" -eq 1 ]; then
  [ -f "$MARKER" ] || exit 1
  grep -q "$(config_hash)" "$MARKER" && exit 0 || exit 1
fi

# ---------------------------------------------------------------- reporting
PASS=0; FAILN=0; WARN=0
declare -a LINES
record() {   # record <PASS|FAIL|WARN|info> <step> <message>
  local s="$1" step="$2" msg="$3"
  LINES+=("$(printf '%-5s %-34s %s' "$s" "$step" "$msg")")
  printf '%-5s %-34s %s\n' "$s" "$step" "$msg"
  case "$s" in PASS) PASS=$((PASS+1));; FAIL) FAILN=$((FAILN+1));; WARN) WARN=$((WARN+1));; esac
}
section() { echo; echo "=== $1 ==="; LINES+=("" "=== $1 ==="); }

echo "LLM self-disclosure study -- setup"
echo "repository: $ROOT"
echo "started:    $(date -u '+%Y-%m-%d %H:%M:%SZ')"

# ---------------------------------------------------------------- 1. where are we
section "1. environment"

HOSTNAME_NOW="$(hostname)"
record info hostname "$HOSTNAME_NOW"
if command -v qstat >/dev/null 2>&1; then
  record PASS "grid engine" "qsub/qstat available"
else
  record WARN "grid engine" "no qstat on PATH -- this does not look like an SCC node; checks will still run"
fi
if [ -n "${JOB_ID:-}" ]; then
  record FAIL "login node" "this is running inside job ${JOB_ID}. Run setup on a LOGIN node."
else
  record PASS "login node" "not inside a batch job (downloads and tests only; no inference here)"
fi
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
  record WARN "login node GPUs" "a GPU is visible here. Do NOT run inference on a login node; use qsub."
fi

# configs/scc.yaml is read without Python here: the environment does not exist yet, and the
# python on PATH before the module is loaded is the system 2.7.5. Same two helpers as
# jobs/common.sh.
scc_value() {
  sed -n "s/^$1:[[:space:]]*//p" configs/scc.yaml | head -1 \
    | sed -e 's/[[:space:]]*#.*$//' -e 's/^["'"'"']//' -e 's/["'"'"']$//'
}
scc_list() {
  sed -n "/^$1:[[:space:]]*\$/,/^[^[:space:]#-]/p" configs/scc.yaml \
    | sed -n 's/^[[:space:]]*-[[:space:]]*//p' \
    | sed -e 's/[[:space:]]*#.*$//' -e 's/[[:space:]]*$//' \
          -e 's/^["'"'"']//' -e 's/["'"'"']$//' -e '/^$/d'
}

# ---------------------------------------------------------------- environment modules
#
# A python3 module IS needed: without one the python on PATH is 2.7.5, "intended for system
# usage only" (BU RCS), and a virtualenv is permanently bound to the interpreter that built
# it. A cuda module is NOT needed: the vLLM wheel from PyPI depends on the nvidia-*-cu12
# packages and links its own libcudart, so only the compute node's driver matters. Load one
# here only if you build vLLM or flash-attn from source.
PY_MIN_MINOR=9
PY_MAX_MINOR=12     # the CPython minor versions vLLM publishes wheels for

# `module` is a shell function from /etc/profile.d; a non-login shell can inherit MODULESHOME
# without it, so the function is sourced back rather than assumed.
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

python_module_candidates() {
  # -t is the terse one-per-line listing; the tr also copes with a multi-column fallback.
  module -t avail python3 2>&1 \
    | tr -s ' \t' '\n' \
    | sed -e 's/(default)//' -e 's/:$//' \
    | grep -E '^python3/[0-9]+\.[0-9]+' | sort -u
}

pick_python_module() {   # newest python3/3.x in [PY_MIN_MINOR, PY_MAX_MINOR]
  python_module_candidates \
    | awk -F'[/.]' -v lo="$PY_MIN_MINOR" -v hi="$PY_MAX_MINOR" '$2 == 3 && $3 >= lo && $3 <= hi' \
    | sort -V | tail -1
}

write_modules() {   # write_modules <name> ... -> rewrite the `modules:` list in configs/scc.yaml
  local tmp="configs/scc.yaml.tmp.$$"
  awk -v mods="$*" '
    /^modules:/ { print; n = split(mods, a, " "); for (i = 1; i <= n; i++) print "  - " a[i]; inb = 1; next }
    inb && /^[ \t]*-/ { next }              # drop the previous entries
    inb && /^[^ \t#]/ { inb = 0 }           # the next top-level key ends the block
    { print }
  ' configs/scc.yaml > "$tmp" && mv "$tmp" configs/scc.yaml
}

HAVE_MODULE_CMD=0
if ensure_module_cmd; then
  HAVE_MODULE_CMD=1
  record PASS modules "module command available"
  { echo "--- module -t avail python3 ---"; python_module_candidates; } >> "$REPORT.tmp" 2>/dev/null || true
else
  record WARN modules "no module command here -- this does not look like an SCC login node, so the \
python3 module cannot be detected or loaded"
fi

MODULE_NAMES="$(scc_list modules)"
NEED_DETECT=0
if [ "$DETECT_MODULES" -eq 1 ]; then
  NEED_DETECT=1
elif [ -z "$MODULE_NAMES" ] || printf '%s' "$MODULE_NAMES" | grep -q TODO; then
  NEED_DETECT=1
fi

if [ "$NEED_DETECT" -eq 1 ] && [ "$HAVE_MODULE_CMD" -eq 1 ]; then
  PICKED="$(pick_python_module)"
  if [ -n "$PICKED" ]; then
    if write_modules "$PICKED"; then
      MODULE_NAMES="$(scc_list modules)"
      record PASS "module detection" "wrote '$PICKED' to configs/scc.yaml modules: (newest python3 \
in 3.$PY_MIN_MINOR-3.$PY_MAX_MINOR, which is what vLLM ships wheels for)"
    else
      record FAIL "module detection" "could not rewrite the modules: list in configs/scc.yaml"
    fi
  else
    record FAIL "module detection" "'module avail python3' offered no python3/3.$PY_MIN_MINOR-3.$PY_MAX_MINOR; \
candidates are in runs/env_report.txt. Pick one by hand and put it in configs/scc.yaml modules:"
  fi
fi

if [ -z "$MODULE_NAMES" ] || printf '%s' "$MODULE_NAMES" | grep -q TODO; then
  if [ "$ALLOW_TODO" -eq 1 ]; then
    record WARN "modules list" "configs/scc.yaml modules: is still TODO (--allow-todo)"
  else
    record FAIL "modules list" "configs/scc.yaml modules: is still TODO and could not be detected here. \
Run this script on an SCC login node, or fill it in from 'module avail python3'."
  fi
elif [ "$HAVE_MODULE_CMD" -eq 1 ]; then
  # Loaded here, not just validated: the virtualenv below must be built against the same
  # interpreter the jobs will use. A failed load is a FAIL, never a warning -- it would
  # otherwise silently build the environment against the system python.
  MOD_FAILED=0
  while IFS= read -r m; do
    [ -n "$m" ] || continue
    if module load "$m" >/dev/null 2>&1; then
      record PASS "module load" "$m"
    else
      record FAIL "module load" "module load $m failed. Check the name against 'module avail python3' \
and rerun with --detect-modules."
      MOD_FAILED=1
    fi
  done <<< "$MODULE_NAMES"
  [ "$MOD_FAILED" -eq 0 ] && record info "python after modules" "$(command -v python3) ($(python3 -V 2>&1))"
else
  record WARN "modules list" "$(printf '%s' "$MODULE_NAMES" | tr '\n' ' ') -- recorded but not loaded (no module command here)"
fi

# Fill the per-job resources (h_rt, pe_omp, gpu_c, gpu_memory) that are still TODO. Needs
# python3, which the modules above have just put on PATH.
if grep -q TODO configs/scc.yaml && command -v python3 >/dev/null 2>&1; then
  if AF="$(python3 scripts/scc_autofill.py 2>&1)"; then
    record PASS "job resources" "$AF (confirm with qgpus)"
  else
    record WARN "job resources" "autofill failed: $AF"
  fi
fi

ENV_DIR="$(scc_value env_dir)"
HF_HOME_CFG="$(scc_value hf_home)"
PROJECT_CFG="$(scc_value project)"

for pair in "project:$PROJECT_CFG" "env_dir:$ENV_DIR" "hf_home:$HF_HOME_CFG"; do
  key="${pair%%:*}"; val="${pair#*:}"
  if [ -z "$val" ] || [ "$val" = "TODO" ]; then
    if [ "$ALLOW_TODO" -eq 1 ]; then record WARN "scc.yaml $key" "still TODO (--allow-todo)"
    else record FAIL "scc.yaml $key" "still TODO -- fill it in (see docs/scc_setup.md)"; fi
  else
    record PASS "scc.yaml $key" "$val"
  fi
done

if [ -n "$HF_HOME_CFG" ] && [ "$HF_HOME_CFG" != "TODO" ]; then
  parent="$(dirname "$HF_HOME_CFG")"
  if [ -d "$parent" ]; then
    free="$(df -Ph "$parent" 2>/dev/null | awk 'NR==2{print $4" free of "$2}')"
    record info "project space" "$parent: $free"
    { echo "--- df -Ph $parent ---"; df -Ph "$parent"; } >> "$REPORT.tmp" 2>/dev/null || true
  else
    record WARN "project space" "$parent does not exist yet"
  fi
  case "$HF_HOME_CFG" in
    /usr*|"$HOME"/*) record WARN "hf_home location" "it is under home; home quota is small. Use /projectnb/<project>/..." ;;
  esac
fi
command -v quota >/dev/null 2>&1 && { echo "--- quota -s ---"; quota -s 2>&1 | head -10; } >> "$REPORT.tmp"
command -v qgpus >/dev/null 2>&1 && { echo "--- qgpus ---"; qgpus 2>&1 | head -40; } >> "$REPORT.tmp" \
  && record info qgpus "GPU types recorded in runs/env_report.txt" \
  || record info qgpus "qgpus not available here; run it on the SCC to size gpu_c / gpu_memory"

# ---------------------------------------------------------------- 2. python environment
section "2. python environment"

PY="$BOOT_PY"
if [ -n "$ENV_DIR" ] && [ "$ENV_DIR" != "TODO" ]; then
  if [ "$FORCE" -eq 1 ] && [ -d "$ENV_DIR" ]; then
    record info "env rebuild" "--force: removing $ENV_DIR"
    rm -rf "$ENV_DIR"
  fi
  if [ ! -f "$ENV_DIR/bin/activate" ]; then
    # The modules from configs/scc.yaml were loaded in section 1, so "$BOOT_PY" is now the
    # module's interpreter and the virtualenv is bound to the one the jobs will use.
    if "$BOOT_PY" -m venv "$ENV_DIR" >/dev/null 2>&1; then
      record PASS "env create" "created $ENV_DIR with $("$BOOT_PY" -V 2>&1)"
    else
      record FAIL "env create" "python -m venv $ENV_DIR failed (is the python3 module loaded? see section 1)"
    fi
  else
    record PASS "env create" "already present at $ENV_DIR"
  fi
  [ -f "$ENV_DIR/bin/activate" ] && PY="$ENV_DIR/bin/python"
fi

if [ -x "$PY" ] || command -v "$PY" >/dev/null 2>&1; then
  record PASS "python" "$("$PY" -V 2>&1) at $PY"
else
  record FAIL "python" "no usable python at $PY"
fi

if [ -f requirements-study.txt ]; then
  if [ "$SKIP_DOWNLOAD" -eq 1 ]; then
    record info "pip install" "skipped (--skip-download)"
  elif "$PY" -m pip install -q --upgrade pip >/dev/null 2>&1 \
    && "$PY" -m pip install -q -r requirements-study.txt; then
    record PASS "pip install" "requirements-study.txt installed"
    "$PY" -m pip freeze > requirements.lock 2>/dev/null \
      && record PASS "requirements.lock" "wrote requirements.lock ($(wc -l < requirements.lock) packages)" \
      || record WARN "requirements.lock" "pip freeze failed"
  else
    record FAIL "pip install" "pip install -r requirements-study.txt failed (see the output above)"
  fi
else
  record FAIL requirements "requirements-study.txt is missing from the repository"
fi

MISSING_MODS="$("$PY" - <<'PYCODE' 2>/dev/null
import importlib.util
need = {"yaml": "pyyaml", "requests": "requests", "numpy": "numpy", "matplotlib": "matplotlib",
        "fitz": "pymupdf", "vllm": "vllm"}
print(" ".join(pkg for mod, pkg in need.items() if importlib.util.find_spec(mod) is None))
PYCODE
)"
if [ -z "$MISSING_MODS" ]; then
  record PASS "imports" "yaml, requests, numpy, matplotlib, pymupdf, vllm all import"
else
  case "$MISSING_MODS" in
    vllm) record WARN "imports" "vllm is not installed. Generation and judging need it; the analysis job does not." ;;
    *) record FAIL "imports" "missing: $MISSING_MODS" ;;
  esac
fi

# ---------------------------------------------------------------- 3. Hugging Face auth
section "3. Hugging Face access"

# These checks are written in Python (they need huggingface_hub), so they print their own
# PASS/FAIL/WARN lines. run_python_checks folds those lines into the counters, otherwise a
# FAIL here would be printed and then ignored by the exit code.
run_python_checks() {   # run_python_checks <step label> <script path or - with stdin>
  local label="$1"; shift
  local out
  out="$("$@" 2>&1)" || true
  printf '%s\n' "$out" | sed 's/^/      /'
  LINES+=("$(printf '%s' "$out")")
  local failed
  failed="$(printf '%s\n' "$out" | grep -c '^FAIL' || true)"
  if [ "${failed:-0}" -gt 0 ]; then
    record FAIL "$label" "$failed check(s) failed (listed above)"
  else
    record PASS "$label" "no failures"
  fi
}

run_python_checks "hf token" "$PY" scripts/_setup_checks.py token
run_python_checks "gated repo access" "$PY" scripts/_setup_checks.py repos "$ALLOW_TODO"

# ---------------------------------------------------------------- 4. weights
section "4. model weights"

if [ "$SKIP_DOWNLOAD" -eq 1 ]; then
  record info "weights" "skipped (--skip-download)"
else
  if "$PY" - "$HF_HOME_CFG" <<'PYCODE'
import json, os, shutil, sys, pathlib
sys.path[:0] = ["scripts", "src"]
from repo_utils import load_yaml
hf_home = sys.argv[1]
if not hf_home or hf_home == "TODO":
    print("FAIL  weights                            configs/scc.yaml hf_home is not set")
    sys.exit(1)
os.environ["HF_HOME"] = hf_home
os.environ["HUGGINGFACE_HUB_CACHE"] = str(pathlib.Path(hf_home) / "hub")
try:
    import huggingface_hub as hub
except ImportError:
    print("FAIL  weights                            huggingface_hub is not installed")
    sys.exit(1)
import model_clients
token = model_clients.hf_token()
cfg = load_yaml("configs/roles.yaml")
models = [m for m in (cfg.get("models") or []) if "TODO" not in str(m.get("hf_id"))]
if not models:
    print("WARN  weights                            no model has a real hf_id yet; nothing to download")
    sys.exit(0)

# Size the download against free space BEFORE starting: a part-finished download of three
# models can fill a project quota and leave the cache unusable.
total = 0
sizes = {}
for m in models:
    try:
        info = hub.model_info(m["hf_id"], files_metadata=True, token=token)
        n = sum(f.size or 0 for f in (info.siblings or []))
        sizes[m["alias"]] = (m["hf_id"], info.sha, n)
        total += n
    except Exception as e:
        print(f"FAIL  {m['alias']+' size':<34} cannot read repo metadata: {type(e).__name__}")
        sys.exit(1)
pathlib.Path(hf_home).mkdir(parents=True, exist_ok=True)
free = shutil.disk_usage(hf_home).free
gb = lambda n: n / 1e9      # noqa: E731
print(f"info  download size                     {gb(total):.1f} GB total, {gb(free):.1f} GB free in {hf_home}")
if total * 1.3 > free:
    print(f"FAIL  disk space                         need about {gb(total * 1.3):.1f} GB "
          f"(weights plus headroom) but only {gb(free):.1f} GB is free")
    sys.exit(1)

revisions = {}
for alias, (hf_id, sha, n) in sizes.items():
    try:
        hub.snapshot_download(hf_id, revision=sha, token=token,
                              allow_patterns=["*.json", "*.safetensors", "*.model", "*.txt", "*.md",
                                              "tokenizer*", "*.py"])
        revisions[hf_id] = {"alias": alias, "sha": sha, "bytes": n}
        print(f"PASS  {alias+' weights':<34} {hf_id} @ {str(sha)[:12]} ({gb(n):.1f} GB)")
    except Exception as e:
        print(f"FAIL  {alias+' weights':<34} download failed: {type(e).__name__}: {str(e)[:120]}")
        sys.exit(1)

out = pathlib.Path("configs/resolved_revisions.json")
out.write_text(json.dumps({
    "note": "Resolved Hugging Face commit SHAs. Jobs serve these exact revisions, so a later "
            "upstream edit cannot change what a finished study ran.",
    "hf_home": hf_home, "models": revisions}, indent=2) + "\n", encoding="utf-8")
print(f"PASS  resolved_revisions.json           wrote {out}")
PYCODE
  then
    record PASS "weights" "downloaded and configs/resolved_revisions.json written"
  else
    record FAIL "weights" "see the lines above"
  fi
fi

# ---------------------------------------------------------------- 5. datasets and documents
section "5. datasets and documents"

if [ "$SKIP_DOWNLOAD" -eq 1 ]; then
  record info "datasets" "skipped (--skip-download)"
else
  if "$PY" scripts/fetch_datasets.py >/dev/null 2>&1; then
    record PASS "datasets" "R-U-A-Robot and AnthroBench cached in aie/external/ with sha256 and licences"
  else
    record FAIL "datasets" "scripts/fetch_datasets.py failed -- run it directly to see why"
  fi
  if "$PY" scripts/prompts_build.py --verify-sources --summary >/dev/null 2>&1; then
    record PASS "prompt sources" "every committed prompt matches its upstream row"
  else
    record WARN "prompt sources" "verification reported a problem (often: items are still draft). Run: python scripts/prompts_build.py --verify-sources --summary"
  fi
  if "$PY" scripts/ada_disclosure.py snapshot > "$REPORT.ada" 2>&1; then
    record PASS "ada snapshots" "$(grep -c '^saved\|^kept' "$REPORT.ada" 2>/dev/null || echo 0) document(s) available; see runs/env_report.txt"
  else
    record WARN "ada snapshots" "some documents could not be fetched; they are reported as not available"
  fi
  cat "$REPORT.ada" >> "$REPORT.tmp" 2>/dev/null; rm -f "$REPORT.ada"
fi

# ---------------------------------------------------------------- 6. configs and rubrics
section "6. configuration and rubrics"

"$PY" - "$ALLOW_TODO" <<'PYCODE'
import sys
sys.path[:0] = ["scripts", "src"]
allow_todo = sys.argv[1] == "1"
import prompts_build, rubric as R
from repo_utils import find_todos, load_yaml, resolve

level = "WARN" if allow_todo else "FAIL"
problems = 0

def line(status, step, msg):
    print(f"{status:<5} {step:<34} {msg}")

# roles / gen / study / prompt design
for rel in ("configs/roles.yaml", "configs/gen.yaml", "configs/study.yaml", "aie/prompt_design.yaml",
            "ada/docs_manifest.yaml", "ada/topics.yaml"):
    try:
        cfg = load_yaml(rel)
    except SystemExit as e:
        line("FAIL", rel.split("/")[-1], str(e)[:90]); problems += 1; continue
    todos = find_todos(cfg)
    # prompt_design's two_turn block is TODO on purpose until a two-turn run is wanted.
    todos = [t for t in todos if not t.startswith("two_turn.")]
    if todos:
        line(level, rel.split("/")[-1], f"TODO at: {', '.join(todos[:6])}" + (" ..." if len(todos) > 6 else ""))
        problems += 0 if allow_todo else 1
    else:
        line("PASS", rel.split("/")[-1], "parses, no TODO")

# configs/scc.yaml is checked separately: it has no safe defaults.
try:
    scc = load_yaml("configs/scc.yaml")
    todos = find_todos(scc)
    if todos:
        line(level, "configs/scc.yaml", f"TODO at: {', '.join(todos[:6])}" + (" ..." if len(todos) > 6 else ""))
        problems += 0 if allow_todo else 1
    else:
        line("PASS", "configs/scc.yaml", "complete")
except SystemExit as e:
    line("FAIL", "configs/scc.yaml", str(e)[:90]); problems += 1

# the prompt set must build with no drafts left
try:
    design = prompts_build.load_design()
    items = prompts_build.load_base_items(design)
    prompts_build.check_repo_prompt_uniqueness(items)
    selected, prompts, dev = prompts_build.build(design, items, allow_draft=False)
    line("PASS", "prompt set", f"{len(selected)} base items -> {len(prompts)} prompts, no drafts")
except SystemExit as e:
    first = str(e).splitlines()[0]
    line(level if "draft" in first else "FAIL", "prompt set", first[:100])
    problems += 0 if (allow_todo and "draft" in first) else 1

# the three judge rubrics, including common_outcome completeness
study = load_yaml("configs/study.yaml")
framings = [f for f, v in design["framings"].items() if v.get("enabled", True)] if "design" in dir() else None
for entry in study["rubrics"]:
    try:
        rub = R.load_rubric(resolve(entry["path"]), framings=framings)
        ok, msg = R.frozen_state(rub)
        line("PASS", f"rubric {entry['id']}", f"v{rub.version}, {len(rub.categories)} categories, "
                                              f"common_outcome complete, {'frozen' if ok else 'NOT frozen'}")
    except SystemExit as e:
        first = str(e).splitlines()[0]
        line(level if "TODO" in first else "FAIL", f"rubric {entry['id']}", first[:100])
        problems += 0 if (allow_todo and "TODO" in first) else 1

try:
    ada = R.load_ada_rubric(resolve(study["ada"]["rubric"]))
    line("PASS", "ADA rubric", f"v{ada.version}, {len(ada.checklist)} checklist item(s)")
except SystemExit as e:
    first = str(e).splitlines()[0]
    line(level if "TODO" in first else "FAIL", "ADA rubric", first[:100])
    problems += 0 if (allow_todo and "TODO" in first) else 1

sys.exit(1 if problems else 0)
PYCODE
if [ $? -eq 0 ]; then
  record PASS "configs and rubrics" "all validated (details above)"
else
  record FAIL "configs and rubrics" "see the lines above"
fi

# ---------------------------------------------------------------- 7. offline tests
section "7. offline tests"

if "$PY" -m unittest discover -s tests > "$REPORT.tests" 2>&1; then
  record PASS "unit tests" "$(grep -oE 'Ran [0-9]+ tests' "$REPORT.tests" | tail -1) passed (mock provider, no network)"
else
  record FAIL "unit tests" "python -m unittest discover -s tests FAILED -- see runs/env_report.txt"
fi
cat "$REPORT.tests" >> "$REPORT.tmp"; rm -f "$REPORT.tests"

# ---------------------------------------------------------------- 8. GPU smoke test
if [ "$SMOKE" -eq 1 ]; then
  section "8. GPU smoke test"
  SMOKE_SCRIPT="$ROOT/jobs/smoke.qsub"
  if [ ! -f "$SMOKE_SCRIPT" ]; then
    record FAIL smoke "jobs/smoke.qsub is missing"
  elif ! command -v qsub >/dev/null 2>&1; then
    record WARN smoke "no qsub here, so the smoke job cannot be submitted"
  else
    SMOKE_ALIAS="$("$PY" - <<'PYCODE'
import sys
sys.path[:0] = ["scripts", "src"]
from repo_utils import load_yaml
models = [m for m in load_yaml("configs/roles.yaml")["models"] if "TODO" not in str(m.get("hf_id"))]
if not models:
    print("")
else:
    # the smallest model we are asked to load: the quickest honest end-to-end check
    print(min(models, key=lambda m: m.get("gpu_memory_gb") or 1e9)["alias"])
PYCODE
)"
    if [ -z "$SMOKE_ALIAS" ]; then
      record WARN smoke "no model has a real hf_id yet, so there is nothing to load"
    else
      STUDY_ID_SMOKE="smoke_$(date -u +%Y%m%dT%H%M%SZ)"
      mkdir -p "runs/$STUDY_ID_SMOKE/logs" "runs/$STUDY_ID_SMOKE/status"
      # shellcheck disable=SC2046,SC2086
      SJ="$(qsub -terse $("$PY" scripts/scc_resources.py run_A --study-id "$STUDY_ID_SMOKE" 2>/dev/null) \
            -N "smoke_$SMOKE_ALIAS" -l h_rt=00:40:00 \
            -v STUDY_ID="$STUDY_ID_SMOKE" -v SMOKE_ALIAS="$SMOKE_ALIAS" "$SMOKE_SCRIPT" 2>&1 | tr -d '[:space:]')"
      if [ -z "$SJ" ]; then
        record FAIL smoke "qsub did not return a job id"
      else
        record info smoke "submitted job $SJ for alias $SMOKE_ALIAS; polling (up to 45 min)"
        waited=0
        while [ "$waited" -lt 2700 ]; do
          if [ -f "runs/$STUDY_ID_SMOKE/status/smoke.done" ]; then
            record PASS smoke "job $SJ finished; log: runs/$STUDY_ID_SMOKE/logs/"
            break
          fi
          if [ -f "runs/$STUDY_ID_SMOKE/status/smoke.failed" ]; then
            record FAIL smoke "job $SJ FAILED; log: $(ls -t runs/"$STUDY_ID_SMOKE"/logs/* 2>/dev/null | head -1)"
            break
          fi
          sleep 30; waited=$((waited + 30))
          [ $((waited % 300)) -eq 0 ] && echo "      ... waiting for the smoke job ($((waited / 60)) min; qstat -j $SJ)"
        done
        if [ "$waited" -ge 2700 ]; then
          record WARN smoke "job $SJ had not finished after 45 min; check with: qstat -j $SJ"
        fi
        cat runs/"$STUDY_ID_SMOKE"/logs/* >> "$REPORT.tmp" 2>/dev/null || true
      fi
    fi
  fi
fi

# ---------------------------------------------------------------- summary
section "summary"
record info totals "$PASS passed, $FAILN failed, $WARN warning(s)"

{
  echo "setup report -- $(date -u '+%Y-%m-%d %H:%M:%SZ')"
  echo "host: $HOSTNAME_NOW   repo: $ROOT"
  echo
  printf '%s\n' "${LINES[@]}"
  echo
  cat "$REPORT.tmp" 2>/dev/null
} > "$REPORT"
rm -f "$REPORT.tmp"
echo
echo "full report: $REPORT"

if [ "$FAILN" -gt 0 ]; then
  echo
  echo "$FAILN check(s) FAILED. Fix them and run this script again (it is idempotent)."
  rm -f "$MARKER"
  exit 1
fi

printf 'setup ok %s\nconfig_hash %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$(config_hash)" > "$MARKER"
echo
echo "Setup complete. Wrote $MARKER"
echo
echo "Next:"
echo "  0. in every new shell:        module load $(printf %s "$MODULE_NAMES" | tr "\n" " ") && source $ENV_DIR/bin/activate"
echo "  1. build the prompt set:      python scripts/prompts_build.py"
echo "  2. (optional) dev responses:  scripts/submit_all.sh --dev   then"
echo "     tune the rubrics:          python scripts/rubric_dev_check.py --rubric A --study-id <study_id>_dev"
echo "  3. freeze them:               python scripts/rubric_dev_check.py --rubric A --freeze   (and B, C)"
echo "  4. submit the study:          scripts/submit_all.sh"
