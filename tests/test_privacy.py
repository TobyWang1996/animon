"""Privacy regressions using temporary SQLite files and a mocked LLM."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from animon import Animon
from core import Config, Store
from input_layer import CLIInput
from sync_layer import JSONLSyncBackend


class RelationshipResetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "test.db"
        self.backend = JSONLSyncBackend(Path(self.temp.name) / "events.jsonl")
        self.addCleanup(self.backend.close)
        self.store = Store(self.db, sync_backend=self.backend)
        self.addCleanup(self.store.conn.close)
        self.pairs = [("demo_a", "mianmian"), ("demo_a", "pengpeng"), ("demo_b", "mianmian")]
        for user in ("demo_a", "demo_b"):
            self.store.upsert_user(user, "Demo", "other", 25, ["reading"])
        for user, character in self.pairs:
            turn_id = self.store.save_turn(user, character, "user", "fictional message")
            self.store.save_fact(user, character, "fictional fact", 1, turn_id)
            self.store.save_mood(user, character, "calm")
            self.store.save_state(user, character, {"intimacy": 30})
            self.store.record_task_start(user, character, "demo_task", "Demo task", "daily")
            self.store.upsert_trait(user, character, "demo_trait", "fictional trait")
            self.store.save_reflection(user, character, 10, "fictional reflection", {}, 1, 1, 10)
            self.store.save_trait_progress(user, character, 1, 1)
            self.store.save_safety_event({
                "event_id": user + character, "user_id": user, "character": character,
                "level": "S1", "category": "extreme_emotion", "rule_id": "demo_rule",
                "notify": "digest", "turn_id": turn_id, "reply_source": "template",
                "created_at": self.store.now(),
            })

    def make_app(self):
        with patch("animon.LLM"), contextlib.redirect_stdout(io.StringIO()):
            app = Animon("mianmian", "demo_a", CLIInput(), Config(db_path=self.db))
        self.addCleanup(app.store.conn.close)
        return app

    def test_reset_clears_all_relationship_tables_including_reflections(self):
        self.store.wipe_relationship("demo_a", "mianmian")
        for table in ("turns", "facts", "moods", "states", "task_progress", "traits",
                      "relationship_reflections", "turn_counters", "trait_progress"):
            count = self.store.conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE user_id=? AND character=?",
                ("demo_a", "mianmian"),
            ).fetchone()[0]
            self.assertEqual(count, 0, table)

    def test_config_repr_does_not_reveal_key(self):
        sentinel = "private-" + "test-value"
        self.assertNotIn(sentinel, repr(Config(api_key=sentinel)))

    def test_reset_preserves_other_relationships_profiles_and_safety_events(self):
        self.store.wipe_relationship("demo_a", "mianmian")
        for user, character in self.pairs[1:]:
            self.assertEqual(len(self.store.list_reflections(user, character)), 1)
            self.assertEqual(len(self.store.recent_turns(user, character, 10)), 1)
            self.assertEqual(self.store.count_user_turns(user, character), 1)
        self.assertIsNotNone(self.store.load_user("demo_a"))
        self.assertEqual(len(self.store.list_safety_events("demo_a")), 2)

    def test_reset_preview_and_wipe_event_include_reflections(self):
        self.assertEqual(self.store.relationship_stats("demo_a", "mianmian").get("reflections"), 1)
        self.store.wipe_relationship("demo_a", "mianmian")
        import json
        self.backend.flush()
        last = json.loads(self.backend.outbox_path.read_text().splitlines()[-1])
        self.assertEqual(last["table"], "_wipe")
        self.assertEqual(last["row"]["deleted_counts"]["relationship_reflections"], 1)

    def test_cancel_does_not_delete_relationship(self):
        app = self.make_app()
        with patch("builtins.input", return_value="no"), contextlib.redirect_stdout(io.StringIO()):
            app._handle_reset()
        self.assertEqual(len(self.store.list_reflections("demo_a", "mianmian")), 1)

    def test_confirm_resets_session_counters_and_removes_reflections(self):
        app = self.make_app()
        app._turns_this_session = 12
        app.store.save_trait_progress("demo_a", "mianmian", 10, 3)
        with patch("builtins.input", return_value="yes"), contextlib.redirect_stdout(io.StringIO()):
            app._handle_reset()
        self.assertEqual(app._turns_this_session, 0)
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (0, 0))
        self.assertEqual(app.store.list_reflections("demo_a", "mianmian"), [])


if __name__ == "__main__":
    unittest.main()
