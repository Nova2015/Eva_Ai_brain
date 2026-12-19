# EVA Stage 1.3 — Backup, Restore and Retention Design

**Status:** Governance SQLite, governed single-source, and Chroma-only snapshot primitives are implemented, with isolated restore-to-staging and a coordinated verification manifest. The manifest references independently verified components; it is not an atomic global snapshot. Live cutover remains disabled.

## 1. Storage inventory

| Store | Current location / behavior | Durability |
|---|---|---|
| Governance metadata | SQLite at `EVA_DATA_GOVERNANCE_DB`, default `data/eva_data_governance.db` | Persistent |
| RAG vector index | Active EVA ML Service: Chroma `PersistentClient` at `eva-ml-service/data/chroma_db`; `EVA_CHROMA_DIR` overrides the path and `EVA_LOCAL_ONLY=1` selects `data/chroma_local` unless overridden. Collection uses `CHROMA_COLLECTION` (default `eva_knowledge`, or `eva_knowledge_local` in local-only mode). `src/rag` contains a separate legacy implementation/store. | Persistent |
| RAG vectorless chunks | Process-global `_vectorless_chunks` list | In-memory only; lost on process exit |
| Governed source files | Paths recorded in Governance `data_items.file_path` and version history | External to the metadata DB; not copied by DB backup |

A database-only copy is not a complete EVA recovery point. The source files and Chroma index must be captured in the same maintenance window and described by one manifest. Vectorless chunks are not recoverable after process termination with the current implementation.

## 2. Safety invariants

1. Backup is local-first. No cloud upload, remote storage, or external transfer is part of this workflow.
2. Backup never mutates or deletes source files, Governance records, or RAG index entries.
3. Backup destination must be outside the source roots and must not be a symlink or resolve inside a protected source root.
4. Create a new immutable backup directory; never overwrite an existing backup.
5. A backup is marked `complete` only after every required artifact is captured, hashed, and verified.
6. SQLite must be captured with SQLite's online backup API (not by copying a live database file). Run `PRAGMA integrity_check` against the captured database.
7. Chroma must be quiesced for a consistent snapshot. The active EVA ML Service `.add()` writer path and snapshot utility share an exclusive cross-process atomic-directory lock. Direct external writers are not covered and must be stopped separately. Stale locks fail closed and are never automatically reclaimed. Do not assume an uncoordinated live recursive copy is consistent.
8. Source files are copied only after validating their recorded SHA-256 and size. Re-hash the copied files and compare before marking the backup complete.
9. The manifest records schema/version metadata, timestamps, configured collection name, artifact paths, byte sizes, SHA-256 hashes, Data IDs, owner/workspace scope, and backup tool version. Do not put file contents or secrets in the manifest.
10. Restore is a separate explicit operation. It must never overwrite live paths by default. Restore into a new staging root, verify every artifact and database integrity, then require a separately approved cutover.
11. Restore must reject path traversal, symlink escapes, manifest tampering, missing artifacts, hash mismatches, unsupported schema versions, and incomplete backups.
12. Retention/purge is out of scope until backup and restore have been tested end-to-end and a separate irreversible-delete approval contract exists.

## 3. Backup workflow

1. Require authenticated actor, owner/workspace scope, explicit backup approval, and a local destination.
2. Acquire an exclusive maintenance lock; stop/deny RAG and Governance writers for the snapshot interval.
3. Read scoped Governance records and version metadata.
4. Create the SQLite snapshot using the online backup API; verify the snapshot with `integrity_check`.
5. Copy each in-scope source file to a backup-owned source tree; reject missing, non-regular, or symlinked sources; verify source and copied SHA-256/size.
6. Copy the Chroma persistence directory while writers remain quiesced. Record collection name and Chroma version. If Chroma is unavailable or the directory is missing, fail closed unless a future explicitly documented backup profile says otherwise.
7. Generate a canonical manifest and hash it. Write a completion marker only after all checks pass.
8. Release the maintenance lock. Preserve incomplete snapshots for diagnosis or quarantine; never present them as restorable.

