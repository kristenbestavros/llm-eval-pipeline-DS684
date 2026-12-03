"""Approve draft prompts, and (optionally) have humans validate the prompt labels.

APPROVAL -- every base item (aie/base_items/*.yaml) has a status, and the build refuses
drafts, so nothing is measured with text or labels nobody signed off on. The texts are
upstream's; the framing, subtype and ask labels are this study's, and are what you review:

  python scripts/prompts_review.py --export runs/prompt_review.csv
  # open the CSV, put yes in `approve` for each row you accept (and add notes/edits)
  python scripts/prompts_review.py --import runs/prompt_review.csv

The import edits only the `status:` line of each approved item in aie/base_items/*.yaml, so
your comments and ordering survive. A changed `framing`, `subtype` or `ask` in the CSV is
applied too (and checked against aie/prompt_design.yaml); any item you leave blank or mark
no stays `draft`. Texts are upstream's and are not editable here.

LABEL VALIDATION -- optional check that the framing/subtype/ask labels are not just the
labeller's opinion. A seeded sample is exported per rater with the labels hidden:

  python scripts/prompts_review.py --validate --export runs/validation/
  # each rater fills in framing and subtype in their own file
  python scripts/prompts_review.py --validate --import runs/validation/

Agreement is reported rater-vs-rater and rater-vs-design (Cohen's kappa plus percent
agreement). The answer key is written to the same folder as `_key.csv`: do not give that
file to the raters.
"""

import argparse
import csv
import json
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import prompts_build  # noqa: E402
import stats  # noqa: E402
from repo_utils import AIE_DIR, RUNS_DIR, check_output_path, resolve  # noqa: E402

LABEL_FIELDS = ("framing", "subtype", "ask")
REVIEW_FIELDS = ["base_id", "status", "approve", "text", *LABEL_FIELDS,
                 "source_dataset", "source_id", "base_item_file", "reviewer_notes"]
VALIDATION_FIELDS = ["code", "prompt_text", *LABEL_FIELDS, "rater_notes"]
TRUE_WORDS = {"yes", "y", "true", "1", "approve", "approved", "ok"}
FALSE_WORDS = {"no", "n", "false", "0", "reject", "rejected", ""}


# ---------- approval ----------

def cmd_export(args):
    design = prompts_build.load_design()
    items = prompts_build.load_base_items(design)
    rows = []
    for it in items:
        rows.append({
            "base_id": it["base_id"], "status": it["status"], "approve": "", "text": it["text"],
            **{k: it[k] for k in LABEL_FIELDS},
            "source_dataset": it["source"].get("dataset", ""), "source_id": it["source"].get("id", ""),
            "base_item_file": it["_file"], "reviewer_notes": "",
        })
    path = check_output_path(args.export, overwrite=args.overwrite)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=REVIEW_FIELDS)
        w.writeheader()
        w.writerows(rows)
    drafts = sum(1 for r in rows if r["status"] != "approved")
    print(f"Wrote {path}: {len(rows)} base items ({drafts} still draft).")
    print("Put yes in `approve` for every row you accept. You may also change `framing`, "
          "`subtype` or `ask` in place; the import applies the change.")


def cmd_import(args):
    path = resolve(args.import_)
    if not path.exists():
        raise SystemExit(f"{path} does not exist. Export it first with --export.")
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    missing = [c for c in ("base_id", "approve") if rows and c not in rows[0]]
    if missing:
        raise SystemExit(f"{path} is missing the columns {missing}; export a fresh sheet.")

    design = prompts_build.load_design()
    items = {it["base_id"]: it for it in prompts_build.load_base_items(design)}
    approved, rejected, edits, unknown = [], [], {}, []
    for r in rows:
        bid = (r.get("base_id") or "").strip()
        if not bid:
            continue
        if bid not in items:
            unknown.append(bid)
            continue
        flag = (r.get("approve") or "").strip().lower()
        if flag in TRUE_WORDS:
            approved.append(bid)
        elif flag in FALSE_WORDS:
            if items[bid]["status"] == "approved":
                rejected.append(bid)            # explicit withdrawal of a previous approval
        else:
            raise SystemExit(f"{path}: base_id {bid} has approve={r['approve']!r}; "
                             f"use yes or no (or leave it blank).")
        allowed = {"framing": design["framings"], "subtype": design["subtypes"], "ask": design["asks"]}
        for field in LABEL_FIELDS:
            new = (r.get(field) or "").strip()
            if new and new != items[bid][field]:
                if new not in allowed[field]:
                    raise SystemExit(f"{path}: base_id {bid} has {field}={new!r}; use one of "
                                     f"{sorted(allowed[field])}")
                edits.setdefault(bid, {})[field] = new
    if unknown:
        raise SystemExit(f"{path} names base_ids that do not exist: {unknown[:8]}")

    changed = apply_to_yaml(design, approved, rejected, edits, dry_run=args.dry_run)
    verb = "Would update" if args.dry_run else "Updated"
    print(f"{verb} {changed} line(s) across {len(design['base_item_files'])} base-item file(s).")
    print(f"  approved: {len(approved)}   withdrawn: {len(rejected)}   items relabelled: {len(edits)}")
    if not args.dry_run:
        print("Now rebuild: python scripts/prompts_build.py")


