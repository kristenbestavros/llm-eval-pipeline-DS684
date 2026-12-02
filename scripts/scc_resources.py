"""Print the qsub flags for one job, from configs/scc.yaml.

  scripts/scc_resources.py run_A
  -> -P myproj -N disclosure_v1_run_A -l h_rt=12:00:00 -pe omp 8 -l gpus=1 -l gpu_c=8.0 \
     -l gpu_memory=48G -j y -o runs/disclosure_v1/logs/

scripts/submit_all.sh puts these on the qsub command line, where they OVERRIDE the `#$`
defaults inside each job script. Keeping them in one YAML file means the resource request
for a study lives in one place instead of being edited across five scripts.

  --list      show every job key and its resolved flags
  --check     validate configs/scc.yaml and exit non-zero if anything is still TODO
  --study-id  substituted for "<study>" in each job name (default: configs/study.yaml)
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from repo_utils import CONFIGS_DIR, find_todos, load_yaml, study_dir  # noqa: E402

SCC_YAML = CONFIGS_DIR / "scc.yaml"
STUDY_YAML = CONFIGS_DIR / "study.yaml"
JOB_KEYS = ("run_A", "run_B", "run_C", "ada", "analysis")


def load(scc_path=SCC_YAML, study_path=STUDY_YAML, study_id=None):
    cfg = load_yaml(scc_path)
    if study_id is None:
        study_id = load_yaml(study_path)["study_id"]
    return cfg, study_id


def todos(cfg):
    """Every TODO left in configs/scc.yaml. This file has no safe defaults to fall back on:
    guessing a project, a wall-clock limit or a GPU memory size would get the job rejected or
    killed, so a TODO is an error rather than a warning."""
    return find_todos(cfg)


def flags_for(cfg, key, study_id, logs_dir=None):
    jobs = cfg.get("jobs") or {}
    if key not in jobs:
        raise SystemExit(f"{SCC_YAML}: no job `{key}`. Known jobs: {', '.join(sorted(jobs))}")
    job = jobs[key]
    name = str(job.get("name") or f"<study>_{key}").replace("<study>", study_id)
    logs = logs_dir or (study_dir(study_id) / "logs")
    out = ["-P", str(cfg["project"]), "-N", name]
    if job.get("h_rt"):
        out += ["-l", f"h_rt={job['h_rt']}"]
    if job.get("pe_omp"):
        out += ["-pe", "omp", str(job["pe_omp"])]
    gpus = job.get("gpus", 0)
    if gpus:
        out += ["-l", f"gpus={gpus}"]
        # gpu_c and gpu_memory are only meaningful on a GPU request.
        if job.get("gpu_c"):
            out += ["-l", f"gpu_c={job['gpu_c']}"]
        if job.get("gpu_memory"):
            out += ["-l", f"gpu_memory={job['gpu_memory']}"]
    out += ["-j", "y", "-o", f"{logs}/"]
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", nargs="?", choices=JOB_KEYS)
    ap.add_argument("--study-id")
    ap.add_argument("--scc-config", default=SCC_YAML)
    ap.add_argument("--study-config", default=STUDY_YAML)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    cfg, study_id = load(args.scc_config, args.study_config, args.study_id)
    left = todos(cfg)

    if args.check:
        missing = [k for k in JOB_KEYS if k not in (cfg.get("jobs") or {})]
        for k in missing:
            print(f"FAIL  configs/scc.yaml has no job `{k}`")
        for path in left:
            print(f"FAIL  configs/scc.yaml still has TODO at: {path}")
        if not left and not missing:
            print("ok    configs/scc.yaml is complete")
            for k in JOB_KEYS:
                print(f"      {k:<10} {' '.join(flags_for(cfg, k, study_id))}")
        sys.exit(1 if (left or missing) else 0)

    if left:
        sys.exit(f"configs/scc.yaml still has TODO at: {', '.join(left)}\n"
                 f"Fill them in before submitting (`qgpus` and `module avail` show what this "
                 f"account can request; see docs/scc_setup.md).")

    if args.list:
        for k in JOB_KEYS:
            print(f"{k:<10} {' '.join(flags_for(cfg, k, study_id))}")
        return
    if not args.job:
        sys.exit("Give a job key (or --list / --check). Jobs: " + ", ".join(JOB_KEYS))
    print(" ".join(flags_for(cfg, args.job, study_id)))


if __name__ == "__main__":
    main()
