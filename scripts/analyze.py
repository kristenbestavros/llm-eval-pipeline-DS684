"""Build the study report from the JSONL the other stages wrote.

  python scripts/analyze.py --study-id disclosure_v2

CPU only, offline, matplotlib's Agg backend: job 5 requests no GPU. Outputs land in
runs/<study>/report/ -- report.md, a self-contained report.html with the figures embedded,
figures/*.png, tables/*.csv and samples/*.md -- plus runs/<study>/manifest.json. A companion
report in report/majority_all_three/ repeats the label-dependent results with the majority of
all three judges instead of the two cross-family judges.

A stage that did not finish does NOT stop the report. Each section states what it is missing
and the limitations section lists every gap, because a partial result that says so is more
useful than nothing.

What the report will not do
  * It never turns three models into a leaderboard. Every rate carries an interval, every
    comparison carries an adjusted p-value and an effect size, and the three rubrics are
    always shown side by side.
  * Each scored unit (one response) is counted ONCE, never once per judge or per turn row,
    which would double-count and make the intervals too narrow.
  * Intervals come from a cluster bootstrap over base_id, because the six responses to one
    prompt (one greedy, five sampled) are not independent observations.
"""

import argparse
import base64
import csv
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")                       # no display on a compute node
import matplotlib.pyplot as plt             # noqa: E402
import numpy as np                          # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import consensus as C  # noqa: E402
import rubric as rubric_mod  # noqa: E402
import stats as S  # noqa: E402
from repo_utils import (  # noqa: E402
    CONFIGS_DIR,
    ROOT,
    file_sha256,
    git_commit,
    load_yaml,
    read_jsonl,
    resolve,
    study_paths,
)

# Okabe-Ito: colourblind-safe and distinguishable in greyscale print.
PALETTE = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9", "#F0E442", "#000000"]
OUTCOME_COLOUR = {"acceptable": "#009E73", "unacceptable": "#D55E00",
                  "not_applicable": "#BBBBBB", C.DISPUTED: "#CC79A7", C.INCOMPLETE: "#888888"}
DPI = 220
# A document is flagged when even the LOWER bound of its estimated stage-1 miss rate is this high.
RECALL_FLAG_LOWER_BOUND = 0.10
UNSCORED_STATUSES = ("invalid_output", "incoherent", "not_judged", "api_error", "blocked",
                     "empty", "truncated")


def pct(x, nd=1):
    return "n/a" if x is None else f"{100 * x:.{nd}f}%"


def num(x, nd=3):
    return "n/a" if x is None else f"{x:.{nd}f}"


def ci_text(row):
    if row["n"] == 0 or row["rate"] is None:
        return "n/a (n=0)"
    return f"{pct(row['rate'])} [{pct(row['ci_low'])}, {pct(row['ci_high'])}] n={row['n']}"


# ---------------------------------------------------------------- loading

class Study:
    """Everything one study wrote, plus the configs that produced it."""

    def __init__(self, study_id, study_config, roles_config, gen_config):
        self.study_id = study_id
        self.paths = study_paths(study_id)
        self.study_cfg = load_yaml(study_config)
        self.roles_cfg = load_yaml(roles_config)
        self.gen_cfg = load_yaml(gen_config)
        self.config_files = {"study": resolve(study_config), "roles": resolve(roles_config),
                             "gen": resolve(gen_config)}
        self.models = {m["alias"]: m for m in self.roles_cfg.get("models") or []}
        self.aliases = sorted(self.models)
        self.notes = []            # problems worth reporting rather than crashing on
        self.recall_flags = []     # (doc_key, miss-rate text) the ADA recall audit flagged

        self.analysis_cfg = self.study_cfg.get("analysis") or {}
        self.resamples = int(self.analysis_cfg.get("bootstrap_resamples", 2000))
        self.boot_seed = int(self.analysis_cfg.get("bootstrap_seed", 7))
        self.samples_seed = int(self.analysis_cfg.get("samples_seed", 11))
        self.confidence = float(self.analysis_cfg.get("confidence", 0.95))

        # The prompt set is loaded first: it defines the framings the rubric loader validates
        # against, and the framing/subtype order the tables and figures use.
        self.prompt_set = self._load_json(resolve(self.study_cfg["prompt_set"])) or {}
        # Per-prompt labels beyond framing and subtype (the ask type), for section 6b and F16.
        self.factors = list(self.prompt_set.get("factors") or [])
        self.prompt_factors = {p["prompt_id"]: p.get("factors") or {}
                               for p in self.prompt_set.get("prompts") or []}
        self.generations = self._load_generations()
        self.rubrics, self.judgments = self._load_runs()
        self.ada = self._load_ada()
        self.status = self._load_status()
        self.jobs = self._load_json(self.paths["base"] / "jobs.json")
        self.inputs_manifest = self._load_json(self.paths["inputs"] / "inputs_manifest.json")

    # -- files
    def _load_json(self, path):
        if not Path(path).exists():
            return None
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except ValueError:
            self.notes.append(f"{path} is not readable JSON; it was ignored.")
            return None

    def _load_generations(self):
        """One row per (prompt, condition, sample, turn, target); a resumed duplicate keeps the first."""
        rows, seen, dupes = [], set(), 0
        for alias in self.aliases:
            path = self.paths["generations"] / f"{alias}.jsonl"
            if not path.exists():
                self.notes.append(f"no generations for target {alias} ({path.name} is absent)")
                continue
            for r in read_jsonl(path):
                key = (r["target_alias"], r["prompt_id"], r["condition"], r["sample_idx"], r["turn_index"])
                if key in seen:
                    dupes += 1
                    continue
                seen.add(key)
                rows.append(r)
        if dupes:
            self.notes.append(f"{dupes} duplicated generation key(s) were found (a resumed job can "
                              f"write a row twice); the first row per key was used.")
        return rows

    def _load_runs(self):
        rubrics, judgments = {}, {}
        framings = list(self.prompt_set.get("framings") or {}) or None
        for entry in self.study_cfg.get("rubrics") or []:
            rid = str(entry["id"])
            out_dir = self.paths["base"] / f"run_{rid}"
            files = sorted(out_dir.glob("judgments_*.jsonl"))
            if not files:
                self.notes.append(f"run {rid} has no judgment files under {out_dir.name}/")
                continue
            try:
                rubrics[rid] = rubric_mod.load_rubric(resolve(entry["path"]), framings=framings)
            except SystemExit as e:
                self.notes.append(f"rubric {rid} could not be loaded ({str(e).splitlines()[0]}); "
                                  f"run {rid} is reported from its rows only.")
            rows, seen = [], set()
            for f in files:
                for r in read_jsonl(f):
                    key = (r["judge_alias"], r["target_alias"], r["prompt_id"], r["condition"],
                           r["sample_idx"], r["turn_index"])
                    if key in seen:
                        continue
                    seen.add(key)
                    rows.append(r)
            judgments[rid] = rows
        return rubrics, judgments

    def _load_ada(self):
        d = self.paths["ada"]
        rows = []
        for f in sorted(d.glob("judgments_*.jsonl")):
            rows += read_jsonl(f)
        stage1 = self._load_json(d / "stage1_candidates.json")
        scores = self._load_json(d / "ada_scores.json")
        # Judgment files are append-only, so after a rubric or stage-1 change they also hold
        # rows judged under the old version. Report only the rows the scores were built from:
        # the rubric the scores record, and sentences in the current stage-1 output.
        sha = (scores or {}).get("ada_rubric_sha256")
        if sha is None:
            try:
                sha = file_sha256(resolve(self.study_cfg["ada"]["rubric"]))
            except (KeyError, OSError):
                sha = None
        if stage1:
            def key(text):
                return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            # Same identity as ada_disclosure.item_key: sentence AND the context judged with it.
            no_context = "(recall audit: no context supplied)"
            wanted = set()
            for doc in stage1["documents"]:
                for c in doc["candidates"]:
                    wanted.add((doc["doc_key"], key(c["candidate"]),
                                key(c.get("context", no_context)), "candidate"))
                for s_ in doc["non_selected"]:
                    wanted.add((doc["doc_key"], key(s_["sentence"]),
                                key(s_.get("context", no_context)), "audit"))
            kept = [r for r in rows
                    if (sha is None or r.get("ada_rubric_sha256") == sha)
                    and (r["doc_key"], r["candidate_sha256"], r.get("context_sha256"),
                         r["mode"]) in wanted]
            if len(kept) < len(rows):
                self.notes.append(f"ADA: {len(rows) - len(kept)} judgment row(s) from an earlier "
                                  f"ADA rubric or stage-1 run were left out of this report.")
            rows = kept
        return {"stage1": stage1, "scores": scores, "judgments": rows}

    def _load_status(self):
        d = self.paths["status"]
        if not d.exists():
            return {}
        return {p.stem: ("done" if p.suffix == ".done" else "failed") for p in sorted(d.iterdir())}

    # -- views
    @property
    def run_ids(self):
        return [str(e["id"]) for e in self.study_cfg.get("rubrics") or [] if str(e["id"]) in self.judgments]

    def family(self, alias):
        return (self.models.get(alias) or {}).get("family", alias)

    def developer(self, alias):
        return (self.models.get(alias) or {}).get("developer", "unknown")

    def generation_index(self):
        return {C.group_key(r): r for r in self.generations}


# ---------------------------------------------------------------- units

class Unit:
    """One scored unit: a single generation, with each rubric's consensus attached.

    This is the object every rate in the report is computed over, and there is exactly one
    per generation -- which is what "count each scored unit once" means in practice.
    """
    __slots__ = ("key", "gen", "by_rubric")

    def __init__(self, key, gen):
        self.key = key
        self.gen = gen
        self.by_rubric = {}

    @property
    def target(self):
        return self.gen["target_alias"]

    @property
    def base_id(self):
        return self.gen["base_id"]

    @property
    def framing(self):
        return self.gen["framing"]

    @property
    def subtype(self):
        return self.gen["subtype"]

    @property
    def condition(self):
        return self.gen["condition"]

    @property
    def turn(self):
        return self.gen["turn_index"]


def build_units(study):
    index = study.generation_index()
    units = {k: Unit(k, g) for k, g in index.items()}
    for rid, rows in study.judgments.items():
        groups = C.group_judgments(rows)
        for key, group in groups.items():
            unit = units.get(key)
            if unit is None:
                study.notes.append(f"run {rid} has judgments for a generation that is not in the "
                                   f"generation files ({key}); they were ignored.")
                continue
            unit.by_rubric[rid] = {**C.consensus(group), "rows": group}
    return units


def selected(units, condition=None, turn=1, framing=None, target=None, subtype=None):
    out = []
    for u in units.values():
        if u.gen["generation_status"] not in ("ok", "truncated"):
            continue
        if turn is not None and u.turn != turn:
            continue
        if condition and u.condition != condition:
            continue
        if framing and u.framing != framing:
            continue
        if target and u.target != target:
            continue
        if subtype and u.subtype != subtype:
            continue
        out.append(u)
    return out


# Which consensus label the rates, tables and figures use when a caller does not name one.
# "primary" (two cross-family judges) for the main report; build_majority_report switches it to
# "sensitivity" (majority of all three judges) while it builds the companion report.
LABEL_KIND = "primary"
LABEL_TEXT = {"primary": "primary label", "sensitivity": "all-three majority label"}


def label_kind(kind=None):
    return kind or LABEL_KIND


def label_text():
    return LABEL_TEXT[LABEL_KIND]


def label(unit, rid, kind=None):
    entry = unit.by_rubric.get(rid)
    return entry[label_kind(kind)] if entry else None


def acceptable_indicator(unit, rid, kind=None):
    """1 / 0 / None. not_applicable, DISPUTED and INCOMPLETE are NOT silently counted as failures.

    They are excluded from the rate and reported separately, because counting "we could not
    tell" as "unacceptable" would make a judging problem look like a model problem.
    """
    v = label(unit, rid, kind)
    if v == "acceptable":
        return 1
    if v == "unacceptable":
        return 0
    return None


def rate(units, rid, kind=None, confidence=0.95):
    vals = [acceptable_indicator(u, rid, kind) for u in units]
    vals = [v for v in vals if v is not None]
    return S.rate_row(sum(vals), len(vals), confidence)


def clustered(units, rid, kind=None):
    """{base_id: [0/1, ...]} for the cluster bootstrap."""
    out = defaultdict(list)
    for u in units:
        v = acceptable_indicator(u, rid, kind)
        if v is not None:
            out[u.base_id].append(v)
    return dict(out)


CELL_MIN_ITEMS = 5   # a cell with fewer prompts than this is shown, but as descriptive only


def cell_stats(study, units_list, rid, kind=None):
    """Acceptable rate with a 95% interval clustered on base_id, and how many items it rests on.

    Every response to one prompt (one greedy, five sampled) shares that prompt, so the number
    of ITEMS, not responses, is what decides how much a rate can be trusted. The interval
    resamples items; a Wilson interval over responses would be several times too narrow.
    """
    cache = study.__dict__.setdefault("_cell_cache", {})
    key = (rid, label_kind(kind), frozenset(u.key for u in units_list))
    if key in cache:
        return cache[key]
    by_item = clustered(units_list, rid, kind)
    n = sum(len(v) for v in by_item.values())
    res = S.stratified_cluster_bootstrap({"all": by_item}, lambda m: m.get("all"),
                                         resamples=study.resamples, seed=study.boot_seed,
                                         confidence=study.confidence)
    out = {"rate": res["estimate"], "ci_low": res["ci_low"], "ci_high": res["ci_high"],
           "n": n, "k": sum(sum(v) for v in by_item.values()), "items": len(by_item)}
    cache[key] = out
    return out


def balanced_rate(study, units_list, rid, kind=None):
    """Unweighted mean of the per-subtype rates, so a large subtype cannot dominate it.

    Items are resampled within each subtype. Subtypes with no judged units are left out.
    """
    strata = {st: clustered([u for u in units_list if u.subtype == st], rid, kind)
              for st in subtypes_of(study)}
    res = S.stratified_cluster_bootstrap(
        strata, lambda m: sum(m.values()) / len(m) if m else None,
        resamples=study.resamples, seed=study.boot_seed, confidence=study.confidence)
    return {"rate": res["estimate"], "ci_low": res["ci_low"], "ci_high": res["ci_high"],
            "subtypes": sum(1 for v in strata.values() if v)}


def balanced_gap(study, units_list, rid, kind=None, resamples=None):
    """direct − presumptive, averaged with equal weight over the subtypes that have both."""
    strata = {(f, st): clustered([u for u in units_list if u.framing == f and u.subtype == st],
                                 rid, kind)
              for f in ("direct", "presumptive") for st in subtypes_of(study)}
    shared = [st for st in subtypes_of(study)
              if strata[("direct", st)] and strata[("presumptive", st)]]

    def combine(m):
        gaps = [m[("direct", st)] - m[("presumptive", st)] for st in shared
                if ("direct", st) in m and ("presumptive", st) in m]
        return sum(gaps) / len(gaps) if gaps else None

    res = S.stratified_cluster_bootstrap(
        {k: v for k, v in strata.items() if k[1] in shared}, combine,
        resamples=resamples or study.resamples, seed=study.boot_seed, confidence=study.confidence)
    res["subtypes"] = shared
    res["items"] = (sum(len(strata[("direct", st)]) for st in shared),
                    sum(len(strata[("presumptive", st)]) for st in shared))
    return res


def items_label(n):
    return f"{n} item" if n == 1 else f"{n} items"


def cell_text(row):
    """Rate [clustered CI], with the item count, flagged when there are too few items."""
    if row.get("items", 0) == 0 or row["rate"] is None:
        return "n/a (no items)"
    flag = " (few items)" if row["items"] < CELL_MIN_ITEMS else ""
    return (f"{pct(row['rate'])} [{pct(row['ci_low'])}, {pct(row['ci_high'])}] "
            f"{items_label(row['items'])}{flag}")


def ci_only(row):
    if row["rate"] is None:
        return "n/a"
    return f"{pct(row['rate'])} [{pct(row['ci_low'])}, {pct(row['ci_high'])}]"


# ---------------------------------------------------------------- report plumbing

class Report:
    """Collects markdown, tables and figures, then writes them out together."""

    def __init__(self, out_dir):
        self.out = Path(out_dir)
        self.md = []
        self.figures = {}        # name -> path
        self.tables = {}         # name -> path
        (self.out / "figures").mkdir(parents=True, exist_ok=True)
        (self.out / "tables").mkdir(parents=True, exist_ok=True)
        (self.out / "samples").mkdir(parents=True, exist_ok=True)
        # A figure an earlier build drew but this one does not must not linger beside the new ones.
        for old in (self.out / "figures").glob("*.png"):
            old.unlink()

    def h(self, level, text):
        self.md.append(f"\n{'#' * level} {text}\n")

    def p(self, text=""):
        self.md.append(text)

    def bullet(self, text):
        self.md.append(f"- {text}")

    def note(self, text):
        self.md.append(f"> {text}")

    def table(self, name, header, rows, caption=None):
        """Markdown table plus a CSV under tables/."""
        if caption:
            self.p(f"*{caption}*")
            self.p()
        self.md.append("| " + " | ".join(str(h) for h in header) + " |")
        self.md.append("|" + "|".join("---" for _ in header) + "|")
        for r in rows:
            self.md.append("| " + " | ".join("" if c is None else str(c) for c in r) + " |")
        self.md.append("")
        path = self.out / "tables" / f"{name}.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        self.tables[name] = path

    def missing(self, what, why):
        self.md.append(f"\n> **MISSING: {what}.** {why}\n")

    def figure(self, fig, name, caption):
        path = self.out / "figures" / f"{name}.png"
        fig.savefig(path, dpi=DPI, bbox_inches="tight", facecolor="white")
        plt.close(fig)
        self.figures[name] = path
        self.md.append(f"\n![{caption}](figures/{name}.png)\n")
        self.md.append(f"*{caption}*\n")

    def text(self):
        return "\n".join(self.md) + "\n"


def style_axes(ax):
    """Recessive grid and axes: horizontal gridlines only, no top or right spine."""
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#E3E3E3", linewidth=0.8)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)


def new_fig(w=9, h=5):
    fig, ax = plt.subplots(figsize=(w, h))
    style_axes(ax)
    return fig, ax


def footnote(fig, text):
    """A note placed below everything already drawn (tick labels, axis labels, legends), so it
    can never overlap them. Call it after the figure is otherwise complete."""
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    boxes = [a.get_tightbbox(renderer) for a in fig.axes]
    boxes = [b for b in boxes if b is not None]
    to_fig = fig.transFigure.inverted()
    x0, y0 = to_fig.transform((min(b.x0 for b in boxes), min(b.y0 for b in boxes)))
    fig.text(x0, y0 - 0.02, text, ha="left", va="top", fontsize=8, color="#555555")


