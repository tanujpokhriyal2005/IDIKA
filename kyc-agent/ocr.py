"""V1 Aadhaar reading without the QR code: the printed English text.

Tesseract runs inside this container (no outside service sees the card).
From the photos it finds the name (the line above the date of birth), and
from the address the state (from the list of states) and the district
(after "DIST:", or the part of the address just before the state).
"""
import difflib
import os
import re
import subprocess
from dataclasses import dataclass, field

import cv2
import numpy as np

STATES = [
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur",
    "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana",
    "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal", "Andaman and Nicobar Islands", "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Jammu and Kashmir", "Ladakh", "Lakshadweep", "Puducherry",
]
STATE_ALIASES = {"TAMILNADU": "Tamil Nadu", "ORISSA": "Odisha", "PONDICHERRY": "Puducherry", "UTTARANCHAL": "Uttarakhand",
                 "CHATTISGARH": "Chhattisgarh", "NCT OF DELHI": "Delhi"}
NOT_NAME = {"GOVERNMENT", "INDIA", "UNIQUE", "IDENTIFICATION", "AUTHORITY", "AADHAAR", "AADHAR", "MALE", "FEMALE",
            "ADDRESS", "DOB", "YEAR", "BIRTH", "ENROLMENT", "ISSUE", "DATE", "VID", "HELP", "WWW"}
DOB_RE = re.compile(r"(D\s*[O0]\s*B|DATE\s+OF\s+BIRTH|YEAR\s+OF\s+BIRTH|\bYOB\b|\b\d{2}[/-]\d{2}[/-]\d{4}\b)", re.I)
DIST_RE = re.compile(r"\bDIST(?:RICT)?\b\s*[:.;\-]?\s*([A-Za-z][A-Za-z .]{1,40}?)\s*(?:,|;|-\s*\d|\d{6}|$)", re.I)
PIN_RE = re.compile(r"\b(\d{3}\s?\d{3})\b")


@dataclass
class Printed:
    name: str = ""
    district: str = ""
    state: str = ""
    pin: str = ""
    lines: list = field(default_factory=list, repr=False)


def _up(s):
    return " ".join(re.sub(r"[^A-Za-z ]+", " ", s).upper().split())


def _tess(img, psm):
    ok, buf = cv2.imencode(".png", img)
    r = subprocess.run(["tesseract", "stdin", "stdout", "-l", "eng", "--psm", str(psm)], input=buf.tobytes(),
                       capture_output=True, timeout=60)
    return r.stdout.decode("utf-8", "ignore")


def _upright(gray):
    """Turn a sideways or upside-down photo upright (Tesseract's page orientation)."""
    try:
        ok, buf = cv2.imencode(".png", gray)
        r = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "0"], input=buf.tobytes(), capture_output=True, timeout=60)
        m = re.search(r"Rotate:\s*(\d+)", r.stdout.decode("utf-8", "ignore"))
        rot = int(m.group(1)) if m else 0
    except Exception:
        rot = 0
    # "Rotate: N" is how far to turn the image clockwise to make it upright.
    code = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}.get(rot)
    return cv2.rotate(gray, code) if code is not None else gray


ENGINE = os.environ.get("KYC_OCR", "tesseract")  # tesseract | rapid
RAPID_SIDE = int(os.environ.get("KYC_RAPID_SIDE", "1280"))
_rapid = None


def _rapid_engine():
    """RapidOCR (PaddleOCR's text models on onnxruntime): runs here, nothing leaves the machine."""
    global _rapid
    if _rapid is None:
        import onnxruntime
        try:
            onnxruntime.disable_telemetry_events()
        except Exception:
            pass
        from rapidocr_onnxruntime import RapidOCR
        # Light settings for a small server: the photo is already upright (no
        # angle model), text found on at most a 1280 px image, 2 threads.
        _rapid = RapidOCR(det_limit_side_len=1280, det_limit_type="max", use_cls=False,
                          intra_op_num_threads=2, inter_op_num_threads=1, enable_cpu_mem_arena=False)
    return _rapid


