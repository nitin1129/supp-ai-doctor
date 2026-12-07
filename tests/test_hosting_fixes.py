"""Fixes made while preparing for hosting (December 2026)."""

from datetime import UTC, datetime, timedelta

from bson import ObjectId

from app import worker
from app.config import Settings, get_settings
from app.services import contacts, notify, templates
from app.services.outbox import enqueue
from tests.conftest import ADMIN, MEMBER, book_and_pay, full_application, latest_link_token, onboard_doctor
from tests.test_booking import _move_to_past


def _to_needs_review(db, appt_id):
    _move_to_past(db, appt_id, minutes_ago=60)
    worker.run_once(now=datetime.now(UTC) + timedelta(days=3))


def test_member_cannot_cancel_consult_under_review(client, db):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    _to_needs_review(db, b["id"])
    mine = client.get(f"/appointments/{b['id']}", headers=MEMBER).json()
    assert mine["member_status"] == "processing"
    assert client.post(f"/appointments/{b['id']}/cancel", headers=MEMBER, json={}).status_code == 409
    assert [a["id"] for a in client.get("/admin/appointments", headers=ADMIN).json()] == [b["id"]]
    # Admin confirms it happened: the doctor is paid and the member can now review.
    client.post(f"/admin/appointments/{b['id']}/resolve", headers=ADMIN, json={"outcome": "completed"})
    assert db.payouts.count_documents({"appointment_id": ObjectId(b["id"])}) == 1
    assert client.post(f"/appointments/{b['id']}/review", headers=MEMBER, json={"rating": 5}).status_code == 201


def test_member_cannot_cancel_completed_consult(client, db):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    _move_to_past(db, b["id"], minutes_ago=20)
    client.patch(f"/doctor/appointments/{b['id']}/status", headers=d["headers"], json={"status": "completed"})
    assert client.post(f"/appointments/{b['id']}/cancel", headers=MEMBER, json={}).status_code == 409


def test_doctor_must_wait_before_marking_no_show(client, db):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    _move_to_past(db, b["id"], minutes_ago=2)
    r = client.patch(f"/doctor/appointments/{b['id']}/status", headers=d["headers"], json={"status": "no_show"})
    assert r.status_code == 409 and "10 minutes" in r.json()["detail"]
    assert db.payouts.count_documents({}) == 0
    _move_to_past(db, b["id"], minutes_ago=11)
    r = client.patch(f"/doctor/appointments/{b['id']}/status", headers=d["headers"], json={"status": "no_show"})
    assert r.status_code == 200 and r.json()["status"] == "no_show"


def test_doctor_without_hours_is_not_listed(client, db):
    from tests.conftest import upload_docs, verify_application_email

    listed = onboard_doctor(client, db)
    r = client.post("/doctors/applications", json=full_application("Dr. Arjun Rao", "arjun.rao@gmail.com"))
    app_id, token = r.json()["id"], r.json()["resume_token"]
    upload_docs(client, app_id, token)
    verify_application_email(client, app_id, token, "arjun.rao@gmail.com")
    client.post(f"/doctors/applications/{app_id}/submit", headers={"X-Application-Token": token})
    client.post(f"/admin/doctors/applications/{app_id}/accept", headers=ADMIN, json={"registration_verified": True})
    ids = [c["id"] for c in client.get("/doctors").json()]
    assert ids == [listed["doctor_id"]]


def test_search_is_paged_after_sorting_by_availability(client, db):
    a = onboard_doctor(client, db)
    b = onboard_doctor(client, db, name="Dr. Arjun Rao", email="arjun.rao@gmail.com")
    everyone = [c["id"] for c in client.get("/doctors").json()]
    assert set(everyone) == {a["doctor_id"], b["doctor_id"]}
    paged = [client.get("/doctors", params={"limit": 1, "offset": i}).json()[0]["id"] for i in range(2)]
    assert paged == everyone


