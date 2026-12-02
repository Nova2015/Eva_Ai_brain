"""
EVA Code Workspace — API Routes
Mount this router in your main FastAPI app:
    from code_workspace.code_routes import router as code_router
    app.include_router(code_router, prefix="/code", tags=["Code Workspace"])
"""
from __future__ import annotations
import io, zipfile
from typing import Optional

from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, validator

# Local modules (place all four files in backend/code_workspace/)
from code_analyzer import analyze_code
from code_generator import fix_code, generate_code, refactor_code
from patch_builder import build_patch

router = APIRouter()

# ── Security constants ───────────────────────────────────────────────────────
MAX_CODE_CHARS   = 40_000   # ~10k tokens
MAX_PROMPT_CHARS = 2_000
MAX_ZIP_BYTES    = 10 * 1024 * 1024  # 10 MB

BLOCKED_EXTENSIONS = {
    ".exe", ".dll", ".so", ".bin", ".bat", ".cmd", ".ps1",
    ".sh",  ".bash", ".vbs", ".msi", ".dmg", ".apk",
    ".env", ".pem", ".key", ".pfx", ".p12",
}

BLOCKED_PATTERNS = [
    "rm -rf", "os.system", "subprocess.call", "__import__",
    "eval(", "exec(", "pickle.loads",
]


def _check_code_safety(code: str):
    """Raise if code contains obviously dangerous patterns."""
    for pat in BLOCKED_PATTERNS:
        if pat in code:
            raise HTTPException(
                status_code=400,
                detail=f"Blocked pattern detected: '{pat}'. Remove it before analysis."
            )


# ── Request models ───────────────────────────────────────────────────────────
class AnalyzeRequest(BaseModel):
    code:     str = Field(..., max_length=MAX_CODE_CHARS)
    filename: str = Field("file.py", max_length=120)

class GenerateRequest(BaseModel):
    prompt:   str = Field(..., max_length=MAX_PROMPT_CHARS)
    language: str = Field("python", max_length=40)

class FixRequest(BaseModel):
    code:     str = Field(..., max_length=MAX_CODE_CHARS)
    filename: str = Field("file.py", max_length=120)

class RefactorRequest(BaseModel):
    code:         str = Field(..., max_length=MAX_CODE_CHARS)
    filename:     str = Field("file.py", max_length=120)
    instructions: Optional[str] = Field("", max_length=MAX_PROMPT_CHARS)

class PatchRequest(BaseModel):
    original:     str = Field(..., max_length=MAX_CODE_CHARS)
    filename:     str = Field("file.py", max_length=120)
    instructions: str = Field(..., max_length=MAX_PROMPT_CHARS)

class RunRequest(BaseModel):
    code: str
    language: str = "python"


# ── Routes ───────────────────────────────────────────────────────────────────

@router.post("/analyze")
async def route_analyze(req: AnalyzeRequest):
    """Explain / review provided code."""
    _check_code_safety(req.code)
    try:
        result = analyze_code(req.code, req.filename)
        return JSONResponse(result)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/generate")
async def route_generate(req: GenerateRequest):
    """Generate code from a natural language prompt."""
    try:
        result = generate_code(req.prompt, req.language)
        return JSONResponse(result)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/fix")
async def route_fix(req: FixRequest):
    """Fix bugs in provided code."""
    _check_code_safety(req.code)
    try:
        result = fix_code(req.code, req.filename)
        return JSONResponse(result)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/refactor")
async def route_refactor(req: RefactorRequest):
    """Refactor code with optional instructions."""
    _check_code_safety(req.code)
    try:
        result = refactor_code(req.code, req.filename, req.instructions or "")
        return JSONResponse(result)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/patch")
async def route_patch(req: PatchRequest):
    """Generate a unified diff patch for the requested changes."""
    _check_code_safety(req.original)
    try:
        result = build_patch(req.original, req.filename, req.instructions)
        return JSONResponse(result)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/upload-zip")
async def route_upload_zip(file: UploadFile = File(...)):
    """
    Accept a ZIP file, extract safe text files, return their names and contents.
    Never executes any code. Blocks dangerous file types.
    """
    # Size check
    contents = await file.read()
    if len(contents) > MAX_ZIP_BYTES:
        raise HTTPException(status_code=413, detail="ZIP too large (max 10 MB)")

    if not (file.filename or "").lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip files accepted")

    extracted = []
    try:
        with zipfile.ZipFile(io.BytesIO(contents)) as zf:
            for info in zf.infolist():
                name = info.filename
                ext  = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""

                # Skip directories, hidden files, blocked types
                if info.is_dir():
                    continue
                if any(p in name for p in ("__MACOSX", ".DS_Store", ".git/")):
                    continue
                if ext in BLOCKED_EXTENSIONS:
                    continue
                if info.file_size > 500_000:   # skip files > 500 KB
                    continue

                try:
                    raw = zf.read(name)
                    text = raw.decode("utf-8", errors="replace")
                    extracted.append({
                        "name":    name.split("/")[-1],   # filename only, not path
                        "content": text[:MAX_CODE_CHARS],
                        "type":    "file",
                    })
                except Exception:
                    continue   # skip unreadable files

    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="Invalid or corrupt ZIP file")

    if not extracted:
        raise HTTPException(status_code=400, detail="No readable text files found in ZIP")

    return JSONResponse({
        "files": extracted[:20],   # max 20 files
        "count": len(extracted),
    })
@router.post("/run")
async def route_run(req: RunRequest):
    # Do not execute submitted code in the web-service process. The former
    # string blacklist was bypassable and subprocess execution shared the
    # service account's filesystem and environment. Keep the route explicit
    # but fail closed until a separately isolated sandbox is implemented.
    raise HTTPException(
        status_code=403,
        detail="Remote code execution is disabled until an isolated sandbox is available."
    )