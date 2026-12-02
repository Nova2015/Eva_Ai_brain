"""
Update 56 — Efficiency
======================
Measured optimization, not vibes:

  POST /efficiency/onnx-benchmark   Background job ON THIS SPACE: exports the
        embedding model to ONNX (fp32), dynamic-quantizes to int8, then
        benchmarks all three (PyTorch / ONNX fp32 / ONNX int8) for per-text
        encode latency AND cosine agreement against the PyTorch baseline.
        Agreement matters more than speed: the stored pgvector index was
        built with the PyTorch fp32 model, so a runtime encoder is only
        adoptable if its embeddings agree with what's already indexed.
        Results are stored durably (efficiency_runs) — adoption of ONNX for
        query encoding is a later, evidence-gated flip, not a side effect
        of running a benchmark.

  GET  /efficiency/gguf-script      Generates a complete pinned script that
        merges an optional LoRA adapter into a base model, converts to GGUF
        (f16) with llama.cpp, and quantizes to q4_k_m. Nothing on this stack
        serves GGUF, and conversion wants real disk/RAM — so, as with the
        Update 55 GPU jobs, the runnable script is the artifact.

  GET  /efficiency/runs             Durable benchmark history.
  GET  /efficiency/jobs/{id}        Progress polling (shared job_manager).

Auth: X-Train-Key vs env TRAIN_ADMIN_KEY on mutations.
"""

import logging
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse

import job_manager as jm
from hybrid_rag_v2 import _get_db, EMBED_MODEL

try:
    from psycopg2.extras import Json
except ImportError:
    Json = None

logger = logging.getLogger(__name__)
router = APIRouter()

ADMIN_KEY = os.getenv("TRAIN_ADMIN_KEY", "")

GGUF_BASES = {
    "qwen": "Qwen/Qwen2.5-1.5B-Instruct",
    "llama": "meta-llama/Llama-3.2-1B-Instruct",
    "mistral": "mistralai/Mistral-7B-Instruct-v0.3",
    "deepseek": "deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B",
}


def require_train_admin(x_train_key: Optional[str] = Header(None, alias="X-Train-Key")) -> bool:
    if ADMIN_KEY and x_train_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="X-Train-Key required")
    return True


def _now() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


_tables_ready = False


