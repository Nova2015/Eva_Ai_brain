"""
EVA Hybrid RAG Pipeline v2
===========================
BM25 (keyword) + sentence-transformers (semantic) + Reranker + Model Router

Architecture:
  Query
    â†“ Intent Detection (ML)
    â†“ Query Rewriter + Expander
    â†“ BM25 Search  â”€â”€â”
    â†“ Vector Search â”€â”¤ Merge + Dedup
                     â†“ Reranker
                     â†“ Model Router â†’ Best LLM
                     â†“ Answer + Sources + Audit

Install:
    pip install sentence-transformers chromadb rank_bm25 groq google-generativeai
"""
import os
os.environ["USE_TF"] = "0"
os.environ["USE_TORCH"] = "1"
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")  # Chroma: no telemetry
try:
    import eva_local_guard  # noqa: F401 - installs the egress guard when EVA_LOCAL_ONLY=1
except ImportError:
    pass  # eva_local_guard.py not deployed: no guard

import re
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Callable
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
logger = logging.getLogger(__name__)

# Safe imports
try:
    from sentence_transformers import SentenceTransformer
    ST_AVAILABLE = True
except ImportError:
    SentenceTransformer = None
    ST_AVAILABLE = False
    logger.warning("sentence-transformers not installed. Run: pip install sentence-transformers")

try:
    import chromadb
    CHROMA_AVAILABLE = True
except ImportError:
    chromadb = None
    CHROMA_AVAILABLE = False
    logger.warning("chromadb not installed. Run: pip install chromadb")

try:
    import psycopg2
    from psycopg2.extras import execute_values, Json
    from pgvector.psycopg2 import register_vector
    PG_AVAILABLE = True
except ImportError:
    psycopg2 = None
    PG_AVAILABLE = False
    logger.warning("psycopg2/pgvector not installed. Run: pip install psycopg2-binary pgvector")

try:
    from rank_bm25 import BM25Okapi
    BM25_AVAILABLE = True
except ImportError:
    BM25Okapi = None
    BM25_AVAILABLE = False
    logger.warning("rank_bm25 not installed. Run: pip install rank_bm25")

# Internal imports
try:
    from model_router import route_and_call, detect_intent, EVA_SYSTEM, CHART_SYSTEM_PROMPT, is_chart_request, deterministic_chart_answer, language_directive, spoken_directive, mode_directive, followup_directive
    from query_rewriter import rewrite_query, expand_query
    from bm25_retriever import BM25Retriever, tokenize
    from citation_scorer import (
        answer_grounding, chunk_quality_score, source_confidence, remove_duplicate_chunks, grounded_sources,
        sanitize_retrieved_content,
    )
    from rag_audit import write_audit
except Exception as e:
    import traceback
    raise RuntimeError(f"hybrid_rag_v2 internal import failed: {e}\n{traceback.format_exc()}")

# Every persistent Chroma mutation must coordinate with the snapshot lock.
# Import failure is fatal: silently running without the guard would invalidate backups.
from chroma_maintenance import chroma_write_lock

