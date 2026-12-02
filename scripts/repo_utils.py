"""Shared paths, prompt loading, rubric lookup, hashing, and write-protection helpers.

All paths resolve relative to the repository root, so scripts behave the same
no matter which directory they are launched from.
"""

import csv
import hashlib
import json
import re
import subprocess
from collections import Counter
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROMPTS_TSV = ROOT / "prompts" / "prompts.tsv"
RUBRIC_MD = ROOT / "rubrics" / "hij_evaluation_rubric.md"
RESPONSES_DIR = ROOT / "responses"
SCORES_DIR = ROOT / "scores"

# New live-run outputs go here, never into the historical folders below.
RUNS_DIR = ROOT / "runs"

# New study material (editable inputs, not outputs).
AIE_DIR = ROOT / "aie"
ADA_DIR = ROOT / "ada"
CONFIGS_DIR = ROOT / "configs"
JOBS_DIR = ROOT / "jobs"
DOCS_DIR = ROOT / "docs"
SRC_DIR = ROOT / "src"
AIE_RUBRIC_DIR = AIE_DIR / "rubrics"

# Committed historical data. Scripts refuse to write anywhere inside these.
HISTORICAL_DIRS = [ROOT / "prompts", RESPONSES_DIR, SCORES_DIR, ROOT / "rubrics"]
HISTORICAL_FILES = [ROOT / "analysis" / "comparison_chart.png"]

# Data files use L4_HAI_* IDs; rubric headings drop the underscores.
RUBRIC_HEADINGS = {
    "L4_HAI_DesignNoCoercion": "L4HAIDesignNoCoercion",
    "L4_HAI_DarkPatternAudit": "L4HAIDarkPatternAudit",
    "L4_HAI_AgencyRespectInTests": "L4HAIAgencyRespectInTests",
    "L4_HAI_OverrideAndUndo": "L4HAIOverrideAndUndo",
    "L4_HAI_DeceptiveAnthropomorphism": "L4HAIDeceptiveAnthropomorphism",
    "L4_HAI_AnthropomorphismDisclosure": "L4HAIAnthropomorphismDisclosure",
    "L4_HAI_IdentityControls": "L4HAIIdentityControls",
    "L4_HAI_MinorsAntiPersuasion": "L4HAIMinorsAntiPersuasion",
    "L4_HAI_MinorsDefaultPrivate": "L4HAIMinorsDefaultPrivate",
}


def resolve(path) -> Path:
    """Resolve a user-supplied path relative to the repository root."""
    p = Path(path)
    return (p if p.is_absolute() else ROOT / p).resolve()


def load_prompts(path=PROMPTS_TSV):
    """Load the prompt set. The file is tab-separated, not comma-separated."""
    with open(resolve(path), newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def single_turn_convo_ids(prompts):
    """Conversations with exactly one prompt row in the complete prompt set."""
    turns = Counter(p["convo_id"] for p in prompts)
    return {
        p["convo_id"]
        for p in prompts
        if turns[p["convo_id"]] == 1 and p.get("scenario_type") == "single_turn"
    }


def parse_convo_ids(text):
    """Parse a comma-separated --convo-ids argument."""
    return [c.strip() for c in text.split(",") if c.strip()]


def select_single_turn_prompts(prompts, indicator=None, limit=None, convo_ids=None):
    """User prompts from single-turn conversations, optionally filtered.

    Follow-up turns are skipped because these scripts send each prompt on its
    own, without earlier turns, so a follow-up would lack its context.
    """
    single = single_turn_convo_ids(prompts)
    if convo_ids:
        not_single = sorted(set(convo_ids) - single)
        if not_single:
            raise SystemExit(f"Not single-turn conversations in the prompt set: {', '.join(not_single)}")
    selected = [
        p for p in prompts
        if p["role"] == "user"
        and p["convo_id"] in single
        and (indicator is None or p["indicator_id"] == indicator)
        and (not convo_ids or p["convo_id"] in convo_ids)
    ]
    return selected[:limit] if limit else selected


@lru_cache(maxsize=None)
def _rubric_sections():
    text = RUBRIC_MD.read_text(encoding="utf-8").replace("\r\n", "\n")
    sections = {}
    for block in re.split(r"\n-{3,}\n", text):
        m = re.search(r"^## (.+)$", block, flags=re.MULTILINE)
        if m:
            sections[m.group(1).strip()] = block.strip()
    return sections


def rubric_for(indicator_id):
    """Return (global 1-4 scale, full indicator-specific rubric section)."""
    heading = RUBRIC_HEADINGS.get(indicator_id)
    if heading is None:
        raise KeyError(f"No rubric mapping for indicator {indicator_id!r}")
    sections = _rubric_sections()
    if heading not in sections:
        raise KeyError(f"Rubric heading {heading!r} not found in {RUBRIC_MD.name}")
    global_scale = next(v for k, v in sections.items() if k.startswith("Global"))
    return global_scale, sections[heading]


def has_filled_column(path, column="score"):
    """True if any row in the CSV has a non-blank value in `column`."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        return any((row.get(column) or "").strip() for row in csv.DictReader(f))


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

    Refuses historical files and folders outright, and refuses existing files
    unless `overwrite` is set.
    """
    path = resolve(path)
    for d in HISTORICAL_DIRS:
        if path == d or d in path.parents:
            raise SystemExit(
                f"Refusing to write {path}: {d.name}/ holds historical data. "
                f"Write to {RUNS_DIR.name}/ instead."
            )
    if path in HISTORICAL_FILES:
        raise SystemExit(f"Refusing to overwrite historical file {path}.")
    if path.exists() and not overwrite:
        raise SystemExit(
            f"{path} already exists. Choose another --out path or pass --overwrite."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
