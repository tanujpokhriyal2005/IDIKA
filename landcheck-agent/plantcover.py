"""Plant cover per year, seen finer than the satellite's 10 m squares.

A small neural net learned, from Meta's open 1 m canopy map (CC BY 4.0) on 150 areas around
our farms, what share of a 10 m square is under plants of 1 m or more, given Google's yearly
AlphaEarth summary of that square. Run on every year since 2017 it shows scrub and scattered
trees coming and going, which the agent's land-cover map misses. The farms used to judge the
agent were not in its training areas (all are over 1.3 km away).

signals(ring) returns what the risk score uses. One light request per plot, no training on
Earth Engine's side, so hundreds of plots take minutes."""
import math
import os

import ee
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
FIRST_YEAR = 2017
_net = None


def _load():
    global _net
    if _net is None:
        with np.load(os.path.join(HERE, "plantcover.npz")) as z:
            nets = [[(z[f"n{n}_w{k}"], z[f"n{n}_b{k}"]) for k in range(int(z["layers"]))] for n in range(int(z["nets"]))]
            _net = z["mean"], z["scale"], nets
    return _net


def cover(x):
    """Share of each square under plants of 1 m or more (0 to 1) from its 64 numbers."""
    mean, scale, nets = _load()
    out = 0
    for layers in nets:
        h = (x - mean) / scale
        for k, (w, b) in enumerate(layers):
            h = h @ w + b
            if k < len(layers) - 1:
                h = np.maximum(h, 0)
        out = out + h[:, 0]
    return np.clip(out / len(nets), 0, 1) ** 2


def _inside(ring, lon, lat):
    """Which grid points lie in the plot (even-odd rule, so a boundary that crosses itself works)."""
    inn = np.zeros(lon.shape, bool)
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if y1 != y2:
            inn ^= ((y1 > lat) != (y2 > lat)) & (lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1)
    return inn


def fetch(ring, last_year, s2_clear, emb_last=2025):
    """The plot's squares: {"cover": years x squares, "low": years x squares}."""
    ring = [tuple(p[:2]) for p in ring]
    if ring[0] == ring[-1]:
        ring = ring[:-1]
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    cw, ch = 10 / (111320 * math.cos(math.radians(sum(ys) / len(ys)))), 10 / 111320
    k = max(1, math.ceil(math.sqrt((max(xs) - min(xs)) / cw * (max(ys) - min(ys)) / ch / 20000)))  # very large plots: coarser
    cw, ch = cw * k, ch * k
    w, h = int((max(xs) - min(xs)) / cw) + 2, int((max(ys) - min(ys)) / ch) + 2
    x0, y1 = min(xs) - cw / 2, max(ys) + ch / 2
    lon, lat = np.meshgrid(x0 + (np.arange(w) + .5) * cw, y1 - (np.arange(h) + .5) * ch)
    inn = _inside(ring, lon, lat)
    if not inn.any():  # smaller than one square: the squares it touches
        inn[:] = True
    geom = ee.Geometry.Polygon([[list(p) for p in ring]]).buffer(30)
    grid = {"dimensions": {"width": w, "height": h}, "crsCode": "EPSG:4326",
            "affineTransform": {"scaleX": cw, "shearX": 0, "translateX": x0, "shearY": 0, "scaleY": -ch, "translateY": y1}}
    years, emb = list(range(FIRST_YEAR, last_year + 1)), list(range(FIRST_YEAR, min(last_year, emb_last) + 1))

    def get(img, fields):
        a = ee.data.computePixels({"expression": img, "fileFormat": "NUMPY_NDARRAY", "grid": grid})
        return np.stack([a[n].astype("float32") for n in fields])
    cov = []
    for part in (emb[:5], emb[5:]):  # one file can't name all the bands
        if part:
            names = [f"e{y}_{i}" for y in part for i in range(64)]
            im = ee.Image.cat([ee.ImageCollection("GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL").filterDate(f"{y}-01-01", f"{y + 1}-01-01")
                               .filterBounds(geom).mosaic().select([f"A{i:02d}" for i in range(64)], [f"e{y}_{i}" for i in range(64)]) for y in part])
            v = get(im.toFloat().unmask(-9), names)[:, inn].reshape(len(part), 64, -1)
            for q in v:
                c = cover(q.T.astype("float64"))
                c[(q <= -8).any(0)] = np.nan
                cov.append(c)
    low = get(ee.Image.cat([s2_clear(geom, f"{y}-01-01", f"{y + 1}-01-01").select("ndvi").reduce(ee.Reducer.percentile([10])).rename(f"p{y}")
                            for y in years]).toFloat().unmask(-9), [f"p{y}" for y in years])[:, inn]
    low[low <= -8] = np.nan
    return {"cover": np.array(cov), "low": low}


def signals(f):
    """The numbers behind the risk score (plain floats), or None if something is missing."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c, low = f["cover"], f["low"]
        before, now = np.nanmedian(c[:3], 0), np.nanmedian(c[-3:], 0)
        lost = float(np.nanmean(np.clip(before - now, 0, None)))
        out = {"cover_lost": math.sqrt(lost) if lost == lost else lost,
               "low_green_lost": float(np.nanmean(np.nanmedian(low[:3], 0) - np.nanmedian(low[-3:], 0)))}
        by_year = [None if x != x else round(float(x), 4) for x in np.nanmean(c, 1)]
    return None if any(v != v for v in out.values()) else {**out, "cover_by_year": by_year}
