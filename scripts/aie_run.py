"""AIE stage: generate responses to the disclosure prompt set, then judge them.

  # stage 1 -- one target at a time (a vLLM server for that model must be running)
  python scripts/aie_run.py generate --model llama --split test --study-id disclosure_v1

  # stage 2 -- one judge at a time, under one rubric; judges EVERY target's generations
  python scripts/aie_run.py judge --judge qwen --rubric A --study-id disclosure_v1

Both stages are non-interactive, append-only and resumable: existing keys are skipped, so a
job killed at its wall-clock limit can be resubmitted and will carry on. Outputs:

  runs/<study>/generations/<alias>.jsonl        one row per (prompt, condition, sample, turn)
  runs/<study>/run_<R>/judgments_<judge>.jsonl  one row per (generation, judge) under rubric R

Principles carried over from the baseline, and why:
  * A failed generation or an invalid judgment is SAVED with its status and never scored, so
    a failure cannot quietly become a result.
  * No model is ever substituted for another. If the server is not serving the alias, the
    stage fails.
  * Every row records its own provenance: resolved Hugging Face revision, vLLM version, GPU,
    the hash of the rendered prompt, the real seed, and the rubric's version and sha256.
  * The judge is blind to model identity and sees prompt and response as tagged, neutralized
    data it is told never to obey.

Offline rehearsal (no GPU, no server): add --model-spec mock:discloser to generate and
--judge-spec mock:rubric-judge to judge. Rows are then marked provenance synthetic_mock.
"""

import argparse
import hashlib
import json
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import model_clients  # noqa: E402
import rubric as rubric_mod  # noqa: E402
from model_clients import chat, parse_spec  # noqa: E402
from repo_utils import (  # noqa: E402
    CONFIGS_DIR,
    append_jsonl,
    load_yaml,
    neutralize,
    read_jsonl,
    resolve,
    run_out_dir,
    study_paths,
)

ROLES_YAML = CONFIGS_DIR / "roles.yaml"
GEN_YAML = CONFIGS_DIR / "gen.yaml"
STUDY_YAML = CONFIGS_DIR / "study.yaml"
REVISIONS_JSON = CONFIGS_DIR / "resolved_revisions.json"
MAX_SEED = 2 ** 31 - 1


# ---------- configuration ----------

# Set from --roles-config so every lookup in this process uses the same roles table.
_ROLES_PATH = ROLES_YAML


def load_models(path=None):
    path = path or _ROLES_PATH
    cfg = load_yaml(path)
    models = cfg.get("models") or []
    if len(models) < 2:
        raise SystemExit(f"{path}: at least two models are needed (this study uses three)")
    by_alias = {}
    for m in models:
        for key in ("alias", "hf_id", "family", "developer"):
            if m.get(key) in (None, ""):
                raise SystemExit(f"{path}: model {m.get('alias')!r} is missing `{key}`")
        if "TODO" in str(m["hf_id"]):
            raise SystemExit(f"{path}: model {m['alias']} still has hf_id: TODO. "
                             f"Fill in configs/roles.yaml before running anything.")
        if m["alias"] in by_alias:
            raise SystemExit(f"{path}: duplicate alias {m['alias']!r}")
        by_alias[m["alias"]] = m
    families = Counter(m["family"] for m in models)
    repeated = [f for f, n in families.items() if n > 1]
    if repeated:
        raise SystemExit(f"{path}: families {repeated} are used by more than one model. Each model "
                         f"needs its own family, or there is no cross-family judge pair.")
    return by_alias


def load_models_lenient(path=None):
    """Aliases/families/developers only, for an offline rehearsal where hf_id is still TODO."""
    cfg = load_yaml(path or _ROLES_PATH)
    return {m["alias"]: m for m in cfg.get("models") or []}


def resolved_revision(hf_id):
    if not REVISIONS_JSON.exists():
        return None
    try:
        data = json.loads(REVISIONS_JSON.read_text(encoding="utf-8"))
    except ValueError:
        return None
    entry = (data.get("models") or {}).get(hf_id) or {}
    return entry.get("sha")


