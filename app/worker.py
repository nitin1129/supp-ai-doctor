"""Background worker: delivers the outbox and runs timed jobs.

Run with `python -m app.worker` (loops) or call run_once() from cron. It also
sends queued doctor payouts (see app.services.payouts). Each outbox
entry is claimed atomically (pending → processing), so several workers can run
side by side. Entries stuck in processing for 10 minutes are retried.

Messages are emailed through app.services.notify (Brevo in production) using
the wording in app.services.templates. "member:<id>" recipients are resolved
through app.services.contacts, "doctor:<id>" from the doctors collection and
"ops" from SUPPAI_OPS_EMAIL. SMS/WhatsApp are not wired up yet (see send()).
"""

import logging
import time
from datetime import datetime, timedelta

from pymongo import ReturnDocument
from pymongo.database import Database

from app.config import get_settings
from app.db import get_db
from app.db import now as db_now
from app.models import AppointmentStatus, status_fields
from app.security import decrypt, mask
from app.services import contacts, messaging, notify, payments, payouts, templates, video
from app.services.audit import appointment_event
from app.services.outbox import enqueue

log = logging.getLogger("suppai.worker")
MAX_ATTEMPTS = 5
DOCTOR_PREFIX = "doctor:"
STUCK_AFTER = timedelta(minutes=10)


def _audience(recipient: str | None) -> str:
    if contacts.is_member_recipient(recipient):
        return "member"
    if recipient and recipient.startswith(DOCTOR_PREFIX):
        return "doctor"
    if recipient == "ops":
        return "ops"
    return "applicant"


def send(row: dict, contact: contacts.Contact | None) -> None:
    """Emails the rendered template (Brevo, or the log in dev).

    SMS and WhatsApp are not wired up yet: a phone number is logged but no
    text is sent. Add MSG91/Gupshup here when you have a DLT-approved sender.
    """
    to = row["recipient"]
    shown = to if contact is None else f"{to} (email={mask(contact.email)} phone={mask(contact.phone)})"
    log.info("SEND %s %s → %s %s", row["channel"], row["template"], shown, row["payload"])

    email = contact.email if contact is not None else (to if to and "@" in to else None)
    if not email:
        log.warning("No email address for %s; %s not emailed", to, row["template"])
        return
    appt = None
    if row.get("appointment_id") is not None:
        appt = get_db().appointments.find_one({"_id": row["appointment_id"]})
    subject, text = templates.render(row["template"], row.get("payload") or {}, appt, _audience(to))
    notify.send_email(email, "", subject, text)


def _resolve(recipient: str | None) -> contacts.Contact | None:
    """member:<id> and doctor:<id> → contact details; "ops" → SUPPAI_OPS_EMAIL; an email stays as it is."""
    if contacts.is_member_recipient(recipient):
        return contacts.resolve_recipient(recipient)
    if recipient and recipient.startswith(DOCTOR_PREFIX):
        from bson import ObjectId

        d = get_db().doctors.find_one({"_id": ObjectId(recipient.removeprefix(DOCTOR_PREFIX))},
                                      {"email": 1, "mobile": 1, "whatsapp_opt_in": 1})
        if d is None or not d.get("email"):
            raise contacts.ContactNotFound(f"No contact details for {recipient}")
        return contacts.Contact(email=d["email"], phone=d.get("mobile"), whatsapp_opt_in=bool(d.get("whatsapp_opt_in")))
    if recipient == "ops":
        ops = get_settings().ops_email
        return contacts.Contact(email=ops or None)
    return None


