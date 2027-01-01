"""Deliverable 6: gather.py parsing, dates, summaries, dedupe, window, KEV."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import gather

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>First &amp; foremost breach</title>
      <link>https://example.com/story-1/?utm_source=newsletter&amp;fbclid=abc</link>
      <pubDate>Wed, 27 Dec 2026 12:30:00 +0000</pubDate>
      <description>&lt;p&gt;Bad &lt;b&gt;actor&lt;/b&gt; stole data&lt;/p&gt;</description>
    </item>
    <item>
      <title>Second story</title>
      <link>https://example.com/story-2/</link>
      <pubDate>Thu, 28 Dec 2026 01:00:00 -0500</pubDate>
      <description>plain text description</description>
    </item>
  </channel>
</rss>"""

ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Test</title>
  <entry>
    <title>Atom article</title>
    <link rel="self" href="https://atom.example.com/api/post-1"/>
    <link rel="alternate" href="https://atom.example.com/post-1"/>
    <published>2026-12-27T05:00:00Z</published>
    <summary>&lt;span&gt;Atom &lt;em&gt;summary&lt;/em&gt; here&lt;/span&gt;</summary>
  </entry>
  <entry>
    <title>Solo link entry</title>
    <link href="https://atom.example.com/post-2"/>
    <updated>2026-12-27T22:15:00+02:00</updated>
    <content type="html">&lt;div&gt;content body&lt;/div&gt;</content>
  </entry>
  <entry>
    <title>Undated entry</title>
    <link href="https://atom.example.com/post-3"/>
  </entry>
