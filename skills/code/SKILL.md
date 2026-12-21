---
name: code
description: Inspect repositories and pull/merge requests across GitLab (self-hosted/SaaS) and GitHub (GHE/github.com).
---
Actions:
- `repos [--query "<text>"] [--account <id|all>] [--limit 20]`
- `prs [--query "<text>"] [--account <id|all>] [--limit 20]`
- `pr --id "<project_id>!<mr_iid> or <owner>/<repo>#<num>" [--account <id>]`
Returns `evi.workstation.v1` JSON.
