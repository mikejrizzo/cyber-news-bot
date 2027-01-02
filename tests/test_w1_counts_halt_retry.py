"""SPEC_W1: CVE-source item counts in the SOURCES LIST widget, gather halt
rules (exit 4 all sources failed / exit 5 no report material), and the
one-shot NVD retry.

Everything runs offline: fetch_feed/fetch_nvd_api are monkeypatched, gather
runs against temp dirs, and NVD_RETRY_DELAY_S is pinned to 0 so a retry never
really sleeps.
"""
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import bot  # noqa: E402
import gather  # noqa: E402
import logutil  # noqa: E402
import page_shell  # noqa: E402

CTX = timezone(timedelta(hours=-5))
NOW = datetime(2026, 12, 28, 15, 30, 0, tzinfo=CTX)
TODAY = NOW.strftime("%Y-%m-%d")
POOL_URL = "https://alpha.example.com/rss"
NVD_URL = gather.NVD_API_MARKER + "&base=https%3A%2F%2Fservices.nvd.nist.gov"


def rss(items):
    """items: (title, url, published dt) -> RSS 2.0 bytes."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<rss version="2.0"><channel><title>Alpha</title>']
    for title, url, dt in items:
        parts.append(
            "<item><title>{}</title><link>{}</link><pubDate>{}</pubDate>"
            "<description>d</description></item>".format(
                title, url, dt.isoformat()))
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


def nvd_vuln(cve_id, published):
    return {"cve": {"id": cve_id, "published": published.isoformat(),
                    "descriptions": [{"value": "d", "lang": "en"}]}}


def http_error(code, body=b"overloaded"):
    return urllib.error.HTTPError(
        "https://services.nvd.nist.gov/rest/json/cves/2.0", code, "err", {},
        io.BytesIO(body))


# ------------------------------------------------- SOURCES LIST CVE counting
class WidgetCveCounts(unittest.TestCase):
    """A CVE-native source counts the day's CVE records, not pool articles."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.pool = self.root / "articles_pool.json"
        self.pool.write_text(json.dumps({"articles": [
            {"id": "a001", "source": "Alphasec", "title": "T1",
             "url": "https://a.example.com/1",
             "published": "2026-12-28T08:00:00+00:00"},
            {"id": "a002", "source": "Alphasec", "title": "T2",
             "url": "https://a.example.com/2",
             "published": "2026-12-28T09:00:00+00:00"},
            {"id": "a003", "source": "The Hacker News", "title": "T3",
             "url": "https://t.example.com/3",
             "published": "2026-12-28T10:00:00+00:00"},
        ]}), encoding="utf-8")
        self.sources_yaml = self.root / "sources.yaml"
        self.sources_yaml.write_text(
            "sources:\n"
            "  news_sites:\n"
            "    - name: Alphasec\n"
            "      url: https://a.example.com\n"
            "      feed: https://a.example.com/rss\n"
            "    - name: The Hacker News\n"
            "      url: https://t.example.com\n"
            "      feed: https://t.example.com/rss\n"
            "  authorities:\n"
            "    - name: NVD CVEs\n"
            "      url: https://nvd.nist.gov\n"
            "      feed: {}\n".format(NVD_URL),
            encoding="utf-8")
        self.report = self.root / "gather_report.json"
        self.report.write_text(json.dumps({"sources": [
            {"name": "Alphasec", "status": "ok"},
            {"name": "The Hacker News", "status": "ok"},
            {"name": "NVD CVEs", "status": "error"},
        ]}), encoding="utf-8")
        self.cves = self.root / "cves.json"

    def rows(self):
        return bot.collect_sources_data(
            pool_path=str(self.pool),
            sources_yaml_path=str(self.sources_yaml),
            gather_report_path=str(self.report),
            cves_path=str(self.cves))

    def by_name(self, rows):
        return {r["name"]: r for r in rows}

    def write_cves(self, ids):
        self.cves.write_text(json.dumps(
            {"cve_date": TODAY, "updated": "x",
             "cves": {i: {"id": i} for i in ids}}), encoding="utf-8")

    def test_cve_source_counts_the_day_cve_store(self):
        self.write_cves(["CVE-2026-0001", "CVE-2026-0002", "CVE-2026-0003"])
        row = self.by_name(self.rows())["NVD CVEs"]
        self.assertEqual(row["count"], 3)
        self.assertEqual(row["category"], "authorities")

    def test_news_source_counts_are_unchanged(self):
        self.write_cves(["CVE-2026-0001"])
        rows = self.by_name(self.rows())
        self.assertEqual(rows["Alphasec"]["count"], 2)
        self.assertEqual(rows["The Hacker News"]["count"], 1)

    def test_missing_cve_file_counts_zero(self):
        self.assertEqual(self.by_name(self.rows())["NVD CVEs"]["count"], 0)

    def test_malformed_cve_file_counts_zero_and_never_raises(self):
        self.cves.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.by_name(self.rows())["NVD CVEs"]["count"], 0)
        self.cves.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
        self.assertEqual(self.by_name(self.rows())["NVD CVEs"]["count"], 0)

    def test_failed_cve_source_still_renders_its_row(self):
        rows = self.by_name(self.rows())
        self.assertEqual(rows["NVD CVEs"]["status"], "Failed")
        self.assertEqual(rows["NVD CVEs"]["count"], 0)


