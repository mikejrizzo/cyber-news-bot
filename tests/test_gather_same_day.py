"""Same-day multi-run auto-append: pool merge with id stability, window
clamp to local midnight, pool_date state, seen/keep-state policy — plus the
day-scoped CVE dataset (data/cves.json) the NVD API source writes into the
same data_dir.

Drives gather.run() with temp data_dir/state_path/seen_path/logs_dir, an
injected now_dt and a monkeypatched gather.fetch_feed — no network, never
the real repo dirs (mirrors tests/test_gather_logging.py).
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import gather

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
# Everything below derives from NOW's LOCAL day so the suite is tz-agnostic.
LOCAL_TODAY = NOW.astimezone().strftime("%Y-%m-%d")
YESTERDAY = (NOW.astimezone() - timedelta(days=1)).strftime("%Y-%m-%d")
LOCAL_MIDNIGHT = NOW.astimezone().replace(hour=0, minute=0, second=0,
                                          microsecond=0)
FEED_URL = "https://alpha.example.com/feed/"


def iso(dt):
    return gather.iso_utc(dt)


def rss(items):
    """items: [(title, url, published_dt)] -> RSS 2.0 bytes (ISO pubDates)."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<rss version="2.0"><channel><title>Alpha</title>']
    for title, url, dt in items:
        parts.append(
            "<item><title>{}</title><link>{}</link><pubDate>{}</pubDate>"
            "<description>d</description></item>".format(title, url, iso(dt)))
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


# Feed scenarios (published relative to local midnight / NOW).
PREV_DAY = ("Prev day story", "https://alpha.example.com/p1",
            LOCAL_MIDNIGHT - timedelta(hours=6))
TODAY_A = ("Today story A", "https://alpha.example.com/t1",
           NOW - timedelta(hours=4))
TODAY_B = ("Today story B", "https://alpha.example.com/t2",
           NOW - timedelta(hours=5))
NEW_LATE = ("Late breaker", "https://alpha.example.com/n1",
            NOW - timedelta(hours=1))
NEW_LATER = ("Later breaker", "https://alpha.example.com/n2",
             NOW - timedelta(hours=2))
# Between the default overlap start and local midnight: within the state
# window, but must be dropped by the same-day midnight clamp.
GAP = ("Yesterday evening", "https://alpha.example.com/gap",
       LOCAL_MIDNIGHT - timedelta(hours=2))


