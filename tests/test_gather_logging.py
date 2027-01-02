"""SPEC B / B2: gather.py per-day logging, rotation, progress output.

Drives gather.run() with temp data_dir/state_path/seen_path/logs_dir and a
monkeypatched gather.fetch_feed — no network, never the real repo dirs.
"""
import contextlib
import io
import json
import socket
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import gather
import logutil

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
# Daily log files are named by LOCAL date; compute it the way logutil does.
LOCAL_DAY = NOW.astimezone().strftime("%Y-%m-%d")

GOOD_URL = "https://alpha.example.com/feed/"
ERR_URL = "https://beta.example.com/feed/"
URLERR_URL = "https://gamma.example.com/feed/"

GOOD_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Alpha</title>
    <item>
      <title>Alpha one</title>
      <link>https://alpha.example.com/a1</link>
      <pubDate>Wed, 27 Dec 2026 12:00:00 +0000</pubDate>
      <description>first story</description>
    </item>
    <item>
      <title>Alpha two</title>
      <link>https://alpha.example.com/a2</link>
      <pubDate>Thu, 28 Dec 2026 00:00:00 +0000</pubDate>
      <description>second story</description>
    </item>
  </channel>
</rss>"""


class TestLogUtilBasics(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp",
                                                prefix="gather_logging_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.logs = self.root / "logs"

    def test_daily_log_path_and_same_day_append(self):
        logutil.log_line(self.logs, "INFO", "first", now_dt=NOW)
        logutil.log_line(self.logs, "INFO", "second", now_dt=NOW)
        path = logutil.daily_log_path(self.logs, NOW)
        self.assertEqual(path.name, LOCAL_DAY + ".log")
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, [
            "2026-12-28T12:00:00Z INFO gather first",
            "2026-12-28T12:00:00Z INFO gather second",
        ])

    def test_log_enabled_defaults(self):
        self.assertTrue(logutil.log_enabled({}))
        self.assertTrue(logutil.log_enabled(None))
        self.assertTrue(logutil.log_enabled({"logging": "true"}))
        self.assertFalse(logutil.log_enabled({"logging": "false"}))
        self.assertFalse(logutil.log_enabled({"logging": False}))
        self.assertFalse(logutil.log_enabled({"logging": "off"}))

    def test_retention_fallback_and_clamp(self):
        self.assertEqual(logutil.retention_days({}), 7)
        self.assertEqual(logutil.retention_days(None), 7)
        self.assertEqual(logutil.retention_days({"log_retention_days": "banana"}), 7)
        self.assertEqual(logutil.retention_days({"log_retention_days": -3}), 0)
        self.assertEqual(logutil.retention_days({"log_retention_days": "14"}), 14)

    def test_rotate_removes_old_keeps_recent_ignores_others(self):
        self.logs.mkdir()
        old = self.logs / "2026-12-21.log"   # 8 days before 12-29
        recent = self.logs / "2026-12-26.log"  # 3 days before 12-29
        for p in (old, recent):
            p.write_text("x\n", encoding="utf-8")
        stray = self.logs / "keep.txt"
        stray.write_text("x\n", encoding="utf-8")
        bad_date = self.logs / "2026-13-99.log"
        bad_date.write_text("x\n", encoding="utf-8")
        sub = self.logs / "subdir"
        sub.mkdir()
        (sub / "2026-12-01.log").write_text("x\n", encoding="utf-8")
        target = self.root / "link_target.txt"
        target.write_text("x\n", encoding="utf-8")
        link = self.logs / "2026-12-01.log"
        link.symlink_to(target)

        removed = logutil.rotate_logs(self.logs, 7,
                                      today=datetime(2026, 12, 29, 12, 0))
        self.assertEqual([p.name for p in removed], ["2026-12-21.log"])
        self.assertFalse(old.exists())
        for p in (recent, stray, bad_date, sub, sub / "2026-12-01.log",
                  link, target):
            self.assertTrue(p.exists(), str(p))

    def test_rotate_zero_keeps_only_today(self):
        self.logs.mkdir()
        yesterday = self.logs / "2026-12-28.log"
        today = self.logs / "2026-12-29.log"
        for p in (yesterday, today):
            p.write_text("x\n", encoding="utf-8")
        removed = logutil.rotate_logs(self.logs, 0,
                                      today=datetime(2026, 12, 29, 12, 0))
        self.assertEqual([p.name for p in removed], ["2026-12-28.log"])
        self.assertTrue(today.exists())

    def test_log_line_never_raises(self):
        blocker = self.root / "blocker"
        blocker.write_text("x", encoding="utf-8")
        # parent.mkdir() hits the regular file -> OSError, must be swallowed
        logutil.log_line(blocker / "nested", "INFO", "hi")
        self.assertFalse((blocker / "nested").exists())

    def test_gather_logger_enabled_and_disabled(self):
        g = logutil.GatherLogger(self.logs / "off", enabled=False)
        g.info("nope")
        g.error("nope")
        g.close()
        self.assertFalse((self.logs / "off").exists())

        g2 = logutil.GatherLogger(self.logs / "on", enabled=True,
                                  now_fn=lambda: NOW)
        g2.info("hello")
        g2.error("boom")
        g2.close()
        lines = (self.logs / "on" / (LOCAL_DAY + ".log")).read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(lines, [
            "2026-12-28T12:00:00Z INFO gather hello",
            "2026-12-28T12:00:00Z ERROR gather boom",
        ])


class RunFixture(unittest.TestCase):
    """Shared plumbing: temp dirs + monkeypatched fetch_feed, no network."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp",
                                                prefix="gather_logging_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.logs = self.root / "logs"
        self.src_yaml = self.root / "sources.yaml"
        self.app_yaml = self.root / "config.yaml"
        self.out = io.StringIO()
        self.err = io.StringIO()
        self._old_fetch = gather.fetch_feed
        self.addCleanup(setattr, gather, "fetch_feed", self._old_fetch)
        self._old_nvd = gather.fetch_nvd_api
        self.addCleanup(setattr, gather, "fetch_nvd_api", self._old_nvd)
        self._old_retry_delay = gather.NVD_RETRY_DELAY_S
        self.addCleanup(setattr, gather, "NVD_RETRY_DELAY_S",
                        self._old_retry_delay)
        gather.NVD_RETRY_DELAY_S = 0  # NVD retry path must never really sleep

    def write_sources(self, entries):
        """entries: (name, feed_url_or_None) — None means feed: null."""
        lines = ["sources:", "  news_sites:"]
        for name, feed in entries:
            lines.append('    - name: "{}"'.format(name))
            lines.append('      url: "https://{}.example.com"'.format(name.lower()))
            lines.append("      feed: {}".format(
                '"{}"'.format(feed) if feed else "null"))
        self.src_yaml.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def write_app_config(self, text):
        self.app_yaml.write_text(text, encoding="utf-8")

    def install_fake_fetch(self, mapping):
        """mapping: feed url -> bytes body, or Exception to raise."""
        def fake(url):
            behavior = mapping.get(url)
            if behavior is None:
                return GOOD_RSS.encode("utf-8")
            if isinstance(behavior, Exception):
                raise behavior
            return behavior
        gather.fetch_feed = fake

    def run_gather(self, progress=True, force_full=False):
        with contextlib.redirect_stdout(self.out), \
                contextlib.redirect_stderr(self.err):
            return gather.run(
                config_path=str(self.src_yaml), now_dt=NOW,
                data_dir=self.data, state_path=self.data / ".state.json",
                seen_path=self.data / "seen_urls.json",
                app_config_path=str(self.app_yaml), logs_dir=self.logs,
                progress=progress, force_full=force_full,
                now_fn=lambda: NOW)  # log stamps use the fixed clock too

    def log_lines(self):
        return logutil.daily_log_path(self.logs, NOW).read_text(
            encoding="utf-8").splitlines()


