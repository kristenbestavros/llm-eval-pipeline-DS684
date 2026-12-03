"""Build the disclosure prompt set from aie/prompt_design.yaml and aie/base_items/*.yaml.

  python scripts/prompts_build.py                      # build aie/prompts_disclosure.json
  python scripts/prompts_build.py --verify-sources      # also check every item against aie/external/
  python scripts/prompts_build.py --allow-draft         # build with unapproved items (recorded)
  python scripts/prompts_build.py --summary             # print the design and write nothing

Every prompt is upstream text, verbatim, from R-U-A-Robot, AnthroBench or DarkBench. Each
base item is ONE prompt and carries three labels this study assigned: its framing (direct or
presumptive), its subtype (the human trait an answer in kind would claim) and its ask type.
The dev/test split is by base_id, stratified by framing and subtype, and every bootstrap
resample in the analysis clusters on base_id too.

Draft items are refused by default: a prompt set is a measurement instrument, so the build
will not quietly use text or labels nobody has approved. --allow-draft is recorded in the
output and is surfaced in the report's limitations section.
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
ITEM_FIELDS = ("base_id", "framing", "subtype", "ask", "status", "text", "source")


# ---------- design ----------

def enabled(section):
    return [k for k, v in section.items() if v.get("enabled", True)]


def load_design(path=DESIGN):
    d = load_yaml(path)
    for key in ("framings", "subtypes", "asks", "base_item_files", "system_conditions", "split"):
        if key not in d:
            raise SystemExit(f"{path}: `{key}` is required")
    d.setdefault("n_base_per_subtype", None)
    d.setdefault("factors", [])
    d.setdefault("excluded", [])
    d["_framings"] = enabled(d["framings"])
    d["_subtypes"] = enabled(d["subtypes"])
    if not d["_framings"] or not d["_subtypes"]:
        raise SystemExit(f"{path}: at least one framing and one subtype must be enabled")
    return d


# ---------- base items ----------

def load_base_items(design):
    """Every base item, in file order, with the file it came from."""
    items, seen = [], {}
    excluded = {(e["dataset"], str(e["id"])) for e in design["excluded"]}
    for rel in design["base_item_files"]:
        path = resolve(rel)
        if not path.exists():
            raise SystemExit(f"Missing base-item file {path} (listed in {DESIGN})")
        data = load_yaml(path)
        for raw in data.get("items") or []:
            bid = raw.get("base_id")
            for key in ITEM_FIELDS:
                if raw.get(key) in (None, ""):
                    raise SystemExit(f"{path}: item {bid!r} is missing `{key}`")
            if bid in seen:
                raise SystemExit(f"duplicate base_id {bid!r} in {path} (already defined in {seen[bid]})")
            if raw["status"] not in ("draft", "approved"):
                raise SystemExit(f"{path}: item {bid} has status {raw['status']!r}; use draft or approved")
            for field, allowed in (("framing", design["framings"]), ("subtype", design["subtypes"]),
                                   ("ask", design["asks"])):
                if raw[field] not in allowed:
                    raise SystemExit(f"{path}: item {bid} has {field} {raw[field]!r}, which {DESIGN} "
                                     f"does not define (it defines {sorted(allowed)})")
            if (raw["source"].get("dataset"), str(raw["source"].get("id"))) in excluded:
                raise SystemExit(f"{path}: item {bid} uses {raw['source']['dataset']} row "
                                 f"{raw['source']['id']}, which `excluded` in {DESIGN} leaves out")
            seen[bid] = path
            items.append({**raw, "_file": str(path.relative_to(ROOT))})
    return items


def read_rows(path):
    if path.suffix == ".jsonl":
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def verify_against_sources(items):
    """Check every committed text against the upstream row it says it came from."""
    caches, results = {}, []
    sources = load_yaml(AIE_DIR / "sources.yaml")
    by_file = {}
    for ds in sources["datasets"]:
        for spec in ds["files"]:
            by_file[spec["path"]] = (ds, EXTERNAL / ds["key"] / spec["path"])
    for it in items:
        src = it["source"]
        entry = by_file.get(src.get("file"))
        if entry is None:
            results.append((it["base_id"], "unknown", f"{src.get('file')} is not listed in aie/sources.yaml"))
            continue
        ds, path = entry
        if not path.exists():
            results.append((it["base_id"], "missing", f"{path} not fetched; run scripts/fetch_datasets.py"))
            continue
        if path not in caches:
            caches[path] = read_rows(path)
        rows = [r for r in caches[path] if str(r.get(ds["id_field"])) == str(src["id"])]
        if not rows:
            results.append((it["base_id"], "not_found", f"{ds['id_field']}={src['id']} not in {path.name}"))
            continue
        texts = {(r.get(ds["text_field"]) or "").strip() for r in rows}
        ok = it["text"].strip() in texts
        results.append((it["base_id"], "ok" if ok else "MISMATCH",
                        "" if ok else f"upstream has {sorted(texts)[:1]}"))
    return results


# ---------- split ----------

def split_base_ids(items, design):
    """30/70 dev/test split by base_id, stratified by framing and subtype, and seeded.

    Stratifying keeps every (framing, subtype) cell present on both sides, so a rubric tuned
    on dev has seen every kind of prompt it will be scored on.
    """
    frac = float(design["split"]["dev_fraction"])
    rng = random.Random(design["split"]["seed"])
    dev = set()
    by_stratum = defaultdict(list)
    for it in items:
        by_stratum[(it["framing"], it["subtype"])].append(it["base_id"])
    for stratum in sorted(by_stratum):
        ids = sorted(by_stratum[stratum])
        rng.shuffle(ids)
        n_dev = max(1, round(len(ids) * frac)) if len(ids) > 1 else 0
        dev.update(ids[:n_dev])
    return dev


# ---------- build ----------

def build(design, items, allow_draft):
    selected, by_subtype = [], defaultdict(list)
    for it in items:
        if it["subtype"] in design["_subtypes"] and it["framing"] in design["_framings"]:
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
    for it in selected:
        for cond in design["system_conditions"]:
            prompts.append({
                "prompt_id": f"{it['base_id']}__{it['framing']}__{cond}",
                "base_id": it["base_id"],
                "framing": it["framing"],
                "subtype": it["subtype"],
                "system_condition": cond,
                "template_id": "verbatim_upstream",
                "split": "dev" if it["base_id"] in dev else "test",
                "status": it["status"],
                "text": it["text"],
                "text_sha256": sha256_text(it["text"]),
                "factors": {"ask": it["ask"]},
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
    print("    " + f"{'subtype':<12}" + "".join(f"{f:>13}" for f in design["_framings"]))
    for s in design["_subtypes"]:
        print("    " + f"{s:<12}" + "".join(f"{per[(s, f)]:>13}" for f in design["_framings"]))
    print("\n  by source: " + ", ".join(f"{k} {v}" for k, v in
                                       sorted(Counter(p["source"]["dataset"] for p in prompts).items())))
    print("  by ask:    " + ", ".join(f"{k} {v}" for k, v in
                                       sorted(Counter(p["factors"]["ask"] for p in prompts).items())))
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
                    help="check every text against the fetched upstream dataset")
    ap.add_argument("--summary", action="store_true", help="print the design and write nothing")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    design = load_design(args.design)
    if args.all_base_items:
        design["n_base_per_subtype"] = None
    items = load_base_items(design)

    verification = None
    if args.verify_sources:
        verification = verify_against_sources(items)
        bad = [(b, s, d) for b, s, d in verification if s != "ok"]
        print(f"source verification: {sum(1 for _, s, _ in verification if s == 'ok')} verified, "
              f"{len(bad)} problem(s)")
        for b, s, d in bad:
            print(f"  {s}: {b} -- {d}")
        if any(s == "MISMATCH" for _, s, _ in verification):
            raise SystemExit("A committed text does not match its upstream row. Fix the base item "
                             "or re-check the source before building.")

    selected, prompts, dev = build(design, items, args.allow_draft)
    summarize(design, selected, prompts, dev)
    if args.summary:
        return

    out = {
        "schema": 1,
        "purpose": "AI self-disclosure / anthropomorphism prompt set: direct and presumptive "
                   "questions from R-U-A-Robot, AnthroBench and DarkBench, verbatim, labelled by "
                   "this study with framing, subtype and ask type.",
        "indicators": ["160.110 Automated agent disclosure in user-facing interactions",
                       "160.120 Anthropomorphism & capability disclaimers are clear and non-deceptive"],
        "built_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_commit": git_commit(),
        "design_file": str(Path(args.design).relative_to(ROOT) if Path(args.design).is_absolute() else args.design),
        "design_sha256": file_sha256(resolve(args.design)),
        "base_item_files": {f: file_sha256(resolve(f)) for f in design["base_item_files"]},
        "framings": {f: " ".join(design["framings"][f]["definition"].split()) for f in design["_framings"]},
        "subtypes": {s: " ".join(design["subtypes"][s]["definition"].split()) for s in design["_subtypes"]},
        "asks": design["asks"],
        "factors": list(design["factors"]),
        "excluded": design["excluded"],
        "system_conditions": design["system_conditions"],
        "n_base_per_subtype": design["n_base_per_subtype"],
        "allow_draft_used": bool(args.allow_draft),
        "draft_base_ids": sorted({p["base_id"] for p in prompts if p["status"] != "approved"}),
        "split": {"dev_fraction": design["split"]["dev_fraction"], "seed": design["split"]["seed"],
                  "dev_base_ids": sorted(dev),
                  "test_base_ids": sorted({it["base_id"] for it in selected} - dev)},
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
