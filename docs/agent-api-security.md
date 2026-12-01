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

## Capability permissions and explicit action approval

Configure `EVA_AGENT_PERMISSIONS_JSON` as a JSON object mapping the authenticated actor IDs from `AGENT_API_KEYS_JSON` (or the legacy shared-key principal) to explicit capability lists. An actor omitted from this object receives **no capabilities**. An empty list also grants nothing.

Example (use actor IDs that match the API-key configuration; do not put secrets in this setting):

```powershell
$env:EVA_AGENT_PERMISSIONS_JSON = '{"mechanical_design_operator":["read","write"],"engineering_reviewer":["read"],"automation_admin":["read","write","execute","delete"]}'
```

The supported capabilities are:

- `read`: inspect files with the file editor.
- `write`: create or modify files with the file editor, and restore a verified backup.
- `execute`: execute commands.
- `delete`: use the dedicated verified Delete tool.

The unrestricted Terminal tool is classified as requiring all four capabilities because a shell command can read, modify, execute, or delete data. Unknown tools and unrecognized file-editor actions also require all four capabilities (fail closed). The dedicated Delete tool requires `delete`; the dedicated Restore tool requires `write`.

Permission grants are checked before an action batch is presented for approval. If any pending action lacks a required capability, EVA rejects the pending batch and records a capability-only permission-denial event. It does not ask the user to approve an action the actor is not authorized to perform.

## Approval lifecycle

EVA applies OpenHands' `AlwaysConfirm` policy to the agent conversation. A permission grant is not approval: **each pending tool-action batch still requires an explicit decision** from the authenticated owner of that job.

1. Read `GET /agent/status/{job_id}` and inspect the pending action summaries and required/missing capabilities.
2. Approve or reject using `POST /agent/approve/{job_id}?ok=true` or `POST /agent/approve/{job_id}?ok=false`, with the same owner's `X-Agent-Key` header.
3. EVA persists the decision and immutable approval-audit event before releasing the waiting worker. If durable audit storage is unavailable, the worker is not released.
4. Rejection or the 600-second approval timeout rejects the pending action batch. A different actor cannot approve the job.

The approval audit is available to the authenticated job owner at `GET /agent/approval-audit/{job_id}`. Permission-denial events are available at `GET /agent/permission-denials/{job_id}`. Both endpoints expose audit metadata rather than prompts, command text, or file contents.

Treat permission configuration as part of the local security boundary: keep it outside source control, grant the smallest capability set needed, and restart the service after changing environment settings so the process reloads the configuration.

