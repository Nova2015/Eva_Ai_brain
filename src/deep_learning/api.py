"""Authenticated FastAPI surface for EVA's independent Deep Learning Engine."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, Form, HTTPException, Query, UploadFile

from .config import get_runtime_policy
from .registry import registry
from .secure_fs import IdentityMismatchError, SecureFilesystemError
from .storage import dataset_relative_path, open_dataset_storage

try:
    from src.data_governance import register_import, get_record, set_training_approval, record_governance_event
except ImportError:
    from data_governance import register_import, get_record, set_training_approval, record_governance_event

MAX_UPLOAD_BYTES = int(os.getenv("EVA_DL_MAX_UPLOAD_BYTES", str(100 * 1024 * 1024)))
ALLOWED_EXTENSIONS = {
    ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp",
    ".csv", ".xlsx", ".xls", ".txt", ".md", ".docx", ".pptx", ".json", ".jsonl"
}
ROOT = Path(__file__).resolve().parents[2]


def _read_dataset_bytes(file_path: str) -> bytes:
    relative_path = dataset_relative_path(file_path)
    with open_dataset_storage() as storage:
        return storage.read_bytes(relative_path, max_bytes=MAX_UPLOAD_BYTES)


def _read_prepared_data(dataset_id: str) -> dict[str, Any]:
    with open_dataset_storage() as storage:
        payload = storage.read_bytes(
            f"processed/{dataset_id}/prepared.json"
        )
    return json.loads(payload)


def build_router(auth_dependency) -> APIRouter:
    router = APIRouter(tags=["EVA Deep Learning"])

    @router.get("/training/policy")
    async def training_policy(_: str = Depends(auth_dependency)):
        return {"ok": True, "policy": get_runtime_policy()}

    @router.post("/training/datasets")
    async def upload_dataset(
        file: UploadFile = File(...),
        workspace_id: str = Form("default"),
        classification: str = Form("restricted"),
        project_id: str | None = Form(None),
        component_id: str | None = Form(None),
        user_id: str = Depends(auth_dependency),
    ):
        if classification not in {"public", "internal", "confidential", "restricted"}:
            raise HTTPException(status_code=400, detail="Invalid data classification")
        if not workspace_id.strip():
            raise HTTPException(status_code=400, detail="workspace_id is required")
        original_name = Path(file.filename or "dataset").name
        suffix = Path(original_name).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            raise HTTPException(status_code=415, detail="Unsupported dataset file type")
        payload = await file.read(MAX_UPLOAD_BYTES + 1)
        if not payload:
            raise HTTPException(status_code=400, detail="Dataset file is empty")
        if len(payload) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Dataset exceeds configured upload limit")

        stored_name = f"{uuid.uuid4().hex}{suffix}"
        try:
            with open_dataset_storage() as storage:
                storage.atomic_write(stored_name, payload)
                target = storage.root / stored_name
        except SecureFilesystemError as exc:
            raise HTTPException(status_code=409, detail="Dataset storage path is unsafe") from exc
        governed = None
        try:
            governed = register_import(
                target, source="deep_learning_dataset_upload", owner_id=user_id,
                workspace_id=workspace_id, actor_id=user_id,
                classification=classification, project_id=project_id,
                component_id=component_id,
                content_sha256=hashlib.sha256(payload).hexdigest(),
                content_size_bytes=len(payload),
            )
            dataset = registry.create_dataset(
                data_id=governed["data_id"], owner_id=user_id,
                workspace_id=workspace_id, file_name=original_name,
                file_path=str(target), file_type=suffix,
                size_bytes=len(payload), sha256=governed["sha256"],
                classification=classification, source_version=governed["version"],
                metadata={"label_status": "not_reviewed", "ingestion_status": "stored"},
            )
        except Exception:
            # Never delete bytes after Governance has registered them: that
            # would leave a persistent Data ID pointing to a missing source.
            if governed is None:
                try:
                    with open_dataset_storage() as storage:
                        storage.delete_file(stored_name)
                except Exception:
                    pass
            raise
        return {
            "ok": True, "dataset": dataset,
            "training": "awaiting_explicit_governance_approval",
            "note": "Upload is stored locally. Automatic training is queued only after this dataset is approved for training.",
        }

    @router.get("/training/datasets")
    async def list_datasets(
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        return {"ok": True, "datasets": registry.list_datasets(owner_id=user_id, workspace_id=workspace_id)}

    @router.post("/training/datasets/{dataset_id}/prepare")
    async def prepare_dataset(
        dataset_id: str,
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        dataset = registry.get_dataset(dataset_id, owner_id=user_id, workspace_id=workspace_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
        governed = get_record(dataset["data_id"])
        if not governed or governed.get("owner_id") != user_id or governed.get("workspace_id") != workspace_id:
            raise HTTPException(status_code=404, detail="Governed dataset not found")
        if governed.get("sha256") != dataset["sha256"] or int(governed.get("version", 0)) != int(dataset["source_version"]):
            raise HTTPException(status_code=409, detail="Dataset source revision changed; revalidate before preparation")
        try:
            source_bytes = _read_dataset_bytes(dataset["file_path"])
        except (SecureFilesystemError, OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="Dataset source path is unsafe or missing") from exc
        if hashlib.sha256(source_bytes).hexdigest() != dataset["sha256"]:
            raise HTTPException(status_code=409, detail="Dataset file integrity check failed")

        from .processor import process_dataset
        source_name = Path(dataset["file_path"]).name
        artifact_dir = f"processed/{dataset_id}"
        try:
            with open_dataset_storage() as storage:
                storage.ensure_directory_tree(artifact_dir + "/assets")
                prepared = process_dataset(
                    source_name,
                    source_bytes=source_bytes,
                    source_name=source_name,
                    asset_writer=lambda name, data: storage.atomic_write(
                        artifact_dir + "/assets/" + name,
                        data,
                        replace=True,
                    ),
                )
                storage.atomic_write(
                    artifact_dir + "/prepared.json",
                    json.dumps(prepared, ensure_ascii=False).encode("utf-8"),
                    replace=True,
                )
        except SecureFilesystemError as exc:
            raise HTTPException(status_code=409, detail="Dataset preparation storage is unsafe") from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Dataset preparation failed: {type(exc).__name__}")
        if prepared["source_sha256"] != dataset["sha256"]:
            raise HTTPException(status_code=409, detail="Dataset changed during preparation")
        summary = prepared["profile"]
        registry.update_dataset_metadata(
            dataset_id, owner_id=user_id, workspace_id=workspace_id,
            updates={
                "preparation_status": "completed",
                "profile": summary,
                "label_status": "not_reviewed",
                "prepared_source_sha256": prepared["source_sha256"],
            },
            status="prepared",
        )
        return {
            "ok": True, "dataset_id": dataset_id, "data_id": dataset["data_id"],
            "preparation_status": "completed", "profile": summary,
            "labeling": prepared["labeling"],
            "training_ready": False,
            "note": "Extraction and profiling completed locally. Labels still require review; no model was trained.",
        }

    @router.get("/training/datasets/{dataset_id}/profile")
    async def dataset_profile(
        dataset_id: str,
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        dataset = registry.get_dataset(dataset_id, owner_id=user_id, workspace_id=workspace_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
        metadata = json.loads(dataset.get("metadata_json") or "{}")
        if not metadata.get("profile"):
            raise HTTPException(status_code=404, detail="Dataset has not been prepared")
        return {"ok": True, "dataset_id": dataset_id, "data_id": dataset["data_id"],
                "preparation_status": metadata.get("preparation_status"),
                "profile": metadata["profile"], "label_status": metadata.get("label_status", "not_reviewed")}

    @router.post("/training/datasets/{dataset_id}/review")
    async def review_dataset(
        dataset_id: str,
        modality: str = Form(...),
        task_type: str = Form(...),
        target_column: str = Form(...),
        feature_columns: str = Form(""),
        confirm_labels: bool = Form(False),
        workspace_id: str = Form("default"),
        user_id: str = Depends(auth_dependency),
    ):
        dataset = registry.get_dataset(dataset_id, owner_id=user_id, workspace_id=workspace_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
        governed = get_record(dataset["data_id"])
        if not governed or governed.get("owner_id") != user_id or governed.get("workspace_id") != workspace_id:
            raise HTTPException(status_code=404, detail="Governed dataset not found")
        if governed.get("sha256") != dataset["sha256"] or int(governed.get("version", 0)) != int(dataset["source_version"]):
            raise HTTPException(status_code=409, detail="Dataset source revision changed; prepare it again")
        try:
            source_bytes = _read_dataset_bytes(dataset["file_path"])
        except (SecureFilesystemError, OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="Dataset source path is unsafe or missing") from exc
        if hashlib.sha256(source_bytes).hexdigest() != dataset["sha256"]:
            raise HTTPException(status_code=409, detail="Dataset source integrity check failed")
        metadata = json.loads(dataset.get("metadata_json") or "{}")
        if metadata.get("preparation_status") != "completed":
            raise HTTPException(status_code=409, detail="Prepare the dataset before reviewing labels")
        if not confirm_labels:
            raise HTTPException(status_code=400, detail="Explicit confirmation that labels and target values were reviewed is required")
        try:
            prepared = _read_prepared_data(dataset_id)
        except (SecureFilesystemError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=409, detail="Prepared dataset path is unsafe or missing") from exc
        if prepared.get("source_sha256") != dataset["sha256"]:
            raise HTTPException(status_code=409, detail="Prepared artifact is stale; prepare the dataset again")
        tables = prepared.get("tables") or []
        table = tables[0] if tables else []
        if len(table) == 1 and isinstance(table[0], dict) and "rows" in table[0]:
            table = table[0]["rows"]
        if not isinstance(table, list) or not table:
            raise HTTPException(status_code=422, detail="No tabular data is available for supervised training")
        headers = [str(value).strip() for value in table[0]]
        if target_column not in headers:
            raise HTTPException(status_code=422, detail="Target column is not present in the dataset")
        features = [item.strip() for item in feature_columns.split(",") if item.strip()]
        if not features:
            features = [name for name in headers if name != target_column]
        if target_column in features or not features or any(name not in headers for name in features):
            raise HTTPException(status_code=422, detail="Feature columns are invalid")
        target_index = headers.index(target_column)
        labelled_rows = sum(1 for row in table[1:] if target_index < len(row) and row[target_index] is not None and str(row[target_index]).strip() != "")
        if labelled_rows < 10:
            raise HTTPException(status_code=422, detail="At least 10 non-empty target rows are required")
        try:
            from .model_selector import select_model
            selection = select_model(modality, task_type, sample_count=labelled_rows, has_labels=True)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        if selection["status"] != "candidate_selected" or modality != "tabular" or task_type not in {"classification", "regression"}:
            raise HTTPException(status_code=422, detail="This worker release accepts reviewed tabular classification or regression datasets only")
        review_data = {
            "status": "verified", "modality": modality, "task_type": task_type,
            "target_column": target_column, "feature_columns": features,
            "labelled_rows": labelled_rows, "reviewed_by": user_id,
            "model_selection": selection,
        }
        registry.update_dataset_metadata(
            dataset_id, owner_id=user_id, workspace_id=workspace_id,
            updates={"label_status": "verified", "label_review": review_data},
            status="reviewed",
        )
        record_governance_event(
            dataset["data_id"], "deep_learning_label_reviewed",
            owner_id=user_id, workspace_id=workspace_id, actor_id=user_id,
            details={"modality": modality, "task_type": task_type,
                     "target_column": target_column, "feature_columns": features,
                     "labelled_rows": labelled_rows},
        )
        return {"ok": True, "dataset_id": dataset_id, "label_review": review_data,
                "note": "Label review recorded. Training still requires separate Data Governance approval."}

    @router.post("/training/datasets/{dataset_id}/approve")
    async def approve_dataset(
        dataset_id: str,
        background_tasks: BackgroundTasks,
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        dataset = registry.get_dataset(dataset_id, owner_id=user_id, workspace_id=workspace_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
        governed = get_record(dataset["data_id"])
        if not governed or governed.get("owner_id") != user_id or governed.get("workspace_id") != workspace_id:
            raise HTTPException(status_code=404, detail="Governed dataset not found")
        metadata = json.loads(dataset.get("metadata_json") or "{}")
        if metadata.get("label_review", {}).get("status") != "verified":
            raise HTTPException(status_code=409, detail="Review and verify dataset labels before training approval")
        if governed.get("sha256") != dataset["sha256"] or int(governed.get("version", 0)) != int(dataset["source_version"]):
            raise HTTPException(status_code=409, detail="Dataset source revision changed; revalidate before training")
        try:
            source_bytes = _read_dataset_bytes(dataset["file_path"])
        except (SecureFilesystemError, OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="Dataset source path is unsafe or missing") from exc
        if hashlib.sha256(source_bytes).hexdigest() != dataset["sha256"]:
            raise HTTPException(status_code=409, detail="Dataset source integrity check failed")
        try:
            approval = set_training_approval(dataset["data_id"], "approved", actor_id=user_id)
            policy = get_runtime_policy()
            job = registry.approve_dataset(
                dataset_id, owner_id=user_id, workspace_id=workspace_id,
                device=policy["selected_device"], environment="local",
            )
        except (KeyError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        from .worker import run_training_job_safely
        background_tasks.add_task(run_training_job_safely, job["job_id"], owner_id=user_id, workspace_id=workspace_id)
        return {
            "ok": True, "dataset_id": dataset_id, "data_id": dataset["data_id"],
            "training_approval": approval.get("training_approval", "approved"),
            "job": job, "policy": policy,
            "note": "Dataset approved and dispatched to the local background training worker. Check the job status endpoint for its result.",
        }

    @router.post("/training/start")
    async def start_training(
        background_tasks: BackgroundTasks,
        dataset_id: str = Form(...),
        workspace_id: str = Form("default"),
        user_id: str = Depends(auth_dependency),
    ):
        dataset = registry.get_dataset(dataset_id, owner_id=user_id, workspace_id=workspace_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
        governed = get_record(dataset["data_id"])
        if not governed or governed.get("owner_id") != user_id or governed.get("workspace_id") != workspace_id:
            raise HTTPException(status_code=404, detail="Governed dataset not found")
        if governed.get("training_approval") != "approved" or dataset.get("status") != "approved":
            raise HTTPException(status_code=403, detail="Explicit Data Governance training approval is required")
        metadata = json.loads(dataset.get("metadata_json") or "{}")
        if metadata.get("label_review", {}).get("status") != "verified":
            raise HTTPException(status_code=409, detail="Dataset labels must be reviewed before training")
        if governed.get("sha256") != dataset["sha256"] or int(governed.get("version", 0)) != int(dataset["source_version"]):
            raise HTTPException(status_code=409, detail="Dataset source revision changed; revalidate before training")
        try:
            source_bytes = _read_dataset_bytes(dataset["file_path"])
        except (SecureFilesystemError, OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="Dataset source path is unsafe or missing") from exc
        if hashlib.sha256(source_bytes).hexdigest() != dataset["sha256"]:
            raise HTTPException(status_code=409, detail="Dataset source integrity check failed")
        try:
            policy = get_runtime_policy()
            job = registry.approve_dataset(
                dataset_id, owner_id=user_id, workspace_id=workspace_id,
                device=policy["selected_device"], environment="local",
            )
        except (KeyError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        from .worker import run_training_job_safely
        background_tasks.add_task(run_training_job_safely, job["job_id"], owner_id=user_id, workspace_id=workspace_id)
        return {"ok": True, "job": job, "policy": policy}

    @router.get("/training/status/{job_id}")
    async def training_status(
        job_id: str,
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        job = registry.get_job(job_id, owner_id=user_id, workspace_id=workspace_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Training job not found")
        return {"ok": True, "job": job}

    @router.get("/models")
    async def list_models(
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        return {"ok": True, "models": registry.list_models(owner_id=user_id, workspace_id=workspace_id)}

    @router.post("/models/{model_id}/{version}/predict")
    async def predict_model(
        model_id: str,
        version: int,
        records: list[dict[str, Any]] = Body(..., embed=True),
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        if not records or len(records) > 500:
            raise HTTPException(status_code=422, detail="Provide between 1 and 500 prediction records")
        try:
            model_record = registry.get_approved_model(
                model_id, version, owner_id=user_id, workspace_id=workspace_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid model identity or version") from exc
        except (SecureFilesystemError, OSError) as exc:
            raise HTTPException(status_code=409, detail="Approved model integrity metadata is unavailable") from exc
        if model_record is None:
            raise HTTPException(status_code=404, detail="Approved model version not found")
        try:
            relative_artifact = dataset_relative_path(model_record["artifact_path"])
            with open_dataset_storage() as storage:
                artifact_bytes = storage.read_bytes(relative_artifact, max_bytes=256 * 1024 * 1024)
                current_identity, current_sha256 = storage.file_integrity(relative_artifact)
            expected_identity = model_record["artifact_identity"]
            if (current_identity.object_type != "file"
                    or current_identity.backend != expected_identity["backend"]
                    or current_identity.volume_id != expected_identity["volume_id"]
                    or current_identity.file_id != expected_identity["file_id"]
                    or hashlib.sha256(artifact_bytes).hexdigest() != expected_identity["sha256"]
                    or current_sha256 != expected_identity["sha256"]):
                raise IdentityMismatchError("Approved model artifact identity or content changed.")
        except (SecureFilesystemError, IdentityMismatchError, OSError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="Approved model artifact failed integrity validation") from exc

        try:
            import xgboost as xgb
            booster = xgb.Booster()
            booster.load_model(bytearray(artifact_bytes))
        except Exception as exc:
            raise HTTPException(status_code=409, detail="Approved model artifact could not be loaded") from exc

        try:
            from .worker import _predict_tabular
            predictions = _predict_tabular(
                booster, model_record["preprocessing"], records,
                model_record["task_type"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=409, detail="Approved model prediction failed safely") from exc
        return {
            "ok": True, "model_id": model_id, "version": version,
            "task_type": model_record["task_type"], "predictions": predictions,
        }

    @router.get("/models/{model_id}/lifecycle-events")
    async def model_lifecycle_events(
        model_id: str,
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        try:
            events = registry.list_model_lifecycle_events(
                model_id, owner_id=user_id, workspace_id=workspace_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid model ID") from exc
        except (SecureFilesystemError, OSError) as exc:
            raise HTTPException(status_code=409, detail="Model lifecycle history is unavailable") from exc
        return {"ok": True, "model_id": model_id, "events": events}

    @router.post("/models/{model_id}/{version}/approve")
    async def approve_model(
        model_id: str,
        version: int,
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        try:
            model = registry.approve_model(
                model_id, version, owner_id=user_id,
                workspace_id=workspace_id, approved_by=user_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Model version not found") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Model approval is not authorized") from exc
        except (ValueError, RuntimeError, SecureFilesystemError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "model": model}

    @router.post("/models/{model_id}/{version}/rollback")
    async def rollback_model(
        model_id: str,
        version: int,
        reason: str = Body(..., embed=True),
        workspace_id: str = Query("default"),
        user_id: str = Depends(auth_dependency),
    ):
        try:
            model = registry.rollback_model(
                model_id, version, owner_id=user_id, workspace_id=workspace_id,
                actor_id=user_id, reason=reason,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Model version not found") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Model rollback is not authorized") from exc
        except (ValueError, RuntimeError, IdentityMismatchError,
                SecureFilesystemError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "model": model}

    return router
