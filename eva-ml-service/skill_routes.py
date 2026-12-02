"""
EVA Skill Routes â€” Video-to-Skill (MVP)
=======================================
Drop-in FastAPI router. Added in app.py:

    from skill_routes import router as skill_router
    app.include_router(skill_router, prefix="/skill", tags=["Skill"])

Endpoint:
    POST /skill/from-video â€” upload a short screen recording, extract frames
                             (ffmpeg), analyze each with Gemini vision, and
                             aggregate into a structured, editable skill draft.

Runs on the HF Spaces ML service (NOT Render) â€” ffmpeg + vision are heavier
than Render's footprint. Follows the temp-file pattern from rag_routes_v2.py
(UPLOAD_DIR, size-limit check, try/finally cleanup with unlink).
"""

import os
import re
import json
import uuid
import shutil
import logging
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, UploadFile, File, HTTPException, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

logger = logging.getLogger(__name__)
router = APIRouter()
security = HTTPBearer(auto_error=False)

# â”€â”€ Config â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
UPLOAD_DIR = Path(os.getenv("EVA_UPLOAD_DIR", "/tmp/eva_uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

MAX_VIDEO_BYTES = 100 * 1024 * 1024          # 5GB â€” matches rag_routes_v2.py
MAX_VIDEO_SECONDS = 30                       # hard cap on recording length
FRAME_INTERVAL_SECONDS = int(os.getenv("SKILL_FRAME_INTERVAL", "2"))  # 1 frame / N sec
MAX_FRAMES = 15                              # safety cap (30s / 2s)
SUPPORTED_VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}

# Reuse the env-driven Gemini model decision (same approach as model_router.py).
GEMINI_MODEL = os.getenv("GEMINI_MODEL") or "gemini-3.5-flash"
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL") or "gemini-3.5-flash"

# Mirrors the VISION_SYSTEM_PROMPT pattern owned by Render's app.py / vision_agent.
FRAME_SYSTEM_PROMPT = (
    "You are EVA Vision Agent analyzing ONE frame from a short screen recording of a workflow. "
    "Describe concisely what is happening in THIS frame: the app/screen shown, the specific UI "
    "element in focus, and the apparent user action (click, type, navigate, select, open). "
    "Be factual and specific. Do not invent actions that are not visible. Reply in 1-2 sentences."
)

AGGREGATE_SYSTEM_PROMPT = (
    "You convert an ordered list of per-frame observations from a screen recording into a single "
    "reusable skill. Return STRICT JSON only (no markdown, no commentary) with exactly these keys:\n"
    '{"title": string, "description": string, "steps": [string], "tips": [string], "warnings": [string]}\n'
    "Rules: merge consecutive frames showing the same action into one step; keep steps imperative, "
    "ordered, and concrete; deduplicate; if something is unclear, omit it rather than inventing. "
    "tips and warnings may be empty arrays."
)


# â”€â”€ Auth (optional â€” reuse rag_routes_v2 pattern; user_id not required here) â”€â”€â”€â”€
def get_user_id(creds: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> str:
    if not creds:
        return "anonymous"
    try:
        from jose import jwt as jose_jwt
        # No fallback secret. The old default "eva-secret" accepted any token
        # signed with that literal; with the key absent this validates nothing
        # and the caller is anonymous â€” least privilege, not a forged identity.
        # SECRET_KEY must match the backend's for real tokens to verify, so it
        # has to be set in this service's environment too.
        secret = (os.getenv("SECRET_KEY") or "").strip()
        if not secret:
            return "anonymous"
        payload = jose_jwt.decode(creds.credentials, secret, algorithms=["HS256"])
        return payload.get("sub") or payload.get("email") or "user"
    except Exception:
        return "anonymous"


# â”€â”€ Capability checks â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))


def _vision_available() -> bool:
    return bool(os.getenv("GEMINI_API_KEY"))


# â”€â”€ ffmpeg helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _probe_duration(path: Path) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return float((out.stdout or "").strip())
    except Exception:
        return 0.0


def _extract_frames(path: Path, out_dir: Path) -> List[Path]:
    pattern = str(out_dir / "frame_%03d.jpg")
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(path),
         "-vf", f"fps=1/{max(1, FRAME_INTERVAL_SECONDS)}",
         "-frames:v", str(MAX_FRAMES),
         "-q:v", "3",
         pattern],
        capture_output=True, text=True, timeout=120,
    )
    return sorted(out_dir.glob("frame_*.jpg"))


