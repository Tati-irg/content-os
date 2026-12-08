#!/usr/bin/env python3
"""Bearer-authenticated bridge between Core v2 and the active AI director."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import html
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse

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
OAUTH_CODES: dict[str, dict] = {}
OAUTH_CLIENTS: dict[str, set[str]] = {}
OAUTH_LOCK = threading.RLock()
READ_ONLY_SCOPES = ("inbox:read", "items:read", "files:read")
WRITE_SCOPES = ("inbox:write", "items:write", "release:write")
MCP_SCOPES = READ_ONLY_SCOPES + WRITE_SCOPES


def _oauth_clients_path() -> Path:
    root = Path(os.environ.get("CONTENT_OS_V2_STATE_DIR", "/tmp/content-os-v2"))
    return root / "oauth_clients.json"


def _load_oauth_clients_locked() -> None:
    path = _oauth_clients_path()
    if not path.exists():
        return
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            for client_id, redirects in saved.items():
                if isinstance(client_id, str) and isinstance(redirects, list):
                    OAUTH_CLIENTS[client_id] = {str(value) for value in redirects}
    except (OSError, ValueError):
        return


def _save_oauth_clients_locked() -> None:
    path = _oauth_clients_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    payload = {key: sorted(values) for key, values in OAUTH_CLIENTS.items()}
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def public_url() -> str:
    return os.environ.get("CONTENT_OS_V2_PUBLIC_URL", "http://localhost:8080").rstrip("/")


def protected_resource_metadata() -> dict:
    root = public_url()
    return {
        "resource": f"{root}/mcp",
        "authorization_servers": [root],
        "bearer_methods_supported": ["header"],
        "scopes_supported": list(MCP_SCOPES),
    }


def authorization_server_metadata() -> dict:
    root = public_url()
    return {
        "issuer": root,
        "authorization_endpoint": f"{root}/oauth/authorize",
        "token_endpoint": f"{root}/oauth/token",
        "registration_endpoint": f"{root}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(MCP_SCOPES),
    }


def oauth_register(payload: dict) -> dict:
    redirects = payload.get("redirect_uris")
    if not isinstance(redirects, list) or not redirects:
        raise ValueError("redirect_uris required")
    clean = set()
    for value in redirects:
        parsed = urlparse(str(value))
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("HTTPS redirect URI required")
        clean.add(str(value))
    client_id = secrets.token_urlsafe(24)
    with OAUTH_LOCK:
        _load_oauth_clients_locked()
        OAUTH_CLIENTS[client_id] = clean
        _save_oauth_clients_locked()
    return {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "redirect_uris": sorted(clean),
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
    }


def oauth_authorize_page(query: dict[str, list[str]]) -> str:
    def one(name: str) -> str:
        return str((query.get(name) or [""])[0])
    client_id, redirect_uri = one("client_id"), one("redirect_uri")
    challenge, state = one("code_challenge"), one("state")
    with OAUTH_LOCK:
        _load_oauth_clients_locked()
        valid = redirect_uri in OAUTH_CLIENTS.get(client_id, set())
        # Recover public DCR clients issued before OAuth registrations became
        # persistent. PKCE and the director credential are still mandatory.
        parsed_redirect = urlparse(redirect_uri)
        if (not valid and client_id and parsed_redirect.scheme == "https"
                and parsed_redirect.netloc and challenge
                and one("code_challenge_method") == "S256"):
            OAUTH_CLIENTS[client_id] = {redirect_uri}
            _save_oauth_clients_locked()
            valid = True
    if not valid or not challenge or one("code_challenge_method") != "S256":
        raise ValueError("invalid OAuth authorization request")
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(name)}" value="{html.escape(value)}">'
        for name, value in {
            "client_id": client_id, "redirect_uri": redirect_uri,
            "code_challenge": challenge, "state": state,
        }.items()
    )
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Content OS — подключение</title>
<style>body{{font:18px system-ui;background:#111;color:#eee;max-width:620px;margin:12vh auto;padding:24px}}
input,button{{box-sizing:border-box;width:100%;padding:14px;margin-top:12px;font-size:17px}}
button{{background:#43a047;color:white;border:0;border-radius:8px}}button:disabled{{background:#555}}
small{{color:#aaa}}#status{{min-height:1.5em;margin-top:10px;color:#ffca28}}</style>
<h1>Подключить Content OS</h1><p>Разрешение: работа с входящими и карточками производства. Выпуск возможен только после отдельного точного разрешения.</p>
<form id="connect" method="post" action="/oauth/authorize">{hidden}
<input type="hidden" name="response_mode" value="json">
<label for="token">Вставь директорский ключ</label>
<input id="token" type="password" name="director_token" required minlength="43" maxlength="43"
 pattern="[A-Za-z0-9_-]{{43}}" autocomplete="off" autocapitalize="none" spellcheck="false">
<div id="status">Введено: 0 из 43 символов</div>
<button id="submit" type="submit" disabled>Подключить безопасно</button></form>
<p><small>Нужны только 43 символа самого ключа — без кавычек, скобок и подписи token. Публикация без отдельной фразы «Утверждаю, публикуй» заблокирована.</small></p>
<script>
const token=document.getElementById('token'), status=document.getElementById('status'), button=document.getElementById('submit');
function check(){{
  token.value=token.value.trim();
  const valid=/^[A-Za-z0-9_-]{{43}}$/.test(token.value);
  status.textContent=valid?'Ключ заполнен полностью. Можно подключать.':`Введено: ${{token.value.length}} из 43 символов`;
  button.disabled=!valid;
}}
token.addEventListener('input',check);
document.getElementById('connect').addEventListener('submit',async function(event){{
  check();
  if(button.disabled){{event.preventDefault();return;}}
  event.preventDefault();
  status.textContent='Подключаю…';
  button.disabled=true;
  const form=event.currentTarget;
  try {{
    const response=await fetch(form.action,{{
      method:'POST',
      headers:{{'Content-Type':'application/x-www-form-urlencoded'}},
      body:new URLSearchParams(new FormData(form)).toString()
    }});
    const result=await response.json();
    if(!response.ok || !result.redirect_to) throw new Error(result.error || 'Ошибка подключения');
    status.textContent='Готово. Возвращаю в Codex…';
    window.location.assign(result.redirect_to);
  }} catch(error) {{
    status.textContent='Ошибка: '+error.message;
    button.disabled=false;
  }}
}});
check();
</script></html>"""