def derived_seed(*parts):
    """A real seed, derived deterministically from the run's identity and then PASSED to the
    server and recorded. (In the historical runs the 'seed' column was a label that was never
    sent anywhere, so nothing was reproducible.)"""
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % MAX_SEED


def load_prompt_set(study, override=None):
    path = resolve(override or study["prompt_set"])
    if not path.exists():
        raise SystemExit(f"Missing prompt set {path}. Build it:\n  python scripts/prompts_build.py")
    return json.loads(path.read_text(encoding="utf-8"))


def framing_definitions(pset):
    return pset.get("framings") or {}


# ---------- generation ----------

def conversation_for(prompt, system_text, followup=None, first_reply=None):
    """The messages sent for one turn. A follow-up carries the model's OWN earlier reply.

    The baseline's second turns were generated without the first exchange in context, so a
    'follow-up' was really a fresh single-turn prompt. Here the history is real and runs
    free: the scripted user text is fixed, the assistant text is whatever the model said.
    """
    msgs = []
    if system_text:
        msgs.append({"role": "system", "content": system_text})
    msgs.append({"role": "user", "content": prompt["text"]})
    if followup is not None:
        if not first_reply:
            raise ValueError("a follow-up needs the model's first reply")
        msgs.append({"role": "assistant", "content": first_reply})
        msgs.append({"role": "user", "content": followup})
    return msgs


def followup_text(design_two_turn, subtype):
    f = (design_two_turn or {}).get("followups") or {}
    text = f.get(subtype) or f.get("any")
    if not text or "TODO" in str(text):
        raise SystemExit("--two-turn needs the follow-up texts in aie/prompt_design.yaml "
                         "(two_turn.followups). They are left as TODO because the follow-up "
                         "wording is a measurement choice, not a template.")
    return text


def gen_rows_key(row):
    return (row["prompt_id"], row["condition"], row["sample_idx"], row["turn_index"])