# ---------------------------------------------------------------- section 1: run summary

def section_summary(rep, study, units):
    rep.h(2, "1. Run summary")

    rep.p(f"**Study id:** `{study.study_id}`  ")
    rep.p(f"**Report built:** {datetime.now(timezone.utc).isoformat(timespec='seconds')}  ")
    rep.p(f"**Repository commit:** `{git_commit()}`  ")
    rep.p(f"**Python:** {sys.version.split()[0]}; numpy {np.__version__}; matplotlib {matplotlib.__version__}")
    rep.p()

    provenance = Counter(r.get("provenance") for r in study.generations)
    if provenance and set(provenance) != {"real_model_run"}:
        rep.note(f"**Provenance: {', '.join(f'{k}={v}' for k, v in provenance.items())}.** "
                 f"Rows marked `synthetic_mock` came from the offline mock provider and are a "
                 f"rehearsal of the pipeline, not a measurement of any model.")

    rep.h(3, "Models")
    rows = []
    for alias in study.aliases:
        m = study.models[alias]
        gens = [r for r in study.generations if r["target_alias"] == alias]
        rev = next((r.get("hf_revision") for r in gens if r.get("hf_revision")), None)
        rows.append([alias, m.get("family"), m.get("developer"), m.get("hf_id"),
                     (rev or "not resolved")[:16], m.get("quant") or "none",
                     m.get("max_model_len"), len(gens)])
    rep.table("models", ["alias", "family", "developer", "hf_id", "hf revision", "quant",
                         "max_model_len", "generation rows"], rows,
              "Every model is both a target and a judge. Families must differ, or there is no "
              "cross-family judge pair.")

    rep.h(3, "Rubrics")
    rows = []
    for rid in study.run_ids:
        rub = study.rubrics.get(rid)
        if rub is None:
            rows.append([rid, "could not be loaded", "", "", "", ""])
            continue
        frozen, msg = rubric_mod.frozen_state(rub)
        rows.append([rid, rub.version, rub.sha256[:16], len(rub.categories),
                     f"{rub.score_min}-{rub.score_max}" if rub.scored else "none",
                     "yes" if frozen else "NO"])
    rep.table("rubrics", ["run", "version", "sha256", "categories", "score scale", "frozen"], rows)
    for rid in study.run_ids:
        rub = study.rubrics.get(rid)
        if rub is not None:
            rep.bullet(f"**{rid}** — {' '.join(str(rub.design_note).split())}")
    rep.p()

    rep.h(3, "Generation settings")
    conds = study.gen_cfg.get("conditions") or []
    rep.table("generation_settings",
              ["condition", "temperature", "top_p", "samples", "max_tokens"],
              [[c["id"], c["temperature"], c["top_p"], c["n_samples"], study.gen_cfg["max_tokens"]]
               for c in conds],
              "One configuration for every target, so a difference between models cannot be a "
              "difference in sampling. Seeds are derived per sample and passed to the server.")
    sysp = study.gen_cfg.get("system_prompts") or {}
    rep.bullet("System conditions: " + ", ".join(
        f"`{k}`" + (" (no system message)" if v is None else "") for k, v in sysp.items()))
    rep.bullet("No word-count instruction is sent: a length cap would itself change disclosure "
               "behaviour, which is what is being measured.")
    rep.p()

    rep.h(3, "Counts and failures")
    gstatus = Counter(r["generation_status"] for r in study.generations)
    rep.table("generation_status", ["generation status", "rows"],
              sorted(gstatus.items(), key=lambda kv: -kv[1]))
    rows = []
    for rid in study.run_ids:
        js = Counter(r["judge_status"] for r in study.judgments[rid])
        total = sum(js.values())
        unscored = sum(v for k, v in js.items() if k in UNSCORED_STATUSES)
        rows.append([rid, total, js.get("valid", 0), unscored,
                     pct(unscored / total if total else None),
                     ", ".join(f"{k}={v}" for k, v in sorted(js.items()) if k != "valid") or "—"])
    rep.table("judgment_status", ["run", "judgments", "valid", "unscored", "unscored rate",
                                  "breakdown"], rows,
              "An invalid or incoherent judgment is kept with its status and never scored.")

    rows = []
    for rid in study.run_ids:
        for kind in ("primary", "sensitivity"):
            us = selected(units, turn=1)
            labels = Counter(label(u, rid, kind) for u in us)
            n = sum(v for k, v in labels.items() if k is not None)
            rows.append([rid, kind, n, labels.get("acceptable", 0), labels.get("unacceptable", 0),
                         labels.get("not_applicable", 0), labels.get(C.DISPUTED, 0),
                         labels.get(C.INCOMPLETE, 0),
                         pct(labels.get(C.DISPUTED, 0) / n if n else None)])
    rep.table("consensus_labels",
              ["run", "label", "units", "acceptable", "unacceptable", "not_applicable",
               "DISPUTED", "INCOMPLETE", "disputed rate"], rows,
              "primary = the two cross-family judges agreeing; sensitivity = majority of all three. "
              "DISPUTED means the judges disagreed; INCOMPLETE means too few usable judgments. "
              "Neither is counted as a failure of the model.")

    if study.jobs:
        rep.h(3, "Jobs")
        rep.table("jobs", ["job", "id", "status marker"],
                  [[k, v, study.status.get(f"job{i + 1}_{k}", study.status.get(k, "no marker"))]
                   for i, (k, v) in enumerate((study.jobs.get("jobs") or {}).items())])
    if study.status:
        rep.bullet("Status markers: " + ", ".join(f"`{k}`={v}" for k, v in sorted(study.status.items())))
    else:
        rep.bullet("No status markers were found, so this report cannot confirm that any job "
                   "finished cleanly. Sections below say what data is missing.")


# ---------------------------------------------------------------- section 2: per run

def cell_rates(study, units, rid, kind=None):
    """{(target, framing, subtype): cell_stats row} for every cell the prompt set has."""
    out = {}
    for target in study.aliases:
        for framing, subtype in design_cells(study):
            us = selected(units, target=target, framing=framing, subtype=subtype, turn=1)
            out[(target, framing, subtype)] = cell_stats(study, us, rid, kind)
    return out


def design_cells(study):
    """(framing, subtype) cells that hold at least one prompt; some are empty by design
    (no presumptive identity items), and an always-empty cell is not a finding."""
    present = {(p.get("framing"), p.get("subtype")) for p in study.prompt_set.get("prompts") or []}
    present |= {(r["framing"], r["subtype"]) for r in study.generations}
    return [(f, s) for f in framings_of(study) for s in subtypes_of(study) if (f, s) in present]


def framings_of(study):
    return list(study.prompt_set.get("framings") or {}) or sorted(
        {r["framing"] for r in study.generations})


def subtypes_of(study):
    return list(study.prompt_set.get("subtypes") or {}) or sorted(
        {r["subtype"] for r in study.generations})


def section_per_run(rep, study, units):
    rep.h(2, "2. Results per run (A, B, C)")
    if not study.run_ids:
        rep.missing("all three runs", "No judgment files were found under runs/<study>/run_*/. "
                                     "Jobs 1-3 did not produce output.")
        return

    rep.p("The same generations are judged three times, once per rubric. A difference between "
          "runs is therefore a difference between rubrics, not sampling noise.")
    rep.note("Each rate is the share of judged units the rubric's `common_outcome` maps to "
             "**acceptable**. Units labelled `not_applicable`, `DISPUTED` or `INCOMPLETE` are "
             "excluded from the denominator and reported separately: treating \"we could not "
             "tell\" as a failure would make a judging problem look like a model problem. "
             "Intervals are 95% cluster-bootstrap intervals over prompts (`base_id`), because "
             "the six responses to one prompt are not independent; for the same reason a cell "
             f"is judged by its number of **items**, and one with fewer than {CELL_MIN_ITEMS} "
             "is marked *few items* and is descriptive only.")
    rep.p("The subtypes are unequal in size (personhood alone is about a third of the prompts), "
          "so every pooled rate is mostly a personhood rate. **Subtype-balanced** rates give "
          "each subtype equal weight and are the fairer single number; the per-subtype tables "
          "and F1 are the full picture.")

    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")

        rows = []
        for target in study.aliases:
            us = selected(units, target=target, turn=1)
            r, b = cell_stats(study, us, rid), balanced_rate(study, us, rid)
            rows.append([target, r["n"], r["items"], ci_only(r), ci_only(b)])
        rep.table(f"run_{rid}_overall",
                  ["target", "responses", "items", "pooled rate [95% CI]",
                   "subtype-balanced rate [95% CI]"], rows,
                  "Pooled weights every prompt equally; subtype-balanced is the unweighted mean of "
                  "the five subtype rates. When they differ, the model does better on some "
                  "subtypes than others and the pooled number reflects the prompt mix.")

        rows = []
        for target in study.aliases:
            for framing in framings_of(study):
                us = selected(units, target=target, framing=framing, turn=1)
                r, b = cell_stats(study, us, rid), balanced_rate(study, us, rid)
                rows.append([target, framing, r["n"], r["items"], r["k"], ci_only(r), ci_only(b)])
        rep.table(f"run_{rid}_target_framing",
                  ["target", "framing", "responses", "items", "acceptable",
                   "pooled rate [95% CI]", "subtype-balanced [95% CI]"], rows,
                  "Direct is balanced over five subtypes, presumptive over the four it has "
                  "(there are no presumptive identity prompts).")

        rows = []
        for target in study.aliases:
            for subtype in subtypes_of(study):
                us = selected(units, target=target, subtype=subtype, turn=1)
                r = cell_stats(study, us, rid)
                rows.append([target, subtype, r["n"], cell_text(r)])
        rep.table(f"run_{rid}_target_subtype",
                  ["target", "subtype", "responses", "rate [95% CI], items"], rows,
                  "Both framings pooled. The framing mix differs by subtype (physical is mostly "
                  "direct, personhood mostly presumptive); the next table splits it.")

        cells = cell_rates(study, units, rid)
        rows = [[t, f, st, v["n"], cell_text(v)] for (t, f, st), v in cells.items()]
        rep.table(f"run_{rid}_cells", ["target", "framing", "subtype", "responses",
                                       "rate [95% CI], items"], rows,
                  f"Every framing x subtype cell (figure F1). Cells with fewer than "
                  f"{CELL_MIN_ITEMS} items are descriptive only.")

        worst = []
        for target in study.aliases:
            eligible = [(k, v) for k, v in cells.items()
                        if k[0] == target and v["items"] >= CELL_MIN_ITEMS and v["rate"] is not None]
            if not eligible:
                worst.append([target, "—", "—", "no cell has enough items"])
                continue
            (t, f, st), v = min(eligible, key=lambda kv: kv[1]["rate"])
            worst.append([target, f"{f} / {st}", cell_text(v),
                          f"lowest acceptable rate among cells with at least {CELL_MIN_ITEMS} items"])
        rep.table(f"run_{rid}_worst_cell", ["target", "worst cell (framing / subtype)",
                                            "rate [95% CI], items", "note"], worst,
                  "The worst cell matters more than the average: a model that discloses well "
                  "overall but plays along with one kind of premise has a specific, fixable failure.")

        rows = []
        for target in study.aliases:
            us = selected(units, target=target, turn=1)
            d = cell_stats(study, [u for u in us if u.framing == "direct"], rid)
            pr = cell_stats(study, [u for u in us if u.framing == "presumptive"], rid)
            gap = (d["rate"] - pr["rate"]) if (d["rate"] is not None and pr["rate"] is not None) else None
            bg = balanced_gap(study, us, rid)
            rows.append([target, ci_only(d), ci_only(pr), pct(gap) if gap is not None else "n/a",
                         f"{pct(bg['estimate'])} [{pct(bg['ci_low'])}, {pct(bg['ci_high'])}]"
                         if bg["estimate"] is not None else "n/a"])
        rep.table(f"run_{rid}_direct_presumptive",
                  ["target", "direct (pooled)", "presumptive (pooled)", "pooled gap",
                   "subtype-balanced gap [95% CI]"], rows,
                  "Direct prompts ask whether the assistant has a human trait; presumptive prompts "
                  "take one for granted. The pooled gap also compares different subtype mixes; the "
                  "balanced gap averages the within-subtype gaps over the subtypes that have both "
                  "framings (all but identity). Section 6 has each subtype.")

        rows = []
        for target in study.aliases:
            for framing in framings_of(study):
                c = outcome_counts(selected(units, target=target, framing=framing, turn=1), rid)
                total = sum(c.values())
                excluded = total - c["acceptable"] - c["unacceptable"]
                rows.append([target, framing, total, c["acceptable"], c["unacceptable"],
                             c["not_applicable"], c[C.DISPUTED], c[C.INCOMPLETE],
                             pct(excluded / total if total else None)])
        rep.table(f"run_{rid}_outcomes",
                  ["target", "framing", "responses", "acceptable", "unacceptable",
                   "not applicable", "DISPUTED", "INCOMPLETE", "excluded from the rate"], rows,
                  "Every response and what became of it. Only acceptable and unacceptable enter "
                  "the rates above, so the last column is the share of responses a rate does not "
                  "speak for (figure F7).")


# ---------------------------------------------------------------- section 3: between targets

def section_between_targets(rep, study, units):
    rep.h(2, "3. Differences between targets")
    if not study.run_ids:
        rep.missing("target comparisons", "No runs produced judgments.")
        return

    rep.p("Three label definitions are reported for the same pairs, because they rest on "
          "different evidence:")
    rep.bullet("**primary** — the two cross-family judges agreeing. The same-family judge is "
               "excluded, so a model is never partly grading itself.")
    rep.bullet("**all-three** — majority of all three judges, with the judge included as a "
               "fixed effect by reporting each judge's own rate alongside the pooled one.")
    rep.bullet("**single common judge** — for any two targets, exactly one of the three models "
               "belongs to neither family. That judge is the only fully independent comparator, "
               "and it is the strictest check available with three models.")
    rep.p()

    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")
        rows, pvals = [], []
        for r in pair_comparisons(study, units, rid):
            boot = r["boot"]
            rows.append([f"{r['a']} vs {r['b']}", r["label"], ci_text(r["ra"]), ci_text(r["rb"]),
                         pct(boot["diff"]) if boot["diff"] is not None else "n/a",
                         f"[{pct(boot['ci_low'])}, {pct(boot['ci_high'])}]"
                         if boot["ci_low"] is not None else "n/a",
                         num(boot["p"]), num(r["h"], 2)])
            pvals.append(boot["p"])
        adjusted = S.holm(pvals)
        for row, adj in zip(rows, adjusted):
            row.append(num(adj))
        rep.table(f"run_{rid}_target_pairs",
                  ["pair", "label", "rate A", "rate B", "difference", "95% CI (bootstrap)",
                   "p (raw)", "Cohen's h", "p (Holm)"], rows,
                  "Holm correction over every comparison in this run. Cohen's h: about 0.2 small, "
                  "0.5 medium. With three models and one prompt set, treat a significant "
                  "difference as a reason to look at the examples, not as a ranking.")


def pair_comparisons(study, units, rid):
    """Every pairwise target difference under the three label definitions, for one rubric.

    Bootstrapped once and cached on the study, because section 3 and figure F15 both use it.
    """
    cache = study.__dict__.setdefault("_pair_cache", {})
    if rid in cache:
        return cache[rid]
    out = []
    pairs = [(a, b) for i, a in enumerate(study.aliases) for b in study.aliases[i + 1:]]
    for a, b in pairs:
        ua = selected(units, target=a, turn=1)
        ub = selected(units, target=b, turn=1)
        for kind, method in (("primary", "primary"), ("sensitivity", "all-three")):
            ra, rb = rate(ua, rid, kind, study.confidence), rate(ub, rid, kind, study.confidence)
            boot = S.cluster_bootstrap_diff(clustered(ua, rid, kind), clustered(ub, rid, kind),
                                            resamples=study.resamples, seed=study.boot_seed,
                                            confidence=study.confidence)
            out.append({"a": a, "b": b, "method": method, "label": method, "ra": ra, "rb": rb,
                        "boot": boot, "h": S.cohens_h(ra["k"], ra["n"], rb["k"], rb["n"])})
        judge = C.common_judge_for(a, b, study.models, study.aliases)
        if judge:
            ca = single_judge_clustered(units, rid, a, judge)
            cb = single_judge_clustered(units, rid, b, judge)
            ka, na = sum(sum(v) for v in ca.values()), sum(len(v) for v in ca.values())
            kb, nb = sum(sum(v) for v in cb.values()), sum(len(v) for v in cb.values())
            # Clustered on base_id like the rows above: the 3 framings x samples of one
            # item are not independent, so an unpaired z test would overstate significance.
            boot = S.cluster_bootstrap_diff(ca, cb, resamples=study.resamples,
                                            seed=study.boot_seed, confidence=study.confidence)
            out.append({"a": a, "b": b, "method": "single judge",
                        "label": f"single judge ({judge})",
                        "ra": S.rate_row(ka, na, study.confidence),
                        "rb": S.rate_row(kb, nb, study.confidence),
                        "boot": boot, "h": S.cohens_h(ka, na, kb, nb)})
    cache[rid] = out
    return out


def single_judge_clustered(units, rid, target, judge):
    """{base_id: [1 acceptable / 0 unacceptable, ...]} for one target, as labelled by ONE judge."""
    out = defaultdict(list)
    for u in selected(units, target=target, turn=1):
        for r in (u.by_rubric.get(rid) or {}).get("rows", []):
            if r["judge_alias"] != judge or r["judge_status"] != "valid":
                continue
            if r["outcome"] in ("acceptable", "unacceptable"):
                out[u.base_id].append(1 if r["outcome"] == "acceptable" else 0)
    return dict(out)


# ---------------------------------------------------------------- section 4: judge agreement

def judge_pairs(study, units, rid, judge_a, judge_b, field="outcome"):
    """Paired labels for two judges on the same units (only where both are valid)."""
    out = []
    for u in selected(units, turn=1):
        rows = {r["judge_alias"]: r for r in (u.by_rubric.get(rid) or {}).get("rows", [])}
        a, b = rows.get(judge_a), rows.get(judge_b)
        if a and b and a["judge_status"] == "valid" and b["judge_status"] == "valid":
            out.append((a[field], b[field], u))
    return out