</feed>"""

KEV_PAYLOAD = {"vulnerabilities": [
    {"cveID": "CVE-2026-1234", "vendorProject": "Acme", "product": "Router",
     "name": "Bad bug", "dateAdded": "2026-12-27"},
    {"cveID": "CVE-2026-0001", "vendorProject": "Old", "product": "Thing",
     "name": "Ancient", "dateAdded": "2026-12-20"},
    {"cveID": "CVE-2026-0002", "vendorProject": "NoDate", "product": "Widget",
     "name": "No date", "dateAdded": ""},
]}

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)


class TestParseFeed(unittest.TestCase):
    def test_rss_fields(self):
        arts = gather.parse_feed(RSS_XML, NOW)
        self.assertEqual(len(arts), 2)
        first = arts[0]
        self.assertEqual(first["title"], "First & foremost breach")
        self.assertEqual(first["url"],
                         "https://example.com/story-1/?utm_source=newsletter&fbclid=abc")
        self.assertEqual(first["published"], "2026-12-27T12:30:00+00:00")
        self.assertEqual(first["summary"], "Bad actor stole data")

    def test_rss_rfc822_to_utc(self):
        arts = gather.parse_feed(RSS_XML, NOW)
        # 01:00 -0500 == 06:00 UTC
        self.assertEqual(arts[1]["published"], "2026-12-28T06:00:00+00:00")

    def test_atom_prefers_alternate_link(self):
        arts = gather.parse_feed(ATOM_XML, NOW)
        self.assertEqual(arts[0]["url"], "https://atom.example.com/post-1")
        self.assertEqual(arts[0]["published"], "2026-12-27T05:00:00+00:00")
        self.assertEqual(arts[0]["summary"], "Atom summary here")

    def test_atom_solo_link_and_content(self):
        arts = gather.parse_feed(ATOM_XML, NOW)
        self.assertEqual(arts[1]["url"], "https://atom.example.com/post-2")
        # 22:15 +02:00 == 20:15 UTC
        self.assertEqual(arts[1]["published"], "2026-12-27T20:15:00+00:00")
        self.assertEqual(arts[1]["summary"], "content body")

    def test_undated_entry_dated_at_gather_time(self):
        arts = gather.parse_feed(ATOM_XML, NOW)
        self.assertEqual(arts[2]["published"], gather.iso_utc(NOW))

    def test_unrecognized_root_raises(self):
        with self.assertRaises(ValueError):
            gather.parse_feed("<html><body>x</body></html>", NOW)


class TestDatesAndText(unittest.TestCase):
    def test_iso_with_z(self):
        self.assertEqual(gather.parse_date("2026-12-27T05:00:00Z"),
                         datetime(2026, 12, 27, 5, 0, tzinfo=timezone.utc))

    def test_rfc822(self):
        self.assertEqual(gather.parse_date("Wed, 27 Dec 2026 12:30:00 +0000"),
                         datetime(2026, 12, 27, 12, 30, tzinfo=timezone.utc))

    def test_date_only(self):
        self.assertEqual(gather.parse_date("2026-12-27"),
                         datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc))

    def test_sql_style_no_offset(self):
        # Cisco PSIRT RSS serves "2026-12-21 21:31:42.0" (no offset -> UTC)
        self.assertEqual(gather.parse_date("2026-12-21 21:31:42.0"),
                         datetime(2026, 12, 21, 21, 31, 42, tzinfo=timezone.utc))
        self.assertEqual(gather.parse_date("2026-12-21 21:31:42"),
                         datetime(2026, 12, 21, 21, 31, 42, tzinfo=timezone.utc))

    def test_garbage(self):
        self.assertIsNone(gather.parse_date("not a date"))
        self.assertIsNone(gather.parse_date(""))

    def test_summary_capped_at_300(self):
        out = gather.clean_text("<p>" + "x" * 500 + "</p>")
        self.assertEqual(len(out), 300)

    def test_summary_strips_and_collapses(self):
        self.assertEqual(
            gather.clean_text('<a href="x">a</a>\n\n  b   c'), "a b c")


class TestDedupeAndWindow(unittest.TestCase):
    def test_normalize_url_variants(self):
        a = gather.normalize_url("https://Example.COM/Story/")
        b = gather.normalize_url("https://example.com/Story?utm_source=x&fbclid=y&ref=z")
        self.assertEqual(a, b)
        self.assertEqual(a, "https://example.com/Story")
        # non-tracking query params survive
        self.assertEqual(gather.normalize_url("https://e.com/s?a=1&fbclid=2"),
                         "https://e.com/s?a=1")

    def test_dedupe_drops_url_variants(self):
        arts = [
            {"title": "t", "url": "https://Example.COM/Story/", "published": None},
            {"title": "t2", "url": "https://example.com/Story?utm_source=x&fbclid=y",
             "published": None},
            {"title": "t3", "url": "https://example.com/other", "published": None},
        ]
        kept, fresh = gather.dedupe(arts)
        self.assertEqual([a["title"] for a in kept], ["t", "t3"])
        self.assertEqual(len(fresh), 2)

    def test_dedupe_drops_seen(self):
        arts = [{"title": "t", "url": "https://e.com/a", "published": None}]
        kept, fresh = gather.dedupe(arts, seen=["https://e.com/a/"])
        self.assertEqual(kept, [])
        self.assertEqual(fresh, set())

    def test_kev_dedupe_keeps_one_per_cve(self):
        arts = [
            {"title": "k1", "url": gather.KEV_URL, "published": None, "_kev": "CVE-1"},
            {"title": "k2", "url": gather.KEV_URL, "published": None, "_kev": "CVE-2"},
            {"title": "k3", "url": gather.KEV_URL, "published": None, "_kev": "CVE-1"},
        ]
        kept, _ = gather.dedupe(arts)
        self.assertEqual([a["title"] for a in kept], ["k1", "k2"])

    def test_filter_window(self):
        start = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        inside = {"title": "in", "url": "https://e.com/in",
                  "published": gather.iso_utc(start)}  # boundary: >= kept
        after = {"title": "after", "url": "https://e.com/after",
                 "published": gather.iso_utc(datetime(2026, 12, 28, tzinfo=timezone.utc))}
        before = {"title": "before", "url": "https://e.com/before",
                  "published": gather.iso_utc(datetime(2026, 12, 20, tzinfo=timezone.utc))}
        kept = gather.filter_window([before, inside, after], start)
        self.assertEqual([a["title"] for a in kept], ["in", "after"])

    def test_assign_ids_descending(self):
        older = {"title": "old", "source": "s", "url": "https://e.com/o",
                 "published": "2026-12-27T00:00:00+00:00", "summary": ""}
        newer = {"title": "new", "source": "s", "url": "https://e.com/n",
                 "published": "2026-12-28T00:00:00+00:00", "summary": ""}
        ids = gather.assign_ids([older, newer])
        self.assertEqual([a["id"] for a in ids], ["a001", "a002"])
        self.assertEqual(ids[0]["title"], "new")
        self.assertEqual(set(ids[0]), {"id", "source", "title", "url",
                                        "published", "summary"})


class TestKev(unittest.TestCase):
    def test_kev_window_and_shape(self):
        start = NOW - timedelta(hours=72)
        arts = gather.parse_kev_json(KEV_PAYLOAD, NOW, start)
        self.assertEqual(len(arts), 1)
        art = arts[0]
        self.assertEqual(art["title"], "CISA KEV: CVE-2026-1234 — Acme Router")
        self.assertEqual(art["url"], gather.KEV_URL)
        self.assertEqual(art["published"], "2026-12-27T00:00:00+00:00")
        self.assertEqual(art["summary"], "Bad bug (added 2026-12-27)")
        self.assertEqual(art["_kev"], "CVE-2026-1234")


NVD_VULNS = [
    {"cve": {"id": "CVE-2026-4321", "published": "2026-12-27T15:00:00.000",
             "descriptions": [{"lang": "es", "value": "descripcion"},
                              {"lang": "en", "value": "Buffer <b>overflow</b> in Acme Router"}]}},
    {"cve": {"id": "CVE-2026-0001", "published": "2026-12-20T00:00:00.000",
             "descriptions": [{"lang": "en", "value": "before the window"}]}},
    {"cve": {"id": "CVE-2026-9999", "published": "", "descriptions": []}},
]


class TestNvdApi(unittest.TestCase):
    def test_api_url_window_stamps(self):
        url = gather._nvd_api_url("https://services.nvd.nist.gov/rest/json/cves/2.0",
                                  NOW - timedelta(hours=24), NOW)
        self.assertIn("pubStartDate=2026-12-27T12:00:00.000Z", url)
        self.assertIn("pubEndDate=2026-12-28T12:00:00.000Z", url)
        self.assertIn("resultsPerPage=2000", url)

    def test_parse_window_and_english_description(self):
        arts = gather.parse_nvd_api(NVD_VULNS, NOW, NOW - timedelta(hours=24))
        self.assertEqual([a["title"] for a in arts], ["NVD: CVE-2026-4321"])
        self.assertEqual(arts[0]["url"],
                         "https://nvd.nist.gov/vuln/detail/CVE-2026-4321")
        self.assertEqual(arts[0]["published"], "2026-12-27T15:00:00+00:00")
        self.assertEqual(arts[0]["summary"], "Buffer overflow in Acme Router")

    def test_fetch_paginates_until_total(self):
        urls = []
        page1 = ('{"totalResults": 3, "vulnerabilities": ['
                 '{"cve": {"id": "CVE-1"}}, {"cve": {"id": "CVE-2"}}]}')
        page2 = '{"totalResults": 3, "vulnerabilities": [{"cve": {"id": "CVE-3"}}]}'

        class Resp:
            def __init__(self, payload):
                self._body = payload.encode("utf-8")

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            urls.append(req.full_url)
            return Resp(page2 if "startRecord=2" in req.full_url else page1)

        old_urlopen = gather.urllib.request.urlopen
        old_key = gather.os.environ.get("NVD_API_KEY")
        gather.os.environ["NVD_API_KEY"] = "test-key"  # skips the rate-limit sleep

        def restore():
            setattr(gather.urllib.request, "urlopen", old_urlopen)
            if old_key is None:
                gather.os.environ.pop("NVD_API_KEY", None)
            else:
                gather.os.environ["NVD_API_KEY"] = old_key

        self.addCleanup(restore)
        gather.urllib.request.urlopen = fake_urlopen
        vulns = gather.fetch_nvd_api(
            "https://services.nvd.nist.gov/rest/json/cves/2.0",
            NOW - timedelta(hours=24), NOW)
        self.assertEqual([v["cve"]["id"] for v in vulns],
                         ["CVE-1", "CVE-2", "CVE-3"])
        self.assertEqual(len(urls), 2)
        self.assertIn("startRecord=2", urls[1])


class TestSourcesYamlParser(unittest.TestCase):
    def test_parses_real_sources_yaml(self):
        text = gather.DEFAULT_CONFIG.read_text(encoding="utf-8")
        parsed = gather.parse_sources_yaml(text)
        flat = [s for cat in parsed["sources"].values() for s in cat]
        # count allowed to grow as sources are vetted; every source carries a feed
        self.assertGreaterEqual(len(flat), 31)
        self.assertEqual(len(parsed["sources"]), 3)
        self.assertEqual({s["name"] for s in flat if not s.get("feed")}, set())
        names = {s["name"] for s in flat}
        for want in ("CISA KEV", "BleepingComputer", "The Record",
                     "The Register Security", "Cisco Security Advisories",
                     "Palo Alto Networks", "Fortinet", "NVD"):
            self.assertIn(want, names)
        kev = next(s for s in flat if s["name"] == "CISA KEV")
        self.assertIn(gather.KEV_FEED_MARKER, kev["feed"])
        nvd = next(s for s in flat if s["name"] == "NVD")
        self.assertIn(gather.NVD_API_MARKER, nvd["feed"])


class TestWindowComputation(unittest.TestCase):
    def test_default_72h(self):
        start, hours = gather.compute_window(NOW, {}, None, False)
        self.assertEqual(hours, 72.0)
        self.assertEqual(start, NOW - timedelta(hours=72))

    def test_force_full_ignores_state(self):
        st = {"last_successful_run": gather.iso_utc(NOW - timedelta(hours=1))}
        start, hours = gather.compute_window(NOW, st, None, True)
        self.assertEqual(hours, 72.0)

    def test_state_window(self):
        last = NOW - timedelta(hours=24)
        st = {"last_successful_run": gather.iso_utc(last)}
        start, hours = gather.compute_window(NOW, st, None, False)
        # max(last - 12h, now - 168h) == now - 36h
        self.assertEqual(start, NOW - timedelta(hours=36))
        self.assertEqual(hours, 36.0)

    def test_state_window_floored_at_168h(self):
        last = NOW - timedelta(hours=500)
        st = {"last_successful_run": gather.iso_utc(last)}
        start, hours = gather.compute_window(NOW, st, None, False)
        self.assertEqual(start, NOW - timedelta(hours=168))

    def test_explicit_lookback_wins(self):
        st = {"last_successful_run": gather.iso_utc(NOW - timedelta(hours=1))}
        start, hours = gather.compute_window(NOW, st, 48, False)
        self.assertEqual(hours, 48.0)
        self.assertEqual(start, NOW - timedelta(hours=48))


if __name__ == "__main__":
    unittest.main()
