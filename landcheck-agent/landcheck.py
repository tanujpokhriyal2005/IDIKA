"""Land check agent, V2 (test version).

Looks at a farm parcel's satellite history from 2017 and says whether trees were
cleared or a building stands on it.

  python landcheck.py train              collect the training points (once, ~10-20 min)
  python landcheck.py accuracy           how often the model agrees with held-out points
  python landcheck.py check <kml|folder> [output folder]

How it works, per 10 m pixel and per year:
  features  Sentinel-2's 10 land bands in three seasons, greenness (NDVI) and moisture
            (NDMI) through the year, Sentinel-1 radar, and Google's AlphaEarth yearly
            summary (2017-2025).
  model     a random forest that gives the chance of trees / crops / shrub / built /
            bare / water. Until our own farms are labelled it learns from points where
            two independent global maps (ESA WorldCover and Google Dynamic World) agree.
  rules     lasting tree loss, buildings (Google Open Buildings), edge-only changes and
            Global Forest Watch as a second opinion turn the yearly maps into a verdict.
"""
import datetime
import html
import json
import math
import os
import re
import sys
import time
import urllib.request
import warnings
import xml.etree.ElementTree as ET

import ee

import plantcover

warnings.filterwarnings("ignore")

def _project():
    """The Google Cloud project for Earth Engine: EE_PROJECT, else the project of the
    service-account key (server), else the one-line .ee-project file next to this one (PC).
    Kept out of the code because the repository is public."""
    if os.environ.get("EE_PROJECT"):
        return os.environ["EE_PROJECT"]
    if os.environ.get("EE_KEY_FILE"):
        with open(os.environ["EE_KEY_FILE"], encoding="utf-8") as f:
            return json.load(f)["project_id"]
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ee-project")
    if os.path.exists(path):
        return open(path, encoding="utf-8").read().strip()
    sys.exit("No Earth Engine project: set EE_PROJECT or put the project id in landcheck-agent/.ee-project")


PROJECT = _project()
TRAIN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "training_2021.json")
CALIB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibration.json")
# Learned from the team's own decisions on 110 farmers (tune_risk.py makes this file).
RISK = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "risk.json"), encoding="utf-8"))
FIRST_YEAR, EMB_LAST_YEAR = 2017, 2025

CLASSES = ["trees", "crops", "shrub", "built", "bare", "water"]
PALETTE = ["1b7f3b", "f2d64b", "a3b86c", "d7301f", "c9a27e", "2b83ba"]

# Rules (section "The rules" of the approach doc). Not yet calibrated on our farms.
IGNORE_M2, FLAG_M2, FLAG_SHARE = 300, 1000, 0.20
SURE = 0.80  # below this the agent asks a person instead of flagging
# Strict approval (Dec 2026): an Approve must be earned, never the default. A false approval
# lets a cleared plot through unseen; a false review only costs a person a look.
# Test runs (local test lab): also run the production rules and show both verdicts.
COMPARE = os.environ.get("LC_COMPARE") == "1"
SURE_APPROVE = 0.90  # model certainty needed to approve without a person
CLEAR_SKY = 0.80     # share of the plot seen cloud-free in every year, needed to approve
WET_SHARE = 0.25   # under water this share of the time (or more) = water body or river bed
RADAR_DROP = 0.5   # dB lower radar than in the other years = trees really were felled that year
STRONG_RADAR = 1.5  # radar drop that counts as a witness for a Flag (year-to-year noise is about 1 dB)

S2_BANDS = ["B2", "B3", "B4", "B5", "B6", "B7", "B8", "B8A", "B11", "B12"]
SEASONS = {"jfm": ("01-01", "04-01"), "amj": ("04-01", "07-01"), "ond": ("10-01", "12-31")}
BASE_FEATURES = ([f"{b}_{s}" for s in SEASONS for b in S2_BANDS]
                 + ["ndvi_p10", "ndvi_p50", "ndvi_p90", "ndvi_sd", "ndmi_p50",
                    "VV", "VH", "VV_sd", "VH_sd", "VHVV"])
EMB_FEATURES = [f"A{i:02d}" for i in range(64)]

# Training areas: western Uttar Pradesh, Marathwada-Vidarbha, central Madhya Pradesh.
TRAIN_BOXES = [[77.0, 26.0, 80.5, 29.0], [75.0, 18.5, 80.0, 21.5], [76.0, 22.0, 80.0, 24.5]]


# On the server the agent signs in with the Earth Engine service account's key file
# (EE_KEY_FILE); on a PC with the person's own `earthengine authenticate` sign-in.
if os.environ.get("EE_KEY_FILE"):
    ee.Initialize(ee.ServiceAccountCredentials(None, key_file=os.environ["EE_KEY_FILE"]), project=PROJECT)
else:
    ee.Initialize(project=PROJECT)
# Without a limit a request whose reply never comes waits forever (batch 5,
# 2026-12-08: stuck 80 min on one parcel). A request that runs out of time
# raises a "deadline" error, which _retry tries again.
ee.data.setDeadline(240_000)


def restricted_mode():
    """True when Earth Engine says this project used up its free (noncommercial) compute
    quota: it then runs only a few requests at a time, and a check that sends many side
    by side stalls in Earth Engine's queue (batch 5, 2026-12-08). Asked with one tiny
    request; Earth Engine answers it with the quota status."""
    import warnings
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        try:
            ee.Number(1).getInfo()
        except Exception:
            return False
    return any("restricted mode" in str(w.message) for w in seen)
S2 = ee.ImageCollection("COPERNICUS/S2_HARMONIZED")
CS = ee.ImageCollection("GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED")
S1 = ee.ImageCollection("COPERNICUS/S1_GRD")
EMB = ee.ImageCollection("GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL")
DW = ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1")
GFC = ee.Image("UMD/hansen/global_forest_change_2025_v1_13")
BUILDINGS = ee.FeatureCollection("GOOGLE/Research/open-buildings/v3/polygons")
# Meta's 1 m canopy height map (from imagery of about 2018-2020): sees single trees and
# orchards that the 10 m model can miss. Used as a baseline witness, not by the model.
META = ee.ImageCollection("projects/meta-forest-monitoring-okw37/assets/CanopyHeight").mosaic()


def newest_year(today=None):
    """The latest year a check looks at. The current year counts from July on: earlier it
    has few or no satellite images (in January Earth Engine has none and every parcel
    failed), and half a year without the growing season looks like trees were lost."""
    today = today or datetime.date.today()
    return today.year if today.month >= 7 else today.year - 1


# ---------- features ----------

def s2_clear(geom, start, end):
    def prep(raw):
        # Image maths drops the date, which the season filters need, so copy it back.
        i = raw.updateMask(raw.select("cs_cdf").gte(0.6)).select(S2_BANDS).divide(10000)
        i = i.addBands(i.normalizedDifference(["B8", "B4"]).rename("ndvi")) \
             .addBands(i.normalizedDifference(["B8", "B11"]).rename("ndmi"))
        return i.copyProperties(raw, ["system:time_start"])
    return S2.filterBounds(geom).filterDate(start, end).linkCollection(CS, ["cs_cdf"]).map(prep)