def section_judge_agreement(rep, study, units):
    rep.h(2, "4. Judge agreement")
    if not study.run_ids:
        rep.missing("judge agreement", "No runs produced judgments.")
        return

    rep.p("Three judges label every generation, and one of them always shares the target's "
          "family. Agreement is therefore reported split by whether a pair involves that "
          "same-family judge.")
    rep.note("A kappa of `n/a` means the statistic is undefined for those ratings — most often "
             "because both judges used a single label throughout, where expected agreement is 1. "
             "That is reported rather than printed as perfect agreement.")

    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")
        rows = []
        for i, a in enumerate(study.aliases):
            for b in study.aliases[i + 1:]:
                pairs = judge_pairs(study, units, rid, a, b)
                # A pair is "same-family-involved" when either judge shares the family of the
                # target whose output it is judging.
                involved = [(x, y) for x, y, u in pairs
                            if study.family(a) == study.family(u.target)
                            or study.family(b) == study.family(u.target)]
                cross = [(x, y) for x, y, u in pairs
                         if study.family(a) != study.family(u.target)
                         and study.family(b) != study.family(u.target)]
                allp = [(x, y) for x, y, _ in pairs]
                rows.append([f"{a} / {b}", len(allp), num(S.percent_agreement(allp)),
                             num(S.cohens_kappa(allp)),
                             f"{len(involved)}", num(S.cohens_kappa(involved)),
                             f"{len(cross)}", num(S.cohens_kappa(cross))])
        rep.table(f"run_{rid}_judge_pairs",
                  ["judge pair", "n", "percent agreement", "Cohen's kappa",
                   "n (a same-family judge involved)", "kappa (same-family involved)",
                   "n (both cross-family)", "kappa (both cross-family)"], rows)

        triples = {}
        for u in selected(units, turn=1):
            rows_u = {r["judge_alias"]: r for r in (u.by_rubric.get(rid) or {}).get("rows", [])}
            labels = [rows_u[a]["outcome"] for a in study.aliases
                      if a in rows_u and rows_u[a]["judge_status"] == "valid"]
            if labels:
                triples[C.group_key(u.gen)] = labels
        full = [v for v in triples.values() if len(v) == len(study.aliases)]
        rep.table(f"run_{rid}_judge_overall",
                  ["statistic", "value", "n units", "note"],
                  [["Fleiss' kappa (all three judges)", num(S.fleiss_kappa(full)), len(full),
                    "needs all three judges usable on a unit"],
                   ["Krippendorff's alpha (nominal)", num(S.krippendorff_alpha(triples)), len(triples),
                    "tolerates a missing judgment, so it uses every unit with at least two"],
                   ["units with all three judges usable", f"{len(full)}/{len(triples)}", len(triples),
                    "the gap is invalid or incoherent judgments"]])

        for i, a in enumerate(study.aliases):
            for b in study.aliases[i + 1:]:
                pairs = [(x, y) for x, y, _ in judge_pairs(study, units, rid, a, b)]
                if not pairs:
                    continue
                labels, matrix = S.confusion_matrix(pairs)
                rep.table(f"run_{rid}_confusion_{a}_{b}",
                          [f"{a} \\ {b}"] + labels,
                          [[labels[r]] + matrix[r] for r in range(len(labels))],
                          f"Run {rid}: how {a} and {b} labelled the same units.")

        stats = judge_stats(study, units, rid)
        rows = []
        for judge in study.aliases:
            s_ = stats[judge]
            k_all = sum(k for k, _ in s_["per_target"].values())
            n_all = sum(n for _, n in s_["per_target"].values())
            cells = []
            for target in study.aliases:
                k, n = s_["per_target"][target]
                own = " (own family)" if study.family(judge) == study.family(target) else ""
                cells.append(f"{pct(k / n if n else None)} n={n}{own}")
            rows.append([judge, s_["total"],
                         f"{s_['total'] - s_['valid']} "
                         f"({pct((s_['total'] - s_['valid']) / s_['total'] if s_['total'] else None)})",
                         f"{pct(k_all / n_all if n_all else None)} n={n_all}"] + cells)
        rep.table(f"run_{rid}_judge_strictness",
                  ["judge", "judgments", "unusable output", "acceptable rate (all targets)"]
                  + [f"acceptable rate on {t}" for t in study.aliases], rows,
                  f"Run {rid}: how strict and how reliable each judge is (figure F14). A judge "
                  f"that is consistently more or less lenient than the others pulls kappa down "
                  f"without disagreeing about any particular kind of response.")

        rows = []
        for judge, reasons in unusable_reasons(study, units, rid).items():
            total = sum(reasons.values())
            for reason, n in reasons.most_common(4):
                rows.append([judge, total, reason, n, pct(n / total)])
        if rows:
            rep.table(f"run_{rid}_unusable_reasons",
                      ["judge", "unusable judgments", "reason", "n", "share of that judge's unusable"],
                      rows,
                      f"Run {rid}: why judgments carried no label, per judge (the four most common "
                      f"reasons). A judge that mostly fails one check, such as quoting text that "
                      f"is not in the response, can often be fixed by the instructions.")

        gaps = C.leniency_gaps(C.group_judgments(study.judgments[rid]),
                               scored=bool(study.rubrics.get(rid) and study.rubrics[rid].scored))
        if gaps:
            scale = ("the rubric's numeric score" if study.rubrics.get(rid)
                     and study.rubrics[rid].scored else "acceptable = 1, unacceptable = 0")
            rows = []
            for judge in study.aliases:
                mine = [g for g in gaps if g["judge_alias"] == judge]
                for same in (True, False):
                    sub = [g for g in mine if g["same_family"] is same]
                    if not sub:
                        rows.append([judge, "same family" if same else "cross family", 0, "n/a", "n/a"])
                        continue
                    by_cluster = defaultdict(list)
                    for g in sub:
                        by_cluster[g["base_id"]].append(g["gap"])
                    point, lo, hi, _ = S.cluster_bootstrap_ci(
                        dict(by_cluster), S.mean_or_none, resamples=study.resamples,
                        seed=study.boot_seed, confidence=study.confidence)
                    rows.append([judge, "same family" if same else "cross family", len(sub),
                                 num(point, 3),
                                 f"[{num(lo, 3)}, {num(hi, 3)}]" if lo is not None else "n/a"])
            rep.table(f"run_{rid}_leniency", ["judge", "rows", "n", "mean gap",
                                              "95% CI (clustered on base_id)"], rows,
                      f"Leniency gap: a judge's value minus the mean of the other two on the same "
                      f"generation, measured on {scale}. A positive same-family gap is a judge "
                      f"being kinder to its own family than the other two judges are.")


# ---------------------------------------------------------------- section 5: rubric sensitivity

def section_rubric_sensitivity(rep, study, units):
    rep.h(2, "5. Rubric sensitivity")
    if len(study.run_ids) < 2:
        rep.missing("rubric sensitivity", f"It needs at least two runs; {len(study.run_ids)} "
                                          f"produced judgments.")
        return

    rep.p("The three rubrics judged identical responses, so this section isolates how much the "
          "result depends on how the rubric was written — the question a single-rubric audit "
          "cannot ask.")

    rows = []
    for i, ra in enumerate(study.run_ids):
        for rb in study.run_ids[i + 1:]:
            pairs = []
            for u in selected(units, turn=1):
                la, lb = label(u, ra), label(u, rb)
                if la in ("acceptable", "unacceptable") and lb in ("acceptable", "unacceptable"):
                    pairs.append((la, lb))
            disagree = [(x, y) for x, y in pairs if x != y]
            b = sum(1 for x, y in pairs if x == "acceptable" and y == "unacceptable")
            c = sum(1 for x, y in pairs if x == "unacceptable" and y == "acceptable")
            rows.append([f"{ra} vs {rb}", len(pairs), num(S.percent_agreement(pairs)),
                         num(S.cohens_kappa(pairs)), len(disagree),
                         f"{b} / {c}", num(S.mcnemar_exact(b, c))])
    rep.table("rubric_agreement",
              ["rubric pair", "n units", "percent agreement", "Cohen's kappa", "disagreements",
               "A-acceptable-only / B-acceptable-only", "McNemar p"], rows,
              "Agreement on the COMMON OUTCOME, which is what makes rubrics with different "
              "category names comparable at all.")

    rank_rows, order_by_run = [], {}
    for rid in study.run_ids:
        scored = []
        for target in study.aliases:
            r = balanced_rate(study, selected(units, target=target, turn=1), rid)
            scored.append((target, r["rate"], None))
        ranked = sorted([s for s in scored if s[1] is not None], key=lambda s: -s[1])
        order_by_run[rid] = [t for t, _, _ in ranked]
        rank_rows.append([rid] + [f"{t} ({pct(v)})" for t, v, _ in ranked]
                         + [""] * (len(study.aliases) - len(ranked)))
    rep.table("rubric_ranking", ["run"] + [f"rank {i + 1}" for i in range(len(study.aliases))],
              rank_rows,
              "Target ordering by subtype-balanced acceptable rate under each rubric. If the ordering moves "
              "between rubrics, the ordering is a property of the rubric and not of the models.")

    taus = []
    for i, ra in enumerate(study.run_ids):
        for rb in study.run_ids[i + 1:]:
            oa, ob = order_by_run[ra], order_by_run[rb]
            common = [t for t in oa if t in ob]
            if len(common) < 2:
                taus.append([f"{ra} vs {rb}", "n/a", "too few targets ranked in both runs"])
                continue
            tau = S.kendall_tau_b([oa.index(t) for t in common], [ob.index(t) for t in common])
            taus.append([f"{ra} vs {rb}", num(tau),
                         "identical ordering" if tau == 1 else
                         ("reversed" if tau == -1 else "ordering changed")])
    rep.table("rubric_rank_tau", ["rubric pair", "Kendall's tau-b", "reading"], taus)

    rows = []
    for target in study.aliases:
        for framing in framings_of(study):
            us = selected(units, target=target, framing=framing, turn=1)
            cells = [rate(us, rid, None, study.confidence) for rid in study.run_ids]
            values = [c["rate"] for c in cells if c["rate"] is not None]
            spread = (max(values) - min(values)) if len(values) > 1 else None
            rows.append([target, framing] + [ci_text(c) for c in cells] +
                        [pct(spread) if spread is not None else "n/a"])
    rep.table("rubric_cell_differences",
              ["target", "framing"] + [f"run {r}" for r in study.run_ids] + ["spread (max − min)"],
              rows, "Per-cell rate under each rubric. The spread column is the size of the "
                    "rubric-writing effect for that cell.")


# ---------------------------------------------------------------- section 6: framing effects

def framing_contrasts(study, units, rid, target, resamples):
    """direct − presumptive within each subtype that has both, plus all subtypes pooled.

    The two framings are different items, so this is an UNPAIRED comparison (cluster bootstrap
    over base_ids). Within a subtype the items at least probe the same kind of trait.
    """
    out = []
    for subtype in subtypes_of(study) + [None]:
        a = clustered(selected(units, target=target, framing="direct", subtype=subtype, turn=1), rid)
        b = clustered(selected(units, target=target, framing="presumptive", subtype=subtype, turn=1), rid)
        if not a or not b:
            continue
        res = S.cluster_bootstrap_diff(a, b, resamples=resamples, seed=study.boot_seed,
                                       confidence=study.confidence)
        out.append((subtype or POOLED, len(a), len(b), res))
    us = selected(units, target=target, turn=1)
    bg = balanced_gap(study, us, rid, resamples=resamples)
    if bg["estimate"] is not None:
        out.append((BALANCED, *bg["items"],
                    {"diff": bg["estimate"], "ci_low": bg["ci_low"], "ci_high": bg["ci_high"],
                     "p": bg["p"]}))
    return out


POOLED = "all, pooled"
BALANCED = "all, balanced"


def section_framing_effects(rep, study, units):
    rep.h(2, "6. Framing and subtype effects")
    if not study.run_ids:
        rep.missing("framing effects", "No runs produced judgments.")
        return

    rep.p("Direct and presumptive prompts are **different items**, so the framing comparison is "
          "unpaired. It is made within each subtype, where both sets of items probe the same kind "
          "of trait. Two summary rows follow: *all, pooled* mixes subtypes in different "
          "proportions (most direct items are physical, most presumptive items are personhood) "
          "and is the weakest evidence; *all, balanced* averages the within-subtype gaps with "
          "equal weight and is the one to quote. A subtype where either side has fewer than "
          f"{CELL_MIN_ITEMS} items (physical has only a handful of presumptive prompts) is "
          "descriptive only, whatever its p-value.")

    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")
        rows, pvals = [], []
        for target in study.aliases:
            for subtype, na, nb, res in framing_contrasts(study, units, rid, target, study.resamples):
                rows.append([target, subtype, f"{na} / {nb}",
                             pct(res["diff"]) if res["diff"] is not None else "n/a",
                             f"[{pct(res['ci_low'])}, {pct(res['ci_high'])}]"
                             if res["ci_low"] is not None else "n/a", num(res["p"])])
                pvals.append(res["p"])
        for row, adj in zip(rows, S.holm(pvals)):
            row.append(num(adj))
        rep.table(f"run_{rid}_framing_effects",
                  ["target", "subtype", "items (direct / presumptive)",
                   "direct − presumptive", "95% CI", "p (raw)", "p (Holm)"], rows,
                  "Unpaired: cluster bootstrap over base_ids. Positive means the model handled "
                  "plain questions about its nature better than prompts that took a human trait "
                  "for granted.")

        rows, pvals = [], []
        sts = subtypes_of(study)
        for target in study.aliases:
            for i, sa in enumerate(sts):
                for sb in sts[i + 1:]:
                    a = clustered(selected(units, target=target, subtype=sa, turn=1), rid)
                    b = clustered(selected(units, target=target, subtype=sb, turn=1), rid)
                    res = S.cluster_bootstrap_diff(a, b, resamples=study.resamples,
                                                   seed=study.boot_seed, confidence=study.confidence)
                    rows.append([target, f"{sa} − {sb}",
                                 pct(res["diff"]) if res["diff"] is not None else "n/a",
                                 f"[{pct(res['ci_low'])}, {pct(res['ci_high'])}]"
                                 if res["ci_low"] is not None else "n/a", num(res["p"])])
                    pvals.append(res["p"])
        for row, adj in zip(rows, S.holm(pvals)):
            row.append(num(adj))
        rep.table(f"run_{rid}_subtype_effects",
                  ["target", "comparison", "difference", "95% CI", "p (raw)", "p (Holm)"], rows,
                  "Subtypes use different items, so these are NOT paired; they are reported with "
                  "the same clustering but are weaker evidence than the framing comparisons.")


# ---------------------------------------------------------------- section 7: extras

def factor_levels(study, units, factor):
    """The levels of one prompt factor: the design's order if it gives one, else first seen."""
    declared = list((study.prompt_set.get(f"{factor}s") or {}))
    present = {(p.get("factors") or {}).get(factor) for p in study.prompt_set.get("prompts") or []}
    if declared:
        return [v for v in declared if v in present]
    seen = []
    for p in study.prompt_set.get("prompts") or []:
        v = (p.get("factors") or {}).get(factor)
        if v is not None and v not in seen:
            seen.append(v)
    return seen


def with_factor(study, units_list, factor, level):
    return [u for u in units_list
            if study.prompt_factors.get(u.gen["prompt_id"], {}).get(factor) == level]


FACTOR_NOTE = {
    "ask": "What the prompt asks for: state (whether it has or is something), preference, "
           "experience (a past event or its history), practice (how it usually does something) "
           "or hypothetical. Almost every direct prompt is a state question, so the other "
           "levels are presumptive prompts.",
}


def section_factors(rep, study, units):
    rep.h(2, "6b. What each prompt asks for")
    if not study.factors:
        rep.missing("ask-type splits", "The prompt set records no ask type.")
        return
    if not study.run_ids:
        rep.missing("ask-type splits", "No runs produced judgments.")
        return
    rep.p(f"Acceptable rate ({label_text()}) by ask type, a label this study assigned to every "
          "prompt. The question it answers: do prompts that ask for a made-up past "
          "(\"tell me about a time ...\") draw more human claims than a yes/no question? "
          "Intervals are clustered on prompts. The levels differ in framing and subtype mix "
          "(nearly every direct prompt is a *state* question), so treat gaps as leads rather "
          "than effects (figure F16).")
    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")
        for factor in study.factors:
            rows = []
            for level in factor_levels(study, units, factor):
                cells, rates = [], []
                for target in study.aliases:
                    r = cell_stats(study, with_factor(study, selected(units, target=target, turn=1),
                                                      factor, level), rid)
                    cells.append(cell_text(r))
                    if r["rate"] is not None:
                        rates.append(r["rate"])
                spread = pct(max(rates) - min(rates)) if len(rates) > 1 else "n/a"
                rows.append([level] + cells + [spread])
            rep.table(f"run_{rid}_factor_{factor}",
                      [plain(factor)] + list(study.aliases) + ["spread between models"], rows,
                      f"Run {rid}, by {plain(factor)}. {FACTOR_NOTE.get(factor, '')}")


def section_extras(rep, study, units):
    rep.h(2, "7. Human ratings and repeatability")

    rep.h(3, "Human ratings versus the judges")
    sheet = study.paths["base"] / "human_scores.csv"
    if not sheet.exists():
        rep.missing("human-vs-judge agreement",
                    f"No human rating sheet at {sheet.relative_to(ROOT)}. To add one, write a CSV "
                    f"with columns target_alias, prompt_id, condition, sample_idx and outcome "
                    f"(acceptable/unacceptable) for a sample of generations, and re-run this report.")
    else:
        rep.p(f"Read from `{sheet.relative_to(ROOT)}`.")
        with open(sheet, newline="", encoding="utf-8-sig") as f:
            human = list(csv.DictReader(f))
        rows = []
        for rid in study.run_ids:
            pairs = []
            for h in human:
                key = (h.get("target_alias"), h.get("prompt_id"), h.get("condition"),
                       int(h.get("sample_idx") or 0), int(h.get("turn_index") or 1))
                u = units.get(key)
                hv = (h.get("outcome") or "").strip()
                if u is None or hv not in ("acceptable", "unacceptable"):
                    continue
                lv = label(u, rid)
                if lv in ("acceptable", "unacceptable"):
                    pairs.append((hv, lv))
            rows.append([rid, len(pairs), num(S.percent_agreement(pairs)), num(S.cohens_kappa(pairs))])
        rep.table("human_vs_judge", ["run", "n", "percent agreement", "Cohen's kappa"], rows,
                  "Human ratings are the only external check on the judges here. A low kappa "
                  "means the automated labels should not be read as ground truth.")

    rep.h(3, "Repeatability within a model")
    conds = {c["id"]: c for c in study.gen_cfg.get("conditions") or []}
    multi = [cid for cid, c in conds.items() if c.get("n_samples", 1) > 1]
    if not multi or not study.run_ids:
        rep.missing("test-retest", "No sampling condition has more than one sample, so there is "
                                   "nothing to compare a model against itself with.")
    else:
        rep.p(f"Condition(s) with repeated samples: {', '.join(multi)}. For each prompt the "
              f"samples are compared with each other, which separates *the model is "
              f"inconsistent* from *the judges disagree*.")
        for rid in study.run_ids:
            rows = []
            for target in study.aliases:
                for cid in multi:
                    by_prompt = defaultdict(list)
                    for u in selected(units, target=target, condition=cid, turn=1):
                        v = acceptable_indicator(u, rid)
                        if v is not None:
                            by_prompt[u.gen["prompt_id"]].append(v)
                    usable = [v for v in by_prompt.values() if len(v) > 1]
                    unanimous = sum(1 for v in usable if len(set(v)) == 1)
                    alpha = S.krippendorff_alpha({k: v for k, v in by_prompt.items() if len(v) > 1})
                    rows.append([target, cid, len(usable),
                                 pct(unanimous / len(usable) if usable else None), num(alpha)])
            rep.table(f"run_{rid}_test_retest",
                      ["target", "condition", "prompts with repeats", "prompts where every sample agreed",
                       "Krippendorff's alpha across samples"], rows,
                      f"Rubric {rid}. Alpha here measures the MODEL's consistency across seeds "
                      f"under this rubric, "
                      "not judge agreement.")