# â”€â”€ Gemini vision helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _is_gemini_rate_limit_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(token in message for token in ("429", "quota", "rate limit", "ratelimit", "resource_exhausted", "resource exhausted", "too many requests"))


def _generate_content_with_fallback(genai, parts: List[Any], purpose: str):
    primary_model = genai.GenerativeModel(GEMINI_MODEL)
    try:
        return primary_model.generate_content(parts)
    except Exception as primary_error:
        if not _is_gemini_rate_limit_error(primary_error) or GEMINI_FALLBACK_MODEL == GEMINI_MODEL:
            raise

        fallback_model = genai.GenerativeModel(GEMINI_FALLBACK_MODEL)
        try:
            return fallback_model.generate_content(parts)
        except Exception as fallback_error:
            raise RuntimeError(
                f"Gemini {purpose} failed with primary model {GEMINI_MODEL} and fallback model "
                f"{GEMINI_FALLBACK_MODEL}. Primary error: {primary_error}. "
                f"Fallback error: {fallback_error}"
            ) from fallback_error


def _describe_frame(image_bytes: bytes) -> str:
    import google.generativeai as genai
    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
    resp = _generate_content_with_fallback(genai, [
        FRAME_SYSTEM_PROMPT,
        {"mime_type": "image/jpeg", "data": image_bytes},
    ], "frame analysis")
    return (getattr(resp, "text", "") or "").strip()


def _parse_draft_json(text: str, observations: List[str]) -> Dict[str, Any]:
    """Parse and validate the generated draft, with a safe fallback."""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)

    data: Dict[str, Any] = {}
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                data = parsed
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    def get_text(value: Any) -> str:
        return value.strip()[:2000] if isinstance(value, str) else ""

    def get_list(value: Any, limit: int = 50) -> List[str]:
        if not isinstance(value, list):
            return []
        return [
            item.strip()[:1000]
            for item in value
            if isinstance(item, str) and item.strip()
        ][:limit]

    title = get_text(data.get("title")) or "Untitled workflow"
    description = get_text(data.get("description"))
    steps = get_list(data.get("steps"))
    tips = get_list(data.get("tips"), 30)
    warnings = get_list(data.get("warnings"), 30)

    if not steps:
        steps = [
            item.strip()[:1000]
            for item in observations
            if isinstance(item, str) and item.strip()
        ][:50]
        warnings.append("Review and edit these observed-frame notes before using as workflow steps.")

    if not description:
        description = "AI-generated workflow draft. Review before saving."

    return {
        "title": title,
        "description": description,
        "steps": steps,
        "tips": tips,
        "warnings": list(dict.fromkeys(warnings))[:30],
    }


def _classify_video(observations: List[str]) -> Dict[str, Any]:
    """Determine whether observed frames show a software workflow."""
    import google.generativeai as genai

    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
    numbered = "\n".join(
        f"{i + 1}. {observation}"
        for i, observation in enumerate(observations)
    )

    prompt = """
Classify these ordered video-frame observations.
Return STRICT JSON only:
{"is_software_workflow": true, "reason": "short explanation"}

Set is_software_workflow to true only when observations provide
evidence of a software interface or a user workflow involving
visible UI actions such as clicking, typing, selecting, or navigating.
Set it to false for movies, action scenes, outdoor footage, and ordinary
real-world scenes without evidence of a software workflow.
Do not infer UI actions that are not visible.
"""

    resp = _generate_content_with_fallback(
        genai,
        [prompt, f"Frame observations:\n{numbered}"],
        "video classification",
    )

    raw = (getattr(resp, "text", "") or "").strip()
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise ValueError("Video classification returned invalid JSON.")

    result = json.loads(match.group(0))
    if not isinstance(result.get("is_software_workflow"), bool):
        raise ValueError("Classification is missing a boolean result.")

    return {
        "is_software_workflow": result["is_software_workflow"],
        "reason": str(result.get("reason") or "").strip(),
    }

