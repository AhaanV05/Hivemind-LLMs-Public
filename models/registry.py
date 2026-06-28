# models/registry.py
"""
Dynamic model registry — Supabase-backed with OpenRouter sync.

Primary store: Supabase `openrouter_models` table.
On startup: syncs OpenRouter API → Supabase (if stale).
Weekly background task keeps the catalog fresh.

No hardcoded model IDs, names, or context windows.
No auto-select — users always pick their own 1-5 models.
"""

import os
import time
import asyncio
import logging
from typing import Dict, List, Optional

from models.supabase_models import (
    sync_from_openrouter,
    get_all_models,
    search_models_db,
    get_model_by_id,
    get_context_window_map,
    get_model_count,
    fetch_openrouter_catalog,
    upsert_models,
    _is_configured as supabase_configured,
)

log = logging.getLogger(__name__)

DEFAULT_CONTEXT_WINDOW = 100_000

# Sync interval: 7 days in seconds
SYNC_INTERVAL = int(os.environ.get("MODEL_SYNC_INTERVAL", str(7 * 24 * 3600)))

_last_sync: float = 0.0
_sync_lock = asyncio.Lock()
_weekly_task: Optional[asyncio.Task] = None


# ─── Sync ────────────────────────────────────────────────────────────────────

async def initial_sync() -> None:
    """Run on startup — sync if Supabase is empty or data is stale."""
    global _last_sync
    if not supabase_configured():
        log.warning("Supabase not configured — model registry unavailable")
        return
    try:
        count = await get_model_count()
        if count == 0:
            log.info("Supabase models table empty — running initial sync")
            await sync_from_openrouter()
            _last_sync = time.time()
        else:
            log.info("Supabase has %d models — skipping initial sync", count)
            _last_sync = time.time()
    except Exception as e:
        log.error("Initial model sync failed: %s", e)


async def _periodic_sync() -> None:
    """Background loop: sync every SYNC_INTERVAL seconds."""
    while True:
        await asyncio.sleep(SYNC_INTERVAL)
        async with _sync_lock:
            try:
                log.info("Running periodic model sync...")
                await sync_from_openrouter()
            except Exception as e:
                log.warning("Periodic sync failed: %s", e)


def start_weekly_sync() -> None:
    """Start the background weekly sync task."""
    global _weekly_task
    if _weekly_task is None or _weekly_task.done():
        _weekly_task = asyncio.create_task(_periodic_sync())
        log.info("Weekly model sync task started (interval=%ds)", SYNC_INTERVAL)


async def force_sync() -> Dict:
    """Force an immediate sync (for admin endpoint)."""
    global _last_sync
    async with _sync_lock:
        result = await sync_from_openrouter()
        _last_sync = time.time()
        return result


# ─── Public API ──────────────────────────────────────────────────────────────

def _row_to_model(row: Dict) -> Dict:
    """Transform a Supabase row into the model dict the frontend/orchestrator expects."""
    return {
        "id": row["model_id"],
        "name": row.get("name", row["model_id"]),
        "provider": row.get("provider", "unknown"),
        "context_length": row.get("context_length", DEFAULT_CONTEXT_WINDOW),
        "max_completion_tokens": row.get("max_completion_tokens"),
        "pricing_prompt": row.get("pricing_prompt"),
        "pricing_completion": row.get("pricing_completion"),
        "description": row.get("description", ""),
        "input_modalities": row.get("input_modalities", ["text"]),
        "output_modalities": row.get("output_modalities", ["text"]),
        "supported_parameters": row.get("supported_parameters", []),
    }


async def get_all_available_models() -> List[Dict]:
    """All non-deprecated text models from Supabase."""
    rows = await get_all_models(text_only=True, exclude_deprecated=True)
    return [_row_to_model(r) for r in rows]


async def search_models(query: str, limit: int = 20) -> List[Dict]:
    """Search models by name/id in Supabase."""
    rows = await search_models_db(query, limit=limit)
    return [_row_to_model(r) for r in rows]


async def get_context_window(model_id: str) -> int:
    """Context window for a specific model."""
    row = await get_model_by_id(model_id)
    if row:
        return row.get("context_length", DEFAULT_CONTEXT_WINDOW)
    # Fuzzy: strip :free, :beta suffixes
    base = model_id.split(":")[0]
    if base != model_id:
        row = await get_model_by_id(base)
        if row:
            return row.get("context_length", DEFAULT_CONTEXT_WINDOW)
    return DEFAULT_CONTEXT_WINDOW


async def get_all_context_windows() -> Dict[str, int]:
    """Full {model_id: context_length} map."""
    return await get_context_window_map()


async def get_model_info(model_id: str) -> Optional[Dict]:
    """Get full model data."""
    row = await get_model_by_id(model_id)
    return _row_to_model(row) if row else None
