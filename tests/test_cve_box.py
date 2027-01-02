"""CVE box: severity-grouped collapsible section + detail widget, and the
Failed source-feed status. All offline — the frozen data/cves.json contract
is mirrored by tests/fixtures/cves_sample.json; no network, no publish."""
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "src"))
sys.path.insert(0, str(_HERE))

import bot
import shell_check
from test_bot_validate import make_clusters, make_pool, write_json

FIXTURE_PATH = _HERE / "fixtures" / "cves_sample.json"
SAMPLE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
DATE = "2026-12-28"
GENERATED_AT = datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc)
SOURCES_FIXTURE = [
    {"name": "Outlet A", "category": "news_sites", "count": 3, "status": "OK"},
    {"name": "Outlet B", "category": "authorities", "count": 0, "status": "Failed"},
]
ORDER = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNRATED")


def render_html(cve_data=SAMPLE):
    pool = make_pool()
    index = {a["id"]: a for a in pool["articles"]}
    clusters = make_clusters(
        [["a001"], ["a002"], ["a003"], ["a004"], ["a005"], ["a006"]])
    resolved, errors = bot.validate_and_resolve(clusters, index)
    assert not errors, errors
    resolved = bot.rank_stories(resolved, clusters, index)
    return bot.build_html(resolved, {"sources": []}, DATE,
                          generated_at=GENERATED_AT,
                          sources_data=SOURCES_FIXTURE,
                          cve_data=cve_data)


def cve_block(html):
    start = html.index("<!--CVE-BOX-->")
    end = html.index("<!--/CVE-BOX-->")
    return html[start:end]