def _rapid_lines(img):
    """Text boxes joined into lines, top to bottom (boxes on one row make one line)."""
    res, _ = _rapid_engine()(img, use_cls=False)
    if not res:
        return []
    boxes = []
    for box, text, conf in res:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        boxes.append((sum(ys) / 4, min(xs), max(ys) - min(ys), text.strip(), float(conf)))
    boxes.sort()
    h = sorted(b[2] for b in boxes)[len(boxes) // 2] or 10
    rows, cur = [], [boxes[0]]
    for b in boxes[1:]:
        if abs(b[0] - cur[-1][0]) <= 0.55 * h:
            cur.append(b)
        else:
            rows.append(cur)
            cur = [b]
    rows.append(cur)
    return [" ".join(b[3] for b in sorted(r, key=lambda b: b[1])) for r in rows]


def read_lines(data: bytes):
    """English text lines of one photo."""
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return []
    side = max(img.shape[:2])
    if side > 2200 or side < 1200:
        f = 1800 / side
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
    img = _upright(img)
    if ENGINE == "rapid":
        # RapidOCR's memory grows with the image: 1280 px is plenty for card text.
        side = max(img.shape[:2])
        small = cv2.resize(img, None, fx=RAPID_SIDE / side, fy=RAPID_SIDE / side, interpolation=cv2.INTER_AREA) if side > RAPID_SIDE else img
        return [ln for ln in _rapid_lines(cv2.cvtColor(small, cv2.COLOR_GRAY2BGR)) if ln.strip()]
    text = _tess(img, 6)
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


REL_RE = re.compile(r"FATHER|HUSBAND|MOTHER|GUARDIAN|\b[SWDC]\s*/\s*O\b|\b[SWDC]O\b", re.I)
HEAD_RE = re.compile(r"GOVERNMENT|INDIA|UNIQUE|AUTHORITY|ENROL", re.I)


def _strip_junk(ln):
    """Drop OCR specks around the words: symbols, stray lowercase letters, digits."""
    words = []
    for tok in ln.split():
        tok = re.sub(r"^[^A-Za-z]+|[^A-Za-z.]+$", "", tok)
        if not tok or re.search(r"[^A-Za-z.']", tok):
            continue
        if len(tok.strip(".")) == 1 and tok[0].islower():
            continue
        words.append(tok)
    return words


def _word_case(w):
    core = w.strip(".")
    if len(core) <= 2 and core[:1].isupper():
        return 1.0  # an initial
    if core[0].isupper() and core[1:].islower():
        return 1.0  # Title Case, how cards print names
    if core.isupper():
        return 0.7  # CAPITALS: names on letters, but also the regional line's junk
    return 0.0 if core[0].islower() else 0.4


def name_score(ln):
    """How much a line looks like a printed English name (0 = not at all). The
    regional-script name also comes out as Latin letters, but not written like a
    name: real names are Title Case (or CAPITALS), with vowels, 2-4 words."""
    if REL_RE.search(ln) or HEAD_RE.search(ln) or DOB_RE.search(ln) or len(re.findall(r"\d", ln)) > 1:
        return 0.0
    words = _strip_junk(ln)
    if not words:
        return 0.0
    kept = sum(len(w) for w in words) / max(1, len(re.sub(r"\s", "", ln)))
    case = sum(_word_case(w) for w in words) / len(words)
    vowels = sum(c in "AEIOUaeiou" for w in words for c in w) / max(1, sum(len(w) for w in words))
    size = 1.0 if 2 <= len(words) <= 4 else 0.7 if len(words) in (1, 5) else 0.2
    return min(1.0, 0.4 + kept) * case * size * (1.0 if 0.2 <= vowels <= 0.65 else 0.4)


def _best(lines, lo, hi):
    """The most name-like line in lines[lo:hi]; nearer to hi (the Father / DOB line) wins a close call."""
    best, score = "", 0.35
    lo, hi = max(0, lo), max(0, hi)
    for i in range(lo, hi):
        s = name_score(lines[i]) * (0.85 ** (hi - 1 - i))
        if s > score:
            best, score = lines[i], s
    return _clean_name(best) if best else ""


def find_name(lines):
    """The English name: on an e-Aadhaar letter, between "To" and the S/O line;
    on a card, just above the "Father/Husband" line or the date of birth."""
    for i, ln in enumerate(lines):
        if _up(ln) == "TO":
            end = next((j for j in range(i + 1, min(len(lines), i + 6)) if REL_RE.search(lines[j])), min(len(lines), i + 4))
            name = _best(lines, i + 1, end)
            if name:
                return name
    for i, ln in enumerate(lines):
        if REL_RE.search(ln) or DOB_RE.search(ln):
            top = max((k + 1 for k in range(max(0, i - 5), i) if HEAD_RE.search(lines[k])), default=i - 4)
            name = _best(lines, top, i)
            if name:
                return name
    return ""


def _clean_name(ln):
    # Keep the words written like a name; OCR junk glued to the line is lowercase.
    kept = [w for w in _strip_junk(ln) if w[0].isupper()]
    if kept:
        ln = " ".join(kept)
    words = [w for w in _up(ln).split() if w not in NOT_NAME]
    # Drop stray letters OCR makes from the regional script, keep initials next to words.
    while words and len(words[0]) == 1 and len(words) > 1 and len(words[1]) == 1:
        words.pop(0)
    if not words or sum(len(w) for w in words) < 4 or len(words) > 5:
        return ""
    letters = sum(c.isalpha() for c in ln)
    if letters < 0.6 * len(ln.replace(" ", "")):
        return ""
    return " ".join(w.title() for w in words)


def _ratio(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio()


def find_state(text_up):
    best, best_pos = "", -1
    for st in STATES + list(STATE_ALIASES):
        key = st.upper()
        hits = [m.start() for m in re.finditer(r"" + re.escape(key) + r"", text_up)]
        pos = hits[-1] if hits else -1
        if pos < 0:
            # Fuzzy: a run of words of the same length that reads almost the same.
            words = text_up.split()
            k = len(key.split())
            for i in range(len(words) - k + 1):
                if _ratio(" ".join(words[i:i + k]), key) >= 0.86:
                    pos = len(" ".join(words[:i]))
        if pos > best_pos:
            best, best_pos = STATE_ALIASES.get(key, st), pos
    return best, best_pos


def find_district(lines, state):
    text = " , ".join(lines)
    m = DIST_RE.search(text)
    if m:
        d = " ".join(w for w in _up(m.group(1)).split() if len(w) > 1)
        if d:
            return d.title()
    if not state:
        return ""
    # "..., Salem, Tamil Nadu - 636304": the part before the state. OCR often
    # breaks the state over two lines ("Tamil" / "Nadu"), so its first word is enough.
    first = state.upper().split()[0]
    parts = [p.strip() for p in re.split(r"[,\n]", text) if p.strip()]
    for i, p in enumerate(parts):
        up = _up(p)
        if state.upper() in up or (len(first) >= 4 and up.split()[:1] == [first]) or _ratio(up[:len(state)], state.upper()) >= 0.86:
            for prev in reversed(parts[:i]):
                cand = _up(re.sub(r"\b(PO|VTC|SUB DISTRICT|POST)\b\s*:?", " ", prev, flags=re.I))
                cand = " ".join(w for w in cand.split() if len(w) > 1)
                if cand and len(cand) <= 30:
                    return cand.title()
            break
    return ""


# PIN code first two digits -> state, only where the range belongs to one state
# (India Post's postal circles). Used when the state's name is not readable.
PIN_STATE = {"11": "Delhi", "12": "Haryana", "13": "Haryana", "14": "Punjab", "15": "Punjab", "17": "Himachal Pradesh",
             **{str(n): "Rajasthan" for n in range(30, 35)}, **{str(n): "Gujarat" for n in range(36, 40)},
             **{str(n): "Maharashtra" for n in (41, 42, 43, 44)}, **{str(n): "Madhya Pradesh" for n in range(45, 49)},
             "49": "Chhattisgarh", **{str(n): "Andhra Pradesh" for n in (51, 52, 53)},
             **{str(n): "Karnataka" for n in range(56, 60)}, **{str(n): "Tamil Nadu" for n in (60, 61, 62, 63, 64)},
             **{str(n): "Kerala" for n in (67, 68, 69)}, **{str(n): "West Bengal" for n in range(70, 74)},
             **{str(n): "Odisha" for n in (75, 76, 77)}, "78": "Assam"}
PIN_EXCEPT = ("403", "605", "737", "744")  # Goa, Puducherry, Sikkim, Andaman inside those ranges
# 50xxxx is left out on purpose: cards from before 2014 print Andhra Pradesh there.


def state_from_pin(pin):
    if len(pin) != 6 or pin.startswith(PIN_EXCEPT):
        return ""
    return PIN_STATE.get(pin[:2], "")


def read_printed(photos: list[bytes]) -> Printed:
    """Name from whichever photo has the date of birth; address from the one with a state."""
    out = Printed()
    for data in photos:
        lines = read_lines(data)
        out.lines += lines
        if not out.name:
            out.name = find_name(lines)
        if not out.state:
            out.state, out.district, out.pin = find_address(lines)
    return out


def find_address(lines):
    """(state, district, pin) from the address text of one photo; empty if none."""
    state, _ = find_state(_up(" ".join(lines)))
    pins = [p.replace(" ", "") for p in PIN_RE.findall(" ".join(lines))]
    pins = [p for p in pins if state_from_pin(p)]
    if not state and pins:
        state = state_from_pin(pins[-1])
    if not state:
        return "", "", ""
    return state, find_district(lines, state), pins[-1] if pins else ""


# ---------- V1 check: does the card show the app's details? ----------
# Checking a known value is far more reliable than guessing which line is
# the district: the agent only needs "is the app's district on this card?".

SAME_STATE = [{"ANDHRA PRADESH", "TELANGANA"}]  # cards from before 2014 say Andhra Pradesh


def _windows(words, n):
    for i in range(len(words) - n + 1):
        yield " ".join(words[i:i + n])


def place_on_card(place: str, text: str) -> bool:
    """The place (a district or state) is written in the text, allowing small
    OCR slips and joined or split words ("Mahabubnagar" / "Mahabub Nagar")."""
    key = " ".join(w for w in _up(place).split() if w not in {"DISTRICT", "DIST"})
    if len(key) < 3:
        return False
    words = _up(text).split()
    flat = key.replace(" ", "")
    for n in range(max(1, len(key.split()) - 1), len(key.split()) + 2):
        for w in _windows(words, n):
            if w == key or w.replace(" ", "") == flat:
                return True
            if len(flat) >= 5 and _ratio(w.replace(" ", ""), flat) >= 0.86:
                return True
    return False


def state_on_card(state: str, text: str) -> bool:
    up = _up(state)
    for group in SAME_STATE:
        if up in group:
            return any(place_on_card(s, text) for s in group)
    return place_on_card(state, text)


def name_on_card(name: str, lines):
    """('same' | 'close' | '', the printed name it matched): the app's name against
    every name-like line (never the Father / S/O lines or headings)."""
    import kyc
    best, best_line = "", ""
    for ln in lines:
        if REL_RE.search(ln) or HEAD_RE.search(ln) or name_score(ln) < 0.2:
            continue
        cand = _clean_name(ln)
        if not cand:
            continue
        kind, _ = kyc.name_match(name, cand)
        if kind == "same":
            return "same", cand
        if kind == "close" and not best:
            best, best_line = "close", cand
    return best, best_line


ENGINES = ("tesseract", "rapid")


def read_all(photos: list[bytes], engines=ENGINES):
    """Each engine's text lines over all the photos: {engine: [lines]}."""
    global ENGINE
    out = {}
    keep = ENGINE
    try:
        for e in engines:
            ENGINE = e
            out[e] = [ln for data in photos for ln in read_lines(data)]
    finally:
        ENGINE = keep
    return out


REJECT_MESSAGE = ("The name or address on this Aadhaar does not match the farmer's details in the app. Check the "
                  "farmer's name, district and state, or take the Aadhaar photos again of this farmer's own card "
                  "(front and back).")


def decide_text(job: dict, texts: dict, qr):
    """V1: the printed name, district and state decide (the manager's rule):
    - they match: approved; a UIDAI-signed QR of the same person is a bonus, not needed;
    - the name or the address was read and clearly does not match (or a signed QR is
      another person's): rejected, with a message to the surveyor;
    - nothing readable, no address photo, or a small spelling slip: a person checks.
    Only what was actually read can reject, so a blurry photo never sends a farmer back."""
    import kyc
    name_kind, printed = "", ""
    district = state = False
    for lines in texts.values():
        k, cand = name_on_card(job.get("name", ""), lines)
        if k == "same" or (k == "close" and not name_kind):
            name_kind, printed = k, cand
        text = " ".join(lines)
        district = district or bool(job.get("district")) and place_on_card(job["district"], text)
        state = state or not job.get("state") or state_on_card(job["state"], text)
    all_lines = [ln for lines in texts.values() for ln in lines]
    ex_state, ex_district, _ = find_address(all_lines)
    if not printed:
        printed = find_name(all_lines)

    # The QR bonus: only a signed QR whose name is this farmer's counts.
    signed_same = signed_other = False
    if qr is not None and qr.source == "secure_qr" and qr.signature_ok and qr.name:
        qk, _ = kyc.name_match(job.get("name", ""), qr.name)
        signed_same, signed_other = qk != "different", qk == "different"
    card = kyc.Card(source=qr.source if qr is not None else "none", signature_ok=signed_same,
                    name=printed, district=job.get("district", "") if district else ex_district,
                    state=job.get("state", "") if state and job.get("state") else ex_state,
                    birth=qr.birth if signed_same else "", last4=qr.last4 if signed_same else "")
    bonus = " · UIDAI-signed QR ✓" if signed_same else ""

    missing = [w for w, ok in (("name", name_kind == "same"), ("district", district), ("state", state)) if not ok]
    if not missing and not signed_other:
        return kyc.Decision("approved", f"Printed name, district and state match{bonus}", card=card)
    # Clear mismatches, from what was actually read.
    why = []
    if signed_other:
        why.append("a UIDAI-signed QR on the photos is of another person")
    if not name_kind and printed and kyc.name_match(job.get("name", ""), printed)[0] == "different":
        why.append("the printed name is a different person's")
    if ex_state and (not district or not state):
        where = ", ".join(x for x in (ex_district, ex_state) if x)
        why.append(f"the address on the card is in {where}, not {job.get('district', '')}, {job.get('state', '')}".rstrip(", "))
    if why:
        return kyc.Decision("rejected", "Does not match: " + "; ".join(why), message=REJECT_MESSAGE, card=card)
    if name_kind == "close" and missing == ["name"]:
        return kyc.Decision("unsure", f"Probable match: the printed name differs a little{bonus} · a person checks", card=card)
    if not any(texts.values()):
        return kyc.Decision("unsure", "No text could be read on the Aadhaar photos · a person checks", card=card)
    what = {"name": "name", "district": "district", "state": "state"}
    found = ", ".join(what[m] for m in missing)
    return kyc.Decision("unsure", f"Not found on the card: {found} (unreadable, another place, or no address photo){bonus}"
                        " · a person checks", card=card)
