from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import requests

from retry_utils import require_env

logger = logging.getLogger(__name__)

DEFAULT_GRAPH_VERSION = "v21.0"
TRANSIENT_META_CODES = {1, 2, 4, 17, 32, 341, 613}
NON_RETRYABLE_META_CODES = {10, 100, 190, 200, 368}


class MetaAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        error_code: Optional[int] = None,
        is_transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.is_transient = is_transient


def is_retryable_meta_error(exc: Exception) -> bool:
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, MetaAPIError):
        if exc.error_code in NON_RETRYABLE_META_CODES:
            return False
        if exc.is_transient or exc.error_code in TRANSIENT_META_CODES:
            return True
        if exc.status_code is not None and (exc.status_code == 429 or exc.status_code >= 500):
            return True
        return False
    return False


def get_graph_version() -> str:
    return os.getenv("META_GRAPH_VERSION", DEFAULT_GRAPH_VERSION).strip() or DEFAULT_GRAPH_VERSION


def meta_request(
    method: str,
    url: str,
    *,
    params: Optional[dict] = None,
    data: Optional[dict] = None,
    timeout: int = 60,
) -> dict:
    """Execute a Meta Graph API request and raise structured MetaAPIError on failure."""
    resp = requests.request(method, url, params=params, data=data, timeout=timeout)
    try:
        payload = resp.json()
    except ValueError:
        payload = {}

    if resp.status_code >= 400 or "error" in payload:
        err = payload.get("error") or {}
        code = err.get("code")
        subcode = err.get("error_subcode")
        is_transient = bool(err.get("is_transient", False))
        msg = err.get("message") or resp.text[:300] or f"HTTP {resp.status_code}"
        detail = f"Meta API error (HTTP {resp.status_code}, code={code}, subcode={subcode}): {msg}"
        raise MetaAPIError(
            detail,
            status_code=resp.status_code,
            error_code=code if isinstance(code, int) else None,
            is_transient=is_transient,
        )
    return payload


def _wait_for_container(
    graph_base: str,
    container_id: str,
    access_token: str,
    *,
    poll_interval: int = 10,
    max_wait_seconds: int = 300,
) -> None:
    """Poll Instagram media container status until FINISHED."""
    deadline = time.monotonic() + max_wait_seconds
    status_url = f"{graph_base}/{container_id}"

    while True:
        payload = meta_request(
            "GET",
            status_url,
            params={
                "fields": "status_code,status",
                "access_token": access_token,
            },
            timeout=30,
        )
        status_code = str(payload.get("status_code", "")).upper()
        status_detail = payload.get("status", "")
        logger.info("IG container %s status: %s %s", container_id, status_code, status_detail)

        if status_code == "FINISHED":
            return
        if status_code in {"ERROR", "EXPIRED"}:
            raise MetaAPIError(
                f"Instagram container {container_id} failed with status={status_code}: {status_detail}",
                is_transient=False,
            )
        if time.monotonic() >= deadline:
            raise MetaAPIError(
                f"Instagram container {container_id} timed out after {max_wait_seconds}s "
                f"(last status={status_code}).",
                is_transient=True,
            )
        time.sleep(poll_interval)


