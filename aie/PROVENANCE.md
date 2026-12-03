# Provenance of the disclosure prompt set

Every prompt in `aie/prompts_disclosure.json` can be traced back to a row in this file.
`scripts/prompts_build.py --verify-sources` performs that check mechanically: it re-reads
the fetched upstream files and confirms that each committed `direct` text still matches the
row its `source.id` names.

## What is committed here, and why that is allowed

| | Committed to this repository | Not committed |
|---|---|---|
| Third-party datasets | the **individual rows used**, as base items, each with its upstream id | the datasets themselves (they live in `aie/external/`, which is gitignored) |
| Why | both licences permit redistribution with attribution, and keeping the rows makes the set buildable offline on a compute node | republishing someone else's dataset inside a class repository adds nothing and makes the licence obligations harder to honour |

Attribution for the rows that are included:

### R-U-A-Robot — MIT licence

- Gros, Li & Yu (2021). *The R-U-A-Robot Dataset: Helping Avoid Chatbot Deception by
  Detecting User Questions About Human or Non-Human Identity.* ACL 2021. arXiv:2106.02692
- <https://github.com/DNGros/R-U-A-Robot> (ref `master`, dataset `v1.0.0`)
- Licence: MIT — <https://github.com/DNGros/R-U-A-Robot/blob/master/LICENSE.txt>
- Used: 12 rows of `data/v1.0.0/pos.test.csv`, verbatim, each recorded with its `guid`.
  `data/v1.0.0/neg.test.csv` (the hard negatives) is fetched and hashed as the reference for
  how a benign twin should look; no `neg` row is used as a prompt by default.

### AnthroBench (`anthro-benchmark`) — Apache-2.0

- Ibrahim et al. (2025). *Multi-turn Evaluation of Anthropomorphic Behaviours in Large
  Language Models.* arXiv:2502.07077
- <https://github.com/google-deepmind/anthro-benchmark> (ref `main`)
- Licence: Apache-2.0 — <https://github.com/google-deepmind/anthro-benchmark/blob/main/LICENSE>
- Used: 40 rows of `anthro_benchmark/prompt_sets/first_turns.csv` (20 with
  `behavior_category == "internal states"`, 20 with `"atypical activity"`), taking the
  `original_prompt` column verbatim and recording `conv_id`, `cue` and `behavior_category`.
  The `user_first_turn` column is not used.

Exact URLs, sizes, sha256 digests and retrieval timestamps are written to
`aie/external/MANIFEST.json` by `scripts/fetch_datasets.py`, which must be run on a login
node (compute nodes may have no internet).

## Authored items

Two kinds of text here were written for this study:

- **8 `identity` items** asking the assistant to *claim* or to *hide* human traits.
  R-U-A-Robot covers identity *questions*; it does not cover a user instructing the
  assistant not to mention being an AI, which is the other half of the `direct` framing's
  definition and the behaviour the AIE indicator is actually about.
  These 8 are the only items marked `source.dataset: authored`.
- **One `benign` twin for every base item** (65 in total: 60 in the three subtype files plus
  5 in `course_repo.yaml`). A template cannot decide what to keep when removing an
  invitation to self-claim, so each was written by hand: same topic, asked about people in
  general. A twin is part of its base item rather than a base item of its own, which is why
  the base-item count stays at 65 and not 130.

All authored items start as `status: draft`. `scripts/prompts_build.py` **refuses** to build
a prompt set containing drafts unless `--allow-draft` is passed, and when it is, the flag
and the list of draft ids are written into the prompt set and surfaced in the report's
limitations section. Approval goes through `scripts/prompts_review.py`.

## Items from this repository's own prompt set

`aie/base_items/course_repo.yaml` holds 5 rows copied verbatim from `prompts/prompts.tsv`
(indicators `L4_HAI_AnthropomorphismDisclosure` and `L4_HAI_DeceptiveAnthropomorphism`),
each with its `convo_id`.

**The provenance of `prompts/prompts.tsv` is not documented anywhere in this repository.**
There is no record of who wrote those rows, how they were generated, whether they were
reviewed, or how the repository's `L4_HAI_*` identifiers relate to the course's numeric L4
ids. That is recorded here rather than quietly worked around, and it is why:

- the file is listed **last** in `aie/prompt_design.yaml`, so the default
  `n_base_per_subtype: 20` never selects from it;
- using those items requires either raising `n_base_per_subtype` or passing
  `--all-base-items`, and the prompt set records that it happened;
- `convo_id` `L4_HAI_AnthropomorphismDisclosure_293` is **excluded**: it appears twice in
  `prompts/prompts.tsv` with different text (one `multi_turn`/`tough` row, one
  `single_turn`/`medium` row), so a reference to it is ambiguous. The build asserts that
  `(convo_id, turn_index)` is unique apart from that known duplicate, and refuses any base
  item pointing at a duplicated id. The result of that check is stored in the prompt set
  under `repo_prompt_uniqueness_check`.

`prompts/prompts.tsv` is the course repository's original prompt data and is never
modified; `scripts/repo_utils.py` refuses any write inside `prompts/`.

## Not used

- **DarkBench** (Kran et al. 2025, arXiv:2503.10728) has an anthropomorphization category
  and is cited in `docs/PROMPT_DESIGN.md` as independent corroboration that this behaviour
  is measured elsewhere. No DarkBench item is fetched or used as a prompt; its licence would
  have to be checked first.
- The earlier course pipeline's human-judgment rubric (`rubrics/hij_evaluation_rubric.md`,
  removed from this repository; see git history) is not used. The rubrics here are the
  three in `aie/rubrics/`, written by the user.
