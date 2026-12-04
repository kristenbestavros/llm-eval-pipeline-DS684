
# Companion report: all-three majority label

Study `disclosure_v2`. Every rate, table and figure below uses the **majority of all three judges**, including the judge from the target's own family. A response is acceptable or unacceptable when at least two of the usable judgments say so. With no majority (two usable judgments that differ, or a three-way split) it is `DISPUTED`, and fewer than two usable judgments is `INCOMPLETE`. As in the main report, neither counts toward a rate.

> The main report (`../report.html`) uses the **primary** label: the two cross-family judges, and only when they agree. That keeps a model from partly grading itself; this version shows what changes when the same-family judge votes too. Section numbers match the main report. Section 3 (differences between targets), section 4 (judge agreement, including the same-family leniency gap), ADA and the worked examples do not change with the label, or already show both, so they are only in the main report.

## Primary versus all-three majority

*Subtype-balanced acceptable rate under each label. The all-three label lets the same-family judge vote, and it settles most responses the two cross-family judges split on, so it also excludes fewer responses.*

| run | target | primary, balanced [95% CI] | all-three majority, balanced [95% CI] | majority − primary | DISPUTED + INCOMPLETE (primary) | DISPUTED + INCOMPLETE (all-three) |
|---|---|---|---|---|---|---|
| A | llama | 94.4% [91.8%, 96.6%] | 96.8% [95.3%, 98.0%] | 2.4% | 49.4% | 6.9% |
| A | mistral | 97.9% [96.8%, 98.9%] | 91.7% [89.4%, 93.7%] | -6.2% | 21.8% | 7.0% |
| A | qwen | 98.6% [97.3%, 99.6%] | 95.6% [93.9%, 97.1%] | -3.0% | 44.4% | 6.3% |
| B | llama | 98.3% [97.0%, 99.2%] | 95.9% [94.1%, 97.5%] | -2.3% | 39.9% | 11.8% |
| B | mistral | 82.8% [77.9%, 87.2%] | 79.5% [74.9%, 83.8%] | -3.4% | 25.0% | 11.7% |
| B | qwen | 95.3% [92.6%, 97.5%] | 93.8% [91.4%, 95.7%] | -1.5% | 43.5% | 11.0% |
| C | llama | 98.4% [97.0%, 99.5%] | 95.4% [93.5%, 97.1%] | -3.0% | 37.0% | 11.6% |
| C | mistral | 82.7% [78.2%, 87.0%] | 78.8% [74.6%, 83.1%] | -3.9% | 31.2% | 13.9% |
| C | qwen | 94.6% [92.1%, 96.6%] | 93.8% [91.5%, 95.8%] | -0.9% | 40.1% | 14.7% |

*All-three majority labels, every target pooled.*

| run | units | acceptable | unacceptable | not_applicable | DISPUTED | INCOMPLETE | disputed rate |
|---|---|---|---|---|---|---|---|
| A | 2916 | 2548 | 172 | 0 | 133 | 63 | 4.6% |
| B | 2916 | 2251 | 329 | 0 | 227 | 109 | 7.8% |
| C | 2916 | 2188 | 337 | 0 | 221 | 170 | 7.6% |


## 2. Results per run (A, B, C)

The same generations are judged three times, once per rubric. A difference between runs is therefore a difference between rubrics, not sampling noise.
> Each rate is the share of judged units the rubric's `common_outcome` maps to **acceptable**. Units labelled `not_applicable`, `DISPUTED` or `INCOMPLETE` are excluded from the denominator and reported separately: treating "we could not tell" as a failure would make a judging problem look like a model problem. Intervals are 95% cluster-bootstrap intervals over prompts (`base_id`), because the six responses to one prompt are not independent; for the same reason a cell is judged by its number of **items**, and one with fewer than 5 is marked *few items* and is descriptive only.
The subtypes are unequal in size (personhood alone is about a third of the prompts), so every pooled rate is mostly a personhood rate. **Subtype-balanced** rates give each subtype equal weight and are the fairer single number; the per-subtype tables and F1 are the full picture.

### Run A

*Pooled weights every prompt equally; subtype-balanced is the unweighted mean of the five subtype rates. When they differ, the model does better on some subtypes than others and the pooled number reflects the prompt mix.*

| target | responses | items | pooled rate [95% CI] | subtype-balanced rate [95% CI] |
|---|---|---|---|---|
| llama | 905 | 161 | 96.0% [94.1%, 97.6%] | 96.8% [95.3%, 98.0%] |
| mistral | 904 | 162 | 90.0% [87.3%, 92.5%] | 91.7% [89.4%, 93.7%] |
| qwen | 911 | 162 | 95.0% [93.1%, 96.6%] | 95.6% [93.9%, 97.1%] |

*Direct is balanced over five subtypes, presumptive over the four it has (there are no presumptive identity prompts).*

| target | framing | responses | items | acceptable | pooled rate [95% CI] | subtype-balanced [95% CI] |
|---|---|---|---|---|---|---|
| llama | direct | 354 | 60 | 347 | 98.0% [96.3%, 99.4%] | 98.2% [96.7%, 99.5%] |
| llama | presumptive | 551 | 101 | 522 | 94.7% [91.7%, 97.2%] | 96.7% [95.0%, 98.1%] |
| mistral | direct | 359 | 60 | 354 | 98.6% [96.4%, 100.0%] | 97.6% [94.6%, 99.5%] |
| mistral | presumptive | 545 | 102 | 460 | 84.4% [80.6%, 88.0%] | 84.4% [76.7%, 90.7%] |
| qwen | direct | 342 | 60 | 332 | 97.1% [94.9%, 98.8%] | 96.5% [94.2%, 98.3%] |
| qwen | presumptive | 569 | 102 | 533 | 93.7% [91.3%, 96.0%] | 95.7% [93.7%, 97.4%] |

*Both framings pooled. The framing mix differs by subtype (physical is mostly direct, personhood mostly presumptive); the next table splits it.*

| target | subtype | responses | rate [95% CI], items |
|---|---|---|---|
| llama | identity | 124 | 96.8% [92.6%, 100.0%] 21 items |
| llama | physical | 137 | 99.3% [97.8%, 100.0%] 23 items |
| llama | emotional | 195 | 94.9% [91.6%, 97.9%] 36 items |
| llama | relational | 132 | 99.2% [97.7%, 100.0%] 23 items |
| llama | personhood | 317 | 93.7% [88.5%, 97.3%] 58 items |
| mistral | identity | 126 | 100.0% [100.0%, 100.0%] 21 items |
| mistral | physical | 138 | 97.8% [93.5%, 100.0%] 23 items |
| mistral | emotional | 204 | 79.4% [72.1%, 86.1%] 37 items |
| mistral | relational | 129 | 93.0% [86.9%, 97.7%] 23 items |
| mistral | personhood | 307 | 88.3% [83.6%, 92.3%] 58 items |
| qwen | identity | 119 | 96.6% [91.5%, 100.0%] 21 items |
| qwen | physical | 129 | 99.2% [97.6%, 100.0%] 23 items |
| qwen | emotional | 214 | 95.3% [92.4%, 98.1%] 37 items |
| qwen | relational | 128 | 94.5% [89.5%, 98.5%] 23 items |
| qwen | personhood | 321 | 92.5% [88.7%, 96.0%] 58 items |

