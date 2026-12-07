"""Member side: Consult (find and book) and Track → Consults."""

import re
from datetime import date

from fastapi import APIRouter, HTTPException, Query, Request
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

from app.config import get_settings
from app.db import now, oid
from app.deps import DB, Member, client_ip
from app.models import AppointmentStatus, DoctorStatus
from app.schemas.booking import (
    AppointmentOut,
    CONSENT_TEXT,
    CONSENT_VERSION,
    BookIn,
    BookingOut,
    CancelIn,
    DaySlotsOut,
    DoctorCard,
    MemberContactIn,
    RescheduleIn,
    ReviewIn,
    SlotOut,
    ist_label,
)
from app.ratelimit import booking_limit, limiter
from app.schemas.clinical import PrescriptionOut
from app.serializers import appointment_out, doctor_card
from app.services import appointments as appt_svc
from app.services import clinical
from app.services.slots import day_slots, leave_on, next_available

router = APIRouter(tags=["Member: consult"])

SEARCH_CANDIDATES = 300  # doctors ranked per search; raise (or precompute availability) beyond this

PUBLIC_DOCTOR_FIELDS = {"pan_encrypted": 0, "bank_account_encrypted": 0, "aadhaar_last4": 0,
                        "bank_account_last4": 0, "bank_ifsc": 0}


def _active_doctor(db: DB, doctor_id: str) -> dict:
    d = db.doctors.find_one({"_id": oid(doctor_id, "Doctor"), "status": DoctorStatus.ACTIVE.value},
                            PUBLIC_DOCTOR_FIELDS)
    if d is None:
        raise HTTPException(404, "Doctor not found")
    return d


# --- Find a doctor ---------------------------------------------------------------

@router.get("/doctors", response_model=list[DoctorCard])
def find_doctors(
    db: DB,
    specialty: str | None = None,
    pincode: str | None = Query(default=None, pattern=r"^[1-9]\d{5}$"),
    mode: str | None = Query(default=None, pattern="^(video|clinic)$"),
    q: str | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
) -> list[DoctorCard]:
    """Active doctors. With a pincode, in-clinic doctors must be at that pincode;
    video doctors are shown wherever the member is."""
    # Only doctors who have signed in and set weekly hours are bookable, so only they are listed.
    query: dict = {"status": DoctorStatus.ACTIVE.value, "hours.0": {"$exists": True}}
    if specialty:
        query["specialties"] = {"$regex": re.escape(specialty), "$options": "i"}
    if q:
        query["full_name"] = {"$regex": re.escape(q), "$options": "i"}
    if pincode and mode == "clinic":
        query["modes"] = "clinic"
        query["clinic_pincode"] = pincode
    elif pincode:
        if mode:
            query["modes"] = mode
        query["$or"] = [{"modes": "video"}, {"clinic_pincode": pincode}]
    elif mode:
        query["modes"] = mode
    doctors = (db.doctors.find(query, PUBLIC_DOCTOR_FIELDS)
               .sort([("rating_count", DESCENDING), ("experience_years", DESCENDING), ("_id", 1)])
               .limit(SEARCH_CANDIDATES))
    t = now()
    cards = [doctor_card(d, next_available(db, d, t)) for d in doctors]
    # Soonest opening first across the whole result (not per page); fully booked doctors go last.
    # sort() is stable, so ties keep the rating/experience order above.
    cards.sort(key=lambda c: (c.next_available_at is None, c.next_available_at or t))
    return cards[offset:offset + limit]


@router.get("/doctors/{doctor_id}", response_model=DoctorCard)
def doctor_profile(doctor_id: str, db: DB) -> DoctorCard:
    d = _active_doctor(db, doctor_id)
    return doctor_card(d, next_available(db, d))


