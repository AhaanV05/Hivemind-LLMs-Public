# api/database.py
"""
MongoDB Atlas persistence layer for Übermensch.
All collections are user-scoped (every document carries user_id).

Collections:
  projects  — {id, user_id, name, created_at}
  chats     — {id, user_id, title, project_id, mode, code_mode,
                coder_model, selected_models, created_at}
  messages  — {id, chat_id, role, content, images, provenance,
                routing_plan, debate_log, metrics, created_at}
"""

import os
import uuid
from datetime import datetime, timezone
from typing import Any, List, Dict, Optional

import motor.motor_asyncio

MONGODB_URI = os.environ.get("MONGODB_URI", "")
MONGODB_DB = os.environ.get("MONGODB_DB", "hivemind")

_client: Optional[motor.motor_asyncio.AsyncIOMotorClient] = None
_db = None


def _get_db():
    global _client, _db
    if _db is None:
        if not MONGODB_URI:
            raise RuntimeError(
                "MONGODB_URI not set. Add it to your .env: "
                "MONGODB_URI=mongodb+srv://user:pass@cluster.mongodb.net/"
            )
        _client = motor.motor_asyncio.AsyncIOMotorClient(MONGODB_URI)
        _db = _client[MONGODB_DB]
    return _db


async def init_db():
    """Create indexes on startup."""
    db = _get_db()
    await db.projects.create_index([("user_id", 1), ("created_at", -1)])
    await db.chats.create_index([("user_id", 1), ("created_at", -1)])
    await db.chats.create_index([("project_id", 1)])
    await db.messages.create_index([("chat_id", 1), ("created_at", 1)])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return str(uuid.uuid4())


def _clean(doc: dict) -> dict:
    """Remove MongoDB internal _id field."""
    doc.pop("_id", None)
    return doc


# ─── Projects ───

async def list_projects(user_id: str) -> List[Dict]:
    db = _get_db()
    cursor = db.projects.find({"user_id": user_id}).sort("created_at", -1)
    return [_clean(d) async for d in cursor]


async def create_project(name: str, user_id: str) -> Dict:
    db = _get_db()
    doc = {"id": _new_id(), "user_id": user_id, "name": name, "created_at": _now()}
    await db.projects.insert_one({**doc, "_id": doc["id"]})
    return _clean(doc)


async def update_project(pid: str, name: str, user_id: str) -> Dict:
    db = _get_db()
    await db.projects.update_one(
        {"id": pid, "user_id": user_id}, {"$set": {"name": name}}
    )
    return {"id": pid, "name": name}


async def delete_project(pid: str, user_id: str):
    db = _get_db()
    await db.chats.update_many(
        {"project_id": pid, "user_id": user_id}, {"$set": {"project_id": None}}
    )
    await db.projects.delete_one({"id": pid, "user_id": user_id})


# ─── Chats ───

async def list_chats(user_id: str, project_id: Optional[str] = None) -> List[Dict]:
    db = _get_db()
    query: Dict = {"user_id": user_id}
    if project_id is not None:
        query["project_id"] = project_id
    cursor = db.chats.find(query).sort("created_at", -1)
    return [_clean(d) async for d in cursor]


async def create_chat(
    user_id: str,
    title: str = "New Chat",
    project_id: Optional[str] = None,
    mode: str = "auto",
    code_mode: bool = False,
    selected_models: Optional[List[Dict]] = None,
    coder_model: Optional[str] = None,
) -> Dict:
    db = _get_db()
    doc = {
        "id": _new_id(),
        "user_id": user_id,
        "title": title,
        "project_id": project_id,
        "mode": mode,
        "code_mode": code_mode,
        "coder_model": coder_model,
        "selected_models": selected_models or [],
        "created_at": _now(),
    }
    await db.chats.insert_one({**doc, "_id": doc["id"]})
    return _clean(doc)


async def get_chat(cid: str, user_id: str) -> Optional[Dict]:
    db = _get_db()
    chat = await db.chats.find_one({"id": cid, "user_id": user_id})
    if not chat:
        return None
    chat = _clean(chat)
    cursor = db.messages.find({"chat_id": cid}).sort("created_at", 1)
    chat["messages"] = [_clean(m) async for m in cursor]
    return chat


async def update_chat(cid: str, user_id: str, **kwargs) -> Optional[Dict]:
    db = _get_db()
    allowed = ("title", "project_id", "mode", "coder_model", "code_mode", "selected_models", "router_model", "max_words")
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if updates:
        await db.chats.update_one(
            {"id": cid, "user_id": user_id}, {"$set": updates}
        )
    return await get_chat(cid, user_id)


async def delete_chat(cid: str, user_id: str):
    db = _get_db()
    await db.messages.delete_many({"chat_id": cid})
    await db.chats.delete_one({"id": cid, "user_id": user_id})


# ─── Messages ───

async def add_message(
    chat_id: str,
    role: str,
    content: str,
    images: Optional[List[str]] = None,
    provenance: Optional[Any] = None,
    routing_plan: Optional[Dict] = None,
    debate_log: Optional[List] = None,
    metrics: Optional[Dict] = None,
) -> Dict:
    db = _get_db()
    doc = {
        "id": _new_id(),
        "chat_id": chat_id,
        "role": role,
        "content": content,
        "images": images or [],
        "provenance": provenance or {},
        "routing_plan": routing_plan or {},
        "debate_log": debate_log or [],
        "metrics": metrics or {},
        "created_at": _now(),
    }
    await db.messages.insert_one({**doc, "_id": doc["id"]})
    return _clean(doc)


async def get_chat_history(chat_id: str, limit: int = 20) -> List[Dict]:
    db = _get_db()
    cursor = (
        db.messages
        .find({"chat_id": chat_id}, {"role": 1, "content": 1, "_id": 0})
        .sort("created_at", -1)
        .limit(limit)
    )
    rows = [r async for r in cursor]
    return list(reversed(rows))


async def delete_messages_from(chat_id: str, message_id: str):
    """Delete a message and all messages after it (by created_at)."""
    db = _get_db()
    msg = await db.messages.find_one({"id": message_id, "chat_id": chat_id})
    if not msg:
        return 0
    result = await db.messages.delete_many({
        "chat_id": chat_id,
        "created_at": {"$gte": msg["created_at"]},
    })
    return result.deleted_count
