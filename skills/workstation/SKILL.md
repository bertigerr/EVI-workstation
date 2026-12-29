---
name: workstation
description: List configured corporate workstation accounts, auth readiness, and supported providers as evi.workstation.v1 JSON.
---
Actions:
- `status` — list configured accounts, auth readiness, and supported providers (offline, no network calls).
- `ping [--account <id|all>]` — enabled accounts only; live read-only connectivity/TLS/auth check with latency and error classification (`ok`, `missing_creds`, `tls_error`, `auth_error`, `network_error`).
Returns canonical `evi.workstation.v1` JSON for both Entity and EVI UI account status panels. Never prints secrets.
