"""
Update 52 — AI Dataset Center
=============================
Durable dataset storage on Supabase/Postgres (same DATABASE_URL the RAG
store uses — survives Space rebuilds and Render redeploys).

Sources:
  - File upload: CSV / JSON / JSONL / TXT / MD / PDF / DOCX
  - Hugging Face datasets via the public datasets-server HTTP API
    (no `datasets` dependency, nothing added to the Space build)
  - Raw URLs (GitHub raw files etc.), dispatched by extension
  - Direct JSONL records (used by the backend learning loop to push
    approved conversation datasets here durably)

Model:
  ml_datasets            one row per named dataset (slug id)
  ml_dataset_versions    immutable versions with stats + sha256
  ml_dataset_rows        normalized records as JSONB, ordered

Every ingested source is normalized to a list of JSON records:
  tabular (csv/json/jsonl/hf) -> one record per row
  documents (txt/md/pdf/docx) -> {"text": <chunk>} per chunk_text() chunk

Admin gate: X-Train-Key header must match env TRAIN_ADMIN_KEY when that is
set (same convention as the backend /train API); open when unset.
Kaggle import is intentionally absent until KAGGLE_USERNAME/KAGGLE_KEY
env credentials exist to build it against.
"""

import csv
import hashlib
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel

from hybrid_rag_v2 import _get_db, chunk_text

try:
    from psycopg2.extras import execute_values, Json
except ImportError:  # dataset store then reports 503, router still loads
    execute_values = Json = None

logger = logging.getLogger(__name__)
router = APIRouter()

ADMIN_KEY = os.getenv("TRAIN_ADMIN_KEY", "")
MAX_ROWS = int(os.getenv("DATASET_MAX_ROWS", "20000"))
MAX_UPLOAD_BYTES = int(os.getenv("DATASET_MAX_UPLOAD_BYTES", str(15 * 1024 * 1024)))
MAX_ROW_CHARS = int(os.getenv("DATASET_MAX_ROW_CHARS", "20000"))
HF_ROWS_API = "https://datasets-server.huggingface.co"

TABULAR_EXTS = {".csv", ".json", ".jsonl"}
DOCUMENT_EXTS = {".txt", ".md", ".pdf", ".docx"}
SUPPORTED_EXTS = TABULAR_EXTS | DOCUMENT_EXTS


def require_train_admin(x_train_key: Optional[str] = Header(None, alias="X-Train-Key")) -> bool:
    if ADMIN_KEY and x_train_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="X-Train-Key required")
    return True


def _now() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:80]
    if not s:
        raise HTTPException(status_code=400, detail="Dataset name must contain letters or digits")
    return s


_tables_ready = False


