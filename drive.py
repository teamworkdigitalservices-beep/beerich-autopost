from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

from retry_utils import load_google_service_account_info, require_env

logger = logging.getLogger(__name__)

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm"}
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS


@dataclass(frozen=True)
class DriveFile:
    file_id: str
    name: str
    mime_type: str
    size: int = 0

    @property
    def extension(self) -> str:
        return Path(self.name).suffix.lower()

    @property
    def media_type(self) -> str:
        if self.extension in VIDEO_EXTS or self.mime_type.startswith("video/"):
            return "video"
        if self.extension in IMAGE_EXTS or self.mime_type.startswith("image/"):
            return "image"
        raise ValueError(f"Unsupported media file type: {self.name} ({self.mime_type})")


@dataclass(frozen=True)
class DailyDriveAssets:
    media_file: DriveFile
    note_file: Optional[DriveFile] = None


def build_drive_service():
    """Build an authenticated Google Drive v3 client using the service account."""
    info = load_google_service_account_info()
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=DRIVE_SCOPES
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def get_drive_folder_id() -> str:
    return require_env("DRIVE_FOLDER_ID")


def list_folder_files(service, folder_id: str) -> list[dict]:
    """List all non-trashed items directly inside folder_id."""
    items: list[dict] = []
    page_token: Optional[str] = None
    query = f"'{folder_id}' in parents and trashed = false"

    while True:
        response = (
            service.files()
            .list(
                q=query,
                fields="nextPageToken, files(id, name, mimeType, size, modifiedTime)",
                pageSize=100,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        items.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return items


def select_today_assets(files: list[dict], target_date: str) -> Optional[DailyDriveAssets]:
    """Find YYYY-MM-DD.<media_ext> and optional YYYY-MM-DD.txt from a Drive listing."""
    media_matches: list[DriveFile] = []
    note_matches: list[DriveFile] = []

    for item in files:
        if item.get("mimeType") == FOLDER_MIME:
            continue
        name = item.get("name", "")
        path = Path(name)
        stem = path.stem.strip()
        ext = path.suffix.lower()
        if stem != target_date:
            continue

        entry = DriveFile(
            file_id=item["id"],
            name=name,
            mime_type=item.get("mimeType", ""),
            size=int(item.get("size", 0) or 0),
        )
        if ext in MEDIA_EXTS:
            media_matches.append(entry)
        elif ext == ".txt":
            note_matches.append(entry)

    if not media_matches:
        return None

    media_matches.sort(key=lambda f: f.name.lower())
    if len(media_matches) > 1:
        logger.warning(
            "Multiple media files found for %s: %s. Using %s.",
            target_date,
            [m.name for m in media_matches],
            media_matches[0].name,
        )

    note_file = sorted(note_matches, key=lambda f: f.name.lower())[0] if note_matches else None
    return DailyDriveAssets(media_file=media_matches[0], note_file=note_file)


def find_today_assets(service, folder_id: str, target_date: str) -> Optional[DailyDriveAssets]:
    files = list_folder_files(service, folder_id)
    return select_today_assets(files, target_date)


def download_file(service, file_id: str, destination: Path) -> Path:
    """Download a Google Drive file to destination."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    with io.FileIO(destination, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return destination


def get_or_create_posted_folder(
    service, parent_folder_id: str, folder_name: str = "posted"
) -> str:
    """Return the ID of the 'posted' subfolder, creating it if missing."""
    query = (
        f"'{parent_folder_id}' in parents and "
        f"name = '{folder_name}' and "
        f"mimeType = '{FOLDER_MIME}' and "
        "trashed = false"
    )
    response = (
        service.files()
        .list(
            q=query,
            fields="files(id, name)",
            pageSize=10,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    existing = response.get("files", [])
    if existing:
        return existing[0]["id"]

    metadata = {
        "name": folder_name,
        "mimeType": FOLDER_MIME,
        "parents": [parent_folder_id],
    }
    created = (
        service.files()
        .create(body=metadata, fields="id", supportsAllDrives=True)
        .execute()
    )
    logger.info("Created Drive subfolder '%s' (%s).", folder_name, created["id"])
    return created["id"]


def move_file_to_folder(
    service, file_id: str, source_folder_id: str, dest_folder_id: str
) -> None:
    """Move a file from source_folder_id into dest_folder_id."""
    service.files().update(
        fileId=file_id,
        addParents=dest_folder_id,
        removeParents=source_folder_id,
        fields="id, parents",
        supportsAllDrives=True,
    ).execute()


def upload_file_to_folder(
    service,
    local_path: Path,
    folder_id: str,
    *,
    filename: Optional[str] = None,
    mime_type: str = "application/octet-stream",
) -> str:
    """Upload a local file into a Google Drive folder and return its file ID."""
    metadata = {
        "name": filename or local_path.name,
        "parents": [folder_id],
    }
    media = MediaFileUpload(str(local_path), mimetype=mime_type, resumable=True)
    created = (
        service.files()
        .create(
            body=metadata,
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    file_id = str(created.get("id", ""))
    if not file_id:
        raise RuntimeError(f"Google Drive upload returned no file id for {local_path.name}")
    logger.info("Uploaded %s to Drive folder %s (id=%s).", metadata["name"], folder_id, file_id)
    return file_id


def archive_assets_to_posted(
    service, source_folder_id: str, assets: DailyDriveAssets
) -> str:
    """Move today's media file (and note file, if present) to posted/."""
    posted_folder_id = get_or_create_posted_folder(service, source_folder_id)
    move_file_to_folder(
        service, assets.media_file.file_id, source_folder_id, posted_folder_id
    )
    logger.info("Moved %s to posted/.", assets.media_file.name)
    if assets.note_file is not None:
        move_file_to_folder(
            service, assets.note_file.file_id, source_folder_id, posted_folder_id
        )
        logger.info("Moved %s to posted/.", assets.note_file.name)
    return posted_folder_id