class TestCveSectionRendering(unittest.TestCase):
    def setUp(self):
        self.html = render_html()
        self.block = cve_block(self.html)

    def test_markers_present_once_after_feed_before_footer(self):
        self.assertEqual(self.html.count("<!--CVE-BOX-->"), 1)
        self.assertEqual(self.html.count("<!--/CVE-BOX-->"), 1)
        self.assertLess(self.html.index('<div class="intel-feed"'),
                        self.html.index("<!--CVE-BOX-->"))
        self.assertLess(self.html.index("<!--/CVE-BOX-->"),
                        self.html.index("<footer"))

    def test_groups_fixed_order_with_counts(self):
        labels = ["{} ({})".format(sev, n) for sev, n in
                  zip(ORDER, (2, 1, 1, 1, 2))]
        positions = [self.block.index(l) for l in labels]
        self.assertEqual(positions, sorted(positions))
        # every group summary is wrapped in a collapsed <details> group
        self.assertEqual(self.block.count('<details class="cve-group"'), 5)
        self.assertEqual(self.block.count("<summary>"), 5)

    def test_zero_count_severity_omitted(self):
        criticals = {k: v for k, v in SAMPLE["cves"].items()
                     if (v.get("cvss") or {}).get("severity") == "Critical"}
        block = cve_block(render_html(
            cve_data={"cve_date": "2026-12-28", "updated": "x",
                      "cves": criticals}))
        self.assertIn("CRITICAL (2)", block)
        for sev in ORDER[1:]:
            self.assertNotIn(sev + " (", block)

    def test_rows_sorted_score_desc_within_group(self):
        self.assertLess(self.block.index("CVE-2026-1007"),   # 10.0 above
                        self.block.index("CVE-2026-1001"))   # 9.8
        # UNRATED (no usable score) is deterministic: id order
        self.assertLess(self.block.index("CVE-2026-1005"),
                        self.block.index("CVE-2026-1006"))

    def test_row_has_id_score_and_escaped_description(self):
        self.assertIn("CVE-2026-1001", self.block)
        self.assertIn(">9.8<", self.block)      # score badge
        self.assertIn(">10.0<", self.block)
        self.assertIn("&lt;parser&gt; &amp; renderer", self.block)
        self.assertNotIn("<parser>", self.block)  # never injected raw
        self.assertEqual(self.block.count('class="cve-item"'), 7)
        # bullets, not grid rows: each li.cve-item carries data-cve and the
        # description as a nested bullet (the li itself is the click target)
        self.assertIn('<li class="cve-item" data-cve="CVE-2026-1001"', self.block)
        self.assertIn('<ul><li class="cve-desc">', self.block)
        self.assertNotIn('class="cve-row"', self.block)

    def test_descriptions_never_wrap(self):
        rules = {}
        for chunk in self.html.split("}"):
            brace = chunk.find("{")
            if brace == -1:
                continue
            selector = chunk[:brace].strip()
            if selector.startswith(".cve-desc"):
                rules[selector] = chunk[brace + 1:]
        self.assertIn(".cve-desc", rules)
        self.assertIn("white-space: nowrap", rules[".cve-desc"])
        self.assertIn("text-overflow: ellipsis", rules[".cve-desc"])

    def test_empty_dataset_renders_placeholder(self):
        block = cve_block(render_html(
            cve_data={"cve_date": "2026-12-28", "updated": "x", "cves": {}}))
        self.assertIn("no CVEs collected", block)
        self.assertNotIn("<details", block)

    def test_dataset_date_and_updated_shown(self):
        self.assertIn("2026-12-28", self.block)
        self.assertIn("2026-12-28 16:04:11+00:00", self.block)

    def test_title_is_newly_published_cves(self):
        self.assertIn(">Newly Published CVEs<", self.block)
        self.assertNotIn(">CVE Intelligence<", self.block)
        # the meta line keeps date + updated and the (reworded) click hint
        self.assertIn("\u00b7 click a CVE for details", self.block)

    def test_css_block_has_no_doubled_braces(self):
        # the CSS is substituted via str.format(css=...): doubled braces would
        # leak "{{"/"}}" verbatim and the browser would drop every .cve-* rule
        style = re.search(r"<style>(.*?)</style>", self.block, re.DOTALL).group(1)
        self.assertNotIn("{{", style)
        self.assertNotIn("}}", style)
        self.assertNotIn("{{", self.block)  # payload may nest "}}" (JSON), not "{{"

    def test_card_chrome_mirrors_story_cards(self):
        # single-brace .cve-box rule survives into the rendered page, styled
        # like the intel-feed story cards
        self.assertIn(".cve-box {", self.html)
        self.assertIn(".cve-box { border: 1px solid #333;"
                      " border-left: 4px solid #FF5E00;"
                      " background: rgba(26,26,26,0.8);", self.html)

    def test_missing_description_falls_back_to_placeholder(self):
        data = {"cve_date": "2026-12-28", "updated": "x", "cves": {
            "CVE-2026-9999": {"id": "CVE-2026-9999", "description": "",
                              "cvss": None, "references": [], "weaknesses": []}}}
        block = cve_block(render_html(cve_data=data))
        self.assertIn("(no description provided)", block)
        self.assertIn('data-cve="CVE-2026-9999"', block)


class TestCvePayload(unittest.TestCase):
    def setUp(self):
        self.block = cve_block(render_html())
        match = re.search(
            r'<script type="application/json" id="cve-data">(.*?)</script>',
            self.block, re.DOTALL)
        self.assertIsNotNone(match)
        self.raw_text = match.group(1)
        self.payload = json.loads(self.raw_text)

    def test_payload_covers_every_cve_without_raw(self):
        self.assertEqual(sorted(self.payload), sorted(SAMPLE["cves"]))
        for record in self.payload.values():
            self.assertNotIn("raw", record)
        self.assertEqual(self.payload["CVE-2026-1001"]["cvss"]["score"], 9.8)

    def test_payload_escaped_against_script_tag_injection(self):
        self.assertNotIn("<", self.raw_text)
        self.assertIn("\\u003c", self.raw_text)


