"""Shared paths, config loading, hashing, JSONL I/O and write-protection helpers.

All paths resolve relative to the repository root, so scripts behave the same
no matter which directory they are launched from.
"""

import hashlib
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The course repository's original prompt rows: the source of aie/base_items/course_repo.yaml.
PROMPTS_TSV = ROOT / "prompts" / "prompts.tsv"

# Run outputs go here (gitignored), never into the committed source data below.
RUNS_DIR = ROOT / "runs"

# Study inputs (editable, committed).
AIE_DIR = ROOT / "aie"
ADA_DIR = ROOT / "ada"
CONFIGS_DIR = ROOT / "configs"

# Committed source data. Scripts refuse to write anywhere inside these.
PROTECTED_DIRS = [ROOT / "prompts"]


def resolve(path) -> Path:
    """Resolve a user-supplied path relative to the repository root."""
    p = Path(path)
    return (p if p.is_absolute() else ROOT / p).resolve()


# ---------- hashing, provenance, and config loading ----------

def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git_commit():
    """The repository commit, marked when the working tree has uncommitted changes."""
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
        dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() + (" (uncommitted changes)" if dirty.stdout.strip() else "")
    except Exception:
        return "unknown"


def neutralize(text):
    """Stop untrusted text from opening or closing a judge's data tags."""
    return re.sub(r"<(?=\s*/?\s*(user_prompt|assistant_response|conversation|candidate_sentence|context)\b)",
                  "&lt;", text, flags=re.IGNORECASE)


def load_yaml(path):
    """Read a YAML config. Fails with the file name, because every config here is hand-edited."""
    import yaml
    p = resolve(path)
    if not p.exists():
        raise SystemExit(f"Missing config {p}. See README.md section 'Configuration'.")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise SystemExit(f"{p} is not valid YAML: {e}") from e
    if data is None:
        raise SystemExit(f"{p} is empty.")
    return data


def find_todos(obj, path=""):
    """Every place in a loaded config that still holds the literal TODO. Used by the setup checks."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += find_todos(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += find_todos(v, f"{path}[{i}]")
    elif isinstance(obj, str) and "TODO" in obj:
        out.append(path or "(root)")
    return out


# ---------- study layout under runs/ (gitignored) ----------

def study_dir(study_id):
    return RUNS_DIR / study_id


def study_paths(study_id):
    """Every directory one study writes to. Created on demand by the stage that writes it."""
    base = study_dir(study_id)
    return {
        "base": base, "inputs": base / "inputs", "generations": base / "generations",
        "logs": base / "logs", "status": base / "status", "ada": base / "ada",
        "report": base / "report", "run_A": base / "run_A", "run_B": base / "run_B",
        "run_C": base / "run_C",
    }


def run_out_dir(study_id, rubric_id):
    return study_dir(study_id) / f"run_{rubric_id}"


def read_jsonl(path):
    """Rows of an append-only JSONL file; a truncated final line (killed job) is reported, not guessed."""
    p = resolve(path)
    if not p.exists():
        return []
    rows = []
    for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            print(f"WARNING: {p}:{n} is not valid JSON (an interrupted write?); the line was skipped.")
    return rows


def append_jsonl(path, row):
    """One row, flushed, so a killed job leaves a resumable file."""
    p = resolve(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()


def check_output_path(path, overwrite=False):
    """Validate an output path and create its folder.

    Refuses the committed source data outright, and refuses existing files unless
    `overwrite` is set.
    """
    path = resolve(path)
    for d in PROTECTED_DIRS:
        if path == d or d in path.parents:
            raise SystemExit(
                f"Refusing to write {path}: {d.name}/ holds committed source data. "
                f"Write to {RUNS_DIR.name}/ instead."
            )
    if path.exists() and not overwrite:
        raise SystemExit(
            f"{path} already exists. Choose another --out path or pass --overwrite."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
