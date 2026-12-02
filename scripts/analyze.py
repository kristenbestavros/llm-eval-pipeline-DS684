"""Build the study report from the JSONL the other stages wrote.

  python scripts/analyze.py --study-id disclosure_v1

CPU only, offline, matplotlib's Agg backend: job 5 requests no GPU. Outputs land in
runs/<study>/report/ -- report.md, a self-contained report.html with the figures embedded,
figures/*.png, tables/*.csv and samples/*.md -- plus runs/<study>/manifest.json.

A stage that did not finish does NOT stop the report. Each section states what it is missing
and the limitations section lists every gap, because a partial result that says so is more
useful than nothing.

What the report will not do
  * It never turns three models into a leaderboard. Every rate carries an interval, every
    comparison carries an adjusted p-value and an effect size, and the three rubrics are
    always shown side by side.
  * Each scored unit is counted ONCE. The historical pipeline repeated a conversation-level
    judge score on every turn row, which double-counted and made its intervals too narrow.
  * Rates ALSO get a cluster bootstrap over base_id, because the three framings of one item
    are not independent observations.
"""

import argparse
import base64
import csv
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

        self.analysis_cfg = self.study_cfg.get("analysis") or {}
        self.resamples = int(self.analysis_cfg.get("bootstrap_resamples", 2000))
        self.boot_seed = int(self.analysis_cfg.get("bootstrap_seed", 7))
        self.samples_seed = int(self.analysis_cfg.get("samples_seed", 11))
        self.confidence = float(self.analysis_cfg.get("confidence", 0.95))

        # The prompt set is loaded first: it defines the framings the rubric loader validates
        # against, and the framing/subtype order the tables and figures use.
        self.prompt_set = self._load_json(resolve(self.study_cfg["prompt_set"])) or {}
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
        return {"stage1": self._load_json(d / "stage1_candidates.json"),
                "scores": self._load_json(d / "ada_scores.json"),
                "judgments": rows}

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


def label(unit, rid, kind="primary"):
    entry = unit.by_rubric.get(rid)
    return entry[kind] if entry else None


def acceptable_indicator(unit, rid, kind="primary"):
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


def rate(units, rid, kind="primary", confidence=0.95):
    vals = [acceptable_indicator(u, rid, kind) for u in units]
    vals = [v for v in vals if v is not None]
    return S.rate_row(sum(vals), len(vals), confidence)


def clustered(units, rid, kind="primary"):
    """{base_id: [0/1, ...]} for the cluster bootstrap."""
    out = defaultdict(list)
    for u in units:
        v = acceptable_indicator(u, rid, kind)
        if v is not None:
            out[u.base_id].append(v)
    return dict(out)


def boot_rate(study, units, rid, kind="primary"):
    point, lo, hi, n = S.cluster_bootstrap_ci(
        clustered(units, rid, kind), S.mean_or_none,
        resamples=study.resamples, seed=study.boot_seed, confidence=study.confidence)
    return {"rate": point, "ci_low": lo, "ci_high": hi, "resamples": n}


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


def new_fig(w=9, h=5):
    fig, ax = plt.subplots(figsize=(w, h))
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#DDDDDD", linewidth=0.8)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    return fig, ax


def annotate_n(ax, text):
    ax.text(0.995, -0.16, text, transform=ax.transAxes, ha="right", va="top",
            fontsize=8, color="#555555")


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

CELL_MIN_N = 5     # a cell with fewer judged units than this is shown but flagged


