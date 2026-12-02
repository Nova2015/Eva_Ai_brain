"""
EVA RAG Routes v2
=================
Drop-in FastAPI router. Add to app.py:

    from rag.rag_routes_v2 import router as rag_router
    app.include_router(rag_router, prefix="/rag", tags=["RAG"])

Endpoints:
    POST /rag/query       — hybrid search + answer
    POST /rag/upload      — index uploaded file
    POST /rag/ingest-url  — index a URL
    GET  /rag/documents   — list indexed docs
    GET  /rag/stats       — collection stats
    DELETE /rag/document/{doc_id} — remove a doc
    POST /rag/chat        — multi-turn RAG chat
"""

import os
import uuid
import logging
import threading
import zipfile
from pathlib import Path
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, UploadFile, File, Form, Header, HTTPException, Depends, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

from hybrid_rag_v2 import (
    answer, hybrid_search, index_document, chunk_text, _get_db, _db_count,
    _db_document_count, resolve_workspace, RAG_TABLE, RAG_READ_ONLY,
)
import job_manager as jm
import upload_policy

logger = logging.getLogger(__name__)
router = APIRouter()
security = HTTPBearer(auto_error=False)

def require_rag_writable():
    if RAG_READ_ONLY:
        raise HTTPException(status_code=403, detail="RAG is read-only; write operations are disabled")

UPLOAD_DIR = Path(os.getenv("EVA_UPLOAD_DIR", "/tmp/eva_uploads"))
if not RAG_READ_ONLY:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

SUPPORTED_EXTS = {".pdf", ".txt", ".md", ".docx", ".csv", ".json", ".py", ".js", ".ts", ".html", ".zip"}


def _run_upload_job(job_id: str, filename: str, tmp_file: str, size_bytes: int, user_id: str, workspace_id: Optional[str], ext: str):
    tmp_path = Path(tmp_file)
    try:
        jm.cleanup_finished_jobs()
        size_error = upload_policy.validate_upload_size(size_bytes)
        if size_error:
            raise ValueError(size_error["detail"])

        jm.update_job(job_id, status=jm.PARSING, progress=5, current_step="Extracting text")
        text = _extract_text(tmp_path, ext)
        if not text or not text.strip():
            raise ValueError("Could not extract text from file")

        jm.update_job(job_id, status=jm.CHUNKING, progress=25, current_step="Chunking text")
        chunks = chunk_text(text)

        jm.update_job(
            job_id,
            status=jm.VALIDATING,
            progress=40,
            current_step="Validating chunk count",
            chunk_count=len(chunks),
        )
        chunk_error = upload_policy.validate_chunk_count(len(chunks))
        if chunk_error:
            raise ValueError(chunk_error["detail"])

        jm.update_job(job_id, status=jm.EMBEDDING, progress=55, current_step="Creating embeddings", chunk_count=len(chunks))
        jm.update_job(job_id, status=jm.INDEXING, progress=70, current_step="Indexing document", chunk_count=len(chunks))
        result = index_document(
            text=text,
            source=filename,
            user_id=user_id,
            workspace_id=resolve_workspace(workspace_id),
            metadata={"filename": filename, "ext": ext, "size": size_bytes},
        )
        if not result.get("ok"):
            raise RuntimeError(result.get("error", "Indexing failed"))

        jm.update_job(
            job_id,
            status=jm.COMPLETE,
            progress=100,
            current_step="Complete",
            chunk_count=result.get("chunks", len(chunks)),
            result=result,
        )
    except Exception as exc:
        jm.update_job(job_id, status=jm.FAILED, progress=100, current_step="Failed", error=str(exc))
    finally:
        tmp_path.unlink(missing_ok=True)


# ── Auth helper (reuse existing JWT or allow anonymous) ───────────────────────
ADMIN_KEY = os.getenv("TRAIN_ADMIN_KEY", "")


def require_train_admin(x_train_key: Optional[str] = Header(None, alias="X-Train-Key")) -> bool:
    """Update 65 — gate for knowledge-base WRITES.

    /rag/upload stays open: the user-facing Chat page calls it directly for
    document attachments, so locking it would break normal use. But
    ingest-url and document deletion are admin operations with no
    user-facing path, and DELETE was both destructive and discoverable
    (GET /rag/documents lists the ids). Same X-Train-Key convention as the
    rest of the platform; open when TRAIN_ADMIN_KEY is unset.
    """
    if ADMIN_KEY and x_train_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="X-Train-Key required for knowledge-base writes")
    return True


