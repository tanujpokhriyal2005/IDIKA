"""Plant cover per year, seen finer than the satellite's 10 m squares.

A small neural net learned, from Meta's open 1 m canopy map (CC BY 4.0) on 150 areas around
our farms, what share of a 10 m square is under plants of 1 m or more, given Google's yearly
AlphaEarth summary of that square. Run on every year since 2017 it shows scrub and scattered
trees coming and going, which the agent's land-cover map misses. The farms used to judge the
agent were not in its training areas (all are over 1.3 km away).

measure(ring, last_year, s2_clear) returns what the risk score uses, and what it can't see:
a structure put up on the plot, a river or standing water beside it, an orchard. Light requests, no
training on Earth Engine's side, so hundreds of plots take minutes.

A strip of EDGE metres along the boundary is left out: drawn boundaries are a few metres off,
and neighbours' trees and sheds must not count (the team's request, Dec 2026)."""
import math
import os

import ee
import numpy as np
import rasterio
from rasterio.warp import transform
from rasterio.windows import from_bounds

HERE = os.path.dirname(os.path.abspath(__file__))
FIRST_YEAR = 2017
EDGE = 5            # metres inside the boundary that are not judged
SMALL_M2 = 2000     # below about this size the yearly estimates jump around: signals count less
ROW_CONTRAST = 8.3  # randomly placed trees reach this in 1 window of 200
CHM = "/vsicurl/https://dataforgood-fb-data.s3.amazonaws.com/forests/v2/global/dinov3_global_chm_v2_ml3/chm/{}.tif"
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


def _distance(ring, x, y):
    """Metres from each point to the plot's boundary: positive inside, negative outside."""
    best = np.full(x.shape, np.inf)
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        dx, dy = x2 - x1, y2 - y1
        t = np.clip(((x - x1) * dx + (y - y1) * dy) / max(dx * dx + dy * dy, 1e-9), 0, 1)
        best = np.minimum(best, np.hypot(x - x1 - t * dx, y - y1 - t * dy))
    return np.where(_inside(ring, x, y), best, -best)


def _groups(mask):
    """Sizes of the connected groups (up, down, left, right) of a yes/no picture."""
    left, sizes = set(zip(*(v.tolist() for v in np.nonzero(mask)))), []
    while left:
        todo, n = [left.pop()], 0
        while todo:
            r, c = todo.pop()
            n += 1
            for q in ((r + 1, c), (r - 1, c), (r, c + 1), (r, c - 1)):
                if q in left:
                    left.remove(q)
                    todo.append(q)
        sizes.append(n)
    return sizes


def _blur(a, s):
    """Gaussian blur of a picture (numpy only), zero outside."""
    n = int(4 * s + .5)
    g = np.exp(-np.arange(-n, n + 1) ** 2 / (2 * s * s))
    g /= g.sum()
    for _ in range(2):
        a = np.apply_along_axis(lambda v: np.convolve(np.pad(v, n), g, "valid"), 0, a).T
    return a


