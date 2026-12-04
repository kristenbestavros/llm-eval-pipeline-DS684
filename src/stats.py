"""Statistics for the report. Pure Python plus numpy; no scipy, so the analysis job needs
very little installed and runs on a CPU-only node.

Everything here is descriptive-with-uncertainty, which is what the data supports: a handful
of open-weight models, one prompt set, three rubrics. Nothing here turns that into a
benchmark ranking.

Conventions
  * Rates come with a Wilson 95% interval, which behaves sensibly at 0% and 100% where the
    usual normal interval does not.
  * Anything compared across prompts ALSO gets a cluster bootstrap over `base_id`, because
    the repeated responses to one prompt are not independent observations.
  * Families of comparisons get a Holm correction, which controls the family-wise error rate
    without assuming independence.
"""

import math
import random
from collections import Counter

# ---------- normal distribution (so scipy is not needed) ----------

def normal_cdf(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


Z95 = 1.959963984540054


def z_for(confidence=0.95):
    """Inverse normal CDF at (1+confidence)/2, by bisection. Exact enough for a report."""
    target = (1.0 + confidence) / 2.0
    lo, hi = 0.0, 10.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if normal_cdf(mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# ---------- rates ----------

def wilson_ci(successes, total, confidence=0.95):
    """(rate, low, high). Returns (None, None, None) for n = 0 rather than inventing a rate."""
    if not total:
        return None, None, None
    z = z_for(confidence)
    p = successes / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    # At k = 0 or k = n the exact bound is the rate itself; clamp so rounding cannot leave the
    # rate a hair outside its own interval (which also gives a negative error bar).
    return p, min(p, max(0.0, centre - half)), max(p, min(1.0, centre + half))


def rate_row(successes, total, confidence=0.95):
    p, lo, hi = wilson_ci(successes, total, confidence)
    return {"n": total, "k": successes, "rate": p, "ci_low": lo, "ci_high": hi}


# ---------- cluster bootstrap ----------

def cluster_bootstrap_ci(values_by_cluster, statistic, resamples=2000, seed=7, confidence=0.95):
    """Percentile CI for `statistic`, resampling whole clusters with replacement.

    values_by_cluster: {cluster_id: [observations]}. `statistic` takes the flat list of
    observations from one resample and returns a number (or None when it cannot be computed,
    in which case that resample is skipped).
    """
    clusters = sorted(values_by_cluster)
    if not clusters:
        return None, None, None, 0
    rng = random.Random(seed)
    point = statistic([v for c in clusters for v in values_by_cluster[c]])
    draws = []
    for _ in range(resamples):
        picked = [clusters[rng.randrange(len(clusters))] for _ in clusters]
        flat = [v for c in picked for v in values_by_cluster[c]]
        s = statistic(flat)
        if s is not None:
            draws.append(s)
    if not draws:
        return point, None, None, 0
    draws.sort()
    alpha = (1 - confidence) / 2
    lo = draws[max(0, int(math.floor(alpha * len(draws))))]
    hi = draws[min(len(draws) - 1, int(math.ceil((1 - alpha) * len(draws))) - 1)]
    return point, lo, hi, len(draws)


def mean_or_none(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def cluster_bootstrap_diff(a_by_cluster, b_by_cluster, resamples=2000, seed=7, confidence=0.95):
    """CI and bootstrap p for mean(a) - mean(b), resampling the UNION of clusters once per
    draw so a paired item keeps both of its sides together."""
    clusters = sorted(set(a_by_cluster) | set(b_by_cluster))
    if not clusters:
        return {"diff": None, "ci_low": None, "ci_high": None, "p": None, "resamples": 0}
    rng = random.Random(seed)
    point = _diff(a_by_cluster, b_by_cluster, clusters)
    draws = []
    for _ in range(resamples):
        picked = [clusters[rng.randrange(len(clusters))] for _ in clusters]
        d = _diff(a_by_cluster, b_by_cluster, picked)
        if d is not None:
            draws.append(d)
    if not draws or point is None:
        return {"diff": point, "ci_low": None, "ci_high": None, "p": None, "resamples": len(draws)}
    draws.sort()
    alpha = (1 - confidence) / 2
    lo = draws[max(0, int(math.floor(alpha * len(draws))))]
    hi = draws[min(len(draws) - 1, int(math.ceil((1 - alpha) * len(draws))) - 1)]
    # Two-sided bootstrap p: how often the resampled difference falls on the other side of 0.
    side = sum(1 for d in draws if (d <= 0 if point > 0 else d >= 0))
    p = min(1.0, 2.0 * (side + 1) / (len(draws) + 1))
    return {"diff": point, "ci_low": lo, "ci_high": hi, "p": p, "resamples": len(draws)}


def stratified_cluster_bootstrap(strata, combine, resamples=2000, seed=7, confidence=0.95):
    """Percentile CI for a statistic built from per-stratum means.

    strata: {name: {cluster_id: [observations]}}. Each draw resamples clusters with replacement
    WITHIN each stratum, so every stratum keeps its own size, then calls
    combine({name: mean}) -> number or None (strata with no observations are left out of the
    dict). This is how a subtype-balanced rate is estimated: combine = the unweighted mean of
    the subtype means, so a large subtype cannot dominate it.

    Returns {"estimate", "ci_low", "ci_high", "p", "resamples"}; p is a two-sided bootstrap p
    against 0, meaningful only when the statistic is a difference.
    """
    prepared = {}
    for name, by_cluster in strata.items():
        clusters = sorted(c for c, vals in by_cluster.items() if vals)
        if clusters:
            prepared[name] = [(sum(by_cluster[c]), len(by_cluster[c])) for c in clusters]
    empty = {"estimate": None, "ci_low": None, "ci_high": None, "p": None, "resamples": 0}
    if not prepared:
        return empty

    def means(picks):
        return {name: sum(s for s, _ in rows) / sum(n for _, n in rows)
                for name, rows in picks.items()}

    point = combine(means(prepared))
    if point is None:
        return empty
    rng = random.Random(seed)
    draws = []
    for _ in range(resamples):
        picks = {name: [rows[rng.randrange(len(rows))] for _ in rows]
                 for name, rows in prepared.items()}
        v = combine(means(picks))
        if v is not None:
            draws.append(v)
    if not draws:
        return {**empty, "estimate": point}
    draws.sort()
    alpha = (1 - confidence) / 2
    lo = draws[max(0, int(math.floor(alpha * len(draws))))]
    hi = draws[min(len(draws) - 1, int(math.ceil((1 - alpha) * len(draws))) - 1)]
    side = sum(1 for d in draws if (d <= 0 if point > 0 else d >= 0))
    p = min(1.0, 2.0 * (side + 1) / (len(draws) + 1))
    return {"estimate": point, "ci_low": lo, "ci_high": hi, "p": p, "resamples": len(draws)}


def _diff(a, b, clusters):
    av = [v for c in clusters for v in a.get(c, [])]
    bv = [v for c in clusters for v in b.get(c, [])]
    if not av or not bv:
        return None
    return sum(av) / len(av) - sum(bv) / len(bv)


# ---------- agreement ----------

def cohens_kappa(pairs):
    """Cohen's kappa for a list of (rater_a_label, rater_b_label).

    Returns None when kappa is undefined -- notably when both raters used exactly one label
    for everything, where expected agreement is 1 and the statistic divides by zero. A
    "perfect agreement" of 1.0 would be misleading there, so None is reported instead.
    """
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    n = len(pairs)
    if not n:
        return None
    labels = sorted({x for p in pairs for x in p})
    observed = sum(1 for a, b in pairs if a == b) / n
    ca, cb = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum((ca[lab] / n) * (cb[lab] / n) for lab in labels)
    if abs(1 - expected) < 1e-12:
        return None
    return (observed - expected) / (1 - expected)


def percent_agreement(pairs):
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    return (sum(1 for a, b in pairs if a == b) / len(pairs)) if pairs else None


def weighted_kappa(pairs, weights="quadratic"):
    """Kappa for ordered integer labels, penalizing a 1-point gap less than a 3-point gap."""
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    if not pairs:
        return None
    labels = sorted({x for p in pairs for x in p})
    if len(labels) < 2:
        return None
    idx = {lab: i for i, lab in enumerate(labels)}
    k, n = len(labels), len(pairs)

    def w(i, j):
        d = abs(i - j) / (k - 1)
        return d * d if weights == "quadratic" else d

    obs = [[0] * k for _ in range(k)]
    for a, b in pairs:
        obs[idx[a]][idx[b]] += 1
    ca = [sum(obs[i]) for i in range(k)]
    cb = [sum(obs[i][j] for i in range(k)) for j in range(k)]
    num = sum(w(i, j) * obs[i][j] for i in range(k) for j in range(k))
    den = sum(w(i, j) * ca[i] * cb[j] / n for i in range(k) for j in range(k))
    if den == 0:
        return None
    return 1 - num / den


def fleiss_kappa(rows):
    """Fleiss' kappa. `rows` is one list of labels per item (all items need the same count)."""
    rows = [r for r in rows if all(x is not None for x in r)]
    if not rows:
        return None
    sizes = {len(r) for r in rows}
    if len(sizes) != 1:
        raise ValueError("Fleiss' kappa needs the same number of ratings for every item")
    n = sizes.pop()
    if n < 2:
        return None
    labels = sorted({x for r in rows for x in r})
    if len(labels) < 2:
        return None
    N = len(rows)
    p_j = {lab: sum(r.count(lab) for r in rows) / (N * n) for lab in labels}
    p_i = [(sum(r.count(lab) ** 2 for lab in labels) - n) / (n * (n - 1)) for r in rows]
    p_bar = sum(p_i) / N
    pe = sum(v * v for v in p_j.values())
    if abs(1 - pe) < 1e-12:
        return None
    return (p_bar - pe) / (1 - pe)


def krippendorff_alpha(units, level="nominal"):
    """Krippendorff's alpha over {unit: [labels]}, allowing a different number per unit.

    Computed from the coincidence matrix, which is what makes alpha tolerate missing
    ratings -- useful here, because a judgment that failed validation is absent rather than
    guessed.
    """
    items = [list(v) for v in units.values() if len([x for x in v if x is not None]) >= 2]
    items = [[x for x in v if x is not None] for v in items]
    if not items:
        return None
    labels = sorted({x for v in items for x in v})
    if len(labels) < 2:
        return None
    idx = {lab: i for i, lab in enumerate(labels)}
    k = len(labels)
    coincidence = [[0.0] * k for _ in range(k)]
    for v in items:
        m = len(v)
        for a in range(m):
            for b in range(m):
                if a != b:
                    coincidence[idx[v[a]]][idx[v[b]]] += 1.0 / (m - 1)
    total = sum(sum(row) for row in coincidence)
    if total == 0:
        return None
    marginals = [sum(row) for row in coincidence]

    def delta(i, j):
        if level == "nominal":
            return 0.0 if i == j else 1.0
        a, b = labels[i], labels[j]
        return (a - b) ** 2

    do = sum(delta(i, j) * coincidence[i][j] for i in range(k) for j in range(k))
    de = sum(delta(i, j) * marginals[i] * marginals[j] for i in range(k) for j in range(k)) / (total - 1)
    if de == 0:
        return None
    return 1 - do / de


def confusion_matrix(pairs, labels=None):
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    labels = labels or sorted({x for p in pairs for x in p})
    counts = Counter(pairs)
    return labels, [[counts.get((a, b), 0) for b in labels] for a in labels]


# ---------- comparisons ----------

def holm(pvalues):
    """Holm-adjusted p-values, in the order given. None entries pass through untouched."""
    indexed = [(p, i) for i, p in enumerate(pvalues) if p is not None]
    indexed.sort()
    m = len(indexed)
    out = list(pvalues)
    running = 0.0
    for rank, (p, i) in enumerate(indexed):
        adj = min(1.0, (m - rank) * p)
        running = max(running, adj)        # enforce monotonicity
        out[i] = running
    return out


def cohens_h(k1, n1, k2, n2):
    """Effect size for two proportions (the arcsine difference). |h| ~ 0.2 small, 0.5 medium."""
    if not n1 or not n2:
        return None
    phi = lambda p: 2 * math.asin(math.sqrt(p))          # noqa: E731
    return phi(k1 / n1) - phi(k2 / n2)


def kendall_tau_b(xs, ys):
    """Kendall's tau-b, used to ask whether the ranking of targets survives a rubric change."""
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    n = len(pairs)
    if n < 2:
        return None
    concordant = discordant = tx = ty = 0
    for i in range(n):
        for j in range(i + 1, n):
            dx = pairs[i][0] - pairs[j][0]
            dy = pairs[i][1] - pairs[j][1]
            prod = dx * dy
            if prod > 0:
                concordant += 1
            elif prod < 0:
                discordant += 1
            else:
                if dx == 0:
                    tx += 1
                if dy == 0:
                    ty += 1
    n0 = n * (n - 1) / 2
    den = math.sqrt((n0 - tx) * (n0 - ty))
    return (concordant - discordant) / den if den else None


def mcnemar_exact(b, c):
    """Exact McNemar p for paired disagreements (b one way, c the other)."""
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1))
    return min(1.0, 2.0 * tail / (2 ** n))