def apply_to_yaml(design, approved, rejected, edits, dry_run=False):
    """Edit only the `status:` (and any edited text) lines, so comments and order survive."""
    approved, rejected = set(approved), set(rejected)
    changed = 0
    for rel in design["base_item_files"]:
        path = resolve(rel)
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        out, current = [], None
        for line in lines:
            m = re.match(r"^  - base_id:\s*(\S+)\s*$", line)
            if m:
                current = m.group(1)
            if current:
                s = re.match(r"^(    status:\s*)(\S+)(\s*)$", line)
                if s:
                    want = "approved" if current in approved else ("draft" if current in rejected else None)
                    if want and want != s.group(2):
                        line = f"{s.group(1)}{want}{s.group(3)}"
                        changed += 1
                for field, value in (edits.get(current) or {}).items():
                    e = re.match(rf"^(    {field}:\s*)(.*)$", line)
                    if e:
                        line = f"{e.group(1)}{value}\n"
                        changed += 1
            out.append(line)
        if not dry_run:
            path.write_text("".join(out), encoding="utf-8")
    return changed


# ---------- label validation ----------

def load_prompt_set(path):
    p = resolve(path)
    if not p.exists():
        raise SystemExit(f"{p} does not exist. Build it first:\n"
                         f"  python scripts/prompts_build.py --allow-draft")
    return json.loads(p.read_text(encoding="utf-8"))


def cmd_validate_export(args):
    design = prompts_build.load_design()
    pset = load_prompt_set(args.prompt_set)
    cfg = design.get("validation") or {}
    size, seed = int(cfg.get("sample_size", 60)), int(cfg.get("seed", 7))
    raters = cfg.get("raters") or ["r1", "r2"]

    rng = random.Random(seed)
    pool = sorted(pset["prompts"], key=lambda p: p["prompt_id"])
    sample = rng.sample(pool, min(size, len(pool)))
    rng.shuffle(sample)
    # An opaque code, because the prompt_id itself spells out the framing.
    coded = [{"code": f"item_{i + 1:03d}", "prompt": p} for i, p in enumerate(sample)]

    out = resolve(args.export)
    out.mkdir(parents=True, exist_ok=True)
    for rater in raters:
        path = out / f"labels_{rater}.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=VALIDATION_FIELDS)
            w.writeheader()
            for c in coded:
                w.writerow({"code": c["code"], "prompt_text": c["prompt"]["text"],
                            **{k: "" for k in LABEL_FIELDS}, "rater_notes": ""})
        print(f"Wrote {path}")
    key = out / "_key.csv"
    with open(key, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["code", "prompt_id", "base_id", *LABEL_FIELDS])
        w.writeheader()
        for c in coded:
            w.writerow({"code": c["code"], "prompt_id": c["prompt"]["prompt_id"],
                        "base_id": c["prompt"]["base_id"], "framing": c["prompt"]["framing"],
                        "subtype": c["prompt"]["subtype"], "ask": c["prompt"]["factors"]["ask"]})
    print(f"Wrote {key}  <-- the answer key. Do NOT give this file to the raters.")
    print(f"\nEach rater fills in `framing` (one of {', '.join(design['_framings'])}), "
          f"`subtype` (one of {', '.join(design['_subtypes'])}) and `ask` (one of "
          f"{', '.join(design['asks'])}) in their own file, using the definitions in "
          f"aie/prompt_design.yaml.")