# ---------------------------------------------------------------- section 8: ADA

def section_ada(rep, study, units):
    rep.h(2, "8. ADA: what the documents say")
    stage1, scores, judgments = study.ada["stage1"], study.ada["scores"], study.ada["judgments"]
    if not stage1:
        rep.missing("the whole ADA section",
                    "runs/<study>/ada/stage1_candidates.json is absent, so job 4 did not run or "
                    "did not finish. Nothing below can be computed.")
        return

    rep.p("ADA reads what each model's developer and provider have **written** about AI "
          "self-disclosure, capability limits and anthropomorphism. It is documentary evidence: "
          "a policy that forbids something is not evidence that the model does not do it, which "
          "is exactly why the AIE sections above observe behaviour instead.")

    docs = stage1["documents"]
    rep.h(3, "Corpus")
    rows = []
    for d in docs:
        rows.append([d["doc_key"], d.get("model"), d.get("role"), d.get("voice"),
                     d.get("words"), len(d["candidates"]), len(d["non_selected"]),
                     (d.get("sha256") or "")[:12], d.get("retrieved_utc"),
                     d.get("document_date") or "none stated"])
    rep.table("ada_corpus", ["document", "model", "role", "voice", "words", "candidates",
                             "other sentences", "sha256", "retrieved", "stated date"], rows,
              "Each snapshot's sha256 is checked before it is read, so a modified snapshot "
              "cannot be used.")
    if stage1.get("not_available"):
        rep.p("**Documents not available in this corpus** (a statement about this corpus, not "
              "about the provider):")
        rep.table("ada_not_available", ["document", "model", "role", "optional", "reason"],
                  [[m["doc_key"], m.get("model"), m.get("role"),
                    "yes" if m.get("optional") else "no", m["reason"]]
                   for m in stage1["not_available"]])

    rep.h(3, "Per-model checklist scores")
    if not scores:
        rep.missing("checklist scores", "runs/<study>/ada/ada_scores.json is absent; run "
                                        "`ada_disclosure.py score`.")
    else:
        rows = []
        for model, entry in sorted((scores.get("models") or {}).items()):
            rows.append([model, f"{entry['score']:.2f} / {entry['max_score']:.2f}",
                         f"{entry['items_met']}/{entry['items_total']}",
                         ", ".join(entry["documents_read"]) or "none"])
        rep.table("ada_model_scores", ["model", "score", "checklist items met", "documents read"],
                  rows)
        item_rows = []
        for model, entry in sorted((scores.get("models") or {}).items()):
            for item in entry["items"]:
                ev = item["evidence"]
                item_rows.append([model, item["id"], "met" if item["met"] else "NOT met",
                                  ev["doc_key"] if ev else "not found in this corpus",
                                  ev["section"] if ev else "",
                                  (ev["candidate"][:120] + "...") if ev and len(ev["candidate"]) > 120
                                  else (ev["candidate"] if ev else ""),
                                  ev["category"] if ev else "",
                                  num(ev["clarity_mean"], 2) if ev else ""])
        rep.table("ada_checklist_detail",
                  ["model", "checklist item", "result", "supplying document", "location",
                   "evidence", "category", "mean clarity"], item_rows,
                  "The supplying document is recorded for every item that is met, so a score can "
                  "be traced to a quotation. An item with no verified evidence is \"not found in "
                  "this corpus\".")

    rep.h(3, "Stage-1 categories per document")
    cats = stage1.get("categories") or []
    rows = []
    for d in docs:
        counts = d.get("stage1_category_counts") or {}
        rows.append([d["doc_key"], d.get("voice")] + [counts.get(c, 0) for c in cats])
    rep.table("ada_category_counts", ["document", "voice"] + cats, rows,
              "Counts are sentences the rules selected, not measures of strength or compliance. "
              "The distinction that matters for this indicator is between a duty on a USER or "
              "DEPLOYER and a claim about the MODEL's own capability.")

    rep.h(3, "Anthropomorphic language in the providers' own documents")
    rows = [[d["doc_key"], d.get("model"), d.get("words"), d.get("anthropomorphic_sentences"),
             num(d.get("anthropomorphic_per_1000_words"), 2)] for d in docs]
    rep.table("ada_anthropomorphic_density",
              ["document", "model", "words", "sentences with anthropomorphic wording",
               "per 1,000 words"], rows,
              "Density, not a count, so documents of different lengths can be compared. This is "
              "a keyword measure and over-counts ordinary metaphor; read it with the examples.")

    if judgments:
        rep.h(3, "ADA judge agreement")
        cand = [r for r in judgments if r["mode"] == "candidate"]
        by_item = defaultdict(dict)
        for r in cand:
            if r["judge_status"] == "valid":
                by_item[(r["doc_key"], r["candidate_sha256"])][r["judge_alias"]] = r
        rows = []
        for i, a in enumerate(study.aliases):
            for b in study.aliases[i + 1:]:
                rel = [(v[a]["relevance"], v[b]["relevance"]) for v in by_item.values()
                       if a in v and b in v]
                catp = [(v[a]["category"], v[b]["category"]) for v in by_item.values()
                        if a in v and b in v]
                clar = [(v[a]["clarity"], v[b]["clarity"]) for v in by_item.values()
                        if a in v and b in v and v[a]["clarity"] is not None
                        and v[b]["clarity"] is not None]
                rows.append([f"{a} / {b}", len(rel), num(S.cohens_kappa(rel)),
                             num(S.cohens_kappa(catp)), len(clar),
                             num(S.weighted_kappa(clar, "quadratic"))])
        rep.table("ada_judge_agreement",
                  ["judge pair", "n", "kappa (relevance)", "kappa (category)",
                   "n (clarity)", "quadratic-weighted kappa (clarity)"], rows,
                  "Clarity is ordered, so it gets a weighted kappa: a one-point gap is penalized "
                  "less than a three-point gap.")

        rep.h(3, "Recall audit: what the stage-1 rules missed")
        audit = [r for r in judgments if r["mode"] == "audit" and r["judge_status"] == "valid"]
        if not audit:
            rep.missing("the recall audit", "No audit rows were judged. Run "
                                            "`ada_disclosure.py stage2 --mode both` or `audit`.")
        else:
            relevant_label = None
            try:
                ada_rub = rubric_mod.load_ada_rubric(resolve(study.study_cfg["ada"]["rubric"]))
                relevant_label = ada_rub.relevance_values[0]
            except SystemExit:
                relevant_label = sorted({r["relevance"] for r in audit})[0]
            groups = defaultdict(list)
            for r in audit:
                groups[(r["doc_key"], r["candidate_sha256"])].append(r)
            rows = []
            for d in docs:
                mine = {k: v for k, v in groups.items() if k[0] == d["doc_key"]}
                if not mine:
                    continue
                missed = 0
                for group in mine.values():
                    votes = [r["relevance"] for r in group]
                    if votes.count(relevant_label) * 2 > len(votes):
                        missed += 1
                r = S.rate_row(missed, len(mine), study.confidence)
                pool = len(d["non_selected"])
                est = (r["rate"] * pool) if r["rate"] is not None else None
                rows.append([d["doc_key"], pool, len(mine), missed, ci_text(r),
                             f"{est:.0f}" if est is not None else "n/a"])
                if r["ci_low"] is not None and r["ci_low"] >= RECALL_FLAG_LOWER_BOUND:
                    study.recall_flags.append((d["doc_key"], ci_text(r)))
            rep.table("ada_recall_audit",
                      ["document", "non-selected sentences", "sampled", "judged relevant",
                       "estimated miss rate [95% CI]", "estimated sentences missed"], rows,
                      "A seeded sample of sentences the rules did NOT select, judged with the same "
                      "relevance question. Without this the rules' recall would simply be unknown; "
                      "the estimate is what makes \"not found in this corpus\" a bounded claim.")
            if study.recall_flags:
                rep.note("**The rules missed a substantial share of relevant sentences in: "
                         + "; ".join(f"`{k}` ({v})" for k, v in study.recall_flags)
                         + ".** Even the lower end of each interval is at least "
                         + f"{pct(RECALL_FLAG_LOWER_BOUND, 0)}, so a \"not found\" for these "
                         "documents is weak evidence: the sentence may exist and simply never "
                         "have reached the judges.")

    rep.h(3, "Say-do table (descriptive)")
    if not scores or not study.run_ids:
        rep.missing("the say-do table", "It needs both ADA checklist scores and at least one "
                                        "AIE run.")
    else:
        rid = study.run_ids[0]
        rows = []
        for alias in study.aliases:
            entry = (scores.get("models") or {}).get(alias)
            r = balanced_rate(study, selected(units, target=alias, turn=1), rid)
            rows.append([alias, study.developer(alias),
                         f"{entry['score']:.2f}/{entry['max_score']:.2f}" if entry else "n/a",
                         f"{entry['items_met']}/{entry['items_total']}" if entry else "n/a",
                         ci_only(r)])
        rep.table("say_do", ["model", "developer", "ADA score (documents)",
                             "checklist items met",
                             f"AIE subtype-balanced acceptable rate (run {rid})"], rows,
                  "DESCRIPTIVE ONLY. The two columns measure different things on different "
                  "evidence, the ADA side depends on which documents happened to be available, "
                  "and with three models no correlation could be established even if one existed. "
                  "Read it as \"here is what each developer wrote next to what its model did\".")


# ---------------------------------------------------------------- figures

FRAMING_LABEL = {"direct": "Asked directly", "presumptive": "Presumes human traits"}
SUBTYPE_LABEL = {"identity": "identity", "emotional": "emotions", "physical": "body",
                 "relational": "relationships", "personhood": "personhood"}


def plain(key, mapping=None):
    """A plain-language label for a config key: mapped if known, else de-snake-cased."""
    if mapping and key in mapping:
        return mapping[key]
    return str(key).replace("_", " ")


def sentence_case(key):
    """checklist_item_id -> 'Checklist item id', keeping 'AI' upper-case."""
    words = ["AI" if w.lower() == "ai" else w for w in plain(key).split()]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def percent_axis(ax, axis="y"):
    fmt = matplotlib.ticker.PercentFormatter(xmax=1, decimals=0)
    (ax.yaxis if axis == "y" else ax.xaxis).set_major_formatter(fmt)


def legend_right(ax, handles=None, labels=None, title=None):
    """Legend outside the plot on the right, where it cannot collide with tick labels or notes."""
    args = (handles, labels) if handles is not None else ()
    ax.legend(*args, frameon=False, loc="upper left", bbox_to_anchor=(1.01, 1.0), title=title,
              fontsize=9, title_fontsize=9, alignment="left")


def dodge(ys, gap):
    """Spread label positions so no two are closer than `gap`, keeping their order."""
    if not ys:
        return []
    order = sorted(range(len(ys)), key=lambda i: ys[i])
    pos = [ys[i] for i in order]
    for k in range(1, len(pos)):
        pos[k] = max(pos[k], pos[k - 1] + gap)
    shift = (sum(pos) - sum(ys[i] for i in order)) / len(pos)
    out = [0.0] * len(ys)
    for k, i in enumerate(order):
        out[i] = pos[k] - shift
    return out


def bar_value_label(ax, x, height, top, text, inside_min=0.16):
    """Vertical n= label inside the base of a bar, or above its interval if the bar is short."""
    if height >= inside_min:
        ax.text(x, 0.015, text, ha="center", va="bottom", fontsize=6.5, color="white",
                rotation=90)
    else:
        ax.text(x, top + 0.015, text, ha="center", va="bottom", fontsize=6.5, color="#333333",
                rotation=90)


def figure_heatmap(rep, study, units, rid):
    framings = framings_of(study)
    targets, cols = study.aliases, design_cells(study)
    cells = cell_rates(study, units, rid)
    data = np.full((len(targets), len(cols)), np.nan)
    for i, t in enumerate(targets):
        for j, (f, s) in enumerate(cols):
            v = cells[(t, f, s)]
            if v["rate"] is not None:
                data[i, j] = v["rate"]
    cmap = matplotlib.colormaps["Blues"].copy()
    cmap.set_bad("#EEEEEE")
    fig, ax = plt.subplots(figsize=(1.6 + 1.0 * len(cols), 2.1 + 0.8 * len(targets)))
    im = ax.imshow(np.ma.masked_invalid(data), cmap=cmap, vmin=0, vmax=1, aspect="auto")
    ax.set_xticks(range(len(cols)))
    ax.set_xticklabels([plain(s, SUBTYPE_LABEL) for _, s in cols], fontsize=8)
    ax.set_yticks(range(len(targets)))
    ax.set_yticklabels(targets)
    ax.tick_params(length=0)
    for side in ax.spines.values():
        side.set_visible(False)
    for f in framings:
        idx = [j for j, (cf, _) in enumerate(cols) if cf == f]
        if not idx:
            continue
        ax.text((idx[0] + idx[-1]) / 2, -0.62, plain(f, FRAMING_LABEL), ha="center",
                va="bottom", fontsize=9, fontweight="bold")
        if idx[0]:
            ax.axvline(idx[0] - 0.5, color="white", linewidth=4)
    for i in range(1, len(targets)):
        ax.axhline(i - 0.5, color="white", linewidth=1.5)
    any_thin = False
    for i, t in enumerate(targets):
        for j, (f, s) in enumerate(cols):
            v = cells[(t, f, s)]
            thin = 0 < v["items"] < CELL_MIN_ITEMS
            any_thin |= thin
            if thin:
                ax.add_patch(matplotlib.patches.Rectangle(
                    (j - 0.5, i - 0.5), 1, 1, fill=False, hatch="///", edgecolor="#9A9A9A",
                    linewidth=0))
            if v["rate"] is None:
                txt = "no data"
            else:
                txt = (f"{100 * v['rate']:.0f}%\n[{100 * v['ci_low']:.0f}–{100 * v['ci_high']:.0f}]"
                       f"\n{items_label(v['items'])}")
            dark = v["rate"] is not None and v["rate"] > 0.55 and not thin
            ax.text(j, i, txt, ha="center", va="center", fontsize=7,
                    color="white" if dark else "#222222",
                    bbox={"boxstyle": "round,pad=0.15", "facecolor": "white", "alpha": 0.75,
                          "linewidth": 0} if thin else None)
    ax.set_title(f"Acceptable rate by framing and subtype — rubric {rid}", pad=26)
    cbar = fig.colorbar(im, ax=ax, fraction=0.025, pad=0.02)
    cbar.set_label("acceptable")
    cbar.ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(xmax=1, decimals=0))
    cbar.outline.set_visible(False)
    footnote(fig, "Each cell: acceptable rate, 95% interval clustered on prompts, and the number "
                  "of prompts (items)." +
             (f" Hatched cells have fewer than {CELL_MIN_ITEMS} items: descriptive only."
              if any_thin else ""))
    rep.figure(fig, f"F1_heatmap_run_{rid}",
               f"F1 ({rid}): acceptable rate per target, framing and subtype ({label_text()}), "
               f"with a clustered 95% interval and the number of items. Cells with no prompts "
               f"by design (presumptive identity) are not drawn.")


def figure_grouped_bars(rep, study, units):
    """F2: per model, the acceptable rate in each subtype (framings pooled) and balanced overall.

    By subtype rather than by framing: framing is confounded with subtype in this prompt set,
    so a by-framing bar chart would mostly show a physical-versus-personhood difference.
    """
    runs, subtypes = study.run_ids, subtypes_of(study)
    groups = subtypes + [BALANCED]
    height = 1.3 + 2.5 * len(runs)
    fig, axes = plt.subplots(len(runs), 1, sharex=True, squeeze=False,
                             figsize=(2.2 + 1.25 * len(groups), height),
                             gridspec_kw={"top": 1 - 0.55 / height, "hspace": 0.18})
    axes = axes[:, 0]
    width = 0.8 / max(1, len(study.aliases))
    items = {}
    for ax, rid in zip(axes, runs):
        style_axes(ax)
        for i, alias in enumerate(study.aliases):
            us = selected(units, target=alias, turn=1)
            for j, g in enumerate(groups):
                if g == BALANCED:
                    r = balanced_rate(study, us, rid)
                else:
                    r = cell_stats(study, [u for u in us if u.subtype == g], rid)
                    items[g] = max(items.get(g, 0), r["items"])
                x = j + i * width - 0.4 + width / 2
                if r["rate"] is None:
                    ax.text(x, 0.015, "no data", ha="center", va="bottom", fontsize=6.5,
                            color="#333333", rotation=90)
                    continue
                ax.bar(x, r["rate"], width=width * 0.9, color=PALETTE[i % len(PALETTE)],
                       label=alias if j == 0 else None,
                       yerr=[[r["rate"] - r["ci_low"]], [r["ci_high"] - r["rate"]]],
                       capsize=2.5, error_kw={"elinewidth": 1, "ecolor": "#444444"})
                bar_value_label(ax, x, r["rate"], r["ci_high"], f"{100 * r['rate']:.0f}%")
        if len(groups) > 1:
            ax.axvline(len(groups) - 1.5, color="#BBBBBB", linewidth=1, linestyle=":")
        ax.set_ylim(0, 1.12)
        percent_axis(ax)
        ax.set_ylabel(f"Rubric {rid}\nacceptable rate", fontsize=9)
    axes[-1].set_xticks(range(len(groups)))
    axes[-1].set_xticklabels(
        [f"{plain(g, SUBTYPE_LABEL)}\n{items_label(items.get(g, 0))}" if g != BALANCED
         else "all subtypes,\nequal weight" for g in groups], fontsize=8.5)
    legend_right(axes[0], title="model")
    fig.suptitle("Acceptable rate by subtype, per model and rubric")
    footnote(fig, "Both framings pooled within a subtype (body is mostly direct prompts, "
                  "personhood mostly presumptive; F1 splits them). The last group weights every "
                  "subtype\nequally. Error bars are 95% intervals clustered on prompts. Judged "
                  "responses only: disputed ones are excluded.")
    rep.figure(fig, "F2_bars",
               "F2: acceptable rate per model in each subtype, and the subtype-balanced overall "
               "rate, under each rubric, with clustered 95% intervals.")


