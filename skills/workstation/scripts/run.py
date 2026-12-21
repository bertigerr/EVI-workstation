#!/usr/bin/env python3
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from workstation.cli import main  # noqa: E402

raise SystemExit(main(["--root", str(ROOT), "workstation", *sys.argv[1:]]))
