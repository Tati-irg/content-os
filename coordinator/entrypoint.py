#!/usr/bin/env python3
"""Version selector with legacy-safe default and one-variable rollback."""
from __future__ import annotations

import os
from pathlib import Path
import sys


def selected_script(env: dict[str, str]) -> str:
    version = str(env.get("CONTENT_OS_CORE_VERSION", "legacy")).strip().lower()
    if version in {"", "legacy", "1", "v1"}:
        return "railway_start.py"
    if version in {"2", "v2"}:
        if env.get("CONTENT_OS_V2_LIVE") != "YES":
            raise ValueError("v2 selection requires CONTENT_OS_V2_LIVE=YES")
        return "railway_start_v2.py"
    raise ValueError(f"unsupported CONTENT_OS_CORE_VERSION: {version}")


def main() -> None:
    try:
        script = selected_script(dict(os.environ))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    target = Path(__file__).with_name(script)
    os.execv(sys.executable, [sys.executable, str(target)])


if __name__ == "__main__":
    main()
