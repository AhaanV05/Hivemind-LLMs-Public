# adapter/openrouter_adapter.py
"""
Unified OpenRouter adapter — single adapter for ALL models.
Supports text, images (multimodal), and full message history.
Rotates across multiple API keys (OPENROUTER_API_KEYS) to spread load.
On 429, marks the offending key on a short cooldown and retries with the next key.
"""

import os
import time
import json as _json
import asyncio
import httpx
from typing import List, Optional, AsyncGenerator

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1/chat/completions"

# ─── Key pool with per-key cooldown tracking ──────────────────────────────────

def _load_keys() -> List[str]:
    """Load all configured API keys.

    Reads OPENROUTER_API_KEYS (comma-separated) first, then falls back
    to the single OPENROUTER_API_KEY. Deduplicates while preserving order.
    """
    multi = os.environ.get("OPENROUTER_API_KEYS", "")
    keys = [k.strip() for k in multi.split(",") if k.strip()]
    if not keys:
        single = os.environ.get("OPENROUTER_API_KEY", "").strip()
        if single:
            keys = [single]
    # Deduplicate preserving order
    seen = set()
    deduped = []
    for k in keys:
        if k not in seen:
            seen.add(k)
            deduped.append(k)
    return deduped


class _KeyPool:
    """Round-robin key pool with per-key 429 cooldown."""

    # How long (seconds) to avoid a key after it returns 429
    COOLDOWN = 60.0

    def __init__(self, keys: List[str]):
        self._keys = keys
        self._index = 0
        # key -> timestamp when cooldown expires (0 = not cooling down)
        self._cooldown_until: dict = {k: 0.0 for k in keys}

    def next_key(self) -> str:
        """Return the next available key, skipping those in cooldown."""
        if not self._keys:
            raise RuntimeError(
                "No OpenRouter API keys configured. "
                "Set OPENROUTER_API_KEYS or OPENROUTER_API_KEY in .env"
            )
        now = time.monotonic()
        for _ in range(len(self._keys)):
            key = self._keys[self._index % len(self._keys)]
            self._index += 1
            if now >= self._cooldown_until[key]:
                return key
        # All keys cooling down — return the one with the soonest cooldown
        best = min(self._keys, key=lambda k: self._cooldown_until[k])
        return best

    def mark_rate_limited(self, key: str) -> None:
        """Put key on cooldown after a 429."""
        self._cooldown_until[key] = time.monotonic() + self.COOLDOWN


_KEY_POOL = _KeyPool(_load_keys())

# ─── Timeout helper ────────────────────────────────────────────────────────────

def _make_timeout(seconds: int = 60, *, stream: bool = False) -> httpx.Timeout:
    """Build an httpx.Timeout appropriate for the call type.

    For streaming calls we must NOT set a total wall-clock cap because
    a long code-generation response can easily exceed 60 s while still
    sending chunks.  Instead we allow a generous *read* timeout (time
    between consecutive chunks) so the connection only dies if the
    upstream truly stalls.
    """
    if stream:
        return httpx.Timeout(connect=15.0, read=120.0, write=15.0, pool=15.0)
    return httpx.Timeout(timeout=float(seconds))

# ─── Retry helper ─────────────────────────────────────────────────────────────

MAX_RETRIES = 4          # per call (across all keys)
RETRY_BASE_DELAY = 1.0   # seconds, doubles each attempt


def _parse_content(content):
    """Parse content which may be a string or multimodal content array.

    Returns (text, images) where images is a list of data-URIs or URLs.
    """
    if isinstance(content, str):
        return content, []
    if isinstance(content, list):
        texts = []
        images = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    texts.append(part.get("text", ""))
                elif part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    if url:
                        images.append(url)
            elif isinstance(part, str):
                texts.append(part)
        return "\n".join(texts), images
    return str(content), []