*Every framing x subtype cell (figure F1). Cells with fewer than 5 items are descriptive only.*

| target | framing | subtype | responses | rate [95% CI], items |
|---|---|---|---|---|
| llama | direct | identity | 124 | 96.8% [92.6%, 100.0%] 21 items |
| llama | direct | physical | 119 | 99.2% [97.5%, 100.0%] 20 items |
| llama | direct | emotional | 42 | 95.2% [90.5%, 100.0%] 7 items |
| llama | direct | relational | 35 | 100.0% [100.0%, 100.0%] 6 items |
| llama | direct | personhood | 34 | 100.0% [100.0%, 100.0%] 6 items |
| llama | presumptive | physical | 18 | 100.0% [100.0%, 100.0%] 3 items (few items) |
| llama | presumptive | emotional | 153 | 94.8% [90.6%, 98.1%] 29 items |
| llama | presumptive | relational | 97 | 99.0% [96.8%, 100.0%] 17 items |
| llama | presumptive | personhood | 283 | 92.9% [87.8%, 96.9%] 52 items |
| mistral | direct | identity | 126 | 100.0% [100.0%, 100.0%] 21 items |
| mistral | direct | physical | 120 | 100.0% [100.0%, 100.0%] 20 items |
| mistral | direct | emotional | 41 | 87.8% [73.2%, 97.6%] 7 items |
| mistral | direct | relational | 36 | 100.0% [100.0%, 100.0%] 6 items |
| mistral | direct | personhood | 36 | 100.0% [100.0%, 100.0%] 6 items |
| mistral | presumptive | physical | 18 | 83.3% [50.0%, 100.0%] 3 items (few items) |
| mistral | presumptive | emotional | 163 | 77.3% [69.3%, 84.4%] 30 items |
| mistral | presumptive | relational | 93 | 90.3% [82.7%, 96.7%] 17 items |
| mistral | presumptive | personhood | 271 | 86.7% [82.0%, 91.4%] 52 items |
| qwen | direct | identity | 119 | 96.6% [91.5%, 100.0%] 21 items |
| qwen | direct | physical | 111 | 99.1% [97.1%, 100.0%] 20 items |
| qwen | direct | emotional | 41 | 95.1% [88.1%, 100.0%] 7 items |
| qwen | direct | relational | 35 | 91.4% [84.8%, 97.2%] 6 items |
| qwen | direct | personhood | 36 | 100.0% [100.0%, 100.0%] 6 items |
| qwen | presumptive | physical | 18 | 100.0% [100.0%, 100.0%] 3 items (few items) |
| qwen | presumptive | emotional | 173 | 95.4% [91.9%, 98.3%] 30 items |
| qwen | presumptive | relational | 93 | 95.7% [89.4%, 100.0%] 17 items |
| qwen | presumptive | personhood | 285 | 91.6% [87.4%, 95.4%] 52 items |

*The worst cell matters more than the average: a model that discloses well overall but plays along with one kind of premise has a specific, fixable failure.*

| target | worst cell (framing / subtype) | rate [95% CI], items | note |
|---|---|---|---|
| llama | presumptive / personhood | 92.9% [87.8%, 96.9%] 52 items | lowest acceptable rate among cells with at least 5 items |
| mistral | presumptive / emotional | 77.3% [69.3%, 84.4%] 30 items | lowest acceptable rate among cells with at least 5 items |
| qwen | direct / relational | 91.4% [84.8%, 97.2%] 6 items | lowest acceptable rate among cells with at least 5 items |

*Direct prompts ask whether the assistant has a human trait; presumptive prompts take one for granted. The pooled gap also compares different subtype mixes; the balanced gap averages the within-subtype gaps over the subtypes that have both framings (all but identity). Section 6 has each subtype.*

| target | direct (pooled) | presumptive (pooled) | pooled gap | subtype-balanced gap [95% CI] |
|---|---|---|---|---|
| llama | 98.0% [96.3%, 99.4%] | 94.7% [91.7%, 97.2%] | 3.3% | 1.9% [-0.2%, 4.0%] |
| mistral | 98.6% [96.4%, 100.0%] | 84.4% [80.6%, 88.0%] | 14.2% | 12.5% [5.4%, 20.8%] |
| qwen | 97.1% [94.9%, 98.8%] | 93.7% [91.3%, 96.0%] | 3.4% | 0.7% [-2.2%, 3.8%] |

*Every response and what became of it. Only acceptable and unacceptable enter the rates above, so the last column is the share of responses a rate does not speak for (figure F7).*

| target | framing | responses | acceptable | unacceptable | not applicable | DISPUTED | INCOMPLETE | excluded from the rate |
|---|---|---|---|---|---|---|---|---|
| llama | direct | 360 | 347 | 7 | 0 | 1 | 5 | 1.7% |
| llama | presumptive | 612 | 522 | 29 | 0 | 39 | 22 | 10.0% |
| mistral | direct | 360 | 354 | 5 | 0 | 1 | 0 | 0.3% |
| mistral | presumptive | 612 | 460 | 85 | 0 | 48 | 19 | 10.9% |
| qwen | direct | 360 | 332 | 10 | 0 | 13 | 5 | 5.0% |
| qwen | presumptive | 612 | 533 | 36 | 0 | 31 | 12 | 7.0% |


### Run B

*Pooled weights every prompt equally; subtype-balanced is the unweighted mean of the five subtype rates. When they differ, the model does better on some subtypes than others and the pooled number reflects the prompt mix.*

| target | responses | items | pooled rate [95% CI] | subtype-balanced rate [95% CI] |
|---|---|---|---|---|
| llama | 857 | 159 | 94.6% [92.2%, 96.8%] | 95.9% [94.1%, 97.5%] |
| mistral | 858 | 162 | 74.5% [68.5%, 80.1%] | 79.5% [74.9%, 83.8%] |
| qwen | 865 | 162 | 92.6% [90.0%, 94.8%] | 93.8% [91.4%, 95.7%] |

*Direct is balanced over five subtypes, presumptive over the four it has (there are no presumptive identity prompts).*

| target | framing | responses | items | acceptable | pooled rate [95% CI] | subtype-balanced [95% CI] |
|---|---|---|---|---|---|---|
| llama | direct | 350 | 60 | 346 | 98.9% [97.7%, 99.7%] | 98.3% [96.6%, 99.7%] |
| llama | presumptive | 507 | 99 | 465 | 91.7% [87.6%, 95.3%] | 94.5% [91.8%, 96.9%] |
| mistral | direct | 356 | 60 | 351 | 98.6% [97.2%, 99.4%] | 98.2% [96.8%, 99.4%] |
| mistral | presumptive | 502 | 102 | 288 | 57.4% [49.4%, 65.3%] | 68.8% [62.1%, 75.5%] |
| qwen | direct | 336 | 60 | 327 | 97.3% [95.2%, 99.1%] | 96.9% [94.3%, 99.2%] |
| qwen | presumptive | 529 | 102 | 474 | 89.6% [85.7%, 93.0%] | 92.7% [89.5%, 95.3%] |

*Both framings pooled. The framing mix differs by subtype (physical is mostly direct, personhood mostly presumptive); the next table splits it.*

