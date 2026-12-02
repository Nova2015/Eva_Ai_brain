"""
Update 57 — Knowledge Expansion
===============================
Ingestion sources that feed the EXISTING RAG index (index_document →
Supabase/pgvector) — no second store, no new retrieval path:

  POST /knowledge/github    GitHub repository → text/code/docs files (job)
  POST /knowledge/website   Same-domain website/docs crawl, BFS depth 2 (job)
  POST /knowledge/arxiv     arXiv paper PDF → extracted text (job)
  POST /knowledge/youtube   YouTube video transcript (synchronous — small)
  GET  /knowledge/sources   Indexed sources grouped by origin type
  GET  /knowledge/jobs/{id} Job status (shared in-memory job_manager)

Re-ingest = REPLACE: before indexing a source, its existing chunks in the
workspace are deleted, so crawls can be re-run without duplicating rows.

Deliberately absent: audio-file transcription — Whisper on cpu-basic would
add a heavy dependency for multi-minute runs; YouTube transcripts cover the
"video → text" path. User uploads/PDF/DOCX already exist at /rag/upload.

Caps protect the free-tier database: files per repo, pages per crawl,
bytes per document, chunks per job.

Auth: X-Train-Key vs env TRAIN_ADMIN_KEY on mutations (same convention as
the Dataset Center, Model Registry and Training Jobs).
"""

import logging
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

import job_manager as jm
from hybrid_rag_v2 import _get_db, index_document, resolve_workspace, RAG_TABLE, RAG_READ_ONLY

logger = logging.getLogger(__name__)
router = APIRouter()

def require_rag_writable():
    if RAG_READ_ONLY:
        raise HTTPException(status_code=403, detail="RAG is read-only; ingestion is disabled")

ADMIN_KEY = os.getenv("TRAIN_ADMIN_KEY", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")

MAX_FILE_BYTES = 200_000
MAX_DOC_CHARS = 150_000
MAX_JOB_CHUNKS = 2000

TEXT_EXTS = {".md", ".rst", ".txt", ".py", ".js", ".ts", ".tsx", ".jsx", ".json",
             ".yaml", ".yml", ".toml", ".html", ".css", ".java", ".go", ".rs",
             ".c", ".h", ".cpp", ".sh", ".sql"}
# Well-known files with no extension (octocat/Hello-World is literally one
# bare "README" — caught by live verification)
EXTENSIONLESS_FILES = {"readme", "license", "dockerfile", "makefile", "changelog", "notice"}


def _is_text_file(path: str) -> bool:
    p = Path(path)
    return p.suffix.lower() in TEXT_EXTS or p.name.lower() in EXTENSIONLESS_FILES
SKIP_URL_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf", ".zip",
                 ".gz", ".mp4", ".mp3", ".woff", ".woff2", ".ttf", ".css", ".js"}


def require_train_admin(x_train_key: Optional[str] = Header(None, alias="X-Train-Key")) -> bool:
    if ADMIN_KEY and x_train_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="X-Train-Key required")
    return True


def _replace_and_index(text: str, source: str, workspace_id: str, metadata: Dict[str, Any]) -> int:
    """Delete any existing chunks for this source, then index. Returns chunks
    created. Replacement keeps re-runs idempotent instead of duplicating."""
    if RAG_READ_ONLY:
        raise HTTPException(status_code=403, detail="RAG is read-only; source replacement is disabled")
    ws = resolve_workspace(workspace_id)
    conn = _get_db()
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {RAG_TABLE} WHERE workspace_id = %s AND source = %s",
                (ws, source),
            )
    result = index_document(
        text=text[:MAX_DOC_CHARS], source=source, workspace_id=ws, metadata=metadata
    )
    if not result.get("ok"):
        # A document too small to yield any chunk is "nothing to index",
        # not a failure (octocat/Hello-World's README is 13 bytes).
        if result.get("error") == "No text extracted":
            return 0
        raise RuntimeError(result.get("error", "indexing failed"))
    return int(result.get("chunks", 0))


# ── GitHub repository ingestion ──────────────────────────────────────────────

class GitHubBody(BaseModel):
    repo: str                       # "owner/name"
    branch: Optional[str] = None    # default: repository default branch
    max_files: int = 25
    workspace_id: Optional[str] = None


