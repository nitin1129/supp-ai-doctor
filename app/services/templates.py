"""Plain-text wording for every notification the outbox sends.

render() returns (subject, text). `appt` is the appointment the row belongs to
(or None), and `audience` is "member", "doctor", "ops" or "applicant", so one
template can be worded for each side.
"""

from datetime import datetime

from app.config import get_settings
from app.schemas.booking import ist_label

SIGN_OFF = "\n\nTeam SuppAI\nsuppai.in"


def _when(appt: dict | None) -> str:
    return ist_label(appt["start_at"]) if appt else ""


def _who(appt: dict | None, audience: str) -> str:
    if not appt:
        return ""
    if audience == "doctor":
        return (appt.get("patient") or {}).get("name") or "your patient"
    return appt["doctor"]["full_name"]


def _inr(paise: int | None) -> str:
    return f"₹{(paise or 0) / 100:,.0f}"


def _mode(appt: dict | None) -> str:
    if not appt:
        return ""
    if appt["mode"] == "clinic":
        return f"In-clinic at {appt.get('clinic_address') or 'the clinic'}"
    return "Video consult (the join link is sent 10 minutes before)"


def render(template: str, payload: dict, appt: dict | None, audience: str) -> tuple[str, str]:
    s = get_settings()
    p = payload or {}
    when, who = _when(appt), _who(appt, audience)
    track = f"{s.public_site_url}/dashboard/track"
    dash = f"{s.public_site_url}/doctor"

    match template:
        # --- Onboarding ---------------------------------------------------------------
        case "application_received":
            return (f"We received your application {p.get('reference', '')}",
                    f"Hello {p.get('name') or 'Doctor'},\n\nThank you for applying to consult on SuppAI. "
                    f"Your reference is {p.get('reference')}. Our team will review your application and "
                    f"documents and email you the outcome." + SIGN_OFF)
        case "application_on_hold":
            return (f"Action needed on your application {p.get('reference', '')}",
                    f"Hello {p.get('name') or 'Doctor'},\n\nWe've put your application on hold. "
                    f"Please fix the following and resubmit:\n\n{p.get('note')}\n\n"
                    f"Open {s.public_site_url}/join/doctor to continue your application." + SIGN_OFF)
        case "application_rejected":
            return (f"Update on your application {p.get('reference', '')}",
                    f"Hello {p.get('name') or 'Doctor'},\n\nThank you for your interest in SuppAI. "
                    f"We're unable to approve your application at this time.\n\nNote from our team: "
                    f"{p.get('note')}" + SIGN_OFF)
        case "doctor_invite":
            return ("Your SuppAI doctor account is ready",
                    f"Hello,\n\nYour application has been approved. Your username is {p.get('username')}.\n\n"
                    f"Set your password here (the link works once and expires at "
                    f"{_fmt_iso(p.get('expires_at'))}):\n{p.get('link')}\n\n"
                    f"Then sign in at {dash}/login and set your weekly hours so patients can book you." + SIGN_OFF)
        case "doctor_password_reset":
            return ("Reset your SuppAI password",
                    f"Hello,\n\nUse this link to set a new password for {p.get('username')} "
                    f"(works once, expires at {_fmt_iso(p.get('expires_at'))}):\n{p.get('link')}\n\n"
                    f"If you didn't ask for this, you can ignore this email." + SIGN_OFF)
        case "profile_change_approved" | "profile_change_rejected":
            verb = "approved" if template.endswith("approved") else "not approved"
            changes = ", ".join(f"{k.replace('_inr', ' (₹)').replace('_', ' ')}: {v}"
                                for k, v in (p.get("changes") or {}).items())
            note = f"\n\nNote: {p['note']}" if p.get("note") else ""
            return (f"Your profile change was {verb}",
                    f"Hello,\n\nYour requested change ({changes}) was {verb}.{note}" + SIGN_OFF)

        # --- Appointments ---------------------------------------------------------------
        case "appointment_confirmed":
            return (f"Consult booked: {who}, {when}",
                    f"Your consult with {who} is confirmed for {when}.\n{_mode(appt)}\n"
                    f"Amount paid: {_inr(appt and appt['amount_paid_paise'])}\n\n"
                    f"Track or reschedule it at {track}" + SIGN_OFF)
        case "appointment_booked":
            return (f"New booking: {who}, {when}",
                    f"You have a new {appt and appt['mode']} consult with {who} on {when}.\n\n"
                    f"See it on your dashboard: {dash}" + SIGN_OFF)
        case "appointment_reminder":
            mins = int(p.get("minutes_before") or 0)
            ahead = f"{mins // 60} hours" if mins >= 120 else ("1 hour" if mins >= 60 else f"{mins} minutes")
            return (f"Reminder: consult in {ahead}",
                    f"Reminder: your consult with {who} is on {when} (in about {ahead}).\n{_mode(appt)}"
                    + SIGN_OFF)
        case "video_link":
            return (f"Join your consult with {who}",
                    f"Your consult with {who} starts at {when}.\n\nJoin here: {p.get('url')}" + SIGN_OFF)
        case "appointment_rescheduled":
            return (f"Consult moved to {when}",
                    f"The consult with {who} has been moved from {_fmt_iso(p.get('from'))} to {when}."
                    + SIGN_OFF)
        case "appointment_cancelled":
            by = {"member": "the patient", "doctor": "the doctor", "admin": "SuppAI", "system": "SuppAI"}.get(
                p.get("by"), "SuppAI")
            reason = f"\nReason: {p['reason']}" if p.get("reason") else ""
            refund = ""
            if audience == "member":
                amt = p.get("refund_paise")
                refund = (f"\n\nA refund of {_inr(amt)} has been started and usually reaches you in 5–7 working days."
                          if amt else "\n\nThis cancellation is not eligible for a refund.")
            return (f"Consult cancelled: {who}, {when}",
                    f"The consult with {who} on {when} was cancelled by {by}.{reason}{refund}" + SIGN_OFF)
        case "appointment_no_show":
            return ("You missed your consult",
                    f"Our records show you didn't join your consult with {who} on {when}. "
                    f"You can book a new slot at {s.public_site_url}/dashboard/diagnose" + SIGN_OFF)
        case "prescription_ready":
            again = " (updated)" if int(p.get("version") or 1) > 1 else ""
            return (f"Your prescription from {who}{again}",
                    f"{who} has issued your prescription {p.get('prescription_no', '')}{again} for the consult on "
                    f"{when}. View and download it at {track}" + SIGN_OFF)
        case "payout_reversed":
            return ("Payout reversed",
                    f"Payout {p.get('payout_id')} of {_inr(p.get('net_paise'))} to {p.get('doctor_name')} was "
                    f"reversed by the bank: {p.get('reason') or 'no reason given'}. Check the bank details and retry it "
                    f"from Admin → Payouts.")
        case "review_request":
            return (f"How was your consult with {who}?",
                    f"We hope your consult with {who} helped. Rate it in a few seconds at {track}" + SIGN_OFF)
        case "late_payment_refunded":
            return ("Your payment is being refunded",
                    f"Your payment for the consult with {who} on {when} arrived after the slot was released, "
                    f"and the slot is no longer available. We've started a full refund; please book another slot."
                    + SIGN_OFF)
        case "appointment_needs_review":
            return ("Consult needs review",
                    f"Appointment {appt and appt['_id']} with {appt and appt['doctor']['full_name']} on {when} "
                    f"was not marked Done or No-show by the doctor. Resolve it in Admin → Appointments.")
        case _:
            return (f"SuppAI update ({template})", f"{template}\n\n{p}" + SIGN_OFF)