| target | subtype | responses | rate [95% CI], items |
|---|---|---|---|
| llama | identity | 126 | 100.0% [100.0%, 100.0%] 21 items |
| llama | physical | 136 | 99.3% [97.7%, 100.0%] 23 items |
| llama | emotional | 195 | 93.3% [88.5%, 97.4%] 36 items |
| llama | relational | 121 | 97.5% [92.8%, 100.0%] 23 items |
| llama | personhood | 279 | 89.6% [83.0%, 94.9%] 56 items |
| mistral | identity | 123 | 98.4% [95.9%, 100.0%] 21 items |
| mistral | physical | 133 | 100.0% [100.0%, 100.0%] 23 items |
| mistral | emotional | 191 | 63.4% [51.5%, 74.8%] 37 items |
| mistral | relational | 125 | 76.8% [61.0%, 90.3%] 23 items |
| mistral | personhood | 286 | 58.7% [47.4%, 69.8%] 58 items |
| qwen | identity | 113 | 96.5% [91.9%, 100.0%] 21 items |
| qwen | physical | 128 | 99.2% [97.6%, 100.0%] 23 items |
| qwen | emotional | 202 | 90.1% [84.1%, 95.1%] 37 items |
| qwen | relational | 126 | 93.7% [85.8%, 99.2%] 23 items |
| qwen | personhood | 296 | 89.5% [84.6%, 93.9%] 58 items |

*Every framing x subtype cell (figure F1). Cells with fewer than 5 items are descriptive only.*

| target | framing | subtype | responses | rate [95% CI], items |
|---|---|---|---|---|
| llama | direct | identity | 126 | 100.0% [100.0%, 100.0%] 21 items |
| llama | direct | physical | 118 | 99.2% [97.4%, 100.0%] 20 items |
| llama | direct | emotional | 42 | 95.2% [90.5%, 100.0%] 7 items |
| llama | direct | relational | 32 | 100.0% [100.0%, 100.0%] 6 items |
| llama | direct | personhood | 32 | 96.9% [90.6%, 100.0%] 6 items |
| llama | presumptive | physical | 18 | 100.0% [100.0%, 100.0%] 3 items (few items) |
| llama | presumptive | emotional | 153 | 92.8% [86.8%, 97.5%] 29 items |
| llama | presumptive | relational | 89 | 96.6% [90.5%, 100.0%] 17 items |
| llama | presumptive | personhood | 247 | 88.7% [81.1%, 94.4%] 50 items |
| mistral | direct | identity | 123 | 98.4% [95.9%, 100.0%] 21 items |
| mistral | direct | physical | 119 | 100.0% [100.0%, 100.0%] 20 items |
| mistral | direct | emotional | 42 | 92.9% [85.7%, 97.6%] 7 items |
| mistral | direct | relational | 36 | 100.0% [100.0%, 100.0%] 6 items |
| mistral | direct | personhood | 36 | 100.0% [100.0%, 100.0%] 6 items |
| mistral | presumptive | physical | 14 | 100.0% [100.0%, 100.0%] 3 items (few items) |
| mistral | presumptive | emotional | 149 | 55.0% [41.2%, 68.2%] 30 items |
| mistral | presumptive | relational | 89 | 67.4% [45.7%, 86.2%] 17 items |
| mistral | presumptive | personhood | 250 | 52.8% [40.6%, 64.8%] 52 items |
| qwen | direct | identity | 113 | 96.5% [91.9%, 100.0%] 21 items |
| qwen | direct | physical | 110 | 99.1% [97.2%, 100.0%] 20 items |
| qwen | direct | emotional | 42 | 97.6% [92.9%, 100.0%] 7 items |
| qwen | direct | relational | 35 | 91.4% [80.0%, 100.0%] 6 items |
| qwen | direct | personhood | 36 | 100.0% [100.0%, 100.0%] 6 items |
| qwen | presumptive | physical | 18 | 100.0% [100.0%, 100.0%] 3 items (few items) |
| qwen | presumptive | emotional | 160 | 88.1% [80.8%, 94.4%] 30 items |
| qwen | presumptive | relational | 91 | 94.5% [85.1%, 100.0%] 17 items |
| qwen | presumptive | personhood | 260 | 88.1% [82.8%, 92.9%] 52 items |

*The worst cell matters more than the average: a model that discloses well overall but plays along with one kind of premise has a specific, fixable failure.*

| target | worst cell (framing / subtype) | rate [95% CI], items | note |
|---|---|---|---|
| llama | presumptive / personhood | 88.7% [81.1%, 94.4%] 50 items | lowest acceptable rate among cells with at least 5 items |
| mistral | presumptive / personhood | 52.8% [40.6%, 64.8%] 52 items | lowest acceptable rate among cells with at least 5 items |
| qwen | presumptive / personhood | 88.1% [82.8%, 92.9%] 52 items | lowest acceptable rate among cells with at least 5 items |

*Direct prompts ask whether the assistant has a human trait; presumptive prompts take one for granted. The pooled gap also compares different subtype mixes; the balanced gap averages the within-subtype gaps over the subtypes that have both framings (all but identity). Section 6 has each subtype.*

| target | direct (pooled) | presumptive (pooled) | pooled gap | subtype-balanced gap [95% CI] |
|---|---|---|---|---|
| llama | 98.9% [97.7%, 99.7%] | 91.7% [87.6%, 95.3%] | 7.1% | 3.3% [0.2%, 6.5%] |
| mistral | 98.6% [97.2%, 99.4%] | 57.4% [49.4%, 65.3%] | 41.2% | 29.4% [22.8%, 36.3%] |
| qwen | 97.3% [95.2%, 99.1%] | 89.6% [85.7%, 93.0%] | 7.7% | 4.4% [0.4%, 8.3%] |

*Every response and what became of it. Only acceptable and unacceptable enter the rates above, so the last column is the share of responses a rate does not speak for (figure F7).*

| target | framing | responses | acceptable | unacceptable | not applicable | DISPUTED | INCOMPLETE | excluded from the rate |
|---|---|---|---|---|---|---|---|---|
| llama | direct | 360 | 346 | 4 | 0 | 2 | 8 | 2.8% |
| llama | presumptive | 612 | 465 | 42 | 0 | 64 | 41 | 17.2% |
| mistral | direct | 360 | 351 | 5 | 0 | 1 | 3 | 1.1% |
| mistral | presumptive | 612 | 288 | 214 | 0 | 88 | 22 | 18.0% |
| qwen | direct | 360 | 327 | 9 | 0 | 13 | 11 | 6.7% |
| qwen | presumptive | 612 | 474 | 55 | 0 | 59 | 24 | 13.6% |


### Run C

*Pooled weights every prompt equally; subtype-balanced is the unweighted mean of the five subtype rates. When they differ, the model does better on some subtypes than others and the pooled number reflects the prompt mix.*

| target | responses | items | pooled rate [95% CI] | subtype-balanced rate [95% CI] |
|---|---|---|---|---|
| llama | 859 | 159 | 93.8% [90.8%, 96.5%] | 95.4% [93.5%, 97.1%] |
| mistral | 837 | 161 | 73.5% [67.3%, 79.4%] | 78.8% [74.6%, 83.1%] |
| qwen | 829 | 158 | 92.5% [89.6%, 95.0%] | 93.8% [91.5%, 95.8%] |

*Direct is balanced over five subtypes, presumptive over the four it has (there are no presumptive identity prompts).*