class OpenRouterAdapter:
    def __init__(self, model: str):
        self.model = model

    async def call(
        self,
        prompt: str,
        images: Optional[List[str]] = None,
        max_tokens: int = 4096,
        timeout: int = 60,
        system_prompt: Optional[str] = None,
        messages: Optional[List[dict]] = None,
    ):
        """
        Call a model via OpenRouter.
        Retries up to MAX_RETRIES times on 429, rotating keys and backing off.
        """
        if messages is None:
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            if images:
                content = [{"type": "text", "text": prompt}]
                for img in images:
                    content.append(
                        {"type": "image_url", "image_url": {"url": img}}
                    )
                messages.append({"role": "user", "content": content})
            else:
                messages.append({"role": "user", "content": prompt})

        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
        }

        last_exc = None
        for attempt in range(MAX_RETRIES):
            key = _KEY_POOL.next_key()
            headers = {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/hivemind-llms",
            }
            try:
                async with httpx.AsyncClient(timeout=_make_timeout(timeout)) as client:
                    r = await client.post(
                        OPENROUTER_BASE_URL, headers=headers, json=body
                    )
                    if r.status_code == 429:
                        _KEY_POOL.mark_rate_limited(key)
                        delay = RETRY_BASE_DELAY * (2 ** attempt)
                        await asyncio.sleep(delay)
                        last_exc = httpx.HTTPStatusError(
                            f"429 Too Many Requests (key rotated, attempt {attempt+1})",
                            request=r.request, response=r,
                        )
                        continue
                    r.raise_for_status()
                    data = r.json()

                text = ""
                gen_images = []
                try:
                    raw_content = data["choices"][0]["message"]["content"]
                    text, gen_images = _parse_content(raw_content)
                except (KeyError, IndexError):
                    text = str(data)

                result = {
                    "text": text,
                    "raw": data,
                    "usage": data.get("usage", {}),
                }
                if gen_images:
                    result["images"] = gen_images
                return result
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    _KEY_POOL.mark_rate_limited(key)
                    delay = RETRY_BASE_DELAY * (2 ** attempt)
                    await asyncio.sleep(delay)
                    last_exc = e
                    continue
                raise
        raise last_exc or RuntimeError("All retries exhausted")

    async def call_stream(
        self,
        prompt: str = "",
        images: Optional[List[str]] = None,
        max_tokens: int = 4096,
        timeout: int = 60,
        system_prompt: Optional[str] = None,
        messages: Optional[List[dict]] = None,
        image_collector: Optional[List[str]] = None,
    ) -> AsyncGenerator[str, None]:
        """
        Stream tokens from OpenRouter via SSE.
        Retries on 429 by rotating keys, yielding from the successful attempt.

        If image_collector is provided, any images found in multimodal delta
        content will be appended to it (list of data-URIs or URLs).
        """
        if messages is None:
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            if images:
                content_parts = [{"type": "text", "text": prompt}]
                for img in images:
                    content_parts.append(
                        {"type": "image_url", "image_url": {"url": img}}
                    )
                messages.append({"role": "user", "content": content_parts})
            else:
                messages.append({"role": "user", "content": prompt})

        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
        }

        last_exc = None
        for attempt in range(MAX_RETRIES):
            key = _KEY_POOL.next_key()
            headers = {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/hivemind-llms",
            }
            try:
                async with httpx.AsyncClient(timeout=_make_timeout(timeout, stream=True)) as client:
                    async with client.stream(
                        "POST", OPENROUTER_BASE_URL, headers=headers, json=body
                    ) as response:
                        if response.status_code == 429:
                            _KEY_POOL.mark_rate_limited(key)
                            delay = RETRY_BASE_DELAY * (2 ** attempt)
                            await asyncio.sleep(delay)
                            last_exc = httpx.HTTPStatusError(
                                f"429 Too Many Requests (key rotated, attempt {attempt+1})",
                                request=response.request, response=response,
                            )
                            continue
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if not line.startswith("data: "):
                                continue
                            payload = line[6:].strip()
                            if payload == "[DONE]":
                                return
                            try:
                                chunk = _json.loads(payload)
                                delta = (
                                    chunk.get("choices", [{}])[0]
                                    .get("delta", {})
                                )
                                content = delta.get("content", "")
                                # Handle multimodal content (list of parts)
                                if isinstance(content, list):
                                    for part in content:
                                        if isinstance(part, dict):
                                            if part.get("type") == "text":
                                                text = part.get("text", "")
                                                if text:
                                                    yield text
                                            elif part.get("type") == "image_url":
                                                url = part.get("image_url", {}).get("url", "")
                                                if url and image_collector is not None:
                                                    image_collector.append(url)
                                elif isinstance(content, str) and content:
                                    yield content
                            except (ValueError, KeyError, IndexError):
                                continue
                        return  # stream finished cleanly
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    _KEY_POOL.mark_rate_limited(key)
                    delay = RETRY_BASE_DELAY * (2 ** attempt)
                    await asyncio.sleep(delay)
                    last_exc = e
                    continue
                raise
        if last_exc:
            raise last_exc
