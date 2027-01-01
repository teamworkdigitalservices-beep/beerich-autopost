# Bee Rich Fish Corner - Daily Auto Posting

Automated daily posting pipeline (**Python 3.11 + GitHub Actions**) that runs every day at **10:00 AM IST** (`30 4 * * *` UTC).

Every morning it:
1. Checks your shared Google Drive folder `BeeRich_Posts/` for today's file (`YYYY-MM-DD.mp4` or `YYYY-MM-DD.jpg`, etc.) and optional note (`YYYY-MM-DD.txt`).
2. Extracts a keyframe (for videos) with `ffmpeg` and asks **Gemini** (`gemini-2.5-flash`) for platform-specific Tamil + English captions in strict JSON.
3. In `DRY_RUN=true`, prints and logs the captions to your Google Sheet `log` tab without uploading or posting.
4. In `DRY_RUN=false`:
   - Uploads the media to **Cloudinary** (so Meta has a public HTTPS URL).
   - Publishes to **Instagram** (Image or Reel), **Facebook Page** (Image or Video), **WhatsApp Cloud API** (template broadcast to opted-in customers, behind `WHATSAPP_ENABLED`), and **YouTube Shorts** (Videos only, behind `YOUTUBE_ENABLED`).
   - Retries each platform 3 times with exponential backoff; one platform failing never stops the others.
   - Skips platforms already marked `success` in the Google Sheet `log` tab for today (safe reruns!).
   - Moves today's files into `BeeRich_Posts/posted/` once all enabled platforms succeed.
   - Logs every run to Google Sheet `log` tab and sends an optional SMTP email summary (including missing-file and 7-day Meta token expiry alerts).

> **Scope:** Configured for **Instagram, Facebook Page, YouTube Shorts, and WhatsApp Cloud API broadcast** (no Telegram). **WhatsApp Status** and **WhatsApp Channels** cannot be automated via any official API and remain manual.

---

## Project Layout

```text
beerich-autopost/
  main.py                          # Daily orchestrator
  drive.py                         # Google Drive lookup, download, archive to posted/
  media.py                         # Cloudinary upload + ffprobe/ffmpeg frame extraction
  captions.py                      # Gemini JSON caption generator + rule validator
  instagram.py                     # Instagram Graph API (Image/Reel) + token expiry check
  facebook.py                      # Facebook Page Graph API (Photo/Video)
  whatsapp.py                      # WhatsApp Cloud API template broadcast
  youtube.py                       # YouTube Data API v3 Shorts upload
  log_sheet.py                     # Google Sheets logger + idempotent rerun lookup
  notify.py                        # Optional SMTP email summary & alerts
  retry_utils.py                   # Retries, IST clock, env & sanitization helpers
  prompts/caption_prompt.txt       # Brand rules & per-platform caption instructions
  scripts/get_youtube_refresh_token.py  # One-time local helper for YouTube OAuth
  tests/test_autopost.py           # Offline unit tests
  requirements.txt
  .env.example
  .github/workflows/daily.yml      # GitHub Actions cron (04:30 UTC daily)
  README.md
```

---

## Step-by-Step Setup Guide

### 1. Google Cloud Project (Drive + Sheets + YouTube APIs)
1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create a project (e.g., `beerich-autopost`).
2. Go to **APIs & Services -> Library** and enable:
   - **Google Drive API**
   - **Google Sheets API**
   - **YouTube Data API v3**

### 2. Service Account (Google Drive + Google Sheets)
1. Go to **APIs & Services -> Credentials -> Create Credentials -> Service account**.
2. Name it `beerich-bot`, create it, then open the service account -> **Keys -> Add Key -> Create new key -> JSON**.
3. Save the downloaded JSON safely outside git (never commit it).
4. Note the service account email (looks like `beerich-bot@...iam.gserviceaccount.com`).
5. **Google Drive folder:**
   - Create `BeeRich_Posts/` and a subfolder `posted/` inside it.
   - Share `BeeRich_Posts/` with the service account email as **Editor**.
   - Copy the folder ID from the URL (`https://drive.google.com/drive/folders/<DRIVE_FOLDER_ID>`).
