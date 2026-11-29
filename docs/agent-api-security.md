# EVA Agent API Authentication and Approval Audit

The Agent Service accepts the `X-Agent-Key` header. For distinct approval identities, configure `AGENT_API_KEYS_JSON` as a JSON object mapping stable actor IDs to individual secret API keys.

## Per-actor keys (recommended)

PowerShell example (use newly generated, unique secrets; do not commit them):

```powershell
$env:AGENT_API_KEYS_JSON = '{"mechanical_design_operator":"REPLACE_WITH_SECRET_1","engineering_reviewer":"REPLACE_WITH_SECRET_2"}'
```

Each actor ID is recorded in the immutable approval audit when that principal approves or rejects a pending action. Keep actor IDs stable and non-personal where possible; rotate or revoke a principal by changing the local environment configuration and restarting the service.

The JSON value must be an object. Actor IDs must be non-empty strings of at most 128 characters, and each key must be a non-empty string. Invalid configuration prevents the service from starting.

## Legacy shared key

Existing deployments can continue using:

```powershell
$env:AGENT_API_KEY = "REPLACE_WITH_EXISTING_SECRET"
```

When only the legacy key is configured, approval events are attributed to `legacy_shared_agent_api_key`. This identifies the shared credential, not an individual human.

If both settings are configured, per-actor keys are checked first; the legacy key remains available for migration. Do not reuse one secret across multiple actor IDs.

## Client request

Send the selected principal's secret in the `X-Agent-Key` header. Never put API keys in URLs, source control, logs, or task text.

The approval audit endpoint is read-only and uses the same authentication:

`GET /agent/approval-audit/{job_id}`

It returns durable decision metadata (event ID, job ID, decision, actor ID, and timestamp), not prompts or tool payloads.

## Delete backup and concurrent-writer guarantees

EVA's approval-gated Delete flow verifies a backup and checks the source file's SHA-256 immediately before removing the directory entry. The secure backend also checks the opened file identity and rejects a replacement or a digest mismatch.

The concurrency guarantee is platform-specific:

- **Windows:** when a digest is supplied, the native file handle is opened without `FILE_SHARE_WRITE`. A competing writer cannot obtain a new write-capable handle while verification and handle-based deletion are in progress. Existing incompatible handles can cause the open to fail; in that case deletion is refused.
- **POSIX:** the backend hashes through one opened file descriptor and checks the file identity again before unlinking. POSIX does not provide a portable mandatory share-deny-write mode through these APIs. A process that already has write access to the same inode may still modify its contents after the digest check and before unlink. The identity check prevents path replacement, but it does not make content verification plus unlink atomic against such a writer.

For POSIX deployments, keep the workspace and backup roots private (owner-only directory permissions), ensure EVA is the only authorized writer for files subject to Delete, and stop or coordinate external writers before approving deletion. Treat untrusted same-user processes or pre-existing writable descriptors as outside the POSIX Delete race-protection guarantee. If that threat cannot be excluded, do not enable approval-gated Delete for that workspace; retain the backup and use a separately coordinated removal workflow instead.

A successful digest check is evidence that the opened file matched the verified backup at check time; it is not a claim of atomic content-and-unlink semantics on POSIX.
