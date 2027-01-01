from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from drive import (
    archive_assets_to_posted,
    build_drive_service,
    get_drive_folder_id,
    get_or_create_posted_folder,
    move_file_to_folder,
    upload_file_to_folder,
)
from facebook import publish_facebook
from instagram import is_retryable_meta_error, publish_instagram
from log_sheet import LogRow, append_log_rows, build_sheets_service, get_sheet_id
from media import guess_mime_type, upload_to_cloudinary
from retry_utils import env_bool, retry_call
from youtube import is_retryable_youtube_error, publish_youtube_short

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

logger = logging.getLogger(__name__)

QUEUE_HEADERS = [
    "job_id",
    "created_at_ist",
    "scheduled_for_ist",
    "status",
    "drive_file_id",
    "file_name",
    "media_type",
    "platforms_json",
    "youtube_privacy",
    "wa_link_choice",
    "captions_json",
    "results_json",
    "whatsapp_message",
]

VALID_WA_LINK_CHOICES = ("all", "instagram", "facebook", "both", "youtube_only")
POST_ORDER = ("instagram", "facebook", "youtube")


def get_queue_tab_name() -> str:
    return os.getenv("GOOGLE_SHEET_QUEUE_TAB", "queue").strip() or "queue"


def now_ist() -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("Asia/Kolkata"))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def format_ist(dt: datetime) -> str:
    if dt.tzinfo is None:
        ist_tz = (
            ZoneInfo("Asia/Kolkata")
            if ZoneInfo is not None
            else timezone(timedelta(hours=5, minutes=30))
        )
        dt = dt.replace(tzinfo=ist_tz)
    return dt.strftime("%Y-%m-%d %H:%M")


def parse_ist(raw: str) -> datetime:
    dt = datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M")
    ist_tz = (
        ZoneInfo("Asia/Kolkata")
        if ZoneInfo is not None
        else timezone(timedelta(hours=5, minutes=30))
    )
    return dt.replace(tzinfo=ist_tz)


def build_whatsapp_message(
    wa_description: str,
    results: dict[str, dict[str, str]],
    wa_link_choice: str = "all",
) -> str:
    """Build ready-to-copy WhatsApp text: description + YouTube link + chosen IG/FB link(s)."""
    choice = wa_link_choice.strip().lower()
    if choice not in VALID_WA_LINK_CHOICES:
        choice = "all"

    lines: list[str] = [wa_description.strip()]
    link_lines: list[str] = []

    yt_url = (results.get("youtube") or {}).get("post_url", "").strip()
    ig_url = (results.get("instagram") or {}).get("post_url", "").strip()
    fb_url = (results.get("facebook") or {}).get("post_url", "").strip()

    if yt_url:
        link_lines.append(f"▶️ YouTube: {yt_url}")
    if choice in {"all", "instagram", "both"} and ig_url:
        link_lines.append(f"📸 Instagram: {ig_url}")
    if choice in {"all", "facebook", "both"} and fb_url:
        link_lines.append(f"📘 Facebook: {fb_url}")

    # Helpful fallback if the chosen platform wasn't posted, while the other succeeded
    if choice == "instagram" and not ig_url and fb_url:
        link_lines.append(f"📘 Facebook: {fb_url}")
    elif choice == "facebook" and not fb_url and ig_url:
        link_lines.append(f"📸 Instagram: {ig_url}")

    if link_lines:
        lines.append("")
        lines.extend(link_lines)

    return "\n".join(lines).strip()


