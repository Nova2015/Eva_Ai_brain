# Engineering local runner completion

The HTTP completion endpoint is intentionally disabled unless both a user session
and the local runner secret are supplied.

Configure these values in the server environment (never commit the secret):

```dotenv
EVA_ENGINEERING_RUNNER_TOKEN=<high-entropy-secret>
EVA_ENGINEERING_ARTIFACT_ROOT=D:/EVA/EngineeringArtifacts
```

Generate a secret locally with:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Create the configured artifact root before starting the API:

```powershell
New-Item -ItemType Directory -Force 'D:/EVA/EngineeringArtifacts'
```

For each running job, the trusted local runner must create this directory:

```text
<EVA_ENGINEERING_ARTIFACT_ROOT>/<EVA-JOB-ID>/
```

The completion manifest must list each output file at the top level of that job
directory, using its basename and lowercase SHA-256 digest:

```json
{
  "artifacts": [
    {
      "name": "mesh.msh",
      "sha256": "<64 lowercase hexadecimal characters>"
    }
  ],
  "results": {
    "mesh_format": "msh2"
  }
}
```

The runner calls `POST /engineering/jobs/{job_id}/complete?workspace_id=...`
with the authenticated user session and the `X-EVA-Runner-Token` header.
The API resolves the job directory from server configuration; clients cannot
supply a filesystem path. Each listed file must exist as a regular non-symlink
file and its SHA-256 must match before the job can become `succeeded`.

This endpoint records completion only. It does not start CAD, Gmsh, CalculiX,
Blender, or CNC tools. Tool execution remains subject to the separate execution
policy and explicit approval gates.

## Gmsh API execution sequence

The API exposes three separate authenticated operations. All requests must use the
owner's session; no request accepts a host filesystem path.

1. Prepare a governed script with `POST /engineering/mesh/gmsh/script`.
2. Stage the governed script and STEP Data IDs with
   `POST /engineering/mesh/gmsh/stage`. The server persists the staged manifest
   under the configured sandbox root and returns its opaque job ID.
3. Obtain the exact local immutable Docker image identity (RepoDigest or image ID).
   Submit `POST /engineering/mesh/gmsh/approve` with the staged job ID, script and
   source Data IDs, workspace, image identity, and `approved: true`. This creates
   a one-use approval bound to the staged input hashes and image identity; it does
   not execute Gmsh.
4. Submit `POST /engineering/mesh/gmsh/execute` with those same identifiers,
   the returned approval ID, image identity, and an optional timeout (1–7200
   seconds). The server reloads the persisted manifest by job ID and rechecks
   owner/workspace scope before calling the Docker sandbox runner.

The Docker executable must already be registered, validated, and enabled, and
the exact immutable image must already exist locally. The runner never pulls an
image. Gmsh runs with network disabled and resource limits from the execution
policy. A successful response includes the validated mesh metadata and SHA-256.
This API does not start a CNC machine or grant engineering sign-off.
