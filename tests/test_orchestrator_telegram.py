"""Mocked Telegram transport and approval ingress tests; no network or publishing."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "coordinator"))
import orchestrator


class Response:
    def __init__(self, value): self.value = value
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self): return json.dumps({"ok": True, "result": self.value}).encode()


class Telegram(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.root = Path(self.temp.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"telegram": {"control_chat_id": "-1001",
          "allowed_user_ids": [42], "topics": {"research": 11, "plan06": 12,
          "text07": 13, "factcheck08": 14, "visual09": 15, "publication/gates": 16,
          "decisions": 17}}}))
        self.calls, self.updates = [], []

    def tearDown(self): self.temp.cleanup()

    def urlopen(self, request, timeout=0):
        method = request.full_url.rsplit("/", 1)[-1]
        if "?" in method:
            method, query = method.split("?", 1)
            values = urllib.parse.parse_qs(query)
        else:
            values = urllib.parse.parse_qs(request.data.decode()) if request.data else {}
        self.calls.append((method, values))
        if method == "getUpdates": return Response(self.updates)
        if method == "getMe": return Response({"id": 9, "username": "control_bot"})
        if method == "getFile": return Response({"file_path": "photos/template.jpg"})
        return Response({"message_id": len(self.calls)})

    def app(self): return orchestrator.Orchestrator(self.root, self.config)

    def test_director_export_link_is_private_and_expires(self):
        app = self.app(); app.init()
        with patch.dict(os.environ, {"RAILWAY_PUBLIC_DOMAIN": "content-os.example"}):
            link = app.create_director_export()
        self.assertTrue(link.startswith("https://content-os.example/director/"))
        token = link.rsplit("/", 1)[-1]
        row = app.db.execute(
            "SELECT status,expires_at FROM director_exports WHERE token=?", (token,)
        ).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertGreater(orchestrator.datetime.fromisoformat(row["expires_at"]),
                           orchestrator.datetime.now(orchestrator.timezone.utc))

    def test_director_export_requires_public_domain(self):
        app = self.app(); app.init()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "публичный адрес"):
                app.create_director_export()

    def test_weekly_text_topic_does_not_approve_urgent_reels(self):
        app = self.app(); app.init()
        stamp = orchestrator.now()
        for asset, kind, updated in (
            ("weekly", None, "2026-12-01T10:00:00+00:00"),
            ("urgent", "urgent_reels", "2026-12-01T11:00:00+00:00"),
        ):
            app.db.execute(
                """INSERT INTO assets
                   (id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
                   VALUES(?,?,'waiting_gate_text',0,?,?,?,?)""",
                (asset, "cycle", str(self.root / asset),
                 json.dumps({"content_kind": kind}), stamp, updated),
            )
        with patch.object(app, "decide", return_value={"id": "weekly"}) as decide:
            result, route = app.telegram_apply_topic_text(
                "text07", "Утверждаю", "42", 901, 902
            )
        self.assertEqual(route, "approve")
        self.assertEqual(decide.call_args.args[0], "weekly")

    def test_exact_natural_release_queues_reels_once(self):
        app = self.app(); app.init()
        video = self.root / "ready.mp4"; video.write_bytes(b"video")
        workspace = self.root / "assets" / "ready-reels-42"
        visual = workspace / "v1" / "visual_files"
        visual.mkdir(parents=True); (visual / "cover.jpg").write_bytes(b"jpeg")
        stamp = orchestrator.now()
        app.db.execute(
            """INSERT INTO assets
               (id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            ("ready-reels-42", "cycle", "waiting_release", 0, str(workspace),
             json.dumps({"content_kind": "ready_reels", "video_path": str(video),
                         "cover_title": "Время есть — отдохнуть не получается"}, ensure_ascii=False),
             stamp, stamp),
        )
        app.db.execute(
            """INSERT INTO jobs
               (asset_id,revision,stage,status,idempotency_key,available_at,created_at,updated_at)
               VALUES(?,1,'release','waiting',?,?,?,?)""",
            ("ready-reels-42", "ready-reels-42:1:release", stamp, stamp, stamp),
        )
        app.db.execute(
            """INSERT INTO decisions(asset_id,revision,gate,decision,actor,note,created_at)
               VALUES(?,1,'gate2','approved','tata','approved cover',?)""",
            ("ready-reels-42", stamp),
        )
        queued = {"slot_id": "ready-reels-42-v1", "commit": "abc123", "manifest": {}}
        with patch.object(orchestrator, "queue_autopost", return_value=queued) as release:
            result, route = app.telegram_apply_topic_text(
                "publication/gates", "Утверждаю, публикуй", "42", 90, 91
            )
            self.assertEqual(route, "publish")
            self.assertEqual(result["status"], "queued_for_publication")
            self.assertEqual(app.status("ready-reels-42")["state"], "release_authorized")
            self.assertEqual(release.call_count, 1)
            with self.assertRaisesRegex(ValueError, "повтор заблокирован"):
                app.telegram_apply_topic_text(
                    "publication/gates", "Утверждаю, публикуй", "42", 92, 93
                )
        publication = app.db.execute("SELECT * FROM publications").fetchone()
        self.assertEqual(publication["status"], "queued")

    def test_release_reuses_prepared_jpeg_after_failed_attempt(self):
        app = self.app(); app.init()
        video = self.root / "ready.mp4"; video.write_bytes(b"video")
        workspace = self.root / "assets" / "ready-reels-retry"
        visual = workspace / "v1" / "visual_files"; visual.mkdir(parents=True)
        (visual / "cover.png").write_bytes(b"png")
        prepared = visual / "approved-reels-cover.jpg"; prepared.write_bytes(b"jpeg")
        stamp = orchestrator.now()
        app.db.execute(
            """INSERT INTO assets
               (id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            ("ready-reels-retry", "cycle", "release_authorized", 0, str(workspace),
             json.dumps({"content_kind": "ready_reels", "video_path": str(video),
                         "cover_title": "Title"}), stamp, stamp),
        )
        app.db.execute(
            """INSERT INTO decisions(asset_id,revision,gate,decision,actor,note,created_at)
               VALUES(?,1,'gate2','approved','tata','approved cover',?)""",
            ("ready-reels-retry", stamp),
        )
        with patch.object(orchestrator, "queue_autopost",
                          return_value={"slot_id": "ready-reels-retry-v1", "commit": "abc"}) as release:
            app.queue_ready_reels_publication("ready-reels-retry")
        self.assertEqual(Path(release.call_args.args[2]), prepared)

    def test_release_queues_approved_carousel_once(self):
        app = self.app(); app.init()
        workspace = self.root / "assets" / "carousel-1"
        visual = workspace / "v1" / "visual_files"; visual.mkdir(parents=True)
        (visual / "01.jpg").write_bytes(b"one")
        (visual / "02.jpg").write_bytes(b"two")
        stamp = orchestrator.now()
        app.db.execute(
            """INSERT INTO assets
               (id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            ("carousel-1", "cycle", "release_authorized", 0, str(workspace),
             json.dumps({"content_kind": "carousel", "publication_caption": "Caption",
                         "publication_networks": ["ig", "tg"]}), stamp, stamp),
        )
        for gate in ("gate2", "release"):
            app.db.execute(
                """INSERT INTO decisions(asset_id,revision,gate,decision,actor,note,created_at)
                   VALUES(?,1,?,'approved','tata','approved',?)""",
                ("carousel-1", gate, stamp),
            )
        queued = {"slot_id": "carousel-1-v1", "commit": "abc", "manifest": {}}
        with patch.object(orchestrator, "queue_autopost_bundle", return_value=queued) as release:
            result = app.queue_authorized_publication("carousel-1")
        self.assertEqual(result["status"], "queued_for_publication")
        self.assertEqual([path.name for path in release.call_args.args[1]], ["01.jpg", "02.jpg"])
        self.assertEqual(release.call_args.kwargs["networks"], ["ig", "tg"])
        with self.assertRaisesRegex(ValueError, "повтор заблокирован"):
            app.queue_authorized_publication("carousel-1")

    def test_release_restores_missing_video_from_telegram(self):
        app = self.app(); app.init()
        workspace = self.root / "assets" / "ready-reels-restore"
        visual = workspace / "v1" / "visual_files"; visual.mkdir(parents=True)
        cover = visual / "reels-cover.jpg"; cover.write_bytes(b"jpeg")
        stamp = orchestrator.now()
        app.db.execute(
            """INSERT INTO telegram_media
               (update_id,message_id,media_group_id,kind,telegram_file_id,local_path,caption,created_at)
               VALUES(77,1,'','video','tg-file','/missing/reel.mp4','готовый ролик',?)""",
            (stamp,),
        )
        app.db.execute(
            """INSERT INTO assets
               (id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            ("ready-reels-restore", "cycle", "release_authorized", 0, str(workspace),
             json.dumps({"content_kind": "ready_reels", "video_path": "/missing/reel.mp4",
                         "telegram_update_id": 77, "cover_title": "Title"}), stamp, stamp),
        )
        app.db.execute(
            """INSERT INTO decisions(asset_id,revision,gate,decision,actor,note,created_at)
               VALUES(?,1,'gate2','approved','tata','approved cover',?)""",
            ("ready-reels-restore", stamp),
        )
        with patch.object(app, "telegram_download", return_value=(b"restored-video", ".mp4")), \
             patch.object(orchestrator, "queue_autopost",
                          return_value={"slot_id": "ready-reels-restore-v1", "commit": "abc"}) as release:
            app.queue_ready_reels_publication("ready-reels-restore")
        restored = Path(release.call_args.args[1])
        self.assertTrue(restored.is_file())
        self.assertEqual(restored.read_bytes(), b"restored-video")

    def test_publication_alias_routes_exact_release_command(self):
        app = self.app(); app.init()
        video = self.root / "alias.mp4"; video.write_bytes(b"video")
        workspace = self.root / "assets" / "ready-reels-alias"
        visual = workspace / "v1" / "visual_files"; visual.mkdir(parents=True)
        (visual / "cover.jpg").write_bytes(b"jpeg")
        stamp = orchestrator.now()
        app.db.execute(
            """INSERT INTO assets
               (id,cycle_id,state,factcheck_required,workspace,input_json,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            ("ready-reels-alias", "cycle", "waiting_release", 0, str(workspace),
             json.dumps({"content_kind": "ready_reels", "video_path": str(video),
                         "cover_title": "Title"}), stamp, stamp),
        )
        app.db.execute(
            """INSERT INTO jobs
               (asset_id,revision,stage,status,idempotency_key,available_at,created_at,updated_at)
               VALUES(?,1,'release','waiting',?,?,?,?)""",
            ("ready-reels-alias", "ready-reels-alias:1:release", stamp, stamp, stamp),
        )
        app.db.execute(
            """INSERT INTO decisions(asset_id,revision,gate,decision,actor,note,created_at)
               VALUES(?,1,'gate2','approved','tata','approved cover',?)""",
            ("ready-reels-alias", stamp),
        )
        with patch.object(orchestrator, "queue_autopost",
                          return_value={"slot_id": "ready-reels-alias-v1", "commit": "abc"}):
            result, route = app.telegram_apply_topic_text(
                "publications", "Утверждаю публикуй", "42", 99, 100
            )
        self.assertEqual(route, "publish")
        self.assertEqual(result["status"], "queued_for_publication")

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_topic_routing_and_delivery_ledger(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            app.event("asset", 1, "stage.completed", {"stage": "plan06", "label": "[06 PLAN]"})
            send = [v for m, v in self.calls if m == "sendMessage" and v.get("message_thread_id") == ["12"]]
            self.assertEqual(len(send), 1)
            self.assertIn("План собран в техническом формате", send[0]["text"][0])
            row = app.db.execute("SELECT status FROM telegram_deliveries ORDER BY event_id DESC LIMIT 1").fetchone()
            self.assertEqual(row["status"], "sent")
            self.assertNotIn("super-secret", json.dumps(self.calls))
            app.event("asset", 1, "gate.waiting", {"gate": "gate1", "label": "[GATE]"})
            decisions = [v for m, v in self.calls if m == "sendMessage" and v.get("message_thread_id") == ["17"]]
            self.assertEqual(len(decisions), 1)
            self.assertIn("Утверждаю план", decisions[0]["text"][0])
            self.assertNotIn("/approve", decisions[0]["text"][0])

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_failed_delivery_is_retried_without_duplicate(self):
        app = self.app(); app.init()
        with patch.object(app, "telegram_call", side_effect=ValueError("offline")):
            app.event("asset", 1, "gate.waiting", {"gate": "gate1", "label": "[GATE]"})
        failed = app.db.execute(
            "SELECT * FROM telegram_deliveries ORDER BY event_id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(failed["status"], "failed")
        app.db.execute(
            "UPDATE telegram_deliveries SET updated_at='2000-01-01T00:00:00+00:00' WHERE event_id=?",
            (failed["event_id"],),
        )
        with patch.object(app, "telegram_call", return_value={"message_id": 77}) as send:
            self.assertEqual(app.retry_telegram_deliveries(), 1)
            self.assertEqual(app.retry_telegram_deliveries(), 0)
        self.assertEqual(send.call_count, 1)
        sent = app.db.execute(
            "SELECT * FROM telegram_deliveries WHERE event_id=? AND part=?",
            (failed["event_id"], failed["part"]),
        ).fetchone()
        self.assertEqual(sent["status"], "sent")

    def test_creates_and_persists_missing_reading_topic_once(self):
        app = self.app(); app.init()
        with patch.object(app, "telegram_call", side_effect=[{"message_thread_id": 18}, {"message_id": 1}]) as call:
            self.assertEqual(app.ensure_telegram_topic("reading", "Почитать"), 18)
            self.assertEqual(app.ensure_telegram_topic("reading", "Почитать"), 18)
        self.assertEqual(call.call_args_list[0].args, ("createForumTopic", {
            "chat_id": "-1001", "name": "Почитать",
        }))
        saved = json.loads((self.root / "telegram_topics.json").read_text())
        self.assertEqual(saved["reading"], 18)

    def test_reels_recording_packet_uses_separate_scripts_topic(self):
        payload = json.loads(self.config.read_text())
        payload["telegram"]["topics"]["reels_scripts"] = 19
        self.config.write_text(json.dumps(payload))
        app = self.app(); app.init()
        thread, key = app.telegram_topic({"event": "reels.recording_packet", "stage": "text07_final"})
        self.assertEqual((thread, key), (19, "reels_scripts"))

    def test_hybrid_research_text_waits_for_director_without_starting_workflow(self):
        payload = json.loads(self.config.read_text())
        payload["hybrid_director"] = True
        self.config.write_text(json.dumps(payload))
        app = self.app(); app.init()
        response, route = app.telegram_apply_topic_text(
            "research", "На следующую неделю. Текущую не менять", "42", 301, 77
        )
        self.assertEqual(route, "inbox")
        self.assertEqual(response["state"], "waiting_director")
        self.assertEqual(app.db.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 0)
        item = app.db.execute("SELECT * FROM editorial_inbox WHERE update_id=301").fetchone()
        self.assertEqual(item["status"], "waiting_director")
        self.assertIn("Текущую не менять", item["text"])
        self.assertEqual(item["thread_id"], 11)

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_hybrid_research_attachment_is_saved_as_director_intake(self):
        payload = json.loads(self.config.read_text())
        payload["hybrid_director"] = True
        self.config.write_text(json.dumps(payload))
        update = {"update_id": 302, "message": {"message_id": 78,
          "message_thread_id": 11, "chat": {"id": -1001}, "from": {"id": 42},
          "caption": "Понравилась подача, не копировать",
          "photo": [{"file_id": "photo-large"}]}}
        app = self.app(); app.init()
        saved = self.root / "intake" / "editorial" / "telegram-302.jpg"
        with patch.object(app, "telegram_call", side_effect=[[update], {"message_id": 90}]), \
             patch.object(app, "telegram_download", return_value=(b"image", ".jpg")):
            result = app.telegram_poll_once()
        self.assertEqual(result["updates"][0]["reason"], "editorial_inbox")
        self.assertTrue(saved.is_file())
        self.assertEqual(app.db.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 0)
        item = app.db.execute("SELECT * FROM editorial_inbox WHERE update_id=302").fetchone()
        self.assertEqual(item["local_path"], str(saved))

    def test_urgent_reels_uses_short_science_route_and_stops_before_visuals(self):
        payload = json.loads(self.config.read_text())
        payload["telegram"]["topics"]["reels_scripts"] = 19
        self.config.write_text(json.dumps(payload))
        app = self.app(); app.init()
        response, route = app.telegram_apply_topic_text(
            "reels_scripts",
            "Хочу раскрыть своими словами, почему отдых не нужно заслуживать",
            "42", 401, 88, "telegram_voice",
        )
        self.assertEqual(route, "urgent_reels")
        result = app.run_until_blocked()
        self.assertEqual(result["last"]["gate"], "gate_text")
        stages = [row[0] for row in app.db.execute(
            "SELECT stage FROM jobs WHERE asset_id=? ORDER BY id", (response["id"],)
        ).fetchall()]
        self.assertEqual(stages, ["text07", "factcheck08", "text07_final", "gate_text"])
        final_event = app.db.execute(
            """SELECT e.* FROM events e WHERE asset_id=? AND type='stage.completed'
               AND json_extract(payload_json,'$.stage')='text07_final'""",
            (response["id"],),
        ).fetchone()
        thread, key = app.telegram_topic({
            "event": "stage.completed", "stage": "text07_final",
            "asset_id": response["id"], "revision": 1,
        })
        self.assertIsNotNone(final_event)
        self.assertEqual((thread, key), (19, "reels_scripts"))

        approved, approval_route = app.telegram_apply_topic_text(
            "reels_scripts", "Утверждаю", "42", 402, 89
        )
        self.assertEqual(approval_route, "approve")
        self.assertEqual(approved["state"], "urgent_reels_approved")
        self.assertIsNone(app.db.execute(
            "SELECT 1 FROM jobs WHERE asset_id=? AND stage='visual09'", (response["id"],)
        ).fetchone())
        self.assertIsNone(app.db.execute(
            "SELECT 1 FROM jobs WHERE asset_id=? AND stage='release'", (response["id"],)
        ).fetchone())

    def test_science_reading_card_routes_only_to_reading_topic(self):
        payload = json.loads(self.config.read_text())
        payload["telegram"]["topics"]["reading"] = 18
        self.config.write_text(json.dumps(payload))
        app = self.app(); app.init()
        self.assertEqual(app.telegram_topic({
            "event": "reading.card", "stage": "reading"
        }), (18, "reading"))

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_human_plan_is_split_by_day_and_technical_appendix_is_hidden(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            artifact = self.root / "plan.txt"
            artifact.write_text("""ПЛАН ДЛЯ ТАТЫ
НЕДЕЛЯ: 30.11–06.12
КРАТКО: одна связная неделя.
ДЕНЬ: ПОНЕДЕЛЬНИК
ТЕМА: Отдых
ФОРМАТ: Reels
ГЛАВНАЯ МЫСЛЬ: отдых не награда.
ЧТО НУЖНО ОТ ТАТЫ: записать видео.
ЗАПАСНОЙ ВАРИАНТ: текст.
ДЕНЬ: ВТОРНИК
ТЕМА: Границы
ФОРМАТ: карусель
ГЛАВНАЯ МЫСЛЬ: назвать приоритет.
ЧТО НУЖНО ОТ ТАТЫ: ничего.
ЗАПАСНОЙ ВАРИАНТ: готовый визуал.
ЧТО НУЖНО УТВЕРДИТЬ
Темы и форматы.
ТЕХНИЧЕСКОЕ ПРИЛОЖЕНИЕ
READINESS TABLE SECRET""")
            app.event("asset", 1, "stage.completed", {"stage": "plan06", "path": str(artifact)})
        sent = [v["text"][0] for m, v in self.calls if m == "sendMessage"]
        self.assertTrue(any("ПОНЕДЕЛЬНИК" in value for value in sent))
        self.assertTrue(any("ВТОРНИК" in value for value in sent))
        self.assertFalse(any("READINESS TABLE" in value for value in sent))

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_blocked_writer_handoff_is_not_shown_as_a_text(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            artifact = self.root / "text07.txt"
            artifact.write_text(
                "STATUS: BLOCKED\nHANDOFF REJECTED\nCORE PROBLEM missing",
                encoding="utf-8",
            )
            app.event("asset", 1, "stage.completed", {"stage": "text07", "path": str(artifact)})
            sent = [v["text"][0] for m, v in self.calls if m == "sendMessage"]
            self.assertTrue(any("Ничего делать не нужно" in value for value in sent))
            self.assertFalse(any("CORE PROBLEM missing" in value for value in sent))

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_blocked_factcheck_is_hidden_from_tata(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            artifact = self.root / "factcheck.txt"
            artifact.write_text(
                "STATUS: BLOCKED\nЧего не хватает для проведения фактчека:\nCLAIMS LIST",
                encoding="utf-8",
            )
            app.event("asset", 1, "stage.completed", {"stage": "factcheck08", "path": str(artifact)})
            sent = [v["text"][0] for m, v in self.calls if m == "sendMessage"]
            self.assertFalse(sent)
            self.assertFalse(any("CLAIMS LIST" in value for value in sent))

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_first_draft_and_science_stay_internal(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            draft = self.root / "draft.txt"
            draft.write_text("Большой внутренний черновик", encoding="utf-8")
            app.event("asset", 1, "stage.completed", {"stage": "text07", "path": str(draft)})
            self.assertFalse(any(m == "sendMessage" for m, _ in self.calls))

            science = self.root / "science.txt"
            science.write_text(
                "СВОДКА ДЛЯ ТАТЫ\n— Проверена формулировка.\n— Фраза А заменена на Б.\n"
                "ТЕХНИЧЕСКИЙ ОТЧЁТ\nCLAIMS LIST SECRET",
                encoding="utf-8",
            )
            app.event("asset", 1, "stage.completed", {"stage": "factcheck08", "path": str(science)})
            sent = [v["text"][0] for m, v in self.calls if m == "sendMessage"]
            self.assertFalse(sent)
            self.assertFalse(any("CLAIMS LIST SECRET" in value for value in sent))

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_final_text_is_shown_by_day_without_service_header(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            final = self.root / "final.txt"
            final.write_text(
                "STATUS: APPROVED\nФИНАЛЬНЫЙ ПАКЕТ ДЛЯ ТАТЫ\n"
                "ДЕНЬ 1\nГотовый текст один.\nДЕНЬ 2\nГотовый текст два.\n"
                "ТЕХНИЧЕСКОЕ ПРИЛОЖЕНИЕ\nHANDOFF SECRET",
                encoding="utf-8",
            )
            app.event("asset", 1, "stage.completed", {"stage": "text07_final", "path": str(final)})
            sent = [v["text"][0] for m, v in self.calls if m == "sendMessage"]
            joined = "\n".join(sent)
            self.assertIn("Готовый текст один", joined)
            self.assertIn("Готовый текст два", joined)
            self.assertNotIn("STATUS", joined)
            self.assertNotIn("HANDOFF SECRET", joined)

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_visual_technical_record_is_hidden_from_tata(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            artifact = self.root / "visual.txt"
            artifact.write_text(
                "CAROUSEL PRODUCTION: COMPLETE\nAsset ID: secret\nPhoto Face Check: PASS",
                encoding="utf-8",
            )
            app.event("asset", 1, "stage.completed", {"stage": "visual09", "path": str(artifact)})
            sent = "\n".join(v["text"][0] for m, v in self.calls if m == "sendMessage")
            self.assertIn("Визуальные файлы готовы", sent)
            self.assertNotIn("Asset ID", sent)
            self.assertNotIn("Photo Face Check", sent)

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_auth_duplicate_approve_reject_and_status(self):
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init(); app.submit("a", "c", {"brief": "x"}, False)
            app.run_until_blocked()
            self.updates = [
              {"update_id": 1, "message": {"chat": {"id": -1001}, "from": {"id": 99}, "text": "/approve a gate1 nope"}},
              {"update_id": 2, "message": {"chat": {"id": -1001}, "from": {"id": 42}, "text": "ok"}},
              {"update_id": 3, "message": {"chat": {"id": -1001}, "from": {"id": 42}, "text": "/approve a gate1 reviewed"}},
              {"update_id": 4, "message": {"chat": {"id": -1001}, "from": {"id": 42}, "text": "/status a"}},
            ]
            result = app.telegram_poll_once()
            self.assertEqual([x["status"] for x in result["updates"]], ["ignored", "rejected", "handled", "handled"])
            self.assertEqual(app.status("a")["state"], "gate1_approved")
            self.assertEqual(app.telegram_poll_once()["updates"], [])  # checkpoint + duplicate protection
            count = app.db.execute("SELECT count(*) FROM decisions").fetchone()[0]
            self.assertEqual(count, 1)
            self.assertFalse(any("publish.py" in str(call) for call in self.calls))

            app.run_until_blocked()
            self.updates = [{"update_id": 5, "message": {"chat": {"id": -1001}, "from": {"id": 42}, "text": "/reject a gate_text needs work"}}]
            app.telegram_poll_once()
            revised = app.status("a")
            self.assertEqual(revised["revision"], 2)
            self.assertEqual(revised["state"], "revising")
            self.assertEqual(revised["jobs"][0]["stage"], "text07")

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_visual_reference_is_saved_in_visual_topic(self):
        def transport(request, timeout=0):
            url = request if isinstance(request, str) else request.full_url
            if "/file/bot" in url:
                class BinaryResponse:
                    def __enter__(self): return self
                    def __exit__(self, *args): return False
                    def read(self, *args): return b"fake-jpeg"
                return BinaryResponse()
            return self.urlopen(request, timeout)
        self.updates = [{"update_id": 20, "message": {"message_id": 9,
          "message_thread_id": 15, "media_group_id": "album-1",
          "chat": {"id": -1001}, "from": {"id": 42}, "caption": "обложка",
          "photo": [{"file_id": "small"}, {"file_id": "large"}]}}]
        with patch("urllib.request.urlopen", transport):
            app = self.app(); app.init()
            result = app.telegram_poll_once()
        self.assertEqual(result["updates"][0]["reason"], "visual_reference")
        row = app.db.execute("SELECT * FROM telegram_media").fetchone()
        self.assertEqual(row["media_group_id"], "album-1")
        self.assertEqual(row["caption"], "обложка")
        self.assertTrue(Path(row["local_path"]).is_file())

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_failed_media_download_is_not_checkpointed(self):
        update = {"update_id": 21, "message": {"message_id": 10,
          "message_thread_id": 15, "chat": {"id": -1001}, "from": {"id": 42},
          "caption": "Готовый Reels на сегодня",
          "video": {"file_id": "video", "mime_type": "video/mp4"}}}
        app = self.app(); app.init()
        with patch.object(app, "telegram_call", return_value=[update]), patch.object(
            app, "telegram_save_visual_reference",
            side_effect=ValueError("Не удалось скачать файл из Telegram"),
        ):
            with self.assertRaisesRegex(ValueError, "Не удалось скачать"):
                app.telegram_poll_once()

        self.assertIsNone(app.db.execute(
            "SELECT 1 FROM telegram_updates WHERE update_id=21"
        ).fetchone())
        self.assertIsNone(app.db.execute(
            "SELECT value FROM settings WHERE key='telegram_update_id'"
        ).fetchone())

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "super-secret"}, clear=False)
    def test_plain_research_text_and_new_case_voice_route_without_commands(self):
        self.updates = [{"update_id": 30, "message": {"message_id": 10,
          "message_thread_id": 11, "chat": {"id": -1001}, "from": {"id": 42},
          "text": "Исследуй, почему люди откладывают отдых"}}]
        with patch("urllib.request.urlopen", self.urlopen):
            app = self.app(); app.init()
            result = app.telegram_poll_once()
        self.assertEqual(result["updates"][0]["reason"], "new")
        payload = json.loads(app.db.execute("SELECT input_json FROM assets").fetchone()[0])
        self.assertIn("откладывают отдых", payload["brief"])
        self.assertTrue(payload["research_plan_confirmation_required"])
        app.run_until_blocked()
        self.assertEqual(response_state := app.db.execute(
            "SELECT state FROM assets ORDER BY created_at LIMIT 1"
        ).fetchone()[0], "waiting_gate_research")
        approved, approval_route = app.telegram_apply_topic_text(
            "research", "Да, в план", "42", 32, 12
        )
        self.assertEqual(approval_route, "approve")
        self.assertEqual(approved["state"], "gate_research_approved")
        approved_payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id=?", (approved["id"],)
        ).fetchone()[0])
        self.assertEqual(approved_payload["finding_route"], "placement_proposal")

        response, routed = app.telegram_apply_topic_text(
            "visual09", "Новый кейс. Женщина не разрешает себе отдыхать", "42", 31, 11,
            "telegram_voice")
        self.assertEqual(routed, "new_case")
        case_payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id=?", (response["id"],)
        ).fetchone()[0])
        self.assertEqual(case_payload["content_kind"], "composite_case")

    def test_research_finding_can_bypass_calendar_for_direct_text(self):
        app = self.app(); app.init()
        response = app.submit("finding", "c", {
            "brief": "source", "source": "telegram_text",
            "research_plan_confirmation_required": True,
        }, True)
        app.run_until_blocked()
        self.assertEqual(app.status(response["id"])["state"], "waiting_gate_research")
        approved, routed = app.telegram_apply_topic_text(
            "research", "Текст сейчас, сама опубликую", "42", 99, 10
        )
        self.assertEqual(routed, "approve")
        result = app.run_until_blocked()
        self.assertEqual(result["last"]["gate"], "gate_text")
        payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id='finding'"
        ).fetchone()[0])
        self.assertEqual(payload["finding_route"], "direct_text")

    def test_new_live_broadcast_in_text_topic_starts_direct_script_route(self):
        app = self.app(); app.init()
        response, routed = app.telegram_apply_topic_text(
            "text07", "Новый прямой эфир. Тема: почему трудно отдыхать. 45 минут",
            "42", 101, 55, "telegram_voice"
        )
        self.assertEqual(routed, "new_live")
        payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id=?", (response["id"],)
        ).fetchone()[0])
        self.assertEqual(payload["content_kind"], "live_broadcast")
        self.assertEqual(payload["finding_route"], "direct_text")
        self.assertEqual(payload["deliverable"], "live_broadcast_script")

    def test_topic_feedback_uses_latest_material_when_old_waiting_items_exist(self):
        app = self.app(); app.init()
        app.submit("old", "c", {"brief": "old"}, False)
        app.run_until_blocked()
        app.submit("new", "c", {"brief": "new"}, False)
        app.run_until_blocked()
        response, routed = app.telegram_apply_topic_text(
            "plan06", "Покажи по дням человеческим языком", "42", 40, 12
        )
        self.assertEqual(routed, "feedback")
        self.assertEqual(response["id"], "new")
        self.assertEqual(response["revision"], 2)
        self.assertEqual(app.status("old")["state"], "waiting_gate1")

    def test_text_topic_can_rewind_visual_material_to_weekly_texts(self):
        app = self.app(); app.init()
        app.submit("week", "c", {"brief": "Неделя"}, False)
        app.db.execute("UPDATE assets SET state='waiting_gate2' WHERE id='week'")
        response, routed = app.telegram_apply_topic_text(
            "text07", "Перепиши тексты всей недели, план и темы сохрани", "42", 50, 13
        )
        self.assertEqual(routed, "return_to_text")
        self.assertEqual(response["state"], "revising_text")
        self.assertEqual(response["revision"], 2)
        job = app.db.execute(
            "SELECT status FROM jobs WHERE asset_id='week' AND revision=2 AND stage='text07'"
        ).fetchone()
        self.assertEqual(job["status"], "queued")
        payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id='week'"
        ).fetchone()[0])
        self.assertIn("Перепиши тексты всей недели", payload["tata_feedback"][-1]["note"])
        self.assertEqual(payload["amendment_scope"], "whole_week")

    def test_text_topic_can_recover_blocked_week_in_natural_language(self):
        app = self.app(); app.init()
        app.submit("blocked-week", "c", {"brief": "Неделя"}, False)
        app.db.execute(
            "UPDATE assets SET state='internal_plan_format_blocked' WHERE id='blocked-week'"
        )
        response, routed = app.telegram_apply_topic_text(
            "text07",
            "Перепиши полностью все материалы текущей недели. Переработай сами тексты.",
            "42", 51, 14,
        )
        self.assertEqual(routed, "return_to_text")
        self.assertEqual(response["state"], "revising_text")
        payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id='blocked-week'"
        ).fetchone()[0])
        self.assertEqual(payload["amendment_scope"], "whole_week")

    def test_new_human_rewrite_recovers_from_handoff_block(self):
        app = self.app(); app.init()
        app.submit("handoff-week", "c", {
            "brief": "Неделя",
            "internal_handoff_repair": {"attempt": 1, "reason": "old failure"},
        }, False)
        app.db.execute(
            "UPDATE assets SET state='internal_handoff_blocked' WHERE id='handoff-week'"
        )
        response, routed = app.telegram_apply_topic_text(
            "text07", "Перепиши все тексты текущей недели", "42", 52, 15,
        )
        self.assertEqual(routed, "return_to_text")
        self.assertEqual(response["state"], "revising_text")
        payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id='handoff-week'"
        ).fetchone()[0])
        self.assertNotIn("internal_handoff_repair", payload)

    def test_named_text_amendment_preserves_prior_text_artifacts(self):
        app = self.app(); app.init()
        app.submit("targeted", "c", {"brief": "Неделя"}, False)
        folder = self.root / "assets" / "targeted" / "v1"
        folder.mkdir(parents=True, exist_ok=True)
        for stage in ("research", "plan06", "text07", "factcheck08", "text07_final"):
            path = folder / f"{stage}.json"
            path.write_text(stage, encoding="utf-8")
            app.db.execute(
                """INSERT OR REPLACE INTO artifacts
                   (asset_id,revision,stage,path,sha256,status,created_at)
                   VALUES('targeted',1,?,?,?,'current','now')""",
                (stage, str(path), stage),
            )
        app.db.execute("UPDATE assets SET state='waiting_gate2' WHERE id='targeted'")

        app.return_to_text(
            "targeted",
            "Материал про отдых записываю как Reels; карусель не готовить, только обложку",
            auto_approve=True,
        )

        payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id='targeted'"
        ).fetchone()[0])
        self.assertEqual(payload["amendment_scope"], "single_material")
        stages = {row[0] for row in app.db.execute(
            "SELECT stage FROM artifacts WHERE asset_id='targeted' AND revision=2 AND status='current'"
        )}
        self.assertEqual(stages, {"research", "plan06", "text07", "factcheck08", "text07_final"})

    def test_text_approval_emits_separate_reels_recording_packet(self):
        app = self.app(); app.init()
        app.submit("scripts", "c", {"brief": "Неделя"}, False)
        folder = self.root / "assets" / "scripts" / "v1"
        folder.mkdir(parents=True, exist_ok=True)
        artifact = folder / "text07_final.json"
        artifact.write_text("""ФИНАЛЬНЫЙ ПАКЕТ ДЛЯ ТАТЫ
ДЕНЬ 1
ФОРМАТ: Reels
СЦЕНАРИЙ: Первый ролик.
ДЕНЬ 2
ФОРМАТ: карусель
СЛАЙД 1: Не отправлять как сценарий.
ДЕНЬ 3
ФОРМАТ: Reels
СЦЕНАРИЙ: Второй ролик.
""", encoding="utf-8")
        app.db.execute(
            """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
               VALUES('scripts',1,'text07_final',?,'x','current','now')""",
            (str(artifact),),
        )
        app.db.execute("UPDATE jobs SET status='stale' WHERE asset_id='scripts'")
        app.enqueue("scripts", 1, "gate_text")
        app.db.execute("UPDATE jobs SET status='waiting' WHERE asset_id='scripts' AND stage='gate_text'")

        app.decide("scripts", "gate_text", "approved", "human", "утверждаю")

        event = app.db.execute(
            "SELECT payload_json FROM events WHERE asset_id='scripts' AND type='reels.recording_packet'"
        ).fetchone()
        scripts = json.loads(event[0])["scripts"]
        self.assertEqual(len(scripts), 2)
        self.assertIn("Первый ролик", scripts[0])
        self.assertIn("Второй ролик", scripts[1])

    def test_ready_reels_uploaded_as_document_is_recovered(self):
        app = self.app(); app.init()
        video = self.root / "ready-reels.mp4"
        video.write_bytes(b"video")
        app.db.execute(
            """INSERT INTO telegram_media
               (update_id,message_id,media_group_id,kind,telegram_file_id,local_path,caption,created_at)
               VALUES(101,1,'','document','file',?,'Сегодняшний ролик','now')""",
            (str(video),),
        )
        with patch.object(
            app, "analyze_reels_video",
            return_value=("ВЕРДИКТ: смысл сохранён", {"id": "asset", "revision": 1}),
        ) as analyze:
            self.assertEqual(app.resume_unanalyzed_reels_videos(), 1)
        self.assertEqual(analyze.call_args.args[0], video)
        event = app.db.execute(
            "SELECT payload_json FROM events WHERE type='reels.video_analyzed'"
        ).fetchone()
        self.assertEqual(json.loads(event[0])["telegram_update_id"], 101)

    def test_reels_caption_classifier_excludes_visual_references(self):
        app = self.app(); app.init()
        self.assertTrue(app.is_ready_reels_caption("Сегодняшний ролик"))
        self.assertTrue(app.is_ready_reels_caption("Готовый Reels на сегодня"))
        self.assertFalse(app.is_ready_reels_caption("Шаблон обложки для Reels"))
        self.assertFalse(app.is_ready_reels_caption("Пример ролика"))

    def test_reels_script_is_selected_only_unambiguously(self):
        scripts = ["ДЕНЬ 4\nСценарий A", "ДЕНЬ 7\nСценарий B"]
        self.assertIsNone(orchestrator.Orchestrator.select_reels_script(
            scripts, "Сегодняшний ролик"
        ))
        self.assertEqual(
            orchestrator.Orchestrator.select_reels_script(scripts, "Reels, день 7"),
            scripts[1],
        )
        self.assertEqual(
            orchestrator.Orchestrator.select_reels_script([scripts[0]], "Готовый Reels"),
            scripts[0],
        )

    def test_analyzed_ready_reels_queues_one_cover_only_job(self):
        app = self.app(); app.init()
        video = self.root / "ready.mp4"
        video.write_bytes(b"video")
        app.db.execute(
            """INSERT INTO telegram_media
               (update_id,message_id,media_group_id,kind,telegram_file_id,local_path,caption,created_at)
               VALUES(121,1,'','video','file',?,'Сегодняшний ролик','now')""",
            (str(video),),
        )
        app.event(None, None, "reels.video_analyzed", {"telegram_update_id": 121})
        self.assertEqual(app.queue_ready_reels_cover("Время есть"), 1)
        self.assertEqual(app.queue_ready_reels_cover("Время есть"), 0)
        row = app.db.execute(
            "SELECT input_json,state FROM assets WHERE id='ready-reels-121'"
        ).fetchone()
        payload = json.loads(row["input_json"])
        self.assertEqual(payload["deliverable"], "reels_cover_only")
        self.assertEqual(payload["cover_title"], "Время есть")
        job = app.db.execute(
            "SELECT stage,status FROM jobs WHERE asset_id='ready-reels-121'"
        ).fetchone()
        self.assertEqual((job["stage"], job["status"]), ("visual09", "queued"))

    def test_text_approval_with_amendment_is_applied_before_visuals(self):
        app = self.app(); app.init()
        app.submit("conditional", "c1", {"topic": "fixture"}, False)
        app.run_until_blocked()
        app.decide("conditional", "gate1", "approved", "human", "утверждаю")
        app.run_until_blocked()
        response, routed = app.telegram_apply_topic_text(
            "text07", "Правка: карусель не готовить, только обложку. План утверждаю",
            "42", 999, 999,
        )
        self.assertEqual(routed, "conditional_approve")
        self.assertEqual(response["state"], "revising_text")
        payload = json.loads(app.db.execute(
            "SELECT input_json FROM assets WHERE id='conditional'"
        ).fetchone()["input_json"])
        self.assertIn("только обложку", payload["conditional_text_approval"]["note"])
        app.run_until_blocked()
        self.assertEqual(app.status("conditional")["state"], "waiting_gate2")

    def test_workflow_runs_before_telegram_delivery_backlog(self):
        app = self.app(); app.init()
        calls = []

        def stop_after_delivery(limit=20):
            calls.append(("delivery", limit))
            raise KeyboardInterrupt

        app.ensure_telegram_topic = lambda *args: None
        app.telegram_poll_once = lambda: calls.append(("poll", None))
        app.run_until_blocked = lambda: calls.append(("workflow", None))
        app.retry_telegram_deliveries = stop_after_delivery
        with self.assertRaises(KeyboardInterrupt):
            app.serve(interval=0)

        self.assertEqual(calls, [
            ("workflow", None), ("poll", None), ("delivery", 1),
        ])

    def test_telegram_polling_backs_off_without_stopping_workflow(self):
        app = self.app(); app.init()
        calls = []

        def failed_poll():
            calls.append("poll")
            raise ValueError("temporary outage")

        def workflow():
            calls.append("workflow")
            if calls.count("workflow") == 3:
                raise KeyboardInterrupt

        app.ensure_telegram_topic = lambda *args: None
        app.telegram_poll_once = failed_poll
        app.run_until_blocked = workflow
        app.retry_telegram_deliveries = lambda limit=20: calls.append("delivery")
        with self.assertRaises(KeyboardInterrupt):
            app.serve(interval=0)

        self.assertEqual(calls.count("workflow"), 3)
        self.assertEqual(calls.count("poll"), 1)
        self.assertNotIn("delivery", calls)


if __name__ == "__main__": unittest.main()
