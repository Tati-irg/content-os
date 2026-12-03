#!/usr/bin/env python3
"""Bearer-authenticated bridge between Core v2 and the active AI director."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import threading
from urllib.parse import urlparse

try:
    from core_v2 import CoreV2
except ModuleNotFoundError:
    from .core_v2 import CoreV2


INBOX_ATTACHMENT = re.compile(r"^/v2/inbox/([A-Za-z0-9_-]{1,96})/attachment$")
INBOX_ITEM = re.compile(r"^/v2/inbox/([A-Za-z0-9_-]{1,96})$")
MEDIA_GRANT = re.compile(r"^/v2/media/([A-Za-z0-9_-]{32,100})$")
ACTION = "/v2/actions"
OPENAPI = "/v2/openapi.json"
MCP = "/mcp"


def mcp_tools() -> list[dict]:
    """Read-only tools exposed during the first, shadow migration phase."""
    return [
        {
            "name": "list_editorial_inbox",
            "description": (
                "Read new and triaged materials received by Content OS from Telegram. "
                "Use this before analysing the owner's saved ideas, voice notes and files."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "list_content_items",
            "description": (
                "Read the explicit Content OS content items and their current workflow states."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
    ]


def mcp_dispatch(service: "DirectorServiceV2", token: str, request: dict) -> dict | None:
    """Handle the stateless subset of Streamable HTTP MCP used by ChatGPT."""
    method = str(request.get("method") or "")
    request_id = request.get("id")
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        requested = (request.get("params") or {}).get("protocolVersion")
        version = requested if isinstance(requested, str) else "2025-06-18"
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "content-os", "version": "2.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": mcp_tools()}
    elif method == "tools/call":
        params = request.get("params") or {}
        name = str(params.get("name") or "")
        if name == "list_editorial_inbox":
            value = {"items": service.list_inbox(token)}
        elif name == "list_content_items":
            value = {"items": service.list_items(token)}
        else:
            raise ValueError("unknown MCP tool")
        result = {
            "content": [{
                "type": "text",
                "text": json.dumps(value, ensure_ascii=False),
            }],
            "structuredContent": value,
            "isError": False,
        }
    else:
        return {
            "jsonrpc": "2.0", "id": request_id,
            "error": {"code": -32601, "message": "Method not found"},
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def openapi_schema(public_url: str) -> dict:
    """Small, explicit contract for an AI director connector."""
    return {
        "openapi": "3.1.0",
        "info": {"title": "Content OS Director v2", "version": "2.0.0"},
        "servers": [{"url": public_url.rstrip("/")}],
        "components": {
            "securitySchemes": {
                "directorBearer": {"type": "http", "scheme": "bearer"}
            },
            "schemas": {
                "DirectorAction": {
                    "type": "object",
                    "additionalProperties": True,
                    "required": ["action"],
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "create_week", "create_item", "revise_text",
                                "revise_visual", "approve", "queue_publication"
                            ],
                        }
                    },
                }
            },
        },
        "security": [{"directorBearer": []}],
        "paths": {
            "/v2/inbox": {
                "get": {
                    "operationId": "listEditorialInbox",
                    "summary": "List new and triaged Telegram intake items",
                    "responses": {"200": {"description": "Inbox items"}},
                }
            },
            "/v2/items": {
                "get": {
                    "operationId": "listContentItems",
                    "summary": "List explicit Content OS materials",
                    "responses": {"200": {"description": "Content items"}},
                }
            },
            "/v2/inbox/{inbox_id}": {
                "post": {
                    "operationId": "updateInboxItem",
                    "summary": "Triage, archive, or link one exact inbox item",
                    "parameters": [{
                        "name": "inbox_id", "in": "path", "required": True,
                        "schema": {"type": "string"},
                    }],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {"200": {"description": "Updated inbox item"}},
                }
            },
            "/v2/actions": {
                "post": {
                    "operationId": "applyDirectorAction",
                    "summary": "Apply one explicit item-scoped director action",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/DirectorAction"}
                        }},
                    },
                    "responses": {"200": {"description": "Action result"}},
                }
            },
        },
    }


class DirectorServiceV2:
    def __init__(self, core: CoreV2, storage: Path):
        self.core = core
        self.storage = Path(storage).resolve()
        self.lock = threading.RLock()

    def _locked(self, fn, *args, **kwargs):
        with self.lock:
            return fn(*args, **kwargs)

    def list_inbox(self, token: str) -> list[dict]:
        return self._locked(self._list_inbox, token)

    def _list_inbox(self, token: str) -> list[dict]:
        self.core.authorize_director(token, "inbox:read")
        result = []
        for item in self.core.inbox(("new", "triaged")):
            path = Path(item["attachment_path"]).resolve() if item.get("attachment_path") else None
            item["attachment_available"] = bool(
                path and self.storage in path.parents and path.is_file()
            )
            item.pop("attachment_path", None)
            result.append(item)
        return result

    def attachment(self, token: str, inbox_id: str) -> Path:
        return self._locked(self._attachment, token, inbox_id)

    def _attachment(self, token: str, inbox_id: str) -> Path:
        self.core.authorize_director(token, "files:read")
        row = self.core.db.execute("SELECT attachment_path FROM inbox_items WHERE id=?",
                                   (inbox_id,)).fetchone()
        if not row or not row["attachment_path"]:
            raise ValueError("inbox attachment not found")
        path = Path(row["attachment_path"]).resolve()
        if self.storage not in path.parents or not path.is_file():
            raise ValueError("inbox attachment is unavailable")
        return path

    def triage(self, token: str, inbox_id: str, action: str) -> dict:
        return self._locked(self._triage, token, inbox_id, action)

    def _triage(self, token: str, inbox_id: str, action: str) -> dict:
        self.core.authorize_director(token, "inbox:write")
        status = {"triage": "triaged", "archive": "archived"}.get(action)
        if not status:
            raise ValueError("unsupported inbox action")
        item = self.core.triage_inbox(inbox_id, status)
        item.pop("attachment_path", None)
        return item

    def link(self, token: str, inbox_id: str, item_id: str, relation: str) -> dict:
        return self._locked(self._link, token, inbox_id, item_id, relation)

    def _link(self, token: str, inbox_id: str, item_id: str, relation: str) -> dict:
        self.core.authorize_director(token, "inbox:write")
        self.core.link_inbox(inbox_id, item_id, relation)
        return {"inbox_id": inbox_id, "item_id": item_id, "relation": relation, "status": "linked"}

    def list_items(self, token: str) -> list[dict]:
        return self._locked(self._list_items, token)

    def _list_items(self, token: str) -> list[dict]:
        self.core.authorize_director(token, "items:read")
        return [dict(row) for row in self.core.db.execute(
            "SELECT * FROM content_items ORDER BY slot_date,position"
        )]

    def granted_media(self, grant: str) -> tuple[Path, str]:
        return self._locked(self._granted_media, grant)

    def _granted_media(self, grant: str) -> tuple[Path, str]:
        row = self.core.resolve_media_grant(grant)
        path = Path(row["file_path"]).resolve()
        if self.storage not in path.parents or not path.is_file():
            raise ValueError("granted media is unavailable")
        return path, row["content_type"]

    def action(self, token: str, payload: dict) -> dict:
        return self._locked(self._action, token, payload)

    def _action(self, token: str, payload: dict) -> dict:
        """Apply one explicit, item-scoped director command; never infer 'latest'."""
        name = str(payload.get("action") or "")
        if name == "create_week":
            self.core.authorize_director(token, "items:write")
            return self.core.create_week(str(payload["week_id"]), str(payload["starts_on"]),
                                         str(payload.get("timezone") or "Europe/Moscow"))
        if name == "create_item":
            self.core.authorize_director(token, "items:write")
            return self.core.add_item(str(payload["item_id"]), str(payload["week_id"]),
                                      str(payload["slot_date"]), int(payload["position"]),
                                      str(payload["kind"]), str(payload["title"]))
        if name == "revise_text":
            self.core.authorize_director(token, "items:write")
            return self.core.revise_text(str(payload["item_id"]), str(payload["content"]),
                                         str(payload.get("source") or "director"))
        if name == "revise_visual":
            self.core.authorize_director(token, "items:write")
            manifest = payload.get("manifest")
            if not isinstance(manifest, dict):
                raise ValueError("visual manifest must be an object")
            return self.core.revise_visual(str(payload["item_id"]), int(payload["text_revision"]),
                                           manifest)
        if name == "approve":
            self.core.authorize_director(token, "release:write")
            approval = self.core.approve(
                str(payload["item_id"]), str(payload["scope"]), int(payload["text_revision"]),
                str(payload.get("actor") or "Tata"), str(payload.get("note") or ""),
                int(payload["visual_revision"]) if payload.get("visual_revision") is not None else None,
            )
            return {"approval_id": approval}
        if name == "queue_publication":
            self.core.authorize_director(token, "release:write")
            channels = payload.get("channels")
            contract = payload.get("payload")
            if not isinstance(channels, list) or not isinstance(contract, dict):
                raise ValueError("publication channels and payload are required")
            return self.core.queue_publication(
                str(payload["publication_id"]), str(payload["item_id"]),
                int(payload["text_revision"]),
                int(payload["visual_revision"]) if payload.get("visual_revision") is not None else None,
                [str(x) for x in channels], contract, str(payload["scheduled_for"]),
            )
        raise ValueError("unsupported director action")


def handler_for(service: DirectorServiceV2):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ContentOSDirectorV2/1"

        def token(self) -> str:
            header = self.headers.get("Authorization", "")
            return header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""

        def json_response(self, status: int, payload: object) -> None:
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status); self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

        def body(self) -> dict:
            size = int(self.headers.get("Content-Length", "0"))
            if size > 64 * 1024:
                raise ValueError("request body too large")
            value = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(value, dict):
                raise ValueError("JSON object required")
            return value

        def do_GET(self):
            path = urlparse(self.path).path
            try:
                if path == MCP:
                    return self.json_response(405, {"error": "use Streamable HTTP POST"})
                if path == OPENAPI:
                    public_url = os.environ.get(
                        "CONTENT_OS_V2_PUBLIC_URL", "http://localhost:8080"
                    )
                    return self.json_response(200, openapi_schema(public_url))
                if path == "/v2/health":
                    return self.json_response(200, {"ok": True, "version": 2})
                if path == "/health":
                    return self.json_response(200, {"ok": True, "version": 2})
                if path == "/v2/inbox":
                    return self.json_response(200, {"items": service.list_inbox(self.token())})
                if path == "/v2/items":
                    return self.json_response(200, {"items": service.list_items(self.token())})
                media_match = MEDIA_GRANT.fullmatch(path)
                if media_match:
                    file, content_type = service.granted_media(media_match.group(1)); data = file.read_bytes()
                    self.send_response(200); self.send_header("Content-Type", content_type)
                    self.send_header("Cache-Control", "private, no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
                    return
                match = INBOX_ATTACHMENT.fullmatch(path)
                if match:
                    file = service.attachment(self.token(), match.group(1)); data = file.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mimetypes.guess_type(file.name)[0] or "application/octet-stream")
                    self.send_header("Content-Disposition", f'attachment; filename="{file.name}"')
                    self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(data)))
                    self.end_headers(); self.wfile.write(data); return
                self.json_response(404, {"error": "not_found"})
            except ValueError as exc:
                self.json_response(403, {"error": str(exc)})

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                if path == MCP:
                    request = self.body()
                    response = mcp_dispatch(service, self.token(), request)
                    if response is None:
                        self.send_response(202)
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    return self.json_response(200, response)
                if path == ACTION:
                    return self.json_response(200, service.action(self.token(), self.body()))
                match = INBOX_ITEM.fullmatch(path)
                if not match:
                    return self.json_response(404, {"error": "not_found"})
                payload = self.body()
                if payload.get("action") == "link":
                    result = service.link(self.token(), match.group(1), str(payload.get("item_id", "")),
                                          str(payload.get("relation", "source")))
                else:
                    result = service.triage(self.token(), match.group(1), str(payload.get("action", "")))
                self.json_response(200, result)
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                self.json_response(400, {"error": str(exc)})

        def log_message(self, fmt, *args):
            print("director_bridge_v2:", fmt % args, flush=True)
    return Handler


def main() -> None:
    root = Path(os.environ.get("CONTENT_OS_V2_STATE_DIR", "/data/v2"))
    core = CoreV2(root / "core.sqlite3"); core.init()
    service = DirectorServiceV2(core, root)
    port = int(os.environ.get("CONTENT_OS_V2_DIRECTOR_PORT", "8081"))
    ThreadingHTTPServer(("0.0.0.0", port), handler_for(service)).serve_forever()


if __name__ == "__main__":
    main()