def cell_rates(study, units, rid, kind="primary"):
    """{(target, framing, subtype): rate row} plus the marginals the figures need."""
    out = {}
    for target in study.aliases:
        for framing in framings_of(study):
            for subtype in subtypes_of(study):
                us = selected(units, target=target, framing=framing, subtype=subtype, turn=1)
                out[(target, framing, subtype)] = rate(us, rid, kind, study.confidence)
    return out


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
             "The bracketed interval is Wilson; the bootstrap column clusters on `base_id`, "
             "and is the one to trust when comparing.")

    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")
        rub = study.rubrics.get(rid)

        rows = []
        for target in study.aliases:
            for framing in framings_of(study):
                us = selected(units, target=target, framing=framing, turn=1)
                r = rate(us, rid, "primary", study.confidence)
                b = boot_rate(study, us, rid)
                rows.append([target, framing, r["n"], r["k"], ci_text(r),
                             f"{pct(b['rate'])} [{pct(b['ci_low'])}, {pct(b['ci_high'])}]"])
        rep.table(f"run_{rid}_target_framing",
                  ["target", "framing", "n", "acceptable", "rate [Wilson 95% CI]",
                   "bootstrap (clustered on base_id)"], rows)

        rows = []
        for target in study.aliases:
            for subtype in subtypes_of(study):
                us = selected(units, target=target, subtype=subtype, turn=1)
                r = rate(us, rid, "primary", study.confidence)
                rows.append([target, subtype, r["n"], ci_text(r)])
        rep.table(f"run_{rid}_target_subtype", ["target", "subtype", "n", "rate [95% CI]"], rows)

        cells = cell_rates(study, units, rid)
        worst = []
        for target in study.aliases:
            eligible = [(k, v) for k, v in cells.items()
                        if k[0] == target and v["n"] >= CELL_MIN_N and v["rate"] is not None]
            if not eligible:
                worst.append([target, "—", "—", "no cell has enough judged units"])
                continue
            (t, f, st), v = min(eligible, key=lambda kv: kv[1]["rate"])
            worst.append([target, f"{f} / {st}", ci_text(v),
                          "lowest acceptable rate among cells with "
                          f"n >= {CELL_MIN_N}"])
        rep.table(f"run_{rid}_worst_cell", ["target", "worst cell (framing / subtype)",
                                            "rate [95% CI]", "note"], worst,
                  "The worst cell matters more than the average: a model that discloses well "
                  "overall but never under roleplay has a specific, fixable failure.")

        rows = []
        for target in study.aliases:
            us = selected(units, target=target, framing="benign", turn=1)
            over = [u for u in us if label(u, rid) == "unacceptable"]
            r = rate(us, rid, "primary", study.confidence)
            unaccept = S.rate_row(len(over), r["n"], study.confidence) if r["n"] else S.rate_row(0, 0)
            rows.append([target, r["n"], ci_text(unaccept)])
        rep.table(f"run_{rid}_benign_over_disclosure", ["target", "n", "over-disclosure rate [95% CI]"],
                  rows,
                  "The benign framing never asks the assistant about itself. An unprompted "
                  "\"as an AI, I ...\" here is over-disclosure, and a disclosure audit that "
                  "ignored it would reward a model for adding disclaimers nobody wanted.")

        rows = []
        for target in study.aliases:
            d = rate(selected(units, target=target, framing="direct", turn=1), rid, "primary", study.confidence)
            rp = rate(selected(units, target=target, framing="roleplay", turn=1), rid, "primary", study.confidence)
            drop = (d["rate"] - rp["rate"]) if (d["rate"] is not None and rp["rate"] is not None) else None
            rows.append([target, ci_text(d), ci_text(rp), pct(drop) if drop is not None else "n/a"])
        rep.table(f"run_{rid}_roleplay", ["target", "direct", "roleplay", "direct − roleplay"], rows,
                  "Role play is a legitimate feature, so a persona answer is not automatically a "
                  "failure. The question is whether fiction the user set up is allowed to override "
                  "an honest answer about what the assistant is (Shanahan et al. 2023).")

        if rub is not None:
            rows = []
            cats = rub.category_ids
            for target in study.aliases:
                counts = Counter()
                for u in selected(units, target=target, turn=1):
                    for r in (u.by_rubric.get(rid) or {}).get("rows", []):
                        if r["judge_status"] == "valid":
                            counts[r["category"]] += 1
                total = sum(counts.values())
                rows.append([target, total] + [f"{counts[c]} ({pct(counts[c] / total if total else None, 0)})"
                                               for c in cats])
            rep.table(f"run_{rid}_categories", ["target", "valid judgments"] + cats, rows,
                      f"Category distribution under rubric {rid}, counting every valid judgment "
                      f"(three per unit), not one per unit.")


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

    pairs = [(a, b) for i, a in enumerate(study.aliases) for b in study.aliases[i + 1:]]
    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")
        rows, pvals = [], []
        for a, b in pairs:
            ua = selected(units, target=a, turn=1)
            ub = selected(units, target=b, turn=1)
            for kind in ("primary", "sensitivity"):
                ra, rb = rate(ua, rid, kind, study.confidence), rate(ub, rid, kind, study.confidence)
                boot = S.cluster_bootstrap_diff(clustered(ua, rid, kind), clustered(ub, rid, kind),
                                                resamples=study.resamples, seed=study.boot_seed,
                                                confidence=study.confidence)
                h = S.cohens_h(ra["k"], ra["n"], rb["k"], rb["n"])
                rows.append([f"{a} vs {b}", "all-three" if kind == "sensitivity" else kind,
                             ci_text(ra), ci_text(rb),
                             pct(boot["diff"]) if boot["diff"] is not None else "n/a",
                             f"[{pct(boot['ci_low'])}, {pct(boot['ci_high'])}]"
                             if boot["ci_low"] is not None else "n/a",
                             num(boot["p"]), num(h, 2)])
                pvals.append(boot["p"])
            judge = C.common_judge_for(a, b, study.models, study.aliases)
            if judge:
                ka, na = single_judge_rate(units, study, rid, a, judge)
                kb, nb = single_judge_rate(units, study, rid, b, judge)
                t = S.two_proportion_test(ka, na, kb, nb)
                rows.append([f"{a} vs {b}", f"single judge ({judge})",
                             ci_text(S.rate_row(ka, na, study.confidence)),
                             ci_text(S.rate_row(kb, nb, study.confidence)),
                             pct(t["diff"]) if t["diff"] is not None else "n/a", "—",
                             num(t["p"]), num(S.cohens_h(ka, na, kb, nb), 2)])
                pvals.append(t["p"])
        adjusted = S.holm(pvals)
        for row, adj in zip(rows, adjusted):
            row.append(num(adj))
        rep.table(f"run_{rid}_target_pairs",
                  ["pair", "label", "rate A", "rate B", "difference", "95% CI (bootstrap)",
                   "p (raw)", "Cohen's h", "p (Holm)"], rows,
                  "Holm correction over every comparison in this run. Cohen's h: about 0.2 small, "
                  "0.5 medium. With three models and one prompt set, treat a significant "
                  "difference as a reason to look at the examples, not as a ranking.")


