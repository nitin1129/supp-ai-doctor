"""Consent, consultation notes and e-prescriptions (Telemedicine Practice Guidelines 2020)."""

from datetime import UTC, datetime, timedelta

from bson import ObjectId

from app.config import get_settings
from app.services import storage
from tests.conftest import MEMBER, PATIENT, book_and_pay, first_free_slot, onboard_doctor
from tests.test_booking import _move_to_past

NOTES = {"consult_type": "first", "chief_complaints": "High sugar readings for 2 weeks",
         "provisional_diagnosis": "Type 2 diabetes, uncontrolled", "patient_identity_verified": True}

RX = {
    "consult_type": "first",
    "diagnosis": "Type 2 diabetes mellitus",
    "medicines": [
        {"name": "METFORMIN", "strength": "500 mg", "form": "tablet", "dose": "1 tablet",
         "frequency": "twice a day after food", "duration": "30 days", "drug_list": "A"},
        {"name": "PARACETAMOL", "strength": "650 mg", "form": "tablet", "dose": "1 tablet",
         "frequency": "if fever", "duration": "3 days", "drug_list": "O"},
    ],
    "investigations": ["HbA1c", "Fasting blood sugar"],
    "advice": "Walk 30 minutes daily.",
    "follow_up_in_days": 30,
    "no_prohibited_medicines": True,
}


def _started(client, db):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    _move_to_past(db, b["id"], minutes_ago=5)
    return d, b


def test_booking_needs_consent_and_records_it(client, db):
    d = onboard_doctor(client, db)
    body = {"doctor_id": d["doctor_id"], "start_at": first_free_slot(client, d["doctor_id"]), "mode": "video",
            "patient": {**PATIENT, "relation": "parent", "age": 74}}
    r = client.post("/appointments", headers=MEMBER, json={**body, "consent": True})
    assert r.status_code == 201
    c = db.appointments.find_one({"_id": ObjectId(r.json()["id"])})["consent"]
    assert c["type"] == "explicit" and c["version"] == "tpg2020-v1"
    assert c["on_behalf"] is True and c["given_by_member_id"] == "member-1"
    assert "consent" in client.get("/consent-text").json()["text"]


def test_notes_save_and_keep_history(client, db):
    d, b = _started(client, db)
    url = f"/doctor/appointments/{b['id']}/notes"
    assert client.get(url, headers=d["headers"]).json() is None
    assert client.put(url, headers=d["headers"], json=NOTES).json()["version"] == 1
    r = client.put(url, headers=d["headers"], json={**NOTES, "advice": "Cut sugar"})
    assert r.json()["version"] == 2 and r.json()["advice"] == "Cut sugar"
    assert len(db.consultation_notes.find_one()["revisions"]) == 1


def test_notes_not_before_consult(client, db):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    r = client.put(f"/doctor/appointments/{b['id']}/notes", headers=d["headers"], json=NOTES)
    assert r.status_code == 409


def test_done_needs_a_record(client, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "require_record_to_complete", True)
    d, b = _started(client, db)
    url = f"/doctor/appointments/{b['id']}/status"
    r = client.patch(url, headers=d["headers"], json={"status": "completed"})
    assert r.status_code == 409 and "notes" in r.json()["detail"]
    client.put(f"/doctor/appointments/{b['id']}/notes", headers=d["headers"], json=NOTES)
    assert client.patch(url, headers=d["headers"], json={"status": "completed"}).status_code == 200


def test_issue_prescription_pdf_member_access_and_verify(client, db):
    d, b = _started(client, db)
    r = client.post(f"/doctor/appointments/{b['id']}/prescription", headers=d["headers"], json=RX)
    assert r.status_code == 201, r.text
    rx = r.json()
    assert rx["prescription_no"].startswith("RX-") and rx["version"] == 1
    assert rx["doctor"]["registration_number"] and rx["patient"]["name"] == PATIENT["name"]
    mine = client.get(f"/appointments/{b['id']}/prescription", headers=MEMBER).json()
    assert mine["id"] == rx["id"]
    key = db.prescriptions.find_one()["pdf_key"]
    assert storage.read(key).startswith(b"%PDF")
    pdf = client.get(mine["pdf_url"])
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    v = client.get(f"/prescriptions/verify/{rx['prescription_no']}", params={"code": rx["content_hash"][:12]}).json()
    assert v["valid"] is True and v["medicines"] == ["METFORMIN", "PARACETAMOL"] and "patient" not in v
    assert client.get(f"/prescriptions/verify/{rx['prescription_no']}", params={"code": "0" * 12}).status_code == 404
    assert db.outbox.count_documents({"template": "prescription_ready"}) == 1


