"""Deliverable 6: state.py round-trip + corrupt-file tolerance."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import state


class TestState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / ".state.json"

    def test_round_trip(self):
        payload = {"last_successful_run": "2026-12-28T09:00:00+00:00",
                   "last_run_stories": 7, "last_run_pool_size": 42}
        state.save_state(self.path, payload)
        self.assertEqual(state.load_state(self.path), payload)
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["last_successful_run"], payload["last_successful_run"])
        self.assertEqual(on_disk["last_run_stories"], 7)
        self.assertEqual(on_disk["last_run_pool_size"], 42)

    def test_load_missing_file(self):
        self.assertEqual(state.load_state(self.path), {})

    def test_load_corrupt_file(self):
        self.path.write_text("this is { not json", encoding="utf-8")
        self.assertEqual(state.load_state(self.path), {})

    def test_load_non_dict_file(self):
        self.path.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(state.load_state(self.path), {})

    def test_save_preserves_unknown_keys(self):
        state.save_state(self.path, {"last_run_pool_size": 5, "extra": "keep"})
        self.assertEqual(state.load_state(self.path), {"last_run_pool_size": 5, "extra": "keep"})

    def test_save_creates_missing_parent_dir(self):
        # A fresh clone has no data/ dir; bot.py's state write must not crash.
        nested = Path(self._tmp.name) / "data" / ".state.json"
        state.save_state(nested, {"last_run_stories": 3})
        self.assertEqual(state.load_state(nested), {"last_run_stories": 3})


if __name__ == "__main__":
    unittest.main()