## 4. Restore workflow

1. Require explicit restore approval and a backup ID/path.
2. Validate manifest format/version and completion marker; verify manifest hash and every artifact hash before extraction.
3. Reject absolute paths, traversal components, symlinks, duplicate destinations, and paths outside the new staging root.
4. Restore SQLite into staging and run `PRAGMA integrity_check`; verify Data IDs, versions, and referenced source hashes.
5. Restore Chroma into a separate staging directory and verify it can be opened and the configured collection can be read.
6. Produce a restore validation report with missing/unmatched Data IDs, source files, and indexed Data IDs. Do not auto-delete or silently repair mismatches.
7. Cut over only after a separate explicit approval and a fresh backup of the current live state. The initial implementation must not automatically replace live directories.

## 5. Vectorless RAG limitation

The current `_vectorless_chunks` structure is process memory only. A consistent backup cannot preserve it after process shutdown. Before claiming complete RAG recovery, either:
- persist vectorless chunks in a durable local store with owner/workspace/Data ID metadata and backup support; or
- explicitly mark vectorless memory as non-recoverable in each backup manifest and recovery report.

The preferred long-term direction is a durable local store, with scoped access and audit semantics matching Chroma and Governance.

## 6. Retention and deletion gate

No automatic expiry, purge, source deletion, or Governance retirement is enabled by this design. Those features remain blocked until:
- backup/restore passes end-to-end recovery tests;
- retention periods and legal/operational holds are defined;
- deletion approval is scoped to exact Data IDs and source hashes;
- restore points are verified before irreversible deletion;
- deletion and recovery actions are audited.

## 7. Implementation sequence

1. Add a read-only storage inventory and backup manifest schema.
2. Implement SQLite online backup and integrity verification.
3. Implement governed source-file snapshot and hash verification.
4. Add a maintenance/quiescence contract for Chroma and snapshot the persistent index. (Implemented for the EVA ML Service Chroma writer path; targeted local verification passed (56 passed in 1.72s across the Chroma snapshot, governed source backup, Governance SQLite backup, and Data Governance identity tests; user-reported).)
5. Add restore-to-staging with strict path validation and artifact verification.
6. Add end-to-end tests using temporary roots and disposable SQLite/Chroma stores.
7. Only after local verification, consider enabling approved backup execution. Retention and purge remain a separate later stage.

## 8. Current implementation status

### Governance SQLite snapshot

Implemented in `src/data_governance/backup.py`:

- `create_governance_database_backup(..., actor_id=..., approved=True)` creates an explicitly approved SQLite online-backup snapshot, verifies it with `PRAGMA integrity_check`, calculates SHA-256, and publishes the database plus a JSON manifest without overwriting either existing file.
- The manifest records format/version, backup ID, UTC creation time, artifact filename/size/SHA-256/integrity result/table and Data Item counts, and approving actor.
- `verify_governance_database_backup(...)` validates manifest format/version/completion/approval metadata, artifact filename, size, SHA-256, and SQLite integrity. An externally retained `expected_manifest_sha256` detects manifest changes.
- The manifest digest is an integrity pin, not a digital signature. The expected digest must be retained separately in a trusted location.

### Governed source-file snapshot

Implemented in `src/data_governance/source_backup.py`:

- `create_governed_source_file_backup(...)` backs up one current Data ID version per invocation. It requires explicit approval, exact owner/workspace scope, and the actor's explicit `read` ACL.
- It verifies the current version-history row against the governed record, rejects missing/non-regular/symlinked source files, opens the source without following a final symlink, and checks the source's SHA-256 and size while copying. It rejects source changes detected during the copy.
- Each backup uses a new private directory and a JSON manifest containing Data ID, owner/workspace, classification, version, actor/approval, artifact relative path, size, and SHA-256. Existing destinations are never overwritten.
- `verify_governed_source_file_backup(...)` validates the manifest, safe relative artifact path, artifact containment, file type, size, and SHA-256. It optionally accepts a separately retained expected manifest digest.
- This is a single-file primitive, not yet a batch snapshot. No live user source file has been copied by this implementation work.

