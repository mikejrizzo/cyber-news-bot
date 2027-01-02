"""PHASE C: approved chrome changes on the report page — brand neutralization
(product name in title/navbar/footer, no personal attribution), the
browser-locale generated-at stamp, the SOURCES LIST navbar button + widget
(build-time rows JSON inside the BRIEFING-WIDGET markers), and the Past
Reports same-tab regression. All offline: build_html with injected fixtures,
no publish, no network."""
import json
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "src"))
sys.path.insert(0, str(_HERE))

import bot
import page_shell
from test_bot_validate import make_clusters, make_pool

REPO_ROOT = _HERE.parent
DATE = "2026-12-28"
PRODUCT = "Daily Cyber Security News Roundup"
GENERATED_AT = datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc)
SOURCES_FIXTURE = [
    {"name": "Outlet A", "category": "news_sites", "count": 3, "status": "OK"},
    {"name": "Outlet B", "category": "authorities", "count": 0, "status": "Failed"},
    {"name": "Outlet C", "category": "news_sites", "count": 1, "status": "—"},
]

SOURCES_YAML_FIXTURE = """sources:
  news_sites:
    - name: Outlet A
      url: https://a.example.com
      feed: https://a.example.com/rss
    - name: Outlet C
      url: https://c.example.com
      feed: https://c.example.com/rss
  authorities:
    - name: Outlet B
      url: https://b.example.gov
      feed: null
"""


