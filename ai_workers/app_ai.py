"""Rute Pengaturan AI. Khusus Owner; kunci API tidak pernah dikirim balik."""
from __future__ import annotations

import asyncio
import logging
import os

from flask import jsonify, request

from . import ai_settings
from .inference import FREE_MODELS, InferenceClient


def _models() -> dict:
    return {key: next(iter(FREE_MODELS[name])) for key, (name, _) in ai_settings.BUILTIN.items()}


def test_provider(provider_id: str) -> str:
    """Satu panggilan pendek ke satu AI saja."""
    client = InferenceClient()
    builtin = client.providers_builtin()
    data = ai_settings.load()
    ids = list(ai_settings.BUILTIN) + [c["id"] for c in data["custom"]]
    if provider_id not in ids:
        raise KeyError(provider_id)
    if provider_id in ai_settings.BUILTIN:
        provider = dict(zip(ai_settings.BUILTIN, builtin))[provider_id]
    else:
        item = next(c for c in data["custom"] if c["id"] == provider_id)
        provider = {
            "name": item["name"], "kind": "openai", "base_url": item["base_url"], "model": item["model"],
            "api_key": os.getenv(ai_settings._custom_env(provider_id), "").strip(), "custom": True,
        }
    return asyncio.run(client._request(provider, "Jawab singkat.", "Balas satu kata: siap", 200, False))


def register(app, require_roles, json_error):
    def state():
        return jsonify({"ok": True, **ai_settings.describe(_models())})

    def apply(action):
        try:
            action()
        except KeyError:
            return json_error("AI tidak ditemukan.", 404)
        except ValueError as exc:
            return json_error(str(exc), 400)
        except OSError as exc:
            logging.exception("Pengaturan AI tidak bisa disimpan")
            return json_error(f"Tidak bisa menyimpan: {type(exc).__name__}.", 500)
        return state()

    @app.get("/api/v1/ai")
    @require_roles("Owner")
    def ai_state():
        return state()

    @app.put("/api/v1/ai")
    @require_roles("Owner")
    def ai_choices():
        return apply(lambda: ai_settings.save_choices(request.get_json(silent=True) or {}))

    @app.post("/api/v1/ai/providers")
    @require_roles("Owner")
    def ai_add():
        return apply(lambda: ai_settings.add_custom(request.get_json(silent=True) or {}))

    @app.put("/api/v1/ai/providers/<provider_id>")
    @require_roles("Owner")
    def ai_update(provider_id):
        return apply(lambda: ai_settings.update_provider(provider_id, request.get_json(silent=True) or {}))

    @app.delete("/api/v1/ai/providers/<provider_id>")
    @require_roles("Owner")
    def ai_delete(provider_id):
        return apply(lambda: ai_settings.delete_provider(provider_id))

    @app.post("/api/v1/ai/providers/<provider_id>/test")
    @require_roles("Owner")
    def ai_test(provider_id):
        try:
            answer = test_provider(provider_id)
        except KeyError:
            return json_error("AI tidak ditemukan.", 404)
        except Exception as exc:
            from control_center_api import _record_diagnostic

            detail = f"{exc}"[:500] or type(exc).__name__
            _record_diagnostic("error", "ai", "tes_ai", "AI_TEST_FAILED", f"Tes AI {provider_id} gagal: {detail}")
            return jsonify({"ok": True, "working": False, "detail": detail})
        return jsonify({"ok": True, "working": True, "detail": "Menjawab: " + answer[:80]})
