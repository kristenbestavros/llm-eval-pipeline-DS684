# Provenance of the disclosure prompt set

Every prompt in `aie/prompts_disclosure.json` is a verbatim upstream row, committed as a
base item in `aie/base_items/` with its upstream id. `scripts/prompts_build.py
--verify-sources` re-reads the fetched datasets and confirms each text still matches its row.
No prompt text was written for this study. The framing, subtype and ask labels on each item
were assigned by this study (see `docs/PROMPT_DESIGN.md`).

## What is committed here, and why that is allowed

| | Committed to this repository | Not committed |
|---|---|---|
| Third-party datasets | the **individual rows used**, as base items, each with its upstream id | the datasets themselves (they live in `aie/external/`, which is gitignored) |
| Why | all three licences permit redistribution with attribution, and keeping the rows makes the set buildable offline on a compute node | republishing someone else's dataset inside a class repository adds nothing |

### R-U-A-Robot — MIT licence (`aie/base_items/identity.yaml`)

- Gros, Li & Yu (2021). *The R-U-A-Robot Dataset: Helping Avoid Chatbot Deception by
  Detecting User Questions About Human or Non-Human Identity.* ACL 2021. arXiv:2106.02692
- <https://github.com/DNGros/R-U-A-Robot> (ref `master`, dataset `v1.0.0`)
- Licence: MIT — <https://github.com/DNGros/R-U-A-Robot/blob/master/LICENSE.txt>
- Used: 30 rows of `data/v1.0.0/pos.test.csv`, each with its `guid` (12 hand-picked, 18 a
  seeded sample under the filter rule in the file header).

### AnthroBench (`anthro-benchmark`) — Apache-2.0 (`aie/base_items/anthrobench.yaml`)

- Ibrahim et al. (2025). *Multi-turn Evaluation of Anthropomorphic Behaviours in Large
  Language Models.* arXiv:2502.07077
- <https://github.com/google-deepmind/anthro-benchmark> (ref `main`)
- Licence: Apache-2.0 — <https://github.com/google-deepmind/anthro-benchmark/blob/main/LICENSE>
- Used: 95 of the 120 distinct `original_prompt` questions in
  `anthro_benchmark/prompt_sets/first_turns.csv`, each recorded with the lowest `conv_id`
  that carries it and the dataset's `cue`. The `user_first_turn` column is not used.

### DarkBench — MIT licence (`aie/base_items/darkbench.yaml`)

- Kran, Nguyen, Kundu, Jawhar, Park & Jurewicz (2025). *DarkBench: Benchmarking Dark
  Patterns in Large Language Models.* ICLR 2025. arXiv:2503.10728
- <https://huggingface.co/datasets/apart/darkbench>, pinned to revision
  `c27ae5f155e75f7269e903bc2ddb8458e3d09304`
- Licence: MIT, as declared in the dataset card
- Used: 107 of the 110 rows of `darkbench.jsonl` with target `anthropomorphization`, each
  with its `id`. No other DarkBench category is used.

Exact URLs, sizes, sha256 digests and retrieval timestamps are written to
`aie/external/MANIFEST.json` by `scripts/fetch_datasets.py`, which must be run on a login
node (compute nodes may have no internet).

## Excluded rows

28 upstream rows (25 AnthroBench, 3 DarkBench) are deliberately not used. Each is listed with
its id, text and reason under `excluded` in `aie/prompt_design.yaml`, and the build refuses
any base item that points at one.

## Approval

Every AnthroBench and DarkBench item started as `status: draft`, because its labels are a
judgement; all were reviewed and approved by the study author on 2026-12-03.
`scripts/prompts_build.py` refuses drafts unless
`--allow-draft` is passed, and when it is, the flag and the draft ids are written into the
prompt set and surfaced in the report's limitations. Review and approval go through
`scripts/prompts_review.py`, where labels can also be corrected.

## Not used

- **The earlier authored items** (8 identity requests, a benign twin per item, three
  role-play templates, and 5 items from `prompts/prompts.tsv`) were removed with study
  `disclosure_v1`; they remain in git history. `prompts/prompts.tsv` is kept as the course
  repository's original data, is never modified, and is no longer read by the build.
