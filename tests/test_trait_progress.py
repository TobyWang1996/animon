"""Automatic trait scheduling survives restarts and isolates relationships."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from animon import Animon
from core import Config, Store
from input_layer import CLIInput
from trait_layer import TraitLayer


class TraitProgressTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "test.db"
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        llm = patch("animon.LLM")
        llm.start().return_value.chat.return_value = "合成回复。"
        self.addCleanup(llm.stop)
        self.extract_result = (0, 0)
        self.consolidate_result = (0, 0)
        self.extractions = []
        self.consolidations = []
        for name, side_effect in (("extract_and_update", self.extract),
                                  ("consolidate", self.consolidate)):
            mock = patch.object(TraitLayer, name, autospec=True, side_effect=side_effect)
            mock.start()
            self.addCleanup(mock.stop)

    def extract(self, layer, user, character):
        self.extractions.append((user, character))
        if isinstance(self.extract_result, Exception):
            raise self.extract_result
        return self.extract_result

    def consolidate(self, layer, user, character):
        self.consolidations.append((user, character))
        if isinstance(self.consolidate_result, Exception):
            raise self.consolidate_result
        return self.consolidate_result

    def app(self, user="demo_a", character="mianmian"):
        app = Animon(character, user, CLIInput(),
                     Config(db_path=self.db, extract_memory=False))
        self.addCleanup(app.store.conn.close)
        return app

    @staticmethod
    def chat(app, turns):
        for _ in range(turns):
            app.run_turn("你好")

    def test_nine_turns_restart_one_turn_extracts(self):
        app = self.app()
        self.chat(app, 9)
        app.store.conn.close()
        app = self.app()
        self.chat(app, 1)
        self.assertEqual(self.extractions, [("demo_a", "mianmian")])

    def test_multiple_short_sessions_still_extract(self):
        for turns in (4, 3, 3):
            app = self.app()
            self.chat(app, turns)
            app.store.conn.close()
        self.assertEqual(self.extractions, [("demo_a", "mianmian")])

    def test_character_switch_does_not_share_progress(self):
        app = self.app()
        self.chat(app, 9)
        app._handle_cmd("/switch pengpeng")
        self.chat(app, 1)
        self.assertEqual(self.extractions, [])
        app._handle_cmd("/switch mianmian")
        self.chat(app, 1)
        self.assertEqual(self.extractions, [("demo_a", "mianmian")])
        app._handle_cmd("/switch pengpeng")
        self.chat(app, 9)
        self.assertEqual(self.extractions,
                         [("demo_a", "mianmian"), ("demo_a", "pengpeng")])

    def test_users_do_not_share_progress(self):
        first, second = self.app(), self.app(user="demo_b")
        self.chat(first, 9)
        self.chat(second, 1)
        self.assertEqual(self.extractions, [])
        self.chat(first, 1)
        self.assertEqual(self.extractions, [("demo_a", "mianmian")])
        self.chat(second, 9)
        self.assertEqual(self.extractions,
                         [("demo_a", "mianmian"), ("demo_b", "mianmian")])

    def test_restart_does_not_repeat_completed_extraction(self):
        app = self.app()
        self.chat(app, 10)
        app.store.conn.close()
        app = self.app()
        self.chat(app, 9)
        self.assertEqual(len(self.extractions), 1)
        self.chat(app, 1)
        self.assertEqual(len(self.extractions), 2)
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (20, 2))

    def test_none_result_does_not_advance_progress_and_retries(self):
        app = self.app()
        self.extract_result = None
        self.chat(app, 10)
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (0, 0))
        app.store.conn.close()
        self.extract_result = (0, 0)
        app = self.app()
        self.chat(app, 1)
        self.assertEqual(len(self.extractions), 2)
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (11, 1))

    def test_exception_does_not_advance_progress_and_retries(self):
        app = self.app()
        self.extract_result = RuntimeError("synthetic failure")
        self.chat(app, 10)
        self.extract_result = (0, 0)
        self.chat(app, 1)
        self.assertEqual(len(self.extractions), 2)
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (11, 1))

    def test_probe_does_not_advance_automatic_progress(self):
        app = self.app()
        self.chat(app, 9)
        app.run_turn("你好", persist=False)
        self.assertEqual(self.extractions, [])
        self.assertEqual(app.store.count_user_turns("demo_a", "mianmian"), 9)
        self.chat(app, 1)
        self.assertEqual(len(self.extractions), 1)

    def test_consolidation_progress_survives_restart_and_character_switch(self):
        app = self.app()
        app.TRAIT_EXTRACT_EVERY_N = 2
        app.TRAIT_CONSOLIDATE_EVERY_N_EXTRACTIONS = 2
        self.chat(app, 2)
        app._handle_cmd("/switch pengpeng")
        self.chat(app, 2)
        self.assertEqual(self.consolidations, [])
        app.store.conn.close()
        app = self.app()
        app.TRAIT_EXTRACT_EVERY_N = 2
        app.TRAIT_CONSOLIDATE_EVERY_N_EXTRACTIONS = 2
        self.chat(app, 2)
        self.assertEqual(self.consolidations, [("demo_a", "mianmian")])
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (4, 0))
        self.assertEqual(app.store.load_trait_progress("demo_a", "pengpeng"), (2, 1))

    def test_consolidation_exception_keeps_pending_count(self):
        app = self.app()
        app.TRAIT_EXTRACT_EVERY_N = 2
        app.TRAIT_CONSOLIDATE_EVERY_N_EXTRACTIONS = 2
        self.consolidate_result = RuntimeError("synthetic failure")
        self.chat(app, 4)
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (4, 2))
        self.consolidate_result = (0, 0)
        self.chat(app, 2)
        self.assertEqual(len(self.consolidations), 2)
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (6, 0))

    def test_reset_removes_only_current_relationship_progress(self):
        app = self.app()
        self.chat(app, 10)
        app._handle_cmd("/switch pengpeng")
        self.chat(app, 10)
        other = self.app(user="demo_b")
        self.chat(other, 10)
        app._handle_cmd("/switch mianmian")
        with patch("builtins.input", return_value="yes"):
            app._handle_reset()
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (0, 0))
        self.assertEqual(app.store.load_trait_progress("demo_a", "pengpeng"), (10, 1))
        self.assertEqual(app.store.load_trait_progress("demo_b", "mianmian"), (10, 1))
        before = len(self.extractions)
        self.chat(app, 9)
        self.assertEqual(len(self.extractions), before)
        self.chat(app, 1)
        self.assertEqual(len(self.extractions), before + 1)

    def test_existing_database_without_progress_table_is_upgraded(self):
        store = Store(self.db)
        for _ in range(9):
            store.save_turn("demo_a", "mianmian", "user", "合成历史")
            store.save_turn("demo_a", "mianmian", "assistant", "合成回复")
        store.upsert_trait("demo_a", "mianmian", "existing_trait", "合成倾向", 60)
        store.conn.execute("DROP TABLE IF EXISTS trait_progress")
        store.conn.commit()
        store.conn.close()
        app = self.app()
        self.chat(app, 1)
        self.assertEqual(self.extractions, [("demo_a", "mianmian")])
        self.assertEqual(app.store.list_traits("demo_a", "mianmian")[0]["trait_key"],
                         "existing_trait")

    def test_deferred_callbacks_do_not_repeat_same_extraction(self):
        app = self.app()
        callbacks = []
        for _ in range(11):
            app.run_turn("你好", on_defer=callbacks.append)
        self.assertEqual(self.extractions, [])
        for callback in callbacks:
            callback()
        self.assertEqual(self.extractions, [("demo_a", "mianmian")])
        self.assertEqual(app.store.load_trait_progress("demo_a", "mianmian"), (11, 1))

    def test_deferred_extraction_uses_original_character(self):
        app = self.app()
        self.chat(app, 9)
        callbacks = []
        app.run_turn("你好", on_defer=callbacks.append)
        app._handle_cmd("/switch pengpeng")
        callbacks[0]()
        self.assertEqual(self.extractions, [("demo_a", "mianmian")])


if __name__ == "__main__":
    unittest.main()
