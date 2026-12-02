# EVA Persistent Multimodal Deep Learning Engine

This package is an independent learning subsystem. It does not replace or mutate Vector RAG, the PDF Knowledge Base, or the chat/Speed Priority execution path.

## Runtime policy

Configure with environment variables:

- `EVA_DL_TRAINING_MODE=automatic`
- `EVA_DL_ENVIRONMENT=local` (local-first default; cloud execution remains disabled unless explicitly configured, and no cloud worker is implemented)
- `EVA_DL_COMPUTE=auto`
- `EVA_DL_CLOUD_ENABLED=false` (safe default; no cloud worker is implemented yet)
- `EVA_DL_REGISTRY_DB` (optional SQLite registry path)
- `EVA_DL_DATASET_DIR` (optional persistent dataset root)
- `EVA_DL_MAX_UPLOAD_BYTES` (default 100 MiB)
- `EVA_DL_MIN_FREE_VRAM_MB` (default 1024)
- `EVA_DL_MIN_AVAILABLE_RAM_MB` (default 2048)

Automatic compute selects CUDA only when PyTorch/CUDA telemetry is available and free VRAM plus available system RAM meet the configured thresholds; otherwise it selects CPU. Explicit GPU mode fails closed when CUDA or the resource thresholds are unavailable. A host-wide, process-shared priority queue now orders participating CUDA workloads before they enter the crash-released OS GPU lock. Interactive local inference has highest priority, RAG-backed inference has the next priority class, and background training has the lowest; each waiting class ages toward higher priority to prevent starvation. Active GPU work is non-preemptive. All participating processes must resolve the same EVA registry directory (the directory containing EVA_DL_REGISTRY_DB). This is an exclusive workload gate, not a GPU-memory reservation or VRAM accounting service.

## Data lifecycle

1. Upload through `POST /api/training/datasets`. The file is stored locally and registered with the existing Data Governance system. Its Data ID, source hash, owner, workspace, classification and version are retained.
2. Prepare through `POST /api/training/datasets/{dataset_id}/prepare`. Extraction and profiling are local and bounded. Prepared artifacts are stored under the configured dataset root; the public API returns profiles, not local paths or extracted private content.
3. Review supervised target and feature columns through `POST /api/training/datasets/{dataset_id}/review` with `confirm_labels=true`. This worker release accepts tabular classification and regression only.
4. Explicitly approve the governed Data ID through `POST /api/training/datasets/{dataset_id}/approve`. Governance approval is checked separately from label review; the approved job is dispatched to a local FastAPI background worker.
5. Check `GET /api/training/status/{job_id}`.

## Current extraction coverage

- PDF: text extraction, table extraction, scanned-page OCR when PyMuPDF, Pillow, pytesseract and the local Tesseract binary are available; embedded PDF images are saved as derived assets when PyMuPDF is available.
- Images: dimensions/format metadata and optional local OCR.
- CSV/JSON/JSONL: tabular parsing and column profiling.
- XLSX: worksheet extraction and per-sheet profiles.
- DOCX/PPTX: text and table extraction.

Extraction limits are defined in `processor.py`. Optional reader failures are reported as warnings; they do not silently mark a dataset as training-ready.

## Executable training adapter

The current worker implements a local XGBoost adapter for reviewed CSV/JSON/JSONL/XLSX tabular classification and regression. It verifies owner/workspace scope, Data Governance approval, source SHA-256, source version and prepared-artifact hash before training. Jobs are atomically claimed and serialized to one active local training job at a time, protecting shared system/GPU resources and draining queued work sequentially. Training uses a deterministic 80/20 holdout split and persists evaluation metrics plus model artifacts as candidates. GPU jobs recheck CUDA, XGBoost CUDA support, free VRAM and available system RAM after acquiring the shared GPU reservation and immediately before training. Admission requires at least EVA_DL_MIN_FREE_VRAM_MB (default 1024 MB) plus EVA_DL_RESERVED_VRAM_MB (default 512 MB) of free VRAM, and EVA_DL_MIN_AVAILABLE_RAM_MB (default 2048 MB) of available system RAM; the VRAM reserve is a conservative headroom threshold, not a hard allocation or protection from external applications. CPU jobs use one training thread.

