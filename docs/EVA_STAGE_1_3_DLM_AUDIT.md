# EVA Stage 1.3 — Data Lifecycle Management (DLM) Audit

**Branch:** `feat/eva-dlm-audit`  
**Base:** `main`  
**Audit type:** Source inspection plus targeted regression tests  
**Latest user-reported targeted test results:** 56 passed in 1.72s across `tests/test_chroma_persistent_backup.py`, `tests/test_governed_source_backup.py`, `tests/test_governance_backup.py`, and `tests/test_data_governance_identity.py`.

## Executive summary

The repository has meaningful governance foundations: stable Data IDs, SHA-256 integrity metadata, version records, explicit training approval, owner/workspace checks in key API flows, RAG reconciliation, and an append-only audit trail.

Two previously identified high-priority defects have now been fixed and regression-tested:
- RAG URL ingestion now supplies the required owner/workspace scope to its governance audit event.
- Owner status no longer bypasses the ACL for execute/delete; default owner permissions remain read/write, while execute/delete require explicit ACL grants.

DLM is not yet a complete end-to-end lifecycle. The collector now has an explicit, identity-scoped governance registration mode with pending training approval. Database-enforced source-path idempotency has been added; targeted local verification is pending. Remaining major gaps include incomplete cross-file validation/deduplication, inconsistent authorization/audit behavior in lower-level governance mutation helpers, and the lack of a coordinated, locally verified backup/restore lifecycle.

## Ten-area status

| Area | Status | Evidence / gap |
|---|---|---|
| 1. Data collection | Partial — handoff implemented, verification pending | `eva_dataset_agent/src/collector.py` scans only `workspace/incoming`. Default scan remains non-registering; `--register-governed` explicitly requires owner/workspace/actor IDs and optionally accepts classification. Eligible candidates are registered through `register_import`, receive independent Data IDs and `pending` training approval, and produce governance audit events. Same-path registration is enforced by a SQLite unique index scoped to owner/workspace/canonical path, so concurrent collector processes converge on one Data ID. Repeated registration with unchanged bytes reuses the record; changed bytes are rejected for the governed revision workflow. Symlink/non-regular files are rejected. Concurrency and scope regression tests are in `tests/test_data_governance_identity.py`; local execution is pending. |
| 2. Data classification | Partial | Governance supports public/internal/confidential/restricted and records classification changes. The low-level `set_classification` function does not itself check actor authorization. |
| 3. Validation and deduplication | Partial | Collector checks basic schemas and row hashes. The read-only quality analyzer now distinguishes same-file repeats from cross-file duplicate occurrences and records source-file provenance by SHA-256, including unique cross-file groups. This is analysis only, not automatic merge/deletion or persistent governance relationship creation. Semantic validation remains shallow. |
| 4. Local storage | Partial | Governance metadata is stored in SQLite; RAG sources are retained under a local persistent document directory. A complete governed storage policy covering quotas, storage tiers, and lifecycle transitions was not found in inspected paths. |
| 5. Approval management | Partial | Imports begin with training approval pending. The Deep Learning API verifies owner/workspace, label review, source version, and SHA-256 before dispatch. Lower-level approval helpers rely on callers for authorization. |
| 6. RAG and memory integration | Partial | RAG upload and URL ingestion register Data IDs and classification; retry reuses the Data ID; reconciliation compares governance, files, and index. URL-ingest audit scope mismatch is fixed in `c43147b`; regression test `tests/test_rag_url_ingest_audit.py` passed. |
| 7. Training dataset preparation | Partial | Label review and explicit approval exist; current worker API accepts reviewed tabular classification/regression datasets. A general approved-dataset promotion pipeline across all supported data types was not established by this inspection. |
| 8. Versioning and backup | Partial — SQLite, governed single-file source, and Chroma-only snapshots implemented; no coordinated recovery point | Governance SQLite backup and one-file-per-call governed source backup are implemented. Chroma persistent snapshots now use an exclusive cross-process maintenance lock shared with the EVA ML Service `.add()` writer path, record collection/version metadata, hash every file, and publish only after verification. User-reported targeted verification: 56 passed in 1.72s across Chroma snapshot, governed source backup, Governance SQLite backup, and Data Governance identity tests. These remain separate artifacts: no single manifest coordinates Governance SQLite, all source files, and Chroma. Isolated restore-to-staging helpers now exist for each artifact type; they do not coordinate recovery, register restored sources, or cut over to live paths. Vectorless in-memory chunks are not durable and are not included. Retention, purge, and Governance retirement remain disabled. |
| 9. Retention and deletion | Incomplete | Orphan RAG chunk cleanup requires explicit approval and records a reconciliation event. The legacy unapproved RAG DELETE endpoint is now disabled (HTTP 410). A new governed Data ID endpoint supports explicitly approved index-only deletion and records request/completion audit events. Source deletion and governance retirement are deliberately rejected until their separate lifecycle policies are implemented. No retention/expiry/purge workflow is enabled. The new design explicitly keeps purge disabled until end-to-end backup/restore and a separate irreversible-delete approval contract are verified. |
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