def deliver_message(row: dict, db: Database | None = None) -> None:
    """Resolves the recipient, then sends by email, SMS and WhatsApp.

    SMS goes out when the template is mapped in SUPPAI_SMS_TEMPLATES and the
    recipient has an Indian mobile number; WhatsApp also needs the recipient's
    opt-in. Each channel that succeeds is recorded on the outbox row, so a retry
    (after another channel's temporary error) doesn't send it twice. A
    channel's permanent error is recorded and doesn't block the others.
    An unknown member or doctor raises ContactNotFound, so the row is retried
    with backoff and marked failed after MAX_ATTEMPTS.
    """
    db = db if db is not None else get_db()
    contact = _resolve(row.get("recipient"))
    done = set(row.get("delivered") or [])

    def mark(channel: str, error: str | None = None) -> None:
        update: dict = {"$addToSet": {"delivered": channel}}
        if error:
            update["$set"] = {f"channel_errors.{channel}": error[:500]}
        db.outbox.update_one({"_id": row["_id"]}, update)
        done.add(channel)

    email_error: notify.PermanentFailure | None = None
    if not done & {"email", "email_failed"}:
        try:
            send(row, contact)
            mark("email")
        except notify.PermanentFailure as e:
            email_error = e
            mark("email_failed", error=str(e))

    delivered_other = bool(done & {"sms", "whatsapp"})
    mobile = messaging.normalize_in_mobile(contact.phone) if contact else None
    if not mobile:
        if email_error:
            raise email_error
        return
    template = row["template"]
    wants_sms = messaging.sms_configured(template) and not done & {"sms", "sms_failed"}
    wants_wa = (messaging.whatsapp_configured(template) and contact.whatsapp_opt_in
                and not done & {"whatsapp", "whatsapp_failed"})
    if not (wants_sms or wants_wa):
        if email_error:
            raise email_error
        return
    appt = db.appointments.find_one({"_id": row["appointment_id"]}) if row.get("appointment_id") else None
    variables = templates.message_vars(template, row.get("payload") or {}, appt, _audience(row.get("recipient")))
    for channel, wanted, sender in (("sms", wants_sms, messaging.send_sms), ("whatsapp", wants_wa, messaging.send_whatsapp)):
        if not wanted:
            continue
        try:
            sender(mobile, template, variables)
            mark(channel)
            delivered_other = True
        except notify.PermanentFailure as e:
            log.error("%s for outbox %s failed permanently: %s", channel, row["_id"], e)
            mark(f"{channel}_failed", error=str(e))
    if email_error and not delivered_other:
        raise email_error


def _job_create_video_room(db: Database, row: dict) -> None:
    appt = db.appointments.find_one({"_id": row["appointment_id"]})
    if appt is None or appt["status"] != AppointmentStatus.BOOKED or appt["mode"] != "video":
        return
    url = appt.get("video_room_url")
    if not url:
        url = video.create_room(str(appt["_id"]))
        db.appointments.update_one({"_id": appt["_id"], "video_room_url": None}, {"$set": {"video_room_url": url}})
        appointment_event(db, appt["_id"], "video_room_created", "system")
    for r in (f"member:{appt['member_id']}", f"doctor:{appt['doctor_id']}"):
        enqueue(db, channel="notify", template="video_link", recipient=r, appointment_id=appt["_id"],
                payload={"url": url})


def _job_check_unmarked(db: Database, row: dict) -> None:
    res = db.appointments.update_one(
        {"_id": row["appointment_id"], "status": AppointmentStatus.BOOKED.value},
        {"$set": status_fields(AppointmentStatus.NEEDS_REVIEW)},
    )
    if res.modified_count:
        appointment_event(db, row["appointment_id"], "needs_review", "system",
                          data={"reason": "doctor did not mark Done or No-show"})
        enqueue(db, channel="email", template="appointment_needs_review", recipient="ops",
                appointment_id=row["appointment_id"])


