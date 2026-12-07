"""KYC check of one farmer: read the Aadhaar's QR code from the photos, check
UIDAI's signature, compare the name and place with what the surveyor entered.

Everything runs offline on our own server: no OCR service, no UIDAI call, and
nothing is ever sent to the farmer (no SMS, no OTP). Only the last 4 digits of
the Aadhaar number are kept.

Secure QR (cards and e-Aadhaar since 2019): a big decimal number -> bytes ->
gzip -> fields separated by 0xFF, then a 256-byte RSA signature (SHA-256) made
with UIDAI's key. The old QR (XML, before 2019) has no signature: it is read
only to help the person who decides.
"""
import difflib
import re
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

HERE = Path(__file__).resolve().parent
# Longest photo side the QR reader works on (memory: the agent has 600 MB).
MAX_SIDE = 2400
# UIDAI's public certificates for Secure QR / offline e-KYC, newest first, from
# https://uidai.gov.in/en/aadhaar-paperless-offline-e-kyc
CERT_FILES = sorted(HERE.glob("uidai_*.cer"), reverse=True)


def _load_keys():
    keys = []
    for p in CERT_FILES:
        data = p.read_bytes()
        cert = x509.load_pem_x509_certificate(data) if b"BEGIN CERT" in data else x509.load_der_x509_certificate(data)
        keys.append(cert.public_key())
    return keys


KEYS = _load_keys()

# ---------- reading the QR ----------

_wechat = None


def _detectors():
    global _wechat
    if _wechat is None:
        _wechat = cv2.wechat_qrcode_WeChatQRCode()
    return _wechat, cv2.QRCodeDetector()


def read_qr(img):
    """Text of the first QR code found, trying a few sizes; None if none."""
    wechat, plain = _detectors()
    side = max(img.shape[:2])
    # Never try a size above MAX_SIDE: the QR detector's memory grows with the
    # image, and the agent has 600 MB (a 4000 px try needed more).
    scales = [s for s in (1.0, 0.5, 1.5, 0.75, 2.0) if side * s <= MAX_SIDE] or [MAX_SIDE / side]
    for s in scales:
        im = img if s == 1.0 else cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
        texts, _ = wechat.detectAndDecode(im)
        for t in texts:
            if t:
                return t
        try:
            t, _, _ = plain.detectAndDecode(im)
        except cv2.error:
            t = ""
        if t:
            return t
    return None


def read_image(data: bytes):
    arr = np.frombuffer(data, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return None
    # Phone cameras give 4000 px and more: shrink to MAX_SIDE first, which
    # still leaves several pixels per QR module on an Aadhaar photo.
    h, w = img.shape[:2]
    if max(h, w) > MAX_SIDE:
        f = MAX_SIDE / max(h, w)
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    return img


@dataclass
class Card:
    source: str = "none"  # secure_qr | old_qr | none
    signature_ok: bool = False
    name: str = ""
    birth: str = ""
    gender: str = ""
    care_of: str = ""
    district: str = ""
    sub_district: str = ""
    vtc: str = ""  # village / town / city
    po: str = ""
    state: str = ""
    pincode: str = ""
    last4: str = ""
    problem: str = ""

    @property
    def place(self):
        return ", ".join(x for x in (self.vtc, self.sub_district) if x)


# Field order after the version marker (UIDAI Secure QR specification).
SECURE_FIELDS = ["indicator", "reference_id", "name", "dob", "gender", "care_of", "district", "landmark", "house",
                 "location", "pincode", "post_office", "state", "street", "sub_district", "vtc"]


def parse_secure(text: str) -> Card:
    n = int(text)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    data = zlib.decompress(raw, 16 + zlib.MAX_WBITS)
    if len(data) < 300:
        raise ValueError("too short")
    signed, sig = data[:-256], data[-256:]
    card = Card(source="secure_qr")
    for key in KEYS:
        try:
            key.verify(sig, signed, padding.PKCS1v15(), hashes.SHA256())
            card.signature_ok = True
            break
        except InvalidSignature:
            continue
    off = 1 if data.startswith(b"V") and data[1:2].isdigit() and data[2:3] == b"\xff" else 0
    parts = data.split(b"\xff", off + len(SECURE_FIELDS))
    vals = [p.decode("iso-8859-1").strip() for p in parts[off:off + len(SECURE_FIELDS)]]
    f = dict(zip(SECURE_FIELDS, vals + [""] * (len(SECURE_FIELDS) - len(vals))))
    card.name, card.birth, card.gender, card.care_of = f["name"], f["dob"], f["gender"], f["care_of"]
    card.district, card.sub_district, card.vtc, card.po = f["district"], f["sub_district"], f["vtc"], f["post_office"]
    card.state, card.pincode = f["state"], f["pincode"]
    ref = f["reference_id"]
    if len(ref) >= 4 and ref[:4].isdigit():
        card.last4 = ref[:4]
    return card


def parse_old(text: str) -> Card:
    """Old QR (XML). Not signed: shown to the person, never decided on."""
    root = ET.fromstring(text.strip().split("?>", 1)[-1] if text.lstrip().startswith("<?") else text)
    a = root.attrib
    uid = re.sub(r"\D", "", a.get("uid", ""))
    return Card(source="old_qr", name=a.get("name", ""), birth=a.get("dob") or a.get("yob", ""), gender=a.get("gender", ""),
                care_of=a.get("co", ""), district=a.get("dist", ""), sub_district=a.get("subdist", ""),
                vtc=a.get("vtc", "") or a.get("loc", ""), po=a.get("po", ""), state=a.get("state", ""),
                pincode=a.get("pc", ""), last4=uid[-4:] if len(uid) >= 4 else "")


def read_card(photos: list[bytes]) -> Card:
    """The best reading over all Aadhaar photos: a signed QR beats an old one."""
    best = Card(problem="No QR code could be read on the Aadhaar photos")
    for data in photos:
        img = read_image(data)
        if img is None:
            continue
        text = read_qr(img)
        if not text:
            continue
        try:
            if text.strip().isdigit():
                c = parse_secure(text.strip())
            elif "PrintLetterBarcodeData" in text or text.lstrip().startswith("<"):
                c = parse_old(text)
            else:
                continue
        except Exception:
            best.problem = "The QR code on the Aadhaar could not be read"
            continue
        rank = {"secure_qr": 2 if c.signature_ok else 1, "old_qr": 0}[c.source]
        best_rank = {"secure_qr": 2 if best.signature_ok else 1, "old_qr": 0}.get(best.source, -1)
        if rank > best_rank:
            best = c
        if best.signature_ok:
            break
    return best


# ---------- comparing ----------

def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z ]+", " ", s).upper()
    return " ".join(s.split())


