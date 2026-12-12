"""FastAPI authentication dependency backed by EVA's existing JWT guard.

The dependency fails closed: missing, malformed, expired, or unverifiable bearer
credentials are rejected and no identity is accepted from request parameters.
"""
from typing import Optional

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .security.jwt_guard import JWTGuard

_bearer = HTTPBearer(auto_error=False)
_jwt_guard = JWTGuard()


def get_user_id(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> str:
    """Return the authenticated JWT user ID or raise HTTP 401."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    verified = _jwt_guard.verify_token(credentials.credentials)
    if not verified.get("valid"):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = verified.get("data")
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token payload",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id = payload.get("user_id") or payload.get("sub")
    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(
            status_code=401,
            detail="Authentication token has no user identity",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user_id.strip()