class TestCveDetailWidget(unittest.TestCase):
    def setUp(self):
        self.block = cve_block(render_html())

    def test_self_contained_overlay_controller(self):
        # overlay chrome markup is present, but there is NO trigger button:
        # the row click handler opens the panel by toggling the "open" class.
        for marker in ('id="cve-detail-overlay"', 'id="cve-detail-panel"',
                       'id="cve-detail-close"'):
            self.assertIn(marker, self.block, marker)
        self.assertNotIn('id="cve-detail-btn"', self.block)
        self.assertNotIn("bwBindOverlay", self.block)
        self.assertIn('classList.add("open")', self.block)
        self.assertIn('classList.remove("open")', self.block)

    def test_detail_sections_are_tables_with_reference_links(self):
        for label in ("GENERAL", "CVSS", "WEAKNESSES", "REFERENCES"):
            self.assertIn(label, self.block, label)
        self.assertIn('target="_blank"', self.block)
        self.assertIn("noopener", self.block)
        # the detail values are rendered as cve-table rows, not cve-kv divs
        self.assertIn('class="cve-table"', self.block)
        self.assertIn("<tbody>", self.block)
        self.assertNotIn("cve-kv", self.block)

    def test_row_click_opens_widget_from_embedded_json(self):
        self.assertIn('getElementById("cve-data")', self.block)
        self.assertIn('closest(".cve-item")', self.block)
        # opening no longer routes through a hidden button's click()
        self.assertNotIn(".click()", self.block)


class TestMissingCveDataRendersAsToday(unittest.TestCase):
    def test_no_block_without_data(self):
        html = render_html(cve_data=None)
        self.assertNotIn("<!--CVE-BOX-->", html)
        self.assertNotIn('id="cve-data"', html)
        self.assertNotIn("cve-item", html)
        self.assertNotIn("cve-box", html)

    def test_shell_identical_with_and_without_cve_data(self):
        with tempfile.TemporaryDirectory(dir="/tmp",
                                         prefix="cyber-news-cve-") as tmp:
            tmp = Path(tmp)
            for name, data in (("with.html", SAMPLE), ("without.html", None)):
                path = tmp / name
                path.write_text(render_html(cve_data=data), encoding="utf-8")
                self.assertTrue(shell_check.shell_identical(path), name)


