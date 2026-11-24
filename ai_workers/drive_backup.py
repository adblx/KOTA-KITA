"""Google Drive upload using OAuth refresh token + REST; optional and disabled by default."""
from __future__ import annotations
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
    if not config.DRIVE_ENABLED:
        return {"uploaded": False, "reason": "Google Drive backup disabled"}
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(str(file_path))
    folder = folder_id or config.DRIVE_FOLDER_ID
    if not folder:
        raise RuntimeError("GOOGLE_DRIVE_FOLDER_ID is not configured")
    token = _access_token()
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    metadata = {"name": file_path.name, "parents": [folder]}
    boundary = "aiworker_drive_upload_boundary"
    metadata_bytes = __import__("json").dumps(metadata).encode("utf-8")
    file_bytes = file_path.read_bytes()
    body = (
        b"--" + boundary.encode() + b"\r\n"
        b"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        + metadata_bytes + b"\r\n"
        b"--" + boundary.encode() + b"\r\n"
        + f"Content-Type: {mime}\r\n\r\n".encode()
        + file_bytes + b"\r\n"
        b"--" + boundary.encode() + b"--"
    )
    response = requests.post(
        UPLOAD_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        data=body,
        params={"fields": "id,name,mimeType,size,createdTime"},
        timeout=(15, 120),
    )
    response.raise_for_status()
    return response.json()
