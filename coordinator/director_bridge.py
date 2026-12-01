#!/usr/bin/env python3
"""Read-only, token-protected export of the private editorial inbox."""
from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3


ROOT = Path(os.environ.get("CONTENT_OS_STATE_DIR", "/data"))
DB = ROOT / "orchestrator.sqlite3"
TOKEN_PATH = re.compile(r"^/director/([A-Za-z0-9_-]{32,100})$")


class Handler(BaseHTTPRequestHandler):
    server_version = "ContentOSDirectorBridge/1"

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True})
        match = TOKEN_PATH.fullmatch(self.path.split("?", 1)[0])
        if not match or not DB.exists():
            return self._json(404, {"error": "not_found"})
        db = sqlite3.connect(DB, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            export = db.execute(
                "SELECT * FROM director_exports WHERE token=? AND status='active'",
                (match.group(1),),
            ).fetchone()
            if not export:
                return self._json(404, {"error": "not_found"})
            if datetime.fromisoformat(export["expires_at"]) <= datetime.now(timezone.utc):
                return self._json(410, {"error": "expired"})
            rows = db.execute(
                """SELECT update_id,message_id,thread_id,topic,kind,text,local_path,
                          status,metadata_json,created_at
                   FROM editorial_inbox WHERE status='waiting_director'
                   ORDER BY created_at"""
            ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
                path = Path(item["local_path"]) if item.get("local_path") else None
                item["attachment_available"] = bool(path and path.is_file())
                # Never expose server filesystem paths.
                item.pop("local_path", None)
                items.append(item)
            return self._json(200, {
                "kind": "content_os_director_inbox",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "count": len(items), "items": items,
            })
        finally:
            db.close()

    def log_message(self, fmt, *args):
        print("director_bridge:", fmt % args, flush=True)


def main():
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
