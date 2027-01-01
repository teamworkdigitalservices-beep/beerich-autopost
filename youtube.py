from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from media import probe_video
from retry_utils import env_bool, require_env

logger = logging.getLogger(__name__)

YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
TOKEN_URI = "https://oauth2.googleapis.com/token"
SHORTS_MAX_SECONDS = 180.0


def is_youtube_enabled() -> bool:
    """YouTube uploads stay off until the YouTube API audit is approved."""
    return env_bool("YOUTUBE_ENABLED", default=False)


def is_retryable_youtube_error(exc: Exception) -> bool:
    if isinstance(exc, HttpError):
        status = getattr(exc.resp, "status", None)
        return status in {429, 500, 502, 503, 504}
    return isinstance(exc, (OSError, TimeoutError, ConnectionError))


def build_youtube_service():
    """Build an authenticated YouTube Data API v3 client using an OAuth refresh token."""
    client_id = require_env("YOUTUBE_CLIENT_ID")
    client_secret = require_env("YOUTUBE_CLIENT_SECRET")
    refresh_token = require_env("YOUTUBE_REFRESH_TOKEN")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
        scopes=YOUTUBE_SCOPES,
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def ensure_shorts_in_metadata(title: str, description: str) -> tuple[str, str]:
    if "#shorts" in title.lower() or "#shorts" in description.lower():
        return title, description
    return title, f"{description}\n\n#Shorts".strip()


def publish_youtube_short(
    video_path: Path,
    *,
    title: str,
    description: str,
    tags: list[str],
    privacy_status: Optional[str] = None,
) -> str:
    """Upload a vertical video (< 3 min) as a YouTube Short. Returns the Shorts URL."""
    meta = probe_video(video_path)
    if meta.duration_seconds is not None and meta.duration_seconds > SHORTS_MAX_SECONDS:
        raise ValueError(
            f"Video duration {meta.duration_seconds:.1f}s exceeds the 180s YouTube Shorts limit."
        )
    if meta.is_vertical_or_square is False:
        logger.warning(
            "Video %s is horizontal (%sx%s); YouTube may not classify it as a Short.",
            video_path.name,
            meta.width,
            meta.height,
        )

    title, description = ensure_shorts_in_metadata(title, description)
    privacy = (
        privacy_status
        or os.getenv("YOUTUBE_PRIVACY_STATUS", "public").strip().lower()
        or "public"
    )
    if privacy not in {"public", "unlisted", "private"}:
        raise ValueError(f"Invalid YOUTUBE_PRIVACY_STATUS: {privacy}")

    category_id = os.getenv("YOUTUBE_CATEGORY_ID", "22").strip() or "22"

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags,
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    service = build_youtube_service()
    media = MediaFileUpload(
        str(video_path),
        chunksize=8 * 1024 * 1024,
        resumable=True,
    )
    request = service.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    logger.info("Uploading %s to YouTube Shorts (privacy=%s)...", video_path.name, privacy)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            logger.info("YouTube upload progress: %d%%", int(status.progress() * 100))

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError(f"YouTube videos.insert returned no video id: {response}")
    return f"https://www.youtube.com/shorts/{video_id}"