def test_reissue_supersedes_previous_version(client, db):
    d, b = _started(client, db)
    url = f"/doctor/appointments/{b['id']}/prescription"
    first = client.post(url, headers=d["headers"], json=RX).json()
    second = client.post(url, headers=d["headers"], json={**RX, "advice": "Walk 45 minutes daily."}).json()
    assert second["version"] == 2 and second["prescription_no"].endswith("-2")
    assert db.prescriptions.find_one({"_id": ObjectId(first["id"])})["status"] == "superseded"
    assert client.get(f"/appointments/{b['id']}/prescription", headers=MEMBER).json()["version"] == 2
    v = client.get(f"/prescriptions/verify/{first['prescription_no']}", params={"code": first["content_hash"][:12]})
    assert v.json()["valid"] is False


def test_list_b_only_in_follow_up(client, db):
    d, b = _started(client, db)
    add_on = {**RX, "medicines": [{**RX["medicines"][0], "name": "SITAGLIPTIN", "drug_list": "B"}]}
    url = f"/doctor/appointments/{b['id']}/prescription"
    r = client.post(url, headers=d["headers"], json=add_on)
    assert r.status_code == 422 and "follow-up" in r.json()["detail"]
    r = client.post(url, headers=d["headers"], json={**add_on, "consult_type": "follow_up"})
    assert r.status_code == 422 and "earlier consult" in r.json()["detail"]
    r = client.post(url, headers=d["headers"], json={**add_on, "consult_type": "follow_up",
                                                     "prior_consult_reference": "Seen in clinic on 2 Nov 2026"})
    assert r.status_code == 201


def test_follow_up_recognised_from_earlier_completed_consult(client, db):
    d = onboard_doctor(client, db)
    earlier = book_and_pay(client, d["doctor_id"])
    db.appointments.update_one({"_id": ObjectId(earlier["id"])}, {"$set": {
        "status": "completed", "holds_slot": True,
        "start_at": datetime.now(UTC) - timedelta(days=40), "end_at": datetime.now(UTC) - timedelta(days=40, minutes=-15)}})
    b = book_and_pay(client, d["doctor_id"])
    _move_to_past(db, b["id"], minutes_ago=5)
    add_on = {**RX, "consult_type": "follow_up",
              "medicines": [{**RX["medicines"][0], "name": "SITAGLIPTIN", "drug_list": "B"}]}
    r = client.post(f"/doctor/appointments/{b['id']}/prescription", headers=d["headers"], json=add_on)
    assert r.status_code == 201, r.text


def test_prohibited_confirmation_required(client, db):
    d, b = _started(client, db)
    r = client.post(f"/doctor/appointments/{b['id']}/prescription", headers=d["headers"],
                    json={**RX, "no_prohibited_medicines": False})
    assert r.status_code == 422


def test_prescription_window_closes(client, db):
    d, b = _started(client, db)
    _move_to_past(db, b["id"], minutes_ago=60 * 24 * 4)
    r = client.post(f"/doctor/appointments/{b['id']}/prescription", headers=d["headers"], json=RX)
    assert r.status_code == 409 and "72 hours" in r.json()["detail"]


def test_other_doctor_and_member_cannot_see_it(client, db):
    from tests.conftest import MEMBER2

    d, b = _started(client, db)
    client.post(f"/doctor/appointments/{b['id']}/prescription", headers=d["headers"], json=RX)
    other = onboard_doctor(client, db, name="Dr. Arjun Rao", email="arjun.rao@gmail.com")
    assert client.get(f"/doctor/appointments/{b['id']}/prescription", headers=other["headers"]).status_code == 404
    assert client.get(f"/appointments/{b['id']}/prescription", headers=MEMBER2).status_code == 404


def test_cancelled_consult_gets_no_prescription(client, db):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    client.post(f"/appointments/{b['id']}/cancel", headers=MEMBER, json={})
    r = client.post(f"/doctor/appointments/{b['id']}/prescription", headers=d["headers"], json=RX)
    assert r.status_code == 409


def test_consent_false_is_refused(client, db):
    d = onboard_doctor(client, db)
    body = {"doctor_id": d["doctor_id"], "start_at": first_free_slot(client, d["doctor_id"]), "mode": "video",
            "patient": PATIENT, "consent": False}
    r = client.post("/appointments", headers=MEMBER, json=body)
    assert r.status_code == 422 and "consent" in r.text


def test_booking_without_consent_field_records_implied_consent(client, db):
    """The current site doesn't send the field yet; bookings must keep working."""
    d = onboard_doctor(client, db)
    body = {"doctor_id": d["doctor_id"], "start_at": first_free_slot(client, d["doctor_id"]), "mode": "video",
            "patient": PATIENT}
    r = client.post("/appointments", headers=MEMBER, json=body)
    assert r.status_code == 201
    assert db.appointments.find_one({"_id": ObjectId(r.json()["id"])})["consent"]["type"] == "implied"


def test_done_without_notes_allowed_by_default(client, db):
    d, b = _started(client, db)
    r = client.patch(f"/doctor/appointments/{b['id']}/status", headers=d["headers"], json={"status": "completed"})
    assert r.status_code == 200