def _aggregate(observations: List[str]) -> Dict[str, Any]:
    import google.generativeai as genai
    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
    numbered = "\n".join(f"{i + 1}. {o}" for i, o in enumerate(observations))
    resp = _generate_content_with_fallback(genai, [
        AGGREGATE_SYSTEM_PROMPT,
        f"Frame observations (in order):\n{numbered}",
    ], "skill draft aggregation")
    return _parse_draft_json(getattr(resp, "text", "") or "", observations)


# â”€â”€ Endpoint â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@router.post("/from-video")
async def skill_from_video(
    file: UploadFile = File(...),
    user_id: str = Depends(get_user_id),
):
    """Upload a short screen recording â†’ structured, editable skill draft (JSON)."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename")

    ext = Path(file.filename).suffix.lower()
    if ext not in SUPPORTED_VIDEO_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported video type: {ext}. Allowed: {', '.join(sorted(SUPPORTED_VIDEO_EXTS))}",
        )

    # Fail clearly if the environment can't actually do the work (no fake success).
    if not _ffmpeg_available():
        raise HTTPException(status_code=503, detail="Video processing not available: ffmpeg is not installed in this environment.")
    if not _vision_available():
        raise HTTPException(status_code=503, detail="Video processing not available: vision model is not configured (GEMINI_API_KEY missing).")

    tmp_path = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
    frames_dir = UPLOAD_DIR / f"frames_{uuid.uuid4().hex}"

    # Stream upload in 1 MiB chunks with a hard size limit.
    total_bytes = 0
    try:
        with tmp_path.open("wb") as destination:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_VIDEO_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Video too large (max {MAX_VIDEO_BYTES // (1024 * 1024)}MB)",
                    )
                destination.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Empty file")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    frames_dir.mkdir(parents=True, exist_ok=True)

    try:
        duration = _probe_duration(tmp_path)
        if duration and duration > MAX_VIDEO_SECONDS + 1:  # 1s tolerance
            raise HTTPException(
                status_code=413,
                detail=f"Recording too long ({int(duration)}s). Maximum is {MAX_VIDEO_SECONDS} seconds.",
            )

        frames = _extract_frames(tmp_path, frames_dir)
        if not frames:
            raise HTTPException(status_code=422, detail="No frames could be extracted from the video.")

        observations: List[str] = []
        vision_errors: List[str] = []
        for fp in frames:
            try:
                obs = _describe_frame(fp.read_bytes())
                if obs:
                    observations.append(obs)
            except Exception as e:
                logger.error(f"Frame vision failed for {fp.name}: {e}")
                vision_errors.append(f"{fp.name}: {e}")

        if not observations:
            detail = "Vision analysis failed for all frames."
            if vision_errors:
                detail += f" Last error: {vision_errors[-1]}"
            raise HTTPException(status_code=502, detail=detail)


        classification = _classify_video(observations)

        if not classification["is_software_workflow"]:
            return {
                "ok": True,
                "is_software_workflow": False,
                "classification_reason": classification["reason"],
                "draft": None,
                "frames_extracted": len(frames),
                "frames_analyzed": len(observations),
                "duration_seconds": round(duration, 1) if duration else None,
                "model": GEMINI_MODEL,
            }

        draft = _aggregate(observations)


        return {
            "ok": True,
            "is_software_workflow": True,
            "classification_reason": classification["reason"],
            "draft": draft,
            "frames_extracted": len(frames),
            "frames_analyzed": len(observations),
            "duration_seconds": round(duration, 1) if duration else None,
            "model": GEMINI_MODEL,
        }
    except HTTPException:
        raise
    except RuntimeError as e:
        logger.error(f"/skill/from-video Gemini failed: {e}")
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error(f"/skill/from-video failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        tmp_path.unlink(missing_ok=True)
        shutil.rmtree(frames_dir, ignore_errors=True)


#
# EVA Skill Library + Auto Skill Router
#
# PERSISTENCE: user-saved skills live in Supabase/Postgres (DATABASE_URL), NOT the
# filesystem. Render/HF filesystems are ephemeral â€” anything written to
# /skills/{slug}/SKILL.md at runtime is wiped on every redeploy (same lesson as the
# ChromaDB â†’ Supabase RAG migration). Repo-bundled skills MAY still live on disk
# (read-only) and are listed alongside saved ones. This mirrors the psycopg2 +
# DATABASE_URL pattern established in hybrid_rag_v2.py.

from fastapi import Query
from pydantic import BaseModel

try:
    import psycopg2 as _pg
    from psycopg2.extras import RealDictCursor as _RealDictCursor
    SKILLS_PG_AVAILABLE = True
except ImportError:
    _pg = None
    _RealDictCursor = None
    SKILLS_PG_AVAILABLE = False
    logger.warning("psycopg2 not installed â€” skill library persistence disabled. Run: pip install psycopg2-binary")

SKILLS_DATABASE_URL = os.getenv("DATABASE_URL", "")
SKILLS_TABLE = os.getenv("SKILLS_TABLE", "skills")
# Repo-bundled (read-only) skills: /skills/{slug}/SKILL.md relative to this service.
SKILLS_BUNDLED_DIR = Path(os.getenv("SKILLS_DIR", str(Path(__file__).resolve().parent / "skills")))
# Minimum weighted score a skill must clear to be considered a match (tunable).
# Honest matching: if nothing clears this, /skills/match returns null â€” we never
# fabricate a "best" match when nothing fits (same failure pattern as fake citations).
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


SKILL_MATCH_MIN_SCORE = max(0.45, _env_float("SKILL_MATCH_MIN_SCORE", 0.45))
SKILL_MATCH_DEBUG = (
    os.getenv("SKILL_MATCH_DEBUG", "").lower() in {"1", "true", "yes"}
    or os.getenv("ENVIRONMENT", "development").lower() != "production"
)

if SKILLS_PG_AVAILABLE and SKILLS_DATABASE_URL:
    logger.info("âœ… Skill storage: Supabase")
else:
    logger.warning("âš ï¸ Skill storage: local fallback")
    if not SKILLS_DATABASE_URL:
        logger.warning("âš ï¸ DATABASE_URL missing, Skill Library will not persist across restarts")
    if not SKILLS_PG_AVAILABLE:
        logger.warning("psycopg2 unavailable, Skill Library cannot use Supabase storage")

library_router = APIRouter()

_skills_db_conn = None
_skills_table_ready = False


# Supabase / Postgres connection (mirrors hybrid_rag_v2._get_db) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _get_skills_db():
    """Live Supabase/Postgres connection for the skills table.
    Reconnects automatically if the pooled connection dropped."""
    global _skills_db_conn
    if not SKILLS_PG_AVAILABLE or not SKILLS_DATABASE_URL:
        if not SKILLS_DATABASE_URL:
            logger.error("DATABASE_URL is not set â€” skill library cannot connect to Supabase")
        return None
    try:
        if _skills_db_conn is None or _skills_db_conn.closed:
            _skills_db_conn = _pg.connect(SKILLS_DATABASE_URL)
            _skills_db_conn.autocommit = True
            logger.info("âœ… Skill library connected to Supabase Postgres")
        else:
            with _skills_db_conn.cursor() as cur:
                cur.execute("SELECT 1")
        return _skills_db_conn
    except Exception as e:
        logger.error(f"Skill DB connect failed: {e}")
        try:
            _skills_db_conn = _pg.connect(SKILLS_DATABASE_URL)
            _skills_db_conn.autocommit = True
            return _skills_db_conn
        except Exception as e2:
            logger.error(f"Skill DB reconnect failed: {e2}")
            return None


def _ensure_skills_table() -> bool:
    """Idempotent DDL creates the skills table on first use (CREATE TABLE IF NOT
    EXISTS). No manual migration needed: the table self-creates on the first
    connection to Supabase. Returns True if the table is ready."""
    global _skills_table_ready
    if _skills_table_ready:
        return True
    conn = _get_skills_db()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {SKILLS_TABLE} (
                    id          TEXT PRIMARY KEY,
                    slug        TEXT NOT NULL,
                    name        TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    content     TEXT NOT NULL,
                    created_by  TEXT DEFAULT 'anonymous',
                    created_at  TIMESTAMPTZ DEFAULT now()
                );
            """)
            cur.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS {SKILLS_TABLE}_scope_slug_idx
                ON {SKILLS_TABLE} (created_by, slug);
            """)
        _skills_table_ready = True
        logger.info(f"âœ… Supabase '{SKILLS_TABLE}' table ready")
        return True
    except Exception as e:
        logger.error(f"Skill table ensure failed: {e}")
        return False


# Slug logic (matches src/app.py slug regex) + collision handling
def _slugify(name: str) -> str:
    # Same normalization as src/app.py:5292 â€” lowercase, non-alnum â†’ '-', trim '-'.
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug or "untitled-skill"


def _unique_slug(conn, base_slug: str, created_by: str) -> str:
    """Append -2, -3, â€¦ until the slug is free within this owner's scope."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT slug FROM {SKILLS_TABLE} WHERE created_by = %s AND slug LIKE %s",
                (created_by, f"{base_slug}%"),
            )
            taken = {row[0] for row in cur.fetchall()}
    except Exception:
        taken = set()
    if base_slug not in taken:
        return base_slug
    i = 2
    while f"{base_slug}-{i}" in taken:
        i += 1
    return f"{base_slug}-{i}"


