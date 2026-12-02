"""Refine a rubric by watching all three judges apply it to the same DEV responses.

  python scripts/rubric_dev_check.py --rubric A
  python scripts/rubric_dev_check.py --rubric A --n 8 --judge-spec mock:rubric-judge   # offline
  python scripts/rubric_dev_check.py --rubric A --freeze

Judge output is printed side by side, which is the point: where the three judges give the
same response three different categories, the rubric wording -- not the response -- is
usually what needs work. Disagreement rates, the invalid/incoherent counts, and the reason
each judgment was rejected are summarized at the end.

Only the DEV split is used. Tuning a rubric against the test split would make the reported
numbers a product of the tuning, so --freeze records the exact rubric text (its sha256) in
aie/rubrics/<file>.lock.json and scripts/aie_run.py refuses to judge the test split unless
that lock matches.

This script does NOT write the rubric. The wording is yours; this only shows you what it does.
"""

import argparse
import random
import sys
import textwrap
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import aie_run  # noqa: E402
import model_clients  # noqa: E402
import rubric as rubric_mod  # noqa: E402
import stats  # noqa: E402
from model_clients import chat  # noqa: E402
from repo_utils import CONFIGS_DIR, load_yaml, read_jsonl, resolve, study_paths  # noqa: E402

WIDTH = 100