def render_html(date=DATE, generated_at=GENERATED_AT,
                sources_data=SOURCES_FIXTURE):
    pool = make_pool()
    index = {a["id"]: a for a in pool["articles"]}
    clusters = make_clusters(
        [["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
    resolved, errors = bot.validate_and_resolve(clusters, index)
    assert not errors, errors
    resolved = bot.rank_stories(resolved, clusters, index)
    return bot.build_html(resolved, {"sources": []}, date,
                          generated_at=generated_at, sources_data=sources_data)


def fixture_pool(articles):
    """articles: list of (id, source) tuples -> pool dict."""
    return {"articles": [
        {"id": aid, "source": source, "title": "T " + aid,
         "url": "https://news.example.com/story-" + aid,
         "published": "2026-12-28T08:00:00+00:00", "summary": "S"}
        for aid, source in articles]}


class TestBrandNeutralization(unittest.TestCase):
    def setUp(self):
        self.html = render_html()

    def test_title_uses_product_name(self):
        self.assertIn("<title>Daily Cyber Security News Roundup | {}</title>"
                      .format(DATE), self.html)

    def test_navbar_brand_uses_product_name(self):
        brand = '<span class="logo-text">DAILY CYBER SECURITY NEWS ROUNDUP</span>'
        self.assertIn(brand, self.html)
        self.assertLess(self.html.index('<nav id="navbar"'), self.html.index(brand))
        self.assertLess(self.html.index(brand), self.html.index("</nav>"))

    def test_footer_neutral_tied_to_product(self):
        footer = re.search(r"<footer>(.*?)</footer>", self.html, re.DOTALL)
        self.assertIsNotNone(footer)
        self.assertIn(PRODUCT, footer.group(1))
        self.assertNotIn("Mike", footer.group(1))

    def test_no_personal_attribution_anywhere(self):
        self.assertNotIn("Mike", self.html)


class TestGeneratedAtStamp(unittest.TestCase):
    def setUp(self):
        self.html = render_html()
        self.span = re.search(
            r'<span id="generated-at" data-generated-at="([^"]+)">([^<]*)</span>',
            self.html)

    def test_span_present_with_parseable_utc_attr(self):
        self.assertIsNotNone(self.span)
        when = datetime.fromisoformat(self.span.group(1))
        self.assertEqual(when.utcoffset().total_seconds(), 0.0)
        self.assertEqual(when, GENERATED_AT)

    def test_deterministic_utc_fallback_text(self):
        self.assertIn("UTC", self.span.group(2))
        self.assertIn("2026-12-28 18:00", self.span.group(2))

    def test_span_sits_next_to_operational_report_line(self):
        self.assertLess(self.html.index("Operational Report //"), self.span.start())
        self.assertLess(self.span.end(), self.html.index('<div class="intel-feed"'))

    def test_js_formatter_rewrites_stamp_in_viewer_locale(self):
        self.assertIn('getElementById("generated-at")', self.html)
        self.assertIn("Intl.DateTimeFormat(undefined,", self.html)
        self.assertIn('timeZoneName: "short"', self.html)

    def test_injecting_the_instant_makes_output_deterministic(self):
        self.assertEqual(render_html(), render_html())
        other = render_html(generated_at=datetime(2026, 12, 28, 20, 30,
                                                  tzinfo=timezone.utc))
        self.assertNotEqual(other, render_html())
        when = datetime.fromisoformat(
            re.search(r'data-generated-at="([^"]+)"', other).group(1))
        self.assertEqual(when, datetime(2026, 12, 28, 20, 30, tzinfo=timezone.utc))

    def test_naive_instant_is_treated_as_utc(self):
        html = render_html(generated_at=datetime(2026, 12, 28, 18, 0, 0))
        attr = re.search(r'data-generated-at="([^"]+)"', html).group(1)
        self.assertEqual(datetime.fromisoformat(attr), GENERATED_AT)


class TestSourcesWidget(unittest.TestCase):
    def setUp(self):
        self.html = render_html()

    def test_button_left_of_past_reports_in_navbar(self):
        lines = [line for line in self.html.splitlines()
                 if 'id="sources-list-btn"' in line]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(">SOURCES LIST</button>", lines[0])  # single-line button
        self.assertLess(self.html.index('id="sources-list-btn"'),
                        self.html.index('id="past-reports-btn"'))
        self.assertLess(self.html.index('id="past-reports-btn"'),
                        self.html.index("</nav>"))

    def test_sources_json_embedded_at_build_time_in_widget_block(self):
        start = self.html.index("<!--BRIEFING-WIDGET-->")
        end = self.html.index("<!--/BRIEFING-WIDGET-->")
        block = self.html[start:end]
        match = re.search(
            r'<script type="application/json" id="sources-data">(.*?)</script>',
            block, re.DOTALL)
        self.assertIsNotNone(match)
        self.assertEqual(json.loads(match.group(1)), SOURCES_FIXTURE)

    def test_panel_rendered_client_side_from_the_json(self):
        for marker in ('id="sources-widget-overlay"', 'id="sources-rows"',
                       'id="sources-close"', 'getElementById("sources-data")',
                       "JSON.parse(dataEl.textContent)"):
            self.assertIn(marker, self.html, marker)

    def test_widget_status_class_map_covers_ok_and_failed(self):
        # labels come from bot.collect_sources_data: OK / Failed / —
        self.assertIn('s.status === "OK" ? " sw-ok"', self.html)
        self.assertIn('s.status === "Failed" ? " sw-error"', self.html)
        self.assertNotIn('s.status === "ok"', self.html)

    def test_collect_counts_categories_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pool = fixture_pool([("a001", "Outlet A"), ("a002", "Outlet A"),
                                 ("a003", "Outlet A"), ("a004", "Outlet C")])
            pool_path = tmp / "pool.json"
            pool_path.write_text(json.dumps(pool), encoding="utf-8")
            yaml_path = tmp / "sources.yaml"
            yaml_path.write_text(SOURCES_YAML_FIXTURE, encoding="utf-8")
            report_path = tmp / "gather_report.json"
            report_path.write_text(json.dumps({"sources": [
                {"name": "Outlet A", "status": "ok"},
                {"name": "Outlet B", "status": "error"},
            ]}), encoding="utf-8")
            rows = bot.collect_sources_data(pool_path=str(pool_path),
                                            sources_yaml_path=str(yaml_path),
                                            gather_report_path=str(report_path))
            # rows follow sources.yaml document order (categories as listed);
            # statuses are the display labels: ok -> OK, error -> Failed
            self.assertEqual(rows, [
                {"name": "Outlet A", "category": "news_sites",
                 "count": 3, "status": "OK"},
                {"name": "Outlet C", "category": "news_sites",
                 "count": 1, "status": "—"},
                {"name": "Outlet B", "category": "authorities",
                 "count": 0, "status": "Failed"},
            ])

    def test_missing_gather_report_degrades_to_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pool_path = tmp / "pool.json"
            pool_path.write_text(json.dumps(fixture_pool([("a001", "Outlet A")])),
                                 encoding="utf-8")
            yaml_path = tmp / "sources.yaml"
            yaml_path.write_text(SOURCES_YAML_FIXTURE, encoding="utf-8")
            rows = bot.collect_sources_data(
                pool_path=str(pool_path), sources_yaml_path=str(yaml_path),
                gather_report_path=str(tmp / "does-not-exist.json"))
            self.assertEqual([r["status"] for r in rows], ["—", "—", "—"])
            self.assertEqual([r["count"] for r in rows], [1, 0, 0])

    def test_missing_inputs_never_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                bot.collect_sources_data(pool_path=str(Path(tmp) / "no-pool"),
                                         sources_yaml_path=str(Path(tmp) / "no-yaml"),
                                         gather_report_path=str(Path(tmp) / "no-report")),
                [])


class TestPastReportsSameTab(unittest.TestCase):
    """The deliberate contrast: calendar day links navigate in the SAME tab
    (no target/rel); only story source links in the feed open a new tab."""

    def setUp(self):
        self.html = render_html()

    def test_calendar_day_links_carry_no_target_or_rel(self):
        start = self.html.index("function buildCalendar")
        block = self.html[start:self.html.index("function render()", start)]
        self.assertIn('<a href="\' + url + \'">', block)
        self.assertNotIn("target", block)
        self.assertNotIn("rel", block)

    def test_story_source_links_open_a_new_tab(self):
        # one link per resolved source in the 6-story fixture
        self.assertEqual(self.html.count('target="_blank"'), 6)


class TestOverlayChromeMobileSafe(unittest.TestCase):
    """references/responsive-verification.md "Overlay chrome trap": a centered
    flex overlay whose panel is capped at 100vh clips top AND bottom on real
    mobile browsers (100vh is the LARGE viewport; CDP emulation passes and is
    NOT evidence). Pinned pattern in the shared OVERLAY_CSS: overlay
    `overflow-y: auto` + `align-items: flex-start`; panel `margin: auto`;
    100dvh cap with the 100vh fallback rule immediately before it; ONE
    additive mobile padding block. Fix once, all three overlays benefit."""

    OVERLAY_NEEDLE = ("#briefing-widget-overlay, #sources-widget-overlay, "
                      "#cve-detail-overlay {")
    PANEL_NEEDLE = ("#briefing-widget-panel, #sources-widget-panel, "
                    "#cve-detail-panel {")
    MOBILE_BLOCK = ("@media (max-width: 768px) { #briefing-widget-panel, "
                    "#sources-widget-panel, #cve-detail-panel "
                    "{ padding: 12px; } }")

    def _rule_line(self, needle):
        # startswith, not `in`: the mobile media block repeats the id list
        lines = [ln.strip() for ln in page_shell.OVERLAY_CSS.splitlines()
                 if ln.strip().startswith(needle)]
        self.assertEqual(len(lines), 1, (needle, lines))
        return lines[0]

    def test_overlay_rule_scrolls_and_packs_to_top(self):
        line = self._rule_line(self.OVERLAY_NEEDLE)
        self.assertIn("align-items: flex-start;", line)
        self.assertIn("overflow-y: auto;", line)
        # the trap itself must stay gone from the overlay rule
        self.assertNotIn("align-items: center", line)

    def test_panel_rule_carries_auto_margins(self):
        line = self._rule_line(self.PANEL_NEEDLE)
        self.assertIn("margin: auto;", line)

    def test_dvh_cap_follows_vh_fallback_immediately(self):
        line = self._rule_line(self.PANEL_NEEDLE)
        self.assertIn("max-height: calc(100vh - 24px); "
                      "max-height: calc(100dvh - 24px);", line)

    def test_mobile_padding_block_added_exactly_once(self):
        # additive rule; the desktop (>=769px) base rules stay unpinned-altered
        self.assertEqual(page_shell.OVERLAY_CSS.count(self.MOBILE_BLOCK), 1)

    def test_rendered_page_carries_the_full_pattern(self):
        html = render_html()
        for needle in ("align-items: flex-start; justify-content: center; "
                       "overflow-y: auto; }",
                       "max-height: calc(100vh - 24px); "
                       "max-height: calc(100dvh - 24px);",
                       "margin: auto;",
                       self.MOBILE_BLOCK):
            self.assertIn(needle, html, needle)


class TestShellGateFreshBuild(unittest.TestCase):
    def test_fresh_build_is_shell_identical_to_regenerated_baseline(self):
        # The candidate embeds a DIFFERENT generation instant and DIFFERENT
        # sources rows than the regenerated baseline used — the gate still
        # passes because both are stripped/normalized away.
        html = render_html(date="2026-12-29",
                           generated_at=datetime(2026, 12, 29, 9, 15,
                                                 tzinfo=timezone.utc),
                           sources_data=[{"name": "Only Outlet",
                                          "category": "news_sites",
                                          "count": 42, "status": "ok"}])
        with tempfile.TemporaryDirectory(dir="/tmp",
                                         prefix="cyber-news-gate-") as tmp:
            out = Path(tmp) / "report.html"
            out.write_text(html, encoding="utf-8")
            res = subprocess.run(
                [sys.executable, "src/shell_check.py", str(out)],
                capture_output=True, text=True, cwd=str(REPO_ROOT))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("SHELL IDENTICAL", res.stdout, res.stdout)


FRESH_AT = datetime(2026, 12, 28, 21, 45, tzinfo=timezone.utc)


def resolved_stories(count=6):
    """Resolved + ranked fixture stories a001..a{count:03d}, exactly what
    render_html() builds internally (same pool/cluster content)."""
    pool = make_pool(count)
    index = {a["id"]: a for a in pool["articles"]}
    clusters = make_clusters(
        [["a{:03d}".format(i)] for i in range(1, count + 1)])
    resolved, errors = bot.validate_and_resolve(clusters, index)
    assert not errors, errors
    return bot.rank_stories(resolved, clusters, index)


class TestContentAwareStamp(unittest.TestCase):
    """Same-day re-run stamp semantics: content identical apart from the
    generated-at span ⇒ keep the page's old stamp (byte-identical
    no-change); any real content change ⇒ stamp the run's fresh instant."""

    def stage_page(self, root, html, date=DATE):
        sec = root / "securitynews"
        sec.mkdir()
        (sec / (date + ".html")).write_text(html, encoding="utf-8")

    def rerender(self, root, resolved, sources_data, fresh_at=FRESH_AT):
        return bot.build_page(bot.build_html, resolved, {"sources": []},
                              DATE, root, fresh_at, sources_data)

    def test_first_render_stamps_the_fresh_instant(self):
        with tempfile.TemporaryDirectory() as tmp:
            at, html = self.rerender(Path(tmp), resolved_stories(),
                                     SOURCES_FIXTURE)
            self.assertEqual(at, FRESH_AT)
            self.assertEqual(html, render_html(generated_at=FRESH_AT))

    def test_identical_rerun_reuses_old_stamp_byte_identical(self):
        first = render_html()  # stamped with GENERATED_AT (fixture default)
        self.assertNotEqual(FRESH_AT, GENERATED_AT)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.stage_page(root, first)
            at, html = self.rerender(root, resolved_stories(), SOURCES_FIXTURE)
            self.assertEqual(at, GENERATED_AT)
            self.assertEqual(html.encode("utf-8"), first.encode("utf-8"))

    def test_changed_stories_restamp_with_fresh_instant(self):
        first = render_html()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.stage_page(root, first)
            at, html = self.rerender(root, resolved_stories(7),
                                     SOURCES_FIXTURE)
            self.assertEqual(at, FRESH_AT)
            self.assertNotEqual(html, first)
            attr = re.search(r'data-generated-at="([^"]+)"', html).group(1)
            self.assertEqual(datetime.fromisoformat(attr), FRESH_AT)
            self.assertIn("Generated 2026-12-28 21:45 UTC", html)

    def test_changed_sources_data_alone_restamps(self):
        first = render_html()
        changed = SOURCES_FIXTURE + [
            {"name": "Outlet D", "category": "news_sites", "count": 2,
             "status": "OK"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.stage_page(root, first)
            at, html = self.rerender(root, resolved_stories(), changed)
            self.assertEqual(at, FRESH_AT)
            attr = re.search(r'data-generated-at="([^"]+)"', html).group(1)
            self.assertEqual(datetime.fromisoformat(attr), FRESH_AT)


if __name__ == "__main__":
    unittest.main()
