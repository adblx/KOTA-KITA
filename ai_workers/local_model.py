"""Optional Ollama adapter. It only generates text; it cannot execute Discord actions."""
from __future__ import annotations
import asyncio
import json
import urllib.request
from .config import Settings

class OllamaClient:
    def __init__(self, settings: Settings):
        self.base_url = settings.ollama_base_url
        self.model = settings.ollama_model
        self.enabled = settings.ollama_enabled

    def _chat_sync(self, system_prompt: str, user_prompt: str) -> str:
        payload = json.dumps({"model": self.model, "stream": False, "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]}).encode("utf-8")
        req = urllib.request.Request(self.base_url + "/api/chat", data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=90) as response:
            data = json.loads(response.read().decode("utf-8"))
        return data.get("message", {}).get("content", "")

    async def chat(self, system_prompt: str, user_prompt: str) -> str:
        if not self.enabled:
            raise RuntimeError("Ollama dinonaktifkan; gunakan fallback lokal.")
        return await asyncio.to_thread(self._chat_sync, system_prompt, user_prompt)
