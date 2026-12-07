# Deploying the SuppAI Doctors API

One Linux server (Ubuntu 22.04/24.04, 2 vCPU, 4 GB RAM is plenty to start) runs everything with
Docker Compose: MongoDB, the API, the background worker and Caddy, which gets the HTTPS certificate
automatically. Only ports 80 and 443 are open to the internet.

## 1. Before you start

| You need | Where |
|---|---|
| A server with a public IP | Any VPS (AWS Lightsail/EC2 Mumbai, DigitalOcean Bangalore, Hostinger, …) |
| A DNS A record `api.suppai.in → server IP` | Your domain registrar |
| Razorpay live keys and a webhook secret | Razorpay Dashboard → Settings → API Keys / Webhooks |
| A Brevo API key and a verified sender domain (SPF + DKIM for suppai.in) | Brevo → SMTP & API, Senders & Domains |
| The JWT secret the main SuppAI auth service uses for admin/member tokens | Your main SuppAI backend |

## 2. Install Docker on the server

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER && newgrp docker
sudo ufw allow OpenSSH && sudo ufw allow 80 && sudo ufw allow 443 && sudo ufw enable
```

## 3. Configure

```bash
git clone <your repo> suppai-doctors && cd suppai-doctors   # or upload and unzip the project
cp .env.example .env
nano .env
```

Fill every `CHANGE`. Generate the two secrets with:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"                                   # SUPPAI_JWT_SECRET (only if the main auth service doesn't have one yet)
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"      # SUPPAI_DATA_ENCRYPTION_KEY
```

Keep a copy of `SUPPAI_DATA_ENCRYPTION_KEY` in a password manager. Without it, stored PAN and bank
account numbers cannot be decrypted. Use the same Mongo password in `MONGO_ROOT_PASSWORD`,
`SUPPAI_MONGO_URL` and `SUPPAI_RATE_LIMIT_STORAGE_URI`.

## 4. Start

```bash
docker compose up -d --build
docker compose ps                 # all services "running", api "healthy"
docker compose logs -f api worker # watch for "Refusing to start" messages
curl https://api.suppai.in/health # {"ok":true}
```

With `SUPPAI_ENV=production`, the API and worker refuse to start and list each problem if a
required setting is missing or still at its dev value (fake payments, log-only email, default secrets…).

## 5. Connect the other pieces

1. **Razorpay webhook:** URL `https://api.suppai.in/payments/razorpay/webhook`, events
   `payment.captured`, `order.paid`, `refund.processed`, `refund.failed`, secret = `SUPPAI_RAZORPAY_WEBHOOK_SECRET`.
2. **Frontend (suppai.in):** call `https://api.suppai.in`. Its origin must be in `SUPPAI_CORS_ORIGINS`.
   Doctor set-password emails link to `https://suppai.in/doctor/set-password?token=…`, so that page must
   read `token` and `POST /auth/doctor/set-password`.
3. **RazorpayX (only with `SUPPAI_PAYOUTS_PROVIDER=razorpayx`):** webhook URL
   `https://api.suppai.in/payments/razorpayx/webhook`, events `payout.processed`, `payout.reversed`,
   `payout.failed`, `payout.rejected`, secret = `SUPPAI_RAZORPAYX_WEBHOOK_SECRET`.
4. **SMS / WhatsApp (optional):** register sender ID and templates on your DLT portal, add them in MSG91
   with their DLT template IDs, and get WhatsApp templates approved in Meta Business Manager. Then fill
   `SUPPAI_SMS_*` / `SUPPAI_WHATSAPP_*` and restart. Until then everything goes by email.
5. **The current frontend keeps working.** New features (consent checkbox, notes and prescription forms,
   prescription download, mobile + WhatsApp opt-in) are optional APIs the site can adopt later; see
   docs/frontend-handoff.md. When the doctor dashboard has the forms, set `SUPPAI_REQUIRE_RECORD_TO_COMPLETE=true`.
6. **Admin and member tokens:** the main SuppAI auth service signs them with `SUPPAI_JWT_SECRET`
   (`{"sub": "<user id>", "role": "admin" | "member"}`), or members sign in here with `/auth/member/otp/*`.
7. **Member contacts:** with `SUPPAI_MEMBER_CONTACTS_PROVIDER=database`, notifications go to the email in
   the `users` collection. If the main platform keeps members in another collection of the same
   database, set `SUPPAI_MEMBERS_COLLECTION` and the field names.

## 6. Test the live flow once

Submit a test doctor application → accept it in admin → set the password from the email → set hours →
book a ₹1 consult as a member (set the test doctor's fee to 1) → check the booking emails → refund it
by cancelling more than 4 hours ahead. Then suspend the test doctor.

## 7. Backups (do this on day one)

```bash
# Daily at 02:30: database dump + uploaded documents, kept 14 days
mkdir -p ~/backups
crontab -e
30 2 * * * cd ~/suppai-doctors && docker compose exec -T mongo sh -c 'mongodump --archive --gzip -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin' > ~/backups/db-$(date +\%F).gz && docker run --rm -v suppai-doctors_storage:/s -v ~/backups:/b alpine tar czf /b/docs-$(date +\%F).tgz -C /s . && find ~/backups -mtime +14 -delete
```

Copy `~/backups` off the server too (S3, Google Drive, another machine). The volume name prefix is the
project folder name; check it with `docker volume ls`.

## 8. Updating

```bash
git pull   # or upload the new code
docker compose up -d --build
```

Indexes are created on start. Bookings in progress are safe because every state change is a conditional update.

## Using MongoDB Atlas instead

Remove the `mongo` service (and `depends_on: mongo` under `api`) from `docker-compose.yml`, put the Atlas
`mongodb+srv://…` URL in `SUPPAI_MONGO_URL` and `SUPPAI_RATE_LIMIT_STORAGE_URI`, and allow the server's IP
in Atlas → Network Access. `MONGO_ROOT_USER`/`MONGO_ROOT_PASSWORD` can then be any value.

## Local development

```bash
docker compose -f docker-compose.dev.yml up --build   # http://localhost:8000/docs, fake payments, emails in the log
pip install -r requirements-dev.txt && pytest          # tests, no MongoDB needed
```
