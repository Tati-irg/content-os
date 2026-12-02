#!/usr/bin/env python3
"""Create a review-only v2 migration plan from the legacy coordinator database.

The command never mutates the legacy database and never imports revisions.  A
human must select exact current materials before a later importer is allowed to
write to the v2 store.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3


SAFE_STATES = {"waiting_gate1", "waiting_gate_text", "waiting_gate2", "waiting_release",
               "release_authorized"}


def build_plan(legacy_path: Path) -> dict:
    uri = f"file:{legacy_path.resolve()}?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT id,cycle_id,revision,state,input_json,created_at,updated_at FROM assets ORDER BY updated_at DESC"
        ).fetchall()
        candidates, excluded = [], []
        for row in rows:
            record = dict(row)
            payload = json.loads(record.pop("input_json") or "{}")
            summary = {
                **record,
                "content_kind": payload.get("content_kind"),
                "brief": str(payload.get("brief") or "")[:300],
                "requires_human_selection": True,
            }
            if row["state"] in SAFE_STATES:
                candidates.append(summary)
            else:
                summary["excluded_reason"] = "legacy state is not safe for automatic import"
                excluded.append(summary)
        return {
            "mode": "review_only",
            "legacy_database": str(legacy_path),
            "automatic_import_performed": False,
            "candidates": candidates,
            "excluded": excluded,
        }
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("legacy_db", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    plan = build_plan(args.legacy_db)
    raw = json.dumps(plan, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(raw + "\n", encoding="utf-8")
    else:
        print(raw)


if __name__ == "__main__":
    main()
