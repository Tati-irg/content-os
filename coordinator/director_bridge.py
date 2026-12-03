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

try:
    from core_v2 import CoreV2
    from director_bridge_v2 import DirectorServiceV2, handler_for as v2_handler_for
except ModuleNotFoundError:
    from .core_v2 import CoreV2
    from .director_bridge_v2 import DirectorServiceV2, handler_for as v2_handler_for


ROOT = Path(os.environ.get("CONTENT_OS_STATE_DIR", "/data"))
DB = ROOT / "orchestrator.sqlite3"
TOKEN_PATH = re.compile(r"^/director/([A-Za-z0-9_-]{32,100})$")
VISUAL_PATH = re.compile(
    r"^/director/([A-Za-z0-9_-]{32,100})/visual/([A-Za-z0-9_-]{1,120})/(\d+)/(.+\.png)$"
)
V2_HANDLER = None


class Handler(BaseHTTPRequestHandler):
    server_version = "ContentOSDirectorBridge/1"

    # Names expected by the v2 handler. Keeping these aliases here lets both
    # APIs share one Railway port while legacy remains the live coordinator.
    def json_response(self, status, payload):
        return self._json(status, payload)

    def token(self):
        header = self.headers.get("Authorization", "")
        return header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""

    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size > 64 * 1024:
            raise ValueError("request body too large")
        value = json.loads(self.rfile.read(size) or b"{}")
        if not isinstance(value, dict):
            raise ValueError("JSON object required")
        return value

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
        delegated = self.path.split("?", 1)[0]
        if (delegated.startswith("/v2/") or delegated == "/mcp" or
                delegated.startswith("/oauth/") or delegated.startswith("/.well-known/oauth-")) and V2_HANDLER:
            return V2_HANDLER.do_GET(self)
        if self.path == "/health":
            return self._json(200, {"ok": True})
        clean_path = self.path.split("?", 1)[0]
        visual_match = VISUAL_PATH.fullmatch(clean_path)
        match = TOKEN_PATH.fullmatch(clean_path)
        token = visual_match.group(1) if visual_match else (match.group(1) if match else "")
        if not match or not DB.exists():
            if not visual_match or not DB.exists():
                return self._json(404, {"error": "not_found"})
        db = sqlite3.connect(DB, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            export = db.execute(
                "SELECT * FROM director_exports WHERE token=? AND status='active'",
                (token,),
            ).fetchone()
            if not export:
                return self._json(404, {"error": "not_found"})
            if datetime.fromisoformat(export["expires_at"]) <= datetime.now(timezone.utc):
                return self._json(410, {"error": "expired"})
            if visual_match:
                asset_id, revision, relative = (
                    visual_match.group(2), int(visual_match.group(3)), visual_match.group(4)
                )
                row = db.execute(
                    "SELECT workspace FROM assets WHERE id=? AND revision=?",
                    (asset_id, revision),
                ).fetchone()
                if not row:
                    return self._json(404, {"error": "not_found"})
                root = (Path(row["workspace"]) / f"v{revision}" / "visual_files").resolve()
                target = (root / relative).resolve()
                if root not in target.parents or not target.is_file():
                    return self._json(404, {"error": "not_found"})
                body = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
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
            workflow_rows = db.execute(
                """SELECT id,cycle_id,revision,state,input_json,workspace,created_at,updated_at
                   FROM assets ORDER BY updated_at DESC LIMIT 20"""
            ).fetchall()
            workflows = []
            for row in workflow_rows:
                workflow = dict(row)
                workflow["input"] = json.loads(workflow.pop("input_json") or "{}")
                artifacts = db.execute(
                    """SELECT stage,path,status,created_at FROM artifacts
                       WHERE asset_id=? AND revision=?
                         AND stage IN ('research','plan06','text07','factcheck08','text07_final','visual09')
                       ORDER BY id""",
                    (row["id"], row["revision"]),
                ).fetchall()
                readable = []
                for artifact in artifacts:
                    value = dict(artifact)
                    path = Path(value.pop("path"))
                    try:
                        resolved = path.resolve()
                        if ROOT.resolve() not in resolved.parents or not resolved.is_file():
                            continue
                        value["content"] = resolved.read_text(
                            encoding="utf-8", errors="replace"
                        )[:30000]
                    except OSError:
                        continue
                    readable.append(value)
                workflow["artifacts"] = readable
                workflow["jobs"] = [dict(job) for job in db.execute(
                    """SELECT stage,status,attempts,max_attempts,last_error,updated_at
                       FROM jobs WHERE asset_id=? AND revision=? ORDER BY id""",
                    (row["id"], row["revision"]),
                ).fetchall()]
                workflow["recent_events"] = [dict(event) for event in db.execute(
                    """SELECT type,payload_json,created_at FROM events
                       WHERE asset_id=? AND revision=? ORDER BY id DESC LIMIT 12""",
                    (row["id"], row["revision"]),
                ).fetchall()]
                visual_root = (Path(row["workspace"]) / f"v{row['revision']}" / "visual_files")
                workflow["visual_files"] = []
                if visual_root.is_dir():
                    for image in sorted(visual_root.rglob("*.png")):
                        relative = image.relative_to(visual_root).as_posix()
                        workflow["visual_files"].append({
                            "name": relative,
                            "size": image.stat().st_size,
                            "url": (
                                f"/director/{token}/visual/{row['id']}/"
                                f"{row['revision']}/{relative}"
                            ),
                        })
                workflows.append(workflow)
            return self._json(200, {
                "kind": "content_os_director_inbox",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "count": len(items), "items": items,
                "workflow_count": len(workflows), "workflows": workflows,
            })
        finally:
            db.close()

    def do_POST(self):
        delegated = self.path.split("?", 1)[0]
        if (delegated.startswith("/v2/") or delegated == "/mcp" or
                delegated.startswith("/oauth/") or delegated.startswith("/.well-known/oauth-")) and V2_HANDLER:
            return V2_HANDLER.do_POST(self)
        return self._json(404, {"error": "not_found"})

    def log_message(self, fmt, *args):
        print("director_bridge:", fmt % args, flush=True)


def main():
    global V2_HANDLER
    v2_root = Path(os.environ.get("CONTENT_OS_V2_STATE_DIR", "/data/v2"))
    v2_core = CoreV2(v2_root / "core.sqlite3")
    v2_core.init()
    V2_HANDLER = v2_handler_for(
        DirectorServiceV2(v2_core, v2_root, legacy_db_path=DB)
    )
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