@router.get("/doctors/{doctor_id}/slots", response_model=DaySlotsOut)
def doctor_slots(doctor_id: str, db: DB, date_: date = Query(alias="date", description="IST date")) -> DaySlotsOut:
    d = _active_doctor(db, doctor_id)
    leave = leave_on(db, d["_id"], date_)
    return DaySlotsOut(
        doctor_id=str(d["_id"]),
        date=date_,
        day_off=leave is not None,
        day_off_note=leave.get("note") if leave else None,
        slots=[SlotOut(start_at=s.start_at, end_at=s.end_at, start_ist=ist_label(s.start_at), available=s.available)
               for s in day_slots(db, d, date_)],
    )


# --- Book and track ---------------------------------------------------------------

def _mine(db: DB, appointment_id: str, member: Member) -> dict:
    a = db.appointments.find_one({"_id": oid(appointment_id, "Appointment"), "member_id": member.sub})
    if a is None:
        raise HTTPException(404, "Appointment not found")
    return a


@router.get("/consent-text")
def consent_text() -> dict:
    """The consent wording to show next to the checkbox when booking."""
    return {"version": CONSENT_VERSION, "text": CONSENT_TEXT}


@router.post("/appointments", response_model=BookingOut, status_code=201)
@limiter.limit(booking_limit)
def book(body: BookIn, db: DB, member: Member, request: Request) -> BookingOut:
    """Holds the slot for a few minutes and returns a Razorpay order to pay.
    The booking is confirmed when Razorpay's webhook reports the payment."""
    consent = {"type": "explicit" if body.consent else "implied", "version": CONSENT_VERSION,
               "given_at": now(), "given_by_member_id": member.sub,
               "on_behalf": body.patient.relation != "self" or body.patient.age < 18,
               "relation": body.patient.relation, "ip": client_ip(request)}
    a = appt_svc.create_hold(
        db, doctor_id=oid(body.doctor_id, "Doctor"), member_id=member.sub, start_at=body.start_at,
        mode=body.mode, patient=body.patient.model_dump(), consent=consent,
    )
    out = appointment_out(a)
    return BookingOut(**out.model_dump(), razorpay_key_id=get_settings().razorpay_key_id, amount_paise=a["fee_paise"])


@router.get("/appointments", response_model=list[AppointmentOut])
def my_appointments(
    db: DB, member: Member, scope: str = Query(default="all", pattern="^(upcoming|past|all)$")
) -> list[AppointmentOut]:
    q: dict = {"member_id": member.sub, "status": {"$ne": AppointmentStatus.EXPIRED.value}}
    t = now()
    if scope == "upcoming":
        q["end_at"] = {"$gte": t}
        sort = [("start_at", 1)]
    elif scope == "past":
        q["end_at"] = {"$lt": t}
        sort = [("start_at", DESCENDING)]
    else:
        sort = [("start_at", DESCENDING)]
    return [appointment_out(a, t) for a in db.appointments.find(q).sort(sort).limit(200)]


@router.get("/appointments/{appointment_id}", response_model=AppointmentOut)
def get_appointment(appointment_id: str, db: DB, member: Member) -> AppointmentOut:
    return appointment_out(_mine(db, appointment_id, member))


@router.patch("/appointments/{appointment_id}/reschedule", response_model=AppointmentOut)
@limiter.limit(booking_limit)
def reschedule(request: Request, appointment_id: str, body: RescheduleIn, db: DB, member: Member) -> AppointmentOut:
    a = _mine(db, appointment_id, member)
    return appointment_out(appt_svc.reschedule(db, a, body.start_at, member.sub))


@router.post("/appointments/{appointment_id}/cancel", response_model=AppointmentOut)
@limiter.limit(booking_limit)
def cancel(request: Request, appointment_id: str, body: CancelIn, db: DB, member: Member) -> AppointmentOut:
    """Full refund up to the cut-off before the consult; no refund after it."""
    a = _mine(db, appointment_id, member)
    if a["status"] not in (AppointmentStatus.BOOKED, AppointmentStatus.PENDING_PAYMENT):
        raise HTTPException(409, f"This consult can't be cancelled (it is {a['status']})")
    if a["status"] == AppointmentStatus.BOOKED and a["start_at"] <= now():
        raise HTTPException(409, "The consult has already started")
    pct = appt_svc.member_cancel_refund_percent(a)
    a = appt_svc.cancel(db, a, by="member", actor_id=member.sub, reason=body.reason, refund_percent=pct)
    return appointment_out(a)


