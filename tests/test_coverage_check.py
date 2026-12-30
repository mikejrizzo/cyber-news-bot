"""coverage_check.py: pool ids missing from the day's cluster file.

Guards the silent-stale-coverage failure mode of same-day appends: the
check must list every uncovered id, stay silent-clean on full coverage,
tolerate cluster ids absent from the pool (story_audit owns that error),
and fail closed (exit 2) on unreadable/malformed input."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "src"))

import coverage_check


def pool(articles):
    return {"articles": [{"id": aid, "source": "Src " + aid,
                          "title": "Title " + aid, "url": "https://x/" + aid,
                          "published": "2026-12-30T08:00:00+00:00",
                          "summary": "s"} for aid in articles]}


class TestUncoveredIds(unittest.TestCase):
    def test_lists_only_ids_no_cluster_mentions(self):
        missing, total = coverage_check.uncovered_ids(
            [{"headline": "A", "source_ids": ["a001", "a003"]}],
            pool(["a001", "a002", "a003"])["articles"])
        self.assertEqual([a["id"] for a in missing], ["a002"])
        self.assertEqual(total, 3)

    def test_cluster_ids_outside_the_pool_are_ignored(self):
        # unknown ids are story_audit's/bot.py's error to catch, not this
        missing, _ = coverage_check.uncovered_ids(
            [{"headline": "A", "source_ids": ["a001", "a999"]}],
            pool(["a001"])["articles"])
        self.assertEqual(missing, [])

    def test_empty_clusters_lists_everything(self):
        missing, total = coverage_check.uncovered_ids(
            [], pool(["a001", "a002"])["articles"])
        self.assertEqual([a["id"] for a in missing], ["a001", "a002"])
        self.assertEqual(total, 2)


class TestMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool_path = os.path.join(self.tmp.name, "pool.json")
        with open(self.pool_path, "w", encoding="utf-8") as f:
            json.dump(pool(["a001", "a002", "a003"]), f)

    def write_clusters(self, clusters):
        path = os.path.join(self.tmp.name, "clusters.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(clusters, f)
        return path

    def run_main(self, clusters_path):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = coverage_check.main([clusters_path, "--pool",
                                        self.pool_path])
        return code, out.getvalue(), err.getvalue()

    def test_full_coverage_exits_0_with_zero_count(self):
        path = self.run_clusters = self.write_clusters(
            [{"source_ids": ["a001", "a002", "a003"]}])
        code, out, _ = self.run_main(path)
        self.assertEqual(code, 0)
        self.assertIn("0/3 pool ids uncovered", out)

    def test_uncovered_ids_printed_with_context(self):
        path = self.write_clusters([{"source_ids": ["a001"]}])
        code, out, _ = self.run_main(path)
        self.assertEqual(code, 0)
        self.assertIn("a002 | Src a002 | 2026-12-30 | Title a002", out)
        self.assertIn("a003", out)
        self.assertIn("2/3 pool ids uncovered", out)

    def test_missing_files_fail_closed_exit_2(self):
        code, _, err = self.run_main(os.path.join(self.tmp.name, "no.json"))
        self.assertEqual(code, 2)
        self.assertIn("ERROR", err)

    def test_malformed_input_fails_closed_exit_2(self):
        path = os.path.join(self.tmp.name, "bad.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"not": "a list"}')
        code, _, err = self.run_main(path)
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