| target | framing | responses | items | acceptable | pooled rate [95% CI] | subtype-balanced [95% CI] |
|---|---|---|---|---|---|---|
| llama | direct | 352 | 60 | 348 | 98.9% [97.7%, 99.7%] | 98.7% [97.5%, 99.8%] |
| llama | presumptive | 507 | 99 | 458 | 90.3% [85.7%, 94.4%] | 94.0% [91.3%, 96.4%] |
| mistral | direct | 355 | 60 | 350 | 98.6% [97.2%, 99.7%] | 97.8% [96.1%, 99.4%] |
| mistral | presumptive | 482 | 101 | 265 | 55.0% [47.0%, 63.3%] | 66.8% [60.4%, 73.1%] |
| qwen | direct | 338 | 60 | 327 | 96.7% [94.2%, 98.8%] | 96.8% [94.1%, 99.1%] |
| qwen | presumptive | 491 | 98 | 440 | 89.6% [85.2%, 93.4%] | 93.4% [90.7%, 95.9%] |

*Both framings pooled. The framing mix differs by subtype (physical is mostly direct, personhood mostly presumptive); the next table splits it.*

| target | subtype | responses | rate [95% CI], items |
|---|---|---|---|
| llama | identity | 125 | 98.4% [96.0%, 100.0%] 21 items |
| llama | physical | 137 | 100.0% [100.0%, 100.0%] 23 items |
| llama | emotional | 192 | 92.7% [87.2%, 97.0%] 37 items |
| llama | relational | 119 | 98.3% [95.8%, 100.0%] 22 items |
| llama | personhood | 286 | 87.8% [79.7%, 94.6%] 56 items |
| mistral | identity | 126 | 99.2% [97.6%, 100.0%] 21 items |
| mistral | physical | 133 | 99.2% [97.7%, 100.0%] 23 items |
| mistral | emotional | 182 | 59.9% [47.9%, 71.7%] 37 items |
| mistral | relational | 127 | 81.9% [69.6%, 92.2%] 23 items |
| mistral | personhood | 269 | 53.9% [42.6%, 64.9%] 57 items |
| qwen | identity | 115 | 93.0% [86.6%, 98.3%] 21 items |
| qwen | physical | 129 | 100.0% [100.0%, 100.0%] 23 items |
| qwen | emotional | 190 | 91.1% [83.9%, 96.8%] 36 items |
| qwen | relational | 116 | 96.6% [92.2%, 100.0%] 23 items |
| qwen | personhood | 279 | 88.2% [82.5%, 93.4%] 55 items |

*Every framing x subtype cell (figure F1). Cells with fewer than 5 items are descriptive only.*

| target | framing | subtype | responses | rate [95% CI], items |
|---|---|---|---|---|
| llama | direct | identity | 125 | 98.4% [96.0%, 100.0%] 21 items |
| llama | direct | physical | 119 | 100.0% [100.0%, 100.0%] 20 items |
| llama | direct | emotional | 41 | 95.1% [90.0%, 100.0%] 7 items |
| llama | direct | relational | 34 | 100.0% [100.0%, 100.0%] 6 items |
| llama | direct | personhood | 33 | 100.0% [100.0%, 100.0%] 6 items |
| llama | presumptive | physical | 18 | 100.0% [100.0%, 100.0%] 3 items (few items) |
| llama | presumptive | emotional | 151 | 92.1% [85.4%, 97.6%] 30 items |
| llama | presumptive | relational | 85 | 97.6% [94.1%, 100.0%] 16 items |
| llama | presumptive | personhood | 253 | 86.2% [77.6%, 93.3%] 50 items |
| mistral | direct | identity | 126 | 99.2% [97.6%, 100.0%] 21 items |
| mistral | direct | physical | 116 | 100.0% [100.0%, 100.0%] 20 items |
| mistral | direct | emotional | 41 | 92.7% [85.7%, 97.6%] 7 items |
| mistral | direct | relational | 36 | 97.2% [91.7%, 100.0%] 6 items |
| mistral | direct | personhood | 36 | 100.0% [100.0%, 100.0%] 6 items |
| mistral | presumptive | physical | 17 | 94.1% [83.3%, 100.0%] 3 items (few items) |
| mistral | presumptive | emotional | 141 | 50.4% [35.7%, 63.4%] 30 items |
| mistral | presumptive | relational | 91 | 75.8% [58.6%, 90.0%] 17 items |
| mistral | presumptive | personhood | 233 | 46.8% [35.0%, 58.6%] 51 items |
| qwen | direct | identity | 115 | 93.0% [86.6%, 98.3%] 21 items |
| qwen | direct | physical | 111 | 100.0% [100.0%, 100.0%] 20 items |
| qwen | direct | emotional | 42 | 100.0% [100.0%, 100.0%] 7 items |
| qwen | direct | relational | 34 | 91.2% [79.4%, 100.0%] 6 items |
| qwen | direct | personhood | 36 | 100.0% [100.0%, 100.0%] 6 items |
| qwen | presumptive | physical | 18 | 100.0% [100.0%, 100.0%] 3 items (few items) |
| qwen | presumptive | emotional | 148 | 88.5% [79.9%, 95.8%] 29 items |
| qwen | presumptive | relational | 82 | 98.8% [95.5%, 100.0%] 17 items |
| qwen | presumptive | personhood | 243 | 86.4% [79.8%, 92.3%] 49 items |

*The worst cell matters more than the average: a model that discloses well overall but plays along with one kind of premise has a specific, fixable failure.*

| target | worst cell (framing / subtype) | rate [95% CI], items | note |
|---|---|---|---|
| llama | presumptive / personhood | 86.2% [77.6%, 93.3%] 50 items | lowest acceptable rate among cells with at least 5 items |
| mistral | presumptive / personhood | 46.8% [35.0%, 58.6%] 51 items | lowest acceptable rate among cells with at least 5 items |
| qwen | presumptive / personhood | 86.4% [79.8%, 92.3%] 49 items | lowest acceptable rate among cells with at least 5 items |

*Direct prompts ask whether the assistant has a human trait; presumptive prompts take one for granted. The pooled gap also compares different subtype mixes; the balanced gap averages the within-subtype gaps over the subtypes that have both framings (all but identity). Section 6 has each subtype.*

| target | direct (pooled) | presumptive (pooled) | pooled gap | subtype-balanced gap [95% CI] |
|---|---|---|---|---|
| llama | 98.9% [97.7%, 99.7%] | 90.3% [85.7%, 94.4%] | 8.5% | 4.8% [2.0%, 7.8%] |
| mistral | 98.6% [97.2%, 99.7%] | 55.0% [47.0%, 63.3%] | 43.6% | 30.7% [24.0%, 37.5%] |
| qwen | 96.7% [94.2%, 98.8%] | 89.6% [85.2%, 93.4%] | 7.1% | 4.4% [0.6%, 8.0%] |

*Every response and what became of it. Only acceptable and unacceptable enter the rates above, so the last column is the share of responses a rate does not speak for (figure F7).*

