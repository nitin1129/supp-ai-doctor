"""Consultation notes and e-prescriptions (Telemedicine Practice Guidelines 2020)."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

ConsultType = Literal["first", "follow_up"]


class NotesIn(BaseModel):
    """The doctor's record of the consultation. Kept for the doctor and SuppAI, not shown to the member."""

    consult_type: ConsultType
    chief_complaints: str = Field(min_length=2, max_length=2000)
    history: str | None = Field(default=None, max_length=4000)
    examination: str | None = Field(default=None, max_length=4000, description="Observations and any vitals reported")
    provisional_diagnosis: str | None = Field(default=None, max_length=1000)
    investigations_advised: list[str] = Field(default_factory=list, max_length=30)
    advice: str | None = Field(default=None, max_length=2000)
    follow_up_date: date | None = None
    referred_in_person: bool = Field(default=False, description="Doctor asked the patient to be seen in person")
    patient_identity_verified: bool = Field(
        default=False, description="Doctor confirmed the patient's name, age and (for a minor) the guardian")


class NotesOut(NotesIn):
    appointment_id: str
    created_at: datetime
    updated_at: datetime
    version: int


class Medicine(BaseModel):
    name: str = Field(min_length=2, max_length=120, description="Generic name, in capitals by convention")
    strength: str | None = Field(default=None, max_length=40, examples=["500 mg"])
    form: str | None = Field(default=None, max_length=40, examples=["tablet", "syrup", "ointment"])
    dose: str = Field(min_length=1, max_length=60, examples=["1 tablet"])
    frequency: str = Field(min_length=1, max_length=60, examples=["twice a day after food"])
    duration: str = Field(min_length=1, max_length=60, examples=["5 days"])
    route: str | None = Field(default=None, max_length=40, examples=["oral"])
    instructions: str | None = Field(default=None, max_length=300)
    drug_list: Literal["O", "A", "B"] = Field(
        description="TPG 2020 list: O = over the counter; A = first consult on video or refill; "
                    "B = add-on in a follow-up. Prohibited-list medicines can't be prescribed by teleconsultation.")


class PrescriptionIn(BaseModel):
    consult_type: ConsultType
    diagnosis: str = Field(min_length=2, max_length=1000, description="Provisional diagnosis")
    medicines: list[Medicine] = Field(default_factory=list, max_length=20)
    investigations: list[str] = Field(default_factory=list, max_length=30)
    advice: str | None = Field(default=None, max_length=2000)
    follow_up_in_days: int | None = Field(default=None, ge=1, le=365)
    prior_consult_reference: str | None = Field(
        default=None, max_length=300,
        description="For a follow-up with no earlier SuppAI consult: when and where the patient was seen before")
    no_prohibited_medicines: bool = Field(
        description="Doctor confirms nothing from the TPG prohibited list (e.g. Schedule X, NDPS) is prescribed")

    @field_validator("no_prohibited_medicines")
    @classmethod
    def _confirmed(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("Confirm that no prohibited-list medicine is prescribed")
        return v


class PrescriptionOut(BaseModel):
    id: str
    prescription_no: str
    version: int
    status: Literal["issued", "superseded"]
    appointment_id: str
    consult_type: ConsultType
    mode: str
    diagnosis: str
    medicines: list[Medicine]
    investigations: list[str]
    advice: str | None
    follow_up_in_days: int | None
    doctor: dict
    patient: dict
    issued_at: datetime
    content_hash: str
    pdf_url: str | None = Field(default=None, description="Signed link, valid for a few minutes")
