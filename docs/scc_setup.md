# Running this study on the BU SCC

The SCC is a shared Linux cluster running Sun Grid Engine. Two rules shape everything here:

1. **Never run model inference on a login node.** Login nodes are shared by everyone; a
   process that loads an 8B model there will be killed and will annoy a lot of people. All
   inference happens inside a job submitted with `qsub`.
2. **Compute nodes may have no internet.** Everything downloadable — model weights,
   datasets, document snapshots, Python packages — is fetched on a login node by
   `scripts/00_setup.sh`, and jobs then run with `HF_HUB_OFFLINE=1` so a run cannot quietly
   depend on the network.

---

## Environment modules — detected for you

`scripts/00_setup.sh` fills this in; there is normally nothing to do here.

**Why a module is needed at all.** On the SCC the python available without loading a module
is 2.7.5, which BU's docs describe as "intended for system usage only", and a virtualenv is
permanently bound to the interpreter that created it. A batch job also starts with none of
your login shell's environment — SGE does not export it unless you pass `qsub -V`, which
this repository deliberately does not — so the module has to be loaded inside the job. All
five job scripts therefore start with `#!/bin/bash -l`, which BU documents as required for
`module` to work in a script.

**What is detected.** On a login node, `scripts/00_setup.sh` runs `module -t avail python3`,
picks the newest `python3/3.x` in the range vLLM publishes wheels for (3.9–3.12 at the time
of writing; the bounds are `PY_MIN_MINOR`/`PY_MAX_MINOR` at the top of the script), and
writes it to the `modules:` list in `configs/scc.yaml`:

```yaml
modules:
  - python3/3.12.4
```

It then loads that module before building the virtualenv, so the environment is bound to the
same interpreter the jobs will use. `jobs/common.sh` reads the same list and loads it in
every job. A `module load` that fails is a hard FAIL in setup and fatal in a job: carrying on
would quietly build or activate against the system python and fail much later somewhere that
does not name the cause.

```bash
bash scripts/00_setup.sh --detect-modules     # re-detect after an SCC upgrade
```

Detection only runs when the list is empty or still `TODO`, or when `--detect-modules` is
passed, so a value you set by hand is never overwritten. Add further entries if your site
needs them (`gcc/<version>` for example); a trailing `#` comment on an entry is fine.

**No cuda module is needed.** `requirements-study.txt` installs `vllm` from PyPI, and that
wheel depends on the `nvidia-*-cu12` packages and links its own `libcudart.so.12`, so only
the compute node's NVIDIA driver matters. Load a cuda module only if you build vLLM or
flash-attn from source — a mismatched system CUDA on `LD_LIBRARY_PATH` is more likely to
break the bundled one than to help.

---

## Filling in `configs/scc.yaml`

| Field | How to find it |
|---|---|
| `project` | `groups`, or the SCC web portal. Used as `qsub -P`. |
| `modules` | **Written by `scripts/00_setup.sh`** from `module avail` (see above). Only edit it to add something your site needs. |
| `env_dir` | A path in **project** space, e.g. `/projectnb/<project>/<user>/llm-disclosure/env`. Home quota is a few GB; the environment plus the vLLM wheel is larger than that. |
| `hf_home` | Also project space, e.g. `/projectnb/<project>/<user>/hf_home`. Three 8B models are tens of GB. |
| `h_rt` | Wall-clock limit per job. The job is killed at this limit, so include model loading (several minutes per model, three models per job). Shorter requests are scheduled sooner; 12 hours is a common ceiling for a single non-buyin GPU job. |
| `pe_omp` | CPU cores. vLLM needs a few for the server and tokenizer; 4–8 is ample. |
| `gpus` | Set to the **largest** `gpus` in `configs/roles.yaml`: a job loads the three models one at a time, so it needs to fit the biggest one, not all three. |
| `gpu_c` | Minimum GPU compute capability. vLLM needs 7.0+; bfloat16 and FlashAttention want 8.0+. `qgpus` lists what is available. |
| `gpu_memory` | Minimum GPU memory, e.g. `48G`. Roughly 2 GB per billion parameters for bfloat16, plus the KV cache. |

`scripts/scc_resources.py --check` validates the file and prints the resolved `qsub` flags
for every job. `scripts/submit_all.sh` refuses to submit while any `TODO` is left.

---

## The sequence

