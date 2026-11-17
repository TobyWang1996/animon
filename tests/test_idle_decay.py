"""Idle decay regressions with temporary SQLite files and an offline LLM."""

import contextlib
import io
import tempfile
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from animon import Animon
from core import Config, Store
from input_layer import CLIInput
from state_layer import CHARACTER_BASELINES


class FrozenDateTime(datetime):
    current = datetime(2026, 1, 1, 12)

    @classmethod
    def utcnow(cls):
        return cls.current


class IdleDecayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "test.db"
        FrozenDateTime.current = datetime(2026, 1, 1, 12)
        for module in ("core", "state_layer"):
            clock = patch(module + ".datetime", FrozenDateTime)
            clock.start()
            self.addCleanup(clock.stop)
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        self.store = Store(self.db)
        self.addCleanup(self.store.conn.close)
        for user, character in (("demo_a", "mianmian"), ("demo_a", "pengpeng"),
                                ("demo_b", "mianmian")):
            self.store.save_state(user, character, asdict(CHARACTER_BASELINES[character]))
            self.store.upsert_trait(user, character, "pacing_match", "synthetic tendency", 80)

    def make_app(self, user="demo_a", character="mianmian"):
        with patch("animon.LLM") as llm:
            llm.return_value.chat.return_value = "synthetic reply"
            llm.return_value.chat_stream.return_value = iter(["synthetic reply"])
            app = Animon(character, user, CLIInput(),
                         Config(db_path=self.db, extract_memory=False))
        self.addCleanup(app.store.conn.close)
        return app

    def confidence(self, user="demo_a", character="mianmian"):
        return self.store.list_traits(user, character)[0]["confidence"]

    def test_normal_resume_decays_before_building_prompt(self):
        app = self.make_app()
        FrozenDateTime.current += timedelta(days=7)
        app.run_turn("你好")
        self.assertEqual(self.confidence(), 73)
        messages = app.llm.chat.call_args.args[0]
        self.assertTrue(any("synthetic tendency (conf 73)" in m["content"] for m in messages))
        self.assertLessEqual(app.state_layer.read("demo_a", "mianmian").intimacy, 24)

    def test_stream_resume_decays_before_building_prompt(self):
        app = self.make_app()
        FrozenDateTime.current += timedelta(days=7)
        self.assertEqual("".join(app.run_turn_stream("你好")), "synthetic reply")
        self.assertEqual(self.confidence(), 73)
        messages = app.llm.chat_stream.call_args.args[0]
        self.assertTrue(any("synthetic tendency (conf 73)" in m["content"] for m in messages))

    def test_first_chat_after_switch_decays_only_current_relationship(self):
        app = self.make_app()
        FrozenDateTime.current += timedelta(days=7)
        self.assertTrue(app._handle_cmd("/switch pengpeng"))
        app.run_turn("你好")
        self.assertEqual(self.confidence(character="pengpeng"), 73)
        self.assertEqual(self.confidence(), 80)
        self.assertEqual(self.confidence(user="demo_b"), 80)

    def test_same_day_chat_and_restart_do_not_repeat_decay(self):
        app = self.make_app()
        FrozenDateTime.current += timedelta(days=7)
        app.run_turn("你好")
        app.run_turn("你好")
        self.assertEqual(self.confidence(), 73)
        self.make_app().run_turn("你好")
        self.assertEqual(self.confidence(), 73)

    def test_startup_decay_is_preserved(self):
        FrozenDateTime.current += timedelta(days=7)
        app = self.make_app()
        self.assertEqual(self.confidence(), 73)
        app.run_turn("你好")
        self.assertEqual(self.confidence(), 73)

    def test_less_than_one_day_does_not_decay(self):
        app = self.make_app()
        FrozenDateTime.current += timedelta(hours=23)
        app.run_turn("你好")
        self.assertEqual(self.confidence(), 80)

    def test_long_idle_preserves_cap_and_removes_weak_traits(self):
        app = self.make_app()
        self.store.upsert_trait("demo_a", "mianmian", "weak_trait", "weak tendency", 35)
        FrozenDateTime.current += timedelta(days=60)
        app.run_turn("你好")
        traits = self.store.list_traits("demo_a", "mianmian")
        self.assertEqual([(t["trait_key"], t["confidence"]) for t in traits],
                         [("pacing_match", 50)])

    def test_decayed_trait_below_threshold_is_not_injected(self):
        app = self.make_app()
        self.store.update_trait_full("demo_a", "mianmian", "pacing_match",
                                     "synthetic tendency", 55, 1)
        FrozenDateTime.current += timedelta(days=7)
        app.run_turn("你好")
        self.assertEqual(self.confidence(), 48)
        messages = app.llm.chat.call_args.args[0]
        self.assertFalse(any("synthetic tendency" in m["content"] for m in messages))

    def test_nonpersistent_probe_leaves_decay_for_next_real_turn(self):
        app = self.make_app()
        previous = self.store.state_updated_at("demo_a", "mianmian")
        state = self.store.load_state("demo_a", "mianmian")
        FrozenDateTime.current += timedelta(days=7)
        app.run_turn("你好", persist=False)
        self.assertEqual(self.confidence(), 80)
        self.assertEqual(self.store.state_updated_at("demo_a", "mianmian"), previous)
        self.assertEqual(self.store.load_state("demo_a", "mianmian"), state)
        self.assertEqual(self.store.recent_turns("demo_a", "mianmian", 10), [])
        app.run_turn("你好")
        self.assertEqual(self.confidence(), 73)

    def test_first_chat_without_saved_state_still_works(self):
        app = self.make_app(user="new_user")
        FrozenDateTime.current += timedelta(days=7)
        self.assertEqual(app.run_turn("你好"), "synthetic reply")
        self.assertIsNotNone(self.store.load_state("new_user", "mianmian"))
        self.assertEqual(self.store.list_traits("new_user", "mianmian"), [])


if __name__ == "__main__":
    unittest.main()
