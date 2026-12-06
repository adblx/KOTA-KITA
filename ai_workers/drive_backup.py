"""Google Drive backups using user OAuth or a Shared Drive service account."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import tempfile
import time
from pathlib import Path

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from . import config

TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://www.googleapis.com/drive/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive"
FOLDERS = (
    "DATABASE_UTAMA",
    "DATABASE_ALTERNATIF",
    "ARSIP",
    "KONFIGURASI",
    "MANIFEST_BACKUP",
)


def _access_token() -> str:
    # User OAuth is required for personal My Drive storage. Service accounts
    # remain supported for Shared Drives.
    oauth = (
        config.GOOGLE_OAUTH_CLIENT_ID,
        config.GOOGLE_OAUTH_CLIENT_SECRET,
        config.GOOGLE_OAUTH_REFRESH_TOKEN,
    )
    if any(oauth):
        if not all(oauth):
            raise RuntimeError(
                "Google Drive OAuth belum lengkap. Isi GOOGLE_OAUTH_CLIENT_ID, "
                "GOOGLE_OAUTH_CLIENT_SECRET, dan GOOGLE_OAUTH_REFRESH_TOKEN."
            )
        response = requests.post(
            TOKEN_URL,
            data={
                "client_id": oauth[0],
                "client_secret": oauth[1],
                "refresh_token": oauth[2],
                "grant_type": "refresh_token",
            },
            timeout=20,
        )
        if not response.ok:
            raise RuntimeError(
                f"Google OAuth refresh gagal: HTTP {response.status_code} - "
                f"{response.text[:1000]}"
            )
        token = response.json().get("access_token")
        if not token:
            raise RuntimeError("Google OAuth response did not contain access_token.")
        return token

    credentials_path = Path(config.GOOGLE_APPLICATION_CREDENTIALS)
    if not credentials_path.is_absolute():
        credentials_path = config.PROJECT_ROOT / credentials_path
    if credentials_path.is_symlink() or not credentials_path.is_file():
        raise RuntimeError("Google service-account JSON file is missing or unsafe.")
    credentials = json.loads(credentials_path.read_text(encoding="utf-8"))
    email, private_key = credentials.get("client_email"), credentials.get("private_key")
    token_uri = credentials.get("token_uri", TOKEN_URL)
    if not email or not private_key or token_uri != TOKEN_URL:
        raise RuntimeError("Google service-account JSON is incomplete or has an unsupported token URI.")
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": email, "scope": SCOPE, "aud": TOKEN_URL,
        "iat": now, "exp": now + 3600,
    }
    import base64
    def enc(value):
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    unsigned = enc(header) + "." + enc(claims)
    key = serialization.load_pem_private_key(private_key.encode(), password=None)
    signature = key.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())
    assertion = unsigned + "." + base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
    response = requests.post(
        TOKEN_URL,
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
        timeout=20,
    )
    response.raise_for_status()
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("Google token response did not contain access_token.")
    return token


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def ensure_backup_folders(token: str | None = None) -> dict[str, str]:
    """Create/reuse the five agreed child folders under the configured parent."""
    token = token or _access_token()
    parent = config.DRIVE_FOLDER_ID
    if not parent:
        raise RuntimeError("GOOGLE_DRIVE_FOLDER_ID (KOTA_KITA_BACKUP parent) is missing.")
    # Validate the configured parent before attempting child-folder creation.
    parent_response = requests.get(
        f"{API_URL}/files/{parent}",
        headers=_headers(token),
        params={
            "fields": "id,name,mimeType,capabilities(canAddChildren)",
            "supportsAllDrives": "true",
        },
        timeout=20,
    )
    try:
        parent_response.raise_for_status()
    except requests.HTTPError as exc:
        detail = parent_response.text[:500]
        raise RuntimeError(
            "Google Drive parent folder is missing or inaccessible to the authenticated account. "
            f"Check GOOGLE_DRIVE_FOLDER_ID and confirm this Google account has Editor access. "
            f"Google response: {detail}"
        ) from exc
    parent_info = parent_response.json()
    if parent_info.get("mimeType") != "application/vnd.google-apps.folder":
        raise RuntimeError("GOOGLE_DRIVE_FOLDER_ID must point to a Google Drive folder.")
    if parent_info.get("capabilities", {}).get("canAddChildren") is False:
        raise RuntimeError(
            "The authenticated Google account can access the parent folder but cannot "
            "create child folders. Grant it Editor access."
        )

    result = {}
    for name in FOLDERS:
        response = requests.get(
            f"{API_URL}/files",
            headers=_headers(token),
            params={
                "q": f"name='{name}' and '{parent}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false",
                "fields": "files(id,name)", "pageSize": 100,
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            },
            timeout=20,
        )
        response.raise_for_status()
        matches = response.json().get("files", [])
        if matches:
            result[name] = matches[0]["id"]
            continue
        created = requests.post(
            f"{API_URL}/files",
            headers={**_headers(token), "Content-Type": "application/json"},
            json={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent]},
            params={"fields": "id,name", "supportsAllDrives": "true"},
            timeout=20,
        )
        created.raise_for_status()
        result[name] = created.json()["id"]
    return result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upload_file(path: str, folder_id: str | None = None, category: str = "DATABASE_UTAMA") -> dict:
    """Upload encrypted data and verify it by downloading and hashing the remote copy."""
    if not config.DRIVE_ENABLED:
        return {"uploaded": False, "reason": "Google Drive backup disabled"}
    file_path = Path(path)
    if file_path.is_symlink() or not file_path.is_file():
        raise FileNotFoundError(str(file_path))
    token = _access_token()
    folders = ensure_backup_folders(token)
    folder = folder_id or folders.get(category)
    if not folder:
        raise ValueError(f"Unknown Google Drive backup category: {category}")
    digest = _sha256(file_path)
    metadata = {"name": file_path.name, "parents": [folder], "description": f"sha256:{digest}"}
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    size = file_path.stat().st_size

    # Resumable upload supports large backup archives; multipart is limited
    # to small uploads by the Drive API.
    initiated = requests.post(
        UPLOAD_URL,
        headers={
            **_headers(token),
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime,
            "X-Upload-Content-Length": str(size),
        },
        json=metadata,
        params={
            "uploadType": "resumable",
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,size,createdTime,description,parents",
        },
        timeout=(15, 30),
    )
    if not initiated.ok:
        raise RuntimeError(
            f"Google Drive upload session gagal: HTTP {initiated.status_code} - "
            f"{initiated.text[:1500]}"
        )
    session_url = initiated.headers.get("Location")
    if not session_url:
        raise RuntimeError("Google Drive tidak mengembalikan URL resumable upload.")

    with file_path.open("rb") as source:
        response = requests.put(
            session_url,
            headers={
                **_headers(token),
                "Content-Type": mime,
                "Content-Length": str(size),
            },
            data=source,
            timeout=(15, 300),
        )
    if not response.ok:
        raise RuntimeError(
            f"Google Drive upload gagal: HTTP {response.status_code} - "
            f"{response.text[:1500]}"
        )
    uploaded = response.json()
    if not uploaded.get("id"):
        raise RuntimeError("Google Drive did not return an uploaded file ID.")
    remote = requests.get(
        f"{API_URL}/files/{uploaded['id']}",
        headers=_headers(token), params={"alt": "media"}, stream=True, timeout=(15, 180),
    )
    remote.raise_for_status()
    remote_digest = hashlib.sha256()
    size = 0
    with tempfile.NamedTemporaryFile(prefix="kota-drive-verify-", delete=True) as verify:
        for chunk in remote.iter_content(1024 * 1024):
            if chunk:
                remote_digest.update(chunk)
                size += len(chunk)
                verify.write(chunk)
    if remote_digest.hexdigest() != digest or size != file_path.stat().st_size:
        raise RuntimeError("Google Drive upload integrity verification failed.")
    uploaded["sha256"] = digest
    uploaded["verified"] = True
    return uploaded


def list_backups(category: str = "DATABASE_UTAMA") -> list[dict]:
    token = _access_token()
    folder = ensure_backup_folders(token).get(category)
    if not folder:
        raise ValueError(f"Unknown backup category: {category}")
    response = requests.get(
        f"{API_URL}/files", headers=_headers(token),
        params={
            "q": f"'{folder}' in parents and trashed=false",
            "orderBy": "createdTime desc",
            "pageSize": 100,
            "fields": "files(id,name,size,createdTime,description,mimeType)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json().get("files", [])


def download_file(file_id: str, destination: str) -> str:
    """Download one Drive file to a new, permission-restricted path."""
    if not file_id:
        raise ValueError("Google Drive file ID is required.")
    target = Path(destination)
    if target.exists() or target.is_symlink():
        raise FileExistsError(str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    token = _access_token()
    response = requests.get(
        f"{API_URL}/files/{file_id}", headers=_headers(token),
        params={"alt": "media"}, stream=True, timeout=(15, 180),
    )
    response.raise_for_status()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return str(target)
