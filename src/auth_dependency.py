"""Shared FastAPI authentication dependency for feature routers.

This module mirrors the primary API's signed-JWT identity contract without
importing the application module (which would create a router import cycle).
It fails closed when the deployment secret is absent.
"""
from __future__ import annotations

import os

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt


ALGORITHM = "HS256"
bearer_scheme = HTTPBearer(auto_error=False)
AUTH_CHALLENGE_HEADERS = {"WWW-Authenticate": "Bearer"}


def _require_secret() -> str:
    value = (os.getenv("SECRET_KEY") or "").strip()
    if not value:
        raise RuntimeError(
            "SECRET_KEY is not set. Configure it in the environment; "
            "EVA will not authenticate tokens with a built-in secret."
        )
    return value


def _demo_auth_enabled() -> bool:
    environment = (os.getenv("EVA_ENV") or "production").strip().lower()
    explicitly_enabled = (
        os.getenv("EVA_ALLOW_DEMO_AUTH", "").strip().lower() == "true"
    )
    return explicitly_enabled and environment in {"development", "dev", "local"}


def get_user_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> str:
    """Return the verified JWT subject or reject the request with HTTP 401."""
    if credentials is None:
        raise HTTPException(status_code=401, detail="Not authenticated", headers=AUTH_CHALLENGE_HEADERS,)

    token = credentials.credentials
    if token.startswith(("offline_", "apple_demo_", "google_", "demo_")):
        if _demo_auth_enabled():
            return "demo_user"
        raise HTTPException(status_code=401, detail="Demo authentication disabled", headers=AUTH_CHALLENGE_HEADERS,)

    try:
        payload = jwt.decode(token, _require_secret(), algorithms=[ALGORITHM])
    except RuntimeError:
        raise
    except JWTError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired token", headers=AUTH_CHALLENGE_HEADERS,
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=401, detail="Invalid token payload", headers=AUTH_CHALLENGE_HEADERS,)

    # JWTGuard.generate_token() historically issues the user_id claim;
    # accept it alongside the standard JWT subject claim.
    user_id = payload.get("user_id") or payload.get("sub")
    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(
            status_code=401,
            detail="Invalid token payload",
            headers=AUTH_CHALLENGE_HEADERS,
        )
    return user_id
