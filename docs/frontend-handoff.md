# Frontend handoff: new backend features

Nothing here is required for the current site to keep working: existing calls behave as before.
Each item is a new screen or field the frontend can add when ready. Full request and response
shapes are at `https://api.suppai.in/docs`.

## Member site

| Where | What to add | API |
|---|---|---|
| Booking → Review step | Consent checkbox with the text from the API. Send `"consent": true` with the booking. (Without it, implied consent is recorded.) | `GET /consent-text`, then `POST /appointments` with `"consent": true` |
| Track → Consults → a consult | "Prescription" button when one exists (404 = none yet). Open `pdf_url` straight away; it expires in 5 minutes, so fetch again on each click. | `GET /appointments/{id}/prescription` |
| Track → Consults | A consult the doctor didn't mark shows `member_status: "processing"`. Hide Cancel and Review for it. | — |
| Profile / settings | Mobile number and "Get alerts on WhatsApp" toggle | `GET · PUT /me/contact` `{"phone": "9876543210", "whatsapp_opt_in": true}` |

## Doctor dashboard (/doctor)

| Where | What to add | API |
|---|---|---|
| Today → a consult | "Notes" form: consult type (first / follow-up), chief complaints, history, examination, provisional diagnosis, investigations, advice, follow-up date, referred in person, identity verified | `GET · PUT /doctor/appointments/{id}/notes` |
| Today → a consult | "Prescription" form: diagnosis, medicines (name, strength, form, dose, frequency, duration, instructions, **List O/A/B**), investigations, advice, follow-up days, and a required "No prohibited-list medicine" checkbox. For a follow-up with no earlier SuppAI consult, ask "When and where did you see this patient before?" (`prior_consult_reference`). Show the API's error message as is; it explains List B and follow-up rules. | `POST /doctor/appointments/{id}/prescription` (re-posting issues a corrected version), `GET …/prescription` |
| Today → a consult | "Cancel" with a required reason (patient gets a full refund) | `POST /doctor/appointments/{id}/cancel` `{"reason": "…"}` |
| Today → No-show | Disabled until 10 minutes after the start (the API returns 409 before then) | `PATCH /doctor/appointments/{id}/status` |
| Earnings tab | Paid and due totals; list with status pending / in_transit / paid / on_hold and UTR | `GET /doctor/payouts` |
| Settings | "WhatsApp alerts" toggle | `PUT /doctor/me` `{"whatsapp_opt_in": true}` |

When Notes and Prescription are live, tell the backend owner to set `SUPPAI_REQUIRE_RECORD_TO_COMPLETE=true`,
so a consult can only be marked Done after one of them is saved.

## Admin

| Where | What to add | API |
|---|---|---|
| Payouts (new page) | Filter by status; totals; "Retry" on failed/reversed; "Mark paid" with UTR for manual transfers | `GET /admin/payouts?status=`, `POST /admin/payouts/{id}/retry`, `POST /admin/payouts/{id}/mark-paid` `{"utr": "…"}` |
| Appointments → needs review | Resolve as completed, no-show or doctor no-show | `GET /admin/appointments?status=needs_review`, `POST /admin/appointments/{id}/resolve` |
| Accept application | "I checked the registration on the NMC / state council register" checkbox, sent as `registration_verified: true` | `POST /admin/doctors/applications/{id}/accept` |
| Login details panel | Show username and invite status, not a password. "New password" becomes "Resend invite". | `POST /admin/doctors/{id}/resend-invite` |

## Public

| Where | What to add | API |
|---|---|---|
| `suppai.in/doctor/set-password?token=…` | Page with a password field; posts the token and password, then signs the doctor in | `POST /auth/doctor/set-password` |
| `suppai.in/verify-prescription` (optional) | Pharmacies enter the prescription number and code printed on the PDF | `GET /prescriptions/verify/{no}?code=` |
