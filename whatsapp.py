from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from googleapiclient.errors import HttpError

from instagram import MetaAPIError, get_graph_version, meta_request
from log_sheet import build_sheets_service, get_sheet_id
from retry_utils import env_bool, require_env, retry_call

logger = logging.getLogger(__name__)

# Non-retryable WhatsApp Cloud API / template / recipient errors
NON_RETRYABLE_WA_CODES = {
    10,
    100,
    190,
    200,
    131009,
    131026,
    131030,
    131051,
    132000,
    132001,
    132005,
    132007,
    132012,
    132015,
    132016,
    132018,
}
RETRYABLE_WA_CODES = {1, 2, 4, 80007, 130429, 131048, 131056}
TRUTHY_OPT_IN = {"yes", "y", "true", "1", "opted_in", "opted in", "optin", "active"}


@dataclass(frozen=True)
class Customer:
    phone: str
    name: str = ""


@dataclass
class BroadcastResult:
    total: int
    sent: int = 0
    failed: int = 0
    message_ids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.total == 0:
            return "skipped_no_customers"
        if self.failed == 0:
            return "success"
        if self.sent > 0:
            return "partial"
        return "failed"


def is_whatsapp_enabled() -> bool:
    """WhatsApp broadcasts stay off until the Meta MARKETING template is approved."""
    return env_bool("WHATSAPP_ENABLED", default=False)


def get_customers_tab_name() -> str:
    return os.getenv("GOOGLE_SHEET_CUSTOMERS_TAB", "customers").strip() or "customers"


def normalize_phone(raw: str, default_country_code: str = "91") -> Optional[str]:
    """Normalize a customer phone number to digits-only international format (no '+')."""
    digits = re.sub(r"\D+", "", str(raw or ""))
    if not digits:
        return None
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and default_country_code:
        digits = f"{default_country_code}{digits}"
    if not (8 <= len(digits) <= 15):
        return None
    return digits


def sanitize_whatsapp_param(text: str, max_len: int = 1000) -> str:
    """Meta template text params reject newlines, tabs, and >4 consecutive spaces."""
    single_line = re.sub(r"[\r\n\t]+", " | ", str(text or ""))
    single_line = re.sub(r" {2,}", " ", single_line)
    single_line = re.sub(r"(?:\s*\|\s*)+", " | ", single_line).strip(" |")
    if len(single_line) > max_len:
        single_line = single_line[:max_len].rstrip()
    return single_line


def is_retryable_whatsapp_error(exc: Exception) -> bool:
    if isinstance(exc, MetaAPIError):
        if exc.error_code in NON_RETRYABLE_WA_CODES:
            return False
        if exc.is_transient or exc.error_code in RETRYABLE_WA_CODES:
            return True
        if exc.status_code is not None and (exc.status_code == 429 or exc.status_code >= 500):
            return True
        return False
    return isinstance(exc, (OSError, TimeoutError, ConnectionError, HttpError))


def parse_opted_in_customers(
    rows: list[list[str]],
    *,
    default_country_code: str = "91",
) -> list[Customer]:
    """Parse Google Sheet 'customers' rows, keeping only explicitly opted-in numbers."""
    if not rows:
        return []

    header = [str(cell).strip().lower() for cell in rows[0]]
    phone_idx = next((i for i, h in enumerate(header) if h in {"phone", "mobile", "whatsapp", "number"}), None)
    name_idx = next((i for i, h in enumerate(header) if h in {"name", "customer", "customer_name"}), None)
    opt_idx = next((i for i, h in enumerate(header) if h in {"opted_in", "opt_in", "consent", "status"}), None)

    if phone_idx is None:
        raise ValueError(
            "Google Sheet 'customers' tab must have a header column named "
            "'phone' (or 'whatsapp'/'mobile'/'number')."
        )
    if opt_idx is None:
        raise ValueError(
            "Google Sheet 'customers' tab must have an 'opted_in' column "
            "(values: yes/true/1) to ensure only consented customers receive messages."
        )

    customers: list[Customer] = []
    seen: set[str] = set()

    for row_num, row in enumerate(rows[1:], start=2):
        raw_phone = row[phone_idx].strip() if phone_idx < len(row) else ""
        raw_opt = row[opt_idx].strip().lower() if opt_idx < len(row) else ""
        raw_name = row[name_idx].strip() if name_idx is not None and name_idx < len(row) else ""

        if raw_opt not in TRUTHY_OPT_IN:
            continue
        phone = normalize_phone(raw_phone, default_country_code=default_country_code)
        if not phone:
            logger.warning("Skipping invalid phone number in customers row %d: %r", row_num, raw_phone)
            continue
        if phone in seen:
            continue
        seen.add(phone)
        customers.append(Customer(phone=phone, name=raw_name))

    return customers