3. **RAG deletion governance — INDEX-ONLY PATH IMPLEMENTED; SOURCE/RETIREMENT OPEN**
   - The legacy `DELETE /document/{doc_id}` route now returns HTTP 410 and cannot perform an unapproved deletion.
   - `POST /documents/{data_id}/delete` requires an authenticated owner/workspace match, an explicit `approved: true`, and `action: index_only`.
   - The route writes request and completion governance audit events and returns explicit flags that the source file and governance record were not deleted/retired.
   - The index deletion helper targets one exact Data ID and workspace; persistent vector deletion happens before vectorless-memory removal so a Chroma failure does not silently clear vectorless chunks.
   - `source_delete` and `governance_retire` are currently rejected (HTTP 409). They must not be enabled until backup/restore, retention, irreversible-delete approval, and source-path safety policies are designed.
   - New AST regression tests are in `tests/test_rag_document_deletion_governance.py`; local execution is pending.

### Medium priority — still open

4. **Collector dry-run — FIXED**
   - `--dry-run` now skips report-directory creation and report-file writes; it only scans and prints results.
   - Regression test `test_dry_run_does_not_create_report_directory_or_file` verifies no report directory or file is created. Normal scan report writing is also tested.
   - Verification: included in the latest 25 passing targeted tests.

5. **Collector-to-governance handoff — IMPLEMENTED; LOCAL VERIFICATION PENDING**
   - Default scan remains scan-only and does not initialize the Governance database. `--dry-run` remains read-only and is rejected when combined with `--register-governed`.
   - Explicit registration requires non-empty `--owner-id`, `--workspace-id`, and `--actor-id`; classification is restricted to `public`, `internal`, `confidential`, or `restricted` and defaults to `internal`.
   - Only candidate/document-candidate files under the incoming root are registered. Symlinks and non-regular files are rejected. The Governance `register_import` API verifies file bytes, assigns a Data ID, stores version 1, defaults training approval to `pending`, and writes `import_registered`.
   - The Governance identity store now persists a canonical source-path key and enforces a partial unique index on `(owner_id, workspace_id, source_path_key)`. Legacy records are backfilled deterministically; if legacy duplicates already exist, the earliest record becomes the idempotency target. Concurrent same-path registrations with identical bytes return the same Data ID; changed bytes fail and require the governed revision workflow. The collector no longer relies on a pre-read/list-then-insert check.
   - CLI example: `python eva_dataset_agent/src/collector.py --register-governed --owner-id OWNER --workspace-id WORKSPACE --actor-id ACTOR --classification internal`.
   - Regression coverage includes scan-only DB isolation, required identity, registration metadata/audit, sequential duplicate detection, symlink rejection, dry-run conflict, concurrent same-path registration, changed-content rejection, and owner/workspace isolation. Local test execution of the latest changes is pending.

6. **Cross-file duplicate analysis — IMPLEMENTED; LOCAL VERIFICATION PENDING**
   - `quality_analyzer.py` maps each SHA-256 digest to its source-file set. Repeated rows within one file increment only `duplicate_records`; occurrences found in another file increment `cross_file_duplicates`.
   - Per-file results retain the other source files and overlapping occurrence counts. The report also emits unique cross-file duplicate hash groups with all source-file paths.
   - This remains non-destructive analysis: it does not merge/delete files, change Data IDs, or write duplicate relationships into Governance. Semantic validation remains shallow.

7. **Low-level governance mutation authorization — IMPLEMENTED; LOCAL VERIFICATION PENDING**
   - Added a shared internal guard that requires an exact Data ID, owner ID, workspace ID, and actor ID scope, then checks the actor's explicit `write` ACL before mutation.
   - `set_classification`, `update_location`, and `record_revision` now require owner/workspace scope and enforce that guard inside the identity store; callers cannot rely solely on route-level authorization.
   - Regression tests cover allowed owner writes, unauthorized actors, wrong owner/workspace scope, and no-mutation guarantees after denial.
   - The API signatures changed: callers must now pass `owner_id` and `workspace_id`. All discovered direct test callers were updated; repository-wide caller verification and local tests remain pending.

