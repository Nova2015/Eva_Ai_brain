from pathlib import Path
from collections import Counter
import hashlib
import json
import csv
import argparse
from datetime import datetime, timezone
import os
import stat
import sys

AGENT_ROOT = Path(__file__).resolve().parents[1]
INCOMING = AGENT_ROOT / "workspace" / "incoming"
REPORTS = AGENT_ROOT / "reports"

SUPPORTED = {".jsonl", ".json", ".csv", ".parquet", ".txt", ".md"}

SCHEMAS = [
    {"instruction", "input", "output"},
    {"instruction", "output"},
    {"prompt", "completion"},
    {"question", "answer"},
    {"messages"},
    {"text"},
    {"anchor", "positive", "negative"},
]

def sha256_text(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def classify(row):
    if not isinstance(row, dict):
        return "unrecognized"
    keys = set(row.keys())
    for schema in SCHEMAS:
        if schema.issubset(keys):
            if schema == {"anchor", "positive", "negative"}:
                return "contrastive_triplets"
            return "instruction_or_text"
    return "unrecognized"

def inspect_rows(rows):
    total = valid = malformed = 0
    duplicates = 0
    seen = set()
    schemas = Counter()
    samples = []

    for row in rows:
        total += 1
        if not isinstance(row, dict):
            malformed += 1
            continue

        kind = classify(row)
        schemas[kind] += 1

        if kind == "unrecognized":
            continue

        values = [str(v).strip() for v in row.values() if v is not None]
        if not values or not any(values):
            malformed += 1
            continue

        valid += 1
        fingerprint = sha256_text(
            json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
        )

        if fingerprint in seen:
            duplicates += 1
        seen.add(fingerprint)

        if len(samples) < 2:
            samples.append({
                "type": kind,
                "keys": list(row.keys())[:20]
            })

    return {
        "records": total,
        "valid_records": valid,
        "malformed_records": malformed,
        "duplicate_records": duplicates,
        "schema_counts": dict(schemas),
        "samples": samples,
    }

def read_jsonl(path):
    def generate():
        with path.open("r", encoding="utf-8-sig") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    yield json.loads(line)
                except Exception:
                    yield None
    return inspect_rows(generate())

def read_json(path):
    obj = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(obj, list):
        rows = obj
    elif isinstance(obj, dict):
        rows = None
        for key in ("data", "records", "examples", "items"):
            if isinstance(obj.get(key), list):
                rows = obj[key]
                break
        if rows is None:
            rows = [obj]
    else:
        rows = [obj]
    return inspect_rows(rows)

def read_csv(path):
    def generate():
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            yield from reader
    return inspect_rows(generate())

def read_parquet(path):
    import pyarrow.parquet as pq
    parquet = pq.ParquetFile(path)

    def generate():
        for batch in parquet.iter_batches(batch_size=4096):
            for row in batch.to_pylist():
                yield row

    result = inspect_rows(generate())
    result["columns"] = parquet.schema.names
    result["row_groups"] = parquet.num_row_groups
    return result

def read_text(path):
    content = path.read_text(encoding="utf-8-sig", errors="replace")
    paragraphs = [p.strip() for p in content.split("\n\n") if p.strip()]
    hashes = [sha256_text(p) for p in paragraphs]
    return {
        "records": len(paragraphs),
        "valid_records": sum(bool(p.strip()) for p in paragraphs),
        "malformed_records": 0,
        "duplicate_records": len(hashes) - len(set(hashes)),
        "schema_counts": {"document_paragraphs": len(paragraphs)},
        "samples": [{"preview": p[:160]} for p in paragraphs[:2]],
        "characters": len(content),
    }

def inspect_file(path):
    ext = path.suffix.lower()
    result = {
        "file": str(path.relative_to(INCOMING)),
        "extension": ext,
        "size_bytes": path.stat().st_size,
        "status": "SCANNED",
    }

    try:
        if ext == ".jsonl":
            details = read_jsonl(path)
        elif ext == ".json":
            details = read_json(path)
        elif ext == ".csv":
            details = read_csv(path)
        elif ext == ".parquet":
            details = read_parquet(path)
        elif ext in {".txt", ".md"}:
            details = read_text(path)
        else:
            return result

        result.update(details)

        if details.get("valid_records", 0) > 0:
            result["decision"] = "CANDIDATE"
        elif ext in {".txt", ".md"} and details.get("records", 0) > 0:
            result["decision"] = "DOCUMENT_CANDIDATE"
        else:
            result["decision"] = "REVIEW_REQUIRED"

    except Exception as exc:
        result["status"] = "ERROR"
        result["decision"] = "REVIEW_REQUIRED"
        result["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"

    return result

def _governance_api():
    # Keep the existing direct-script entry point working from the repository root.
    repository_root = Path(__file__).resolve().parents[2]
    root_text = str(repository_root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)
    from src.data_governance import list_records, register_import, sha256_file
    return list_records, register_import, sha256_file


def _safe_incoming_file(path):
    root = INCOMING.resolve(strict=True)
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    try:
        path.resolve(strict=True).relative_to(root)
    except (OSError, ValueError):
        return False
    return True


def main():
    parser = argparse.ArgumentParser(
        description="EVA Dataset Agent - incoming-only collector"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--register-governed", action="store_true",
        help="Explicitly register eligible incoming files with Data Governance",
    )
    parser.add_argument("--owner-id")
    parser.add_argument("--workspace-id")
    parser.add_argument("--actor-id")
    parser.add_argument(
        "--classification", default="internal",
        choices=("public", "internal", "confidential", "restricted"),
    )
    args = parser.parse_args()

    if args.register_governed and args.dry_run:
        parser.error("--dry-run cannot be combined with --register-governed")
    if args.register_governed:
        missing = [
            name for name, value in (
                ("--owner-id", args.owner_id),
                ("--workspace-id", args.workspace_id),
                ("--actor-id", args.actor_id),
            ) if not isinstance(value, str) or not value.strip()
        ]
        if missing:
            parser.error("--register-governed requires " + ", ".join(missing))

    if not INCOMING.exists():
        raise SystemExit(f"Incoming folder not found: {INCOMING}")
    if INCOMING.is_symlink() or not INCOMING.is_dir():
        raise SystemExit(f"Incoming root must be a real directory, not a symlink: {INCOMING}")

    files = sorted(
        p for p in INCOMING.rglob("*")
        if p.suffix.lower() in SUPPORTED
    )

    results = []
    for path in files:
        if not _safe_incoming_file(path):
            results.append({
                "file": str(path.relative_to(INCOMING)),
                "status": "ERROR",
                "decision": "REVIEW_REQUIRED",
                "error": "Rejected: file is not a regular non-symlink inside incoming root",
            })
            continue
        results.append(inspect_file(path))

    if args.register_governed:
        try:
            list_records, register_import, sha256_file = _governance_api()
            existing = list_records(
                owner_id=args.owner_id, workspace_id=args.workspace_id
            )
            registered_paths = {
                os.path.normcase(str(Path(record["file_path"]).resolve()))
                for record in existing
            }
        except Exception as exc:
            raise SystemExit(
                f"Governance initialization failed; no files registered: "
                f"{type(exc).__name__}: {str(exc)[:300]}"
            )

        for item, path in zip(results, files):
            if item.get("status") == "ERROR" or item.get("decision") not in {
                "CANDIDATE", "DOCUMENT_CANDIDATE"
            }:
                continue
            safe_path = path.resolve(strict=True)
            canonical_path = os.path.normcase(str(safe_path))
            if canonical_path in registered_paths:
                item["governance_status"] = "ALREADY_REGISTERED"
                item["governance_error"] = (
                    "This exact source path already has a Data ID in this owner/workspace; "
                    "use the governed revision workflow for changed content."
                )
                continue
            try:
                record = register_import(
                    safe_path,
                    source="eva_dataset_agent",
                    owner_id=args.owner_id,
                    workspace_id=args.workspace_id,
                    actor_id=args.actor_id,
                    classification=args.classification,
                    content_sha256=sha256_file(safe_path),
                    content_size_bytes=safe_path.stat().st_size,
                )
                item["governance_status"] = "REGISTERED"
                item["data_id"] = record["data_id"]
                item["classification"] = record["classification"]
                item["training_approval"] = record["training_approval"]
                registered_paths.add(canonical_path)
            except Exception as exc:
                item["governance_status"] = "ERROR"
                item["governance_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"

    report = {
        "agent": "EVA Dataset Agent",
        "version": "1.0.0",
        "mode": (
            "DRY_RUN" if args.dry_run else
            "REGISTER_GOVERNED" if args.register_governed else "SCAN_ONLY"
        ),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_scope": "workspace/incoming ONLY",
        "source_root": str(INCOMING),
        "source_files_found": len(files),
        "files": results,
        "summary": {
            "candidate_files": sum(
                r.get("decision") in {"CANDIDATE", "DOCUMENT_CANDIDATE"}
                for r in results
            ),
            "review_required": sum(
                r.get("decision") == "REVIEW_REQUIRED" for r in results
            ),
            "errors": sum(r.get("status") == "ERROR" for r in results),
            "records": sum(r.get("records", 0) for r in results),
            "valid_records": sum(r.get("valid_records", 0) for r in results),
            "registered": sum(r.get("governance_status") == "REGISTERED" for r in results),
            "already_registered": sum(
                r.get("governance_status") == "ALREADY_REGISTERED" for r in results
            ),
            "governance_errors": sum(
                r.get("governance_status") == "ERROR" for r in results
            ),
        },
    }

    output = REPORTS / "incoming_scan_report.json"
    if not args.dry_run:
        REPORTS.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )

    print("\n===== EVA DATASET AGENT =====")
    print("Mode:", report["mode"])
    print("Scope: incoming folder ONLY")
    print("Files found:", len(files))
    print("Candidate files:", report["summary"]["candidate_files"])
    print("Review required:", report["summary"]["review_required"])
    print("Errors:", report["summary"]["errors"])
    print("Records:", report["summary"]["records"])
    print("Valid records:", report["summary"]["valid_records"])

    for item in results:
        print(
            f'{item["decision"]:18} '
            f'{item["file"]} '
            f'records={item.get("records", 0)}'
        )

    if args.register_governed:
        print("Governance registered:", report["summary"]["registered"])
        print("Already registered:", report["summary"]["already_registered"])
        print("Governance errors:", report["summary"]["governance_errors"])

    if args.dry_run:
        print("Report: not written (--dry-run is read-only)")
    else:
        print("\nReport:", output)
    print("Original incoming files were not modified.")
    if report["summary"].get("governance_errors"):
        raise SystemExit(2)

if __name__ == "__main__":
    main()