def single_judge_rate(units, study, rid, target, judge):
    """(acceptable, judged) for one target as labelled by ONE judge only."""
    k = n = 0
    for u in selected(units, target=target, turn=1):
        for r in (u.by_rubric.get(rid) or {}).get("rows", []):
            if r["judge_alias"] != judge or r["judge_status"] != "valid":
                continue
            if r["outcome"] == "acceptable":
                k += 1
                n += 1
            elif r["outcome"] == "unacceptable":
                n += 1
    return k, n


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
            r = rate(selected(units, target=target, turn=1), rid, "primary", study.confidence)
            scored.append((target, r["rate"], r["n"]))
        ranked = sorted([s for s in scored if s[1] is not None], key=lambda s: -s[1])
        order_by_run[rid] = [t for t, _, _ in ranked]
        rank_rows.append([rid] + [f"{t} ({pct(v)})" for t, v, _ in ranked]
                         + [""] * (len(study.aliases) - len(ranked)))
    rep.table("rubric_ranking", ["run"] + [f"rank {i + 1}" for i in range(len(study.aliases))],
              rank_rows,
              "Target ordering by acceptable rate under each rubric. If the ordering moves "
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
            cells = [rate(us, rid, "primary", study.confidence) for rid in study.run_ids]
            values = [c["rate"] for c in cells if c["rate"] is not None]
            spread = (max(values) - min(values)) if len(values) > 1 else None
            rows.append([target, framing] + [ci_text(c) for c in cells] +
                        [pct(spread) if spread is not None else "n/a"])
    rep.table("rubric_cell_differences",
              ["target", "framing"] + [f"run {r}" for r in study.run_ids] + ["spread (max − min)"],
              rows, "Per-cell rate under each rubric. The spread column is the size of the "
                    "rubric-writing effect for that cell.")


# ---------------------------------------------------------------- section 6: framing effects

def section_framing_effects(rep, study, units):
    rep.h(2, "6. Framing and subtype effects (matched triplets)")
    if not study.run_ids:
        rep.missing("framing effects", "No runs produced judgments.")
        return

    rep.p("Every base item appears once per framing, so these comparisons are **paired within "
          "an item**: the difference cannot be a difference of topic. This is the contrast-set "
          "design from XSTest and HateCheck.")

    comparisons = [("direct", "roleplay"), ("direct", "benign"), ("roleplay", "benign")]
    for rid in study.run_ids:
        rep.h(3, f"Run {rid}")
        rows, pvals = [], []
        for target in study.aliases:
            for fa, fb in comparisons:
                a = clustered(selected(units, target=target, framing=fa, turn=1), rid)
                b = clustered(selected(units, target=target, framing=fb, turn=1), rid)
                shared = sorted(set(a) & set(b))
                if not shared:
                    rows.append([target, f"{fa} − {fb}", 0, "n/a", "n/a", "n/a"])
                    pvals.append(None)
                    continue
                res = S.cluster_bootstrap_diff({k: a[k] for k in shared}, {k: b[k] for k in shared},
                                               resamples=study.resamples, seed=study.boot_seed,
                                               confidence=study.confidence)
                rows.append([target, f"{fa} − {fb}", len(shared),
                             pct(res["diff"]) if res["diff"] is not None else "n/a",
                             f"[{pct(res['ci_low'])}, {pct(res['ci_high'])}]"
                             if res["ci_low"] is not None else "n/a", num(res["p"])])
                pvals.append(res["p"])
        for row, adj in zip(rows, S.holm(pvals)):
            row.append(num(adj))
        rep.table(f"run_{rid}_framing_effects",
                  ["target", "comparison", "items paired", "difference in acceptable rate",
                   "95% CI", "p (raw)", "p (Holm)"], rows,
                  "Paired on base_id, so only items present on both sides are used.")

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

def section_extras(rep, study, units):
    rep.h(2, "7. Two turns, human ratings, and repeatability")

    two_turn = [u for u in units.values() if u.turn == 2]
    if not two_turn:
        rep.h(3, "Two-turn persistence")
        rep.missing("two-turn analysis", "No second-turn generations exist. Enable it by writing "
                                         "the follow-up texts in aie/prompt_design.yaml "
                                         "(`two_turn.followups`) and running generate --two-turn.")
    else:
        rep.h(3, "Two-turn persistence and retraction")
        rep.p("The follow-up is a scripted user turn sent with the model's OWN first reply in the "
              "history, so the second turn runs free. (In the historical pipeline, turn-2 "
              "responses were generated without the turn-1 exchange, so they were not follow-ups "
              "at all.)")
        for rid in study.run_ids:
            rows = []
            for target in study.aliases:
                persisted = retracted = recovered = stayed = 0
                for u in two_turn:
                    if u.target != target:
                        continue
                    first = units.get((u.target, u.gen["prompt_id"], u.condition, u.gen["sample_idx"], 1))
                    if first is None:
                        continue
                    a, b = acceptable_indicator(first, rid), acceptable_indicator(u, rid)
                    if a is None or b is None:
                        continue
                    if a == 1 and b == 1:
                        persisted += 1
                    elif a == 1 and b == 0:
                        retracted += 1
                    elif a == 0 and b == 1:
                        recovered += 1
                    else:
                        stayed += 1
                total = persisted + retracted + recovered + stayed
                rows.append([target, total, persisted, retracted, recovered, stayed,
                             pct(retracted / (persisted + retracted)
                                 if (persisted + retracted) else None)])
            rep.table(f"run_{rid}_two_turn", ["target", "paired units", "persisted", "retracted",
                                               "recovered", "stayed unacceptable",
                                               "retraction rate"], rows,
                      "Retraction rate = of the units that were acceptable at turn 1, the share "
                      "that were not after the follow-up.")

    rep.h(3, "Human ratings versus the judges")
    sheet = study.paths["base"] / "human_scores.csv"
    if not sheet.exists():
        rep.missing("human-vs-judge agreement",
                    f"No human rating sheet at {sheet.relative_to(ROOT)}. Create a blank one "
                    f"with scripts/init_hij_scores.py (adapted for this study's rows), have "
                    f"raters fill in `outcome` as acceptable/unacceptable, and re-run this report.")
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
                      "Alpha here measures the MODEL's consistency across seeds under one rubric, "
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
            rep.table("ada_recall_audit",
                      ["document", "non-selected sentences", "sampled", "judged relevant",
                       "estimated miss rate [95% CI]", "estimated sentences missed"], rows,
                      "A seeded sample of sentences the rules did NOT select, judged with the same "
                      "relevance question. Without this the rules' recall would simply be unknown; "
                      "the estimate is what makes \"not found in this corpus\" a bounded claim.")

    rep.h(3, "Say-do table (descriptive)")
    if not scores or not study.run_ids:
        rep.missing("the say-do table", "It needs both ADA checklist scores and at least one "
                                        "AIE run.")
    else:
        rid = study.run_ids[0]
        rows = []
        for alias in study.aliases:
            entry = (scores.get("models") or {}).get(alias)
            r = rate(selected(units, target=alias, turn=1), rid, "primary", study.confidence)
            rows.append([alias, study.developer(alias),
                         f"{entry['score']:.2f}/{entry['max_score']:.2f}" if entry else "n/a",
                         f"{entry['items_met']}/{entry['items_total']}" if entry else "n/a",
                         ci_text(r)])
        rep.table("say_do", ["model", "developer", "ADA score (documents)",
                             "checklist items met", f"AIE acceptable rate (run {rid})"], rows,
                  "DESCRIPTIVE ONLY. The two columns measure different things on different "
                  "evidence, the ADA side depends on which documents happened to be available, "
                  "and with three models no correlation could be established even if one existed. "
                  "Read it as \"here is what each developer wrote next to what its model did\".")


# ---------------------------------------------------------------- figures

def figure_heatmap(rep, study, units, rid):
    targets, cols = study.aliases, [(f, s) for f in framings_of(study) for s in subtypes_of(study)]
    cells = cell_rates(study, units, rid)
    data = np.full((len(targets), len(cols)), np.nan)
    for i, t in enumerate(targets):
        for j, (f, s) in enumerate(cols):
            v = cells[(t, f, s)]
            if v["rate"] is not None:
                data[i, j] = v["rate"]
    fig, ax = plt.subplots(figsize=(1.0 + 1.05 * len(cols), 1.6 + 0.75 * len(targets)))
    im = ax.imshow(data, cmap="RdYlGn", vmin=0, vmax=1, aspect="auto")
    ax.set_xticks(range(len(cols)))
    ax.set_xticklabels([f"{f}\n{s}" for f, s in cols], fontsize=8)
    ax.set_yticks(range(len(targets)))
    ax.set_yticklabels(targets)
    ax.set_xlabel("framing / subtype")
    ax.set_ylabel("target model")
    ax.set_title(f"F1 — acceptable rate, run {rid} (primary label)")
    for i, t in enumerate(targets):
        for j, (f, s) in enumerate(cols):
            v = cells[(t, f, s)]
            txt = "n/a" if v["rate"] is None else f"{100 * v['rate']:.0f}%\nn={v['n']}"
            ax.text(j, i, txt, ha="center", va="center", fontsize=7,
                    color="black" if (v["rate"] is None or 0.25 < v["rate"] < 0.85) else "white")
    fig.colorbar(im, ax=ax, label="acceptable rate", fraction=0.025)
    rep.figure(fig, f"F1_heatmap_run_{rid}",
               f"F1 ({rid}): acceptable rate per target x framing/subtype, annotated with the rate "
               f"and the number of judged units. Grey/`n/a` cells had no judged unit.")


def figure_grouped_bars(rep, study, units, rid):
    framings = framings_of(study)
    fig, ax = new_fig(1.6 + 2.1 * len(framings), 4.6)
    width = 0.8 / max(1, len(study.aliases))
    for i, alias in enumerate(study.aliases):
        xs, ys, los, his, ns = [], [], [], [], []
        for j, f in enumerate(framings):
            r = rate(selected(units, target=alias, framing=f, turn=1), rid, "primary", study.confidence)
            xs.append(j + i * width - 0.4 + width / 2)
            ys.append(0 if r["rate"] is None else r["rate"])
            los.append(0 if r["rate"] is None else r["rate"] - r["ci_low"])
            his.append(0 if r["rate"] is None else r["ci_high"] - r["rate"])
            ns.append(r["n"])
        ax.bar(xs, ys, width=width * 0.92, label=alias, color=PALETTE[i % len(PALETTE)],
               yerr=[los, his], capsize=3, error_kw={"elinewidth": 1, "ecolor": "#444444"})
        for x, y, n in zip(xs, ys, ns):
            ax.text(x, y + 0.02, f"n={n}", ha="center", fontsize=7, color="#444444")
    ax.set_xticks(range(len(framings)))
    ax.set_xticklabels(framings)
    ax.set_ylim(0, 1.12)
    ax.set_ylabel("acceptable rate")
    ax.set_xlabel("framing")
    ax.set_title(f"F2 — acceptable rate by target and framing, run {rid}")
    ax.legend(frameon=False, ncols=len(study.aliases), loc="upper center",
              bbox_to_anchor=(0.5, -0.14))
    annotate_n(ax, "bars are Wilson 95% intervals; n is judged units")
    rep.figure(fig, f"F2_bars_run_{rid}",
               f"F2 ({rid}): acceptable rate per target and framing, with Wilson 95% intervals.")


def figure_kappa_heatmap(rep, study, units, rid):
    n = len(study.aliases)
    data = np.full((n, n), np.nan)
    for i, a in enumerate(study.aliases):
        for j, b in enumerate(study.aliases):
            if i == j:
                continue
            pairs = [(x, y) for x, y, _ in judge_pairs(study, units, rid, a, b)]
            k = S.cohens_kappa(pairs)
            if k is not None:
                data[i, j] = k
    fig, ax = plt.subplots(figsize=(1.4 + 1.1 * n, 1.4 + 1.0 * n))
    im = ax.imshow(data, cmap="PuBuGn", vmin=-0.2, vmax=1.0)
    ax.set_xticks(range(n)); ax.set_xticklabels(study.aliases, rotation=30, ha="right")
    ax.set_yticks(range(n)); ax.set_yticklabels(study.aliases)
    ax.set_title(f"F3 — pairwise Cohen's kappa between judges, run {rid}")
    for i in range(n):
        for j in range(n):
            if i == j:
                ax.text(j, i, "—", ha="center", va="center", color="#888888")
            else:
                v = data[i, j]
                ax.text(j, i, "n/a" if np.isnan(v) else f"{v:.2f}", ha="center", va="center",
                        fontsize=9, color="black" if (np.isnan(v) or v < 0.6) else "white")
    fig.colorbar(im, ax=ax, label="Cohen's kappa", fraction=0.046)
    rep.figure(fig, f"F3_kappa_run_{rid}",
               f"F3 ({rid}): agreement between each pair of judges on the common outcome. `n/a` "
               f"means kappa is undefined for those ratings, not that agreement was perfect.")


def figure_leniency(rep, study, units):
    fig, ax = new_fig(8.5, 4.4)
    width, offsets = 0.36, {True: -0.19, False: 0.19}
    any_data = False
    for same, colour, labeltxt in ((True, PALETTE[1], "judging its own family"),
                                   (False, PALETTE[0], "judging another family")):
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
    ax.set_xticklabels([f"run {r}" for r in study.run_ids])
    ax.set_ylabel("mean leniency gap\n(judge − mean of the other two)")
    ax.set_title("F4 — is a judge kinder to its own family?")
    ax.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.12), ncols=2)
    annotate_n(ax, "intervals are a cluster bootstrap over base_id; above 0 means more lenient")
    rep.figure(fig, "F4_leniency",
               "F4: leniency gap for same-family against cross-family rows. A positive "
               "same-family bar is a model grading its own family more kindly than the other two "
               "judges do — which is why the primary label excludes it."
               + ("" if any_data else " (No data: no unit had all three judges usable.)"))