# Bundled (repo, read-only) skill discovery
def _parse_frontmatter(text: str):
    """Pull name/description from a SKILL.md YAML-ish frontmatter block."""
    name, description = "", ""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text or "", re.DOTALL)
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                k = k.strip().lower()
                v = v.strip().strip('"').strip("'")
                if k == "name":
                    name = v
                elif k == "description":
                    description = v
    return name, description


def _list_bundled_skills() -> List[Dict[str, Any]]:
    """Repo /skills/{slug}/SKILL.md â€” read-only, listed alongside saved skills."""
    out: List[Dict[str, Any]] = []
    base = SKILLS_BUNDLED_DIR
    if not base.exists():
        return out
    for sub in sorted(base.iterdir()):
        md = sub / "SKILL.md"
        if sub.is_dir() and md.exists():
            try:
                text = md.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            name, description = _parse_frontmatter(text)
            out.append({
                "id": f"bundled:{sub.name}",
                "slug": sub.name,
                "name": name or sub.name,
                "description": description,
                "content": text,
                "source": "bundled",
            })
    return out


def _get_bundled_skill(slug: str) -> Optional[Dict[str, Any]]:
    md = SKILLS_BUNDLED_DIR / slug / "SKILL.md"
    if not md.exists():
        return None
    try:
        text = md.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None
    name, description = _parse_frontmatter(text)
    return {
        "id": f"bundled:{slug}",
        "slug": slug,
        "name": name or slug,
        "description": description,
        "content": text,
        "source": "bundled",
    }


