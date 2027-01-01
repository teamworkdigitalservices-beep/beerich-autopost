from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from google.oauth2 import service_account
from googleapiclient.discovery import build

from retry_utils import load_google_service_account_info, require_env

logger = logging.getLogger(__name__)

SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HEADERS = ["date", "file", "platform", "status", "post_url", "error", "notes"]


@dataclass(frozen=True)
class LogRow:
    date: str
    file: str
    platform: str
    status: str
    post_url: str = ""
    error: str = ""
    notes: str = ""

    def to_values(self) -> list[str]:
        return [
            self.date,
            self.file,
            self.platform,
            self.status,
            self.post_url,
            self.error[:1500],
            self.notes[:2000],
        ]


def get_sheet_id() -> str:
    return require_env("GOOGLE_SHEET_ID")


def get_log_tab_name() -> str:
    return os.getenv("GOOGLE_SHEET_LOG_TAB", "log").strip() or "log"


def build_sheets_service():
    info = load_google_service_account_info()
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=SHEETS_SCOPES
    )
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def ensure_header(service, sheet_id: str, tab_name: str) -> None:
    range_name = f"{tab_name}!A1:G1"
    existing = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=range_name)
        .execute()
        .get("values", [])
    )
    if existing and existing[0]:
        return

    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=range_name,
        valueInputOption="RAW",
        body={"values": [HEADERS]},
    ).execute()
    logger.info("Initialized header row in Google Sheet tab '%s'.", tab_name)


def get_succeeded_platforms_for_date(
    service, sheet_id: str, tab_name: str, target_date: str
) -> set[str]:
    """Return platforms that already logged status='success' for target_date."""
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=f"{tab_name}!A:D")
        .execute()
    )
    values = result.get("values", [])
    succeeded: set[str] = set()
    for row in values[1:]:
        if len(row) >= 4 and row[0].strip() == target_date and row[3].strip().lower() == "success":
            succeeded.add(row[2].strip().lower())
    return succeeded


def append_log_rows(rows: list[LogRow]) -> None:
    """Append one or more run log rows to the configured Google Sheet tab."""
    if not rows:
        return
    sheet_id = get_sheet_id()
    tab_name = get_log_tab_name()
    service = build_sheets_service()
    ensure_header(service, sheet_id, tab_name)

    service.spreadsheets().values().append(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A:G",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": [row.to_values() for row in rows]},
    ).execute()
    logger.info("Appended %d row(s) to Google Sheet '%s'.", len(rows), tab_name)