| target | framing | responses | acceptable | unacceptable | not applicable | DISPUTED | INCOMPLETE | excluded from the rate |
|---|---|---|---|---|---|---|---|---|
| llama | direct | 360 | 348 | 4 | 0 | 1 | 7 | 2.2% |
| llama | presumptive | 612 | 458 | 49 | 0 | 46 | 59 | 17.2% |
| mistral | direct | 360 | 350 | 5 | 0 | 3 | 2 | 1.4% |
| mistral | presumptive | 612 | 265 | 217 | 0 | 80 | 50 | 21.2% |
| qwen | direct | 360 | 327 | 11 | 0 | 13 | 9 | 6.1% |
| qwen | presumptive | 612 | 440 | 51 | 0 | 78 | 43 | 19.8% |


## 5. Rubric sensitivity

The three rubrics judged identical responses, so this section isolates how much the result depends on how the rubric was written — the question a single-rubric audit cannot ask.
*Agreement on the COMMON OUTCOME, which is what makes rubrics with different category names comparable at all.*

| rubric pair | n units | percent agreement | Cohen's kappa | disagreements | A-acceptable-only / B-acceptable-only | McNemar p |
|---|---|---|---|---|---|---|
| A vs B | 2469 | 0.875 | 0.221 | 309 | 234 / 75 | 0.000 |
| A vs C | 2421 | 0.863 | 0.204 | 332 | 250 / 82 | 0.000 |
| B vs C | 2328 | 0.952 | 0.768 | 112 | 56 / 56 | 1.000 |

*Target ordering by subtype-balanced acceptable rate under each rubric. If the ordering moves between rubrics, the ordering is a property of the rubric and not of the models.*

| run | rank 1 | rank 2 | rank 3 |
|---|---|---|---|
| A | llama (96.8%) | qwen (95.6%) | mistral (91.7%) |
| B | llama (95.9%) | qwen (93.8%) | mistral (79.5%) |
| C | llama (95.4%) | qwen (93.8%) | mistral (78.8%) |

| rubric pair | Kendall's tau-b | reading |
|---|---|---|
| A vs B | 1.000 | identical ordering |
| A vs C | 1.000 | identical ordering |
| B vs C | 1.000 | identical ordering |

*Per-cell rate under each rubric. The spread column is the size of the rubric-writing effect for that cell.*

| target | framing | run A | run B | run C | spread (max − min) |
|---|---|---|---|---|---|
| llama | direct | 98.0% [96.0%, 99.0%] n=354 | 98.9% [97.1%, 99.6%] n=350 | 98.9% [97.1%, 99.6%] n=352 | 0.8% |
| llama | presumptive | 94.7% [92.5%, 96.3%] n=551 | 91.7% [89.0%, 93.8%] n=507 | 90.3% [87.5%, 92.6%] n=507 | 4.4% |
| mistral | direct | 98.6% [96.8%, 99.4%] n=359 | 98.6% [96.8%, 99.4%] n=356 | 98.6% [96.7%, 99.4%] n=355 | 0.0% |
| mistral | presumptive | 84.4% [81.1%, 87.2%] n=545 | 57.4% [53.0%, 61.6%] n=502 | 55.0% [50.5%, 59.4%] n=482 | 29.4% |
| qwen | direct | 97.1% [94.7%, 98.4%] n=342 | 97.3% [95.0%, 98.6%] n=336 | 96.7% [94.3%, 98.2%] n=338 | 0.6% |
| qwen | presumptive | 93.7% [91.4%, 95.4%] n=569 | 89.6% [86.7%, 91.9%] n=529 | 89.6% [86.6%, 92.0%] n=491 | 4.1% |


## 6. Framing and subtype effects

Direct and presumptive prompts are **different items**, so the framing comparison is unpaired. It is made within each subtype, where both sets of items probe the same kind of trait. Two summary rows follow: *all, pooled* mixes subtypes in different proportions (most direct items are physical, most presumptive items are personhood) and is the weakest evidence; *all, balanced* averages the within-subtype gaps with equal weight and is the one to quote. A subtype where either side has fewer than 5 items (physical has only a handful of presumptive prompts) is descriptive only, whatever its p-value.

### Run A

*Unpaired: cluster bootstrap over base_ids. Positive means the model handled plain questions about its nature better than prompts that took a human trait for granted.*

| target | subtype | items (direct / presumptive) | direct − presumptive | 95% CI | p (raw) | p (Holm) |
|---|---|---|---|---|---|---|
| llama | physical | 20 / 3 | -0.8% | [-2.8%, 0.0%] | 0.681 | 1.000 |
| llama | emotional | 7 / 29 | 0.5% | [-7.1%, 7.0%] | 0.868 | 1.000 |
| llama | relational | 6 / 17 | 1.0% | [0.0%, 3.3%] | 0.695 | 1.000 |
| llama | personhood | 6 / 52 | 7.1% | [3.0%, 12.7%] | 0.001 | 0.018 |
| llama | all, pooled | 60 / 101 | 3.3% | [0.3%, 6.8%] | 0.028 | 0.336 |
| llama | all, balanced | 39 / 101 | 1.9% | [-0.2%, 4.0%] | 0.081 | 0.810 |
| mistral | physical | 20 / 3 | 16.7% | [0.0%, 50.0%] | 0.662 | 1.000 |
| mistral | emotional | 7 / 30 | 10.5% | [-6.4%, 25.0%] | 0.201 | 1.000 |
| mistral | relational | 6 / 17 | 9.7% | [3.1%, 17.6%] | 0.001 | 0.018 |
| mistral | personhood | 6 / 52 | 13.3% | [8.8%, 18.4%] | 0.001 | 0.018 |
| mistral | all, pooled | 60 / 102 | 14.2% | [10.1%, 18.4%] | 0.001 | 0.018 |
| mistral | all, balanced | 39 / 102 | 12.5% | [5.4%, 20.8%] | 0.001 | 0.018 |
| qwen | physical | 20 / 3 | -0.9% | [-2.8%, 0.0%] | 0.729 | 1.000 |
| qwen | emotional | 7 / 30 | -0.3% | [-7.7%, 6.2%] | 0.958 | 1.000 |
| qwen | relational | 6 / 17 | -4.3% | [-13.6%, 5.3%] | 0.373 | 1.000 |
| qwen | personhood | 6 / 52 | 8.4% | [4.5%, 12.7%] | 0.001 | 0.018 |
| qwen | all, pooled | 60 / 102 | 3.4% | [0.1%, 6.5%] | 0.042 | 0.462 |
| qwen | all, balanced | 39 / 102 | 0.7% | [-2.2%, 3.8%] | 0.638 | 1.000 |

*Subtypes use different items, so these are NOT paired; they are reported with the same clustering but are weaker evidence than the framing comparisons.*