@dataclass
class QueueJob:
    job_id: str
    created_at_ist: str
    scheduled_for_ist: str
    status: str
    drive_file_id: str
    file_name: str
    media_type: str
    platforms: list[str]
    youtube_privacy: str = "private"
    wa_link_choice: str = "instagram"
    captions: dict[str, Any] = field(default_factory=dict)
    results: dict[str, dict[str, str]] = field(default_factory=dict)
    whatsapp_message: str = ""
    row_index: Optional[int] = None

    def to_row_values(self) -> list[str]:
        return [
            self.job_id,
            self.created_at_ist,
            self.scheduled_for_ist,
            self.status,
            self.drive_file_id,
            self.file_name,
            self.media_type,
            json.dumps(self.platforms, ensure_ascii=False),
            self.youtube_privacy,
            self.wa_link_choice,
            json.dumps(self.captions, ensure_ascii=False)[:45000],
            json.dumps(self.results, ensure_ascii=False)[:45000],
            self.whatsapp_message[:5000],
        ]

    @classmethod
    def from_row(cls, row: list[str], row_index: int) -> "QueueJob":
        padded = row + [""] * (len(QUEUE_HEADERS) - len(row))

        def _load_json(raw: str, fallback: Any) -> Any:
            try:
                return json.loads(raw) if raw.strip() else fallback
            except json.JSONDecodeError:
                return fallback

        return cls(
            job_id=padded[0].strip(),
            created_at_ist=padded[1].strip(),
            scheduled_for_ist=padded[2].strip(),
            status=padded[3].strip().lower() or "pending",
            drive_file_id=padded[4].strip(),
            file_name=padded[5].strip(),
            media_type=padded[6].strip().lower() or "video",
            platforms=_load_json(padded[7], []),
            youtube_privacy=padded[8].strip().lower() or "private",
            wa_link_choice=padded[9].strip().lower() or "instagram",
            captions=_load_json(padded[10], {}),
            results=_load_json(padded[11], {}),
            whatsapp_message=padded[12],
            row_index=row_index,
        )


def ensure_queue_tab(service, sheet_id: str, tab_name: str) -> None:
    """Create the queue tab if missing and ensure its header row exists."""
    meta = (
        service.spreadsheets()
        .get(spreadsheetId=sheet_id, fields="sheets.properties.title")
        .execute()
    )
    existing_titles = {
        s["properties"]["title"] for s in meta.get("sheets", []) if "properties" in s
    }
    if tab_name not in existing_titles:
        service.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
        ).execute()
        logger.info("Created Google Sheet tab '%s'.", tab_name)

    header_range = f"{tab_name}!A1:M1"
    existing = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=header_range)
        .execute()
        .get("values", [])
    )
    if existing and existing[0]:
        return

    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=header_range,
        valueInputOption="RAW",
        body={"values": [QUEUE_HEADERS]},
    ).execute()


def create_job(
    *,
    local_media_path: Path,
    file_name: str,
    media_type: str,
    platforms: list[str],
    youtube_privacy: str,
    wa_link_choice: str,
    captions: dict[str, Any],
    scheduled_for_ist: str,
    status: str = "pending",
    upload_to_drive: bool = True,
) -> QueueJob:
    """Create a job record in the Google Sheet 'queue' tab (and upload media for scheduled jobs)."""
    ordered_platforms = [p for p in POST_ORDER if p in platforms]
    job_id = uuid.uuid4().hex[:10]
    drive_file_id = ""

    if upload_to_drive:
        drive_service = build_drive_service()
        root_folder_id = get_drive_folder_id()
        queued_folder_id = get_or_create_posted_folder(
            drive_service, root_folder_id, folder_name="queued"
        )
        safe_name = f"{job_id}_{file_name}"
        drive_file_id = upload_file_to_folder(
            drive_service,
            local_media_path,
            queued_folder_id,
            filename=safe_name,
            mime_type=guess_mime_type(local_media_path),
        )

    job = QueueJob(
        job_id=job_id,
        created_at_ist=format_ist(now_ist()),
        scheduled_for_ist=scheduled_for_ist,
        status=status,
        drive_file_id=drive_file_id,
        file_name=file_name,
        media_type=media_type,
        platforms=ordered_platforms,
        youtube_privacy=youtube_privacy,
        wa_link_choice=wa_link_choice,
        captions=captions,
    )

    sheet_id = get_sheet_id()
    tab_name = get_queue_tab_name()
    sheets = build_sheets_service()
    ensure_queue_tab(sheets, sheet_id, tab_name)
    sheets.spreadsheets().values().append(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A:M",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [job.to_row_values()]},
    ).execute()

    return job