class WidgetHeader(unittest.TestCase):
    def test_panel_header_relabelled_items(self):
        self.assertIn(">Items<", page_shell.SOURCES_WIDGET_HTML)
        self.assertNotIn(">Articles<", page_shell.SOURCES_WIDGET_HTML)


# ------------------------------------------------------------- halt rules
class HaltRunFixture(unittest.TestCase):
    """Temp dirs + swappable fakes; run_gather() drives gather.run for real."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.logs = self.root / "logs"
        self.src_yaml = self.root / "sources.yaml"
        self.app_yaml = self.root / "config.yaml"
        self.app_yaml.write_text("logging: true\nlog_retention_days: 7\n",
                                 encoding="utf-8")
        self.out = io.StringIO()
        self.err = io.StringIO()
        self._old_fetch = gather.fetch_feed
        self._old_nvd = gather.fetch_nvd_api
        self._old_delay = gather.NVD_RETRY_DELAY_S
        self.addCleanup(setattr, gather, "fetch_feed", self._old_fetch)
        self.addCleanup(setattr, gather, "fetch_nvd_api", self._old_nvd)
        self.addCleanup(setattr, gather, "NVD_RETRY_DELAY_S", self._old_delay)
        gather.NVD_RETRY_DELAY_S = 0
        self.feed_items = [("Today story", "https://alpha.example.com/t1",
                            NOW - timedelta(hours=4))]
        self.nvd_vulns = [nvd_vuln("CVE-2026-1000", NOW - timedelta(hours=2))]
        gather.fetch_feed = lambda url: rss(self.feed_items)
        gather.fetch_nvd_api = lambda url, s, n: list(self.nvd_vulns)

    def write_sources(self, entries):
        """entries: (name, feed_url_or_None)."""
        lines = ["sources:", "  news_sites:"]
        for name, feed in entries:
            lines.append("    - name: {}".format(name))
            lines.append("      url: https://{}".format(
                name.lower().replace(" ", "-")))
            lines.append("      feed: {}".format(feed if feed else "null"))
        self.src_yaml.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_gather(self, **kw):
        with redirect_stdout(self.out), redirect_stderr(self.err):
            return gather.run(config_path=str(self.src_yaml), now_dt=NOW,
                              data_dir=self.data,
                              state_path=self.data / ".state.json",
                              seen_path=self.data / "seen_urls.json",
                              app_config_path=str(self.app_yaml), logs_dir=self.logs,
                              progress=False, **kw)

    def log_lines(self):
        text = "\n".join(p.read_text(encoding="utf-8")
                         for p in sorted(self.logs.glob("*.log")))
        return [l for l in text.splitlines() if l]

    def stdout(self):
        return self.out.getvalue()

    def data_files(self):
        return sorted(p.name for p in self.data.iterdir())


class TestHaltAllSourcesFailed(HaltRunFixture):
    def test_every_source_failing_halts_with_exit_4(self):
        self.write_sources([("Alpha", POOL_URL),
                            ("Bravo", "https://bravo.example.com/rss")])

        def dead(url):
            raise urllib.error.URLError("no route to host")

        gather.fetch_feed = dead
        self.assertEqual(self.run_gather(), 4)
        # Only gather_report.json lands: no pool, state, seen list or CVE store.
        self.assertEqual(self.data_files(), ["gather_report.json"])
        lines = self.log_lines()
        self.assertIn("ERROR gather source=Alpha GET {} User-Agent: {}"
                      .format(POOL_URL, gather.USER_AGENT), "\n".join(lines))
        halt = [l for l in lines if "phase=halt" in l]
        self.assertEqual(len(halt), 1)
        self.assertIn("ERROR", halt[0])
        self.assertIn("HALT reason=all_sources_failed", halt[0])
        self.assertIn("exit=4", [l for l in lines if " END " in l][0])
        out = self.stdout()
        self.assertIn("Alpha", out)  # the per-source table still prints
        self.assertIn("POOL: 0 articles from 0/2 sources", out)
        self.assertIn("HALT: all_sources_failed", out)
        report = json.loads((self.data / "gather_report.json")
                            .read_text(encoding="utf-8"))
        self.assertEqual([s["status"] for s in report["sources"]],
                         ["error", "error"])


class TestHaltNoReportMaterial(HaltRunFixture):
    def test_fresh_day_with_nothing_publishable_halts_with_exit_5(self):
        # Nothing in the window and no CVE source -> nothing to publish.
        self.write_sources([("Alpha", POOL_URL)])
        self.feed_items = [("Old story", "https://alpha.example.com/o1",
                            NOW - timedelta(days=10))]
        self.assertEqual(self.run_gather(), 5)
        self.assertEqual(self.data_files(), ["gather_report.json"])
        halt = [l for l in self.log_lines() if "phase=halt" in l]
        self.assertEqual(len(halt), 1)
        self.assertIn("HALT reason=no_report_material", halt[0])
        self.assertIn("exit=5",
                      [l for l in self.log_lines() if " END " in l][0])
        self.assertIn("HALT: no_report_material", self.stdout())

    def test_same_day_append_with_nothing_new_is_not_a_halt(self):
        # The morning run already published today; an afternoon run that finds
        # nothing new still rebuilds the same report (pool non-empty).
        self.write_sources([("Alpha", POOL_URL)])
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "articles_pool.json").write_text(json.dumps(
            {"articles": [{"id": "a001", "source": "Alpha", "title": "T",
                           "url": "https://alpha.example.com/x",
                           "published": NOW.isoformat(),
                           "date_added": NOW.isoformat()}]}), encoding="utf-8")
        (self.data / ".state.json").write_text(json.dumps(
            {"last_successful_run": NOW.isoformat(), "last_run_date": TODAY,
             "last_run_mode": "same-day-append"}), encoding="utf-8")
        (self.data / "seen_urls.json").write_text(
            json.dumps(["https://alpha.example.com/x"]), encoding="utf-8")
        self.assertEqual(self.run_gather(), 0)
        self.assertIn("a001", [a["id"] for a in json.loads(
            (self.data / "articles_pool.json").read_text(
                encoding="utf-8"))["articles"]])
        self.assertNotIn("HALT", self.stdout())

    def test_empty_pool_with_nonempty_cve_store_is_not_a_halt(self):
        # CVE-only day: the CVE card is report material without any article.
        self.write_sources([("Alpha", POOL_URL), ("NVD CVEs", NVD_URL)])
        self.feed_items = []
        self.assertEqual(self.run_gather(), 0)
        self.assertIn("articles_pool.json", self.data_files())
        cves = json.loads((self.data / "cves.json").read_text(encoding="utf-8"))
        self.assertEqual(list(cves["cves"]), ["CVE-2026-1000"])
        self.assertNotIn("HALT", self.stdout())

    def test_halt_rules_also_apply_under_keep_state(self):
        # --keep-state never reaches the merge/write block, so the halt rules
        # must be evaluated before it — and must still write no data files.
        self.write_sources([("Alpha", POOL_URL)])

        def dead(url):
            raise urllib.error.URLError("no route to host")

        gather.fetch_feed = dead
        self.assertEqual(self.run_gather(keep_state=True), 4)
        self.assertEqual(self.data_files(), ["gather_report.json"])

    def test_normal_run_reports_exit_zero_on_the_end_line(self):
        self.write_sources([("Alpha", POOL_URL)])
        self.assertEqual(self.run_gather(), 0)
        end = [l for l in self.log_lines() if " END " in l][0]
        self.assertIn("exit=0", end)
        self.assertIn("POOL: 1 articles from 1/1 sources", self.stdout())


# ------------------------------------------------------------- NVD retry
class TestNvdRetry(unittest.TestCase):
    """One automatic retry for a transient NVD failure, one line of WARNING."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.logs = Path(self._tmp.name) / "logs"
        self._old_nvd = gather.fetch_nvd_api
        self._old_delay = gather.NVD_RETRY_DELAY_S
        self.addCleanup(setattr, gather, "fetch_nvd_api", self._old_nvd)
        self.addCleanup(setattr, gather, "NVD_RETRY_DELAY_S", self._old_delay)
        gather.NVD_RETRY_DELAY_S = 0
        self.logger = logutil.GatherLogger(self.logs, True)
        self.payload = [nvd_vuln("CVE-2026-1000", NOW)]

    def drive(self, responses):
        """responses: per-call payload or exception (last one repeats)."""
        calls = {"n": 0}

        def fake(url, start_dt, now_dt):
            i = calls["n"]
            calls["n"] += 1
            resp = responses[min(i, len(responses) - 1)]
            if isinstance(resp, Exception):
                raise resp
            return list(resp)

        gather.fetch_nvd_api = fake
        started = time.monotonic()
        status, count, records, error = gather.fetch_source(
            "NVD CVEs", NVD_URL, NOW, NOW - timedelta(hours=24), self.logger)
        return {"status": status, "count": count, "records": records,
                "error": error, "calls": calls["n"],
                "elapsed": time.monotonic() - started}

    def log_lines(self):
        text = "\n".join(p.read_text(encoding="utf-8")
                         for p in sorted(self.logs.glob("*.log")))
        return [l for l in text.splitlines() if l]

    def test_retryable_503_then_success_retries_once_and_logs(self):
        got = self.drive([http_error(503), self.payload])
        self.assertEqual(got["status"], "ok")
        self.assertEqual(got["count"], 1)
        self.assertEqual(got["calls"], 2)
        self.assertLess(got["elapsed"], 2.0)  # the fixed delay is patched to 0
        lines = self.log_lines()
        warns = [l for l in lines if "WARNING" in l]
        self.assertEqual(len(warns), 1)
        self.assertIn("gather source=NVD CVEs phase=fetch retry=1", warns[0])
        self.assertIn("delay_s=0", warns[0])
        self.assertIn("HTTPError: 503", warns[0])
        self.assertEqual(len([l for l in lines if "retried=1" in l]), 1)
        self.assertFalse([l for l in lines if "ERROR" in l])

    def test_transport_error_then_success_also_retries(self):
        got = self.drive([urllib.error.URLError("Connection reset by peer"),
                          self.payload])
        self.assertEqual(got["status"], "ok")
        self.assertEqual(got["calls"], 2)
        self.assertEqual(len([l for l in self.log_lines() if "retried=1" in l]),
                         1)

    def test_socket_timeout_then_success_also_retries(self):
        got = self.drive([socket.timeout("timed out"), self.payload])
        self.assertEqual(got["status"], "ok")
        self.assertEqual(got["calls"], 2)

    def test_second_failure_takes_the_normal_error_path(self):
        got = self.drive([http_error(503), http_error(504)])
        self.assertEqual(got["status"], "error")
        self.assertEqual(got["count"], 0)
        self.assertEqual(got["calls"], 2)  # exactly one retry, never a loop
        self.assertIn("HTTPError: 504", got["error"])
        lines = self.log_lines()
        # The retry WARNING is the only line fetch_source writes; the single
        # ERROR line belongs to the caller (asserted in the run-level test).
        self.assertEqual(len([l for l in lines if "WARNING" in l]), 1)
        self.assertFalse([l for l in lines if "ERROR" in l])
        self.assertFalse([l for l in lines if "retried=1" in l])

    def test_nonretryable_http_error_never_retries(self):
        got = self.drive([http_error(400)])
        self.assertEqual(got["status"], "error")
        self.assertEqual(got["calls"], 1)
        self.assertFalse([l for l in self.log_lines() if "WARNING" in l])

    def test_bad_payload_never_retries(self):
        got = self.drive([ValueError("NVD API: invalid JSON")])
        self.assertEqual(got["status"], "error")
        self.assertEqual(got["calls"], 1)
        self.assertFalse([l for l in self.log_lines() if "WARNING" in l])


class TestNvdRetryInRun(HaltRunFixture):
    def test_retried_and_failed_source_logs_exactly_one_error_line(self):
        self.write_sources([("Alpha", POOL_URL), ("NVD CVEs", NVD_URL)])
        calls = {"n": 0}

        def flaky(url, start_dt, now_dt):
            calls["n"] += 1
            raise http_error(503)

        gather.fetch_nvd_api = flaky
        self.assertEqual(self.run_gather(), 0)  # the article keeps it publishable
        self.assertEqual(calls["n"], 2)
        lines = self.log_lines()
        errors = [l for l in lines if "ERROR" in l and "source=NVD CVEs" in l]
        self.assertEqual(len(errors), 1)
        self.assertIn("HTTPError: 503", errors[0])
        self.assertEqual(len([l for l in lines
                              if "WARNING" in l and "retry=1" in l]), 1)
        nvd_rows = [s for s in json.loads(
            (self.data / "gather_report.json").read_text(
                encoding="utf-8"))["sources"] if s["name"] == "NVD CVEs"]
        self.assertEqual(nvd_rows[0]["status"], "error")


if __name__ == "__main__":
    unittest.main()
