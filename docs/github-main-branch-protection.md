# GitHub repository protection and deployment approval

This repository intentionally keeps Hugging Face deployment out of automatic `main` pushes. The workflow is manual-only and requires `confirm_deploy=yes`.

## 1. Protect `main`

A repository administrator must configure this in GitHub because branch-protection/ruleset administration is not available through the connected repository actions used for this change.

1. Open **Settings → Rules → Rulesets** (or **Branches → Branch protection rules**).
2. Create an active ruleset targeting the `main` branch.
3. Require a pull request before merging.
4. Require status checks to pass before merging. Select the checks actually reported by the current workflows:
   - `EVA Topology Optimization and Engineering Tests / engineering-verification`
   - `EVA Topology Optimization and Engineering Tests / freecad-runtime-verification`
   - `EVA FreeCAD Runtime Verification / engineering-unit-verification`
   - `EVA FreeCAD Runtime Verification / freecad-real-runtime-verification`
   - `EVA Deep Learning Tests / deep-learning-unit-tests`
   - `EVA Deep Learning Tests / agent-delete-tool-tests`
   - `EVA Deep Learning Tests / windows-secure-filesystem-tests`
   - `EVA Deep Learning Tests / engineering-foundation-tests`
5. Require branches to be up to date before merging.
6. Block force pushes and branch deletion.
7. Do not require the Hugging Face deployment workflow as a merge check; it is an optional manual deployment.

GitHub may expose check names differently in the ruleset selector. Select the exact checks produced by the latest successful pull-request runs. Avoid requiring checks that are not emitted for a given PR path filter, or PRs can remain blocked indefinitely.

## 2. Require a human approval for cloud deployment

1. Open **Settings → Environments**.
2. Create an environment named exactly `huggingface-production`.
3. Add the intended reviewer(s) under **Required reviewers** and enable **Prevent self-review** if available.
4. Restrict deployment branches to `main` (or the approved release branch).
5. Keep the `HF_TOKEN` secret scoped to the repository or, preferably, to this environment if supported by the repository configuration.

The deployment workflow only runs from `workflow_dispatch` when `confirm_deploy=yes`; the environment gate then provides a separate reviewer approval. Without the environment's required-reviewer configuration, the workflow's manual confirmation is the only gate.

## 3. Action pinning

The test and deployment workflows pin GitHub-maintained actions to immutable commit SHAs. Update those SHAs only through a reviewed dependency-maintenance change, after verifying the upstream release and full commit hash.
