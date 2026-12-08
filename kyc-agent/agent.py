"""KYC agent: checks the Aadhaar of farmers waiting for review, one at a time.

It only talks to the API's agent port (inside the server, never public):
  GET  /v1/agent/kyc/queue       farmers whose Aadhaar waits and no agent has checked
  GET  /v1/agent/files/{id}      an Aadhaar photo
  POST /v1/agent/kyc/{farmer}    the decision; the API writes it exactly like a person's

KYC_SCOPE=test (default) checks only test farmers; KYC_SCOPE=all checks everyone.
Nothing here contacts the farmer.
"""
import json
import os
import time
import traceback
import urllib.error
import urllib.request

import kyc

API = os.environ.get("API_URL", "http://api:8081").rstrip("/")
SCOPE = "all" if os.environ.get("KYC_SCOPE", "test") == "all" else "test"
IDLE = int(os.environ.get("KYC_IDLE_SECONDS", "30"))
# qr: the UIDAI-signed QR decides (the first version). text (V1): the printed
# name, district and state decide; a signed QR of the same person is a bonus.
MODE = "text" if os.environ.get("KYC_MODE", "qr") == "text" else "qr"


def call(method, path, body=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = r.read()
    return out if raw else json.loads(out or b"{}")


failed = {}  # (farmer, photos) -> tries, so one bad case never blocks the queue

# A photo can kill the process (out of memory) before any error is caught. The
# case being checked is written to disk first; finding it there after a restart
# means it killed the agent. After CRASH_LIMIT kills it goes to a person.
STATE_DIR = os.environ.get("KYC_STATE_DIR", "/tmp")
CURRENT = os.path.join(STATE_DIR, "kyc-current")
CRASHES = os.path.join(STATE_DIR, "kyc-crashes.json")
CRASH_LIMIT = 2


def job_key(job):
    return job["farmerId"] + ":" + ",".join(job["fileIds"])


def load_crashes():
    try:
        with open(CRASHES) as f:
            crashes = json.load(f)
    except (OSError, ValueError):
        crashes = {}
    try:
        with open(CURRENT) as f:
            key = f.read().strip()
        os.remove(CURRENT)
        if key:
            crashes[key] = crashes.get(key, 0) + 1
            print(f"the last case stopped the agent ({crashes[key]} time(s))", flush=True)
            with open(CRASHES, "w") as f:
                json.dump(crashes, f)
    except OSError:
        pass
    return crashes


def give_up(job):
    """Too heavy to read here: leave the Aadhaar to a person, like any unsure case."""
    body = {"result": "unsure", "note": "The agent could not read these photos (they stopped it). A person checks.",
            "message": "", "fileIds": job["fileIds"], "card": {"source": "none"}}
    try:
        out = call("POST", f"/v1/agent/kyc/{job['farmerId']}", body)
        print(f"{job['code']}: {out.get('result')} (photos stopped the agent)", flush=True)
    except urllib.error.HTTPError as e:
        print(f"{job['code']}: API said {e.code}", flush=True)


def check(job):
    photos = [call("GET", f"/v1/agent/files/{fid}", raw=True) for fid in job["fileIds"]]
    try:
        if MODE == "text":
            import ocr
            try:
                qr = kyc.read_card(photos)  # only for the bonus
            except Exception:
                qr = None
            d = ocr.decide_text(job, ocr.read_all(photos), qr)
        else:
            d = kyc.decide(job, kyc.read_card(photos))
    except Exception:
        traceback.print_exc()
        card = kyc.Card(problem="The agent could not read the photos")
        d = kyc.Decision("unsure", card.problem, card=card)
    c = d.card
    body = {
        "result": d.result, "method": MODE, "note": d.note, "message": d.message, "fileIds": job["fileIds"],
        "card": {"source": c.source, "signatureOk": c.signature_ok, "name": c.name, "district": c.district,
                 "place": c.place, "state": c.state, "birth": c.birth, "gender": c.gender, "last4": c.last4,
                 "nameScore": d.score},
    }
    try:
        out = call("POST", f"/v1/agent/kyc/{job['farmerId']}", body)
        print(f"{job['code']}: {out.get('result')} ({c.source}{', signed' if c.signature_ok else ''})", flush=True)
    except urllib.error.HTTPError as e:
        if e.code == 409:  # decided meanwhile or new photos: it comes back in the queue if needed
            print(f"{job['code']}: skipped, changed while checking", flush=True)
        else:
            print(f"{job['code']}: API said {e.code} {e.read()[:200]!r}", flush=True)
            raise


def main():
    print(f"KYC agent: {API}, scope {SCOPE}, mode {MODE}, {len(kyc.KEYS)} UIDAI certificate(s)", flush=True)
    crashes = load_crashes()
    while True:
        try:
            jobs = call("GET", f"/v1/agent/kyc/queue?scope={SCOPE}&limit=50").get("jobs") or []
        except Exception as e:
            print(f"queue: {e}", flush=True)
            time.sleep(IDLE)
            continue
        todo = [j for j in jobs if failed.get((j["farmerId"], tuple(j["fileIds"])), 0) < 3]
        for job in todo:
            key = job_key(job)
            if crashes.get(key, 0) >= CRASH_LIMIT:
                give_up(job)
                continue
            try:
                with open(CURRENT, "w") as f:
                    f.write(key)
                check(job)
            except Exception:
                traceback.print_exc()
                k = (job["farmerId"], tuple(job["fileIds"]))
                failed[k] = failed.get(k, 0) + 1
            finally:
                try:
                    os.remove(CURRENT)
                except OSError:
                    pass
        if not todo:
            time.sleep(IDLE)


if __name__ == "__main__":
    main()