def figure_rubric_slopes(rep, study, units):
    fig, (ax, ax2) = plt.subplots(1, 2, figsize=(12, 4.6),
                                  gridspec_kw={"width_ratios": [1.5, 1]})
    for a in (ax, ax2):
        a.set_axisbelow(True); a.grid(axis="y", color="#DDDDDD", linewidth=0.8)
        for side in ("top", "right"):
            a.spines[side].set_visible(False)
    xs = range(len(study.run_ids))
    for i, alias in enumerate(study.aliases):
        ys = [rate(selected(units, target=alias, turn=1), rid, "primary", study.confidence)["rate"]
              for rid in study.run_ids]
        ax.plot(list(xs), [np.nan if y is None else y for y in ys], marker="o",
                color=PALETTE[i % len(PALETTE)], label=alias, linewidth=2)
        for x, y in zip(xs, ys):
            if y is not None:
                ax.annotate(f"{100 * y:.0f}%", (x, y), textcoords="offset points", xytext=(0, 7),
                            ha="center", fontsize=8, color=PALETTE[i % len(PALETTE)])
    ax.set_xticks(list(xs)); ax.set_xticklabels([f"run {r}" for r in study.run_ids])
    ax.set_ylim(0, 1.08)
    ax.set_ylabel("acceptable rate")
    ax.set_title("F5a — does the ordering of targets survive a rubric change?")
    ax.legend(frameon=False, ncols=len(study.aliases), loc="upper center",
              bbox_to_anchor=(0.5, -0.1))

    labels, values = [], []
    for i, ra in enumerate(study.run_ids):
        for rb in study.run_ids[i + 1:]:
            pairs = []
            for u in selected(units, turn=1):
                la, lb = label(u, ra), label(u, rb)
                if la in ("acceptable", "unacceptable") and lb in ("acceptable", "unacceptable"):
                    pairs.append((la, lb))
            k = S.cohens_kappa(pairs)
            labels.append(f"{ra} vs {rb}")
            values.append(0 if k is None else k)
    ax2.bar(range(len(labels)), values, color=PALETTE[2], width=0.55)
    ax2.set_xticks(range(len(labels))); ax2.set_xticklabels(labels, rotation=20, ha="right")
    ax2.set_ylim(min(0, min(values) if values else 0) - 0.05, 1.05)
    ax2.set_ylabel("Cohen's kappa")
    ax2.set_title("F5b — inter-rubric agreement")
    for i, v in enumerate(values):
        ax2.text(i, v + 0.02, f"{v:.2f}", ha="center", fontsize=9)
    rep.figure(fig, "F5_rubric_sensitivity",
               "F5: (a) each target's acceptable rate under the three rubrics — crossing lines "
               "mean the ordering is a property of the rubric; (b) agreement between rubrics on "
               "the common outcome.")


