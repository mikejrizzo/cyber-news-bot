"""Deliverable 6: bot.py validation gate, id resolution, exit codes."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bot


def make_pool(count=6):
    articles = []
    for i in range(1, count + 1):
        articles.append({
            "id": "a{:03d}".format(i),
            "source": "Example Outlet {}".format(i),
            "title": "Article {}".format(i),
            "url": "https://news.example.com/2026/12/28/story-{}".format(i),
            "published": "2026-12-28T08:00:00+00:00",
            "summary": "Summary {}".format(i),
        })
    return {"generated_at": "2026-12-28T09:00:00+00:00", "articles": articles}


def make_clusters(ids_per_story):
    return [
        {"headline": "Headline {}".format(i + 1),
         "summary": "Summary {}".format(i + 1),
         "source_ids": sids}
        for i, sids in enumerate(ids_per_story)
    ]


def write_json(directory, name, payload):
    path = Path(directory) / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def stage_spy(test_case):
    """Wrap bot.validate_staged_file so a test can see the FILE it was shown.

    Returns a dict that gets path / on_disk / identical_to_rendered /
    story_count filled in, letting tests assert the bytes validated on disk
    are exactly the bytes that would be published. Restored on cleanup.
    """
    captured = {}
    real = bot.validate_staged_file

    def spy(path, html, date_str, story_count):
        captured["path"] = str(path)
        captured["on_disk"] = Path(path).read_text(encoding="utf-8")
        captured["identical_to_rendered"] = captured["on_disk"] == html
        captured["story_count"] = story_count
        return real(path, html, date_str, story_count)

    test_case.addCleanup(setattr, bot, "validate_staged_file", real)
    bot.validate_staged_file = spy
    return captured


class TestArticleUrl(unittest.TestCase):
    def test_homepage_rejected(self):
        self.assertFalse(bot.is_article_url("https://thehackernews.com"))
        self.assertFalse(bot.is_article_url("https://thehackernews.com/"))

    def test_section_pages_rejected(self):
        self.assertFalse(bot.is_article_url("https://www.bleepingcomputer.com/news/security/"))
        self.assertFalse(bot.is_article_url("https://arstechnica.com/security"))
        self.assertFalse(bot.is_article_url("https://krebsonsecurity.com/blog/"))
        self.assertFalse(bot.is_article_url("https://feeds.example.com/feed/"))

    def test_index_php_rejected(self):
        self.assertFalse(bot.is_article_url("https://example.com/?page_id=1/index.php"))
        self.assertFalse(bot.is_article_url("https://example.com/path/index.php"))

    def test_article_urls_accepted(self):
        self.assertTrue(bot.is_article_url(
            "https://www.bleepingcomputer.com/news/security/microsoft-teams-blocks-files"))
        self.assertTrue(bot.is_article_url(
            "https://www.cisa.gov/known-exploited-vulnerabilities-catalog"))

    def test_non_http_rejected(self):
        self.assertFalse(bot.is_article_url("ftp://example.com/a"))
        self.assertFalse(bot.is_article_url("not a url"))


class TestValidateAndResolve(unittest.TestCase):
    def test_unknown_id_rejected(self):
        pool = {a["id"]: a for a in make_pool()["articles"]}
        clusters = make_clusters([["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a999"]])
        resolved, errors = bot.validate_and_resolve(clusters, pool)
        self.assertEqual(resolved, [])
        self.assertTrue(any("a999" in e for e in errors), errors)

    def test_homepage_url_rejected(self):
        pool = make_pool()
        pool["articles"][0]["url"] = "https://news.example.com/"
        index = {a["id"]: a for a in pool["articles"]}
        clusters = make_clusters([["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
        resolved, errors = bot.validate_and_resolve(clusters, index)
        self.assertEqual(resolved, [])
        self.assertTrue(any("https://news.example.com/" in e for e in errors), errors)

    def test_zero_sources_rejected(self):
        pool = {a["id"]: a for a in make_pool()["articles"]}
        clusters = make_clusters([[], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
        resolved, errors = bot.validate_and_resolve(clusters, pool)
        self.assertEqual(resolved, [])
        self.assertTrue(any("source_ids" in e for e in errors), errors)

    def test_empty_clusters_rejected(self):
        resolved, errors = bot.validate_and_resolve([], {a["id"]: a for a in make_pool()["articles"]})
        self.assertEqual(resolved, [])
        self.assertTrue(errors)

    def test_happy_path_resolves_ids(self):
        pool = {a["id"]: a for a in make_pool()["articles"]}
        clusters = make_clusters([["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
        resolved, errors = bot.validate_and_resolve(clusters, pool)
        self.assertEqual(errors, [])
        self.assertEqual(len(resolved), 6)
        first = make_pool()["articles"][0]
        self.assertEqual(resolved[0]["headline"], "Headline 1")
        self.assertEqual(resolved[0]["summary"], "Summary 1")
        self.assertEqual(resolved[0]["sources"],
                         [{"name": first["source"], "url": first["url"], "title": first["title"]}])
        # no url/title fields from the clusters leak into the render input
        for item in resolved:
            self.assertNotIn("source_ids", item)

    def test_min_stories_gate(self):
        message = bot.check_min_stories(5, 6)
        self.assertIn("too few stories — run gather.py with a wider window or check feed health",
                      message)
        self.assertIsNone(bot.check_min_stories(6, 6))


class TestBuildHtmlStructure(unittest.TestCase):
    def test_rendered_output_keeps_design(self):
        resolved, _ = bot.validate_and_resolve(
            make_clusters([["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]]),
            {a["id"]: a for a in make_pool()["articles"]})
        html = bot.TEMPLATES["cyberpunk-neon"](resolved, {"sources": []})
        for marker in ("z-index: 1000 !important",  # fixed navbar
                       "margin: 100px auto 40px auto",  # .main-container top margin
                       "@media (max-width: 768px)",  # mobile top-margin bump
                       "clamp(0.55rem, 2.2vw, 24px)",  # fluid navbar brand
                       "DAILY CYBER SECURITY NEWS ROUNDUP",
                       "Generated automatically by Daily Cyber Security News Roundup",
                       "fonts.googleapis.com/css2?family=Orbitron"):
            self.assertIn(marker, html)
        # one link per resolved source
        self.assertEqual(html.count('target="_blank"'), 6)

    def test_template_registry(self):
        self.assertIn("cyberpunk-neon", bot.TEMPLATES)
        with self.assertRaises(bot.BotError):
            bot.get_template("no-such-template")


class TestMainExitCodes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.config_path = self.tmp / "config.yaml"
        self.config_path.write_text(
            'template: "cyberpunk-neon"\nmin_stories: 6\nsources:\n'
            '  - name: "Example Outlet"\n    url: "https://news.example.com"\n',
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

    def test_unknown_id_exit_2(self):
        clusters = make_clusters([["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a999"]])
        code, err = self.run_bot(clusters)
        self.assertEqual(code, 2)
        self.assertIn("a999", err)

    def test_homepage_url_exit_2(self):
        pool = make_pool()
        pool["articles"][0]["url"] = "https://news.example.com/"
        self.pool_path = write_json(self.tmp, "pool.json", pool)
        clusters = make_clusters([["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
        code, err = self.run_bot(clusters)
        self.assertEqual(code, 2)
        self.assertIn("https://news.example.com/", err)

    def test_zero_sources_exit_2(self):
        clusters = make_clusters([[], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
        code, err = self.run_bot(clusters)
        self.assertEqual(code, 2)
        self.assertIn("source_ids", err)

    def test_min_stories_exit_3(self):
        clusters = make_clusters([["a001"], ["a002"], ["a003"], ["a004"]])
        code, err = self.run_bot(clusters)
        self.assertEqual(code, 3)
        self.assertIn("too few stories", err)

    def test_unknown_template_exit_2(self):
        self.config_path.write_text('template: "no-such-template"\nmin_stories: 1\n',
                                    encoding="utf-8")
        code, err = self.run_bot(make_clusters([["a001"]]))
        self.assertEqual(code, 2)
        self.assertIn("no-such-template", err)

    def test_invalid_clusters_json_exit_2(self):
        bad = self.tmp / "clusters.json"
        bad.write_text("{ not json", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = bot.main(["--clusters", str(bad), "--pool", str(self.pool_path),
                             "--config", str(self.config_path)], out_dir=self.tmp)
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err.getvalue())

    def test_happy_path_exit_0(self):
        clusters = make_clusters([["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
        clusters_path = write_json(self.tmp, "clusters.json", clusters)
        staged = stage_spy(self)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bot.main(["--clusters", clusters_path, "--pool", str(self.pool_path),
                             "--config", str(self.config_path), "--dry-run"],
                            out_dir=self.tmp)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        # validation ran against the STAGED FILE on disk, byte-identical to the
        # render that would have been published
        self.assertTrue(staged["identical_to_rendered"])
        self.assertEqual(staged["story_count"], 6)
        self.assertIn("STAGED VALIDATION PASSED:", out.getvalue())
        html = staged["on_disk"]
        self.assertIn("Headline 1", html)
        for article in make_pool()["articles"]:
            self.assertIn(article["url"], html)
        # the staged file is cleaned up: no temp report files left anywhere
        self.assertFalse(Path(staged["path"]).exists())
        self.assertEqual(list(self.tmp.glob("test_report_*.html")), [])
        self.assertEqual(list(Path.cwd().glob("test_report_*.html")), [])
        st = json.loads((self.tmp / ".state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["last_run_stories"], 6)


if __name__ == "__main__":
    unittest.main()
