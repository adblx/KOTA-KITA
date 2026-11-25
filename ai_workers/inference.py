"""Ordered free-provider inference with one attempt per provider."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from urllib.parse import quote

import aiohttp

from . import config


class InferenceUnavailable(RuntimeError):
    def __init__(self, message: str, failures: list[dict] | None = None):
        super().__init__(message)
        self.failures = failures or []


# Order is a project decision: Gemini primary, then seven free alternatives.
FALLBACK_PROVIDERS = (
    ("Groq", "GROQ"),
    ("Mistral AI", "MISTRAL"),
    ("Cloudflare Workers AI", "CLOUDFLARE"),
    ("OpenRouter", "OPENROUTER"),
    ("Cohere", "COHERE"),
    ("SambaNova", "SAMBANOVA"),
    ("NVIDIA NIM", "NVIDIA"),
)
FALLBACK_DELAY_SECONDS = 10


class InferenceClient:
    """Try each configured provider once, in the approved order."""

    def __init__(self, base_url=None, api_key=None, model=None, timeout=None):
        self.primary = {
            "name": "Google Gemini",
            "kind": "gemini",
            "base_url": (base_url or config.INFERENCE_BASE_URL).rstrip("/"),
            "api_key": config.INFERENCE_API_KEY if api_key is None else api_key,
            "model": model or config.INFERENCE_MODEL,
        }
        self.timeout = timeout or config.INFERENCE_TIMEOUT_SECONDS
        self.last_provider = None
        self.last_failures: list[dict] = []

    @staticmethod
    def _provider_configs():
        providers = []
        for name, prefix in FALLBACK_PROVIDERS:
            base = os.getenv(f"{prefix}_BASE_URL", "").strip().rstrip("/")
            key = os.getenv(f"{prefix}_API_KEY", "").strip()
            model = os.getenv(f"{prefix}_MODEL", "").strip()
            if prefix == "CLOUDFLARE":
                account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
                if not base and account:
                    base = (
                        "https://api.cloudflare.com/client/v4/accounts/"
                        f"{account}/ai/v1"
                    )
            providers.append({
                "name": name, "kind": "openai",
                "base_url": base, "api_key": key, "model": model,
            })
        return providers

    async def _request(self, provider, system, user, max_tokens, json_mode):
        if not provider["base_url"] or not provider["model"] or not provider["api_key"]:
            missing = [
                key for key in ("base_url", "api_key", "model")
                if not provider[key]
            ]
            raise RuntimeError("Konfigurasi belum lengkap: " + ", ".join(missing))
        if not provider["base_url"].startswith("https://"):
            raise RuntimeError("Endpoint wajib menggunakan HTTPS")

        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            if provider["kind"] == "gemini":
                endpoint = (
                    f"{provider['base_url']}/models/"
                    f"{quote(provider['model'].removeprefix('models/'), safe='-_.')}:generateContent"
                )
                payload = {
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user}]}],
                    "generationConfig": {"maxOutputTokens": max_tokens},
                }
                if json_mode:
                    payload["generationConfig"]["responseMimeType"] = "application/json"
                headers = {
                    "Content-Type": "application/json",
                    "x-goog-api-key": provider["api_key"],
                }
            else:
                endpoint = provider["base_url"] + "/chat/completions"
                payload = {
                    "model": provider["model"],
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "max_tokens": max_tokens,
                }
                if json_mode:
                    payload["response_format"] = {"type": "json_object"}
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {provider['api_key']}",
                }

            async with session.post(endpoint, headers=headers, json=payload) as response:
                raw = await response.text()
                if response.status >= 400:
                    try:
                        data = json.loads(raw)
                        error = data.get("error", data) if isinstance(data, dict) else data
                        detail = json.dumps(error, ensure_ascii=False)[:600]
                    except (ValueError, TypeError):
                        detail = raw[:600]
                    detail = detail.replace(provider["api_key"], "[REDACTED]")
                    raise RuntimeError(f"HTTP {response.status}: {detail}")
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError) as exc:
                    raise RuntimeError("Respons provider bukan JSON valid") from exc

        if provider["kind"] == "gemini":
            candidates = data.get("candidates") or []
            parts = (
                candidates[0].get("content", {}).get("parts", [])
                if candidates and isinstance(candidates[0], dict) else []
            )
            result = "\n".join(
                part["text"] for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ).strip()
        else:
            choices = data.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            result = message.get("content", "") if isinstance(message, dict) else ""
            if isinstance(result, list):
                result = "\n".join(
                    part.get("text", "") for part in result
                    if isinstance(part, dict)
                )
            result = result.strip() if isinstance(result, str) else ""

        if not result:
            raise RuntimeError("Provider mengembalikan konten kosong")
        return result

    async def chat(self, system, user, max_tokens=None, *, json_mode=True):
        token_limit = max(64, min(4096, int(
            max_tokens if max_tokens is not None else config.INFERENCE_MAX_TOKENS
        )))
        providers = [self.primary, *self._provider_configs()]
        failures = []
        attempted = 0
        self.last_provider = None
        self.last_failures = []

        for provider in providers:
            missing = [key for key in ("base_url", "api_key", "model") if not provider[key]]
            if missing:
                failures.append({
                    "provider": provider["name"],
                    "reason": "Konfigurasi belum lengkap: " + ", ".join(missing),
                    "remedy": "Isi BASE_URL, API_KEY, dan MODEL provider ini di .env.",
                })
                continue
            if attempted:
                await asyncio.sleep(FALLBACK_DELAY_SECONDS)
            attempted += 1
            try:
                result = await self._request(
                    provider, system, user, token_limit, json_mode
                )
                self.last_provider = provider["name"]
                self.last_failures = failures
                if failures:
                    logging.warning(
                        "Inference fallback berhasil: provider=%s; kegagalan_sebelumnya=%s",
                        provider["name"], len(failures),
                    )
                else:
                    logging.info("Inference berhasil: provider=%s", provider["name"])
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failure = {
                    "provider": provider["name"],
                    "reason": str(exc)[:700],
                    "remedy": (
                        "Periksa endpoint HTTPS, API key, nama model, kuota gratis, "
                        "dan status layanan provider."
                    ),
                }
                failures.append(failure)
                logging.error(
                    "Inference provider gagal: provider=%s reason=%s",
                    provider["name"], failure["reason"],
                )

        self.last_failures = failures
        summary = "; ".join(
            f"{item['provider']}: {item['reason']}" for item in failures
        )
        raise InferenceUnavailable(
            "Semua 8 provider inference gagal. Audit AI harus dihentikan. " + summary,
            failures=failures,
        )