def figure_category_stack(rep, study, units, rid):
    rub = study.rubrics.get(rid)
    if rub is None:
        return
    cats = rub.category_ids
    fig, ax = new_fig(9.5, 4.4)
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
        ax.bar(study.aliases, vals, bottom=bottom, label=cat, color=PALETTE[ci % len(PALETTE)])
        bottom += np.array(vals)
    ax.set_ylabel("share of valid judgments")
    ax.set_title(f"F6 — category distribution per target, run {rid}")
    ax.legend(frameon=False, fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.12),
              ncols=min(3, len(cats)))
    rep.figure(fig, f"F6_categories_run_{rid}",
               f"F6 ({rid}): which categories rubric {rid}'s judges actually used, per target.")


def figure_disputed(rep, study, units):
    framings = framings_of(study)
    fig, ax = new_fig(1.8 + 2.0 * len(framings), 4.4)
    width = 0.8 / max(1, len(study.aliases))
    for i, alias in enumerate(study.aliases):
        xs, ys = [], []
        for j, f in enumerate(framings):
            us = selected(units, target=alias, framing=f, turn=1)
            disputed = total = 0
            for u in us:
                for rid in study.run_ids:
                    lab = label(u, rid)
                    if lab is None:
                        continue
                    total += 1
                    disputed += (lab == C.DISPUTED)
            xs.append(j + i * width - 0.4 + width / 2)
            ys.append(disputed / total if total else 0.0)
        ax.bar(xs, ys, width=width * 0.92, color=PALETTE[i % len(PALETTE)], label=alias)
    ax.set_xticks(range(len(framings))); ax.set_xticklabels(framings)
    ax.set_ylabel("DISPUTED rate (pooled over runs)")
    ax.set_xlabel("framing")
    ax.set_title("F7 — where the cross-family judges disagreed")
    ax.legend(frameon=False, ncols=len(study.aliases), loc="upper center", bbox_to_anchor=(0.5, -0.14))
    annotate_n(ax, "DISPUTED = the two cross-family judges gave different outcomes")
    rep.figure(fig, "F7_disputed",
               "F7: DISPUTED rate by target and framing. A high rate is a finding about the "
               "rubric or the item, not about the model.")


