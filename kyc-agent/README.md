# KYC agent

Checks the Aadhaar of farmers waiting for review, the way a reviewer would:

1. Reads the QR code on the Aadhaar photos (OpenCV, on our own server: no OCR service, no UIDAI call).
2. **Secure QR** (cards and e-Aadhaar since 2019): checks UIDAI's digital signature with UIDAI's public
   certificates (`uidai_*.cer`, UIDAI's "DS Unique Identification Authority of India" signing keys from
   2017 to 2029, downloaded from backend.uidai.gov.in). A card is signed with the key in use when it was
   printed, so all are kept. Only signed data is trusted to decide on. (The `okyc-publickey.cer` linked on
   UIDAI's offline e-KYC page is a vendor certificate, not UIDAI's: don't use it.)
3. Compares the name and the district / block / village with what the surveyor entered.

| What it finds | Decision | What happens |
|---|---|---|
| Signed QR, same name (any order, initials allowed), same district | **Approved** | Aadhaar approved; any open fix task closes |
| Signed QR, clearly different name | **Rejected** | Task with a message on the surveyor's phone, like a person's rejection |
| Spelling differs a little, address in another district, old unsigned QR, no readable QR, same Aadhaar on another farmer | **Not sure** | Stays *To review* for a person, with the agent's note. Nothing goes to the surveyor |

The agent never uses *Pending*: on the dashboard Pending means "sent back to the surveyor".

Every decision is shown on the dashboard as **DECISION BY KYC AGENT**. A person can change it; the
page then shows "Changed from the KYC agent's decision". New photos from the surveyor clear the
agent's decision and the agent checks again.

Nothing is sent to the farmer: no SMS, no OTP, no alert. Only the last 4 digits of the Aadhaar number
are stored.

## How it runs

`agent.py` asks the API for work on its agent port (8081), which is only reachable inside the server
(Caddy forwards only the public port). It never touches the database: decisions go through the same
code as a person's decision (`backend/internal/api/decisions.go`).

| Setting | Default | |
|---|---|---|
| `API_URL` | `http://api:8081` | the API's agent port |
| `KYC_SCOPE` | `test` | `test`: only test farmers. `all`: every farmer |
| `KYC_IDLE_SECONDS` | `30` | wait when there is nothing to check |

Tests of the name and place rules: `python -m pytest -q test_kyc.py`.

## Test farmers

A surveyor marked as a test account (dashboard → Surveyors → Manage → Make a test account) gets a
**Test farmer** switch on step 1 of the app. Test farmers are marked TEST, may skip the land record,
water photo and boundary (sample boundary, KML upload or skip), are never counted in the dashboard's
numbers, reports or payments, and can't move to payment.