def planted_rows(h, d, px):
    """Share of the plot (0 to 1) where plants stand in even rows, as in an orchard: in a 45 m
    window one direction and spacing (3.5 to 11 m) stands out far more than it does for
    trees at random places. h: heights in metres, d: metres inside the boundary, px: metres per pixel."""
    m = (d >= 2).astype(float)
    if m.sum() * px * px < 300:
        return 0.0
    # Heights against their surroundings, so faint young trees and big ones count alike.
    a, s = np.clip(h.astype(float), 0, 4), 6 / px
    w = np.maximum(_blur(m, s), 1e-3)
    mean = _blur(a * m, s) / w
    z = (a - mean) / (np.sqrt(np.maximum(_blur((a - mean) ** 2 * m, s) / w, 0)) + .35) * m
    half, step, n = int(22.5 / px), max(1, int(10 / px)), 128
    q = np.arange(-half, half + 1)
    g = np.exp(-(q[:, None] ** 2 + q[None] ** 2) / (2 * (half / 1.8) ** 2))
    f = np.fft.fftfreq(n, px)
    far = np.hypot(f[:, None], f[None])
    band, ring = (far >= 1 / 11) & (far <= 1 / 3.5), (far * n * px).astype(int)
    size = np.maximum(np.bincount(ring.ravel()), 1)
    Z, M, A = (np.pad(v, half) for v in (z, m, (h >= 1) * m))
    hits = total = 0
    for y in range(0, h.shape[0], step):
        for x in range(0, h.shape[1], step):
            if not m[y, x]:
                continue
            total += 1
            cut = slice(y, y + 2 * half + 1), slice(x, x + 2 * half + 1)
            w = g * M[cut]
            if w.sum() < .35 * g.sum() or (w * A[cut]).sum() < .03 * w.sum():
                continue
            p = np.abs(np.fft.fft2(Z[cut] * w, (n, n))) ** 2
            usual = np.bincount(ring.ravel(), p.ravel()) / size
            usual = np.convolve(np.pad(usual, 2, "edge"), np.ones(5) / 5, "valid")
            hits += (p / np.maximum(usual[ring], 1e-9))[band & (p > .15 * p[band].max())].max(initial=0) >= ROW_CONTRAST
    return hits / max(total, 1)


def crowns(ring):
    """From Meta's 1 m map (photos of 2016-2020): trees of 2 m or more per hectare, and the
    share of the plot planted in rows."""
    lon, lat = sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)
    o, k = 20037508.342789244, math.cos(math.radians(lat))
    xy = [(p[0] * o / 180, math.log(math.tan(math.pi / 4 + math.radians(p[1]) / 2)) * o / math.pi) for p in ring]
    tx, ty = int((lon + 180) / 360 * 1024), int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * 1024)
    key = "".join(str((tx >> b & 1) + 2 * (ty >> b & 1)) for b in range(9, -1, -1))
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY="3", GDAL_HTTP_TIMEOUT="60"):
        with rasterio.open(CHM.format(key)) as r:
            w = from_bounds(min(p[0] for p in xy), min(p[1] for p in xy), max(p[0] for p in xy), max(p[1] for p in xy),
                            r.transform).round_offsets().round_lengths()
            im, t, res = r.read(1, window=w, boundless=True, fill_value=0), r.window_transform(w), r.res[0]
    x, y = np.meshgrid(t.c + (np.arange(im.shape[1]) + .5) * res, t.f - (np.arange(im.shape[0]) + .5) * res)
    d = _distance(xy, x, y) * k  # web-mercator metres to real ones
    on = d >= EDGE if (d >= EDGE).sum() > 100 else d >= 0
    return len(_groups((im >= 2) & on)) / max(on.sum() * (res * k) ** 2, 1) * 1e4, planted_rows(im, d, res * k)