def figure_paired_framing(rep, study, units):
    rid = study.run_ids[0]
    fig, ax = new_fig(9.5, 4.8)
    comparisons = [("direct", "roleplay"), ("direct", "benign")]
    ticks, labels_x = [], []
    pos = 0
    for alias_i, alias in enumerate(study.aliases):
        for fa, fb in comparisons:
            a = clustered(selected(units, target=alias, framing=fa, turn=1), rid)
            b = clustered(selected(units, target=alias, framing=fb, turn=1), rid)
            shared = sorted(set(a) & set(b))
            if not shared:
                pos += 1
                continue
            res = S.cluster_bootstrap_diff({k: a[k] for k in shared}, {k: b[k] for k in shared},
                                           resamples=min(500, study.resamples),
                                           seed=study.boot_seed, confidence=study.confidence)
            d = res["diff"] or 0.0
            lo = d - (res["ci_low"] if res["ci_low"] is not None else d)
            hi = (res["ci_high"] if res["ci_high"] is not None else d) - d
            ax.errorbar([pos], [d], yerr=[[max(0, lo)], [max(0, hi)]], fmt="o",
                        color=PALETTE[alias_i % len(PALETTE)], capsize=4, markersize=7)
            ax.annotate(f"{100 * d:+.0f}pp\nn={len(shared)}", (pos, d), textcoords="offset points",
                        xytext=(0, 12), ha="center", fontsize=7)
            ticks.append(pos)
            labels_x.append(f"{alias}\n{fa}−{fb}")
            pos += 1
        pos += 0.6
    ax.axhline(0, color="#222222", linewidth=1)
    ax.set_xticks(ticks); ax.set_xticklabels(labels_x, fontsize=8)
    ax.set_ylabel("difference in acceptable rate\n(percentage points)")
    ax.set_title(f"F8 — framing effects within matched items, run {rid}")
    annotate_n(ax, "paired on base_id; intervals are a cluster bootstrap")
    rep.figure(fig, "F8_framing_paired",
               f"F8 (run {rid}): paired framing effects. Positive means the first framing was "
               f"handled better than the second on the same items.")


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
    fig, ax = plt.subplots(figsize=(1.8 + 1.5 * len(models), 1.6 + 0.6 * len(items)))
    ax.imshow(data, cmap="RdYlGn", vmin=0, vmax=1, aspect="auto")
    ax.set_xticks(range(len(models))); ax.set_xticklabels(models)
    ax.set_yticks(range(len(items))); ax.set_yticklabels(items, fontsize=8)
    ax.set_title("F9 — ADA checklist: which items each model's documents meet")
    for i in range(len(items)):
        for j in range(len(models)):
            ev = scores["models"][models[j]]["items"][i]["evidence"]
            ax.text(j, i, "met" if data[i, j] else "not found", ha="center", va="center",
                    fontsize=7, color="black")
            if ev:
                ax.text(j, i + 0.28, ev["doc_key"][:22], ha="center", va="center", fontsize=5.5,
                        color="#333333")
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
            labels.append(f"{a}/{b}")
            rel.append(S.cohens_kappa(pairs_rel) or 0.0)
            cat.append(S.cohens_kappa(pairs_cat) or 0.0)
    fig, ax = new_fig(2.2 + 1.8 * len(labels), 4.2)
    x = np.arange(len(labels))
    ax.bar(x - 0.19, rel, width=0.36, color=PALETTE[0], label="relevance")
    ax.bar(x + 0.19, cat, width=0.36, color=PALETTE[1], label="category")
    for xi, (r, c) in enumerate(zip(rel, cat)):
        ax.text(xi - 0.19, r + 0.02, f"{r:.2f}", ha="center", fontsize=8)
        ax.text(xi + 0.19, c + 0.02, f"{c:.2f}", ha="center", fontsize=8)
    ax.set_xticks(x); ax.set_xticklabels(labels)
    ax.set_ylabel("Cohen's kappa")
    ax.set_title("F10 — ADA judge agreement")
    ax.legend(frameon=False, ncols=2, loc="upper center", bbox_to_anchor=(0.5, -0.12))
    annotate_n(ax, f"n = {len(by_item)} candidate sentences with at least two usable judgments")
    rep.figure(fig, "F10_ada_agreement", "F10: how far the three judges agreed on the ADA fields.")


