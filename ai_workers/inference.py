
"""Async Gemini Native API adapter.

All InferenceClient instances share one request gate per asyncio event loop.
Preserves the existing chat() interface for Manager and Marketing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from weakref import WeakKeyDictionary

import aiohttp

from . import config


class InferenceUnavailable(RuntimeError):
    """Raised when Gemini cannot return a usable response."""


@dataclass
class _LoopCoordinator:
    lock: asyncio.Lock
    next_request_at: float = 0.0


_COORDINATORS: WeakKeyDictionary = WeakKeyDictionary()
_COORDINATORS_GUARD = threading.Lock()


def _coordinator_for_current_loop() -> _LoopCoordinator:
    loop = asyncio.get_running_loop()

    with _COORDINATORS_GUARD:
        coordinator = _COORDINATORS.get(loop)

        if coordinator is None:
            coordinator = _LoopCoordinator(
                lock=asyncio.Lock()
            )
            _COORDINATORS[loop] = coordinator

        return coordinator


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None

    try:
        return max(0.0, float(value.strip()))
    except (TypeError, ValueError):
        pass

    try:
        retry_at = parsedate_to_datetime(value)

        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)

        return max(
            0.0,
            (retry_at - datetime.now(timezone.utc)).total_seconds()
        )

    except (TypeError, ValueError, OverflowError):
        return None


def _provider_error_summary(
    response_text: str,
    api_key: str = "",
) -> str:
    try:
        payload = json.loads(response_text)
    except (TypeError, ValueError):
        payload = None

    error = None

    if isinstance(payload, dict):
        error = payload.get("error")

    if isinstance(error, dict):
        parts = []

        for key in ("code", "status", "message"):
            value = error.get(key)

            if value is not None:
                parts.append(f"{key}={value}")

        summary = " | ".join(parts)

    else:
        summary = (
            response_text.strip()[:700]
            or "(empty provider response)"
        )

    if api_key:
        summary = summary.replace(api_key, "[REDACTED]")

    return summary[:1000]


class InferenceClient:

    RETRY_DELAYS = (5, 15, 30)
    MAX_ATTEMPTS = len(RETRY_DELAYS) + 1

    REQUEST_MIN_INTERVAL_SECONDS = 2.0
    MAX_RETRY_AFTER_SECONDS = 300.0

    RETRYABLE_STATUS = {
        408, 429, 500, 502, 503, 504
    }

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ):
        self.base_url = (
            base_url or config.INFERENCE_BASE_URL
        ).rstrip("/")

        self.api_key = (
            api_key
            if api_key is not None
            else config.INFERENCE_API_KEY
        )

        self.model = model or config.INFERENCE_MODEL

        self.timeout = (
            timeout
            if timeout is not None
            else config.INFERENCE_TIMEOUT_SECONDS
        )

    async def _post_serialized(
        self,
        session: aiohttp.ClientSession,
        url: str,
        headers: dict[str, str],
        payload: dict,
    ) -> tuple[int, str, dict[str, str]]:

        coordinator = _coordinator_for_current_loop()
        loop = asyncio.get_running_loop()

        async with coordinator.lock:

            wait = max(
                0.0,
                coordinator.next_request_at - loop.time()
            )

            if wait:
                await asyncio.sleep(wait)

            coordinator.next_request_at = (
                loop.time() + self.REQUEST_MIN_INTERVAL_SECONDS
            )

            async with session.post(
                url,
                headers=headers,
                json=payload,
            ) as response:

                response_text = await response.text()

                return (
                    response.status,
                    response_text,
                    dict(response.headers),
                )

    async def _sleep_before_retry(
        self,
        delay: float,
    ) -> None:
        await asyncio.sleep(delay)

    def _retry_delay(
        self,
        attempt: int,
        response_headers: dict[str, str] | None = None,
    ) -> float:

        base_delay = float(self.RETRY_DELAYS[attempt])

        retry_after = None

        if response_headers:
            retry_after = _retry_after_seconds(
                response_headers.get("Retry-After")
                or response_headers.get("retry-after")
            )

        if retry_after is not None:
            return min(
                self.MAX_RETRY_AFTER_SECONDS,
                max(base_delay, retry_after),
            )

        jitter = random.uniform(
            0.0,
            min(5.0, base_delay * 0.25)
        )

        return base_delay + jitter

    async def chat(
        self,
        system: str,
        user: str,
        max_tokens: int | None = None,
        *,
        json_mode: bool = True,
    ) -> str:

        if not self.base_url or not self.model:
            raise InferenceUnavailable(
                "Gemini endpoint/model is not configured"
            )

        if not self.base_url.startswith("https://"):
            raise InferenceUnavailable(
                "Gemini endpoint must use HTTPS"
            )

        if not self.api_key:
            raise InferenceUnavailable(
                "Gemini API key is not configured"
            )

        token_limit = (
            max_tokens
            if max_tokens is not None
            else config.INFERENCE_MAX_TOKENS
        )

        token_limit = max(
            64,
            min(4096, int(token_limit))
        )

        model_name = self.model.removeprefix("models/")

        endpoint = (
            f"{self.base_url}/models/"
            f"{quote(model_name, safe='-_.')}:generateContent"
        )

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        payload = {
            "systemInstruction": {
                "parts": [
                    {"text": system}
                ]
            },
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": user}
                    ]
                }
            ],
            "generationConfig": {
                "maxOutputTokens": token_limit,
            },
        }

        if json_mode:
            payload["generationConfig"][
                "responseMimeType"
            ] = "application/json"

        timeout = aiohttp.ClientTimeout(
            total=self.timeout
        )

        data = None

        async with aiohttp.ClientSession(
            timeout=timeout
        ) as session:

            for attempt in range(self.MAX_ATTEMPTS):

                try:
                    (
                        status,
                        response_text,
                        response_headers,
                    ) = await self._post_serialized(
                        session,
                        endpoint,
                        headers,
                        payload,
                    )

                    if status >= 400:

                        provider_error = _provider_error_summary(
                            response_text,
                            self.api_key,
                        )

                        if (
                            status in self.RETRYABLE_STATUS
                            and attempt < self.MAX_ATTEMPTS - 1
                        ):

                            delay = self._retry_delay(
                                attempt,
                                response_headers,
                            )

                            logging.warning(
                                "Gemini HTTP %s. "
                                "Percobaan %s/%s gagal. "
                                "Retry dalam %.1f detik. "
                                "Model=%s Detail=%s",
                                status,
                                attempt + 1,
                                self.MAX_ATTEMPTS,
                                delay,
                                self.model,
                                provider_error,
                            )

                            await self._sleep_before_retry(
                                delay
                            )
                            continue

                        logging.error(
                            "Gemini HTTP %s: %s",
                            status,
                            provider_error,
                        )

                        raise InferenceUnavailable(
                            f"Gemini HTTP {status}"
                        )

                    try:
                        data = json.loads(response_text)

                    except (ValueError, TypeError) as exc:
                        raise InferenceUnavailable(
                            "Gemini returned invalid JSON"
                        ) from exc

                    break

                except InferenceUnavailable:
                    raise

                except (
                    aiohttp.ClientError,
                    TimeoutError,
                    asyncio.TimeoutError,
                ) as exc:

                    if attempt >= self.MAX_ATTEMPTS - 1:

                        logging.error(
                            "Gemini gagal setelah %s percobaan: %s",
                            self.MAX_ATTEMPTS,
                            type(exc).__name__,
                        )

                        raise InferenceUnavailable(
                            "Gemini unavailable: "
                            f"{type(exc).__name__}"
                        ) from exc

                    delay = self._retry_delay(attempt)

                    logging.warning(
                        "Gangguan koneksi Gemini: %s. "
                        "Percobaan %s/%s. Retry %.1f detik.",
                        type(exc).__name__,
                        attempt + 1,
                        self.MAX_ATTEMPTS,
                        delay,
                    )

                    await self._sleep_before_retry(delay)

        if not isinstance(data, dict):
            raise InferenceUnavailable(
                "Unexpected Gemini response format"
            )

        candidates = data.get("candidates", [])

        if not isinstance(candidates, list) or not candidates:
            raise InferenceUnavailable(
                "Gemini returned no candidates"
            )

        candidate = candidates[0]

        if not isinstance(candidate, dict):
            raise InferenceUnavailable(
                "Invalid Gemini candidate"
            )

        finish_reason = candidate.get("finishReason")

        logging.info(
            "Gemini finish_reason=%r model=%s",
            finish_reason,
            self.model,
        )

        content = candidate.get("content", {})

        if not isinstance(content, dict):
            raise InferenceUnavailable(
                "Invalid Gemini content format"
            )

        parts = content.get("parts", [])

        if not isinstance(parts, list):
            raise InferenceUnavailable(
                "Invalid Gemini parts format"
            )

        text_parts = []

        for part in parts:
            if (
                isinstance(part, dict)
                and isinstance(part.get("text"), str)
            ):
                text_parts.append(part["text"])

        result = "\n".join(text_parts).strip()

        if not result:
            raise InferenceUnavailable(
                "Gemini returned empty content "
                f"(finishReason={finish_reason})"
            )

        if finish_reason == "MAX_TOKENS":
            logging.warning(
                "Gemini output may be truncated. "
                "Token limit=%s",
                token_limit,
            )

        return result
