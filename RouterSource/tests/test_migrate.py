import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from migrate import migrate
from storage import Store


class MigrationTest(unittest.TestCase):
    def test_existing_catalog_gets_new_agents_once(self):
        from desktop import provision
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp))
            with store.db() as db:
                db.execute("CREATE TABLE desktop_meta(name TEXT PRIMARY KEY,value TEXT)")
                db.execute("INSERT INTO desktop_meta VALUES('seeded','1')")
            ring=Mock()
            ring.get_password.return_value=None
            provision(store,ring)
            with store.db() as db:
                self.assertEqual([tuple(r) for r in db.execute("SELECT id,name,provider FROM connections ORDER BY id")],
                                 [("builtin-agy","Mac-Antigravity","agy"), ("builtin-mac-claude","Mac-Claude","mac-claude"), ("builtin-mac-codex","Mac-CodeX","mac-codex")])
                db.execute("DELETE FROM connections")
            provision(store,ring)
            with store.db() as db:
                self.assertFalse(db.execute("SELECT id FROM connections").fetchall())

    def test_ignores_legacy_ssh_profiles_and_rolls_back_builtins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "router"
            profiles = Path(tmp) / "legacy"
            profiles.mkdir()
            cid = "a" * 16
            (profiles / (cid + ".json")).write_text(
                json.dumps({"id": cid, "name": "lab"})
            )
            (profiles / (cid + ".key")).write_bytes(b"fixture")
            self.assertEqual(len(migrate(root, profiles, "dry-run")["create"]), 7)
            self.assertFalse(root.exists())
            result = migrate(root, profiles, "apply")
            self.assertTrue(
                (Path(result["backup"]) / "profiles" / (cid + ".key")).is_file()
            )
            self.assertEqual(migrate(root, profiles, "apply")["create"], [])
            with Store(root).db() as db:
                self.assertFalse(db.execute("SELECT id FROM connections WHERE provider='ssh-codex'").fetchall())
            reverted = migrate(root, profiles, "rollback")
            self.assertEqual(reverted["modified"], [])
            self.assertEqual(len(reverted["removed"]), 7)
            self.assertEqual((profiles / (cid + ".key")).read_bytes(), b"fixture")