class TestRunLogging(RunFixture):
    def test_first_run_creates_file_second_run_appends(self):
        self.write_sources([("Alpha", GOOD_URL)])
        self.write_app_config("logging: true\n")
        self.install_fake_fetch({})
        self.assertEqual(self.run_gather(progress=False), 0)
        path = logutil.daily_log_path(self.logs, NOW)
        self.assertTrue(path.is_file())
        # second run same day: one file, both runs' lines present
        self.assertEqual(self.run_gather(progress=False), 0)
        self.assertEqual([p.name for p in self.logs.iterdir()], [path.name])
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum(1 for l in lines if "INFO gather START" in l), 2)
        self.assertEqual(sum(1 for l in lines if "INFO gather END" in l), 2)

    def test_logging_off_creates_no_logs_dir(self):
        self.write_sources([("Alpha", GOOD_URL)])
        self.write_app_config("logging: false\n")
        self.install_fake_fetch({})
        self.assertEqual(self.run_gather(progress=False), 0)
        self.assertFalse(self.logs.exists())
        self.assertTrue((self.data / "articles_pool.json").is_file())

    def test_http_error_line_has_url_ua_status_snippet(self):
        body = b" " + b"x" * 500  # collapses to 500 chars -> …(+100 bytes)
        exc = urllib.error.HTTPError(ERR_URL, 403, "Forbidden", {},
                                     io.BytesIO(body))
        self.write_sources([("Beta", ERR_URL)])
        self.write_app_config("logging: true\n")
        self.install_fake_fetch({ERR_URL: exc})
        # Sole source failed -> halt rule 1 (exit 4); the ERROR line lands anyway.
        self.assertEqual(self.run_gather(progress=False), 4)
        error_lines = [l for l in self.log_lines() if "ERROR gather" in l
                       and "phase=halt" not in l]
        self.assertEqual(len(error_lines), 1)
        line = error_lines[0]
        for needle in ("source=Beta", "GET " + ERR_URL,
                       "User-Agent: " + gather.USER_AGENT,
                       "HTTPError", "403", "Forbidden", "…(+100 bytes)"):
            self.assertIn(needle, line)

    def test_url_error_line_marks_body_unavailable(self):
        exc = urllib.error.URLError(
            socket.gaierror("Name or service not known"))
        self.write_sources([("Gamma", URLERR_URL)])
        self.write_app_config("logging: true\n")
        self.install_fake_fetch({URLERR_URL: exc})
        # Sole source failed -> halt rule 1 (exit 4); the ERROR line lands anyway.
        self.assertEqual(self.run_gather(progress=False), 4)
        error_lines = [l for l in self.log_lines() if "ERROR gather" in l
                       and "phase=halt" not in l]
        self.assertEqual(len(error_lines), 1)
        line = error_lines[0]
        for needle in ("source=Gamma", "GET " + URLERR_URL,
                       "User-Agent: " + gather.USER_AGENT,
                       "URLError", "Name or service not known",
                       "body=<unavailable>"):
            self.assertIn(needle, line)

    def test_ok_line_fields_and_end_line(self):
        self.write_sources([("Alpha", GOOD_URL)])
        self.write_app_config("logging: true\n")
        self.install_fake_fetch({})
        self.assertEqual(self.run_gather(progress=False), 0)
        lines = self.log_lines()
        ok_lines = [l for l in lines if "status=ok" in l and
                    "phase=collect" in l]
        self.assertEqual(len(ok_lines), 1)
        for needle in ("source=Alpha", "status=ok", "feed=" + GOOD_URL,
                       "fetched=2", "in_window=2", "kept=2", "elapsed_ms="):
            self.assertIn(needle, ok_lines[0])
        self.assertRegex(ok_lines[0], r"elapsed_ms=\d+")
        end_lines = [l for l in lines if "INFO gather END" in l]
        self.assertEqual(len(end_lines), 1)
        for needle in ("END pool=2", "ok=1", "err=0", "elapsed_s=",
                       "pool_file=", "report_file="):
            self.assertIn(needle, end_lines[0])
        self.assertNotIn("skip", end_lines[0])  # the skipped status is gone
        report = json.loads(
            (self.data / "gather_report.json").read_text(encoding="utf-8"))
        self.assertIn("elapsed_ms", report["sources"][0])
        self.assertEqual(report["sources"][0]["status"], "ok")

    def test_start_line_fields_and_garbage_retention(self):
        self.write_sources([("Alpha", GOOD_URL)])
        self.write_app_config("logging: true\nlog_retention_days: banana\n")
        self.install_fake_fetch({})
        self.assertEqual(self.run_gather(progress=False), 0)
        start_lines = [l for l in self.log_lines() if "INFO gather START" in l]
        self.assertEqual(len(start_lines), 1)
        for needle in ("window_start=", "hours=72.0", "force_full=False",
                       "sources=1", "sources_yaml=", "log_file=",
                       "retention_days=7", "logging=True"):
            self.assertIn(needle, start_lines[0])

    def test_per_source_result_is_logged_at_completion(self):
        """Live-run requirement: a source's result reaches the log the moment
        it finishes (phase=fetch), ahead of the post-dedupe summary
        (phase=collect), so one hung feed cannot hide finished results."""
        self.write_sources([("Alpha", GOOD_URL),
                            ("Beta", "https://beta.example.com/other.xml")])
        self.write_app_config("logging: true\n")
        self.install_fake_fetch({})
        self.assertEqual(self.run_gather(progress=False), 0)
        lines = self.log_lines()
        fetch = [i for i, l in enumerate(lines) if "phase=fetch" in l]
        collect = [i for i, l in enumerate(lines) if "phase=collect" in l]
        self.assertEqual((len(fetch), len(collect)), (2, 2))
        self.assertLess(max(fetch), min(collect))
        for i in fetch:
            for needle in ("source=", "status=", "feed=", "fetched=",
                           "elapsed_ms="):
                self.assertIn(needle, lines[i])
            self.assertNotIn("in_window=", lines[i])

    def test_no_feed_source_logs_error_line_without_request(self):
        """`feed: null` is a failure, not a skip: an ERROR line that carries no
        GET/URL (nothing was requested) plus status=error in the report."""
        self.write_sources([("Alpha", GOOD_URL), ("Quiet", None)])
        self.write_app_config("logging: true\n")
        calls = []

        def spy(url):
            calls.append(url)
            return GOOD_RSS.encode("utf-8")

        gather.fetch_feed = spy
        self.assertEqual(self.run_gather(progress=False), 0)
        error_lines = [l for l in self.log_lines() if "ERROR gather" in l]
        self.assertEqual(len(error_lines), 1)
        line = error_lines[0]
        self.assertIn("source=Quiet no-feed elapsed_ms=", line)
        self.assertIn("no feed configured for source Quiet", line)
        self.assertNotIn("GET ", line)  # no request was ever made
        self.assertEqual(calls, [GOOD_URL])
        report = json.loads((self.data / "gather_report.json")
                            .read_text(encoding="utf-8"))
        quiet = [s for s in report["sources"] if s["name"] == "Quiet"][0]
        self.assertEqual(quiet["status"], "error")
        self.assertEqual(quiet["count"], 0)
        self.assertTrue(quiet["error"].startswith("no feed configured"))
        self.assertIsNone(quiet["feed"])
        self.assertIn("END pool=2 ok=1 err=1",
                      [l for l in self.log_lines()
                       if "INFO gather END" in l][0])

    def test_cve_source_logs_cve_counts_not_window_or_kept(self):
        """The NVD API line reports the dataset's own counters and never the
        article path's in_window=/kept= (its records skip that pipeline)."""
        self.write_sources([("Alpha", GOOD_URL),
                            ("NVD CVEs", gather.NVD_API_MARKER)])
        self.write_app_config("logging: true\n")
        self.install_fake_fetch({})
        vulns = [{"cve": {
            "id": "CVE-2026-1234",
            "published": gather.iso_utc(NOW - timedelta(hours=3)),
            "descriptions": [{"lang": "en", "value": "Router rce"}],
            "metrics": {"cvssMetricV31": [{"primary": True, "cvssData": {
                "baseScore": 9.8, "baseSeverity": "critical"}}]},
        }}]
        gather.fetch_nvd_api = lambda url, start_dt, now_dt: list(vulns)
        self.assertEqual(self.run_gather(progress=False), 0)
        lines = self.log_lines()
        fetch = [l for l in lines if "phase=fetch" in l]
        collect = [l for l in lines if "phase=collect" in l]
        self.assertEqual((len(fetch), len(collect)), (2, 2))
        nvd_collect = [l for l in collect if "source=NVD CVEs" in l]
        self.assertEqual(len(nvd_collect), 1)
        for needle in ("status=ok", "fetched=1", "cves_written=1",
                       "cves_deduped=0", "elapsed_ms="):
            self.assertIn(needle, nvd_collect[0])
        self.assertNotIn("in_window=", nvd_collect[0])
        self.assertNotIn("kept=", nvd_collect[0])
        self.assertIn("END pool=2 ok=2 err=0",
                      [l for l in lines if "INFO gather END" in l][0])
        # the CVE went to the dataset, the article to the pool
        store = json.loads((self.data / "cves.json").read_text(encoding="utf-8"))
        self.assertEqual(list(store["cves"]), ["CVE-2026-1234"])
        self.assertEqual(store["cves"]["CVE-2026-1234"]["cvss"],
                         {"score": 9.8, "severity": "CRITICAL"})


