---
name: code
description: Inspect repositories and pull/merge requests across GitLab, GitHub and Bitbucket Server/Data Center.
---
Actions:
- `repos [--query "<text>"] [--account <id|all>] [--limit 20]`
- `prs [--query "<text>"] [--account <id|all>] [--limit 20]`
- `pr --id "<project_id>!<mr_iid> or <owner>/<repo>#<num>" [--account <id>]`
- Bitbucket: `repos --query name`, `prs` for open reviews, `prs --id PROJECT/repo` for open pull requests, or `pr --id PROJECT/repo#42`. Use `--offset` and `--limit` for lists.
Returns `evi.workstation.v1` JSON.