def _db():
    global _tables_ready
    conn = _get_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Store (Supabase) unavailable")
    if not _tables_ready:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS efficiency_runs (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    metrics JSONB,
                    error TEXT
                )""")
        _tables_ready = True
    return conn


# ── ONNX benchmark job ───────────────────────────────────────────────────────

_BENCH_TEXTS = [
    "What is the Transformer architecture and what does it replace?",
    "Explain sheet metal bending and springback compensation.",
    "How does friction affect metal forming processes?",
    "What does list.append() return in Python?",
    "Describe the encoder-decoder structure with multi-head attention.",
    "What is the k-factor in bend allowance calculations?",
    "How do I upload a document to the knowledge base?",
    "Summarize the main contributions of the attention paper.",
] * 4  # 32 texts


def _mean_pool(last_hidden_state, attention_mask):
    import torch
    mask = attention_mask.unsqueeze(-1).expand(last_hidden_state.size()).float()
    summed = torch.sum(last_hidden_state * mask, 1)
    counts = torch.clamp(mask.sum(1), min=1e-9)
    return summed / counts


def _run_onnx_benchmark(job_id: str) -> None:
    import shutil
    import tempfile
    try:
        import numpy as np
        import torch
        from transformers import AutoTokenizer
        from sentence_transformers import SentenceTransformer, util

        jm.update_job(job_id, status=jm.PARSING, progress=5,
                      current_step="Loading PyTorch baseline")
        st = SentenceTransformer(EMBED_MODEL)

        def bench(encode_fn, rounds: int = 3) -> (float, Any):
            encode_fn(_BENCH_TEXTS[:4])  # warmup
            t0 = time.time()
            out = None
            for _ in range(rounds):
                out = encode_fn(_BENCH_TEXTS)
            per_text_ms = (time.time() - t0) * 1000 / (rounds * len(_BENCH_TEXTS))
            return round(per_text_ms, 2), out

        torch_ms, torch_vecs = bench(
            lambda texts: st.encode(texts, show_progress_bar=False, normalize_embeddings=True)
        )
        jm.update_job(job_id, progress=25, current_step="Exporting to ONNX (fp32)")

        from optimum.onnxruntime import ORTModelForFeatureExtraction
        tokenizer = AutoTokenizer.from_pretrained(EMBED_MODEL)
        out_dir = tempfile.mkdtemp(prefix="eva_onnx_")
        ort_fp32 = ORTModelForFeatureExtraction.from_pretrained(EMBED_MODEL, export=True)
        ort_fp32.save_pretrained(out_dir)

        def make_onnx_encoder(model):
            def encode(texts):
                enc = tokenizer(texts, padding=True, truncation=True,
                                max_length=256, return_tensors="pt")
                with torch.no_grad():
                    out = model(**enc)
                pooled = _mean_pool(out.last_hidden_state, enc["attention_mask"])
                return torch.nn.functional.normalize(pooled, p=2, dim=1).cpu().numpy()
            return encode

        jm.update_job(job_id, progress=45, current_step="Benchmarking ONNX fp32")
        fp32_ms, fp32_vecs = bench(make_onnx_encoder(ort_fp32))

        jm.update_job(job_id, progress=60, current_step="Quantizing to int8")
        from onnxruntime.quantization import quantize_dynamic, QuantType
        quantize_dynamic(
            os.path.join(out_dir, "model.onnx"),
            os.path.join(out_dir, "model_int8.onnx"),
            weight_type=QuantType.QInt8,
        )
        ort_int8 = ORTModelForFeatureExtraction.from_pretrained(
            out_dir, file_name="model_int8.onnx"
        )
        jm.update_job(job_id, progress=75, current_step="Benchmarking ONNX int8")
        int8_ms, int8_vecs = bench(make_onnx_encoder(ort_int8))

        def agreement(a, b) -> float:
            sims = [float(util.cos_sim(a[i], b[i])) for i in range(len(_BENCH_TEXTS))]
            return round(sum(sims) / len(sims), 5)

        size_fp32 = os.path.getsize(os.path.join(out_dir, "model.onnx"))
        size_int8 = os.path.getsize(os.path.join(out_dir, "model_int8.onnx"))
        shutil.rmtree(out_dir, ignore_errors=True)

        metrics = {
            "embed_model": EMBED_MODEL,
            "texts": len(_BENCH_TEXTS),
            "torch_ms_per_text": torch_ms,
            "onnx_fp32_ms_per_text": fp32_ms,
            "onnx_int8_ms_per_text": int8_ms,
            "speedup_fp32": round(torch_ms / fp32_ms, 2) if fp32_ms else None,
            "speedup_int8": round(torch_ms / int8_ms, 2) if int8_ms else None,
            "cosine_fp32_vs_torch": agreement(torch_vecs, fp32_vecs),
            "cosine_int8_vs_torch": agreement(torch_vecs, int8_vecs),
            "model_bytes_fp32": size_fp32,
            "model_bytes_int8": size_int8,
            "note": ("Adoption rule: query encoding may switch to a variant only "
                     "if its cosine agreement with the PyTorch baseline (which "
                     "built the stored index) stays > 0.999."),
        }
        conn = _db()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO efficiency_runs (id, created_at, kind, status, metrics) "
                "VALUES (%s, %s, 'onnx-benchmark', 'DONE', %s)",
                (job_id, _now(), Json(metrics)),
            )
        jm.update_job(job_id, status=jm.COMPLETE, progress=100,
                      current_step="Complete", result=metrics)
        logger.info("[EFFICIENCY] %s torch=%sms fp32=%sms int8=%sms",
                    job_id, torch_ms, fp32_ms, int8_ms)
    except Exception as e:
        import traceback
        # Keep the LAST lines of the traceback — nested import errors bury
        # the root cause at the bottom, and the first 200 chars hid it.
        tail = " | ".join(traceback.format_exc().strip().splitlines()[-4:])[:400]
        logger.error("[EFFICIENCY] %s failed: %s", job_id, tail)
        try:
            conn = _db()
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO efficiency_runs (id, created_at, kind, status, error) "
                    "VALUES (%s, %s, 'onnx-benchmark', 'FAILED', %s)",
                    (job_id, _now(), f"{type(e).__name__}: {tail[:300]}"),
                )
        except Exception:
            pass
        jm.update_job(job_id, status=jm.FAILED, progress=100,
                      error=f"{type(e).__name__}: {tail[:300]}")


@router.post("/onnx-benchmark")
async def onnx_benchmark(_: bool = Depends(require_train_admin)):
    job_id = uuid.uuid4().hex[:12]
    jm.create_job(job_id, filename=f"onnx:{EMBED_MODEL}")
    threading.Thread(target=_run_onnx_benchmark, args=(job_id,), daemon=True).start()
    return {"ok": True, "job_id": job_id, "status": jm.QUEUED}


@router.get("/runs")
async def efficiency_runs(limit: int = Query(20, ge=1, le=100)):
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, created_at, kind, status, metrics, error FROM efficiency_runs "
            "ORDER BY created_at DESC LIMIT %s", (limit,),
        )
        rows = cur.fetchall()
    return {"runs": [
        {"id": r[0], "created_at": r[1], "kind": r[2], "status": r[3],
         "metrics": r[4], "error": r[5]}
        for r in rows
    ]}


@router.get("/jobs/{job_id}")
async def efficiency_job(job_id: str):
    job = jm.get_job(job_id)
    if job.get("status") == "NOT_FOUND":
        raise HTTPException(status_code=404, detail=job["error"])
    return job


# ── GGUF conversion script generator ─────────────────────────────────────────

@router.get("/gguf-script")
async def gguf_script(
    base_model: str = Query("qwen"),
    adapter_repo: str = Query(""),
    quant: str = Query("q4_k_m"),
    _: bool = Depends(require_train_admin),
):
    if base_model not in GGUF_BASES:
        raise HTTPException(status_code=400, detail=f"base_model must be one of {sorted(GGUF_BASES)}")
    if not (quant.replace("_", "").isalnum() and len(quant) <= 12):
        raise HTTPException(status_code=400, detail="Invalid quant name")
    base = GGUF_BASES[base_model]
    merge_block = f'''
# ── Merge LoRA adapter into the base weights ─────────────────────────────────
from transformers import AutoModelForCausalLM, AutoTokenizer
from peft import PeftModel
print("Merging adapter {adapter_repo} into {base} ...")
model = AutoModelForCausalLM.from_pretrained("{base}", torch_dtype="float16")
model = PeftModel.from_pretrained(model, "{adapter_repo}")
model = model.merge_and_unload()
model.save_pretrained(SRC_DIR)
AutoTokenizer.from_pretrained("{base}").save_pretrained(SRC_DIR)
''' if adapter_repo else f'''
# ── No adapter: snapshot the base model as-is ────────────────────────────────
from huggingface_hub import snapshot_download
snapshot_download("{base}", local_dir=SRC_DIR)
'''
    script = f'''#!/usr/bin/env python3
"""
EVA AI — GGUF conversion script
Base    : {base}
Adapter : {adapter_repo or "(none — converting the base model)"}
Quant   : f16 → {quant}