def _resolve_scope(user_id: Optional[str], workspace_id: Optional[str]) -> str:
    return (user_id or "").strip() or (workspace_id or "").strip() or "anonymous"


# â”€â”€ Keyword matcher (no vector DB, no per-message model call) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "for", "with",
    "is", "are", "be", "this", "that", "it", "as", "at", "by", "from", "i", "you",
    "we", "they", "my", "me", "do", "does", "can", "could", "would", "should",
    "please", "help", "how", "what", "when", "want", "need", "make", "get", "use",
    "using", "about", "into", "your", "our",
}


def _tokens(text: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 3 and t not in _STOPWORDS]


def _match_score(message_tokens, skill: Dict[str, Any]) -> float:
    """Weighted keyword overlap: name hits count most, then description, then content.
    Deterministic and cheap â€” no embeddings, no per-message model call."""
    if not message_tokens:
        return 0.0
    msg = set(message_tokens)
    name_set = set(_tokens(skill.get("name", "")))
    desc_set = set(_tokens(skill.get("description", "")))
    content_set = set(_tokens(skill.get("content", "")))
    score = 0.0
    score += 3.0 * len(msg & name_set)
    score += 1.5 * len(msg & desc_set)
    # content overlap capped so a long SKILL.md can't dominate on incidental noise
    score += min(3.0, 0.5 * len(msg & content_set))
    return score


_GENERIC_MATCH_WORDS = {
    "create", "make", "help", "project", "good", "user", "professional", "simple",
    "layout", "interface", "using", "build", "building", "want", "need", "use",
}

_STRICT_STOPWORDS = _STOPWORDS | _GENERIC_MATCH_WORDS | {
    "ask", "asking", "tomorrow",
}

