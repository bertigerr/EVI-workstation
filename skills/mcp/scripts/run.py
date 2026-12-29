#!/usr/bin/env python3
from __future__ import annotations

import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from workstation.mcp import run_mcp  # noqa: E402

# Unwind the active stdio session on direct CLI cancellation.
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
response = run_mcp(ROOT, sys.argv[1:])
print(response.to_json())
raise SystemExit(0 if response.ok else 1)
