# Land check agent — V2 (test version)

Checks farm parcels drawn as KML for tree clearing and buildings since 2017, using free
satellite data in Google Earth Engine. This is a test tool on this computer, not yet part
of the Fieldproof app.

## Check your own parcels

1. Draw each parcel in Google Earth and export the KML (see the steps in the chat), or use
   any KML with polygons. One file can hold many parcels.
2. Put the KML files in one folder, for example `kml-tests/batch1/`.
3. Ask Claude to run the check on that folder, or run it yourself in a terminal:

   ```
   cd landcheck-agent
   .venv\Scripts\python landcheck.py check ..\kml-tests\batch1
   ```

4. Open `report\report.html` inside that folder. Each parcel shows the verdict, the
   reasons, the confidence, spring satellite pictures from 2017 and this year, what the
   agent sees (its trees / crops / built-up map) and the tree area for every year.
5. Compare each verdict with what you know about the parcel, and note where it is wrong.
   Those notes become our first own training labels.

Name parcels with what you expect ("Ram's field — orchard cut 2020") so the report is easy
to judge.

## Reports from the dashboard (Land check tab)

Anyone on the Fieldproof dashboard (admin, state lead, NGO) can upload a KML on the
**Land check** tab. The upload waits in the database until the worker on this computer
picks it up, checks the parcels and stores the report, which then opens from the tab.

```
cd landcheck-agent
.venv\Scripts\python worker.py
```

Keep that window open while checks should run; the tab shows whether the agent is
running. `DATABASE_URL` picks the database (default: the local docker compose one). For
the cloud server the worker needs an Earth Engine service-account key on the server
instead of this computer's sign-in.

## What the verdicts mean

| Verdict | When |
|---|---|
| Approve | No lasting tree loss, no building inside, and the agent is at least 80 % sure |
| A person checks | Small tree loss (300–1,000 m²), a change only along the edge, a building on the edge, Global Forest Watch disagrees, or the agent is unsure |
| Flag | Lasting tree loss over 1,000 m² or 20 % of the parcel's trees, or a building well inside the parcel — and the agent is at least 80 % sure |

"Lasting" means the trees are still gone in the best of the last three years, so a crop
harvest or a felling that grew back is not flagged.

## How it works

For each 10 m square and each year from 2017 the agent reads Sentinel-2 (10 land bands in
three seasons, greenness and moisture through the year), Sentinel-1 radar, and Google's
AlphaEarth yearly summary (to 2025). A random-forest model turns these into the chance of
trees, crops, shrub, built-up, bare or water. The rules above turn the yearly maps into a
verdict. Buildings come from Google Open Buildings (traced from 0.5 m imagery), and Global
Forest Watch is a second opinion.

## Speed (Dec 2026)

About 20–30 s per parcel instead of ~5 min, with exactly the same numbers and verdicts
(checked parcel by parcel against the old version):

- Earth Engine retrains the random forest (~50 s) in every request that uses it, so
  parcels go in groups of 6 per request (`LANDCHECK_GROUP`), 3 groups at a time
  (`LANDCHECK_WORKERS`), and the land-cover pictures come from the same request (drawn
  locally) instead of retraining for each picture.
- The training points travel as text, one line per point: as 3,600 separate features
  every request needed ~270 MB just to write, which killed the server's worker (700 MB).
- Parcels where several Sentinel-2 tiles overlap (300+ images a year) are found with a
  quick count and checked alone in two-year pieces; a request that runs out of memory is
  split and retried; a parcel that still can't be checked shows as "A person checks"
  with the reason, and the rest of the upload carries on.
- The dashboard takes at most 150 parcels per upload.

## Accuracy update (Dec 2026)

Scored on 47 hand-checked parcels from batch 1 (mostly Tamil Nadu / Andhra / Telangana):
**21 → 42 right**, "A person checks" 23 → 5, no cleared plot approved, no clean plot flagged.

- Model retrained with 5,177 extra points from Tamil Nadu, Andhra/Telangana and Punjab
  (`training_south.json`); the first model read dry bare soil there as built-up. Held-out
  accuracy 93.7 % over all regions. Checks take ~60 % longer (bigger model).
- New witness per year: dry-season (Feb–May) green area. A Flag for tree loss now needs radar,
  dry-season greenness or Global Forest Watch to agree; model-only loss goes to a person.
