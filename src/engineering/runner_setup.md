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
