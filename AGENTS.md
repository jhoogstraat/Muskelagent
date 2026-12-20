# Agent Guidelines

## Local Verification & Merging
- Verify changes locally before merging:
  - `uv run ty check kitchen`
  - `uv run pytest -q`
- Once local checks pass and a PR is ready to merge, **directly squash-merge it into `main`** without waiting for GitHub Actions CI.
