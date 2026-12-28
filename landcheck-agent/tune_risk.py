"""Learns the risk score (risk.json) from the team's own decisions, and says honestly how
well it does on farmers it has not seen.

    python tune_risk.py <signals.json> [--write]

signals.json: [{"farmer", "rejected": true/false, "plots": [{"plants_lost", "low_green_lost",
"crowns"}]}] (from plantcover.measure). A farmer is as risky as their riskiest plot. Plain Python, no libraries.
Keep signals.json out of git: it holds farmer codes."""
import json
import math
import os
import random
import sys

KEYS = ("plants_lost", "low_green_lost", "crowns")
# Approve below the cut that splits the team's yes and no best; reject only this much above it,
# because a wrong rejection hurts a farmer. Between the two a person looks. A wider margin means
# more reviews and fewer wrong rejections; at thousands of farmers reviews are what costs time.
REJECT_MARGIN = 0.09


def worst(plots):
    return [max(p[k] for p in plots) for k in KEYS]


def fit(rows, l2=10.0, steps=400, margin=None):
    """Logistic regression on standardized signals (gradient descent, L2 so three signals
    and about a hundred answers can't be over-read)."""
    X, y = [worst(r["plots"]) for r in rows], [1.0 if r["rejected"] else 0.0 for r in rows]
    n, m = len(X), len(KEYS)
    mean = [sum(x[j] for x in X) / n for j in range(m)]
    sd = [max(math.sqrt(sum((x[j] - mean[j]) ** 2 for x in X) / n), 1e-9) for j in range(m)]
    Z = [[(x[j] - mean[j]) / sd[j] for j in range(m)] for x in X]
    w, b = [0.0] * m, 0.0
    for _ in range(steps):
        e = [1 / (1 + math.exp(-(b + sum(w[j] * z[j] for j in range(m))))) - t for z, t in zip(Z, y)]
        w = [w[j] - 1.0 * (sum(e[i] * Z[i][j] for i in range(n)) + l2 * w[j]) / n for j in range(m)]
        b -= sum(e) / n
    out = {"intercept": b, "coef": dict(zip(KEYS, w)), "mean": dict(zip(KEYS, mean)), "sd": dict(zip(KEYS, sd))}
    s = [score(out, r["plots"]) for r in rows]
    cut = max((sum((p >= c) == bool(t) for p, t in zip(s, y)), -abs(c - 0.5), c) for c in [0.40 + 0.01 * k for k in range(21)])[2]
    out["approve_below"], out["reject_above"] = cut, cut + (REJECT_MARGIN if margin is None else margin)
    return out


def score(r, plots):
    """The farmer's risk: the score of their riskiest plot, as the agent works it out."""
    return max(1 / (1 + math.exp(-(r["intercept"] + sum(r["coef"][k] * (p[k] - r["mean"][k]) / r["sd"][k] for k in KEYS))))
               for p in plots)


def side(r, plots):
    s = score(r, plots)
    return "low" if s < r["approve_below"] else "high" if s >= r["reject_above"] else "middle"


def unseen(rows, repeats=20, folds=5, margin=None):
    """{farmer: how often each side came out} with the farmer always left out of the learning."""
    got = {r["farmer"]: {"low": 0, "middle": 0, "high": 0} for r in rows}
    for k in range(repeats):
        order = rows[:]
        random.Random(k).shuffle(order)
        for f in range(folds):
            m = fit([r for i, r in enumerate(order) if i % folds != f], margin=margin)
            for r in order[f::folds]:
                got[r["farmer"]][side(m, r["plots"])] += 1
    return got


def main():
    rows = json.load(open(sys.argv[1], encoding="utf-8"))
    print(f"{len(rows)} farmers, {sum(r['rejected'] for r in rows)} rejected by the team. Farmers left out of the learning:")
    print("  margin | to a person | decided right | wrong approvals | wrong rejections")
    for margin in (0.0, 0.03, 0.06, 0.09, 0.12, 0.16):
        got = unseen(rows, margin=margin)
        t = {(s, x): sum(got[r["farmer"]][s] for r in rows if bool(r["rejected"]) == x) / 20 for s in ("low", "middle", "high") for x in (True, False)}
        low, high, mid = (t[k, True] + t[k, False] for k in ("low", "high", "middle"))
        print(f"  {margin:6.2f} | {mid / len(rows):10.0%}  | {(t['low', False] + t['high', True]) / (low + high):12.0%}  | "
              f"{t['low', True]:4.1f} of {low:4.1f} = {t['low', True] / low:4.0%} | {t['high', False]:4.1f} of {high:4.1f} = {t['high', False] / high:4.0%}")
    if "--write" in sys.argv:
        r = fit(rows)
        r = {"about": f"Learned by tune_risk.py from {len(rows)} team decisions. No farm data in here.",
             **{k: ({a: round(b, 6) for a, b in v.items()} if isinstance(v, dict) else round(v, 6)) for k, v in r.items()}}
        json.dump(r, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "risk.json"), "w"), indent=1)
        print("wrote risk.json:", r)


if __name__ == "__main__":
    main()