def list_jobs(limit: int = 30) -> list[QueueJob]:
    """List recent queue jobs (newest first)."""
    sheet_id = get_sheet_id()
    tab_name = get_queue_tab_name()
    sheets = build_sheets_service()
    ensure_queue_tab(sheets, sheet_id, tab_name)

    res = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=f"{tab_name}!A:M")
        .execute()
    )
    rows = res.get("values", [])
    jobs = [
        QueueJob.from_row(row, row_index=idx)
        for idx, row in enumerate(rows[1:], start=2)
        if row and row[0].strip()
    ]
    jobs.reverse()
    return jobs[:limit]


def update_job(job: QueueJob) -> None:
    """Persist updated job status, results, and WhatsApp message back to its Sheet row."""
    if job.row_index is None:
        # Look up row index by job_id
        for item in list_jobs(limit=500):
            if item.job_id == job.job_id:
                job.row_index = item.row_index
                break
    if job.row_index is None:
        raise RuntimeError(f"Could not find queue row for job_id={job.job_id}")

    sheet_id = get_sheet_id()
    tab_name = get_queue_tab_name()
    sheets = build_sheets_service()
    sheets.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A{job.row_index}:M{job.row_index}",
        valueInputOption="RAW",
        body={"values": [job.to_row_values()]},
    ).execute()


def get_due_pending_jobs(reference_time: Optional[datetime] = None) -> list[QueueJob]:
    """Return pending jobs whose scheduled_for_ist <= reference_time (oldest first)."""
    now = reference_time or now_ist()
    due: list[QueueJob] = []
    for job in list_jobs(limit=200):
        if job.status != "pending":
            continue
        try:
            sched_dt = parse_ist(job.scheduled_for_ist)
        except ValueError:
            logger.warning("Invalid scheduled_for_ist on job %s: %r", job.job_id, job.scheduled_for_ist)
            continue
        if sched_dt <= now:
            due.append(job)
    due.sort(key=lambda j: j.scheduled_for_ist)
    return due


