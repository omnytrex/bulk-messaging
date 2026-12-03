# Bulk Messages

Streamlit phone-messaging app backed by a FastAPI service and SQLite. Anyone can register; sign-in is enabled after email verification. Contacts and their channel-specific consent settings persist in SQLite. Message links open WhatsApp or the phone's SMS app so the user confirms each send on-device.

## What the backend does

- Supports public sign-up with expiring email-verification links and protects account/contact APIs with expiring bearer tokens.
- Stores user accounts, contacts, and separate WhatsApp/SMS consent flags in SQLite.
- Validates phone numbers and scopes each user's contacts to their account.
- Opens a prepared message for saved, consented recipients one at a time; the user must review and send each draft in their phone app.
- Applies database schema changes through Alembic migrations.
- Rate-limits registration and verification-email requests in Redis.

The phone-assisted UI does not use Meta Cloud API credentials and cannot send messages in the background or report delivery status. Before exposing it publicly, use HTTPS, configure database backups, and review applicable privacy obligations.

## Send from a phone

1. Open the app on a phone or browser that supports the device contacts picker. Browser contact access generally requires HTTPS and browser/device support; CSV import is the fallback.
2. Save contacts and record WhatsApp consent and SMS consent separately. Contact selection alone is not consent.
3. Select consented contacts, choose WhatsApp or SMS, and prepare a message.
4. Open each recipient's draft in the matching phone app, review it, press **Send** there, then choose **Next recipient** in the app. The same message text is reused.

The app cannot read phone call/SMS logs, send silently, confirm whether the phone app sent the message, or track delivery. Browser behavior varies by device; SMS links may not work on desktop.

## Start the app on Windows with Docker Desktop

Install/start Docker Desktop, then in PowerShell from this folder:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Use the project-root `.env` file for backend credentials. Do not put backend credentials in `.streamlit/secrets.toml`: that file is only read by the Streamlit UI, while sign-up, email, and database settings belong to the API service. Keep the existing secrets file private; you do not need to show or send its contents.

The Docker Compose setup uses SQLite and does not require Supabase or another database account. It stores the database in a persistent Docker volume. Edit `.env` and replace the example values:

- `BOOTSTRAP_ADMIN_EMAIL` and `BOOTSTRAP_ADMIN_PASSWORD` for dashboard sign-in (password must be at least 12 characters).
- `JWT_SECRET_KEY` to a random value of at least 32 characters.
- For hosted email without your own domain, verify a single sender email in SendGrid and set `SENDGRID_API_KEY` and `SENDGRID_FROM_EMAIL`. The sender can be formatted as `Bulk Messages <you@gmail.com>`. The API uses SendGrid over HTTPS when `SENDGRID_API_KEY` is set.
- If SendGrid is not configured, hosted verification can use `RESEND_API_KEY` and `RESEND_FROM_EMAIL` with a domain verified in Resend.
- For local SMTP, use `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM_EMAIL`. If your SMTP provider uses implicit TLS on port 465, set `SMTP_USE_SSL=true`; otherwise use STARTTLS (usually port 587). SMTP is the fallback when neither email API key is set.
- `PUBLIC_APP_URL` to the browser-accessible app URL. Keep `http://localhost:8501` for local testing; use the deployed HTTPS URL in production so verification links open the right site.

For Render without a domain, create a SendGrid account, verify your Gmail address using **Settings → Sender Authentication → Single Sender Verification**, and create an API key with Mail Send access. In the backend web service's **Environment** settings, add `SENDGRID_API_KEY`, `SENDGRID_FROM_EMAIL` (the same verified address, such as `Bulk Messages <you@gmail.com>`), and set `PUBLIC_APP_URL` to the UI service's HTTPS URL. Save and redeploy the backend. Single-sender verification does not require DNS changes, though Gmail's sender policies can affect delivery. Do not use a local `.env` file as a substitute for Render service environment variables.

For the current phone-assisted flow, `WA_ACCESS_TOKEN` and other Meta Cloud API credentials are not used. WhatsApp/SMS links open a draft in the user's phone app; the user reviews and sends it there. The app does not need Supabase for this setup.

