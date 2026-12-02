"""
Update 55 — Training Jobs
=========================
Durable training-job records on Supabase, two REAL job kinds:

  cpu-embedder   Runs HERE on the Space (sentence-transformers is installed
                 and there is 16GB RAM). Fine-tunes a FRESH copy of the
                 embedding model on (question, answer) pairs from a Dataset
                 Center version using MultipleNegativesRankingLoss, and
                 records before/after pair-cosine metrics. The retrieval
                 singleton is NEVER touched — swapping the live embedder
                 would invalidate every stored pgvector embedding, so the
                 trained model is an artifact (pushed to HF Hub only when
                 HF_TOKEN is configured), not a hot deploy.

  gpu-lora-sft   This infrastructure has no GPU, so the job's artifact is a
                 COMPLETE pinned training script (QLoRA via PEFT + TRL) that
                 downloads the dataset from the Dataset Center, trains on
                 Colab/Kaggle-class GPUs with mixed precision + gradient
                 checkpointing + per-epoch checkpoints, optionally pushes the
                 adapter to HF Hub, and calls back to /train-jobs/{id}/complete
                 so metrics and artifacts land in this registry.

Lifecycle: CREATED → RUNNING → COMPLETED | FAILED   (cpu-embedder)
           SCRIPT_READY → COMPLETED | FAILED        (gpu-lora-sft, via callback)

Auth: X-Train-Key vs env TRAIN_ADMIN_KEY on mutations (same convention as
the Dataset Center and Model Registry).
"""

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from hybrid_rag_v2 import _get_db, EMBED_MODEL

try:
    from psycopg2.extras import Json
except ImportError:
    Json = None

logger = logging.getLogger(__name__)
router = APIRouter()

ADMIN_KEY = os.getenv("TRAIN_ADMIN_KEY", "")
SELF_URL = os.getenv("SELF_URL", "http://127.0.0.1:7860").rstrip("/")

KIND_CPU_EMBEDDER = "cpu-embedder"
KIND_GPU_LORA_SFT = "gpu-lora-sft"

# Small instruct models suitable for free-tier GPU LoRA. Llama is gated on HF
# (license acceptance required) — the generated script says so explicitly.
BASE_MODELS = {
    "qwen": "Qwen/Qwen2.5-1.5B-Instruct",
    "llama": "meta-llama/Llama-3.2-1B-Instruct",
    "mistral": "mistralai/Mistral-7B-Instruct-v0.3",
    "deepseek": "deepseek-ai/DeepSeek-R1-Distill-Qwen-1.5B",
}

STATUS_CREATED = "CREATED"
STATUS_SCRIPT_READY = "SCRIPT_READY"
STATUS_RUNNING = "RUNNING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "CANCELLED"

# Update 60: cooperative cancellation. The training thread checks this set
# between epochs — there is no safe way to kill a thread mid-backward-pass,
# so "Stop" means "stop at the next epoch boundary" and the UI says so.
# Process-local by design: if the Space restarts, the job dies with it.
_cancel_requested: set = set()


class _JobCancelled(Exception):
    """Raised from the telemetry evaluator to unwind out of model.fit()."""


def require_train_admin(x_train_key: Optional[str] = Header(None, alias="X-Train-Key")) -> bool:
    # Fail closed: an unset admin key must never turn protected routes public.
    if not ADMIN_KEY:
        raise HTTPException(status_code=503, detail="Admin access is not configured")
    if x_train_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Valid X-Train-Key required")
    return True


def _now() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


_tables_ready = False


