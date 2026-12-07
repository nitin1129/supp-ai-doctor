"""SMS (MSG91) and WhatsApp (Meta WhatsApp Cloud API) senders.

Both only send pre-approved templates:
  * SMS in India needs a DLT-registered template. Create it on your DLT portal,
    add it in MSG91 → SMS → Templates with its DLT template ID, then map our
    template name to the MSG91 template ID and its variable order in
    SUPPAI_SMS_TEMPLATES.
  * WhatsApp business-initiated messages need an approved message template in
    Meta Business Manager and the user's opt-in. Map our template name to the
    WhatsApp template name, language and variable order in SUPPAI_WHATSAPP_TEMPLATES.

Example (JSON in .env):
  SUPPAI_SMS_TEMPLATES={"appointment_confirmed": {"id": "6571a...", "vars": ["doctor", "when"]}}
  SUPPAI_WHATSAPP_TEMPLATES={"appointment_confirmed": {"name": "consult_booked", "lang": "en", "vars": ["patient", "doctor", "when"]}}

Variables available to every template: see templates.message_vars().
Provider "log" (the default) writes the message to the log instead of sending.
"""

import logging
import re

import httpx

from app.config import get_settings
from app.services.notify import PermanentFailure

log = logging.getLogger(__name__)

MSG91_FLOW_URL = "https://control.msg91.com/api/v5/flow"


def normalize_in_mobile(phone: str | None) -> str | None:
    """Indian mobile number as 91XXXXXXXXXX, or None if it isn't one."""
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        return "91" + digits
    return None


def _values(spec: dict, variables: dict) -> list[str]:
    missing = [v for v in spec.get("vars", []) if v not in variables]
    if missing:
        raise PermanentFailure(f"Template variables not available: {missing}")
    return [str(variables[v]) for v in spec.get("vars", [])]


def sms_configured(template: str) -> bool:
    return template in get_settings().sms_templates


def whatsapp_configured(template: str) -> bool:
    return template in get_settings().whatsapp_templates


def send_sms(mobile: str, template: str, variables: dict) -> None:
    s = get_settings()
    spec = s.sms_templates[template]
    values = _values(spec, variables)
    if s.sms_provider == "log":
        log.info("SMS (log) to %s…%s template=%s values=%s", mobile[:4], mobile[-2:], template, values)
        return
    if s.sms_provider != "msg91":
        raise PermanentFailure(f"Unknown SUPPAI_SMS_PROVIDER {s.sms_provider!r}")
    recipient = {"mobiles": mobile, **{f"{s.msg91_var_prefix}{i}": v for i, v in enumerate(values, 1)}}
    body = {"template_id": spec["id"], "short_url": "0", "recipients": [recipient]}
    if s.msg91_sender_id:
        body["sender"] = s.msg91_sender_id
    r = httpx.post(MSG91_FLOW_URL, json=body, timeout=15,
                   headers={"authkey": s.msg91_auth_key, "accept": "application/json", "content-type": "application/json"})
    if r.status_code in (400, 401, 403, 404, 422):
        raise PermanentFailure(f"MSG91 {r.status_code}: {r.text[:300]}")
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        data = {}
    if str(data.get("type", "")).lower() == "error":
        raise PermanentFailure(f"MSG91 error: {data.get('message')}")


def send_whatsapp(mobile: str, template: str, variables: dict) -> None:
    s = get_settings()
    spec = s.whatsapp_templates[template]
    values = _values(spec, variables)
    if s.whatsapp_provider == "log":
        log.info("WhatsApp (log) to %s…%s template=%s values=%s", mobile[:4], mobile[-2:], template, values)
        return
    if s.whatsapp_provider != "meta":
        raise PermanentFailure(f"Unknown SUPPAI_WHATSAPP_PROVIDER {s.whatsapp_provider!r}")
    body = {
        "messaging_product": "whatsapp",
        "to": mobile,
        "type": "template",
        "template": {
            "name": spec["name"],
            "language": {"code": spec.get("lang", "en")},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": v} for v in values]}] if values else [],
        },
    }
    url = f"https://graph.facebook.com/{s.whatsapp_api_version}/{s.whatsapp_phone_number_id}/messages"
    r = httpx.post(url, json=body, timeout=15, headers={"Authorization": f"Bearer {s.whatsapp_access_token}"})
    if 400 <= r.status_code < 500 and r.status_code != 429:
        raise PermanentFailure(f"WhatsApp {r.status_code}: {r.text[:300]}")
    r.raise_for_status()
