"""PHASE B3: tests for the calendar widget markup/attrs and story
ranking/validation. Shell preservation is verified by running shell_check.py
against a rendered report (baseline hash must match)."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "src"))
sys.path.insert(0, str(_HERE))

import bot
from test_bot_validate import make_clusters, make_pool, stage_spy, write_json

REPO_ROOT = _HERE.parent
BASELINE_SHELL_HASH = "3bf4e8b6cd39c2795459f01e6e8e21fd"
DATE = "2026-12-28"


def render_html(clusters=None, pool=None, date=DATE):
    pool = pool or make_pool()
    clusters = clusters or make_clusters(
        [["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
    index = {a["id"]: a for a in pool["articles"]}
    resolved, errors = bot.validate_and_resolve(clusters, index)
    assert not errors, errors
    resolved = bot.rank_stories(resolved, clusters, index)
    return bot.build_html(resolved, {"sources": []}, date), pool


class TestWidgetMarkup(unittest.TestCase):
    def setUp(self):
        self.html, _ = render_html()

    def test_widget_block_markers_present_once(self):
        self.assertEqual(self.html.count("<!--BRIEFING-WIDGET-->"), 1)
        self.assertEqual(self.html.count("<!--/BRIEFING-WIDGET-->"), 1)
        start = self.html.index("<!--BRIEFING-WIDGET-->")
        end = self.html.index("<!--/BRIEFING-WIDGET-->")
        self.assertLess(start, end)
        block = self.html[start:end]
        for marker in ('<style>', '<script>', 'id="briefing-widget-overlay"',
                       'id="bw-grid"', 'id="bw-monthlabel"', 'id="bw-prev"',
                       'id="bw-next"', 'id="bw-close"', 'id="bw-status"'):
            self.assertIn(marker, block, marker)

    def test_navbar_button_single_line_with_page_date(self):
        lines = [line for line in self.html.splitlines()
                 if 'id="past-reports-btn"' in line]
        self.assertEqual(len(lines), 1, lines)
        line = lines[0]
        self.assertIn('data-page-date="2026-12-28"', line)
        self.assertIn("PAST REPORTS", line)
        self.assertIn("</button>", line)  # the button is a single line
        nav = self.html.index("<nav id=\"navbar\"")
        feed = self.html.index('<div class="intel-feed"')
        btn = self.html.index('id="past-reports-btn"')
        self.assertLess(nav, btn)  # inside the navbar
        self.assertLess(btn, feed)  # before the feed region

    def test_widget_js_and_css_features(self):
        for marker in ("window.BRIEFING_MANIFEST_URL || \"/reports.json\"",
                       "z-index: 1100",
                       "manifest unavailable when previewing locally",
                       "function buildCalendar",
                       '"Escape"',
                       "data-page-date"):
            self.assertIn(marker, self.html, marker)

    def test_today_cell_has_exactly_one_highlight_box(self):
        # the cell itself must not draw a border (that was the blurry double
        # box); only the anchor inside it draws one, and a cell with no report
        # link (bw-bare) falls back to drawing the single box on the cell.
        rules = {}
        for chunk in self.html.split("}"):
            brace = chunk.find("{")
            if brace == -1:
                continue
            selector = chunk[:brace].strip()
            if selector.startswith(".bw-day.bw-today"):
                rules[selector] = chunk[brace + 1:]
        self.assertIn(".bw-day.bw-today", rules)
        self.assertNotIn("border", rules[".bw-day.bw-today"])
        self.assertIn("#FF5E00", rules[".bw-day.bw-today"])
        self.assertIn("border-color", rules[".bw-day.bw-today a"])
        self.assertIn(".bw-day.bw-today.bw-bare", rules)
        self.assertIn("border: 1px solid #FF5E00", rules[".bw-day.bw-today.bw-bare"])
        # and the JS really marks report-less cells so that fallback applies
        self.assertIn('" bw-bare"', self.html)

    def test_calendar_day_links_navigate_in_same_tab(self):
        start = self.html.index("function buildCalendar")
        block = self.html[start:self.html.index("function render()", start)]
        self.assertIn('<a href="\' + url + \'">', block)
        self.assertNotIn("target=", block)
        self.assertNotIn("noopener", block)

    def test_render_flags_top_story(self):
        # coverage ranking ALWAYS applies: exactly one TOP INTEL on the #1 story
        self.assertEqual(self.html.count("TOP INTEL"), 1)

    def test_shell_check_stays_identical(self):
        with tempfile.TemporaryDirectory(dir="/tmp",
                                         prefix="cyber-news-shell-") as tmp:
            out = Path(tmp) / "report.html"
            out.write_text(self.html, encoding="utf-8")
            res = subprocess.run(
                [sys.executable, "src/shell_check.py", str(out)],
                capture_output=True, text=True, cwd=str(REPO_ROOT))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(BASELINE_SHELL_HASH, res.stdout, res.stdout)
            self.assertIn("SHELL IDENTICAL", res.stdout, res.stdout)


class TestImportanceValidation(unittest.TestCase):
    def story(self, **extra):
        story = {"headline": "H", "summary": "S", "source_ids": ["a001"]}
        story.update(extra)
        return [story]

    def test_missing_rationale_rejected(self):
        errors = bot.validate_importance(
            self.story(importance=9))
        self.assertEqual(len(errors), 1)
        self.assertIn("importance_rationale", errors[0])

    def test_empty_rationale_rejected(self):
        errors = bot.validate_importance(
            self.story(importance=9, importance_rationale="   "))
        self.assertEqual(len(errors), 1)

    def test_out_of_range_rejected(self):
        for bad in (-0.5, 11, "9", None, True, [9]):
            errors = bot.validate_importance(
                self.story(importance=bad, importance_rationale="r"))
            self.assertTrue(any("'importance' must be a number" in e
                                for e in errors), (bad, errors))

    def test_bounds_accepted(self):
        for good in (0, 10, 5, 7.5):
            self.assertEqual(
                bot.validate_importance(
                    self.story(importance=good, importance_rationale="r")), [])

    def test_rationale_without_importance_rejected(self):
        errors = bot.validate_importance(self.story(importance_rationale="r"))
        self.assertEqual(len(errors), 1)
        self.assertIn("without", errors[0])

    def test_absent_fields_fine(self):
        self.assertEqual(bot.validate_importance(self.story()), [])
        self.assertEqual(bot.validate_importance([]), [])


def pool_with_staggered_published(n=8):
    """Pool whose articles have distinct published minutes (a001 oldest)."""
    articles = []
    for i in range(1, n + 1):
        articles.append({
            "id": "a{:03d}".format(i),
            "source": "Outlet {}".format(i),
            "title": "Article {}".format(i),
            "url": "https://news.example.com/story-{}".format(i),
            "published": "2026-12-28T08:{:02d}:00+00:00".format(i),
            "summary": "S",
        })
    return {"articles": articles}


def ranked_clusters():
    return [
        {"headline": "Low", "summary": "S", "source_ids": ["a001"],
         "importance": 2, "importance_rationale": "minor"},
        {"headline": "Top", "summary": "S", "source_ids": ["a002"],
         "importance": 9, "importance_rationale": "major"},
        {"headline": "Mid", "summary": "S", "source_ids": ["a003"],
         "importance": 5, "importance_rationale": "moderate"},
    ]


class TestRanking(unittest.TestCase):
    def setUp(self):
        self.pool = pool_with_staggered_published()
        self.index = {a["id"]: a for a in self.pool["articles"]}

    def resolve(self, clusters):
        resolved, errors = bot.validate_and_resolve(clusters, self.index)
        self.assertEqual(errors, [])
        return resolved

    def test_unranked_sorted_by_coverage_then_latest(self):
        clusters = [{"headline": "A", "summary": "S", "source_ids": ["a001"]},
                    {"headline": "B", "summary": "S", "source_ids": ["a002"]}]
        resolved = self.resolve(clusters)
        ranked = bot.rank_stories(resolved, clusters, self.index)
        # equal coverage (1 outlet each) -> tie broken by latest published
        heads = [item["headline"] for item in ranked]
        self.assertEqual(sorted(heads), ["A", "B"])
        latest_id = max(["a001", "a002"],
                        key=lambda i: bot._published_ts(self.index[i]))
        self.assertEqual(heads[0], "A" if latest_id == "a001" else "B")
        self.assertTrue(ranked[0].get("top_intel"))
        self.assertNotIn("top_intel", ranked[1])

    def test_sort_by_importance_desc_and_top_flag(self):
        clusters = ranked_clusters()
        ranked = bot.rank_stories(self.resolve(clusters), clusters, self.index)
        self.assertEqual([item["headline"] for item in ranked],
                         ["Top", "Mid", "Low"])
        self.assertTrue(ranked[0].get("top_intel"))
        self.assertFalse(ranked[1].get("top_intel"))
        self.assertFalse(ranked[2].get("top_intel"))

    def test_tie_broken_by_coverage_distinct_outlets(self):
        # same importance; B is newer but narrower -> A (2 outlets) wins
        clusters = [
            {"headline": "A", "summary": "S", "source_ids": ["a001", "a002"],
             "importance": 5, "importance_rationale": "r"},
            {"headline": "B", "summary": "S", "source_ids": ["a003"],
             "importance": 5, "importance_rationale": "r"},
        ]
        ranked = bot.rank_stories(self.resolve(clusters), clusters, self.index)
        self.assertEqual([item["headline"] for item in ranked], ["A", "B"])

    def test_tie_broken_by_latest_published_desc(self):
        # same importance, same coverage: newest source wins
        clusters = [
            {"headline": "A", "summary": "S", "source_ids": ["a001"],
             "importance": 5, "importance_rationale": "r"},
            {"headline": "B", "summary": "S", "source_ids": ["a003"],
             "importance": 5, "importance_rationale": "r"},
        ]
        ranked = bot.rank_stories(self.resolve(clusters), clusters, self.index)
        self.assertEqual([item["headline"] for item in ranked], ["B", "A"])

    def test_partial_ranking_treats_missing_importance_as_zero(self):
        clusters = [
            {"headline": "Plain", "summary": "S", "source_ids": ["a001"]},
            {"headline": "Flagged", "summary": "S", "source_ids": ["a002"],
             "importance": 1, "importance_rationale": "r"},
        ]
        ranked = bot.rank_stories(self.resolve(clusters), clusters, self.index)
        self.assertEqual([item["headline"] for item in ranked],
                         ["Flagged", "Plain"])
        self.assertTrue(ranked[0].get("top_intel"))

    def test_deterministic_for_identical_input(self):
        clusters = ranked_clusters()
        first = bot.rank_stories(self.resolve(clusters), clusters, self.index)
        second = bot.rank_stories(self.resolve(clusters), clusters, self.index)
        self.assertEqual([i["headline"] for i in first],
                         [i["headline"] for i in second])


class TestTopIntelBadge(unittest.TestCase):
    def setUp(self):
        self.pool = pool_with_staggered_published()
        self.index = {a["id"]: a for a in self.pool["articles"]}
        self.clusters = ranked_clusters()

    def test_badge_and_order_in_rendered_html(self):
        resolved, errors = bot.validate_and_resolve(self.clusters, self.index)
        self.assertEqual(errors, [])
        resolved = bot.rank_stories(resolved, self.clusters, self.index)
        html = bot.build_html(resolved, {"sources": []}, DATE)
        self.assertEqual(html.count("TOP INTEL"), 1)
        # badge sits between the top headline and its SRC counter
        badge = html.index("TOP INTEL")
        self.assertLess(html.index("Top"), badge)
        self.assertLess(badge, html.index("1 SRC"))
        # accent wrapper present exactly once
        self.assertEqual(html.count("box-shadow: 0 0 24px rgba(0,178,255,0.3)"), 1)
        # ranked order is reflected in the page
        self.assertLess(html.index("Top"), html.index("Mid"))
        self.assertLess(html.index("Mid"), html.index("Low"))

    def test_unranked_html_still_badges_top_story(self):
        clusters = [{"headline": "A", "summary": "S", "source_ids": ["a001"]},
                    {"headline": "B", "summary": "S", "source_ids": ["a002"]}]
        resolved, errors = bot.validate_and_resolve(clusters, self.index)
        self.assertEqual(errors, [])
        resolved = bot.rank_stories(resolved, clusters, self.index)
        html = bot.build_html(resolved, {"sources": []}, DATE)
        self.assertEqual(html.count("TOP INTEL"), 1)
        self.assertEqual(html.count("box-shadow: 0 0 24px rgba(0,178,255,0.3)"), 1)


class TestMainExitCodes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp",
                                                prefix="cyber-news-phase-b-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.config_path = self.tmp / "config.yaml"
        self.config_path.write_text('template: "cyberpunk-neon"\nmin_stories: 6\n',
                                    encoding="utf-8")
        self.pool_path = write_json(self.tmp, "pool.json", make_pool())
        self._old_state_path = bot.STATE_PATH
        bot.STATE_PATH = str(self.tmp / ".state.json")
        self.addCleanup(lambda: setattr(bot, "STATE_PATH", self._old_state_path))

    def run_bot(self, clusters):
        clusters_path = write_json(self.tmp, "clusters.json", clusters)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = bot.main(["--clusters", clusters_path, "--pool", str(self.pool_path),
                             "--config", str(self.config_path), "--dry-run"],
                            out_dir=self.tmp)
        return code, err.getvalue()

    def ranked_clusters(self):
        clusters = make_clusters([["a001"], ["a002"], ["a003"],
                                   ["a004"], ["a005"], ["a006"]])
        clusters[0]["importance"] = 9
        clusters[0]["importance_rationale"] = "biggest story"
        clusters[2]["importance"] = 3
        clusters[2]["importance_rationale"] = "smaller story"
        return clusters

    def test_importance_without_rationale_exit_2(self):
        clusters = self.ranked_clusters()
        del clusters[0]["importance_rationale"]
        code, err = self.run_bot(clusters)
        self.assertEqual(code, 2)
        self.assertIn("importance_rationale", err)

    def test_out_of_range_importance_exit_2(self):
        clusters = self.ranked_clusters()
        clusters[0]["importance"] = 11
        code, err = self.run_bot(clusters)
        self.assertEqual(code, 2)
        self.assertIn("'importance' must be a number", err)

    def test_ranked_run_badges_top_story(self):
        staged = stage_spy(self)
        code, err = self.run_bot(self.ranked_clusters())
        self.assertEqual(code, 0, err)
        self.assertTrue(staged["identical_to_rendered"])
        html = staged["on_disk"]
        self.assertEqual(html.count("TOP INTEL"), 1)
        # importance 9 (Headline 1) renders before importance 3 (Headline 3)
        self.assertLess(html.index("Headline 1"), html.index("Headline 3"))
        self.assertFalse(Path(staged["path"]).exists())

    def test_unranked_run_badges_coverage_top(self):
        staged = stage_spy(self)
        code, err = self.run_bot(make_clusters(
            [["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]]))
        self.assertEqual(code, 0, err)
        html = staged["on_disk"]
        self.assertEqual(html.count("TOP INTEL"), 1)
        self.assertFalse(Path(staged["path"]).exists())


if __name__ == "__main__":
    unittest.main()
