"""page_shell.py — the report page's presentation layer.

Everything that shapes the rendered HTML lives here: the cyberpunk-neon
template (build_html), the navbar widgets (Past Reports calendar +
SOURCES LIST) and the SOURCES LIST rows collector. bot.py imports and
re-exports build_html/TEMPLATES, so callers keep importing bot.

Design-gate rule: all additive UI must sit between the
<!--BRIEFING-WIDGET--> markers or the CVE box's <!--CVE-BOX--> markers —
shell_check.py strips both blocks (plus the two navbar button lines and the
generated-at span) before hashing the frozen shell, so per-run data can
live inside the markers.
"""
import html
import json
import os
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent  # repo root (src/)
DATA_DIR = REPO_DIR / "data"
DEFAULT_POOL = str(DATA_DIR / "articles_pool.json")
SOURCES_YAML_PATH = str(REPO_DIR / "sources.yaml")
GATHER_REPORT_PATH = str(DATA_DIR / "gather_report.json")

# Vendored CSS/JS inlined by build_html. NOT the config `template` key —
# that names an entry in the TEMPLATES registry below.
TEMPLATE_DIR = str(REPO_DIR / "templates/electric-xtra")

# The product name shown in the page <title>, the navbar brand and the
# footer. Keep the three in sync (brand-neutral on purpose — no personal
# attribution anywhere on the page).
PRODUCT_NAME = "Daily Cyber Security News Roundup"