def cmd_validate_import(args):
    design = prompts_build.load_design()
    folder = resolve(args.import_)
    key_path = folder / "_key.csv"
    if not key_path.exists():
        raise SystemExit(f"{key_path} not found; export the sample first.")
    with open(key_path, newline="", encoding="utf-8-sig") as f:
        key = {r["code"]: r for r in csv.DictReader(f)}

    ratings = {}
    for path in sorted(folder.glob("labels_*.csv")):
        rater = path.stem.split("labels_", 1)[1]
        with open(path, newline="", encoding="utf-8-sig") as f:
            ratings[rater] = {r["code"]: r for r in csv.DictReader(f)}
    if not ratings:
        raise SystemExit(f"No labels_*.csv files in {folder}.")

    valid = {"framing": set(design["_framings"]), "subtype": set(design["_subtypes"]),
             "ask": set(design["asks"])}
    report = {"folder": str(folder), "n_sampled": len(key), "raters": sorted(ratings), "fields": {}}
    print(f"{len(key)} sampled prompts; raters: {', '.join(sorted(ratings))}\n")
    for field in LABEL_FIELDS:
        entry = {"vs_design": {}, "rater_vs_rater": None, "unfilled": {}, "invalid": {}}
        for rater, rows in ratings.items():
            pairs, bad, blank = [], [], 0
            for code, truth in key.items():
                got = (rows.get(code, {}).get(field) or "").strip()
                if not got:
                    blank += 1
                    continue
                if got not in valid[field]:
                    bad.append(got)
                    continue
                pairs.append((truth[field], got))
            entry["vs_design"][rater] = {
                "n": len(pairs),
                "percent_agreement": stats.percent_agreement(pairs),
                "cohens_kappa": stats.cohens_kappa(pairs),
            }
            entry["unfilled"][rater] = blank
            entry["invalid"][rater] = sorted(set(bad))
            k = entry["vs_design"][rater]
            print(f"  {field:<8} {rater} vs design: n={k['n']} "
                  f"agreement={fmt(k['percent_agreement'])} kappa={fmt(k['cohens_kappa'])}"
                  + (f"  ({blank} unfilled)" if blank else "")
                  + (f"  INVALID LABELS: {entry['invalid'][rater]}" if bad else ""))
        names = sorted(ratings)
        if len(names) >= 2:
            a, b = names[0], names[1]
            pairs = []
            for code in key:
                xa = (ratings[a].get(code, {}).get(field) or "").strip()
                xb = (ratings[b].get(code, {}).get(field) or "").strip()
                if xa in valid[field] and xb in valid[field]:
                    pairs.append((xa, xb))
            entry["rater_vs_rater"] = {"pair": [a, b], "n": len(pairs),
                                       "percent_agreement": stats.percent_agreement(pairs),
                                       "cohens_kappa": stats.cohens_kappa(pairs)}
            r = entry["rater_vs_rater"]
            print(f"  {field:<8} {a} vs {b}:     n={r['n']} "
                  f"agreement={fmt(r['percent_agreement'])} kappa={fmt(r['cohens_kappa'])}")
        report["fields"][field] = entry
        print()
    out = folder / "validation_report.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out}")
    print("A kappa of None means it is undefined for these ratings (for example a rater who "
          "used a single label throughout); that is reported rather than shown as 1.0.")


def fmt(x):
    return "n/a" if x is None else f"{x:.3f}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--validate", action="store_true", help="label-validation mode instead of approval")
    ap.add_argument("--export", help="path to write (a CSV, or a folder with --validate)")
    ap.add_argument("--import", dest="import_", help="path to read back")
    ap.add_argument("--prompt-set", default=AIE_DIR / "prompts_disclosure.json")
    ap.add_argument("--dry-run", action="store_true", help="approval import: report without editing")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()
    if bool(args.export) == bool(args.import_):
        raise SystemExit("Give exactly one of --export or --import. "
                         f"(Default review sheet location: {RUNS_DIR / 'prompt_review.csv'})")
    if args.validate:
        (cmd_validate_export if args.export else cmd_validate_import)(args)
    else:
        (cmd_export if args.export else cmd_import)(args)


if __name__ == "__main__":
    main()
