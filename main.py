from __future__ import annotations

import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

from dotenv import load_dotenv

from captions import generate_captions
from drive import (
    archive_assets_to_posted,
    build_drive_service,
    download_file,
    find_today_assets,
    get_drive_folder_id,
)
from facebook import publish_facebook
from instagram import (
    TokenExpiryStatus,
    check_meta_token_expiry,
    is_retryable_meta_error,
    publish_instagram,
)
from log_sheet import (
    LogRow,
    append_log_rows,
    build_sheets_service,
    get_log_tab_name,
    get_sheet_id,
    get_succeeded_platforms_for_date,
)
from media import extract_video_frame, probe_video, upload_to_cloudinary
from notify import send_email_notification
from retry_utils import env_bool, retry_call, today_ist_date
from whatsapp import broadcast_whatsapp, is_whatsapp_enabled
from youtube import is_retryable_youtube_error, is_youtube_enabled, publish_youtube_short

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("beerich-autopost")


def _safe_append_logs(rows: list[LogRow]) -> None:
    try:
        append_log_rows(rows)
    except Exception as exc:
        logger.error("Failed to write logs to Google Sheet: %s", exc)


def _safe_notify(subject: str, body: str) -> None:
    try:
        send_email_notification(subject, body)
    except Exception as exc:
        logger.error("Failed to send email notification: %s", exc)


def _safe_get_succeeded_platforms(target_date: str) -> set[str]:
    try:
        sheet_id = get_sheet_id()
        tab_name = get_log_tab_name()
        service = build_sheets_service()
        return get_succeeded_platforms_for_date(service, sheet_id, tab_name, target_date)
    except Exception as exc:
        logger.warning(
            "Could not check Google Sheet for already-posted platforms on %s: %s",
            target_date,
            exc,
        )
        return set()


def _format_summary(
    target_date: str,
    file_name: str,
    dry_run: bool,
    rows: list[LogRow],
    captions: Optional[dict],
    token_status: Optional[TokenExpiryStatus],
) -> str:
    mode = "DRY RUN" if dry_run else "LIVE"
    lines = [
        f"Bee Rich Fish Corner - Daily Autopost ({mode})",
        f"Date (IST): {target_date}",
        f"File: {file_name}",
        "",
        "Platform Results:",
    ]
    for row in rows:
        extra = f" | {row.post_url}" if row.post_url else ""
        if row.error:
            extra += f" | ERROR: {row.error}"
        lines.append(f"- {row.platform}: {row.status}{extra}")

    if token_status and token_status.should_warn:
        lines.extend(["", token_status.message])

    if captions:
        lines.extend(
            [
                "",
                "--- Generated Captions ---",
                "",
                "[Instagram]",
                captions["instagram"],
                "",
                "[Facebook]",
                captions["facebook"],
                "",
                "[WhatsApp]",
                captions["whatsapp"],
                "",
                "[YouTube Shorts]",
                f"Title: {captions['youtube']['title']}",
                f"Tags: {', '.join(captions['youtube']['tags'])}",
                "Description:",
                captions["youtube"]["description"],
            ]
        )
    return "\n".join(lines)


def _run_platform_step(
    *,
    platform: str,
    target_date: str,
    file_name: str,
    already_succeeded: set[str],
    publish_fn: Callable[[], str],
    is_retryable: Callable[[Exception], bool],
) -> LogRow:
    if platform in already_succeeded:
        logger.info("Skipping %s: already succeeded earlier on %s.", platform, target_date)
        return LogRow(
            date=target_date,
            file=file_name,
            platform=platform,
            status="skipped_already_posted",
            notes="Already recorded as success in log sheet for this date.",
        )

    try:
        post_url = retry_call(
            publish_fn,
            attempts=3,
            base_delay=5.0,
            backoff=2.0,
            label=f"publish:{platform}",
            is_retryable=is_retryable,
        )
        logger.info("%s published: %s", platform, post_url)
        return LogRow(
            date=target_date,
            file=file_name,
            platform=platform,
            status="success",
            post_url=post_url,
        )
    except Exception as exc:
        logger.exception("%s failed permanently after retries.", platform)
        return LogRow(
            date=target_date,
            file=file_name,
            platform=platform,
            status="failed",
            error=str(exc),
        )