# ------------------------------------------------------------- sources data
def _read_json_or_none(path):
    """Parse a JSON file, returning None when it is missing or unreadable."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _display_status(raw_status):
    """Feed column value for the SOURCES LIST: "OK" when the gather entry
    fetched successfully ("ok"), "Failed" for any failed source ("error",
    including the no-feed error, and "failed"), and "—" when the status is
    missing or unrecognized."""
    if raw_status == "ok":
        return "OK"
    if raw_status in ("error", "failed"):
        return "Failed"
    return "—"


def collect_sources_data(pool_path=DEFAULT_POOL,
                         sources_yaml_path=SOURCES_YAML_PATH,
                         gather_report_path=GATHER_REPORT_PATH,
                         cves_path=None):
    """Rows for the SOURCES LIST widget: every source queried in sources.yaml
    (with its category), how many items it contributed (articles to the pool;
    CVE-native sources — feed URL carrying gather.NVD_API_MARKER — instead
    count the day's records in cves.json, which never enters the pool), and
    its fetch status from gather_report.json as "OK" or "Failed" ("—" when
    the report is missing or the source is absent from it). Missing/unreadable
    inputs degrade to count 0 / status "—" — this never raises. Order follows
    sources.yaml; pool-only sources (stale yaml) are appended with category
    "—"."""
    import gather  # local import: reuse the hand-rolled sources.yaml parser
    try:
        categories = gather.parse_sources_yaml(
            Path(sources_yaml_path).read_text(encoding="utf-8"))["sources"]
    except (OSError, ValueError, KeyError):
        categories = {}
    counts = {}
    if cves_path is None:
        cves_path = str(DATA_DIR / "cves.json")
    pool = _read_json_or_none(pool_path)
    articles = pool.get("articles") if isinstance(pool, dict) else None
    for article in articles or []:
        if isinstance(article, dict) and article.get("source"):
            counts[article["source"]] = counts.get(article["source"], 0) + 1
    status_by_name = {}
    report = _read_json_or_none(gather_report_path)
    entries = report.get("sources") if isinstance(report, dict) else None
    for entry in entries or []:
        if isinstance(entry, dict) and entry.get("name"):
            status_by_name[entry["name"]] = _display_status(entry.get("status"))
    # CVE-native sources (feed marked with gather.NVD_API_MARKER) contribute
    # records to data/cves.json, never the pool: their count is the day's CVE
    # dataset size. Read only when such a source exists, so pages without one
    # never touch the file; missing/malformed input degrades to 0.
    cve_names = set()
    for items in categories.values():
        for source in items or []:
            if isinstance(source, dict) and gather.NVD_API_MARKER in (
                    source.get("feed") or ""):
                cve_names.add(source.get("name"))
    cve_total = 0
    if cve_names:
        cves_doc = _read_json_or_none(cves_path)
        cve_map = cves_doc.get("cves") if isinstance(cves_doc, dict) else None
        if isinstance(cve_map, dict):
            cve_total = len(cve_map)
    rows = []
    seen = set()
    for category, items in categories.items():
        for source in items or []:
            name = source.get("name") if isinstance(source, dict) else None
            if not name or name in seen:
                continue
            seen.add(name)
            rows.append({"name": name, "category": category,
                         "count": cve_total if name in cve_names
                         else counts.get(name, 0),
                         "status": status_by_name.get(name, "—")})
    for name in sorted(counts):
        if name not in seen:
            seen.add(name)
            rows.append({"name": name, "category": "—", "count": counts[name],
                         "status": status_by_name.get(name, "—")})
    return rows


# ------------------------------------------------------------------ render
# B1: calendar widget. The navbar button line and this block (markup, CSS,
# JS) are additive pieces inside the stripped region; shell_check.py strips
# the widget block and the navbar button lines (past-reports + sources-list)
# before hashing the shell. The page date is carried on the button as
# data-page-date (JS falls back to the filename, then the client date).
# Shared overlay chrome: every overlay widget (Past Reports calendar,
# SOURCES LIST, CVE detail panel) uses ONE overlay/panel/titlebar/close-button
# pattern; only the panel-specific rules sit in the per-widget CSS below.
# The CVE detail ids are selector extensions only — OVERLAY_CSS itself lives
# inside the stripped widget markers, so the design guard never sees them.
# Mobile-safe centering (references/responsive-verification.md "Overlay chrome
# trap"): a centered flex overlay whose panel is capped at 100vh clips top AND
# bottom on real mobile browsers (100vh is the LARGE viewport; CDP emulation
# cannot see this). Pattern: overlay scrolls (overflow-y: auto) and packs to
# flex-start; the panel carries margin: auto so it centers when it fits and
# scrolls fully visible when it does not; the cap is 100dvh (live viewport)
# with the 100vh rule kept immediately before it as the older-browser fallback.
OVERLAY_CSS = """
        /* shared briefing overlay chrome (panel z-index 1100) */
        #briefing-widget-overlay, #sources-widget-overlay, #cve-detail-overlay { position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: 1100; background: rgba(0, 0, 0, 0.72); display: none; align-items: flex-start; justify-content: center; overflow-y: auto; }
        #briefing-widget-overlay.open, #sources-widget-overlay.open, #cve-detail-overlay.open { display: flex; }
        #briefing-widget-panel, #sources-widget-panel, #cve-detail-panel { background: rgba(5, 5, 5, 0.97); border: 1px solid #00B2FF; box-shadow: 0 0 32px rgba(0, 178, 255, 0.25); padding: 20px; max-width: calc(100vw - 32px); max-height: calc(100vh - 24px); max-height: calc(100dvh - 24px); overflow-y: auto; margin: auto; font-family: 'Rajdhani', sans-serif; color: #ccc; }
        .bw-titlebar, .sw-titlebar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
        .bw-titlebar span, .sw-titlebar span { font-family: 'Orbitron', sans-serif; font-size: 0.8rem; color: #00B2FF; text-transform: uppercase; letter-spacing: 2px; }
        #bw-close, #sources-close, #cve-detail-close { background: transparent; border: 1px solid #FF5E00; color: #FF5E00; cursor: pointer; padding: 2px 9px; font-family: 'Orbitron', sans-serif; font-size: 0.8rem; transition: 0.3s; }
        /* mobile: thinner panels; desktop (>=769px) look unchanged */
        @media (max-width: 768px) { #briefing-widget-panel, #sources-widget-panel, #cve-detail-panel { padding: 12px; } }
"""

WIDGET_CSS = """
        /* B1: past-reports calendar widget (panel-specific rules) */
        #briefing-widget-panel { width: 340px; }
        .bw-controls { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
        .bw-controls button { background: transparent; border: 1px solid #00B2FF; color: #00B2FF; width: 34px; height: 34px; cursor: pointer; font-size: 1.1rem; transition: 0.3s; }
        .bw-controls button:not(:disabled):hover { background: #00B2FF; color: #000; }
        .bw-controls button:disabled { opacity: 0.3; cursor: default; }
        #bw-monthlabel { font-family: 'Orbitron', sans-serif; font-size: 0.8rem; color: #fff; text-transform: uppercase; letter-spacing: 1px; }
        #bw-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 4px; }
        .bw-dow { font-family: 'Orbitron', sans-serif; font-size: 0.6rem; color: #00B2FF; text-align: center; text-transform: uppercase; padding: 4px 0; }
        .bw-day { font-size: 0.85rem; text-align: center; color: #555; padding: 2px 0; }
        .bw-day a { display: block; color: #00B2FF; text-decoration: none; border: 1px solid rgba(0, 178, 255, 0.4); padding: 5px 0; transition: 0.3s; }
        .bw-day a:hover { background: #00B2FF; color: #000; }
        .bw-day.bw-today { color: #FF5E00; }
        .bw-day.bw-today a { border-color: #FF5E00; color: #FF5E00; }
        .bw-day.bw-today a:hover { color: #000; }
        .bw-day.bw-today.bw-bare { border: 1px solid #FF5E00; }
        #bw-status { color: #FF5E00; font-size: 0.8rem; text-align: center; margin-top: 12px; min-height: 1em; }
"""

WIDGET_HTML = """    <div id="briefing-widget-overlay">
        <div id="briefing-widget-panel">
            <div class="bw-titlebar"><span>Past Reports</span><button id="bw-close" type="button">✕</button></div>
            <div class="bw-controls"><button id="bw-prev" type="button">‹</button><span id="bw-monthlabel"></span><button id="bw-next" type="button">›</button></div>
            <div id="bw-grid"></div>
            <p id="bw-status"></p>
        </div>
    </div>"""

# Shared overlay controller (loaded first, used by both widget IIFEs):
# toggle from the navbar button, close via the ✕ button, a backdrop click
# or Escape. onOpen runs just before the panel becomes visible (that is
# where each widget does its lazy load / first render).
OVERLAY_JS = r"""
window.bwBindOverlay = function (btnId, overlayId, closeId, onOpen) {
    "use strict";
    var btn = document.getElementById(btnId);
    var overlay = document.getElementById(overlayId);
    var closeBtn = document.getElementById(closeId);
    if (!btn || !overlay || !closeBtn) { return null; }
    function close() { overlay.classList.remove("open"); }
    btn.addEventListener("click", function () {
        if (overlay.classList.contains("open")) { close(); return; }
        if (onOpen) { onOpen(); }
        overlay.classList.add("open");
    });
    closeBtn.addEventListener("click", close);
    overlay.addEventListener("click", function (e) {
        if (e.target === overlay) { close(); }
    });
    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") { close(); }
    });
    return { close: close };
};
"""

WIDGET_JS = r"""
(function () {
    "use strict";
    var MONTHS = ["January", "February", "March", "April", "May", "June",
                  "July", "August", "September", "October", "November", "December"];
    var DOW = ["S", "M", "T", "W", "T", "F", "S"];
    var btn = document.getElementById("past-reports-btn");
    var overlay = document.getElementById("briefing-widget-overlay");
    var grid = document.getElementById("bw-grid");
    var label = document.getElementById("bw-monthlabel");
    var prevBtn = document.getElementById("bw-prev");
    var nextBtn = document.getElementById("bw-next");
    var closeBtn = document.getElementById("bw-close");
    var status = document.getElementById("bw-status");
    if (!btn || !overlay || !grid || !label || !prevBtn || !nextBtn || !closeBtn || !status) {
        return;
    }
    var reportMap = null;  // {"YYYY-MM-DD": url} from the reports.json manifest
    var earliest = null;   // "YYYY-MM" of the earliest manifest report
    var view = { y: 0, m: 0 };  // month currently shown (set on first open)
    var todayStr = "";     // the page's own date (YYYY-MM-DD)

    function pad(n) { return (n < 10 ? "0" : "") + n; }
    function toKey(y, m, d) { return y + "-" + pad(m + 1) + "-" + pad(d); }
    function monthKey(y, m) { return y + "-" + pad(m + 1); }

    function clientNow() {
        var d = new Date();
        return { y: d.getFullYear(), m: d.getMonth() };
    }

    // Today = the page's own date: data-page-date emitted by bot.py from
    // --date, then the dated filename, then the client date.
    function pageToday() {
        var attr = btn.getAttribute("data-page-date");
        if (attr && /^\d{4}-\d{2}-\d{2}$/.test(attr)) { return attr; }
        var m = (location.pathname || "").match(/(\d{4}-\d{2}-\d{2})\.html?(\?|$)/);
        if (m) { return m[1]; }
        var d = new Date();
        return toKey(d.getFullYear(), d.getMonth(), d.getDate());
    }

    function loadManifest() {
        var url = window.BRIEFING_MANIFEST_URL || "/reports.json";
        fetch(url, { cache: "no-store" })
            .then(function (resp) {
                if (!resp.ok) { throw new Error("HTTP " + resp.status); }
                return resp.json();
            })
            .then(function (data) {
                reportMap = {};
                earliest = null;
                (data.reports || []).forEach(function (r) {
                    if (!r || typeof r.date !== "string" || !r.url) { return; }
                    reportMap[r.date] = r.url;
                    var ym = r.date.slice(0, 7);
                    if (earliest === null || ym < earliest) { earliest = ym; }
                });
                status.textContent = "";
                render();
            })
            .catch(function () {
                reportMap = null;
                status.textContent = "manifest unavailable when previewing locally";
            });
    }

    // buildCalendar renders the month grid (Sun-first) for (year, month) as
    // an HTML string: days that have a report are cyan links to the
    // manifest url, days without one are plain grey text, and the cell for
    // todayStr gets the bw-today highlight.
    function buildCalendar(year, month, todayStr) {
        var html = "";
        DOW.forEach(function (dow) {
            html += '<span class="bw-dow">' + dow + "</span>";
        });
        var firstWeekday = new Date(year, month, 1).getDay();
        var daysInMonth = new Date(year, month + 1, 0).getDate();
        for (var blank = firstWeekday; blank > 0; blank--) {
            html += '<span class="bw-day bw-empty"></span>';
        }
        for (var day = 1; day <= daysInMonth; day++) {
            var key = toKey(year, month, day);
            var url = reportMap ? reportMap[key] : null;
            // bw-bare marks day cells without a report link: today's cell is
            // a plain span, so it gets its own highlight box (the <a> cells
            // already draw the box via .bw-day.bw-today a).
            var cls = "bw-day" + (key === todayStr ? " bw-today" : "")
                + (url ? "" : " bw-bare");
            var inner = url
                ? '<a href="' + url + '">' + day + "</a>"
                : "<span>" + day + "</span>";
            html += '<span class="' + cls + '">' + inner + "</span>";
        }
        return html;
    }

    function render() {
        var now = clientNow();
        var shown = monthKey(view.y, view.m);
        prevBtn.disabled = earliest !== null && shown <= earliest;
        nextBtn.disabled = shown >= monthKey(now.y, now.m);
        label.textContent = MONTHS[view.m] + " " + view.y;
        grid.innerHTML = reportMap ? buildCalendar(view.y, view.m, todayStr) : "";
    }

    // openWidget runs via the shared overlay controller, just before the
    // panel becomes visible.
    function openWidget() {
        todayStr = pageToday();
        if (view.y === 0) {
            var now = clientNow();
            view = { y: now.y, m: now.m };
        }
        if (reportMap === null && status.textContent === "") {
            loadManifest();
        }
        render();
    }

    window.bwBindOverlay("past-reports-btn", "briefing-widget-overlay",
                         "bw-close", openWidget);
    prevBtn.addEventListener("click", function () {
        view.m -= 1;
        if (view.m < 0) { view.m = 11; view.y -= 1; }
        render();
    });
    nextBtn.addEventListener("click", function () {
        view.m += 1;
        if (view.m > 11) { view.m = 0; view.y += 1; }
        render();
    });
})();
"""

# C: SOURCES LIST widget. Shares the overlay controller with the calendar:
# navbar button (id="sources-list-btn", left of past-reports-btn) + block,
# BRIEFING-WIDGET markers. The per-run rows are embedded as JSON at build
# time (collect_sources_data) and rendered into rows at click time, so the
# per-build data lives where shell_check.py already strips (widget block +
# the two navbar button lines).
SOURCES_WIDGET_CSS = """
        /* C: SOURCES LIST widget (panel-specific rules) */
        #sources-widget-panel { width: 460px; max-height: 80vh; overflow-y: auto; }
        .sw-head, .sw-row { display: grid; grid-template-columns: 2fr 1.4fr 0.8fr 0.8fr; gap: 8px; align-items: center; padding: 4px 0; }
        .sw-head { font-family: 'Orbitron', sans-serif; font-size: 0.6rem; color: #00B2FF; text-transform: uppercase; letter-spacing: 1px; border-bottom: 1px solid #222; }
        .sw-row { font-size: 0.85rem; border-bottom: 1px solid #161616; }
        .sw-cat { color: #888; }
        .sw-count { color: #fff; text-align: center; }
        .sw-status { text-align: center; color: #888; }
        .sw-status.sw-ok { color: #00B2FF; }
        .sw-status.sw-error { color: #FF5E00; }
"""

SOURCES_WIDGET_HTML = """    <div id="sources-widget-overlay">
        <div id="sources-widget-panel">
            <div class="sw-titlebar"><span>Sources List</span><button id="sources-close" type="button">✕</button></div>
            <div class="sw-head"><span>Source</span><span>Category</span><span>Items</span><span>Feed</span></div>
            <div id="sources-rows"></div>
        </div>
    </div>"""

SOURCES_WIDGET_JS = r"""
(function () {
    "use strict";
    var rows = document.getElementById("sources-rows");
    var dataEl = document.getElementById("sources-data");
    if (!rows || !dataEl) { return; }
    var rendered = false;

    // load() renders the build-time rows JSON (script#sources-data) once:
    // NAME | CATEGORY | ITEMS (pool articles; CVE sources count their
    // day's cves.json records) | FEED STATUS (OK / Failed, "—" = unknown).
    function load() {
        if (rendered) { return; }
        rendered = true;
        var sources;
        try { sources = JSON.parse(dataEl.textContent) || []; }
        catch (e) { sources = []; }
        var html = "";
        sources.forEach(function (s) {
            var cls = s.status === "OK" ? " sw-ok"
                : (s.status === "Failed" ? " sw-error" : "");
            html += '<div class="sw-row"><span class="sw-name">' + s.name + '</span>'
                + '<span class="sw-cat">' + s.category + '</span>'
                + '<span class="sw-count">' + s.count + '</span>'
                + '<span class="sw-status' + cls + '">' + s.status + '</span></div>';
        });
        rows.innerHTML = html || '<div class="sw-row">no sources recorded</div>';
    }

    window.bwBindOverlay("sources-list-btn", "sources-widget-overlay",
                         "sources-close", load);
})();
"""

GENERATED_AT_JS = r"""
(function () {
    "use strict";
    var el = document.getElementById("generated-at");
    if (!el) { return; }
    var raw = el.getAttribute("data-generated-at");
    if (!raw) { return; }
    var when = new Date(raw);
    if (isNaN(when.getTime())) { return; }
    try {
        var fmt = new Intl.DateTimeFormat(undefined, {
            year: "numeric", month: "short", day: "2-digit",
            hour: "2-digit", minute: "2-digit", timeZoneName: "short"
        });
        el.textContent = "Generated " + fmt.format(when);
    } catch (e) { /* keep the UTC fallback text */ }
})();
"""


# ------------------------------------------------------------------- CVE box
# D: CVE intelligence box. Input is the frozen data/cves.json contract:
# {cve_date, updated, cves: {<CVE-id>: {id, published, last_modified, status,
# source_identifier, description, cvss: {version, score, severity, vector},
# weaknesses: [...], references: [...], raw}}} — records with a missing/null
# cvss.severity group as UNRATED. Everything the box adds (block CSS, markup,
# the per-run JSON payload, JS) sits between the exact <!--CVE-BOX-->
# markers; shell_check.py strips the whole block, and the box itself sits in
# the un-hashed gap between the intel-feed div and <footer>, so the frozen
# baseline is untouched. `raw` NEVER reaches the page: the embedded payload
# strips it, build-time rows are html.escape()d, and the click-time detail
# fill escapes every payload value before injecting it.
CVE_GROUP_ORDER = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNRATED")

# Badge/label palette: orange family = alarm, cyan = data, gray = unrated.
CVE_SEVERITY_COLORS = {
    "CRITICAL": "#FF5E00",
    "HIGH": "#FF8A3D",
    "MEDIUM": "#FFC400",
    "LOW": "#00B2FF",
    "UNRATED": "#888",
}

# NOTE: this CSS is substituted into the page via str.format(css=...), so it
# MUST use SINGLE braces — replacement values are never re-processed by
# format(), and doubled braces would leak "{{"/"}}" into the page verbatim.
CVE_BOX_CSS = """
        /* D: CVE box (block-local rules; overlay chrome is in OVERLAY_CSS).
           .cve-box mirrors the intel-feed story-card chrome (border #333,
           orange left accent, rgba(26,26,26,0.8) fill, orange Orbitron
           heading) so the box reads as one more card in the feed. */
        .cve-box { border: 1px solid #333; border-left: 4px solid #FF5E00; background: rgba(26,26,26,0.8); padding: 20px; margin-top: 20px; }
        .cve-box-title { font-family: 'Orbitron', sans-serif; font-size: 0.8rem; color: #FF5E00; text-transform: uppercase; letter-spacing: 2px; }
        .cve-box-meta { font-size: 0.75rem; color: #888; margin-top: 4px; }
        .cve-group { border-top: 1px solid #161616; }
        .cve-group summary { cursor: pointer; font-family: 'Orbitron', sans-serif; font-size: 0.7rem; letter-spacing: 1px; text-transform: uppercase; padding: 8px 0; color: #ccc; list-style: none; }
        .cve-group summary::-webkit-details-marker { display: none; }
        .cve-group summary::before { content: '\\25B8 '; color: #00B2FF; }
        .cve-group[open] summary::before { content: '\\25BE '; }
        .cve-list { list-style: disc; padding-left: 24px; margin: 4px 0 10px 0; }
        .cve-item { cursor: pointer; padding: 4px 6px; margin: 0 0 6px 0; border: 1px solid transparent; }
        .cve-item:hover { border-color: rgba(0,178,255,0.4); background: rgba(0,178,255,0.05); }
        .cve-item > ul { list-style: circle; padding-left: 24px; margin: 2px 0 0 0; }
        .cve-id { font-family: 'Orbitron', sans-serif; font-size: 0.75rem; color: #fff; white-space: nowrap; }
        .cve-score { font-family: 'Orbitron', sans-serif; font-size: 0.7rem; text-align: center; padding: 1px 6px; border: 1px solid currentColor; }
        .cve-desc { color: #ccc; font-size: 0.9rem; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .cve-vp { font-family: 'Rajdhani', sans-serif; font-size: 0.7rem; color: #00B2FF; opacity: 0.85; margin-left: 6px; white-space: nowrap; }
        .cve-empty { color: #888; font-size: 0.9rem; padding: 8px 0 4px 0; }
        #cve-detail-panel { width: 640px; }
        .cve-detail-label { font-family: 'Orbitron', sans-serif; font-size: 0.6rem; color: #00B2FF; text-transform: uppercase; letter-spacing: 1px; margin: 12px 0 2px 0; }
        .cve-table { border-collapse: collapse; width: 100%; font-size: 0.85rem; }
        .cve-table th, .cve-table td { border: 1px solid #222; padding: 4px 8px; text-align: left; vertical-align: top; }
        .cve-table th { color: #888; text-transform: uppercase; font-size: 0.7rem; font-family: 'Orbitron', sans-serif; white-space: nowrap; }
        .cve-table td { overflow-wrap: anywhere; }
        .cve-table a { color: #FF5E00; text-decoration: none; }
"""

# Detail panel: shared chrome ids are styled by OVERLAY_CSS. There is
# intentionally no hidden sentinel button: the .cve-item rows are the trigger
# and CVE_BOX_JS toggles this overlay's "open" class itself — window
# .bwBindOverlay is defined in a later bottom-of-page script and would be a
# ReferenceError from this in-body script, and a button that opens a toggle
# controller is a no-op once the overlay already covers the page.
CVE_DETAIL_HTML = """    <div id="cve-detail-overlay">
        <div id="cve-detail-panel">
            <div class="bw-titlebar"><span id="cve-detail-title">CVE Detail</span><button id="cve-detail-close" type="button">&#10005;</button></div>
            <div class="cve-detail-label">GENERAL</div>
            <div id="cve-detail-general"></div>
            <div class="cve-detail-label">CVSS</div>
            <div id="cve-detail-cvss"></div>
            <div class="cve-detail-label">WEAKNESSES</div>
            <div id="cve-detail-weaknesses"></div>
            <div class="cve-detail-label">REFERENCES</div>
            <div id="cve-detail-references"></div>
        </div>
    </div>"""

CVE_BOX_JS = r"""
(function () {
    "use strict";
    var dataEl = document.getElementById("cve-data");
    var detail = null;
    if (dataEl) {
        try { detail = JSON.parse(dataEl.textContent); } catch (e) { detail = null; }
    }

    function esc(s) {
        return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
            .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }
    function tr(label, valueHtml) {
        return "<tr><th>" + esc(label) + "</th><td>" + valueHtml + "</td></tr>";
    }
    function table(rowsHtml) {
        return '<table class="cve-table"><tbody>' + rowsHtml + "</tbody></table>";
    }
    function show(v) {
        return (v === undefined || v === null || v === "") ? "&mdash;" : esc(v);
    }

    // fill() renders one record from the embedded payload into the panel:
    // one <table class="cve-table"> per section (labels as <th>).
    function fill(cid, record) {
        document.getElementById("cve-detail-title").textContent = cid;
        var cvss = record.cvss || {};
        document.getElementById("cve-detail-general").innerHTML = table(
            tr("CVE ID", esc(cid)) +
            tr("Status", show(record.status)) +
            tr("Published", show(record.published)) +
            tr("Last Modified", show(record.last_modified)) +
            tr("Source", show(record.source_identifier)) +
            tr("Vendor", show(record.vendor)) +
            tr("Product", show(record.product)) +
            tr("Description", show(record.description)));
        document.getElementById("cve-detail-cvss").innerHTML = table(
            tr("Version", show(cvss.version)) +
            tr("Score", show(cvss.score)) +
            tr("Severity", show(cvss.severity)) +
            tr("Vector", show(cvss.vector)));
        var weak = record.weaknesses || [];
        document.getElementById("cve-detail-weaknesses").innerHTML =
            table(tr("CWE", weak.length ? weak.map(esc).join(", ") : "&mdash;"));
        var refs = record.references || [];
        if (!refs.length) {
            document.getElementById("cve-detail-references").innerHTML = table(tr("URL", "&mdash;"));
        } else {
            var htmlOut = "";
            refs.forEach(function (u) {
                htmlOut += tr("URL", '<a href="' + esc(u) + '" target="_blank" rel="noopener noreferrer">' + esc(u) + "</a>");
            });
            document.getElementById("cve-detail-references").innerHTML = table(htmlOut);
        }
    }

    // Self-contained overlay controller: this script runs inside <body>,
    // before the bottom-of-page script defines the shared overlay binder, so
    // it toggles the shared "open" class itself. The overlay covers the page
    // while open, so a row click can only arrive while it is closed.
    var overlay = document.getElementById("cve-detail-overlay");
    function openPanel() { overlay.classList.add("open"); }
    function closePanel() { overlay.classList.remove("open"); }

    document.addEventListener("click", function (e) {
        if (!e.target || !e.target.closest) { return; }
        if (e.target.closest("#cve-detail-close")) { closePanel(); return; }
        if (e.target.id === "cve-detail-overlay") { closePanel(); return; }
        if (!detail) { return; }
        var row = e.target.closest(".cve-item");
        if (!row) { return; }
        var cid = row.getAttribute("data-cve");
        var record = detail[cid];
        if (!record) { return; }
        fill(cid, record);
        openPanel();
    });

    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") { closePanel(); }
    });
})();
"""


def _cve_group(record):
    """CRITICAL/HIGH/MEDIUM/LOW from cvss.severity (case-insensitive);
    anything missing or unknown falls into UNRATED."""
    cvss = record.get("cvss")
    severity = cvss.get("severity") if isinstance(cvss, dict) else None
    severity = severity.upper().strip() if isinstance(severity, str) else ""
    return severity if severity in CVE_GROUP_ORDER else "UNRATED"


def _cve_score(record):
    """Numeric cvss.score or None (bool is excluded: JSON true is not a score)."""
    cvss = record.get("cvss")
    score = cvss.get("score") if isinstance(cvss, dict) else None
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    return score


CVE_VP_FALLBACK = "N/A"
CVE_VP_MAX_LEN = 120


def cve_vp_value(value):
    """Normalize one vendor/product annotation value for display and payload:
    "N/A" when absent, null, empty, or whitespace; trimmed; capped at 120
    chars. Idempotent on already-merged strings, so the renderer normalizes
    whether or not bot.py's merge step ran on this record."""
    if value is None:
        return CVE_VP_FALLBACK
    text = str(value).strip()
    return text[:CVE_VP_MAX_LEN] if text else CVE_VP_FALLBACK


def build_cve_block(cve_data):
    """Render the CVE box for one cves.json payload; returns "" when the
    dataset is absent, so a build without data/cves.json matches today's."""
    if cve_data is None:
        return ""
    cves = cve_data.get("cves")
    cves = cves if isinstance(cves, dict) else {}

    groups = {sev: [] for sev in CVE_GROUP_ORDER}
    payload = {}
    for cid in sorted(cves):
        record = cves[cid]
        if not isinstance(record, dict):
            continue
        groups[_cve_group(record)].append((cid, record))
        entry = {k: v for k, v in record.items() if k != "raw"}
        # Merged vendor/product strings ride in the payload too (never raw).
        entry["vendor"] = cve_vp_value(record.get("vendor"))
        entry["product"] = cve_vp_value(record.get("product"))
        payload[cid] = entry

    if cves:
        body = ""
        for sev in CVE_GROUP_ORDER:
            rows = groups[sev]
            if not rows:
                continue  # zero-count severity groups are omitted entirely
            # Rated groups: highest CVSS first (id breaks ties). UNRATED has
            # nothing meaningful to rank by, so it stays deterministic on id.
            if sev == "UNRATED":
                rows.sort(key=lambda cr: cr[0])
            else:
                rows.sort(key=lambda cr: (-(_cve_score(cr[1]) or -1.0), cr[0]))
            color = CVE_SEVERITY_COLORS[sev]
            items_html = ""
            for cid, record in rows:
                score = _cve_score(record)
                description = record.get("description")
                description = html.escape(str(description)) if description is not None else ""
                if not description:
                    description = "(no description provided)"
                items_html += (
                    '<li class="cve-item" data-cve="{cid}" title="{desc}">'
                    '<span class="cve-id">{cid}</span> '
                    '<span class="cve-score" style="color: {color};">{score}</span>'
                    '<span class="cve-vp">Vendor: {vendor}, Product: {product}</span>'
                    '<ul><li class="cve-desc">{desc}</li></ul>'
                    "</li>").format(cid=html.escape(cid), desc=description,
                                    color=color, score=str(score) if score is not None else "&mdash;",
                                    vendor=html.escape(cve_vp_value(record.get("vendor"))),
                                    product=html.escape(cve_vp_value(record.get("product"))))
            body += ('<details class="cve-group"><summary>'
                     '<span style="color: {color};">{sev} ({count})</span>'
                     '</summary><ul class="cve-list">{items}</ul></details>').format(
                         color=color, sev=sev, count=len(rows), items=items_html)
    else:
        body = '<div class="cve-empty">no CVEs collected for this cycle</div>'

    payload_json = json.dumps(payload).replace("<", "\\u003c")
    dataset_date = html.escape(str(cve_data.get("cve_date") or "unknown"))
    updated = html.escape(str(cve_data.get("updated") or "unknown"))
    return """    <!--CVE-BOX-->
    <section class="cve-box" aria-label="CVE intelligence">
        <div class="cve-box-title">Newly Published CVEs</div>
        <div class="cve-box-meta">Dataset {dataset_date} · updated {updated} · click a CVE for details</div>
        {body}
    </section>
{detail}
    <style>{css}    </style>
    <script type="application/json" id="cve-data">{payload_json}</script>
    <script>{js}    </script>
    <!--/CVE-BOX-->
""".format(dataset_date=dataset_date, updated=updated, body=body,
           detail=CVE_DETAIL_HTML, css=CVE_BOX_CSS, payload_json=payload_json,
           js=CVE_BOX_JS)


def build_html(news_json, config, date_str=None, generated_at=None,
               sources_data=None, cve_data=None):
    """Render the standalone report page.

    generated_at: build instant for the header's generated-at stamp
    (naive datetimes are treated as UTC; default: now). Inject ONE value
    per run so render -> write -> staged byte-compare stay stable.
    sources_data: SOURCES LIST rows (collect_sources_data() output; default:
    collected from the default pool / sources.yaml / gather_report.json).
    cve_data: parsed data/cves.json payload for the CVE box (None: the box
    is omitted entirely, as if the dataset never existed).
    """
    # Optional: --date overrides the report date shown in the page header.
    # Default call renders exactly as before (today's date).
    if date_str is None:
        date_str = datetime.now().strftime("%Y-%m-%d")
    if generated_at is None:
        generated_at = datetime.now(timezone.utc)
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=timezone.utc)
    generated_at = generated_at.astimezone(timezone.utc)
    if sources_data is None:
        sources_data = collect_sources_data()
    # '<' escaped so a source name can never terminate the JSON <script> tag.
    sources_json = json.dumps(sources_data).replace("<", "\\u003c")
    # D: CVE box between the feed and the footer; "" when the dataset is
    # absent, so builds without data/cves.json stay byte-identical to before.
    cve_block = build_cve_block(cve_data)
    generated_iso = generated_at.isoformat()
    generated_utc_label = generated_at.strftime("%Y-%m-%d %H:%M")

    def gen_link(s):
        return (f'<li style="margin-bottom: 8px; display: flex; align-items: baseline; gap: 8px;">'
                f'<span style="color: #00B2FF; font-size: 0.7rem; font-family: \'Orbitron\', sans-serif; white-space: nowrap; text-transform: uppercase;">[{s["name"]}]</span>'
                f'<a href="{s["url"]}" target="_blank" rel="noopener noreferrer" style="color: #FF5E00; text-decoration: none; font-size: 0.9rem; font-family: \'Rajdhani\', sans-serif; min-width: 0; overflow-wrap: anywhere;">{s["title"]}</a>'
                f'</li>')

    content_html = ""
    for item in news_json:
        sources = item['sources']
        primary = sources[:5]
        additional = sources[5:]
        
        primary_html = "".join([gen_link(s) for s in primary])
        additional_html = "".join([gen_link(s) for s in additional])
        
        additional_section = ""
        if len(sources) > 5:
            additional_section = f'''
            <div style="margin-top: 15px;">
                <button onclick="this.nextElementSibling.style.display = this.nextElementSibling.style.display === \'none\' ? \'block\' : \'none';" 
                        style="background: transparent; border: 1px solid #00B2FF; color: #00B2FF; padding: 4px 12px; cursor: pointer; font-family: \'Orbitron\', sans-serif; font-size: 0.6rem; text-transform: uppercase; transition: 0.3s;"
                        onmouseover="this.style.background='#00B2FF'; this.style.color='#000'" 
                        onmouseout="this.style.background='transparent'; this.style.color='#00B2FF'">
                    Show additional sources
                </button>
                <ul style="display: none; list-style: none; padding: 10px 0; margin: 10px 0; border-left: 2px solid #FF5E00; padding-left: 15px;">
                    {additional_html}
                </ul>
            </div>
            '''
            
        # B2: additive TOP INTEL badge + accent wrapper for the top-ranked
        # story only; both are absent (empty strings) for unranked input, so
        # the approved card markup stays byte-identical.
        top_intel = bool(item.get("top_intel"))
        top_badge = (
            '<span style="font-family: \'Orbitron\', sans-serif; font-size: 0.6rem; font-weight: 700; '
            'color: #000; background: #00B2FF; border: 1px solid #FF5E00; padding: 3px 8px; '
            'text-transform: uppercase; letter-spacing: 1px; white-space: nowrap; align-self: center; '
            'margin-left: 10px;">TOP INTEL</span>'
            if top_intel else "")
        accent_open = ('<div style="position: relative; border: 1px solid #00B2FF; '
                       'box-shadow: 0 0 24px rgba(0,178,255,0.3); padding: 2px;">'
                       if top_intel else "")
        accent_close = "</div>" if top_intel else ""

        content_html += f'''
        {accent_open}<div style="background: rgba(26,26,26,0.8); border: 1px solid #333; border-left: 4px solid #FF5E00; padding: 20px; margin-bottom: 20px; transition: border-color 0.3s;" onmouseover="this.style.borderColor='#00B2FF'" onmouseout="this.style.borderColor='#333'">
            <div style="display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 8px; margin-bottom: 10px;">
                <h3 style="color: #FF5E00; text-transform: uppercase; font-family: \'Orbitron\', sans-serif; font-size: clamp(1.05rem, 4vw, 1.4rem); margin: 0; flex: 1 1 160px; min-width: 0;">{item['headline']}</h3>
                {top_badge}<span style="font-family: \'Orbitron\', sans-serif; font-size: 0.7rem; color: #00B2FF; background: rgba(0,178,255,0.1); padding: 2px 8px; border: 1px solid #00B2FF;">{len(sources)} SRC</span>
            </div>
            <p style="color: #ccc; font-family: \'Rajdhani\', sans-serif; font-size: 1.1rem; line-height: 1.5; margin-bottom: 15px;">{item['summary']}</p>
            <div style="display: flex; flex-direction: column; gap: 10px;">
                <span style="font-size: 0.7rem; color: #00B2FF; text-transform: uppercase; font-family: \'Orbitron\', sans-serif;">Verified Sources:</span>
                <ul style="list-style: none; padding: 0; margin: 0;">
                    {primary_html}
                </ul>
                {additional_section}
            </div>
        </div>{accent_close}
        '''

    with open(os.path.join(TEMPLATE_DIR, "templatemo-electric-xtra.css"), 'r') as f:
        css = f.read()
    with open(os.path.join(TEMPLATE_DIR, "templatemo-electric-scripts.js"), 'r') as f:
        js = f.read()
    
    full_html = f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{PRODUCT_NAME} | {date_str}</title>
    <link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@400;700;900&family=Rajdhani:wght@300;400;500;700&display=swap" rel="stylesheet">
    <style>
        {css}
        body {{ background-color: #050505 !important; color: #ccc !important; font-family: 'Rajdhani', sans-serif !important; margin: 0; padding: 0; }}
        .grid-bg, .gradient-overlay, .scanlines {{ position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: -1; }}
        #navbar {{ position: fixed !important; top: 0; left: 0; width: 100%; z-index: 1000 !important; background: rgba(0,0,0,0.9) !important; backdrop-filter: blur(10px); border-bottom: 1px solid #00B2FF !important; padding: 10px 0 !important; }}
        .nav-container {{ max-width: 1100px; margin: 0 auto; display: flex; justify-content: space-between; align-items: center; padding: 0 20px; flex-wrap: wrap; row-gap: 8px; }}
        .logo-text {{ font-family: 'Orbitron', sans-serif !important; font-weight: 900 !important; color: #00B2FF !important; letter-spacing: clamp(0.5px, 0.18vw, 2px) !important; font-size: clamp(0.55rem, 2.2vw, 24px) !important; white-space: nowrap; }}
        .nav-buttons button {{ white-space: nowrap; }}
        .main-container {{ max-width: 1100px; margin: 100px auto 40px auto; padding: 0 20px; position: relative; z-index: 10; }}
        /* Mobile: the fixed navbar can never fully cover the header — content starts below its worst-case wrapped height. */
        @media (max-width: 768px) {{ .main-container {{ margin-top: 120px; }} }}
        .page-header {{ border-left: 4px solid #FF5E00; padding-left: 20px; margin-bottom: 40px; }}
        .page-header h1 {{ font-family: 'Orbitron', sans-serif; font-size: clamp(1.15rem, 4.6vw, 2rem); color: #fff; margin: 0; text-transform: uppercase; letter-spacing: clamp(1px, 0.33vw, 3px); }}
        .page-header p {{ font-family: 'Orbitron', sans-serif; font-size: 0.9rem; color: #00B2FF; margin: 5px 0 0 0; text-transform: uppercase; }}
        footer {{ text-align: center; padding: 40px 0; font-family: 'Orbitron', sans-serif; font-size: 0.7rem; color: #666; border-top: 1px solid #222; margin-top: 60px; }}
    </style>
</head>
<body>
    <div class="grid-bg"></div><div class="gradient-overlay"></div><div class="scanlines"></div>
    <nav id="navbar">
        <div class="nav-container">
            <a href="#" class="logo-link" style="text-decoration: none; display: flex; align-items: center; gap: 10px;">
                <svg width="30" height="30" viewBox="0 0 40 40" xmlns="http://www.w3.org/2000/svg">
                    <polygon points="20,2 38,14 38,26 20,38 2,26 2,14" fill="none" stroke="#00B2FF" stroke-width="2"/>
                    <circle cx="20" cy="20" r="3" fill="#FF5E00"/>
                </svg>
                <span class="logo-text">{PRODUCT_NAME.upper()}</span>
            </a>
            <div class="nav-buttons" style="display: flex; align-items: center; gap: 12px;">
                <button id="sources-list-btn" type="button" style="background: transparent; border: 1px solid #00B2FF; color: #00B2FF; padding: 6px 14px; cursor: pointer; font-family: 'Orbitron', sans-serif; font-size: 0.65rem; letter-spacing: 1px; text-transform: uppercase; transition: 0.3s;" onmouseover="this.style.background='#00B2FF'; this.style.color='#000'" onmouseout="this.style.background='transparent'; this.style.color='#00B2FF'">SOURCES LIST</button>
                <button id="past-reports-btn" type="button" data-page-date="{date_str}" style="background: transparent; border: 1px solid #00B2FF; color: #00B2FF; padding: 6px 14px; cursor: pointer; font-family: 'Orbitron', sans-serif; font-size: 0.65rem; letter-spacing: 1px; text-transform: uppercase; transition: 0.3s;" onmouseover="this.style.background='#00B2FF'; this.style.color='#000'" onmouseout="this.style.background='transparent'; this.style.color='#00B2FF'">PAST REPORTS</button>
            </div>
        </div>
    </nav>
    <div class="main-container">
        <div class="page-header">
            <h1>Security Intelligence</h1>
            <p>Operational Report // {date_str} <span id="generated-at" data-generated-at="{generated_iso}">Generated {generated_utc_label} UTC</span></p>
        </div>
        <div class="intel-feed">{content_html}</div>
{cve_block}    </div>
    <footer>Generated automatically by {PRODUCT_NAME}</footer>
    <!--BRIEFING-WIDGET-->
    <style>
{OVERLAY_CSS}
{WIDGET_CSS}
{SOURCES_WIDGET_CSS}
    </style>
    {WIDGET_HTML}
    <script>
{OVERLAY_JS}
{WIDGET_JS}
    </script>
    {SOURCES_WIDGET_HTML}
    <script type="application/json" id="sources-data">{sources_json}</script>
    <script>
{SOURCES_WIDGET_JS}
    </script>
    <script>
{GENERATED_AT_JS}
    </script>
    <!--/BRIEFING-WIDGET-->
    <script>{js}</script>
</body>
</html>'''
    return full_html


# Template callables take (resolved, config, date_str) plus the per-run
# injectables generated_at= / sources_data= (see build_html).
TEMPLATES = {
    "cyberpunk-neon": build_html,
}
