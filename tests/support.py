"""Test support: make the add-on's app package importable."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backup_mirror" / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

# Local mock servers must not be routed through a corporate/system proxy.
for name in ("NO_PROXY", "no_proxy"):
    existing = os.environ.get(name, "")
    parts = [part.strip() for part in existing.split(",") if part.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in parts:
            parts.append(host)
    os.environ[name] = ",".join(parts)