def test_doctor_cancels_one_appointment_with_full_refund(client, db):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    r = client.post(f"/doctor/appointments/{b['id']}/cancel", headers=d["headers"], json={"reason": "Emergency surgery"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled" and r.json()["refund_inr"] == r.json()["amount_paid_inr"]
    assert db.audit_log.count_documents({"action": "appointment.cancelled_by_doctor"}) == 1
    # Slot is free again
    day = r.json()["start_at"][:10]
    slots = client.get(f"/doctors/{d['doctor_id']}/slots", params={"date": day}).json()["slots"]
    assert any(s["start_at"] == b["start_at"] and s["available"] for s in slots)
    assert client.post(f"/doctor/appointments/{b['id']}/cancel", headers=d["headers"],
                       json={"reason": "again"}).status_code == 409


def test_new_fee_request_replaces_pending_one(client, db):
    d = onboard_doctor(client, db)
    client.put("/doctor/me", headers=d["headers"], json={"fee_inr": 700})
    client.put("/doctor/me", headers=d["headers"], json={"specialties": ["Endocrinology"]})
    pending = list(db.profile_change_requests.find({"status": "pending"}))
    assert len(pending) == 1
    assert pending[0]["changes"] == {"fee_inr": 700, "specialties": ["Endocrinology"]}


def test_worker_emails_doctor_invite_and_doctor_notifications(client, db, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send_email", lambda to, name, subject, text: sent.append((to, subject, text)))
    d = onboard_doctor(client, db)
    book_and_pay(client, d["doctor_id"])
    contacts.source().add(MEMBER_ID, email="ravi@example.com")
    worker.run_once()
    to_doctor = [s for s in sent if s[0] == "leela.menon@gmail.com"]
    subjects = " | ".join(s[1] for s in to_doctor)
    assert "account is ready" in subjects and "New booking" in subjects
    invite = next(s for s in to_doctor if "account is ready" in s[1])
    assert "dr.leela.menon" in invite[2] and "/doctor/set-password?token=" in invite[2]
    assert any(s[0] == "ravi@example.com" and s[1].startswith("Consult booked") for s in sent)


MEMBER_ID = "member-1"  # the `sub` in tests.conftest.MEMBER


def test_database_contact_source_reads_members_collection(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "member_contacts_provider", "database")
    contacts.reset()
    mid = db[get_settings().members_collection].insert_one({"email": "asha@example.com", "phone": "+919800000000"}).inserted_id
    c = contacts.resolve_recipient(f"member:{mid}")
    assert c.email == "asha@example.com" and c.phone == "+919800000000"


def test_permanent_email_failure_is_not_retried(db, monkeypatch):
    def boom(*a, **k):
        raise notify.PermanentFailure("Brevo permanent error 400")
    monkeypatch.setattr(notify, "send_email", boom)
    enqueue(db, channel="email", template="application_received", recipient="x@example.com",
            payload={"name": "X", "reference": "SA-DOC-1"})
    worker.run_once()
    row = db.outbox.find_one()
    assert row["status"] == "failed" and row["attempts"] == 1


def test_every_queued_template_has_wording():
    names = ["application_received", "application_on_hold", "application_rejected", "doctor_invite",
             "doctor_password_reset", "profile_change_approved", "profile_change_rejected",
             "appointment_confirmed", "appointment_booked", "appointment_reminder", "video_link",
             "appointment_rescheduled", "appointment_cancelled", "appointment_no_show", "review_request",
             "late_payment_refunded", "appointment_needs_review"]
    start = datetime(2026, 12, 10, 5, 30, tzinfo=UTC)
    appt = {"_id": ObjectId(), "start_at": start, "mode": "video", "amount_paid_paise": 60000,
            "doctor": {"full_name": "Dr. Leela Menon"}, "patient": {"name": "Ravi"}}
    for n in names:
        subject, text = templates.render(n, {"minutes_before": 60, "from": start.isoformat()}, appt, "member")
        assert subject and "SuppAI update" not in subject, n
    assert "11:00 AM IST" in templates.render("appointment_confirmed", {}, appt, "member")[1]


def test_production_settings_are_checked():
    bad = Settings(env="production")
    assert len(bad.production_problems()) >= 6
    good = Settings(
        env="production", jwt_secret="x" * 40, data_encryption_key="bm90LXRoZS1kZXYta2V5LWJ1dC1zdGlsbC0zMmJ5dGU=",
        mongo_url="mongodb://u:p@mongo:27017", payments_provider="razorpay", razorpay_key_id="rzp_live_x",
        razorpay_key_secret="s", razorpay_webhook_secret="whsec", payouts_provider="manual",
        email_provider="brevo", brevo_api_key="k", member_contacts_provider="database",
        rate_limit_storage_uri="mongodb://u:p@mongo:27017",
    )
    assert good.production_problems() == []


def test_manual_payouts_stay_queued(client, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "payouts_provider", "manual")
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    _move_to_past(db, b["id"], minutes_ago=20)
    client.patch(f"/doctor/appointments/{b['id']}/status", headers=d["headers"], json={"status": "completed"})
    worker.run_once()
    assert db.payouts.find_one()["status"] == "queued"


def test_cors_allows_configured_origin(client):
    r = client.options("/doctors", headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_set_password_link_reused_in_test_helper(db, client):
    # latest_link_token reads the outbox payload; keep the invite payload shape stable.
    onboard_doctor(client, db)
    assert latest_link_token(db, "leela.menon@gmail.com")
