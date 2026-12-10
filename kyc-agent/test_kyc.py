"""Name and place rules of the KYC agent (made-up names): python -m pytest -q test_kyc.py"""
import kyc


def test_names():
    cases = [
        ("Murugan K", "K. Murugan", "same"),
        ("Sunita Baburao Pawar", "SUNITA BABURAO PAWAR", "same"),
        ("Kannan Murugan", "K Murugan", "same"),
        ("Smt Lakshmi R", "Lakshmi R", "same"),
        ("Murgan K", "K Murugan", "close"),
        ("Lakshmi Ramesh", "Laxmi Ramesh", "close"),
        ("Selvi P", "Kavitha S", "different"),
        ("Ravi Kumar", "Ramesh Gowda", "different"),
    ]
    for app, card, want in cases:
        got, score = kyc.name_match(app, card)
        assert got == want, (app, card, got, score)


def test_decide():
    card = kyc.Card(source="secure_qr", signature_ok=True, name="K Murugan", district="Salem", vtc="Omalur")
    job = {"name": "Murugan K", "district": "Salem", "block": "Omalur", "village": "Omalur"}
    assert kyc.decide(job, card).result == "approved"
    assert kyc.decide({**job, "district": "Erode", "block": "Bhavani", "village": "Kalingarayan"}, card).result == "unsure"
    assert kyc.decide({**job, "name": "Murgan K"}, card).result == "unsure"
    d = kyc.decide({**job, "name": "Selvi P"}, card)
    assert d.result == "rejected" and d.message
    assert kyc.decide(job, kyc.Card(source="secure_qr", name="K Murugan", district="Salem")).result == "unsure"  # not signed
    assert kyc.decide(job, kyc.Card(source="old_qr", name="K Murugan", district="Salem")).result == "unsure"
    assert kyc.decide(job, kyc.Card()).result == "unsure"


def test_place_is_district_and_state():
    card = kyc.Card(source="secure_qr", signature_ok=True, name="K Murugan", district="Salem District", state="Tamil Nadu", vtc="Omalur")
    job = {"name": "Murugan K", "district": "Salem", "state": "Tamil Nadu", "block": "Other", "village": "Elsewhere"}
    assert kyc.decide(job, card).result == "approved"  # village and block don't matter
    assert kyc.decide({**job, "state": "Karnataka"}, card).result == "unsure"  # same district name, other state
    # A matching village no longer makes up for another district.
    assert kyc.decide({**job, "district": "Erode", "village": "Omalur", "block": "Omalur"}, card).result == "unsure"
    assert kyc.decide({**job, "state": ""}, card).result == "approved"  # no state in the app: district decides
    assert kyc.decide(job, kyc.Card(source="secure_qr", signature_ok=True, name="K Murugan", district="Salem")).result == "approved"
    assert kyc.decide({**job, "state": "NCT of Delhi", "district": "Salem"}, kyc.Card(source="secure_qr", signature_ok=True, name="K Murugan", district="Salem", state="Delhi")).result == "approved"


def test_v1_text_with_qr_bonus():
    import ocr
    lines = ["Government of India", "Murugan K", "Father: Kannan", "DOB: 01/01/1970", "MALE",
             "Address: S/O Kannan, 12 Main Street, Omalur, DIST: Salem, Tamil Nadu - 636455"]
    job = {"name": "Murugan K", "district": "Salem", "state": "Tamil Nadu"}
    d = ocr.decide_text(job, {"tesseract": lines, "rapid": []}, None)
    assert d.result == "approved" and "UIDAI" not in d.note, d.note  # no QR: still approved, no bonus
    same = kyc.Card(source="secure_qr", signature_ok=True, name="K Murugan", last4="4821", birth="01-01-1970")
    d = ocr.decide_text(job, {"tesseract": lines}, same)
    assert d.result == "approved" and "UIDAI-signed QR" in d.note and d.card.last4 == "4821"
    other = kyc.Card(source="secure_qr", signature_ok=True, name="Selvi P")
    d = ocr.decide_text(job, {"tesseract": lines}, other)
    assert d.result == "rejected" and d.message  # someone else's signed QR
    unsigned = kyc.Card(source="secure_qr", signature_ok=False, name="K Murugan")
    d = ocr.decide_text(job, {"tesseract": lines}, unsigned)
    assert d.result == "approved" and "UIDAI" not in d.note  # a bad signature is just no bonus
    # V1 checks the name only: another district or state does not matter.
    assert ocr.decide_text({**job, "district": "Erode"}, {"tesseract": lines}, None).result == "approved"
    assert ocr.decide_text({**job, "state": "Karnataka"}, {"tesseract": lines}, None).result == "approved"
    assert ocr.decide_text({**job, "name": "Murgan K"}, {"tesseract": lines}, None).result == "unsure"
    assert ocr.decide_text(job, {"tesseract": [], "rapid": []}, None).result == "unsure"
    # One engine is enough when the other misses.
    assert ocr.decide_text(job, {"tesseract": ["DOB: 01/01/1970"], "rapid": lines}, None).result == "approved"
    # A readable, different name: rejected.
    d = ocr.decide_text({**job, "name": "Ravi Kumar"}, {"tesseract": lines}, None)
    assert d.result == "rejected" and "different person" in d.note
    # No address photo: the name alone decides.
    assert ocr.decide_text(job, {"tesseract": lines[:5]}, None).result == "approved"
    # No name line readable: a person checks.
    assert ocr.decide_text(job, {"tesseract": ["DOB: 01/01/1970", "MALE"]}, None).result == "unsure"
    # A label line ("... Information") is never taken as the name, and the name
    # printed inside a longer line still counts (the 8827man case).
    letter = ["Government of India", "| Aadhaar + Information :", "Murugan Kannan 12 Main Street Omalur Salem",
              "DOB: 01/01/1970", "MALE"]
    assert ocr.decide_text({"name": "Murugan Kannan"}, {"tesseract": letter}, None).result == "approved"
    assert ocr.decide_text({"name": "Ravi Kumar"}, {"tesseract": ["Aadhaar Information", "DOB: 01/01/1970"]}, None).result == "unsure"
    # OCR dropped the space between the names (the 4725bor / 4709sub cases).
    glued = ["Government of India", "MuruganKannan", "S/O: Kannan", "DOB: 01/01/1970"]
    assert ocr.decide_text({"name": "Murugan Kannan"}, {"tesseract": glued}, None).result == "approved"
    assert ocr.decide_text({"name": "Kannan Murugan"}, {"tesseract": glued}, None).result == "approved"
    assert ocr.decide_text({"name": "Murugan Kanan"}, {"tesseract": glued}, None).result != "approved"
