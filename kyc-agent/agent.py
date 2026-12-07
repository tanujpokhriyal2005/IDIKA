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


def call(method, path, body=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = r.read()
    return out if raw else json.loads(out or b"{}")


failed = {}  # (farmer, photos) -> tries, so one bad case never blocks the queue


def check(job):
    photos = [call("GET", f"/v1/agent/files/{fid}", raw=True) for fid in job["fileIds"]]
    try:
        card = kyc.read_card(photos)
        d = kyc.decide(job, card)
    except Exception:
        traceback.print_exc()
        card = kyc.Card(problem="The agent could not read the photos")
        d = kyc.Decision("unsure", card.problem, card=card)
    c = d.card
    body = {
        "result": d.result, "note": d.note, "message": d.message, "fileIds": job["fileIds"],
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
    print(f"KYC agent: {API}, scope {SCOPE}, {len(kyc.KEYS)} UIDAI certificate(s)", flush=True)
    while True:
        try:
            jobs = call("GET", f"/v1/agent/kyc/queue?scope={SCOPE}&limit=50").get("jobs") or []
        except Exception as e:
            print(f"queue: {e}", flush=True)
            time.sleep(IDLE)
            continue
        todo = [j for j in jobs if failed.get((j["farmerId"], tuple(j["fileIds"])), 0) < 3]
        for job in todo:
            try:
                check(job)
            except Exception:
                traceback.print_exc()
                k = (job["farmerId"], tuple(job["fileIds"]))
                failed[k] = failed.get(k, 0) + 1
        if not todo:
            time.sleep(IDLE)


if __name__ == "__main__":
    main()