```bash
# ---- once, on a LOGIN node ----
git clone <this repo> && cd llm_safety_evaluation_pipeline

#  1. fill in configs/roles.yaml  (hf_id, gpus, gpu_memory_gb, max_model_len per model)
#  2. fill in configs/scc.yaml    (project, env_dir, hf_home, and each job's resources;
#                                  `modules:` is detected and written for you)
#  3. export HF_TOKEN=...         only if a model repository is gated.
#                                 Never put it in a file: this repository is public.

bash scripts/00_setup.sh
#   detects the python3 module and writes it to configs/scc.yaml, then loads it
#   creates env_dir, installs requirements-study.txt, writes requirements.lock
#   verifies access to each gated repo, resolves HF commit SHAs -> configs/resolved_revisions.json
#   downloads the weights (after checking the size against free space)
#   downloads R-U-A-Robot and AnthroBench, and the ADA document snapshots
#   validates every config and all four rubrics, and lists every remaining TODO
#   runs the offline unit tests
#   writes runs/env_report.txt and .setup_ok

bash scripts/00_setup.sh --smoke
#   additionally submits one short GPU job that loads the smallest model, makes a plain call,
#   a multi-turn call and a JSON-schema call, and reports whether the compute node has
#   internet. Polls until it finishes and prints PASS/FAIL with the log path.

# ---- write the rubrics (this is yours to do; see aie/rubrics/rubric.TEMPLATE.yaml) ----
python scripts/aie_run.py generate --model llama --split dev --study-id dev_tuning   # inside a job
python scripts/rubric_dev_check.py --rubric A        # all three judges, side by side, DEV only
python scripts/rubric_dev_check.py --rubric A --freeze
#   ... and for B and C. Test-split runs refuse to use an unfrozen rubric.

# ---- approve the prompts ----
python scripts/prompts_review.py --export runs/prompt_review.csv
python scripts/prompts_review.py --import runs/prompt_review.csv
python scripts/prompts_build.py                      # refuses to build with drafts left

# ---- run the study ----
scripts/submit_all.sh --dry-run        # see the five qsub commands first
scripts/submit_all.sh
scripts/status.sh                      # markers, row counts, failures
```

## Job layout

| Job | GPU | What it does | Depends on |
|---|---|---|---|
| `job1_run_A.qsub` | yes | generation for all three targets, then judging under rubric A | — |
| `job2_run_B.qsub` | yes | judging under rubric B | job1 |
| `job3_run_C.qsub` | yes | judging under rubric C | job1 |
| `job4_ada.qsub` | yes | ADA stages 1 and 2, recall audit, checklist scoring | — |
| `job5_analysis.qsub` | **no** | the report | jobs 1–4 |

Each job holds **one** GPU and loads the three models one after another, with
`with_model` in `jobs/common.sh` starting a `vllm serve` on a free port, waiting for
`/v1/models`, running the stage, and always killing the server afterwards (including when
the queue sends `SIGTERM` at the wall-clock limit — a leaked server would hold the GPU).

### A held job also starts when the job it waited on failed

`-hold_jid` releases a job when the job it waited on **ends**, successfully or not. So jobs 2
and 3 do not assume job 1 worked: each one checks for
`runs/<study>/status/generation.done` and exits non-zero with an explanation if it is
missing, rather than judging a half-finished set of generations. `scripts/status.sh` shows
which markers exist.

## Resuming

Every stage is append-only and skips keys it already has, so the fix for a job killed at its
wall-clock limit is to resubmit it:

```bash
qsub $(scripts/scc_resources.py run_A) -v STUDY_ID=<study> jobs/job1_run_A.qsub
```

Generation re-runs only the samples that are missing; judging re-judges only the
(generation, judge) pairs that have no row yet.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| job dies immediately, log mentions `module` | the `modules:` list in `configs/scc.yaml` is wrong or still TODO. Re-run `bash scripts/00_setup.sh --detect-modules` on a login node. |
| `no Python environment at ...` | `scripts/00_setup.sh` has not run, or `env_dir` differs from the one it used |
| vLLM never becomes ready | not enough GPU memory for `max_model_len`; lower it, or raise `gpu_memory`. The server's own log is at `runs/<study>/logs/vllm_<alias>_*.log`. |
| `OSError ... offline mode` | something was not downloaded on the login node. Re-run `scripts/00_setup.sh`. |
| many `invalid_output` judgments | this vLLM build accepted none of the JSON-schema options, so output is prompt-only JSON. `generation_meta.structured_output` on each row says which mode was used. |
| job queued for a long time | the request is too large. `qstat -j <id>` explains; try a shorter `h_rt` or a smaller `gpu_c`. |