HONORIFICS = {"MR", "MRS", "MS", "SHRI", "SRI", "SMT", "KUMARI", "DR", "S O", "W O", "D O"}


def tokens(name: str):
    return [t for t in norm(name).split() if t not in HONORIFICS]


def name_match(app: str, card: str):
    """(kind, score): kind is 'same' (same words, any order, initials allowed),
    'close' (spelling differs a little) or 'different'. score is 0..1."""
    a, c = tokens(app), tokens(card)
    if not a or not c:
        return "different", 0.0
    a_full = [t for t in a if len(t) > 1]
    c_full = [t for t in c if len(t) > 1]
    a_init = [t for t in a if len(t) == 1]
    c_init = [t for t in c if len(t) == 1]
    # Exactly the same full words, and every initial stands for a word or initial on the other side.
    if sorted(a_full) == sorted(c_full) and a_full:
        ok_a = all(any(w[0] == i for w in c_full + c_init) for i in a_init)
        ok_c = all(any(w[0] == i for w in a_full + a_init) for i in c_init)
        if ok_a and ok_c:
            return "same", 1.0
    # An initial on one side for a full word on the other ("K Murugan" / "Kannan Murugan").
    if a_full and c_full:
        def covered(xs, ys_full, ys_init):
            return all(x in ys_full or x[0] in ys_init for x in xs)
        if covered(a_full, c_full, c_init) and covered(c_full, a_full, a_init) and len(a) == len(c):
            return "same", 1.0
    # Spelling: best pairing of words.
    sa, sc = " ".join(sorted(a)), " ".join(sorted(c))
    whole = difflib.SequenceMatcher(None, sa, sc).ratio()
    per = []
    for w in a_full or a:
        per.append(max(difflib.SequenceMatcher(None, w, x).ratio() for x in (c_full or c)))
    words = sum(per) / len(per)
    score = round(max(whole, words), 2)
    if score >= 0.75:
        return "close", score
    return "different", score


def _same_place(a: str, b: str, drop=()) -> bool:
    words = lambda s: " ".join(w for w in norm(s).split() if w not in drop)  # noqa: E731
    x, y = words(a), words(b)
    if not x or not y:
        return False
    return x == y or x in y or y in x or difflib.SequenceMatcher(None, x, y).ratio() >= 0.85


def place_match(job: dict, card: Card) -> bool:
    """The Aadhaar address is in the app's district and state. Village and block
    are not compared (people move within a district, and spellings vary). When
    the card or the app has no state, the district alone decides."""
    if not _same_place(job.get("district", ""), card.district, drop={"DISTRICT", "DIST"}):
        return False
    if job.get("state") and card.state:
        return _same_place(job["state"], card.state, drop={"STATE", "OF", "NCT", "UT"})
    return True


@dataclass
class Decision:
    result: str  # approved | rejected | unsure
    note: str
    message: str = ""
    score: float | None = None
    card: Card = field(default_factory=Card)


REJECT_MESSAGE = ("The name on this Aadhaar is not the farmer's name in the app. Check the farmer's name, "
                  "or take the Aadhaar photos again of this farmer's own card.")


def decide(job: dict, card: Card) -> Decision:
    if card.source == "none":
        return Decision("unsure", card.problem or "No QR code could be read on the Aadhaar photos", card=card)
    kind, score = name_match(job["name"], card.name)
    where = place_match(job, card)
    pct = f"{round(score * 100)}%"
    if card.source == "old_qr":
        bits = {"same": "name matches", "close": f"name is close ({pct})", "different": "name differs"}[kind]
        return Decision("unsure", f"Old QR code (not signed by UIDAI): {bits}"
                        + ("" if where else "; address is in another district or state") + " · a person checks", score=score, card=card)
    if not card.signature_ok:
        return Decision("unsure", "The QR code's UIDAI signature did not check out · a person checks", score=score, card=card)
    signed = "read from the UIDAI-signed QR"
    if kind == "same" and where:
        return Decision("approved", f"Name, district and state match · {signed}", score=score, card=card)
    if kind == "same":
        on_card = ", ".join(x for x in (card.district, card.state) if x) or "another place"
        in_app = ", ".join(x for x in (job.get("district"), job.get("state")) if x) or "the app's district"
        return Decision("unsure", f"Name matches, but the Aadhaar address is in {on_card}, not {in_app} · a person checks", score=score, card=card)
    if kind == "close":
        return Decision("unsure", f"Probable match ({pct}): the spelling differs a little · a person checks", score=score, card=card)
    return Decision("rejected", f"Name on the Aadhaar is different ({pct} alike) · {signed}", message=REJECT_MESSAGE, score=score, card=card)
