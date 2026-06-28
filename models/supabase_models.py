# models/supabase_models.py
"""
Supabase-backed model storage for Übermensch.

Stores the full OpenRouter model catalog in a Supabase table.
Provides CRUD operations and sync logic.
"""

import os
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional

import httpx

log = logging.getLogger(__name__)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")

TABLE = "openrouter_models"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

DEFAULT_CONTEXT_WINDOW = 100_000


def _get_supabase_headers(use_service_key: bool = False) -> Dict[str, str]:
    key = SUPABASE_SERVICE_KEY if (use_service_key and SUPABASE_SERVICE_KEY) else SUPABASE_ANON_KEY
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def _supabase_rest_url(table: str) -> str:
    return f"{SUPABASE_URL}/rest/v1/{table}"


def _get_openrouter_key() -> str:
    keys = os.environ.get("OPENROUTER_API_KEYS", "")
    if keys:
        return keys.split(",")[0].strip()
    return os.environ.get("OPENROUTER_API_KEY", "").strip()


def _is_configured() -> bool:
    return bool(SUPABASE_URL and SUPABASE_ANON_KEY)


# ─── Fetch from OpenRouter ─────────────────────────────────────────────────

async def fetch_openrouter_catalog() -> List[Dict]:
    """Fetch the full model catalog from OpenRouter API."""
    key = _get_openrouter_key()
    if not key:
        raise RuntimeError("No OpenRouter API key configured.")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(OPENROUTER_MODELS_URL, headers=headers)
        r.raise_for_status()
        data = r.json()
    return data.get("data", [])


def _transform_model(m: Dict) -> Dict:
    """Transform an OpenRouter API model object into our DB row format."""
    mid = m.get("id", "")
    provider = mid.split("/")[0] if "/" in mid else "unknown"
    architecture = m.get("architecture", {})
    top_provider = m.get("top_provider", {})
    pricing = m.get("pricing", {})

    return {
        "model_id": mid,
        "name": m.get("name", mid),
        "provider": provider,
        "context_length": m.get("context_length", DEFAULT_CONTEXT_WINDOW),
        "max_completion_tokens": top_provider.get("max_completion_tokens"),
        "input_modalities": architecture.get("input_modalities", ["text"]),
        "output_modalities": architecture.get("output_modalities", ["text"]),
        "tokenizer": architecture.get("tokenizer"),
        "pricing_prompt": pricing.get("prompt"),
        "pricing_completion": pricing.get("completion"),
        "description": m.get("description", ""),
        "knowledge_cutoff": m.get("knowledge_cutoff"),
        "expiration_date": m.get("expiration_date"),
        "supported_parameters": m.get("supported_parameters", []),
        "is_deprecated": bool(m.get("expiration_date")),
        "created_at_openrouter": m.get("created"),
    }


# ─── Supabase CRUD ─────────────────────────────────────────────────────────

async def upsert_models(models: List[Dict]) -> int:
    """Upsert transformed model rows into Supabase. Returns count upserted."""
    if not _is_configured():
        log.warning("Supabase not configured — skipping upsert")
        return 0

    rows = [_transform_model(m) for m in models]
    # Add sync timestamp
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        row["last_synced_at"] = now

    # Supabase REST API upsert (uses ON CONFLICT on model_id)
    url = _supabase_rest_url(TABLE)
    headers = _get_supabase_headers(use_service_key=True)
    headers["Prefer"] = "resolution=merge-duplicates,return=minimal"

    # Batch in chunks of 500 to stay under payload limits
    count = 0
    batch_size = 500
    async with httpx.AsyncClient(timeout=60) as client:
        for i in range(0, len(rows), batch_size):
            batch = rows[i : i + batch_size]
            r = await client.post(url, headers=headers, json=batch)
            r.raise_for_status()
            count += len(batch)

    log.info("Upserted %d models into Supabase", count)
    return count


async def get_all_models(
    text_only: bool = True,
    exclude_deprecated: bool = True,
) -> List[Dict]:
    """Fetch all models from Supabase."""
    if not _is_configured():
        return []

    url = _supabase_rest_url(TABLE)
    headers = _get_supabase_headers()

    # Build query params
    params = {"order": "created_at_openrouter.desc.nullsfirst", "limit": "5000"}
    filters = []
    if exclude_deprecated:
        filters.append("is_deprecated=eq.false")
    if text_only:
        filters.append("output_modalities=cs.{text}")
    if filters:
        params["and"] = f"({','.join(filters)})" if len(filters) > 1 else None
        # Use individual filter params instead
    # Simpler approach: chain filters as query params
    query_parts = []
    if exclude_deprecated:
        query_parts.append("is_deprecated=eq.false")
    if text_only:
        query_parts.append("output_modalities=cs.{text}")

    async with httpx.AsyncClient(timeout=20) as client:
        full_url = url + "?" + "&".join(
            [f"order=created_at_openrouter.desc.nullsfirst", "limit=5000"]
            + query_parts
        )
        r = await client.get(full_url, headers=headers)
        r.raise_for_status()
        return r.json()


async def search_models_db(query: str, limit: int = 20) -> List[Dict]:
    """Search models in Supabase by name or model_id."""
    if not _is_configured():
        return []

    url = _supabase_rest_url(TABLE)
    headers = _get_supabase_headers()

    # Use ilike for case-insensitive search on name and model_id
    q = query.replace("%", "").replace("_", "")  # sanitize
    pattern = f"*{q}*"

    async with httpx.AsyncClient(timeout=15) as client:
        full_url = (
            f"{url}?or=(name.ilike.{pattern},model_id.ilike.{pattern})"
            f"&is_deprecated=eq.false"
            f"&output_modalities=cs.{{text}}"
            f"&order=created_at_openrouter.desc.nullsfirst"
            f"&limit={limit}"
        )
        r = await client.get(full_url, headers=headers)
        r.raise_for_status()
        return r.json()


async def get_model_by_id(model_id: str) -> Optional[Dict]:
    """Get a single model by its OpenRouter ID."""
    if not _is_configured():
        return None

    url = _supabase_rest_url(TABLE)
    headers = _get_supabase_headers()

    async with httpx.AsyncClient(timeout=10) as client:
        full_url = f"{url}?model_id=eq.{model_id}&limit=1"
        r = await client.get(full_url, headers=headers)
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None


async def get_context_window_map() -> Dict[str, int]:
    """Build {model_id: context_length} map from all models in Supabase."""
    models = await get_all_models(text_only=False, exclude_deprecated=False)
    return {
        m["model_id"]: m.get("context_length", DEFAULT_CONTEXT_WINDOW)
        for m in models
    }


async def get_model_count() -> int:
    """Get total model count from Supabase."""
    if not _is_configured():
        return 0

    url = _supabase_rest_url(TABLE)
    headers = _get_supabase_headers()
    headers["Prefer"] = "count=exact"

    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.head(
            f"{url}?is_deprecated=eq.false",
            headers=headers,
        )
        r.raise_for_status()
        # Count is in content-range header
        cr = r.headers.get("content-range", "")
        if "/" in cr:
            return int(cr.split("/")[1])
    return 0


# ─── Sync Logic ─────────────────────────────────────────────────────────────

async def sync_from_openrouter() -> Dict:
    """
    Full sync: fetch from OpenRouter API → upsert into Supabase.
    Returns stats dict.
    """
    log.info("Starting OpenRouter → Supabase model sync...")
    catalog = await fetch_openrouter_catalog()
    count = await upsert_models(catalog)
    log.info("Sync complete: %d models from API, %d upserted", len(catalog), count)
    return {
        "fetched": len(catalog),
        "upserted": count,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
