from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="SUPPAI_", extra="ignore")

    env: str = "dev"
    mongo_url: str = "mongodb://localhost:27017"  # "mongomock://" for an in-memory test database
    mongo_db: str = "suppai"

    # Auth
    jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 60 * 12
    invite_link_hours: int = 24
    login_max_failures: int = 5
    login_lock_minutes: int = 15

    # Field-level encryption for PAN and bank account (Fernet key, urlsafe base64, 32 bytes)
    data_encryption_key: str = "Zm9yLWRldi1vbmx5LWNoYW5nZS1tZS0zMi1ieXRlcyE="

    # URLs used in emails
    public_site_url: str = "https://suppai.in"
    # Public URL of this API (used for signed document links), e.g. https://api.suppai.in. Empty: relative links.
    api_base_url: str = ""
    # Browser origins allowed to call the API (the suppai.in frontend), comma-separated in .env
    cors_origins: list[str] = ["http://localhost:3000"]
    # Interactive API docs at /docs. Turn off in production if you don't want them public.
    docs_enabled: bool = True

    # Private document storage
    storage_dir: str = "./storage/private"
    signed_url_seconds: int = 300

    # Booking rules
    timezone: str = "Asia/Kolkata"
    default_slot_minutes: int = 15
    default_notice_minutes: int = 120
    booking_window_days: int = 30
    slot_hold_minutes: int = 5
    reschedule_cutoff_hours: int = 4
    cancel_full_refund_cutoff_hours: int = 4
    video_room_lead_minutes: int = 10
    reminder_offsets_minutes: list[int] = [24 * 60, 60]
    unmarked_review_after_hours: int = 24
    no_show_grace_minutes: int = 10  # a doctor can mark a patient no-show only this long after the start

    # Money
    commission_percent: float = 15.0
    patient_no_show_refund_percent: int = 0

    # Razorpay
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = "dev-webhook-secret"
    payments_provider: str = "fake"  # "razorpay" in production

    # Doctor payouts (RazorpayX uses the Razorpay key id/secret above)
    # "razorpayx" sends payouts automatically; "manual" leaves them queued for finance to pay and mark by hand.
    payouts_provider: str = "fake"
    razorpayx_account_number: str = ""  # the RazorpayX business account payouts are sent from
    razorpayx_payout_mode: str = "IMPS"  # IMPS | NEFT | RTGS

    # Video
    video_provider: str = "jitsi"
    jitsi_base_url: str = "https://meet.jit.si"

    # Email
    email_provider: str = "log"  # "log" or "brevo"
    brevo_api_key: str = ""
    email_from: str = "no-reply@suppai.in"
    email_from_name: str = "SuppAI"

    # OTP
    otp_ttl_minutes: int = 10
    otp_max_attempts: int = 5
    otp_resend_seconds: int = 60
    otp_max_per_email_hour: int = 5
    otp_max_per_ip_hour: int = 20
    otp_max_verify_per_ip_15min: int = 10
    member_otp_signup: bool = True
    members_collection: str = "users"
    member_email_field: str = "email"
    member_name_field: str = "name"
    member_phone_field: str = "phone"

    # Member contact lookup for notifications: "memory" (dev/tests), "database" (production) or "platform"
    member_contacts_provider: str = "memory"

    # Where ops alerts go (consults the doctor never marked). Empty: logged only.
    ops_email: str = ""

    # Rate limits per client IP (slowapi / limits syntax, e.g. "10/minute")
    rate_limit_enabled: bool = True
    rate_limit_storage_uri: str = "memory://"
    rate_limit_applications: str = "10/minute"  # POST /doctors/applications and …/{id}/submit
    rate_limit_login: str = "5/minute"  # POST /auth/doctor/login
    rate_limit_forgot_password: str = "5/minute"  # POST /auth/doctor/forgot-password

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def production_problems(self) -> list[str]:
        """Settings that are unsafe or would silently do nothing in production."""
        if self.env != "production":
            return []
        p = []
        if self.jwt_secret == "change-me" or len(self.jwt_secret) < 32:
            p.append("SUPPAI_JWT_SECRET must be a random string of 32+ characters")
        if self.data_encryption_key == DEV_ENCRYPTION_KEY:
            p.append("SUPPAI_DATA_ENCRYPTION_KEY must be your own Fernet key")
        if self.mongo_url.startswith("mongomock://"):
            p.append("SUPPAI_MONGO_URL points at the in-memory test database")
        if self.payments_provider != "razorpay":
            p.append("SUPPAI_PAYMENTS_PROVIDER must be razorpay")
        if not (self.razorpay_key_id and self.razorpay_key_secret):
            p.append("SUPPAI_RAZORPAY_KEY_ID and SUPPAI_RAZORPAY_KEY_SECRET are required")
        if self.razorpay_webhook_secret in ("", "dev-webhook-secret"):
            p.append("SUPPAI_RAZORPAY_WEBHOOK_SECRET must match the secret set on the Razorpay webhook")
        if self.payouts_provider not in ("razorpayx", "manual"):
            p.append("SUPPAI_PAYOUTS_PROVIDER must be razorpayx or manual (fake marks payouts sent without paying)")
        if self.payouts_provider == "razorpayx" and not self.razorpayx_account_number:
            p.append("SUPPAI_RAZORPAYX_ACCOUNT_NUMBER is required for razorpayx payouts")
        if self.email_provider != "brevo" or not self.brevo_api_key:
            p.append("SUPPAI_EMAIL_PROVIDER=brevo and SUPPAI_BREVO_API_KEY are required (OTPs and invites are emailed)")
        if self.member_contacts_provider == "memory":
            p.append("SUPPAI_MEMBER_CONTACTS_PROVIDER must be database (memory forgets everyone)")
        if not self.public_site_url.startswith("https://"):
            p.append("SUPPAI_PUBLIC_SITE_URL must be https")
        return p


DEV_ENCRYPTION_KEY = "Zm9yLWRldi1vbmx5LWNoYW5nZS1tZS0zMi1ieXRlcyE="


@lru_cache
def get_settings() -> Settings:
    return Settings()
