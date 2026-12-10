"""Land check worker: takes the KML checks uploaded on the Fieldproof dashboard (Land
check tab), runs the land check agent on them and stores each report back, so it opens
from the dashboard.

  .venv\\Scripts\\python worker.py          runs until stopped (Ctrl+C)

DATABASE_URL points at the Fieldproof database; it defaults to the local one started by
docker compose. Earth Engine access comes from `earthengine authenticate` on this
computer.
"""
import collections
import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback

import psycopg

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://fieldproof:fieldproof@localhost:5432/fieldproof")
POLL_SECONDS = 10
# Watchdog: a check that moves forward for none of this long (no numbers, picture or
# parcel done) is stuck; the worker then restarts itself (the server's restart policy
# starts it again) and the check continues from the parcels already saved.
STALL_SECONDS = int(os.environ.get("LC_STALL_SECONDS", 20 * 60))
RAW_DIR = os.environ.get("LC_RAW_DIR", "")  # test lab only: where to keep each check's raw numbers
# A check paused, deleted or restarted on the dashboard that the worker still hasn't let
# go of after this long (stuck in a request): restart too.
LET_GO_SECONDS = 2 * 60
WATCH = {"id": None, "last": 0.0, "off_since": None}  # the check being worked on


def moved():
    WATCH["last"] = time.time()


def restart(why):
    print(f"watchdog: {why}; restarting the worker (the check continues from its saved parcels)", flush=True)
    os._exit(3)


def heartbeat(stop):
    """Tells the dashboard the agent is running, every 30 seconds, even mid-check, and
    watches that the check under way still moves forward."""
    while not stop.is_set():
        try:
            with psycopg.connect(DATABASE_URL, autocommit=True) as c:
                c.execute("""INSERT INTO land_check_agent (id, seen_at) VALUES (1, now())
                             ON CONFLICT (id) DO UPDATE SET seen_at = now()""")
                cid = WATCH["id"]
                if cid:
                    stall = WATCH.get("stall") or STALL_SECONDS
                    if time.time() - WATCH["last"] > stall:
                        restart(f"no progress for {stall // 60} minutes")
                    row = c.execute("SELECT status FROM land_checks WHERE id = %s", (cid,)).fetchone()
                    if not row or row[0] != "running":
                        WATCH["off_since"] = WATCH["off_since"] or time.time()
                        if time.time() - WATCH["off_since"] > LET_GO_SECONDS:
                            restart("the check was paused, deleted or restarted, but a request is still hanging")
                    else:
                        WATCH["off_since"] = None
        except Exception as e:  # the next beat tries again
            print("heartbeat:", e, flush=True)
        stop.wait(30)


def claim(conn):
    """Takes the oldest waiting check, if any, and marks it as being checked."""
    # Parcels saved before a pause or restart stay done.
    return conn.execute("""
        UPDATE land_checks SET status = 'running', started_at = now(), error = '', note = '', last_progress_at = now(),
               parcels_done = (SELECT count(*) FROM land_check_parcels p WHERE p.check_id = land_checks.id AND p.card IS NOT NULL)
        WHERE id = (SELECT id FROM land_checks WHERE status = 'queued' ORDER BY created_at
                    FOR UPDATE SKIP LOCKED LIMIT 1)
        RETURNING id, name, file_name, kml, parcels""").fetchone()


class CheckStopped(Exception):
    pass


class Progress:
    """Saves how far a check is (0-100 %) every few seconds for the dashboard's bar.

    The agent reports real steps (a parcel's satellite numbers, each picture). Between
    steps the bar creeps on with the time a check usually takes, but never past the work
    actually under way, and it stays below 100 until the report is saved. It also notices
    when someone paused or deleted the check on the dashboard."""

    def __init__(self, check_id, parcels):
        import landcheck
        self.id = check_id
        self.t0 = time.time()
        self.state = {"units": 0, "total": parcels * landcheck.UNITS_PER_PARCEL, "done": 0, "started": 0, "parcels": parcels}
        # Parcels go to Earth Engine in groups, a few groups at a time; a round of groups
        # takes about five minutes.
        groups = math.ceil(parcels / landcheck.GROUP)
        self.expected = 30 + math.ceil(groups / landcheck.WORKERS) * 300
        self.shown = 0
        self.stopped = False
        self.halt = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def update(self, state):  # called by the agent from its parcel threads
        if (state["units"], state["done"]) != (self.state["units"], self.state["done"]):
            moved()
        self.state = state
        if self.stopped:
            raise CheckStopped()

    def percent(self):
        s = self.state
        real = s["units"] / s["total"]
        ceiling = s["started"] / s["parcels"]  # as if every parcel under way were finished
        by_time = (time.time() - self.t0) / self.expected
        pct = max(real, min(by_time, ceiling * 0.95))
        return max(1, min(99, int(pct * 100)))

    def loop(self):
        with psycopg.connect(DATABASE_URL, autocommit=True) as c:
            while not self.halt.is_set():
                pct = max(self.shown, self.percent())
                row = c.execute("""UPDATE land_checks SET progress = %s, parcels_done = %s, last_progress_at = to_timestamp(%s)
                                   WHERE id = %s AND status = 'running' RETURNING id""",
                                (pct, self.state["done"], WATCH["last"], self.id)).fetchone()
                self.shown = pct
                if not row:  # paused, stopped or deleted on the dashboard
                    self.stopped = True
                self.halt.wait(3)


