# adapters/anthropic_adapter.py
import os
import httpx

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", None)

class AnthropicAdapter:
    def __init__(self, model="claude-v1", domains=None):
        self.model = model
        self.api_key = ANTHROPIC_KEY

    async def call(self, prompt: str, max_tokens: int = 768, timeout: int = 12):
        if not self.api_key:
            raise RuntimeError("ANTHROPIC_API_KEY not set")
        headers = {
            "x-api-key": self.api_key,
            "Content-Type": "application/json"
        }
        body = {
            "model": self.model,
            "prompt": prompt,
            "max_tokens_to_sample": max_tokens
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post("https://api.anthropic.com/v1/complete", headers=headers, json=body)
            r.raise_for_status()
            data = r.json()
            text = data.get("completion", "")
            return {"text": text, "raw": data, "confidence": None}
