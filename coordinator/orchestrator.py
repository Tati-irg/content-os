#!/usr/bin/env python3
"""Durable Content OS orchestration with explicit, guarded publication release."""
from __future__ import annotations

import argparse
import base64
import html
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import re
import secrets

try:
    from visual_production import produce_visuals
    from github_release import queue_autopost, queue_autopost_bundle
except ModuleNotFoundError:  # package import in tests
    from .visual_production import produce_visuals
    from .github_release import queue_autopost, queue_autopost_bundle

STAGES = ("research", "gate_research", "plan06", "gate1", "text07", "factcheck08", "text07_final",
          "gate_text", "visual09", "audit", "package", "gate2", "release")
GATES = {"gate_research", "gate1", "gate_text", "gate2", "release"}
LABELS = {"plan06": "[06 PLAN]", "text07": "[07 TEXT]", "text07_final": "[07 TEXT]",
          "factcheck08": "[08 FACTCHECK]", "visual09": "[09 VISUAL]"}


def now():
    return datetime.now(timezone.utc).isoformat()


def emit(value):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


class Orchestrator:
    def __init__(self, root: Path, config: Path | None = None):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "orchestrator.sqlite3"
        self.config = {}
        if config:
            self.config = json.loads(config.read_text(encoding="utf-8"))
        elif (self.root / "config.json").exists():
            self.config = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
        self.db = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")

    def init(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS assets(
          id TEXT PRIMARY KEY, cycle_id TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
          state TEXT NOT NULL, factcheck_required INTEGER NOT NULL, workspace TEXT NOT NULL,
          input_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT NOT NULL REFERENCES assets(id),
          revision INTEGER NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL,
          idempotency_key TEXT NOT NULL UNIQUE, attempts INTEGER NOT NULL DEFAULT 0,
          max_attempts INTEGER NOT NULL DEFAULT 3, available_at TEXT NOT NULL,
          lease_owner TEXT, lease_until TEXT, last_error TEXT, created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL, UNIQUE(asset_id, revision, stage));
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT, revision INTEGER,
          type TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifacts(
          id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT NOT NULL, revision INTEGER NOT NULL,
          stage TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL,
          created_at TEXT NOT NULL, UNIQUE(asset_id, revision, stage));
        CREATE TABLE IF NOT EXISTS decisions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT NOT NULL, revision INTEGER NOT NULL,
          gate TEXT NOT NULL, decision TEXT NOT NULL, actor TEXT NOT NULL, note TEXT NOT NULL,
          created_at TEXT NOT NULL, UNIQUE(asset_id, revision, gate));
        CREATE TABLE IF NOT EXISTS telegram_deliveries(
          event_id INTEGER NOT NULL, part INTEGER NOT NULL, chat_id TEXT NOT NULL,
          thread_id INTEGER, status TEXT NOT NULL, message_id INTEGER, last_error TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          PRIMARY KEY(event_id,part));
        CREATE TABLE IF NOT EXISTS telegram_updates(
          update_id INTEGER PRIMARY KEY, status TEXT NOT NULL, reason TEXT,
          created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS telegram_media(
          update_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
          media_group_id TEXT, kind TEXT NOT NULL, telegram_file_id TEXT NOT NULL,
          local_path TEXT NOT NULL, caption TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ai_usage(
          id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT, revision INTEGER,
          stage TEXT NOT NULL, model TEXT NOT NULL, prompt_tokens INTEGER NOT NULL DEFAULT 0,
          output_tokens INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0,
          cached_tokens INTEGER NOT NULL DEFAULT 0, thinking_tokens INTEGER NOT NULL DEFAULT 0,
          search_queries INTEGER NOT NULL DEFAULT 0, estimated_usd REAL,
          created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS publications(
          asset_id TEXT NOT NULL, revision INTEGER NOT NULL, slot_id TEXT NOT NULL UNIQUE,
          status TEXT NOT NULL, commit_sha TEXT, result_json TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          PRIMARY KEY(asset_id,revision));
        CREATE TABLE IF NOT EXISTS editorial_inbox(
          update_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
          thread_id INTEGER, topic TEXT NOT NULL, kind TEXT NOT NULL,
          text TEXT NOT NULL, local_path TEXT, status TEXT NOT NULL,
          metadata_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS director_exports(
          token TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL,
          expires_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        self.event(None, None, "system.initialized", {"database": str(self.db_path)})

    def event(self, asset, revision, kind, payload):
        stamp = now()
        cursor = self.db.execute("INSERT INTO events(asset_id,revision,type,payload_json,created_at) VALUES(?,?,?,?,?)",
                        (asset, revision, kind, json.dumps(payload, ensure_ascii=False), stamp))
        notify = {"at": stamp, "asset_id": asset, "revision": revision, "event": kind, **payload}
        notifier = self.config.get("notifier", {"type": "stdout"})
        if notifier.get("type") == "jsonl":
            path = Path(notifier["path"])
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(notify, ensure_ascii=False) + "\n")
        elif notifier.get("type") == "command":
            subprocess.run(notifier["command"], input=json.dumps(notify), text=True,
                           shell=isinstance(notifier["command"], str), check=False)
        if self.telegram_enabled:
            try:
                self.telegram_deliver(cursor.lastrowid, notify)
            except (OSError, ValueError, urllib.error.URLError) as exc:
                # Telegram delivery is an output channel, not part of content production.
                # A temporary network failure must never roll back or kill the workflow.
                print(f"Telegram delivery deferred for event {cursor.lastrowid}: {exc}",
                      file=sys.stderr, flush=True)

    def record_ai_usage(self, asset, revision, stage, model, usage):
        """Persist one successful Gemini call for later budget analysis."""
        prompt = int(usage.get("promptTokenCount") or 0)
        output = int(usage.get("candidatesTokenCount") or 0)
        total = int(usage.get("totalTokenCount") or (prompt + output))
        cached = int(usage.get("cachedContentTokenCount") or 0)
        thinking = int(usage.get("thoughtsTokenCount") or 0)
        searches = int(usage.get("webSearchQueryCount") or 0)
        estimated = None
        raw_prices = os.environ.get("GEMINI_PRICING_USD_PER_MILLION", "").strip()
        if raw_prices:
            try:
                prices = json.loads(raw_prices).get(model, {})
                estimated = (
                    prompt * float(prices.get("input", 0))
                    + output * float(prices.get("output", 0))
                    + searches * 1_000_000 * float(prices.get("search", 0))
                ) / 1_000_000
            except (ValueError, TypeError, AttributeError):
                estimated = None
        self.db.execute(
            """INSERT INTO ai_usage(asset_id,revision,stage,model,prompt_tokens,output_tokens,
               total_tokens,cached_tokens,thinking_tokens,search_queries,estimated_usd,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (asset, revision, stage, model, prompt, output, total, cached, thinking,
             searches, estimated, now()),
        )

    def ai_usage_summary(self, days=30):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        return [dict(row) for row in self.db.execute(
            """SELECT stage,model,COUNT(*) AS calls,SUM(prompt_tokens) AS prompt_tokens,
               SUM(output_tokens) AS output_tokens,SUM(total_tokens) AS total_tokens,
               SUM(search_queries) AS search_queries,SUM(estimated_usd) AS estimated_usd
               FROM ai_usage WHERE created_at>=? GROUP BY stage,model ORDER BY stage,model""",
            (cutoff,),
        ).fetchall()]

    def ai_usage_report(self, days=30):
        rows = self.ai_usage_summary(days)
        if not rows:
            return "📊 Журнал расходов пока пуст. Учёт начинается с последнего обновления системы."
        calls = sum(int(row["calls"] or 0) for row in rows)
        tokens = sum(int(row["total_tokens"] or 0) for row in rows)
        searches = sum(int(row["search_queries"] or 0) for row in rows)
        known_cost = sum(float(row["estimated_usd"] or 0) for row in rows)
        lines = [f"📊 Расход Gemini за последние {days} дней:",
                 f"• запросов: {calls}", f"• токенов: {tokens:,}".replace(",", " "),
                 f"• поисковых запросов: {searches}"]
        if any(row["estimated_usd"] is not None for row in rows):
            lines.append(f"• расчётная стоимость: ${known_cost:.4f}")
        lines.append("\nПо этапам:")
        for row in rows:
            lines.append(
                f"• {row['stage']}: {row['calls']} запр., "
                f"{int(row['total_tokens'] or 0):,} токенов".replace(",", " ")
            )
        return "\n".join(lines)

    @property
    def telegram_enabled(self):
        return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and self.telegram_chat_id)

    @property
    def hybrid_director(self):
        return bool(self.config.get("hybrid_director"))

    @property
    def telegram_chat_id(self):
        return os.environ.get("TELEGRAM_CONTROL_CHAT_ID") or str(self.config.get("telegram", {}).get("control_chat_id", ""))

    def telegram_call(self, method, values=None):
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required")
        url = f"https://api.telegram.org/bot{token}/{method}"
        encoded = urllib.parse.urlencode(values or {})
        if method == "getUpdates":
            request = urllib.request.Request(
                f"{url}?{encoded}" if encoded else url,
                headers={"User-Agent": "ContentOS/1.0", "Connection": "close"},
                method="GET",
            )
        else:
            request = urllib.request.Request(
                url, data=encoded.encode(),
                headers={"User-Agent": "ContentOS/1.0", "Connection": "close"},
            )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            # Telegram's description is safe to log; never include the token-bearing URL.
            description = ""
            try:
                body = json.loads(exc.read())
                description = str(body.get("description", ""))[:300]
            except (ValueError, UnicodeDecodeError):
                pass
            suffix = f": {description}" if description else ""
            raise ValueError(f"Telegram API {method} failed with HTTP {exc.code}{suffix}") from None
        except urllib.error.URLError as exc:
            raise ValueError(f"Telegram API {method} unavailable: {exc.reason}") from None
        if not result.get("ok"):
            raise ValueError(f"Telegram API {method} rejected the request")
        return result.get("result")

    def telegram_send_photo(self, path: Path, thread=None, caption=""):
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required")
        boundary = "ContentOS" + uuid.uuid4().hex
        fields = {"chat_id": self.telegram_chat_id, "caption": caption[:900]}
        if thread is not None:
            fields["message_thread_id"] = str(thread)
        chunks = []
        for key, value in fields.items():
            chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n").encode())
        chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{path.name}\"\r\nContent-Type: image/png\r\n\r\n").encode())
        chunks.extend([path.read_bytes(), f"\r\n--{boundary}--\r\n".encode()])
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(chunks),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                result = json.loads(response.read())
        except (urllib.error.HTTPError, urllib.error.URLError):
            raise ValueError("Не удалось отправить изображение в Telegram") from None
        if not result.get("ok"):
            raise ValueError("Telegram не принял изображение")
        return result.get("result")

    def ensure_telegram_topic(self, key: str, name: str, intro: str = ""):
        """Create a missing forum topic once and persist its ID across Railway deploys."""
        telegram = self.config.setdefault("telegram", {})
        topics = telegram.setdefault("topics", {})
        if topics.get(key):
            return int(topics[key])
        result = self.telegram_call("createForumTopic", {
            "chat_id": self.telegram_chat_id, "name": name,
        })
        thread_id = int((result or {}).get("message_thread_id") or 0)
        if not thread_id:
            raise ValueError(f"Telegram не создал тему «{name}»")
        topics[key] = thread_id
        (self.root / "telegram_topics.json").write_text(
            json.dumps(topics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            self.telegram_call("sendMessage", {
                "chat_id": self.telegram_chat_id,
                "message_thread_id": str(thread_id),
                "text": intro or f"✅ Тема «{name}» готова.",
            })
        except ValueError:
            pass
        return thread_id

    def telegram_topic(self, event):
        if event.get("event") == "reels.recording_packet":
            key = "reels_scripts"
            topics = self.config.get("telegram", {}).get("topics", {})
            return topics.get(key), key
        if event.get("event") == "reading.card":
            key = "reading"
            topics = self.config.get("telegram", {}).get("topics", {})
            return topics.get(key), key
        stage = event.get("stage") or event.get("gate")
        if stage == "gate_research":
            key = "research"
        elif stage in GATES:
            key = "decisions"
        elif stage in ("text07", "text07_final"):
            key = "text07"
            asset = str(event.get("asset_id") or "")
            if asset:
                row = self.db.execute(
                    "SELECT input_json FROM assets WHERE id=?", (asset,)
                ).fetchone()
                if row:
                    payload = json.loads(row["input_json"])
                    if payload.get("content_kind") == "urgent_reels":
                        key = "reels_scripts"
        elif stage in ("audit", "package"):
            key = "publication/gates"
        else:
            key = stage or "publication/gates"
        topics = self.config.get("telegram", {}).get("topics", {})
        return topics.get(key), key

    def save_editorial_inbox(self, update_id, message_id, thread_id, topic, kind,
                              text="", local_path=None, metadata=None):
        """Persist an exact Telegram intake item without starting production."""
        stamp = now()
        self.db.execute(
            """INSERT OR IGNORE INTO editorial_inbox
               (update_id,message_id,thread_id,topic,kind,text,local_path,status,
                metadata_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,'waiting_director',?,?,?)""",
            (int(update_id), int(message_id or 0), thread_id, topic or "research", kind,
             str(text or "").strip(), str(local_path) if local_path else None,
             json.dumps(metadata or {}, ensure_ascii=False), stamp, stamp),
        )
        return {"id": f"inbox-{update_id}", "revision": 0,
                "state": "waiting_director", "update_id": int(update_id)}

    def create_director_export(self):
        """Create a private, time-limited link to the accumulated director inbox."""
        public_url = os.environ.get("CONTENT_OS_PUBLIC_URL", "").strip().rstrip("/")
        if not public_url:
            domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip().strip("/")
            if domain:
                public_url = "https://" + domain
        if not public_url:
            raise ValueError("Защищённый мост ещё не получил публичный адрес Railway")
        token = secrets.token_urlsafe(32)
        created = datetime.now(timezone.utc)
        expires = created + timedelta(hours=24)
        self.db.execute(
            "INSERT INTO director_exports(token,status,created_at,expires_at) VALUES(?,'active',?,?)",
            (token, created.isoformat(), expires.isoformat()),
        )
        return f"{public_url}/director/{token}"

    def telegram_save_inbox_media(self, update_id, message, media, topic="research"):
        kind, item = media
        file_id = item.get("file_id")
        if not file_id:
            raise ValueError("У файла нет идентификатора Telegram")
        payload, remote_suffix = self.telegram_download(file_id, max_bytes=100 * 1024 * 1024)
        original = Path(str(item.get("file_name") or "")).suffix.lower()
        suffix = original or remote_suffix or (".jpg" if kind == "photo" else ".bin")
        target_dir = self.root / "intake" / "editorial"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"telegram-{update_id}{suffix}"
        target.write_bytes(payload)
        caption = str(message.get("caption") or "").strip()
        return self.save_editorial_inbox(
            update_id, message.get("message_id"), message.get("message_thread_id"),
            topic, kind, caption, target,
            {"file_name": item.get("file_name"), "mime_type": item.get("mime_type"),
             "media_group_id": message.get("media_group_id"), "telegram_file_id": file_id},
        )

    def telegram_transcribe_voice(self, voice):
        file_info = self.telegram_call("getFile", {"file_id": voice["file_id"]})
        file_path = file_info.get("file_path")
        if not file_path:
            raise ValueError("Telegram не вернул голосовой файл")
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        url = f"https://api.telegram.org/file/bot{token}/{file_path}"
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                audio = response.read(20 * 1024 * 1024 + 1)
        except (urllib.error.HTTPError, urllib.error.URLError):
            raise ValueError("Не удалось скачать голосовое из Telegram") from None
        if len(audio) > 20 * 1024 * 1024:
            raise ValueError("Голосовое слишком большое")
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise ValueError("Не подключена расшифровка голосовых")
        model = os.environ.get("GEMINI_MODEL_CHEAP", "gemini-3.1-flash-lite")
        endpoint = os.environ.get("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        api_url = f"{endpoint}/models/{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(key)}"
        mime = voice.get("mime_type") or "audio/ogg"
        body = {"contents": [{"parts": [
            {"text": "Точно расшифруй голосовое Таты на русском. Верни только текст правок, без комментариев."},
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(audio).decode("ascii")}},
        ]}]}
        request = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                result = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise ValueError(f"Не удалось расшифровать голосовое: Google HTTP {exc.code}") from None
        parts = (((result.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        transcript = "\n".join(x.get("text", "") for x in parts if x.get("text")).strip()
        if not transcript:
            raise ValueError("Не удалось распознать речь в голосовом")
        return transcript

    @staticmethod
    def reels_blocks(content):
        """Return only approved day blocks that contain a Reels assignment."""
        human = content.split("ТЕХНИЧЕСКОЕ ПРИЛОЖЕНИЕ", 1)[0]
        blocks = [item.strip() for item in re.split(
            r"(?=^\s*(?:#{1,4}\s*)?ДЕНЬ\s*\d+\b)",
            human, flags=re.MULTILINE | re.IGNORECASE,
        ) if item.strip()]
        return [item for item in blocks if re.search(r"(?i)\bReels\b|\bрилс\w*\b", item)]

    def current_reels_scripts(self, asset, revision):
        for stage in ("text07_final", "text07"):
            row = self.db.execute(
                """SELECT path FROM artifacts WHERE asset_id=? AND revision=?
                   AND stage=? AND status='current' ORDER BY id DESC LIMIT 1""",
                (asset, revision, stage),
            ).fetchone()
            if row and Path(row["path"]).is_file():
                blocks = self.reels_blocks(Path(row["path"]).read_text(encoding="utf-8"))
                if blocks:
                    return blocks
        return []

    def emit_reels_recording_packet(self, asset, revision):
        scripts = self.current_reels_scripts(asset, revision)
        if scripts:
            self.event(asset, revision, "reels.recording_packet", {
                "stage": "text07", "scripts": scripts,
            })
        return len(scripts)

    @staticmethod
    def select_reels_script(scripts, caption):
        """Select one script only when the upload identifies it unambiguously."""
        if len(scripts) == 1:
            return scripts[0]
        day = re.search(r"(?i)\bден(?:ь|я)\s*[:№#-]?\s*(\d{1,2})\b", str(caption or ""))
        if day:
            number = day.group(1)
            matches = [item for item in scripts if re.search(
                rf"(?im)^\s*(?:#{{1,4}}\s*)?ДЕНЬ\s*{re.escape(number)}\b", item
            )]
            if len(matches) == 1:
                return matches[0]
        return None

    def analyze_reels_video(self, path, mime, caption=""):
        """Transcribe a ready Reels video and compare it with the current approved script."""
        data = Path(path).read_bytes()
        if len(data) > 20 * 1024 * 1024:
            raise ValueError("Видео больше 20 МБ; пришли сжатую копию для проверки речи")
        latest = self.db.execute(
            """SELECT a.id,a.revision FROM assets a
               JOIN artifacts r ON r.asset_id=a.id AND r.revision=a.revision
                 AND r.stage='text07_final' AND r.status='current'
               JOIN decisions d ON d.asset_id=a.id AND d.revision=a.revision
                 AND d.gate='gate_text' AND d.decision='approved'
               WHERE a.state!='superseded_weekly_plan'
               ORDER BY d.id DESC LIMIT 1"""
        ).fetchone()
        scripts = self.current_reels_scripts(latest["id"], latest["revision"]) if latest else []
        selected_script = self.select_reels_script(scripts, caption)
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise ValueError("Не подключена проверка речи Reels")
        model = os.environ.get("GEMINI_MODEL_CHEAP", "gemini-3.1-flash-lite")
        endpoint = os.environ.get(
            "GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
        api_url = f"{endpoint}/models/{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(key)}"
        if selected_script:
            prompt = (
                "Точно расшифруй русскую речь Таты из готового Reels. Затем сравни её только с одним "
                "утверждённым сценарием ниже. Обычные изменения своими словами допустимы. "
                "Отдельно отметь только изменение смысла, новый проверяемый факт, медицинское/"
                "психологическое обещание или этический риск. Ответ дай кратко: РАСШИФРОВКА; "
                "ЧТО СКАЗАНО СВОИМИ СЛОВАМИ; ИЗМЕНЕНИЯ СМЫСЛА; ВЕРДИКТ.\n\n"
                f"Подпись видео: {caption}\n\nУтверждённый сценарий:\n{selected_script}"
            )
        else:
            prompt = (
                "Точно расшифруй русскую речь Таты из видео. Не сравнивай её со сценариями и не выноси вердикт "
                "о совпадении: конкретный сценарий не определён. Отметь только новые проверяемые факты, "
                "медицинские/психологические обещания или этический риск. Ответ: РАСШИФРОВКА; ФАКТЫ И РИСКИ.\n\n"
                f"Подпись видео: {caption}"
            )
        body = {"contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {"mime_type": mime or "video/mp4",
                             "data": base64.b64encode(data).decode("ascii")}},
        ]}]}
        request = urllib.request.Request(
            api_url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=240) as response:
                result = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise ValueError(f"Не удалось проверить Reels: Google HTTP {exc.code}") from None
        parts = (((result.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        analysis = "\n".join(item.get("text", "") for item in parts if item.get("text")).strip()
        if not analysis:
            raise ValueError("Проверка Reels не вернула расшифровку")
        if not selected_script:
            analysis = (
                "⚠️ Сценарий для сравнения не определён однозначно. "
                "Вердикт о расхождении не выносился.\n\n" + analysis
            )
        if latest:
            self.record_ai_usage(latest["id"], latest["revision"], "reels_actual_speech",
                                 model, result.get("usageMetadata") or {})
        return analysis, latest

    def resume_unanalyzed_reels_videos(self):
        """Analyze ready Reels that arrived before media classification was added."""
        analyzed_ids = set()
        for event in self.db.execute(
            "SELECT payload_json FROM events WHERE type='reels.video_analyzed'"
        ).fetchall():
            try:
                analyzed_ids.add(int(json.loads(event["payload_json"])["telegram_update_id"]))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
        for row in self.db.execute(
            """SELECT * FROM telegram_media
               WHERE kind IN ('video','document') ORDER BY update_id DESC LIMIT 20"""
        ).fetchall():
            caption = str(row["caption"] or "")
            if row["update_id"] in analyzed_ids or not self.is_ready_reels_caption(caption):
                continue
            path = Path(row["local_path"])
            if not path.is_file() or path.suffix.lower() not in {".mp4", ".mov", ".m4v", ".webm"}:
                continue
            mime = "video/quicktime" if path.suffix.lower() == ".mov" else "video/mp4"
            analysis, latest = self.analyze_reels_video(path, mime, caption)
            self.event(
                latest["id"] if latest else None,
                latest["revision"] if latest else None,
                "reels.video_analyzed",
                {"stage": "visual09", "analysis": analysis,
                 "telegram_update_id": row["update_id"]},
            )
            return 1
        return 0

    def queue_ready_reels_cover(self, title):
        """Create one idempotent cover-only job for the latest analyzed ready Reels."""
        analyzed = []
        for event in self.db.execute(
            "SELECT payload_json FROM events WHERE type='reels.video_analyzed' ORDER BY id DESC"
        ).fetchall():
            try:
                analyzed.append(int(json.loads(event["payload_json"])["telegram_update_id"]))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
        for update_id in analyzed:
            media = self.db.execute(
                "SELECT * FROM telegram_media WHERE update_id=?", (update_id,)
            ).fetchone()
            if not media or not Path(media["local_path"]).is_file():
                continue
            asset = f"ready-reels-{update_id}"
            if self.db.execute("SELECT 1 FROM assets WHERE id=?", (asset,)).fetchone():
                return 0
            stamp = now()
            workspace = self.root / "assets" / asset
            folder = workspace / "v1"
            folder.mkdir(parents=True, exist_ok=True)
            payload = {
                "brief": f"Собрать только обложку Reels: {title}",
                "source": "telegram_ready_reels",
                "content_kind": "ready_reels",
                "finding_route": "direct_text",
                "deliverable": "reels_cover_only",
                "cover_title": title,
                "video_path": media["local_path"],
                "telegram_update_id": update_id,
            }
            self.db.execute(
                """INSERT INTO assets(id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (asset, datetime.now(timezone.utc).strftime("C%Y-%m-%d"), "gate_text_approved",
                 0, str(workspace), json.dumps(payload, ensure_ascii=False), stamp, stamp),
            )
            text = (
                "ФИНАЛЬНЫЙ МАТЕРИАЛ ДЛЯ ТАТЫ\n"
                "ФОРМАТ: Reels\n"
                f"ОБЛОЖКА: {title}\n"
                "ЗАДАЧА: создать одну обложку для уже записанного видео.\n"
                "Карусель, Stories и новый сценарий не создавать.\n"
            )
            path = folder / "text07_final.json"
            path.write_text(text, encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.db.execute(
                """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                   VALUES(?,1,'text07_final',?,?,'current',?)""",
                (asset, str(path), digest, stamp),
            )
            self.enqueue(asset, 1, "visual09")
            self.event(asset, 1, "reels.cover_requested", {
                "stage": "visual09", "title": title, "telegram_update_id": update_id,
            })
            return 1
        return 0

    @staticmethod
    def is_ready_reels_caption(caption):
        """Recognize Tata's finished clip without confusing explicit references with it."""
        value = str(caption or "")
        if re.search(r"(?i)\b(референс\w*|шаблон\w*|пример\w*|образец\w*|эскиз\w*)\b", value):
            return False
        return bool(re.search(r"(?i)\b(reels|reel|рилс\w*|ролик\w*)\b", value))

    def telegram_download(self, file_id, max_bytes=50 * 1024 * 1024):
        file_info = self.telegram_call("getFile", {"file_id": file_id})
        file_path = file_info.get("file_path")
        if not file_path:
            raise ValueError("Telegram не вернул файл")
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        url = f"https://api.telegram.org/file/bot{token}/{file_path}"
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                payload = response.read(max_bytes + 1)
        except (urllib.error.HTTPError, urllib.error.URLError):
            raise ValueError("Не удалось скачать файл из Telegram") from None
        if len(payload) > max_bytes:
            raise ValueError("Файл слишком большой")
        return payload, Path(file_path).suffix.lower()

    def telegram_save_visual_reference(self, update_id, message, media):
        kind, item = media
        file_id = item.get("file_id")
        if not file_id:
            raise ValueError("У файла нет идентификатора Telegram")
        payload, remote_suffix = self.telegram_download(file_id)
        mime = str(item.get("mime_type") or "")
        allowed = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov"}
        original = Path(str(item.get("file_name") or "")).suffix.lower()
        suffix = original or remote_suffix or (".jpg" if kind == "photo" else "")
        if suffix not in allowed and not (mime.startswith("image/") or mime.startswith("video/")):
            raise ValueError("В эту ветку можно прислать изображение или видео-шаблон")
        if suffix not in allowed:
            suffix = ".jpg" if mime.startswith("image/") else ".mp4"
        target_dir = self.root / "intake" / "visual" / "references"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"telegram-{update_id}{suffix}"
        target.write_bytes(payload)
        caption = str(message.get("caption") or "").strip()[:2000]
        stamp = now()
        self.db.execute("""INSERT INTO telegram_media
          (update_id,message_id,media_group_id,kind,telegram_file_id,local_path,caption,created_at)
          VALUES(?,?,?,?,?,?,?,?)""", (update_id, int(message.get("message_id") or 0),
          str(message.get("media_group_id") or ""), kind, file_id, str(target), caption, stamp))
        manifest = target_dir / "manifest.jsonl"
        with manifest.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"update_id": update_id, "message_id": message.get("message_id"),
              "media_group_id": message.get("media_group_id"), "kind": kind,
              "path": str(target), "caption": caption, "created_at": stamp}, ensure_ascii=False) + "\n")
        return target

    def telegram_apply_topic_text(self, topic, value, user_id, update_id, message_id, source="telegram_text"):
        """Apply ordinary text/voice according to its Telegram topic."""
        value = value.strip()
        if not value:
            raise ValueError("Пустое сообщение")
        publication_topics = {"publication/gates", "publication", "publications", "release"}
        if topic == "reels_scripts":
            waiting = self.db.execute(
                """SELECT * FROM assets WHERE state='waiting_gate_text'
                   ORDER BY updated_at DESC"""
            ).fetchall()
            waiting = [row for row in waiting if json.loads(row["input_json"]).get(
                "content_kind") == "urgent_reels"]
            approve = bool(re.search(r"\b(утверждаю|одобряю|согласна|подходит)\b", value, re.I))
            correction = bool(re.search(
                r"\b(правк\w*|поправк\w*|измени\w*|передела\w*|замени\w*|убери\w*|"
                r"сократи\w*|добав\w*|перепиши\w*)\b", value, re.I
            ))
            if waiting and (approve or correction):
                current = waiting[0]
                response = self.decide(
                    current["id"], "gate_text", "approved" if approve and not correction else "rejected",
                    f"{source}:{user_id}", value,
                )
                return response, "approve" if approve and not correction else "feedback"
            asset = f"urgent-reels-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{update_id}"
            response = self.submit_urgent_reels(
                asset, value, source, update_id, message_id
            )
            return response, "urgent_reels"
        if topic == "research" and self.hybrid_director:
            response = self.save_editorial_inbox(
                update_id, message_id,
                self.config.get("telegram", {}).get("topics", {}).get("research"),
                "research",
                "voice" if source == "telegram_voice" else "text", value,
                metadata={"source": source, "user_id": str(user_id)},
            )
            return response, "inbox"
        if topic in publication_topics and re.fullmatch(
            r"(?i)\s*утверждаю\s*[,;:\u2014-]?\s*публикуй[.!]?\s*", value
        ):
            possible = self.db.execute(
                """SELECT * FROM assets
                   WHERE state IN ('waiting_release','release_authorized')
                   ORDER BY updated_at DESC"""
            ).fetchall()
            candidates = []
            queued_ready = []
            for candidate in possible:
                candidate_payload = json.loads(candidate["input_json"])
                already_queued = self.db.execute(
                    "SELECT 1 FROM publications WHERE asset_id=? AND revision=?",
                    (candidate["id"], candidate["revision"]),
                ).fetchone()
                if candidate_payload.get("content_kind") == "ready_reels" and not already_queued:
                    candidates.append(candidate)
                elif candidate_payload.get("content_kind") == "ready_reels" and already_queued:
                    queued_ready.append(candidate)
            if not candidates:
                if queued_ready:
                    raise ValueError("Этот материал уже передан в публикацию; повтор заблокирован")
                raise ValueError("Не нашла один готовый к выпуску материал")
            current = candidates[0]
            asset = current["id"]
            if current["state"] == "waiting_release":
                self.decide(asset, "release", "approved", f"{source}:{user_id}", value)
            response = self.queue_ready_reels_publication(asset)
            return response, "publish"
        new_case = topic == "visual09" and bool(re.match(r"^\s*новый\s+кейс\b", value, re.I))
        new_live = topic == "text07" and bool(re.match(
            r"^\s*(?:новый\s+)?(?:прямой\s+эфир|эфир)\b", value, re.I
        ))
        if topic == "research":
            waiting = self.db.execute(
                "SELECT * FROM assets WHERE state='waiting_gate_research' ORDER BY updated_at DESC LIMIT 1"
            ).fetchall()
            if waiting and re.search(r"\b(текст\s+сейчас|напиши\s+текст|сама\s+опубликую|самостоятельно\s+опубликую)\b", value, re.I):
                row = self.db.execute("SELECT input_json FROM assets WHERE id=?", (waiting[0]["id"],)).fetchone()
                payload = json.loads(row["input_json"])
                payload["finding_route"] = "direct_text"
                self.db.execute("UPDATE assets SET input_json=?,updated_at=? WHERE id=?",
                                (json.dumps(payload, ensure_ascii=False), now(), waiting[0]["id"]))
                response = self.decide(waiting[0]["id"], "gate_research", "approved",
                                       f"{source}:{user_id}", value)
                return response, "approve"
            if waiting and re.search(r"\b(да|отправ(?:ить|ляй)|в\s+план)\b", value, re.I) and not re.search(r"\b(нет|не\s+отправ)\b", value, re.I):
                row = self.db.execute("SELECT input_json FROM assets WHERE id=?", (waiting[0]["id"],)).fetchone()
                payload = json.loads(row["input_json"])
                payload["finding_route"] = "placement_proposal"
                self.db.execute("UPDATE assets SET input_json=?,updated_at=? WHERE id=?",
                                (json.dumps(payload, ensure_ascii=False), now(), waiting[0]["id"]))
                response = self.decide(waiting[0]["id"], "gate_research", "approved",
                                       f"{source}:{user_id}", value)
                return response, "approve"
            if waiting and re.search(r"\b(нет|не\s+отправ|не\s+бер[её]м|оставь\s+в\s+находках)\b", value, re.I):
                response = self.decide(waiting[0]["id"], "gate_research", "rejected",
                                       f"{source}:{user_id}", value)
                return response, "reject"
            asset = f"tg-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{update_id}"
            payload = {"brief": value, "source": source, "message_id": message_id,
                       "research_plan_confirmation_required": True}
            response = self.submit(asset, datetime.now(timezone.utc).strftime("C%Y-%m-%d"),
                                   payload, True, f"telegram:{update_id}")
            return response, "new"
        if new_case:
            asset = f"tg-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{update_id}"
            payload = {"brief": value, "source": source, "message_id": message_id}
            if new_case:
                payload["content_kind"] = "composite_case"
            response = self.submit(asset, datetime.now(timezone.utc).strftime("C%Y-%m-%d"),
                                   payload, True, f"telegram:{update_id}")
            return response, "new_case" if new_case else "new"
        if new_live:
            asset = f"tg-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{update_id}"
            payload = {
                "brief": value, "source": source, "message_id": message_id,
                "content_kind": "live_broadcast", "finding_route": "direct_text",
                "deliverable": "live_broadcast_script",
            }
            response = self.submit(asset, datetime.now(timezone.utc).strftime("C%Y-%m-%d"),
                                   payload, True, f"telegram:{update_id}")
            return response, "new_live"
        if topic in {"text07", "visual09"} and re.search(
            r"\b(?:перепиши|переделай|верни\s+на\s+правк\w*)\b.*\bтекст\w*\b|"
            r"\bтекст\w*\b.*\b(?:перепиши|переделай|на\s+правк\w*)\b", value, re.I
        ):
            current = self.db.execute(
                """SELECT * FROM assets
                   WHERE state IN ('waiting_gate2','gate2_rejected','visual_files_missing',
                                   'gate_text_approved','revising','repairing_visual',
                                   'internal_plan_format_blocked','internal_handoff_blocked')
                   ORDER BY updated_at DESC LIMIT 1"""
            ).fetchone()
            if not current:
                raise ValueError("Не нашла текущий недельный материал для возврата к текстам")
            return self.return_to_text(current["id"], value, f"{source}:{user_id}"), "return_to_text"
        gate_by_topic = {"plan06": "gate1", "text07": "gate_text",
                         "factcheck08": "gate_text", "visual09": "gate2",
                         "publication/gates": "gate2"}
        gate = gate_by_topic.get(topic)
        if topic == "decisions":
            waiting = self.db.execute(
                "SELECT * FROM assets WHERE state LIKE 'waiting_%' ORDER BY updated_at DESC"
            ).fetchall()
        elif gate:
            waiting = self.db.execute(
                "SELECT * FROM assets WHERE state=? ORDER BY updated_at DESC",
                (f"waiting_{gate}",),
            ).fetchall()
            if topic == "text07":
                waiting = [row for row in waiting if json.loads(row["input_json"]).get(
                    "content_kind") != "urgent_reels"]
            waiting = waiting[:1]
        else:
            raise ValueError("Эта ветка пока не принимает рабочие сообщения")
        if not waiting and gate:
            rejected = self.db.execute("SELECT * FROM assets WHERE state=? ORDER BY updated_at DESC LIMIT 1",
                                       (f"{gate}_rejected",)).fetchall()
            if len(rejected) == 1:
                return self.redo(rejected[0]["id"], value), "feedback"
        if len(waiting) != 1:
            raise ValueError("Не нашла один текущий материал для этого сообщения")
        if not gate:
            gate = str(waiting[0]["state"]).removeprefix("waiting_")
        approve = bool(re.search(r"\b(утверждаю|одобряю|согласна)\b", value, re.I))
        has_changes = bool(re.search(
            r"(?i)\b(правк\w*|поправк\w*|измени\w*|передела\w*|не\s+надо|только\s+обложк\w*|"
            r"вместо|замени\w*|убери\w*)\b", value
        ))
        if gate == "release" and approve:
            raise ValueError("Выпуск подтверждается только точной текстовой командой")
        if gate == "gate_text" and approve and has_changes:
            return self.return_to_text(
                waiting[0]["id"], value, f"{source}:{user_id}", auto_approve=True
            ), "conditional_approve"
        response = self.decide(waiting[0]["id"], gate, "approved" if approve else "rejected",
                               f"{source}:{user_id}", value)
        return response, "approve" if approve else "feedback"

    def submit_urgent_reels(self, asset, brief, source, update_id, message_id):
        """Start only script -> science -> final script; never plan, visual or publish."""
        self.init()
        stamp = now()
        workspace = self.root / "assets" / asset
        workspace.mkdir(parents=True, exist_ok=True)
        payload = {
            "brief": str(brief).strip(),
            "source": source,
            "telegram_update_id": int(update_id),
            "message_id": message_id,
            "content_kind": "urgent_reels",
            "deliverable": "reels_script_only",
            "finding_route": "direct_text",
            "calendar_change_forbidden": True,
            "visuals_forbidden": True,
            "publication_forbidden": True,
        }
        self.db.execute(
            """INSERT INTO assets
               (id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (asset, datetime.now(timezone.utc).strftime("C%Y-%m-%d"), "queued", 1,
             str(workspace), json.dumps(payload, ensure_ascii=False), stamp, stamp),
        )
        self.enqueue(asset, 1, "text07")
        self.event(asset, 1, "asset.submitted", {
            "idempotency_key": f"telegram:{update_id}", "factcheck_required": True,
            "content_kind": "urgent_reels",
        })
        return self.status(asset)

    def queue_ready_reels_publication(self, asset):
        """Atomically queue one authorized Reels package for the GitHub autopublisher."""
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        if not row or row["state"] != "release_authorized":
            raise ValueError("Материал ещё не разрешён к выпуску")
        revision = int(row["revision"])
        existing = self.db.execute(
            "SELECT * FROM publications WHERE asset_id=? AND revision=?", (asset, revision)
        ).fetchone()
        if existing:
            raise ValueError("Этот материал уже передан в публикацию; повтор заблокирован")
        payload = json.loads(row["input_json"])
        if payload.get("content_kind") != "ready_reels":
            raise ValueError("Автопубликация сейчас разрешена только для готового Reels")
        video = Path(str(payload.get("video_path") or ""))
        if not video.is_file() and payload.get("telegram_update_id") is not None:
            media = self.db.execute(
                "SELECT * FROM telegram_media WHERE update_id=?",
                (int(payload["telegram_update_id"]),),
            ).fetchone()
            if media:
                binary, remote_suffix = self.telegram_download(media["telegram_file_id"])
                suffix = remote_suffix or Path(str(media["local_path"])).suffix.lower() or ".mp4"
                restored_dir = self.root / "intake" / "visual" / "references"
                restored_dir.mkdir(parents=True, exist_ok=True)
                video = restored_dir / f"telegram-{media['update_id']}-restored{suffix}"
                video.write_bytes(binary)
                payload["video_path"] = str(video)
                self.db.execute(
                    "UPDATE assets SET input_json=?,updated_at=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False), now(), asset),
                )
                self.db.execute(
                    "UPDATE telegram_media SET local_path=? WHERE update_id=?",
                    (str(video), media["update_id"]),
                )
        workspace = Path(row["workspace"])
        media_root = workspace / f"v{revision}" / "visual_files"
        covers = sorted(
            item for item in media_root.rglob("*")
            if item.is_file() and item.suffix.lower() in {".png", ".jpg", ".jpeg"}
        ) if media_root.exists() else []
        if not covers:
            covers = sorted(
                item for item in workspace.glob("v*/visual_files/**/*")
                if item.is_file() and item.suffix.lower() in {".png", ".jpg", ".jpeg"}
            )
        prepared = [item for item in covers if item.name == "approved-reels-cover.jpg"]
        candidates = prepared or [item for item in covers if "story" not in item.name.lower()]
        candidates = candidates or covers
        named_covers = [item for item in candidates if "cover" in item.name.lower()]
        candidates = named_covers or candidates
        if not video.is_file() or not candidates:
            raise ValueError("Для выпуска нужен один сохранённый ролик и одна утверждённая обложка")
        # GATE 2 approved the current ready-Reels visual package.  Deterministically
        # reuse its prepared derivative, or the newest cover candidate after restart.
        cover = max(candidates, key=lambda item: item.stat().st_mtime_ns)
        if cover.suffix.lower() == ".png":
            try:
                import cv2
                image = cv2.imread(str(cover))
                if image is None:
                    raise ValueError
                converted = cover.with_name("approved-reels-cover.jpg")
                if not cv2.imwrite(str(converted), image, [cv2.IMWRITE_JPEG_QUALITY, 92]):
                    raise ValueError
                cover = converted
            except (ImportError, ValueError):
                raise ValueError("Не удалось подготовить утверждённую обложку для Instagram") from None
        gate2 = self.db.execute(
            """SELECT id FROM decisions WHERE asset_id=? AND revision=? AND gate='gate2'
               AND decision='approved' ORDER BY id DESC LIMIT 1""",
            (asset, revision),
        ).fetchone()
        if not gate2:
            raise ValueError("Нет утверждения финальной обложки")
        caption = str(payload.get("publication_caption") or payload.get("cover_title") or "").strip()
        if not caption:
            raise ValueError("Не найдена подпись публикации")
        slot_id = f"{asset}-v{revision}"
        result = queue_autopost(slot_id, video, cover, caption, str(gate2["id"]))
        stamp = now()
        self.db.execute(
            """INSERT INTO publications
               (asset_id,revision,slot_id,status,commit_sha,result_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (asset, revision, slot_id, "queued", result.get("commit"),
             json.dumps(result, ensure_ascii=False), stamp, stamp),
        )
        self.event(asset, revision, "publication.queued", {
            "slot_id": slot_id, "commit": result.get("commit"), "label": "[PUBLISH]",
        })
        return {"status": "queued_for_publication", "asset_id": asset,
                "slot_id": slot_id, "commit": result.get("commit")}

    def queue_authorized_publication(self, asset):
        """Queue an authorized post, carousel or Reels package exactly once."""
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        if not row or row["state"] != "release_authorized":
            raise ValueError("Материал ещё не разрешён к выпуску")
        revision = int(row["revision"])
        if self.db.execute(
            "SELECT 1 FROM publications WHERE asset_id=? AND revision=?", (asset, revision)
        ).fetchone():
            raise ValueError("Этот материал уже передан в публикацию; повтор заблокирован")
        payload = json.loads(row["input_json"] or "{}")
        if payload.get("content_kind") == "ready_reels":
            return self.queue_ready_reels_publication(asset)
        gate2 = self.db.execute(
            """SELECT id FROM decisions WHERE asset_id=? AND revision=? AND gate='gate2'
               AND decision='approved' ORDER BY id DESC LIMIT 1""", (asset, revision)
        ).fetchone()
        release = self.db.execute(
            """SELECT id FROM decisions WHERE asset_id=? AND revision=? AND gate='release'
               AND decision='approved' ORDER BY id DESC LIMIT 1""", (asset, revision)
        ).fetchone()
        if not gate2 or not release:
            raise ValueError("Нет утверждения финального пакета и отдельного разрешения на выпуск")
        media_root = Path(row["workspace"]) / f"v{revision}" / "visual_files"
        supported = {".png", ".jpg", ".jpeg", ".mp4", ".mov", ".m4v", ".webm"}
        media = sorted(
            (path for path in media_root.rglob("*")
             if path.is_file() and path.suffix.lower() in supported
             and "story" not in path.name.lower()),
            key=lambda path: path.as_posix(),
        ) if media_root.is_dir() else []
        if not media:
            raise ValueError("В утверждённом пакете нет файлов поста или карусели")
        caption = str(payload.get("publication_caption") or payload.get("caption") or "").strip()
        if not caption:
            for stage in ("package", "text07_final", "text07"):
                artifact = self.db.execute(
                    """SELECT path FROM artifacts WHERE asset_id=? AND revision=? AND stage=?
                       AND status='current' ORDER BY id DESC LIMIT 1""",
                    (asset, revision, stage),
                ).fetchone()
                if artifact and Path(artifact["path"]).is_file():
                    caption = Path(artifact["path"]).read_text(encoding="utf-8", errors="replace").strip()
                    if caption:
                        break
        if not caption:
            raise ValueError("В утверждённом пакете нет текста публикации")
        networks = payload.get("publication_networks") or ["ig", "tg", "fb"]
        if not isinstance(networks, list):
            raise ValueError("Список площадок публикации повреждён")
        slot_id = f"{asset}-v{revision}"
        result = queue_autopost_bundle(
            slot_id, media, caption, str(gate2["id"]), networks=networks
        )
        stamp = now()
        self.db.execute(
            """INSERT INTO publications
               (asset_id,revision,slot_id,status,commit_sha,result_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (asset, revision, slot_id, "queued", result.get("commit"),
             json.dumps(result, ensure_ascii=False), stamp, stamp),
        )
        self.event(asset, revision, "publication.queued", {
            "slot_id": slot_id, "commit": result.get("commit"), "label": "[PUBLISH]",
            "networks": networks, "media_count": len(media),
        })
        return {"status": "queued_for_publication", "asset_id": asset,
                "slot_id": slot_id, "commit": result.get("commit")}

    def return_to_text(self, asset, note, actor="telegram", auto_approve=False, decision_id=None):
        """Rewind an approved-plan material from visuals to writing without repeating research."""
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        if not row:
            raise ValueError("unknown asset")
        rev, new_rev = row["revision"], row["revision"] + 1
        payload = json.loads(row["input_json"])
        whole_week = bool(re.search(
            r"(?i)\b(всю|вся|всей|полностью|целиком)\s+(?:утвержд[её]нн\w*\s+)?недел\w*\b|"
            r"\bвсе\s+(?:семь|7)\s+(?:дней|материал\w*|текст\w*)\b|"
            r"\b(?:полностью\s+)?все\s+(?:материал\w*|текст\w*|сценари\w*)\s+"
            r"(?:этой|текущей|утвержд[её]нн\w*)?\s*недел\w*\b",
            note,
        ))
        captions_only = bool(re.search(
            r"(?i)\b(?:все|всех|кажд\w*)\s+(?:описани\w*|подпис\w*)\b|"
            r"\b(?:описани\w*|подпис\w*)\s+(?:всей|всех|кажд\w*)\b",
            note,
        ))
        amendment_scope = "captions_only" if captions_only else (
            "whole_week" if whole_week else "single_material"
        )
        if captions_only:
            instruction = (
                "Изменить только описания/подписи всех материалов. Слайды, сценарии, "
                "темы, форматы и календарь перенести дословно."
            )
        elif whole_week:
            instruction = "Переписать тексты всей утверждённой недели; план и темы не менять."
        else:
            instruction = (
                "Изменить только прямо названный Татой материал. Утверждённый план, темы и "
                "остальные шесть дней перенести из предыдущего финального пакета дословно."
            )
        payload.setdefault("tata_feedback", []).append({
            "gate": "gate_text", "note": note, "revision": rev, "actor": actor,
            "scope": amendment_scope, "instruction": instruction,
        })
        payload["amendment_scope"] = amendment_scope
        # A fresh human amendment is a new recovery attempt. Do not let an old
        # automatic handoff failure permanently poison the new revision.
        payload.pop("internal_handoff_repair", None)
        if auto_approve:
            payload["conditional_text_approval"] = {
                "note": note, "actor": actor, "source_revision": rev,
                "decision_id": decision_id,
            }
        preserved = self.db.execute(
            "SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current'",
            (asset, rev),
        ).fetchall()
        self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, rev))
        self.db.execute(
            "UPDATE jobs SET status='stale' WHERE asset_id=? AND revision=? AND status IN ('queued','waiting','running')",
            (asset, rev),
        )
        self.db.execute(
            "UPDATE assets SET revision=?,state='revising_text',input_json=?,updated_at=? WHERE id=?",
            (new_rev, json.dumps(payload, ensure_ascii=False), now(), asset),
        )
        for item in preserved:
            allowed = {"research", "plan06"}
            if amendment_scope in {"single_material", "captions_only"}:
                allowed.update({"text07", "factcheck08", "text07_final"})
            if item["stage"] in allowed:
                self.db.execute(
                    """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                       VALUES(?,?,?,?,?,'current',?)""",
                    (asset, new_rev, item["stage"], item["path"], item["sha256"], now()),
                )
        self.enqueue(asset, new_rev, "text07")
        self.event(asset, new_rev, "workflow.returned_to_text", {
            "note": note, "actor": actor, "label": "human revision",
        })
        return self.status(asset)

    def human_plan_ready(self, content, payload):
        """A normal weekly plan may reach Tata only as seven readable day blocks."""
        if payload.get("finding_route") in {"direct_text", "placement_proposal"}:
            return True
        return "ПЛАН ДЛЯ ТАТЫ" in content and len(re.findall(
            r"(?im)^\s*(?:#{1,4}\s*)?ДЕНЬ\s*(?::|\d+\b)", content
        )) >= 7

    def return_to_plan(self, asset, note, actor="system:plan-format"):
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        rev, new_rev = row["revision"], row["revision"] + 1
        payload = json.loads(row["input_json"])
        repair = payload.get("internal_plan_format_repair") or {}
        payload["internal_plan_format_repair"] = {
            "attempt": int(repair.get("attempt", 0)) + 1,
            "instruction": note,
        }
        payload.setdefault("system_notes", []).append(note)
        preserved = self.db.execute(
            "SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current'",
            (asset, rev),
        ).fetchall()
        self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, rev))
        self.db.execute(
            "UPDATE jobs SET status='stale' WHERE asset_id=? AND revision=? AND status IN ('queued','waiting','running')",
            (asset, rev),
        )
        self.db.execute(
            "UPDATE assets SET revision=?,state='repairing_plan_format',input_json=?,updated_at=? WHERE id=?",
            (new_rev, json.dumps(payload, ensure_ascii=False), now(), asset),
        )
        for item in preserved:
            if item["stage"] == "research":
                self.db.execute(
                    """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                       VALUES(?,?,?,?,?,'current',?)""",
                    (asset, new_rev, item["stage"], item["path"], item["sha256"], now()),
                )
        self.enqueue(asset, new_rev, "plan06")
        self.event(asset, new_rev, "plan.format_repairing", {"actor": actor})
        return self.status(asset)

    def telegram_deliver(self, event_id, event):
        thread, topic = self.telegram_topic(event)
        kind, asset = event.get("event"), str(event.get("asset_id") or "")
        if asset and event.get("revision") is not None:
            current = self.db.execute("SELECT revision FROM assets WHERE id=?", (asset,)).fetchone()
            if current and int(event["revision"]) != int(current["revision"]):
                self.db.execute(
                    """UPDATE telegram_deliveries SET status='superseded',updated_at=?
                       WHERE event_id=? AND status IN ('pending','failed')""",
                    (now(), event_id),
                )
                return
        hidden = {"system.initialized", "asset.submitted", "telegram.command",
                  "job.retry", "stage.skipped", "gate.decided"}
        if kind in hidden:
            return
        parts = []
        if kind == "reels.recording_packet":
            parts = [
                "🎬 <b>Reels для записи</b>\nНеделя утверждена. Ниже отдельно собраны только тексты видео, которые нужно записать."
            ]
            for script in event.get("scripts") or []:
                for offset in range(0, len(script), 3300):
                    parts.append(html.escape(script[offset:offset + 3300]))
        elif kind == "reels.video_analyzed":
            analysis = str(event.get("analysis") or "")
            parts = ["🎙 <b>Готовый Reels проверен по фактической речи</b>"]
            for offset in range(0, len(analysis), 3300):
                parts.append(html.escape(analysis[offset:offset + 3300]))
        elif kind == "reading.card":
            summary = str(event.get("summary") or "").strip()
            parts = ["📚 <b>Источники и выводы проверки науки</b>"]
            for offset in range(0, len(summary), 3300):
                parts.append(html.escape(summary[offset:offset + 3300]))
        elif kind == "urgent_reels.approved":
            parts = [
                "✅ <b>Сценарий Reels утверждён</b>\n"
                "Материал завершён. План, визуалы и автопубликация не запускались."
            ]
        elif kind == "stage.completed":
            stage = event.get("stage")
            content = ""
            artifact = Path(event.get("path", ""))
            if artifact.is_file():
                content = artifact.read_text(encoding="utf-8").strip()
            if stage == "plan06" and event.get("direct_text"):
                parts = []
            elif stage == "plan06" and event.get("internal_repair"):
                parts = ["✅ <b>Служебная передача исправлена</b>\nУтверждённые темы сохранены. План автоматически снова передан автору текстов. Тате ничего делать не нужно."]
            elif stage == "research":
                summary = ""
                if "ВЫВОД ДЛЯ ТАТЫ" in content:
                    summary = content.split("ВЫВОД ДЛЯ ТАТЫ", 1)[1]
                    summary = summary.split("ТЕХНИЧЕСКИЙ ОТЧЁТ", 1)[0].strip()
                if event.get("requires_plan_confirmation"):
                    lead = "✅ <b>Находка исследована</b>"
                    tail = "\n\nСледующим сообщением я спрошу, отправлять ли её в «План недели»."
                else:
                    lead = "✅ <b>Исследование готово</b>"
                    tail = "\n\nРезультат автоматически передан в «План недели»."
                parts = [lead + ("\n\n" + html.escape(summary[:3000]) if summary else "") + tail]
            elif stage == "plan06":
                human = content.split("ТЕХНИЧЕСКОЕ ПРИЛОЖЕНИЕ", 1)[0].strip()
                if "ПЛАН ДЛЯ ТАТЫ" in human:
                    human = human.split("ПЛАН ДЛЯ ТАТЫ", 1)[1].strip()
                    blocks = re.split(r"(?=^ДЕНЬ:\s*)", human, flags=re.MULTILINE)
                    intro = blocks[0].strip()
                    parts = ["📋 <b>План недели — коротко</b>\n\n" + html.escape(intro)] if intro else []
                    for block in blocks[1:]:
                        block = block.strip()
                        for offset in range(0, len(block), 3300):
                            parts.append("📅 " + html.escape(block[offset:offset + 3300]))
                else:
                    match = re.search(r"### 15\. GATE 1 PACKAGE\s*(.*?)(?:\n---|\Z)", content, re.DOTALL)
                    if match:
                        summary = match.group(1).strip()
                        parts = ["📋 <b>Предложение для решения</b>\n\n" + html.escape(summary)]
                    else:
                        parts = ["⚠️ <b>План собран в техническом формате</b>\nЯ не показываю тебе служебную таблицу. Верни план на правку словами: «Покажи по дням человеческим языком». Система пересоберёт его."]
            elif stage == "text07":
                if re.search(r"(?im)^\s*(?:STATUS:\s*)?BLOCKED\b|HANDOFF REJECTED", content):
                    parts = ["🔄 <b>Внутренняя передача возвращена планировщику</b>\nАвтору не хватило служебных данных для всех дней. Это не текст для чтения и не просьба к Тате. Ничего делать не нужно."]
                else:
                    # The first draft is an internal input for science, not a Tata approval surface.
                    parts = []
            elif stage == "text07_final":
                if event.get("conditional_approved"):
                    return
                if re.search(r"(?im)^\s*(?:STATUS:\s*)?BLOCKED\b|HANDOFF REJECTED", content):
                    parts = ["🔄 <b>Финальная редакция возвращена внутрь системы</b>\nЭто не текст для чтения. Тате ничего делать не нужно."]
                else:
                    human = content.split("ТЕХНИЧЕСКОЕ ПРИЛОЖЕНИЕ", 1)[0]
                    if "ФИНАЛЬНЫЙ ПАКЕТ ДЛЯ ТАТЫ" in human:
                        human = human.split("ФИНАЛЬНЫЙ ПАКЕТ ДЛЯ ТАТЫ", 1)[1]
                    elif "ФИНАЛЬНЫЙ МАТЕРИАЛ ДЛЯ ТАТЫ" in human:
                        human = human.split("ФИНАЛЬНЫЙ МАТЕРИАЛ ДЛЯ ТАТЫ", 1)[1]
                    day_match = re.search(r"(?im)^\s*(?:#{1,4}\s*)?ДЕНЬ\s*1\b", human)
                    if day_match:
                        human = human[day_match.start():]
                    blocks = [x.strip() for x in re.split(
                        r"(?=^\s*(?:#{1,4}\s*)?ДЕНЬ\s*\d+\b)", human, flags=re.MULTILINE | re.IGNORECASE
                    ) if x.strip()]
                    asset_row = self.db.execute(
                        "SELECT input_json FROM assets WHERE id=?", (asset,)
                    ).fetchone()
                    urgent = bool(asset_row and json.loads(asset_row["input_json"]).get(
                        "content_kind") == "urgent_reels")
                    parts = [
                        ("🎬 <b>Срочный сценарий Reels готов</b>\n"
                         "Твоя мысль отредактирована и проверена наукой. "
                         "Напиши здесь правки или «Утверждаю».")
                        if urgent else
                        "✅ <b>Финальные тексты после проверки науки</b>\nНиже — только готовая версия для твоего согласования."
                    ]
                    for block in blocks or [human.strip()]:
                        for offset in range(0, len(block), 3300):
                            parts.append(html.escape(block[offset:offset + 3300]))
            elif stage == "factcheck08":
                return
            elif stage == "visual09":
                media = [item for item in (
                    sorted(artifact.parent.rglob("*.png")) + sorted(artifact.parent.rglob("*.jpg"))
                ) if "_photos" not in item.parts]
                parts = ["🎨 <b>Визуальные файлы готовы</b>\nНиже отправлены сами изображения. Проверь текст, лицо, кадрирование и порядок слайдов."]
                for media_number, image_path in enumerate(media, start=10000):
                    exists = self.db.execute(
                        "SELECT status FROM telegram_deliveries WHERE event_id=? AND part=?",
                        (event_id, media_number),
                    ).fetchone()
                    if exists and exists["status"] == "sent":
                        continue
                    stamp = now()
                    self.db.execute("""INSERT OR IGNORE INTO telegram_deliveries
                      (event_id,part,chat_id,thread_id,status,created_at,updated_at)
                      VALUES(?,?,?,?,?,?,?)""",
                      (event_id, media_number, self.telegram_chat_id, thread, "pending", stamp, stamp))
                    try:
                        reply = self.telegram_send_photo(image_path, thread, image_path.name)
                        self.db.execute(
                            """UPDATE telegram_deliveries SET status='sent',message_id=?,last_error=NULL,
                               updated_at=? WHERE event_id=? AND part=?""",
                            (reply.get("message_id"), now(), event_id, media_number),
                        )
                    except (OSError, ValueError, urllib.error.URLError) as exc:
                        self.db.execute(
                            """UPDATE telegram_deliveries SET status='failed',last_error=?,updated_at=?
                               WHERE event_id=? AND part=?""",
                            (str(exc), now(), event_id, media_number),
                        )
            else:
                parts = ["✅ <b>Этап завершён</b>\nМатериал продолжил движение по конвейеру."]
        elif kind == "gate.waiting":
            gate = str(event.get("gate"))
            instructions = {
                "gate_research": ("Исследование и научная проверка находки завершены.", "«Исследования и находки»",
                                  "Выбери один вариант:\n• «В план» — получить варианты дат и возможных перестановок;\n• «Текст сейчас» — подготовить готовый материал для самостоятельной публикации;\n• «Не берём» — сохранить только в находках."),
                "gate1": ("План готов для твоего решения.", "«План недели»",
                          "Если всё подходит, напиши там: «Утверждаю план». Если нет — напиши или надиктуй правки."),
                "gate_text": ("Текст готов для твоего решения.", "«Тексты и одобрения»",
                               "Если всё подходит, напиши там: «Утверждаю текст». Если нет — напиши или надиктуй правки."),
                "gate2": ("Визуал готов для твоего решения.", "«Визуал и видео»",
                           "Если всё подходит, напиши там: «Утверждаю визуал». Если нет — напиши или надиктуй, что передвинуть или изменить."),
            }
            if gate in instructions:
                title, topic_name, action = instructions[gate]
                parts = [f"⏸ <b>{title}</b>\nОткрой тему {topic_name} и посмотри результат.\n\n{action}\n\nСлужебные команды копировать не нужно."]
            elif gate == "release":
                parts = ["🚦 <b>Пакет готов к выпуску</b>\n"
                         "Проверь финальный пакет в теме «Публикации». "
                         "Если всё верно, напиши там точно: «Утверждаю, публикуй»."]
            else:
                parts = ["⏸ <b>Нужно решение Таты</b>\nПроверь результат в соответствующей рабочей теме."]
        elif kind == "job.dead_letter":
            error = html.escape(str(event.get("error", "Неизвестная ошибка"))[:700])
            parts = [f"⚠️ <b>Работа остановлена</b>\nЭтап: {html.escape(str(event.get('stage', '')))}\nПричина: {error}"]
        elif kind == "billing.waiting":
            parts = [
                "💳 <b>Работа поставлена на паузу: закончился баланс Gemini</b>\n"
                "Все материалы сохранены. После пополнения система сама продолжит с остановленного этапа. "
                "Повторно отправлять задание не нужно."
            ]
        elif kind == "visual.blocked":
            reason = str(event.get("reason", ""))
            if "TEXT ON FACE" in reason:
                detail = "Автоматическая проверка обнаружила текст на лице. Неудачные файлы удалены и на утверждение не отправлены."
            elif "KLAVA_CHATGPT_IMAGE_HANDOFF" in reason:
                scene_brief = reason.split("Scene brief:", 1)[-1].strip()[:1800]
                detail = (
                    "ДЕЙСТВИЕ: открой чат с Клавой и напиши «создай картинки к кейсу».\n\n"
                    "Текст кейса и покадровка готовы. Реальные картинки ещё не созданы; "
                    "портрет Таты и текстовые слайды вместо них не используются.\n\n"
                    f"Покадровое задание: {html.escape(scene_brief)}"
                )
            else:
                detail = "Визуальная ветка не создала полный комплект качественных изображений. Незавершённые файлы удалены и на утверждение не отправлены."
            parts = ["⚠️ <b>Визуал остановлен проверкой качества</b>\n" + detail]
        elif kind == "visual.repairing":
            return
        elif kind == "publication.queued":
            parts = ["🚀 <b>Reels передан в автопубликатор</b>\n"
                     "Видео, обложка и подпись загружены одним пакетом. "
                     "Повторная отправка этого же пакета заблокирована."]
        elif kind == "workflow.returned_to_text":
            return
        elif kind == "stage.started":
            return
        else:
            return
        for number, part in enumerate(parts):
            exists = self.db.execute("SELECT status FROM telegram_deliveries WHERE event_id=? AND part=?", (event_id, number)).fetchone()
            if exists and exists["status"] == "sent":
                continue
            stamp = now()
            self.db.execute("""INSERT OR IGNORE INTO telegram_deliveries
              (event_id,part,chat_id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)""",
              (event_id, number, self.telegram_chat_id, thread, "pending", stamp, stamp))
            values = {"chat_id": self.telegram_chat_id, "text": part, "parse_mode": "HTML",
                      "disable_web_page_preview": "true"}
            if thread is not None:
                values["message_thread_id"] = str(thread)
            try:
                reply = self.telegram_call("sendMessage", values)
                self.db.execute("UPDATE telegram_deliveries SET status='sent',message_id=?,updated_at=? WHERE event_id=? AND part=?",
                                (reply.get("message_id"), now(), event_id, number))
            except (OSError, ValueError, urllib.error.URLError) as exc:
                self.db.execute("UPDATE telegram_deliveries SET status='failed',last_error=?,updated_at=? WHERE event_id=? AND part=?",
                                (str(exc), now(), event_id, number))

    def retry_telegram_deliveries(self, limit=20):
        """Deliver queued Telegram output after connectivity returns, without duplicates."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=15)).isoformat()
        rows = self.db.execute(
            """SELECT DISTINCT e.* FROM telegram_deliveries d
               JOIN events e ON e.id=d.event_id
               WHERE d.status IN ('pending','failed') AND d.updated_at<=?
               ORDER BY e.id LIMIT ?""",
            (cutoff, limit),
        ).fetchall()
        delivered = 0
        for row in rows:
            event = {"at": row["created_at"], "asset_id": row["asset_id"],
                     "revision": row["revision"], "event": row["type"],
                     **json.loads(row["payload_json"])}
            try:
                self.telegram_deliver(row["id"], event)
                delivered += 1
            except (OSError, ValueError, urllib.error.URLError):
                # Keep the ledger entry pending; the next cycle will retry it.
                continue
        return delivered

    def allowed_telegram_users(self):
        raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
        values = [x.strip() for x in raw.split(",") if x.strip()]
        values.extend(str(x) for x in self.config.get("telegram", {}).get("allowed_user_ids", []))
        return set(values)

    def telegram_poll_once(self):
        if not self.telegram_chat_id:
            raise ValueError("TELEGRAM_CONTROL_CHAT_ID is required")
        checkpoint = self.db.execute("SELECT value FROM settings WHERE key='telegram_update_id'").fetchone()
        offset = int(checkpoint["value"]) + 1 if checkpoint else 0
        updates = self.telegram_call("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": '["message"]'})
        handled = []
        command = re.compile(
            r"^/(approve|reject)\s+([A-Za-z0-9_-]+)\s+(gate_research|gate1|gate_text|gate2|release)(?:\s+(.{1,500}))?$"
            r"|^/status\s+([A-Za-z0-9_-]+)$"
            r"|^/new\s+(.{3,3000})$"
            r"|^/redo\s+([A-Za-z0-9_-]+)(?:\s+(.{1,500}))?$",
            re.DOTALL,
        )
        for update in updates:
            update_id = int(update["update_id"])
            if self.db.execute("SELECT 1 FROM telegram_updates WHERE update_id=?", (update_id,)).fetchone():
                continue
            message = update.get("message") or {}
            chat_id = str((message.get("chat") or {}).get("id", ""))
            user_id = str((message.get("from") or {}).get("id", ""))
            text_value = message.get("text", "")
            voice = message.get("voice")
            photos = message.get("photo") or []
            document = message.get("document")
            video = message.get("video")
            thread = message.get("message_thread_id")
            topics = self.config.get("telegram", {}).get("topics", {})
            topic = next((name for name, value in topics.items() if value == thread), None)
            publication_thread = topics.get("publication/gates")
            if publication_thread is not None and str(publication_thread) == str(thread):
                # Persisted topic aliases must not divert a release confirmation
                # into the ordinary editorial-gate handler.
                topic = "publication/gates"
            match = command.fullmatch(text_value.strip())
            status, reason = "ignored", "unsupported_message"
            response, reply_text = None, None
            if chat_id != str(self.telegram_chat_id):
                reason = "wrong_chat"
            elif user_id not in self.allowed_telegram_users():
                reason = "unauthorized_user"
            elif photos or document or video:
                visual_thread = topics.get("visual09")
                research_thread = topics.get("research")
                if self.hybrid_director and thread == research_thread:
                    try:
                        if photos:
                            media = ("photo", photos[-1])
                        elif video:
                            media = ("video", video)
                        else:
                            media = ("document", document)
                        response = self.telegram_save_inbox_media(
                            update_id, message, media, "research"
                        )
                        status, reason = "handled", "editorial_inbox"
                        reply_text = (
                            "✅ Сохранено во входящие директора. Материал не запустил "
                            "производство и будет разобран вместе с Клавой."
                        )
                    except ValueError as exc:
                        error = str(exc)
                        if any(marker in error for marker in (
                            "Telegram API", "Не удалось скачать файл", "Telegram не вернул файл",
                        )):
                            raise
                        status, reason = "rejected", error
                        reply_text = f"⚠️ Не удалось сохранить входящий материал: {exc}"
                elif thread != visual_thread:
                    reason = "media_outside_visual_topic"
                    reply_text = "⚠️ Шаблоны и визуальные референсы пришли в другую ветку. Отправь их в «Визуал и видео»."
                else:
                    try:
                        if photos:
                            media = ("photo", photos[-1])
                        elif video:
                            media = ("video", video)
                        else:
                            media = ("document", document)
                        saved = self.telegram_save_visual_reference(update_id, message, media)
                        caption = str(message.get("caption") or "")
                        item = video or document or {}
                        is_video_file = bool(
                            video or str(item.get("mime_type") or "").startswith("video/")
                            or Path(str(item.get("file_name") or "")).suffix.lower()
                            in {".mp4", ".mov", ".m4v", ".webm"}
                        )
                        ready_reels = bool(is_video_file and self.is_ready_reels_caption(caption))
                        if ready_reels:
                            analysis, latest = self.analyze_reels_video(
                                saved, str(item.get("mime_type") or "video/mp4"), caption
                            )
                            self.event(
                                latest["id"] if latest else None,
                                latest["revision"] if latest else None,
                                "reels.video_analyzed",
                                {"stage": "visual09", "analysis": analysis,
                                 "telegram_update_id": update_id},
                            )
                        status, reason = "handled", "visual_reference"
                        reply_text = (
                            "✅ Готовый Reels сохранён, речь расшифрована и сравнена с утверждённым сценарием."
                            if ready_reels else
                            "✅ Шаблон сохранён в библиотеку визуальных референсов."
                        )
                    except ValueError as exc:
                        error = str(exc)
                        if any(marker in error for marker in (
                            "Telegram API", "Не удалось скачать файл", "Telegram не вернул файл",
                        )):
                            # Do not checkpoint a media update that Telegram did not deliver.
                            # Keeping the old offset makes the same update eligible for the
                            # next poll instead of silently losing the user's file.
                            raise
                        status, reason = "rejected", str(exc)
                        reply_text = f"⚠️ Не удалось сохранить шаблон: {exc}"
            elif voice:
                try:
                    transcript = self.telegram_transcribe_voice(voice)
                    response, routed = self.telegram_apply_topic_text(
                        topic, transcript, user_id, update_id, message.get("message_id"), "telegram_voice"
                    )
                    status, reason = "handled", "new_voice" if routed in {"new", "new_case"} else "voice_feedback"
                    if routed == "inbox":
                        status, reason = "handled", "editorial_inbox"
                        reply_text = (
                            "✅ Голосовая мысль расшифрована и сохранена во входящие директора. "
                            "Производство пока не запускалось."
                        )
                    elif routed == "urgent_reels":
                        status, reason = "handled", "urgent_reels"
                        reply_text = (
                            "🎬 Голосовая мысль расшифрована. Запущен только короткий маршрут: "
                            "сценарий → проверка науки → готовый текст. План, визуалы и публикация "
                            "не запускаются."
                        )
                    elif not reply_text:
                        reply_text = f"🎙 Голосовое принято и расшифровано:\n{transcript[:700]}"
                except ValueError as exc:
                    status, reason = "rejected", str(exc)
                    reply_text = f"⚠️ Голосовое расшифровано не было применено: {exc}"
            elif match:
                try:
                    if match.group(7):
                        response = self.redo(match.group(7), match.group(8) or "Исправить по последнему решению Таты")
                        status, reason = "handled", "redo"
                    elif match.group(6):
                        brief = match.group(6).strip()
                        asset = f"tg-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{update_id}"
                        response = self.submit(
                            asset, datetime.now(timezone.utc).strftime("C%Y-%m-%d"),
                            {"brief": brief, "source": "telegram", "message_id": message.get("message_id")},
                            True, f"telegram:{update_id}",
                        )
                        status, reason = "handled", "new"
                    elif match.group(5):
                        response = self.status(match.group(5)); status, reason = "handled", "status"
                    else:
                        action, asset, gate, note = match.group(1), match.group(2), match.group(3), match.group(4) or "Telegram approval"
                        response = self.decide(asset, gate, "approved" if action == "approve" else "rejected", f"telegram:{user_id}", note)
                        if action == "approve" and gate == "release":
                            response = self.queue_ready_reels_publication(asset)
                        status, reason = "handled", action
                except ValueError as exc:
                    status, reason = "rejected", str(exc)
            elif text_value.strip():
                if re.search(r"(?i)\b(расходы|затраты|журнал расходов|сколько потрачено)\b", text_value):
                    status, reason = "handled", "usage_report"
                    reply_text = self.ai_usage_report(30)
                elif topic == "research" and re.fullmatch(
                    r"(?is)\s*(?:клав[а-я]*[,! ]*)?(?:подготовь|собери|дай)\s+"
                    r"(?:мне\s+)?(?:выгрузку|пакет\s+входящих|входящие)\s*[.!]?\s*",
                    text_value,
                ):
                    try:
                        link = self.create_director_export()
                        status, reason = "handled", "director_export"
                        reply_text = (
                            "🔐 Пакет входящих для Клавы готов. Ссылка действует 24 часа. "
                            "Отправь её Клаве в чат:\n" + link
                        )
                    except ValueError as exc:
                        status, reason = "rejected", "director_bridge_not_configured"
                        reply_text = f"⚠️ {exc}"
                else:
                    try:
                        response, routed = self.telegram_apply_topic_text(
                            topic, text_value, user_id, update_id, message.get("message_id"), "telegram_text"
                        )
                        status, reason = "handled", routed
                        if routed == "new_case":
                            reply_text = "✅ Новый кейс принят в работу. Сначала система подготовит исследование и концепцию."
                        elif routed == "new_live":
                            reply_text = "✅ Прямой эфир принят в работу. Подготовлю структуру, примеры и проверенный сценарий."
                        elif routed == "feedback":
                            reply_text = "✅ Правки приняты. Запущена новая редакция."
                        elif routed == "return_to_text":
                            reply_text = "✅ Материал возвращён к текстам. План сохранён; старый визуал отменён."
                        elif routed == "conditional_approve":
                            reply_text = ("✅ Утверждение с поправкой принято. Сначала внесу указанное изменение "
                                          "и проведу внутреннюю проверку, затем автоматически продолжу визуалы.")
                        elif routed == "publish":
                            reply_text = ("🚀 Reels передан в автопубликацию. Видео, обложка и подпись "
                                          "отправлены одним пакетом; повторная публикация заблокирована.")
                        elif routed == "inbox":
                            reply_text = (
                                "✅ Сохранено во входящие директора. Пока ничего не добавлено "
                                "в план и платное производство не запускалось."
                            )
                        elif routed == "urgent_reels":
                            reply_text = (
                                "🎬 Принято. Запущен только сценарий Reels с проверкой науки. "
                                "План, визуалы и публикация не запускаются."
                            )
                    except ValueError as exc:
                        status, reason = "rejected", str(exc)
                        reply_text = f"⚠️ Сообщение не применено: {exc}"
            else:
                reason = "unsupported_message"
            self.db.execute("INSERT INTO telegram_updates(update_id,status,reason,created_at) VALUES(?,?,?,?)",
                            (update_id, status, reason, now()))
            self.db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('telegram_update_id',?)", (str(update_id),))
            self.event(response.get("id") if isinstance(response, dict) else None, response.get("revision") if isinstance(response, dict) else None,
                       "telegram.command", {"update_id": update_id, "status": status, "reason": reason, "user_id": user_id})
            if response is not None or reply_text:
                if reply_text:
                    compact = reply_text
                elif reason in {"new", "new_voice"}:
                    compact = f"✅ Принято в работу. Номер материала: {response.get('id')}"
                elif reason in {"approve", "reject", "redo", "voice_feedback"}:
                    compact = "✅ Решение принято. Следующий шаг запущен автоматически."
                else:
                    compact = f"Статус материала {response.get('id')}: {response.get('state')}"
                values = {"chat_id": self.telegram_chat_id, "text": compact}
                if message.get("message_thread_id") is not None:
                    values["message_thread_id"] = message["message_thread_id"]
                self.telegram_call("sendMessage", values)
            handled.append({"update_id": update_id, "status": status, "reason": reason})
        return {"offset": offset, "updates": handled}

    def telegram_discover(self):
        me = self.telegram_call("getMe")
        updates = self.telegram_call("getUpdates", {"timeout": 0})
        found = []
        for update in updates:
            message = update.get("message") or update.get("channel_post") or {}
            chat = message.get("chat") or {}
            if chat.get("id") is not None:
                found.append({"chat_id": chat["id"], "chat_title": chat.get("title"),
                              "message_thread_id": message.get("message_thread_id"), "update_id": update.get("update_id")})
        return {"bot": {"id": me.get("id"), "username": me.get("username")}, "topics": found}

    def serve(self, interval=2):
        try:
            self.ensure_telegram_topic(
                "reading", "Почитать",
                "📚 Здесь будут полезные источники после проверки науки: зачем читать, "
                "тезисная выжимка, точные разделы или страницы и доступная ссылка.",
            )
            self.ensure_telegram_topic(
                "reels_scripts", "Сценарии Reels",
                "🎬 Здесь будут только утверждённые сценарии Reels для записи. "
                "Карусели, подписи и технические сообщения сюда не отправляются.",
            )
        except ValueError as exc:
            print(f"Telegram topic setup error: {exc}", file=sys.stderr, flush=True)
        self.resume_billing_paused_jobs()
        self.recover_interrupted_jobs()
        self.resume_blocked_visuals()
        self.resume_technical_plans()
        self.deduplicate_waiting_weekly_plans()
        self.resume_conditional_text_approvals()
        self.reconcile_orphaned_workflows()
        try:
            self.resume_unanalyzed_reels_videos()
        except (OSError, ValueError, urllib.error.URLError) as exc:
            print(f"Ready Reels analysis deferred: {exc}", file=sys.stderr, flush=True)
        queued_cover = self.queue_ready_reels_cover("Время есть — отдохнуть не получается")
        if queued_cover:
            print("Queued one cover-only job for the ready Reels", flush=True)
        self.log_workflow_snapshot()
        last_error = None
        telegram_backoff = max(2.0, float(interval))
        next_telegram_poll = 0.0
        print("Content OS coordinator started; Telegram polling is active", flush=True)
        while True:
            try:
                # Content production must not wait behind a Telegram outage or a
                # backlog of failed deliveries. Persisted output is delivered
                # afterwards and remains queued until Telegram is available.
                self.run_until_blocked()
            except (OSError, ValueError, urllib.error.URLError) as exc:
                print(f"Workflow loop error: {exc}", file=sys.stderr, flush=True)
            telegram_available = False
            if time.monotonic() >= next_telegram_poll:
                try:
                    self.telegram_poll_once()
                    last_error = None
                    telegram_backoff = max(2.0, float(interval))
                    next_telegram_poll = 0.0
                    telegram_available = True
                except (OSError, ValueError, urllib.error.URLError) as exc:
                    # Telegram is an input/output channel, not the workflow
                    # clock. Back off without delaying internal production.
                    message = f"Telegram polling error: {exc}"
                    if message != last_error:
                        print(message, file=sys.stderr, flush=True)
                        last_error = message
                    next_telegram_poll = time.monotonic() + telegram_backoff
                    telegram_backoff = min(60.0, telegram_backoff * 2)
            if telegram_available:
                try:
                    self.retry_telegram_deliveries(limit=1)
                except (OSError, ValueError, urllib.error.URLError) as exc:
                    print(f"Telegram delivery retry error: {exc}", file=sys.stderr, flush=True)
            time.sleep(interval)

    def resume_blocked_visuals(self):
        """One-time migration: retry quality-blocked visuals after renderer upgrades."""
        rows = self.db.execute(
            """SELECT * FROM assets
               WHERE state IN ('visual_files_missing','waiting_gate2')
               ORDER BY updated_at"""
        ).fetchall()
        resumed = 0
        for row in rows:
            payload = json.loads(row["input_json"])
            blocked = self.db.execute(
                """SELECT payload_json FROM events
                   WHERE asset_id=? AND type='visual.blocked'
                   ORDER BY id DESC LIMIT 1""",
                (row["id"],),
            ).fetchone()
            blocked_reason = ""
            if blocked:
                blocked_reason = str(json.loads(blocked["payload_json"]).get("reason", ""))
            if ("CASE_SCENE_BRIEF_MISSING" in blocked_reason or
                    ("KLAVA_CHATGPT_IMAGE_HANDOFF" in blocked_reason and
                     "did not provide scene prompts" in blocked_reason)):
                self.return_to_text(
                    row["id"],
                    "Перепиши только видеокейс про пароль в телефоне. Текущая версия не "
                    "является живым кейсом и не имеет покадровки. Сначала собери историю "
                    "по эталону CASE_STYLE: конкретная стартовая сцена, минимум две живые "
                    "реплики, бытовая деталь, постепенное раскрытие конфликта, вытекающий "
                    "поворот и уникальный финал. После проверки текста подготовь минимум "
                    "три последовательные сцены для изображений Клавы. Остальные материалы "
                    "недели перенеси дословно.",
                    "system:case-quality-recovery",
                )
                resumed += 1
                continue
            if re.search(r"must contain (?:4|7)(?:–|-)10 meaningful slides; got [0-6]", blocked_reason):
                self.return_to_text(
                    row["id"],
                    "В одном или нескольких днях нет даже двух полноценных смысловых слайдов. "
                    "Пересобери материал компактно: не растягивай, но добавь недостающую "
                    "конкретику и законченное раскрытие темы. "
                    f"Точная проверка: {blocked_reason[-900:]}",
                    "system:startup-recovery",
                )
                resumed += 1
                continue
            if int(payload.get("visual_autoresume_version", 0)) >= 16:
                continue
            asset, old_rev, new_rev = row["id"], row["revision"], row["revision"] + 1
            payload["visual_autoresume_version"] = 16
            payload.pop("internal_visual_repair", None)
            payload.setdefault("system_notes", []).append(
                "Пересобери неутверждённый пакет по актуальным правилам. Используй только "
                "дневные блоки последнего финального текста; прошедшие и удалённые дни не "
                "восстанавливай. Карусель не растягивай до фиксированного числа слайдов: "
                "каждый внутренний слайд должен быть содержательным. Кейс без живой "
                "драматургии и реальных сюжетных кадров готовым не считать."
            )
            preserved = self.db.execute(
                "SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current'",
                (asset, old_rev),
            ).fetchall()
            self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, old_rev))
            self.db.execute(
                "UPDATE jobs SET status='stale' WHERE asset_id=? AND revision=? AND status IN ('queued','waiting','running')",
                (asset, old_rev),
            )
            self.db.execute(
                "UPDATE assets SET revision=?,state='repairing_visual',input_json=?,updated_at=? WHERE id=?",
                (new_rev, json.dumps(payload, ensure_ascii=False), now(), asset),
            )
            for item in preserved:
                if item["stage"] in {"research", "plan06", "text07", "factcheck08", "text07_final"}:
                    self.db.execute(
                        """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                        VALUES(?,?,?,?,?,'current',?)""",
                        (asset, new_rev, item["stage"], item["path"], item["sha256"], now()),
                    )
            self.enqueue(asset, new_rev, "visual09")
            resumed += 1
        return resumed

    def resume_billing_paused_jobs(self):
        """Move legacy Gemini 402 dead letters into a quiet periodic retry queue."""
        rows = self.db.execute(
            """SELECT j.*,a.state AS asset_state FROM jobs j JOIN assets a ON a.id=j.asset_id
               WHERE j.status='dead' AND j.revision=a.revision AND
               (j.last_error LIKE '%HTTP 402%' OR j.last_error LIKE '%prepayment credits%')"""
        ).fetchall()
        for job in rows:
            self.db.execute(
                """UPDATE jobs SET status='queued',attempts=0,available_at=?,last_error=NULL,
                   lease_owner=NULL,lease_until=NULL,updated_at=? WHERE id=?""",
                (now(), now(), job["id"]),
            )
            self.db.execute(
                "UPDATE assets SET state='waiting_funds',updated_at=? WHERE id=?",
                (now(), job["asset_id"]),
            )
        if rows:
            print(f"Resumed {len(rows)} billing-paused job(s)", flush=True)
        return len(rows)

    def deduplicate_waiting_weekly_plans(self, keep_asset=None):
        """Only one weekly calendar may wait for Tata's approval at a time."""
        rows = self.db.execute(
            "SELECT * FROM assets WHERE state='waiting_gate1' ORDER BY updated_at DESC,id DESC"
        ).fetchall()
        if len(rows) < 2 and not keep_asset:
            return 0
        keep = keep_asset or (rows[0]["id"] if rows else None)
        removed = 0
        for row in rows:
            if row["id"] == keep:
                continue
            payload = json.loads(row["input_json"])
            if payload.get("finding_route") == "direct_text":
                continue
            self.db.execute(
                """UPDATE jobs SET status='stale',lease_owner=NULL,lease_until=NULL,updated_at=?
                   WHERE asset_id=? AND revision=? AND status IN ('queued','running','waiting')""",
                (now(), row["id"], row["revision"]),
            )
            self.db.execute(
                "UPDATE assets SET state='superseded_weekly_plan',updated_at=? WHERE id=?",
                (now(), row["id"]),
            )
            self.db.execute(
                """UPDATE telegram_deliveries SET status='superseded',updated_at=?
                   WHERE event_id IN (SELECT id FROM events WHERE asset_id=?)
                   AND status IN ('pending','failed')""",
                (now(), row["id"]),
            )
            removed += 1
        if removed:
            print(f"Superseded {removed} duplicate weekly plan(s); active={keep}", flush=True)
        return removed

    def resume_conditional_text_approvals(self):
        """Apply amendments that were historically mistaken for plain approval."""
        states = ("gate_text_approved", "visual09_done", "waiting_gate2",
                  "repairing_visual", "visual_files_missing", "internal_handoff_blocked")
        placeholders = ",".join("?" for _ in states)
        assets = self.db.execute(
            f"SELECT * FROM assets WHERE state IN ({placeholders}) ORDER BY updated_at DESC",
            states,
        ).fetchall()
        resumed = 0
        for asset in assets:
            decision = self.db.execute(
                """SELECT * FROM decisions WHERE asset_id=? AND gate='gate_text'
                   AND decision='approved' ORDER BY id DESC LIMIT 1""",
                (asset["id"],),
            ).fetchone()
            if not decision:
                continue
            payload = json.loads(asset["input_json"])
            processed = payload.get("conditional_text_approval_applied") or {}
            if (processed.get("decision_id") == decision["id"]
                    or processed.get("note") == decision["note"]):
                continue
            note = str(decision["note"])
            if not re.search(
                r"(?i)\b(правк\w*|поправк\w*|измени\w*|передела\w*|не\s+надо|"
                r"только\s+обложк\w*|вместо|замени\w*|убери\w*)\b", note
            ):
                continue
            self.return_to_text(
                asset["id"], note, "system:conditional-approval-migration",
                auto_approve=True, decision_id=decision["id"],
            )
            resumed += 1
        if resumed:
            print(f"Returned {resumed} conditional text approval(s) for amendment", flush=True)
        return resumed

    def resume_technical_plans(self):
        """Remove an unreadable plan from Gate 1 and repair it under the hood."""
        repaired = 0
        rows = self.db.execute("SELECT * FROM assets WHERE state='waiting_gate1'").fetchall()
        for row in rows:
            artifact = self.db.execute(
                """SELECT path FROM artifacts WHERE asset_id=? AND revision=?
                   AND stage='plan06' AND status='current'""",
                (row["id"], row["revision"]),
            ).fetchone()
            if not artifact or not Path(artifact["path"]).is_file():
                continue
            content = Path(artifact["path"]).read_text(encoding="utf-8")
            payload = json.loads(row["input_json"])
            if self.human_plan_ready(content, payload):
                continue
            if int((payload.get("internal_plan_format_repair") or {}).get("attempt", 0)) >= 3:
                continue
            self.return_to_plan(
                row["id"],
                "Покажи план полностью человеческим языком: начни строкой «ПЛАН ДЛЯ ТАТЫ», "
                "затем дай ровно семь отдельных блоков по дням. Служебные таблицы и технические "
                "поля Тате не показывай.",
                "system:startup-plan-format",
            )
            repaired += 1
        if repaired:
            print(f"Returned {repaired} technical plan(s) for human-format repair", flush=True)
        return repaired

    def reconcile_orphaned_workflows(self):
        """Restore the next job when asset state and durable queue drift apart."""
        recovered = 0
        for asset in self.db.execute("SELECT * FROM assets ORDER BY updated_at").fetchall():
            active = self.db.execute(
                """SELECT 1 FROM jobs WHERE asset_id=? AND revision=?
                   AND status IN ('queued','running','waiting') LIMIT 1""",
                (asset["id"], asset["revision"]),
            ).fetchone()
            if active:
                continue
            state = str(asset["state"])
            stage = None
            if state.endswith("_done"):
                completed = state[:-5]
                if completed in STAGES and STAGES.index(completed) + 1 < len(STAGES):
                    stage = STAGES[STAGES.index(completed) + 1]
                    if stage == "factcheck08" and not asset["factcheck_required"]:
                        stage = "text07_final"
            elif state in {"retrying", "dead_letter"}:
                payload = json.loads(asset["input_json"])
                if int(payload.get("orphan_recovery_version", 0)) >= 1:
                    continue
                latest = self.db.execute(
                    "SELECT * FROM jobs WHERE asset_id=? AND revision=? ORDER BY id DESC LIMIT 1",
                    (asset["id"], asset["revision"]),
                ).fetchone()
                if latest:
                    stage = latest["stage"]
                    payload["orphan_recovery_version"] = 1
                    self.db.execute(
                        "UPDATE assets SET input_json=?,state='retrying',updated_at=? WHERE id=?",
                        (json.dumps(payload, ensure_ascii=False), now(), asset["id"]),
                    )
                    self.db.execute(
                        """UPDATE jobs SET status='queued',attempts=0,available_at=?,last_error=NULL,
                           lease_owner=NULL,lease_until=NULL,updated_at=? WHERE id=?""",
                        (now(), now(), latest["id"]),
                    )
                    recovered += 1
                    continue
            if stage:
                self.enqueue(asset["id"], asset["revision"], stage)
                recovered += 1
        if recovered:
            print(f"Reconciled {recovered} orphaned workflow(s)", flush=True)
        return recovered

    def log_workflow_snapshot(self):
        """Expose safe workflow state in Railway logs for nontechnical diagnosis."""
        rows = self.db.execute("SELECT id,revision,state FROM assets ORDER BY updated_at DESC LIMIT 5").fetchall()
        for asset in rows:
            jobs = self.db.execute(
                """SELECT stage,status FROM jobs WHERE asset_id=? AND revision=? ORDER BY id""",
                (asset["id"], asset["revision"]),
            ).fetchall()
            queue = ", ".join(f"{job['stage']}={job['status']}" for job in jobs) or "no jobs"
            print(f"Workflow {asset['id']} v{asset['revision']}: state={asset['state']}; {queue}", flush=True)

    def recover_interrupted_jobs(self):
        """Restore work abandoned by a container restart or an interrupted deploy."""
        stamp = now()
        recovered = 0
        expired = self.db.execute(
            """SELECT * FROM jobs
               WHERE status='running' AND (lease_until IS NULL OR lease_until<?)
               ORDER BY id""",
            (stamp,),
        ).fetchall()
        for job in expired:
            attempts = min(job["attempts"], max(0, job["max_attempts"] - 1))
            self.db.execute(
                """UPDATE jobs SET status='queued',attempts=?,available_at=?,
                   lease_owner=NULL,lease_until=NULL,last_error=NULL,updated_at=? WHERE id=?""",
                (attempts, stamp, stamp, job["id"]),
            )
            recovered += 1

        stage_for_state = {
            "revising_text": "text07",
            "repairing_visual": "visual09",
            "repairing_handoff": "plan06",
            "repairing_plan_format": "plan06",
        }
        assets = self.db.execute(
            """SELECT * FROM assets WHERE state IN
               ('revising_text','repairing_visual','repairing_handoff','repairing_plan_format')"""
        ).fetchall()
        for asset in assets:
            stage = stage_for_state[asset["state"]]
            job = self.db.execute(
                "SELECT * FROM jobs WHERE asset_id=? AND revision=? AND stage=?",
                (asset["id"], asset["revision"], stage),
            ).fetchone()
            if job and job["status"] in {"queued", "running"}:
                continue
            if job:
                self.db.execute(
                    """UPDATE jobs SET status='queued',attempts=0,available_at=?,
                       lease_owner=NULL,lease_until=NULL,last_error=NULL,updated_at=? WHERE id=?""",
                    (stamp, stamp, job["id"]),
                )
            else:
                self.enqueue(asset["id"], asset["revision"], stage)
            recovered += 1
        if recovered:
            print(f"Recovered {recovered} interrupted workflow job(s)", flush=True)
        return recovered

    def enqueue(self, asset, revision, stage, delay=0):
        key = f"{asset}:{revision}:{stage}"
        stamp = now()
        available = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        self.db.execute("""INSERT OR IGNORE INTO jobs
          (asset_id,revision,stage,status,idempotency_key,max_attempts,available_at,created_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?,?)""", (asset, revision, stage, "queued", key,
          int(self.config.get("max_attempts", 3)), available, stamp, stamp))

    def submit(self, asset, cycle, payload, factcheck, idem=None):
        self.init()
        if idem:
            row = self.db.execute("SELECT asset_id FROM events WHERE type='asset.submitted' AND json_extract(payload_json,'$.idempotency_key')=?", (idem,)).fetchone()
            if row:
                return self.status(row[0])
        stamp = now()
        workspace = self.root / "assets" / asset
        workspace.mkdir(parents=True, exist_ok=True)
        self.db.execute("""INSERT INTO assets(id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?)""", (asset, cycle, "queued", int(factcheck), str(workspace),
          json.dumps(payload, ensure_ascii=False), stamp, stamp))
        self.enqueue(asset, 1, "research")
        self.event(asset, 1, "asset.submitted", {"idempotency_key": idem, "factcheck_required": factcheck})
        return self.status(asset)

    def _claim(self, owner):
        stamp, until = now(), (datetime.now(timezone.utc) + timedelta(seconds=int(self.config.get("lease_seconds", 300)))).isoformat()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("""SELECT * FROM jobs WHERE
              (status='queued' AND available_at<=?) OR (status='running' AND lease_until<?)
              ORDER BY id LIMIT 1""", (stamp, stamp)).fetchone()
            if not row:
                self.db.execute("COMMIT")
                return None
            self.db.execute("""UPDATE jobs SET status='running', attempts=attempts+1,
              lease_owner=?,lease_until=?,updated_at=? WHERE id=?""", (owner, until, stamp, row["id"]))
            self.db.execute("COMMIT")
            return self.db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def _adapter(self, asset, revision, stage):
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        prior = [dict(x) for x in self.db.execute("SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current' ORDER BY id", (asset, revision))]
        decisions = [dict(x) for x in self.db.execute(
            "SELECT gate,decision,actor,note,created_at FROM decisions WHERE asset_id=? ORDER BY id",
            (asset,),
        )]
        request = {"asset_id": asset, "cycle_id": row["cycle_id"], "revision": revision,
                   "stage": stage, "input": json.loads(row["input_json"]),
                   "artifacts": prior, "human_decisions": decisions}
        command = self.config.get("commands", {}).get(stage)
        if command:
            result = subprocess.run(command if isinstance(command, list) else shlex.split(command),
                                    input=json.dumps(request, ensure_ascii=False), text=True,
                                    capture_output=True, timeout=int(self.config.get("command_timeout", 300)))
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or f"adapter exited {result.returncode}")
            response = json.loads(result.stdout)
            content = response.get("content")
            self.record_ai_usage(
                asset, revision, stage, str(response.get("model") or "unknown"),
                response.get("usage") or {},
            )
            if content is None and response.get("artifact"):
                source = Path(response["artifact"]).resolve()
                if not source.is_file():
                    raise ValueError("adapter artifact does not exist")
                content = source.read_text(encoding="utf-8")
            if not isinstance(content, str):
                raise ValueError("adapter JSON must contain string content")
        else:
            content = json.dumps({"synthetic": True, **request}, ensure_ascii=False, indent=2)
        folder = Path(row["workspace"]) / f"v{revision}"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{stage}.json"
        path.write_text(content + ("" if content.endswith("\n") else "\n"), encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.db.execute("""INSERT OR REPLACE INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
          VALUES(?,?,?,?,?,'current',?)""", (asset, revision, stage, str(path), digest, now()))
        return path, digest

    def run_once(self, owner=None):
        owner = owner or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        job = self._claim(owner)
        if not job:
            return {"status": "idle"}
        asset, rev, stage = job["asset_id"], job["revision"], job["stage"]
        try:
            if stage in GATES:
                self.db.execute("UPDATE jobs SET status='waiting',lease_owner=NULL,lease_until=NULL,updated_at=? WHERE id=?", (now(), job["id"]))
                self.db.execute("UPDATE assets SET state=?,updated_at=? WHERE id=?", (f"waiting_{stage}", now(), asset))
                self.event(asset, rev, "gate.waiting", {"gate": stage, "label": "[GATE]"})
                return {"status": "blocked", "asset_id": asset, "gate": stage}
            self.event(asset, rev, "stage.started", {"stage": stage})
            path, digest = self._adapter(asset, rev, stage)
            content = path.read_text(encoding="utf-8")
            if stage == "plan06" and self.config.get("commands", {}).get("plan06"):
                asset_row = self.db.execute("SELECT input_json FROM assets WHERE id=?", (asset,)).fetchone()
                payload = json.loads(asset_row["input_json"])
                if not self.human_plan_ready(content, payload):
                    self.db.execute(
                        "UPDATE jobs SET status='done',lease_owner=NULL,lease_until=NULL,updated_at=? WHERE id=?",
                        (now(), job["id"]),
                    )
                    attempt = int((payload.get("internal_plan_format_repair") or {}).get("attempt", 0))
                    if attempt < 3:
                        self.return_to_plan(
                            asset,
                            "Пересобери план без участия Таты: первая часть начинается точной строкой "
                            "«ПЛАН ДЛЯ ТАТЫ» и содержит семь отдельных дневных блоков. Не показывай "
                            "служебную таблицу, ID, статусы и технические поля.",
                        )
                        return {"status": "repairing", "asset_id": asset, "stage": "plan06"}
                    self.db.execute(
                        "UPDATE assets SET state='internal_plan_format_blocked',updated_at=? WHERE id=?",
                        (now(), asset),
                    )
                    self.event(asset, rev, "plan.format_blocked", {"attempt": attempt})
                    return {"status": "blocked", "asset_id": asset, "stage": "plan06"}
            if stage == "visual09" and self.config.get("commands", {}).get("visual09"):
                workspace = Path(self.db.execute("SELECT workspace FROM assets WHERE id=?", (asset,)).fetchone()["workspace"])
                folder = workspace / f"v{rev}"
                visual_error = ""
                try:
                    asset_input = json.loads(self.db.execute(
                        "SELECT input_json FROM assets WHERE id=?", (asset,)
                    ).fetchone()["input_json"])
                    direct = asset_input.get("finding_route") == "direct_text"
                    live = asset_input.get("content_kind") == "live_broadcast"
                    source_rows = self.db.execute(
                        """SELECT path FROM artifacts
                           WHERE asset_id=? AND revision=? AND status='current'
                             AND stage IN ('plan06','text07','text07_final')""",
                        (asset, rev),
                    ).fetchall()
                    source_text = "\n".join(
                        Path(row["path"]).read_text(encoding="utf-8")
                        for row in source_rows if Path(row["path"]).is_file()
                    )
                    case_required = bool(re.search(
                        r"(?i)собирательн\w*\s+кейс|видеокейс|формат\s*:\s*(?:reels\s*)?\(?кейс",
                        source_text,
                    ))
                    approved_days = {
                        int(value) for value in re.findall(
                            r"(?im)^\s*ДЕНЬ\s*[:№#-]?\s*([1-7])\b", source_text
                        )
                    }
                    produce_visuals(
                        content, folder, require_week=not (direct or live),
                        require_case_scenes=case_required,
                        expected_days=approved_days or None,
                    )
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    visual_error = str(exc)
                media_root = folder / "visual_files"
                media_files = sorted(
                    item for item in media_root.rglob("*")
                    if item.is_file()
                    and "_photos" not in item.parts
                    and item.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4"}
                ) if media_root.exists() else []
                if not media_files:
                    self.db.execute("UPDATE jobs SET status='done',lease_owner=NULL,lease_until=NULL,updated_at=? WHERE id=?", (now(), job["id"]))
                    asset_row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
                    payload = json.loads(asset_row["input_json"])
                    previous_repair = payload.get("internal_visual_repair") or {}
                    repair_attempt = int(previous_repair.get("attempt", 0))
                    structural_slide_error = bool(re.search(
                        r"must contain (?:4|7)(?:–|-)10 meaningful slides; got [0-6]", visual_error
                    ))
                    sparse_copy_error = "slide is too sparse" in visual_error or "too sparse (" in visual_error
                    missing_case_brief = "CASE_SCENE_BRIEF_MISSING" in visual_error
                    incomplete_week = "incomplete weekly visual package" in visual_error
                    repair_limit = 0 if (sparse_copy_error or missing_case_brief) else (1 if structural_slide_error else (3 if incomplete_week else 1))
                    if repair_attempt < repair_limit:
                        new_rev = rev + 1
                        payload["internal_visual_repair"] = {
                            "attempt": repair_attempt + 1,
                            "instruction": "Исправь только указанные рендером нарушения и пересобери полный недельный комплект для всех семи дней. Для каждого дня обязательны основной визуал и Stories. Авторские слайды перенеси один к одному, не объединяй и не добавляй смысл. Текст не пересекается с лицом; лицо не затемнять.",
                            "renderer_feedback": visual_error[-1600:],
                        }
                        preserved = self.db.execute(
                            "SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current'",
                            (asset, rev),
                        ).fetchall()
                        self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, rev))
                        self.db.execute(
                            "UPDATE jobs SET status='stale' WHERE asset_id=? AND revision=? AND status IN ('queued','waiting','running')",
                            (asset, rev),
                        )
                        self.db.execute(
                            "UPDATE assets SET revision=?,state='repairing_visual',input_json=?,updated_at=? WHERE id=?",
                            (new_rev, json.dumps(payload, ensure_ascii=False), now(), asset),
                        )
                        for item in preserved:
                            if item["stage"] in {"research", "plan06", "text07", "factcheck08", "text07_final"}:
                                self.db.execute(
                                    """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                                    VALUES(?,?,?,?,?,'current',?)""",
                                    (asset, new_rev, item["stage"], item["path"], item["sha256"], now()),
                                )
                        self.enqueue(asset, new_rev, "visual09")
                        self.event(asset, new_rev, "visual.repairing", {"reason": "quality check"})
                        return {"status": "repairing", "asset_id": asset, "stage": "visual09"}
                    if missing_case_brief:
                        note = (
                            "Перепиши только видеокейс. До изображений он обязан стать живой "
                            "историей по CASE_STYLE: сцена, минимум две реплики, бытовая деталь, "
                            "развитие конфликта, вытекающий поворот и уникальный финал. Затем "
                            "подготовь минимум три последовательные сцены для изображений Клавы. "
                            "Остальные материалы перенеси дословно."
                        )
                        self.return_to_text(asset, note, "system:case-quality")
                        return {"status": "repairing", "asset_id": asset, "stage": "text07"}
                    if structural_slide_error or sparse_copy_error:
                        note = (
                            "Проверка обнаружила пустую или недораскрытую карусель. Верни материал "
                            "автору: сохрани тему, объедини раздробленные мысли и сделай каждый "
                            "оставшийся слайд содержательным, конкретным и законченным. Количество "
                            "слайдов выбирай по смыслу; не раздувай материал до фиксированного числа. "
                            f"Точная ошибка: {visual_error[-700:]}"
                        )
                        self.return_to_text(asset, note, "system:visual-quality")
                        return {"status": "repairing", "asset_id": asset, "stage": "text07"}
                    self.db.execute("UPDATE assets SET state='visual_files_missing',updated_at=? WHERE id=?", (now(), asset))
                    print(f"Visual production blocked for {asset}: {visual_error[-3000:]}", file=sys.stderr, flush=True)
                    self.event(asset, rev, "visual.blocked", {"stage": "visual09", "reason": visual_error or "no generated media files"})
                    return {"status": "blocked", "asset_id": asset, "stage": stage, "error": "no generated media files"}
            blocked_handoff = stage in {"text07", "factcheck08", "text07_final"} and re.search(
                r"(?im)^\s*(?:STATUS:\s*)?BLOCKED\b|HANDOFF REJECTED|Чего не хватает для проведения фактчека", content
            )
            if blocked_handoff:
                self.db.execute(
                    "UPDATE jobs SET status='done',lease_owner=NULL,lease_until=NULL,updated_at=? WHERE id=?",
                    (now(), job["id"]),
                )
                asset_row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
                payload = json.loads(asset_row["input_json"])
                previous_repair = payload.get("internal_handoff_repair") or {}
                if int(previous_repair.get("attempt", 0)) >= 1:
                    self.db.execute(
                        "UPDATE assets SET state='internal_handoff_blocked',updated_at=? WHERE id=?",
                        (now(), asset),
                    )
                    self.event(asset, rev, "handoff.blocked", {"from_stage": stage})
                    return {"status": "blocked", "asset_id": asset, "stage": stage}
                new_rev = rev + 1
                payload["internal_handoff_repair"] = {
                    "attempt": 1,
                    "approved_plan_must_be_preserved": True,
                    "reason": content[:4000],
                }
                preserved = self.db.execute(
                    "SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current'",
                    (asset, rev),
                ).fetchall()
                self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, rev))
                self.db.execute(
                    "UPDATE jobs SET status='stale' WHERE asset_id=? AND revision=? AND status IN ('queued','waiting','running')",
                    (asset, rev),
                )
                self.db.execute(
                    "UPDATE assets SET revision=?,state='repairing_handoff',input_json=?,updated_at=? WHERE id=?",
                    (new_rev, json.dumps(payload, ensure_ascii=False), now(), asset),
                )
                for item in preserved:
                    if item["stage"] in {"research", "plan06"}:
                        self.db.execute(
                            """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                            VALUES(?,?,?,?,?,'current',?)""",
                            (asset, new_rev, item["stage"], item["path"], item["sha256"], now()),
                        )
                self.enqueue(asset, new_rev, "plan06")
                self.event(asset, new_rev, "handoff.repairing", {"from_stage": stage})
                return {"status": "repairing", "asset_id": asset, "stage": "plan06"}
            self.db.execute("UPDATE jobs SET status='done',lease_owner=NULL,lease_until=NULL,updated_at=? WHERE id=?", (now(), job["id"]))
            row = self.db.execute("SELECT factcheck_required FROM assets WHERE id=?", (asset,)).fetchone()
            index = STAGES.index(stage) + 1
            next_stage = STAGES[index]
            payload = json.loads(self.db.execute("SELECT input_json FROM assets WHERE id=?", (asset,)).fetchone()["input_json"])
            if stage == "research" and not payload.get("research_plan_confirmation_required"):
                next_stage = "plan06"
            internal_repair = False
            direct_text = False
            conditional_approved = False
            if stage == "plan06":
                current = self.db.execute("SELECT input_json FROM assets WHERE id=?", (asset,)).fetchone()
                current_payload = json.loads(current["input_json"])
                internal_repair = bool(current_payload.get("internal_handoff_repair"))
                direct_text = current_payload.get("finding_route") == "direct_text"
                if internal_repair or direct_text:
                    next_stage = "text07"
            if next_stage == "factcheck08" and not row["factcheck_required"]:
                self.event(asset, rev, "stage.skipped", {"stage": "factcheck08", "reason": "not required"})
                next_stage = "text07_final"
            if stage == "text07_final" and payload.get("conditional_text_approval"):
                conditional_approved = True
                payload["conditional_text_approval_applied"] = payload.pop("conditional_text_approval")
                self.db.execute(
                    "UPDATE assets SET input_json=?,updated_at=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False), now(), asset),
                )
                next_stage = "visual09"
                self.emit_reels_recording_packet(asset, rev)
            self.enqueue(asset, rev, next_stage)
            self.db.execute("UPDATE assets SET state=?,updated_at=? WHERE id=?", (f"{stage}_done", now(), asset))
            self.event(asset, rev, "stage.completed", {"stage": stage, "label": LABELS.get(stage, "[SYSTEM]"), "path": str(path), "sha256": digest, "internal_repair": internal_repair, "direct_text": direct_text, "conditional_approved": conditional_approved, "requires_plan_confirmation": bool(payload.get("research_plan_confirmation_required"))})
            if stage == "factcheck08":
                summary = content.split("ТЕХНИЧЕСКИЙ ОТЧЁТ", 1)[0].strip()
                if "СВОДКА ДЛЯ ТАТЫ" in summary:
                    summary = summary.split("СВОДКА ДЛЯ ТАТЫ", 1)[1].strip()
                if summary:
                    self.event(asset, rev, "reading.card", {
                        "stage": "reading", "summary": summary[:12000],
                    })
            return {"status": "done", "asset_id": asset, "stage": stage, "sha256": digest}
        except Exception as exc:
            error = str(exc)
            billing_paused = "HTTP 402" in error or "prepayment credits" in error.lower()
            if billing_paused:
                previous = self.db.execute("SELECT state FROM assets WHERE id=?", (asset,)).fetchone()["state"]
                self.db.execute(
                    """UPDATE jobs SET status='queued',attempts=0,available_at=?,lease_owner=NULL,
                       lease_until=NULL,last_error=?,updated_at=? WHERE id=?""",
                    ((datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                     error, now(), job["id"]),
                )
                self.db.execute(
                    "UPDATE assets SET state='waiting_funds',updated_at=? WHERE id=?",
                    (now(), asset),
                )
                if previous != "waiting_funds":
                    self.event(asset, rev, "billing.waiting", {"stage": stage})
                return {"status": "blocked", "asset_id": asset, "stage": stage,
                        "error": "Gemini balance depleted"}
            terminal = job["attempts"] >= job["max_attempts"]
            delay = min(300, 2 ** max(0, job["attempts"] - 1))
            self.db.execute("""UPDATE jobs SET status=?,available_at=?,lease_owner=NULL,lease_until=NULL,
              last_error=?,updated_at=? WHERE id=?""", ("dead" if terminal else "queued",
              (datetime.now(timezone.utc)+timedelta(seconds=delay)).isoformat(), str(exc), now(), job["id"]))
            self.db.execute("UPDATE assets SET state=?,updated_at=? WHERE id=?", ("dead_letter" if terminal else "retrying", now(), asset))
            self.event(asset, rev, "job.dead_letter" if terminal else "job.retry", {"stage": stage, "error": str(exc), "attempt": job["attempts"]})
            return {"status": "dead" if terminal else "retry", "asset_id": asset, "stage": stage, "error": str(exc)}

    def run_until_blocked(self, limit=100):
        results = []
        for _ in range(limit):
            result = self.run_once()
            results.append(result)
            if result["status"] in {"idle", "blocked", "dead"}:
                break
        return {"results": results, "last": results[-1]}

    def decide(self, asset, gate, decision, actor, note):
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        if not row:
            raise ValueError("unknown asset")
        rev = row["revision"]
        job = self.db.execute("SELECT * FROM jobs WHERE asset_id=? AND revision=? AND stage=?", (asset, rev, gate)).fetchone()
        if not job or job["status"] != "waiting":
            raise ValueError(f"{gate} is not awaiting a decision")
        self.db.execute("INSERT INTO decisions(asset_id,revision,gate,decision,actor,note,created_at) VALUES(?,?,?,?,?,?,?)",
                        (asset, rev, gate, decision, actor, note, now()))
        self.db.execute("UPDATE jobs SET status='done',updated_at=? WHERE id=?", (now(), job["id"]))
        if decision == "approved":
            if gate == "release":
                # An authorization record, not a publishing side effect.
                self.db.execute("UPDATE assets SET state='release_authorized',updated_at=? WHERE id=?", (now(), asset))
            elif gate == "gate_text" and json.loads(row["input_json"]).get(
                "content_kind"
            ) == "urgent_reels":
                # A self-published urgent Reels ends at the approved script.
                # It must not silently start visuals or publication.
                self.db.execute(
                    "UPDATE assets SET state='urgent_reels_approved',updated_at=? WHERE id=?",
                    (now(), asset),
                )
                self.event(asset, rev, "urgent_reels.approved", {
                    "stage": "reels_scripts", "actor": actor,
                })
            else:
                self.enqueue(asset, rev, STAGES[STAGES.index(gate)+1])
                self.db.execute("UPDATE assets SET state=?,updated_at=? WHERE id=?", (f"{gate}_approved", now(), asset))
                if gate == "gate_text":
                    self.emit_reels_recording_packet(asset, rev)
        else:
            restart = {"gate1": "plan06", "gate_text": "text07", "gate2": "visual09"}.get(gate)
            if restart:
                new_rev = rev + 1
                payload = json.loads(row["input_json"])
                feedback = payload.setdefault("tata_feedback", [])
                feedback.append({"gate": gate, "note": note, "revision": rev})
                keep_before = STAGES.index(restart)
                preserved = self.db.execute(
                    "SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current'",
                    (asset, rev),
                ).fetchall()
                self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, rev))
                self.db.execute("UPDATE jobs SET status='stale' WHERE asset_id=? AND revision=? AND status IN ('queued','waiting','running')", (asset, rev))
                self.db.execute("UPDATE assets SET revision=?,state='revising',input_json=?,updated_at=? WHERE id=?",
                                (new_rev, json.dumps(payload, ensure_ascii=False), now(), asset))
                for item in preserved:
                    if item["stage"] in STAGES and STAGES.index(item["stage"]) < keep_before:
                        self.db.execute("""INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                          VALUES(?,?,?,?,?,'current',?)""",
                          (asset, new_rev, item["stage"], item["path"], item["sha256"], now()))
                self.enqueue(asset, new_rev, restart)
            else:
                state = "research_saved_not_planned" if gate == "gate_research" else f"{gate}_rejected"
                self.db.execute("UPDATE assets SET state=?,updated_at=? WHERE id=?", (state, now(), asset))
        self.event(asset, rev, "gate.decided", {"gate": gate, "decision": decision, "actor": actor, "note": note, "label": "[GATE]"})
        return self.status(asset)

    def redo(self, asset, note):
        """Resume a material stopped by an older rejected-gate implementation."""
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        if not row:
            raise ValueError("unknown asset")
        gate = str(row["state"]).removesuffix("_rejected")
        restart = {"gate1": "plan06", "gate_text": "text07", "gate2": "visual09"}.get(gate)
        if not restart or row["state"] != f"{gate}_rejected":
            raise ValueError("material is not awaiting a rejected-gate redo")
        rev, new_rev = row["revision"], row["revision"] + 1
        payload = json.loads(row["input_json"])
        payload.setdefault("tata_feedback", []).append({"gate": gate, "note": note, "revision": rev})
        keep_before = STAGES.index(restart)
        preserved = self.db.execute(
            "SELECT stage,path,sha256 FROM artifacts WHERE asset_id=? AND revision=? AND status='current'",
            (asset, rev),
        ).fetchall()
        self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, rev))
        self.db.execute("UPDATE assets SET revision=?,state='revising',input_json=?,updated_at=? WHERE id=?",
                        (new_rev, json.dumps(payload, ensure_ascii=False), now(), asset))
        for item in preserved:
            if item["stage"] in STAGES and STAGES.index(item["stage"]) < keep_before:
                self.db.execute("""INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
                  VALUES(?,?,?,?,?,'current',?)""",
                  (asset, new_rev, item["stage"], item["path"], item["sha256"], now()))
        self.enqueue(asset, new_rev, restart)
        return self.status(asset)

    def revise(self, asset, payload):
        row = self.db.execute("SELECT * FROM assets WHERE id=?", (asset,)).fetchone()
        if not row:
            raise ValueError("unknown asset")
        old, rev = row["revision"], row["revision"] + 1
        self.db.execute("UPDATE artifacts SET status='stale' WHERE asset_id=? AND revision=?", (asset, old))
        self.db.execute("UPDATE jobs SET status='stale' WHERE asset_id=? AND revision=? AND status IN ('queued','waiting','running')", (asset, old))
        self.db.execute("UPDATE assets SET revision=?,state='queued',input_json=?,updated_at=? WHERE id=?",
                        (rev, json.dumps(payload, ensure_ascii=False), now(), asset))
        self.enqueue(asset, rev, "research")
        self.event(asset, rev, "asset.revised", {"supersedes": old})
        return self.status(asset)

    def status(self, asset=None):
        query = "SELECT * FROM assets" + (" WHERE id=?" if asset else " ORDER BY created_at")
        rows = self.db.execute(query, (asset,) if asset else ()).fetchall()
        values = []
        for row in rows:
            item = dict(row)
            item["factcheck_required"] = bool(item["factcheck_required"])
            item["jobs"] = [dict(x) for x in self.db.execute("SELECT stage,status,attempts,max_attempts,last_error FROM jobs WHERE asset_id=? AND revision=? ORDER BY id", (row["id"], row["revision"]))]
            item["artifacts"] = [dict(x) for x in self.db.execute("SELECT stage,path,sha256,status FROM artifacts WHERE asset_id=? ORDER BY id", (row["id"],))]
            values.append(item)
        if asset and not values:
            raise ValueError("unknown asset")
        return values[0] if asset else {"assets": values}

    def events(self, asset=None):
        rows = self.db.execute("SELECT * FROM events" + (" WHERE asset_id=?" if asset else "") + " ORDER BY id", (asset,) if asset else ()).fetchall()
        return {"events": [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]}