def _fmt_iso(value: str | None) -> str:
    if not value:
        return ""
    try:
        return ist_label(datetime.fromisoformat(value))
    except ValueError:
        return value


def message_vars(template: str, payload: dict, appt: dict | None, audience: str) -> dict:
    """Short values for SMS/WhatsApp template variables. DLT variables are at most 30 characters."""
    s = get_settings()
    p = payload or {}

    def cut(v, n=30):
        v = "" if v is None else str(v)
        return v if len(v) <= n else v[: n - 1] + "…"

    track, dash = f"{s.public_site_url}/dashboard/track", f"{s.public_site_url}/doctor"
    v = {
        "doctor": cut(appt["doctor"]["full_name"] if appt else ""),
        "patient": cut((appt.get("patient") or {}).get("name") if appt else ""),
        "who": cut(_who(appt, audience)),
        "when": cut(ist_label(appt["start_at"]).replace(" IST", "") if appt else ""),
        "mode": "video" if appt and appt["mode"] == "video" else "clinic",
        "link": track if audience == "member" else dash,
        "url": p.get("url", ""),
        "reference": cut(p.get("reference")),
        "prescription_no": cut(p.get("prescription_no")),
        "amount": cut(_inr(p.get("refund_paise") if "refund_paise" in p else (appt or {}).get("amount_paid_paise"))),
        "minutes": cut(p.get("minutes_before")),
        "reason": cut(p.get("reason")),
    }
    return v