def _db():
    global _tables_ready
    conn = _get_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Job store (Supabase) unavailable")
    if not _tables_ready:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS training_jobs (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    dataset_id TEXT NOT NULL,
                    dataset_version INTEGER NOT NULL,
                    config JSONB NOT NULL,
                    status TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0,
                    metrics JSONB,
                    artifacts JSONB,
                    error TEXT
                )""")
        _tables_ready = True
    return conn


def _update_job(job_id: str, **fields: Any) -> None:
    conn = _db()
    sets, vals = ["updated_at = %s"], [_now()]
    for k, v in fields.items():
        sets.append(f"{k} = %s")
        vals.append(Json(v) if isinstance(v, (dict, list)) else v)
    vals.append(job_id)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE training_jobs SET {', '.join(sets)} WHERE id = %s", vals)


def _fetch_pairs(dataset_id: str, version: int, cap: int = 2000) -> List[Any]:
    """Dataset rows → (text_a, text_b) training pairs. Accepts chat-SFT
    {messages: [...]} records and flat {question, answer} records."""
    from dataset_center import _version_row
    conn = _db()
    version_id, _stats = _version_row(conn, dataset_id, version)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content FROM ml_dataset_rows WHERE version_id = %s "
            "ORDER BY row_index LIMIT %s", (version_id, cap),
        )
        rows = [r[0] for r in cur.fetchall()]
    pairs = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        msgs = r.get("messages")
        if isinstance(msgs, list) and len(msgs) >= 2:
            user = next((m.get("content") for m in msgs if m.get("role") == "user"), "")
            asst = next((m.get("content") for m in msgs if m.get("role") == "assistant"), "")
            if user and asst:
                pairs.append((str(user), str(asst)))
            continue
        q, a = r.get("question"), r.get("answer")
        if q and a:
            pairs.append((str(q), str(a)))
    return pairs


# ── CPU embedder job (runs here) ─────────────────────────────────────────────

def _run_embedder_job(job_id: str, dataset_id: str, version: int, cfg: Dict[str, Any]) -> None:
    try:
        _update_job(job_id, status=STATUS_RUNNING, progress=5)
        pairs = _fetch_pairs(dataset_id, version)
        if len(pairs) < 2:
            raise ValueError(f"Need >=2 usable (question, answer) pairs, got {len(pairs)}")

        import torch
        from sentence_transformers import SentenceTransformer, InputExample, losses, util
        from torch.utils.data import DataLoader

        # Fresh instance — the retrieval singleton must never be mutated.
        model = SentenceTransformer(EMBED_MODEL)
        _update_job(job_id, progress=25)

        def avg_pair_cosine() -> float:
            a = model.encode([p[0] for p in pairs], show_progress_bar=False)
            b = model.encode([p[1] for p in pairs], show_progress_bar=False)
            sims = [float(util.cos_sim(a[i], b[i])) for i in range(len(pairs))]
            return round(sum(sims) / len(sims), 4)

        before = avg_pair_cosine()
        _update_job(job_id, progress=40)

        epochs = max(1, min(int(cfg.get("epochs", 1)), 5))
        batch = max(2, min(int(cfg.get("batch_size", 8)), 32, len(pairs)))
        lr = float(cfg.get("learning_rate", 2e-5))
        examples = [InputExample(texts=[q, a]) for q, a in pairs]
        loader = DataLoader(examples, batch_size=batch, shuffle=True)
        loader.collate_fn = model.smart_batching_collate
        loss_fn = losses.MultipleNegativesRankingLoss(model)

        def measure_loss() -> float:
            """Real training loss: the same loss module ST optimizes, run over
            the same batches with gradients off. Not an estimate."""
            total, n = 0.0, 0
            with torch.no_grad():
                for features, labels in loader:
                    total += float(loss_fn(features, labels))
                    n += 1
            return round(total / max(1, n), 5)

        history = [{
            "epoch": 0, "loss": measure_loss(), "pair_cosine": before, "seconds": 0.0,
        }]
        _update_job(job_id, progress=40, metrics={
            "stage": "training", "epochs_total": epochs, "epochs_done": 0,
            "batch_size": batch, "learning_rate": lr, "pairs": len(pairs),
            "history": history,
        })

        # ONE fit() call. Update 60 ran one epoch per fit() to get telemetry,
        # which silently disabled learning: each call builds its own linear
        # warmup schedule, so a 1-step epoch with warmup_steps>=1 performs its
        # only optimizer step at lr=0. Telemetry now comes from an evaluator,
        # which sentence-transformers invokes after every epoch WITHIN a single
        # fit() — real optimizer state, real warmup, real learning.
        from sentence_transformers.evaluation import SentenceEvaluator

        state = {"cancelled": False, "epoch_started": time.time()}

        class _Telemetry(SentenceEvaluator):
            """Records per-epoch loss/accuracy and provides the cancel check.
            Returning a score is required; we return pair-cosine."""

            def __call__(self, model, output_path=None, epoch=-1, steps=-1):
                secs = round(time.time() - state["epoch_started"], 2)
                state["epoch_started"] = time.time()
                ep = len(history)
                cos = avg_pair_cosine()
                history.append({
                    "epoch": ep, "loss": measure_loss(),
                    "pair_cosine": cos, "seconds": secs,
                })
                done = len(history) - 1
                avg_ep = sum(h["seconds"] for h in history[1:]) / max(1, done)
                _update_job(
                    job_id,
                    progress=40 + int(40 * done / max(1, epochs)),
                    metrics={
                        "stage": "training", "epochs_total": epochs,
                        "epochs_done": done, "batch_size": batch,
                        "learning_rate": lr, "pairs": len(pairs),
                        "history": history,
                        "eta_seconds": round(avg_ep * max(0, epochs - done), 1),
                    },
                )
                if job_id in _cancel_requested:
                    # Cooperative stop between epochs — fit() has no stop API,
                    # so unwind by raising and catch it outside.
                    state["cancelled"] = True
                    raise _JobCancelled()
                return cos

        try:
            model.fit(
                train_objectives=[(loader, loss_fn)],
                epochs=epochs,
                warmup_steps=max(1, int(len(loader) * epochs * 0.1)),
                optimizer_params={"lr": lr},
                evaluator=_Telemetry(),
                evaluation_steps=0,          # evaluate once per epoch
                show_progress_bar=False,
            )
        except _JobCancelled:
            logger.info("[TRAIN-JOB] %s cancelled after %d epoch(s)", job_id, len(history) - 1)
        cancelled = state["cancelled"]

        _update_job(job_id, progress=80)
        after = avg_pair_cosine()

        artifacts: Dict[str, Any] = {"persisted": False,
                                     "note": "Space filesystem is ephemeral; set HF_TOKEN + config.push_repo to persist to HF Hub"}
        push_repo = cfg.get("push_repo")
        if cancelled:
            artifacts = {"persisted": False,
                         "note": "Cancelled before finishing — partially trained model not published."}
        elif push_repo and os.getenv("HF_TOKEN"):
            try:
                model.push_to_hub(push_repo, token=os.getenv("HF_TOKEN"), exist_ok=True)
                artifacts = {"persisted": True, "hf_repo": push_repo}
            except Exception as e:
                artifacts = {"persisted": False, "push_error": f"{type(e).__name__}: {str(e)[:150]}"}

        _update_job(
            job_id,
            status=STATUS_CANCELLED if cancelled else STATUS_COMPLETED,
            progress=100,
            metrics={
                "pairs": len(pairs), "epochs": epochs,
                "epochs_done": len(history) - 1, "batch_size": batch,
                "learning_rate": lr, "base_model": EMBED_MODEL,
                "avg_pair_cosine_before": before,
                "avg_pair_cosine_after": after,
                "delta": round(after - before, 4),
                "final_loss": history[-1]["loss"],
                "history": history,
                "cancelled": cancelled,
            },
            artifacts=artifacts,
        )
        _cancel_requested.discard(job_id)
        logger.info("[TRAIN-JOB] %s %s: cosine %s -> %s, loss %s -> %s",
                    job_id, "cancelled" if cancelled else "completed",
                    before, after, history[0]["loss"], history[-1]["loss"])
    except Exception as e:
        logger.error("[TRAIN-JOB] %s failed: %s", job_id, e)
        try:
            _update_job(job_id, status=STATUS_FAILED, error=f"{type(e).__name__}: {str(e)[:300]}")
        except Exception:
            pass


# ── GPU LoRA SFT script generation ───────────────────────────────────────────

def _generate_lora_script(job_id: str, dataset_id: str, version: int, cfg: Dict[str, Any]) -> str:
    base = BASE_MODELS.get(cfg.get("base_model", "qwen"), BASE_MODELS["qwen"])
    epochs = int(cfg.get("epochs", 3))
    lr = float(cfg.get("learning_rate", 2e-4))
    batch = int(cfg.get("batch_size", 4))
    r = int(cfg.get("lora_r", 16))
    alpha = int(cfg.get("lora_alpha", 32))
    max_len = int(cfg.get("max_seq_len", 1024))
    dataset_url = f"{SELF_URL}/datasets/{dataset_id}/versions/{version}/export"
    callback = f"{SELF_URL}/train-jobs/{job_id}/complete"
    gated_note = "# NOTE: this base model is GATED on HF — accept its license first.\n" if "meta-llama" in base else ""
    return f'''#!/usr/bin/env python3
"""
EVA AI — generated LoRA SFT training job {job_id}
Dataset : {dataset_id} v{version} (chat-SFT JSONL from the EVA Dataset Center)
Base    : {base}
Target  : free-tier GPU (Colab T4 / Kaggle). QLoRA 4-bit when CUDA is present.