# Config
BASE_DIR = Path(__file__).resolve().parent
CHROMA_DIR = BASE_DIR / "data" / "chroma_db"
EMBED_MODEL = os.getenv("EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
COLLECTION_NAME = os.getenv("CHROMA_COLLECTION", "eva_knowledge")
CONFIDENCE_THRESHOLD = float(os.getenv("RAG_CONFIDENCE_THRESHOLD", "0.25"))
# Hard budget (chars) for the [Retrieved Context] block sent to the LLM.
# Shared with model_router._build_prompt via the same env var, so the context
# built here is never silently truncated downstream.
CONTEXT_BUDGET = int(os.getenv("RAG_CONTEXT_BUDGET", "6000"))

# Minimum RAW cosine similarity (vector_score) for retrieval to be allowed to
# override an ACTIVE CONVERSATION. rerank_score is max-normalised per query, so
# even an unrelated top hit scores high â€” the raw cosine is what actually says
# whether anything is on-topic. MiniLM rarely exceeds ~0.55 on real prose and
# unrelated text sits well below, so a mid bar separates a genuine semantic
# match from an incidental word-match. Env-tunable; calibrate on real traffic.
STRONG_VECTOR_SIM = float(os.getenv("RAG_CONVERSATION_MIN_VECTOR_SIM", "0.35"))

# Supabase / Postgres persistence (replaces ephemeral ChromaDB) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
DATABASE_URL = os.getenv("DATABASE_URL", "")
RAG_TABLE = os.getenv("RAG_TABLE", "rag_chunks")
RAG_READ_ONLY = os.getenv("EVA_RAG_READ_ONLY", "1").strip().lower() not in ("0", "false", "no", "off")

# -- Local-only mode ---------------------------------------------------------
# EVA_LOCAL_ONLY=1: nothing leaves this machine through the RAG layer.
#  * Supabase/Postgres is never contacted (no reads, no writes).
#  * A separate local Chroma store + a multilingual embedding model are used, so
#    vectors from different models never mix with the cloud (MiniLM-L6) data.
#  * Weak retrieval is dropped (EVA_LOCAL_MIN_VECTOR_SIM) so the LLM is not
#    handed unrelated "context" that it would then cite.
#  * The keyword channel runs locally (BM25 over the Chroma chunks).
#  * Roman-script Marathi queries are converted to Devanagari for retrieval.
LOCAL_ONLY = os.getenv("EVA_LOCAL_ONLY", "").strip().lower() in ("1", "true", "yes")
_chroma_override = os.getenv("EVA_CHROMA_DIR", "").strip()
if _chroma_override:
    CHROMA_DIR = Path(_chroma_override)
elif LOCAL_ONLY:
    CHROMA_DIR = BASE_DIR / "data" / "chroma_local"
if LOCAL_ONLY:
    EMBED_MODEL = os.getenv("EVA_LOCAL_EMBED_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    COLLECTION_NAME = os.getenv("CHROMA_COLLECTION", "eva_knowledge_local")
# Raw cosine floor for ANY retrieval to be used in local-only mode. Calibrated on
# paraphrase-multilingual-MiniLM-L12-v2 with only a handful of queries (relevant
# 0.62-0.75, unrelated ~0.40): re-check on more real queries before trusting it.
LOCAL_MIN_VECTOR_SIM = float(os.getenv("EVA_LOCAL_MIN_VECTOR_SIM", "0.5"))
if LOCAL_ONLY and "RAG_CONVERSATION_MIN_VECTOR_SIM" not in os.environ:
    STRONG_VECTOR_SIM = LOCAL_MIN_VECTOR_SIM
TRANSLITERATE_QUERIES = os.getenv("EVA_TRANSLITERATE_QUERY", "1" if LOCAL_ONLY else "0").strip().lower() in ("1", "true", "yes")

# Lazy singletons
_embed_model: Optional[Any] = None
_chroma_client: Optional[Any] = None
_chroma_collection: Optional[Any] = None


def _get_embed_model():
    global _embed_model
    if _embed_model is None and ST_AVAILABLE:
        try:
            logger.info(f"Loading embedding model: {EMBED_MODEL}")
            _embed_model = SentenceTransformer(EMBED_MODEL)
            logger.info("âœ… Embedding model loaded")
        except Exception as e:
            logger.error(f"Embedding model load failed: {e}")
    return _embed_model


_db_conn = None

def _get_db():
    """Return a live Supabase/Postgres connection with pgvector registered.
    Reconnects automatically if the pooled connection dropped."""
    global _db_conn
    if LOCAL_ONLY or RAG_READ_ONLY:
        return None  # local-only/read-only: no Postgres connection
    if not PG_AVAILABLE or not DATABASE_URL:
        if not DATABASE_URL:
            logger.error("DATABASE_URL is not set â€” cannot connect to Supabase")
        return None
    try:
        if _db_conn is None or _db_conn.closed:
            _db_conn = psycopg2.connect(DATABASE_URL)
            _db_conn.autocommit = True
            register_vector(_db_conn)
            logger.info("âœ… Connected to Supabase Postgres (pgvector registered)")
        else:
            # cheap liveness check; reconnect if the pooler dropped us
            with _db_conn.cursor() as cur:
                cur.execute("SELECT 1")
        return _db_conn
    except Exception as e:
        logger.error(f"Postgres connect failed: {e}")
        try:
            _db_conn = psycopg2.connect(DATABASE_URL)
            _db_conn.autocommit = True
            register_vector(_db_conn)
            return _db_conn
        except Exception as e2:
            logger.error(f"Postgres reconnect failed: {e2}")
            return None


def _local_counts(workspace_id: Optional[str] = None):
    """(chunk rows, distinct sources) from the local Chroma store."""
    _, col = _get_chroma()
    if col is None:
        return 0, 0
    try:
        if workspace_id and workspace_id != "default":
            got = col.get(where={"workspace_id": workspace_id}, include=["metadatas"])
        else:
            got = col.get(include=["metadatas"])
        metas = got.get("metadatas") or []
        return len(metas), len({(m or {}).get("source") for m in metas})
    except Exception as e:
        logger.error(f"Local count failed: {e}")
        return 0, 0


def _db_count(workspace_id: Optional[str] = None) -> int:
    if LOCAL_ONLY:
        return _local_counts(workspace_id)[0]
    conn = _get_db()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if workspace_id and workspace_id != "default":
                cur.execute(f"SELECT count(*) FROM {RAG_TABLE} WHERE workspace_id = %s", (workspace_id,))
            else:
                cur.execute(f"SELECT count(*) FROM {RAG_TABLE}")
            return cur.fetchone()[0]
    except Exception as e:
        logger.error(f"Count failed: {e}")
        return 0


def _db_document_count(workspace_id: Optional[str] = None) -> int:
    """Distinct source documents, NOT chunk rows â€” chunks-per-doc varies wildly
    (a 2-page resume vs. a 1000-page manual), so counting rows misrepresents doc count."""
    if LOCAL_ONLY:
        return _local_counts(workspace_id)[1]
    conn = _get_db()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if workspace_id and workspace_id != "default":
                cur.execute(f"SELECT count(DISTINCT source) FROM {RAG_TABLE} WHERE workspace_id = %s", (workspace_id,))
            else:
                cur.execute(f"SELECT count(DISTINCT source) FROM {RAG_TABLE}")
            return cur.fetchone()[0]
    except Exception as e:
        logger.error(f"Document count failed: {e}")
        return 0


def resolve_workspace(workspace_id: Optional[str] = None) -> str:
    """Single source of truth for the retrieval namespace.

    Writes (index_document) and reads (search/answer) MUST resolve the namespace
    identically, or queries look in a different workspace than uploads wrote to
    and retrieval returns nothing. The frontend sends workspace_id (default
    'default-org'); honor it and fall back to 'default-org' â€” NOT to user_id,
    which diverges when an upload arrives anonymous but a query carries a token.
    """
    ws = (workspace_id or "").strip()
    return ws or "default-org"


def _chroma_where(workspace_id: str, source_filter: Optional[str] = None) -> Dict[str, Any]:
    """Chroma metadata filter: workspace, plus source when a source filter is given."""
    if source_filter:
        return {"$and": [{"workspace_id": workspace_id}, {"source": source_filter}]}
    return {"workspace_id": workspace_id}


# Backwards-compat shim: code elsewhere calls _get_chroma() expecting (client, collection).
# Returns (conn, conn) so existing truthiness checks still work; the conn is the Postgres connection.
def _get_chroma():
    """Return the persistent local ChromaDB client and collection."""
    global _chroma_client, _chroma_collection

    if not CHROMA_AVAILABLE:
        return None, None

    try:
        if _chroma_client is None:
            if not CHROMA_DIR.is_dir():
                raise FileNotFoundError(f"Chroma directory does not exist: {CHROMA_DIR}")
            if not (CHROMA_DIR / "chroma.sqlite3").is_file():
                raise FileNotFoundError(f"Chroma database file does not exist: {CHROMA_DIR / 'chroma.sqlite3'}")

            from chromadb.config import Settings as _ChromaSettings
            _chroma_client = chromadb.PersistentClient(
                path=str(CHROMA_DIR),
                settings=_ChromaSettings(anonymized_telemetry=False),
            )

            _chroma_collection = _chroma_client.get_collection(
                name=COLLECTION_NAME,
            )

            logger.info(
                f"Local ChromaDB ready: {CHROMA_DIR} "
                f"(collection={COLLECTION_NAME})"
            )

        return _chroma_client, _chroma_collection

    except Exception as e:
        logger.error(f"Local ChromaDB initialization failed: {e}")
        return None, None


# Text chunker
def chunk_text(text: str, chunk_size: int = 800, overlap: int = 100) -> List[str]:
    """Split text into overlapping chunks."""
    import re
    text = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    if not text:
        return []
    chunks = []
    step = max(1, chunk_size - overlap)
    start = 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        chunk = text[start:end].strip()
        if len(chunk) > 50:
            chunks.append(chunk)
        if end >= len(text):
            break
        start += step
    return chunks


# Document indexing
def index_document(
    text: str,
    source: str,
    user_id: str = "default",
    workspace_id: Optional[str] = None,
    metadata: Optional[Dict] = None,
    chunk_size: int = 800,
    overlap: int = 100,
) -> Dict[str, Any]:
    """
    Index document into BOTH:
      1. Local ChromaDB
      2. Supabase/Postgres + pgvector

    Local ChromaDB is the fast local vector store.
    Supabase provides persistent online storage / fallback.
    """
    if RAG_READ_ONLY:
        return {
            "ok": False,
            "error": "RAG is read-only; indexing is disabled",
            "chunks": 0,
            "source": source,
        }

    chunks = chunk_text(text, chunk_size, overlap)

    if not chunks:
        return {
            "ok": False,
            "error": "No text extracted",
            "chunks": 0,
        }

    embed = _get_embed_model()
    if embed is None:
        logger.warning("Embedding model unavailable â€” document NOT indexed")
        return {
            "ok": False,
            "error": "Embedding model unavailable",
            "chunks": len(chunks),
        }

    workspace_id = resolve_workspace(
        workspace_id or (metadata or {}).get("workspace_id")
    )

    try:
        # Generate embeddings once and use the same vectors
        # for both Local ChromaDB and Supabase.
        embeddings = embed.encode(
            chunks,
            batch_size=8,
            show_progress_bar=False,
        ).tolist()

        # ---------------------------------------------------------
        # 1. LOCAL CHROMADB
        # ---------------------------------------------------------
        chroma_client, chroma_collection = _get_chroma()

        local_ok = False

        if chroma_collection is not None:
            local_ids = []
            local_metadatas = []

            for i in range(len(chunks)):
                cid = (
                    f"{workspace_id}::{source}::{i}::"
                    f"{uuid.uuid4().hex[:8]}"
                )

                meta = {
                    "source": source,
                    "user_id": user_id,
                    "workspace_id": workspace_id,
                    "chunk_index": i,
                    **(metadata or {}),
                }

                local_ids.append(cid)
                local_metadatas.append(meta)

            with chroma_write_lock(CHROMA_DIR):
                chroma_collection.add(
                    ids=local_ids,
                    documents=chunks,
                    embeddings=embeddings,
                    metadatas=local_metadatas,
                )

            local_ok = True

            logger.info(
                f"âœ… Local ChromaDB: indexed {len(chunks)} chunks "
                f"from '{source}'"
            )
        else:
            logger.warning(
                "Local ChromaDB unavailable â€” continuing with Supabase"
            )

        # ---------------------------------------------------------
        # 2. SUPABASE / POSTGRES
        # ---------------------------------------------------------
        conn = _get_db()
        online_ok = False

        if conn is not None:
            rows = []

            for i in range(len(chunks)):
                cid = (
                    f"{workspace_id}::{source}::{i}::"
                    f"{uuid.uuid4().hex[:8]}"
                )

                meta = {
                    "source": source,
                    "user_id": user_id,
                    "workspace_id": workspace_id,
                    "chunk_index": i,
                    **(metadata or {}),
                }

                rows.append(
                    (
                        cid,
                        workspace_id,
                        source,
                        chunks[i],
                        Json(meta),
                        embeddings[i],
                    )
                )

            with conn.cursor() as cur:
                execute_values(
                    cur,
                    f"""
                    INSERT INTO {RAG_TABLE}
                    (id, workspace_id, source, content, metadata, embedding)
                    VALUES %s
                    ON CONFLICT (id) DO NOTHING
                    """,
                    rows,
                    template="(%s, %s, %s, %s, %s, %s)",
                )

            online_ok = True

            logger.info(
                f"âœ… Supabase: indexed {len(chunks)} chunks "
                f"from '{source}'"
            )
        else:
            logger.warning(
                "Supabase unavailable â€” continuing with local ChromaDB"
            )

        # ---------------------------------------------------------
        # FINAL STATUS
        # ---------------------------------------------------------
        if not local_ok and not online_ok:
            return {
                "ok": False,
                "error": "Both local ChromaDB and Supabase unavailable",
                "chunks": len(chunks),
                "source": source,
            }

        return {
            "ok": True,
            "chunks": len(chunks),
            "source": source,
            "local_chroma": local_ok,
            "supabase": online_ok,
        }

    except Exception as e:
        logger.exception(f"Dual-storage indexing failed")
        return {
            "ok": False,
            "error": str(e),
            "chunks": 0,
            "source": source,
        }
# Vector search
# Update 56: bounded query-embedding cache. Identical queries (retries,
# repeated eval questions, multi-turn re-asks) skip the ~30-80ms CPU encode.
_query_embed_cache: Dict[str, List[float]] = {}


def _encode_query(embed, query: str) -> List[float]:
    cached = _query_embed_cache.get(query)
    if cached is not None:
        return cached
    vec = embed.encode([query], show_progress_bar=False).tolist()[0]
    if len(_query_embed_cache) >= 256:
        _query_embed_cache.clear()
    _query_embed_cache[query] = vec
    return vec


def _vector_search(
    query: str,
    user_id: str,
    top_k: int = 8,
    workspace_id: Optional[str] = None,
    source_filter: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Vector search: Local ChromaDB primary, Supabase fallback when local results are weak."""

    embed = _get_embed_model()
    if embed is None:
        return []

    workspace_id = resolve_workspace(workspace_id)

    try:
        q_embed = _encode_query(embed, query)

        # ---------------------------------------------------------
        # 1. LOCAL CHROMADB â€” PRIMARY
        # ---------------------------------------------------------
        _, chroma_collection = _get_chroma()

        local_hits = []

        if chroma_collection is not None:
            try:
                result = chroma_collection.query(
                    query_embeddings=[q_embed],
                    n_results=top_k,
                    where=_chroma_where(workspace_id, source_filter),
                    include=["embeddings", "documents", "metadatas", "distances"],
                )

                ids = (result.get("ids") or [[]])[0]
                documents = (result.get("documents") or [[]])[0]
                metadatas = (result.get("metadatas") or [[]])[0]
                distances = (result.get("distances") or [[]])[0]
                embeddings = (result.get("embeddings") or [[]])[0]

                for i, cid in enumerate(ids):
                    content = documents[i] if i < len(documents) else ""
                    meta = metadatas[i] if i < len(metadatas) else {}
                    distance = distances[i] if i < len(distances) else 1.0

                    doc_embedding = embeddings[i] if i < len(embeddings) else None

                    if doc_embedding is not None:
                        dot = sum(
                            float(a) * float(b)
                            for a, b in zip(q_embed, doc_embedding)
                        )
                        q_norm = sum(float(a) ** 2 for a in q_embed) ** 0.5
                        doc_norm = sum(float(b) ** 2 for b in doc_embedding) ** 0.5

                        similarity = (
                            max(0.0, dot / (q_norm * doc_norm))
                            if q_norm > 0 and doc_norm > 0
                            else 0.0
                        )
                    else:
                        similarity = max(0.0, 1.0 - float(distance))

                    local_hits.append({
                        "id": cid,
                        "text": content,
                        "metadata": meta or {},
                        "source": (meta or {}).get(
                            "source",
                            "unknown"
                        ),
                        "vector_score": round(
                            similarity,
                            4
                        ),
                        "keyword_score": 0.0,
                        "retrieval_channels": ["vector"],
                    })

                if local_hits:
                    best_local_score = max(
                        float(x.get("vector_score", 0) or 0)
                        for x in local_hits
                    )

                    logger.info(
                        f"Local Chroma vector search: "
                        f"{len(local_hits)} hits, "
                        f"best_score={best_local_score:.4f}, "
                        f"workspace='{workspace_id}'"
                    )

                    # Strong local result â†’ use Local Chroma
                    if best_local_score >= STRONG_VECTOR_SIM:
                        return local_hits

                    logger.info(
                        f"Local Chroma results are weak "
                        f"(best={best_local_score:.4f} "
                        f"< threshold={STRONG_VECTOR_SIM:.4f}); "
                        f"trying Supabase"
                    )

            except Exception as e:
                logger.warning(
                    f"Local Chroma search failed; "
                    f"falling back to Supabase: {e}"
                )

        # ---------------------------------------------------------
        # 2. SUPABASE / PGVECTOR â€” FALLBACK
        # ---------------------------------------------------------
        conn = _get_db()

        if conn is None:
            return local_hits

        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id,
                       content,
                       metadata,
                       source,
                       1 - (embedding <=> %s::vector) AS similarity
                FROM {RAG_TABLE}
                WHERE workspace_id = %s
                   AND (%s IS NULL OR source = %s)
                 ORDER BY embedding <=> %s::vector
                LIMIT %s
                """,
                (
                    q_embed,
                    workspace_id,
                    source_filter,
                    source_filter,
                    q_embed,
                    top_k,
                ),
            )

            rows = cur.fetchall()

        online_hits = []

        for cid, content, meta, source, similarity in rows:
            meta = meta or {}

            online_hits.append({
                "id": cid,
                "text": content,
                "metadata": meta,
                "source": source or meta.get(
                    "source",
                    "unknown"
                ),
                "vector_score": round(
                    max(0.0, float(similarity)),
                    4
                ),
                "keyword_score": 0.0,
                "retrieval_channels": ["vector"],
            })

        if online_hits:
            logger.info(
                f"Supabase vector fallback: "
                f"{len(online_hits)} hits "
                f"for workspace '{workspace_id}'"
            )
            return online_hits

        # If Supabase has nothing, return whatever local gave us
        return local_hits

    except Exception as e:
        logger.error(
            f"Vector search failed: {e}"
        )
        return []

# Keyword search (Postgres full-text)
# Update 57a. The previous approach fetched an UNORDERED `LIMIT 2000` row
# window into Python and built a BM25 index over it. Once the workspace
# passed 2000 chunks, newly ingested sources (e.g. an arXiv paper) fell
# OUTSIDE the window and were invisible to the keyword channel â€” while
# per-query max-normalization inflated weak matches from the visible rows
# to 1.0, letting them beat correct vector hits in the hybrid rerank.
# Postgres ts_rank searches the WHOLE workspace with no row cap or RAM cost.

# Local keyword channel (local-only mode): BM25 over the Chroma chunks of the
# workspace. The token pattern keeps whole Devanagari words (matras included;
# Python's \\w would split a word at every vowel sign) and Latin words/digits.
_LOCAL_BM25_CACHE: Dict[Any, Any] = {}
_LOCAL_TOKEN_RE = re.compile(r"[\u0900-\u097F]+|[a-z0-9]+")


def _local_tokens(text: str) -> List[str]:
    return _LOCAL_TOKEN_RE.findall((text or "").lower())


def _keyword_search_local(queries: List[str], workspace_id: Optional[str], top_k: int = 8, source_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    if not BM25_AVAILABLE:
        logger.warning("rank_bm25 not installed - local keyword channel disabled")
        return []
    _, col = _get_chroma()
    if col is None:
        return []
    workspace_id = resolve_workspace(workspace_id)
    try:
        key = (workspace_id, source_filter, col.count())
        entry = _LOCAL_BM25_CACHE.get(key)
        if entry is None:
            got = col.get(where=_chroma_where(workspace_id, source_filter), include=["documents", "metadatas"])
            ids = got.get("ids") or []
            docs = [d or "" for d in (got.get("documents") or [])]
            metas = got.get("metadatas") or []
            tokens = [_local_tokens(d) for d in docs]
            bm25 = BM25Okapi(tokens) if tokens and any(tokens) else None
            if len(_LOCAL_BM25_CACHE) >= 8:
                _LOCAL_BM25_CACHE.clear()
            entry = (ids, docs, metas, bm25)
            _LOCAL_BM25_CACHE[key] = entry
        ids, docs, metas, bm25 = entry
        if bm25 is None:
            return []
        combined: List[Dict[str, Any]] = []
        for q in queries:
            qt = _local_tokens(q)
            if not qt:
                continue
            scores = bm25.get_scores(qt)
            order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:top_k]
            mx = max((float(scores[i]) for i in order), default=0.0)
            if mx <= 0:
                continue
            for i in order:
                if scores[i] <= 0:
                    continue
                meta = metas[i] or {}
                combined.append({
                    "id": ids[i],
                    "text": docs[i],
                    "metadata": meta,
                    "source": meta.get("source", "unknown"),
                    "keyword_score": round(float(scores[i]) / mx, 4),
                    "vector_score": 0.0,
                    "retrieval_channels": ["bm25"],
                })
        return combined
    except Exception as e:
        logger.error(f"Local keyword search failed: {e}")
        return []


def _keyword_search_multi(queries: List[str], workspace_id: Optional[str], top_k: int = 8, source_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    if LOCAL_ONLY:
        return _keyword_search_local(queries, workspace_id, top_k, source_filter)
    conn = _get_db()
    if conn is None:
        return []
    workspace_id = resolve_workspace(workspace_id)
    combined: List[Dict[str, Any]] = []
    try:
        with conn.cursor() as cur:
            for q in queries:
                if not (q or "").strip():
                    continue
                # OR-semantics (Update 57b): plainto_tsquery ANDs every term,
                # so "transformer architecture replace" only matched chunks
                # containing ALL terms â€” usually none. Rewriting the tsquery
                # to OR lets partial matches compete and ts_rank order them.
                cur.execute(
                    f"WITH q AS (SELECT to_tsquery('english', NULLIF(replace("
                    f"  plainto_tsquery('english', %s)::text, ' & ', ' | '), '')) AS tq) "
                    f"SELECT id, content, metadata, source, "
                    f"       ts_rank(to_tsvector('english', content), q.tq) AS rank "
                    f"FROM {RAG_TABLE}, q "
                    f"WHERE workspace_id = %s "
                    f"  AND (%s IS NULL OR source = %s) "
                    f"  AND to_tsvector('english', content) @@ q.tq "
                    f"ORDER BY rank DESC LIMIT %s",
                    (q, workspace_id, source_filter, source_filter, top_k),
                )
                rows = cur.fetchall()
                if not rows:
                    continue
                max_rank = max(float(r[4]) for r in rows) or 1.0
                for cid, content, meta, source, rank in rows:
                    combined.append({
                        "id": cid,
                        "text": content,
                        "metadata": meta or {},
                        "source": source or (meta or {}).get("source", "unknown"),
                        "keyword_score": round(float(rank) / max_rank, 4),
                        "vector_score": 0.0,
                        "retrieval_channels": ["bm25"],
                    })
        return combined
    except Exception as e:
        logger.error(f"Keyword search failed: {e}")
        return []


# Reranker
def _rerank(query: str, results: List[Dict[str, Any]], top_k: int) -> List[Dict[str, Any]]:
    """
    Multi-signal reranker:
      - Term overlap (lightweight cross-attention proxy)
      - Vector score
      - BM25 score
      - Chunk quality
      - Dual-channel bonus (appeared in both BM25 + vector)
    """
    query_terms = set(tokenize(query))

    # The two channels arrived on incomparable scales, which quietly made this
    # a keyword-only system.
    #
    # _keyword_search_multi max-normalises ts_rank per query, so its best hit is
    # always exactly 1.0. vector_score is a raw cosine similarity, and MiniLM
    # rarely exceeds ~0.55 on real prose. The old weights then spent 0.38 on
    # `overlap` â€” which is itself a lexical signal, duplicating keyword_score â€”
    # so lexical carried 0.60 of the weight on a full 0..1 range while vector
    # carried 0.25 on an effective 0..0.55 range: about a 4:1 bias. A chunk
    # found only by meaning could not reach the top-k.
    #
    # Measured over 5 live queries with 37 vector hits available, exactly ONE
    # entered any top-5.
    #
    # Fix: normalise vector per query the same way keyword already is, and stop
    # double-counting lexical. Same 5 queries after: keyword's top-3 retention
    # 15/15 -> 14/15, vector's top-3 surfaced 1/15 -> 7/15.
    #
    # Reciprocal Rank Fusion was the other candidate and balanced the channels
    # harder (11/15 each), but its scores land near 0.02 â€” far below the
    # min_confidence filter applied to rerank_score in hybrid_search â€” so it
    # would have discarded every result. Any change here must keep rerank_score
    # on a 0..1 scale.
    max_vector = max([float(r.get("vector_score", 0) or 0) for r in results], default=0.0) or 1.0

    ranked = []
    for r in results:
        text_terms = set(tokenize(r.get("text", "")))
        overlap = len(query_terms & text_terms) / max(1, len(query_terms))
        # Normalised for scoring only; the raw similarity stays on the result
        # so callers and debugging still see the true cosine value.
        vector = float(r.get("vector_score", 0) or 0) / max_vector
        keyword = float(r.get("keyword_score", 0) or 0)
        quality = float(r.get("chunk_quality") or chunk_quality_score(r.get("text", ""), r.get("metadata", {})))
        channels = set(r.get("retrieval_channels", []))
        dual_bonus = 0.10 if {"vector", "bm25"}.issubset(channels) else 0.0
        score = min(1.0, 0.20 * overlap + 0.30 * vector + 0.28 * keyword + 0.12 * quality + dual_bonus)
        ranked.append({**r, "rerank_score": round(score, 4), "chunk_quality": quality})
    return sorted(ranked, key=lambda x: x.get("rerank_score", 0), reverse=True)[:max(1, top_k)]


# Merge BM25 + vector results
def _merge(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id: Dict[str, Dict] = {}
    for r in results:
        key = r.get("id") or r.get("text", "")[:80]
        if key not in by_id:
            by_id[key] = r
        else:
            existing = by_id[key]
            existing["vector_score"]  = max(existing.get("vector_score", 0),  r.get("vector_score", 0))
            existing["keyword_score"] = max(existing.get("keyword_score", 0), r.get("keyword_score", 0))
            channels = list(set(existing.get("retrieval_channels", []) + r.get("retrieval_channels", [])))
            existing["retrieval_channels"] = sorted(channels)
    return list(by_id.values())


# Main search function
def hybrid_search(
    query: str,
    user_id: str = "default",
    top_k: int = 5,
    mode: str = "hybrid",           # "hybrid" | "vector" | "bm25"
    min_confidence: float = CONFIDENCE_THRESHOLD,
    workspace_id: Optional[str] = None,
    source_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Hybrid retrieval: BM25 + Vector + Reranker.
    Returns ranked chunks with scores.
    """
    rewritten = rewrite_query(query)
    expanded = expand_query(rewritten)
    combined = []

    # Keyword channel â€” Postgres full-text over the whole workspace, all
    # expanded queries (3 cheap SQL queries, no row window).
    if mode in ("hybrid", "bm25"):
        combined.extend(_keyword_search_multi(expanded[:3], workspace_id, top_k * 2, source_filter=source_filter))

    # Vector
    if mode in ("hybrid", "vector"):
        combined.extend(_vector_search(rewritten, user_id, top_k * 2, workspace_id=workspace_id, source_filter=source_filter))

    # Merge duplicates (same chunk id from both channels), then drop chunks
    # with identical content under different ids â€” e.g. the same document
    # indexed twice â€” which wasted context budget and repeated the source
    # for no information gain.
    combined = _merge(combined)
    combined = remove_duplicate_chunks(combined)

    # Rerank
    combined = _rerank(rewritten, combined, top_k * 2)

    # Confidence filter
    combined = [r for r in combined if r.get("rerank_score", 0) >= min_confidence]

    results = combined[:top_k]
    confidence = round(sum(r.get("rerank_score", 0) for r in results) / max(1, len(results)), 4)

    return {
        "ok": True,
        "query": query,
        "rewritten_query": rewritten,
        "results": results,
        "confidence": confidence,
        "result_count": len(results),
        "mode": mode,
    }


# â”€â”€ Conversational gate â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Greetings, small-talk and identity questions must never hit retrieval:
# pulling document chunks into "hi" is how a greeting ends up answered with a
# JavaScript textbook. Matching is exact on the normalized full message, so
# "hi, explain sheet metal bending" still retrieves normally.
_SMALLTALK_PHRASES = {
    "hi", "hello", "hey", "yo", "heya", "hiya", "howdy", "namaste", "hola",
    "sup", "wassup", "whats up", "what's up",
    "good morning", "good afternoon", "good evening", "good night",
    "hi there", "hello there", "hey there", "hi eva", "hello eva", "hey eva",
    "how are you", "how are you doing", "how's it going", "hows it going",
    "thanks", "thank you", "thanks a lot", "thank you so much", "ty", "thx",
    "ok", "okay", "cool", "nice", "great", "awesome", "good", "fine",
    "bye", "goodbye", "see you", "see ya", "take care",
    "test", "ping",
    # Marathi (Roman and Devanagari) greetings / thanks
    "kashi ahes", "kasa ahes", "kashi aahes", "kasa aahes", "hi eva kashi ahes", "hi eva kasa ahes", "hello eva kashi ahes", "eva kashi ahes", "eva kasa ahes", "kay challay", "kay chalu ahe", "namaskar", "dhanyavad", "dhanyawad", "\u0928\u092e\u0938\u094d\u0915\u093e\u0930", "\u0927\u0928\u094d\u092f\u0935\u093e\u0926", "\u0915\u0938\u093e \u0906\u0939\u0947\u0938", "\u0915\u0936\u0940 \u0906\u0939\u0947\u0938", "\u0915\u0938\u0947 \u0906\u0939\u093e\u0924",
}
_IDENTITY_PHRASES = {
    "who are you", "what are you", "what is your name", "whats your name",
    "what's your name", "who made you", "who created you", "who built you",
    "what can you do", "tell me about yourself", "introduce yourself", "help",
    "tu kon ahes", "tu kon aahes", "\u0924\u0942 \u0915\u094b\u0923 \u0906\u0939\u0947\u0938",
}
# Stretched greetings: "hiii", "heyyy", "hellooo"
_STRETCHED_GREETING = None  # compiled lazily below to keep import order simple

# â”€â”€ Referential follow-up detection â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# A reference target: a word that points BACK at something already said. If one
# of these is in a short message and there is a previous answer, the message is
# about the conversation, not the corpus.
_FOLLOWUP_REF = re.compile(
    r"\b(this|that|these|those|above|previous|earlier|prior|aforementioned|"
    r"mentioned|former|latter|"
    r"all\s+(?:the\s+)?(?:sections?|points?|steps?|days?|parts?|items?)|"
    r"(?:each|every)\s+(?:section|point|step|day|part|item)|"
    r"the\s+(?:sections?|points?|steps?|plan|list|answer|response|table|days?)|"
    r"(?:day|step|point|section|part|item|number|phase|stage)\s*#?\s*\d+|"
    r"(?:first|second|third|fourth|fifth|sixth|last|next)\s+"
    r"(?:one|point|section|step|day|part|item))\b",
    re.IGNORECASE)
# A request to CREATE something new â€” "create a plan", "make me a deck". Its
# reference-like words ("... all sections") describe the new thing's scope, they
# do not point back, so a message matching this is never a follow-up. The
# follow-up forms "make it shorter" / "explain this" use a pronoun, not an
# article, so they are not caught here.
_NEW_REQUEST = re.compile(
    r"\b(?:creat\w*|generat\w*|build\w*|writ\w*|design\w*|prepar\w*|draft\w*|"
    r"produc\w*|develop\w*|mak\w*|compos\w*)\s+(?:me\s+)?(?:a|an|another|some|\d)\b",
    re.IGNORECASE)
# A whole message that is nothing but a follow-up command. Anchored, so a new
# question that merely starts with "explain" ("explain photosynthesis") is NOT
# caught â€” only the object-less forms are.
_FOLLOWUP_WHOLE = re.compile(
    r"^(?:can you |could you |please |now |ok |okay |and )*"
    r"(?:continue|go on|keep going|carry on|proceed|next|more|go deeper|"
    r"elaborate|expand(?:\s+(?:it|this|that|them|more|further))?|"
    r"(?:explain|describe|detail|clarify|summari[sz]e|break\s*down)"
    r"(?:\s+(?:it|this|that|them|more|further|again|please|"
    r"in\s+(?:more\s+)?detail))?|"
    r"in\s+(?:more\s+)?detail|more\s+detail(?:s)?|tell\s+me\s+more|"
    r"give\s+(?:me\s+)?more\s+detail(?:s)?)"
    r"\W*$", re.IGNORECASE)


def _last_assistant_answer(history: Optional[List[Dict]]) -> Optional[str]:
    """The most recent assistant turn's text, or None."""
    for h in reversed(history or []):
        if str(h.get("role", "")).lower() in ("assistant", "bot", "ai"):
            text = (h.get("content") or "").strip()
            if text:
                return text
    return None


def detect_followup(query: str, history: Optional[List[Dict]] = None) -> bool:
    """Whether this message is a referential follow-up to the previous answer.

    Grammar-tolerant on purpose: it fires on the REFERENCE ("all sections",
    "day 5", "above") or on an object-less command ("continue", "explain in
    detail"), not on a correctly spelled verb â€” so "detial explane? all
    section" is caught by "all section" even though the verb is mangled. Bounded
    to short messages, because a real follow-up is terse; a long message that
    happens to contain "this" is a new question and is left to retrieval.
    Requires a previous assistant answer â€” with nothing to refer to, there is
    no follow-up.
    """
    if _last_assistant_answer(history) is None:
        return False
    s = re.sub(r"[^a-z0-9' ]+", " ", (query or "").lower())
    s = re.sub(r"\s+", " ", s).strip()
    if not s or len(s.split()) > 15:
        return False
    if _NEW_REQUEST.search(s):        # "create a plan ..." is new work, not a follow-up
        return False
    if _FOLLOWUP_WHOLE.match(s):
        return True
    return bool(_FOLLOWUP_REF.search(s))


def detect_conversational(query: str) -> Optional[str]:
    """Return 'greeting' / 'identity' when the WHOLE message is conversational,
    else None. Exact full-message match only â€” never a substring test."""
    import re
    global _STRETCHED_GREETING
    if _STRETCHED_GREETING is None:
        _STRETCHED_GREETING = re.compile(r"^(?:h+i+|he+y+|hell+o+)$")
    normalized = re.sub(r"[^a-z'\u0900-\u097F ]+", " ", (query or "").lower())  # keep Devanagari
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if not normalized:
        return None
    if normalized in _IDENTITY_PHRASES:
        return "identity"
    if normalized in _SMALLTALK_PHRASES or _STRETCHED_GREETING.match(normalized):
        return "greeting"
    return None


# â”€â”€ Main answer function (full pipeline) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# -- Fixed Marathi replies for greetings / thanks / "who are you" ---------------
# A small local model misreads Marathi small talk ("kashi ahes?" -> "Kashi is a
# city"). For language == "mr" these few messages get a fixed reply, with no LLM
# call: instant, and it cannot be wrong. Everything else still goes to the model.
# Wording is gender-neutral on purpose. Edit the texts freely, but save this file
# as UTF-8.
CANNED_SMALLTALK = os.getenv("EVA_CANNED_SMALLTALK", "1").strip().lower() in ("1", "true", "yes")
_MR_REPLIES = {
    "greeting": "नमस्कार! मी EVA आहे. मी तुम्हाला कशी मदत करू?",
    "howareyou": "मी ठीक आहे, धन्यवाद! तुम्ही कसे आहात? मी तुम्हाला कशी मदत करू?",
    "thanks": "आभारी आहे! आणखी काही हवे असल्यास सांगा.",
    "bye": "ठीक आहे, पुन्हा भेटू!",
    "ack": "ठीक आहे! काही विचारायचे असल्यास सांगा.",
    "identity": "मी EVA, एक AI असिस्टंट आहे. प्रश्नांची उत्तरे देणे, तुमच्या दस्तऐवजांतून माहिती शोधणे आणि कोडिंग व शिकण्यात मदत करणे हे माझे काम आहे.",
}
_MR_HOWAREYOU = {
    "how are you", "how are you doing", "how's it going", "hows it going",
    "kashi ahes", "kasa ahes", "kashi aahes", "kasa aahes", "hi eva kashi ahes",
    "hi eva kasa ahes", "hello eva kashi ahes", "eva kashi ahes", "eva kasa ahes",
    "kay challay", "kay chalu ahe", "कसा आहेस", "कशी आहेस", "कसे आहात",
}
_MR_THANKS = {
    "thanks", "thank you", "thanks a lot", "thank you so much", "ty", "thx",
    "dhanyavad", "dhanyawad", "धन्यवाद",
}
_MR_BYE = {"bye", "goodbye", "see you", "see ya", "take care"}
_MR_ACK = {"ok", "okay", "cool", "nice", "great", "awesome", "good", "fine", "test", "ping"}
_MR_IDENTITY = {
    "who are you", "what are you", "what is your name", "whats your name",
    "what's your name", "tu kon ahes", "tu kon aahes", "तू कोण आहेस",
}


def _canned_smalltalk(query: str, kind: str, language: str) -> Optional[str]:
    """Fixed Marathi reply for the whole-message greeting/identity phrases, else None."""
    if not CANNED_SMALLTALK or (language or "").lower() != "mr":
        return None
    phrase = re.sub(r"[^a-z'\u0900-\u097F ]+", " ", (query or "").lower())
    phrase = re.sub(r"\s+", " ", phrase).strip()
    if kind == "identity":
        return _MR_REPLIES["identity"] if phrase in _MR_IDENTITY else None  # "who made you" etc. -> the model
    if phrase in _MR_HOWAREYOU:
        return _MR_REPLIES["howareyou"]
    if phrase in _MR_THANKS:
        return _MR_REPLIES["thanks"]
    if phrase in _MR_BYE:
        return _MR_REPLIES["bye"]
    if phrase in _MR_ACK:
        return _MR_REPLIES["ack"]
    return _MR_REPLIES["greeting"]


# -- Roman-script Marathi -> Devanagari (retrieval query only) ----------------
# A multilingual embedding model matches Devanagari text far better than the same
# Marathi typed in Latin letters ("jay jay he bharat desha ..."). When a query
# looks like Roman Marathi, the local LLM rewrites it in Devanagari for RETRIEVAL
# only; the LLM still answers the user's original wording.
_ROMAN_MR_MARKERS = {
    "ahe", "ahes", "aahe", "aahes", "ahet", "nahi", "nahiye", "mala", "tula",
    "tumhi", "tumhala", "majha", "majhi", "tujha", "tujhi", "tuzi", "kay", "kasa",
    "kashi", "kase", "kon", "konachi", "konacha", "kontya", "kuthe", "kiti",
    "kadhi", "sanga", "sangshil", "madhye", "madhe", "mhanje", "hoy", "nako",
    "pahije", "dya", "lihi", "lihun", "karto", "karte", "kela", "kelay", "kavita",
    "shakto", "shakte", "shakat",
}
_TRANSLIT_CACHE: Dict[str, str] = {}
_TRANSLIT_SYSTEM = (
    "You convert Roman-script (Latin letters) Marathi into Marathi written in "
    "Devanagari. Output ONLY the converted Devanagari text on one line, with no "
    "explanation and no translation to English. Keep names and English words as they are."
)


def _looks_like_roman_marathi(q: str) -> bool:
    s = (q or "").strip()
    if not s or re.search(r"[\u0900-\u097F]", s):
        return False
    words = re.findall(r"[a-z']+", s.lower())
    return any(w in _ROMAN_MR_MARKERS for w in words)


def _retrieval_query(query: str) -> str:
    """The query used for retrieval: Devanagari when the input is Roman Marathi."""
    if not TRANSLITERATE_QUERIES or not _looks_like_roman_marathi(query):
        return query
    cached = _TRANSLIT_CACHE.get(query)
    if cached is not None:
        return cached
    out = query
    try:
        r = route_and_call(query=query, context="", memory="", history=[],
                           intent="general", system=_TRANSLIT_SYSTEM)
        lines = [ln.strip().strip("\"'`") for ln in (r.get("answer") or "").splitlines() if ln.strip()]
        txt = lines[0] if lines else ""
        if txt and re.search(r"[\u0900-\u097F]", txt) and len(txt) <= max(200, 3 * len(query)):
            out = txt
    except Exception as e:
        logger.warning(f"Roman-Marathi conversion failed: {e}")
    if len(_TRANSLIT_CACHE) >= 256:
        _TRANSLIT_CACHE.clear()
    _TRANSLIT_CACHE[query] = out
    logger.info("[RAG] retrieval query %r -> %r", query[:80], out[:80])
    return out


def answer(
    query: str,
    user_id: str = "default",
    top_k: int = 5,
    mode: str = "hybrid",
    min_confidence: float = CONFIDENCE_THRESHOLD,
    memory: str = "",
    history: Optional[List[Dict]] = None,
    chat_id: Optional[str] = None,
    intent: Optional[str] = None,
    workspace_id: Optional[str] = None,
    source_filter: Optional[str] = None,
    language: str = "en",
    spoken: bool = False,
    chat_mode: str = "automatic",
) -> Dict[str, Any]:
    """
    Full EVA RAG pipeline:
      1. Hybrid retrieval (BM25 + Vector)
      2. Reranker
      3. Intent detection
      4. Model router â†’ best LLM
      5. Answer generation
      6. Audit trail
    """
    t0 = time.time()

    # 0. Deterministic charts: if the user asked for chart(s) WITH inline data,
    # build the ```chart block(s) directly from their exact labels/values â€”
    # no LLM call, so no invented data, no prose, no merged datasets.
    chart_answer = deterministic_chart_answer(query)
    if chart_answer:
        return {
            "answer": chart_answer,
            "provider": "deterministic",
            "model": "chart-extractor",
            "intent": "chart",
            "confidence": 1.0,
            "sources": [],
            "results": [],
            "fallback": False,
            "latency_ms": int((time.time() - t0) * 1000),
            "audit_id": None,
            "chat_id": chat_id,
            "mode": mode,
            "rewritten_query": query,
        }

    # 0.5 Conversational gate: greetings/small-talk/identity skip retrieval
    # entirely. The LLM is called with NO context, so EVA_SYSTEM's
    # no-context rule applies â€” plain answer, no citations, no sources.
    conv_kind = detect_conversational(query)
    if conv_kind:
        canned = _canned_smalltalk(query, conv_kind, language)
        if canned is not None:
            llm_result = {"answer": canned, "provider": "canned", "model": "static", "fallback": False}
        else:
            llm_result = route_and_call(
                query=query,
                context="",
                memory=memory,
                history=history or [],
                intent="general",
                system=EVA_SYSTEM + language_directive(language),  # same as the default for English
            )
        return {
            "answer": llm_result["answer"],
            "provider": llm_result["provider"],
            "model": llm_result["model"],
            "intent": conv_kind,
            "confidence": 1.0,
            "sources": [],
            "results": [],
            "fallback": llm_result.get("fallback", False),
            "latency_ms": int((time.time() - t0) * 1000),
            "audit_id": None,
            "chat_id": chat_id,
            "mode": "conversational",
            "config_version": llm_result.get("config_version"),
            "retrievers_used": [],
            "prompt_enhanced": False,
            "rewritten_query": query,
        }

    # 0.6 Referential follow-up gate. A short message that points back at the
    # last answer ("explain all the sections", "day 5 in detail", "continue")
    # is about THIS conversation, not the document corpus. Retrieving on it
    # matched unrelated documents and grounded the reply on them â€” the reported
    # bug where "detail explain all section" was answered with Applied Metal
    # Forming and a JavaScript book. Ground on the previous answer instead and
    # skip retrieval, exactly as the conversational gate skips it for greetings.
    prev_answer = _last_assistant_answer(history)
    if prev_answer and detect_followup(query, history):
        followup_ctx = ("PREVIOUS ANSWER (the user is asking you to expand on "
                        "this, in this same conversation):\n"
                        + prev_answer[:CONTEXT_BUDGET])
        fu_system = EVA_SYSTEM + mode_directive(chat_mode) + language_directive(language)
        if not is_chart_request(query):
            fu_system += spoken_directive(spoken)
        fu_system += followup_directive()
        llm_result = route_and_call(
            query=query, context=followup_ctx, memory=memory,
            history=history or [], intent="general", system=fu_system)
        return {
            "answer": llm_result["answer"],
            "provider": llm_result["provider"],
            "model": llm_result["model"],
            "intent": "followup",
            "confidence": 1.0,
            "sources": [],              # nothing retrieved; grounded on the conversation
            "results": [],
            "grounded": False,
            "retrieved_sources": [],
            "fallback": llm_result.get("fallback", False),
            "latency_ms": int((time.time() - t0) * 1000),
            "audit_id": None,
            "chat_id": chat_id,
            "mode": "followup",
            "config_version": llm_result.get("config_version"),
            "retrievers_used": [],
            "prompt_enhanced": False,
            "rewritten_query": query,
        }

    # 1. Retrieve
    retrieval_query = _retrieval_query(query)
    search_result = hybrid_search(retrieval_query, user_id, top_k, mode, min_confidence, workspace_id=workspace_id,
                                source_filter=source_filter)
    results = search_result.get("results", [])

    # Local-only: unrelated "context" makes small local models cite documents that
    # do not say what they claim. If the best RAW cosine is below the floor, drop
    # the retrieval so the NO_DOCUMENTS_FOUND path (plain answer, no citations) runs.
    if LOCAL_ONLY and results:
        _top = max((float(r.get("vector_score", 0) or 0) for r in results), default=0.0)
        if _top < LOCAL_MIN_VECTOR_SIM:
            logger.info("[RAG] local-only: best cosine %.3f < %.2f - retrieval dropped", _top, LOCAL_MIN_VECTOR_SIM)
            results = []

    # Bug fix: an ACTIVE conversation must not be overridden by weak, incidental
    # retrieval. The reported failure: after a conversation was under way, a
    # short follow-up ("is english learning") that carried no referential
    # keyword slipped past detect_followup, retrieved unrelated JavaScript docs
    # on an incidental word-match, and answered from them. rerank_score cannot
    # catch this â€” it is max-normalised per query, so the best unrelated hit
    # still scores high. The RAW cosine (vector_score) is the honest signal: if
    # nothing clears a real semantic-similarity bar AND there is a recent
    # assistant answer to ground on, drop the retrieved context so the reply
    # uses the conversation + general knowledge. General â€” no topic hardcoding;
    # strong, on-topic retrieval (high cosine) still wins on any turn, first or
    # tenth. history already flows to route_and_call below.
    if prev_answer and results:
        top_sim = max((float(r.get("vector_score", 0) or 0) for r in results), default=0.0)
        if top_sim < STRONG_VECTOR_SIM:
            results = []

    # 2. Build context from top chunks, within a hard budget (CONTEXT_BUDGET).
    # Chunks are dropped WHOLE when they don't fit â€” a chunk cut mid-sentence
    # misleads the model, and a [Source N] header for text the model never saw
    # is a fabricated citation. The old flow built ~4200 chars here and let
    # model_router truncate to 2000, so sources 3-5 were reported to the
    # client but never reached the LLM.
    context_blocks: List[str] = []
    included: List[Dict[str, Any]] = []
    used = 0
    for r in results[:5]:
        n = len(included) + 1
        src = r.get("source") or r.get("metadata", {}).get("source", f"source_{n}")
        # Strip prompt-injection lines from retrieved text before it enters
        # the prompt (sanitize_retrieved_content was previously never called).
        text = sanitize_retrieved_content(r.get("text", ""))[:800]
        if not text:
            continue
        block = f"[Source {n}: {src} | score={r.get('rerank_score', 0):.2f}]\n{text}"
        if used + len(block) + 2 > CONTEXT_BUDGET:
            break  # rank order preserved; everything below the cut is dropped
        context_blocks.append(block)
        included.append({**r, "source": src})
        used += len(block) + 2

    # Sources the model ACTUALLY received, deduplicated in rank order.
    # Previously this was one entry per chunk (the same PDF five times).
    # NOTE: this is the *retrieved* set. It is narrowed to the *grounded* set
    # after the answer exists â€” see grounded_sources() below.
    sources: List[str] = []
    for r in included:
        s = str(r.get("source") or "").strip()
        if s and s not in sources:
            sources.append(s)

    if context_blocks:
        context = "\n\n".join(context_blocks)
    else:
        # No chunks cleared the confidence threshold â€” do NOT send an empty
        # string. An empty context gives the LLM nothing to ground itself on,
        # so it falls back to inventing plausible-sounding source names
        # (e.g. "Adobe Animate Documentation") that were never retrieved.
        # Explicitly tell it there is nothing indexed for this query.
        context = (
            "NO_DOCUMENTS_FOUND: The knowledge base returned no indexed "
            "documents relevant to this query. Answer from general knowledge, "
            "but do NOT invent, list, or cite any [Source N] references â€” "
            "there are none. Do not fabricate document names, URLs, or "
            "organizations as sources. Do NOT mention the knowledge base, "
            "this notice, or missing documents in your answer unless the "
            "user explicitly asked about their documents or files."
        )

    # 3. Detect intent (use provided or auto-detect)
    detected_intent = intent or detect_intent(query)

    # 3.5 Chart intent â€” detected HERE, on the raw user message, before the
    # full prompt (with retrieved context) is built. route_and_call's own
    # injection is idempotent, so this cannot double-inject.
    system_prompt = EVA_SYSTEM
    # The chosen persona sits directly after the base identity: it says who EVA
    # is for this message, and every rule below still governs how the answer is
    # shaped. Empty for "automatic", which keeps the prompt byte-identical to
    # what it was before chat modes existed.
    system_prompt += mode_directive(chat_mode)
    charting = is_chart_request(query)
    if charting:
        system_prompt = f"{system_prompt}\n\n{CHART_SYSTEM_PROMPT}"
    # Language last, so it governs chart-mode replies too. Empty string for
    # English, which keeps the English prompt byte-identical to before.
    system_prompt += language_directive(language)
    # Spoken after language, so its markdown rule supersedes the RESPONSE
    # LANGUAGE section's "markdown structure is unchanged" line, which was
    # written for a reply that gets displayed.
    #
    # Not in chart mode. CHART MODE RULES ends with "output the chart block(s)
    # and nothing else", and there the fenced ```chart block IS the answer, so
    # a rule forbidding fences would either break what the frontend renders or
    # simply be ignored. A charted answer asked for by voice still returns a
    # chart â€” the same known limitation the deterministic chart path has.
    if not charting:
        system_prompt += spoken_directive(spoken)

    # 4. Route to best LLM + generate answer
    llm_result = route_and_call(
        query=query,
        context=context,
        memory=memory,
        history=history or [],
        intent=detected_intent,
        system=system_prompt,
    )

    # 4.5 Report only the sources the answer actually used.
    #
    # Retrieval is lexical (BM25), so an unrelated document can match on an
    # incidental word and be included in the context. The model correctly
    # ignores it, but reporting its filename anyway is a fabricated citation.
    # Narrow the retrieved set to the grounded set now that the answer exists.
    retrieved_sources = sources
    sources = grounded_sources(llm_result.get("answer", ""), included)

    for chunk in included:
        score = answer_grounding(
            llm_result.get("answer", ""),
            chunk.get("text", "")
        )
        logger.info(
            "[RAG-CITATION-DEBUG] source=%s score=%.4f",
            chunk.get("source", ""),
            score,
        )

    grounded = bool(sources)
    if retrieved_sources and not sources:
        logger.info(
            "[RAG] dropped %d ungrounded source(s) for query=%r",
            len(retrieved_sources), (query or "")[:80],
        )

    # 5. Audit
    audit = write_audit(chat_id, {
        "user_id": user_id,
        "question": query,
        "intent": detected_intent,
        "mode": mode,
        "results": results,
        "confidence": search_result.get("confidence", 0),
        "provider": llm_result.get("provider"),
        "model": llm_result.get("model"),
    })

    total_ms = int((time.time() - t0) * 1000)

    rewritten_query = search_result.get("rewritten_query", query)
    return {
        "answer": llm_result["answer"],
        "provider": llm_result["provider"],
        "model": llm_result["model"],
        "intent": detected_intent,
        "confidence": search_result.get("confidence", 0),
        "sources": sources,
        # Additive, non-breaking: lets callers distinguish "answered from the
        # corpus" from "answered from model knowledge" without re-deriving it.
        "grounded": grounded,
        "retrieved_sources": retrieved_sources,
        "results": results,
        "fallback": llm_result.get("fallback", False),
        "latency_ms": total_ms,
        "audit_id": audit.get("audit_id"),
        "chat_id": audit.get("chat_id"),
        "mode": mode,
        "config_version": llm_result.get("config_version"),
        "retrievers_used": sorted({
            ch for r in included for ch in r.get("retrieval_channels", [])
        }),
        "prompt_enhanced": rewritten_query.strip() != (query or "").strip(),
        "rewritten_query": rewritten_query,
    }


# -- Command line: local ingest / ask (for local-only testing) -----------------
#   python hybrid_rag_v2.py --ingest FILE.txt [--source NAME] [--workspace default-org] [--force]
#   python hybrid_rag_v2.py --ask "question" [--workspace default-org] [--language mr]
if __name__ == "__main__":
    import argparse
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="EVA hybrid RAG: ingest a text file / ask a question")
    ap.add_argument("--ingest", help="UTF-8 text file to chunk and index")
    ap.add_argument("--source", help="source name (default: the file name)")
    ap.add_argument("--workspace", default="default-org")
    ap.add_argument("--force", action="store_true", help="index even if this source already exists in the workspace")
    ap.add_argument("--ask", help="question to answer through the full pipeline")
    ap.add_argument("--language", default="en")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    print(f"LOCAL_ONLY={LOCAL_ONLY} embed={EMBED_MODEL} chroma={CHROMA_DIR} collection={COLLECTION_NAME}")

    if args.ingest:
        src_name = args.source or Path(args.ingest).name
        ws = resolve_workspace(args.workspace)
        _, _col = _get_chroma()
        existing = 0
        if _col is not None:
            try:
                existing = len(_col.get(where=_chroma_where(ws, src_name), include=[]).get("ids") or [])
            except Exception:
                existing = 0
        if existing and not args.force:
            print(f"'{src_name}' already has {existing} chunks in workspace '{ws}' - skipped (use --force to index again)")
        else:
            body = open(args.ingest, encoding="utf-8-sig", errors="replace").read()
            print(index_document(body, src_name, user_id="cli", workspace_id=ws))
    if args.ask:
        res = answer(args.ask, workspace_id=args.workspace, language=args.language)
        print("answer:", res["answer"])
        print("provider/model:", res["provider"], res["model"])
        print("sources:", res["sources"], "| grounded:", res.get("grounded"), "| channels:", res.get("retrievers_used"))
        print("retrieval query:", res.get("rewritten_query"), "| latency_ms:", res["latency_ms"])
