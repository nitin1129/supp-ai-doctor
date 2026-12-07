"""RazorpayX payout webhooks and the admin/doctor payout screens."""

import hashlib
import hmac
import json

import pytest

from app import worker
from app.config import get_settings
from tests.conftest import ADMIN
from tests.test_refunds_payouts import _completed

SECRET = "rzpx-test-secret"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(get_settings(), "razorpayx_webhook_secret", SECRET)


def _send(client, event, entity, event_id=None, secret=SECRET):
    body = json.dumps({"entity": "event", "event": event, "payload": {"payout": {"entity": entity}}}).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-Razorpay-Signature": sig, "Content-Type": "application/json"}
    if event_id:
        headers["X-Razorpay-Event-Id"] = event_id
    return client.post("/payments/razorpayx/webhook", content=body, headers=headers)


def _sent_payout(client, db):
    d, b = _completed(client, db)
    worker.run_once()
    p = db.payouts.find_one()
    assert p["status"] == "sent"
    return d, p


def test_processed_records_utr_and_shows_paid_to_doctor(client, db):
    d, p = _sent_payout(client, db)
    r = _send(client, "payout.processed", {"id": p["provider_payout_id"], "status": "processed", "utr": "UTR123456789",
                                            "reference_id": str(p["_id"])}, event_id="evt_1")
    assert r.json() == {"ok": True, "matched": True}
    p = db.payouts.find_one()
    assert p["status"] == "processed" and p["utr"] == "UTR123456789"
    mine = client.get("/doctor/payouts", headers=d["headers"]).json()
    assert mine["items"][0]["status"] == "paid" and mine["paid_inr"] == mine["items"][0]["net_inr"]
    assert _send(client, "payout.processed", {"id": p["provider_payout_id"]}, event_id="evt_1").json()["duplicate"]


def test_reversed_alerts_ops_and_admin_can_retry(client, db):
    _, p = _sent_payout(client, db)
    _send(client, "payout.processed", {"id": p["provider_payout_id"], "status": "processed", "utr": "UTR1"})
    _send(client, "payout.reversed", {"id": p["provider_payout_id"], "status": "reversed",
                                      "status_details": {"description": "Beneficiary account closed"}})
    p2 = db.payouts.find_one()
    assert p2["status"] == "reversed" and "closed" in p2["last_error"]
    assert db.outbox.count_documents({"template": "payout_reversed", "recipient": "ops"}) == 1
    listed = client.get("/admin/payouts", headers=ADMIN, params={"status": "reversed"}).json()
    assert [i["id"] for i in listed["items"]] == [str(p["_id"])]
    r = client.post(f"/admin/payouts/{p['_id']}/retry", headers=ADMIN)
    assert r.json()["status"] == "queued"
    p3 = db.payouts.find_one()
    assert p3["idempotency_key"] != p["idempotency_key"]
    worker.run_once()
    assert db.payouts.find_one()["status"] == "sent"


def test_failed_event_and_out_of_order_events(client, db):
    _, p = _sent_payout(client, db)
    _send(client, "payout.processed", {"id": p["provider_payout_id"], "utr": "UTR1"})
    # A late "failed" must not undo a processed payout
    _send(client, "payout.failed", {"id": p["provider_payout_id"], "failure_reason": "late"})
    assert db.payouts.find_one()["status"] == "processed"
    # Status-only events just record the provider status
    _send(client, "payout.updated", {"id": p["provider_payout_id"], "status": "processed"})
    assert db.payouts.find_one()["provider_status"] == "processed"


def test_failed_payout(client, db):
    _, p = _sent_payout(client, db)
    _send(client, "payout.rejected", {"id": p["provider_payout_id"], "failure_reason": "Invalid IFSC"})
    p = db.payouts.find_one()
    assert p["status"] == "failed" and p["last_error"] == "Invalid IFSC"


def test_bad_signature_and_unknown_payout(client, db):
    assert _send(client, "payout.processed", {"id": "pout_x"}, secret="wrong").status_code == 400
    assert _send(client, "payout.processed", {"id": "pout_unknown"}).json()["matched"] is False


def test_manual_mark_paid(client, db, monkeypatch):
    monkeypatch.setattr(get_settings(), "payouts_provider", "manual")
    _completed(client, db)
    worker.run_once()
    p = db.payouts.find_one()
    assert p["status"] == "queued"
    r = client.post(f"/admin/payouts/{p['_id']}/mark-paid", headers=ADMIN, json={"utr": "NEFT0012345"})
    assert r.json()["status"] == "processed"
    assert client.post(f"/admin/payouts/{p['_id']}/mark-paid", headers=ADMIN, json={"utr": "NEFT0012345"}).status_code == 409
    assert db.audit_log.count_documents({"action": "payout.marked_paid"}) == 1