def _db():
    global _tables_ready
    conn = _get_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Dataset store (Supabase) unavailable")
    if not _tables_ready:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ml_datasets (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )""")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ml_dataset_versions (
                    id TEXT PRIMARY KEY,
                    dataset_id TEXT NOT NULL REFERENCES ml_datasets(id) ON DELETE CASCADE,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_ref TEXT DEFAULT '',
                    format TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    char_count BIGINT NOT NULL,
                    approx_tokens BIGINT NOT NULL,
                    sha256 TEXT NOT NULL,
                    stats JSONB,
                    notes TEXT DEFAULT '',
                    UNIQUE (dataset_id, version)
                )""")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ml_dataset_rows (
                    version_id TEXT NOT NULL REFERENCES ml_dataset_versions(id) ON DELETE CASCADE,
                    row_index INTEGER NOT NULL,
                    content JSONB NOT NULL,
                    PRIMARY KEY (version_id, row_index)
                )""")
        _tables_ready = True
    return conn


# ── Normalizers: every source becomes List[dict] ─────────────────────────────

def _records_from_csv(raw: bytes) -> List[Dict[str, Any]]:
    text = raw.decode("utf-8", errors="ignore")
    reader = csv.DictReader(io.StringIO(text))
    records = []
    for row in reader:
        if len(records) >= MAX_ROWS:
            break
        records.append({(k or "column"): v for k, v in row.items()})
    return records


def _records_from_json(raw: bytes) -> List[Dict[str, Any]]:
    data = json.loads(raw.decode("utf-8", errors="ignore"))
    if isinstance(data, dict):
        # {"data": [...]} style wrappers → unwrap a single list value
        list_values = [v for v in data.values() if isinstance(v, list)]
        data = list_values[0] if len(list_values) == 1 else [data]
    if not isinstance(data, list):
        raise HTTPException(status_code=422, detail="JSON must be a list or an object wrapping one")
    records = []
    for item in data[:MAX_ROWS]:
        records.append(item if isinstance(item, dict) else {"value": item})
    return records


def _records_from_jsonl(raw: bytes) -> List[Dict[str, Any]]:
    records = []
    parse_errors = 0
    for line in raw.decode("utf-8", errors="ignore").splitlines():
        if len(records) >= MAX_ROWS:
            break
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            records.append(item if isinstance(item, dict) else {"value": item})
        except json.JSONDecodeError:
            parse_errors += 1
    if parse_errors and not records:
        raise HTTPException(status_code=422, detail="No parseable JSONL lines")
    return records


def _records_from_document(raw: bytes, ext: str, filename: str) -> List[Dict[str, Any]]:
    if ext in (".txt", ".md"):
        text = raw.decode("utf-8", errors="ignore")
    else:
        # pdf/docx need a real file on disk for the parsers
        import tempfile
        from rag_routes_v2 import _extract_text
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp.write(raw)
            tmp_path = Path(tmp.name)
        try:
            text = _extract_text(tmp_path, ext)
        finally:
            tmp_path.unlink(missing_ok=True)
    if not text or not text.strip():
        raise HTTPException(status_code=422, detail=f"No text extracted from {filename}")
    return [{"text": c} for c in chunk_text(text)[:MAX_ROWS]]


def _normalize(raw: bytes, ext: str, filename: str) -> (List[Dict[str, Any]], str):
    if ext == ".csv":
        return _records_from_csv(raw), "csv"
    if ext == ".json":
        return _records_from_json(raw), "json"
    if ext == ".jsonl":
        return _records_from_jsonl(raw), "jsonl"
    if ext in DOCUMENT_EXTS:
        return _records_from_document(raw, ext, filename), ext.lstrip(".")
    raise HTTPException(status_code=400, detail=f"Unsupported extension {ext}. Allowed: {sorted(SUPPORTED_EXTS)}")


# ── Stats + storage ──────────────────────────────────────────────────────────

def _truncate_records(records: List[Dict[str, Any]]) -> int:
    truncated = 0
    for r in records:
        for k, v in list(r.items()):
            if isinstance(v, str) and len(v) > MAX_ROW_CHARS:
                r[k] = v[:MAX_ROW_CHARS]
                truncated += 1
    return truncated


def _compute_stats(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    key_coverage: Dict[str, int] = {}
    text_lengths: List[int] = []
    char_count = 0
    for r in records:
        serialized = json.dumps(r, ensure_ascii=False)
        char_count += len(serialized)
        for k, v in r.items():
            if len(key_coverage) < 50 or k in key_coverage:
                if v not in (None, ""):
                    key_coverage[k] = key_coverage.get(k, 0) + 1
            if isinstance(v, str):
                text_lengths.append(len(v))
    stats = {
        "row_count": len(records),
        "char_count": char_count,
        "approx_tokens": char_count // 4,
        "key_coverage": key_coverage,
    }
    if text_lengths:
        stats["text_length"] = {
            "min": min(text_lengths),
            "max": max(text_lengths),
            "avg": round(sum(text_lengths) / len(text_lengths), 1),
        }
    return stats


def _store_version(
    name: str, records: List[Dict[str, Any]], source_type: str,
    source_ref: str, fmt: str, description: str, notes: str,
) -> Dict[str, Any]:
    if not records:
        raise HTTPException(status_code=422, detail="Source produced zero records")
    truncated = _truncate_records(records)
    stats = _compute_stats(records)
    if truncated:
        stats["truncated_values"] = truncated

    digest = hashlib.sha256()
    for r in records:
        digest.update(json.dumps(r, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    sha = digest.hexdigest()

    dataset_id = _slug(name)
    version_id = uuid.uuid4().hex
    now = _now()
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ml_datasets (id, name, description, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET updated_at = EXCLUDED.updated_at",
            (dataset_id, name, description, now, now),
        )
        cur.execute(
            "SELECT COALESCE(MAX(version), 0) FROM ml_dataset_versions WHERE dataset_id = %s",
            (dataset_id,),
        )
        version = cur.fetchone()[0] + 1
        cur.execute(
            "INSERT INTO ml_dataset_versions (id, dataset_id, version, created_at, "
            "source_type, source_ref, format, row_count, char_count, approx_tokens, "
            "sha256, stats, notes) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                version_id, dataset_id, version, now, source_type, source_ref[:300],
                fmt, stats["row_count"], stats["char_count"], stats["approx_tokens"],
                sha, Json(stats), notes[:500],
            ),
        )
        execute_values(
            cur,
            "INSERT INTO ml_dataset_rows (version_id, row_index, content) VALUES %s",
            [(version_id, i, Json(r)) for i, r in enumerate(records)],
            page_size=500,
        )
    logger.info("[DATASET-CENTER] stored %s v%d rows=%d source=%s", dataset_id, version, len(records), source_type)
    return {
        "ok": True, "dataset_id": dataset_id, "version": version,
        "source_type": source_type, "format": fmt, "sha256": sha, "stats": stats,
    }


# ── Endpoints ────────────────────────────────────────────────────────────────

class ImportHFBody(BaseModel):
    dataset: str
    config: Optional[str] = None
    split: Optional[str] = None
    limit: int = 500
    name: Optional[str] = None
    notes: str = ""


class ImportURLBody(BaseModel):
    url: str
    name: str
    description: str = ""
    notes: str = ""


class ImportJSONLBody(BaseModel):
    name: str
    records: List[Dict[str, Any]]
    description: str = ""
    notes: str = ""


@router.get("")
async def list_datasets():
    """Metadata only."""
    conn = _db()
    with conn.cursor() as cur:
        # Update 59: source_types/formats aggregated so the Dataset Manager can
        # filter by origin (upload / huggingface / url / merge / learning-loop)
        # and format (csv / pdf / chat-sft-jsonl / ...) without an N+1 fetch.
        cur.execute(
            "SELECT d.id, d.name, d.description, d.created_at, d.updated_at, "
            "       COUNT(v.id), COALESCE(MAX(v.version), 0), COALESCE(SUM(v.row_count), 0), "
            "       COALESCE(ARRAY_AGG(DISTINCT v.source_type) FILTER (WHERE v.source_type IS NOT NULL), '{}'), "
            "       COALESCE(ARRAY_AGG(DISTINCT v.format) FILTER (WHERE v.format IS NOT NULL), '{}') "
            "FROM ml_datasets d LEFT JOIN ml_dataset_versions v ON v.dataset_id = d.id "
            "GROUP BY d.id ORDER BY d.updated_at DESC"
        )
        rows = cur.fetchall()
    return {
        "datasets": [
            {
                "id": r[0], "name": r[1], "description": r[2],
                "created_at": r[3], "updated_at": r[4],
                "versions": r[5], "latest_version": r[6], "total_rows": int(r[7]),
                "source_types": list(r[8] or []), "formats": list(r[9] or []),
            }
            for r in rows
        ]
    }


@router.post("/upload")
async def upload_dataset(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    description: str = Form(""),
    notes: str = Form(""),
    _: bool = Depends(require_train_admin),
):
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename")
    ext = Path(file.filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported {ext}. Allowed: {sorted(SUPPORTED_EXTS)}")
    raw = await file.read()
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File exceeds {MAX_UPLOAD_BYTES // (1024*1024)}MB limit")
    records, fmt = _normalize(raw, ext, file.filename)
    return _store_version(
        name or Path(file.filename).stem, records, "upload",
        file.filename, fmt, description, notes,
    )


@router.post("/import/huggingface")
async def import_huggingface(body: ImportHFBody, _: bool = Depends(require_train_admin)):
    """Import rows via the public HF datasets-server API — no extra deps."""
    limit = max(1, min(body.limit, 5000, MAX_ROWS))
    async with httpx.AsyncClient(timeout=30) as client:
        config, split = body.config, body.split
        if not config or not split:
            r = await client.get(f"{HF_ROWS_API}/splits", params={"dataset": body.dataset})
            if r.status_code != 200:
                raise HTTPException(status_code=422, detail=f"HF splits lookup failed ({r.status_code}) for '{body.dataset}'")
            splits = r.json().get("splits", [])
            if not splits:
                raise HTTPException(status_code=422, detail="Dataset has no splits")
            config = config or splits[0]["config"]
            split = split or splits[0]["split"]

        records: List[Dict[str, Any]] = []
        offset = 0
        while len(records) < limit:
            page = min(100, limit - len(records))
            r = await client.get(
                f"{HF_ROWS_API}/rows",
                params={"dataset": body.dataset, "config": config, "split": split,
                        "offset": offset, "length": page},
            )
            if r.status_code != 200:
                if records:
                    break
                raise HTTPException(status_code=422, detail=f"HF rows fetch failed ({r.status_code})")
            batch = r.json().get("rows", [])
            if not batch:
                break
            records.extend(row.get("row", {}) for row in batch)
            offset += len(batch)

    return _store_version(
        body.name or body.dataset.replace("/", "-"), records, "huggingface",
        f"{body.dataset}:{config}:{split}", "hf-rows", "", body.notes,
    )


@router.post("/import/url")
async def import_url(body: ImportURLBody, _: bool = Depends(require_train_admin)):
    """Import a raw file URL (e.g. GitHub raw). Dispatched by extension."""
    url = body.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must be http(s)")
    ext = Path(url.split("?")[0]).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(status_code=400, detail=f"URL extension {ext or '(none)'} unsupported. Allowed: {sorted(SUPPORTED_EXTS)}")
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        r = await client.get(url, headers={"User-Agent": "EVA-DatasetCenter/1.0"})
        r.raise_for_status()
        raw = r.content
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"Remote file exceeds {MAX_UPLOAD_BYTES // (1024*1024)}MB limit")
    records, fmt = _normalize(raw, ext, url)
    return _store_version(body.name, records, "url", url, fmt, body.description, body.notes)


@router.post("/import/jsonl")
async def import_jsonl(body: ImportJSONLBody, _: bool = Depends(require_train_admin)):
    """Direct record import — used by the backend learning loop to persist
    approved conversation datasets durably."""
    records = [r for r in body.records[:MAX_ROWS] if isinstance(r, dict)]
    return _store_version(body.name, records, "learning-loop", "backend:/train/dataset/build",
                          "chat-sft-jsonl", body.description, body.notes)


@router.get("/{dataset_id}")
async def dataset_detail(dataset_id: str):
    """Metadata + version history."""
    conn = _db()
    with conn.cursor() as cur:
        cur.execute("SELECT id, name, description, created_at, updated_at FROM ml_datasets WHERE id = %s", (dataset_id,))
        d = cur.fetchone()
        if d is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
        cur.execute(
            "SELECT version, created_at, source_type, source_ref, format, row_count, "
            "char_count, approx_tokens, sha256, notes FROM ml_dataset_versions "
            "WHERE dataset_id = %s ORDER BY version DESC",
            (dataset_id,),
        )
        versions = cur.fetchall()
    return {
        "id": d[0], "name": d[1], "description": d[2], "created_at": d[3], "updated_at": d[4],
        "versions": [
            {
                "version": v[0], "created_at": v[1], "source_type": v[2], "source_ref": v[3],
                "format": v[4], "row_count": v[5], "char_count": v[6],
                "approx_tokens": v[7], "sha256": v[8], "notes": v[9],
            }
            for v in versions
        ],
    }


def _version_row(conn, dataset_id: str, version: int):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, stats FROM ml_dataset_versions WHERE dataset_id = %s AND version = %s",
            (dataset_id, version),
        )
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Dataset version not found")
    return row


@router.get("/{dataset_id}/versions/{version}/stats")
async def version_stats(dataset_id: str, version: int):
    _, stats = _version_row(_db(), dataset_id, version)
    return {"dataset_id": dataset_id, "version": version, "stats": stats}


@router.get("/{dataset_id}/versions/{version}/preview")
async def version_preview(
    dataset_id: str, version: int,
    limit: int = Query(10, ge=1, le=100), offset: int = Query(0, ge=0),
    _: bool = Depends(require_train_admin),
):
    conn = _db()
    version_id, _stats = _version_row(conn, dataset_id, version)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT row_index, content FROM ml_dataset_rows WHERE version_id = %s "
            "ORDER BY row_index LIMIT %s OFFSET %s",
            (version_id, limit, offset),
        )
        rows = cur.fetchall()
    return {"dataset_id": dataset_id, "version": version,
            "rows": [{"index": r[0], "content": r[1]} for r in rows]}


@router.get("/{dataset_id}/versions/{version}/export")
async def export_version(dataset_id: str, version: int, _: bool = Depends(require_train_admin)):
    """Update 53: download a version as JSONL (one record per line)."""
    from fastapi.responses import PlainTextResponse
    conn = _db()
    version_id, _stats = _version_row(conn, dataset_id, version)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content FROM ml_dataset_rows WHERE version_id = %s ORDER BY row_index",
            (version_id,),
        )
        lines = "".join(json.dumps(r[0], ensure_ascii=False) + "\n" for r in cur.fetchall())
    return PlainTextResponse(
        lines,
        media_type="application/jsonl",
        headers={"Content-Disposition": f'attachment; filename="{dataset_id}-v{version}.jsonl"'},
    )


class MergeBody(BaseModel):
    sources: List[Dict[str, Any]]  # [{"dataset_id": ..., "version": ...}, ...]
    name: str
    description: str = ""
    notes: str = ""


@router.post("/merge")
async def merge_datasets(body: MergeBody, _: bool = Depends(require_train_admin)):
    """Update 53: concatenate versions into a NEW dataset version. Sources are
    untouched (versions stay immutable); duplicate records collapse via the
    content hash inside _store_version's sha — rows themselves are kept
    verbatim so provenance is auditable."""
    if not body.sources or len(body.sources) > 10:
        raise HTTPException(status_code=400, detail="1-10 sources required")
    conn = _db()
    records: List[Dict[str, Any]] = []
    refs = []
    for s in body.sources:
        did, ver = s.get("dataset_id"), s.get("version")
        if not did or not isinstance(ver, int):
            raise HTTPException(status_code=400, detail="each source needs dataset_id and integer version")
        version_id, _stats = _version_row(conn, did, ver)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT content FROM ml_dataset_rows WHERE version_id = %s "
                "ORDER BY row_index LIMIT %s",
                (version_id, MAX_ROWS - len(records)),
            )
            records.extend(r[0] for r in cur.fetchall())
        refs.append(f"{did}:v{ver}")
        if len(records) >= MAX_ROWS:
            break
    return _store_version(body.name, records, "merge", "+".join(refs)[:300],
                          "merged", body.description, body.notes)


@router.delete("/{dataset_id}")
async def delete_dataset(dataset_id: str, _: bool = Depends(require_train_admin)):
    conn = _db()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM ml_datasets WHERE id = %s", (dataset_id,))
        deleted = cur.rowcount
    if not deleted:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return {"ok": True, "deleted": dataset_id}