6. **Google Sheet:**
   - Create a Google Sheet (e.g., `BeeRich Autopost Log`) with **two tabs**:
     - **`log`** — automatic run log. The script writes headers on first run: `date | file | platform | status | post_url | error | notes`.
     - **`customers`** — opted-in WhatsApp broadcast list with header row: `phone | name | opted_in` (only rows where `opted_in` is `yes`/`true`/`1` are messaged; 10-digit Indian numbers are auto-prefixed with `91`).
   - Share the sheet with the service account email as **Editor**.
   - Copy the Sheet ID from the URL (`https://docs.google.com/spreadsheets/d/<GOOGLE_SHEET_ID>/edit`).
7. Set secrets:
   - `GOOGLE_SERVICE_ACCOUNT_JSON`: paste the full JSON content (for GitHub Actions), OR set `GOOGLE_SERVICE_ACCOUNT_FILE` for local runs.
   - `DRIVE_FOLDER_ID`
   - `GOOGLE_SHEET_ID`

### 3. Gemini API Key
1. Go to [Google AI Studio](https://aistudio.google.com/) -> **Get API key**.
2. Create a key and copy it to `GEMINI_API_KEY`.
3. Default model is `gemini-2.5-flash` (configurable via `GEMINI_MODEL`).

### 4. Cloudinary (Free Public Hosting for Meta)
Meta's Graph API needs a public direct HTTPS URL for every image and video.
1. Create a free account at [Cloudinary](https://cloudinary.com/).
2. From the Dashboard, copy either:
   - `CLOUDINARY_URL` (`cloudinary://<api_key>:<api_secret>@<cloud_name>`), **or**
   - `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET`.

### 5. Meta App (Instagram + Facebook Page)
1. Ensure the Bee Rich **Instagram Professional (Business/Creator)** account is linked to the Bee Rich **Facebook Page**.
2. Go to [Meta for Developers](https://developers.facebook.com/) -> **My Apps -> Create App**.
   - Choose **Business** type app and link it to your Meta Business portfolio.
3. Add the **Facebook Login for Business** / Graph API permissions needed:
   - `instagram_basic`
   - `instagram_content_publish`
   - `pages_show_list`
   - `pages_read_engagement`
   - `pages_manage_posts`
4. Open **Graph API Explorer**, select your Meta App, generate a **User Access Token** with those 5 permissions.
5. Exchange it for a **60-day Long-Lived User Token**:
   ```text
   GET https://graph.facebook.com/v21.0/oauth/access_token
     ?grant_type=fb_exchange_token
     &client_id=<META_APP_ID>
     &client_secret=<META_APP_SECRET>
     &fb_exchange_token=<SHORT_LIVED_USER_TOKEN>
   ```
6. Fetch your **Facebook Page ID** and **Page Access Token**:
   ```text
   GET https://graph.facebook.com/v21.0/me/accounts?access_token=<LONG_LIVED_USER_TOKEN>
   ```
   Copy `id` -> `FB_PAGE_ID` and `access_token` -> `META_ACCESS_TOKEN` (also works for Instagram!).
   *(Tip: Page tokens generated from a long-lived user token often have `expires_at: 0` and do not expire unless your password changes or app permissions are revoked. Still keep `META_APP_ID` + `META_APP_SECRET` set so the script checks `/debug_token` every day and warns you 7 days before any expiry.)*
7. Fetch your **Instagram Business Account ID (`IG_USER_ID`)**:
   ```text
   GET https://graph.facebook.com/v21.0/<FB_PAGE_ID>?fields=instagram_business_account&access_token=<META_ACCESS_TOKEN>
   ```
   Copy `instagram_business_account.id` -> `IG_USER_ID`.
8. Optional but recommended: set `META_APP_ID` and `META_APP_SECRET` for automatic daily expiry checks (or `META_TOKEN_EXPIRES_AT=YYYY-MM-DD` as a manual reminder fallback).

### 6. WhatsApp Cloud API (Opted-In Broadcasts)
> **Cost & Policy:** Meta charges per delivered `MARKETING` template message (approx. ₹0.86/msg in India, check current Meta rate card). Only send to customers who explicitly opted in. **WhatsApp Status and Channels remain manual.**

1. Inside your Meta Business App -> **Add Product -> WhatsApp -> Set up**.
2. Copy your **Phone Number ID** into `WHATSAPP_PHONE_NUMBER_ID`.
3. Generate a permanent **System User Access Token** in Meta Business Settings with `whatsapp_business_messaging` permission and set `WHATSAPP_ACCESS_TOKEN` (if left blank, the script falls back to `META_ACCESS_TOKEN`).
4. In **WhatsApp Manager -> Message templates -> Create template**:
   - Category: **Marketing**
   - Name: `daily_fish_update` (or your chosen name -> `WHATSAPP_TEMPLATE_NAME`)
   - Language: `ta` (Tamil) or `en` -> `WHATSAPP_TEMPLATE_LANGUAGE`
   - Header: **Media** (Image or Video — note: Meta templates pin header format to either Image *or* Video; if you post both, you can optionally set `WHATSAPP_IMAGE_TEMPLATE_NAME` and `WHATSAPP_VIDEO_TEMPLATE_NAME`, or set `WHATSAPP_INCLUDE_MEDIA_HEADER=false` for a text-only template)
   - Body: `{{1}}` (the script automatically flattens newlines into ` | ` because Meta rejects newlines inside template parameters)
5. Wait for Meta to approve the template, add opted-in numbers to the Google Sheet `customers` tab (`phone | name | opted_in`), and only then set `WHATSAPP_ENABLED=true`.

### 7. YouTube Shorts OAuth + API Audit Warning
> **Important:** Videos uploaded through an **unverified** Google Cloud project are locked to **PRIVATE** and cannot be appealed. Apply for the **YouTube API Services Audit Form** before enabling live public uploads. Until approved, keep `YOUTUBE_ENABLED=false` — the script will still generate and log your YouTube title, description, and tags in the Google Sheet `log` tab for quick manual upload.

When ready to set up YouTube OAuth:
1. In Google Cloud Console -> **APIs & Services -> OAuth consent screen**:
   - Configure External app, add scope `https://www.googleapis.com/auth/youtube.upload`, and add the Bee Rich channel Google account as a Test User while in testing.
2. Go to **Credentials -> Create Credentials -> OAuth client ID**:
   - Application type: **Desktop app**.
   - Download the JSON file as `client_secret.json` (gitignored).
3. Run the included helper once locally:
   ```bash
   python scripts/get_youtube_refresh_token.py client_secret.json
   ```
4. Sign in with the Google account that owns the Bee Rich channel.
5. Copy `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, and `YOUTUBE_REFRESH_TOKEN` into `.env` / GitHub Secrets.
6. Only after Google approves the YouTube API audit (or while testing with `YOUTUBE_PRIVACY_STATUS=private`), set `YOUTUBE_ENABLED=true`.

### 8. Optional Email Alerts (SMTP)
If you leave SMTP fields blank, the script logs everything cleanly to your Google Sheet `log` tab and skips emailing.

To enable email summaries, missing-file alerts, and 7-day Meta token expiry alerts (e.g., with Gmail):
1. Turn on 2-Step Verification on your Gmail account and create an **App Password**.
2. Set:
   - `SMTP_HOST=smtp.gmail.com`
   - `SMTP_PORT=587`
   - `SMTP_USER=you@gmail.com`
   - `SMTP_PASSWORD=<16-char app password>`
   - `ALERT_EMAIL_TO=you@gmail.com`

---

## Local Testing (Dry Run)

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Fill in GOOGLE_SERVICE_ACCOUNT_FILE, DRIVE_FOLDER_ID, GOOGLE_SHEET_ID, GEMINI_API_KEY
# Keep DRY_RUN=true
TARGET_DATE=2026-12-31 python main.py
```

Run offline unit tests anytime:
```bash
python -m unittest discover -s tests -v
```

---

## GitHub Actions Setup (Daily 10:00 AM IST)

1. Push this repository to a **private** GitHub repository.
2. Go to **Settings -> Secrets and variables -> Actions**:
   - Add **Secrets**:
     - `GOOGLE_SERVICE_ACCOUNT_JSON`
     - `DRIVE_FOLDER_ID`
     - `GOOGLE_SHEET_ID`
     - `GEMINI_API_KEY`
     - `CLOUDINARY_URL` (or the 3 separate Cloudinary secrets)
     - `IG_USER_ID`
     - `FB_PAGE_ID`
     - `META_ACCESS_TOKEN`
     - `META_APP_ID` *(optional, for expiry check)*
     - `META_APP_SECRET` *(optional, for expiry check)*
     - `WHATSAPP_PHONE_NUMBER_ID` *(when ready)*
     - `WHATSAPP_ACCESS_TOKEN` *(optional; falls back to `META_ACCESS_TOKEN`)*
     - `YOUTUBE_CLIENT_ID` *(when ready)*
     - `YOUTUBE_CLIENT_SECRET` *(when ready)*
     - `YOUTUBE_REFRESH_TOKEN` *(when ready)*
     - `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO` *(optional)*
   - Add **Variables**:
     - `DRY_RUN` = `true` (for the first 3 days!)
     - `WHATSAPP_ENABLED` = `false` (until Meta approves your `MARKETING` template)
     - `WHATSAPP_TEMPLATE_NAME` = `daily_fish_update`
     - `YOUTUBE_ENABLED` = `false` (until YouTube API audit is approved)
3. Go to **Actions -> Bee Rich Daily Autopost -> Run workflow** to trigger a manual dry run and verify captions in the workflow log and Google Sheet `log` tab.
4. **Go live after 3 good dry-run days:**
   - Change repository variable `DRY_RUN` from `true` to `false`.
   - Cron schedule `30 4 * * *` runs every day at 04:30 UTC (10:00 AM IST). Note: GitHub Actions scheduled jobs can occasionally lag a few minutes during peak UTC hours.

---

## Daily Client Naming Convention

Drop files inside `BeeRich_Posts/`:
- Media file: `YYYY-MM-DD.mp4` (or `.mov`, `.m4v`, `.webm`, `.jpg`, `.jpeg`, `.png`, `.webp`)
- Optional note: `YYYY-MM-DD.txt` (today's fish, offer, price, or festival wish — Gemini will **never** invent prices/offers)

Example for 31 December 2026:
- `2026-12-31.mp4`
- `2026-12-31.txt`

After all live-enabled platforms succeed, both files automatically move to `BeeRich_Posts/posted/`.

---

## Client Web Studio (Phone & PC, No Domain Needed!)

`app.py` gives the client a clean, mobile-friendly web studio (free HTTPS URL via Streamlit Community Cloud — tap **Add to Home Screen** on Android/iPhone):

- **Password-protected** via `APP_PASSWORD`
- Upload Tamil-voice fish-cutting video → **Gemini listens to Tamil audio** → fills 4 editable caption boxes
- Choose platforms (**Instagram posts 1st**, then **Facebook**, then **YouTube**)
- Choose **YouTube visibility** (`Private` / `Unlisted` / `Public`)
- **Post Now** or **Schedule Date + Time (IST)** (saved to Google Drive `queued/` + Google Sheet `queue` tab, auto-run by `.github/workflows/queue.yml` every 15 min from 7:30 AM – 2:15 PM IST)
- **Ready-to-copy WhatsApp box** with **WhatsApp description + YouTube link + selectable Insta or FB link** (both immediately and in the **History & WhatsApp** tab)

### Deploy free in 3 clicks (no domain needed):
1. Push this repo to a **private** GitHub repository.
2. Go to [share.streamlit.io](https://share.streamlit.io/) → sign in with GitHub → **New app** → pick this repo, branch `main`, main file **`app.py`**.
3. Open **Advanced settings → Secrets** and paste your `.env` keys (plus `APP_PASSWORD = "choose-a-strong-password"` and `GOOGLE_SERVICE_ACCOUNT_JSON = '''{...}'''`).
4. Click **Deploy** — you get a permanent free HTTPS link like `https://beerich-autopost.streamlit.app` that works on any phone or PC!

*(To test the UI locally on your Mac first: `pip install -r requirements.txt && streamlit run app.py`.)*

---

## Refreshing Meta Tokens (Every ~60 Days)

If the script logs/emails a **7-day Meta token expiry warning** (or if you need to rotate tokens):
1. Repeat steps 4–6 in Section 5 above to generate a fresh long-lived token.
2. Update the `META_ACCESS_TOKEN` GitHub Actions secret (and `META_TOKEN_EXPIRES_AT` if you track expiry manually).
3. Run the workflow once with `dry_run: true` to confirm the expiry warning clears.
