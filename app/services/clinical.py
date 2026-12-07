"""Consultation notes and e-prescriptions.

Rules from the Telemedicine Practice Guidelines 2020 (TPG), applied to video consults:
  * List O (over the counter) can be prescribed in any consult.
  * List A needs a video consult (first consult) or is a refill in a follow-up.
  * List B is only an add-on in a follow-up consult.
  * Prohibited-list medicines are never prescribed by teleconsultation; the
    doctor confirms this on every prescription.
In-clinic (in-person) consults are not teleconsultations, so the lists don't
restrict them, but the prescription carries the same details.

A follow-up is accepted when the same member and patient had a completed
consult with this doctor in the last FOLLOW_UP_DAYS days, or when the doctor
records where the patient was seen before (prior_consult_reference).

A prescription is never edited. Re-issuing creates the next version and marks
the earlier one superseded. Each version gets a PDF in private storage and a
SHA-256 content hash that /prescriptions/verify can check.
"""

import hashlib
import io
import json
from datetime import timedelta
from pathlib import Path

from bson import ObjectId
from fastapi import HTTPException
from pymongo import DESCENDING
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from app.config import get_settings
from app.db import now
from app.models import AppointmentStatus as S
from app.schemas.booking import ist_label
from app.schemas.clinical import NotesIn, PrescriptionIn
from app.services import storage

FOLLOW_UP_DAYS = 183  # about six months
WRITABLE = {S.BOOKED, S.COMPLETED, S.NO_SHOW, S.NEEDS_REVIEW}


def _check_window(appt: dict, what: str) -> None:
    """Records can be written from the consult's start until a few days after it ends."""
    s = get_settings()
    t = now()
    if appt["status"] not in WRITABLE:
        raise HTTPException(409, f"Can't add {what} to a consult that is {appt['status']}")
    if t < appt["start_at"] - timedelta(minutes=s.video_room_lead_minutes):
        raise HTTPException(409, f"{what.capitalize()} can be added once the consult starts")
    if t > appt["end_at"] + timedelta(hours=s.clinical_records_edit_hours):
        raise HTTPException(409, f"{what.capitalize()} can only be changed within "
                                 f"{s.clinical_records_edit_hours} hours of the consult")


# --- Notes ------------------------------------------------------------------------

def save_notes(db: Database, appt: dict, doctor: dict, body: NotesIn) -> dict:
    _check_window(appt, "notes")
    t = now()
    data = body.model_dump(mode="json")
    existing = db.consultation_notes.find_one({"appointment_id": appt["_id"]})
    if existing is None:
        doc = {"appointment_id": appt["_id"], "doctor_id": doctor["_id"], "member_id": appt["member_id"],
               **data, "version": 1, "revisions": [], "created_at": t, "updated_at": t}
        try:
            db.consultation_notes.insert_one(doc)
            return doc
        except DuplicateKeyError:
            existing = db.consultation_notes.find_one({"appointment_id": appt["_id"]})
    previous = {k: existing.get(k) for k in data} | {"version": existing["version"], "saved_at": existing["updated_at"]}
    db.consultation_notes.update_one(
        {"_id": existing["_id"], "version": existing["version"]},
        {"$set": {**data, "updated_at": t}, "$inc": {"version": 1}, "$push": {"revisions": previous}},
    )
    return db.consultation_notes.find_one({"_id": existing["_id"]})


def has_record(db: Database, appointment_id: ObjectId) -> bool:
    return bool(db.consultation_notes.count_documents({"appointment_id": appointment_id}, limit=1)
                or db.prescriptions.count_documents({"appointment_id": appointment_id}, limit=1))


# --- Prescriptions ------------------------------------------------------------------

def _has_prior_consult(db: Database, appt: dict) -> bool:
    since = appt["start_at"] - timedelta(days=FOLLOW_UP_DAYS)
    return bool(db.appointments.count_documents({
        "_id": {"$ne": appt["_id"]},
        "doctor_id": appt["doctor_id"],
        "member_id": appt["member_id"],
        "patient.name": appt["patient"]["name"],
        "status": S.COMPLETED.value,
        "start_at": {"$gte": since, "$lt": appt["start_at"]},
    }, limit=1))


def check_rules(db: Database, appt: dict, body: PrescriptionIn) -> None:
    if appt["mode"] != "video":
        return  # in-person consult
    if not appt.get("consent"):
        raise HTTPException(409, "No teleconsultation consent is recorded for this booking")
    lists = {m.drug_list for m in body.medicines}
    if body.consult_type == "first":
        if "B" in lists:
            raise HTTPException(422, "List B medicines can only be added in a follow-up consult")
        return
    if not (_has_prior_consult(db, appt) or (body.prior_consult_reference or "").strip()):
        raise HTTPException(422, "This patient has no earlier consult with you on SuppAI in the last 6 months. "
                                 "Mark it a first consult, or add prior_consult_reference (when and where "
                                 "you saw the patient before).")


