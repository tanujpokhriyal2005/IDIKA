"""Re-runs the land check's decision on saved raw numbers (a results.json from a local run),
old rules (rules_v3) against new rules (landcheck.decide), without Earth Engine.

    python compare_rules.py <results.json> [answers.json] [last_year]

answers.json: [{"name": ..., "truth": "Approve" | "A person checks" | "Flag"}] (optional).
Prints each parcel whose verdict changed and, with answers, the false approvals of both."""
import collections
import json
import sys

import landcheck
import rules_v3

SHORT = {"Approve": "Approve", "A person checks": "Review", "Flag": "Flag"}


def run(results, truth, last_year):
    rows, moved = [], collections.Counter()
    for d in results:
        if d.get("error") or "raw" not in d:
            old = new = "A person checks"
            why = "error"
        else:
            old = rules_v3.decide(d["raw"], last_year)["verdict"]
            out = landcheck.decide(d["raw"], last_year)
            new, why = out["verdict"], "; ".join(w for lvl, w in out["reasons"] if lvl != "ok")
        moved[(old, new)] += 1
        rows.append((d["name"], old, new, truth.get(d["name"]), why))
    return rows, moved


def main():
    results = json.load(open(sys.argv[1], encoding="utf-8"))
    truth = {}
    if len(sys.argv) > 2 and sys.argv[2] != "-":
        truth = {t["name"]: t["truth"] for t in json.load(open(sys.argv[2], encoding="utf-8"))}
    last_year = int(sys.argv[3]) if len(sys.argv) > 3 else 2026
    rows, moved = run(results, truth, last_year)
    print(f"{len(rows)} parcels")
    for k in ("Approve", "A person checks", "Flag"):
        print(f"  {SHORT[k]:8} old {sum(1 for r in rows if r[1] == k):3}   new {sum(1 for r in rows if r[2] == k):3}")
    print("changed:")
    for name, old, new, t, why in rows:
        if old != new:
            print(f"  {name[:40]:40} {SHORT[old]:7} -> {SHORT[new]:7} {('truth ' + SHORT[t]) if t else '':14} {why[:90]}")
    if truth:
        for label, col in (("old", 1), ("new", 2)):
            fa = [r[0] for r in rows if r[col] == "Approve" and r[3] in ("Flag", "A person checks")]
            print(f"false approvals, {label} rules: {len(fa)} {fa}")


if __name__ == "__main__":
    main()
