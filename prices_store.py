from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

from log_sheet import build_sheets_service, get_sheet_id
from queue_store import format_ist, now_ist

logger = logging.getLogger(__name__)

PRICE_HEADERS = [
    "fish_en",
    "fish_ta",
    "price",
    "unit",
    "status",
    "special",
    "updated_at_ist",
]

DEFAULT_UNITS = ("/kg", "/500g", "/piece", "/pack")
DEFAULT_STATUSES = ("Available", "Sold Out", "Limited")

STARTER_FISH_LIST: list[tuple[str, str, str]] = [
    ("Vanjaram (Seer Fish)", "வஞ்சிரம்", "/kg"),
    ("Prawns (Eral)", "இறால்", "/kg"),
    ("Crab (Nandu)", "நண்டு", "/kg"),
    ("Squid (Kanavai)", "கணவாய்", "/kg"),
    ("Nethili (Anchovy)", "நெத்திலி", "/kg"),
    ("Maththi (Sardine)", "மத்தி", "/kg"),
    ("Sankara (Red Snapper)", "சங்கரா", "/kg"),
    ("Paarai (Trevally)", "பாறை", "/kg"),
]


def get_prices_tab_name() -> str:
    return os.getenv("GOOGLE_SHEET_PRICES_TAB", "prices").strip() or "prices"


@dataclass
class PriceItem:
    fish_en: str
    fish_ta: str = ""
    price: str = ""
    unit: str = "/kg"
    status: str = "Available"
    special: bool = False
    updated_at_ist: str = ""

    def to_row_values(self) -> list[str]:
        return [
            self.fish_en.strip(),
            self.fish_ta.strip(),
            str(self.price).strip(),
            self.unit.strip() or "/kg",
            self.status.strip() or "Available",
            "yes" if self.special else "no",
            self.updated_at_ist.strip(),
        ]

    @classmethod
    def from_row(cls, row: list[str]) -> "PriceItem":
        padded = row + [""] * (len(PRICE_HEADERS) - len(row))
        return cls(
            fish_en=padded[0].strip(),
            fish_ta=padded[1].strip(),
            price=padded[2].strip(),
            unit=padded[3].strip() or "/kg",
            status=padded[4].strip() or "Available",
            special=padded[5].strip().lower() in {"yes", "true", "1", "special"},
            updated_at_ist=padded[6].strip(),
        )

    @property
    def is_available_with_price(self) -> bool:
        return bool(self.fish_en and self.price and self.status != "Sold Out")


def ensure_prices_tab(service, sheet_id: str, tab_name: str) -> None:
    """Create the prices tab with header and starter fish names (blank prices) if missing."""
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

    header_range = f"{tab_name}!A1:G1"
    existing = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=header_range)
        .execute()
        .get("values", [])
    )
    if existing and existing[0]:
        return

    starter_rows = [PRICE_HEADERS] + [
        [en, ta, "", unit, "Available", "no", ""] for en, ta, unit in STARTER_FISH_LIST
    ]
    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A1:G{len(starter_rows)}",
        valueInputOption="RAW",
        body={"values": starter_rows},
    ).execute()


def load_prices() -> list[PriceItem]:
    """Load all rows from the Google Sheet 'prices' tab."""
    sheet_id = get_sheet_id()
    tab_name = get_prices_tab_name()
    service = build_sheets_service()
    ensure_prices_tab(service, sheet_id, tab_name)

    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=f"{tab_name}!A:G")
        .execute()
    )
    rows = result.get("values", [])
    return [
        PriceItem.from_row(row)
        for row in rows[1:]
        if row and str(row[0]).strip()
    ]


def save_prices(items: list[PriceItem]) -> str:
    """Replace the 'prices' tab rows with updated items and return the IST timestamp."""
    sheet_id = get_sheet_id()
    tab_name = get_prices_tab_name()
    service = build_sheets_service()
    ensure_prices_tab(service, sheet_id, tab_name)

    stamp = format_ist(now_ist())
    cleaned = [
        PriceItem(
            fish_en=item.fish_en,
            fish_ta=item.fish_ta,
            price=item.price,
            unit=item.unit,
            status=item.status,
            special=item.special,
            updated_at_ist=stamp,
        )
        for item in items
        if item.fish_en.strip()
    ]

    service.spreadsheets().values().clear(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A2:G1000",
    ).execute()

    if cleaned:
        service.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=f"{tab_name}!A2:G{len(cleaned) + 1}",
            valueInputOption="RAW",
            body={"values": [item.to_row_values() for item in cleaned]},
        ).execute()

    logger.info("Saved %d price row(s) to '%s' at %s IST.", len(cleaned), tab_name, stamp)
    return stamp


def items_from_editor_rows(rows: list[dict[str, Any]]) -> list[PriceItem]:
    items: list[PriceItem] = []
    for row in rows:
        name = str(row.get("Fish (English)", "") or "").strip()
        if not name:
            continue
        price_val = row.get("Price (₹)", "")
        price_str = "" if price_val is None else str(price_val).strip()
        if price_str.endswith(".0"):
            price_str = price_str[:-2]
        items.append(
            PriceItem(
                fish_en=name,
                fish_ta=str(row.get("Tamil Name", "") or "").strip(),
                price=price_str,
                unit=str(row.get("Unit", "/kg") or "/kg").strip(),
                status=str(row.get("Status", "Available") or "Available").strip(),
                special=bool(row.get("Special", False)),
            )
        )
    return items


def format_price_list_for_caption(items: list[PriceItem]) -> str:
    """Format available priced items for passing cleanly into Gemini captions."""
    lines: list[str] = []
    for item in items:
        if not item.is_available_with_price:
            continue
        label = f"{item.fish_en} ({item.fish_ta})" if item.fish_ta else item.fish_en
        star = " [SPECIAL]" if item.special else ""
        lines.append(f"- {label}: ₹{item.price}{item.unit}{star}")
    if not lines:
        return ""
    return "Today's exact price list (use ONLY these prices):\n" + "\n".join(lines)


def format_price_list_for_led_text(items: list[PriceItem], updated_at: str = "") -> str:
    """Plain-text price list ready for scrolling LED signboard apps or WhatsApp."""
    header = "BEE RICH FISH CORNER - TODAY'S FRESH PRICES"
    if updated_at:
        header += f" ({updated_at} IST)"
    lines = [header, ""]
    for item in items:
        if not item.fish_en:
            continue
        name = f"{item.fish_en} / {item.fish_ta}" if item.fish_ta else item.fish_en
        if item.status == "Sold Out":
            lines.append(f"{name}: SOLD OUT")
        elif item.price:
            tag = " *" if item.special else ""
            lines.append(f"{name}: Rs.{item.price}{item.unit}{tag}")
    lines.extend(
        [
            "",
            "Clean Cut | Packed | Free Home Delivery (Nagercoil)",
            "Order WhatsApp: 75581 04104 | 86808 78987 | 97873 05588",
        ]
    )
    return "\n".join(lines)