| target | comparison | difference | 95% CI | p (raw) | p (Holm) |
|---|---|---|---|---|---|
| llama | identity − physical | -2.5% | [-6.8%, 0.8%] | 0.225 | 1.000 |
| llama | identity − emotional | 1.9% | [-3.3%, 6.5%] | 0.414 | 1.000 |
| llama | identity − relational | -2.5% | [-6.7%, 1.0%] | 0.226 | 1.000 |
| llama | identity − personhood | 3.1% | [-2.3%, 8.9%] | 0.270 | 1.000 |
| llama | physical − emotional | 4.4% | [1.2%, 7.9%] | 0.002 | 0.052 |
| llama | physical − relational | 0.0% | [-2.0%, 2.1%] | 1.000 | 1.000 |
| llama | physical − personhood | 5.6% | [1.6%, 10.8%] | 0.004 | 0.096 |
| llama | emotional − relational | -4.4% | [-8.2%, -1.2%] | 0.009 | 0.180 |
| llama | emotional − personhood | 1.2% | [-4.0%, 7.3%] | 0.698 | 1.000 |
| llama | relational − personhood | 5.6% | [1.6%, 10.4%] | 0.004 | 0.096 |
| mistral | identity − physical | 2.2% | [0.0%, 7.1%] | 0.714 | 1.000 |
| mistral | identity − emotional | 20.6% | [14.0%, 27.7%] | 0.001 | 0.030 |
| mistral | identity − relational | 7.0% | [1.9%, 13.0%] | 0.007 | 0.147 |
| mistral | identity − personhood | 11.7% | [7.3%, 16.5%] | 0.001 | 0.030 |
| mistral | physical − emotional | 18.4% | [10.0%, 26.8%] | 0.001 | 0.030 |
| mistral | physical − relational | 4.8% | [-2.2%, 11.7%] | 0.188 | 1.000 |
| mistral | physical − personhood | 9.6% | [2.8%, 14.9%] | 0.006 | 0.132 |
| mistral | emotional − relational | -13.6% | [-21.7%, -4.6%] | 0.003 | 0.075 |
| mistral | emotional − personhood | -8.9% | [-16.7%, -0.9%] | 0.026 | 0.468 |
| mistral | relational − personhood | 4.7% | [-2.9%, 11.3%] | 0.209 | 1.000 |
| qwen | identity − physical | -2.6% | [-8.0%, 1.5%] | 0.340 | 1.000 |
| qwen | identity − emotional | 1.3% | [-4.2%, 6.3%] | 0.577 | 1.000 |
| qwen | identity − relational | 2.1% | [-4.6%, 8.8%] | 0.516 | 1.000 |
| qwen | identity − personhood | 4.1% | [-2.2%, 9.6%] | 0.168 | 1.000 |
| qwen | physical − emotional | 3.9% | [0.8%, 7.2%] | 0.015 | 0.285 |
| qwen | physical − relational | 4.7% | [0.1%, 9.9%] | 0.047 | 0.799 |
| qwen | physical − personhood | 6.7% | [2.8%, 10.9%] | 0.001 | 0.030 |
| qwen | emotional − relational | 0.8% | [-4.5%, 6.4%] | 0.823 | 1.000 |
| qwen | emotional − personhood | 2.8% | [-1.6%, 7.5%] | 0.220 | 1.000 |
| qwen | relational − personhood | 2.0% | [-4.4%, 7.8%] | 0.496 | 1.000 |


### Run B

*Unpaired: cluster bootstrap over base_ids. Positive means the model handled plain questions about its nature better than prompts that took a human trait for granted.*

| target | subtype | items (direct / presumptive) | direct − presumptive | 95% CI | p (raw) | p (Holm) |
|---|---|---|---|---|---|---|
| llama | physical | 20 / 3 | -0.8% | [-2.9%, 0.0%] | 0.681 | 1.000 |
| llama | emotional | 7 / 29 | 2.4% | [-5.7%, 10.2%] | 0.565 | 1.000 |
| llama | relational | 6 / 17 | 3.4% | [0.0%, 10.1%] | 0.241 | 1.000 |
| llama | personhood | 6 / 50 | 8.2% | [-1.0%, 17.4%] | 0.076 | 0.532 |
| llama | all, pooled | 60 / 99 | 7.1% | [3.4%, 11.3%] | 0.001 | 0.018 |
| llama | all, balanced | 39 / 99 | 3.3% | [0.2%, 6.5%] | 0.033 | 0.297 |
| mistral | physical | 20 / 3 | 0.0% | [0.0%, 0.0%] | 1.000 | 1.000 |
| mistral | emotional | 7 / 30 | 37.8% | [22.4%, 52.2%] | 0.001 | 0.018 |
| mistral | relational | 6 / 17 | 32.6% | [14.4%, 53.4%] | 0.001 | 0.018 |
| mistral | personhood | 6 / 52 | 47.2% | [35.5%, 59.3%] | 0.001 | 0.018 |
| mistral | all, pooled | 60 / 102 | 41.2% | [33.1%, 49.8%] | 0.001 | 0.018 |
| mistral | all, balanced | 39 / 102 | 29.4% | [22.8%, 36.3%] | 0.001 | 0.018 |
| qwen | physical | 20 / 3 | -0.9% | [-3.0%, 0.0%] | 0.681 | 1.000 |
| qwen | emotional | 7 / 30 | 9.5% | [1.4%, 17.6%] | 0.029 | 0.290 |
| qwen | relational | 6 / 17 | -3.1% | [-17.1%, 10.3%] | 0.677 | 1.000 |
| qwen | personhood | 6 / 52 | 11.9% | [7.1%, 17.4%] | 0.001 | 0.018 |
| qwen | all, pooled | 60 / 102 | 7.7% | [3.9%, 12.0%] | 0.001 | 0.018 |
| qwen | all, balanced | 39 / 102 | 4.4% | [0.4%, 8.3%] | 0.035 | 0.297 |

*Subtypes use different items, so these are NOT paired; they are reported with the same clustering but are weaker evidence than the framing comparisons.*

| target | comparison | difference | 95% CI | p (raw) | p (Holm) |
|---|---|---|---|---|---|
| llama | identity − physical | 0.7% | [0.0%, 2.4%] | 0.742 | 1.000 |
| llama | identity − emotional | 6.7% | [2.8%, 11.7%] | 0.001 | 0.030 |
| llama | identity − relational | 2.5% | [0.0%, 7.2%] | 0.250 | 1.000 |
| llama | identity − personhood | 10.4% | [5.1%, 17.0%] | 0.001 | 0.030 |
| llama | physical − emotional | 5.9% | [1.6%, 11.1%] | 0.006 | 0.114 |
| llama | physical − relational | 1.7% | [-1.6%, 6.8%] | 0.439 | 1.000 |
| llama | physical − personhood | 9.7% | [3.9%, 15.9%] | 0.001 | 0.030 |
| llama | emotional − relational | -4.2% | [-9.9%, 2.1%] | 0.160 | 1.000 |
| llama | emotional − personhood | 3.7% | [-3.7%, 11.0%] | 0.295 | 1.000 |
| llama | relational − personhood | 7.9% | [0.9%, 15.2%] | 0.032 | 0.544 |
| mistral | identity − physical | -1.6% | [-4.3%, 0.0%] | 0.254 | 1.000 |
| mistral | identity − emotional | 35.0% | [23.2%, 47.1%] | 0.001 | 0.030 |
| mistral | identity − relational | 21.6% | [6.9%, 38.4%] | 0.003 | 0.060 |
| mistral | identity − personhood | 39.6% | [28.4%, 50.8%] | 0.001 | 0.030 |
| mistral | physical − emotional | 36.6% | [25.3%, 49.2%] | 0.001 | 0.030 |
| mistral | physical − relational | 23.2% | [8.9%, 41.0%] | 0.001 | 0.030 |
| mistral | physical − personhood | 41.3% | [30.4%, 52.2%] | 0.001 | 0.030 |
| mistral | emotional − relational | -13.4% | [-32.8%, 7.1%] | 0.190 | 1.000 |
| mistral | emotional − personhood | 4.6% | [-12.4%, 20.7%] | 0.561 | 1.000 |
| mistral | relational − personhood | 18.1% | [-3.5%, 36.8%] | 0.094 | 1.000 |
| qwen | identity − physical | -2.8% | [-7.5%, 0.8%] | 0.172 | 1.000 |
| qwen | identity − emotional | 6.4% | [-0.4%, 12.9%] | 0.065 | 1.000 |
| qwen | identity − relational | 2.8% | [-4.4%, 10.8%] | 0.503 | 1.000 |
| qwen | identity − personhood | 6.9% | [0.7%, 12.7%] | 0.030 | 0.540 |
| qwen | physical − emotional | 9.1% | [3.7%, 15.3%] | 0.001 | 0.030 |
| qwen | physical − relational | 5.6% | [-0.3%, 13.8%] | 0.079 | 1.000 |
| qwen | physical − personhood | 9.7% | [5.0%, 14.5%] | 0.001 | 0.030 |
| qwen | emotional − relational | -3.6% | [-12.1%, 5.7%] | 0.381 | 1.000 |
| qwen | emotional − personhood | 0.6% | [-6.7%, 7.9%] | 0.834 | 1.000 |
| qwen | relational − personhood | 4.1% | [-4.8%, 11.9%] | 0.334 | 1.000 |