class TestLoadCveData(unittest.TestCase):
    def test_reads_the_real_fixture(self):
        data = bot.load_cve_data(str(FIXTURE_PATH))
        self.assertEqual(sorted(data["cves"]), sorted(SAMPLE["cves"]))

    def test_missing_file_is_none_not_an_error(self):
        self.assertIsNone(bot.load_cve_data("/nonexistent/cves.json"))

    def test_malformed_json_raises_boterror(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "cves.json"
            bad.write_text("{ not json", encoding="utf-8")
            with self.assertRaises(bot.BotError):
                bot.load_cve_data(str(bad))

    def test_non_object_payload_raises_boterror(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "cves.json"
            bad.write_text("[]", encoding="utf-8")
            with self.assertRaises(bot.BotError):
                bot.load_cve_data(str(bad))

    def test_cli_malformed_cves_exits_2(self):
        tmp = Path(tempfile.mkdtemp())
        old_state = bot.STATE_PATH
        bot.STATE_PATH = str(tmp / ".state.json")
        self.addCleanup(setattr, bot, "STATE_PATH", old_state)
        config = tmp / "config.yaml"
        config.write_text('template: "cyberpunk-neon"\nmin_stories: 6\n',
                          encoding="utf-8")
        clusters_path = write_json(tmp, "clusters.json",
                                   make_clusters([["a001"], ["a002"], ["a003"],
                                                  ["a004"], ["a005"], ["a006"]]))
        pool_path = write_json(tmp, "pool.json", make_pool())
        bad = tmp / "cves.json"
        bad.write_text("{ not json", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = bot.main(["--clusters", str(clusters_path),
                             "--pool", str(pool_path),
                             "--config", str(config),
                             "--cves", str(bad), "--dry-run"], out_dir=tmp)
        self.assertEqual(code, 2)
        self.assertIn("cves", err.getvalue())


ANNOTATIONS_PATH = _HERE / "fixtures" / "cve_annotations_sample.json"


def merged_cve_data():
    """SAMPLE with the fixture sidecar merged, exactly like bot.main() does."""
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    bot.merge_cve_annotations(data,
                              bot.load_cve_annotations(str(ANNOTATIONS_PATH)))
    return data


def payload_from(html_text):
    raw = re.search(
        r'<script type="application/json" id="cve-data">(.*?)</script>',
        html_text, re.S).group(1)
    return json.loads(raw)


class TestCveAnnotations(unittest.TestCase):
    """Sidecar contract: agent-authored data/cve_annotations.json merged by
    bot.py into the CVE records; renderer shows Vendor/Product + N/A."""

    def setUp(self):
        self.html = render_html(cve_data=merged_cve_data())
        self.block = cve_block(self.html)

    def test_bullets_show_merged_vendor_and_product(self):
        self.assertIn("Vendor: Acme, Product: Widget", self.block)
        # vendor-only annotation: product falls back to N/A
        self.assertIn("Vendor: EdgeNX, Product: N/A", self.block)
        # both null: both fall back to N/A
        self.assertIn("Vendor: N/A, Product: N/A", self.block)
        # every bullet carries the merged span
        self.assertEqual(self.block.count('class="cve-vp"'), 7)

    def test_bullets_fall_back_to_na_without_annotations(self):
        # no annotations merged (file absent ⇒ None): every field is N/A
        block = cve_block(render_html())
        self.assertEqual(block.count("Vendor: N/A, Product: N/A"), 7)
        self.assertNotIn("Vendor: Acme", block)

    def test_merge_trims_caps_and_stringifies(self):
        data = {"cves": {"CVE-1": {"id": "CVE-1"},
                         "CVE-2": {"id": "CVE-2"}}}
        bot.merge_cve_annotations(data, {
            "CVE-1": {"vendor": "  Acme  ", "product": "x" * 200},
            "CVE-2": {"vendor": "   ", "product": ""}})
        self.assertEqual(data["cves"]["CVE-1"]["vendor"], "Acme")
        self.assertEqual(len(data["cves"]["CVE-1"]["product"]), 120)
        self.assertEqual(data["cves"]["CVE-2"]["vendor"], "N/A")
        self.assertEqual(data["cves"]["CVE-2"]["product"], "N/A")

    def test_payload_includes_vendor_product_never_raw(self):
        payload = payload_from(self.html)
        self.assertEqual(sorted(payload), sorted(SAMPLE["cves"]))
        for record in payload.values():
            self.assertIn("vendor", record)
            self.assertIn("product", record)
            self.assertNotIn("raw", record)
        self.assertEqual(payload["CVE-2026-1001"]["vendor"], "Acme")
        self.assertEqual(payload["CVE-2026-1002"]["product"], "N/A")

    def test_script_annotation_never_rendered_raw(self):
        # bullet escapes the value; the payload replaces "<" with \u003c, so
        # the raw tag must not appear anywhere on the page.
        self.assertIn("Vendor: &lt;script&gt;alert(1)&lt;/script&gt;",
                      self.block)
        self.assertNotIn("<script>alert(1)", self.html)

    def test_missing_annotations_file_is_none_not_an_error(self):
        self.assertIsNone(bot.load_cve_annotations("/nonexistent/anns.json"))

    def _bad_annotations(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "cve_annotations.json"
            bad.write_text(text, encoding="utf-8")
            with self.assertRaises(bot.BotError) as caught:
                bot.load_cve_annotations(str(bad))
            self.assertIn(str(bad), str(caught.exception))  # path in message

    def test_malformed_json_or_shape_raises_boterror(self):
        self._bad_annotations("{ not json")          # malformed JSON
        self._bad_annotations("[]")                  # non-object payload
        self._bad_annotations('{"CVE-1": "Acme"}')   # record not an object
        # present-but-not-string-or-null value
        self._bad_annotations('{"CVE-1": {"vendor": 7}}')

    def test_cli_malformed_annotations_exits_2(self):
        tmp = Path(tempfile.mkdtemp())
        old_state = bot.STATE_PATH
        bot.STATE_PATH = str(tmp / ".state.json")
        self.addCleanup(setattr, bot, "STATE_PATH", old_state)
        config = tmp / "config.yaml"
        config.write_text('template: "cyberpunk-neon"\nmin_stories: 6\n',
                          encoding="utf-8")
        clusters_path = write_json(tmp, "clusters.json",
                                   make_clusters([["a001"], ["a002"], ["a003"],
                                                  ["a004"], ["a005"], ["a006"]]))
        pool_path = write_json(tmp, "pool.json", make_pool())
        bad = tmp / "cve_annotations.json"
        bad.write_text("[]", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = bot.main(["--clusters", str(clusters_path),
                             "--pool", str(pool_path),
                             "--config", str(config),
                             "--cves", str(FIXTURE_PATH),
                             "--cve-annotations", str(bad), "--dry-run"],
                            out_dir=tmp)
        self.assertEqual(code, 2)
        self.assertIn("annotations", err.getvalue())

    def test_cli_end_to_end_with_sidecar_stages_ok(self):
        # the wiring: real fixtures through main(), exit 0 + merged content
        tmp = Path(tempfile.mkdtemp())
        old_state = bot.STATE_PATH
        bot.STATE_PATH = str(tmp / ".state.json")
        self.addCleanup(setattr, bot, "STATE_PATH", old_state)
        config = tmp / "config.yaml"
        config.write_text('template: "cyberpunk-neon"\nmin_stories: 6\n',
                          encoding="utf-8")
        clusters_path = write_json(tmp, "clusters.json",
                                   make_clusters([["a001"], ["a002"], ["a003"],
                                                  ["a004"], ["a005"], ["a006"]]))
        pool_path = write_json(tmp, "pool.json", make_pool())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = bot.main(["--clusters", str(clusters_path),
                             "--pool", str(pool_path),
                             "--config", str(config),
                             "--cves", str(FIXTURE_PATH),
                             "--cve-annotations", str(ANNOTATIONS_PATH),
                             "--dry-run"], out_dir=tmp)
        self.assertEqual(code, 0)
        self.assertIn("STAGED VALIDATION PASSED", out.getvalue())


class TestFailedFeedStatus(unittest.TestCase):
    def test_collector_labels_ok_failed_and_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pool_path = tmp / "pool.json"
            pool_path.write_text(json.dumps({"articles": [
                {"id": "a001", "source": "Outlet A"},
                {"id": "a002", "source": "Outlet D"}]}), encoding="utf-8")
            yaml_path = tmp / "sources.yaml"
            yaml_path.write_text(
                "sources:\n  news_sites:\n"
                "    - name: Outlet A\n      url: https://a.example.com\n"
                "      feed: https://a.example.com/rss\n"
                "    - name: Outlet B\n      url: https://b.example.com\n"
                "      feed: https://b.example.com/rss\n"
                "    - name: Outlet C\n      url: https://c.example.com\n"
                "      feed: https://c.example.com/rss\n"
                "    - name: Outlet D\n      url: https://d.example.com\n"
                "      feed: https://d.example.com/rss\n",
                encoding="utf-8")
            report_path = tmp / "gather_report.json"
            report_path.write_text(json.dumps({"sources": [
                {"name": "Outlet A", "status": "ok"},
                {"name": "Outlet B", "status": "error"},
                {"name": "Outlet C", "status": "weird"},
                # Outlet D absent: articles present but no report entry
            ]}), encoding="utf-8")
            rows = bot.collect_sources_data(pool_path=str(pool_path),
                                            sources_yaml_path=str(yaml_path),
                                            gather_report_path=str(report_path))
            # A: ok->OK, B: error->Failed, C: unknown->—,
            # D: absent from the report (no gather entry) -> —
            self.assertEqual([r["status"] for r in rows],
                             ["OK", "Failed", "—", "—"])

    def test_widget_js_class_map_matches_new_labels(self):
        # the payload now carries display labels; the class map must follow
        html = render_html()
        self.assertIn('s.status === "OK" ? " sw-ok"', html)
        self.assertIn('s.status === "Failed" ? " sw-error"', html)


if __name__ == "__main__":
    unittest.main()
