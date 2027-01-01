from __future__ import annotations

import logging
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from drive import build_drive_service, download_file
from instagram import check_meta_token_expiry
from notify import send_email_notification
from queue_store import execute_job, get_due_pending_jobs, update_job
from retry_utils import env_bool

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("beerich-queue")


def _safe_notify(subject: str, body: str) -> None:
    try:
        send_email_notification(subject, body)
    except Exception as exc:
        logger.warning("Email notification skipped/failed: %s", exc)


def run() -> int:
    load_dotenv()
    dry_run = env_bool("DRY_RUN", default=True)

    token_status = check_meta_token_expiry(warn_days=7)
    if token_status and token_status.should_warn:
        logger.warning("%s", token_status.message)

    due_jobs = get_due_pending_jobs()
    if not due_jobs:
        logger.info("No scheduled posts due right now.")
        return 0

    logger.info("Found %d due scheduled job(s). DRY_RUN=%s", len(due_jobs), dry_run)
    drive_service = build_drive_service()
    any_failure = False

    for job in due_jobs:
        logger.info(
            "Processing job %s (%s, scheduled=%s, platforms=%s, yt_privacy=%s)",
            job.job_id,
            job.file_name,
            job.scheduled_for_ist,
            job.platforms,
            job.youtube_privacy,
        )
        job.status = "processing"
        try:
            update_job(job)
        except Exception as exc:
            logger.error("Could not mark job %s processing: %s", job.job_id, exc)

        try:
            with tempfile.TemporaryDirectory(prefix=f"beerich_q_{job.job_id}_") as tmp:
                local_path = Path(tmp) / job.file_name
                download_file(drive_service, job.drive_file_id, local_path)
                job = execute_job(job, local_path, dry_run=dry_run)
        except Exception as exc:
            logger.exception("Job %s failed before/during execution.", job.job_id)
            job.status = "failed"
            job.results = {"error": {"status": "failed", "post_url": "", "error": str(exc)}}
            any_failure = True

        update_job(job)
        if job.status in {"failed", "partial"}:
            any_failure = True

        summary_lines = [
            f"Bee Rich Scheduled Post ({job.status.upper()})",
            f"Job ID: {job.job_id}",
            f"File: {job.file_name}",
            f"Scheduled (IST): {job.scheduled_for_ist}",
            "",
            "Results:",
        ]
        for plat, res in job.results.items():
            line = f"- {plat}: {res.get('status', '')}"
            if res.get("post_url"):
                line += f" | {res['post_url']}"
            if res.get("error"):
                line += f" | ERROR: {res['error']}"
            summary_lines.append(line)

        if job.whatsapp_message:
            summary_lines.extend(
                [
                    "",
                    "--- Ready-to-copy WhatsApp message ---",
                    job.whatsapp_message,
                ]
            )
        if token_status and token_status.should_warn:
            summary_lines.extend(["", token_status.message])

        _safe_notify(
            f"[Bee Rich] Scheduled post {job.status.upper()} - {job.file_name}",
            "\n".join(summary_lines),
        )

    return 1 if any_failure else 0


if __name__ == "__main__":
    sys.exit(run())