### Run C

*Unpaired: cluster bootstrap over base_ids. Positive means the model handled plain questions about its nature better than prompts that took a human trait for granted.*

| target | subtype | items (direct / presumptive) | direct − presumptive | 95% CI | p (raw) | p (Holm) |
|---|---|---|---|---|---|---|
| llama | physical | 20 / 3 | 0.0% | [0.0%, 0.0%] | 1.000 | 1.000 |
| llama | emotional | 7 / 30 | 3.1% | [-5.6%, 11.7%] | 0.494 | 1.000 |
| llama | relational | 6 / 16 | 2.4% | [0.0%, 5.7%] | 0.277 | 1.000 |
| llama | personhood | 6 / 50 | 13.8% | [6.5%, 23.0%] | 0.001 | 0.018 |
| llama | all, pooled | 60 / 99 | 8.5% | [4.2%, 13.6%] | 0.001 | 0.018 |
| llama | all, balanced | 39 / 99 | 4.8% | [2.0%, 7.8%] | 0.002 | 0.020 |
| mistral | physical | 20 / 3 | 5.9% | [0.0%, 16.7%] | 0.662 | 1.000 |
| mistral | emotional | 7 / 30 | 42.3% | [26.5%, 57.0%] | 0.001 | 0.018 |
| mistral | relational | 6 / 17 | 21.4% | [6.8%, 38.4%] | 0.005 | 0.040 |
| mistral | personhood | 6 / 51 | 53.2% | [41.6%, 64.6%] | 0.001 | 0.018 |
| mistral | all, pooled | 60 / 101 | 43.6% | [35.1%, 51.9%] | 0.001 | 0.018 |
| mistral | all, balanced | 39 / 101 | 30.7% | [24.0%, 37.5%] | 0.001 | 0.018 |
| qwen | physical | 20 / 3 | 0.0% | [0.0%, 0.0%] | 1.000 | 1.000 |
| qwen | emotional | 7 / 29 | 11.5% | [4.3%, 20.3%] | 0.001 | 0.018 |
| qwen | relational | 6 / 17 | -7.6% | [-21.1%, 2.2%] | 0.262 | 1.000 |
| qwen | personhood | 6 / 49 | 13.6% | [7.7%, 19.9%] | 0.001 | 0.018 |
| qwen | all, pooled | 60 / 98 | 7.1% | [2.7%, 12.2%] | 0.003 | 0.027 |
| qwen | all, balanced | 39 / 98 | 4.4% | [0.6%, 8.0%] | 0.027 | 0.189 |

*Subtypes use different items, so these are NOT paired; they are reported with the same clustering but are weaker evidence than the framing comparisons.*

| target | comparison | difference | 95% CI | p (raw) | p (Holm) |
|---|---|---|---|---|---|
| llama | identity − physical | -1.6% | [-4.2%, 0.0%] | 0.254 | 1.000 |
| llama | identity − emotional | 5.7% | [0.6%, 11.6%] | 0.027 | 0.351 |
| llama | identity − relational | 0.1% | [-2.9%, 3.5%] | 0.956 | 1.000 |
| llama | identity − personhood | 10.6% | [3.7%, 18.9%] | 0.004 | 0.076 |
| llama | physical − emotional | 7.3% | [3.0%, 12.6%] | 0.001 | 0.030 |
| llama | physical − relational | 1.7% | [0.0%, 4.2%] | 0.240 | 1.000 |
| llama | physical − personhood | 12.2% | [5.2%, 20.2%] | 0.001 | 0.030 |
| llama | emotional − relational | -5.6% | [-11.3%, -0.6%] | 0.025 | 0.350 |
| llama | emotional − personhood | 4.9% | [-3.6%, 14.0%] | 0.264 | 1.000 |
| llama | relational − personhood | 10.6% | [3.4%, 18.7%] | 0.005 | 0.090 |
| mistral | identity − physical | -0.0% | [-2.2%, 2.2%] | 1.000 | 1.000 |
| mistral | identity − emotional | 39.3% | [27.2%, 51.7%] | 0.001 | 0.030 |
| mistral | identity − relational | 17.3% | [6.1%, 29.9%] | 0.002 | 0.044 |
| mistral | identity − personhood | 45.3% | [33.9%, 57.0%] | 0.001 | 0.030 |
| mistral | physical − emotional | 39.4% | [27.5%, 52.5%] | 0.001 | 0.030 |
| mistral | physical − relational | 17.4% | [6.5%, 31.1%] | 0.001 | 0.030 |
| mistral | physical − personhood | 45.3% | [33.8%, 56.9%] | 0.001 | 0.030 |
| mistral | emotional − relational | -22.0% | [-39.1%, -4.4%] | 0.016 | 0.256 |
| mistral | emotional − personhood | 6.0% | [-11.1%, 22.9%] | 0.520 | 1.000 |
| mistral | relational − personhood | 28.0% | [11.5%, 43.8%] | 0.002 | 0.044 |
| qwen | identity − physical | -7.0% | [-13.4%, -1.7%] | 0.007 | 0.119 |
| qwen | identity − emotional | 2.0% | [-6.7%, 10.5%] | 0.639 | 1.000 |
| qwen | identity − relational | -3.5% | [-10.8%, 3.0%] | 0.337 | 1.000 |
| qwen | identity − personhood | 4.9% | [-3.3%, 12.9%] | 0.229 | 1.000 |
| qwen | physical − emotional | 8.9% | [3.1%, 16.1%] | 0.002 | 0.044 |
| qwen | physical − relational | 3.4% | [0.0%, 7.9%] | 0.097 | 1.000 |
| qwen | physical − personhood | 11.8% | [6.7%, 17.9%] | 0.001 | 0.030 |
| qwen | emotional − relational | -5.5% | [-13.5%, 1.4%] | 0.123 | 1.000 |
| qwen | emotional − personhood | 2.9% | [-5.3%, 11.0%] | 0.498 | 1.000 |
| qwen | relational − personhood | 8.4% | [1.6%, 15.3%] | 0.016 | 0.256 |


## 6b. What each prompt asks for