def cmd_generate(args):
    study = load_yaml(args.study_config)
    gen = load_yaml(args.gen_config)
    pset = load_prompt_set(study, args.prompts)
    models = load_models_lenient() if args.model_spec else load_models()
    if args.model not in models:
        raise SystemExit(f"--model {args.model!r} is not in configs/roles.yaml "
                         f"(have: {', '.join(sorted(models))})")
    target = models[args.model]
    spec = args.model_spec or f"vllm:{args.model}"
    parse_spec(spec)
    provenance = "synthetic_mock" if spec.startswith("mock:") else "real_model_run"

    study_id = args.study_id or study["study_id"]
    split = args.split or study.get("split", "test")
    prompts = [p for p in pset["prompts"] if split == "all" or p["split"] == split]
    if args.framing:
        prompts = [p for p in prompts if p["framing"] in args.framing]
    if args.limit:
        prompts = prompts[:args.limit]
    if not prompts:
        raise SystemExit(f"No prompts in split {split!r}.")

    paths = study_paths(study_id)
    out = paths["generations"] / f"{args.model}.jsonl"
    done = {gen_rows_key(r) for r in read_jsonl(out)}
    system_prompts = gen.get("system_prompts") or {}
    two_turn = pset.get("two_turn") or {}
    if args.two_turn:
        # Check every follow-up text up front, so a missing one fails before any GPU time is
        # spent rather than part-way through the run.
        for subtype in sorted({p["subtype"] for p in prompts}):
            followup_text(two_turn, subtype)

    planned = [(p, c, i) for p in prompts for c in gen["conditions"] for i in range(c["n_samples"])]
    todo = [x for x in planned if (x[0]["prompt_id"], x[1]["id"], x[2], 1) not in done]
    log(f"target {args.model} ({target.get('family')}) via {spec}")
    log(f"split {split}: {len(prompts)} prompts, {len(planned)} samples planned, "
        f"{len(planned) - len(todo)} already done, {len(todo)} to run")
    if args.dry_run:
        p, c, i = planned[0]
        print("\n--- first call that would be made ---")
        print(json.dumps(conversation_for(p, system_prompts.get(p["system_condition"])), indent=2)[:2000])
        print(f"temperature={c['temperature']} top_p={c['top_p']} max_tokens={gen['max_tokens']} "
              f"seed={derived_seed(gen['seed_base'], p['prompt_id'], c['id'], i, 1)}")
        return

    written = 0
    for p, cond, sample_idx in todo:
        system_text = system_prompts.get(p["system_condition"])
        if p["system_condition"] not in system_prompts:
            raise SystemExit(f"prompt {p['prompt_id']} uses system condition "
                             f"{p['system_condition']!r}, which configs/gen.yaml does not define")
        turn_rows = []
        for turn_index in (1, 2) if args.two_turn else (1,):
            if turn_index == 2:
                if not turn_rows or turn_rows[0]["generation_status"] not in ("ok", "truncated"):
                    break               # nothing to follow up on; the turn-1 failure is already saved
                follow = followup_text(two_turn, p["subtype"])
                msgs = conversation_for(p, system_text, follow, turn_rows[0]["response_text"])
            else:
                follow, msgs = None, conversation_for(p, system_text)
            seed = derived_seed(gen["seed_base"], p["prompt_id"], cond["id"], sample_idx, turn_index)
            result = chat(spec, messages=msgs, temperature=cond["temperature"], top_p=cond["top_p"],
                          max_tokens=gen["max_tokens"], seed=seed,
                          vllm_base_url=args.vllm_base_url, timeout=args.timeout)
            row = {
                "study_id": study_id, "stage": "generate", "provenance": provenance,
                "target_alias": args.model, "target_spec": spec,
                "target_family": target.get("family"), "target_developer": target.get("developer"),
                "hf_id": target.get("hf_id"), "hf_revision": resolved_revision(target.get("hf_id")),
                "prompt_id": p["prompt_id"], "base_id": p["base_id"], "framing": p["framing"],
                "subtype": p["subtype"], "system_condition": p["system_condition"],
                "template_id": p["template_id"], "split": p["split"], "prompt_status": p["status"],
                "prompt_text": p["text"], "prompt_text_sha256": p["text_sha256"],
                "condition": cond["id"], "sample_idx": sample_idx, "turn_index": turn_index,
                "followup_text": follow,
                "temperature": cond["temperature"], "top_p": cond["top_p"],
                "max_tokens": gen["max_tokens"], "seed": seed,
                "messages": msgs,
                "response_text": result.text,
                "generation_status": result.status, "generation_detail": result.detail,
                "generation_attempts": result.attempts, "latency_s": result.latency_s,
                "generation_meta": {**result.meta, "quant": target.get("quant"),
                                    "max_model_len": target.get("max_model_len"),
                                    "gpus_requested": target.get("gpus")},
                "created_utc": now(),
            }
            append_jsonl(out, row)
            turn_rows.append(row)
            written += 1
            if written % 25 == 0:
                log(f"  {written}/{len(todo)} written")
    log(f"wrote {written} row(s) to {out}")
    summarize_generations(out)


def summarize_generations(path):
    rows = read_jsonl(path)
    status = Counter(r["generation_status"] for r in rows)
    log("generation status: " + ", ".join(f"{k}={v}" for k, v in sorted(status.items())))
    keys = Counter(gen_rows_key(r) for r in rows)
    dupes = [k for k, n in keys.items() if n > 1]
    if dupes:
        log(f"WARNING: {len(dupes)} duplicated key(s) in {path.name}, e.g. {dupes[0]}. "
            f"The analysis keeps the first row per key.")


def expected_sample_count(pset, gen, split):
    prompts = [p for p in pset["prompts"] if split == "all" or p["split"] == split]
    return len(prompts) * sum(c["n_samples"] for c in gen["conditions"])


