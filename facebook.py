from __future__ import annotations

import logging
import os

from instagram import MetaAPIError, get_graph_version, meta_request
from retry_utils import require_env

logger = logging.getLogger(__name__)


def publish_facebook(media_url: str, media_type: str, message: str) -> str:
    """Publish a photo or video to a Facebook Page via Graph API."""
    page_id = require_env("FB_PAGE_ID")
    access_token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip() or require_env(
        "META_ACCESS_TOKEN"
    )
    version = get_graph_version()

    if media_type == "image":
        endpoint = f"https://graph.facebook.com/{version}/{page_id}/photos"
        logger.info("Publishing image to Facebook Page %s...", page_id)
        payload = meta_request(
            "POST",
            endpoint,
            data={
                "url": media_url,
                "message": message,
                "access_token": access_token,
            },
            timeout=60,
        )
        post_id = payload.get("post_id") or payload.get("id")
        if not post_id:
            raise MetaAPIError(f"Facebook /photos returned no post id: {payload}")
        permalink = ""
        try:
            info = meta_request(
                "GET",
                f"https://graph.facebook.com/{version}/{post_id}",
                params={"fields": "permalink_url", "access_token": access_token},
                timeout=30,
            )
            permalink = str(info.get("permalink_url", "")).strip()
        except Exception as exc:
            logger.warning("Could not fetch FB permalink for %s: %s", post_id, exc)
        return permalink or f"https://www.facebook.com/{post_id}"

    if media_type == "video":
        endpoint = f"https://graph-video.facebook.com/{version}/{page_id}/videos"
        logger.info("Publishing video to Facebook Page %s...", page_id)
        payload = meta_request(
            "POST",
            endpoint,
            data={
                "file_url": media_url,
                "description": message,
                "access_token": access_token,
            },
            timeout=120,
        )
        video_id = payload.get("id")
        if not video_id:
            raise MetaAPIError(f"Facebook /videos returned no id: {payload}")
        return f"https://www.facebook.com/{page_id}/videos/{video_id}"

    raise ValueError(f"Unsupported media_type for Facebook: {media_type}")