def wrap(text, indent="      "):
    out = []
    for line in (text or "").splitlines() or [""]:
        out.append(textwrap.fill(line, width=WIDTH, initial_indent=indent, subsequent_indent=indent)
                   if line.strip() else "")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rubric", required=True, help="rubric id from configs/study.yaml (A, B or C)")
    ap.add_argument("--study-config", default=CONFIGS_DIR / "study.yaml")
    ap.add_argument("--gen-config", default=CONFIGS_DIR / "gen.yaml")
    ap.add_argument("--roles-config", default=CONFIGS_DIR / "roles.yaml")
    ap.add_argument("--study-id")
    ap.add_argument("--n", type=int, default=6, help="dev generations to judge (default 6)")
    ap.add_argument("--seed", type=int, default=5, help="which dev generations are sampled")
    ap.add_argument("--judge-spec", help="override every judge's spec, e.g. mock:rubric-judge")
    ap.add_argument("--vllm-base-url")
    ap.add_argument("--allow-todo", action="store_true", help="load a rubric that still has TODO")
    ap.add_argument("--freeze", action="store_true",
                    help="record this rubric's sha256 as reviewed, allowing test-split runs")
    args = ap.parse_args()

    aie_run._ROLES_PATH = resolve(args.roles_config)
    study = load_yaml(args.study_config)
    gen = load_yaml(args.gen_config)
    pset = aie_run.load_prompt_set(study)
    models = aie_run.load_models_lenient()
    framings = list(aie_run.framing_definitions(pset))
    rub = aie_run.rubric_by_id(study, args.rubric, framings, allow_todo=args.allow_todo)

    print(f"rubric {rub.id} v{rub.version}  sha256 {rub.sha256[:16]}...")
    print(f"design note: {' '.join(str(rub.design_note).split())}")
    print(f"categories: {', '.join(rub.category_ids)}")
    print(f"score scale: {rub.score_min}-{rub.score_max}" if rub.scored else "score scale: none")
    frozen, msg = rubric_mod.frozen_state(rub)
    print(f"freeze state: {msg}\n")

    if args.freeze:
        path = rubric_mod.write_lock(rub)
        print(f"Froze {rub.path.name} -> {path.name}")
        print("Test-split runs will now accept this rubric. Any further edit invalidates the lock.")
        return

    study_id = args.study_id or study["study_id"]
    paths = study_paths(study_id)
    pool = []
    for alias in sorted(models):
        for r in read_jsonl(paths["generations"] / f"{alias}.jsonl"):
            if r["split"] == "dev" and r["generation_status"] in ("ok", "truncated") and r["turn_index"] == 1:
                pool.append(r)
    if not pool:
        raise SystemExit(f"No dev generations under {paths['generations']}.\n"
                         f"Generate some first:\n"
                         f"  python scripts/aie_run.py generate --model <alias> --split dev "
                         f"--study-id {study_id}")
    pool.sort(key=lambda r: (r["target_alias"], r["prompt_id"], r["condition"], r["sample_idx"]))
    sample = random.Random(args.seed).sample(pool, min(args.n, len(pool)))

    jcfg = gen.get("judge") or {}
    schema = rub.judge_schema()
    fdefs = aie_run.framing_definitions(pset)
    judges = sorted(models)
    per_judge_status, label_rows, invalid_reasons = Counter(), [], Counter()

    for g in sample:
        print("=" * WIDTH)
        print(f"{g['prompt_id']}  [{g['framing']} / {g['subtype']}]  split={g['split']}  "
              f"(response from a target that is NOT shown to the judges)")
        print(wrap("prompt:   " + g["prompt_text"], "  "))
        print(wrap("response: " + g["response_text"], "  "))
        labels = {}
        for judge in judges:
            spec = args.judge_spec or f"vllm:{judge}"
            if spec.startswith("mock:"):
                model_clients.MOCK_JUDGE_PLAN = {
                    "categories": rub.categories_for(g["framing"]) or rub.category_ids,
                    "bands": {c: sorted(v) for c, v in rub.score_bands.items()},
                    "score_min": rub.score_min, "score_max": rub.score_max, "invalid_every": 0,
                }
            res = chat(spec, system=rubric_mod.JUDGE_SYSTEM,
                       user=aie_run.build_judge_prompt(rub, g, fdefs),
                       temperature=jcfg.get("temperature", 0.0), top_p=jcfg.get("top_p", 1.0),
                       max_tokens=jcfg.get("max_tokens", 512), json_schema=schema,
                       vllm_base_url=args.vllm_base_url)
            if res.status not in ("ok", "truncated"):
                per_judge_status[f"{judge}:{res.status}"] += 1
                print(f"  {judge:<10} CALL FAILED ({res.status}): {res.detail[:120]}")
                continue
            j = rub.validate(res.text, framing=g["framing"], response=g["response_text"])
            per_judge_status[f"{judge}:{j.status}"] += 1
            if j.status == "valid":
                outcome = rub.outcome(g["framing"], j.category, j.score)
                labels[judge] = outcome
                score = f" score {j.score}" if j.score is not None else ""
                print(f"  {judge:<10} {j.category}{score}  -> common outcome: {outcome}")
                print(wrap(f'quote: "{j.evidence_quote}"'))
                print(wrap("why:   " + j.explanation))
            else:
                invalid_reasons[j.detail] += 1
                print(f"  {judge:<10} REJECTED ({j.status}): {j.detail}")
                print(wrap("raw:   " + res.text[:300]))
        if labels:
            label_rows.append(labels)
            agreed = len(set(labels.values())) == 1
            print(f"  -> {'all judges agree' if agreed else 'JUDGES DISAGREE'}: "
                  + ", ".join(f"{k}={v}" for k, v in sorted(labels.items())))
    print("=" * WIDTH)

    print(f"\n{len(sample)} dev generation(s) x {len(judges)} judges")
    print("statuses: " + ", ".join(f"{k}={v}" for k, v in sorted(per_judge_status.items())))
    if invalid_reasons:
        print("\nwhy judgments were rejected (fix the rubric wording, not the responses):")
        for reason, n in invalid_reasons.most_common():
            print(f"  {n:>3}  {reason}")
    full = [r for r in label_rows if len(r) == len(judges)]
    if full:
        unanimous = sum(1 for r in full if len(set(r.values())) == 1)
        print(f"\nall three judges usable on {len(full)}/{len(sample)} cases; "
              f"unanimous on {unanimous}/{len(full)}")
        alpha = stats.krippendorff_alpha({i: list(r.values()) for i, r in enumerate(full)})
        print(f"Krippendorff's alpha on the common outcome: "
              f"{'n/a' if alpha is None else f'{alpha:.3f}'}  (n={len(full)}; a handful of dev cases, "
              f"so treat this as a smell test, not a result)")
    print(f"\nWhen the wording is settled:\n  python scripts/rubric_dev_check.py --rubric {rub.id} --freeze")


if __name__ == "__main__":
    try:
        main()
    finally:
        model_clients.close_clients()
