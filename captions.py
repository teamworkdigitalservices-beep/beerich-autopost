from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from google import genai
from google.genai import types

from media import guess_mime_type
from retry_utils import env_bool, require_env, sanitize_no_dashes

logger = logging.getLogger(__name__)

DEFAULT_PROMPT_PATH = Path(__file__).parent / "prompts" / "caption_prompt.txt"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"

HASHTAG_RE = re.compile(r"#[^\s#]+")

CAPTION_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "youtube": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING"},
                "description": {"type": "STRING"},
                "tags": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                },
            },
            "required": ["title", "description", "tags"],
        },
        "instagram": {"type": "STRING"},
        "facebook": {"type": "STRING"},
        "whatsapp": {"type": "STRING"},
    },
    "required": ["youtube", "instagram", "facebook", "whatsapp"],
}


def load_prompt_template(prompt_path: Path = DEFAULT_PROMPT_PATH) -> str:
    if not prompt_path.is_file():
        raise FileNotFoundError(f"Caption prompt file not found: {prompt_path}")
    return prompt_path.read_text(encoding="utf-8").strip()


def _truncate_clean(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    cut = text[:max_len].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,|")
    return cut[:max_len].strip()


def _trim_excess_hashtags(text: str, max_hashtags: int) -> tuple[str, int]:
    """Keep at most max_hashtags hashtags; return (updated_text, original_count)."""
    matches = list(HASHTAG_RE.finditer(text))
    count = len(matches)
    if count <= max_hashtags:
        return text, count

    kept_parts: list[str] = []
    last_idx = 0
    for idx, match in enumerate(matches):
        kept_parts.append(text[last_idx : match.start()])
        if idx < max_hashtags:
            kept_parts.append(match.group(0))
        last_idx = match.end()
    kept_parts.append(text[last_idx:])
    cleaned = re.sub(r"[ \t]{2,}", " ", "".join(kept_parts))
    cleaned = re.sub(r" *\n *", "\n", cleaned).strip()
    return cleaned, count


def _clean_tags(tags: list[Any], max_total_chars: int = 480) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    total = 0
    for raw in tags:
        tag = sanitize_no_dashes(str(raw)).strip(" #,")
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        added = len(tag) + (1 if cleaned else 0)
        if total + added > max_total_chars:
            break
        seen.add(key)
        cleaned.append(tag)
        total += added
    return cleaned


def validate_and_normalize_captions(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Sanitize Gemini JSON output and report soft validation warnings."""
    warnings: list[str] = []

    if not isinstance(raw, dict):
        raise ValueError("Gemini output must be a JSON object.")

    yt_raw = raw.get("youtube")
    if not isinstance(yt_raw, dict):
        raise ValueError("Gemini output missing 'youtube' object.")

    yt_title = sanitize_no_dashes(str(yt_raw.get("title", "")))
    yt_desc = sanitize_no_dashes(str(yt_raw.get("description", "")))
    yt_tags_raw = yt_raw.get("tags", [])
    if not isinstance(yt_tags_raw, list):
        raise ValueError("Gemini output 'youtube.tags' must be a list.")
    yt_tags = _clean_tags(yt_tags_raw)

    ig_caption = sanitize_no_dashes(str(raw.get("instagram", "")))
    fb_caption = sanitize_no_dashes(str(raw.get("facebook", "")))
    wa_caption = sanitize_no_dashes(str(raw.get("whatsapp", "")))

    if not yt_title:
        raise ValueError("Gemini returned an empty YouTube title.")
    if not ig_caption:
        raise ValueError("Gemini returned an empty Instagram caption.")
    if not fb_caption:
        raise ValueError("Gemini returned an empty Facebook caption.")
    if not wa_caption:
        raise ValueError("Gemini returned an empty WhatsApp caption.")

    if len(yt_title) > 70:
        warnings.append(f"YouTube title exceeded 70 chars ({len(yt_title)}); trimmed.")
        yt_title = _truncate_clean(yt_title, 70)

    if "#shorts" not in yt_title.lower() and "#shorts" not in yt_desc.lower():
        warnings.append("YouTube caption was missing #Shorts; appended to description.")
        yt_desc = f"{yt_desc}\n\n#Shorts".strip()

    if len(yt_tags) < 4:
        warnings.append(f"YouTube tags count is low ({len(yt_tags)}).")

    ig_caption, ig_tag_count = _trim_excess_hashtags(ig_caption, max_hashtags=5)
    if ig_tag_count > 5:
        warnings.append(
            f"Instagram had {ig_tag_count} hashtags; trimmed to max 5."
        )
    elif ig_tag_count != 5:
        warnings.append(
            f"Instagram had {ig_tag_count} hashtags (spec requests exactly 5)."
        )

    if len(ig_caption) > 2200:
        warnings.append(f"Instagram caption exceeded 2200 chars ({len(ig_caption)}); trimmed.")
        ig_caption = _truncate_clean(ig_caption, 2200)

    ig_first_line = ig_caption.splitlines()[0].strip() if ig_caption else ""
    if len(ig_first_line) > 125:
        warnings.append(
            f"Instagram first line is {len(ig_first_line)} chars (target < 125)."
        )

    wa_caption, wa_tag_count = _trim_excess_hashtags(wa_caption, max_hashtags=0)
    if wa_tag_count > 0:
        warnings.append(
            f"WhatsApp caption contained {wa_tag_count} hashtag(s); removed (no hashtags allowed)."
        )

    normalized = {
        "youtube": {
            "title": yt_title,
            "description": yt_desc,
            "tags": yt_tags,
        },
        "instagram": ig_caption,
        "facebook": fb_caption,
        "whatsapp": wa_caption,
    }
    return normalized, warnings


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def _wait_for_gemini_file(
    client: Any,
    uploaded_file: Any,
    *,
    poll_interval: float = 3.0,
    max_wait_seconds: float = 180.0,
) -> Any:
    """Poll Gemini Files API until the uploaded video reaches ACTIVE state."""
    deadline = time.monotonic() + max_wait_seconds
    current = uploaded_file

    while True:
        state_obj = getattr(current, "state", None)
        state_name = str(getattr(state_obj, "name", state_obj) or "").upper()
        if state_name == "ACTIVE":
            return current
        if state_name == "FAILED":
            raise RuntimeError(f"Gemini video file processing failed: {current.name}")
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Gemini video file {current.name} stayed in state={state_name} "
                f"after {max_wait_seconds:.0f}s."
            )
        logger.info("Waiting for Gemini video processing (state=%s)...", state_name or "UNKNOWN")
        time.sleep(poll_interval)
        current = client.files.get(name=current.name)


def generate_captions(
    media_path: Path,
    *,
    target_date: str,
    media_type: str,
    note_text: str = "",
    prompt_path: Path = DEFAULT_PROMPT_PATH,
    fallback_image_path: Optional[Path] = None,
) -> tuple[dict[str, Any], list[str]]:
    """Generate structured captions for YouTube, Instagram, Facebook, and WhatsApp via Gemini.

    For videos, uploads the full video (with audio) via the Gemini Files API when
    GEMINI_SEND_FULL_VIDEO=true (default), so Gemini hears spoken Tamil fish names
    and offers even when there are no on-screen captions or .txt note.
    """
    api_key = require_env("GEMINI_API_KEY")
    model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    prompt_template = load_prompt_template(prompt_path)
    send_full_video = env_bool("GEMINI_SEND_FULL_VIDEO", default=True)

    note_block = note_text.strip() or (
        "None provided. Rely on the attached video audio (Tamil voice) and visuals. "
        "Do NOT invent prices, weights, discounts, offers, or unmentioned fish names."
    )
    user_context = (
        f"{prompt_template}\n\n"
        f"## Today's Post Context\n"
        f"- Date: {target_date}\n"
        f"- Media type: {media_type}\n"
        f"- Note file: {note_block}\n"
    )

    client = genai.Client(api_key=api_key)
    uploaded_file = None
    try:
        if media_type == "video" and send_full_video:
            logger.info("Uploading video (%s) to Gemini Files API (with audio)...", media_path.name)
            uploaded_file = client.files.upload(file=str(media_path))
            uploaded_file = _wait_for_gemini_file(client, uploaded_file)
            media_part: Any = uploaded_file
        else:
            img_path = fallback_image_path or media_path
            mime_type = guess_mime_type(img_path)
            media_part = types.Part.from_bytes(data=img_path.read_bytes(), mime_type=mime_type)

        response = client.models.generate_content(
            model=model,
            contents=[user_context, media_part],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CAPTION_RESPONSE_SCHEMA,
                temperature=0.6,
            ),
        )
    finally:
        if uploaded_file is not None:
            try:
                client.files.delete(name=uploaded_file.name)
                logger.info("Cleaned up temporary Gemini file %s.", uploaded_file.name)
            except Exception as exc:
                logger.warning("Could not delete temporary Gemini file %s: %s", uploaded_file.name, exc)

    raw_text = (response.text or "").strip()
    if not raw_text:
        raise RuntimeError("Gemini returned an empty response.")

    parsed = _extract_json_object(raw_text)
    normalized, warnings = validate_and_normalize_captions(parsed)
    for warning in warnings:
        logger.warning("Caption validation: %s", warning)
    return normalized, warnings