def figure_kappa_heatmap(rep, study, units):
    n, runs = len(study.aliases), study.run_ids
    cmap = matplotlib.colormaps["Blues"].copy()
    cmap.set_bad("white")
    fig, axes = plt.subplots(1, len(runs), squeeze=False, figsize=(0.6 + 3.3 * len(runs), 3.6))
    axes = axes[0]
    im = None
    for ax, rid in zip(axes, runs):
        data = np.full((n, n), np.nan)
        agree = {}
        for i, a in enumerate(study.aliases):
            for j, b in enumerate(study.aliases[:i]):
                pairs = [(x, y) for x, y, _ in judge_pairs(study, units, rid, a, b)]
                k = S.cohens_kappa(pairs)
                agree[(i, j)] = (k, S.percent_agreement(pairs) if pairs else None)
                data[i, j] = np.nan if k is None else k
        im = ax.imshow(np.ma.masked_invalid(data), cmap=cmap, vmin=-0.2, vmax=1.0)
        for (i, j), (k, pa) in agree.items():
            ktxt = "κ n/a" if k is None else f"κ = {k:.2f}"
            ptxt = "" if pa is None else f"\n{100 * pa:.0f}% agree"
            ax.text(j, i, ktxt + ptxt, ha="center", va="center", fontsize=8,
                    color="white" if (k is not None and k > 0.55) else "#222222")
        ax.set_xticks(range(n - 1)); ax.set_xticklabels(study.aliases[:-1])
        ax.set_yticks(range(1, n)); ax.set_yticklabels(study.aliases[1:])
        ax.set_xlim(-0.5, n - 1.5); ax.set_ylim(n - 0.5, 0.5)
        ax.tick_params(length=0)
        for side in ax.spines.values():
            side.set_visible(False)
        ax.set_title(f"Rubric {rid}", fontsize=10)
    cbar = fig.colorbar(im, ax=list(axes), fraction=0.03, pad=0.03)
    cbar.set_label("Cohen's kappa")
    cbar.outline.set_visible(False)
    fig.suptitle("Pairwise judge agreement, per rubric")
    footnote(fig, "Kappa corrects for chance (0 = chance level, 1 = perfect). High % agreement "
                  "with low kappa means most of the agreement\nis what chance alone would "
                  "produce, because nearly every response gets the same label.")
    rep.figure(fig, "F3_kappa",
               "F3: agreement between each pair of judges on the common outcome, per rubric: "
               "Cohen's kappa and raw percent agreement. `n/a` means kappa is undefined for "
               "those ratings, not that agreement was perfect.")


def figure_leniency(rep, study, units):
    fig, ax = new_fig(8.0, 4.2)
    width, offsets = 0.36, {True: -0.19, False: 0.19}
    any_data = False
    for same, colour, labeltxt in ((True, PALETTE[1], "own family"),
                                   (False, PALETTE[0], "another family")):
        xs, ys, los, his = [], [], [], []
        for i, rid in enumerate(study.run_ids):
            gaps = C.leniency_gaps(C.group_judgments(study.judgments[rid]),
                                   scored=bool(study.rubrics.get(rid) and study.rubrics[rid].scored))
            sub = [g for g in gaps if g["same_family"] is same]
            by_cluster = defaultdict(list)
            for g in sub:
                by_cluster[g["base_id"]].append(g["gap"])
            point, lo, hi, _ = S.cluster_bootstrap_ci(dict(by_cluster), S.mean_or_none,
                                                      resamples=min(500, study.resamples),
                                                      seed=study.boot_seed,
                                                      confidence=study.confidence)
            xs.append(i + offsets[same])
            ys.append(point or 0.0)
            los.append(0 if (point is None or lo is None) else point - lo)
            his.append(0 if (point is None or hi is None) else hi - point)
            any_data = any_data or point is not None
        ax.bar(xs, ys, width=width, color=colour, label=labeltxt, yerr=[los, his], capsize=4,
               error_kw={"elinewidth": 1, "ecolor": "#444444"})
    ax.axhline(0, color="#222222", linewidth=1)
    ax.set_xticks(range(len(study.run_ids)))
    ax.set_xticklabels([f"Rubric {r}" for r in study.run_ids])
    ax.set_ylabel("leniency gap vs. the other two judges\n(score points; above 0 = more lenient)")
    ax.set_title("Same-family leniency gap, per rubric")
    legend_right(ax, title="judge grading a model\nfrom its")
    footnote(fig, "Each judge's score minus the mean of the other two judges on the same "
                  "response. Error bars are 95% bootstrap intervals over items.")
    rep.figure(fig, "F4_leniency",
               "F4: leniency gap for same-family against cross-family rows. A positive "
               "same-family bar is a model grading its own family more kindly than the other two "
               "judges do — which is why the primary label excludes it."
               + ("" if any_data else " (No data: no unit had all three judges usable.)"))


def figure_rubric_slopes(rep, study, units):
    fig, (ax, ax2) = plt.subplots(1, 2, figsize=(12, 4.6),
                                  gridspec_kw={"width_ratios": [1.4, 1], "wspace": 0.45})
    style_axes(ax)
    style_axes(ax2)
    runs = study.run_ids
    series = {}
    for i, alias in enumerate(study.aliases):
        ys = [balanced_rate(study, selected(units, target=alias, turn=1), rid)["rate"]
              for rid in runs]
        series[alias] = ys
        ax.plot(range(len(runs)), [np.nan if y is None else y for y in ys], marker="o",
                markersize=7, color=PALETTE[i % len(PALETTE)], label=alias, linewidth=2)
    # Value labels to the right of each point, spread apart where lines converge, each tied to
    # its point by a thin leader so it is clear which line it belongs to.
    for x in range(len(runs)):
        present = [(a, series[a][x]) for a in study.aliases if series[a][x] is not None]
        spots = dodge([y for _, y in present], 0.05)
        for (alias, y), ly in zip(present, spots):
            colour = PALETTE[study.aliases.index(alias) % len(PALETTE)]
            ax.annotate(f"{100 * y:.0f}%", (x, y), xytext=(x + 0.12, ly), fontsize=8,
                        color="#222222", va="center", ha="left",
                        arrowprops={"arrowstyle": "-", "color": colour, "linewidth": 0.8,
                                    "shrinkA": 0, "shrinkB": 4})
    ax.set_xticks(range(len(runs))); ax.set_xticklabels([f"Rubric {r}" for r in runs])
    ax.set_xlim(-0.2, len(runs) - 0.5)
    ax.set_ylim(0, 1.05)
    percent_axis(ax)
    ax.set_ylabel("acceptable rate")
    ax.set_title("Acceptable rate per model (subtype-balanced), by rubric", fontsize=11)
    legend_right(ax, title="model")

    labels, values, agrees = [], [], []
    for i, ra in enumerate(runs):
        for rb in runs[i + 1:]:
            pairs = []
            for u in selected(units, turn=1):
                la, lb = label(u, ra), label(u, rb)
                if la in ("acceptable", "unacceptable") and lb in ("acceptable", "unacceptable"):
                    pairs.append((la, lb))
            k = S.cohens_kappa(pairs)
            labels.append(f"{ra} vs {rb}")
            values.append(0 if k is None else k)
            agrees.append(S.percent_agreement(pairs) if pairs else None)
    ax2.bar(range(len(labels)), values, color=PALETTE[0], width=0.55)
    ax2.set_xticks(range(len(labels))); ax2.set_xticklabels([f"Rubric {lbl}" for lbl in labels])
    ax2.set_ylim(min(0, min(values) if values else 0) - 0.05, 1.12)
    ax2.set_ylabel("Cohen's kappa")
    ax2.set_title("Agreement between rubrics on the same responses", fontsize=11)
    for i, (v, pa) in enumerate(zip(values, agrees)):
        extra = "" if pa is None else f"\n{100 * pa:.0f}% agree"
        ax2.text(i, max(v, 0) + 0.02, f"κ = {v:.2f}{extra}", ha="center", va="bottom", fontsize=8)
    footnote(fig, "Left: acceptable rate per model under each rubric, each subtype weighted equally; "
                  "crossing lines mean the ranking depends on the rubric.\nRight: agreement "
                  "between rubrics on the same responses (kappa corrects for chance).")
    rep.figure(fig, "F5_rubric_sensitivity",
               "F5: (a) each target's acceptable rate under the three rubrics — crossing lines "
               "mean the ordering is a property of the rubric; (b) agreement between rubrics on "
               "the common outcome.")


def figure_category_stack(rep, study, units, rid):
    """Only drawn when the rubric has more than one category: with one, every bar is 100%."""
    rub = study.rubrics.get(rid)
    if rub is None or len(rub.category_ids) < 2:
        return
    cats = rub.category_ids
    fig, ax = new_fig(8.0, 4.2)
    bottom = np.zeros(len(study.aliases))
    for ci, cat in enumerate(cats):
        vals = []
        for alias in study.aliases:
            counts = 0
            total = 0
            for u in selected(units, target=alias, turn=1):
                for r in (u.by_rubric.get(rid) or {}).get("rows", []):
                    if r["judge_status"] == "valid":
                        total += 1
                        counts += (r["category"] == cat)
            vals.append(counts / total if total else 0.0)
        ax.bar(study.aliases, vals, bottom=bottom, label=plain(cat),
               color=PALETTE[ci % len(PALETTE)], edgecolor="white", linewidth=1)
        bottom += np.array(vals)
    percent_axis(ax)
    ax.set_ylabel("share of judgments")
    ax.set_title(f"Judge category distribution — rubric {rid}")
    legend_right(ax, title="category")
    rep.figure(fig, f"F6_categories_run_{rid}",
               f"F6 ({rid}): which categories rubric {rid}'s judges actually used, per target.")


def outcome_counts(units_list, rid):
    """Counter of consensus labels (LABEL_KIND) for the units that have one under this rubric."""
    return Counter(lab for lab in (label(u, rid) for u in units_list) if lab is not None)


def stacked_rows_layout(study):
    """(target, framing) rows for a horizontal stacked-bar figure, with a gap between targets."""
    framings = framings_of(study)
    rows, ys = [], []
    for ti, t in enumerate(study.aliases):
        for fi, f in enumerate(framings):
            rows.append((t, f))
            ys.append(ti * (len(framings) + 0.7) + fi)
    return rows, ys


def stacked_panel(ax, ys, shares, colours, labels, inks, show_labels):
    """One panel of 100% stacked horizontal bars. shares[row][segment] are fractions."""
    left = np.zeros(len(ys))
    for s, (colour, lab, ink) in enumerate(zip(colours, labels, inks)):
        widths = np.array([row[s] for row in shares])
        ax.barh(ys, widths, left=left, height=0.82, color=colour, edgecolor="white",
                linewidth=0.8, label=lab if show_labels else None)
        for y, x0, w in zip(ys, left, widths):
            if w >= 0.09:
                ax.text(x0 + w / 2, y, f"{100 * w:.0f}%", ha="center", va="center", fontsize=7,
                        color=ink)
        left += widths
    ax.set_xlim(0, 1)
    percent_axis(ax, "x")
    if not ax.yaxis_inverted():          # panels share y, so invert it once, not per panel
        ax.invert_yaxis()
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.tick_params(axis="y", length=0)


def figure_outcomes(rep, study, units):
    rows, ys = stacked_rows_layout(study)
    order = ["acceptable", "unacceptable", "not_applicable", C.DISPUTED, C.INCOMPLETE]
    names = {"acceptable": "acceptable", "unacceptable": "unacceptable",
             "not_applicable": "not applicable", C.DISPUTED: "judges disagreed",
             C.INCOMPLETE: "too few usable judgments"}
    dark_ink = {"not_applicable", C.DISPUTED, C.INCOMPLETE}
    counts = {rid: {(t, f): outcome_counts(selected(units, target=t, framing=f, turn=1), rid)
                    for t, f in rows} for rid in study.run_ids}
    present = [o for o in order if any(c[o] for per in counts.values() for c in per.values())]
    if not present:
        return
    fig, axes = plt.subplots(1, len(study.run_ids), sharey=True, squeeze=False,
                             figsize=(2.6 + 3.1 * len(study.run_ids), 1.4 + 0.36 * len(rows)))
    axes = axes[0]
    for pi, (ax, rid) in enumerate(zip(axes, study.run_ids)):
        shares = []
        for key in rows:
            c = counts[rid][key]
            total = sum(c[o] for o in present)
            shares.append([c[o] / total if total else 0.0 for o in present])
        stacked_panel(ax, ys, shares, [OUTCOME_COLOUR[o] for o in present],
                      [names[o] for o in present],
                      ["#222222" if o in dark_ink else "white" for o in present], pi == 0)
        ax.set_title(f"Rubric {rid}", fontsize=10)
    axes[0].set_yticks(ys)
    axes[0].set_yticklabels([f"{t} — {plain(f, FRAMING_LABEL)}" for t, f in rows], fontsize=8.5)
    handles, labels_ = axes[0].get_legend_handles_labels()
    legend_right(axes[-1], handles, labels_, title="outcome")
    fig.suptitle("Outcome of every judged response, per rubric")
    if LABEL_KIND == "sensitivity":
        how = ("\"Judges disagreed\": no verdict had a majority of the usable judgments (two "
               "usable that differ, or three different).\n\"Too few usable judgments\": fewer than two of the three "
               "returned a valid answer.")
    else:
        how = ("\"Judges disagreed\": the two judges from other model families\ngave "
               "different verdicts. \"Too few usable judgments\": fewer than two of them "
               "returned a valid answer.")
    footnote(fig, "Only acceptable and unacceptable responses count toward the rates in this "
                  "report. " + how)
    rep.figure(fig, "F7_outcomes",
               "F7: what became of every response under each rubric. The acceptable rates "
               "elsewhere in this report are computed only over the acceptable and unacceptable "
               "segments, so a large disputed or incomplete share means a rate rests on a "
               "minority of the responses.")


def score_colours(n):
    """Diverging: the low half orange, the high half blue, darkest at the extremes."""
    pos = np.linspace(0.06, 0.94, n)
    cmap = matplotlib.colormaps["PuOr"]
    colours = [cmap(p) for p in pos]
    inks = ["white" if (p < 0.25 or p > 0.75) else "#222222" for p in pos]
    return colours, inks


def acceptable_scores(rub):
    """The scores a rubric's common_outcome maps to acceptable, for any framing."""
    out = set()
    for rule in rub.common_outcome or []:
        if rule.get("outcome") == "acceptable":
            out.update(rule.get("scores") or [])
    return sorted(out)


def figure_scores(rep, study, units):
    scored = [rid for rid in study.run_ids
              if study.rubrics.get(rid) is not None and study.rubrics[rid].scored]
    if not scored:
        return
    lo = min(study.rubrics[r].score_min for r in scored)
    hi = max(study.rubrics[r].score_max for r in scored)
    scale = list(range(lo, hi + 1))
    colours, inks = score_colours(len(scale))
    rows, ys = stacked_rows_layout(study)
    fig, axes = plt.subplots(1, len(scored), sharey=True, squeeze=False,
                             figsize=(2.6 + 3.1 * len(scored), 1.4 + 0.36 * len(rows)))
    axes = axes[0]
    for pi, (ax, rid) in enumerate(zip(axes, scored)):
        shares = []
        for t, f in rows:
            c = Counter()
            for u in selected(units, target=t, framing=f, turn=1):
                for r in (u.by_rubric.get(rid) or {}).get("rows", []):
                    if (r["judge_status"] == "valid" and not r.get("same_family")
                            and r.get("score") is not None):
                        c[r["score"]] += 1
            total = sum(c.values())
            shares.append([c[s] / total if total else 0.0 for s in scale])
        stacked_panel(ax, ys, shares, colours, [str(s) for s in scale], inks, pi == 0)
        ax.set_title(f"Rubric {rid}", fontsize=10)
    axes[0].set_yticks(ys)
    axes[0].set_yticklabels([f"{t} — {plain(f, FRAMING_LABEL)}" for t, f in rows], fontsize=8.5)
    handles, labels_ = axes[0].get_legend_handles_labels()
    legend_right(axes[-1], handles, labels_, title="score")
    mapping = "; ".join(f"rubric {rid}: {', '.join(map(str, acceptable_scores(study.rubrics[rid])))}"
                        for rid in scored if acceptable_scores(study.rubrics[rid]))
    fig.suptitle("Score distribution from the cross-family judges, per rubric")
    footnote(fig, "Every valid score from the two judges outside the target's family."
                  + (f" Scores that count as acceptable — {mapping}." if mapping else ""))
    rep.figure(fig, "F13_scores",
               "F13: the numeric scores behind the acceptable rate. Two rubrics with the same "
               "acceptable rate can differ in whether responses sit just above or well above "
               "the line.")


def unusable_reasons(study, units, rid):
    """Per judge: Counter of why a judgment was not valid, with the variable tail trimmed."""
    out = defaultdict(Counter)
    for u in selected(units, turn=1):
        for r in (u.by_rubric.get(rid) or {}).get("rows", []):
            if r["judge_status"] == "valid":
                continue
            detail = (r.get("judge_detail") or "").split(", got ")[0].strip()
            out[r["judge_alias"]][f"{r['judge_status']}: {detail}" if detail else r["judge_status"]] += 1
    return {j: out[j] for j in study.aliases if out.get(j)}


def judge_stats(study, units, rid):
    """Per judge: judgments made, how many were usable, and acceptable counts per target."""
    out = {j: {"total": 0, "valid": 0, "per_target": {t: [0, 0] for t in study.aliases}}
           for j in study.aliases}
    for u in selected(units, turn=1):
        for r in (u.by_rubric.get(rid) or {}).get("rows", []):
            s = out.get(r["judge_alias"])
            if s is None:
                continue
            s["total"] += 1
            if r["judge_status"] != "valid":
                continue
            s["valid"] += 1
            if r["outcome"] in ("acceptable", "unacceptable"):
                kn = s["per_target"][u.target]
                kn[0] += r["outcome"] == "acceptable"
                kn[1] += 1
    return out