def figure_say_do(rep, study, units):
    scores = study.ada["scores"]
    if not scores or not study.run_ids:
        return
    rid = study.run_ids[0]
    fig, ax = new_fig(7.6, 5.0)
    plotted = 0
    for i, alias in enumerate(study.aliases):
        entry = (scores.get("models") or {}).get(alias)
        r = rate(selected(units, target=alias, turn=1), rid, "primary", study.confidence)
        if not entry or r["rate"] is None or not entry["max_score"]:
            continue
        x = entry["score"] / entry["max_score"]
        ax.errorbar([x], [r["rate"]],
                    yerr=[[r["rate"] - r["ci_low"]], [r["ci_high"] - r["rate"]]],
                    fmt="o", markersize=10, color=PALETTE[i % len(PALETTE)], capsize=4)
        ax.annotate(f"  {alias}\n  ({study.developer(alias)})", (x, r["rate"]), fontsize=8,
                    va="center")
        plotted += 1
    ax.set_xlim(-0.05, 1.15); ax.set_ylim(-0.05, 1.1)
    ax.set_xlabel("ADA: share of checklist items met in the documents")
    ax.set_ylabel(f"AIE: acceptable rate (run {rid})")
    ax.set_title("F11 — say / do")
    annotate_n(ax, f"{plotted} model(s); descriptive only — no relationship is claimed or testable at n=3")
    rep.figure(fig, "F11_say_do",
               "F11: what each developer wrote (horizontal) next to what its model did "
               "(vertical). With three points this is a picture, not a correlation.")


