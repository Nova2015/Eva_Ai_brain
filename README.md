# EVA — Engineering & Manufacturing AI Platform

EVA is a local-first AI engineering workspace. Engineering calculations and solver workflows are implemented as explicit, testable services; language models assist with knowledge retrieval and workflow support but do not replace numerical validation or engineering approval.

## Engineering capabilities

### CAD, geometry and meshing
- Governed FreeCAD macro generation and headless execution.
- Geometry validation and STEP export checks.
- Gmsh mesh generation with staged inputs and validated mesh artifacts.
- 2D and 3D HEX8 topology-optimization workflows, including governed mesh export.

### CAE and simulation
- CalculiX linear-static stress analysis and solver execution.
- Modal and linear-buckling analysis workflows.
- Mesh-convergence utilities and beam-theory benchmark checks.
- Gmsh-to-CalculiX mesh/deck preparation and end-to-end solver verification.

### Manufacturing engineering
- CNC cutting calculations, tool-life and cutting-force utilities.
- DFM screening for compression molding, thermoforming, RIM/RTM and CNC machining.
- Manufacturing problem diagnosis.
- Material/process/tool selection support.

## Governance and execution safety

- Engineering artifacts are tracked through governed data records and SHA-256 identity.
- Tool execution requires explicit owner approval bound to the artifact and execution identity.
- Execution approvals are one-use; unused approvals can be revoked.
- External solver execution is staged and isolated; Docker workflows use pinned image digests and restricted runtime settings.
- Tool installation and machine-start permissions are separate. A successful CAD/CAE computation does not authorize machine operation.
- Review, approval and audit records are part of the workflow.

## Local development and tests

Use the repository's documented Python environment and install the project's development/test dependencies before running tests.

Run the full test suite:

```bash
python -m pytest -q
```

Run focused engineering tests:

```bash
python -m pytest -q tests/test_engineering_*.py
```

Real-runtime integration tests may require external tools such as Docker, FreeCAD, Gmsh and CalculiX. Tests that require a dedicated runtime or image may be skipped in a developer environment; inspect skip reasons with:

```bash
python -m pytest -q -rs
```

GitHub Actions workflows provide focused engineering, FreeCAD runtime, topology and deep-learning verification. The real solver workflows build pinned test images and execute dedicated end-to-end scenarios.

## Engineering limitations

- Test success establishes software behavior for the tested cases; it does not certify a part, process or design.
- Stress outputs and allowable-stress checks are screening evidence, not certified design acceptance.
- The current CalculiX stress parser uses averaged nodal von Mises values; this is not equivalent to element integration-point stress.
- Material properties, loads, constraints, mesh quality, contact assumptions and solver settings require engineering review for each real application.
- Manufacturing DFM and material/process recommendations are decision support, not a substitute for process trials, supplier data or qualified engineering sign-off.
- No workflow should start a physical machine without a separate, explicit, site-specific authorization and safety procedure.

## Verification baseline

The Engineering + Manufacturing integration was merged to `main` at commit `c42cee1` and locally verified with **1,356 passed, 110 skipped, 0 failed**. The corresponding milestone tag is `eva-engineering-manufacturing-main-2026-12-19`.

This baseline is a historical verification record. Re-run the tests on the current commit before relying on later changes.