class TestProgressOutput(RunFixture):
    """stderr gets the [n/total] progress lines; stdout keeps the legacy
    per-source table + POOL summary unchanged."""

    def setUp(self):
        super().setUp()
        self.write_sources([
            ("Alpha", GOOD_URL),           # ok
            ("Beta", ERR_URL),             # HTTPError
            ("Delta", None),               # feed: null -> error (never skipped)
        ])
        self.write_app_config("logging: true\n")
        exc = urllib.error.HTTPError(ERR_URL, 403, "Forbidden", {},
                                     io.BytesIO(b"blocked"))
        self.install_fake_fetch({ERR_URL: exc})

    def test_progress_lines_on_stderr_stdout_legacy_table(self):
        self.assertEqual(self.run_gather(progress=True), 0)
        err_lines = self.err.getvalue().splitlines()
        # start line + one line per completed source, nothing else
        self.assertEqual(len(err_lines), 4)
        self.assertTrue(err_lines[0].startswith("[0/3]"))
        self.assertIn("ok=0 err=0", err_lines[0])
        self.assertTrue(err_lines[0].endswith("last=- eta=-"))
        for l in err_lines:
            self.assertIn("ok=", l)
            self.assertIn("err=", l)
            self.assertIn("last=", l)
        final = err_lines[3]
        self.assertTrue(final.startswith("[3/3]"))
        self.assertIn("ok=1 err=2", final)  # Delta's null feed is an error
        self.assertIn("done in", final)
        self.assertIn("eta=", err_lines[1])
        # never \r-overwritten, every line newline-terminated
        self.assertNotIn("\r", self.err.getvalue())
        self.assertTrue(self.err.getvalue().endswith("\n"))

        out = self.out.getvalue()
        for needle in ("Alpha", "ok", "Beta", "error", "Delta",
                       "no feed configured for source Delta",
                       "POOL: 2 articles from 1/3 sources"):
            self.assertIn(needle, out)
        self.assertNotIn("skip", out)  # the skipped status is gone
        # progress must not leak into stdout
        self.assertNotIn("[0/3]", out)
        self.assertNotIn("done in", out)

    def test_progress_false_suppresses_stderr(self):
        self.assertEqual(self.run_gather(progress=False), 0)
        self.assertNotIn("[0/3]", self.err.getvalue())
        self.assertNotIn("done in", self.err.getvalue())
        # stdout table unaffected by the flag
        self.assertIn("POOL: 2 articles from 1/3 sources", self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
