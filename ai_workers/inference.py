"""Ordered free-model inference across three independent providers."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from urllib.parse import quote

import aiohttp

from . import config


class InferenceUnavailable(RuntimeError):
    def __init__(self, message: str, failures: list[dict] | None = None):
        super().__init__(message)
        self.failures = failures or []


# Keep these exact model IDs pinned to the providers' documented free access.
FREE_MODELS = {
    "Google Gemini": {"gemini-3.8-flash"},
    "Groq": {"openai/gpt-oss-120b"},
    "Cloudflare Workers AI": {"@cf/google/gemma-4-26b-a4b-it"},
}
FALLBACK_PROVIDERS = (
    ("Groq", "GROQ"),
    ("Cloudflare Workers AI", "CLOUDFLARE"),
)
FALLBACK_DELAY_SECONDS = 10
_REQUEST_GATES = {}
_REQUEST_LAST_STARTED = {}


class InferenceClient:
    """Try each free provider once, in the approved order."""

    REQUEST_MIN_INTERVAL_SECONDS = 1.0

    def __init__(self, base_url=None, api_key=None, model=None, timeout=None):
        gemini_base_url = (base_url or config.INFERENCE_BASE_URL).rstrip("/")
        # Older .env files may still contain the OpenAI-compatible suffix.
        if "generativelanguage.googleapis.com" in gemini_base_url:
            gemini_base_url = gemini_base_url.removesuffix("/openai")
        self.primary = {
            "name": "Google Gemini",
            "kind": (
                "gemini"
                if "generativelanguage.googleapis.com" in gemini_base_url
                else "openai"
            ),
            "base_url": gemini_base_url,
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
            default_base = "https://api.groq.com/openai/v1" if prefix == "GROQ" else ""
            base = os.getenv(f"{prefix}_BASE_URL", "").strip().rstrip("/") or default_base
            key = os.getenv(f"{prefix}_API_KEY", "").strip()
            model = os.getenv(f"{prefix}_MODEL", "").strip() or next(iter(FREE_MODELS[name]))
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

    async def _sleep_before_retry(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def _request(self, provider, system, user, max_tokens, json_mode, _retry_count=0):
        allowed_models = FREE_MODELS.get(provider["name"], set())
        if provider["model"] not in allowed_models:
            raise RuntimeError(
                f"Model {provider['model']!r} tidak ada dalam daftar model gratis yang disetujui."
            )
        if not provider["base_url"] or not provider["api_key"]:
            missing = [
                key for key in ("base_url", "api_key")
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

            loop = asyncio.get_running_loop()
            gate = _REQUEST_GATES.setdefault(loop, asyncio.Lock())
            async with gate:
                elapsed = time.monotonic() - _REQUEST_LAST_STARTED.get(loop, 0.0)
                wait = self.REQUEST_MIN_INTERVAL_SECONDS - elapsed
                if wait > 0:
                    await asyncio.sleep(wait)
                _REQUEST_LAST_STARTED[loop] = time.monotonic()
                async with session.post(endpoint, headers=headers, json=payload) as response:
                    status = response.status
                    response_headers = dict(response.headers)
                    raw = await response.text()

            if status >= 400:
                retry_after = response_headers.get("Retry-After")
                if status in (429, 503) and retry_after is not None and _retry_count < 1:
                    try:
                        retry_seconds = float(retry_after)
                    except (TypeError, ValueError):
                        retry_seconds = 0
                    if retry_seconds > 0:
                        await self._sleep_before_retry(retry_seconds)
                        return await self._request(
                            provider, system, user, max_tokens, json_mode, _retry_count + 1
                        )
                try:
                    error_data = json.loads(raw)
                    error = error_data.get("error", error_data) if isinstance(error_data, dict) else error_data
                    detail = json.dumps(error, ensure_ascii=False)[:600]
                except (ValueError, TypeError):
                    detail = raw[:600]
                detail = detail.replace(provider["api_key"], "[REDACTED]")
                raise RuntimeError(f"HTTP {status}: {detail}")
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
                    "remedy": "Isi API key dan model yang disetujui di .env.",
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
                        "Periksa endpoint HTTPS, API key, model gratis yang dipatok, "
                        "kuota Free Tier, dan status layanan provider."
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
            "Semua 3 model inference gagal. Audit AI harus dihentikan. " + summary,
            failures=failures,
        )