These remain independently captured artifacts. `src/data_governance/recovery_manifest.py` now creates and verifies a coordinated manifest referencing one Governance SQLite backup, one or more governed source-file backups, and one Chroma snapshot. Every referenced component is re-verified and pinned by its component-manifest SHA-256. All components must be within the recovery manifest directory tree; paths are relative, traversal and symlinks are rejected, and duplicate Data IDs/backup IDs are rejected. The manifest requires an actor and explicit approval and never copies or changes the referenced backups. Important consistency boundary: this is a verified component set, not an atomic global snapshot; Governance/source writers are not globally quiesced while Chroma is locked. The manifest does not include process-local vectorless memory. A Chroma-only persistent-directory snapshot primitive is now implemented in `eva-ml-service/chroma_backup.py`. It requires an explicit actor and `approved=True`, takes the same cross-process atomic-directory lock used by the EVA ML Service Chroma writer, records the configured collection name and installed `chromadb` version, hashes every copied file, and publishes only after verification. Incomplete staging directories retain `complete: false` and are never published at the requested destination. The snapshot verifier checks every file, rejects symlinks/path traversal/extra files, and can compare a separately retained manifest SHA-256. The lock is fail-closed: a process crash leaves a stale lock that must be inspected and cleared manually only after all writers are confirmed stopped. This lock covers EVA ML Service writer paths; any external process that writes the same Chroma directory must be stopped separately. The snapshot does not include process-local vectorless memory, Governance SQLite, or governed source files and is not a coordinated EVA recovery point. Isolated restore-to-staging helpers are implemented in `src/data_governance/restore.py` for Governance SQLite and one governed source artifact, and in `eva-ml-service/chroma_backup.py` for Chroma. Each requires explicit actor/approval, verifies the source backup before copying, writes a restore report, and leaves live paths untouched; Chroma staging is opened and its collection count checked. These helpers do not register restored sources, replace live stores, perform cutover, or coordinate the three independent artifacts. Restore tests are in `tests/test_dlm_restore_staging.py` and `tests/test_chroma_persistent_backup.py`; local execution is pending. Cryptographically signed manifests, atomic cross-store capture, automated coordinated staging restore, live cutover, retention, source purge, and Governance retirement remain unimplemented and disabled. The coordinated manifest verifier is implemented; its tests are in `tests/test_dlm_recovery_manifest.py` and require local execution. The latest prior user-reported targeted run passed 56 tests in 1.72s across `tests/test_chroma_persistent_backup.py`, `tests/test_governed_source_backup.py`, `tests/test_governance_backup.py`, and `tests/test_data_governance_identity.py`.


## Coordinated restore-to-staging orchestration

The staging-only coordinator is implemented in `src/data_governance/coordinated_restore.py` and exported as `restore_coordinated_recovery_to_staging`. It requires a nonblank actor and explicit approval, verifies the coordinated manifest and every referenced backup before creating a staging directory, then restores Governance SQLite, every governed source artifact, and Chroma beneath one unique recovery root. Each component uses its existing verified staging restore helper and retains its own restore report; the aggregate `recovery_report.json` records all component reports and explicitly states that live cutover, live Governance/source/Chroma modification, and Governance source registration did not occur.

The coordinator publishes the aggregate root only after all component restores complete. It reserves a previously nonexistent destination and uses an incomplete marker during publication; an ordinary exception removes unpublished/partially published output. A process crash during publication leaves the marker for operator inspection. Existing destinations and backup/staging path overlap are rejected. This is staging only: it does not perform live cutover, register restored sources, or enable retention/purge. The component set remains independently captured rather than an atomic global snapshot. Regression coverage is in `tests/test_dlm_coordinated_restore.py`; local execution is required before considering this stage verified.