class SameDayFixture(unittest.TestCase):
    """Temp dirs + swappable fake feed; run() is driven with fixed NOW."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp",
                                                prefix="gather_sameday_")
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
        self._old_retry_delay = gather.NVD_RETRY_DELAY_S
        self.addCleanup(setattr, gather, "NVD_RETRY_DELAY_S",
                        self._old_retry_delay)
        gather.NVD_RETRY_DELAY_S = 0  # NVD retry path must never really sleep
        lines = ["sources:", "  news_sites:",
                 '    - name: "Alpha"',
                 '      url: "https://alpha.example.com"',
                 '      feed: "{}"'.format(FEED_URL)]
        self.src_yaml.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.write_app_config("logging: false\n")
        self.feed_items = []
        gather.fetch_feed = lambda url: rss(self.feed_items)

    def write_app_config(self, text):
        self.app_yaml.write_text(text, encoding="utf-8")

    def run_gather(self, force_full=False, keep_state=False):
        with contextlib.redirect_stdout(self.out), \
                contextlib.redirect_stderr(self.err):
            return gather.run(
                config_path=str(self.src_yaml), now_dt=NOW,
                data_dir=self.data, state_path=self.data / ".state.json",
                seen_path=self.data / "seen_urls.json",
                app_config_path=str(self.app_yaml), logs_dir=self.logs,
                progress=False, force_full=force_full,
                keep_state=keep_state, now_fn=lambda: NOW)

    def pool(self):
        return json.loads((self.data / "articles_pool.json")
                          .read_text(encoding="utf-8"))

    def pool_entries(self):
        return self.pool()["articles"]

    def pool_urls(self):
        return [a["url"] for a in self.pool_entries()]

    def pool_ids(self):
        return [a["id"] for a in self.pool_entries()]

    def report(self):
        return json.loads((self.data / "gather_report.json")
                          .read_text(encoding="utf-8"))

    def state(self):
        return json.loads((self.data / ".state.json")
                          .read_text(encoding="utf-8"))

    def seen(self):
        return json.loads((self.data / "seen_urls.json")
                          .read_text(encoding="utf-8"))

    def seed_morning_run(self):
        """Simulate an earlier same-day run by writing pool + state by hand
        (last_successful_run 24h ago so the default overlap reaches the
        pre-midnight GAP article)."""
        self.data.mkdir(parents=True, exist_ok=True)
        entry = {"id": "a001", "source": "Alpha", "title": "Morning story",
                 "url": "https://alpha.example.com/e1",
                 "published": iso(NOW - timedelta(hours=6)),
                 "summary": "morning"}
        (self.data / "articles_pool.json").write_text(
            json.dumps({"generated_at": iso(NOW - timedelta(hours=6)),
                        "articles": [entry]}, indent=2) + "\n",
            encoding="utf-8")
        (self.data / ".state.json").write_text(
            json.dumps({"last_successful_run": iso(NOW - timedelta(hours=24)),
                        "last_run_pool_size": 1,
                        "pool_date": LOCAL_TODAY}, indent=2) + "\n",
            encoding="utf-8")

    # --- CVE dataset plumbing ------------------------------------------------

    def cves(self):
        return json.loads((self.data / "cves.json").read_text(encoding="utf-8"))

    def cve_path(self):
        return self.data / "cves.json"

    def add_nvd_source(self, vulns=()):
        """Add the NVD API source to sources.yaml and stub fetch_nvd_api, so
        run() routes CVE records to cves.json instead of the pool."""
        self.nvd_vulns = list(vulns)
        lines = self.src_yaml.read_text(encoding="utf-8").rstrip("\n").split("\n")
        lines += ['    - name: "NVD CVEs"',
                  '      url: "https://nvd.nist.gov/vuln/cve-list"',
                  '      feed: "{}"'.format(gather.NVD_API_MARKER)]
        self.src_yaml.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._old_nvd_fetch = gather.fetch_nvd_api
        self.addCleanup(setattr, gather, "fetch_nvd_api", self._old_nvd_fetch)
        gather.fetch_nvd_api = lambda url, start_dt, now_dt: list(self.nvd_vulns)


def nvd_vuln(cve_id, published_dt):
    """Minimal NVD API vulnerability entry in the published-dataset shape."""
    return {"cve": {
        "id": cve_id,
        "published": iso(published_dt),
        "lastModified": iso(published_dt),
        "descriptions": [{"lang": "en", "value": "{} story".format(cve_id)}],
    }}


class TestSameDayAppend(SameDayFixture):
    def test_existing_entries_kept_byte_identical_new_appended(self):
        # (a) morning run: fresh pool of two articles.
        self.feed_items = [PREV_DAY, TODAY_A]
        self.assertEqual(self.run_gather(), 0)
        morning = self.pool_entries()
        self.assertEqual(self.pool_ids(), ["a001", "a002"])
        # afternoon same-day run adds one story.
        self.feed_items = [PREV_DAY, TODAY_A, NEW_LATE]
        self.assertEqual(self.run_gather(), 0)
        merged = self.pool_entries()
        # existing entries untouched: same dicts, same ids, same positions.
        for old, kept in zip(morning, merged[:2]):
            self.assertEqual(json.dumps(old, sort_keys=True),
                             json.dumps(kept, sort_keys=True))
        # the new article is appended with a continuing id.
        self.assertEqual(merged[2]["url"], NEW_LATE[1])
        self.assertEqual(merged[2]["id"], "a003")
        report = self.report()
        self.assertEqual(report["mode"], "same-day-append")
        self.assertEqual(report["new_articles"], 1)
        self.assertIn("(1 new this run)", self.out.getvalue())

    def test_new_ids_continue_without_collisions(self):
        # (b) two same-day runs adding two new stories each.
        self.feed_items = [PREV_DAY, TODAY_A, TODAY_B]
        self.assertEqual(self.run_gather(), 0)
        self.assertEqual(self.pool_ids(), ["a001", "a002", "a003"])
        self.feed_items = [PREV_DAY, TODAY_A, TODAY_B, NEW_LATE, NEW_LATER]
        self.assertEqual(self.run_gather(), 0)
        ids = self.pool_ids()
        self.assertEqual(sorted(ids), ["a001", "a002", "a003", "a004",
                                       "a005"])  # no collisions, no reuse
        self.assertEqual(ids[:3], ["a001", "a002", "a003"])  # stable prefix
        # new entries continue the sequence, newest-new-article first.
        self.assertEqual(ids[3:], ["a004", "a005"])
        self.assertEqual(self.pool_entries()[3]["url"], NEW_LATE[1])
        self.assertEqual(self.pool_entries()[4]["url"], NEW_LATER[1])

    def test_seen_urls_not_readded_across_same_day_runs(self):
        # (d) feeds keep serving the morning articles; they must not re-enter.
        self.feed_items = [TODAY_A, TODAY_B]
        self.assertEqual(self.run_gather(), 0)
        self.feed_items = [TODAY_A, TODAY_B, NEW_LATE]
        self.assertEqual(self.run_gather(), 0)
        self.assertEqual(sorted(self.pool_urls()),
                         ["https://alpha.example.com/n1",
                          "https://alpha.example.com/t1",
                          "https://alpha.example.com/t2"])
        self.assertEqual(self.report()["new_articles"], 1)
        # third run with nothing new: pool unchanged, 0 new.
        self.feed_items = [TODAY_A, TODAY_B, NEW_LATE]
        self.assertEqual(self.run_gather(), 0)
        self.assertEqual(self.report()["new_articles"], 0)
        self.assertEqual(len(self.pool_entries()), 3)
        self.assertIn("(0 new this run)", self.out.getvalue())

    def test_pool_date_written_on_fresh_and_same_day_runs(self):
        # (g) pool_date on every successful non-keep-state run; the same-day
        # run's last_run_pool_size is the merged total.
        self.feed_items = [TODAY_A, TODAY_B]
        self.assertEqual(self.run_gather(), 0)
        st = self.state()
        self.assertEqual(st["pool_date"], LOCAL_TODAY)
        self.assertEqual(st["last_run_pool_size"], 2)
        self.feed_items = [TODAY_A, TODAY_B, NEW_LATE]
        self.assertEqual(self.run_gather(), 0)
        st = self.state()
        self.assertEqual(st["pool_date"], LOCAL_TODAY)
        self.assertEqual(st["last_run_pool_size"], 3)  # merged total
        self.assertEqual(st["last_successful_run"], iso(NOW))


class TestWindowClamp(SameDayFixture):
    def test_same_day_window_clamped_to_local_midnight(self):
        # (c) GAP is inside the state-based overlap (last run - 12h) but
        # before local midnight: the clamped window must drop it — and drop
        # it before dedupe, so it is not marked seen either.
        self.seed_morning_run()
        self.feed_items = [GAP, NEW_LATE]
        self.assertEqual(self.run_gather(), 0)
        self.assertEqual(self.report()["mode"], "same-day-append")
        self.assertEqual(self.pool_urls(),
                         ["https://alpha.example.com/e1",  # morning entry kept
                          NEW_LATE[1]])
        self.assertNotIn(GAP[1], self.seen())  # excluded before dedupe-marking
        # the report reflects the clamped (midnight -> now) window.
        expected_hours = round((NOW - LOCAL_MIDNIGHT).total_seconds() / 3600,
                               1)
        self.assertEqual(self.report()["lookback_hours"], expected_hours)


class TestFreshFallbacks(SameDayFixture):
    def test_pool_date_other_day_starts_fresh_with_new_ids(self):
        # (e) yesterday's pool_date -> no append, pool replaced, ids restart.
        self.feed_items = [TODAY_A, TODAY_B]
        self.assertEqual(self.run_gather(), 0)
        st_path = self.data / ".state.json"
        st = self.state()
        st["pool_date"] = YESTERDAY
        st_path.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")
        self.feed_items = [("Wave one", "https://alpha.example.com/w1",
                            NOW - timedelta(hours=1)),
                           ("Wave two", "https://alpha.example.com/w2",
                            NOW - timedelta(hours=2))]
        self.assertEqual(self.run_gather(), 0)
        self.assertEqual(self.report()["mode"], "fresh")
        self.assertEqual(self.pool_ids(), ["a001", "a002"])  # restart
        self.assertEqual(self.pool_urls(),
                         ["https://alpha.example.com/w1",
                          "https://alpha.example.com/w2"])
        self.assertNotIn("new this run", self.out.getvalue())
        self.assertEqual(self.state()["pool_date"], LOCAL_TODAY)

    def test_force_full_with_todays_pool_date_is_fresh_and_clears_seen(self):
        # (f) --force-full ignores same-day mode: fresh pool, seen cleared,
        # previously seen articles re-collectable, ids reassigned.
        self.feed_items = [TODAY_A, TODAY_B]
        self.assertEqual(self.run_gather(), 0)
        self.assertEqual(len(self.seen()), 2)
        self.feed_items = [TODAY_A, TODAY_B, NEW_LATE]
        self.assertEqual(self.run_gather(force_full=True), 0)
        self.assertEqual(self.report()["mode"], "fresh")
        self.assertEqual(self.pool_ids(), ["a001", "a002", "a003"])
        self.assertNotIn("new this run", self.out.getvalue())
        # seen was rebuilt from scratch: exactly this run's three URLs.
        self.assertEqual(len(self.seen()), 3)
        self.assertEqual(self.state()["pool_date"], LOCAL_TODAY)

    def test_keep_state_neither_merges_nor_writes_state_or_seen(self):
        # (h) exploratory run on a same-day state: standalone delta pool,
        # .state.json / seen_urls.json byte-identical afterwards.
        self.feed_items = [TODAY_A]
        self.assertEqual(self.run_gather(), 0)
        state_bytes = (self.data / ".state.json").read_bytes()
        seen_bytes = (self.data / "seen_urls.json").read_bytes()
        self.feed_items = [TODAY_A, TODAY_B]
        self.assertEqual(self.run_gather(keep_state=True), 0)
        # standalone delta: only the unseen story, ids restart (no merge).
        self.assertEqual(self.pool_urls(), [TODAY_B[1]])
        self.assertEqual(self.pool_ids(), ["a001"])
        self.assertEqual(self.report()["mode"], "fresh")
        self.assertNotIn("new this run", self.out.getvalue())
        self.assertEqual((self.data / ".state.json").read_bytes(),
                         state_bytes)
        self.assertEqual((self.data / "seen_urls.json").read_bytes(),
                         seen_bytes)


class TestCveDataset(SameDayFixture):
    """The NVD API source routes CVE records to data/cves.json in the same
    data_dir as the pool — never into the pool, never through dedupe."""

    def setUp(self):
        super().setUp()
        self.add_nvd_source()

    def nvd_row(self):
        rows = [s for s in self.report()["sources"] if s["name"] == "NVD CVEs"]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_cves_never_reach_the_pool(self):
        self.nvd_vulns = [nvd_vuln("CVE-2026-1000", NOW - timedelta(hours=2)),
                          nvd_vuln("CVE-2026-0001", NOW - timedelta(days=5))]
        self.feed_items = [TODAY_A]
        self.assertEqual(self.run_gather(), 0)
        # pool holds only the article source's story, ids unaffected by CVEs.
        self.assertEqual(self.pool_ids(), ["a001"])
        self.assertEqual(self.pool_urls(), [TODAY_A[1]])
        pool_text = (self.data / "articles_pool.json").read_text(encoding="utf-8")
        self.assertNotIn("CVE-2026", pool_text)
        store = self.cves()
        self.assertEqual(store["cve_date"], LOCAL_TODAY)
        self.assertEqual(store["updated"], iso(NOW))
        # only the in-window CVE lands (fresh run: 72h lookback)
        self.assertEqual(list(store["cves"]), ["CVE-2026-1000"])
        row = self.nvd_row()
        self.assertEqual((row["status"], row["count"], row["error"]),
                         ("ok", 1, None))
        self.assertIn("POOL: 1 articles from 1/2 sources", self.out.getvalue())
        # the CVE source contributes to cves.json, never to the pool count
        rows = [l for l in self.out.getvalue().splitlines()
                if l.startswith("NVD CVEs")]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].split(), ["NVD", "CVEs", "ok", "1"])

    def test_same_day_second_run_appends_and_keeps_existing(self):
        self.nvd_vulns = [nvd_vuln("CVE-2026-1000", NOW - timedelta(hours=5))]
        self.assertEqual(self.run_gather(), 0)
        first = self.cves()["cves"]["CVE-2026-1000"]
        self.nvd_vulns = [nvd_vuln("CVE-2026-1000", NOW - timedelta(hours=5)),
                          nvd_vuln("CVE-2026-2000", NOW - timedelta(hours=1))]
        self.assertEqual(self.run_gather(), 0)
        store = self.cves()
        self.assertEqual(sorted(store["cves"]), ["CVE-2026-1000", "CVE-2026-2000"])
        self.assertEqual(store["cves"]["CVE-2026-1000"], first)  # untouched
        self.assertEqual(store["cve_date"], LOCAL_TODAY)
        # the pool's own ids stayed stable across both runs
        self.assertEqual(self.report()["mode"], "same-day-append")

    def test_store_from_another_day_starts_fresh(self):
        self.nvd_vulns = [nvd_vuln("CVE-2026-1000", NOW - timedelta(hours=2))]
        self.data.mkdir(parents=True, exist_ok=True)
        self.cve_path().write_text(json.dumps(
            {"cve_date": YESTERDAY, "updated": "2026-12-27T23:00:00+00:00",
             "cves": {"CVE-2026-0001": {"id": "CVE-2026-0001"}}},
            indent=2), encoding="utf-8")
        self.assertEqual(self.run_gather(), 0)
        store = self.cves()
        self.assertEqual(store["cve_date"], LOCAL_TODAY)
        self.assertEqual(list(store["cves"]), ["CVE-2026-1000"])

    def test_keep_state_writes_nothing(self):
        self.nvd_vulns = [nvd_vuln("CVE-2026-1000", NOW - timedelta(hours=2))]
        self.assertEqual(self.run_gather(keep_state=True), 0)
        self.assertFalse(self.cve_path().exists())
        # an existing store survives an exploratory run byte-for-byte
        gather.save_cves(self.cve_path(), {"cve_date": LOCAL_TODAY,
                                           "updated": "old", "cves": {}})
        before = self.cve_path().read_bytes()
        self.assertEqual(self.run_gather(keep_state=True), 0)
        self.assertEqual(self.cve_path().read_bytes(), before)
        self.assertIn("cves.json not written", self.err.getvalue())

    def test_force_full_rebuilds_the_day_store(self):
        self.nvd_vulns = [nvd_vuln("CVE-2026-1000", NOW - timedelta(hours=2))]
        self.data.mkdir(parents=True, exist_ok=True)
        self.cve_path().write_text(json.dumps(
            {"cve_date": LOCAL_TODAY, "updated": "earlier", "cves": {
                "CVE-2026-0001": {"id": "CVE-2026-0001"}}}, indent=2),
            encoding="utf-8")
        self.assertEqual(self.run_gather(force_full=True), 0)
        self.assertEqual(list(self.cves()["cves"]), ["CVE-2026-1000"])

    def test_failed_cve_fetch_still_owns_the_day_store(self):
        """A failed CVE fetch writes no records but still owns the day store
        (fresh and empty), and the error surfaces in gather_report.json."""
        def boom(url, start_dt, now_dt):
            raise urllib.error.URLError("HTTP 504: Gateway Timeout")

        gather.fetch_nvd_api = boom
        # One article keeps the run publishable material: with an empty pool
        # AND an empty CVE store the halt rules would exit 5 before cves.json
        # is ever written, and this test is about day-store ownership instead.
        self.feed_items = [TODAY_A]
        self.assertEqual(self.run_gather(), 0)
        row = self.nvd_row()
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["count"], 0)
        self.assertIn("HTTP 504", row["error"])
        store = self.cves()
        self.assertEqual(store["cve_date"], LOCAL_TODAY)
        self.assertEqual(store["cves"], {})


class TestPoolHelpers(unittest.TestCase):
    """merge_pool id continuation and load_pool shape validation."""

    def _art(self, url, hours_ago=1):
        return {"source": "S", "title": url, "url": url,
                "published": iso(NOW - timedelta(hours=hours_ago)),
                "summary": ""}

    def test_assign_ids_start_id(self):
        out = gather.assign_ids([self._art("https://e.com/b", 2),
                                 self._art("https://e.com/a", 1)],
                                start_id=5)
        self.assertEqual([a["id"] for a in out], ["a005", "a006"])
        self.assertEqual(out[0]["url"], "https://e.com/a")  # newest first

    def test_merge_pool_continues_after_highest_numeric_id(self):
        existing = [{"id": "a003", "url": "https://e.com/x"},
                    {"id": "b7", "url": "https://e.com/y"}]  # odd id ignored
        merged = gather.merge_pool(existing, [self._art("https://e.com/n")])
        self.assertEqual([a["id"] for a in merged], ["a003", "b7", "a004"])
        self.assertEqual(merged[0], existing[0])  # kept as-is
        # four-digit continuation past a999
        wide = gather.merge_pool([{"id": "a999", "url": "u"}],
                                 [self._art("https://e.com/n")])
        self.assertEqual(wide[1]["id"], "a1000")

    def test_merge_pool_empty_existing_starts_at_a001(self):
        merged = gather.merge_pool([], [self._art("https://e.com/n")])
        self.assertEqual([a["id"] for a in merged], ["a001"])

    def test_load_pool_valid_missing_and_malformed(self):
        with tempfile.TemporaryDirectory(dir="/tmp",
                                         prefix="gather_sameday_") as tmp:
            path = Path(tmp) / "articles_pool.json"
            good = {"generated_at": iso(NOW),
                    "articles": [{"id": "a001", "source": "S", "title": "t",
                                  "url": "u", "published": None,
                                  "summary": ""}]}
            path.write_text(json.dumps(good), encoding="utf-8")
            self.assertEqual(gather.load_pool(path), good["articles"])
            self.assertIsNone(gather.load_pool(Path(tmp) / "missing.json"))
            path.write_text("{ not json", encoding="utf-8")
            self.assertIsNone(gather.load_pool(path))
            path.write_text(json.dumps({"articles": {"not": "a list"}}),
                            encoding="utf-8")
            self.assertIsNone(gather.load_pool(path))
            path.write_text(json.dumps(
                {"articles": [{"url": "no id"}]}), encoding="utf-8")
            self.assertIsNone(gather.load_pool(path))


class TestSameDayLogging(SameDayFixture):
    def test_start_collect_and_end_lines_carry_mode_and_new(self):
        self.write_app_config("logging: true\n")
        self.feed_items = [TODAY_A, TODAY_B]
        self.assertEqual(self.run_gather(), 0)
        self.feed_items = [TODAY_A, TODAY_B, NEW_LATE]
        self.assertEqual(self.run_gather(), 0)
        lines = gather.logutil.daily_log_path(self.logs, NOW).read_text(
            encoding="utf-8").splitlines()
        start_lines = [l for l in lines if "INFO gather START" in l]
        self.assertIn("mode=fresh", start_lines[0])
        self.assertIn("mode=same-day-append", start_lines[1])
        summary = [l for l in lines
                   if "phase=collect mode=same-day-append" in l]
        self.assertEqual(len(summary), 1)
        self.assertIn("existing=2", summary[0])
        self.assertIn("new=1", summary[0])
        end_lines = [l for l in lines if "INFO gather END" in l]
        self.assertIn("END pool=3", end_lines[1])  # merged total
        self.assertIn("new=1", end_lines[1])


if __name__ == "__main__":
    unittest.main()