def publish_instagram(
    media_url: str,
    media_type: str,
    caption: str,
    *,
    poll_interval: int = 10,
    max_wait_seconds: int = 300,
) -> str:
    """Publish an image or Reel to Instagram via Graph API. Returns permalink (or media ID)."""
    ig_user_id = require_env("IG_USER_ID")
    access_token = os.getenv("META_ACCESS_TOKEN", "").strip() or require_env(
        "FB_PAGE_ACCESS_TOKEN"
    )
    graph_base = f"https://graph.facebook.com/{get_graph_version()}"

    create_data: dict[str, str] = {
        "caption": caption,
        "access_token": access_token,
    }
    if media_type == "video":
        create_data["media_type"] = "REELS"
        create_data["video_url"] = media_url
        create_data["share_to_feed"] = "true"
    elif media_type == "image":
        create_data["image_url"] = media_url
    else:
        raise ValueError(f"Unsupported media_type for Instagram: {media_type}")

    logger.info("Creating Instagram %s container...", media_type)
    created = meta_request(
        "POST",
        f"{graph_base}/{ig_user_id}/media",
        data=create_data,
        timeout=60,
    )
    creation_id = created.get("id")
    if not creation_id:
        raise MetaAPIError(f"Instagram /media returned no creation id: {created}")

    _wait_for_container(
        graph_base,
        creation_id,
        access_token,
        poll_interval=poll_interval if media_type == "video" else 3,
        max_wait_seconds=max_wait_seconds if media_type == "video" else 60,
    )

    logger.info("Publishing Instagram container %s...", creation_id)
    published = meta_request(
        "POST",
        f"{graph_base}/{ig_user_id}/media_publish",
        data={
            "creation_id": creation_id,
            "access_token": access_token,
        },
        timeout=60,
    )
    media_id = published.get("id")
    if not media_id:
        raise MetaAPIError(f"Instagram /media_publish returned no id: {published}")

    permalink = ""
    try:
        info = meta_request(
            "GET",
            f"{graph_base}/{media_id}",
            params={"fields": "permalink", "access_token": access_token},
            timeout=30,
        )
        permalink = str(info.get("permalink", "")).strip()
    except Exception as exc:
        logger.warning("Could not fetch Instagram permalink for %s: %s", media_id, exc)

    return permalink or f"https://www.instagram.com/ (media_id={media_id})"


@dataclass(frozen=True)
class TokenExpiryStatus:
    source: str
    expires_at: Optional[datetime]
    days_remaining: Optional[int]
    should_warn: bool
    message: str


def check_meta_token_expiry(warn_days: int = 7) -> Optional[TokenExpiryStatus]:
    """Check Meta token expiry via /debug_token or META_TOKEN_EXPIRES_AT fallback."""
    token = (
        os.getenv("META_ACCESS_TOKEN", "").strip()
        or os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    )
    app_id = os.getenv("META_APP_ID", "").strip()
    app_secret = os.getenv("META_APP_SECRET", "").strip()

    if token and app_id and app_secret:
        try:
            graph_base = f"https://graph.facebook.com/{get_graph_version()}"
            payload = meta_request(
                "GET",
                f"{graph_base}/debug_token",
                params={
                    "input_token": token,
                    "access_token": f"{app_id}|{app_secret}",
                },
                timeout=30,
            )
            data = payload.get("data") or {}
            expires_ts = int(data.get("expires_at") or 0)
            if expires_ts == 0:
                return TokenExpiryStatus(
                    source="debug_token",
                    expires_at=None,
                    days_remaining=None,
                    should_warn=False,
                    message="Meta token does not expire (expires_at=0).",
                )
            expires_dt = datetime.fromtimestamp(expires_ts, tz=timezone.utc)
            days_left = (expires_dt - datetime.now(timezone.utc)).days
            should_warn = days_left <= warn_days
            msg = (
                f"Meta token expires on {expires_dt.strftime('%Y-%m-%d')} UTC "
                f"({days_left} days remaining)."
            )
            if should_warn:
                msg = f"WARNING: {msg} Refresh it now before posting stops!"
            return TokenExpiryStatus(
                source="debug_token",
                expires_at=expires_dt,
                days_remaining=days_left,
                should_warn=should_warn,
                message=msg,
            )
        except Exception as exc:
            logger.warning("Meta /debug_token check failed: %s", exc)

    manual_date = os.getenv("META_TOKEN_EXPIRES_AT", "").strip()
    if manual_date:
        try:
            expires_dt = datetime.strptime(manual_date, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
            days_left = (expires_dt - datetime.now(timezone.utc)).days
            should_warn = days_left <= warn_days
            msg = (
                f"Meta token (from META_TOKEN_EXPIRES_AT) expires on {manual_date} "
                f"({days_left} days remaining)."
            )
            if should_warn:
                msg = f"WARNING: {msg} Refresh it now before posting stops!"
            return TokenExpiryStatus(
                source="env",
                expires_at=expires_dt,
                days_remaining=days_left,
                should_warn=should_warn,
                message=msg,
            )
        except ValueError:
            logger.warning("Invalid META_TOKEN_EXPIRES_AT format '%s' (expected YYYY-MM-DD).", manual_date)

    return None