def payload(value):
    if value == "-":
        return json.load(sys.stdin)
    path = Path(value)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"brief": value}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(".content-os"))
    parser.add_argument("--config", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    submit = commands.add_parser("submit")
    submit.add_argument("asset_id"); submit.add_argument("input")
    submit.add_argument("--cycle", default="default"); submit.add_argument("--factcheck", action="store_true")
    submit.add_argument("--idempotency-key")
    commands.add_parser("run-once")
    run = commands.add_parser("run-until-blocked"); run.add_argument("--limit", type=int, default=100)
    for name in ("approve", "reject"):
        p = commands.add_parser(name); p.add_argument("asset_id"); p.add_argument("gate", choices=sorted(GATES)); p.add_argument("--actor", required=True); p.add_argument("--note", default="")
    revise = commands.add_parser("revise"); revise.add_argument("asset_id"); revise.add_argument("input")
    status = commands.add_parser("status"); status.add_argument("asset_id", nargs="?")
    events = commands.add_parser("events"); events.add_argument("asset_id", nargs="?")
    commands.add_parser("telegram-poll-once")
    commands.add_parser("telegram-discover")
    serve = commands.add_parser("serve"); serve.add_argument("--interval", type=float, default=2)
    args = parser.parse_args()
    try:
        app = Orchestrator(args.root, args.config)
        if args.command == "init": app.init(); result = {"initialized": True, "database": str(app.db_path)}
        elif args.command == "submit": result = app.submit(args.asset_id, args.cycle, payload(args.input), args.factcheck, args.idempotency_key)
        elif args.command == "run-once": result = app.run_once()
        elif args.command == "run-until-blocked": result = app.run_until_blocked(args.limit)
        elif args.command in ("approve", "reject"): result = app.decide(args.asset_id, args.gate, "approved" if args.command == "approve" else "rejected", args.actor, args.note)
        elif args.command == "revise": result = app.revise(args.asset_id, payload(args.input))
        elif args.command == "status": result = app.status(args.asset_id)
        elif args.command == "telegram-poll-once": result = app.telegram_poll_once()
        elif args.command == "telegram-discover": result = app.telegram_discover()
        elif args.command == "serve": app.init(); app.serve(args.interval); return
        else: result = app.events(args.asset_id)
        emit(result)
    except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError) as exc:
        emit({"error": str(exc)}); raise SystemExit(1)


if __name__ == "__main__":
    main()