def _snapshot_doctor(doctor: dict) -> dict:
    return {
        "id": str(doctor["_id"]),
        "full_name": doctor["full_name"],
        "qualifications": doctor.get("qualifications") or [],
        "registration_number": doctor.get("registration_number"),
        "registration_council": doctor.get("registration_council"),
        "clinic_address": doctor.get("clinic_address"),
        "email": doctor.get("email"),
        "mobile": doctor.get("mobile"),
    }


def _content_hash(record: dict) -> str:
    keys = ("prescription_no", "version", "appointment_id", "consult_type", "mode", "diagnosis", "medicines",
            "investigations", "advice", "follow_up_in_days", "doctor", "patient", "issued_at")
    canonical = {k: record[k] for k in keys}
    canonical["issued_at"] = record["issued_at"].isoformat()
    canonical["appointment_id"] = str(record["appointment_id"])
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def issue_prescription(db: Database, appt: dict, doctor: dict, body: PrescriptionIn) -> dict:
    _check_window(appt, "a prescription")
    check_rules(db, appt, body)
    t = now()
    latest = db.prescriptions.find_one({"appointment_id": appt["_id"]}, sort=[("version", DESCENDING)])
    version = (latest["version"] + 1) if latest else 1
    record = {
        "appointment_id": appt["_id"],
        "doctor_id": doctor["_id"],
        "member_id": appt["member_id"],
        "prescription_no": f"RX-{str(appt['_id'])[-8:].upper()}-{version}",
        "version": version,
        "status": "issued",
        "consult_type": body.consult_type,
        "mode": appt["mode"],
        "consult_at": appt["start_at"],
        "diagnosis": body.diagnosis,
        "medicines": [m.model_dump() for m in body.medicines],
        "investigations": body.investigations,
        "advice": body.advice,
        "follow_up_in_days": body.follow_up_in_days,
        "prior_consult_reference": body.prior_consult_reference,
        "doctor": _snapshot_doctor(doctor),
        "patient": {k: appt["patient"].get(k) for k in ("name", "age", "gender")},
        "issued_at": t,
        "created_at": t,
    }
    record["content_hash"] = _content_hash(record)
    record["pdf_key"] = storage.save(render_pdf(record), ".pdf")
    try:
        record["_id"] = db.prescriptions.insert_one(record).inserted_id
    except DuplicateKeyError:
        raise HTTPException(409, "Another version was issued at the same moment. Reload and try again.")
    db.prescriptions.update_many(
        {"appointment_id": appt["_id"], "version": {"$lt": version}, "status": "issued"},
        {"$set": {"status": "superseded", "superseded_at": t}},
    )
    return record


def latest_prescription(db: Database, appointment_id: ObjectId) -> dict | None:
    return db.prescriptions.find_one({"appointment_id": appointment_id, "status": "issued"},
                                     sort=[("version", DESCENDING)])


# --- PDF -------------------------------------------------------------------------------

_FONT_CANDIDATES = [
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
]
_fonts: tuple[str, str] | None = None


def _register_fonts() -> tuple[str, str]:
    """DejaVu (if installed) covers more symbols than Helvetica. Indian scripts are not shaped: use English names."""
    global _fonts
    if _fonts is None:
        _fonts = ("Helvetica", "Helvetica-Bold")
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont

        for regular, bold in _FONT_CANDIDATES:
            if Path(regular).exists() and Path(bold).exists():
                pdfmetrics.registerFont(TTFont("RxSans", regular))
                pdfmetrics.registerFont(TTFont("RxSans-Bold", bold))
                _fonts = ("RxSans", "RxSans-Bold")
                break
    return _fonts