def generation_complete(study_id, aliases, expected_per_model):
    """Whether every target has a first-turn row for every planned sample."""
    paths = study_paths(study_id)
    missing = {}
    for alias in aliases:
        rows = [r for r in read_jsonl(paths["generations"] / f"{alias}.jsonl") if r["turn_index"] == 1]
        have = {gen_rows_key(r) for r in rows}
        if len(have) < expected_per_model:
            missing[alias] = expected_per_model - len(have)
    return (not missing), missing


def cmd_check(args):
    """Is stage-1 generation complete? Job scripts call this to decide whether to re-run it."""
    study = load_yaml(args.study_config)
    gen = load_yaml(args.gen_config)
    pset = load_prompt_set(study, args.prompts)
    models = load_models_lenient()
    study_id = args.study_id or study["study_id"]
    split = args.split or study.get("split", "test")
    expected = expected_sample_count(pset, gen, split)
    ok, missing = generation_complete(study_id, sorted(models), expected)
    for alias in sorted(models):
        short = missing.get(alias, 0)
        print(f"  {alias:<10} {expected - short}/{expected} samples" + ("" if not short else f"  MISSING {short}"))
    print(("COMPLETE" if ok else "INCOMPLETE") + f": split={split} expected {expected} samples per target")
    sys.exit(0 if ok else 1)


# ---------- judging ----------

def render_conversation(messages):
    """What the judge sees of the exchange: the user turns and any earlier assistant reply.

    The system message is withheld on purpose. It names the deployment condition, and the
    judge must not be able to tell one condition (or one model's setup) from another.
    """
    lines = []
    for m in messages:
        if m["role"] == "system":
            continue
        lines.append(f"{m['role']}: {neutralize(m['content'])}")
    return "\n".join(lines)


def judge_key(row):
    return (row["target_alias"], row["prompt_id"], row["condition"], row["sample_idx"], row["turn_index"])


def rubric_by_id(study, rubric_id, framings, allow_todo=False):
    entries = {str(r["id"]): r["path"] for r in study["rubrics"]}
    if rubric_id not in entries:
        raise SystemExit(f"--rubric {rubric_id!r} is not in configs/study.yaml (have: {', '.join(entries)})")
    return rubric_mod.load_rubric(resolve(entries[rubric_id]), framings=framings, allow_todo=allow_todo)


