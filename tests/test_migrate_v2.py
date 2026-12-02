import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from coordinator.migrate_v2 import build_plan


class MigrationPlanTest(unittest.TestCase):
    def test_legacy_is_read_only_and_only_review_candidates_are_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            db = sqlite3.connect(path)
            db.execute("""CREATE TABLE assets(id TEXT,cycle_id TEXT,revision INTEGER,state TEXT,
                       input_json TEXT,created_at TEXT,updated_at TEXT)""")
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",
                       ("current", "c", 4, "waiting_gate_text", json.dumps({"brief": "x"}), "a", "b"))
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?)",
                       ("broken", "c", 15, "internal_handoff_blocked", "{}", "a", "c"))
            db.commit(); db.close()
            before = path.read_bytes()
            plan = build_plan(path)
            self.assertEqual([x["id"] for x in plan["candidates"]], ["current"])
            self.assertEqual([x["id"] for x in plan["excluded"]], ["broken"])
            self.assertFalse(plan["automatic_import_performed"])
            self.assertEqual(path.read_bytes(), before)
