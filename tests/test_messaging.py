"""SMS (MSG91) and WhatsApp (Meta Cloud API) delivery."""

import pytest

from app import worker
from app.config import Settings, get_settings
from app.services import contacts, messaging, notify
from app.services.outbox import enqueue
from tests.conftest import MEMBER, book_and_pay, onboard_doctor


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body, self.text = status, body or {"type": "success"}, str(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def http(monkeypatch):
    calls, responses = [], []

    def post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers})
        return responses.pop(0) if responses else _Resp()

    monkeypatch.setattr(messaging.httpx, "post", post)
    monkeypatch.setattr(notify, "send_email", lambda *a, **k: None)
    return calls, responses


@pytest.fixture
def providers(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sms_provider", "msg91")
    monkeypatch.setattr(s, "msg91_auth_key", "auth-123")
    monkeypatch.setattr(s, "sms_templates", {"appointment_confirmed": {"id": "tpl-sms-1", "vars": ["doctor", "when"]}})
    monkeypatch.setattr(s, "whatsapp_provider", "meta")
    monkeypatch.setattr(s, "whatsapp_access_token", "wa-token")
    monkeypatch.setattr(s, "whatsapp_phone_number_id", "10987")
    monkeypatch.setattr(s, "whatsapp_templates", {"appointment_confirmed": {
        "name": "consult_booked", "lang": "en", "vars": ["patient", "doctor", "when"]}})


@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "919876543210"), ("+91 98765 43210", "919876543210"), ("09876543210", "919876543210"),
    ("919876543210", "919876543210"), ("12345", None), ("5876543210", None), (None, None),
])
def test_normalize_in_mobile(raw, expected):
    assert messaging.normalize_in_mobile(raw) == expected


def _booked(client, db, opt_in=True):
    d = onboard_doctor(client, db)
    b = book_and_pay(client, d["doctor_id"])
    contacts.source().add("member-1", email="ravi@example.com", phone="+91 98765 43210", whatsapp_opt_in=opt_in)
    db.outbox.delete_many({"template": {"$ne": "appointment_confirmed"}})
    return d, b


def test_sms_and_whatsapp_sent_with_template_variables(client, db, http, providers):
    calls, _ = http
    _booked(client, db)
    worker.run_once()
    sms = next(c for c in calls if "msg91" in c["url"])
    assert sms["headers"]["authkey"] == "auth-123"
    rcpt = sms["json"]["recipients"][0]
    assert sms["json"]["template_id"] == "tpl-sms-1" and rcpt["mobiles"] == "919876543210"
    assert rcpt["VAR1"] == "Dr. Leela Menon" and ("AM" in rcpt["VAR2"] or "PM" in rcpt["VAR2"])
    wa = next(c for c in calls if "graph.facebook.com" in c["url"])
    assert wa["url"].endswith("/10987/messages") and wa["headers"]["Authorization"] == "Bearer wa-token"
    params = wa["json"]["template"]["components"][0]["parameters"]
    assert wa["json"]["template"]["name"] == "consult_booked" and params[0]["text"] == "Ravi Kumar"
    row = db.outbox.find_one({"template": "appointment_confirmed"})
    assert row["status"] == "sent" and set(row["delivered"]) == {"email", "sms", "whatsapp"}


def test_no_whatsapp_without_opt_in(client, db, http, providers):
    calls, _ = http
    _booked(client, db, opt_in=False)
    worker.run_once()
    assert not any("graph.facebook.com" in c["url"] for c in calls)
    assert any("msg91" in c["url"] for c in calls)


def test_retry_does_not_resend_delivered_channels(client, db, http, providers):
    calls, responses = http
    _booked(client, db)
    responses.extend([_Resp(), _Resp(503, {"error": "down"})])  # SMS ok, WhatsApp temporarily down
    worker.run_once()
    row = db.outbox.find_one({"template": "appointment_confirmed"})
    assert row["status"] == "pending" and set(row["delivered"]) == {"email", "sms"}
    calls.clear()
    from datetime import UTC, datetime, timedelta
    worker.run_once(now=datetime.now(UTC) + timedelta(hours=1))
    assert [c["url"].split("/")[2] for c in calls] == ["graph.facebook.com"]
    assert db.outbox.find_one({"template": "appointment_confirmed"})["status"] == "sent"


def test_permanent_sms_error_is_recorded_and_others_continue(client, db, http, providers):
    calls, responses = http
    _booked(client, db)
    responses.extend([_Resp(401, {"type": "error", "message": "bad authkey"}), _Resp()])
    worker.run_once()
    row = db.outbox.find_one({"template": "appointment_confirmed"})
    assert row["status"] == "sent" and "sms_failed" in row["delivered"] and "whatsapp" in row["delivered"]
    assert "401" in row["channel_errors"]["sms_failed"]


def test_msg91_error_body_with_200_is_permanent(monkeypatch, providers):
    monkeypatch.setattr(messaging.httpx, "post", lambda *a, **k: _Resp(200, {"type": "error", "message": "Invalid template"}))
    with pytest.raises(notify.PermanentFailure):
        messaging.send_sms("919876543210", "appointment_confirmed", {"doctor": "Dr. A", "when": "Mon"})


def test_log_provider_sends_nothing(monkeypatch, http):
    calls, _ = http
    monkeypatch.setattr(get_settings(), "sms_templates", {"appointment_confirmed": {"id": "t", "vars": ["doctor"]}})
    messaging.send_sms("919876543210", "appointment_confirmed", {"doctor": "Dr. A"})
    assert calls == []


def test_member_sets_phone_and_whatsapp_opt_in(client, db, monkeypatch):
    s = get_settings()
    db[s.members_collection].insert_one({"_id": "member-1", "email": "ravi@example.com"})
    r = client.put("/me/contact", headers=MEMBER, json={"phone": "98765 43210", "whatsapp_opt_in": True})
    assert r.json() == {"phone": "+919876543210", "whatsapp_opt_in": True}
    assert client.put("/me/contact", headers=MEMBER, json={"phone": "123"}).status_code == 422
    assert client.put("/me/contact", headers=MEMBER, json={"whatsapp_opt_in": True}).status_code == 422
    monkeypatch.setattr(s, "member_contacts_provider", "database")
    contacts.reset()
    c = contacts.resolve_recipient("member:member-1")
    assert c.phone == "+919876543210" and c.whatsapp_opt_in is True


def test_doctor_whatsapp_opt_in(client, db):
    d = onboard_doctor(client, db)
    r = client.put("/doctor/me", headers=d["headers"], json={"whatsapp_opt_in": True})
    assert r.json()["whatsapp_opt_in"] is True
    c = worker._resolve(f"doctor:{d['doctor_id']}")
    assert c.whatsapp_opt_in is True


def test_production_checks_messaging_settings():
    s = Settings(env="production", sms_provider="msg91", whatsapp_provider="meta",
                 sms_templates={"x": {"vars": []}}, whatsapp_templates={"y": {}})
    problems = " ".join(s.production_problems())
    assert "MSG91_AUTH_KEY" in problems and "WHATSAPP_ACCESS_TOKEN" in problems
    assert "SMS_TEMPLATES['x']" in problems and "WHATSAPP_TEMPLATES['y']" in problems