- A large drop in the latest year, confirmed the same way, is flagged as a recent clearing.
- 2017–19 baseline is the median (one odd year can't fake a clearing); built-up growth must last
  two of the last three years; building outlines count only with ≥ 50 m² inside the parcel;
  cut-and-regrown trees and edge-only changes are notes, not reviews.
- Every result keeps its raw numbers (`raw` in results.json), so rule changes can be re-scored
  offline against checked parcels.

## V4: strict flags (Dec 2026)

A wrong Flag hurts a farmer, so a tree-loss Flag now needs all three:
- at least 1,000 m² of trees gone (no more "100 % of a small patch");
- two independent sources agreeing: radar ≥ 1.5 dB lower, Dynamic World tree drop,
  dry-season green area gone, or Global Forest Watch;
- Meta's 1 m map showing tall trees (≥ 3 m) there around 2019 for at least half the loss
  (cut shrubs are not deforestation).

One source → a person checks; nothing outside the model → only a note. Built-up growth needs a
building outline or Dynamic World's built-up area growing too. Flags show "N independent
sources agree" instead of the model's pixel certainty. Batch 1 (user's answers): 44/47, no
false flags; batch-2 reports (1648y, 2425sat, 3814ram, 3943Jar) all right.

## V5: plant cover and a risk score learned from the team (Dec 2026)

The team's decisions on 110 farmers are the answer key. They also reject plots that lost scrub or
scattered trees, which the 10 m land-cover map misses. V5 decides on that:

- `plantcover.py`: a small neural net learned, from Meta's open 1 m canopy map (v2, CC BY 4.0) on
  150 areas around the farms, what share of a 10 m square is under plants of 1 m or more, given
  its AlphaEarth numbers. Run on every year since 2017 it shows plants coming and going.
- `risk.json`: three signals turned into a risk score by `tune_risk.py`: plants disappearing year
  after year, the year's lowest green falling, and trees counted on the 1 m map (photos of
  2016-20). Low = Approve, clearly high = Flag, in between = a person (`REJECT_MARGIN`).
- After the team's Google Earth check of seven cases: a 5 m strip along the boundary is ignored
  (drawn boundaries are a few metres off; a shed that only touches the edge is fine), plots under
  about 2,000 m² count less, and these go to a person: a structure of 500 m² or more put up since
  2019 (squares turning blue against the rest of the plot), a river within 20 m (250 km² or more
  draining into it), standing water, and a plot much greener in the driest months than in 2017-19
  (`GREENER`: trees or a plantation may stand there now).
- Orchards (`plantcover.planted_rows`, `ORCHARD`): the programme intercrops with crops, not with trees
  already standing. Plants in even rows on 30 % of the plot on Meta's 1 m map go to a person, whatever
  the risk score, so the team can ask the farmer; an orchard that was cut (30 % covered before, under
  5 % now) is judged as a clearing. The map's photos are from 2016-20: younger orchards are not seen.
- Buildings, river beds and clearings seen by two outside witnesses still go to a person. The other
  old rules are notes.

| 110 farmers, each judged by rules that never saw them | to a person | right | wrong approvals | wrong rejections |
|---|---|---|---|---|
| Old agent | 12 % | 45 % | 55 % | 50 % |
| Strict approval | 40 % | 50 % | 50 % | 50 % |
| V5 | 19 % | 72 % | 33 % | 24 % |
| V5.1 | 18 % | 79 % | 21 % | 22 % |
| V5.2 (`GREENER`) | 23 % | 80 % | 18 % | 22 % |
| V5.3 (`ORCHARD`) | 26 % | 79 % | 18 % | 23 % |

Tested on a Google Earth review of 189 more farmers and not adopted: approving more of the risk
0.46-0.65 plots. It fits the review, but on the database answers wrong approvals go from about 9 to 30.

The structure and river limits rest on one confirmed case each; check them as more come in.
Tested without gain: orchards from AlphaEarth, learned from planted rows near the farms (found 26 %
of them at 3 % false alarms, and did not match the team's cases);
AlphaEarth or TESSERA numbers
directly, FAO Whisp's layers (forest scale), Meta canopy v1 against v2 (same photos).
More decisions: add them to the signals file and run `python tune_risk.py signals.json --write`.

The latest year counts from July on (`newest_year`): before, every check failed on 1 January.

## Limits of this version

- The model learned from 7,336 points where two global maps agree (ESA WorldCover and
  Google Dynamic World, 2021), in western UP, Marathwada–Vidarbha and central MP — not yet
  from our own farms. On held-out points of that kind it is right 94 % of the time (90 %
  for the current year, which has no AlphaEarth data yet); on real farms it will be lower.
- The 80 % confidence bar and the m² thresholds are not calibrated yet.
- 10 m pixels: single trees and tiny sheds are not visible.

## Rules added after the first blind test (28 Oct 2026)

- **Land type now** is the headline: the current year so far, with the last full year shown
  below it (a river can move, a field can be built on).
- **Water / river bed**: if a parcel is under water at least 25 % of the time since 2017
  (Sentinel-2 water index, which also catches muddy river water), it is called water / river
  bed and sent to a person as "not farmland".
- **Cut and grew back**: a drop of at least 1,000 m² or 20 % of the trees that grows back to
  90 % later, confirmed by radar (0.5 dB lower than other years) or Global Forest Watch, is
  sent to a person as "looks like a plantation harvest". Lasting loss is still flagged.

`my_labels.json` holds parcels our team has confirmed. Add each checked KML there; once
there are a few hundred they become training data.

## Files

- `landcheck.py` — the agent (`train`, `accuracy`, `check`)
- `training_2021.json` — the training points (`python landcheck.py train` rebuilds it)
- Earth Engine project: set `EE_PROJECT`, or put the project id on one line in
  `landcheck-agent/.ee-project` (git-ignored); on the server it is read from the
  service-account key (`EE_KEY_FILE`). The PC sign-in is stored by
  `earthengine authenticate` in your user profile, not here.