def _job_refund(db: Database, row: dict) -> None:
    """Sends one queued refund to the payments provider.

    The receipt is derived from the outbox row, so a retry (after a crash, a
    lost response or a failed write below) finds the first refund instead of
    making a second one. An appointment can have several refunds; each is
    recorded once in `refunds`.
    """
    appt = db.appointments.find_one({"_id": row["appointment_id"]})
    if appt is None or not appt.get("razorpay_payment_id"):
        return
    receipt = f"rfnd-{row['_id']}"
    if any(r.get("receipt") == receipt for r in appt.get("refunds", [])):
        return  # already requested; the row is being retried after a later step failed
    amount = int(row["payload"]["amount_paise"])
    refund_id = payments.provider().refund(
        appt["razorpay_payment_id"], amount,
        notes={"appointment_id": str(appt["_id"]), "reason": row["payload"].get("reason", "")},
        receipt=receipt,
    )
    res = db.appointments.update_one(
        {"_id": appt["_id"], "refunds.receipt": {"$ne": receipt}},
        {"$set": {"razorpay_refund_id": refund_id},
         "$push": {"refunds": {"receipt": receipt, "refund_id": refund_id, "amount_paise": amount,
                               "reason": row["payload"].get("reason", ""), "requested_at": db_now()}}},
    )
    if res.modified_count:
        appointment_event(db, appt["_id"], "refund_requested", "system",
                          data={**row["payload"], "refund_id": refund_id})


JOBS = {
    "create_video_room": _job_create_video_room,
    "check_unmarked": _job_check_unmarked,
    "refund": _job_refund,
}


def _still_relevant(db: Database, row: dict) -> bool:
    if row["template"] != "appointment_reminder" or row.get("appointment_id") is None:
        return True
    appt = db.appointments.find_one({"_id": row["appointment_id"]}, {"status": 1})
    return appt is not None and appt["status"] == AppointmentStatus.BOOKED


def expire_holds(db: Database, now: datetime) -> int:
    res = db.appointments.update_many(
        {"status": AppointmentStatus.PENDING_PAYMENT.value, "hold_expires_at": {"$lte": now}},
        {"$set": status_fields(AppointmentStatus.EXPIRED)},
    )
    return res.modified_count


# --- Doctor payouts -------------------------------------------------------------

def _beneficiary(db: Database, payout: dict) -> payouts.Beneficiary:
    doctor = db.doctors.find_one({"_id": payout["doctor_id"]})
    if doctor is None:
        raise payouts.PayoutRejected("Doctor not found")
    if not (doctor.get("bank_account_encrypted") and doctor.get("bank_ifsc")):
        raise payouts.PayoutRejected("Doctor has no bank account on file")
    app = db.doctor_applications.find_one({"_id": doctor.get("application_id")}, {"data.bank": 1}) or {}
    holder = ((app.get("data") or {}).get("bank") or {}).get("account_holder") or doctor["full_name"]
    return payouts.Beneficiary(
        doctor_id=str(doctor["_id"]), name=holder, email=doctor.get("email"), phone=doctor.get("mobile"),
        account_number=decrypt(doctor["bank_account_encrypted"]), ifsc=doctor["bank_ifsc"],
    )


def _claim_payout(db: Database, now: datetime) -> dict | None:
    row = db.payouts.find_one_and_update(
        {"$or": [
            {"status": "queued", "$or": [{"next_attempt_at": None}, {"next_attempt_at": {"$lte": now}}]},
            {"status": "sending", "claimed_at": {"$lt": now - STUCK_AFTER}},
        ]},
        {"$set": {"status": "sending", "claimed_at": now}},
        sort=[("created_at", 1), ("_id", 1)],
        return_document=ReturnDocument.AFTER,
    )
    if row is not None and not row.get("idempotency_key"):
        # Fixed before the first call and reused by every retry of this payout.
        db.payouts.update_one({"_id": row["_id"], "idempotency_key": None},
                              {"$set": {"idempotency_key": payouts.new_idempotency_key()}})
        row = db.payouts.find_one({"_id": row["_id"]})
    return row


