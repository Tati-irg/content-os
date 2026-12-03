#!/usr/bin/env python3
"""Issue a revocable director credential from inside the Railway console.

The secret is printed once to the operator's console and is never written to
logs or source control. Core v2 stores only its SHA-256 digest.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

try:
    from core_v2 import CoreV2
except ModuleNotFoundError:
    from .core_v2 import CoreV2


READ_ONLY = ["inbox:read", "items:read", "files:read"]
FULL = READ_ONLY + ["inbox:write", "items:write", "release:write"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("read-only", "full"), default="read-only")
    parser.add_argument("--label", default="Klava")
    args = parser.parse_args()

    root = Path(os.environ.get("CONTENT_OS_V2_STATE_DIR", "/data/v2"))
    core = CoreV2(root / "core.sqlite3")
    core.init()
    try:
        token = core.issue_director_token(
            args.label, READ_ONLY if args.mode == "read-only" else FULL
        )
    finally:
        core.close()
    print(json.dumps({"mode": args.mode, "token": token}, ensure_ascii=False))


if __name__ == "__main__":
    main()