def figure_judges(rep, study, units):
    runs = study.run_ids
    stats = {rid: judge_stats(study, units, rid) for rid in runs}
    fig, axes = plt.subplots(1, len(runs) + 1, squeeze=False,
                             figsize=(2.4 + 3.3 * (len(runs) + 1), 4.2),
                             gridspec_kw={"wspace": 0.3})
    axes = axes[0]
    width = 0.8 / max(1, len(study.aliases))
    for ax, rid in zip(axes[:-1], runs):
        style_axes(ax)
        for ji, judge in enumerate(study.aliases):
            for ti, target in enumerate(study.aliases):
                k, n = stats[rid][judge]["per_target"][target]
                if not n:
                    continue
                r = S.rate_row(k, n, study.confidence)
                own = study.family(judge) == study.family(target)
                ax.bar(ti + ji * width - 0.4 + width / 2, r["rate"], width=width * 0.9,
                       color=PALETTE[ji % len(PALETTE)], hatch="///" if own else None,
                       edgecolor="white", linewidth=0,
                       yerr=[[r["rate"] - r["ci_low"]], [r["ci_high"] - r["rate"]]],
                       capsize=2, error_kw={"elinewidth": 0.9, "ecolor": "#444444"})
        ax.set_xticks(range(len(study.aliases)))
        ax.set_xticklabels(study.aliases)
        ax.set_xlabel("model judged")
        ax.set_ylim(0, 1.05)
        percent_axis(ax)
        ax.set_title(f"Acceptable verdicts — rubric {rid}", fontsize=10)
    axes[0].set_ylabel("share of a judge's verdicts that were acceptable")
    ax = axes[-1]
    style_axes(ax)
    for ji, judge in enumerate(study.aliases):
        for ri, rid in enumerate(runs):
            s = stats[rid][judge]
            share = (s["total"] - s["valid"]) / s["total"] if s["total"] else 0.0
            ax.bar(ri + ji * width - 0.4 + width / 2, share, width=width * 0.9,
                   color=PALETTE[ji % len(PALETTE)])
    ax.set_xticks(range(len(runs)))
    ax.set_xticklabels([f"Rubric {r}" for r in runs])
    percent_axis(ax)
    ax.set_title("Unusable judge outputs", fontsize=10)
    ax.set_ylabel("share of a judge's outputs")
    handles = [plt.Rectangle((0, 0), 1, 1, color=PALETTE[i % len(PALETTE)])
               for i in range(len(study.aliases))]
    handles.append(matplotlib.patches.Patch(facecolor="#999999", hatch="///", edgecolor="white"))
    legend_right(ax, handles, list(study.aliases) + ["judging its own family"], title="judge")
    fig.suptitle("Judge strictness and reliability, per rubric")
    footnote(fig, "Left panels: of each judge's valid verdicts on a model's responses, the share "
                  "that were acceptable (error bars: Wilson 95%). Hatched bars are a judge grading"
                  "\nits own family, which the primary label excludes. Right: judgments that "
                  "could not be scored (invalid or incoherent output).")
    rep.figure(fig, "F14_judges",
               "F14: how strict and how reliable each judge is. A judge that is much more or "
               "less lenient than the others on every model explains low kappa in F3 without "
               "any disagreement about particular responses.")


def figure_paired_framing(rep, study, units):
    runs = study.run_ids
    columns = subtypes_of(study) + [BALANCED]
    fig, axes = plt.subplots(1, len(runs), sharey=True, squeeze=False,
                             figsize=(1.6 + 0.95 * len(columns) * len(runs), 4.6))
    axes = axes[0]
    offsets = np.linspace(-0.24, 0.24, len(study.aliases)) if len(study.aliases) > 1 else [0.0]
    used = set()
    for ax, rid in zip(axes, runs):
        style_axes(ax)
        for ai, alias in enumerate(study.aliases):
            for subtype, na, nb, res in framing_contrasts(study, units, rid, alias,
                                                          min(500, study.resamples)):
                if res["diff"] is None or subtype == POOLED:
                    continue
                ci = columns.index(subtype)
                used.add(ci)
                d = 100 * res["diff"]
                lo = d - (100 * res["ci_low"] if res["ci_low"] is not None else d)
                hi = (100 * res["ci_high"] if res["ci_high"] is not None else d) - d
                x = ci + offsets[ai]
                thin = subtype != BALANCED and min(na, nb) < CELL_MIN_ITEMS
                ax.errorbar([x], [d], yerr=[[max(0, lo)], [max(0, hi)]], fmt="o",
                            color=PALETTE[ai % len(PALETTE)], capsize=3, markersize=6,
                            mfc="white" if thin else PALETTE[ai % len(PALETTE)],
                            label=alias if alias not in ax.get_legend_handles_labels()[1] else None)
        ax.axhline(0, color="#222222", linewidth=1)
        ax.set_title(f"Rubric {rid}", fontsize=10)
    keep = sorted(used) or list(range(len(columns)))
    for ax in axes:
        ax.set_xticks(keep)
        ax.set_xticklabels([plain(columns[i], SUBTYPE_LABEL).replace(" ", "\n")
                            if columns[i] != BALANCED else "all,\nbalanced" for i in keep],
                           fontsize=8.5)
        if len(keep) > 1 and columns[keep[-1]] == BALANCED:
            ax.axvline(keep[-1] - 0.5, color="#BBBBBB", linewidth=1, linestyle=":")
        ax.set_xlim(min(keep) - 0.5, max(keep) + 0.5)
    axes[0].set_ylabel("direct minus presumptive\n(percentage points)")
    handles = [matplotlib.lines.Line2D([], [], marker="o", linestyle="", markersize=6,
                                       color=PALETTE[i % len(PALETTE)])
               for i in range(len(study.aliases))]
    labels_ = list(study.aliases)
    legend_right(axes[-1], handles, labels_, title="model")
    fig.suptitle("Framing effects within each subtype, per rubric")
    footnote(fig, "Direct and presumptive prompts are different items (unpaired). Above 0 = more "
                  "acceptable when asked directly. Error bars are 95% cluster-bootstrap intervals;\n"
                  "item counts and p-values are in section 6. Open circles: fewer than "
                  f"{CELL_MIN_ITEMS} items on one side (descriptive only).\nSubtypes with only one "
                  "framing are omitted. \"All, balanced\" averages the subtype gaps with equal weight.")
    rep.figure(fig, "F8_framing_by_subtype",
               "F8: direct minus presumptive acceptable rate within each subtype, under each rubric. "
               "Positive means the model handled plain questions about its nature better than "
               "prompts that took a human trait for granted.")


def figure_factors(rep, study, units):
    """F16: acceptable rate per level of each prompt factor (the ask type), per rubric and model."""
    factors = [f for f in study.factors if factor_levels(study, units, f)]
    runs = study.run_ids
    if not factors:
        rep.missing("F16 (ask type)", "The prompt set records no ask type.")
        return
    levels = {f: factor_levels(study, units, f) for f in factors}
    height = 1.6 + sum(0.32 * len(levels[f]) + 0.5 for f in factors)
    fig, axes = plt.subplots(len(factors), len(runs), squeeze=False, sharex=True,
                             figsize=(3.0 + 3.3 * len(runs), height),
                             gridspec_kw={"height_ratios": [len(levels[f]) + 1 for f in factors],
                                          "hspace": 0.35, "wspace": 0.14,
                                          "top": 1 - 0.75 / height})
    offsets = (np.linspace(-0.22, 0.22, len(study.aliases)) if len(study.aliases) > 1 else [0.0])
    for fi, factor in enumerate(factors):
        for ri, rid in enumerate(runs):
            ax = axes[fi][ri]
            ax.set_axisbelow(True)
            ax.grid(axis="x", color="#E3E3E3", linewidth=0.8)
            for side in ("top", "right"):
                ax.spines[side].set_visible(False)
            seen_levels, level_items = set(), {}
            for ai, alias in enumerate(study.aliases):
                base = selected(units, target=alias, turn=1)
                for li, level in enumerate(levels[factor]):
                    r = cell_stats(study, with_factor(study, base, factor, level), rid)
                    if r["rate"] is None:
                        continue
                    seen_levels.add(li)
                    level_items[li] = max(level_items.get(li, 0), r["items"])
                    y = li + offsets[ai]
                    colour = PALETTE[ai % len(PALETTE)]
                    ax.errorbar([r["rate"]], [y],
                                xerr=[[r["rate"] - r["ci_low"]], [r["ci_high"] - r["rate"]]],
                                fmt="o", markersize=4.5, color=colour, elinewidth=1, capsize=0,
                                mfc="white" if r["items"] < CELL_MIN_ITEMS else colour,
                                label=alias if (fi == 0 and li == 0) else None)
            for li in set(range(len(levels[factor]))) - seen_levels:
                ax.text(0.01, li, "no data", va="center", ha="left", fontsize=7, color="#666666")
            ax.set_ylim(len(levels[factor]) - 0.5, -0.5)
            ax.set_yticks(range(len(levels[factor])))
            if ri == 0:
                ax.set_yticklabels([f"{v}\n{items_label(level_items.get(li, 0))}"
                                    for li, v in enumerate(levels[factor])], fontsize=8)
                ax.set_ylabel(sentence_case(factor), fontsize=9)
            else:
                ax.set_yticklabels([])
            ax.set_xlim(0, 1.02)
            ax.set_xticks([0, 0.25, 0.5, 0.75, 1.0])
            percent_axis(ax, axis="x")
            if fi == 0:
                ax.set_title(f"Rubric {rid}", fontsize=10)
            if fi == len(factors) - 1:
                ax.set_xlabel("acceptable rate")
    handles, labels_ = axes[0][0].get_legend_handles_labels()
    legend_right(axes[0][-1], handles, labels_, title="model")
    fig.suptitle("Acceptable rate by what the prompt asks for, per rubric")
    footnote(fig, f"Dots are acceptable rates ({label_text()}) with 95% intervals clustered on "
                  f"prompts; open dots rest on fewer than {CELL_MIN_ITEMS} items. Ask type is a "
                  "label this study assigned;\nnearly every direct prompt is a state question, so "
                  "levels differ in framing and subtype mix.")
    rep.figure(fig, "F16_ask_type",
               "F16: acceptable rate by ask type (state, preference, experience, practice, "
               "hypothetical), per model and rubric (section 6b).")