def execute_job(
    job: QueueJob,
    local_media_path: Path,
    *,
    dry_run: Optional[bool] = None,
) -> QueueJob:
    """Publish a job in strict order: Instagram FIRST -> Facebook -> YouTube.

    Generates the final WhatsApp message with YouTube link + selected Insta/FB link.
    """
    is_dry = env_bool("DRY_RUN", default=True) if dry_run is None else dry_run
    ordered = [p for p in POST_ORDER if p in job.platforms]
    date_str = now_ist().strftime("%Y-%m-%d")

    results: dict[str, dict[str, str]] = {}
    log_rows: list[LogRow] = []
    any_failure = False
    any_success = False

    if is_dry:
        for plat in ordered:
            if plat == "youtube" and job.media_type != "video":
                results[plat] = {"status": "skipped_image", "post_url": "", "error": ""}
                log_rows.append(
                    LogRow(date=date_str, file=job.file_name, platform=plat, status="skipped_image")
                )
                continue
            fake_url = {
                "instagram": "https://www.instagram.com/reel/DRY_RUN_PREVIEW/",
                "facebook": "https://www.facebook.com/DRY_RUN_PREVIEW",
                "youtube": "https://www.youtube.com/shorts/DRY_RUN_PREVIEW",
            }[plat]
            results[plat] = {"status": "dry_run", "post_url": fake_url, "error": ""}
            log_rows.append(
                LogRow(
                    date=date_str,
                    file=job.file_name,
                    platform=plat,
                    status="dry_run",
                    post_url=fake_url,
                    notes="[DRY RUN via UI/Queue]",
                )
            )
            any_success = True
        job.status = "dry_run"
    else:
        media_url = ""
        if any(p in ordered for p in ("instagram", "facebook")):
            try:
                media_url = retry_call(
                    lambda: upload_to_cloudinary(local_media_path, job.media_type),
                    attempts=3,
                    base_delay=3.0,
                    backoff=2.0,
                    label="cloudinary:upload",
                )
            except Exception as exc:
                for plat in ordered:
                    if plat in {"instagram", "facebook"}:
                        err = f"Cloudinary upload failed: {exc}"
                        results[plat] = {"status": "failed", "post_url": "", "error": err}
                        log_rows.append(
                            LogRow(date=date_str, file=job.file_name, platform=plat, status="failed", error=err)
                        )
                any_failure = True

        for plat in ordered:
            if plat == "instagram" and media_url:
                try:
                    url = retry_call(
                        lambda: publish_instagram(
                            media_url, job.media_type, job.captions["instagram"]
                        ),
                        attempts=3,
                        base_delay=5.0,
                        backoff=2.0,
                        label="publish:instagram",
                        is_retryable=is_retryable_meta_error,
                    )
                    results[plat] = {"status": "success", "post_url": url, "error": ""}
                    log_rows.append(
                        LogRow(date=date_str, file=job.file_name, platform=plat, status="success", post_url=url)
                    )
                    any_success = True
                except Exception as exc:
                    results[plat] = {"status": "failed", "post_url": "", "error": str(exc)}
                    log_rows.append(
                        LogRow(date=date_str, file=job.file_name, platform=plat, status="failed", error=str(exc))
                    )
                    any_failure = True

            elif plat == "facebook" and media_url:
                try:
                    url = retry_call(
                        lambda: publish_facebook(
                            media_url, job.media_type, job.captions["facebook"]
                        ),
                        attempts=3,
                        base_delay=5.0,
                        backoff=2.0,
                        label="publish:facebook",
                        is_retryable=is_retryable_meta_error,
                    )
                    results[plat] = {"status": "success", "post_url": url, "error": ""}
                    log_rows.append(
                        LogRow(date=date_str, file=job.file_name, platform=plat, status="success", post_url=url)
                    )
                    any_success = True
                except Exception as exc:
                    results[plat] = {"status": "failed", "post_url": "", "error": str(exc)}
                    log_rows.append(
                        LogRow(date=date_str, file=job.file_name, platform=plat, status="failed", error=str(exc))
                    )
                    any_failure = True

            elif plat == "youtube":
                if job.media_type != "video":
                    results[plat] = {
                        "status": "skipped_image",
                        "post_url": "",
                        "error": "YouTube Shorts accepts videos only.",
                    }
                    log_rows.append(
                        LogRow(date=date_str, file=job.file_name, platform=plat, status="skipped_image")
                    )
                    continue
                yt = job.captions["youtube"]
                try:
                    url = retry_call(
                        lambda: publish_youtube_short(
                            local_media_path,
                            title=yt["title"],
                            description=yt["description"],
                            tags=yt.get("tags", []),
                            privacy_status=job.youtube_privacy,
                        ),
                        attempts=3,
                        base_delay=5.0,
                        backoff=2.0,
                        label="publish:youtube",
                        is_retryable=is_retryable_youtube_error,
                    )
                    results[plat] = {"status": "success", "post_url": url, "error": ""}
                    log_rows.append(
                        LogRow(
                            date=date_str,
                            file=job.file_name,
                            platform=plat,
                            status="success",
                            post_url=url,
                            notes=f"privacy={job.youtube_privacy}",
                        )
                    )
                    any_success = True
                except Exception as exc:
                    results[plat] = {"status": "failed", "post_url": "", "error": str(exc)}
                    log_rows.append(
                        LogRow(date=date_str, file=job.file_name, platform=plat, status="failed", error=str(exc))
                    )
                    any_failure = True

        if not any_failure and any_success:
            job.status = "completed"
        elif any_success and any_failure:
            job.status = "partial"
        else:
            job.status = "failed"

    job.results = results
    wa_desc = job.captions.get("whatsapp", "")
    job.whatsapp_message = build_whatsapp_message(wa_desc, results, job.wa_link_choice)

    log_rows.append(
        LogRow(
            date=date_str,
            file=job.file_name,
            platform="whatsapp",
            status="caption_ready",
            notes=job.whatsapp_message,
        )
    )

    try:
        append_log_rows(log_rows)
    except Exception as exc:
        logger.error("Failed appending log rows for job %s: %s", job.job_id, exc)

    if not is_dry and job.drive_file_id and job.status == "completed":
        try:
            drive_service = build_drive_service()
            root_id = get_drive_folder_id()
            queued_id = get_or_create_posted_folder(drive_service, root_id, folder_name="queued")
            posted_id = get_or_create_posted_folder(drive_service, root_id, folder_name="posted")
            move_file_to_folder(drive_service, job.drive_file_id, queued_id, posted_id)
        except Exception as exc:
            logger.warning("Could not move queued file %s to posted/: %s", job.drive_file_id, exc)

    return job