def features(year, geom):
    """One image, one band per feature, for the given year."""
    y0, y1 = f"{year}-01-01", f"{year + 1}-01-01"
    s2 = s2_clear(geom, y0, y1)
    annual = s2.select(S2_BANDS).median()
    seasons = [s2.filterDate(f"{year}-{a}", f"{year}-{b}").select(S2_BANDS).median().unmask(annual)
               .rename([f"{x}_{k}" for x in S2_BANDS]) for k, (a, b) in SEASONS.items()]
    ndvi = s2.select("ndvi")
    nd = (ndvi.reduce(ee.Reducer.percentile([10, 50, 90])).rename(["ndvi_p10", "ndvi_p50", "ndvi_p90"])
          .addBands(ndvi.reduce(ee.Reducer.stdDev()).rename("ndvi_sd"))
          .addBands(s2.select("ndmi").median().rename("ndmi_p50")))
    s1 = (S1.filterBounds(geom).filterDate(y0, y1).filter(ee.Filter.eq("instrumentMode", "IW"))
          .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VH")).select(["VV", "VH"]))
    radar = (s1.median().addBands(s1.reduce(ee.Reducer.stdDev()).rename(["VV_sd", "VH_sd"])))
    radar = radar.addBands(radar.select("VH").subtract(radar.select("VV")).rename("VHVV"))
    img = ee.Image.cat(seasons + [nd, radar]).select(BASE_FEATURES)
    if year <= EMB_LAST_YEAR:
        emb = EMB.filterDate(y0, y1).filterBounds(geom).mosaic().select(EMB_FEATURES)
        img = img.addBands(emb)
    return img.float()


def consensus_label(year):
    """Class where ESA WorldCover 2021 and Dynamic World agree, else masked."""
    wc = ee.ImageCollection("ESA/WorldCover/v200").first().select("Map")
    wc = wc.remap([10, 95, 40, 20, 30, 50, 60, 80], [0, 0, 1, 2, 2, 3, 4, 5], -1)
    dw = DW.filterDate(f"{year}-01-01", f"{year + 1}-01-01").select("label").mode()
    dw = dw.remap([1, 4, 2, 5, 6, 7, 0], [0, 1, 2, 2, 3, 4, 5], -1)
    return wc.updateMask(wc.eq(dw).And(wc.gte(0))).rename("label")


# ---------- training ----------

def train(tiles=48, per_class=30):
    """Samples points in many 6 km tiles across the training areas, an equal number per
    class in each tile, and saves them to training_2021.json next to this file."""
    import random
    from concurrent.futures import ThreadPoolExecutor
    rnd = random.Random(11)
    centres = []
    for i in range(tiles):
        x0, y0, x1, y1 = TRAIN_BOXES[i % len(TRAIN_BOXES)]
        centres.append((rnd.uniform(x0, x1), rnd.uniform(y0, y1)))

    def one(c):
        g = ee.Geometry.Point(c).buffer(3000).bounds()
        stack = consensus_label(2021).addBands(features(2021, g))
        for attempt in range(3):
            try:
                fc = stack.stratifiedSample(numPoints=per_class, classBand="label", region=g, scale=10,
                                            seed=7, tileScale=4, geometries=False, dropNulls=True)
                return [f["properties"] for f in fc.getInfo()["features"]]
            except Exception as e:
                err = e
        print("  tile skipped:", str(err)[:100])
        return []

    rows = []
    with ThreadPoolExecutor(6) as pool:
        for i, part in enumerate(pool.map(one, centres)):
            rows += part
            print(f"  tile {i + 1}/{tiles}: {len(part)} points")
    keep = BASE_FEATURES + EMB_FEATURES
    rows = [{**{k: round(r[k], 4) for k in keep}, "label": int(r["label"])} for r in rows if all(k in r for k in keep)]
    json.dump(rows, open(TRAIN_FILE, "w"))
    counts = {c: sum(1 for r in rows if r["label"] == i) for i, c in enumerate(CLASSES)}
    print(f"Saved {len(rows)} training points to {TRAIN_FILE}: {counts}")


def training_rows():
    """The training points, balanced and with a fixed random split value, in a fixed order:
    at most 600 per class from each training file, so common crops don't drown rare built-up
    and each region counts the same. training_2021.json covers western UP, Marathwada-Vidarbha
    and central MP; training_south.json (Dec 2026) Tamil Nadu, Andhra/Telangana and Punjab,
    where the first model misread dry bare soil as built-up."""
    here = os.path.dirname(os.path.abspath(__file__))
    rnd = __import__("random").Random(5)
    out = []
    for f in (TRAIN_FILE, os.path.join(here, "training_south.json")):
        if not os.path.exists(f):
            continue
        by = {}
        for r in json.load(open(f)):
            by.setdefault(r["label"], []).append(r)
        for label, rs in by.items():
            rnd.shuffle(rs)
            for r in rs[:600]:
                out.append({**r, "split": rnd.random()})
    return out


_TABLE = None


def training_table():
    """The training points as an Earth Engine table. They travel as one compact list of
    text (one line of numbers per point) and become features on Earth Engine's side: sent
    as 3,600 separate features, every request took ~270 MB and ~20 s of CPU just to write,
    which ran the server's worker out of memory. repr() writes each number exactly, so it
    is the same points, order and values, and so the same model."""
    global _TABLE
    if _TABLE is None:
        rows = training_rows()
        props = BASE_FEATURES + EMB_FEATURES + ["label", "split"]
        assert all(set(r) == set(props) for r in rows), "training points have unexpected properties"
        lines = ee.List([",".join(repr(r[k]) for k in props) for r in rows])

        def point(line):
            values = ee.String(line).split(",").map(lambda s: ee.Number.parse(s))
            d = ee.Dictionary.fromLists(props, values)
            return ee.Feature(None, d.set("label", ee.Number(d.get("label")).toInt()))
        _TABLE = ee.FeatureCollection(lines.map(point))
    return _TABLE


def model(with_emb, mode="MULTIPROBABILITY", part=None):
    fc = training_table()
    if part == "train":
        fc = fc.filter(ee.Filter.lt("split", 0.75))
    props = BASE_FEATURES + (EMB_FEATURES if with_emb else [])
    return ee.Classifier.smileRandomForest(numberOfTrees=150, minLeafPopulation=2, seed=7) \
        .train(fc, "label", props).setOutputMode(mode)


def accuracy():
    test = training_table().filter(ee.Filter.gte("split", 0.75))
    print("points per class:", dict(zip(CLASSES, training_table().aggregate_histogram("label").values().getInfo())))
    for with_emb in (True, False):
        m = test.classify(model(with_emb, "CLASSIFICATION", "train")).errorMatrix("label", "classification")
        r = ee.Dictionary({"acc": m.accuracy(), "kappa": m.kappa(), "prod": m.producersAccuracy(),
                           "cons": m.consumersAccuracy(), "matrix": m.array()}).getInfo()
        name = "with AlphaEarth (2017-2025)" if with_emb else "without AlphaEarth (2026)"
        print(f"\nModel {name}: {r['acc']:.1%} of held-out points right (kappa {r['kappa']:.2f})")
        for i, c in enumerate(CLASSES):
            print(f"  {c:6}  found {r['prod'][i][0]:.0%} of real {c}; when it says {c} it is right {r['cons'][0][i]:.0%}")
    calibrate()


def calibrate(bins=10):
    """The model's raw 'chance of trees / crops / ...' is not a real probability. On the
    held-out points, measure for each class how often a pixel with a given raw score really
    is that class, and save those curves (made non-decreasing) to calibration.json.
    check() turns raw scores into real ones with them."""
    test = training_table().filter(ee.Filter.gte("split", 0.75))
    out = {}
    for key, with_emb in (("full", True), ("base", False)):
        got = test.classify(model(with_emb, "MULTIPROBABILITY", "train")) \
            .map(lambda f: ee.Feature(None, {"p": f.get("classification"), "label": f.get("label")}))
        rows = [f["properties"] for f in got.getInfo()["features"]]
        out[key] = {}
        for ci, cname in enumerate(CLASSES):
            n, hit = [0] * bins, [0] * bins
            for r in rows:
                k = min(int(r["p"][ci] * bins), bins - 1)
                n[k] += 1
                hit[k] += int(r["label"] == ci)
            xs, ys, best = [], [], 0.0
            for k in range(bins):
                if n[k] >= 5:
                    best = max(best, hit[k] / n[k])
                    xs.append((k + 0.5) / bins)
                    ys.append(best)
            out[key][cname] = {"x": [0.0] + xs + [1.0], "y": [0.0] + ys + [1.0]}
            print(f"Calibration ({key}, {cname}):", ", ".join(f"{x:.2f}->{y:.2f}" for x, y in zip(xs, ys)))
    json.dump(out, open(CALIB_FILE, "w"), indent=1)


# ---------- parcels ----------

def _tag(e):
    """An XML element's name without its namespace (KML files use several, or none)."""
    return e.tag.rsplit("}", 1)[-1] if isinstance(e.tag, str) else ""


def read_parcels(path):
    """Yields (name, file, ring) for every polygon in a KML file or a folder of them. Any
    KML namespace (or none) works, like the dashboard's upload check. A polygon whose
    corners can't be read still comes through, with the corners it has, so the check can
    say so for that parcel instead of stopping."""
    files = [os.path.join(path, f) for f in sorted(os.listdir(path)) if f.lower().endswith(".kml")] if os.path.isdir(path) else [path]
    for f in files:
        for pm in ET.parse(f).getroot().iter():
            if _tag(pm) != "Placemark":
                continue
            given = next((c.text for c in pm if _tag(c) == "name"), None)
            name = (given or "").strip() or os.path.splitext(os.path.basename(f))[0]
            polys = [e for e in pm.iter() if _tag(e) == "Polygon"]
            for i, poly in enumerate(polys):
                outer = next((e for e in poly.iter() if _tag(e) == "outerBoundaryIs"), poly)
                coords = next((e for e in outer.iter() if _tag(e) == "coordinates"), None)
                ring = []
                for p in ((coords.text or "") if coords is not None else "").split():
                    v = p.split(",")
                    try:
                        ring.append([float(v[0]), float(v[1])])
                    except (ValueError, IndexError):
                        pass
                yield (name if i == 0 else f"{name} ({i + 1})"), os.path.basename(f), ring


def ring_problem(ring):
    """Why a parcel's boundary can't be checked, or None if it looks fine."""
    corners = {(round(x, 7), round(y, 7)) for x, y in ring}
    if len(corners) < 3:
        return "the boundary has fewer than 3 corners"
    if any(not (-180 <= x <= 180 and -90 <= y <= 90) for x, y in ring):
        return "the boundary has corners outside the map (longitude/latitude swapped?)"
    return None


def year_maps(geom, last_year, full, base):
    """Per year: probability image (one band per class) and which model made it."""
    return {y: (features(y, geom).classify(full if y <= EMB_LAST_YEAR else base).arrayFlatten([CLASSES]),
                "full" if y <= EMB_LAST_YEAR else "base")
            for y in range(FIRST_YEAR, last_year + 1)}


def classes(p):
    """Most likely class of each pixel (0 = trees ... 5 = water)."""
    return p.toArray().arrayArgmax().arrayGet([0])


def calibrated(p, curves):
    """Calibrated chance of each class per pixel, scaled to add up to 1."""
    cal = ee.Image.cat([p.select(c).interpolate(curves[c]["x"], curves[c]["y"], "clamp").rename(c) for c in CLASSES])
    return cal.divide(cal.reduce(ee.Reducer.sum()).max(1e-6))


def frame(ring):
    """The picture area around a parcel (its bounding box plus about 120 m) and a grid of
    about 10 m cells on it, in degrees: (west, south, east, north, cell width, cell height)."""
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    cos = max(math.cos(math.radians((min(ys) + max(ys)) / 2)), 0.01)
    my, mx = 120 / 111320, 120 / (111320 * cos)
    cw, ch = 10 / (111320 * cos), 10 / 111320
    west, south, east, north = min(xs) - mx, min(ys) - my, max(xs) + mx, max(ys) + my
    # Earth Engine returns at most 262,144 cells; a very large parcel gets coarser cells.
    cells = ((east - west) / cw + 1) * ((north - south) / ch + 1)
    k = max(1, math.ceil(math.sqrt(cells / 200000)))
    return west, south, east, north, cw * k, ch * k


def rgb_composite(geom, y):
    """Clear-sky natural colour for October to December of year y (after the monsoon,
    forests are in leaf and the air is clear)."""
    return s2_clear(geom, f"{y}-10-01", f"{y + 1}-01-01").select(["B4", "B3", "B2"]).median()


def parcel_dict(geom, maps, calib, years, fr=None):
    """Everything the decision needs for one parcel, as one Earth Engine dictionary (not
    fetched yet). years: which years' rows to include (all, or a part when a parcel is too
    heavy for one request). With fr (the picture frame), it also holds the parcel-wide
    numbers and what the pictures need: the colour range of the two satellite photos and
    the land-cover grid of the first and latest year, so no separate request (and no
    second run of the model) is needed for them."""
    area = ee.Image.pixelArea()
    inner = geom.buffer(-10, 1)
    strip = geom.buffer(30, 1).difference(geom, 1)
    last = max(maps)
    rows = []
    for y in years:
        p, key = maps[y]
        cls = classes(p)
        # Each 10 m square counts as its single most likely class (no smearing of chances).
        hard = ee.Image.cat([area.updateMask(cls.eq(k)).rename(c) for k, c in enumerate(CLASSES)]
                            + [area.updateMask(cls.mask()).rename("covered")])
        cal = calibrated(p, calib[key])
        # How sure the agent is about "trees or not" for each square.
        cert = cal.select("trees").max(ee.Image(1).subtract(cal.select("trees"))).rename("cert")
        y0, y1 = f"{y}-01-01", f"{y + 1}-01-01"
        # Share of the year's clear images in which each square is under water (MNDWI > 0);
        # muddy river water counts too, which Sentinel-2's short-wave infrared tells apart from sand.
        wet = s2_clear(geom, y0, y1).map(lambda i: i.normalizedDifference(["B3", "B11"]).gt(0)).mean().rename("wet")
        # Radar backscatter (VH) responds to trunks and branches: it drops when trees are felled.
        vh = S1.filterBounds(geom).filterDate(y0, y1).filter(ee.Filter.eq("instrumentMode", "IW")) \
            .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VH")).select("VH").median()
        row = {
            "year": y,
            "m2": hard.reduceRegion(ee.Reducer.sum(), geom, 10, maxPixels=1e9),
            "cert": cert.reduceRegion(ee.Reducer.mean(), geom, 10).get("cert"),
            "inner_trees": hard.select("trees").reduceRegion(ee.Reducer.sum(), inner, 10).get("trees"),
            "strip_trees": hard.select("trees").reduceRegion(ee.Reducer.sum(), strip, 10).get("trees"),
            "wet": wet.reduceRegion(ee.Reducer.mean(), geom, 10).get("wet"),
            "vh": vh.reduceRegion(ee.Reducer.mean(), geom, 10).get("VH"),
            # Area that stays green in the dry season (Feb-May median NDVI > 0.5): trees keep
            # their leaves then, while fields are bare or harvested. A witness that doesn't
            # come from the model.
            "dry_green": area.updateMask(s2_clear(geom, f"{y}-02-01", f"{y}-06-01").select("ndvi").median().gt(0.5))
                             .reduceRegion(ee.Reducer.sum(), geom, 10).get("area"),
            # Google Dynamic World's tree area this year (its most common label per pixel):
            # a second, independent opinion on where the trees are.
            "dw_trees": area.updateMask(DW.filterBounds(geom).filterDate(y0, y1).select("label").mode().eq(1))
                            .reduceRegion(ee.Reducer.sum(), geom, 10).get("area"),
            "dw_built": area.updateMask(DW.filterBounds(geom).filterDate(y0, y1).select("label").mode().eq(6))
                            .reduceRegion(ee.Reducer.sum(), geom, 10).get("area"),
        }
        if y >= last - 1:
            # Average calibrated chance of each land type over the parcel (latest two years).
            row["pcal"] = cal.reduceRegion(ee.Reducer.mean(), geom, 10)
        rows.append(ee.Dictionary(row))
    if fr is None:
        return ee.Dictionary({"years": rows})
    gfw = area.updateMask(GFC.select("lossyear").gte(17))
    b = BUILDINGS.filterBounds(geom).filter(ee.Filter.gte("confidence", 0.75))
    west, south, east, north, cw, ch = fr
    box = ee.Geometry.Rectangle([west, south, east, north], None, False)
    grid = ee.Projection("EPSG:4326", [cw, 0, west, 0, -ch, north])
    return ee.Dictionary({
        "area": geom.area(1), "inner_area": inner.area(1), "centre": geom.centroid(1).coordinates(),
        "years": rows,
        "gfw": gfw.reduceRegion(ee.Reducer.sum(), geom, 30).get("area"),
        "bld_n": b.size(),
        "bld_conf": b.aggregate_mean("confidence"),
        "bld_m2": b.map(lambda x: x.set("a", x.geometry().intersection(geom, 1).area(1))).aggregate_sum("a"),
        "bld_inner_n": b.filterBounds(inner).size(),
        "meta_trees": area.updateMask(META.gte(3)).reduceRegion(ee.Reducer.sum(), geom, 1.2, maxPixels=1e9).get("area"),
        "vis": {str(y): rgb_composite(geom, y).reduceRegion(ee.Reducer.percentile([2, 98]), box, 10)
                for y in (FIRST_YEAR, last)},
        "cmap": {str(y): classes(maps[y][0]).rename("c").reproject(grid)
                 .sampleRectangle(region=box, defaultValue=255).get("c")
                 for y in (FIRST_YEAR, last)},
    })


def risk(signals):
    """How much the plot looks like those the team rejected (0 to 1), from risk.json."""
    z = RISK["intercept"] + sum(RISK["coef"][k] * (signals[k] - RISK["mean"][k]) / RISK["sd"][k] for k in RISK["coef"])
    return 1 / (1 + math.exp(-z))


def _median(xs):
    s = sorted(x for x in xs if x is not None)
    if not s:
        return None
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def witnesses(yrs, before, after):
    """Evidence that does not come from the model, comparing years before and after a change:
    radar backscatter drop (dB; trunks and branches gone) and dry-season green area lost (m²;
    trees stay green from February to May, fields don't). None when not measured."""
    vb, va = _median(yrs[y].get("vh") for y in before), _median(yrs[y].get("vh") for y in after)
    radar = (vb - va) if vb is not None and va is not None else None
    gb = _median(yrs[y].get("dry_green") for y in before)
    ga = [yrs[y].get("dry_green") for y in after if yrs[y].get("dry_green") is not None]
    green = (gb - max(ga)) if gb is not None and ga else None
    db = _median(yrs[y].get("dw_trees") for y in before)
    da = [yrs[y].get("dw_trees") for y in after if yrs[y].get("dw_trees") is not None]
    dw = (db - max(da)) if db is not None and da else None
    return radar, green, dw


def confirmed(radar, green, gfw, loss, dw=None):
    """A second witness agrees that trees were lost: radar, dry-season greenness, Global
    Forest Watch, or Dynamic World's tree area dropping as well."""
    big = max(IGNORE_M2, 0.5 * loss)
    return ((radar is not None and radar >= RADAR_DROP) or gfw >= IGNORE_M2
            or (green is not None and green >= big) or (dw is not None and dw >= big))


def strong_witnesses(radar, green, gfw, loss, dw):
    """The independent sources that clearly agree trees were lost (a Flag needs two)."""
    big = max(IGNORE_M2, 0.5 * loss)
    w = []
    if radar is not None and radar >= STRONG_RADAR:
        w.append(f"radar {radar:.1f} dB lower")
    if green is not None and green >= big:
        w.append(f"{round(green)} m² less green in the dry season")
    if dw is not None and dw >= big:
        w.append(f"Dynamic World sees {round(dw)} m² fewer trees")
    if gfw >= IGNORE_M2:
        w.append(f"Global Forest Watch {round(gfw)} m²")
    return w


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

    found += strict_checks(r, trees, dwt, early, now, loss, gfw, harvest, found)
    signals = r.get("plants")
    score = risk(signals) if signals else None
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
    elif conf >= SURE_APPROVE and covered >= CLEAR_SKY:
        verdict, found = "Approve", [("ok", "no tree loss and no building seen by any source")]
    elif conf < SURE_APPROVE:
        verdict, found = "A person checks", [("review", f"nothing found, but confidence only {conf:.0%} "
                                                        f"(approving needs {SURE_APPROVE:.0%})")]
    else:
        verdict, found = "A person checks", [("review", f"nothing found, but only {covered:.0%} of the plot was seen "
                                                        f"cloud-free in every year (approving needs {CLEAR_SKY:.0%})")]
    if score is not None:
        verdict, found = decide_by_risk(score, signals, found + notes, building_flag, river or land_now["type"] == "water")
        notes = []
        building_flag = False
    elif "plants" in r:  # could not be measured
        verdict, found = "A person checks", [("review", "the plants on the plot could not be measured")] + found
    sources = {"model_trees": model_trees, "dw_trees": dwt, "risk": score, "signals": signals,
               "dry_green": {y: v.get("dry_green") for y, v in yrs.items()}, "meta_trees": r.get("meta_trees")}
    if building_flag:
        evidence = [f"Google building outline(s) inside the parcel ({round(r['bld_m2'])} m²)"] + evidence
    elif verdict != "Flag":
        evidence = []
    return {**sources, "evidence": evidence, "verdict": verdict, "reasons": found + notes, "confidence": conf, "trees": trees, "built": built,
            "base": base, "now": now, "loss": loss, "drop_year": drop_year, "gfw": gfw, "covered": covered,
            "land": land, "land_now": land_now, "wet": wet, "vh": {y: v.get("vh") for y, v in yrs.items()}}


# What the risk score can't see, found on the plot itself or right beside it: a person looks.
STRUCTURE_M2 = 500  # a roof, tank or net this big, put up since 2019 (smaller or only touching the edge: fine)
RIVER_KM2 = 250     # land draining into a river within 20 m: a river, not a ditch
STANDING_WATER = 0.3  # share of the clear days after the monsoon with water on or within 30 m of the plot
ORCHARD = 0.30      # share of the plot planted in even rows: an orchard, the team calls the farmer
GREENER = 0.10      # driest-month greenness up this much since 2017-19: trees or a plantation may stand there now


def decide_by_risk(score, m, found, building, water):
    """The verdict from the risk score, learned from the team's own decisions (tune_risk.py):
    low = Approve, high = Flag, and only the unsure middle goes to a person. Facts the score
    can't see still go to a person. Everything else the older rules noticed is a note.
    m: plantcover.measure()'s numbers. Returns (verdict, reasons)."""
    by = m["cover_by_year"]
    seen = f"plants of 1 m or more on {by[0]:.0%} of the plot in {FIRST_YEAR}, {by[-1]:.0%} in {FIRST_YEAR + len(by) - 1}"
    why = [w for k, w in (("plants_lost", "plants kept disappearing since 2017"),
                          ("low_green_lost", "it stays less green in the driest months than most farms"),
                          ("crowns", "it had more trees around 2016-20 than most farms")) if m[k] > RISK["mean"][k]]
    # The old rules' own "nothing found" lines would contradict this verdict.
    notes = [("ok", w) for _, w in found if not w.startswith(("no tree loss and no building", "nothing found, but"))]
    # An orchard already on the plot is not a clearing: the team asks the farmer, whatever the
    # score. Unless it was cut: covered before, next to nothing in the last years.
    was, still = sorted(by[:3])[1], max(by[-2:])
    if m.get("rows", 0) >= ORCHARD and not (was >= .30 and still < .05):
        return "A person checks", [("review", f"looks like an orchard: plants stand in even rows on about {m['rows']:.0%} of the plot "
                                    f"(1 m map, photos of 2016-20). Ask the farmer ({seen})")] + notes
    if score >= RISK["reject_above"]:
        return "Flag", [("flag", f"risk score {score:.0%}: " + ("; ".join(why) or "several small signs together") + f" ({seen})")] + notes
    hard = [w for lvl, w in found if building and "building" in w or water and "water or river" in w or lvl == "flag"]
    if m["structure_m2"] >= STRUCTURE_M2:
        hard.append(f"something was built or put up on the plot around {m['structure_year']}: about {round(m['structure_m2'])} m² "
                    f"changed colour like a roof, tank or net")
    if m["river_km2"] >= RIVER_KM2:
        hard.append(f"a river runs within about 20 m of the plot ({round(m['river_km2'])} km² of land drains into it)")
    if m["water"] >= STANDING_WATER and not water:
        hard.append(f"water stands on or beside the plot on {m['water']:.0%} of the clear days after the monsoon")
    if m["low_green_lost"] <= -GREENER:
        hard.append("the plot is much greener in the driest months than in 2017-19: trees or a plantation may be standing on it now")
    if hard:
        return "A person checks", [("review", w) for w in hard] + [("ok", f"risk score {score:.0%}: {seen}")]
    if score >= RISK["approve_below"]:
        return "A person checks", [("review", f"risk score {score:.0%}, too close to call: " + ("; ".join(why) or "mixed signs") + f" ({seen})")] + notes
    return "Approve", [("ok", f"risk score {score:.0%}: {seen}, no clear loss")] + notes


def strict_checks(r, trees, dwt, early, now, loss, gfw, harvest, found):
    """Strict approval: whatever any one source says could be a clearing goes to a person.
    Flags still need two witnesses (decide); this only stops quiet approvals. Returns
    the new (level, reason) items; turns tree-loss notes into reviews in found (in place)."""
    extra = []
    meta = r.get("meta_trees") or 0
    seen = max(meta, max(dwt.values(), default=0))  # trees seen by a source other than the model
    # Notes ("ok") about tree loss are reviews when another source saw trees on the plot:
    # loss along the edge, loss seen by the model alone, an unconfirmed drop, a harvest.
    # Not counted: a harvest whose trees grew back (they are there), and a loss only along the
    # edge smaller than FLAG_M2 (usually the neighbour's trees over the line).
    if seen >= IGNORE_M2:
        for k, (lvl, why) in enumerate(found):
            edge = re.search(r"fell by (\d+) m.*only along the edge", why)
            if lvl == "ok" and not why.startswith("trees cut around") and not (edge and int(edge.group(1)) < FLAG_M2):
                found[k] = ("review", why + f" (other sources saw up to {round(seen)} m² of trees here: a person looks)")
    # Trees in any one early year: the 2017-19 median ignores a single year, so a clearing
    # in 2018 after trees in 2017 would pass. Lost since then and still gone: a person looks.
    early_peak = max(trees[y] for y in early if y in trees)
    if early_peak - now >= FLAG_M2 and loss < IGNORE_M2:
        y = max((y for y in early if y in trees), key=lambda y: trees[y])
        extra.append(("review", f"about {round(early_peak)} m² of trees in {y}, about {round(now)} m² now: "
                                f"a clearing, or a misread year?"))
    # Trees that grew after 2019 and are gone now, not grown back, seen by another source too.
    peak_y = max(trees, key=lambda y: trees[y])
    if extra:
        pass  # the early-year check already sends it to a person
    elif (not harvest and loss < IGNORE_M2 and trees[peak_y] - now >= FLAG_M2 and seen >= IGNORE_M2
            and max(dwt.get(y) or 0 for y in trees if y >= peak_y) - max(dwt.get(y) or 0 for y in trees if y > peak_y + 1) >= IGNORE_M2):
        extra.append(("review", f"about {round(trees[peak_y])} m² of trees in {peak_y}, about {round(now)} m² now "
                                f"(Dynamic World sees the drop too)"))
    # Global Forest Watch loss of any real size that no other rule explains.
    if gfw >= IGNORE_M2 and not any(lvl in ("flag", "review") for lvl, _ in found + extra):
        extra.append(("review", f"Global Forest Watch records {round(gfw)} m² of tree loss here since 2017"))
    # Any building outline touching the plot, however small.
    if r.get("bld_n") and not any("building" in w or "structure" in w for _, w in found):
        extra.append(("review", f"{r['bld_n']} small building outline(s) touching the plot "
                                f"({round(r.get('bld_m2') or 0)} m² inside): a shed, or the neighbour's?"))
    return extra


def cut_and_regrown(trees, vh, gfw):
    """A big drop in tree area that grows back later (a plantation harvest, a felling that
    regrew). Needs a second witness so a noisy year doesn't trigger it: radar backscatter
    lower than in the other years, or Global Forest Watch loss. Returns
    (year, m² lost, peak m², year back, radar drop dB) or None."""
    ys = sorted(trees)
    for y in ys[1:]:
        peak = max(trees[z] for z in ys if z < y)
        dip = peak - trees[y]
        later = [z for z in ys if z > y and trees[z] >= 0.9 * peak]
        if dip < max(FLAG_M2, FLAG_SHARE * peak) or not later:
            continue
        others = sorted(v for z, v in vh.items() if z != y and v is not None)
        radar = (others[len(others) // 2] - vh[y]) if vh.get(y) is not None and others else 0
        if radar >= RADAR_DROP or gfw >= IGNORE_M2:
            return y, dip, peak, later[0], radar
    return None


LAND_NAMES = {"trees": "Forest / trees", "crops": "Agriculture", "shrub": "Shrub / grass",
              "built": "Urban / built-up", "bare": "Bare land", "water": "Water"}


def land_type(yrs, y):
    """What the parcel is in year y: the class covering most of it, its share of the parcel,
    and the calibrated chance (averaged over the parcel) that the land is that class."""
    m = yrs[y]["m2"]
    total = sum(m.get(c) or 0 for c in CLASSES) or 1
    shares = {c: (m.get(c) or 0) / total for c in CLASSES}
    top = max(shares, key=shares.get)
    return {"year": y, "type": top, "name": LAND_NAMES[top], "share": shares[top],
            "confidence": (yrs[y].get("pcal") or {}).get(top) or 0, "shares": shares}


# ---------- running a check ----------
#
# Training the random forest takes Earth Engine about a minute, and it happens again in
# every request that uses the model. So a check sends the parcels in groups: one request
# per group computes the decision numbers for all of its parcels and the land-cover grids
# for their pictures, so the model is trained once per group instead of three times per
# parcel. The numbers are the same as checking each parcel alone. Natural-colour photos
# don't need the model and are fetched separately, several at a time.

GROUP = int(os.environ.get("LANDCHECK_GROUP", "6"))           # parcels per Earth Engine request
WORKERS = int(os.environ.get("LANDCHECK_WORKERS", "3"))       # group requests at the same time
PHOTO_WORKERS = int(os.environ.get("LANDCHECK_PHOTO_WORKERS", "6"))
# Where several Sentinel-2 tiles overlap, a parcel has 3-4 times the usual images (300+ a
# year instead of ~90) and ten years of them don't fit in one request. Such parcels are
# found up front with a cheap count and checked alone, two years per request, in parallel.
HEAVY_IMAGES = int(os.environ.get("LANDCHECK_HEAVY_IMAGES", "200"))
HEAVY_YEARS = 2
# Every request that trains the model carries the training points (20 MB of text), so many side
# by side fill the server's memory (700 MB): at most this many at once, the rest wait.
BIG_REQUESTS = int(os.environ.get("LANDCHECK_BIG_REQUESTS", "6"))
PIC_PX = 300  # longest side of each picture

# Work units per parcel, for progress: the satellite numbers take most of the time,
# then four pictures.
NUMBER_UNITS, PICTURE_UNITS = 6, 4
UNITS_PER_PARCEL = NUMBER_UNITS + PICTURE_UNITS


class TooHeavy(Exception):
    """Earth Engine ran out of memory or time for a request: split it and try again."""


class ParcelError(Exception):
    """This one parcel can't be checked (the message says why)."""


class _Abort(BaseException):
    """The check was stopped (paused or deleted on the dashboard). A BaseException so the
    per-parcel error handling doesn't swallow it."""


FATAL = ("permission", "not registered", "not found or", "unauthenticated", "invalid_grant", "access denied",
         "has not been used in project", "is disabled", "billing")


def _problem(e):
    """'split', 'retry', 'fatal' (the whole check can't work: sign-in, permission, project)
    or 'fail' (this request only) for an error from Earth Engine or the network."""
    import urllib.error
    m = str(e).lower()
    if any(s in m for s in ("memory limit", "computation timed out", "too large", "payload size",
                            "too many pixels", "too many edges", "exceeds the limit")):
        return "split"
    if any(s in m for s in FATAL):
        return "fatal"
    if isinstance(e, urllib.error.HTTPError):  # picture download: only 429 and 5xx are worth a retry
        return "retry" if e.code == 429 or e.code >= 500 else "fail"
    name = type(e).__name__
    if (isinstance(e, (OSError, TimeoutError)) or name in ("ServerNotFoundError", "TransportError", "HttpLib2Error")
            or re.search(r"\b(429|500|502|503|504)\b", m) or any(s in m for s in (
                "too many concurrent", "rate limit", "internal error", "unavailable", "deadline", "timed out",
                "connection", "reset by peer", "temporarily", "try again"))):
        return "retry"
    return "fail"


class Fatal(Exception):
    """Earth Engine refuses every request (sign-in, permission or project problem)."""


# A parcel (or a group of light parcels fetched together) gets this long with Earth
# Engine; past it, it is reported as "A person checks" and the check moves on.
PARCEL_BUDGET = 12 * 60


class TooLong(Exception):
    """The time budget for this parcel or group is spent."""

    def __str__(self):
        return f"Earth Engine took longer than {PARCEL_BUDGET // 60} minutes"


def _retry(fn, stopped, tries=5, until=None, split_slow=False):
    """Runs fn, waiting and retrying when Earth Engine is busy or the network drops.
    Raises TooHeavy when the request itself is too big, Fatal when nothing can work,
    TooLong once the time budget (until, a time.time()) is spent. split_slow: a request that
    ran into the 4-minute deadline counts as too big at once; sent again unchanged it only
    runs into it again, until the whole budget is gone (Dec 2026: 4-11 of 141 parcels)."""
    for attempt in range(tries):
        if stopped():
            raise _Abort()
        if until and time.time() > until:
            raise TooLong()
        t0 = time.time()
        try:
            return fn()
        except Exception as e:
            kind = _problem(e)
            if split_slow and kind == "retry" and time.time() - t0 > 200:
                kind = "split"
            if kind == "split":
                raise TooHeavy(str(e)) from e
            if kind == "fatal":
                raise Fatal(str(e)) from e
            if kind == "fail" or attempt == tries - 1:
                raise
            for _ in range(min(60, 5 * 2 ** attempt)):  # wait, but notice a stop
                if stopped():
                    raise _Abort()
                if until and time.time() > until:
                    raise TooLong()
                time.sleep(1)


def _download(url):
    with urllib.request.urlopen(url, timeout=180) as r:
        return r.read()


def _png(path, rows):
    """Writes an RGB PNG from rows of bytes (3 per pixel). No extra library needed."""
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    h, w = len(rows), len(rows[0]) // 3
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def land_map_png(grid, ring, fr, path):
    """Draws the agent's land-cover grid (one cell per 10 m) with the parcel edge in yellow."""
    west, south, east, north, cw, ch = fr
    nr, nc = len(grid), max((len(r) for r in grid), default=0)
    if not nr or not nc:
        raise ValueError("empty land-cover grid")
    s = max(1, PIC_PX // max(nr, nc))
    colours = [bytes.fromhex(c) for c in PALETTE]
    blank = bytes([235, 235, 235])
    rows = []
    for r in grid:
        line = bytearray()
        for v in list(r) + [255] * (nc - len(r)):
            line += (colours[int(v)] if v is not None and 0 <= int(v) < len(colours) else blank) * s
        rows += [bytearray(line) for _ in range(s)]
    w, h = nc * s, nr * s
    pts = [((x - west) / cw * s, (north - y) / ch * s) for x, y in ring]
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        steps = int(max(abs(x2 - x1), abs(y2 - y1)) * 2) + 1
        for k in range(steps + 1):
            x, y = x1 + (x2 - x1) * k / steps, y1 + (y2 - y1) * k / steps
            for dx in (0, 1):
                for dy in (0, 1):
                    px, py = int(x) + dx - 1, int(y) + dy - 1
                    if 0 <= px < w and 0 <= py < h:
                        rows[py][px * 3:px * 3 + 3] = b"\xff\xff\x00"
    _png(path, rows)


def photo(geom, y, vis, fr, path, stopped):
    """Saves the natural-colour satellite photo of year y with the parcel edge in yellow."""
    west, south, east, north, _, _ = fr
    rgb = rgb_composite(geom, y)
    bands = ("B4", "B3", "B2")
    if vis and all(vis.get(f"{b}_p{q}") is not None for b in bands for q in (2, 98)):
        # Remove each colour's haze (its darkest values), then use one scale for all three,
        # which keeps the natural colour balance.
        lo = [vis[f"{b}_p2"] for b in bands]
        span = max(max(vis[f"{b}_p98"] - vis[f"{b}_p2"] for b in bands), 0.01)
        img = rgb.visualize(min=lo, max=[v + span for v in lo], gamma=1.2)
    else:
        img = rgb.visualize(min=0, max=0.3, gamma=1.2)
    edge = ee.Image().paint(ee.FeatureCollection([ee.Feature(geom)]), 1, 2).visualize(palette=["ffff00"])
    box = ee.Geometry.Rectangle([west, south, east, north], None, False)
    url = _retry(lambda: img.blend(edge).getThumbURL({"region": box, "dimensions": PIC_PX, "format": "png"}), stopped)
    data = _retry(lambda: _download(url), stopped)
    with open(path, "wb") as f:
        f.write(data)


def check(path, outdir, title=None, progress=None, saved=None, on_parcel=None, on_slow=None):
    """Checks every parcel in a KML (file or folder) and writes report.html to outdir.
    progress, if given, is called as parcels move along with a dict: units done and in
    all, parcels done and started. It may raise to stop the check; check() then raises
    that same error. A parcel that can't be checked (a broken boundary, or Earth Engine
    failing on it, or taking too long) is reported as "A person checks" with the
    reason; the rest go on.
    saved: {parcel index: {"name", "verdict", "card"}} already checked earlier (a
    restart): they are not checked again. on_parcel(index, name, verdict, card) is
    called as each parcel is done, with its part of the report. on_slow() is called when
    Earth Engine is in restricted mode and the check runs one request at a time."""
    import threading
    from concurrent.futures import ThreadPoolExecutor, as_completed
    os.makedirs(outdir, exist_ok=True)
    last_year = newest_year()
    years = list(range(FIRST_YEAR, last_year + 1))
    if not os.path.exists(CALIB_FILE):
        sys.exit("No calibration.json yet: run  python landcheck.py accuracy  first.")
    calib = json.load(open(CALIB_FILE))
    full, base = model(True), model(False)
    parcels = list(read_parcels(path))
    if not parcels:
        raise ValueError("No parcels found in the KML: it needs at least one polygon inside a Placemark.")
    # Earth Engine in restricted mode takes only a few requests at a time: one at a
    # time, with more time per parcel, still moves; many side by side stall.
    slow = restricted_mode()
    if slow:
        print("Earth Engine: the free compute quota is used up (restricted mode): checking one request at a time", flush=True)
        if on_slow:
            on_slow()
    big = threading.BoundedSemaphore(1 if slow else BIG_REQUESTS)
    workers, photo_workers = (1, 1) if slow else (WORKERS, PHOTO_WORKERS)
    budget = PARCEL_BUDGET * (2 if slow else 1)
    lock = threading.Lock()
    state = {"units": 0, "total": len(parcels) * UNITS_PER_PARCEL, "done": 0, "started": 0, "parcels": len(parcels)}
    stop = []  # the error progress() raised, once the check is stopped
    results = [None] * len(parcels)
    saved = {i: v for i, v in (saved or {}).items() if 0 <= i < len(parcels) and v.get("card")}
    for i, v in saved.items():
        results[i] = {"name": parcels[i][0], "src": parcels[i][1], "verdict": v["verdict"], "card_html": v["card"], "saved": True}
    state.update(units=len(saved) * UNITS_PER_PARCEL, done=len(saved), started=len(saved))

    def stopped():
        """True once the check was paused or deleted. Asks progress() itself, so a stop is
        noticed even in the middle of a long request or a retry wait."""
        if not stop and progress:
            with lock:
                now = dict(state)
            try:
                progress(now)
            except Exception as e:
                stop.append(e)
        return bool(stop)

    def tick(units=0, started=0, done=0, i=None):
        with lock:
            state["units"] += units
            state["started"] += started
            state["done"] += done
            if i is not None:
                given[i] = given.get(i, 0) + units
            now = dict(state)
        if stop:
            raise _Abort()
        if progress:
            try:
                progress(now)
            except Exception as e:
                stop.append(e)
                raise _Abort() from e

    given = {}       # progress units already counted per parcel
    ee_errors = []   # parcels Earth Engine failed on (not broken boundaries)

    def failed(i, why):
        name, src, ring = parcels[i]
        xs, ys = [p[0] for p in ring] or [0], [p[1] for p in ring] or [0]
        return {"name": name, "src": src, "ring": ring, "error": why, "verdict": "A person checks",
                "reasons": [("review", f"could not be checked automatically: {why}")], "confidence": 0,
                "area": 0, "centre": [sum(xs) / len(xs), sum(ys) / len(ys)], "pics": {}}

    def finished(i):
        """Hands one parcel's part of the report to on_parcel as soon as it is done."""
        d = results[i]
        try:
            d["card_html"] = card_html(d, outdir, last_year)
            if on_parcel:
                on_parcel(i, d["name"], d["verdict"], d["card_html"])
        except Exception as e:  # saving early is a help, never a reason to stop
            print(f"  saving {d.get('name')}: {e!r}", flush=True)

    def give_up(i, why):
        results[i] = failed(i, why)
        finished(i)
        tick(UNITS_PER_PARCEL - given.get(i, 0), done=1, i=i)

    def fetch_years(geom, maps, yrs, fr, until=None):
        """One parcel's numbers for the given years (and, with fr, the parcel-wide part and
        what the pictures need). Splits into smaller requests if this one is too heavy."""
        try:
            with big:
                return _retry(lambda: parcel_dict(geom, maps, calib, yrs, fr).getInfo(), stopped, until=until,
                              split_slow=len(yrs) > 1 or bool(yrs and fr is not None))
        except TooHeavy:
            return fetch_split(geom, maps, yrs, fr, until)

    def fetch_split(geom, maps, yrs, fr, until=None):
        """The same numbers as one request would give, from several smaller ones: first the
        parcel-wide part and pictures on their own, then the years in halves."""
        if fr is not None:
            if not yrs:
                raise ParcelError("Earth Engine ran out of memory on this parcel")
            a = fetch_years(geom, maps, [], fr, until)
            a["years"] = fetch_years(geom, maps, yrs, None, until)["years"]
            return a
        if len(yrs) <= 1:
            raise ParcelError("Earth Engine ran out of memory on this parcel")
        h = len(yrs) // 2
        return {"years": fetch_years(geom, maps, yrs[:h], None, until)["years"] + fetch_years(geom, maps, yrs[h:], None, until)["years"]}

    def fetch_group(items, until):
        """{parcel index: numbers or the error} for a group, in one request when it fits."""
        try:
            with big:
                got = _retry(lambda: ee.List([parcel_dict(g, m, calib, years, fr) for _, g, m, fr in items]).getInfo(), stopped, until=until, split_slow=True)
            return {i: r for (i, _, _, _), r in zip(items, got)}
        except Fatal:
            raise
        except TooLong as e:  # the budget is spent: these parcels go to a person
            return {i: e for i, _, _, _ in items}
        except Exception as e:
            if len(items) > 1:  # one heavy or broken parcel: each on its own, side by side
                with ThreadPoolExecutor(1 if slow else len(items)) as ex:
                    return {i: r for part in ex.map(lambda it: fetch_group([it], until), items) for i, r in part.items()}
            i, g, m, fr = items[0]
            if not isinstance(e, TooHeavy):
                return {i: e}
            try:
                return {i: fetch_split(g, m, years, fr, until)}
            except Fatal:
                raise
            except Exception as e2:
                return {i: e2}

    def fetch_heavy(item):
        """A parcel with too many images for one request: the parcel-wide part and its years
        in two-year pieces, all side by side, within the parcel's time budget."""
        _, g, m, fr = item
        until = time.time() + budget
        pieces = [[], *[years[k:k + HEAVY_YEARS] for k in range(0, len(years), HEAVY_YEARS)]]
        with ThreadPoolExecutor(1 if slow else len(pieces)) as ex:
            jobs = [ex.submit(fetch_years, g, m, yrs, fr if n == 0 else None, until) for n, yrs in enumerate(pieces)]
            parts = [j.result() for j in jobs]
        out = parts[0]
        out["years"] = [row for part in parts[1:] for row in part["years"]]
        return out

    def image_counts(items):
        """Sentinel-2 images over each parcel in the last full year: {index: count}."""
        y = last_year - 1
        try:
            n = _retry(lambda: ee.List([S2.filterBounds(g).filterDate(f"{y}-01-01", f"{last_year}-01-01").size()
                                        for _, g, _, _ in items]).getInfo(), stopped, until=time.time() + 5 * 60)
            return {it[0]: c for it, c in zip(items, n)}
        except Fatal:
            raise
        except Exception as e:
            print(f"  image count failed, checking the group as usual: {e}", flush=True)
            return {}

    photo_pool = ThreadPoolExecutor(photo_workers)

    def start(i, geom, fr, r):
        """Decision and land-cover pictures for one parcel whose numbers arrived; its photos
        are sent off to download. Returns (result, photo jobs)."""
        name, src, ring = parcels[i]
        d = decide(r, last_year)
        if COMPARE:  # test runs: what the production rules said, for the side-by-side
            import rules_v3
            d["old_verdict"] = rules_v3.decide(r, last_year)["verdict"]
        d.update(name=name, src=src, area=r["area"], centre=r["centre"], ring=ring)
        # The raw numbers, so the rules can be re-run and tested without Earth Engine.
        d["raw"] = {k: v for k, v in r.items() if k not in ("cmap", "vis")}
        tick(NUMBER_UNITS, i=i)
        d["pics"], jobs = {}, []
        for y in (FIRST_YEAR, last_year):
            f = f"p{i:04d}_map_{y}.png"
            try:
                land_map_png(r["cmap"][str(y)], ring, fr, os.path.join(outdir, f))
                d["pics"][f"map_{y}"] = f
            except Exception as e:  # a missing picture never blocks the verdict
                print(f"  land-cover picture {y} of {name}: {e}", flush=True)
            tick(1, i=i)
            f = f"p{i:04d}_photo_{y}.png"
            jobs.append((f"photo_{y}", f, photo_pool.submit(photo, geom, y, (r.get("vis") or {}).get(str(y)), fr,
                                                            os.path.join(outdir, f), stopped)))
        return d, jobs

    def collect(i, d, jobs):
        for key, f, job in jobs:
            try:
                job.result()
                d["pics"][key] = f
            except _Abort:
                raise
            except Exception as e:
                print(f"  photo of {d['name']}: {e}", flush=True)
            tick(1, i=i)
        results[i] = d
        finished(i)
        tick(done=1, i=i)

    def run_group(idx):
        tick(started=len(idx))
        items = []
        for i in idx:
            why = ring_problem(parcels[i][2])
            if why:
                give_up(i, why)
                continue
            geom = ee.Geometry.Polygon([parcels[i][2]])
            items.append((i, geom, year_maps(geom, last_year, full, base), frame(parcels[i][2])))
        if not items:
            return
        # Plant cover per year (plantcover.py): light requests of their own, sent while the
        # group's big request runs.
        until = time.time() + budget
        plants = {i: photo_pool.submit(_retry, lambda ring=parcels[i][2]: plantcover.measure(
            ring, last_year, s2_clear, EMB_LAST_YEAR), stopped, until=until) for i, _, _, _ in items}
        counts = image_counts(items)
        heavy = {i for i, _, _, _ in items if counts.get(i, 0) > HEAVY_IMAGES}
        light = [it for it in items if it[0] not in heavy]
        got = fetch_group(light, time.time() + budget) if light else {}
        for it in items:
            if it[0] in heavy:
                print(f"  {parcels[it[0]][0]}: {counts[it[0]]} images a year (overlapping tiles), "
                      f"checking it in {HEAVY_YEARS}-year pieces", flush=True)
                try:
                    got[it[0]] = fetch_heavy(it)
                except Fatal:
                    raise
                except Exception as e:
                    got[it[0]] = e
        started = []
        for i, geom, _, fr in items:
            r = got[i]
            if isinstance(r, BaseException):
                print(f"  {parcels[i][0]}: {r!r}", flush=True)
                ee_errors.append(r)
                give_up(i, "Earth Engine error: " + (str(r).strip() or r.__class__.__name__)[:200])
                continue
            try:
                r["plants"] = plants[i].result()
            except (_Abort, Fatal):
                raise
            except Exception as e:  # not measured: the decision sends it to a person
                print(f"  {parcels[i][0]}: plant cover: {e!r}", flush=True)
                r["plants"] = None
            try:
                started.append((i,) + start(i, geom, fr, r))
            except _Abort:
                raise
            except Exception as e:  # a bug or odd data in one parcel: report it, keep going
                print(f"  {parcels[i][0]}: {e!r}", flush=True)
                give_up(i, f"error while making the report ({e.__class__.__name__})")
        for i, d, jobs in started:
            collect(i, d, jobs)

    todo = [i for i in range(len(parcels)) if i not in saved]
    groups = [todo[k:k + GROUP] for k in range(0, len(todo), GROUP)]
    print(f"Checking {len(todo)} parcel(s) in {len(groups)} group(s)" + (f", {len(saved)} already done" if saved else "") + "...", flush=True)
    pool = ThreadPoolExecutor(workers)
    try:
        for f in as_completed([pool.submit(run_group, g) for g in groups]):
            f.result()
    except BaseException:
        if not stop:
            stop.append(None)  # tell the other threads to stop too
        pool.shutdown(wait=False, cancel_futures=True)
        photo_pool.shutdown(wait=False, cancel_futures=True)
        if stop and stop[0] is not None:
            raise stop[0]
        raise
    pool.shutdown()
    photo_pool.shutdown()
    if ee_errors and all(d.get("error") for d in results):
        # Not one parcel worked: something is wrong with Earth Engine itself, so the check
        # fails visibly (and can be run again) instead of ending as all "A person checks".
        raise RuntimeError(f"Earth Engine failed on every parcel: {str(ee_errors[0])[:300]}")
    for d in results:
        print(f"\n== {d['name']}  ({d['src']})")
        if d.get("saved"):
            print(f"   VERDICT: {d['verdict']}  (checked before the restart)")
            continue
        if d.get("error"):
            print(f"   VERDICT: {d['verdict']}  ({d['reasons'][0][1]})")
            continue
        print(f"   {round(d['area'])} m², {d['centre'][1]:.5f} N {d['centre'][0]:.5f} E")
        print("   year  trees m²  built m²")
        for y in sorted(d["trees"]):
            print(f"   {y}  {round(d['trees'][y]):8}  {round(d['built'][y]):8}{'  (to date)' if y == last_year else ''}")
        print(f"   LAND TYPE NOW ({d['land_now']['year']}{'' if d['land_now']['year'] < datetime.date.today().year else ' so far'}): {land_text(d['land_now'])}")
        print(f"   last full year ({d['land']['year']}): {land_text(d['land'])}")
        print(f"   VERDICT: {d['verdict']}  ({len(d['evidence'])} sources agree)" if d.get("evidence") else
              f"   VERDICT: {d['verdict']}  (" + (f"risk score {d['risk']:.0%})" if d.get("risk") is not None else f"model certainty {d['confidence']:.0%})"))
        for _, why in d["reasons"]:
            print("    -", why)
    json.dump([{k: v for k, v in d.items() if k != "card_html"} for d in results],
              open(os.path.join(outdir, "results.json"), "w"), indent=1, default=str)
    report(results, outdir, last_year, title)
    print("\nReport:", os.path.join(outdir, "report.html"))
    return results


# ---------- report ----------

def land_text(t):
    others = ", ".join(f"{LAND_NAMES[c].lower()} {s:.0%}" for c, s in sorted(t["shares"].items(), key=lambda x: -x[1])
                       if c != t["type"] and s >= 0.05)
    return (f"{t['name']} ({t['share']:.0%} of the parcel{', ' + others if others else ''}), "
            f"{t['confidence']:.0%} sure")


def chart(trees, area):
    ys = sorted(trees)
    w, h, left = 360, 120, 34
    top = max(area, 1)
    bw = (w - left) / len(ys)
    bars = "".join(
        f'<rect x="{left + i * bw + 3:.0f}" y="{h - 18 - (trees[y] / top) * (h - 30):.0f}" width="{bw - 6:.0f}" '
        f'height="{(trees[y] / top) * (h - 30):.0f}" fill="#1b7f3b"><title>{y}: {round(trees[y])} m²</title></rect>'
        f'<text x="{left + i * bw + bw / 2:.0f}" y="{h - 4}" text-anchor="middle">{str(y)[2:]}</text>'
        for i, y in enumerate(ys))
    return (f'<svg viewBox="0 0 {w} {h}" class="chart"><text x="0" y="12">trees m²</text>'
            f'<line x1="{left}" x2="{w}" y1="{h - 18}" y2="{h - 18}" stroke="#999"/>{bars}</svg>')


def parcel_kml(name, ring):
    """One parcel's boundary as a small KML file (opens in Google Earth with the outline)."""
    pts = list(ring)
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    coords = " ".join(f"{x!r},{y!r},0" for x, y in pts)
    n = html.escape(name)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
            f'<name>{n}</name><Style id="edge"><LineStyle><color>ff00ffff</color><width>3</width></LineStyle>'
            '<PolyStyle><fill>0</fill></PolyStyle></Style>'
            f'<Placemark><name>{n}</name><styleUrl>#edge</styleUrl><Polygon><outerBoundaryIs><LinearRing>'
            f'<coordinates>{coords}</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>'
            '</Document></kml>\n')


def kml_link(d):
    """'Download KML' link for one parcel, with the file inside the link (the report stays
    one self-contained page)."""
    import base64
    if len(d.get("ring") or []) < 3:
        return ""
    data = base64.b64encode(parcel_kml(d["name"], d["ring"]).encode("utf-8")).decode()
    file = (re.sub(r"[^A-Za-z0-9_-]+", "_", d["name"]).strip("_") or "parcel")[:80] + ".kml"
    return (f' · <a href="data:application/vnd.google-earth.kml+xml;base64,{data}" download="{file}">'
            f'download KML (opens in Google Earth)</a>')


COLOUR = {"Approve": "ok", "A person checks": "review", "Flag": "flag"}


def card_html(d, outdir, last_year):
    """One parcel's part of the report, pictures inside (so it can be saved on its own)."""
    import base64
    lat, lng = d["centre"][1], d["centre"][0]
    reasons = "".join(f"<li>{html.escape(w)}</li>" for _, w in d["reasons"])
    maps_link = (f'<a href="https://www.google.com/maps?q={lat:.6f},{lng:.6f}&amp;t=k&amp;z=18" target="_blank">'
                 f'open in Google Maps (pin at the parcel centre)</a>' + kml_link(d))
    if d.get("error"):
        return f"""
<section class="card">
  <header><h2>{html.escape(d['name'])}</h2><span class="badge review">{d['verdict']}</span></header>
  <p class="meta">{html.escape(d['src'])} · {maps_link}</p>
  <ul class="reasons">{reasons}</ul>
</section>"""
    trees = {int(k): v for k, v in d["trees"].items()}
    wet = {int(k): v for k, v in d.get("wet", {}).items()}

    # Each source side by side, so a person can see where they agree.
    def col(key):
        return {int(k): v for k, v in (d.get(key) or {}).items()}
    agent_t, dw_t, green = col("model_trees") or trees, col("dw_trees"), col("dry_green")
    cell = lambda v: "–" if v is None else str(round(v))  # noqa: E731
    rows = "".join(f"<tr><td>{y}</td><td>{cell(agent_t.get(y))}</td><td>{cell(dw_t.get(y))}</td>"
                   f"<td>{cell(green.get(y))}</td><td>{wet.get(y, 0):.0%}</td></tr>" for y in sorted(trees))
    meta = d.get("meta_trees")
    # Pictures go inside the page, so the one file can be shared.
    p = {}
    for k, f in d["pics"].items():
        with open(os.path.join(outdir, f), "rb") as fh:
            p[k] = "data:image/png;base64," + base64.b64encode(fh.read()).decode()

    def fig(key, caption):
        if key in p:
            return f'<figure><img src="{p[key]}"><figcaption>{caption}</figcaption></figure>'
        return f'<figure><div class="nopic">Picture not available</div><figcaption>{caption}</figcaption></figure>'
    return f"""
<section class="card">
  <header><h2>{html.escape(d['name'])}</h2><span><span class="badge {COLOUR[d['verdict']]}">{d['verdict']}</span>{was_html(d)}</span></header>
  <p class="meta">{round(d['area'])} m² ({d['area'] / 4046.86:.2f} acres) · {html.escape(d['src'])} ·
     {maps_link} ·     {(str(len(d['evidence'])) + " independent sources agree") if d.get('evidence') else ("risk score " + format(d['risk'], '.0%')) if d.get('risk') is not None else ("model certainty " + format(d['confidence'], '.0%'))}</p>
  <p class="land"><b>Land type now ({d['land_now']['year']}{'' if d['land_now']['year'] < datetime.date.today().year else ' so far'}):</b> {html.escape(land_text(d['land_now']))}<br>
     <span class="meta">Last full year ({d['land']['year']}): {html.escape(land_text(d['land']))}</span></p>
  <ul class="reasons">{reasons}</ul>
  <div class="grid">
    {fig('photo_' + str(FIRST_YEAR), f'Satellite, Oct–Dec {FIRST_YEAR}')}
    {fig('photo_' + str(last_year), f'Satellite, Oct–Dec {last_year}')}
    {fig('map_' + str(FIRST_YEAR), f'What the agent sees, {FIRST_YEAR}')}
    {fig('map_' + str(last_year), f'What the agent sees, {last_year}')}
  </div>
  <div class="numbers">{chart(trees, d['area'])}
    <table><tr><th>Year</th><th>Trees m² (agent)</th><th>Trees m² (Dynamic World)</th><th>Green in dry season m²</th><th>Under water</th></tr>{rows}</table></div>
  <p class="meta">{"Meta 1 m tree map (about 2019): " + str(round(meta)) + " m² · " if meta is not None else ""}Global Forest Watch loss since 2017: {round(d['gfw'])} m² · tree cover {round(d['base'])} m² in {FIRST_YEAR}–{FIRST_YEAR + 2}, best recent year {round(d['now'])} m²</p>
</section>"""


def was_html(d):
    """Test runs only: the production rules' verdict next to the new one."""
    old = d.get("old_verdict")
    if not old:
        return ""
    if old == d["verdict"]:
        return '<span class="was">same as production rules</span>'
    return f'<span class="was changed">production rules: <b>{old}</b></span>'


def summary_html(verdicts):
    return " · ".join(f'<span class="badge {COLOUR[v]}">{n} {v}</span>' for v in ("Flag", "A person checks", "Approve")
                      if (n := sum(1 for x in verdicts if x == v)))


def page_shell(title, parcels, last_year):
    """The report page around the parcels: <!--SUMMARY--> and <!--CARDS--> are filled in
    (by report() at the end, or by the dashboard while the check is still running)."""
    legend = "".join(f'<span><i style="background:#{c}"></i>{n}</span>' for n, c in zip(CLASSES, PALETTE))
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title or "Land check")} · report</title><style>
body{{font:14px/1.45 system-ui,sans-serif;margin:0;background:#f6f6f3;color:#1d1d1b}}
main{{max-width:900px;margin:0 auto;padding:16px}} h1{{font-size:20px}} h2{{font-size:16px;margin:0}}
.card{{background:#fff;border:1px solid #ddd;border-radius:10px;padding:16px;margin:16px 0}}
header{{display:flex;justify-content:space-between;align-items:center;gap:8px}}
.badge{{padding:3px 10px;border-radius:99px;font-weight:600}} .was{{margin-left:10px;font-size:13px;color:#666}} .was.changed{{color:#8a5a00;background:#fdf1d6;padding:3px 8px;border-radius:6px}} .ok{{background:#e3f4e4;color:#1d6b2c}}
.review{{background:#fdf1d6;color:#8a5a00}} .flag{{background:#fbe3e1;color:#a3261c}}
.checking{{background:#f1ecff;color:#5b3fd6}} .card.wait{{border-style:dashed;background:#fbfbf9}}
.note{{background:#f1ecff;color:#3b2a8f;border-radius:8px;padding:8px 12px}}
.meta{{color:#666}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px}}
figure{{margin:0}} img{{width:100%;border-radius:6px;image-rendering:auto}} .nopic{{aspect-ratio:1;display:grid;place-items:center;background:#eee;border-radius:6px;color:#888}} figcaption{{font-size:12px;color:#666}}
.numbers{{display:flex;flex-wrap:wrap;gap:16px;align-items:flex-start;margin-top:12px}}
.chart{{width:360px;max-width:100%;font-size:10px;fill:#555}} table{{border-collapse:collapse;font-size:13px}}
td,th{{border-bottom:1px solid #eee;padding:2px 10px;text-align:right}}
.legend span{{margin-right:12px;white-space:nowrap}} .legend i{{display:inline-block;width:10px;height:10px;margin-right:4px;border-radius:2px}}
</style></head><body><main>
<h1>{html.escape(title or "Land check")} · {parcels} parcel(s) · {datetime.date.today():%d %b %Y}</h1>
<p><!--SUMMARY--></p>
<p class="meta">Test version: the model learned from global land maps, not yet from our own farms, and its thresholds are not calibrated. Yellow line = the parcel. {last_year} is the year to date.</p>
<p class="legend">{legend}</p>
<!--CARDS-->
</main></body></html>"""


def report(results, outdir, last_year, title=None):
    cards = [d.get("card_html") or card_html(d, outdir, last_year) for d in results]
    page = (page_shell(title, len(results), last_year)
            .replace("<!--SUMMARY-->", summary_html([d["verdict"] for d in results]), 1)
            .replace("<!--CARDS-->", "".join(cards), 1))
    open(os.path.join(outdir, "report.html"), "w", encoding="utf-8").write(page)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "train":
        train()
    elif cmd == "accuracy":
        accuracy()
    elif cmd == "report" and len(sys.argv) > 2:
        report(json.load(open(os.path.join(sys.argv[2], "results.json"))), sys.argv[2], newest_year())
    elif cmd == "check" and len(sys.argv) > 2:
        check(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else os.path.join(os.path.dirname(os.path.abspath(sys.argv[2])), "report"))
    else:
        print(__doc__)