def render_pdf(rx: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape as esc

    regular, bold = _register_fonts()
    green = colors.HexColor("#0E6B4F")
    base = ParagraphStyle("base", fontName=regular, fontSize=10, leading=14)
    small = ParagraphStyle("small", parent=base, fontSize=8, leading=11, textColor=colors.HexColor("#555555"))
    h = ParagraphStyle("h", parent=base, fontName=bold, fontSize=11, leading=15, textColor=green, spaceBefore=8)
    title = ParagraphStyle("t", parent=base, fontName=bold, fontSize=15, leading=19)

    d, p = rx["doctor"], rx["patient"]
    when = ist_label(rx["consult_at"])
    story = [
        Paragraph(esc(d["full_name"]), title),
        Paragraph(esc(", ".join(d["qualifications"])), base),
        Paragraph(f"Reg. No. {esc(d.get('registration_number') or '')} · {esc(d.get('registration_council') or '')}", base),
        Paragraph(esc(" · ".join(x for x in (d.get("clinic_address"), d.get("mobile"), d.get("email")) if x)), small),
        Spacer(1, 4 * mm),
    ]
    meta = [
        ["Patient", f"{p['name']}, {p['age']} y, {p['gender']}", "Prescription", rx["prescription_no"]],
        ["Consult", f"{'Video' if rx['mode'] == 'video' else 'In-clinic'} · "
                    f"{'Follow-up' if rx['consult_type'] == 'follow_up' else 'First consult'}", "Date", when],
    ]
    t = Table([[Paragraph(esc(str(c)), base) for c in row] for row in meta], colWidths=[22 * mm, 68 * mm, 28 * mm, 62 * mm])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F2F7F5")),
                           ("TEXTCOLOR", (0, 0), (0, -1), green), ("TEXTCOLOR", (2, 0), (2, -1), green),
                           ("VALIGN", (0, 0), (-1, -1), "TOP"), ("BOX", (0, 0), (-1, -1), 0.5, green)]))
    story += [t, Paragraph("Provisional diagnosis", h), Paragraph(esc(rx["diagnosis"]), base)]

    if rx["medicines"]:
        story.append(Paragraph("Rx", h))
        rows = [[Paragraph(x, ParagraphStyle("th", parent=base, fontName=bold)) for x in
                 ("#", "Medicine", "Dose", "How often", "For", "List")]]
        for i, m in enumerate(rx["medicines"], 1):
            name = " ".join(x for x in (m["name"], m.get("strength"), f"({m['form']})" if m.get("form") else None) if x)
            note = " · ".join(x for x in (m.get("route"), m.get("instructions")) if x)
            cell = Paragraph(esc(name) + (f"<br/><font size=8>{esc(note)}</font>" if note else ""), base)
            rows.append([str(i), cell, Paragraph(esc(m["dose"]), base), Paragraph(esc(m["frequency"]), base),
                         Paragraph(esc(m["duration"]), base), m["drug_list"]])
        mt = Table(rows, colWidths=[8 * mm, 62 * mm, 26 * mm, 40 * mm, 28 * mm, 14 * mm], repeatRows=1)
        mt.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, 0), 0.8, green), ("LINEBELOW", (0, 1), (-1, -1), 0.3, colors.lightgrey),
                                ("VALIGN", (0, 0), (-1, -1), "TOP"), ("FONTNAME", (0, 1), (-1, -1), regular)]))
        story.append(mt)
    if rx["investigations"]:
        story += [Paragraph("Investigations advised", h), Paragraph(esc(", ".join(rx["investigations"])), base)]
    if rx.get("advice"):
        story += [Paragraph("Advice", h), Paragraph(esc(rx["advice"]).replace("\n", "<br/>"), base)]
    if rx.get("follow_up_in_days"):
        story += [Paragraph("Follow-up", h), Paragraph(f"In {rx['follow_up_in_days']} days", base)]

    story += [
        Spacer(1, 10 * mm),
        Paragraph(f"Electronically issued by {esc(d['full_name'])} (Reg. No. {esc(d.get('registration_number') or '')}) "
                  f"on {ist_label(rx['issued_at'])}.", base),
        Spacer(1, 3 * mm),
        Paragraph("This prescription was issued after a consultation through SuppAI in line with the Telemedicine "
                  "Practice Guidelines 2020. It is not valid for medicines on the prohibited list. "
                  f"Version {rx['version']}; any earlier version is withdrawn.", small),
        Paragraph(f"Verify: {esc(get_settings().api_base_url.rstrip('/'))}/prescriptions/verify/"
                  f"{rx['prescription_no']}?code={rx['content_hash'][:12]}", small),
    ]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm,
                      bottomMargin=15 * mm, title=f"Prescription {rx['prescription_no']}",
                      author=d["full_name"]).build(story)
    return buf.getvalue()


def to_out(rx: dict, with_link: bool = True) -> dict:
    return {
        "id": str(rx["_id"]), "prescription_no": rx["prescription_no"], "version": rx["version"],
        "status": rx["status"], "appointment_id": str(rx["appointment_id"]), "consult_type": rx["consult_type"],
        "mode": rx["mode"], "diagnosis": rx["diagnosis"], "medicines": rx["medicines"],
        "investigations": rx["investigations"], "advice": rx.get("advice"),
        "follow_up_in_days": rx.get("follow_up_in_days"), "doctor": rx["doctor"], "patient": rx["patient"],
        "issued_at": rx["issued_at"], "content_hash": rx["content_hash"],
        "pdf_url": storage.signed_url(rx["pdf_key"]) if with_link else None,
    }


def verify(db: Database, prescription_no: str, code: str) -> dict:
    """Public check for pharmacies: confirms a prescription exists, without patient details."""
    rx = db.prescriptions.find_one({"prescription_no": prescription_no})
    if rx is None or len(code) < 12 or not rx["content_hash"].startswith(code.lower()):
        raise HTTPException(404, "No prescription matches that number and code")
    return {"valid": rx["status"] == "issued", "status": rx["status"], "prescription_no": rx["prescription_no"],
            "issued_at": rx["issued_at"], "doctor": rx["doctor"]["full_name"],
            "registration_number": rx["doctor"].get("registration_number"),
            "medicines": [m["name"] for m in rx["medicines"]]}

