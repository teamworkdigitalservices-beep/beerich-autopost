from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, TypeVar

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

T = TypeVar("T")

logger = logging.getLogger(__name__)


def env_bool(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def require_env(name: str) -> str:
    """Return a required environment variable or raise a clear error."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def today_ist_date(override: Optional[str] = None) -> str:
    """Return today's date in IST (Asia/Kolkata) as YYYY-MM-DD."""
    candidate = (override or os.getenv("TARGET_DATE", "")).strip()
    if candidate:
        datetime.strptime(candidate, "%Y-%m-%d")
        return candidate

    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
        except Exception:
            pass
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).strftime("%Y-%m-%d")


def sanitize_no_dashes(text: str) -> str:
    """Replace em dashes and en dashes with natural ASCII separators."""
    cleaned = re.sub(r"\s*[\u2014\u2013]\s*", ", ", text)
    cleaned = re.sub(r",\s*,+", ", ", cleaned)
    return cleaned.strip()


def load_google_service_account_info() -> dict:
    """Load service account JSON from GOOGLE_SERVICE_ACCOUNT_JSON or *_FILE."""
    raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_json:
        try:
            return json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON."
            ) from exc

    file_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    if file_path:
        path = Path(file_path)
        if not path.is_file():
            raise RuntimeError(
                f"GOOGLE_SERVICE_ACCOUNT_FILE does not exist: {file_path}"
            )
        return json.loads(path.read_text(encoding="utf-8"))

    raise RuntimeError(
        "Set either GOOGLE_SERVICE_ACCOUNT_JSON (for GitHub Actions) or "
        "GOOGLE_SERVICE_ACCOUNT_FILE (for local runs)."
    )


def retry_call(
    fn: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay: float = 2.0,
    backoff: float = 2.0,
    label: str = "operation",
    is_retryable: Optional[Callable[[Exception], bool]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Retry a callable with exponential backoff."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1")

    last_exc: Optional[Exception] = None
    delay = base_delay

    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            can_retry = attempt < attempts and (
                is_retryable(exc) if is_retryable is not None else True
            )
            if not can_retry:
                logger.error(
                    "%s failed on attempt %d/%d (no more retries): %s",
                    label,
                    attempt,
                    attempts,
                    exc,
                )
                raise
            logger.warning(
                "%s failed on attempt %d/%d: %s. Retrying in %.1fs...",
                label,
                attempt,
                attempts,
                exc,
                delay,
            )
            sleep_fn(delay)
            delay *= backoff

    assert last_exc is not None
    raise last_exc