def _process_payout(db: Database, row: dict, now: datetime) -> None:
    def finish(update: dict) -> None:
        db.payouts.update_one({"_id": row["_id"], "status": "sending"}, {"$set": update})

    try:
        if row["net_paise"] <= 0:
            raise payouts.PayoutRejected("Nothing to pay")
        result = payouts.provider().transfer(
            beneficiary=_beneficiary(db, row), amount_paise=row["net_paise"], reference_id=str(row["_id"]),
            idempotency_key=row["idempotency_key"],
            notes={"appointment_id": str(row["appointment_id"]), "doctor_id": str(row["doctor_id"])},
        )
    except payouts.PayoutRejected as e:
        log.warning("Payout %s rejected: %s", row["_id"], e)
        finish({"status": "failed", "failed_at": now, "last_error": str(e)[:2000]})
    except Exception as e:  # unknown outcome; the idempotency key makes the retry safe
        log.exception("Payout %s failed", row["_id"])
        attempts = row.get("attempts", 0) + 1
        update = {"attempts": attempts, "last_error": str(e)[:2000]}
        if attempts >= MAX_ATTEMPTS:
            update.update(status="failed", failed_at=now)
        else:
            update.update(status="queued", next_attempt_at=now + timedelta(minutes=2 ** attempts))
        finish(update)
    else:
        finish({"status": "sent", "sent_at": now, "provider_payout_id": result.provider_payout_id,
                "provider_status": result.provider_status, "last_error": None})


def process_payouts(db: Database, now: datetime, batch: int = 100) -> int:
    if get_settings().payouts_provider == "manual":
        return 0  # finance pays from the payouts collection by hand
    processed = 0
    while processed < batch:
        row = _claim_payout(db, now)
        if row is None:
            break
        _process_payout(db, row, now)
        processed += 1
    return processed


def _claim(db: Database, now: datetime) -> dict | None:
    return db.outbox.find_one_and_update(
        {"$or": [
            {"status": "pending", "due_at": {"$lte": now}},
            {"status": "processing", "claimed_at": {"$lt": now - STUCK_AFTER}},
        ]},
        {"$set": {"status": "processing", "claimed_at": now}},
        sort=[("due_at", 1), ("_id", 1)],
    )


def _process(db: Database, row: dict, now: datetime) -> None:
    try:
        if row["channel"] == "job":
            JOBS[row["template"]](db, row)
        elif _still_relevant(db, row):
            deliver_message(row, db)
        db.outbox.update_one({"_id": row["_id"]}, {"$set": {"status": "sent", "sent_at": now}})
    except notify.PermanentFailure as e:  # e.g. invalid address or API key: retrying won't help
        log.error("Outbox %s failed permanently: %s", row["_id"], e)
        db.outbox.update_one({"_id": row["_id"]}, {"$set": {
            "status": "failed", "attempts": row.get("attempts", 0) + 1, "last_error": str(e)[:2000]}})
    except Exception as e:  # retry with backoff
        log.exception("Outbox %s failed", row["_id"])
        attempts = row.get("attempts", 0) + 1
        update = {"attempts": attempts, "last_error": str(e)[:2000]}
        if attempts >= MAX_ATTEMPTS:
            update["status"] = "failed"
            if row["template"] == "refund" and row.get("appointment_id"):
                db.appointments.update_one({"_id": row["appointment_id"]}, {"$set": {"refund_status": "failed"}})
        else:
            update.update(status="pending", due_at=now + timedelta(minutes=2 ** attempts))
        db.outbox.update_one({"_id": row["_id"]}, {"$set": update})


def run_once(now: datetime | None = None, batch: int = 100, db: Database | None = None) -> int:
    db = db if db is not None else get_db()
    now = now or db_now()
    expire_holds(db, now)
    paid_out = process_payouts(db, now, batch)
    processed = 0
    while processed < batch:
        row = _claim(db, now)
        if row is None:
            break
        _process(db, row, now)
        processed += 1
    return processed + paid_out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if problems := get_settings().production_problems():
        raise SystemExit("Refusing to start in production:\n  - " + "\n  - ".join(problems))
    log.info("Worker started")
    while True:
        try:
            if run_once() == 0:
                time.sleep(5)
        except Exception:
            log.exception("Worker loop error")
            time.sleep(10)


if __name__ == "__main__":
    main()
