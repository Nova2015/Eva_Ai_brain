"""
EVA Support Center â€” Slice 1: support tickets
=============================================
POST /api/support/ticket    â€” create a ticket (validated, 422 field errors)
GET  /api/support/tickets   â€” list tickets for an email (query param, NOT path)

Storage: the same Supabase Postgres the pgvector RAG code uses (DATABASE_URL).
The connection pattern below is a deliberate copy of hybrid_rag_v2._get_db
(psycopg2 + autocommit + liveness check + reconnect) rather than an import:
importing hybrid_rag_v2 drags in the whole embedding stack, and support must
keep working even if RAG dependencies are broken.

No fake success: a failed insert returns 500 with the error detail, never 200.
"""

import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from jose import JWTError, jwt

logger = logging.getLogger(__name__)

try:
    import psycopg2
    PG_AVAILABLE = True
except ImportError:
    psycopg2 = None
    PG_AVAILABLE = False
    logger.warning("psycopg2 not installed â€” support tickets unavailable")

DATABASE_URL = os.getenv("DATABASE_URL", "")

router = APIRouter()

CATEGORIES = {"bug_report", "billing_issue", "feature_request", "technical_support", "account_support"}
DESC_MIN, DESC_MAX = 20, 5000
_support_security = HTTPBearer(auto_error=False)

def _get_authenticated_email(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_support_security)
) -> str:
    if not creds:
        raise HTTPException(status_code=401, detail="Authentication required")

    secret = (os.getenv("SECRET_KEY") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Authentication is not configured")

    try:
        payload = jwt.decode(creds.credentials, secret, algorithms=["HS256"])
        email = str(payload.get("email") or payload.get("sub") or "").strip().lower()

        if not email or email == "anonymous":
            raise HTTPException(status_code=401, detail="Authenticated email is missing")

        return email
    except HTTPException:
        raise
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired authentication token")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid authentication token")


_conn = None


def _get_db():
    """Same connection pattern as hybrid_rag_v2._get_db (minus pgvector registration)."""
    global _conn
    if not PG_AVAILABLE or not DATABASE_URL:
        if not DATABASE_URL:
            logger.error("DATABASE_URL is not set â€” cannot connect to Supabase")
        return None
    try:
        if _conn is None or _conn.closed:
            _conn = psycopg2.connect(DATABASE_URL)
            _conn.autocommit = True
            logger.info("âœ… Support routes connected to Supabase Postgres")
        else:
            with _conn.cursor() as cur:  # cheap liveness check; reconnect if dropped
                cur.execute("SELECT 1")
        return _conn
    except Exception as e:
        logger.error(f"Postgres connect failed: {e}")
        try:
            _conn = psycopg2.connect(DATABASE_URL)
            _conn.autocommit = True
            return _conn
        except Exception as e2:
            logger.error(f"Postgres reconnect failed: {e2}")
            return None


class TicketCreate(BaseModel):
    name: str = ""
    email: str = ""
    subject: str = ""
    category: str = ""
    description: str = ""


_TICKET_COLS = "id, user_email, name, subject, category, description, status, created_at, updated_at"


def _row_to_ticket(row):
    return {
        "id": str(row[0]),
        "user_email": row[1],
        "name": row[2],
        "subject": row[3],
        "category": row[4],
        "description": row[5],
        "status": row[6],
        "created_at": row[7].isoformat() if row[7] else None,
        "updated_at": row[8].isoformat() if row[8] else None,
    }


def _validate(body: TicketCreate):
    """Field-level validation errors, all collected in one pass."""
    errors = []
    if not (body.name or "").strip():
        errors.append({"field": "name", "error": "name is required"})
    email = (body.email or "").strip()
    if not email:
        errors.append({"field": "email", "error": "email is required"})
    elif "@" not in email or "." not in email.split("@")[-1]:
        errors.append({"field": "email", "error": "email is not valid"})
    if not (body.subject or "").strip():
        errors.append({"field": "subject", "error": "subject is required"})
    if not (body.category or "").strip():
        errors.append({"field": "category", "error": "category is required"})
    elif body.category not in CATEGORIES:
        errors.append({"field": "category", "error": f"category must be one of: {', '.join(sorted(CATEGORIES))}"})
    desc = (body.description or "").strip()
    if not desc:
        errors.append({"field": "description", "error": "description is required"})
    elif not (DESC_MIN <= len(desc) <= DESC_MAX):
        errors.append({"field": "description", "error": f"description must be {DESC_MIN}-{DESC_MAX} characters (got {len(desc)})"})
    return errors


