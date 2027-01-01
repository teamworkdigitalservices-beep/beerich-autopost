from __future__ import annotations

import logging
import os
import re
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
    "size_note",
    "status",
    "special",
    "updated_at_ist",
]

DEFAULT_UNITS = ("/kg", "/500g", "/piece", "/pack")
DEFAULT_STATUSES = ("Available", "Sold Out", "Limited")

STARTER_FISH_LIST: list[tuple[str, str, str]] = [
    ("Vanjaram (Seer Fish)", "நெய்மீன்", "/kg"),
    ("Prawns (Eral)", "கடல் இறால்", "/kg"),
    ("Crab (Nandu)", "நண்டு", "/kg"),
    ("Squid (Kanavai)", "கணவா", "/kg"),
    ("White Pomfret", "வெள்ளை வாவல்", "/kg"),
    ("Black Pomfret", "கருப்பு வாவல்", "/kg"),
    ("Sardine", "சாளை", "/kg"),
    ("Mackerel", "அயிலை", "/kg"),
]

# Matches lines like:
# *1️⃣தூண்டில் நெய்மீன் துண்டு-1KG-1880₹*
# 22. RED SNAPPER - 1KG - 380₹
_KEYCAP_DIGITS = re.compile(r"^[*\s]*[0-9\uFE0F\u20E3\.\)\-\s]+")
_PRICE_LINE_RE = re.compile(
    r"^(?P<name>.+?)\s*[-–—:]\s*(?P<unit>(?:1\s*KG|500\s*G(?:RM|M)?|1\s*PC|1\s*PIECE|1\s*PACK|KG))\s*[-–—:]\s*(?:₹|Rs\.?\s*)?(?P<price>\d+)\s*(?:₹|Rs\.?|/-)?\s*$",
    re.IGNORECASE,
)


def get_prices_tab_name() -> str:
    return os.getenv("GOOGLE_SHEET_PRICES_TAB", "prices").strip() or "prices"


def _has_tamil(text: str) -> bool:
    return any("\u0b80" <= ch <= "\u0bff" for ch in text)


@dataclass
class PriceItem:
    fish_en: str
    fish_ta: str = ""
    price: str = ""
    unit: str = "/kg"
    size_note: str = ""
    status: str = "Available"
    special: bool = False
    updated_at_ist: str = ""

    def to_row_values(self) -> list[str]:
        return [
            self.fish_en.strip(),
            self.fish_ta.strip(),
            str(self.price).strip(),
            self.unit.strip() or "/kg",
            self.size_note.strip(),
            self.status.strip() or "Available",
            "yes" if self.special else "no",
            self.updated_at_ist.strip(),
        ]

    @classmethod
    def from_row(cls, row: list[str]) -> "PriceItem":
        # Support both old 7-column layout and new 8-column layout (with size_note)
        if len(row) == 7 and row[4].strip() in DEFAULT_STATUSES:
            return cls(
                fish_en=row[0].strip(),
                fish_ta=row[1].strip(),
                price=row[2].strip(),
                unit=row[3].strip() or "/kg",
                size_note="",
                status=row[4].strip() or "Available",
                special=row[5].strip().lower() in {"yes", "true", "1", "special"},
                updated_at_ist=row[6].strip(),
            )
        padded = row + [""] * (len(PRICE_HEADERS) - len(row))
        return cls(
            fish_en=padded[0].strip(),
            fish_ta=padded[1].strip(),
            price=padded[2].strip(),
            unit=padded[3].strip() or "/kg",
            size_note=padded[4].strip(),
            status=padded[5].strip() or "Available",
            special=padded[6].strip().lower() in {"yes", "true", "1", "special"},
            updated_at_ist=padded[7].strip(),
        )

    @property
    def is_available_with_price(self) -> bool:
        return bool(self.fish_en and self.price and self.status != "Sold Out")