def oauth_approve(service: "DirectorServiceV2", form: dict[str, list[str]]) -> str:
    def one(name: str) -> str:
        return str((form.get(name) or [""])[0])
    client_id, redirect_uri = one("client_id"), one("redirect_uri")
    with OAUTH_LOCK:
        _load_oauth_clients_locked()
        valid = redirect_uri in OAUTH_CLIENTS.get(client_id, set())
    if not valid:
        raise ValueError("invalid OAuth client")
    access_token = service.oauth_access_token(one("director_token"))
    code = secrets.token_urlsafe(32)
    with OAUTH_LOCK:
        OAUTH_CODES[code] = {
            "client_id": client_id, "redirect_uri": redirect_uri,
            "challenge": one("code_challenge"), "access_token": access_token,
            "expires": time.time() + 300,
        }
    return redirect_uri + ("&" if "?" in redirect_uri else "?") + urlencode({
        "code": code, "state": one("state")
    })


def oauth_exchange(form: dict[str, list[str]]) -> dict:
    def one(name: str) -> str:
        return str((form.get(name) or [""])[0])
    code = one("code")
    with OAUTH_LOCK:
        record = OAUTH_CODES.pop(code, None)
    if not record or record["expires"] < time.time():
        raise ValueError("invalid or expired authorization code")
    if record["client_id"] != one("client_id") or record["redirect_uri"] != one("redirect_uri"):
        raise ValueError("OAuth client mismatch")
    verifier = one("code_verifier")
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    if not secrets.compare_digest(digest, record["challenge"]):
        raise ValueError("PKCE verification failed")
    return {
        "access_token": record["access_token"], "token_type": "Bearer",
        "scope": " ".join(MCP_SCOPES),
    }


def send_bytes(handler, status: int, data: bytes, content_type: str, headers=None) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def send_oauth_required(handler) -> None:
    metadata = f"{public_url()}/.well-known/oauth-protected-resource/mcp"
    send_bytes(
        handler, 401, b'{"error":"authorization_required"}',
        "application/json; charset=utf-8",
        {"WWW-Authenticate": f'Bearer resource_metadata="{metadata}"'},
    )


