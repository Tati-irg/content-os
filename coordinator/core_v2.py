#!/usr/bin/env python3
"""Deterministic Content OS v2 domain core.

This module deliberately has no Telegram, LLM or publisher side effects.  It
owns identities, revisions, approvals and per-channel delivery state.  Adapters
may translate human input, but they must address an explicit content item.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import uuid
import secrets


ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
ITEM_STATES = {"draft", "text_review", "visual_review", "ready", "publishing", "published", "blocked", "cancelled"}
CHANNEL_STATES = {"pending", "running", "retry", "succeeded", "failed", "cancelled"}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def valid_id(value: str, label: str) -> str:
    value = str(value).strip()
    if not ID.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


@dataclass(frozen=True)
class PublicationClaim:
    publication_id: str
    item_id: str
    channel: str
    attempt: int
    payload: dict


class CoreV2:
    """SQLite-backed aggregate store with strict item and revision boundaries."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The HTTP bridge uses ThreadingHTTPServer. Access is serialized by the
        # director service, while this flag permits the connection to follow
        # requests across worker threads.
        self.db = sqlite3.connect(
            self.path, isolation_level=None, timeout=30, check_same_thread=False
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self):
        """Make aggregate updates atomic even though the connection autocommits."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    def init(self) -> None:
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS weeks(
          id TEXT PRIMARY KEY, starts_on TEXT NOT NULL, timezone TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('draft','active','closed','cancelled')),
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS content_items(
          id TEXT PRIMARY KEY, week_id TEXT REFERENCES weeks(id), slot_date TEXT NOT NULL,
          position INTEGER NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
          state TEXT NOT NULL CHECK(state IN
            ('draft','text_review','visual_review','ready','publishing','published','blocked','cancelled')),
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          UNIQUE(week_id, slot_date, position));
        CREATE TABLE IF NOT EXISTS text_revisions(
          item_id TEXT NOT NULL REFERENCES content_items(id), revision INTEGER NOT NULL,
          content TEXT NOT NULL, sha256 TEXT NOT NULL, source TEXT NOT NULL,
          created_at TEXT NOT NULL, PRIMARY KEY(item_id,revision));
        CREATE TABLE IF NOT EXISTS visual_revisions(
          item_id TEXT NOT NULL REFERENCES content_items(id), revision INTEGER NOT NULL,
          text_revision INTEGER NOT NULL, manifest_json TEXT NOT NULL, sha256 TEXT NOT NULL,
          created_at TEXT NOT NULL, PRIMARY KEY(item_id,revision),
          FOREIGN KEY(item_id,text_revision) REFERENCES text_revisions(item_id,revision));
        CREATE TABLE IF NOT EXISTS approvals(
          id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES content_items(id),
          scope TEXT NOT NULL CHECK(scope IN ('text','visual','release')),
          text_revision INTEGER NOT NULL, visual_revision INTEGER,
          decision TEXT NOT NULL CHECK(decision IN ('approved','rejected','revoked')),
          actor TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL,
          UNIQUE(item_id,scope,text_revision,visual_revision));
        CREATE UNIQUE INDEX IF NOT EXISTS approvals_exact_revision
          ON approvals(item_id,scope,text_revision,COALESCE(visual_revision,-1));
        CREATE TABLE IF NOT EXISTS publications(
          id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES content_items(id),
          text_revision INTEGER NOT NULL, visual_revision INTEGER,
          payload_json TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
          created_at TEXT NOT NULL,
          FOREIGN KEY(item_id,text_revision) REFERENCES text_revisions(item_id,revision),
          FOREIGN KEY(item_id,visual_revision) REFERENCES visual_revisions(item_id,revision),
          UNIQUE(item_id,text_revision,visual_revision));
        CREATE TABLE IF NOT EXISTS publication_channels(
          publication_id TEXT NOT NULL REFERENCES publications(id), channel TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN
            ('pending','running','retry','succeeded','failed','cancelled')),
          attempts INTEGER NOT NULL DEFAULT 0, available_at TEXT NOT NULL,
          lease_until TEXT, external_id TEXT, public_url TEXT, last_error TEXT,
          updated_at TEXT NOT NULL, PRIMARY KEY(publication_id,channel));
        CREATE INDEX IF NOT EXISTS publication_channels_due
          ON publication_channels(status,available_at);
        CREATE TABLE IF NOT EXISTS inbox_items(
          id TEXT PRIMARY KEY, source TEXT NOT NULL, source_message_id TEXT NOT NULL,
          kind TEXT NOT NULL, text TEXT NOT NULL, attachment_path TEXT,
          status TEXT NOT NULL CHECK(status IN ('new','triaged','linked','archived')),
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          UNIQUE(source,source_message_id));
        CREATE TABLE IF NOT EXISTS inbox_links(
          inbox_id TEXT NOT NULL REFERENCES inbox_items(id),
          item_id TEXT NOT NULL REFERENCES content_items(id), relation TEXT NOT NULL,
          created_at TEXT NOT NULL, PRIMARY KEY(inbox_id,item_id,relation));
        CREATE TABLE IF NOT EXISTS message_bindings(
          transport TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
          item_id TEXT NOT NULL REFERENCES content_items(id), card_kind TEXT NOT NULL,
          text_revision INTEGER, visual_revision INTEGER, created_at TEXT NOT NULL,
          PRIMARY KEY(transport,chat_id,message_id));
        CREATE TABLE IF NOT EXISTS transport_updates(
          transport TEXT NOT NULL, update_id TEXT NOT NULL, status TEXT NOT NULL,
          result_json TEXT NOT NULL, created_at TEXT NOT NULL,
          PRIMARY KEY(transport,update_id));
        CREATE TABLE IF NOT EXISTS director_tokens(
          token_hash TEXT PRIMARY KEY, label TEXT NOT NULL, scopes_json TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('active','revoked')),
          created_at TEXT NOT NULL, expires_at TEXT);
        CREATE TABLE IF NOT EXISTS media_grants(
          token_hash TEXT PRIMARY KEY, file_path TEXT NOT NULL, content_type TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('active','revoked')),
          created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS work_orders(
          id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES content_items(id),
          stage TEXT NOT NULL, input_revision INTEGER,
          status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','retry','failed','cancelled')),
          instruction TEXT NOT NULL, context_json TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
          available_at TEXT NOT NULL, lease_until TEXT, last_error TEXT,
          result_text TEXT, result_sha256 TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          UNIQUE(item_id,stage,input_revision,instruction));
        CREATE INDEX IF NOT EXISTS work_orders_due ON work_orders(status,available_at);
        CREATE TABLE IF NOT EXISTS v2_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, aggregate_type TEXT NOT NULL,
          aggregate_id TEXT NOT NULL, event_type TEXT NOT NULL,
          payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
        """)

    def _event(self, aggregate_type: str, aggregate_id: str, event_type: str, payload: dict) -> None:
        self.db.execute(
            "INSERT INTO v2_events(aggregate_type,aggregate_id,event_type,payload_json,created_at) VALUES(?,?,?,?,?)",
            (aggregate_type, aggregate_id, event_type, canonical_json(payload), utcnow()),
        )

    def create_week(self, week_id: str, starts_on: str, timezone_name: str = "Europe/Moscow") -> dict:
        week_id = valid_id(week_id, "week_id")
        stamp = utcnow()
        self.db.execute(
            "INSERT INTO weeks(id,starts_on,timezone,status,created_at,updated_at) VALUES(?,?,?,'draft',?,?)",
            (week_id, starts_on, timezone_name, stamp, stamp),
        )
        self._event("week", week_id, "week.created", {"starts_on": starts_on, "timezone": timezone_name})
        return self.week(week_id)

    def week(self, week_id: str) -> dict:
        row = self.db.execute("SELECT * FROM weeks WHERE id=?", (week_id,)).fetchone()
        if not row:
            raise ValueError("week not found")
        result = dict(row)
        result["items"] = [dict(x) for x in self.db.execute(
            "SELECT * FROM content_items WHERE week_id=? ORDER BY slot_date,position", (week_id,)
        )]
        return result

    def add_item(self, item_id: str, week_id: str, slot_date: str, position: int,
                 kind: str, title: str) -> dict:
        item_id, week_id = valid_id(item_id, "item_id"), valid_id(week_id, "week_id")
        stamp = utcnow()
        self.db.execute(
            """INSERT INTO content_items(id,week_id,slot_date,position,kind,title,state,created_at,updated_at)
               VALUES(?,?,?,?,?,?,'draft',?,?)""",
            (item_id, week_id, slot_date, int(position), kind.strip(), title.strip(), stamp, stamp),
        )
        self._event("item", item_id, "item.created", {"week_id": week_id, "slot_date": slot_date})
        return self.item(item_id)

    def item(self, item_id: str) -> dict:
        row = self.db.execute("SELECT * FROM content_items WHERE id=?", (item_id,)).fetchone()
        if not row:
            raise ValueError("content item not found")
        result = dict(row)
        for table, key in (("text_revisions", "texts"), ("visual_revisions", "visuals"),
                           ("approvals", "approvals")):
            result[key] = [dict(x) for x in self.db.execute(
                f"SELECT * FROM {table} WHERE item_id=? ORDER BY created_at", (item_id,)
            )]
        return result

    def revise_text(self, item_id: str, content: str, source: str) -> dict:
        valid_id(item_id, "item_id")
        if not self.db.execute("SELECT 1 FROM content_items WHERE id=?", (item_id,)).fetchone():
            raise ValueError("content item not found; explicit item_id is required")
        content = content.strip()
        if not content:
            raise ValueError("text revision is empty")
        with self.transaction():
            revision = self.db.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM text_revisions WHERE item_id=?", (item_id,)
            ).fetchone()[0]
            stamp = utcnow()
            sha = digest_text(content)
            self.db.execute(
                "INSERT INTO text_revisions VALUES(?,?,?,?,?,?)",
                (item_id, revision, content, sha, source, stamp),
            )
            self.db.execute(
                "UPDATE content_items SET state='text_review',updated_at=? WHERE id=?", (stamp, item_id)
            )
            self._event("item", item_id, "text.revised", {"revision": revision, "sha256": sha})
        return {"item_id": item_id, "revision": revision, "sha256": sha}

    def revise_visual(self, item_id: str, text_revision: int, manifest: dict) -> dict:
        self._require_text(item_id, text_revision)
        raw = canonical_json(manifest)
        with self.transaction():
            revision = self.db.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM visual_revisions WHERE item_id=?", (item_id,)
            ).fetchone()[0]
            stamp, sha = utcnow(), digest_text(raw)
            self.db.execute(
                "INSERT INTO visual_revisions VALUES(?,?,?,?,?,?)",
                (item_id, revision, text_revision, raw, sha, stamp),
            )
            self.db.execute(
                "UPDATE content_items SET state='visual_review',updated_at=? WHERE id=?", (stamp, item_id)
            )
            self._event("item", item_id, "visual.revised", {
                "revision": revision, "text_revision": text_revision, "sha256": sha,
            })
        return {"item_id": item_id, "revision": revision, "text_revision": text_revision, "sha256": sha}

    def approve(self, item_id: str, scope: str, text_revision: int, actor: str,
                note: str = "", visual_revision: int | None = None) -> str:
        if scope not in {"text", "visual", "release"}:
            raise ValueError("invalid approval scope")
        self._require_text(item_id, text_revision)
        if scope in {"visual", "release"}:
            self._require_visual(item_id, visual_revision, text_revision)
        approval_id = "ap_" + uuid.uuid4().hex
        self.db.execute(
            """INSERT INTO approvals(id,item_id,scope,text_revision,visual_revision,decision,actor,note,created_at)
               VALUES(?,?,?,?,?,'approved',?,?,?)""",
            (approval_id, item_id, scope, text_revision, visual_revision, actor, note, utcnow()),
        )
        self._event("item", item_id, f"{scope}.approved", {
            "approval_id": approval_id, "text_revision": text_revision,
            "visual_revision": visual_revision, "actor": actor,
        })
        return approval_id

    def reject(self, item_id: str, scope: str, text_revision: int, actor: str,
               note: str, visual_revision: int | None = None) -> str:
        """Record an exact rejection; never infer or rewrite a neighbouring item."""
        if scope not in {"text", "visual", "release"}:
            raise ValueError("invalid approval scope")
        self._require_text(item_id, text_revision)
        if scope in {"visual", "release"}:
            self._require_visual(item_id, visual_revision, text_revision)
        decision_id = "ap_" + uuid.uuid4().hex
        self.db.execute(
            """INSERT INTO approvals(id,item_id,scope,text_revision,visual_revision,decision,actor,note,created_at)
               VALUES(?,?,?,?,?,'rejected',?,?,?)""",
            (decision_id, item_id, scope, text_revision, visual_revision, actor, note, utcnow()),
        )
        self.db.execute(
            "UPDATE content_items SET state='blocked',updated_at=? WHERE id=?", (utcnow(), item_id)
        )
        self._event("item", item_id, f"{scope}.rejected", {
            "decision_id": decision_id, "text_revision": text_revision,
            "visual_revision": visual_revision, "actor": actor, "note": note,
        })
        return decision_id

    def set_item_state(self, item_id: str, state: str, reason: str) -> None:
        """Explicit state transition for adapters; no implicit 'latest item' lookup."""
        if state not in ITEM_STATES:
            raise ValueError("invalid item state")
        current = self.db.execute("SELECT state FROM content_items WHERE id=?", (item_id,)).fetchone()
        if not current:
            raise ValueError("content item not found")
        allowed = {
            "draft": {"text_review", "blocked", "cancelled"},
            "text_review": {"text_review", "visual_review", "blocked", "cancelled"},
            "visual_review": {"visual_review", "ready", "blocked", "cancelled"},
            "ready": {"publishing", "text_review", "visual_review", "blocked", "cancelled"},
            "publishing": {"published", "blocked", "cancelled"},
            "blocked": {"text_review", "visual_review", "ready", "cancelled"},
            "published": set(), "cancelled": set(),
        }
        if state != current["state"] and state not in allowed[current["state"]]:
            raise ValueError(f"forbidden item transition {current['state']} -> {state}")
        self.db.execute("UPDATE content_items SET state=?,updated_at=? WHERE id=?",
                        (state, utcnow(), item_id))
        self._event("item", item_id, "item.state_changed", {
            "from": current["state"], "to": state, "reason": reason,
        })

    def queue_publication(self, publication_id: str, item_id: str, text_revision: int,
                          visual_revision: int | None, channels: list[str], payload: dict,
                          scheduled_for: str | None = None) -> dict:
        publication_id = valid_id(publication_id, "publication_id")
        if not channels or len(set(channels)) != len(channels):
            raise ValueError("channels must be a non-empty unique list")
        self._require_approval(item_id, "text", text_revision, None)
        if visual_revision is not None:
            self._require_visual(item_id, visual_revision, text_revision)
            self._require_approval(item_id, "visual", text_revision, visual_revision)
        self._require_approval(item_id, "release", text_revision, visual_revision)
        channel_contracts = payload.get("channels")
        if not isinstance(channel_contracts, dict) or any(
            not isinstance(channel_contracts.get(channel), dict) for channel in channels
        ):
            raise ValueError("publication payload requires an explicit contract for every channel")
        allowed_assets: set[str] = set()
        if visual_revision is not None:
            row = self.db.execute(
                "SELECT manifest_json FROM visual_revisions WHERE item_id=? AND revision=?",
                (item_id, visual_revision),
            ).fetchone()
            manifest = json.loads(row["manifest_json"])
            assets = manifest.get("files")
            if not isinstance(assets, list) or not all(isinstance(x, str) and x for x in assets):
                raise ValueError("approved visual manifest requires an explicit files list")
            allowed_assets = set(assets)
        for channel in channels:
            contract = channel_contracts[channel]
            media = contract.get("media") or []
            if not isinstance(media, list) or not all(isinstance(x, str) and x for x in media):
                raise ValueError(f"invalid media list for {channel}")
            referenced = set(media)
            if contract.get("cover"):
                referenced.add(str(contract["cover"]))
            if referenced - allowed_assets:
                raise ValueError(f"{channel} payload references media outside approved visual revision")
        raw, stamp = canonical_json(payload), utcnow()
        due = scheduled_for or stamp
        parsed_due = datetime.fromisoformat(due)
        if parsed_due.tzinfo is None:
            raise ValueError("scheduled_for must include an explicit timezone")
        due = parsed_due.astimezone(timezone.utc).isoformat()
        sha = digest_text(raw)
        with self.transaction():
            self.db.execute(
                "INSERT INTO publications VALUES(?,?,?,?,?,?,?)",
                (publication_id, item_id, text_revision, visual_revision, raw, sha, stamp),
            )
            for channel in channels:
                self.db.execute(
                    """INSERT INTO publication_channels
                       (publication_id,channel,status,attempts,available_at,updated_at)
                       VALUES(?,?,'pending',0,?,?)""",
                    (publication_id, valid_id(channel, "channel"), due, stamp),
                )
            self.db.execute(
                "UPDATE content_items SET state='publishing',updated_at=? WHERE id=?", (stamp, item_id)
            )
            self._event("publication", publication_id, "publication.queued", {
                "item_id": item_id, "channels": channels, "payload_sha256": sha,
            })
        return self.publication(publication_id)

    def due_channels(self, at: str | None = None, limit: int = 20) -> list[dict]:
        """Return only due, non-successful channels; workers claim them separately."""
        parsed = datetime.fromisoformat(at or utcnow())
        if parsed.tzinfo is None:
            raise ValueError("at must include an explicit timezone")
        stamp = parsed.astimezone(timezone.utc).isoformat()
        return [dict(row) for row in self.db.execute(
            """SELECT pc.*,p.item_id,p.text_revision,p.visual_revision
               FROM publication_channels pc JOIN publications p ON p.id=pc.publication_id
               WHERE pc.status IN ('pending','retry') AND pc.available_at<=?
               ORDER BY pc.available_at,pc.publication_id,pc.channel LIMIT ?""",
            (stamp, int(limit)),
        )]

    def claim_channel(self, publication_id: str, channel: str,
                      lease_seconds: int = 300) -> PublicationClaim | None:
        row = self.db.execute(
            """SELECT pc.*,p.item_id,p.payload_json FROM publication_channels pc
               JOIN publications p ON p.id=pc.publication_id
               WHERE pc.publication_id=? AND pc.channel=?""", (publication_id, channel)
        ).fetchone()
        if not row:
            raise ValueError("publication channel not found")
        if row["status"] == "succeeded":
            return None
        if row["status"] not in {"pending", "retry"}:
            raise ValueError(f"publication channel is {row['status']}")
        attempt = int(row["attempts"]) + 1
        from datetime import timedelta
        lease = (datetime.now(timezone.utc) + timedelta(seconds=int(lease_seconds))).isoformat()
        self.db.execute(
            """UPDATE publication_channels SET status='running',attempts=?,lease_until=?,updated_at=?
               WHERE publication_id=? AND channel=?""",
            (attempt, lease, utcnow(), publication_id, channel),
        )
        return PublicationClaim(publication_id, row["item_id"], channel, attempt,
                                json.loads(row["payload_json"]))

    def finish_channel(self, publication_id: str, channel: str, succeeded: bool,
                       external_id: str | None = None, public_url: str | None = None,
                       error: str | None = None, retryable: bool = True) -> dict:
        row = self.db.execute(
            "SELECT * FROM publication_channels WHERE publication_id=? AND channel=?",
            (publication_id, channel),
        ).fetchone()
        if not row:
            raise ValueError("publication channel not found")
        if row["status"] == "succeeded":
            return dict(row)
        if row["status"] != "running":
            raise ValueError("publication channel was not claimed")
        status = "succeeded" if succeeded else ("retry" if retryable else "failed")
        stamp = utcnow()
        self.db.execute(
            """UPDATE publication_channels SET status=?,external_id=?,public_url=?,last_error=?,
               lease_until=NULL,updated_at=?
               WHERE publication_id=? AND channel=?""",
            (status, external_id, public_url, None if succeeded else (error or "unknown error"),
             stamp, publication_id, channel),
        )
        self._event("publication", publication_id, f"channel.{status}", {
            "channel": channel, "external_id": external_id, "public_url": public_url,
            "error": None if succeeded else error,
        })
        states = [x[0] for x in self.db.execute(
            "SELECT status FROM publication_channels WHERE publication_id=?", (publication_id,)
        )]
        if states and all(x == "succeeded" for x in states):
            item_id = self.db.execute(
                "SELECT item_id FROM publications WHERE id=?", (publication_id,)
            ).fetchone()[0]
            self.db.execute(
                "UPDATE content_items SET state='published',updated_at=? WHERE id=?", (stamp, item_id)
            )
            self._event("item", item_id, "item.published", {"publication_id": publication_id})
        return dict(self.db.execute(
            "SELECT * FROM publication_channels WHERE publication_id=? AND channel=?",
            (publication_id, channel),
        ).fetchone())

    def recover_expired_channels(self, at: str | None = None) -> int:
        parsed = datetime.fromisoformat(at or utcnow())
        if parsed.tzinfo is None:
            raise ValueError("at must include an explicit timezone")
        stamp = parsed.astimezone(timezone.utc).isoformat()
        rows = self.db.execute(
            """SELECT publication_id,channel FROM publication_channels
               WHERE status='running' AND (lease_until IS NULL OR lease_until<=?)""", (stamp,)
        ).fetchall()
        for row in rows:
            self.db.execute(
                """UPDATE publication_channels SET status='retry',lease_until=NULL,
                   last_error='worker lease expired',updated_at=?
                   WHERE publication_id=? AND channel=?""",
                (stamp, row["publication_id"], row["channel"]),
            )
            self._event("publication", row["publication_id"], "channel.lease_expired",
                        {"channel": row["channel"]})
        return len(rows)

    def finish_unconfigured_channel(self, publication_id: str, channel: str) -> dict:
        """A missing adapter is a durable failure, never a silent SKIP."""
        row = self.db.execute(
            "SELECT * FROM publication_channels WHERE publication_id=? AND channel=?",
            (publication_id, channel),
        ).fetchone()
        if not row:
            raise ValueError("publication channel not found")
        if row["status"] == "succeeded":
            return dict(row)
        self.db.execute(
            """UPDATE publication_channels SET status='failed',
               last_error='publisher adapter is not configured',lease_until=NULL,updated_at=?
               WHERE publication_id=? AND channel=?""",
            (utcnow(), publication_id, channel),
        )
        self._event("publication", publication_id, "channel.failed", {
            "channel": channel, "error": "publisher adapter is not configured",
        })
        return dict(self.db.execute(
            "SELECT * FROM publication_channels WHERE publication_id=? AND channel=?",
            (publication_id, channel),
        ).fetchone())

    def publication(self, publication_id: str) -> dict:
        row = self.db.execute("SELECT * FROM publications WHERE id=?", (publication_id,)).fetchone()
        if not row:
            raise ValueError("publication not found")
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        result["channels"] = [dict(x) for x in self.db.execute(
            "SELECT * FROM publication_channels WHERE publication_id=? ORDER BY channel",
            (publication_id,),
        )]
        return result

    def save_inbox(self, inbox_id: str, source: str, source_message_id: str,
                   kind: str, text: str = "", attachment_path: str | None = None) -> dict:
        inbox_id = valid_id(inbox_id, "inbox_id")
        stamp = utcnow()
        self.db.execute(
            """INSERT INTO inbox_items VALUES(?,?,?,?,?,?,'new',?,?)""",
            (inbox_id, source, source_message_id, kind, text, attachment_path, stamp, stamp),
        )
        self._event("inbox", inbox_id, "inbox.saved", {"kind": kind, "has_attachment": bool(attachment_path)})
        return dict(self.db.execute("SELECT * FROM inbox_items WHERE id=?", (inbox_id,)).fetchone())

    def inbox(self, statuses: tuple[str, ...] = ("new",), limit: int = 100) -> list[dict]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        return [dict(row) for row in self.db.execute(
            f"SELECT * FROM inbox_items WHERE status IN ({placeholders}) ORDER BY created_at LIMIT ?",
            (*statuses, int(limit)),
        )]

    def triage_inbox(self, inbox_id: str, status: str) -> dict:
        if status not in {"triaged", "archived"}:
            raise ValueError("invalid inbox triage status")
        row = self.db.execute("SELECT * FROM inbox_items WHERE id=?", (inbox_id,)).fetchone()
        if not row:
            raise ValueError("inbox item not found")
        self.db.execute("UPDATE inbox_items SET status=?,updated_at=? WHERE id=?",
                        (status, utcnow(), inbox_id))
        self._event("inbox", inbox_id, f"inbox.{status}", {})
        return dict(self.db.execute("SELECT * FROM inbox_items WHERE id=?", (inbox_id,)).fetchone())

    def issue_director_token(self, label: str, scopes: list[str], expires_at: str | None = None) -> str:
        allowed = {"inbox:read", "inbox:write", "items:read", "items:write",
                   "files:read", "release:write"}
        if not scopes or set(scopes) - allowed:
            raise ValueError("invalid director token scopes")
        if expires_at:
            parsed = datetime.fromisoformat(expires_at)
            if parsed.tzinfo is None:
                raise ValueError("token expiration must include timezone")
            expires_at = parsed.astimezone(timezone.utc).isoformat()
        raw = secrets.token_urlsafe(32)
        token_hash = digest_text(raw)
        self.db.execute(
            "INSERT INTO director_tokens VALUES(?,?,?,'active',?,?)",
            (token_hash, label, canonical_json(sorted(set(scopes))), utcnow(), expires_at),
        )
        return raw

    def authorize_director(self, token: str, required_scope: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM director_tokens WHERE token_hash=? AND status='active'",
            (digest_text(token),),
        ).fetchone()
        if not row:
            raise ValueError("invalid director token")
        if row["expires_at"] and datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            raise ValueError("director token expired")
        scopes = json.loads(row["scopes_json"])
        if required_scope not in scopes:
            raise ValueError("director token scope denied")
        result = dict(row); result["scopes"] = scopes; result.pop("scopes_json")
        return result

    def revoke_director_token(self, token: str) -> None:
        self.db.execute("UPDATE director_tokens SET status='revoked' WHERE token_hash=?",
                        (digest_text(token),))

    def issue_media_grant(self, file_path: str, content_type: str,
                          expires_at: str) -> str:
        parsed = datetime.fromisoformat(expires_at)
        if parsed.tzinfo is None:
            raise ValueError("media grant expiration must include timezone")
        expires = parsed.astimezone(timezone.utc)
        if expires <= datetime.now(timezone.utc):
            raise ValueError("media grant expiration must be in the future")
        raw = secrets.token_urlsafe(32)
        self.db.execute(
            "INSERT INTO media_grants VALUES(?,?,?,'active',?,?)",
            (digest_text(raw), file_path, content_type, utcnow(), expires.isoformat()),
        )
        return raw

    def resolve_media_grant(self, token: str) -> dict:
        row = self.db.execute(
            "SELECT * FROM media_grants WHERE token_hash=? AND status='active'",
            (digest_text(token),),
        ).fetchone()
        if not row:
            raise ValueError("media grant not found")
        if datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            raise ValueError("media grant expired")
        return dict(row)

    def queue_work(self, work_id: str, item_id: str, stage: str, instruction: str,
                   context: dict, input_revision: int | None = None,
                   max_attempts: int = 3) -> dict:
        """Queue one bounded AI/renderer task for exactly one content item."""
        work_id = valid_id(work_id, "work_id")
        if not self.db.execute("SELECT 1 FROM content_items WHERE id=?", (item_id,)).fetchone():
            raise ValueError("content item not found")
        if input_revision is not None:
            self._require_text(item_id, input_revision)
        if set(context) - {"source_ids", "facts", "voice_rules", "format_rules", "prior_result"}:
            raise ValueError("work context contains an unbounded or unsupported field")
        if "week" in context or "all_materials" in context or "workflow_history" in context:
            raise ValueError("whole-week context is forbidden for item work")
        if not instruction.strip():
            raise ValueError("work instruction is empty")
        stamp = utcnow()
        self.db.execute(
            """INSERT INTO work_orders
               (id,item_id,stage,input_revision,status,instruction,context_json,attempts,max_attempts,
                available_at,created_at,updated_at)
               VALUES(?,?,?,?,'queued',?,?,0,?,?,?,?)""",
            (work_id, item_id, stage, input_revision, instruction.strip(), canonical_json(context),
             int(max_attempts), stamp, stamp, stamp),
        )
        self._event("work", work_id, "work.queued", {
            "item_id": item_id, "stage": stage, "input_revision": input_revision,
        })
        return self.work(work_id)

    def work(self, work_id: str) -> dict:
        row = self.db.execute("SELECT * FROM work_orders WHERE id=?", (work_id,)).fetchone()
        if not row:
            raise ValueError("work order not found")
        result = dict(row)
        result["context"] = json.loads(result.pop("context_json"))
        return result

    def claim_work(self, work_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM work_orders WHERE id=?", (work_id,)).fetchone()
        if not row:
            raise ValueError("work order not found")
        if row["status"] == "succeeded":
            return None
        if row["status"] not in {"queued", "retry"}:
            raise ValueError(f"work order is {row['status']}")
        attempts = int(row["attempts"]) + 1
        if attempts > int(row["max_attempts"]):
            self.db.execute("UPDATE work_orders SET status='failed',updated_at=? WHERE id=?",
                            (utcnow(), work_id))
            raise ValueError("work order exhausted its attempts")
        self.db.execute(
            "UPDATE work_orders SET status='running',attempts=?,updated_at=? WHERE id=?",
            (attempts, utcnow(), work_id),
        )
        return self.work(work_id)

    def finish_work(self, work_id: str, result: str | None = None,
                    error: str | None = None, retryable: bool = True) -> dict:
        row = self.db.execute("SELECT * FROM work_orders WHERE id=?", (work_id,)).fetchone()
        if not row or row["status"] != "running":
            raise ValueError("work order was not claimed")
        if error is None:
            content = (result or "").strip()
            if not content:
                raise ValueError("successful work result is empty")
            status, sha, failure = "succeeded", digest_text(content), None
        else:
            content, sha = None, None
            status = "retry" if retryable and int(row["attempts"]) < int(row["max_attempts"]) else "failed"
            failure = error[:1000]
        self.db.execute(
            """UPDATE work_orders SET status=?,result_text=?,result_sha256=?,last_error=?,updated_at=?
               WHERE id=?""", (status, content, sha, failure, utcnow(), work_id)
        )
        self._event("work", work_id, f"work.{status}", {
            "item_id": row["item_id"], "stage": row["stage"], "sha256": sha, "error": failure,
        })
        return self.work(work_id)

    def bind_message(self, transport: str, chat_id: str, message_id: str, item_id: str,
                     card_kind: str, text_revision: int | None = None,
                     visual_revision: int | None = None) -> None:
        if not self.db.execute("SELECT 1 FROM content_items WHERE id=?", (item_id,)).fetchone():
            raise ValueError("content item not found")
        if text_revision is not None:
            self._require_text(item_id, text_revision)
        if visual_revision is not None:
            self._require_visual(item_id, visual_revision, int(text_revision or 0))
        self.db.execute(
            "INSERT INTO message_bindings VALUES(?,?,?,?,?,?,?,?)",
            (transport, str(chat_id), str(message_id), item_id, card_kind,
             text_revision, visual_revision, utcnow()),
        )

    def resolve_reply(self, transport: str, chat_id: str, reply_to_message_id: str) -> dict:
        row = self.db.execute(
            """SELECT * FROM message_bindings
               WHERE transport=? AND chat_id=? AND message_id=?""",
            (transport, str(chat_id), str(reply_to_message_id)),
        ).fetchone()
        if not row:
            raise ValueError("reply is not attached to a Content OS material card")
        return dict(row)

    def update_result(self, transport: str, update_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM transport_updates WHERE transport=? AND update_id=?",
            (transport, str(update_id)),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["result"] = json.loads(result.pop("result_json"))
        return result

    def record_update(self, transport: str, update_id: str, status: str, result: dict) -> None:
        self.db.execute(
            "INSERT INTO transport_updates VALUES(?,?,?,?,?)",
            (transport, str(update_id), status, canonical_json(result), utcnow()),
        )

    def link_inbox(self, inbox_id: str, item_id: str, relation: str) -> None:
        if not self.db.execute("SELECT 1 FROM content_items WHERE id=?", (item_id,)).fetchone():
            raise ValueError("content item not found; inbox cannot be linked implicitly")
        stamp = utcnow()
        self.db.execute(
            "INSERT INTO inbox_links VALUES(?,?,?,?)", (inbox_id, item_id, relation, stamp)
        )
        self.db.execute("UPDATE inbox_items SET status='linked',updated_at=? WHERE id=?", (stamp, inbox_id))
        self._event("inbox", inbox_id, "inbox.linked", {"item_id": item_id, "relation": relation})

    def _require_text(self, item_id: str, revision: int) -> sqlite3.Row:
        row = self.db.execute(
            "SELECT * FROM text_revisions WHERE item_id=? AND revision=?", (item_id, revision)
        ).fetchone()
        if not row:
            raise ValueError("text revision does not belong to this item")
        return row

    def _require_visual(self, item_id: str, revision: int | None,
                        text_revision: int) -> sqlite3.Row:
        if revision is None:
            raise ValueError("visual revision is required")
        row = self.db.execute(
            """SELECT * FROM visual_revisions
               WHERE item_id=? AND revision=? AND text_revision=?""",
            (item_id, revision, text_revision),
        ).fetchone()
        if not row:
            raise ValueError("visual revision does not belong to this text revision")
        return row

    def _require_approval(self, item_id: str, scope: str, text_revision: int,
                          visual_revision: int | None) -> sqlite3.Row:
        if visual_revision is None:
            row = self.db.execute(
                """SELECT * FROM approvals WHERE item_id=? AND scope=? AND text_revision=?
                   AND visual_revision IS NULL AND decision='approved' ORDER BY created_at DESC LIMIT 1""",
                (item_id, scope, text_revision),
            ).fetchone()
        else:
            row = self.db.execute(
                """SELECT * FROM approvals WHERE item_id=? AND scope=? AND text_revision=?
                   AND visual_revision=? AND decision='approved' ORDER BY created_at DESC LIMIT 1""",
                (item_id, scope, text_revision, visual_revision),
            ).fetchone()
        if not row:
            raise ValueError(f"exact {scope} approval is missing")
        return row