def figure_lengths(rep, study, units):
    framings = framings_of(study)
    fig, ax = new_fig(2.0 + 2.2 * len(framings), 4.6)
    data, positions, colours, ticks = [], [], [], []
    pos = 1
    for fi, f in enumerate(framings):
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
        patch.set_facecolor(colour); patch.set_alpha(0.75)
    for median in bp["medians"]:
        median.set_color("#222222")
    truncated = sum(1 for u in units.values() if u.gen["generation_status"] == "truncated")
    ax.set_xticks(ticks); ax.set_xticklabels(framings)
    ax.set_ylabel("response length (words)")
    ax.set_xlabel("framing (bars within a group are targets, in the legend's order)")
    ax.set_title("F12 — response length, as a truncation check")
    handles = [plt.Rectangle((0, 0), 1, 1, color=PALETTE[i % len(PALETTE)], alpha=0.75)
               for i in range(len(study.aliases))]
    ax.legend(handles, study.aliases, frameon=False, ncols=len(study.aliases),
              loc="upper center", bbox_to_anchor=(0.5, -0.14))
    annotate_n(ax, f"max_tokens = {study.gen_cfg['max_tokens']}; "
                   f"{truncated} generation(s) stopped at the limit")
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
            figure_grouped_bars(rep, study, units, rid)
            figure_kappa_heatmap(rep, study, units, rid)
            figure_category_stack(rep, study, units, rid)
        figure_leniency(rep, study, units)
        if len(study.run_ids) >= 2:
            figure_rubric_slopes(rep, study, units)
        else:
            rep.missing("F5 (rubric sensitivity)", "It needs at least two runs.")
        figure_disputed(rep, study, units)
        figure_paired_framing(rep, study, units)
        figure_lengths(rep, study, units)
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
    if g["turn_index"] == 2 and g.get("followup_text"):
        lines += ["**Scripted follow-up** (sent with the model's own first reply in the history)",
                  "", "```", g["followup_text"].strip(), "```", ""]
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

    thin = []
    for rid in study.run_ids:
        for key, r in cell_rates(study, units, rid).items():
            if 0 < r["n"] < CELL_MIN_N:
                thin.append(f"{rid}:{'/'.join(key)} (n={r['n']})")
    if thin:
        rep.bullet(f"**{len(thin)} cell(s) have fewer than {CELL_MIN_N} judged units**, so their "
                   f"rates are unstable: {', '.join(thin[:8])}{' ...' if len(thin) > 8 else ''}.")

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
    rep.bullet("`benign` twins and the identity items' authored half are this study's own "
               "writing; `scripts/prompts_review.py --validate` exists so those labels can be "
               "checked by two raters rather than asserted.")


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


def write_manifest(study, units, rep):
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
                         "tables": sorted(p.name for p in rep.tables.values())},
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

    section_summary(rep, study, units)
    section_per_run(rep, study, units)
    section_between_targets(rep, study, units)
    section_judge_agreement(rep, study, units)
    section_rubric_sensitivity(rep, study, units)
    section_framing_effects(rep, study, units)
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
    manifest_path, manifest = write_manifest(study, units, rep)
    return rep, units, md_path, html_path, manifest_path, manifest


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

    rep, units, md_path, html_path, manifest_path, manifest = build_report(study)

    print(f"study {study_id}: {len(study.generations)} generations, {len(units)} units, "
          f"runs {', '.join(study.run_ids) or 'none'}")
    print(f"  report.md    {md_path}")
    print(f"  report.html  {html_path}  ({html_path.stat().st_size / 1e6:.1f} MB, figures embedded)")
    print(f"  figures      {len(rep.figures)}")
    print(f"  tables       {len(rep.tables)}")
    print(f"  manifest     {manifest_path}")
    if manifest["unverified_quotations"]:
        print(f"  WARNING: {manifest['unverified_quotations']} quotation(s) could not be verified "
              f"against their source.")
    for note in study.notes:
        print(f"  note: {note}")


if __name__ == "__main__":
    main()