def parse_whatsapp_price_list(raw_text: str) -> list[PriceItem]:
    """Parse Bee Rich's morning WhatsApp price list into structured PriceItem rows."""
    items: list[PriceItem] = []
    for raw_line in raw_text.splitlines():
        clean = raw_line.replace("*", "").strip()
        if not clean:
            continue
        # Size / count note on the line immediately after an item, e.g. "(size 17kg)"
        if clean.startswith("(") and clean.endswith(")") and items:
            note = clean[1:-1].strip()
            items[-1].size_note = (
                f"{items[-1].size_note}; {note}".strip("; ")
                if items[-1].size_note
                else note
            )
            continue

        stripped = _KEYCAP_DIGITS.sub("", clean).strip()
        match = _PRICE_LINE_RE.match(stripped)
        if not match:
            continue

        name = match.group("name").strip()
        unit_raw = match.group("unit").strip().upper().replace(" ", "")
        if "500" in unit_raw:
            unit = "/500g"
        elif "PC" in unit_raw or "PIECE" in unit_raw:
            unit = "/piece"
        elif "PACK" in unit_raw:
            unit = "/pack"
        else:
            unit = "/kg"
        price = match.group("price").strip()

        if _has_tamil(name):
            items.append(PriceItem(fish_en=name, fish_ta=name, price=price, unit=unit))
        else:
            items.append(PriceItem(fish_en=name, fish_ta="", price=price, unit=unit))
    return items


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

    header_range = f"{tab_name}!A1:H1"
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
        [en, ta, "", unit, "", "Available", "no", ""] for en, ta, unit in STARTER_FISH_LIST
    ]
    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A1:H{len(starter_rows)}",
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
        .get(spreadsheetId=sheet_id, range=f"{tab_name}!A:H")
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
            size_note=item.size_note,
            status=item.status,
            special=item.special,
            updated_at_ist=stamp,
        )
        for item in items
        if item.fish_en.strip()
    ]

    # Always refresh header row so upgrades from 7 -> 8 cols stay aligned
    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A1:H1",
        valueInputOption="RAW",
        body={"values": [PRICE_HEADERS]},
    ).execute()

    service.spreadsheets().values().clear(
        spreadsheetId=sheet_id,
        range=f"{tab_name}!A2:H1000",
    ).execute()

    if cleaned:
        service.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=f"{tab_name}!A2:H{len(cleaned) + 1}",
            valueInputOption="RAW",
            body={"values": [item.to_row_values() for item in cleaned]},
        ).execute()

    logger.info("Saved %d price row(s) to '%s' at %s IST.", len(cleaned), tab_name, stamp)
    return stamp


def items_from_editor_rows(rows: list[dict[str, Any]]) -> list[PriceItem]:
    items: list[PriceItem] = []
    for row in rows:
        name = str(row.get("Fish / Variety", "") or row.get("Fish (English)", "") or "").strip()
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
                size_note=str(row.get("Size / Note", "") or "").strip(),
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
        label = (
            f"{item.fish_en} ({item.fish_ta})"
            if item.fish_ta and item.fish_ta != item.fish_en
            else item.fish_en
        )
        size = f" ({item.size_note})" if item.size_note else ""
        star = " [SPECIAL]" if item.special else ""
        lines.append(f"- {label}: ₹{item.price}{item.unit}{size}{star}")
    if not lines:
        return ""
    return "Today's exact price list (use ONLY these prices):\n" + "\n".join(lines)


def format_price_list_for_led_text(items: list[PriceItem], updated_at: str = "") -> str:
    """Formatted WhatsApp / LED price list matching Bee Rich's real shop style."""
    date_part = updated_at.split(" ")[0] if updated_at else now_ist().strftime("%d-%m-%Y")
    if "-" in date_part and len(date_part.split("-")[0]) == 4:
        y, m, d = date_part.split("-")
        date_part = f"{d}-{m}-{y}"

    lines = [
        f"இன்று {date_part} BEE RICH FISH 🐟Corner-யின் விலைப்பட்டியல் விவரம், டெரிக் அருகில், ஈடன் ஹால் எதிரில்",
        "",
        "*FOR ORDERS PLEASE CALL*",
        "📲 *7558 104 104* | *86 80 87 89 87* | *97 87 30 55 88*",
        "🪙 *81245 20614* *GPAY*",
        "",
    ]

    num = 1
    for item in items:
        if not item.fish_en:
            continue
        display_name = (
            f"{item.fish_ta}"
            if item.fish_ta and item.fish_ta != item.fish_en
            else item.fish_en
        )
        unit_label = "1KG" if item.unit == "/kg" else item.unit.lstrip("/").upper()
        if item.status == "Sold Out":
            lines.append(f"*{num}. {display_name} - SOLD OUT*")
        elif item.price:
            star = " ⭐" if item.special else ""
            lines.append(f"*{num}. {display_name}-{unit_label}-{item.price}₹*{star}")
            if item.size_note:
                lines.append(f"({item.size_note})")
        else:
            continue
        num += 1

    lines.extend(
        [
            "",
            "*Door Delivery Available*",
            "*Upto 3Kms Surroundings Free Door Delivery*",
            "*WhatsApp Order:* https://wa.me/917558104104",
            "*Website:* https://beerich.in/",
            "",
            "*For Customer FEEDBACK/SUGGESTIONS/GRIEVANCES:* 7558 104 104",
            "*வாடிக்கையாளர்களின் சேவையை மேம்படுத்த மேலே உள்ள எண்ணில் தொடர்பு கொள்ளவும்*",
        ]
    )
    return "\n".join(lines)