CNN/ViT, detection, Transformer, LSTM/time-series and multimodal fusion remain model-family recommendations only; their executable training adapters are not yet implemented. Candidate models require explicit owner approval through `POST /api/models/{model_id}/{version}/approve`; approval verifies the published artifact identity and SHA-256, and supersedes the prior approved version. Verified rollback is available through `POST /api/models/{model_id}/{version}/rollback` with a required reason. Lifecycle audit history is available through `GET /api/models/{model_id}/lifecycle-events`, scoped to the authenticated owner and workspace. Owner-scoped tabular inference is available through `POST /api/models/{model_id}/{version}/predict` for explicitly approved model versions. The endpoint verifies the stored artifact identity and SHA-256 before loading the XGBoost model, reapplies the recorded numeric/categorical preprocessing, rejects unseen categories, and bounds each request to 500 records. On API startup, verified stale-worker recovery runs and persisted queued jobs are atomically claimed and drained. CUDA training enters the `background_training` queue class, while the local Ollama/EVA-local synchronous and streaming provider adapters enter `interactive_inference`; RAG-backed callers can pass `gpu_workload="rag_inference"` to the provider `dispatch()` or `complete()` API. Queue admission and the OS GPU lock have a bounded total wait, and the queue recovers tickets only after the recorded local process is verified dead. Waiting priority ages one level every `EVA_GPU_QUEUE_AGING_SECONDS` (default 60 seconds). Reservation contention raises a distinct `GPUReservationTimeout`; EVA-local health telemetry is left unchanged when the model server was never contacted. POSIX uses flock and Windows uses a byte-range file lock; the operating system releases the reservation if a process exits. Coordination is limited to participating processes on one host that share the same registry directory. It does not coordinate remote machines, external GPU applications, or direct model calls that bypass these adapters, and it does not reserve or measure GPU memory. A queued job is not proof of a successful model; inspect its terminal status and metrics.

## Model selection

`model_selector.py` recommends families by modality and task: CNN/ViT or detectors for vision, XGBoost/MLP for tabular data, Transformers for text, temporal models for time-series, and fusion models for paired multimodal data. Supervised tasks without labels return `needs_labels`. Selection is a recommendation, not a trained model.

## OpenHands local agent service

The Windows launcher starts the local OpenHands Agent Service on loopback after its SDK preflight. The service requires an API key and an existing configured workspace, installs the local-only network guard before importing the OpenHands SDK, and requires explicit confirmation for tool actions. Synchronous model transport calls use the shared interactive GPU reservation; tool execution and approval waits do not hold the GPU slot. The in-memory scheduler limits the service to four active jobs and retains at most 100 job records, pruning terminal records when new work is accepted. Durable job input, status, pending-action summaries, event counts and bounded event logs are stored in the private local agent_jobs table in the Deep Learning SQLite registry. New work is rejected if durable storage cannot be opened or updated.

On service startup, previously active jobs are marked interrupted, pending approvals are cleared and their persisted decision is set to rejected. This is deliberately fail-closed: the service does not automatically replay tool actions or resume an approval after restart. Persisted job status can still be queried after restart. This is a durable job-state record, not yet an append-only approval audit ledger; full conversation reconstruction and safe execution resumption remain unimplemented.

## Not yet implemented

The priority-aware scheduler is implemented for participating local workloads. It uses the `dl_gpu_queue` table in the private registry, a process-shared SQLite transaction to elect the queue head, and the existing OS lock for non-preemptive GPU ownership. Dead tickets are removed only when the recorded PID and process creation time prove the process is gone; unknown liveness is retained (fail closed). Interactive inference, RAG inference, and background training have separate priority classes, with aging. CPU-only work bypasses the GPU queue. Streaming inference continues to hold the reservation for the stream lifetime, so a long-lived stream is not interrupted; bounded admission waits do not impose a maximum active-stream duration. The generic agent cron scheduler and RAG ingestion-job database remain separate from GPU scheduling. The OpenHands local agent in `src/agent_service.py` uses an `EVAGPUReservedLLM` adapter that enters `interactive_inference` around synchronous LLM `completion()` and `responses()` calls. Conversation orchestration, tool execution, and approval waits remain outside the GPU reservation. The adapter targets the synchronous local `Conversation.run()` path; async OpenHands LLM entry points are not covered by this integration. The OpenHands SDK is not currently pinned in this repository's Python requirements, and `agent_service.py` is not part of the Docker image. The Windows `start-eva-services.ps1` launcher now performs a fail-closed preflight in the dedicated `.openhands-venv`: it imports the installed SDK and EVA adapter, verifies the adapter subclasses `LLM` and overrides synchronous `completion()` and `responses()`, and reports the installed distribution version before starting Uvicorn. This checks the deployment's actual installed package rather than assuming a repository pin; it does not replace an end-to-end model/tool runtime test. Deployments that start the service by another route must perform the same check. The primary RAG answer-generation path in `src/rag/model_router.py` explicitly requests `rag_inference`; other generic provider calls remain `interactive_inference` unless their caller opts into another workload class. `GPUReservationTimeout` is propagated through the provider cascade without marking a model server unhealthy, because admission failure occurs before the server is contacted.

Additional modality-specific training adapters, system-wide GPU memory accounting, coordination with external GPU applications and remote machines, and cloud GPU execution remain future stages. Inference is currently limited to approved tabular XGBoost models; the shared reservation coordinates participating local EVA workloads on one host, but is not a global or VRAM-reserving GPU scheduler. The current XGBoost worker evaluates a holdout set but does not automatically activate a candidate. Cloud transfer is disabled by default and private project data must not be sent to cloud workers.
