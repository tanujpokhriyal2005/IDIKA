"""The land check's decision rules as they were in production until the strict-approval
change (December 2026), kept unchanged so test runs can show "old rules -> new rules"
side by side. Not used for the verdict itself."""
from landcheck import FIRST_YEAR, FLAG_M2, FLAG_SHARE, IGNORE_M2, SURE, WET_SHARE, _median, cut_and_regrown, land_type, strong_witnesses, witnesses


def decide(r, last_year):
    """Turns a parcel's yearly numbers into Approve / A person checks / Flag.

    Tested against a hand-checked batch of 47 parcels (Dec 2026). What changed from the first
    version, and why:
    - the 2017-19 baseline is the median, not the best year, so one odd year (2017 has the
      fewest clear images) can't make a clearing appear;
    - a Flag for tree loss needs a second witness (radar, dry-season greenness or Global Forest
      Watch); loss seen by the model alone goes to a person;
    - a large drop in the latest year, confirmed the same way, is flagged as a recent clearing
      (the 'best of the last three years' view hides a clearing in the latest year);
    - built-up growth must last at least two of the last three years, and building outlines
      count only when they really overlap the parcel: bare dry soil is often read as built-up;
    - trees cut that grew back, and changes only along the edge, are notes, not reviews."""
    yrs = {y["year"]: y for y in r["years"]}
    model_trees = {y: (v["m2"].get("trees") or 0) for y, v in yrs.items()}
    dwt = {y: (v.get("dw_trees") or 0) for y, v in yrs.items()}
    # Trees that the model or Dynamic World sees: the model alone misses some orchards
    # (it has read dense canopy as built-up), and Dynamic World alone misses young trees.
    trees = {y: max(model_trees[y], dwt[y]) for y in model_trees}
    built = {y: (v["m2"].get("built") or 0) for y, v in yrs.items()}
    inner = {y: (v["inner_trees"] or 0) for y, v in yrs.items()}
    early = [FIRST_YEAR, FIRST_YEAR + 1, FIRST_YEAR + 2]
    recent = [y for y in (last_year - 2, last_year - 1, last_year) if y in trees]
    model_base = _median(model_trees[y] for y in early)
    # The baseline: trees that were there in 2017-19, by the model or by Meta's 1 m canopy map
    # (Dynamic World's 2017-18 years are too sparse to set it on their own; it is a witness).
    # Only these can count as cleared: trees that grew up later and were removed are not a
    # clearing of the land as it was.
    base = max(model_base, r.get("meta_trees") or 0)
    now = max(trees[y] for y in recent)          # the best recent year: a real clearing stays low
    loss = max(base - now, 0)
    # Edge-only test: possible only where the model itself saw the trees.
    edge_known = model_base >= 0.5 * base if base else True
    inner_loss = max(_median(inner[y] for y in early) - max(inner[y] for y in recent), 0) if edge_known else loss
    drop_year = next((y for y in sorted(trees) if y > FIRST_YEAR and trees[y] <= base - loss / 2
                      and all(trees[z] <= base - loss / 2 for z in trees if z >= y)), None) if loss >= IGNORE_M2 else None
    gfw = r["gfw"] or 0
    covered_y = {y: ((v["m2"].get("covered") or 0) / r["area"] if r["area"] else 0) for y, v in yrs.items()}
    covered = min(covered_y.values()) if covered_y else 0
    # Confidence about trees: the calibrated "trees or not" certainty, averaged over the
    # years the decision rests on (the first three and the last three).
    conf = sum(yrs[y]["cert"] or 0 for y in early + recent) / len(early + recent)
    if r["area"] < 2000:
        conf *= 0.9
    if covered < 0.8:
        conf *= 0.8

    found = []  # (level, reason): flag, review, or ok (a note that doesn't hold the verdict)
    # Buildings come from Google Open Buildings, which has its own confidence per outline.
    if r["bld_inner_n"] and (r["bld_m2"] or 0) >= 50:
        found.append(("flag", f"{r['bld_inner_n']} building outline(s) well inside the parcel "
                              f"({round(r['bld_m2'])} m² in all, building map {r['bld_conf']:.0%} sure)"))
    elif r["bld_inner_n"]:
        found.append(("review", f"a small structure inside the parcel ({round(r['bld_m2'] or 0)} m², building map "
                                f"{r['bld_conf']:.0%} sure): a shed, or a misread?"))
    elif r["bld_n"] and (r["bld_m2"] or 0) >= 50:
        found.append(("review", f"{r['bld_n']} building outline(s) on the edge, {round(r['bld_m2'])} m² inside the parcel "
                                f"(may be the neighbour's)"))
    # Built-up growth that lasts (second-highest of the last three years), not one noisy year.
    lasting_built = sorted(built[y] for y in recent)[-2] if len(recent) >= 2 else 0
    new_built = lasting_built - _median(built[y] for y in early)
    dwb = {y: v.get("dw_built") for y, v in yrs.items()}
    dw_recent = sorted((dwb[y] or 0) for y in recent)[-2] if len(recent) >= 2 else 0
    dw_before = _median(dwb.get(y) for y in (FIRST_YEAR + 1, FIRST_YEAR + 2, FIRST_YEAR + 3)) or 0
    dw_growth = dw_recent - dw_before if any(v is not None for v in dwb.values()) else 0
    # Bare dry soil often looks built-up to the model; new construction needs a building
    # outline or Dynamic World's built-up area growing too.
    if new_built >= 500 and (r["bld_n"] or dw_growth >= 1000):
        found.append(("review", f"built-up area grew by about {round(new_built)} m² since {FIRST_YEAR} "
                                f"(seen in at least two of the last three years)"))

    share = loss / base if base else 0
    before = [y for y in trees if y < drop_year] if drop_year else early
    after = [y for y in trees if y >= drop_year] if drop_year else recent
    radar, green, dwd = witnesses(yrs, before, after)
    wit = strong_witnesses(radar, green, gfw, loss, dwd)
    tall = r.get("meta_trees")
    evidence = []
    # A Flag needs: at least 1,000 m² of trees gone, two independent sources agreeing, and
    # Meta's 1 m map showing those were tall trees (not shrubs). Less than that goes to a
    # person, or is only a note when nothing outside the model agrees.
    if loss >= IGNORE_M2:
        when = f" around {drop_year}" if drop_year else ""
        tall_ok = tall is None or tall >= 0.5 * loss
        if inner_loss < IGNORE_M2 / 2:
            found.append(("review" if loss >= 2 * FLAG_M2 and len(wit) >= 2 else "ok",
                          f"tree cover fell by {round(loss)} m²{when}, only along the edge"))
        elif loss >= FLAG_M2 and len(wit) >= 2 and tall_ok:
            evidence = wit + ([f"Meta 1 m map: {round(tall)} m² of tall trees in 2019"] if tall else [])
            found.append(("flag", f"tree cover fell from {round(base)} m² to {round(now)} m² ({share:.0%}){when} "
                                  f"and has not come back ({'; '.join(wit)})"))
        elif loss >= FLAG_M2 and len(wit) >= 2:
            found.append(("review", f"vegetation fell by about {round(loss)} m²{when}, but Meta's 1 m map shows only "
                                    f"{round(tall)} m² of trees taller than 3 m in 2019: shrubs or young plants?"))
        elif wit and (loss >= FLAG_M2 or share >= FLAG_SHARE):
            found.append(("review", f"tree cover may have fallen by about {round(loss)} m²{when}; only one source "
                                    f"agrees ({wit[0]})"))
        elif loss >= FLAG_M2 and tall is not None and tall >= 0.5 * loss:
            # Meta's map saw these tall trees around 2019 and they are not there now: a person looks.
            found.append(("review", f"Meta's 1 m map shows {round(tall)} m² of tall trees around 2019, and the model sees "
                                    f"about {round(loss)} m² less tree cover now{when}; radar and Dynamic World don't confirm"))
        else:
            found.append(("ok", f"the model alone sees about {round(loss)} m² less tree cover{when}; "
                                f"nothing else (radar, Dynamic World, dry-season greenness) confirms it"))

    # A clearing in the latest year: compared with the three years before it.
    prev = [y for y in (last_year - 3, last_year - 2, last_year - 1) if y in trees]
    recent_drop = (_median(trees[y] for y in prev) - trees[last_year]) if prev and last_year in trees else 0
    recent_drop = min(recent_drop, base)  # only trees that were already there in 2017-19
    if (not any(l == "flag" for l, _ in found) and covered_y.get(last_year, 0) >= 0.8
            and (recent_drop >= FLAG_M2 or (recent_drop >= IGNORE_M2 and recent_drop >= FLAG_SHARE * max(trees[y] for y in prev)))):
        prev_inner = _median(inner[y] for y in prev)
        r_radar, r_green, r_dw = witnesses(yrs, prev, [last_year])
        steady = min(trees[y] for y in prev) >= 0.6 * max(trees[y] for y in prev)
        r_wit = strong_witnesses(r_radar, r_green, 0, recent_drop, r_dw)
        r_tall_ok = tall is None or tall >= 0.5 * recent_drop
        if prev_inner - inner[last_year] < IGNORE_M2 / 2:
            found.append(("ok", f"tree cover fell by {round(recent_drop)} m² in {last_year}, only along the edge"))
        elif recent_drop >= FLAG_M2 and len(r_wit) >= 2 and r_tall_ok:
            evidence = r_wit + ([f"Meta 1 m map: {round(tall)} m² of tall trees in 2019"] if tall else [])
            found.append(("flag", f"trees cleared recently: about {round(recent_drop)} m² gone in {last_year} compared "
                                  f"with {prev[0]}–{prev[-1]} ({'; '.join(r_wit)})"))
        elif len(r_wit) >= 2:
            found.append(("review", f"vegetation fell by about {round(recent_drop)} m² in {last_year}, but Meta's 1 m map "
                                    f"shows few trees taller than 3 m: shrubs or young plants?"))
        elif r_wit and steady:
            found.append(("review", f"tree cover may have dropped by about {round(recent_drop)} m² in {last_year}; only one "
                                    f"source agrees ({r_wit[0]})"))
        else:
            found.append(("ok", f"the model's tree area moves a lot from year to year here (crops or young plants); "
                                f"its {last_year} drop is not confirmed by radar or dry-season greenness"))

    harvest = None
    if loss < IGNORE_M2:
        harvest = cut_and_regrown(trees, {y: v.get("vh") for y, v in yrs.items()}, gfw)
        if harvest:
            y, dip, peak, back, radar_h = harvest
            found.append(("ok", f"trees cut around {y} (about {round(dip)} m²) and grown back by {back}: "
                                f"looks like a plantation harvest, the trees are there again"))
    if gfw >= FLAG_M2 and loss < IGNORE_M2 and not harvest:
        found.append(("review", f"Global Forest Watch records {round(gfw)} m² of loss since 2017 that the agent doesn't see"))

    # Water and river beds: under water for a real part of the time.
    wet = {y: (v.get("wet") or 0) for y, v in yrs.items()}
    wet_share = sum(wet.values()) / len(wet)
    land, land_now = land_type(yrs, last_year - 1), land_type(yrs, last_year)
    river = wet_share >= WET_SHARE
    for t in (land, land_now):
        if river and t["type"] in ("water", "bare"):
            t["name"] = "Water / river bed"
    if river or land_now["type"] == "water":
        wet_years = sum(1 for v in wet.values() if v >= WET_SHARE)
        found.append(("review", f"water or river bed, not farmland: under water about {wet_share:.0%} of the time since "
                                f"{FIRST_YEAR} ({wet_years} of {len(wet)} years wet at least a quarter of the year); "
                                f"{last_year} so far: under water {wet[last_year]:.0%} of the time"))

    notes = [(l, w) for l, w in found if l == "ok"]
    found = [(l, w) for l, w in found if l != "ok"]
    building_flag = any(l == "flag" and "building" in w for l, w in found)
    if building_flag:
        verdict = "Flag"
    elif any(l == "flag" for l, _ in found):
        verdict = "Flag" if conf >= SURE else "A person checks"
        if conf < SURE:
            found.append(("review", f"confidence only {conf:.0%}, so it is not flagged automatically"))
    elif found:
        verdict = "A person checks"
    elif conf >= SURE:
        verdict, found = "Approve", [("ok", "no lasting tree loss and no building inside")]
    else:
        verdict, found = "A person checks", [("review", f"nothing found, but confidence only {conf:.0%}")]
    sources = {"model_trees": model_trees, "dw_trees": dwt,
               "dry_green": {y: v.get("dry_green") for y, v in yrs.items()}, "meta_trees": r.get("meta_trees")}
    if building_flag:
        evidence = [f"Google building outline(s) inside the parcel ({round(r['bld_m2'])} m²)"] + evidence
    elif verdict != "Flag":
        evidence = []
    return {**sources, "evidence": evidence, "verdict": verdict, "reasons": found + notes, "confidence": conf, "trees": trees, "built": built,
            "base": base, "now": now, "loss": loss, "drop_year": drop_year, "gfw": gfw, "covered": covered,
            "land": land, "land_now": land_now, "wet": wet, "vh": {y: v.get("vh") for y, v in yrs.items()}}