You can generate high-entropy values locally with:

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

Use a unique generated value for the JWT secret. The `.env` file is git-ignored; do not commit or share it.

To run the backend and Redis alongside a Streamlit app already running locally, start only these services:

```powershell
docker compose up --build -d api redis
docker compose ps
```

The API is published on `127.0.0.1:8000` only, so it remains local to this computer. The existing Streamlit app uses that address by default. Check that the backend is ready at `http://127.0.0.1:8000/health`.

To run the complete Docker stack instead, stop any Streamlit process already using port 8501, then run:

```powershell
docker compose up --build -d --remove-orphans
docker compose ps
```

Open [http://localhost:8501](http://localhost:8501). Sign in with the bootstrap administrator credentials from `.env`, or create a public user account and verify its email first. API docs are available locally at [http://localhost:8000/docs](http://localhost:8000/docs) only if you temporarily publish the API port or use a local reverse proxy; the compose file intentionally does not expose the API directly.

The compose stack runs Redis, the API, and Streamlit. The API uses a small backend-only image; the Streamlit image installs the UI dependencies separately. The API applies Alembic migrations on startup. Automatic campaign creation is disabled; the app prepares phone-app links instead. SQLite is appropriate here for a small deployment on one host with one app instance and persistent storage; do not run multiple API replicas against this file. For larger multi-instance deployments, PostgreSQL is a better fit. To stop the services:

```powershell
docker compose down
```

`docker compose down` keeps the named SQLite and Redis volumes. Do not remove the `app_data` volume unless you intend to permanently delete account and contact records. Back up the SQLite database volume as part of deployment maintenance.

Do not expose Redis to the public internet. The compose stack is a single-host baseline; configure TLS, firewall rules, backups, and monitoring in your deployment environment.

## Contacts and messages

- Import CSV, Excel (`.xlsx`/`.xls`), or Word (`.docx`) files. Files need a `phone` column; Excel imports use the first worksheet. Word documents need a contact table whose first row contains column headers, including `phone`. For local numbers without a country prefix, include a `country_code` column using ISO 2-letter codes (for example, `GH` or `GB`); international numbers starting with `+` or `00` are used directly. Optionally include `whatsapp_opted_in` and `sms_opted_in` columns. Consent values default to false. Optional `name`/`first_name` and any other columns are saved as contact details. Keep phone numbers as text in spreadsheets to prevent Excel from rounding or converting them to scientific notation.
- Device contacts are available only in browser/device combinations that implement the browser contact picker. CSV import works everywhere. Contacts picked from a device start with both consent flags unchecked.
- Select one recipient at a time in the Message tab. WhatsApp and SMS links open the corresponding phone app with a prepared draft; sending and delivery tracking happen outside this app.

## Local API development without Docker

The backend defaults to a local SQLite file at `./bulk_messages.db`. Configure Redis and the other environment settings for full backend behavior; API tests use an isolated SQLite test database. Configure the environment and run migrations before launching services:

```powershell
$env:BOOTSTRAP_ADMIN_EMAIL = "admin@example.com"
$env:BOOTSTRAP_ADMIN_PASSWORD = "use-a-unique-password-of-at-least-12-characters"
$env:JWT_SECRET_KEY = "use-a-random-secret-with-at-least-32-characters"
$env:SMTP_HOST = "smtp.example.com"
$env:SMTP_PORT = "587"
$env:SMTP_USERNAME = "your-smtp-username"
$env:SMTP_PASSWORD = "your-smtp-password"
$env:SMTP_FROM_EMAIL = "no-reply@example.com"
$env:PUBLIC_APP_URL = "http://localhost:8501"
$env:BACKEND_URL = "http://127.0.0.1:8000"
$env:DATABASE_URL = "sqlite:///./bulk_messages.db"
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --reload
```

For local Streamlit in a second terminal, set `$env:BACKEND_URL = "http://127.0.0.1:8000"` and run `.\.venv\Scripts\streamlit.exe run app.py`.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
```
#   b u l k - m e s s a g i n g  
 