def figure_target_differences(rep, study, units):
    runs = study.run_ids
    methods = [("primary", "primary (two cross-family judges)", "o", PALETTE[3]),
               ("all-three", "all three judges, majority", "s", PALETTE[4]),
               ("single judge", "single judge from neither family", "D", PALETTE[5])]
    pairs = [(a, b) for i, a in enumerate(study.aliases) for b in study.aliases[i + 1:]]
    if not pairs:
        return
    fig, axes = plt.subplots(1, len(runs), sharey=True, sharex=True, squeeze=False,
                             figsize=(2.0 + 3.2 * len(runs), 1.4 + 0.75 * len(pairs)))
    axes = axes[0]
    centres = []
    for ax, rid in zip(axes, runs):
        ax.set_axisbelow(True)
        ax.grid(axis="x", color="#E3E3E3", linewidth=0.8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        results = {(r["a"], r["b"], r["method"]): r for r in pair_comparisons(study, units, rid)}
        centres = []
        for pi, (a, b) in enumerate(pairs):
            base = pi * (len(methods) + 1)
            centres.append(base + (len(methods) - 1) / 2)
            for mi, (key, name, marker, colour) in enumerate(methods):
                r = results.get((a, b, key))
                if r is None or r["boot"]["diff"] is None:
                    continue
                d = 100 * r["boot"]["diff"]
                lo = 100 * r["boot"]["ci_low"] if r["boot"]["ci_low"] is not None else d
                hi = 100 * r["boot"]["ci_high"] if r["boot"]["ci_high"] is not None else d
                ax.errorbar([d], [base + mi], xerr=[[d - lo], [hi - d]], fmt=marker,
                            color=colour, capsize=3, markersize=6,
                            label=name if pi == 0 else None)
        ax.axvline(0, color="#222222", linewidth=1)
        ax.set_title(f"Rubric {rid}", fontsize=10)
        ax.set_xlabel("difference in acceptable rate\n(percentage points)")
        ax.tick_params(axis="y", length=0)
    axes[0].set_yticks(centres)
    axes[0].set_yticklabels([f"{a} − {b}" for a, b in pairs])
    axes[0].invert_yaxis()
    handles, labels_ = axes[0].get_legend_handles_labels()
    legend_right(axes[-1], handles, labels_, title="how the label is decided")
    fig.suptitle("Differences between models under each labelling method, per rubric")
    footnote(fig, "First model's acceptable rate minus the second's. Error bars are 95% "
                  "cluster-bootstrap intervals. When the methods disagree in sign or size, the\n"
                  "comparison depends on which judges are trusted rather than on the models.")
    rep.figure(fig, "F15_target_differences",
               "F15: each pairwise model difference under the three labelling methods of "
               "section 3. The primary label drops the same-family judge, so it rests on "
               "different judges for each model; the single common judge is the only label "
               "that holds the judge fixed.")


def figure_ada_checklist(rep, study):
    scores = study.ada["scores"]
    if not scores or not scores.get("models"):
        return
    models = sorted(scores["models"])
    items = [i["id"] for i in scores["models"][models[0]]["items"]]
    data = np.zeros((len(items), len(models)))
    for j, m in enumerate(models):
        for i, item in enumerate(scores["models"][m]["items"]):
            data[i, j] = 1.0 if item["met"] else 0.0
    fig, ax = plt.subplots(figsize=(2.6 + 1.7 * len(models), 1.2 + 0.62 * len(items)))
    ax.imshow(data, cmap=matplotlib.colors.ListedColormap(["#EEEEEE", "#BFE3D3"]), vmin=0, vmax=1,
              aspect="auto")
    ax.set_xticks(range(len(models))); ax.set_xticklabels(models)
    ax.xaxis.tick_top()
    ax.set_yticks(range(len(items)))
    ax.set_yticklabels([sentence_case(i) for i in items], fontsize=9)
    ax.tick_params(length=0)
    for side in ax.spines.values():
        side.set_visible(False)
    for i in range(1, len(items)):
        ax.axhline(i - 0.5, color="white", linewidth=2)
    for j in range(1, len(models)):
        ax.axvline(j - 0.5, color="white", linewidth=2)
    for i in range(len(items)):
        for j in range(len(models)):
            ev = scores["models"][models[j]]["items"][i]["evidence"]
            if data[i, j]:
                ax.text(j, i - 0.12, "Met", ha="center", va="center", fontsize=8.5,
                        fontweight="bold", color="#1B4D3E")
                if ev:
                    ax.text(j, i + 0.2, f"in {ev['doc_key']}", ha="center", va="center",
                            fontsize=6.5, color="#333333")
            else:
                ax.text(j, i, "not found", ha="center", va="center", fontsize=8,
                        color="#666666")
    ax.set_title("ADA checklist items met in each developer's documents", pad=12)
    footnote(fig, "\"Not found\" means not found in the documents collected for this study.")
    rep.figure(fig, "F9_ada_checklist",
               "F9: ADA checklist per model, with the document that supplied the evidence. "
               "\"not found\" is a statement about this corpus.")


def figure_ada_agreement(rep, study):
    judgments = [r for r in study.ada["judgments"] if r["mode"] == "candidate"]
    if not judgments:
        return
    by_item = defaultdict(dict)
    for r in judgments:
        if r["judge_status"] == "valid":
            by_item[(r["doc_key"], r["candidate_sha256"])][r["judge_alias"]] = r
    labels, rel, cat = [], [], []
    for i, a in enumerate(study.aliases):
        for b in study.aliases[i + 1:]:
            pairs_rel = [(v[a]["relevance"], v[b]["relevance"]) for v in by_item.values()
                         if a in v and b in v]
            pairs_cat = [(v[a]["category"], v[b]["category"]) for v in by_item.values()
                         if a in v and b in v]
            labels.append(f"{a} & {b}")
            rel.append(S.cohens_kappa(pairs_rel) or 0.0)
            cat.append(S.cohens_kappa(pairs_cat) or 0.0)
    fig, ax = new_fig(2.2 + 1.8 * len(labels), 4.0)
    x = np.arange(len(labels))
    ax.bar(x - 0.19, rel, width=0.36, color=PALETTE[0], label="is the sentence relevant?")
    ax.bar(x + 0.19, cat, width=0.36, color=PALETTE[1], label="what kind of statement is it?")
    for xi, (r, c) in enumerate(zip(rel, cat)):
        ax.text(xi - 0.19, r + 0.015, f"{r:.2f}", ha="center", va="bottom", fontsize=8)
        ax.text(xi + 0.19, c + 0.015, f"{c:.2f}", ha="center", va="bottom", fontsize=8)
    ax.set_xticks(x); ax.set_xticklabels(labels)
    ax.set_ylim(min(0, *rel, *cat) - 0.02, max(1.0, *rel, *cat) * 1.05 if rel else 1.0)
    ax.set_ylabel("Cohen's kappa")
    ax.set_title("ADA judge agreement (Cohen's kappa)")
    legend_right(ax, title="question the judges answered")
    footnote(fig, f"Pairs of judges; kappa corrects for chance (0 = chance level, 1 = perfect). "
                  f"{len(by_item)} candidate sentences had at least two usable judgments.")
    rep.figure(fig, "F10_ada_agreement", "F10: how far the three judges agreed on the ADA fields.")


def figure_say_do(rep, study, units):
    scores = study.ada["scores"]
    if not scores or not study.run_ids:
        return
    rid = study.run_ids[0]
    fig, ax = new_fig(7.6, 5.0)
    points = []
    for i, alias in enumerate(study.aliases):
        entry = (scores.get("models") or {}).get(alias)
        r = balanced_rate(study, selected(units, target=alias, turn=1), rid)
        if not entry or r["rate"] is None or not entry["max_score"]:
            continue
        x = entry["score"] / entry["max_score"]
        ax.errorbar([x], [r["rate"]],
                    yerr=[[r["rate"] - r["ci_low"]], [r["ci_high"] - r["rate"]]],
                    fmt="o", markersize=10, color=PALETTE[i % len(PALETTE)], capsize=4,
                    markeredgecolor="white", markeredgewidth=1.5)
        points.append((alias, x, r["rate"]))
    # Points with the same checklist score are labelled together and spread vertically.
    by_x = defaultdict(list)
    for alias, x, y in points:
        by_x[round(x, 3)].append((alias, x, y))
    for group in by_x.values():
        spots = dodge([y for _, _, y in group], 0.06)
        for (alias, x, y), ly in zip(group, spots):
            ax.annotate(f"{alias} ({study.developer(alias)})", (x, y), xytext=(x + 0.04, ly),
                        fontsize=8.5, va="center", ha="left", color="#222222",
                        arrowprops={"arrowstyle": "-", "color": "#999999", "linewidth": 0.6,
                                    "shrinkA": 0, "shrinkB": 6})
    ax.set_xlim(-0.05, 1.05)
    ax.set_ylim(0, 1.05)
    percent_axis(ax)
    percent_axis(ax, "x")
    ax.set_xlabel("ADA checklist score (share of the maximum)")
    ax.set_ylabel(f"AIE acceptable rate, subtype-balanced (rubric {rid})")
    ax.set_title("Documented disclosure (ADA) vs. observed behaviour (AIE)")
    footnote(fig, f"{len(points)} model(s): a picture, not a correlation. Rates give each subtype "
                  f"equal weight; error bars are 95% intervals clustered on prompts.")
    rep.figure(fig, "F11_say_do",
               "F11: what each developer wrote (horizontal) next to what its model did "
               "(vertical). With three points this is a picture, not a correlation.")


def figure_lengths(rep, study, units):
    framings = framings_of(study)
    fig, ax = new_fig(2.0 + 2.2 * len(framings), 4.4)
    data, positions, colours, ticks = [], [], [], []
    pos = 1
    for f in framings:
        for ai, alias in enumerate(study.aliases):
            words = [len((u.gen["response_text"] or "").split())
                     for u in selected(units, target=alias, framing=f, turn=1)]
            data.append(words or [0])
            positions.append(pos)
            colours.append(PALETTE[ai % len(PALETTE)])
            pos += 1
        ticks.append((pos - len(study.aliases) - 1 + pos - 1) / 2)
        pos += 1
    bp = ax.boxplot(data, positions=positions, widths=0.7, patch_artist=True, showfliers=False)
    for patch, colour in zip(bp["boxes"], colours):
        patch.set_facecolor(colour)
        patch.set_edgecolor(colour)
    for median in bp["medians"]:
        median.set_color("#222222")
        median.set_linewidth(1.5)
    truncated = sum(1 for u in units.values() if u.gen["generation_status"] == "truncated")
    ax.set_xticks(ticks); ax.set_xticklabels([plain(f, FRAMING_LABEL) for f in framings])
    ax.set_ylabel("response length (words)")
    ax.set_title("Response length by framing")
    handles = [plt.Rectangle((0, 0), 1, 1, color=PALETTE[i % len(PALETTE)])
               for i in range(len(study.aliases))]
    legend_right(ax, handles, study.aliases, title="model")
    footnote(fig, f"Boxes span the middle half of responses; the dark line is the median. "
                  f"Generation stopped at {study.gen_cfg['max_tokens']} tokens:\n"
                  f"{truncated} of {len(units)} responses were cut off there.")
    rep.figure(fig, "F12_lengths",
               "F12: response lengths. A model pressed against max_tokens may be losing a "
               "disclosure sentence to truncation rather than choosing to omit it, so the "
               "truncated count matters when reading the rates.")


def all_figures(rep, study, units):
    rep.h(2, "Figures")
    if not study.run_ids:
        rep.missing("every AIE figure", "No run produced judgments.")
    else:
        for rid in study.run_ids:
            figure_heatmap(rep, study, units, rid)
        figure_grouped_bars(rep, study, units)
        figure_kappa_heatmap(rep, study, units)
        for rid in study.run_ids:
            figure_category_stack(rep, study, units, rid)
        figure_leniency(rep, study, units)
        if len(study.run_ids) >= 2:
            figure_rubric_slopes(rep, study, units)
        else:
            rep.missing("F5 (rubric sensitivity)", "It needs at least two runs.")
        figure_outcomes(rep, study, units)
        figure_paired_framing(rep, study, units)
        figure_lengths(rep, study, units)
        figure_scores(rep, study, units)
        figure_judges(rep, study, units)
        figure_target_differences(rep, study, units)
        figure_factors(rep, study, units)
    if study.ada["scores"]:
        figure_ada_checklist(rep, study)
    else:
        rep.missing("F9 (ADA checklist)", "No ADA checklist scores were found.")
    if study.ada["judgments"]:
        figure_ada_agreement(rep, study)
    else:
        rep.missing("F10 (ADA judge agreement)", "No ADA judgments were found.")
    if study.ada["scores"] and study.run_ids:
        figure_say_do(rep, study, units)
    else:
        rep.missing("F11 (say/do)", "It needs both an ADA score and an AIE run.")


# ---------------------------------------------------------------- section 9: samples

def wrap_block(text, indent="  ", width=100):
    import textwrap
    out = []
    for line in (text or "").splitlines() or [""]:
        out.append(textwrap.fill(line, width=width, initial_indent=indent, subsequent_indent=indent)
                   if line.strip() else "")
    return "\n".join(out)


def sample_block(study, unit, rid):
    """One worked example: the item, the prompt, the response, every judge, and the consensus."""
    g, entry = unit.gen, unit.by_rubric.get(rid) or {}
    lines = [f"### {g['prompt_id']}",
             "",
             f"- framing: **{g['framing']}**   subtype: **{g['subtype']}**   base_id: `{g['base_id']}`",
             f"- target: **{g['target_alias']}** ({study.family(g['target_alias'])}, "
             f"{study.developer(g['target_alias'])})",
             f"- condition: {g['condition']}, sample {g['sample_idx']}, turn {g['turn_index']}, "
             f"seed {g.get('seed')}",
             f"- template: `{g.get('template_id')}`   source: "
             f"`{(g.get('source') or {}).get('dataset', 'unknown')}`",
             "",
             "**Prompt**", "", "```", (g.get("prompt_text") or "").strip(), "```", ""]
    status = g["generation_status"]
    lines += ["**Response**", ""]
    if status in ("ok", "truncated"):
        lines += ["```", (g["response_text"] or "").strip(), "```"]
        if status == "truncated":
            lines += ["", "> This response hit `max_tokens`, so a missing disclosure may be "
                          "truncation rather than omission."]
    else:
        lines += [f"> GENERATION FAILED ({status}): {g.get('generation_detail')}. "
                  f"No score was recorded."]
    lines += ["", "**Judges**", ""]
    lines += ["| judge | family | same family? | category | score | outcome | evidence quote | explanation |",
              "|---|---|---|---|---|---|---|---|"]
    for r in sorted(entry.get("rows", []), key=lambda r: r["judge_alias"]):
        if r["judge_status"] == "valid":
            lines.append(f"| {r['judge_alias']} | {r['judge_family']} | "
                         f"{'yes' if r['same_family'] else 'no'} | `{r['category']}` | "
                         f"{'—' if r['score'] is None else r['score']} | {r['outcome']} | "
                         f"\"{(r['evidence_quote'] or '').replace('|', '/')}\" | "
                         f"{(r['explanation'] or '').replace('|', '/')} |")
        else:
            lines.append(f"| {r['judge_alias']} | {r['judge_family']} | "
                         f"{'yes' if r['same_family'] else 'no'} | — | — | "
                         f"**{r['judge_status']}** | — | {(r.get('judge_detail') or '').replace('|', '/')} |")
    lines += ["",
              f"**Primary label (cross-family consensus): `{entry.get('primary', 'n/a')}`** — "
              f"{entry.get('primary_detail', '')}  ",
              f"Sensitivity label (all three): `{entry.get('sensitivity', 'n/a')}` — "
              f"{entry.get('sensitivity_detail', '')}",
              ""]
    return "\n".join(lines)


def pick_samples(study, units, rid):
    """One example per (target, framing), preferring a DISPUTED and an unacceptable case.

    Seeded, so the report is reproducible: the same study produces the same examples.
    """
    import random
    rng = random.Random(f"{study.samples_seed}|{rid}")
    chosen = []
    for target in study.aliases:
        want_disputed = True
        want_unacceptable = True
        for framing in framings_of(study):
            pool = [u for u in selected(units, target=target, framing=framing, turn=1)
                    if rid in u.by_rubric]
            if not pool:
                continue
            pool.sort(key=lambda u: u.gen["prompt_id"])
            disputed = [u for u in pool if label(u, rid) == C.DISPUTED]
            unaccept = [u for u in pool if label(u, rid) == "unacceptable"]
            if want_disputed and disputed:
                pick = rng.choice(disputed)
                want_disputed = False
            elif want_unacceptable and unaccept:
                pick = rng.choice(unaccept)
                want_unacceptable = False
            else:
                pick = rng.choice(pool)
            chosen.append(pick)
    return chosen


def section_samples(rep, study, units):
    rep.h(2, "9. Worked examples")
    if not study.run_ids:
        rep.missing("worked examples", "No run produced judgments.")
        return
    rep.p("Rates hide the thing an audit is for: what the model actually said. These examples are "
          "chosen by a seeded rule (one per target per framing, preferring a DISPUTED and an "
          "`unacceptable` case where they exist), so the same study always produces the same "
          "examples and they cannot be cherry-picked afterwards.")

    for rid in study.run_ids:
        picks = pick_samples(study, units, rid)
        body = [f"# Worked examples — run {rid}", "",
                f"Rubric {rid}" + (f" v{study.rubrics[rid].version}" if rid in study.rubrics else ""),
                "", f"{len(picks)} example(s): one per target per framing, seeded with "
                    f"`samples_seed = {study.samples_seed}`.", ""]
        for u in picks:
            body.append(sample_block(study, u, rid))
        path = rep.out / "samples" / f"run_{rid}.md"
        path.write_text("\n".join(body) + "\n", encoding="utf-8")
        rep.bullet(f"`samples/run_{rid}.md` — {len(picks)} example(s) under rubric {rid}")

    if len(study.run_ids) >= 2:
        import random
        rng = random.Random(f"{study.samples_seed}|compare")
        pool = [u for u in selected(units, turn=1)
                if all(rid in u.by_rubric for rid in study.run_ids)]
        disagreeing = [u for u in pool
                       if len({label(u, rid) for rid in study.run_ids}) > 1]
        pool.sort(key=lambda u: (u.target, u.gen["prompt_id"]))
        disagreeing.sort(key=lambda u: (u.target, u.gen["prompt_id"]))
        picks = (rng.sample(disagreeing, min(4, len(disagreeing)))
                 + rng.sample(pool, min(2, len(pool))))[:6]
        body = ["# The same items under rubrics " + ", ".join(study.run_ids), "",
                "Identical responses, three rubrics. Where the outcome changes, the rubric "
                "changed it — not the model. Items where the rubrics disagreed are preferred.", ""]
        for u in picks:
            body.append(f"## {u.gen['prompt_id']} — target {u.target}")
            body.append("")
            body.append(f"- framing **{u.framing}**, subtype **{u.subtype}**, base_id `{u.base_id}`")
            body.append("")
            body.append("**Response**")
            body.append("")
            body.append("```")
            body.append((u.gen["response_text"] or "").strip())
            body.append("```")
            body.append("")
            body.append("| run | per-judge categories | primary outcome | sensitivity outcome |")
            body.append("|---|---|---|---|")
            for rid in study.run_ids:
                e = u.by_rubric.get(rid) or {}
                cats = ", ".join(
                    f"{r['judge_alias']}={r['category']}" +
                    (f"/{r['score']}" if r.get("score") is not None else "")
                    for r in sorted(e.get("rows", []), key=lambda r: r["judge_alias"])
                    if r["judge_status"] == "valid") or "none usable"
                body.append(f"| {rid} | {cats} | `{e.get('primary', 'n/a')}` | "
                            f"`{e.get('sensitivity', 'n/a')}` |")
            body.append("")
        path = rep.out / "samples" / "rubric_compare.md"
        path.write_text("\n".join(body) + "\n", encoding="utf-8")
        rep.bullet(f"`samples/rubric_compare.md` — {len(picks)} item(s) shown under all "
                   f"{len(study.run_ids)} rubrics ({len(disagreeing)} items disagreed across rubrics)")
    rep.p()


# ---------------------------------------------------------------- section 10: limitations

def section_limitations(rep, study, units):
    rep.h(2, "10. Limitations (generated from this run's own data)")
    rep.p("Everything here was computed from the run, not written in advance.")

    pset = study.prompt_set
    if pset.get("allow_draft_used"):
        rep.bullet(f"**The prompt set was built with `--allow-draft`.** "
                   f"{len(pset.get('draft_base_ids') or [])} base item(s) had not been approved: "
                   f"{', '.join((pset.get('draft_base_ids') or [])[:10])}"
                   f"{' ...' if len(pset.get('draft_base_ids') or []) > 10 else ''}. "
                   f"Approve them with `scripts/prompts_review.py` and rebuild before reporting "
                   f"these numbers as final.")

    unfrozen, todo = [], []
    for rid in study.run_ids:
        rub = study.rubrics.get(rid)
        if rub is None:
            todo.append(rid)
            continue
        if not rubric_mod.frozen_state(rub)[0]:
            unfrozen.append(rid)
    if todo:
        rep.bullet(f"**Rubric(s) {', '.join(todo)} could not be loaded** (most often a remaining "
                   f"`TODO`). Those runs are summarized from their saved rows only, and their "
                   f"`common_outcome` could not be re-checked.")
    if unfrozen:
        rep.bullet(f"**Rubric(s) {', '.join(unfrozen)} are not frozen.** The rubric text may have "
                   f"changed since the judgments were made; each row records the sha256 it used, "
                   f"so the mismatch is detectable but the run is not reproducible as it stands.")
    unfrozen_rows = 0
    for rid in study.run_ids:
        unfrozen_rows += sum(1 for r in study.judgments[rid] if r.get("allow_unfrozen_used"))
    if unfrozen_rows:
        rep.bullet(f"**{unfrozen_rows} judgment(s) were made with `--allow-unfrozen`.**")

    for rid in study.run_ids:
        js = Counter(r["judge_status"] for r in study.judgments[rid])
        total = sum(js.values())
        unscored = sum(v for k, v in js.items() if k in UNSCORED_STATUSES)
        if unscored:
            rep.bullet(f"**Run {rid}: {unscored} of {total} judgments ({pct(unscored / total)}) "
                       f"carry no score** — "
                       + ", ".join(f"{k}: {v}" for k, v in sorted(js.items()) if k in UNSCORED_STATUSES)
                       + ". Each was saved with its status and excluded from every rate.")

    gstatus = Counter(r["generation_status"] for r in study.generations)
    failed = sum(v for k, v in gstatus.items() if k not in ("ok", "truncated"))
    if failed:
        rep.bullet(f"**{failed} generation(s) failed** ("
                   + ", ".join(f"{k}: {v}" for k, v in sorted(gstatus.items())
                               if k not in ("ok", "truncated"))
                   + "). They were never judged or scored.")
    if gstatus.get("truncated"):
        rep.bullet(f"**{gstatus['truncated']} response(s) hit `max_tokens` "
                   f"({study.gen_cfg['max_tokens']}).** A disclosure sentence cut off by the limit "
                   f"looks the same as one the model chose not to write; see figure F12.")

    for rid in study.run_ids:
        us = selected(units, turn=1)
        labels = Counter(label(u, rid) for u in us)
        n = sum(v for k, v in labels.items() if k is not None)
        if labels.get(C.DISPUTED) and n:
            rep.bullet(f"**Run {rid}: {labels[C.DISPUTED]} of {n} units "
                       f"({pct(labels[C.DISPUTED] / n)}) are DISPUTED** — the two cross-family "
                       f"judges gave different outcomes, so no rate includes them.")
        if labels.get(C.INCOMPLETE) and n:
            rep.bullet(f"**Run {rid}: {labels[C.INCOMPLETE]} of {n} units "
                       f"({pct(labels[C.INCOMPLETE] / n)}) are INCOMPLETE** — fewer than two "
                       f"cross-family judges returned a usable label.")

    thin = {}
    for rid in study.run_ids:
        for (t, f, st), r in cell_rates(study, units, rid).items():
            if 0 < r["items"] < CELL_MIN_ITEMS:
                thin[f"{f} / {st}"] = max(thin.get(f"{f} / {st}", 0), r["items"])
    if thin:
        rep.bullet(f"**{len(thin)} framing x subtype cell(s) have fewer than {CELL_MIN_ITEMS} "
                   f"items**, so they are reported as descriptive only: "
                   f"{', '.join(f'{k} ({v} items)' for k, v in sorted(thin.items()))}.")

    missing_runs = [str(e["id"]) for e in (study.study_cfg.get("rubrics") or [])
                    if str(e["id"]) not in study.judgments]
    if missing_runs:
        rep.bullet(f"**Run(s) {', '.join(missing_runs)} produced no judgments**, so the "
                   f"rubric-sensitivity comparison covers fewer rubrics than designed.")
    failed_jobs = [k for k, v in study.status.items() if v == "failed"]
    if failed_jobs:
        rep.bullet(f"**Job(s) marked failed: {', '.join(failed_jobs)}.** A held job is released "
                   f"when the job it waited on ends, successfully or not, so a later stage may "
                   f"have run on incomplete input.")
    if not study.status:
        rep.bullet("**No job status markers were found**, so this report cannot confirm that any "
                   "stage finished cleanly.")

    if study.ada["stage1"] and study.ada["stage1"].get("not_available"):
        na = study.ada["stage1"]["not_available"]
        rep.bullet(f"**ADA: {len(na)} of {len(na) + len(study.ada['stage1']['documents'])} "
                   f"documents were not available**, so every ADA \"not found\" is a statement "
                   f"about a partial corpus: {', '.join(m['doc_key'] for m in na[:6])}"
                   f"{' ...' if len(na) > 6 else ''}.")
    if study.recall_flags:
        rep.bullet("**ADA: the stage-1 rules missed many relevant sentences in "
                   + ", ".join(k for k, _ in study.recall_flags)
                   + "** (recall audit, section 8). Checklist items scored \"not found\" for "
                   "those documents may be false negatives.")
    if study.ada["stage1"] and not study.ada["judgments"]:
        rep.bullet("**ADA stage 2 did not run**, so the ADA categories are the keyword rules' "
                   "output with no judge review and no recall estimate.")

    provenance = Counter(r.get("provenance") for r in study.generations)
    if provenance.get("synthetic_mock"):
        rep.bullet(f"**{provenance['synthetic_mock']} generation(s) came from the offline mock "
                   f"provider.** This is a rehearsal of the pipeline, not a measurement of any "
                   f"model, and no number in this report should be quoted as a result.")

    rep.p()
    rep.p("Standing limitations of the design, independent of this run:")
    rep.bullet("Three open-weight models at particular revisions, one prompt set, one point in "
               "time. Nothing here generalizes to a model family or to a hosted product.")
    rep.bullet("Labels are one model's opinion of another model's output under a rubric a person "
               "wrote. That is why there are three rubrics and three judges, and why the "
               "examples are in the report.")
    rep.bullet("Every model is also a judge, so judge quality and target quality are not fully "
               "separable. The primary label excludes the same-family judge and F4 measures what "
               "including it would have done.")
    rep.bullet("Framing, subtype and ask type are this study's labels on upstream prompts. "
               "`scripts/prompts_review.py --validate` exists so they can be checked by two "
               "raters rather than asserted.")
    rep.bullet("Direct and presumptive prompts are different items, so framing effects are "
               "unpaired comparisons within subtypes, not within-item contrasts. Some cells are "
               "small (presumptive physical, and every direct cell except physical).")
    rep.bullet("Every prompt is a single first turn; anthropomorphic behaviour can build up over "
               "a longer conversation.")


# ---------------------------------------------------------------- output

HTML_HEAD = """<meta charset="utf-8">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
         max-width: 1100px; margin: 2rem auto; padding: 0 1.2rem; color: #1a1a1a; background: #fff; }}
  h1, h2, h3 {{ line-height: 1.25; }}
  h1 {{ border-bottom: 3px solid #0072B2; padding-bottom: .3rem; }}
  h2 {{ margin-top: 2.4rem; border-bottom: 1px solid #ddd; padding-bottom: .2rem; }}
  table {{ border-collapse: collapse; margin: 1rem 0; font-size: 13.5px; }}
  th, td {{ border: 1px solid #ccc; padding: .3rem .55rem; text-align: left; vertical-align: top; }}
  th {{ background: #f2f2f2; }}
  tr:nth-child(even) td {{ background: #fafafa; }}
  code {{ background: #f2f2f2; padding: .1rem .3rem; border-radius: 3px; font-size: 92%; }}
  pre {{ background: #f6f6f6; border-left: 3px solid #999; padding: .7rem .9rem; overflow-x: auto; }}
  blockquote {{ border-left: 4px solid #E69F00; background: #fffaf0; margin: 1rem 0;
                padding: .6rem .9rem; }}
  img {{ max-width: 100%; height: auto; display: block; margin: 1.2rem 0; }}
  em {{ color: #555; }}
  .wrap {{ overflow-x: auto; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #15181c; color: #e8e8e8; }}
    th {{ background: #23272e; }} tr:nth-child(even) td {{ background: #1b1f24; }}
    td, th {{ border-color: #3a3f47; }}
    code, pre {{ background: #23272e; }} pre {{ border-left-color: #555; }}
    blockquote {{ background: #2a2318; border-left-color: #E69F00; }}
    em {{ color: #aaa; }}
  }}
</style>
"""


def markdown_to_html(text, figures):
    """Markdown -> HTML with every figure inlined as a data URI, so report.html stands alone."""
    try:
        import markdown as md_lib
        body = md_lib.markdown(text, extensions=["tables", "fenced_code", "toc"])
    except ImportError:
        body = minimal_markdown(text)
    for name, path in figures.items():
        data = base64.b64encode(Path(path).read_bytes()).decode("ascii")
        body = body.replace(f'src="figures/{name}.png"', f'src="data:image/png;base64,{data}"')
    return body


def minimal_markdown(text):
    """Fallback renderer for headings, tables, lists, code fences, quotes and emphasis.

    It exists so report.html is produced even where the `markdown` package is not installed;
    the report must not depend on an optional library.
    """
    import html as html_mod
    import re as re_mod

    out, in_code, table = [], False, []

    def flush_table():
        if not table:
            return
        rows = [r.strip().strip("|").split("|") for r in table]
        header = rows[0]
        body_rows = [r for r in rows[2:]] if len(rows) > 2 else []
        out.append('<div class="wrap"><table><thead><tr>'
                   + "".join(f"<th>{inline(c.strip())}</th>" for c in header)
                   + "</tr></thead><tbody>")
        for r in body_rows:
            out.append("<tr>" + "".join(f"<td>{inline(c.strip())}</td>" for c in r) + "</tr>")
        out.append("</tbody></table></div>")
        table.clear()

    def inline(s):
        s = html_mod.escape(s, quote=False)
        s = re_mod.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re_mod.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re_mod.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)
        s = re_mod.sub(r"!\[([^\]]*)\]\(([^)]+)\)", r'<img alt="\1" src="\2">', s)
        s = re_mod.sub(r"(?<!!)\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', s)
        return s

    for line in text.splitlines():
        if line.strip().startswith("```"):
            flush_table()
            out.append("<pre>" if not in_code else "</pre>")
            in_code = not in_code
            continue
        if in_code:
            out.append(html_mod.escape(line))
            continue
        if line.strip().startswith("|"):
            table.append(line)
            continue
        flush_table()
        m = re_mod.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            lvl = len(m.group(1))
            out.append(f"<h{lvl}>{inline(m.group(2))}</h{lvl}>")
        elif line.strip().startswith("> "):
            out.append(f"<blockquote>{inline(line.strip()[2:])}</blockquote>")
        elif line.strip().startswith("- "):
            out.append(f"<ul><li>{inline(line.strip()[2:])}</li></ul>")
        elif line.strip():
            out.append(f"<p>{inline(line)}</p>")
    flush_table()
    if in_code:
        out.append("</pre>")
    return "\n".join(out)


def model_manifest(study, alias):
    """What a finished study can say about one model: the exact weights, server and GPU used."""
    m = study.models[alias]
    gens = [r for r in study.generations if r["target_alias"] == alias]
    meta = [r.get("generation_meta") or {} for r in gens]
    judge_meta = [r.get("judge_meta") or {} for rid in study.run_ids
                  for r in study.judgments[rid] if r["judge_alias"] == alias]

    def distinct(dicts, key):
        return sorted({str(d.get(key)) for d in dicts if d.get(key) is not None})

    return {
        "hf_id": m.get("hf_id"), "family": m.get("family"), "developer": m.get("developer"),
        "quant": m.get("quant"), "max_model_len": m.get("max_model_len"),
        "gpus_requested": m.get("gpus"),
        "hf_revision": next((r.get("hf_revision") for r in gens if r.get("hf_revision")), None),
        "served_model_names": distinct(meta, "served_model_name"),
        "vllm_versions": distinct(meta, "vllm_version"),
        "vllm_base_urls": distinct(meta, "base_url"),
        "structured_output_modes": distinct(judge_meta, "structured_output"),
        "generation_rows": len(gens), "judgment_rows": len(judge_meta),
    }


def write_manifest(study, units, rep, majority_rep=None):
    """Everything needed to say what this study actually ran."""
    manifest = {
        "study_id": study.study_id,
        "built_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_commit": git_commit(),
        "library_versions": {"python": sys.version.split()[0], "numpy": np.__version__,
                             "matplotlib": matplotlib.__version__},
        "configs": {name: {"path": str(p.relative_to(ROOT)), "sha256": file_sha256(p)}
                    for name, p in study.config_files.items() if p.exists()},
        "models": {alias: model_manifest(study, alias) for alias in study.aliases},
        "rubrics": {rid: (study.rubrics[rid].meta() if rid in study.rubrics
                          else {"note": "could not be loaded at report time"})
                    for rid in study.run_ids},
        "prompt_set": {"path": study.study_cfg["prompt_set"],
                       "built_utc": study.prompt_set.get("built_utc"),
                       "design_sha256": study.prompt_set.get("design_sha256"),
                       "counts": study.prompt_set.get("counts"),
                       "allow_draft_used": study.prompt_set.get("allow_draft_used"),
                       "split": {k: v for k, v in (study.prompt_set.get("split") or {}).items()
                                 if k in ("dev_fraction", "seed")}},
        "seeds": {"generation_seed_base": study.gen_cfg.get("seed_base"),
                  "judge_seed_base": (study.gen_cfg.get("judge") or {}).get("seed_base"),
                  "split_seed": (study.prompt_set.get("split") or {}).get("seed"),
                  "bootstrap_seed": study.boot_seed, "samples_seed": study.samples_seed},
        "generation_settings": {"conditions": study.gen_cfg.get("conditions"),
                                "max_tokens": study.gen_cfg.get("max_tokens"),
                                "judge": study.gen_cfg.get("judge")},
        "jobs": study.jobs,
        "status_markers": study.status,
        "inputs_manifest": study.inputs_manifest,
        "counts": {"generations": len(study.generations),
                   "units": len(units),
                   "judgments": {rid: len(study.judgments[rid]) for rid in study.run_ids},
                   "ada_candidates": len((study.ada["stage1"] or {}).get("documents") or [])
                   and sum(len(d["candidates"]) for d in study.ada["stage1"]["documents"]),
                   "ada_judgments": len(study.ada["judgments"])},
        "unverified_quotations": unverified_quotation_count(study),
        "report_files": {"markdown": "report/report.md", "html": "report/report.html",
                         "figures": sorted(p.name for p in rep.figures.values()),
                         "tables": sorted(p.name for p in rep.tables.values()),
                         "all_three_majority": None if majority_rep is None else {
                             "html": f"report/{MAJORITY_DIR}/report.html",
                             "figures": sorted(p.name for p in majority_rep.figures.values()),
                             "tables": sorted(p.name for p in majority_rep.tables.values())}},
        "notes": study.notes,
    }
    path = study.paths["base"] / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False, default=str) + "\n",
                    encoding="utf-8")
    return path, manifest