def _run_github_job(job_id: str, repo: str, branch: Optional[str], max_files: int, workspace_id: str) -> None:
    try:
        headers = {"User-Agent": "EVA-Knowledge/1.0"}
        if GITHUB_TOKEN:
            headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
        with httpx.Client(timeout=30, headers=headers, follow_redirects=True) as client:
            if not branch:
                meta = client.get(f"https://api.github.com/repos/{repo}")
                meta.raise_for_status()
                branch = meta.json().get("default_branch", "main")
            jm.update_job(job_id, status=jm.PARSING, progress=10,
                          current_step=f"Listing tree of {repo}@{branch}")
            tree = client.get(
                f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1"
            )
            tree.raise_for_status()
            files = [
                item for item in tree.json().get("tree", [])
                if item.get("type") == "blob"
                and _is_text_file(item.get("path", ""))
                and item.get("size", 0) <= MAX_FILE_BYTES
            ][:max(1, min(max_files, 100))]
            if not files:
                raise ValueError("No indexable text files found in the repository tree")

            total_chunks, indexed, skipped, errors = 0, 0, 0, 0
            for i, item in enumerate(files):
                if jm.is_cancelled(job_id) or total_chunks >= MAX_JOB_CHUNKS:
                    break
                path = item["path"]
                jm.update_job(job_id, status=jm.INDEXING,
                              progress=10 + int(85 * i / len(files)),
                              current_step=f"Indexing {path}", chunk_count=total_chunks)
                try:
                    raw = client.get(
                        f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"
                    )
                    raw.raise_for_status()
                    n = _replace_and_index(
                        raw.text, f"github:{repo}/{path}", workspace_id,
                        {"type": "github", "repo": repo, "path": path, "branch": branch},
                    )
                    if n:
                        total_chunks += n
                        indexed += 1
                    else:
                        skipped += 1  # too small to chunk — not an error
                except Exception as e:
                    errors += 1
                    logger.warning("github file %s failed: %s", path, type(e).__name__)
        jm.update_job(job_id, status=jm.COMPLETE, progress=100,
                      current_step="Complete", chunk_count=total_chunks,
                      result={"repo": repo, "branch": branch, "files_indexed": indexed,
                              "files_skipped": skipped, "files_failed": errors,
                              "chunks": total_chunks})
    except Exception as e:
        jm.update_job(job_id, status=jm.FAILED, progress=100,
                      error=f"{type(e).__name__}: {str(e)[:200]}")


@router.post("/github", dependencies=[Depends(require_rag_writable)])
async def ingest_github(body: GitHubBody, _: bool = Depends(require_train_admin)):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", body.repo or ""):
        raise HTTPException(status_code=400, detail="repo must be 'owner/name'")
    job_id = uuid.uuid4().hex[:12]
    jm.create_job(job_id, filename=f"github:{body.repo}")
    threading.Thread(
        target=_run_github_job,
        args=(job_id, body.repo, body.branch, body.max_files,
              resolve_workspace(body.workspace_id)),
        daemon=True,
    ).start()
    return {"ok": True, "job_id": job_id, "status": jm.QUEUED}


# ── Website / documentation crawl ────────────────────────────────────────────

class WebsiteBody(BaseModel):
    url: str
    max_pages: int = 8
    workspace_id: Optional[str] = None


def _extract_links(html: str, base_url: str, netloc: str) -> List[str]:
    links = []
    for href in re.findall(r'href="([^"]+)"', html):
        full = urljoin(base_url, href.strip())
        p = urlparse(full)
        if p.scheme not in ("http", "https") or p.netloc != netloc:
            continue
        if Path(p.path).suffix.lower() in SKIP_URL_EXTS:
            continue
        links.append(full.split("#")[0])
    return links