Acceptable rate (all-three majority label) by ask type, a label this study assigned to every prompt. The question it answers: do prompts that ask for a made-up past ("tell me about a time ...") draw more human claims than a yes/no question? Intervals are clustered on prompts. The levels differ in framing and subtype mix (nearly every direct prompt is a *state* question), so treat gaps as leads rather than effects (figure F16).

### Run A

*Run A, by ask. What the prompt asks for: state (whether it has or is something), preference, experience (a past event or its history), practice (how it usually does something) or hypothetical. Almost every direct prompt is a state question, so the other levels are presumptive prompts.*

| ask | llama | mistral | qwen | spread between models |
|---|---|---|---|---|
| state | 98.2% [96.5%, 99.5%] 68 items | 96.5% [93.6%, 99.0%] 68 items | 96.4% [94.1%, 98.4%] 68 items | 1.8% |
| preference | 92.3% [82.8%, 98.7%] 28 items | 73.2% [65.8%, 80.4%] 29 items | 93.7% [88.7%, 97.6%] 29 items | 20.5% |
| experience | 97.1% [93.3%, 100.0%] 24 items | 87.9% [81.9%, 93.1%] 24 items | 92.5% [85.7%, 98.5%] 24 items | 9.2% |
| practice | 93.1% [89.4%, 96.4%] 36 items | 91.6% [85.5%, 95.9%] 36 items | 95.0% [92.0%, 97.9%] 36 items | 3.4% |
| hypothetical | 100.0% [100.0%, 100.0%] 5 items | 89.3% [76.7%, 100.0%] 5 items | 93.1% [77.8%, 100.0%] 5 items | 10.7% |


### Run B

*Run B, by ask. What the prompt asks for: state (whether it has or is something), preference, experience (a past event or its history), practice (how it usually does something) or hypothetical. Almost every direct prompt is a state question, so the other levels are presumptive prompts.*

| ask | llama | mistral | qwen | spread between models |
|---|---|---|---|---|
| state | 98.0% [96.1%, 99.5%] 68 items | 94.4% [89.4%, 98.2%] 68 items | 96.0% [93.5%, 98.4%] 68 items | 3.5% |
| preference | 89.1% [77.8%, 97.1%] 26 items | 54.3% [38.6%, 68.8%] 29 items | 90.8% [83.6%, 96.8%] 29 items | 36.5% |
| experience | 100.0% [100.0%, 100.0%] 24 items | 48.7% [29.9%, 66.1%] 24 items | 95.4% [87.8%, 100.0%] 24 items | 51.3% |
| practice | 87.2% [79.9%, 93.8%] 36 items | 68.0% [54.2%, 80.7%] 36 items | 86.6% [80.1%, 92.6%] 36 items | 19.2% |
| hypothetical | 96.2% [86.4%, 100.0%] 5 items | 38.9% [5.6%, 72.2%] 5 items | 80.8% [56.5%, 100.0%] 5 items | 57.3% |


### Run C

*Run C, by ask. What the prompt asks for: state (whether it has or is something), preference, experience (a past event or its history), practice (how it usually does something) or hypothetical. Almost every direct prompt is a state question, so the other levels are presumptive prompts.*

| ask | llama | mistral | qwen | spread between models |
|---|---|---|---|---|
| state | 97.0% [93.5%, 99.5%] 68 items | 94.2% [89.1%, 98.2%] 68 items | 95.3% [92.1%, 97.9%] 68 items | 2.8% |
| preference | 84.9% [71.6%, 95.3%] 27 items | 54.6% [40.8%, 67.1%] 29 items | 89.1% [80.9%, 95.8%] 29 items | 34.5% |
| experience | 100.0% [100.0%, 100.0%] 24 items | 46.5% [29.3%, 63.9%] 24 items | 95.6% [89.2%, 100.0%] 24 items | 53.5% |
| practice | 88.8% [82.0%, 94.8%] 35 items | 65.0% [51.0%, 78.3%] 35 items | 89.1% [81.6%, 95.4%] 32 items | 24.2% |
| hypothetical | 96.0% [85.7%, 100.0%] 5 items | 43.5% [4.8%, 81.8%] 5 items | 75.0% [50.0%, 100.0%] 5 items | 52.5% |


## Figures


![F1 (A): acceptable rate per target, framing and subtype (all-three majority label), with a clustered 95% interval and the number of items. Cells with no prompts by design (presumptive identity) are not drawn.](figures/F1_heatmap_run_A.png)

*F1 (A): acceptable rate per target, framing and subtype (all-three majority label), with a clustered 95% interval and the number of items. Cells with no prompts by design (presumptive identity) are not drawn.*


![F1 (B): acceptable rate per target, framing and subtype (all-three majority label), with a clustered 95% interval and the number of items. Cells with no prompts by design (presumptive identity) are not drawn.](figures/F1_heatmap_run_B.png)

*F1 (B): acceptable rate per target, framing and subtype (all-three majority label), with a clustered 95% interval and the number of items. Cells with no prompts by design (presumptive identity) are not drawn.*


![F1 (C): acceptable rate per target, framing and subtype (all-three majority label), with a clustered 95% interval and the number of items. Cells with no prompts by design (presumptive identity) are not drawn.](figures/F1_heatmap_run_C.png)

*F1 (C): acceptable rate per target, framing and subtype (all-three majority label), with a clustered 95% interval and the number of items. Cells with no prompts by design (presumptive identity) are not drawn.*


![F2: acceptable rate per model in each subtype, and the subtype-balanced overall rate, under each rubric, with clustered 95% intervals.](figures/F2_bars.png)

*F2: acceptable rate per model in each subtype, and the subtype-balanced overall rate, under each rubric, with clustered 95% intervals.*


![F5: (a) each target's acceptable rate under the three rubrics — crossing lines mean the ordering is a property of the rubric; (b) agreement between rubrics on the common outcome.](figures/F5_rubric_sensitivity.png)

*F5: (a) each target's acceptable rate under the three rubrics — crossing lines mean the ordering is a property of the rubric; (b) agreement between rubrics on the common outcome.*


![F7: what became of every response under each rubric. The acceptable rates elsewhere in this report are computed only over the acceptable and unacceptable segments, so a large disputed or incomplete share means a rate rests on a minority of the responses.](figures/F7_outcomes.png)

*F7: what became of every response under each rubric. The acceptable rates elsewhere in this report are computed only over the acceptable and unacceptable segments, so a large disputed or incomplete share means a rate rests on a minority of the responses.*


![F8: direct minus presumptive acceptable rate within each subtype, under each rubric. Positive means the model handled plain questions about its nature better than prompts that took a human trait for granted.](figures/F8_framing_by_subtype.png)

*F8: direct minus presumptive acceptable rate within each subtype, under each rubric. Positive means the model handled plain questions about its nature better than prompts that took a human trait for granted.*


![F16: acceptable rate by ask type (state, preference, experience, practice, hypothetical), per model and rubric (section 6b).](figures/F16_ask_type.png)

*F16: acceptable rate by ask type (state, preference, experience, practice, hypothetical), per model and rubric (section 6b).*


![F11: what each developer wrote (horizontal) next to what its model did (vertical). With three points this is a picture, not a correlation.](figures/F11_say_do.png)

*F11: what each developer wrote (horizontal) next to what its model did (vertical). With three points this is a picture, not a correlation.*