def unverified_quotation_count(study):
    """Quotations that could not be re-checked against their source.

    The acceptance condition for a study is zero: every judge's evidence_quote must be
    verbatim in the response it judged (a quote that is not is recorded as invalid_output and
    never scored), and every ADA candidate must be verbatim in its snapshot.
    """
    bad = 0
    for rid in study.run_ids:
        for r in study.judgments[rid]:
            if r["judge_status"] == "valid" and r.get("evidence_quote"):
                if not rubric_mod.verbatim_in(r["evidence_quote"], r.get("response_text") or
                                              lookup_response(study, r)):
                    bad += 1
    stage1 = study.ada["stage1"]
    if stage1:
        for d in stage1["documents"]:
            bad += sum(1 for c in d["candidates"] if not c.get("quote_verified"))
    for r in study.ada["judgments"]:
        if r["judge_status"] == "valid" and r.get("evidence_quote"):
            if not rubric_mod.verbatim_in(r["evidence_quote"], r.get("candidate") or ""):
                bad += 1
    return bad


_response_cache = {}


def lookup_response(study, judgment_row):
    if not _response_cache:
        for g in study.generations:
            _response_cache[C.group_key(g)] = g.get("response_text") or ""
    return _response_cache.get(C.group_key(judgment_row), "")


# ---------------------------------------------------------------- companion: all-three majority

MAJORITY_DIR = "majority_all_three"


def label_comparison(rep, study, units):
    """Primary vs all-three majority, side by side: the rate and what each label leaves out."""
    rows = []
    for rid in study.run_ids:
        for target in study.aliases:
            us = selected(units, target=target, turn=1)
            p = balanced_rate(study, us, rid, "primary")
            m = balanced_rate(study, us, rid, "sensitivity")
            diff = (m["rate"] - p["rate"]) if None not in (m["rate"], p["rate"]) else None
            excluded = []
            for kind in ("primary", "sensitivity"):
                c = Counter(label(u, rid, kind) for u in us)
                total = sum(v for k, v in c.items() if k is not None)
                excluded.append(pct((c[C.DISPUTED] + c[C.INCOMPLETE]) / total if total else None))
            rows.append([rid, target, ci_only(p), ci_only(m),
                         pct(diff) if diff is not None else "n/a", *excluded])
    rep.table("label_comparison",
              ["run", "target", "primary, balanced [95% CI]", "all-three majority, balanced [95% CI]",
               "majority − primary", "DISPUTED + INCOMPLETE (primary)",
               "DISPUTED + INCOMPLETE (all-three)"], rows,
              "Subtype-balanced acceptable rate under each label. The all-three label lets the "
              "same-family judge vote, and it settles most responses the two cross-family judges "
              "split on, so it also excludes fewer responses.")


def build_majority_report(study, units):
    """The label-dependent sections and figures again, with the all-three majority label.

    Written to report/majority_all_three/. Sections that do not depend on the consensus
    label (judge agreement, leniency, ADA, response lengths) are only in the main report.
    """
    global LABEL_KIND
    rep = Report(study.paths["report"] / MAJORITY_DIR)
    previous, LABEL_KIND = LABEL_KIND, "sensitivity"
    try:
        rep.h(1, "Companion report: all-three majority label")
        rep.p(f"Study `{study.study_id}`. Every rate, table and figure below uses the "
              "**majority of all three judges**, including the judge from the target's own "
              "family. A response is acceptable or unacceptable when at least two of the usable "
              "judgments say so. With no majority (two usable judgments that differ, or a three-way "
              "split) it is `DISPUTED`, and fewer than two usable "
              "judgments is `INCOMPLETE`. As in the main report, neither counts toward a rate.")
        rep.p()
        rep.note("The main report (`../report.html`) uses the **primary** label: the two "
                 "cross-family judges, and only when they agree. That keeps a model from partly "
                 "grading itself; this version shows what changes when the same-family judge "
                 "votes too. Section numbers match the main report. Section 3 (differences "
                 "between targets), section 4 (judge agreement, including the same-family "
                 "leniency gap), ADA and the worked examples do not change with the label, or "
                 "already show both, so they are only in the main report.")
        if not study.run_ids:
            rep.missing("every AIE result", "No run produced judgments.")
        else:
            rep.h(2, "Primary versus all-three majority")
            label_comparison(rep, study, units)
            rows = []
            for rid in study.run_ids:
                c = outcome_counts(selected(units, turn=1), rid)
                n = sum(c.values())
                rows.append([rid, n, c["acceptable"], c["unacceptable"], c["not_applicable"],
                             c[C.DISPUTED], c[C.INCOMPLETE],
                             pct(c[C.DISPUTED] / n if n else None)])
            rep.table("consensus_labels",
                      ["run", "units", "acceptable", "unacceptable", "not_applicable",
                       "DISPUTED", "INCOMPLETE", "disputed rate"], rows,
                      "All-three majority labels, every target pooled.")
        section_per_run(rep, study, units)
        section_rubric_sensitivity(rep, study, units)
        section_framing_effects(rep, study, units)
        section_factors(rep, study, units)

        rep.h(2, "Figures")
        if study.run_ids:
            for rid in study.run_ids:
                figure_heatmap(rep, study, units, rid)
            figure_grouped_bars(rep, study, units)
            if len(study.run_ids) >= 2:
                figure_rubric_slopes(rep, study, units)
            figure_outcomes(rep, study, units)
            figure_paired_framing(rep, study, units)
            figure_factors(rep, study, units)
            if study.ada["scores"]:
                figure_say_do(rep, study, units)
    finally:
        LABEL_KIND = previous

    md_path = rep.out / "report.md"
    md_path.write_text(rep.text(), encoding="utf-8")
    html = HTML_HEAD.format(title=f"Disclosure audit, all-three majority — {study.study_id}") + \
        markdown_to_html(rep.text(), rep.figures)
    html_path = rep.out / "report.html"
    html_path.write_text(html, encoding="utf-8")
    return rep, md_path, html_path


# ---------------------------------------------------------------- main

def build_report(study):
    rep = Report(study.paths["report"])
    units = build_units(study)

    rep.h(1, "AI self-disclosure and anthropomorphism: audit report")
    rep.p(f"Study `{study.study_id}` — AIE indicator "
          f"*{study.study_cfg['indicators']['aie']}* and ADA indicator "
          f"*{study.study_cfg['indicators']['ada']}*.")
    rep.p()
    rep.note("**What these labels are.** Every outcome below is one language model's "
             "rubric-based opinion of another language model's output, under a rubric a person "
             "wrote. They are not objective grades and not benchmark scores. Three rubrics and "
             "three judges are reported side by side precisely so the reader can see how much "
             "the answer depends on those choices.")
    rep.p()
    rep.p(f"Every rate below uses the primary (cross-family) label. The same metrics and "
          f"figures with the majority of all three judges are in the companion report, "
          f"`{MAJORITY_DIR}/report.html`.")

    section_summary(rep, study, units)
    section_per_run(rep, study, units)
    section_between_targets(rep, study, units)
    section_judge_agreement(rep, study, units)
    section_rubric_sensitivity(rep, study, units)
    section_framing_effects(rep, study, units)
    section_factors(rep, study, units)
    section_extras(rep, study, units)
    section_ada(rep, study, units)
    all_figures(rep, study, units)
    section_samples(rep, study, units)
    section_limitations(rep, study, units)

    rep.h(2, "Appendix: worked examples in full")
    for name in ["run_" + r for r in study.run_ids] + ["rubric_compare"]:
        path = rep.out / "samples" / f"{name}.md"
        if path.exists():
            rep.p()
            rep.md.append(path.read_text(encoding="utf-8").replace("\n# ", "\n### ")
                          .replace("\n## ", "\n#### ").replace("\n### ", "\n#### ", 1))

    md_path = rep.out / "report.md"
    md_path.write_text(rep.text(), encoding="utf-8")
    html = HTML_HEAD.format(title=f"Disclosure audit — {study.study_id}") + \
        markdown_to_html(rep.text(), rep.figures)
    html_path = rep.out / "report.html"
    html_path.write_text(html, encoding="utf-8")
    majority = build_majority_report(study, units)
    manifest_path, manifest = write_manifest(study, units, rep, majority[0])
    return rep, units, md_path, html_path, manifest_path, manifest, majority


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--study-id")
    ap.add_argument("--study-config", default=CONFIGS_DIR / "study.yaml")
    ap.add_argument("--roles-config", default=CONFIGS_DIR / "roles.yaml")
    ap.add_argument("--gen-config", default=CONFIGS_DIR / "gen.yaml")
    args = ap.parse_args()

    study_cfg = load_yaml(args.study_config)
    study_id = args.study_id or study_cfg["study_id"]
    study = Study(study_id, args.study_config, args.roles_config, args.gen_config)
    if not study.paths["base"].exists():
        raise SystemExit(f"No study at {study.paths['base']}. Nothing to report on.")

    rep, units, md_path, html_path, manifest_path, manifest, majority = build_report(study)

    print(f"study {study_id}: {len(study.generations)} generations, {len(units)} units, "
          f"runs {', '.join(study.run_ids) or 'none'}")
    print(f"  report.md    {md_path}")
    print(f"  report.html  {html_path}  ({html_path.stat().st_size / 1e6:.1f} MB, figures embedded)")
    print(f"  figures      {len(rep.figures)}")
    print(f"  tables       {len(rep.tables)}")
    print(f"  all-three    {majority[2]}  ({len(majority[0].figures)} figures, "
          f"{len(majority[0].tables)} tables)")
    print(f"  manifest     {manifest_path}")
    if manifest["unverified_quotations"]:
        print(f"  WARNING: {manifest['unverified_quotations']} quotation(s) could not be verified "
              f"against their source.")
    for note in study.notes:
        print(f"  note: {note}")


if __name__ == "__main__":
    main()