_EMAIL_SKILL_HINTS = {"gmail", "email", "mail", "draft", "compose"}
_EMAIL_STRONG_KEYWORDS = {
    "gmail": 0.36,
    "email": 0.28,
    "mail": 0.26,
    "draft": 0.28,
    "compose": 0.30,
    "subject": 0.22,
    "recipient": 0.22,
    "send": 0.20,
    "leave": 0.24,
    "manager": 0.20,
}
_EMAIL_STRONG_PHRASES = {
    "leave request": 0.34,
    "manager email": 0.34,
}
_EMAIL_UNRELATED_TERMS = {
    "ml", "machine learning", "tensorflow", "pytorch", "rag", "retrieval", "ui",
    "frontend", "backend", "coding", "code", "python", "react", "model", "training",
    "project planning", "roadmap", "workflow",
}


def _strict_tokens(text: str) -> List[str]:
    return [
        t for t in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(t) >= 2 and t not in _STRICT_STOPWORDS
    ]


def _ordered_unique(items: List[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _skill_text(skill: Dict[str, Any]) -> str:
    return " ".join(str(skill.get(field, "") or "") for field in ("name", "description", "content")).lower()


def _is_email_draft_skill(skill: Dict[str, Any]) -> bool:
    text = _skill_text(skill)
    hits = {word for word in _EMAIL_SKILL_HINTS if re.search(rf"\b{re.escape(word)}\b", text)}
    return "gmail" in hits or ({"email", "draft"} <= hits) or ({"mail", "draft"} <= hits)


def _strict_keyword_weights(skill: Dict[str, Any]) -> Dict[str, float]:
    weights: Dict[str, float] = {}

    def add(tokens: List[str], weight: float, limit: Optional[int] = None):
        for token in _ordered_unique(tokens)[:limit]:
            weights[token] = max(weights.get(token, 0.0), weight)

    add(_strict_tokens(skill.get("name", "")), 0.30)
    add(_strict_tokens(skill.get("description", "")), 0.18, limit=18)
    add(_strict_tokens(skill.get("content", "")), 0.06, limit=30)

    if _is_email_draft_skill(skill):
        for token, weight in _EMAIL_STRONG_KEYWORDS.items():
            weights[token] = max(weights.get(token, 0.0), weight)

    return weights


def _strict_match_score(message: str, skill: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic keyword confidence. No forced best match."""
    message_lc = (message or "").lower()
    msg_tokens = set(_strict_tokens(message_lc))
    if not msg_tokens:
        return {"confidence": 0.0, "matched_keywords": [], "reason": "No skill-specific keywords in message"}

    weights = _strict_keyword_weights(skill)
    raw_score = 0.0
    matched_keywords: List[str] = []

    for token, weight in weights.items():
        if token in msg_tokens:
            raw_score += weight
            matched_keywords.append(token)

    if _is_email_draft_skill(skill):
        for phrase, weight in _EMAIL_STRONG_PHRASES.items():
            if phrase in message_lc:
                raw_score += weight
                matched_keywords.append(phrase)
        email_signal = any(keyword in matched_keywords for keyword in _EMAIL_STRONG_KEYWORDS) or any(
            phrase in matched_keywords for phrase in _EMAIL_STRONG_PHRASES
        )
        unrelated_signal = any(term in message_lc for term in _EMAIL_UNRELATED_TERMS)
        if unrelated_signal and not email_signal:
            raw_score = min(raw_score, 0.20)

    confidence = round(min(1.0, raw_score), 2)
    matched_keywords = _ordered_unique(matched_keywords)
    if matched_keywords:
        reason = f"Matched skill-specific keywords: {', '.join(matched_keywords[:8])}"
    else:
        reason = "No skill-specific keywords matched"
    return {"confidence": confidence, "matched_keywords": matched_keywords, "reason": reason}


def _list_saved_skills(scope: str) -> List[Dict[str, Any]]:
    """Supabase rows scoped to this user/workspace (full content included)."""
    if not _ensure_skills_table():
        return []
    conn = _get_skills_db()
    if conn is None:
        return []
    try:
        with conn.cursor(cursor_factory=_RealDictCursor) as cur:
            cur.execute(
                f"SELECT id, slug, name, description, content, created_by, created_at "
                f"FROM {SKILLS_TABLE} WHERE created_by = %s ORDER BY created_at DESC",
                (scope,),
            )
            rows = cur.fetchall()
        result = []
        for r in rows:
            result.append({
                "id": r["id"],
                "slug": r["slug"],
                "name": r["name"],
                "description": r.get("description") or "",
                "content": r.get("content") or "",
                "source": "saved",
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            })
        return result
    except Exception as e:
        logger.error(f"List saved skills failed: {e}")
        return []


# â”€â”€ Request bodies â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class SaveSkillBody(BaseModel):
    name: str = ""
    description: str = ""
    content: str = ""
    user_id: Optional[str] = None
    workspace_id: Optional[str] = None


class MatchSkillBody(BaseModel):
    message: str = ""
    user_id: Optional[str] = None
    workspace_id: Optional[str] = None


def _match_skill_response(body: MatchSkillBody, jwt_user: str) -> Dict[str, Any]:
    message = (body.message or "").strip()
    no_match = {
        "ok": True,
        "matched": False,
        "match": None,
        "skill_id": None,
        "skill_name": None,
        "confidence": 0.0,
        "matched_keywords": [],
        "reason": "No eligible skill matched",
        "threshold": SKILL_MATCH_MIN_SCORE,
    }
    if not message:
        return {**no_match, "reason": "Empty message"}

    scope = _resolve_scope(body.user_id or (jwt_user if jwt_user != "anonymous" else None), body.workspace_id)
    saved = _list_saved_skills(scope) if SKILLS_PG_AVAILABLE and SKILLS_DATABASE_URL else []
    candidates = saved + _list_bundled_skills()
    if not candidates:
        return {**no_match, "reason": "No skills available"}

    best, best_result = None, {"confidence": 0.0, "matched_keywords": [], "reason": "No skill-specific keywords matched"}
    for skill in candidates:
        result = _strict_match_score(message, skill)
        if result["confidence"] > best_result["confidence"]:
            best, best_result = skill, result

    confidence = float(best_result.get("confidence") or 0.0)
    if not best or confidence < SKILL_MATCH_MIN_SCORE:
        return {
            **no_match,
            "confidence": round(confidence, 2),
            "matched_keywords": best_result.get("matched_keywords", []),
            "reason": f"{best_result.get('reason', 'No skill-specific keywords matched')}; below threshold {SKILL_MATCH_MIN_SCORE:.2f}",
        }

    match = {
        "id": best["id"],
        "name": best["name"],
        "description": best.get("description", ""),
        "content": best.get("content", ""),
        "source": best.get("source", "saved"),
        "slug": best.get("slug"),
    }
    return {
        "ok": True,
        "matched": True,
        "match": match,
        "skill_id": best["id"],
        "skill_name": best["name"],
        "confidence": round(confidence, 2),
        "matched_keywords": best_result.get("matched_keywords", []),
        "reason": best_result.get("reason", "Matched skill-specific keywords"),
        "threshold": SKILL_MATCH_MIN_SCORE,
    }


# â”€â”€ Endpoints (mounted at /api â†’ /api/skills, /api/skills/{id}, â€¦) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@library_router.get("/skills")
async def list_skills(
    user_id: Optional[str] = Query(None),
    workspace_id: Optional[str] = Query(None),
    jwt_user: str = Depends(get_user_id),
):
    """List all skills: union of (a) Supabase rows scoped to the user/workspace and
    (b) repo /skills/{folder}/ containing SKILL.md. Returns id, name, description, source."""
    scope = _resolve_scope(user_id or (jwt_user if jwt_user != "anonymous" else None), workspace_id)
    saved = _list_saved_skills(scope) if SKILLS_PG_AVAILABLE and SKILLS_DATABASE_URL else []
    bundled = _list_bundled_skills()
    db_connected = (_skills_table_ready and _get_skills_db() is not None) if SKILLS_PG_AVAILABLE and SKILLS_DATABASE_URL else False
    storage_mode = "supabase" if db_connected else "local_fallback"

    def summary(s):
        return {
            "id": s["id"], "name": s["name"], "description": s.get("description", ""),
            "source": s["source"], "slug": s.get("slug"), "created_at": s.get("created_at"),
        }

    skills = [summary(s) for s in saved] + [summary(s) for s in bundled]
    return {
        "ok": True,
        "skills": skills,
        "persistence": storage_mode,
        "storage_mode": storage_mode,
        "db_connected": db_connected,
    }


@library_router.get("/skills/{skill_id}")
async def get_skill(skill_id: str):
    """Return a skill's full SKILL.md content."""
    if skill_id.startswith("bundled:"):
        sk = _get_bundled_skill(skill_id.split(":", 1)[1])
        if not sk:
            raise HTTPException(status_code=404, detail="Bundled skill not found")
        return {"ok": True, "skill": sk}
    if not _ensure_skills_table():
        raise HTTPException(status_code=503, detail="Skill library database unavailable (DATABASE_URL not set).")
    conn = _get_skills_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Skill library database unavailable.")
    try:
        with conn.cursor(cursor_factory=_RealDictCursor) as cur:
            cur.execute(
                f"SELECT id, slug, name, description, content, created_by, created_at "
                f"FROM {SKILLS_TABLE} WHERE id = %s",
                (skill_id,),
            )
            r = cur.fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Skill not found")
        return {"ok": True, "skill": {
            "id": r["id"], "slug": r["slug"], "name": r["name"],
            "description": r.get("description") or "", "content": r.get("content") or "",
            "source": "saved",
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
        }}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get skill failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@library_router.post("/skills/save")
async def save_skill(body: SaveSkillBody, jwt_user: str = Depends(get_user_id)):
    """Save the current editable draft to Supabase using a safe, collision-handled slug."""
    name = (body.name or "").strip()
    content = (body.content or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Skill name is required")
    if not content:
        raise HTTPException(status_code=400, detail="Skill content is required")
    if not _ensure_skills_table():
        raise HTTPException(
            status_code=503,
            detail="Skill library database unavailable (DATABASE_URL not set). User skills must persist in Supabase, not the filesystem.",
        )
    conn = _get_skills_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Skill library database unavailable.")
    scope = _resolve_scope(body.user_id or (jwt_user if jwt_user != "anonymous" else None), body.workspace_id)
    slug = _unique_slug(conn, _slugify(name), scope)
    skill_id = uuid.uuid4().hex
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {SKILLS_TABLE} (id, slug, name, description, content, created_by) "
                f"VALUES (%s, %s, %s, %s, %s, %s)",
                (skill_id, slug, name, (body.description or "").strip(), content, scope),
            )
        logger.info(f"âœ… Saved skill '{name}' (slug={slug}) to Supabase for scope={scope}")
        return {"ok": True, "skill": {
            "id": skill_id, "slug": slug, "name": name,
            "description": (body.description or "").strip(), "source": "saved",
        }}
    except Exception as e:
        logger.error(f"Save skill failed: {e}")
        raise HTTPException(status_code=500, detail=f"Could not save skill: {e}")


@library_router.post("/skills/match")
async def match_skill(body: MatchSkillBody, jwt_user: str = Depends(get_user_id)):
    """Given a user message, return the best-matching skill via keyword matching
    against name/description/content. Returns matched=false if nothing clears the threshold."""
    message = (body.message or "").strip()
    return _match_skill_response(body, jwt_user)
    # Honest threshold â€” do NOT fabricate a match when nothing fits.


@library_router.delete("/skills/{skill_id}")
async def delete_skill(
    skill_id: str,
    user_id: Optional[str] = Query(None),
    workspace_id: Optional[str] = Query(None),
    jwt_user: str = Depends(get_user_id),
):
    """Delete a user-saved (Supabase) skill. Repo-bundled skills are read-only."""
    if skill_id.startswith("bundled:"):
        # Deleting a repo file at runtime does nothing persistent (ephemeral FS). Refuse clearly.
        raise HTTPException(status_code=400, detail="Bundled skills are read-only and cannot be deleted.")
    if not _ensure_skills_table():
        raise HTTPException(status_code=503, detail="Skill library database unavailable.")
    conn = _get_skills_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Skill library database unavailable.")
    scope = _resolve_scope(user_id or (jwt_user if jwt_user != "anonymous" else None), workspace_id)
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {SKILLS_TABLE} WHERE id = %s AND created_by = %s", (skill_id, scope))
            deleted = cur.rowcount
        if not deleted:
            raise HTTPException(status_code=404, detail="Skill not found (or not owned by this user).")
        return {"ok": True, "deleted": skill_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Delete skill failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
