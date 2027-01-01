from __future__ import annotations

import json
import logging
import mimetypes
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cloudinary
import cloudinary.uploader

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VideoMetadata:
    duration_seconds: Optional[float]
    width: Optional[int]
    height: Optional[int]

    @property
    def is_vertical_or_square(self) -> Optional[bool]:
        if not self.width or not self.height:
            return None
        return self.height >= self.width


def configure_cloudinary() -> None:
    """Configure Cloudinary from CLOUDINARY_URL or explicit keys."""
    if os.getenv("CLOUDINARY_URL", "").strip():
        cloudinary.config(cloudinary_url=os.getenv("CLOUDINARY_URL").strip(), secure=True)
        return

    cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
    api_key = os.getenv("CLOUDINARY_API_KEY", "").strip()
    api_secret = os.getenv("CLOUDINARY_API_SECRET", "").strip()
    if not (cloud_name and api_key and api_secret):
        raise RuntimeError(
            "Missing Cloudinary credentials. Set CLOUDINARY_URL or all of "
            "CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET."
        )
    cloudinary.config(
        cloud_name=cloud_name,
        api_key=api_key,
        api_secret=api_secret,
        secure=True,
    )


def upload_to_cloudinary(
    file_path: Path,
    media_type: str,
    *,
    folder: str = "beerich-autopost",
) -> str:
    """Upload image or video to Cloudinary and return a public HTTPS URL."""
    configure_cloudinary()
    resource_type = "video" if media_type == "video" else "image"
    result = cloudinary.uploader.upload(
        str(file_path),
        resource_type=resource_type,
        folder=folder,
        use_filename=True,
        unique_filename=True,
        overwrite=False,
    )
    url = result.get("secure_url")
    if not url:
        raise RuntimeError(f"Cloudinary upload returned no secure_url: {result}")
    logger.info("Uploaded %s to Cloudinary: %s", file_path.name, url)
    return url


def probe_video(video_path: Path) -> VideoMetadata:
    """Inspect duration and dimensions via ffprobe if available."""
    if shutil.which("ffprobe") is None:
        logger.warning("ffprobe not found; skipping video duration/aspect check.")
        return VideoMetadata(duration_seconds=None, width=None, height=None)

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,duration:format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    try:
        proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
        payload = json.loads(proc.stdout)
    except Exception as exc:
        logger.warning("ffprobe failed for %s: %s", video_path.name, exc)
        return VideoMetadata(duration_seconds=None, width=None, height=None)

    streams = payload.get("streams") or []
    stream = streams[0] if streams else {}
    fmt = payload.get("format") or {}

    duration_raw = stream.get("duration") or fmt.get("duration")
    duration = float(duration_raw) if duration_raw is not None else None
    width = int(stream["width"]) if stream.get("width") is not None else None
    height = int(stream["height"]) if stream.get("height") is not None else None
    return VideoMetadata(duration_seconds=duration, width=width, height=height)


def extract_video_frame(
    video_path: Path,
    output_path: Path,
    *,
    fallback_time_seconds: float = 1.5,
) -> Path:
    """Extract a single JPEG keyframe from a video using ffmpeg."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "ffmpeg is required to extract a frame from video files for Gemini."
        )

    meta = probe_video(video_path)
    if meta.duration_seconds and meta.duration_seconds > 0:
        seek_time = min(max(meta.duration_seconds * 0.25, 0.2), 5.0)
        if meta.duration_seconds < 0.5:
            seek_time = 0.0
    else:
        seek_time = fallback_time_seconds

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{seek_time:.2f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(output_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not output_path.is_file():
        # Retry from frame 0 in case seeking landed past the end of a short clip
        retry_cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(output_path),
        ]
        retry_proc = subprocess.run(retry_cmd, capture_output=True, text=True)
        if retry_proc.returncode != 0 or not output_path.is_file():
            raise RuntimeError(
                f"ffmpeg failed to extract a frame from {video_path.name}: "
                f"{retry_proc.stderr.strip()}"
            )

    logger.info("Extracted keyframe from %s at %.2fs -> %s", video_path.name, seek_time, output_path.name)
    return output_path


def guess_mime_type(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "image/jpeg"
