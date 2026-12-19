# EVA Stage 1.3 — Data Lifecycle Management (DLM) Audit

**Branch:** `feat/eva-dlm-audit`  
**Base:** `main`  
**Audit type:** Read-only source inspection  
**Code changes:** None

## Executive summary

The repository has meaningful governance foundations: stable Data IDs, SHA-256 integrity metadata, version records, explicit training approval, owner/workspace checks in key API flows, RAG reconciliation, and an append-only audit trail.

DLM is not yet a complete end-to-end lifecycle. The largest gaps are the lack of a demonstrated retention/backup/restore lifecycle, the incoming collector's lack of governance registration, incomplete cross-file validation/deduplication, and inconsistent authorization/audit behavior in lower-level governance and RAG deletion paths.

## Ten-area status

| Area | Status | Evidence / gap |
|---|---|---|
| 1. Data collection | Partial | `eva_dataset_agent/src/collector.py` scans only `workspace/incoming`; it creates a report but does not register imported files with Data Governance. RAG upload and URL ingestion do register governed records. |
| 2. Data classification | Partial | Governance supports public/internal/confidential/restricted and records classification changes. The low-level `set_classification` function does not itself check actor authorization. |
| 3. Validation and deduplication | Partial | Collector checks basic schemas and row hashes, but deduplication is only within a single file scan. Semantic validation is shallow; no cross-file/global deduplication flow was found in the inspected collector. |
| 4. Local storage | Partial | Governance metadata is stored in SQLite; RAG sources are retained under a local persistent document directory. A complete governed storage policy covering quotas, storage tiers, and lifecycle transitions was not found in inspected paths. |
| 5. Approval management | Partial | Imports begin with training approval pending. The Deep Learning API verifies owner/workspace, label review, source version, and SHA-256 before dispatch. Lower-level approval helpers rely on callers for authorization. |
| 6. RAG and memory integration | Partial | RAG upload and URL ingestion register Data IDs and classification; retry reuses the Data ID; reconciliation compares governance, files, and index. One URL-ingest audit call omits required `owner_id` and `workspace_id` arguments to `record_governance_event`, which can fail after indexing. |
| 7. Training dataset preparation | Partial | Label review and explicit approval exist; current worker API accepts reviewed tabular classification/regression datasets. A general approved-dataset promotion pipeline across all supported data types was not established by this inspection. |
| 8. Versioning and backup | Partial | Content revisions and version history are recorded. A complete backup/restore process for governed source files, SQLite metadata, and RAG indexes was not found in inspected paths. |
| 9. Retention and deletion | Incomplete | Orphan RAG chunk cleanup requires explicit approval and records a reconciliation event. The ordinary RAG document-delete endpoint removes index chunks only, has no explicit approval/audit step, and does not delete the governed source file or record. No retention/expiry/purge workflow was found in inspected paths. |
| 10. Audit and source tracking | Partial | Governance and reconciliation audit tables exist, with idempotency support. Audit coverage is inconsistent across operations; the URL-ingest audit call is currently missing required scope arguments. |

## Findings requiring attention

### High priority

1. **Owner authorization bypass for execute/delete capabilities**
   - `authorize_data_action` returns `True` for the owner for every action, including `execute` and `delete`, even when the default ACL contains only read/write.
   - This conflicts with an explicit capability matrix / default-deny policy. Owner privilege semantics need an explicit product decision and tests.

2. **RAG URL-ingest audit call has a required-argument mismatch**
   - `record_governance_event` requires `owner_id` and `workspace_id`.
   - The URL-ingest route calls it with only Data ID, action, actor, and details. This can raise a `TypeError` after the source has been retained and indexed, returning an error despite successful ingestion.

3. **Ordinary RAG deletion is not a governed lifecycle operation**
   - `DELETE /document/{doc_id}` authenticates the user but does not request explicit approval or write a governance/reconciliation audit event.
   - It removes index chunks, not the governed source file or governance record.
   - `delete_indexed_document` catches vector-store deletion exceptions and can still return `ok: true`; vectorless chunks may already have been removed. Partial deletion needs explicit result semantics.

### Medium priority

4. **Collector dry-run still writes a report**
   - `--dry-run` changes the report mode label but the command still creates the reports directory and writes `incoming_scan_report.json`.
   - This is not a no-write dry run.

5. **Collector-to-governance handoff is missing**
   - The collector identifies candidate files but does not register them, assign Data IDs, classify them through governance, or create approval records.

6. **Deduplication and validation are limited**
   - Hash deduplication is local to one file scan; repeated content across files or runs is not reconciled.
   - Schema matching and non-empty checks are insufficient for semantic data quality.

7. **Low-level governance mutation helpers are inconsistently scoped**
   - `set_classification`, `update_location`, and `record_revision` do not enforce owner/workspace authorization internally.
   - Some API routes add owner/workspace checks, but direct callers can bypass those route-level checks unless the helper contract is strengthened.

8. **Backup, restore, and retention lifecycle are not established**
   - Version metadata is present, but inspected governance/RAG paths do not demonstrate coordinated backup/restore of source files, SQLite governance state, and vector indexes.
   - No expiry, retention-policy evaluation, or approved purge workflow was found in the inspected paths.

## Recommended implementation order

1. Fix and test the URL-ingest audit call; add an integration test proving ingestion succeeds and the scoped audit event is recorded.
2. Define owner semantics for read/write/execute/delete, then harden `authorize_data_action` and direct mutation helpers with tests.
3. Make collector dry-run genuinely read-only and add collector tests.
4. Add a governed collector handoff: validate → classify → register Data ID → pending approval → audit.
5. Define deletion states and explicit approval; distinguish index-only removal from source deletion and governance-record retirement. Make partial index-delete failures visible.
6. Design backup/restore and retention policies before implementing purge or irreversible deletion.
7. Add cross-file deduplication and stronger semantic validation.

## Scope and limitations

This audit inspected the collector, identity store, governance package exports, RAG upload/URL-ingest/reconciliation/deletion paths, Deep Learning label-review/approval/start paths, and the governance identity tests. Search results did not provide a complete repository-wide inventory for backup/retention functions. Therefore, “not found” means not established in the inspected paths, not proof that no implementation exists anywhere in the repository.

No source code, tests, database files, or user data were modified by this audit.