@router.post("/api/support/ticket")
async def create_ticket(body: TicketCreate):
    errors = _validate(body)
    if errors:
        raise HTTPException(status_code=422, detail={"errors": errors})

    conn = _get_db()
    if conn is None:
        raise HTTPException(status_code=500, detail="Database unavailable â€” ticket was NOT saved")
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO support_tickets (user_email, name, subject, category, description) "
                f"VALUES (%s, %s, %s, %s, %s) RETURNING {_TICKET_COLS}",
                (body.email.strip(), body.name.strip(), body.subject.strip(),
                 body.category, body.description.strip()),
            )
            row = cur.fetchone()
        return {"ok": True, "ticket": _row_to_ticket(row)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Ticket insert failed: {e}")
        raise HTTPException(status_code=500, detail=f"Ticket insert failed: {e}")


@router.get("/api/support/tickets")
async def list_tickets(email: str = Depends(_get_authenticated_email)):
    conn = _get_db()
    if conn is None:
        raise HTTPException(status_code=500, detail="Database unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_TICKET_COLS} FROM support_tickets "
                f"WHERE user_email = %s ORDER BY created_at DESC LIMIT 50",
                (email.strip(),),
            )
            rows = cur.fetchall()
        tickets = [_row_to_ticket(r) for r in rows]
        return {"ok": True, "count": len(tickets), "tickets": tickets}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Ticket query failed: {e}")
        raise HTTPException(status_code=500, detail=f"Ticket query failed: {e}")
# ============================================================
# EVA Support Gmail â€” Slice 2: OAuth + encrypted local storage
# ============================================================

import base64
import json
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet



SUPPORT_GMAIL_ADDRESS = os.getenv(
    "SUPPORT_GMAIL_ADDRESS",
    "evaaidashbord@gmail.com",
).strip()

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_GMAIL_REDIRECT_URI = os.getenv(
    "GOOGLE_GMAIL_REDIRECT_URI",
    "http://127.0.0.1:8000/api/integrations/gmail/callback",
).strip()

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

GMAIL_TOKEN_ENCRYPTION_KEY = os.getenv(
    "EVA_GMAIL_TOKEN_ENCRYPTION_KEY",
    "",
).strip()

GMAIL_STATE_SECRET = os.getenv("SECRET_KEY", "").strip()
GMAIL_STATE_ALGORITHM = "HS256"


def _gmail_config_errors():
    errors = []
    if not GOOGLE_CLIENT_ID:
        errors.append("GOOGLE_CLIENT_ID is missing")
    if not GOOGLE_CLIENT_SECRET:
        errors.append("GOOGLE_CLIENT_SECRET is missing")
    if not GOOGLE_GMAIL_REDIRECT_URI:
        errors.append("GOOGLE_GMAIL_REDIRECT_URI is missing")
    if not GMAIL_TOKEN_ENCRYPTION_KEY:
        errors.append("EVA_GMAIL_TOKEN_ENCRYPTION_KEY is missing")
    if not GMAIL_STATE_SECRET:
        errors.append("SECRET_KEY is missing")
    if not SUPPORT_GMAIL_ADDRESS:
        errors.append("SUPPORT_GMAIL_ADDRESS is missing")
    return errors


def _gmail_fernet():
    if not GMAIL_TOKEN_ENCRYPTION_KEY:
        raise RuntimeError("EVA_GMAIL_TOKEN_ENCRYPTION_KEY is missing")
    return Fernet(GMAIL_TOKEN_ENCRYPTION_KEY.encode("utf-8"))


def _supabase_gmail_config():
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_KEY", "").strip()
    if not url or not key:
        raise RuntimeError("Supabase storage is not configured")
    return url, key


def _save_local_gmail_token(token_data: dict):
    encrypted = _gmail_fernet().encrypt(
        json.dumps(token_data, separators=(",", ":")).encode("utf-8")
    ).decode("utf-8")

    now = datetime.now(timezone.utc).isoformat()
    url, key = _supabase_gmail_config()

    request = urllib.request.Request(
        f"{url}/rest/v1/support_gmail_tokens",
        data=json.dumps({
            "mailbox": SUPPORT_GMAIL_ADDRESS,
            "encrypted_token_data": encrypted,
            "created_at": now,
            "updated_at": now,
        }).encode("utf-8"),
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status >= 400:
                raise RuntimeError(
                    f"Supabase Gmail token save failed: HTTP {response.status}"
                )
    except urllib.error.HTTPError as e:
        logger.error(f"Supabase Gmail token save failed: HTTP {e.code}")
        raise RuntimeError("Supabase Gmail token save failed") from e
    except Exception as e:
        logger.error(f"Supabase Gmail token save failed: {e}")
        raise RuntimeError("Supabase Gmail token save failed") from e


def _load_local_gmail_token():
    url, key = _supabase_gmail_config()

    params = urllib.parse.urlencode({
        "select": "encrypted_token_data",
        "mailbox": f"eq.{SUPPORT_GMAIL_ADDRESS}",
        "limit": "1",
    })

    request = urllib.request.Request(
        f"{url}/rest/v1/support_gmail_tokens?{params}",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
        },
        method="GET",
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            rows = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        logger.error(f"Supabase Gmail token load failed: HTTP {e.code}")
        return None
    except Exception as e:
        logger.error(f"Supabase Gmail token load failed: {e}")
        return None

    if not rows:
        return None

    try:
        decrypted = _gmail_fernet().decrypt(
            rows[0]["encrypted_token_data"].encode("utf-8")
        ).decode("utf-8")
        return json.loads(decrypted)
    except Exception as e:
        logger.error(f"Gmail token decrypt failed: {e}")
        return None

def _gmail_oauth_state():
    if not GMAIL_STATE_SECRET:
        raise RuntimeError("SECRET_KEY is missing")

    payload = {
        "purpose": "support_gmail_oauth",
        "mailbox": SUPPORT_GMAIL_ADDRESS,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
    }

    return jwt.encode(
        payload,
        GMAIL_STATE_SECRET,
        algorithm=GMAIL_STATE_ALGORITHM,
    )


def _verify_gmail_oauth_state(state: str):
    if not state:
        raise ValueError("OAuth state is missing")

    payload = jwt.decode(
        state,
        GMAIL_STATE_SECRET,
        algorithms=[GMAIL_STATE_ALGORITHM],
    )

    if payload.get("purpose") != "support_gmail_oauth":
        raise ValueError("Invalid OAuth state purpose")

    if payload.get("mailbox") != SUPPORT_GMAIL_ADDRESS:
        raise ValueError("OAuth mailbox mismatch")

    return payload


def _google_token_exchange(code: str):
    form = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": GOOGLE_GMAIL_REDIRECT_URI,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        GOOGLE_TOKEN_URL,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        logger.error(f"Google token exchange failed: HTTP {e.code}: {body}")
        raise HTTPException(
            status_code=502,
            detail="Google OAuth token exchange failed",
        )
    except Exception as e:
        logger.error(f"Google token exchange failed: {e}")
        raise HTTPException(
            status_code=502,
            detail="Google OAuth token exchange failed",
        )

    if not data.get("access_token"):
        logger.error("Google OAuth response did not contain access_token")
        raise HTTPException(
            status_code=502,
            detail="Google OAuth response missing access token",
        )

    return data


@router.get("/api/support/gmail/auth-url")
async def support_gmail_auth_url():
    errors = _gmail_config_errors()
    if errors:
        raise HTTPException(
            status_code=500,
            detail={
                "message": "Gmail OAuth configuration incomplete",
                "errors": errors,
            },
        )

    state = _gmail_oauth_state()

    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_GMAIL_REDIRECT_URI,
        "response_type": "code",
        "scope": GMAIL_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }

    auth_url = (
        GOOGLE_AUTH_URL
        + "?"
        + urllib.parse.urlencode(params)
    )

    return {
        "ok": True,
        "mailbox": SUPPORT_GMAIL_ADDRESS,
        "scope": GMAIL_SCOPE,
        "auth_url": auth_url,
        "storage": "supabase_encrypted",
    }


@router.get("/api/integrations/gmail/callback")
async def support_gmail_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    if error:
        raise HTTPException(
            status_code=400,
            detail=f"Google OAuth denied: {error}",
        )

    if not code or not state:
        raise HTTPException(
            status_code=400,
            detail="Missing OAuth code or state",
        )

    try:
        _verify_gmail_oauth_state(state)
    except JWTError:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired Gmail OAuth state",
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e),
        )

    token_data = _google_token_exchange(code)

    if not token_data.get("refresh_token"):
        existing = _load_local_gmail_token()
        if existing and existing.get("refresh_token"):
            token_data["refresh_token"] = existing["refresh_token"]
        else:
            raise HTTPException(
                status_code=502,
                detail="Google OAuth did not return a refresh token",
            )

    token_data["stored_at"] = datetime.now(timezone.utc).isoformat()

    _save_local_gmail_token(token_data)

    return {
        "ok": True,
        "message": "EVA Support Gmail connected successfully",
        "mailbox": SUPPORT_GMAIL_ADDRESS,
        "storage": "supabase_encrypted",
        "scope": GMAIL_SCOPE,
    }


@router.get("/api/support/gmail/status")
async def support_gmail_status():
    errors = _gmail_config_errors()

    token_data = None
    if not errors:
        token_data = _load_local_gmail_token()

    return {
        "ok": True,
        "connected": bool(token_data and token_data.get("refresh_token")),
        "mailbox": SUPPORT_GMAIL_ADDRESS,
        "scope": GMAIL_SCOPE,
        "storage": "supabase_encrypted",
        "config_ready": not bool(errors),
        "config_errors": errors,
    }