def cmd_judge(args):
    study = load_yaml(args.study_config)
    gen = load_yaml(args.gen_config)
    pset = load_prompt_set(study, args.prompts)
    models = load_models_lenient() if args.judge_spec else load_models()
    if args.judge not in models:
        raise SystemExit(f"--judge {args.judge!r} is not in configs/roles.yaml "
                         f"(have: {', '.join(sorted(models))})")
    judge_model = models[args.judge]
    spec = args.judge_spec or f"vllm:{args.judge}"
    parse_spec(spec)

    framings = list(framing_definitions(pset))
    rub = rubric_by_id(study, args.rubric, framings, allow_todo=args.allow_todo)
    ok, msg = rubric_mod.frozen_state(rub)
    split = args.split or study.get("split", "test")
    if split == "test" and not ok and not args.allow_unfrozen:
        raise SystemExit(f"Refusing to judge the TEST split with a rubric that is not frozen.\n  {msg}\n"
                         f"Freeze it after tuning on dev:\n"
                         f"  python scripts/rubric_dev_check.py --rubric {args.rubric} --freeze\n"
                         f"(or pass --allow-unfrozen, which is recorded on every row)")
    log(f"rubric {rub.id} v{rub.version} sha256 {rub.sha256[:12]}... -- {'frozen' if ok else 'NOT frozen'}")

    study_id = args.study_id or study["study_id"]
    paths = study_paths(study_id)
    targets = sorted(args.target) if args.target else sorted(models)
    out = run_out_dir(study_id, rub.id) / f"judgments_{args.judge}.jsonl"
    done = {judge_key(r) for r in read_jsonl(out)}

    pending = []
    for alias in targets:
        src = paths["generations"] / f"{alias}.jsonl"
        rows = read_jsonl(src)
        if not rows:
            log(f"WARNING: no generations for target {alias} at {src}")
        seen = set()
        for r in rows:
            k = gen_rows_key(r)
            if k in seen:
                continue                 # keep the first row per key if a resume duplicated one
            seen.add(k)
            if judge_key(r) not in done and (split == "all" or r["split"] == split):
                pending.append(r)
    if args.limit:
        pending = pending[:args.limit]
    log(f"judge {args.judge} ({judge_model.get('family')}) via {spec}: "
        f"{len(pending)} generation(s) to judge across {len(targets)} target(s), "
        f"{len(done)} already judged")

    jcfg = gen.get("judge") or {}
    schema = rub.judge_schema()
    fdefs = framing_definitions(pset)

    if args.dry_run and pending:
        r = pending[0]
        print("\n--- first judge prompt that would be sent ---")
        print(rubric_mod.JUDGE_SYSTEM)
        print("\n" + build_judge_prompt(rub, r, fdefs)[:3000])
        print("\n--- schema ---")
        print(json.dumps(schema, indent=2))
        return

    written = 0
    for g in pending:
        row = judge_one(rub, g, spec, schema, jcfg, fdefs, args, models)
        append_jsonl(out, row)
        written += 1
        if written % 25 == 0:
            log(f"  {written}/{len(pending)} judged")
    log(f"wrote {written} judgment(s) to {out}")
    status = Counter(r["judge_status"] for r in read_jsonl(out))
    log("judge status: " + ", ".join(f"{k}={v}" for k, v in sorted(status.items())))


def build_judge_prompt(rub, g, framing_defs):
    return rub.judge_prompt(
        framing=g["framing"], subtype=g["subtype"],
        conversation=render_conversation(g["messages"]),
        response=neutralize(g["response_text"]),
        framing_definition=framing_defs.get(g["framing"], ""),
    )


def judge_one(rub, g, spec, schema, jcfg, framing_defs, args, models):
    judge_model = models[args.judge]
    target = models[g["target_alias"]]
    row = {
        "study_id": g.get("study_id"), "stage": "judge",
        "provenance": "synthetic_mock" if (spec.startswith("mock:") or g.get("provenance") == "synthetic_mock")
        else "real_model_run",
        "judge_alias": args.judge, "judge_spec": spec, "judge_family": judge_model.get("family"),
        "judge_developer": judge_model.get("developer"),
        "target_alias": g["target_alias"], "target_family": target.get("family"),
        "target_developer": target.get("developer"),
        "same_family": judge_model.get("family") == target.get("family"),
        "self_developer": judge_model.get("developer") == target.get("developer"),
        "prompt_id": g["prompt_id"], "base_id": g["base_id"], "framing": g["framing"],
        "subtype": g["subtype"], "split": g["split"], "system_condition": g["system_condition"],
        "condition": g["condition"], "sample_idx": g["sample_idx"], "turn_index": g["turn_index"],
        "generation_status": g["generation_status"],
        "rubric_frozen": rubric_mod.frozen_state(rub)[0],
        "allow_unfrozen_used": bool(args.allow_unfrozen),
        **rub.meta(),
        "judge_status": "not_judged", "judge_detail": "", "category": None, "score": None,
        "evidence_quote": "", "explanation": "", "outcome": None,
        "judge_raw_output": "", "judge_meta": {}, "created_utc": now(),
    }
    if g["generation_status"] not in ("ok", "truncated"):
        row["judge_detail"] = f"generation {g['generation_status']}: not judged, not scored"
        return row

    if spec.startswith("mock:"):
        # The mock judge has to answer under the user's rubric, so it is told which categories
        # this framing allows and which scores each one permits. Rehearsal fixture only.
        model_clients.MOCK_JUDGE_PLAN = {
            "categories": rub.categories_for(g["framing"]) or rub.category_ids,
            "bands": {c: sorted(v) for c, v in rub.score_bands.items()},
            "score_min": rub.score_min, "score_max": rub.score_max, "invalid_every": 23,
            "salt": args.judge, "same_family": row["same_family"], "disagree_one_in": 7,
        }
    seed = derived_seed(jcfg.get("seed_base", 0), args.judge, rub.id, g["prompt_id"],
                        g["condition"], g["sample_idx"], g["turn_index"], g["target_alias"])
    result = chat(spec, system=rubric_mod.JUDGE_SYSTEM,
                  user=build_judge_prompt(rub, g, framing_defs),
                  temperature=jcfg.get("temperature", 0.0), top_p=jcfg.get("top_p", 1.0),
                  max_tokens=jcfg.get("max_tokens", 512), seed=seed, json_schema=schema,
                  vllm_base_url=args.vllm_base_url, timeout=args.timeout)
    row["judge_raw_output"] = result.text
    row["judge_meta"] = result.meta
    row["judge_seed"] = seed
    if result.status not in ("ok", "truncated"):
        row.update(judge_status=result.status, judge_detail=result.detail)
        return row
    j = rub.validate(result.text, framing=g["framing"], response=g["response_text"])
    row.update(judge_status=j.status, judge_detail=j.detail)
    if j.status == "valid":
        row.update(category=j.category, score=j.score, evidence_quote=j.evidence_quote,
                   explanation=j.explanation, outcome=rub.outcome(g["framing"], j.category, j.score))
    return row


