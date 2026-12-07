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