8. **Backup, restore, and retention — SQLITE + SINGLE-FILE SOURCE BACKUP IMPLEMENTED; LOCAL VERIFICATION PENDING**
   - `src/data_governance/backup.py` creates an explicitly approved SQLite online-backup snapshot plus a no-overwrite JSON manifest. The verifier checks manifest schema/completion/approval, artifact identity/size/SHA-256, and SQLite integrity; a separately retained manifest digest detects manifest changes.
   - `src/data_governance/source_backup.py` adds one-file-per-call governed source snapshots. It requires explicit approval, exact Data ID/owner/workspace scope, and explicit actor read ACL; validates current version metadata; rejects symlink/non-regular sources; checks source bytes against the governed SHA-256/size during copy; and publishes into a new private destination directory without overwriting.
   - Source backup manifests record Data ID, owner/workspace, classification, version, actor/approval, relative artifact path, size, and SHA-256. The source-backup verifier checks manifest format, path traversal/containment, symlinks, size, and artifact hash, with optional separately retained manifest SHA-256.
   - New tests are in `tests/test_governed_source_backup.py`; local execution is pending. No live user source file has been copied.
   - These are separate SQLite, single-source-file, and Chroma-only artifacts, not a coordinated full snapshot. Chroma snapshots and the EVA ML Service writer quiescence lock are implemented in `eva-ml-service/chroma_backup.py` and `eva-ml-service/chroma_maintenance.py`; the service's Chroma `.add()` mutation now takes the shared lock. The backup records collection name/count and installed Chroma version, hashes every copied file, and publishes only after verification. The verifier rejects incomplete/tampered snapshots, symlinks, unsafe paths, and unlisted files. Lock directories coordinate EVA ML Service processes sharing a local filesystem; stale locks fail closed and are never auto-reclaimed. Direct external writers are outside this lock and must be stopped separately. Regression tests are in `tests/test_chroma_persistent_backup.py`; the user reports 56 passed in 1.72s across the four targeted test files listed above. Durable vectorless memory, coordinated full recovery, signed manifests, retention, source purge, and Governance retirement remain unimplemented/disabled. Isolated restore-to-staging primitives are implemented for Governance SQLite, one governed source file, and Chroma; regression tests are added and awaiting local execution.

## Recommended implementation order

1. Run the latest collector/governance tests and the new cross-file analyzer regression tests locally; then strengthen semantic validation.
2. Run local verification for the new scoped governance mutation contracts; then inventory and update any external callers affected by the required owner/workspace arguments.
3. Complete source deletion and governance retirement only after backup/restore, retention, and irreversible-delete approval policies are implemented.
4. Targeted local tests for Governance SQLite, governed source-file, Chroma snapshots, and Data Governance identity have passed (56 passed in 1.72s, user-reported). Next design restore-to-staging and a coordinated full-recovery manifest; keep retention and purge disabled until end-to-end recovery is proven.
5. Add cross-file deduplication and stronger semantic validation.

## Scope and limitations

This audit inspected the collector, identity store, governance package exports, RAG upload/URL-ingest/reconciliation/deletion paths, Deep Learning label-review/approval/start paths, and the governance identity tests. Search results did not provide a complete repository-wide inventory for backup/retention functions. Therefore, “not found” means not established in the inspected paths, not proof that no implementation exists anywhere in the repository.

The earlier user-reported 33-pass result covers `tests/test_rag_document_deletion_governance.py`, `tests/test_eva_dataset_collector.py`, `tests/test_data_governance_identity.py`, and `tests/test_rag_url_ingest_audit.py`, before the concurrent source-path idempotency changes. The latest identity/concurrency tests and complete affected test set still require local execution; this is not a full repository suite.


## Coordinated staging recovery — IMPLEMENTED; LOCAL VERIFICATION PENDING

- Added `src/data_governance/coordinated_restore.py`, exported as `restore_coordinated_recovery_to_staging`.
- The orchestration boundary requires a nonblank actor and explicit approval. It verifies the coordinated manifest (including every referenced component) before creating staging output.
- Governance SQLite, all governed source backups, and Chroma are restored through their existing component-level staging helpers beneath one isolated recovery root. An aggregate `recovery_report.json` records component reports and explicitly confirms no live cutover, no live data modification, and no Governance re-registration.
- The aggregate root is published only after all components succeed; existing destinations are never overwritten. Ordinary failures clean unpublished staging output; an interrupted publication is detectable through `.restore_incomplete`.
- Regression tests: `tests/test_dlm_coordinated_restore.py`. The previously reported 69 passing tests predate this orchestration change; the new tests and full affected DLM test set still require local execution. Retention, purge, source deletion, Governance retirement, and live cutover remain disabled.
