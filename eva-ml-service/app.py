"""
EVA ML Service â” Hugging Face Spaces
=====================================
Heavy ML endpoints: RAG, embeddings, sentence-transformers, ChromaDB
Deploy this on Hugging Face Spaces (16GB RAM free)
Render (main API) calls this service for:
- /rag/query   â” vector search + answer
- /rag/upload  â” document indexing
- /rag/stats   â” collection stats
- /ml/classify â” document classification
- /ml/sentiment â” sentiment analysis
- /ml/toxic    â” spam/toxic detection
"""

import logging
import os
import subprocess
import sys
import tempfile
import traceback
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn
from dotenv import load_dotenv

load_dotenv(r'D:\Eva_Ai_brain\.env', override=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="EVA ML Service",
    description="Heavy ML + RAG service for EVA AI Workspace",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def safe_include_router(import_func, prefix: str, tags: list, success_msg: str):
    """Safely load and register FastAPI routers without crashing app startup."""

    try:
        router = import_func()
        app.include_router(router, prefix=prefix, tags=tags)
        logger.info(f"âœ… {success_msg}")
    except Exception as e:
        logger.error(f"âŒ Failed loading router [{prefix}]: {e}")
        logger.error(traceback.format_exc())


from websocket_manager import router as ws_router
app.include_router(ws_router, tags=["WebSocket"])

safe_include_router(
    lambda: __import__("cad_automation_routes_v2", fromlist=["router"]).router,
    prefix="/cad",
    tags=["CAD"],
    success_msg="CAD routes loaded",
)

safe_include_router(
    lambda: __import__("rag_routes_v2", fromlist=["router"]).router,
    prefix="/rag",
    tags=["RAG v2"],
    success_msg="RAG v2 routes loaded",
)

safe_include_router(
    lambda: __import__("code_routes", fromlist=["router"]).router,
    prefix="/code",
    tags=["Code"],
    success_msg="Code routes loaded",
)

safe_include_router(
    lambda: __import__("learning_routes", fromlist=["router"]).router,
    prefix="/learning",
    tags=["Learning"],
    success_msg="Learning routes loaded",
)

safe_include_router(
    lambda: __import__("skill_routes", fromlist=["router"]).router,
    prefix="/skill",
    tags=["Skill"],
    success_msg="Skill routes loaded",
)

safe_include_router(
    lambda: __import__("skill_routes", fromlist=["library_router"]).library_router,
    prefix="/api",
    tags=["Skill Library"],
    success_msg="Skill Library routes loaded (/api/skills)",
)

safe_include_router(
    lambda: __import__("suggestion_routes", fromlist=["router"]).router,
    prefix="/chat",
    tags=["Suggestions"],
    success_msg="Suggestion routes loaded",
)

safe_include_router(
    lambda: __import__("dataset_center", fromlist=["router"]).router,
    prefix="/datasets",
    tags=["Dataset Center"],
    success_msg="Dataset Center loaded (/datasets)",
)

safe_include_router(
    lambda: __import__("model_registry", fromlist=["router"]).router,
    prefix="/registry",
    tags=["Model Registry"],
    success_msg="Model Registry loaded (/registry)",
)

# Phase 2 Step 1: read-only EVA Server Local discovery probe. Admin-only and
# gated by EVA_LOCAL_ADMIN (default off); performs no inference and changes no
# routing. GET /admin/eva-local/probe
safe_include_router(
    lambda: __import__("eva_local.probe", fromlist=["router"]).router,
    prefix="/admin/eva-local",
    tags=["EVA Local Admin"],
    success_msg="EVA Local discovery probe loaded (/admin/eva-local/probe)",
)

safe_include_router(
    lambda: __import__("training_jobs", fromlist=["router"]).router,
    prefix="/train-jobs",
    tags=["Training Jobs"],
    success_msg="Training Jobs loaded (/train-jobs)",
)

safe_include_router(
    lambda: __import__("knowledge_expansion", fromlist=["router"]).router,
    prefix="/knowledge",
    tags=["Knowledge Expansion"],
    success_msg="Knowledge Expansion loaded (/knowledge)",
)

safe_include_router(
    lambda: __import__("efficiency", fromlist=["router"]).router,
    prefix="/efficiency",
    tags=["Efficiency"],
    success_msg="Efficiency loaded (/efficiency)",
)

safe_include_router(
    lambda: __import__("support_routes", fromlist=["router"]).router,
    prefix="",  # routes declare full /api/support/* paths
    tags=["Support"],
    success_msg="Support routes loaded (/api/support)",
)


logger.info("ðŸš EVA ML Service startup complete")


#  Embedding model warm-up
# The embedder was loaded lazily inside _vector_search, i.e. inside a user
# request. On a cold container that meant downloading and initialising the
# model while someone waited; if it did not finish, _vector_search caught the
# error and returned [], so hybrid retrieval silently degraded to BM25-only.
#
# That is not a rare edge case: free-tier Spaces sleep when idle and every
# rebuild starts cold, so the first queries after any restart were answered
# with keyword matching alone. Measured on 2026-07-31 â” the same query scored
# confidence 0.5564 cold (bm25 only) and 0.7599 warm (bm25 + vector).
#
# Loading happens on a background thread so uvicorn can bind its port and pass
# the platform health check immediately. The lazy path in _get_embed_model()
# is deliberately kept as a fallback for the case where a request beats the
# warm-up; with the model baked into the image (see Dockerfile) that load is
# fast because nothing is downloaded.
EMBEDDER_STATE = {"status": "pending", "model": None, "error": None, "seconds": None}


def _warm_embedding_model() -> None:
    import time as _time
    started = _time.time()
    try:
        from hybrid_rag_v2 import _get_embed_model, EMBED_MODEL
        EMBEDDER_STATE["model"] = EMBED_MODEL
        EMBEDDER_STATE["status"] = "loading"
        if _get_embed_model() is None:
            EMBEDDER_STATE["status"] = "failed"
            EMBEDDER_STATE["error"] = "loader returned None"
            logger.error("âŒ Embedding model unavailable â” retrieval will be BM25-only")
            return
        EMBEDDER_STATE["status"] = "ready"
        EMBEDDER_STATE["seconds"] = round(_time.time() - started, 2)
        logger.info(f"âœ… Embedding model warm in {EMBEDDER_STATE['seconds']}s â” vector retrieval active")
    except Exception as exc:  # never let warm-up kill the service
        EMBEDDER_STATE["status"] = "failed"
        EMBEDDER_STATE["error"] = str(exc)[:300]
        logger.error(f"âŒ Embedding model warm-up failed: {exc}")


@app.on_event("startup")
async def _start_embedder_warmup() -> None:
    import threading
    threading.Thread(target=_warm_embedding_model, name="embed-warmup", daemon=True).start()


@app.get("/health/embedder")
async def embedder_health():
    """Whether vector retrieval is actually available.

    Worth checking directly: when the embedder is down the service still
    answers normally, just with keyword-only retrieval, so nothing else
    surfaces the degradation.
    """
    return {
        **EMBEDDER_STATE,
        "vector_retrieval": EMBEDDER_STATE["status"] == "ready",
    }


class TextRequest(BaseModel):
    text: str
    content: Optional[str] = None


@app.post("/ml/sentiment")
async def sentiment(req: TextRequest):
    text = req.text or req.content or ""
    try:
        from transformers import pipeline
        pipe = _get_sentiment_pipeline()
        result = pipe(text[:512])[0]
        return {
            "sentiment": result["label"].lower(),
            "score": round(result["score"], 4),
            "confidence": round(result["score"], 4),
        }
    except Exception as e:
        text_lower = text.lower()
        positive = sum(1 for w in ["good", "great", "excellent", "happy", "love", "best", "amazing"] if w in text_lower)
        negative = sum(1 for w in ["bad", "terrible", "hate", "worst", "awful", "poor", "horrible"] if w in text_lower)
        score = positive / max(1, positive + negative)
        return {
            "sentiment": "positive" if positive > negative else "negative" if negative > positive else "neutral",
            "score": round(score, 4),
            "confidence": round(score, 4),
            "method": "keyword_fallback",
        }


@app.post("/ml/classify")
async def classify(req: TextRequest):
    text = req.text or req.content or ""
    try:
        import re
        text_lower = text.lower()
        scores = {
            "code": len(re.findall(r'\b(def |class |import |function|const |var |return)\b', text)),
            "document": len(re.findall(r'\b(section|chapter|introduction|conclusion|abstract)\b', text_lower)),
            "email": len(re.findall(r'\b(dear|regards|sincerely|subject|hi |hello )\b', text_lower)),
            "resume": len(re.findall(r'\b(experience|education|skills|work|position)\b', text_lower)),
            "report": len(re.findall(r'\b(analysis|findings|results|summary|data)\b', text_lower)),
        }
        category = max(scores, key=scores.get)
        total = sum(scores.values()) or 1
        confidence = scores[category] / total
        return {
            "category": category,
            "document_type": category,
            "confidence": round(min(confidence, 0.99), 4),
            "scores": {k: round(v / total, 4) for k, v in scores.items()},
        }
    except Exception as e:
        return {"category": "general", "confidence": 0.5, "error": str(e)}


@app.post("/ml/toxic")
async def toxic_detection(req: TextRequest):
    text = req.text or req.content or ""
    import re
    toxic_words = ["spam", "scam", "hack", "exploit", "malware", "phishing", "attack", "threat"]
    found = [w for w in toxic_words if w in text.lower()]
    is_toxic = len(found) > 0
    confidence = min(0.95, 0.5 + len(found) * 0.15)
    return {
        "is_toxic": is_toxic,
        "is_spam": is_toxic,
        "confidence": round(confidence, 4),
        "category": "toxic" if is_toxic else "clean",
        "matched": found,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "service": "EVA ML Service", "version": "2.0"}


@app.get("/ml/health")
async def ml_health():
    return {"status": "ok", "service": "EVA ML Service", "version": "2.0"}


@app.get("/")
async def root():
    return {
        "service": "EVA ML Service",
        "endpoints": [
            "/rag/query",
            "/rag/upload",
            "/rag/stats",
            "/ml/sentiment",
            "/ml/classify",
            "/ml/toxic",
            "/health",
        ],
    }


#  Lazy pipeline cache
_sentiment_pipeline = None

def _get_sentiment_pipeline():
    global _sentiment_pipeline
    if _sentiment_pipeline is None:
        from transformers import pipeline
        _sentiment_pipeline = pipeline("sentiment-analysis", model="distilbert-base-uncased-finetuned-sst-2-english")
    return _sentiment_pipeline


class CodeRunTestRequest(BaseModel):
    code: str
    language: str = "python"


def run_python_code_safe(code: str):
    if not code or not code.strip():
        return {
            "stdout": "",
            "stderr": "No code provided.",
            "returncode": 1,
        }

    blocked = [
        "os.remove",
        "os.rmdir",
        "shutil.rmtree",
        "subprocess",
        "socket",
        "requests",
        "urllib",
        "open(",
        "eval(",
        "exec(",
        "__import__",
        "input(",
    ]

    for pattern in blocked:
        if pattern in code:
            if pattern == "input(":
                stderr = (
                    "input() / interactive stdin is not supported in this sandbox. "
                    "Code runs non-interactively with no stdin, so input() would hang. "
                    "Replace input() with hardcoded values or function arguments."
                )
            else:
                stderr = f"Blocked unsafe code pattern: {pattern}"
            return {
                "stdout": "",
                "stderr": stderr,
                "returncode": 1,
            }

    with tempfile.NamedTemporaryFile(
        delete=False,
        suffix=".py",
        mode="w",
        encoding="utf-8",
    ) as f:
        f.write(code)
        filename = f.name

    try:
        result = subprocess.run(
            [sys.executable, filename],
            capture_output=True,
            text=True,
            timeout=8,
        )
        return {
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {
            "stdout": "",
            "stderr": "Code execution timed out.",
            "returncode": 1,
        }
    finally:
        try:
            os.unlink(filename)
        except Exception:
            pass


@app.post("/code-run-test")
async def code_run_test(req: CodeRunTestRequest):
    if req.language.lower() != "python":
        return {
            "stdout": "",
            "stderr": "Only Python execution is supported right now.",
            "returncode": 1,
            "endpoints": [
                "/rag/query",
                "/rag/upload",
                "/rag/stats",
                "/ml/sentiment",
                "/ml/classify",
                "/ml/toxic",
                "/code-run-test",
                "/health",
            ],
        }
    return run_python_code_safe(req.code)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=7860)
