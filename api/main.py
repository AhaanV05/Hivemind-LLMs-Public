# api/main.py
"""
Übermensch REST API — Full backend for chat, projects, and model management.
"""

import os
import json
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from api.database import (
    init_db, list_projects, create_project, update_project, delete_project,
    list_chats, create_chat, get_chat, update_chat, delete_chat,
    add_message, get_chat_history, delete_messages_from,
)
from api.auth import get_current_user
from orchestrator.orchestrator import Orchestrator
from models.registry import (
    get_all_available_models,
    search_models,
    initial_sync,
    start_weekly_sync,
    force_sync,
)

app = FastAPI(title="Übermensch")
orch = Orchestrator()

# Initialize DB on startup
@app.on_event("startup")
async def startup():
    await init_db()
    await initial_sync()  # sync OpenRouter → Supabase if empty
    start_weekly_sync()   # background task: re-sync weekly

# ─── Serve Frontend ───
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"

@app.get("/")
async def root():
    return FileResponse(str(FRONTEND_DIR / "index.html"))

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# ─── Public config (safe to expose — Supabase anon key is designed to be public) ───

@app.get("/api/config")
async def api_config():
    supabase_url = os.environ.get("SUPABASE_URL", "")
    return {
        "supabase_url": supabase_url,
        "supabase_anon_key": os.environ.get("SUPABASE_ANON_KEY", ""),
        "auth_enabled": bool(supabase_url),
    }


# ─── Pydantic Models ───

class ProjectCreate(BaseModel):
    name: str

class ProjectUpdate(BaseModel):
    name: str

class ChatCreate(BaseModel):
    title: str = "New Chat"
    project_id: Optional[str] = None

class ChatUpdate(BaseModel):
    title: Optional[str] = None
    project_id: Optional[str] = None
    mode: Optional[str] = None
    code_mode: Optional[bool] = None
    coder_model: Optional[str] = None
    router_model: Optional[str] = None
    selected_models: Optional[List[dict]] = None
    max_words: Optional[int] = None

class MessageSend(BaseModel):
    content: str
    images: Optional[List[str]] = None
    files: Optional[List[dict]] = None  # [{name, type, data (base64 data-url)}]


# ─── Model Endpoints ───

@app.get("/api/models")
async def api_models_list():
    """All available text models from the catalog."""
    return await get_all_available_models()

@app.get("/api/models/search")
async def api_models_search(q: str = ""):
    if not q.strip():
        return await get_all_available_models()
    return await search_models(q.strip())

@app.post("/api/models/sync")
async def api_models_sync(user=Depends(get_current_user)):
    """Force re-sync from OpenRouter (admin action)."""
    result = await force_sync()
    return result


# ─── Project Endpoints ───

@app.get("/api/projects")
async def api_list_projects(user=Depends(get_current_user)):
    return await list_projects(user["id"])

@app.post("/api/projects")
async def api_create_project(body: ProjectCreate, user=Depends(get_current_user)):
    return await create_project(body.name, user["id"])

@app.put("/api/projects/{pid}")
async def api_update_project(pid: str, body: ProjectUpdate, user=Depends(get_current_user)):
    return await update_project(pid, body.name, user["id"])

@app.delete("/api/projects/{pid}")
async def api_delete_project(pid: str, user=Depends(get_current_user)):
    await delete_project(pid, user["id"])
    return {"ok": True}


# ─── Chat Endpoints ───

@app.get("/api/chats")
async def api_list_chats(project_id: Optional[str] = None, user=Depends(get_current_user)):
    return await list_chats(user["id"], project_id)

@app.post("/api/chats")
async def api_create_chat(body: ChatCreate, user=Depends(get_current_user)):
    return await create_chat(user_id=user["id"], title=body.title, project_id=body.project_id)

@app.get("/api/chats/{cid}")
async def api_get_chat(cid: str, user=Depends(get_current_user)):
    chat = await get_chat(cid, user["id"])
    if not chat:
        raise HTTPException(404, "Chat not found")
    return chat

@app.put("/api/chats/{cid}")
async def api_update_chat(cid: str, body: ChatUpdate, user=Depends(get_current_user)):
    # exclude_unset so explicit null (e.g. project_id=null) is preserved
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(400, "No fields to update")
    result = await update_chat(cid, user["id"], **updates)
    if not result:
        raise HTTPException(404, "Chat not found")
    return result