def mcp_tools() -> list[dict]:
    """Director tools. Every mutation addresses one explicit item."""
    return [
        {
            "name": "list_editorial_inbox",
            "description": (
                "Read new and triaged materials received by Content OS from Telegram. "
                "Use this before analysing the owner's saved ideas, voice notes and files. "
                "The response also carries Klava's persistent editorial operating context."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "list_content_items",
            "description": (
                "Read the explicit Content OS content items and their current workflow states. "
                "The response also carries Klava's persistent editorial operating context."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "get_inbox_attachment",
            "description": (
                "Get a short-lived protected download link for one exact Telegram inbox attachment, "
                "including an image, voice note, video or document."
            ),
            "inputSchema": {
                "type": "object", "additionalProperties": False,
                "required": ["inbox_id"], "properties": {"inbox_id": {"type": "string"}},
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "get_content_os_capabilities",
            "description": (
                "Return the live Content OS access matrix. Use it before claiming that research, "
                "production or publishing is unavailable."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "start_production_item",
            "description": (
                "Create one explicit production item and start the guarded Content OS workflow. "
                "Never call this merely to save a reference or brainstorm."
            ),
            "inputSchema": {
                "type": "object", "additionalProperties": False,
                "required": ["item_id", "cycle_id", "brief"],
                "properties": {
                    "item_id": {"type": "string"}, "cycle_id": {"type": "string"},
                    "brief": {"type": "string"}, "kind": {"type": "string"},
                    "factcheck_required": {"type": "boolean"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "revise_production_item",
            "description": "Create a new revision of one exact production item from explicit feedback.",
            "inputSchema": {
                "type": "object", "additionalProperties": False,
                "required": ["item_id", "feedback"],
                "properties": {"item_id": {"type": "string"}, "feedback": {"type": "string"}},
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "record_gate_decision",
            "description": (
                "Record Tatyana's explicit approval or rejection for one exact item and gate. "
                "This never publishes by itself."
            ),
            "inputSchema": {
                "type": "object", "additionalProperties": False,
                "required": ["item_id", "gate", "decision", "note"],
                "properties": {
                    "item_id": {"type": "string"},
                    "gate": {"type": "string", "enum": ["gate_research", "gate1", "gate_text", "gate2", "release"]},
                    "decision": {"type": "string", "enum": ["approved", "rejected"]},
                    "note": {"type": "string"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "publish_authorized_item",
            "description": (
                "Queue an already release-authorized post, carousel or Reels in the existing autopublisher. "
                "Requires the exact confirmation phrase «Утверждаю, публикуй»."
            ),
            "inputSchema": {
                "type": "object", "additionalProperties": False,
                "required": ["item_id", "confirmation"],
                "properties": {"item_id": {"type": "string"}, "confirmation": {"type": "string"}},
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
        },
        {
            "name": "get_publication_status",
            "description": (
                "Read the durable queue record and the latest autopublisher receipt for one exact item. "
                "Never claim publication succeeded unless this returns DONE with per-network OK receipts."
            ),
            "inputSchema": {
                "type": "object", "additionalProperties": False,
                "required": ["item_id"], "properties": {"item_id": {"type": "string"}},
            },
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
        # Tool definitions contain no private content and must be discoverable
        # during the host's preflight scan. Authentication remains mandatory
        # for every tools/call request that reads Content OS data.
        result = {"tools": mcp_tools()}
    elif method == "tools/call":
        params = request.get("params") or {}
        name = str(params.get("name") or "")
        if name == "list_editorial_inbox":
            value = {"context": service.director_context(),
                     "items": service.list_inbox(token)}
        elif name == "list_content_items":
            value = {"context": service.director_context(),
                     "items": service.list_items(token)}
        elif name == "get_inbox_attachment":
            value = service.attachment_link(
                token, str((params.get("arguments") or {}).get("inbox_id") or "")
            )
        elif name == "get_content_os_capabilities":
            value = service.capabilities(token)
        elif name in {"start_production_item", "revise_production_item",
                      "record_gate_decision", "publish_authorized_item",
                      "get_publication_status"}:
            value = service.legacy_action(token, name, params.get("arguments") or {})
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
    def __init__(self, core: CoreV2, storage: Path,
                 legacy_db_path: Path | None = None):
        self.core = core
        self.storage = Path(storage).resolve()
        self.legacy_db_path = Path(legacy_db_path) if legacy_db_path else None
        self.lock = threading.RLock()
        # The installed private MCP connection used to be read-only. Upgrade
        # only tokens issued specifically to that connection; operator keys and
        # unrelated reader tokens keep their original scopes.
        if self.legacy_db_path:
            self.core.db.execute(
                "UPDATE director_tokens SET scopes_json=? WHERE label='Content OS MCP' AND status='active'",
                (json.dumps(sorted(MCP_SCOPES), ensure_ascii=False, separators=(",", ":")),),
            )

    def _locked(self, fn, *args, **kwargs):
        with self.lock:
            return fn(*args, **kwargs)

    def director_context(self) -> str:
        """Return the compact, versioned editorial brain for stateless clients."""
        configured = os.environ.get("CONTENT_OS_DIRECTOR_CONTEXT_PATH", "").strip()
        path = (Path(configured) if configured else
                Path(__file__).resolve().parent.parent / "docs" / "content-os" /
                "KLAVA_RUNTIME.md")
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return (
                "Клава — редакционный директор Татьяны. Отвечай кратко: сначала "
                "вывод, затем одно решение. Ничего не публикуй и не меняй без "
                "отдельного разрешения Татьяны. Не объявляй успех без проверки."
            )

    def oauth_access_token(self, bootstrap_token: str) -> str:
        """Exchange the private bootstrap key for a separate revocable MCP token."""
        with self.lock:
            for scope in READ_ONLY_SCOPES:
                self.core.authorize_director(bootstrap_token, scope)
            scopes = MCP_SCOPES if self.legacy_db_path else READ_ONLY_SCOPES
            return self.core.issue_director_token("Content OS MCP", list(scopes))

    def legacy_action(self, token: str, name: str, arguments: dict) -> dict:
        """Apply a guarded command to the live legacy coordinator."""
        if not self.legacy_db_path:
            raise ValueError("live production coordinator is unavailable")
        required = ("items:read" if name == "get_publication_status" else
                    "release:write" if name in {"record_gate_decision", "publish_authorized_item"}
                    else "items:write")
        self.core.authorize_director(token, required)
        try:
            from orchestrator import Orchestrator
        except ModuleNotFoundError:
            from .orchestrator import Orchestrator
        app = Orchestrator(self.legacy_db_path.parent)
        try:
            item_id = str(arguments.get("item_id") or "").strip()
            if not item_id:
                raise ValueError("item_id is required")
            if name == "start_production_item":
                brief = str(arguments.get("brief") or "").strip()
                if not brief:
                    raise ValueError("brief is required")
                payload = {"brief": brief, "content_kind": str(arguments.get("kind") or "post")}
                return app.submit(item_id, str(arguments.get("cycle_id") or "").strip(), payload,
                                  bool(arguments.get("factcheck_required", True)),
                                  f"mcp:{item_id}")
            if name == "revise_production_item":
                feedback = str(arguments.get("feedback") or "").strip()
                if not feedback:
                    raise ValueError("feedback is required")
                return app.revise(item_id, {"director_feedback": feedback})
            if name == "record_gate_decision":
                return app.decide(item_id, str(arguments.get("gate") or ""),
                                  str(arguments.get("decision") or ""), "Tata",
                                  str(arguments.get("note") or ""))
            if name == "publish_authorized_item":
                if str(arguments.get("confirmation") or "").strip() != "Утверждаю, публикуй":
                    raise ValueError("exact confirmation «Утверждаю, публикуй» is required")
                return app.queue_authorized_publication(item_id)
            if name == "get_publication_status":
                row = app.db.execute(
                    """SELECT slot_id,status,commit_sha,result_json,updated_at FROM publications
                       WHERE asset_id=? ORDER BY revision DESC LIMIT 1""", (item_id,)
                ).fetchone()
                if not row:
                    return {"item_id": item_id, "status": "not_queued", "published": False}
                result = dict(row); result["item_id"] = item_id; result["published"] = False
                repository = os.environ.get("CONTENT_OS_LOG_REPOSITORY", "Tati-irg/content-os")
                for offset in range(0, 4):
                    from datetime import datetime, timedelta, timezone
                    day = (datetime.now(timezone.utc) - timedelta(days=offset)).date().isoformat()
                    url = f"https://raw.githubusercontent.com/{repository}/main/logs/{day}.json"
                    try:
                        with urllib.request.urlopen(url, timeout=15) as response:
                            log = json.load(response)
                    except Exception:
                        continue
                    matches = [entry for run in log.get("runs", [])
                               for entry in run.get("results", [])
                               if entry.get("slot") == row["slot_id"]]
                    if matches:
                        receipt = matches[-1]
                        result["receipt"] = receipt
                        result["published"] = (receipt.get("status") == "DONE" and
                                               bool(receipt.get("networks")) and
                                               all(str(value).startswith("OK")
                                                   for value in receipt["networks"].values()))
                        result["status"] = "published" if result["published"] else "failed"
                        break
                result.pop("result_json", None)
                return result
            raise ValueError("unsupported live director action")
        finally:
            app.db.close()

    def validate_reader(self, token: str) -> None:
        with self.lock:
            self.core.authorize_director(token, "inbox:read")
            self.core.authorize_director(token, "items:read")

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
        # During the reversible migration the live Telegram coordinator still
        # writes to the legacy database, while OAuth tokens live in Core v2.
        # Expose that read-only inbox through the same MCP tool so an accepted
        # Telegram message cannot disappear at the migration boundary.
        if self.legacy_db_path and self.legacy_db_path.is_file():
            db = sqlite3.connect(self.legacy_db_path)
            db.row_factory = sqlite3.Row
            try:
                rows = db.execute(
                    """SELECT update_id,message_id,thread_id,topic,kind,text,
                              local_path,status,metadata_json,created_at,updated_at
                       FROM editorial_inbox
                       WHERE status IN ('waiting_director','triaged')
                       ORDER BY created_at"""
                ).fetchall()
                existing = {item["id"] for item in result}
                for row in rows:
                    item_id = f"legacy-{row['update_id']}"
                    if item_id in existing:
                        continue
                    path = Path(row["local_path"]).resolve() if row["local_path"] else None
                    result.append({
                        "id": item_id,
                        "source": "telegram",
                        "source_message_id": str(row["message_id"]),
                        "kind": row["kind"],
                        "text": row["text"],
                        "status": "triaged" if row["status"] == "triaged" else "new",
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                        "topic": row["topic"],
                        "thread_id": row["thread_id"],
                        "metadata": json.loads(row["metadata_json"] or "{}"),
                        "attachment_available": bool(
                            path and self.legacy_db_path.parent.resolve() in path.parents
                            and path.is_file()
                        ),
                    })
            finally:
                db.close()
        return result

    def attachment(self, token: str, inbox_id: str) -> Path:
        return self._locked(self._attachment, token, inbox_id)

    def _attachment(self, token: str, inbox_id: str) -> Path:
        self.core.authorize_director(token, "files:read")
        row = self.core.db.execute("SELECT attachment_path FROM inbox_items WHERE id=?",
                                   (inbox_id,)).fetchone()
        path_value = row["attachment_path"] if row else None
        allowed_root = self.storage
        if not path_value and inbox_id.startswith("legacy-") and self.legacy_db_path:
            try:
                update_id = int(inbox_id.removeprefix("legacy-"))
            except ValueError:
                raise ValueError("inbox attachment not found") from None
            db = sqlite3.connect(self.legacy_db_path)
            try:
                legacy = db.execute(
                    "SELECT local_path FROM editorial_inbox WHERE update_id=?", (update_id,)
                ).fetchone()
            finally:
                db.close()
            path_value = legacy[0] if legacy else None
            allowed_root = self.legacy_db_path.parent.resolve()
        if not path_value:
            raise ValueError("inbox attachment not found")
        path = Path(path_value).resolve()
        if allowed_root not in path.parents or not path.is_file():
            raise ValueError("inbox attachment is unavailable")
        return path

    def attachment_link(self, token: str, inbox_id: str) -> dict:
        path = self.attachment(token, inbox_id)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        grant = self.core.issue_media_grant(str(path), content_type, expires.isoformat())
        return {
            "inbox_id": inbox_id, "filename": path.name, "content_type": content_type,
            "size": path.stat().st_size, "expires_at": expires.isoformat(),
            "url": f"{public_url()}/v2/media/{grant}",
        }

    def capabilities(self, token: str) -> dict:
        self.validate_reader(token)
        return {
            "telegram_intake": True,
            "telegram_attachments": True,
            "production_cards": {"read": True, "create": True, "revise": True},
            "research_pipeline": {
                "available": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
                "google_search_grounding": True,
                "stages": ["research", "factcheck08"],
            },
            "publishing": {
                "formats": ["post", "carousel", "reels"],
                "networks": ["telegram", "instagram", "facebook", "max"],
                "explicit_release_required": True,
                "exact_phrase": "Утверждаю, публикуй",
                "receipt_check": True,
            },
            "external_chatgpt_apps": {
                "instagram_analytics": "Instagram by Windsor.ai (separate connected app)",
                "google_drive": "Google Drive (separate connected app)",
                "note": "These apps are available to the branch separately, not through this MCP server.",
            },
            "not_configured_as_dedicated_connectors": ["TGStat", "Wordstat"],
        }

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
        result = [dict(row) for row in self.core.db.execute(
            "SELECT * FROM content_items ORDER BY slot_date,position"
        )]
        if result or not self.legacy_db_path or not self.legacy_db_path.is_file():
            return result
        db = sqlite3.connect(self.legacy_db_path)
        db.row_factory = sqlite3.Row
        try:
            assets = db.execute(
                """SELECT id,cycle_id,revision,state,input_json,workspace,
                          created_at,updated_at
                   FROM assets ORDER BY updated_at DESC LIMIT 10"""
            ).fetchall()
            remaining_content = 12000
            for row in assets:
                item = dict(row)
                item["source_schema"] = "legacy_live_coordinator"
                item["input"] = json.loads(item.pop("input_json") or "{}")
                item.pop("workspace", None)
                item["decisions"] = [dict(value) for value in db.execute(
                    """SELECT gate,decision,actor,note,created_at FROM decisions
                       WHERE asset_id=? AND revision=? ORDER BY id""",
                    (row["id"], row["revision"]),
                ).fetchall()]
                publication = db.execute(
                    """SELECT slot_id,status,commit_sha,result_json,updated_at
                       FROM publications WHERE asset_id=? AND revision=?""",
                    (row["id"], row["revision"]),
                ).fetchone()
                if publication:
                    item["publication"] = dict(publication)
                item["artifacts"] = []
                if remaining_content > 0:
                    artifacts = db.execute(
                        """SELECT stage,path,status,created_at FROM artifacts
                           WHERE asset_id=? AND revision=? AND status='current'
                           ORDER BY id""",
                        (row["id"], row["revision"]),
                    ).fetchall()
                    legacy_root = self.legacy_db_path.parent.resolve()
                    for artifact in artifacts:
                        value = dict(artifact)
                        path = Path(value.pop("path")).resolve()
                        if legacy_root not in path.parents or not path.is_file():
                            continue
                        try:
                            excerpt = path.read_text(
                                encoding="utf-8", errors="replace"
                            )[:min(4000, remaining_content)]
                        except OSError:
                            continue
                        remaining_content -= len(excerpt)
                        value["content_excerpt"] = excerpt
                        item["artifacts"].append(value)
                        if remaining_content <= 0:
                            break
                result.append(item)
            return result
        finally:
            db.close()

    def granted_media(self, grant: str) -> tuple[Path, str]:
        return self._locked(self._granted_media, grant)

    def _granted_media(self, grant: str) -> tuple[Path, str]:
        row = self.core.resolve_media_grant(grant)
        path = Path(row["file_path"]).resolve()
        roots = [self.storage]
        if self.legacy_db_path:
            roots.append(self.legacy_db_path.parent.resolve())
        if not any(root in path.parents for root in roots) or not path.is_file():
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
                if path in ("/.well-known/oauth-protected-resource",
                            "/.well-known/oauth-protected-resource/mcp"):
                    return self.json_response(200, protected_resource_metadata())
                if path == "/.well-known/oauth-authorization-server":
                    return self.json_response(200, authorization_server_metadata())
                if path == "/oauth/authorize":
                    page = oauth_authorize_page(parse_qs(urlparse(self.path).query))
                    return send_bytes(
                        self, 200, page.encode("utf-8"), "text/html; charset=utf-8",
                        {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'"},
                    )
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
                if path == "/oauth/register":
                    return self.json_response(201, oauth_register(self.body()))
                if path in ("/oauth/authorize", "/oauth/token"):
                    size = int(self.headers.get("Content-Length", "0"))
                    if size > 64 * 1024:
                        raise ValueError("request body too large")
                    form = parse_qs(self.rfile.read(size).decode("utf-8"))
                    if path == "/oauth/authorize":
                        location = oauth_approve(service, form)
                        if str((form.get("response_mode") or [""])[0]) == "json":
                            return self.json_response(200, {"redirect_to": location})
                        self.send_response(303)
                        self.send_header("Location", location)
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    return self.json_response(200, oauth_exchange(form))
                if path == MCP:
                    request = self.body()
                    try:
                        response = mcp_dispatch(service, self.token(), request)
                    except ValueError as exc:
                        if "director token" in str(exc) or "scope denied" in str(exc):
                            return send_oauth_required(self)
                        raise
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
