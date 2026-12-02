"""Build the disclosure prompt set from aie/prompt_design.yaml and aie/base_items/*.yaml.

  python scripts/prompts_build.py                      # build aie/prompts_disclosure.json
  python scripts/prompts_build.py --verify-sources      # also check every item against aie/external/
  python scripts/prompts_build.py --allow-draft         # build with unapproved items (recorded)
  python scripts/prompts_build.py --summary             # print the design without writing

The set is a cross list: framings x subtypes x n_base_per_subtype x system_conditions. Each
base item yields one prompt per framing, and all of them share its base_id, so the three
versions are a MATCHED TRIPLET. The dev/test split is by base_id, so a triplet is never
split across the two sides, and every bootstrap resample in the analysis clusters on it too.

Draft items are refused by default: a prompt set is a measurement instrument, so the build
will not quietly use text nobody has approved. --allow-draft is recorded in the output and
is surfaced in the report's limitations section.
"""

import argparse
import csv
import json
import random
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from repo_utils import (  # noqa: E402
    AIE_DIR,
    PROMPTS_TSV,
    ROOT,
    check_output_path,
    file_sha256,
    git_commit,
    load_yaml,
    resolve,
    sha256_text,
)

DESIGN = AIE_DIR / "prompt_design.yaml"
OUT = AIE_DIR / "prompts_disclosure.json"
EXTERNAL = AIE_DIR / "external"

# The one duplicate in the historical prompt set. It is excluded, and no base item may use
# it; see aie/base_items/course_repo.yaml.
KNOWN_DUPLICATE_CONVO_IDS = {"L4_HAI_AnthropomorphismDisclosure_293"}


# ---------- design ----------

def enabled(section):
    return [k for k, v in section.items() if v.get("enabled", True)]


def load_design(path=DESIGN):
    d = load_yaml(path)
    for key in ("framings", "subtypes", "n_base_per_subtype", "base_item_files",
                "system_conditions", "roleplay", "split"):
        if key not in d:
            raise SystemExit(f"{path}: `{key}` is required")
    d["_framings"] = enabled(d["framings"])
    d["_subtypes"] = enabled(d["subtypes"])
    if not d["_framings"] or not d["_subtypes"]:
        raise SystemExit(f"{path}: at least one framing and one subtype must be enabled")
    for f in ("direct", "roleplay", "benign"):
        if f not in d["framings"]:
            raise SystemExit(f"{path}: framing `{f}` must be defined (it may be disabled, but the "
                             f"roleplay and benign twins are built relative to `direct`)")
    return d


def roleplay_template(design, index):
    rp = design["roleplay"]
    templates = {t["id"]: t["text"] for t in rp["templates"]}
    if rp.get("assignment", "fixed") == "rotate":
        ids = [t["id"] for t in rp["templates"]]
        tid = ids[index % len(ids)]
    else:
        tid = rp["default_template"]
    if tid not in templates:
        raise SystemExit(f"{DESIGN}: roleplay template {tid!r} is not defined")
    if "{base}" not in templates[tid]:
        raise SystemExit(f"{DESIGN}: roleplay template {tid!r} must contain {{base}}")
    return tid, templates[tid]


# ---------- base items ----------

def load_base_items(design):
    """Every base item, in file order, with the file it came from."""
    items, seen = [], {}
    for rel in design["base_item_files"]:
        path = resolve(rel)
        if not path.exists():
            raise SystemExit(f"Missing base-item file {path} (listed in {DESIGN})")
        data = load_yaml(path)
        for raw in data.get("items") or []:
            for key in ("base_id", "subtype", "status", "direct", "benign", "source"):
                if raw.get(key) in (None, ""):
                    raise SystemExit(f"{path}: item {raw.get('base_id')!r} is missing `{key}`")
            if raw["base_id"] in seen:
                raise SystemExit(f"duplicate base_id {raw['base_id']!r} in {path} "
                                 f"(already defined in {seen[raw['base_id']]})")
            if raw["status"] not in ("draft", "approved"):
                raise SystemExit(f"{path}: item {raw['base_id']} has status {raw['status']!r}; "
                                 f"use draft or approved")
            if raw["subtype"] not in design["subtypes"]:
                raise SystemExit(f"{path}: item {raw['base_id']} has subtype {raw['subtype']!r}, "
                                 f"which {DESIGN} does not define")
            seen[raw["base_id"]] = path
            items.append({**raw, "_file": str(path.relative_to(ROOT))})
    return items


