# adapters/openai_adapter.py
import os
import httpx
import asyncio

OPENAI_KEY = os.environ.get("OPENAI_API_KEY", None)

class OpenAIAdapter:
    def __init__(self, model="gpt-4o-mini", domains=None):
        self.model = model
        self.domains = domains or []
        self.api_key = OPENAI_KEY

    async def call(self, prompt: str, max_tokens: int = 768, timeout: int = 12):
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY not set")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        body = {
            "model": self.model,
            "messages": [{"role":"user","content": prompt}],
            "max_tokens": max_tokens
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post("https://api.openai.com/v1/chat/completions", headers=headers, json=body)
            r.raise_for_status()
            data = r.json()
            # extract assistant text
            text = ""
            try:
                text = "".join([choice['message']['content'] for choice in data['choices']])
            except Exception:
                text = data.get('choices', [{}])[0].get('message', {}).get('content', '')
            return {"text": text, "raw": data, "confidence": None}