Run:  HF_TOKEN=<write token, optional>  EVA_TRAIN_KEY=<X-Train-Key, if set>  python train_{job_id}.py
On completion this script reports metrics + artifacts back to the EVA job
registry at {callback} .
"""
{gated_note}import os, subprocess, sys

def sh(cmd): subprocess.check_call(cmd, shell=True)

# ── Pinned dependencies ──────────────────────────────────────────────────────
sh(f"{{sys.executable}} -m pip install -q transformers==4.44.2 peft==0.12.0 "
   "trl==0.9.6 datasets==2.20.0 accelerate==0.33.0 bitsandbytes==0.43.3 requests")

import json, requests, torch
from datasets import Dataset
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, TrainingArguments
from peft import LoraConfig, prepare_model_for_kbit_training
from trl import SFTTrainer

JOB_ID = "{job_id}"
CALLBACK = "{callback}"
DATASET_URL = "{dataset_url}"
BASE_MODEL = "{base}"
PUSH_REPO = os.getenv("EVA_PUSH_REPO", "")   # e.g. "youruser/eva-lora-{job_id}"

# ── 1. Dataset ───────────────────────────────────────────────────────────────
headers = {{}}
if os.getenv("EVA_TRAIN_KEY"): headers["X-Train-Key"] = os.environ["EVA_TRAIN_KEY"]
raw = requests.get(DATASET_URL, headers=headers, timeout=120)
raw.raise_for_status()
records = [json.loads(l) for l in raw.text.splitlines() if l.strip()]
rows = [r["messages"] for r in records if isinstance(r, dict) and r.get("messages")]
assert rows, "Dataset has no chat-SFT records"
print(f"Loaded {{len(rows)}} training conversations")

tok = AutoTokenizer.from_pretrained(BASE_MODEL)
if tok.pad_token is None: tok.pad_token = tok.eos_token
ds = Dataset.from_dict({{"text": [tok.apply_chat_template(m, tokenize=False) for m in rows]}})

# ── 2. Model: QLoRA on CUDA, plain LoRA otherwise ────────────────────────────
cuda = torch.cuda.is_available()
quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.float16,
                           bnb_4bit_quant_type="nf4") if cuda else None
model = AutoModelForCausalLM.from_pretrained(
    BASE_MODEL, quantization_config=quant,
    device_map="auto" if cuda else None, torch_dtype=torch.float16 if cuda else None)
if cuda: model = prepare_model_for_kbit_training(model)
lora = LoraConfig(r={r}, lora_alpha={alpha}, lora_dropout=0.05, bias="none",
                  task_type="CAUSAL_LM",
                  target_modules=["q_proj", "k_proj", "v_proj", "o_proj"])

# ── 3. Train (mixed precision, gradient checkpointing, per-epoch checkpoints) ─
args = TrainingArguments(
    output_dir=f"eva-lora-{{JOB_ID}}", num_train_epochs={epochs},
    per_device_train_batch_size={batch}, gradient_accumulation_steps=2,
    learning_rate={lr}, fp16=cuda, gradient_checkpointing=True,
    logging_steps=5, save_strategy="epoch", report_to=[])
trainer = SFTTrainer(model=model, tokenizer=tok, train_dataset=ds,
                     dataset_text_field="text", peft_config=lora,
                     max_seq_length={max_len}, args=args)
result = trainer.train()
metrics = {{"train_loss": round(result.training_loss, 4),
           "epochs": {epochs}, "examples": len(rows),
           "base_model": BASE_MODEL, "lora_r": {r}, "lora_alpha": {alpha}}}
print("Training done:", metrics)

# ── 4. Artifacts ─────────────────────────────────────────────────────────────
artifacts = {{"persisted": False}}
if PUSH_REPO and os.getenv("HF_TOKEN"):
    trainer.model.push_to_hub(PUSH_REPO, token=os.environ["HF_TOKEN"])
    tok.push_to_hub(PUSH_REPO, token=os.environ["HF_TOKEN"])
    artifacts = {{"persisted": True, "hf_repo": PUSH_REPO}}
    print("Adapter pushed to", PUSH_REPO)

# ── 5. Report back to the EVA job registry ───────────────────────────────────
r = requests.post(CALLBACK, json={{"metrics": metrics, "artifacts": artifacts}},
                  headers=headers, timeout=60)
print("Callback:", r.status_code, r.text[:200])
'''


# ── Endpoints ────────────────────────────────────────────────────────────────

class CreateJobBody(BaseModel):
    kind: str
    dataset_id: str
    dataset_version: int
    config: Dict[str, Any] = {}


class CompleteBody(BaseModel):
    metrics: Dict[str, Any] = {}
    artifacts: Dict[str, Any] = {}


class FailBody(BaseModel):
    error: str = ""


@router.post("")
async def create_job(body: CreateJobBody, _: bool = Depends(require_train_admin)):
    if body.kind not in (KIND_CPU_EMBEDDER, KIND_GPU_LORA_SFT):
        raise HTTPException(status_code=400, detail=f"kind must be {KIND_CPU_EMBEDDER} or {KIND_GPU_LORA_SFT}")
    if body.kind == KIND_GPU_LORA_SFT and body.config.get("base_model", "qwen") not in BASE_MODELS:
        raise HTTPException(status_code=400, detail=f"base_model must be one of {sorted(BASE_MODELS)}")
    # Validate the dataset ref up front so a bad job never enters the table
    pairs = _fetch_pairs(body.dataset_id, body.dataset_version, cap=5)
    if body.kind == KIND_CPU_EMBEDDER and len(pairs) < 2:
        raise HTTPException(status_code=422, detail="Dataset version has <2 usable (question, answer) pairs")

    job_id = uuid.uuid4().hex[:12]
    status = STATUS_SCRIPT_READY if body.kind == KIND_GPU_LORA_SFT else STATUS_CREATED
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO training_jobs (id, created_at, updated_at, kind, dataset_id, "
            "dataset_version, config, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (job_id, _now(), _now(), body.kind, body.dataset_id,
             body.dataset_version, Json(body.config), status),
        )
    if body.kind == KIND_CPU_EMBEDDER:
        threading.Thread(
            target=_run_embedder_job,
            args=(job_id, body.dataset_id, body.dataset_version, body.config),
            daemon=True,
        ).start()
        logger.info("[TRAIN-JOB] %s started (%s)", job_id, body.kind)
        return {"ok": True, "id": job_id, "kind": body.kind, "status": STATUS_RUNNING}
    logger.info("[TRAIN-JOB] %s script ready (%s)", job_id, body.kind)
    return {"ok": True, "id": job_id, "kind": body.kind, "status": status,
            "script_url": f"/train-jobs/{job_id}/script"}


@router.get("")
async def list_jobs(limit: int = Query(30, ge=1, le=100)):
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, created_at, updated_at, kind, dataset_id, dataset_version, "
            "status, progress, metrics, artifacts, error FROM training_jobs "
            "ORDER BY created_at DESC LIMIT %s", (limit,),
        )
        rows = cur.fetchall()
    return {"jobs": [
        {"id": r[0], "created_at": r[1], "updated_at": r[2], "kind": r[3],
         "dataset_id": r[4], "dataset_version": r[5], "status": r[6],
         "progress": r[7], "metrics": r[8], "artifacts": r[9], "error": r[10]}
        for r in rows
    ]}


def _get_job(job_id: str) -> Dict[str, Any]:
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, created_at, updated_at, kind, dataset_id, dataset_version, "
            "config, status, progress, metrics, artifacts, error "
            "FROM training_jobs WHERE id = %s", (job_id,),
        )
        r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"id": r[0], "created_at": r[1], "updated_at": r[2], "kind": r[3],
            "dataset_id": r[4], "dataset_version": r[5], "config": r[6],
            "status": r[7], "progress": r[8], "metrics": r[9],
            "artifacts": r[10], "error": r[11]}


@router.get("/{job_id}")
async def job_detail(job_id: str):
    return _get_job(job_id)


@router.get("/{job_id}/script")
async def job_script(job_id: str, _: bool = Depends(require_train_admin)):
    job = _get_job(job_id)
    if job["kind"] != KIND_GPU_LORA_SFT:
        raise HTTPException(status_code=400, detail="Only gpu-lora-sft jobs have scripts")
    script = _generate_lora_script(job_id, job["dataset_id"], job["dataset_version"], job["config"] or {})
    return PlainTextResponse(
        script, media_type="text/x-python",
        headers={"Content-Disposition": f'attachment; filename="train_{job_id}.py"'},
    )


@router.post("/{job_id}/complete")
async def job_complete(job_id: str, body: CompleteBody, _: bool = Depends(require_train_admin)):
    job = _get_job(job_id)
    if job["status"] in (STATUS_COMPLETED, STATUS_FAILED):
        raise HTTPException(status_code=409, detail=f"Job already {job['status']}")
    _update_job(job_id, status=STATUS_COMPLETED, progress=100,
                metrics=body.metrics, artifacts=body.artifacts)
    logger.info("[TRAIN-JOB] %s completed via callback", job_id)
    return {"ok": True, "id": job_id, "status": STATUS_COMPLETED}


@router.post("/{job_id}/cancel")
async def job_cancel(job_id: str, _: bool = Depends(require_train_admin)):
    """Cooperative stop. The trainer checks between epochs, so a running epoch
    finishes first — there is no safe way to interrupt a backward pass. The
    job then finalizes as CANCELLED with the epochs it did complete, and a
    partially-trained model is never published."""
    job = _get_job(job_id)
    if job["status"] in (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED):
        raise HTTPException(status_code=409, detail=f"Job already {job['status']}")
    if job["kind"] != KIND_CPU_EMBEDDER:
        raise HTTPException(
            status_code=400,
            detail="Only cpu-embedder jobs run here. A gpu-lora-sft job runs on your GPU host — stop it there.",
        )
    _cancel_requested.add(job_id)
    return {"ok": True, "id": job_id, "status": "CANCELLING",
            "detail": "Will stop at the next epoch boundary."}


@router.post("/{job_id}/fail")
async def job_fail(job_id: str, body: FailBody, _: bool = Depends(require_train_admin)):
    _get_job(job_id)
    _update_job(job_id, status=STATUS_FAILED, error=body.error[:300])
    return {"ok": True, "id": job_id, "status": STATUS_FAILED}
