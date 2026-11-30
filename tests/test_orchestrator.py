"""End-to-end tests for the durable automatic coordinator (stdlib only)."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from coordinator.orchestrator import Orchestrator

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "coordinator" / "orchestrator.py"


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, *args, ok=True):
        run = subprocess.run([sys.executable, str(CLI), "--root", str(self.root), *args],
                             text=True, capture_output=True)
        if ok:
            self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        return json.loads(run.stdout.strip().splitlines()[-1])

    def test_gated_flow_conditional_factcheck_and_idempotency(self):
        self.call("init")
        self.call("submit", "a1", '{"topic":"fixture"}', "--cycle", "c1",
                  "--factcheck", "--idempotency-key", "once")
        duplicate = self.call("submit", "ignored", "duplicate", "--idempotency-key", "once")
        self.assertEqual(duplicate["id"], "a1")
        blocked = self.call("run-until-blocked")
        self.assertEqual(blocked["last"]["gate"], "gate1")
        self.call("approve", "a1", "gate1", "--actor", "human")
        self.assertEqual(self.call("run-until-blocked")["last"]["gate"], "gate_text")
        stages = {x["stage"] for x in self.call("status", "a1")["artifacts"]}
        self.assertIn("factcheck08", stages)
        self.call("approve", "a1", "gate_text", "--actor", "human")
        self.assertEqual(self.call("run-until-blocked")["last"]["gate"], "gate2")
        self.call("approve", "a1", "gate2", "--actor", "human")
        self.assertEqual(self.call("run-until-blocked")["last"]["gate"], "release")
        self.assertEqual(self.call("status", "a1")["state"], "waiting_release")
        self.call("approve", "a1", "release", "--actor", "human")
        self.assertEqual(self.call("status", "a1")["state"], "release_authorized")

        self.call("submit", "a2", "no science")
        self.call("run-until-blocked")
        self.call("approve", "a2", "gate1", "--actor", "human")
        self.call("run-until-blocked")
        self.assertNotIn("factcheck08", {x["stage"] for x in self.call("status", "a2")["artifacts"]})

    def test_revision_marks_old_artifacts_stale(self):
        self.call("submit", "rev", "first")
        self.call("run-until-blocked")
        revised = self.call("revise", "rev", "second")
        self.assertEqual(revised["revision"], 2)
        self.assertTrue(all(a["status"] == "stale" for a in revised["artifacts"]))

    def test_retry_and_dead_letter(self):
        script = self.root / "fail.py"
        script.write_text("import sys; sys.exit(7)\n")
        config = self.root / "config.json"
        config.write_text(json.dumps({"max_attempts": 2, "commands": {"research": [sys.executable, str(script)]}}))
        self.call("submit", "bad", "fixture")
        self.assertEqual(self.call("run-once")["status"], "retry")
        db = sqlite3.connect(self.root / "orchestrator.sqlite3")
        db.execute("UPDATE jobs SET available_at='2000-01-01T00:00:00+00:00'")
        db.commit()
        self.assertEqual(self.call("run-once")["status"], "dead")
        self.assertEqual(self.call("status", "bad")["state"], "dead_letter")

    def test_blocked_writer_gets_one_automatic_plan_handoff_repair(self):
        script = self.root / "blocked.py"
        script.write_text(
            "import json\nprint(json.dumps({'content':'STATUS: BLOCKED\\nHANDOFF REJECTED'}))\n"
        )
        config = self.root / "config.json"
        config.write_text(json.dumps({"commands": {"text07": [sys.executable, str(script)]}}))
        self.call("submit", "repair", "fixture")
        self.call("run-until-blocked")
        self.call("approve", "repair", "gate1", "--actor", "human")
        result = self.call("run-until-blocked")
        status = self.call("status", "repair")
        self.assertEqual(result["last"]["status"], "blocked")
        self.assertEqual(status["state"], "internal_handoff_blocked")
        self.assertEqual(status["revision"], 2)

    def test_visual_report_without_media_files_cannot_reach_gate2(self):
        script = self.root / "visual_report.py"
        script.write_text(
            "import json\nprint(json.dumps({'content':'CAROUSEL PRODUCTION: COMPLETE'}))\n"
        )
        config = self.root / "config.json"
        config.write_text(json.dumps({"commands": {"visual09": [sys.executable, str(script)]}}))
        self.call("submit", "no-media", "fixture")
        self.call("run-until-blocked")
        self.call("approve", "no-media", "gate1", "--actor", "human")
        self.call("run-until-blocked")
        self.call("approve", "no-media", "gate_text", "--actor", "human")
        result = self.call("run-until-blocked")
        self.assertEqual(result["last"]["status"], "blocked")
        self.assertEqual(self.call("status", "no-media")["state"], "visual_files_missing")
        app = Orchestrator(self.root, config)
        app.init()
        self.assertEqual(app.resume_blocked_visuals(), 1)
        resumed = app.status("no-media")
        self.assertEqual(resumed["state"], "repairing_visual")
        self.assertEqual(resumed["revision"], 3)
        self.assertEqual(app.resume_blocked_visuals(), 0)

    def test_startup_recovers_expired_and_missing_work(self):
        app = Orchestrator(self.root)
        app.init()
        app.submit("recover", "c1", {"topic": "fixture"}, False)
        app.db.execute(
            """UPDATE assets SET state='revising_text',revision=2 WHERE id='recover'"""
        )
        self.assertEqual(app.recover_interrupted_jobs(), 1)
        job = app.db.execute(
            "SELECT * FROM jobs WHERE asset_id='recover' AND revision=2 AND stage='text07'"
        ).fetchone()
        self.assertEqual(job["status"], "queued")

        app.db.execute(
            """UPDATE jobs SET status='running',attempts=max_attempts,
               lease_until='2000-01-01T00:00:00+00:00' WHERE id=?""",
            (job["id"],),
        )
        self.assertEqual(app.recover_interrupted_jobs(), 1)
        job = app.db.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(job["status"], "queued")
        self.assertLess(job["attempts"], job["max_attempts"])

    def test_startup_returns_short_blocked_carousel_to_writer(self):
        app = Orchestrator(self.root)
        app.init()
        app.submit("short", "c1", {"topic": "fixture", "visual_autoresume_version": 13}, False)
        app.db.execute("UPDATE assets SET state='visual_files_missing' WHERE id='short'")
        app.event("short", 1, "visual.blocked", {
            "reason": "carousel day-5 must contain 7-10 meaningful slides; got 5"
        })
        self.assertEqual(app.resume_blocked_visuals(), 1)
        status = app.status("short")
        self.assertEqual(status["state"], "revising_text")
        self.assertEqual(status["revision"], 2)
        job = app.db.execute(
            "SELECT status FROM jobs WHERE asset_id='short' AND revision=2 AND stage='text07'"
        ).fetchone()
        self.assertEqual(job["status"], "queued")

    def test_telegram_delivery_failure_does_not_stop_workflow(self):
        app = Orchestrator(self.root)
        app.init()
        app.telegram_deliver = lambda *_: (_ for _ in ()).throw(OSError("temporary outage"))
        with patch.dict("os.environ", {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_CONTROL_CHAT_ID": "1",
        }):
            app.submit("network-safe", "c1", {"topic": "fixture"}, False)
        job = app.db.execute(
            "SELECT status FROM jobs WHERE asset_id='network-safe' AND stage='research'"
        ).fetchone()
        self.assertEqual(job["status"], "queued")

    def test_orphaned_completed_stage_gets_its_next_job(self):
        app = Orchestrator(self.root)
        app.init()
        app.submit("orphan", "c1", {"topic": "fixture"}, False)
        app.db.execute("UPDATE jobs SET status='stale' WHERE asset_id='orphan'")
        app.db.execute("UPDATE assets SET state='plan06_done' WHERE id='orphan'")
        self.assertEqual(app.reconcile_orphaned_workflows(), 1)
        job = app.db.execute(
            "SELECT status FROM jobs WHERE asset_id='orphan' AND stage='gate1'"
        ).fetchone()
        self.assertEqual(job["status"], "queued")

    def test_dead_letter_is_recovered_once(self):
        app = Orchestrator(self.root)
        app.init()
        app.submit("dead", "c1", {"topic": "fixture"}, False)
        app.db.execute(
            "UPDATE jobs SET status='dead',attempts=max_attempts WHERE asset_id='dead'"
        )
        app.db.execute("UPDATE assets SET state='dead_letter' WHERE id='dead'")
        self.assertEqual(app.reconcile_orphaned_workflows(), 1)
        job = app.db.execute("SELECT status,attempts FROM jobs WHERE asset_id='dead'").fetchone()
        self.assertEqual((job["status"], job["attempts"]), ("queued", 0))

    def test_technical_plan_is_repaired_before_tata_sees_it(self):
        app = Orchestrator(self.root)
        app.init()
        app.submit("bad-plan", "c1", {"topic": "fixture"}, False)
        folder = self.root / "assets" / "bad-plan" / "v1"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "plan06.json"
        path.write_text("READINESS TABLE\nслужебный план")
        app.db.execute(
            """INSERT INTO artifacts(asset_id,revision,stage,path,sha256,status,created_at)
               VALUES('bad-plan',1,'plan06',?,'digest','current','now')""",
            (str(path),),
        )
        app.db.execute("UPDATE jobs SET status='stale' WHERE asset_id='bad-plan'")
        app.enqueue("bad-plan", 1, "gate1")
        app.db.execute("UPDATE jobs SET status='waiting' WHERE asset_id='bad-plan' AND stage='gate1'")
        app.db.execute("UPDATE assets SET state='waiting_gate1' WHERE id='bad-plan'")
        self.assertEqual(app.resume_technical_plans(), 1)
        status = app.status("bad-plan")
        self.assertEqual(status["state"], "repairing_plan_format")
        self.assertEqual(status["revision"], 2)

    def test_gemini_402_pauses_without_dead_letter(self):
        script = self.root / "billing.py"
        script.write_text(
            "import sys\nsys.stderr.write('Gemini returned HTTP 402: prepayment credits are depleted')\nsys.exit(1)\n"
        )
        config = self.root / "config.json"
        config.write_text(json.dumps({"max_attempts": 1, "commands": {
            "research": [sys.executable, str(script)]
        }}))
        app = Orchestrator(self.root, config)
        app.init()
        app.submit("billing", "c1", {"topic": "fixture"}, False)
        result = app.run_once()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(app.status("billing")["state"], "waiting_funds")
        job = app.db.execute("SELECT status,attempts FROM jobs WHERE asset_id='billing'").fetchone()
        self.assertEqual((job["status"], job["attempts"]), ("queued", 0))

    def test_ai_usage_journal_groups_by_stage(self):
        app = Orchestrator(self.root)
        app.init()
        app.record_ai_usage("a", 1, "plan06", "model-x", {
            "promptTokenCount": 100, "candidatesTokenCount": 25,
            "totalTokenCount": 125, "webSearchQueryCount": 2,
        })
        rows = app.ai_usage_summary()
        self.assertEqual(rows[0]["calls"], 1)
        self.assertEqual(rows[0]["total_tokens"], 125)
        self.assertIn("plan06", app.ai_usage_report())

    def test_only_latest_weekly_plan_waits_for_approval(self):
        app = Orchestrator(self.root)
        app.init()
        for asset, stamp in (("old-plan", "2026-01-01T00:00:00+00:00"),
                             ("new-plan", "2026-01-02T00:00:00+00:00")):
            app.submit(asset, "c1", {"topic": "fixture"}, False)
            app.enqueue(asset, 1, "gate1")
            app.db.execute(
                "UPDATE jobs SET status='waiting' WHERE asset_id=? AND stage='gate1'", (asset,)
            )
            app.db.execute(
                "UPDATE assets SET state='waiting_gate1',updated_at=? WHERE id=?", (stamp, asset)
            )
        self.assertEqual(app.deduplicate_waiting_weekly_plans(), 1)
        self.assertEqual(app.status("new-plan")["state"], "waiting_gate1")
        self.assertEqual(app.status("old-plan")["state"], "superseded_weekly_plan")

    def test_conditional_approval_recovers_internal_handoff_block(self):
        app = Orchestrator(self.root)
        app.init()
        app.submit("blocked-amendment", "c1", {"topic": "fixture"}, False)
        app.db.execute(
            """INSERT INTO decisions(asset_id,revision,gate,decision,actor,note,created_at)
               VALUES('blocked-amendment',1,'gate_text','approved','human',
               'Правка: карусель не готовить, только обложку. Утверждаю','now')"""
        )
        app.db.execute(
            "UPDATE assets SET state='internal_handoff_blocked' WHERE id='blocked-amendment'"
        )
        self.assertEqual(app.resume_conditional_text_approvals(), 1)
        status = app.status("blocked-amendment")
        self.assertEqual(status["state"], "revising_text")
        self.assertEqual(status["revision"], 2)


if __name__ == "__main__":
    unittest.main()