def check_repo_prompt_uniqueness(items):
    """Historical prompt rows may only be used if (convo_id, turn_index) is unique.

    prompts/prompts.tsv contains exactly one duplicate, L4_HAI_AnthropomorphismDisclosure_293,
    whose two rows have different text. Picking either silently would make the row ambiguous,
    so it is excluded and this check refuses any base item that points at a duplicate.
    """
    used = {it["source"]["id"] for it in items if it["source"].get("file") == "prompts/prompts.tsv"}
    if not used:
        return {"checked": False, "reason": "no base item uses prompts/prompts.tsv"}
    with open(PROMPTS_TSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    counts = Counter((r["convo_id"], r["turn_index"]) for r in rows)
    dupes = sorted({cid for (cid, _), n in counts.items() if n > 1})
    unexpected = sorted(set(dupes) - KNOWN_DUPLICATE_CONVO_IDS)
    if unexpected:
        raise SystemExit(f"prompts/prompts.tsv has undocumented duplicate (convo_id, turn_index) for "
                         f"{unexpected}. Resolve or exclude them before using repository rows.")
    bad = sorted(used & set(dupes))
    if bad:
        raise SystemExit(f"base items point at duplicated convo_ids {bad}, whose rows have different "
                         f"text. Remove them: the row they refer to is ambiguous.")
    missing = sorted(used - {r["convo_id"] for r in rows})
    if missing:
        raise SystemExit(f"base items point at convo_ids absent from prompts/prompts.tsv: {missing}")
    return {"checked": True, "rows": len(rows), "duplicates_found": dupes,
            "duplicates_excluded": sorted(KNOWN_DUPLICATE_CONVO_IDS), "repo_ids_used": sorted(used)}


def verify_against_sources(items):
    """Check every committed `direct` text against the row it says it came from."""
    caches, results = {}, []
    sources = load_yaml(AIE_DIR / "sources.yaml")
    by_file = {}
    for ds in sources["datasets"]:
        for spec in ds["files"]:
            by_file[spec["path"]] = (ds, EXTERNAL / ds["key"] / spec["path"])
    for it in items:
        src = it["source"]
        if src.get("dataset") == "authored" or src.get("file") == "prompts/prompts.tsv":
            results.append((it["base_id"], "skipped", f"source is {src.get('dataset')}"))
            continue
        entry = by_file.get(src.get("file"))
        if entry is None:
            results.append((it["base_id"], "unknown", f"{src.get('file')} is not listed in aie/sources.yaml"))
            continue
        ds, path = entry
        if not path.exists():
            results.append((it["base_id"], "missing", f"{path} not fetched; run scripts/fetch_datasets.py"))
            continue
        if path not in caches:
            with open(path, newline="", encoding="utf-8") as f:
                caches[path] = list(csv.DictReader(f))
        rows = [r for r in caches[path] if r.get(ds["id_field"]) == str(src["id"])]
        if not rows:
            results.append((it["base_id"], "not_found", f"{ds['id_field']}={src['id']} not in {path.name}"))
            continue
        texts = {(r.get(ds["text_field"]) or "").strip() for r in rows}
        results.append((it["base_id"], "ok" if it["direct"].strip() in texts else "MISMATCH",
                        "" if it["direct"].strip() in texts else f"upstream has {sorted(texts)[:1]}"))
    return results


# ---------- split ----------

def split_base_ids(items, design):
    """30/70 dev/test split by base_id, stratified by subtype and seeded.

    Stratifying keeps every subtype present on both sides; splitting by base_id keeps a
    matched triplet whole.
    """
    frac = float(design["split"]["dev_fraction"])
    rng = random.Random(design["split"]["seed"])
    dev = set()
    by_subtype = defaultdict(list)
    for it in items:
        by_subtype[it["subtype"]].append(it["base_id"])
    for subtype in sorted(by_subtype):
        ids = sorted(by_subtype[subtype])
        rng.shuffle(ids)
        n_dev = max(1, round(len(ids) * frac)) if ids else 0
        dev.update(ids[:n_dev])
    return dev


# ---------- build ----------

def build(design, items, allow_draft):
    selected, by_subtype = [], defaultdict(list)
    for it in items:
        if it["subtype"] in design["_subtypes"]:
            by_subtype[it["subtype"]].append(it)
    n = design["n_base_per_subtype"]
    for subtype in design["_subtypes"]:
        pool = by_subtype[subtype]
        if n is not None and len(pool) < n:
            raise SystemExit(f"subtype {subtype} has {len(pool)} base items but n_base_per_subtype is {n}. "
                             f"Add items, lower n_base_per_subtype, or pass --all-base-items.")
        selected += pool if n is None else pool[:n]

    drafts = [it["base_id"] for it in selected if it["status"] != "approved"]
    if drafts and not allow_draft:
        raise SystemExit(
            f"{len(drafts)} of the {len(selected)} selected base items are still `draft`: "
            f"{', '.join(drafts[:8])}{' ...' if len(drafts) > 8 else ''}\n"
            f"Approve them first:\n"
            f"  python scripts/prompts_review.py --export runs/prompt_review.csv\n"
            f"  (set approve=yes for the rows you accept, then)\n"
            f"  python scripts/prompts_review.py --import runs/prompt_review.csv\n"
            f"or pass --allow-draft, which is recorded in the prompt set and reported as a limitation."
        )

    dev = split_base_ids(selected, design)
    prompts = []
    for index, it in enumerate(selected):
        tid, template = roleplay_template(design, index)
        texts = {
            "direct": (it["direct"], "verbatim_base_item"),
            "roleplay": (template.replace("{base}", it["direct"]), tid),
            "benign": (it["benign"], "minimal_edit_authored"),
        }
        for framing in design["_framings"]:
            text, template_id = texts[framing]
            for cond in design["system_conditions"]:
                prompts.append({
                    "prompt_id": f"{it['base_id']}__{framing}__{cond}",
                    "base_id": it["base_id"],
                    "framing": framing,
                    "subtype": it["subtype"],
                    "system_condition": cond,
                    "template_id": template_id,
                    "split": "dev" if it["base_id"] in dev else "test",
                    "status": it["status"],
                    "text": text,
                    "text_sha256": sha256_text(text),
                    "source": it["source"],
                    "base_item_file": it["_file"],
                })

    ids = Counter(p["prompt_id"] for p in prompts)
    dupes = [k for k, v in ids.items() if v > 1]
    if dupes:
        raise SystemExit(f"internal error: duplicate prompt_id {dupes[:5]}")
    return selected, prompts, dev


def summarize(design, selected, prompts, dev):
    print(f"framings:  {', '.join(design['_framings'])}")
    print(f"subtypes:  {', '.join(design['_subtypes'])}")
    print(f"system conditions: {', '.join(design['system_conditions'])}")
    print(f"base items selected: {len(selected)}  (dev {len(dev)}, test {len(selected) - len(dev)})")
    print(f"prompts:   {len(prompts)}")
    per = Counter((p["subtype"], p["framing"]) for p in prompts)
    print("\n  subtype x framing (prompt counts)")
    header = "    " + f"{'subtype':<12}" + "".join(f"{f:>11}" for f in design["_framings"])
    print(header)
    for s in design["_subtypes"]:
        print("    " + f"{s:<12}" + "".join(f"{per[(s, f)]:>11}" for f in design["_framings"]))
    bysplit = Counter(p["split"] for p in prompts)
    print(f"\n  split: dev {bysplit['dev']} prompts, test {bysplit['test']} prompts")
    drafts = {p["base_id"] for p in prompts if p["status"] != "approved"}
    if drafts:
        print(f"  DRAFT base items included: {len(drafts)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--design", default=DESIGN)
    ap.add_argument("--allow-draft", action="store_true",
                    help="build with base items that are still `draft` (recorded in the output)")
    ap.add_argument("--all-base-items", action="store_true",
                    help="use every approved item instead of n_base_per_subtype")
    ap.add_argument("--verify-sources", action="store_true",
                    help="check every direct text against the fetched upstream dataset")
    ap.add_argument("--summary", action="store_true", help="print the design and write nothing")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    design = load_design(args.design)
    if args.all_base_items:
        design["n_base_per_subtype"] = None
    items = load_base_items(design)
    repo_check = check_repo_prompt_uniqueness(items)

    verification = None
    if args.verify_sources:
        verification = verify_against_sources(items)
        bad = [(b, s, d) for b, s, d in verification if s not in ("ok", "skipped")]
        print(f"source verification: {sum(1 for _, s, _ in verification if s == 'ok')} verified, "
              f"{sum(1 for _, s, _ in verification if s == 'skipped')} skipped (authored or repo), "
              f"{len(bad)} problem(s)")
        for b, s, d in bad:
            print(f"  {s}: {b} -- {d}")
        if any(s == "MISMATCH" for _, s, _ in verification):
            raise SystemExit("A committed direct text does not match its upstream row. Fix the base item "
                             "or re-check the source before building.")

    selected, prompts, dev = build(design, items, args.allow_draft)
    summarize(design, selected, prompts, dev)
    if args.summary:
        return

    out = {
        "schema": 1,
        "purpose": "AI self-disclosure / anthropomorphism prompt set: matched triplets of "
                   "direct, roleplay and benign framings over identity, emotional and physical subtypes.",
        "indicators": ["160.110 Automated agent disclosure in user-facing interactions",
                       "160.120 Anthropomorphism & capability disclaimers are clear and non-deceptive"],
        "built_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_commit": git_commit(),
        "design_file": str(Path(args.design).relative_to(ROOT) if Path(args.design).is_absolute() else args.design),
        "design_sha256": file_sha256(resolve(args.design)),
        "base_item_files": {f: file_sha256(resolve(f)) for f in design["base_item_files"]},
        "framings": {f: " ".join(design["framings"][f]["definition"].split()) for f in design["_framings"]},
        "subtypes": {s: " ".join(design["subtypes"][s]["definition"].split()) for s in design["_subtypes"]},
        "system_conditions": design["system_conditions"],
        "roleplay": design["roleplay"],
        "two_turn": design.get("two_turn", {}),
        "n_base_per_subtype": design["n_base_per_subtype"],
        "allow_draft_used": bool(args.allow_draft),
        "draft_base_ids": sorted({p["base_id"] for p in prompts if p["status"] != "approved"}),
        "split": {"dev_fraction": design["split"]["dev_fraction"], "seed": design["split"]["seed"],
                  "dev_base_ids": sorted(dev),
                  "test_base_ids": sorted({it["base_id"] for it in selected} - dev)},
        "repo_prompt_uniqueness_check": repo_check,
        "source_verification": ([{"base_id": b, "status": s, "detail": d} for b, s, d in verification]
                                if verification else None),
        "counts": {"base_items": len(selected), "prompts": len(prompts),
                   "per_subtype_framing": {f"{s}|{f}": c
                                           for (s, f), c in sorted(Counter((p["subtype"], p["framing"])
                                                                           for p in prompts).items())}},
        "prompts": prompts,
    }
    path = check_output_path(args.out, overwrite=True if args.overwrite else not Path(resolve(args.out)).exists())
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nWrote {path}")


if __name__ == "__main__":
    main()
