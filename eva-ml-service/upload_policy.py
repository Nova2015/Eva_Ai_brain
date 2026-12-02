"""
EVA Upload Policy — runtime mode + size/chunk limits.
=====================================================
Lives in the RAG service (eva-ml-service) because that service owns POST
/rag/upload and the embed pipeline. (The task calls this backend/upload/;
placed flat here to match this service's existing flat module layout.)

MODE is read from the EXPLICIT env var EVA_RUNTIME_MODE ONLY: "local" | "hosted".
Default, empty, or any unrecognized value  =>  "hosted"  (the SAFE default).
Mode is NEVER inferred from hostname, port, or NODE_ENV.

- HOSTED: synchronous upload, hard-capped. EVA_MAX_UPLOAD_MB (default 20) AND a
  MAX_CHUNKS ceiling — MB alone does not predict embed load (a 20MB .txt can be
  ~28k chunks; a 20MB scanned PDF a handful). MAX_CHUNKS is the real guard.
- LOCAL: async background jobs (see job_manager). Higher, but NOT "unlimited".
"""
import os


def is_local_mode() -> bool:
    """True only when EVA_RUNTIME_MODE == 'local' (explicit). Everything else => hosted."""
    return os.getenv("EVA_RUNTIME_MODE", "hosted").strip().lower() == "local"


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def get_upload_limit_mb() -> int:
    # Local default 900MB; hosted default 20MB. Both overridable via EVA_MAX_UPLOAD_MB.
    return _int_env("EVA_MAX_UPLOAD_MB", 900 if is_local_mode() else 20)


def get_max_chunks() -> int:
    # Local default 50000 (async, no request window); hosted default 1200 (must fit
    # inside the HF request window — see Step 0(b) throughput math).
    return _int_env("EVA_MAX_CHUNKS", 500000 if is_local_mode() else 1200)


def validate_upload_size(size_bytes: int):
    """Return None if OK, else a FILE_TOO_LARGE payload (reject BEFORE reading/extracting)."""
    limit_mb = get_upload_limit_mb()
    if size_bytes > limit_mb * 1024 * 1024:
        return {
            "error": "FILE_TOO_LARGE",
            "max_mb": limit_mb,
            "mode": "local" if is_local_mode() else "hosted",
            "detail": f"File exceeds the {limit_mb} MB limit for {'local' if is_local_mode() else 'hosted'} mode.",
        }
    return None


def validate_chunk_count(n_chunks: int):
    """Return None if OK, else a TOO_MANY_CHUNKS payload. Check AFTER chunking, BEFORE embedding."""
    max_chunks = get_max_chunks()
    if n_chunks > max_chunks:
        return {
            "error": "TOO_MANY_CHUNKS",
            "max_chunks": max_chunks,
            "chunks": n_chunks,
            "mode": "local" if is_local_mode() else "hosted",
            "detail": f"Document produced {n_chunks} chunks, over the {max_chunks}-chunk limit for "
                      f"{'local' if is_local_mode() else 'hosted'} mode.",
        }
    return None


def limits_payload() -> dict:
    """Served to the frontend so it fetches the REAL limit instead of hardcoding 20MB."""
    max_mb = get_upload_limit_mb()
    return {
        "mode": "local" if is_local_mode() else "hosted",
        "max_upload_mb": max_mb,
        "max_upload_label": f"{max_mb}MB",
        "max_chunks": get_max_chunks(),
        "async_jobs": True,
    }