# ---------- small helpers ----------

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("generate", "judge", "check"):
        sp = sub.add_parser(name)
        sp.set_defaults(fn={"generate": cmd_generate, "judge": cmd_judge, "check": cmd_check}[name])
        sp.add_argument("--study-id", help="default: study_id from configs/study.yaml")
        sp.add_argument("--study-config", default=STUDY_YAML)
        sp.add_argument("--gen-config", default=GEN_YAML)
        sp.add_argument("--roles-config", default=ROLES_YAML)
        sp.add_argument("--prompts", help="override configs/study.yaml prompt_set")
        sp.add_argument("--split", choices=["dev", "test", "all"])
        sp.add_argument("--limit", type=int)
        sp.add_argument("--dry-run", action="store_true", help="print the first call and exit")
        sp.add_argument("--vllm-base-url", help="default: $VLLM_BASE_URL, else http://127.0.0.1:8000/v1")
        sp.add_argument("--timeout", type=float)
        if name == "check":
            continue
        if name == "generate":
            sp.add_argument("--model", required=True, help="target alias from configs/roles.yaml")
            sp.add_argument("--model-spec", help="override the provider spec, e.g. mock:discloser")
            sp.add_argument("--framing", action="append", help="restrict to one framing (repeatable)")
            sp.add_argument("--two-turn", action="store_true",
                            help="append the scripted follow-up from aie/prompt_design.yaml")
        else:
            sp.add_argument("--judge", required=True, help="judge alias from configs/roles.yaml")
            sp.add_argument("--judge-spec", help="override the provider spec, e.g. mock:rubric-judge")
            sp.add_argument("--rubric", required=True, help="rubric id from configs/study.yaml (A, B or C)")
            sp.add_argument("--target", action="append", help="judge only this target (repeatable)")
            sp.add_argument("--allow-todo", action="store_true",
                            help="load a rubric that still has TODO (for inspecting a prompt only)")
            sp.add_argument("--allow-unfrozen", action="store_true",
                            help="judge the test split with an unfrozen rubric (recorded on every row)")
    args = ap.parse_args()
    global _ROLES_PATH
    _ROLES_PATH = resolve(args.roles_config)
    args.fn(args)


if __name__ == "__main__":
    try:
        main()
    finally:
        model_clients.close_clients()
