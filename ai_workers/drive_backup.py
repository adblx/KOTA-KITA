"""Google Drive upload using OAuth refresh token + REST; optional and disabled by default."""
from __future__ import annotations
import json
import mimetypes
from pathlib import Path
import requests
from . import config

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"

def _access_token() -> str:
    missing = [
        name for name, value in (
            ("GOOGLE_OAUTH_CLIENT_ID", config.GOOGLE_OAUTH_CLIENT_ID),
            ("GOOGLE_OAUTH_CLIENT_SECRET", config.GOOGLE_OAUTH_CLIENT_SECRET),
            ("GOOGLE_OAUTH_REFRESH_TOKEN", config.GOOGLE_OAUTH_REFRESH_TOKEN),
        ) if not value
    ]
    if missing:
        raise RuntimeError("Missing Google Drive OAuth settings: " + ", ".join(missing))
    response = requests.post(TOKEN_URL, data={
        "client_id": config.GOOGLE_OAUTH_CLIENT_ID,
        "client_secret": config.GOOGLE_OAUTH_CLIENT_SECRET,
        "refresh_token": config.GOOGLE_OAUTH_REFRESH_TOKEN,
        "grant_type": "refresh_token",
    }, timeout=20)
    response.raise_for_status()
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("Google OAuth response did not contain access_token")
    return token

def upload_file(path: str, folder_id: str | None = None) -> dict:
    """Upload an encrypted backup without loading the complete file into RAM."""
    if not config.DRIVE_ENABLED:
        return {"uploaded": False, "reason": "Google Drive backup disabled"}
    file_path = Path(path)
    if file_path.is_symlink() or not file_path.is_file():
        raise FileNotFoundError(str(file_path))
    folder = folder_id or config.DRIVE_FOLDER_ID
    if not folder:
        raise RuntimeError("GOOGLE_DRIVE_FOLDER_ID is not configured")
    token = _access_token()
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    metadata = {"name": file_path.name, "parents": [folder]}
    boundary = "aiworker_drive_upload_boundary"
    prefix = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        + json.dumps(metadata).encode("utf-8").decode("utf-8")
        + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    suffix = f"\r\n--{boundary}--".encode("ascii")
    content_length = len(prefix) + file_path.stat().st_size + len(suffix)

    def body():
        yield prefix
        with file_path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                yield chunk
        yield suffix

    response = requests.post(
        UPLOAD_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
            "Content-Length": str(content_length),
        },
        data=body(),
        params={"fields": "id,name,mimeType,size,createdTime"},
        timeout=(15, 120),
    )
    response.raise_for_status()
    return response.json()