@app.delete("/api/chats/{cid}")
async def api_delete_chat(cid: str, user=Depends(get_current_user)):
    await delete_chat(cid, user["id"])
    return {"ok": True}

@app.delete("/api/chats/{cid}/messages/{mid}/from")
async def api_delete_messages_from(cid: str, mid: str, user=Depends(get_current_user)):
    """Delete a message and all subsequent messages (for edit/retry)."""
    chat = await get_chat(cid, user["id"])
    if not chat:
        raise HTTPException(404, "Chat not found")
    deleted = await delete_messages_from(cid, mid)
    return {"ok": True, "deleted": deleted}


# ─── Message / Chat Endpoint ───

@app.post("/api/chats/{cid}/message")
async def api_send_message(cid: str, body: MessageSend, user=Depends(get_current_user)):
    chat = await get_chat(cid, user["id"])
    if not chat:
        raise HTTPException(404, "Chat not found")

    # Save user message
    await add_message(
        chat_id=cid,
        role="user",
        content=body.content,
        images=body.images,
    )

    # Auto-title on first message
    if chat["title"] == "New Chat":
        short = body.content[:50] + ("..." if len(body.content) > 50 else "")
        await update_chat(cid, user["id"], title=short)

    # Build settings from chat config
    settings = {
        "code_mode": chat.get("code_mode", False),
        "coder_model": chat.get("coder_model"),
        "router_model": chat.get("router_model"),
        "selected_models": chat.get("selected_models", []),
        "max_words": chat.get("max_words", 500),
    }

    # Get conversation history for context
    history = await get_chat_history(cid, limit=20)

    # Process through orchestrator
    try:
        result = await orch.process(
            content=body.content,
            images=body.images,
            settings=settings,
            history=history,
        )
    except Exception as e:
        result = {
            "content": f"Error processing request: {e}",
            "routing_plan": {},
            "provenance": [],
            "debate_log": [],
            "metrics": {},
        }

    # Save assistant response
    msg = await add_message(
        chat_id=cid,
        role="assistant",
        content=result.get("content", ""),
        provenance=result.get("provenance", []),
        routing_plan=result.get("routing_plan", {}),
        debate_log=result.get("debate_log", []),
        metrics=result.get("metrics", {}),
    )

    return msg


# ─── Streaming (SSE) Endpoint ───

@app.post("/api/chats/{cid}/stream")
async def api_stream_message(cid: str, body: MessageSend, user=Depends(get_current_user)):
    chat = await get_chat(cid, user["id"])
    if not chat:
        raise HTTPException(404, "Chat not found")

    # Save user message
    await add_message(
        chat_id=cid,
        role="user",
        content=body.content,
        images=body.images,
    )

    # Auto-title on first message
    if chat["title"] == "New Chat":
        short = body.content[:50] + ("..." if len(body.content) > 50 else "")
        await update_chat(cid, user["id"], title=short)

    settings = {
        "code_mode": chat.get("code_mode", False),
        "coder_model": chat.get("coder_model"),
        "router_model": chat.get("router_model"),
        "selected_models": chat.get("selected_models", []),
        "max_words": chat.get("max_words", 500),
    }
    history = await get_chat_history(cid, limit=20)

    async def event_generator():
        full_result = None
        try:
            async for event in orch.process_stream(
                content=body.content,
                images=body.images,
                files=body.files,
                settings=settings,
                history=history,
            ):
                if event.get("type") == "meta":
                    full_result = event.get("data", {})
                yield f"data: {json.dumps(event)}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            full_result = {
                "content": f"Error processing request: {e}",
                "routing_plan": {},
                "provenance": [],
                "debate_log": [],
                "metrics": {},
            }

        # Save assistant response after streaming completes
        if full_result:
            msg = await add_message(
                chat_id=cid,
                role="assistant",
                content=full_result.get("content", ""),
                provenance=full_result.get("provenance", []),
                routing_plan=full_result.get("routing_plan", {}),
                debate_log=full_result.get("debate_log", []),
                metrics=full_result.get("metrics", {}),
            )
            yield f"data: {json.dumps({'type': 'saved', 'message_id': str(msg.get('id', ''))})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ─── Health ───

@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "router_model": os.environ.get("ROUTER_MODEL", "google/gemma-4-31b-it"),
        "auth_enabled": bool(os.environ.get("SUPABASE_JWT_SECRET", "")),
    }