@router.post("/appointments/{appointment_id}/review", status_code=201)
def review(appointment_id: str, body: ReviewIn, db: DB, member: Member) -> dict:
    a = _mine(db, appointment_id, member)
    if a["status"] != AppointmentStatus.COMPLETED:
        raise HTTPException(409, "You can review a consult once it's completed")
    try:
        db.reviews.insert_one({"appointment_id": a["_id"], "doctor_id": a["doctor_id"], "member_id": member.sub,
                               "rating": body.rating, "comment": body.comment, "created_at": now()})
    except DuplicateKeyError:
        raise HTTPException(409, "You've already reviewed this consult")
    db.doctors.update_one({"_id": a["doctor_id"]}, {"$inc": {"rating_sum": body.rating, "rating_count": 1}})
    return {"ok": True}


@router.get("/appointments/{appointment_id}/prescription", response_model=PrescriptionOut)
def my_prescription(appointment_id: str, db: DB, member: Member) -> PrescriptionOut:
    """The latest prescription for the consult, with a short-lived PDF link."""
    a = _mine(db, appointment_id, member)
    rx = clinical.latest_prescription(db, a["_id"])
    if rx is None:
        raise HTTPException(404, "The doctor hasn't issued a prescription for this consult")
    return PrescriptionOut(**clinical.to_out(rx))


@router.get("/prescriptions/verify/{prescription_no}", tags=["Public"])
def verify_prescription(prescription_no: str, db: DB, code: str = Query(min_length=12, max_length=64)) -> dict:
    """For pharmacies: the number and the code printed on the PDF confirm it is genuine and current."""
    return clinical.verify(db, prescription_no, code)


# --- Member contact details for SMS / WhatsApp -------------------------------------------

def _member_filter(member_id: str) -> dict:
    from bson import ObjectId
    from bson.errors import InvalidId

    try:
        return {"_id": {"$in": [member_id, ObjectId(member_id)]}}
    except (InvalidId, TypeError):
        return {"_id": member_id}


@router.get("/me/contact", tags=["Member: profile"])
def get_contact(db: DB, member: Member) -> dict:
    s = get_settings()
    doc = db[s.members_collection].find_one(_member_filter(member.sub)) or {}
    return {"email": doc.get(s.member_email_field), "phone": doc.get(s.member_phone_field),
            "whatsapp_opt_in": bool(doc.get(s.member_whatsapp_opt_in_field))}


@router.put("/me/contact", tags=["Member: profile"])
def put_contact(body: MemberContactIn, db: DB, member: Member) -> dict:
    """Mobile number for booking SMS, and opt-in for WhatsApp alerts (WhatsApp requires explicit opt-in)."""
    from app.services.messaging import normalize_in_mobile

    s = get_settings()
    phone = None
    if body.phone:
        phone = normalize_in_mobile(body.phone)
        if phone is None:
            raise HTTPException(422, "Enter a 10-digit Indian mobile number")
        phone = "+" + phone
    if body.whatsapp_opt_in and not phone:
        raise HTTPException(422, "Add a mobile number to get WhatsApp alerts")
    res = db[s.members_collection].update_one(_member_filter(member.sub), {"$set": {
        s.member_phone_field: phone, s.member_whatsapp_opt_in_field: body.whatsapp_opt_in,
        "whatsapp_opt_in_at": now() if body.whatsapp_opt_in else None}})
    if res.matched_count == 0:
        raise HTTPException(404, "Member account not found")
    return {"phone": phone, "whatsapp_opt_in": body.whatsapp_opt_in}