def get_user_id(creds: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> str:
    if not creds:
        return "anonymous"
    try:
        from jose import jwt as jose_jwt
        # No fallback secret. The old default "eva-secret" accepted any token
        # signed with that literal; with the key absent this validates nothing
        # and the caller is anonymous — least privilege, not a forged identity.
        # SECRET_KEY must match the backend's for real tokens to verify, so it
        # has to be set in this service's environment too.
        secret = (os.getenv("SECRET_KEY") or "").strip()
        if not secret:
            return "anonymous"
        payload = jose_jwt.decode(creds.credentials, secret, algorithms=["HS256"])
        return payload.get("sub") or payload.get("email") or "user"
    except Exception:
        return "anonymous"


# ── Request / Response models ─────────────────────────────────────────────────
class QueryRequest(BaseModel):
    query: str
    top_k: int = 5
    mode: str = "hybrid"           # hybrid | vector | bm25
    min_confidence: float = 0.25
    memory: str = ""
    history: Optional[List[Dict]] = []
    chat_id: Optional[str] = None
    intent: Optional[str] = None   # override auto-detection
    workspace_id: Optional[str] = None


class ChatRequest(BaseModel):
    message: str
    history: Optional[List[Dict]] = []
    chat_id: Optional[str] = None
    top_k: int = 5
    memory: str = ""
    workspace_id: Optional[str] = None
    source_filter: Optional[str] = None
    # ISO code. Defaults to English so existing callers are unaffected.
    language: str = os.getenv("EVA_DEFAULT_LANGUAGE", "en")
    # True when the caller will read this answer aloud. Shapes the reply for
    # listening; it does not change retrieval, routing, or the language.
    # Defaults False, so a caller that never sends it behaves as before.
    spoken: bool = False
    # The chat persona the user selected, as an id the backend has already
    # checked against its registry. "automatic" means no persona, which is the
    # behaviour every caller had before this field existed.
    #
    # Not "mode": answer() below takes a mode argument meaning hybrid / vector
    # / bm25 retrieval, and the two must not be confusable.
    chat_mode: str = "automatic"


class IngestURLRequest(BaseModel):
    url: str
    metadata: Optional[Dict[str, Any]] = None
    workspace_id: Optional[str] = None


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/query")
async def rag_query(req: QueryRequest, user_id: str = Depends(get_user_id)):
    """Hybrid RAG query — retrieves + routes to best LLM + returns answer."""
    if not req.query or not req.query.strip():
        raise HTTPException(status_code=400, detail="query cannot be empty")
    try:
        result = answer(
            query=req.query.strip(),
            user_id=user_id,
            top_k=req.top_k,
            mode=req.mode,
            min_confidence=req.min_confidence,
            memory=req.memory,
            history=req.history or [],
            chat_id=req.chat_id,
            intent=req.intent,
            workspace_id=req.workspace_id,
        )
        return result
    except Exception as e:
        logger.error(f"RAG query failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/chat")
async def rag_chat(req: ChatRequest, user_id: str = Depends(get_user_id)):
    """Multi-turn RAG chat endpoint."""
    try:
        result = answer(
            query=req.message.strip(),
            user_id=user_id,
            top_k=req.top_k,
            memory=req.memory,
            history=req.history or [],
            chat_id=req.chat_id,
            workspace_id=req.workspace_id,
            source_filter=req.source_filter,
            language=req.language,
            spoken=req.spoken,
            chat_mode=req.chat_mode,
        )
        # Phase 2 Step 6: additive, PII-free eva_local shadow telemetry. None
        # unless a registry route selected eva_local; re-derived from the active
        # route, it never changes the real provider/answer above.
        try:
            from model_router import eva_local_shadow_decision as _eva_shadow
            _eva_local_shadow = _eva_shadow(result.get("intent"))
        except Exception:
            _eva_local_shadow = None
        return {
            "answer": result["answer"],
            "response": result["answer"],
            "provider": result.get("provider"),
            "model": result.get("model"),
            "intent": result.get("intent"),
            "confidence": result.get("confidence"),
            "sources": result.get("sources", []),
            # sources is now the GROUNDED subset. An empty list alongside a
            # populated retrieved_sources means "retrieval matched, but the
            # answer did not use it" — distinct from "nothing was retrieved".
            # This endpoint whitelists fields, so anything added to answer()'s
            # return value has to be listed here or it never reaches callers.
            "grounded": result.get("grounded", False),
            "retrieved_sources": result.get("retrieved_sources", []),
            "fallback": result.get("fallback", False),
            "latency_ms": result.get("latency_ms"),
            # Read by the Render backend's /chat passthrough; these were
            # always null/[] there because this endpoint never sent them.
            "mode_used": result.get("mode"),
            "retrievers_used": result.get("retrievers_used", []),
            "prompt_enhanced": result.get("prompt_enhanced", False),
            # Update 54: which registry config version served this answer
            "config_version": result.get("config_version"),
            # Phase 2 Step 6: shadow-only; None on the default cloud path.
            "eva_local_shadow": _eva_local_shadow,
        }
    except Exception as e:
        logger.error(f"RAG chat failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/upload", dependencies=[Depends(require_rag_writable)])
async def rag_upload(
    file: UploadFile = File(...),
    workspace_id: Optional[str] = Form(None),
    user_id: str = Depends(get_user_id),
):
    """Upload and index a document into the vector store."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename")

    ext = Path(file.filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {ext}. Allowed: {', '.join(SUPPORTED_EXTS)}")

    tmp_path = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
    size_bytes = 0
    try:
        with tmp_path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size_bytes += len(chunk)
                out.write(chunk)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Failed to stage upload: {exc}")

    namespace = resolve_workspace(workspace_id)
    job_id = uuid.uuid4().hex[:12]
    jm.create_job(job_id, filename=file.filename)
    thread = threading.Thread(
        target=_run_upload_job,
        args=(job_id, file.filename, str(tmp_path), size_bytes, user_id, namespace, ext),
        daemon=True,
    )
    thread.start()
    return {
        "ok": True,
        "job_id": job_id,
        "status": "QUEUED",
        "filename": file.filename,
        "chunks_created": 0,
        "async_jobs": True,
        "workspace_id": namespace,
        "message": "Upload accepted. Processing in the background.",
    }


@router.post("/ingest-url", dependencies=[Depends(require_rag_writable)])
async def rag_ingest_url(req: IngestURLRequest, user_id: str = Depends(get_user_id),
                         _: bool = Depends(require_train_admin)):
    """Fetch a URL and index its text content."""
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")
    try:
        import httpx
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "EVA-RAG/2.0"})
            resp.raise_for_status()
            raw = resp.text

        text = _strip_html(raw)
        if not text or len(text.strip()) < 100:
            raise HTTPException(status_code=422, detail="URL returned insufficient text content")

        result = index_document(
            text=text,
            source=url,
            user_id=user_id,
            workspace_id=req.workspace_id,
            metadata={"url": url, "type": "web", **(req.metadata or {})},
        )

        if not result.get("ok"):
            raise HTTPException(status_code=500, detail=result.get("error", "Indexing failed"))

        return {"ok": True, "url": url, "chunks_created": result["chunks"]}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"URL ingest failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/jobs/{job_id}")
async def rag_job_status(job_id: str):
    """Read the current state of an async ingestion job."""
    job = jm.get_job(job_id)
    if job.get("status") == "NOT_FOUND":
        raise HTTPException(status_code=404, detail=job["error"])
    return job


@router.get("/documents")
async def rag_documents(workspace_id: Optional[str] = None, user_id: str = Depends(get_user_id)):
    """List indexed documents for a workspace (Supabase-backed), grouped by source."""
    ws = resolve_workspace(workspace_id)
    try:
        conn = _get_db()
        if conn is None:
            return {"documents": [], "total": 0, "error": "Vector store unavailable"}

        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, source, metadata FROM {RAG_TABLE} WHERE workspace_id = %s",
                (ws,),
            )
            rows = cur.fetchall()

        # Group chunks by source document
        by_source: Dict[str, Dict] = {}
        for cid, source, meta in rows:
            meta = meta or {}
            src = source or meta.get("source") or meta.get("filename") or "unknown"
            if src not in by_source:
                ext = meta.get("ext") or ""
                by_source[src] = {
                    "id": cid,
                    "name": meta.get("filename") or src,
                    "source": src,
                    "type": _guess_type(src),
                    "chunks": 0,
                    "category": ext.lstrip(".") if ext else "text",
                }
            by_source[src]["chunks"] += 1

        docs = list(by_source.values())
        return {"documents": docs, "total": len(docs), "workspace_id": ws}
    except Exception as e:
        logger.error(f"Documents list failed: {e}")
        return {"documents": [], "total": 0, "error": str(e)}


@router.get("/stats")
async def rag_stats(workspace_id: Optional[str] = None, user_id: str = Depends(get_user_id)):
    """Collection statistics (Supabase-backed), scoped to the workspace."""
    ws = resolve_workspace(workspace_id)
    try:
        total = _db_count(ws)
        document_count = _db_document_count(ws)
        return {
            "total_chunks": total,
            "chunk_count": total,
            "total_documents": document_count,
            "document_count": document_count,
            "collections": [{"name": RAG_TABLE, "chunks": total}],
            "workspace_id": ws,
            "vector_store": "Supabase/pgvector",
            "embed_model": os.getenv("EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
        }
    except Exception as e:
        return {"total_documents": 0, "total_chunks": 0, "error": str(e)}


@router.get("/providers")
async def rag_providers():
    """Update 61 — live LLM provider health (admin dashboard).
    Metadata only: status enums and counters, never raw provider responses."""
    from model_router import provider_status, PROVIDER_ORDER
    providers = provider_status()
    active = next((p["id"] for p in providers if p["status"] == "healthy"), None)
    return {"providers": providers, "preferred_order": PROVIDER_ORDER, "active": active}


@router.get("/limits")
async def rag_limits():
    """Real, backend-config-driven upload limits — frontend fetches this instead of hardcoding a size."""
    return upload_policy.limits_payload()


@router.get("/status")
async def rag_status(workspace_id: Optional[str] = None, user_id: str = Depends(get_user_id)):
    """Vector store availability + chunk count (Supabase-backed). Frontend health check."""
    ws = resolve_workspace(workspace_id)
    try:
        conn = _get_db()
        online = conn is not None
        chunks = _db_count(ws) if online else 0
        return {
            "online": online,
            "vector_rag": "available" if online else "unavailable",
            "vectorless_rag": "available" if online else "unavailable",
            "default_mode": "auto",
            "workspace_id": ws,
            "chunk_count": chunks,
            "vector_store": "Supabase/pgvector",
        }
    except Exception as e:
        logger.error(f"Status check failed: {e}")
        return {
            "online": False,
            "vector_rag": "unavailable",
            "vectorless_rag": "unavailable",
            "default_mode": "auto",
            "error": str(e),
        }


@router.delete("/document/{doc_id}", dependencies=[Depends(require_rag_writable)])
async def rag_delete_document(doc_id: str, workspace_id: Optional[str] = None,
                              user_id: str = Depends(get_user_id),
                              _: bool = Depends(require_train_admin)):
    """Delete a document chunk by ID (Supabase-backed)."""
    ws = resolve_workspace(workspace_id)
    try:
        conn = _get_db()
        if conn is None:
            raise HTTPException(status_code=503, detail="Vector store unavailable")
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {RAG_TABLE} WHERE id = %s AND workspace_id = %s", (doc_id, ws))
            deleted = cur.rowcount
        return {"ok": True, "deleted": doc_id, "rows": deleted}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Text extraction helpers ───────────────────────────────────────────────────

def _extract_text(path: Path, ext: str) -> str:
    if ext == ".pdf":
        try:
            import fitz
            import subprocess
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            pdf_doc = fitz.open(str(path))
            parts = []

            try:
                for i, page in enumerate(reader.pages):
                    text = (page.extract_text() or "").strip()

                    # OCR only when the page has no selectable text
                    if not text and i < len(pdf_doc):
                        try:
                            pix = pdf_doc[i].get_pixmap(
                                dpi=200,
                                alpha=False
                            )

                            result = subprocess.run(
                                [
                                    r"D:\Tesseract\tesseract.exe",
                                    "stdin",
                                    "stdout",
                                    "-l",
                                    "eng",
                                    "--psm",
                                    "6",
                                ],
                                input=pix.tobytes("png"),
                                capture_output=True,
                                timeout=90,
                                check=False,
                            )

                            if result.returncode == 0:
                                text = result.stdout.decode(
                                    "utf-8", errors="replace"
                                ).strip()
                            else:
                                logger.warning(
                                    f"OCR failed on PDF page {i + 1}"
                                )

                        except subprocess.TimeoutExpired:
                            logger.warning(
                                f"OCR timed out on PDF page {i + 1}"
                            )
                        except Exception as ocr_error:
                            logger.warning(
                                f"OCR error on PDF page {i + 1}: "
                                f"{ocr_error}"
                            )

                    parts.append(text)

            finally:
                pdf_doc.close()

            return "\n\n".join(parts)

        except Exception as e:
            logger.error(f"PDF extraction failed: {e}")
            return ""

    if ext == ".docx":
        try:
            from docx import Document
            doc = Document(str(path))
            return "\n".join(p.text for p in doc.paragraphs)
        except Exception as e:
            logger.error(f"DOCX extraction failed: {e}")
            return ""

    if ext == ".zip":
        # ZIP projects are read directly from the archive.
        # Only text/source files are indexed; binaries are ignored.
        text_exts = {
            ".txt", ".md", ".csv", ".json",
            ".py", ".js", ".jsx", ".ts", ".tsx",
            ".html", ".htm", ".css", ".scss",
            ".xml", ".yaml", ".yml",
            ".sql", ".sh", ".bat", ".ps1",
            ".java", ".c", ".h", ".cpp", ".hpp",
            ".cs", ".go", ".rs", ".php",
        }

        # Safety/resource limits for archive contents.
        max_total_uncompressed = 900 * 1024 * 1024   # 900 MB
        max_single_file = 900 * 1024 * 1024           # 900 MB
        max_text_chars = 100_000_000                 # ~100 MB text

        parts = []
        total_uncompressed = 0
        total_text_chars = 0
        files_read = 0

        try:
            with zipfile.ZipFile(path, "r") as archive:
                for info in archive.infolist():
                    # Ignore directories.
                    if info.is_dir():
                        continue

                    name = info.filename.replace("\\", "/")

                    # Prevent path traversal from being extracted/read.
                    normalized = Path(name)
                    if name.startswith("/") or ".." in normalized.parts:
                        logger.warning(
                            f"Skipping unsafe ZIP member: {info.filename}"
                        )
                        continue

                    # Skip suspiciously large individual files.
                    if info.file_size > max_single_file:
                        logger.warning(
                            f"Skipping oversized ZIP member: "
                            f"{info.filename} ({info.file_size} bytes)"
                        )
                        continue

                    total_uncompressed += info.file_size

                    # Prevent ZIP bombs / excessive archive expansion.
                    if total_uncompressed > max_total_uncompressed:
                        raise ValueError(
                            "ZIP extracted content exceeds the 500 MB safety limit"
                        )

                    member_ext = Path(name).suffix.lower()

                    # Only index supported text/source files.
                    if member_ext not in text_exts:
                        continue

                    try:
                        raw = archive.read(info)

                        # Decode source files without failing the whole project.
                        content = raw.decode("utf-8", errors="ignore")

                        if not content.strip():
                            continue

                        # Keep useful file boundaries in the RAG text.
                        parts.append(
                            f"\n\n===== FILE: {name} =====\n\n{content}"
                        )

                        total_text_chars += len(content)
                        files_read += 1

                        if total_text_chars >= max_text_chars:
                            logger.warning(
                                "ZIP text content reached the 100M character safety limit"
                            )
                            break

                    except Exception as member_error:
                        logger.warning(
                            f"Skipping unreadable ZIP member "
                            f"{info.filename}: {member_error}"
                        )
                        continue

        except zipfile.BadZipFile as e:
            logger.error(f"Invalid ZIP archive: {e}")
            return ""
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"ZIP extraction failed: {e}")
            return ""

        logger.info(
            f"ZIP extraction complete: files={files_read}, "
            f"text_chars={total_text_chars}, "
            f"uncompressed_bytes={total_uncompressed}"
        )

        return "".join(parts)

    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception as e:
        logger.error(f"Text read failed: {e}")
        return ""

def _strip_html(html: str) -> str:
    import re
    text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&[a-zA-Z]+;", " ", text)
    text = re.sub(r"\s{3,}", "\n\n", text)
    return text.strip()


def _guess_type(source: str) -> str:
    src = source.lower()
    if src.endswith(".pdf"):      return "pdf"
    if src.endswith(".docx"):     return "docx"
    if src.endswith(".md"):       return "md"
    if src.startswith("http"):    return "url"
    if any(src.endswith(e) for e in [".py", ".js", ".ts"]): return "code"
    return "txt"
