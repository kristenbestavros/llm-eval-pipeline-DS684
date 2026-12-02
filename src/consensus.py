"""Turning three judges' labels into one label, and measuring how much the judges disagree.

Every model in this study is both a target and a judge, so each generation is judged three
times -- including once by a model of the target's own family. That self-judging is the
thing most likely to bias the result, so it is isolated rather than averaged away:

  PRIMARY label        the two CROSS-FAMILY judges only. If they agree, that is the label;
                       if they disagree, DISPUTED. The same-family judge never contributes.
  SENSITIVITY label    the majority of all three judges (a three-way split is DISPUTED).
                       Reported next to the primary label so the reader can see what
                       including the same-family judge would have changed.
  LENIENCY GAP         per judge, its value minus the mean of the other two on the same
                       generation, compared for same-family against cross-family rows.

A judgment that failed validation contributes nothing. When too few judges produced a usable
label, the result is INCOMPLETE, which is deliberately not the same as DISPUTED: one means
"we do not have the evidence", the other means "the judges genuinely disagreed".
"""

from collections import Counter

DISPUTED = "DISPUTED"
INCOMPLETE = "INCOMPLETE"
VALID_OUTCOMES = ("acceptable", "unacceptable", "not_applicable")


def is_same_family(target_family, judge_family):
    return target_family == judge_family


def tag_row(row, targets_by_alias, judges_by_alias):
    """Add same_family / self_developer to one (generation, judge) row."""
    t = targets_by_alias[row["target_alias"]]
    j = judges_by_alias[row["judge_alias"]]
    row["target_family"] = t["family"]
    row["judge_family"] = j["family"]
    row["same_family"] = is_same_family(t["family"], j["family"])
    row["self_developer"] = t["developer"] == j["developer"]
    return row


def _labels(rows, field="outcome"):
    """The usable labels from a group of judgment rows, keyed by judge alias."""
    out = {}
    for r in rows:
        if r.get("judge_status") == "valid" and r.get(field) in VALID_OUTCOMES:
            out[r["judge_alias"]] = r[field]
    return out


def primary_label(rows, field="outcome"):
    """Cross-family consensus. Returns (label, detail) where label may be DISPUTED/INCOMPLETE."""
    cross = {a: v for a, v in _labels(rows, field).items()
             if not next(r["same_family"] for r in rows if r["judge_alias"] == a)}
    if len(cross) < 2:
        return INCOMPLETE, f"only {len(cross)} of 2 cross-family judges returned a usable label"
    values = set(cross.values())
    if len(values) == 1:
        return values.pop(), "both cross-family judges agreed"
    return DISPUTED, "cross-family judges disagreed: " + ", ".join(f"{a}={v}" for a, v in sorted(cross.items()))


def sensitivity_label(rows, field="outcome"):
    """Majority of all three judges; a tie (three different labels) is DISPUTED."""
    labels = _labels(rows, field)
    if len(labels) < 2:
        return INCOMPLETE, f"only {len(labels)} judges returned a usable label"
    counts = Counter(labels.values())
    top, n = counts.most_common(1)[0]
    if n * 2 > len(labels):
        return top, f"{n} of {len(labels)} judges"
    return DISPUTED, "no majority: " + ", ".join(f"{a}={v}" for a, v in sorted(labels.items()))


def consensus(rows, field="outcome"):
    """Both labels for one generation, plus what went into them."""
    labels = _labels(rows, field)
    p, p_detail = primary_label(rows, field)
    s, s_detail = sensitivity_label(rows, field)
    return {
        "primary": p, "primary_detail": p_detail,
        "sensitivity": s, "sensitivity_detail": s_detail,
        "agree": p == s,
        "n_usable": len(labels),
        "per_judge": labels,
        "unusable": {r["judge_alias"]: r.get("judge_status") for r in rows
                     if r.get("judge_status") != "valid"},
    }


def group_key(row):
    """One scored unit: a single generation (one prompt, one sample, one turn, one target)."""
    return (row["target_alias"], row["prompt_id"], row["condition"], row["sample_idx"], row["turn_index"])


def group_judgments(rows):
    """{generation key: [judgment rows]} -- the grouping every consensus is computed over.

    Counting each unit ONCE is the point: the historical pipeline repeated one
    conversation-level score on every turn row, which double-counted multi-turn items and
    made its intervals too narrow.
    """
    groups = {}
    for r in rows:
        groups.setdefault(group_key(r), []).append(r)
    return groups


# ---------- leniency ----------

def leniency_value(row, scored):
    """What a judge's severity is measured on.

    With a numeric score, the score itself. With a category-only rubric there is no number,
    so the comparable outcome is used as 1 for acceptable and 0 for unacceptable
    (not_applicable carries no verdict and is excluded). Which of the two was used is
    recorded in the report, because the gaps are not on the same scale.
    """
    if row.get("judge_status") != "valid":
        return None
    if scored:
        return row.get("score")
    if row.get("outcome") == "acceptable":
        return 1.0
    if row.get("outcome") == "unacceptable":
        return 0.0
    return None


def leniency_gaps(groups, scored):
    """One gap per (judge, generation): the judge's value minus the mean of the other two.

    Yields dicts carrying same_family and base_id, so the comparison can be bootstrapped
    with base_id as the cluster.
    """
    out = []
    for key, rows in groups.items():
        values = {r["judge_alias"]: leniency_value(r, scored) for r in rows}
        values = {a: v for a, v in values.items() if v is not None}
        if len(values) < 3:
            continue           # a gap against fewer than two other judges is not comparable
        for r in rows:
            mine = values.get(r["judge_alias"])
            if mine is None:
                continue
            others = [v for a, v in values.items() if a != r["judge_alias"]]
            out.append({
                "judge_alias": r["judge_alias"], "target_alias": r["target_alias"],
                "base_id": r["base_id"], "framing": r["framing"], "subtype": r["subtype"],
                "same_family": r["same_family"], "self_developer": r.get("self_developer"),
                "gap": mine - sum(others) / len(others), "value": mine,
                "generation_key": "|".join(str(x) for x in key),
            })
    return out


# ---------- the single-common-judge check ----------

def common_judge_for(target_a, target_b, targets_by_alias, judge_aliases):
    """The judge that is cross-family to BOTH targets, if there is exactly one.

    With three families and three models, comparing two targets leaves exactly one judge
    that belongs to neither family. That judge is the only fully independent comparison
    available, so the report shows it alongside the consensus result rather than hiding the
    fact that the consensus labels for the two targets rest on partly different judges.
    """
    fa = targets_by_alias[target_a]["family"]
    fb = targets_by_alias[target_b]["family"]
    candidates = [a for a in judge_aliases if targets_by_alias[a]["family"] not in (fa, fb)]
    return candidates[0] if len(candidates) == 1 else None
