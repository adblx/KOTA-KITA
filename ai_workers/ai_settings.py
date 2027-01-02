"""Daftar AI, urutannya, dan kunci API yang bisa diatur dari aplikasi.

Kunci API selalu disimpan di .env. Berkas JSON hanya berisi pilihan (urutan, aktif,
AI utama tiap bot, dan AI tambahan) tanpa rahasia.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
from pathlib import Path

from dotenv import set_key, unset_key

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
_LOCK = threading.Lock()

BOTS = (("camat", "Pak Camat"), ("marketing", "AI Marketing"), ("manager", "AI Manager"))
BUILTIN = {
    "gemini": ("Google Gemini", "INFERENCE_API_KEY"),
    "groq": ("Groq", "GROQ_API_KEY"),
    "cloudflare": ("Cloudflare Workers AI", "CLOUDFLARE_API_KEY"),
}
MAX_CUSTOM = 5


def _path() -> Path:
    return Path(os.getenv("AI_SETTINGS_PATH", str(ROOT / "data" / "ai_settings.json")))


def load() -> dict:
    data = {"order": [], "disabled": [], "primary": {}, "custom": []}
    try:
        stored = json.loads(_path().read_text(encoding="utf-8"))
        data.update({key: stored[key] for key in data if isinstance(stored.get(key), type(data[key]))})
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        logging.exception("Pengaturan AI tidak bisa dibaca; memakai urutan bawaan.")
    return data


def _save(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _custom_env(provider_id: str) -> str:
    return f"AI_{provider_id.upper()}_API_KEY"


def _all_ids(data: dict) -> list[str]:
    ids = list(BUILTIN) + [item["id"] for item in data["custom"]]
    ordered = [i for i in data["order"] if i in ids]
    return ordered + [i for i in ids if i not in ordered]


def arrange(builtin: list[dict], role: str | None = None) -> list[dict]:
    """Susun AI sesuai urutan; AI utama bot dicoba pertama, sisanya jadi cadangan."""
    data = load()
    providers = dict(zip(BUILTIN, builtin))
    for item in data["custom"]:
        providers[item["id"]] = {
            "name": item["name"], "kind": "openai", "base_url": item["base_url"],
            "api_key": os.getenv(_custom_env(item["id"]), "").strip(),
            "model": item["model"], "custom": True,
        }
    order = _all_ids(data)
    first = data["primary"].get(role or "")
    if first in order:
        order.remove(first)
        order.insert(0, first)
    return [providers[i] for i in order if i not in data["disabled"]]


def _clean_key(value) -> str:
    value = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-.:~+/=]{8,300}", value):
        raise ValueError("Kunci API tidak valid: 8-300 karakter tanpa spasi atau tanda kutip.")
    return value


def _write_env(name: str, value: str) -> None:
    ENV_FILE.touch(exist_ok=True)
    if value:
        set_key(str(ENV_FILE), name, value, quote_mode="never")
        os.environ[name] = value
    else:
        unset_key(str(ENV_FILE), name, quote_mode="never")
        os.environ[name] = ""


def _hint(value: str) -> str:
    """Hanya empat karakter terakhir yang pernah dikirim ke aplikasi."""
    return ("••••" + value[-4:]) if len(value) >= 8 else ("••••" if value else "")


def describe(models: dict) -> dict:
    data = load()
    result = []
    for provider_id in _all_ids(data):
        custom = next((c for c in data["custom"] if c["id"] == provider_id), None)
        if custom:
            name, env_name = custom["name"], _custom_env(provider_id)
            model, base_url = custom["model"], custom["base_url"]
        else:
            name, env_name = BUILTIN[provider_id]
            model, base_url = models[provider_id], ""
        item = {
            "id": provider_id, "name": name, "custom": bool(custom), "model": model,
            "base_url": base_url, "enabled": provider_id not in data["disabled"],
            "key_hint": _hint(os.getenv(env_name, "").strip()),
        }
        if provider_id == "cloudflare":
            item["account_hint"] = _hint(os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip())
        result.append(item)
    return {
        "providers": result,
        "bots": [{"id": i, "name": n, "primary": data["primary"].get(i, "")} for i, n in BOTS],
    }


def save_choices(body: dict) -> None:
    with _LOCK:
        data = load()
        ids = _all_ids(data)
        if "order" in body:
            data["order"] = [i for i in body["order"] if i in ids]
        if "disabled" in body:
            disabled = [i for i in body["disabled"] if i in ids]
            if len(set(disabled)) >= len(ids):
                raise ValueError("Minimal satu AI harus tetap aktif.")
            data["disabled"] = disabled
        if "primary" in body:
            bots = {i for i, _ in BOTS}
            data["primary"].update({
                bot: value for bot, value in dict(body["primary"]).items()
                if bot in bots and (value in ids or not value)
            })
        _save(data)


def _custom_fields(body: dict) -> dict:
    name = " ".join(str(body.get("name", "")).split())
    base_url = str(body.get("base_url", "")).strip().rstrip("/")
    model = str(body.get("model", "")).strip()
    if not 2 <= len(name) <= 40:
        raise ValueError("Nama AI 2-40 karakter.")
    if not re.fullmatch(r"https://[A-Za-z0-9.\-]+(:\d+)?(/[A-Za-z0-9._\-/]*)?", base_url):
        raise ValueError("Alamat API harus diawali https://, contoh https://api.contoh.com/v1")
    if not re.fullmatch(r"[A-Za-z0-9_@.:\-/]{2,120}", model):
        raise ValueError("Nama model tidak valid.")
    return {"name": name, "base_url": base_url, "model": model}


def add_custom(body: dict) -> str:
    with _LOCK:
        data = load()
        if len(data["custom"]) >= MAX_CUSTOM:
            raise ValueError(f"Maksimal {MAX_CUSTOM} AI tambahan.")
        fields = _custom_fields(body)
        key = _clean_key(body.get("key"))
        provider_id = "custom_" + secrets.token_hex(4)
        _write_env(_custom_env(provider_id), key)
        data["custom"].append({"id": provider_id, **fields})
        _save(data)
        return provider_id


def update_provider(provider_id: str, body: dict) -> None:
    with _LOCK:
        data = load()
        custom = next((c for c in data["custom"] if c["id"] == provider_id), None)
        if not custom and provider_id not in BUILTIN:
            raise KeyError(provider_id)
        key = _clean_key(body["key"]) if body.get("key") else ""
        account = str(body.get("account_id", "")).strip()
        if account and (provider_id != "cloudflare" or not re.fullmatch(r"[a-f0-9]{32}", account)):
            raise ValueError("Account ID Cloudflare berisi 32 karakter.")
        if custom and any(k in body for k in ("name", "base_url", "model")):
            fields = _custom_fields({**custom, **body})
            if fields["base_url"] != custom["base_url"] and not key:
                raise ValueError("Alamat berubah, isi ulang kunci API-nya.")
            custom.update(fields)
            _save(data)
        if key:
            _write_env(_custom_env(provider_id) if custom else BUILTIN[provider_id][1], key)
        if account:
            _write_env("CLOUDFLARE_ACCOUNT_ID", account)


def delete_provider(provider_id: str) -> None:
    """AI tambahan dihapus; AI bawaan hanya dikosongkan kuncinya."""
    with _LOCK:
        data = load()
        if provider_id in BUILTIN:
            _write_env(BUILTIN[provider_id][1], "")
            return
        if not any(c["id"] == provider_id for c in data["custom"]):
            raise KeyError(provider_id)
        _write_env(_custom_env(provider_id), "")
        data["custom"] = [c for c in data["custom"] if c["id"] != provider_id]
        data["order"] = [i for i in data["order"] if i != provider_id]
        data["disabled"] = [i for i in data["disabled"] if i != provider_id]
        data["primary"] = {k: v for k, v in data["primary"].items() if v != provider_id}
        _save(data)
