# api/auth.py
"""
Supabase JWT authentication dependency for FastAPI.

Validates tokens by calling the Supabase /auth/v1/user endpoint.
This works regardless of JWT signing algorithm (HS256, ES256, etc.)
and requires no local secret management.

Falls back to a fixed "dev-user" when SUPABASE_URL is not configured.
"""

import os
import time
import httpx
from fastapi import HTTPException, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")

_bearer = HTTPBearer(auto_error=False)

# Simple in-memory cache: token -> (user_dict, expiry_timestamp)
_token_cache: dict[str, tuple[dict, float]] = {}
_CACHE_TTL = 300  # seconds — token validity window before re-checking


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Security(_bearer),
) -> dict:
    """
    Validate a Supabase access token and return the user payload.
    Falls back to a dev-user when SUPABASE_URL is not configured.
    """
    if not SUPABASE_URL:
        return {"id": "dev-user", "email": "dev@local"}

    if not credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")

    token = credentials.credentials

    # Return cached result if still fresh
    now = time.time()
    if token in _token_cache:
        user, expiry = _token_cache[token]
        if now < expiry:
            return user

    # Ask Supabase to validate the token
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={
                "Authorization": f"Bearer {token}",
                "apikey": SUPABASE_ANON_KEY,
            },
        )

    if r.status_code != 200:
        # Evict stale cache entry if present
        _token_cache.pop(token, None)
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    data = r.json()
    user = {"id": data["id"], "email": data.get("email", "")}
    _token_cache[token] = (user, now + _CACHE_TTL)
    return user