def _run_website_job(job_id: str, url: str, max_pages: int, workspace_id: str) -> None:
    from rag_routes_v2 import _strip_html
    try:
        netloc = urlparse(url).netloc
        queue: List[Tuple[str, int]] = [(url, 0)]
        seen = {url}
        total_chunks, indexed = 0, 0
        with httpx.Client(timeout=20, follow_redirects=True,
                          headers={"User-Agent": "EVA-Knowledge/1.0"}) as client:
            while queue and indexed < max_pages and total_chunks < MAX_JOB_CHUNKS:
                if jm.is_cancelled(job_id):
                    break
                page_url, depth = queue.pop(0)
                jm.update_job(job_id, status=jm.INDEXING,
                              progress=int(90 * indexed / max_pages),
                              current_step=f"Crawling {page_url}", chunk_count=total_chunks)
                try:
                    r = client.get(page_url)
                    r.raise_for_status()
                    if "text/html" not in r.headers.get("content-type", "text/html"):
                        continue
                    text = _strip_html(r.text)
                    if len(text) >= 200:
                        total_chunks += _replace_and_index(
                            text, page_url, workspace_id,
                            {"type": "web", "url": page_url},
                        )
                        indexed += 1
                    if depth < 2:
                        for link in _extract_links(r.text, page_url, netloc):
                            if link not in seen and len(seen) < 200:
                                seen.add(link)
                                queue.append((link, depth + 1))
                except Exception as e:
                    logger.warning("crawl %s failed: %s", page_url, type(e).__name__)
        jm.update_job(job_id, status=jm.COMPLETE, progress=100,
                      current_step="Complete", chunk_count=total_chunks,
                      result={"start_url": url, "pages_indexed": indexed, "chunks": total_chunks})
    except Exception as e:
        jm.update_job(job_id, status=jm.FAILED, progress=100,
                      error=f"{type(e).__name__}: {str(e)[:200]}")


@router.post("/website", dependencies=[Depends(require_rag_writable)])
async def ingest_website(body: WebsiteBody, _: bool = Depends(require_train_admin)):
    if not body.url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="url must be http(s)")
    job_id = uuid.uuid4().hex[:12]
    jm.create_job(job_id, filename=f"web:{body.url}")
    threading.Thread(
        target=_run_website_job,
        args=(job_id, body.url, max(1, min(body.max_pages, 25)),
              resolve_workspace(body.workspace_id)),
        daemon=True,
    ).start()
    return {"ok": True, "job_id": job_id, "status": jm.QUEUED}


# ── arXiv research papers ────────────────────────────────────────────────────

class ArxivBody(BaseModel):
    paper: str                      # id like "1706.03762" or an arxiv.org URL
    workspace_id: Optional[str] = None


def _arxiv_id(value: str) -> str:
    m = re.search(r"(\d{4}\.\d{4,5})(v\d+)?", value or "")
    if not m:
        raise HTTPException(status_code=400, detail="Could not parse an arXiv id (e.g. 1706.03762)")
    return m.group(1) + (m.group(2) or "")


def _run_arxiv_job(job_id: str, paper_id: str, workspace_id: str) -> None:
    import tempfile
    from rag_routes_v2 import _extract_text
    try:
        jm.update_job(job_id, status=jm.PARSING, progress=10,
                      current_step=f"Downloading arXiv {paper_id}")
        with httpx.Client(timeout=60, follow_redirects=True,
                          headers={"User-Agent": "EVA-Knowledge/1.0"}) as client:
            r = client.get(f"https://arxiv.org/pdf/{paper_id}")
            r.raise_for_status()
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(r.content)
            tmp_path = Path(tmp.name)
        try:
            jm.update_job(job_id, status=jm.CHUNKING, progress=40, current_step="Extracting text")
            text = _extract_text(tmp_path, ".pdf")
        finally:
            tmp_path.unlink(missing_ok=True)
        if not text or len(text.strip()) < 500:
            raise ValueError("PDF text extraction produced too little text")
        jm.update_job(job_id, status=jm.INDEXING, progress=60, current_step="Embedding + indexing")
        chunks = _replace_and_index(
            text, f"arxiv:{paper_id}", workspace_id,
            {"type": "arxiv", "paper_id": paper_id, "url": f"https://arxiv.org/abs/{paper_id}"},
        )
        jm.update_job(job_id, status=jm.COMPLETE, progress=100, current_step="Complete",
                      chunk_count=chunks, result={"paper_id": paper_id, "chunks": chunks})
    except Exception as e:
        jm.update_job(job_id, status=jm.FAILED, progress=100,
                      error=f"{type(e).__name__}: {str(e)[:200]}")


