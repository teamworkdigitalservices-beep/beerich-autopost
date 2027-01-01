"""One-time local helper to generate YOUTUBE_REFRESH_TOKEN.

Usage:
    1. Download your OAuth 2.0 Desktop Client JSON from Google Cloud Console.
    2. Save it locally as client_secret.json (gitignored).
    3. Run: python scripts/get_youtube_refresh_token.py client_secret.json
    4. Sign in with the Google account that owns the Bee Rich Fish Corner channel.
    5. Copy the printed YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, and
       YOUTUBE_REFRESH_TOKEN into your .env / GitHub Actions secrets.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def main() -> int:
    secret_path = Path(sys.argv[1] if len(sys.argv) > 1 else "client_secret.json")
    if not secret_path.is_file():
        print(f"File not found: {secret_path}")
        print("Pass the path to your OAuth Desktop client JSON file.")
        return 1

    flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    raw = json.loads(secret_path.read_text(encoding="utf-8"))
    client_info = raw.get("installed") or raw.get("web") or {}

    print("\n=== Copy these into .env / GitHub Actions Secrets ===")
    print(f"YOUTUBE_CLIENT_ID={client_info.get('client_id', '')}")
    print(f"YOUTUBE_CLIENT_SECRET={client_info.get('client_secret', '')}")
    print(f"YOUTUBE_REFRESH_TOKEN={creds.refresh_token or ''}")
    print("=====================================================\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