def load_opted_in_customers() -> list[Customer]:
    """Read opted-in customers from the Google Sheet 'customers' tab."""
    sheet_id = get_sheet_id()
    tab_name = get_customers_tab_name()
    default_cc = os.getenv("WHATSAPP_DEFAULT_COUNTRY_CODE", "91").strip() or "91"
    service = build_sheets_service()
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=f"{tab_name}!A:Z")
        .execute()
    )
    rows = result.get("values", [])
    customers = parse_opted_in_customers(rows, default_country_code=default_cc)
    logger.info("Loaded %d opted-in customer(s) from '%s' tab.", len(customers), tab_name)
    return customers


def build_template_payload(
    *,
    to_phone: str,
    template_name: str,
    language_code: str,
    caption: str,
    media_url: str = "",
    media_type: str = "",
    include_media_header: bool = True,
) -> dict:
    """Build the WhatsApp Cloud API JSON payload for a template broadcast message."""
    components: list[dict] = []

    if include_media_header and media_url:
        if media_type == "video":
            components.append(
                {
                    "type": "header",
                    "parameters": [{"type": "video", "video": {"link": media_url}}],
                }
            )
        elif media_type == "image":
            components.append(
                {
                    "type": "header",
                    "parameters": [{"type": "image", "image": {"link": media_url}}],
                }
            )

    body_text = sanitize_whatsapp_param(caption)
    components.append(
        {
            "type": "body",
            "parameters": [{"type": "text", "text": body_text}],
        }
    )

    return {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language_code},
            "components": components,
        },
    }


def send_whatsapp_template_message(
    *,
    phone_number_id: str,
    access_token: str,
    payload: dict,
) -> str:
    """Send one template message via WhatsApp Cloud API. Returns the WhatsApp message ID."""
    import requests

    version = get_graph_version()
    url = f"https://graph.facebook.com/{version}/{phone_number_id}/messages"
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=30,
    )
    try:
        body = resp.json()
    except ValueError:
        body = {}

    if resp.status_code >= 400 or "error" in body:
        err = body.get("error") or {}
        code = err.get("code")
        subcode = err.get("error_subcode")
        is_transient = bool(err.get("is_transient", False))
        msg = err.get("message") or resp.text[:300] or f"HTTP {resp.status_code}"
        raise MetaAPIError(
            f"WhatsApp API error (HTTP {resp.status_code}, code={code}, subcode={subcode}): {msg}",
            status_code=resp.status_code,
            error_code=code if isinstance(code, int) else None,
            is_transient=is_transient,
        )

    messages = body.get("messages") or []
    return str(messages[0].get("id", "")) if messages else ""


def broadcast_whatsapp(
    media_url: str,
    media_type: str,
    caption: str,
    *,
    customers: Optional[list[Customer]] = None,
    send_fn: Optional[Callable[[dict], str]] = None,
) -> BroadcastResult:
    """Broadcast today's approved template message to all opted-in customers."""
    phone_number_id = require_env("WHATSAPP_PHONE_NUMBER_ID")
    access_token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip() or require_env(
        "META_ACCESS_TOKEN"
    )
    media_specific_var = f"WHATSAPP_{media_type.upper()}_TEMPLATE_NAME" if media_type else ""
    template_name = (
        os.getenv(media_specific_var, "").strip() if media_specific_var else ""
    ) or require_env("WHATSAPP_TEMPLATE_NAME")
    language_code = os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "ta").strip() or "ta"
    include_header = env_bool("WHATSAPP_INCLUDE_MEDIA_HEADER", default=True)

    recipients = customers if customers is not None else load_opted_in_customers()
    result = BroadcastResult(total=len(recipients))
    if not recipients:
        logger.warning("No opted-in WhatsApp customers found; skipping broadcast.")
        return result

    sender = send_fn or (
        lambda payload: send_whatsapp_template_message(
            phone_number_id=phone_number_id,
            access_token=access_token,
            payload=payload,
        )
    )

    for customer in recipients:
        payload = build_template_payload(
            to_phone=customer.phone,
            template_name=template_name,
            language_code=language_code,
            caption=caption,
            media_url=media_url,
            media_type=media_type,
            include_media_header=include_header,
        )
        try:
            msg_id = retry_call(
                lambda p=payload: sender(p),
                attempts=3,
                base_delay=2.0,
                backoff=2.0,
                label=f"whatsapp:{customer.phone[-4:]}",
                is_retryable=is_retryable_whatsapp_error,
            )
            result.sent += 1
            if msg_id:
                result.message_ids.append(msg_id)
        except Exception as exc:
            result.failed += 1
            result.errors.append(f"{customer.phone}: {exc}")
            logger.error("WhatsApp send failed for %s: %s", customer.phone, exc)

    logger.info(
        "WhatsApp broadcast finished: sent=%d/%d, failed=%d",
        result.sent,
        result.total,
        result.failed,
    )
    return result