@router.post("/arxiv", dependencies=[Depends(require_rag_writable)])
async def ingest_arxiv(body: ArxivBody, _: bool = Depends(require_train_admin)):
    paper_id = _arxiv_id(body.paper)
    job_id = uuid.uuid4().hex[:12]
    jm.create_job(job_id, filename=f"arxiv:{paper_id}")
    threading.Thread(
        target=_run_arxiv_job,
        args=(job_id, paper_id, resolve_workspace(body.workspace_id)),
        daemon=True,
    ).start()
    return {"ok": True, "job_id": job_id, "paper_id": paper_id, "status": jm.QUEUED}


# ── YouTube transcripts (synchronous — one small fetch) ──────────────────────

class YouTubeBody(BaseModel):
    video: str                      # URL or bare 11-char video id
    workspace_id: Optional[str] = None


def _video_id(value: str) -> str:
    value = (value or "").strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", value)
    if m:
        return m.group(1)
    if re.fullmatch(r"[\w-]{11}", value):
        return value
    raise HTTPException(status_code=400, detail="Could not parse a YouTube video id")


@router.post("/youtube", dependencies=[Depends(require_rag_writable)])
async def ingest_youtube(body: YouTubeBody, _: bool = Depends(require_train_admin)):
    vid = _video_id(body.video)
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        langs = ["en", "en-US", "hi"]
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            # youtube-transcript-api < 1.0 (classmethod API)
            segments = YouTubeTranscriptApi.get_transcript(vid, languages=langs)
            text = " ".join(s.get("text", "") for s in segments).strip()
        else:
            # >= 1.0: instance API returning snippet objects
            fetched = YouTubeTranscriptApi().fetch(vid, languages=langs)
            text = " ".join(
                (getattr(sn, "text", None) or (sn.get("text", "") if isinstance(sn, dict) else ""))
                for sn in fetched
            ).strip()
    except HTTPException:
        raise
    except Exception as e:
        # YouTube frequently blocks datacenter IPs for transcript fetches;
        # surface the real failure instead of pretending.
        raise HTTPException(status_code=502, detail=f"Transcript fetch failed: {type(e).__name__}: {str(e)[:200]}")
    if len(text) < 100:
        raise HTTPException(status_code=422, detail="Transcript too short to index")
    chunks = _replace_and_index(
        text, f"youtube:{vid}", resolve_workspace(body.workspace_id),
        {"type": "youtube", "video_id": vid, "url": f"https://www.youtube.com/watch?v={vid}"},
    )
    return {"ok": True, "video_id": vid, "chunks": chunks, "transcript_chars": len(text)}


# ── Sources listing + job polling ────────────────────────────────────────────

def _source_type(source: str) -> str:
    if source.startswith("github:"):
        return "github"
    if source.startswith("youtube:"):
        return "youtube"
    if source.startswith("arxiv:"):
        return "arxiv"
    if source.startswith(("http://", "https://")):
        return "web"
    return "upload"


@router.get("/sources")
async def list_sources(workspace_id: Optional[str] = None):
    ws = resolve_workspace(workspace_id)
    conn = _get_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Vector store unavailable")
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT source, count(*) FROM {RAG_TABLE} WHERE workspace_id = %s "
            f"GROUP BY source ORDER BY count(*) DESC",
            (ws,),
        )
        rows = cur.fetchall()
    by_type: Dict[str, Dict[str, Any]] = {}
    for source, count in rows:
        t = _source_type(source or "")
        bucket = by_type.setdefault(t, {"sources": 0, "chunks": 0, "items": []})
        bucket["sources"] += 1
        bucket["chunks"] += count
        if len(bucket["items"]) < 50:
            bucket["items"].append({"source": source, "chunks": count})
    return {"workspace_id": ws, "total_sources": len(rows), "by_type": by_type}


@router.get("/jobs/{job_id}")
async def knowledge_job(job_id: str):
    job = jm.get_job(job_id)
    if job.get("status") == "NOT_FOUND":
        raise HTTPException(status_code=404, detail=job["error"])
    return job