def measure(ring, last_year, s2_clear, emb_last=2025):
    """The numbers behind the verdict (plain floats), or None if something can't be measured."""
    import warnings
    ring = [tuple(p[:2]) for p in ring]
    if ring[0] == ring[-1]:
        ring = ring[:-1]
    # The satellite's own grid (UTM, whole tens of metres): shifted squares would blur small things.
    lon, lat = sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)
    crs = f"EPSG:{326 if lat >= 0 else 327}{int((lon + 180) // 6) + 1:02d}"
    ux, uy = transform("EPSG:4326", crs, [p[0] for p in ring], [p[1] for p in ring])
    flat = list(zip(ux, uy))
    area = abs(sum((a[0] - ux[0]) * (b[1] - uy[0]) - (b[0] - ux[0]) * (a[1] - uy[0]) for a, b in zip(flat, flat[1:] + flat[:1]))) / 2
    span = max(ux) - min(ux) + 60, max(uy) - min(uy) + 60
    cell = 10 * max(1, math.ceil(math.sqrt(span[0] * span[1] / 100 / 20000)))  # very large plots: coarser
    x0, y1 = math.floor((min(ux) - 30) / 10) * 10, math.ceil((max(uy) + 30) / 10) * 10
    w, h = math.ceil((max(ux) + 30 - x0) / cell), math.ceil((y1 - min(uy) + 30) / cell)
    x, y = np.meshgrid(x0 + (np.arange(w) + .5) * cell, y1 - (np.arange(h) + .5) * cell)
    d = _distance(flat, x, y)
    on = d >= EDGE
    if on.sum() < 4:  # tiny plot: its innermost squares
        on = d >= np.sort(d.ravel())[-min(6, d.size)]
    geom = ee.Geometry.Polygon([[list(p) for p in ring]]).buffer(60)
    grid = {"dimensions": {"width": w, "height": h}, "crsCode": crs,
            "affineTransform": {"scaleX": cell, "shearX": 0, "translateX": x0, "shearY": 0, "scaleY": -cell, "translateY": y1}}

    def get(img, names):
        a = ee.data.computePixels({"expression": img.toFloat().unmask(-99), "fileFormat": "NUMPY_NDARRAY", "grid": grid})
        v = np.stack([a[n].astype("float32") for n in names])
        return np.where(v <= -98, np.nan, v)
    years, emb = list(range(FIRST_YEAR, last_year + 1)), list(range(FIRST_YEAR, min(last_year, emb_last) + 1))
    cov = []
    for part in (emb[:5], emb[5:]):  # one file can't name all the bands
        if part:
            v = get(ee.Image.cat([ee.ImageCollection("GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL").filterDate(f"{q}-01-01", f"{q + 1}-01-01")
                                  .filterBounds(geom).mosaic().select([f"A{i:02d}" for i in range(64)], [f"e{q}_{i}" for i in range(64)])
                                  for q in part]), [f"e{q}_{i}" for q in part for i in range(64)])[:, on].reshape(len(part), 64, -1)
            cov += [cover(q.T.astype("float64")) for q in v]
    cov = np.array(cov)
    im, names = [], []
    for q in years:
        s2 = s2_clear(geom, f"{q}-01-01", f"{q + 1}-01-01")
        im += [s2.select("ndvi").reduce(ee.Reducer.percentile([10])).rename(f"low{q}"), s2.select(["B2", "B4"]).median().rename([f"b{q}", f"r{q}"]),
               s2.filterDate(f"{q}-08-01", f"{q}-12-31").map(lambda i: i.normalizedDifference(["B3", "B11"]).gt(0)).mean().rename(f"w{q}")]
        names += [f"low{q}", f"b{q}", f"r{q}", f"w{q}"]
    v = get(ee.Image.cat(im + [ee.Image("MERIT/Hydro/v1_0_1").select("upa").rename("upa")]), names + ["upa"])
    low, b, r, wet = (v[k:-1:4] for k in range(4))
    trees, rows = crowns(ring)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = cov[:, ~np.isnan(cov).any(0)]
        if not c.size:
            return None
        slope = np.polyfit(np.arange(len(c)), c, 1)[0]
        small = math.sqrt(area / (area + SMALL_M2))
        # A roof, tank or net turns some squares blue against their own past and the rest of the plot.
        blue = (b - r) / (b + r)
        change = blue[3:] - np.nanmedian(blue[:3], 0)
        change = change - np.nanpercentile(np.where(on, change, np.nan), 40, axis=(1, 2), keepdims=True)
        new = [(max(_groups((np.nan_to_num(a, nan=-9) > .15) & on), default=0) * cell * cell, q) for a, q in zip(change, years[3:])]
        out = {"plants_lost": math.sqrt(np.clip(-slope * 8, 0, None).mean()) * small,
               "low_green_lost": float(np.nanmean((np.nanmedian(low[:3], 0) - np.nanmedian(low[-3:], 0))[on])),
               "crowns": math.sqrt(trees) * small, "rows": float(rows),
               "structure_m2": float(max(new)[0]), "structure_year": max(new)[1],
               "river_km2": float(np.nan_to_num(np.nanmax(np.where(d >= -20, v[-1], np.nan)))),
               "water": float(np.nan_to_num(np.nanmax(np.where(d >= -30, np.nanmean(wet, 0), np.nan)))),
               "cover_by_year": [round(float(k), 4) for k in c.mean(1)]}
    return None if any(isinstance(k, float) and k != k for k in out.values()) else out