def run() -> int:
    load_dotenv()

    dry_run = env_bool("DRY_RUN", default=True)
    yt_enabled = is_youtube_enabled()
    wa_enabled = is_whatsapp_enabled()
    target_date = today_ist_date()
    logger.info(
        "Starting Bee Rich autopost | date=%s | DRY_RUN=%s | YOUTUBE_ENABLED=%s | WHATSAPP_ENABLED=%s",
        target_date,
        dry_run,
        yt_enabled,
        wa_enabled,
    )

    token_status = check_meta_token_expiry(warn_days=7)
    if token_status:
        if token_status.should_warn:
            logger.warning("%s", token_status.message)
        else:
            logger.info("%s", token_status.message)

    drive_service = build_drive_service()
    folder_id = get_drive_folder_id()
    assets = find_today_assets(drive_service, folder_id, target_date)

    if assets is None:
        msg = f"No post file found in Google Drive for {target_date} (IST). Nothing posted."
        logger.warning(msg)
        rows = [
            LogRow(
                date=target_date,
                file="",
                platform="all",
                status="no_file",
                error=msg,
            )
        ]
        _safe_append_logs(rows)
        body = msg
        if token_status and token_status.should_warn:
            body += f"\n\n{token_status.message}"
        _safe_notify(f"[Bee Rich] Missing post for {target_date}", body)
        return 0

    file_name = assets.media_file.name
    media_type = assets.media_file.media_type
    logger.info(
        "Found today's file: %s (type=%s, note=%s)",
        file_name,
        media_type,
        assets.note_file.name if assets.note_file else "none",
    )

    rows: list[LogRow] = []
    captions: Optional[dict] = None
    any_failure = False

    with tempfile.TemporaryDirectory(prefix="beerich_") as tmp:
        tmp_dir = Path(tmp)
        local_media = download_file(
            drive_service, assets.media_file.file_id, tmp_dir / file_name
        )

        note_text = ""
        if assets.note_file is not None:
            local_note = download_file(
                drive_service, assets.note_file.file_id, tmp_dir / assets.note_file.name
            )
            note_text = local_note.read_text(encoding="utf-8", errors="replace").strip()
            logger.info("Loaded note file (%d chars).", len(note_text))

        gemini_image: Optional[Path] = None
        if media_type == "video":
            meta = probe_video(local_media)
            logger.info(
                "Video metadata: duration=%ss, width=%s, height=%s",
                f"{meta.duration_seconds:.1f}" if meta.duration_seconds else "unknown",
                meta.width or "unknown",
                meta.height or "unknown",
            )
            if meta.is_vertical_or_square is False:
                logger.warning("Video is landscape; vertical (9:16) works best for Reels and Shorts.")
            if not env_bool("GEMINI_SEND_FULL_VIDEO", default=True):
                gemini_image = extract_video_frame(local_media, tmp_dir / "keyframe.jpg")
        else:
            gemini_image = local_media

        captions, warnings = retry_call(
            lambda: generate_captions(
                local_media,
                target_date=target_date,
                media_type=media_type,
                note_text=note_text,
                fallback_image_path=gemini_image,
            ),
            attempts=3,
            base_delay=3.0,
            backoff=2.0,
            label="gemini:captions",
        )
        print("\n=== GENERATED CAPTIONS ===")
        print(json.dumps(captions, ensure_ascii=False, indent=2))
        print("==========================\n")

        warning_note = f" | warnings: {'; '.join(warnings)}" if warnings else ""

        if dry_run:
            logger.info("DRY_RUN=true: skipping Cloudinary upload, publishing, and Drive archive.")
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="instagram",
                    status="dry_run",
                    notes=captions["instagram"] + warning_note,
                )
            )
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="facebook",
                    status="dry_run",
                    notes=captions["facebook"] + warning_note,
                )
            )
            wa_notes = captions["whatsapp"]
            if not wa_enabled:
                wa_notes = "[WHATSAPP_ENABLED=false - waiting for template approval] " + wa_notes
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="whatsapp",
                    status="dry_run",
                    notes=wa_notes,
                )
            )
            yt_status = "dry_run" if media_type == "video" else "skipped_image"
            yt_notes = (
                json.dumps(captions["youtube"], ensure_ascii=False)
                if media_type == "video"
                else "YouTube Shorts accepts videos only."
            )
            if media_type == "video" and not yt_enabled:
                yt_notes = "[YOUTUBE_ENABLED=false - manual upload metadata] " + yt_notes
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="youtube",
                    status=yt_status,
                    notes=yt_notes,
                )
            )
            _safe_append_logs(rows)
            summary = _format_summary(target_date, file_name, True, rows, captions, token_status)
            _safe_notify(f"[Bee Rich] DRY RUN summary for {target_date}", summary)
            return 0

        already_succeeded = _safe_get_succeeded_platforms(target_date)
        need_meta_upload = (
            ("instagram" not in already_succeeded)
            or ("facebook" not in already_succeeded)
            or (wa_enabled and "whatsapp" not in already_succeeded)
        )

        media_url = ""
        if need_meta_upload:
            try:
                media_url = retry_call(
                    lambda: upload_to_cloudinary(local_media, media_type),
                    attempts=3,
                    base_delay=3.0,
                    backoff=2.0,
                    label="cloudinary:upload",
                )
            except Exception as exc:
                logger.exception(
                    "Cloudinary upload failed; Instagram, Facebook, and WhatsApp cannot post."
                )
                for plat in ("instagram", "facebook"):
                    rows.append(
                        LogRow(
                            date=target_date,
                            file=file_name,
                            platform=plat,
                            status="failed",
                            error=f"Cloudinary upload failed: {exc}",
                        )
                    )
                if wa_enabled:
                    rows.append(
                        LogRow(
                            date=target_date,
                            file=file_name,
                            platform="whatsapp",
                            status="failed",
                            error=f"Cloudinary upload failed: {exc}",
                        )
                    )
                any_failure = True

        if media_url or "instagram" in already_succeeded:
            ig_row = _run_platform_step(
                platform="instagram",
                target_date=target_date,
                file_name=file_name,
                already_succeeded=already_succeeded,
                publish_fn=lambda: publish_instagram(
                    media_url, media_type, captions["instagram"]
                ),
                is_retryable=is_retryable_meta_error,
            )
            rows.append(ig_row)
            any_failure = any_failure or ig_row.status == "failed"

        if media_url or "facebook" in already_succeeded:
            fb_row = _run_platform_step(
                platform="facebook",
                target_date=target_date,
                file=file_name,
                already_succeeded=already_succeeded,
                publish_fn=lambda: publish_facebook(
                    media_url, media_type, captions["facebook"]
                ),
                is_retryable=is_retryable_meta_error,
            )
            rows.append(fb_row)
            any_failure = any_failure or fb_row.status == "failed"

        if not wa_enabled:
            logger.info("WHATSAPP_ENABLED=false: logging WhatsApp caption (awaiting template approval).")
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="whatsapp",
                    status="skipped_disabled",
                    notes=captions["whatsapp"],
                )
            )
        elif "whatsapp" in already_succeeded:
            logger.info("Skipping whatsapp: already succeeded earlier on %s.", target_date)
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="whatsapp",
                    status="skipped_already_posted",
                    notes="Already recorded as success in log sheet for this date.",
                )
            )
        elif media_url:
            try:
                wa_result = broadcast_whatsapp(
                    media_url, media_type, captions["whatsapp"]
                )
                wa_summary = f"sent={wa_result.sent}/{wa_result.total}, failed={wa_result.failed}"
                wa_error = "; ".join(wa_result.errors[:10])
                rows.append(
                    LogRow(
                        date=target_date,
                        file=file_name,
                        platform="whatsapp",
                        status=wa_result.status,
                        error=wa_error,
                        notes=wa_summary,
                    )
                )
                if wa_result.status in {"failed", "partial"}:
                    any_failure = True
            except Exception as exc:
                logger.exception("WhatsApp broadcast failed.")
                rows.append(
                    LogRow(
                        date=target_date,
                        file=file_name,
                        platform="whatsapp",
                        status="failed",
                        error=str(exc),
                    )
                )
                any_failure = True

        if media_type != "video":
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="youtube",
                    status="skipped_image",
                    notes="YouTube Shorts accepts videos only.",
                )
            )
        elif not yt_enabled:
            logger.info("YOUTUBE_ENABLED=false: logging YouTube metadata for manual upload.")
            rows.append(
                LogRow(
                    date=target_date,
                    file=file_name,
                    platform="youtube",
                    status="skipped_disabled",
                    notes=json.dumps(captions["youtube"], ensure_ascii=False),
                )
            )
        else:
            yt_data = captions["youtube"]
            yt_row = _run_platform_step(
                platform="youtube",
                target_date=target_date,
                file_name=file_name,
                already_succeeded=already_succeeded,
                publish_fn=lambda: publish_youtube_short(
                    local_media,
                    title=yt_data["title"],
                    description=yt_data["description"],
                    tags=yt_data["tags"],
                ),
                is_retryable=is_retryable_youtube_error,
            )
            rows.append(yt_row)
            any_failure = any_failure or yt_row.status == "failed"

        _safe_append_logs(rows)

        if not any_failure:
            try:
                archive_assets_to_posted(drive_service, folder_id, assets)
            except Exception as exc:
                logger.error("Failed to move files to posted/: %s", exc)
                any_failure = True
        else:
            logger.warning(
                "One or more platforms failed; leaving %s in BeeRich_Posts/ so you can rerun safely "
                "(succeeded platforms will be skipped automatically).",
                file_name,
            )

        summary = _format_summary(target_date, file_name, False, rows, captions, token_status)
        status_tag = "PARTIAL/FAILED" if any_failure else "SUCCESS"
        _safe_notify(f"[Bee Rich] {status_tag} - {target_date}", summary)
        return 1 if any_failure else 0


if __name__ == "__main__":
    sys.exit(run())