def run(conn, check_id, name, file_name, kml, parcels):
    import datetime
    import landcheck  # loads Earth Engine; imported here so a sign-in problem shows on the check
    work = tempfile.mkdtemp(prefix="landcheck-")
    WATCH.update(id=check_id, off_since=None, stall=None)
    moved()
    prog = Progress(check_id, parcels)
    prog.thread.start()
    pc = psycopg.connect(DATABASE_URL, autocommit=True)  # for parcels saved from the agent's threads
    plock = threading.Lock()
    try:
        src = os.path.join(work, "upload.kml")
        with open(src, "w", encoding="utf-8") as f:
            f.write(kml)
        out = os.path.join(work, "report")
        # Every parcel gets a row (shown as "being checked" until its result is in), and
        # the page around them, so the dashboard can show the report as it fills in.
        names = [p[0] for p in landcheck.read_parcels(src)]
        conn.execute("UPDATE land_checks SET shell = %s WHERE id = %s",
                     (landcheck.page_shell(name, len(names), datetime.date.today().year), check_id))
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO land_check_parcels (check_id, idx, name) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                            [(check_id, i, n) for i, n in enumerate(names)])
        saved = {i: {"name": n, "verdict": v, "card": c} for i, n, v, c in conn.execute(
            "SELECT idx, name, verdict, card FROM land_check_parcels WHERE check_id = %s AND card IS NOT NULL", (check_id,))}
        if saved:
            print(f"  {len(saved)} parcel(s) already done before, continuing with the rest", flush=True)

        def on_parcel(i, pname, verdict, card):
            with plock:
                pc.execute("UPDATE land_check_parcels SET verdict = %s, card = %s, done_at = now() WHERE check_id = %s AND idx = %s",
                           (verdict, card, check_id, i))
            moved()

        def on_slow():
            # One request at a time takes longer per parcel: the watchdog waits longer too.
            WATCH["stall"] = 3 * STALL_SECONDS
            with plock:
                pc.execute("UPDATE land_checks SET note = %s WHERE id = %s",
                           ("Earth Engine's free monthly compute quota is used up, so it takes only a few requests at a time: "
                            "this check runs one request at a time and is slower than usual.", check_id))

        results = landcheck.check(src, out, title=name, progress=prog.update, saved=saved, on_parcel=on_parcel, on_slow=on_slow)
        with open(os.path.join(out, "report.html"), encoding="utf-8") as f:
            page = f.read()
        if RAW_DIR:  # test lab: keep the raw numbers, so the rules can be re-tuned without Earth Engine
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:60]
            shutil.copy(os.path.join(out, "results.json"), os.path.join(RAW_DIR, f"{safe}-{check_id}.json"))
        summary = collections.Counter(d["verdict"] for d in results)
        prog.halt.set()
        prog.thread.join()
        row = conn.execute("""UPDATE land_checks SET status = 'done', report = %s, summary = %s, finished_at = now(),
                               progress = 100, parcels_done = %s
                        WHERE id = %s AND status = 'running' RETURNING id""", (page, json.dumps(summary), len(results), check_id)).fetchone()
        if row:  # the full report has every parcel: the saved ones are no longer needed
            conn.execute("DELETE FROM land_check_parcels WHERE check_id = %s", (check_id,))
        print(f"done: {name} ({len(results)} parcels) {dict(summary)}", flush=True)
    finally:
        prog.halt.set()
        WATCH.update(id=None, off_since=None, stall=None)
        pc.close()
        shutil.rmtree(work, ignore_errors=True)


def main():
    stop = threading.Event()
    threading.Thread(target=heartbeat, args=(stop,), daemon=True).start()
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        # A check left half-done (the worker was stopped) goes back in line.
        n = conn.execute("UPDATE land_checks SET status = 'queued', started_at = NULL WHERE status = 'running'").rowcount
        if n:
            print(f"{n} unfinished check(s) put back in line", flush=True)
        print("Land check worker running. Waiting for uploads...", flush=True)
        try:
            while True:
                job = claim(conn)
                if not job:
                    time.sleep(POLL_SECONDS)
                    continue
                check_id, name, file_name, kml, parcels = job
                print(f"checking: {name} ({file_name})", flush=True)
                try:
                    run(conn, check_id, name, file_name, kml, parcels)
                except CheckStopped:
                    print(f"stopped (paused or deleted on the dashboard): {name}", flush=True)
                except (Exception, SystemExit) as e:
                    traceback.print_exc()
                    msg = str(e).strip() or e.__class__.__name__
                    conn.execute("UPDATE land_checks SET status = 'failed', error = %s, finished_at = now() WHERE id = %s AND status = 'running'",
                                 (("The agent could not finish this check: " + msg)[:500], check_id))
        except KeyboardInterrupt:
            print("stopped", flush=True)
        finally:
            stop.set()


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    main()
