# EVA Stage 1.3 — Data Lifecycle Management (DLM) Audit

**Branch:** `feat/eva-dlm-audit`  
**Base:** `main`  
**Audit type:** Source inspection plus targeted regression tests  
**Latest verified test result:** 25 passed (collector, identity governance, and RAG URL-ingest audit)

## Executive summary

The repository has meaningful governance foundations: stable Data IDs, SHA-256 integrity metadata, version records, explicit training approval, owner/workspace checks in key API flows, RAG reconciliation, and an append-only audit trail.

Two previously identified high-priority defects have now been fixed and regression-tested:
- RAG URL ingestion now supplies the required owner/workspace scope to its governance audit event.
- Owner status no longer bypasses the ACL for execute/delete; default owner permissions remain read/write, while execute/delete require explicit ACL grants.

DLM is not yet a complete end-to-end lifecycle. Remaining major gaps include the incoming collector's lack of governance registration, its dry-run still writing a report, incomplete cross-file validation/deduplication, inconsistent authorization/audit behavior in lower-level governance and RAG deletion paths, and the lack of a demonstrated retention/backup/restore lifecycle.

## Ten-area status

| Area | Status | Evidence / gap |
|---|---|---|
| 1. Data collection | Partial | `eva_dataset_agent/src/collector.py` scans only `workspace/incoming`; it creates a report but does not register imported files with Data Governance. RAG upload and URL ingestion do register governed records. |
| 2. Data classification | Partial | Governance supports public/internal/confidential/restricted and records classification changes. The low-level `set_classification` function does not itself check actor authorization. |
| 3. Validation and deduplication | Partial | Collector checks basic schemas and row hashes, but deduplication is only within a single file scan. Semantic validation is shallow; no cross-file/global deduplication flow was found in the inspected collector. |
| 4. Local storage | Partial | Governance metadata is stored in SQLite; RAG sources are retained under a local persistent document directory. A complete governed storage policy covering quotas, storage tiers, and lifecycle transitions was not found in inspected paths. |
| 5. Approval management | Partial | Imports begin with training approval pending. The Deep Learning API verifies owner/workspace, label review, source version, and SHA-256 before dispatch. Lower-level approval helpers rely on callers for authorization. |
| 6. RAG and memory integration | Partial | RAG upload and URL ingestion register Data IDs and classification; retry reuses the Data ID; reconciliation compares governance, files, and index. URL-ingest audit scope mismatch is fixed in `c43147b`; regression test `tests/test_rag_url_ingest_audit.py` passed. |
| 7. Training dataset preparation | Partial | Label review and explicit approval exist; current worker API accepts reviewed tabular classification/regression datasets. A general approved-dataset promotion pipeline across all supported data types was not established by this inspection. |
| 8. Versioning and backup | Partial | Content revisions and version history are recorded. A complete backup/restore process for governed source files, SQLite metadata, and RAG indexes was not found in inspected paths. |
| 9. Retention and deletion | Incomplete | Orphan RAG chunk cleanup requires explicit approval and records a reconciliation event. The ordinary RAG document-delete endpoint removes index chunks only, has no explicit approval/audit step, and does not delete the governed source file or record. No retention/expiry/purge workflow was found in inspected paths. |
| 10. Audit and source tracking | Partial | Governance and reconciliation audit tables exist, with idempotency support. URL-ingest audit scope mismatch is fixed; audit coverage remains inconsistent across other operations. |

## Findings requiring attention

### Fixed and regression-tested

1. **Owner authorization bypass for execute/delete capabilities — FIXED**
   - `authorize_data_action` previously returned `True` for owners regardless of the action ACL.
   - Commit `dd71f8d` removed that unconditional bypass. All actions now consult their ACL list.
   - Default import ACL grants the owner read/write; execute/delete require explicit ACL entries.
   - Regression tests were added in `tests/test_data_governance_identity.py`.
   - Verification: `23 passed` across `tests/test_data_governance_identity.py` and `tests/test_rag_url_ingest_audit.py`.
   - Important boundary: ACL authorization is only an access-control gate; it does not itself implement a separate one-use execution/deletion approval token.

2. **RAG URL-ingest audit call scope mismatch — FIXED**
   - The URL-ingest route now supplies `owner_id`, `workspace_id`, and authenticated `actor_id` to `record_governance_event`.
   - AST regression test verifies the required scope arguments.
   - Verification: included in the 23 passing targeted tests.

### High priority — still open

3. **Ordinary RAG deletion is not a governed lifecycle operation**
   - `DELETE /document/{doc_id}` authenticates the user but does not request explicit approval or write a governance/reconciliation audit event.
   - It removes index chunks, not the governed source file or governance record.
   - `delete_indexed_document` catches vector-store deletion exceptions and can still return `ok: true`; vectorless chunks may already have been removed. Partial deletion needs explicit result semantics.

### Medium priority — still open

4. **Collector dry-run — FIXED**
   - `--dry-run` now skips report-directory creation and report-file writes; it only scans and prints results.
   - Regression test `test_dry_run_does_not_create_report_directory_or_file` verifies no report directory or file is created. Normal scan report writing is also tested.
   - Verification: included in the latest 25 passing targeted tests.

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

1. Add a governed collector handoff: validate → classify → register Data ID → pending approval → audit.
2. Harden direct governance mutation helpers with explicit owner/workspace authorization contracts and tests.
3. Define deletion states and explicit approval; distinguish index-only removal from source deletion and governance-record retirement. Make partial index-delete failures visible.
4. Design backup/restore and retention policies before implementing purge or irreversible deletion.
5. Add cross-file deduplication and stronger semantic validation.

## Scope and limitations

This audit inspected the collector, identity store, governance package exports, RAG upload/URL-ingest/reconciliation/deletion paths, Deep Learning label-review/approval/start paths, and the governance identity tests. Search results did not provide a complete repository-wide inventory for backup/retention functions. Therefore, “not found” means not established in the inspected paths, not proof that no implementation exists anywhere in the repository.

The latest 25-pass result covers only `tests/test_eva_dataset_collector.py`, `tests/test_data_governance_identity.py`, and `tests/test_rag_url_ingest_audit.py`; it is not a full repository suite.