Run on a machine with ~10GB free disk (not the HF Space — its filesystem is
ephemeral and nothing on the EVA stack serves GGUF; this script is the
artifact, same policy as the generated LoRA training jobs).

  HF_TOKEN=<token if the base model is gated>  python gguf_convert.py
"""
import os, subprocess, sys

def sh(cmd): subprocess.check_call(cmd, shell=True)

SRC_DIR = "eva_gguf_src"
LLAMA_TAG = "b3600"   # pinned llama.cpp release

sh(f"{{sys.executable}} -m pip install -q transformers==4.44.2 peft==0.12.0 "
   "huggingface_hub sentencepiece 'gguf>=0.9.1'")
{merge_block}
# ── llama.cpp (pinned) ───────────────────────────────────────────────────────
if not os.path.isdir("llama.cpp"):
    sh(f"git clone --depth 1 --branch {{LLAMA_TAG}} https://github.com/ggerganov/llama.cpp")
sh(f"{{sys.executable}} -m pip install -q -r llama.cpp/requirements/requirements-convert_hf_to_gguf.txt")

# ── Convert to GGUF f16 ──────────────────────────────────────────────────────
sh(f"{{sys.executable}} llama.cpp/convert_hf_to_gguf.py {{SRC_DIR}} "
   "--outfile eva-model-f16.gguf --outtype f16")

# ── Quantize ─────────────────────────────────────────────────────────────────
sh("cmake -S llama.cpp -B llama.cpp/build -DCMAKE_BUILD_TYPE=Release")
sh("cmake --build llama.cpp/build -j --target llama-quantize")
sh("llama.cpp/build/bin/llama-quantize eva-model-f16.gguf "
   "eva-model-{quant}.gguf {quant}")
print("Done: eva-model-{quant}.gguf")
'''
    return PlainTextResponse(
        script, media_type="text/x-python",
        headers={"Content-Disposition": 'attachment; filename="gguf_convert.py"'},
    )
