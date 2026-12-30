#!/usr/bin/env python3
"""bot.py — renders the daily security briefing (Deliverable 4). Stdlib only.

CLI:
    python3 bot.py --clusters clusters.json --pool data/articles_pool.json
                  [--dry-run] [--publish] [--date YYYY-MM-DD] [--publish-root PATH]

The LLM synthesizer produces clusters.json with story objects that reference
pool articles by id only — NO urls/titles:
    [{"headline": str, "summary": str, "source_ids": ["a001", ...]}]
bot.py resolves each id from the pool into {"name","url","title"} for
rendering and fail-closed validates every story. Links can never be typed.

Exit codes:
    0  success (incl. idempotent no-change publish)
    2  validation error (unknown id, empty cluster, non-article URL, bad
       input, unknown template, bad --date, publish root not
       configured/found) — every violation listed on stderr
    3  too few stories (config min_stories, default 6)
    4  staged-file validation failed (--publish or --dry-run): the file
       actually written to the publish root was checked on disk and is
       not the expected complete report; the staged file is deleted,
       nothing else is touched

Default mode is --dry-run: stages the report at the publish root's
securitynews/<date>.html path (or out_dir/securitynews/<date>.html when the
out_dir kwarg is set), validates the staged file on disk, then deletes it —
the publish repo is left untouched. --publish is opt-in and runs the full
publish flow (stage -> validate -> archive sweep -> indexes/manifest ->
commit + push) against the GitHub Pages repo.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

import shell_check
import state
from config import ConfigError, load_config, parse_config, read_version

REPO_DIR = Path(__file__).resolve().parent.parent  # repo root (this file lives in src/)
CONFIG_PATH = str(REPO_DIR / "config.yaml")
TEMPLATE_DIR = str(REPO_DIR / "templates/electric-xtra")
PUBLISH_REPO_ENV = "CYBER_NEWS_PUBLISH_REPO"  # overrides config publish_repo
DATA_DIR = REPO_DIR / "data"
DEFAULT_POOL = str(DATA_DIR / "articles_pool.json")
STATE_PATH = str(DATA_DIR / ".state.json")

DEFAULT_MIN_STORIES = 6
# A URL is rejected when its path is a homepage/section page, i.e. the path
# (after trailing-slash normalization) is one of these.
SECTION_BLOCKLIST = ("/news/security/", "/security/", "/blog/", "/feed/")

# Dated report files: YYYY-MM-DD.html (the only names the publish flow scans).
DATED_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.html$")
ROOT_INDEX_HTML = (
    '<!DOCTYPE html><html><head><meta charset="utf-8">'
    '<meta http-equiv="refresh" content="0; url=/securitynews/">'
    '<title>Security Briefing</title></head><body>Redirecting to '
    "<a href=\"/securitynews/\">today's security briefing</a>.</body></html>"
)

# The per-story card footer label. build_html emits it exactly once per story,
# so it is a reliable story-count marker ("border-left: 4px solid #FF5E00" is
# NOT reliable: the .page-header CSS rule contains the same literal).
STORY_CARD_MARKER = "Verified Sources:"


def validate_staged_file(path, html, date_str, story_count):
    """Validate the staged report file ON DISK (not the in-memory html string).

    Returns a list of distinct reason strings; an empty list means the staged
    file is valid. This is the gate that replaces the old
    "file starts with <!DOCTYPE" check: it proves the file actually written to
    the publish root is the complete, well-formed report for date_str.
    """
    reasons = []
    if not os.path.isfile(path):
        return ["staged file missing: " + path]
    with open(path, "rb") as f:
        raw = f.read()
    if raw != html.encode("utf-8"):
        reasons.append("staged file does not match rendered html (bytes differ)")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return reasons + ["staged file is not valid utf-8"]
    if not text.strip():
        reasons.append("staged file is empty")
    else:
        if not text.lstrip().lower().startswith("<!doctype html"):
            reasons.append("staged file missing doctype")
        if "</html>" not in text.lower():
            reasons.append("staged file missing closing </html> tag")
    if 'data-page-date="{}"'.format(date_str) not in text:
        reasons.append("staged file missing data-page-date attribute for " + date_str)
    actual = text.count(STORY_CARD_MARKER)
    if actual != story_count:
        reasons.append("staged file story count is {}, expected {}".format(actual, story_count))
    for marker in ("<!--BRIEFING-WIDGET-->", "<!--/BRIEFING-WIDGET-->"):
        n = text.count(marker)
        if n != 1:
            reasons.append("staged file has {} {} marker(s), expected exactly 1".format(n, marker))
    try:
        if not shell_check.shell_identical(path):
            reasons.append("staged file shell differs from approved baseline")
    except SystemExit:
        reasons.append("staged file failed shell_check (bad input)")
    return reasons


class BotError(Exception):
    """Fail-closed input/validation error (exit 2)."""


def validate_report_date(date_str):
    """Validate a --date value (strict YYYY-MM-DD, real calendar date).
    Returns the string unchanged; raises BotError (exit 2) otherwise."""
    if not isinstance(date_str, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise BotError("invalid --date {!r}: expected YYYY-MM-DD".format(date_str))
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise BotError("invalid --date {!r}: not a real calendar date".format(date_str))
    return date_str


# -------------------------------------------------------------------- inputs
def load_clusters(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise BotError("clusters file not readable: {} ({})".format(path, exc))
    except ValueError as exc:
        raise BotError("clusters file is not valid JSON: {} ({})".format(path, exc))
    if not isinstance(data, list):
        raise BotError("clusters file must contain a JSON list of story objects")
    return data


def load_pool(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise BotError("pool file not readable: {} ({})".format(path, exc))
    except ValueError as exc:
        raise BotError("pool file is not valid JSON: {} ({})".format(path, exc))
    articles = data.get("articles") if isinstance(data, dict) else None
    if not isinstance(articles, list):
        raise BotError("pool file missing 'articles' list: {}".format(path))
    index = {}
    for article in articles:
        if not isinstance(article, dict):
            raise BotError("pool contains a non-object article entry: {!r}".format(article))
        for key in ("id", "source", "title", "url"):
            if not article.get(key):
                raise BotError("pool article {!r} missing '{}'".format(
                    article.get("id", "?"), key))
        index[article["id"]] = article
    return index


# ------------------------------------------------------------- validation
def is_article_url(url):
    """Defensive double-check: must look like a specific article, not a
    homepage/section page (empty path, known section blocklist, index.php)."""
    parts = urllib.parse.urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    path = parts.path
    if path in ("", "/"):
        return False
    normalized = path if path.endswith("/") else path + "/"
    if normalized in SECTION_BLOCKLIST:
        return False
    if path.endswith("/index.php"):
        return False
    return True


def validate_and_resolve(clusters, pool_index):
    """Fail-closed gate. Returns (resolved, errors).

    resolved: list of {"headline", "summary", "sources": [{"name","url","title"}]}
    — the exact shape build_html expects. errors: list of human-readable
    violations; if non-empty the caller must exit 2 without building.
    """
    if not isinstance(clusters, list) or not clusters:
        return [], ["clusters must be a non-empty list of story objects"]
    errors = []
    for i, cluster in enumerate(clusters):
        label = "cluster {}".format(i)
        if not isinstance(cluster, dict):
            errors.append("{}: must be a JSON object".format(label))
            continue
        if not isinstance(cluster.get("headline"), str) or not cluster["headline"].strip():
            errors.append("{}: missing 'headline'".format(label))
        if not isinstance(cluster.get("summary"), str) or not cluster["summary"].strip():
            errors.append("{}: missing 'summary'".format(label))
        source_ids = cluster.get("source_ids")
        if not isinstance(source_ids, list) or not source_ids:
            errors.append("{}: needs a non-empty 'source_ids' list".format(label))
            continue
        for sid in source_ids:
            article = pool_index.get(sid)
            if article is None:
                errors.append("{}: unknown source_id {!r} (not in pool)".format(label, sid))
                continue
            if not is_article_url(article["url"]):
                errors.append("{}: source_id {} resolves to a non-article URL: {}".format(
                    label, sid, article["url"]))
    if errors:
        return [], errors
    resolved = []
    for cluster in clusters:
        sources = []
        for sid in cluster["source_ids"]:
            article = pool_index[sid]
            sources.append({"name": article["source"],
                            "url": article["url"],
                            "title": article["title"]})
        resolved.append({"headline": cluster["headline"],
                         "summary": cluster["summary"],
                         "sources": sources})
    return resolved, []


def check_min_stories(story_count, min_stories):
    """Return the error message when below the gate, else None (exit 3)."""
    if story_count < min_stories:
        return "too few stories — run gather.py with a wider window or check feed health " \
               "({} < {})".format(story_count, min_stories)
    return None


# ------------------------------------------------------------ story ranking
IMPORTANCE_MIN = 0
IMPORTANCE_MAX = 10


def validate_importance(clusters):
    """Fail-closed validation of the optional ranking fields. Returns a list
    of violations (non-empty => caller exits 2). 'importance' is optional per
    cluster; when present it must be a number in 0-10 and a non-empty
    'importance_rationale' is required. A rationale without importance is
    also rejected."""
    errors = []
    if not isinstance(clusters, list):
        return errors
    for i, cluster in enumerate(clusters):
        label = "cluster {}".format(i)
        if not isinstance(cluster, dict):
            continue  # shape violations already reported by validate_and_resolve
        if "importance" in cluster:
            importance = cluster["importance"]
            if (isinstance(importance, bool)
                    or not isinstance(importance, (int, float))
                    or not (IMPORTANCE_MIN <= importance <= IMPORTANCE_MAX)):
                errors.append("{}: 'importance' must be a number between {} and {} (got {!r})".format(
                    label, IMPORTANCE_MIN, IMPORTANCE_MAX, importance))
            rationale = cluster.get("importance_rationale")
            if not isinstance(rationale, str) or not rationale.strip():
                errors.append("{}: 'importance' requires a non-empty 'importance_rationale'".format(label))
        elif "importance_rationale" in cluster:
            errors.append("{}: 'importance_rationale' given without 'importance'".format(label))
    return errors


def _published_ts(article):
    """Sortable timestamp (0.0 when absent/unparseable) for a pool article's
    ISO-8601 'published' string."""
    raw = article.get("published") if isinstance(article, dict) else None
    if not isinstance(raw, str):
        return 0.0
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return 0.0


def rank_stories(resolved, clusters, pool_index):
    """Rank resolved stories: machine coverage signal ALWAYS applies; agent
    'importance' (0-10, validated) takes precedence when present.

    Sort: (-importance, -coverage, latest published desc, original order).
    coverage = distinct source outlets of the story. Returns the reordered
    list of resolved items; the top story is flagged {"top_intel": True}."""
    if not isinstance(clusters, list) or not isinstance(resolved, list):
        return resolved
    entries = []
    for i, (cluster, item) in enumerate(zip(clusters, resolved)):
        importance = cluster.get("importance", 0)
        if isinstance(importance, bool) or not isinstance(importance, (int, float)):
            importance = 0  # malformed values were rejected before we get here
        coverage = len({source["name"] for source in item["sources"]})
        latest = 0.0
        for sid in cluster.get("source_ids", []):
            latest = max(latest, _published_ts(pool_index.get(sid)))
        entries.append((i, -importance, -coverage, -latest, item))
    entries.sort(key=lambda entry: (entry[1], entry[2], entry[3], entry[0]))
    ordered = [entry[4] for entry in entries]
    if ordered:
        ordered[0]["top_intel"] = True
    return ordered


# ------------------------------------------------------------------ render
# B1: calendar widget. The navbar button line and this block (markup, CSS,
# JS) are the only additive pieces; shell_check.py strips the widget block
# and the button line before hashing the shell. The page date is carried on
# the button as data-page-date (JS falls back to the filename, then the
# client date).
WIDGET_CSS = """
        /* B1: past-reports calendar widget (panel z-index 1100) */
        #briefing-widget-overlay { position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: 1100; background: rgba(0, 0, 0, 0.72); display: none; align-items: center; justify-content: center; }
        #briefing-widget-overlay.open { display: flex; }
        #briefing-widget-panel { background: rgba(5, 5, 5, 0.97); border: 1px solid #00B2FF; box-shadow: 0 0 32px rgba(0, 178, 255, 0.25); padding: 20px; width: 340px; max-width: calc(100vw - 32px); font-family: 'Rajdhani', sans-serif; color: #ccc; }
        .bw-titlebar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
        .bw-titlebar span { font-family: 'Orbitron', sans-serif; font-size: 0.8rem; color: #00B2FF; text-transform: uppercase; letter-spacing: 2px; }
        #bw-close { background: transparent; border: 1px solid #FF5E00; color: #FF5E00; cursor: pointer; padding: 2px 9px; font-family: 'Orbitron', sans-serif; font-size: 0.8rem; transition: 0.3s; }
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

    function openWidget() {
        todayStr = pageToday();
        if (view.y === 0) {
            var now = clientNow();
            view = { y: now.y, m: now.m };
        }
        overlay.classList.add("open");
        if (reportMap === null && status.textContent === "") {
            loadManifest();
        }
        render();
    }

    function closeWidget() {
        overlay.classList.remove("open");
    }

    btn.addEventListener("click", function () {
        if (overlay.classList.contains("open")) { closeWidget(); } else { openWidget(); }
    });
    closeBtn.addEventListener("click", closeWidget);
    overlay.addEventListener("click", function (e) {
        if (e.target === overlay) { closeWidget(); }
    });
    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") { closeWidget(); }
    });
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


def build_html(news_json, config, date_str=None):
    # Optional: --date overrides the report date shown in the page header.
    # Default call renders exactly as before (today's date).
    if date_str is None:
        date_str = datetime.now().strftime("%Y-%m-%d")
    
    def gen_link(s):
        return (f'<li style="margin-bottom: 8px; display: flex; align-items: baseline; gap: 8px;">'
                f'<span style="color: #00B2FF; font-size: 0.7rem; font-family: \'Orbitron\', sans-serif; white-space: nowrap; text-transform: uppercase;">[{s["name"]}]</span>'
                f'<a href="{s["url"]}" target="_blank" rel="noopener noreferrer" style="color: #FF5E00; text-decoration: none; font-size: 0.9rem; font-family: \'Rajdhani\', sans-serif;">{s["title"]}</a>'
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
            <div style="display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 10px;">
                <h3 style="color: #FF5E00; text-transform: uppercase; font-family: \'Orbitron\', sans-serif; font-size: 1.4rem; margin: 0; max-width: 85%;">{item['headline']}</h3>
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
    <title>Daily Intel Briefing | {date_str}</title>
    <link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@400;700;900&family=Rajdhani:wght@300;400;500;700&display=swap" rel="stylesheet">
    <style>
        {css}
        body {{ background-color: #050505 !important; color: #ccc !important; font-family: 'Rajdhani', sans-serif !important; margin: 0; padding: 0; }}
        .grid-bg, .gradient-overlay, .scanlines {{ position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: -1; }}
        #navbar {{ position: fixed !important; top: 0; left: 0; width: 100%; z-index: 1000 !important; background: rgba(0,0,0,0.9) !important; backdrop-filter: blur(10px); border-bottom: 1px solid #00B2FF !important; padding: 10px 0 !important; }}
        .nav-container {{ max-width: 1100px; margin: 0 auto; display: flex; justify-content: space-between; align-items: center; padding: 0 20px; }}
        .logo-text {{ font-family: 'Orbitron', sans-serif !important; font-weight: 900 !important; color: #00B2FF !important; letter-spacing: 2px !important; }}
        .main-container {{ max-width: 1100px; margin: 100px auto 40px auto; padding: 0 20px; position: relative; z-index: 10; }}
        .page-header {{ border-left: 4px solid #FF5E00; padding-left: 20px; margin-bottom: 40px; }}
        .page-header h1 {{ font-family: 'Orbitron', sans-serif; font-size: 2rem; color: #fff; margin: 0; text-transform: uppercase; letter-spacing: 3px; }}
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
                <span class="logo-text">DAILY INTEL BRIEFING</span>
            </a>
            <button id="past-reports-btn" type="button" data-page-date="{date_str}" style="background: transparent; border: 1px solid #00B2FF; color: #00B2FF; padding: 6px 14px; cursor: pointer; font-family: 'Orbitron', sans-serif; font-size: 0.65rem; letter-spacing: 1px; text-transform: uppercase; transition: 0.3s;" onmouseover="this.style.background='#00B2FF'; this.style.color='#000'" onmouseout="this.style.background='transparent'; this.style.color='#00B2FF'">PAST REPORTS</button>
        </div>
    </nav>
    <div class="main-container">
        <div class="page-header">
            <h1>Security Intelligence</h1>
            <p>Operational Report // {date_str}</p>
        </div>
        <div class="intel-feed">{content_html}</div>
    </div>
    <footer>Generated by Mike's Daily Security News Bot</footer>
    <!--BRIEFING-WIDGET-->
    <style>
{WIDGET_CSS}
    </style>
    {WIDGET_HTML}
    <script>
{WIDGET_JS}
    </script>
    <!--/BRIEFING-WIDGET-->
    <script>{js}</script>
</body>
</html>'''
    return full_html


TEMPLATES = {
    "cyberpunk-neon": build_html,
}


def get_template(name):
    try:
        return TEMPLATES[name]
    except KeyError:
        raise BotError("unknown template {!r} (registered: {})".format(
            name, ", ".join(sorted(TEMPLATES))))


# ------------------------------------------------------------------ publish
def _run_git(root, *args):
    """Run a git command in root; returns CompletedProcess (never raises)."""
    return subprocess.run(["git", "-C", str(root), *args],
                          capture_output=True, text=True)


def build_reports_manifest(securitynews_dir, archive_dir):
    """Scan securitynews/ and archive/ for dated reports (YYYY-MM-DD.html),
    excluding index.html and anything else. Returns deterministic JSON text:
    {"reports": [{"date": ..., "url": ...}, ...]} sorted by date DESC.
    No timestamps: same tree -> same bytes."""
    entries = []
    for dirname, prefix in ((securitynews_dir, "/securitynews/"),
                            (archive_dir, "/archive/")):
        path = Path(dirname)
        if not path.is_dir():
            continue
        for entry in path.iterdir():
            if entry.is_file():
                match = DATED_FILE_RE.match(entry.name)
                if match:
                    entries.append({"date": match.group(1),
                                    "url": prefix + entry.name})
    entries.sort(key=lambda item: item["date"], reverse=True)
    return json.dumps({"reports": entries}, indent=2) + "\n"


def resolve_publish_root(config, flag_root=None):
    """Publish root precedence: --publish-root flag > CYBER_NEWS_PUBLISH_REPO
    env > config `publish_repo` (top-level scalar; '~' expands). Fail-closed:
    an unset/placeholder value or a non-existent directory raises BotError so
    a fresh clone can never stage or publish into a phantom path. Nothing is
    created here — resolving never has side effects."""
    root = (flag_root or os.environ.get(PUBLISH_REPO_ENV)
            or config.get("publish_repo"))
    if not root or not str(root).strip():
        raise BotError(
            "publish root not configured — set `publish_repo` in config.yaml "
            "(local path of your GitHub Pages clone) or pass --publish-root")
    root = os.path.expanduser(str(root).strip())
    if "<" in root or ">" in root:
        raise BotError(
            "publish root not configured — {!r} is still the config.yaml "
            "placeholder — set `publish_repo` to your local GitHub Pages "
            "clone (or pass --publish-root)".format(root))
    if not os.path.isdir(root):
        raise BotError(
            "publish root {!r} does not exist — clone your GitHub Pages repo "
            "there (or fix `publish_repo` / pass --publish-root)".format(root))
    return root


def publish_to_github(html_content, date_str, root, story_count=None):
    """Publish flow against the GitHub Pages repo at root. The FILE WRITTEN TO
    DISK is the file that gets validated:

      1. verify worktree, best-effort pull
      2. stage securitynews/<date>.html on disk
      3. validate_staged_file on disk -> fail: (4, reasons), only the staged
         file is deleted, nothing else is touched
      4. ONLY after validation passes: archive sweep (git mv), byte-identical
         securitynews/index.html, root meta-refresh index.html, reports.json
      5. dirt guard: nothing but the touched paths may be dirty
      6. git add / commit / push

    Returns (exit_code, reasons): (0, []) on success (incl. idempotent
    no-change), (4, [...]) staged validation failed, (1, [...]) any
    git/staging/dirt failure. A push failure after a successful commit keeps
    the commit (loud error, (1, [...])). Every other failure rolls back
    exactly what this run changed (no git reset --hard / git clean)."""
    root = os.path.expanduser(str(root))
    res = _run_git(root, "rev-parse", "--is-inside-work-tree")
    if res.returncode != 0 or res.stdout.strip() != "true":
        print("ERROR: publish root {} is not a git worktree".format(root),
              file=sys.stderr)
        return (1, ["publish root is not a git worktree: " + root])
    res = _run_git(root, "pull", "--rebase", "--autostash")
    if res.returncode != 0:
        print("WARNING: git pull failed (continuing): {}".format(
            (res.stderr or res.stdout).strip()), file=sys.stderr)

    sec_dir = os.path.join(root, "securitynews")
    arc_dir = os.path.join(root, "archive")
    sec_dir_existed = os.path.isdir(sec_dir)
    arc_dir_existed = os.path.isdir(arc_dir)
    os.makedirs(sec_dir, exist_ok=True)
    os.makedirs(arc_dir, exist_ok=True)

    # Pre-state snapshot (used only to roll back what this run changed).
    pre_sec = set(os.listdir(sec_dir))
    pre_arc = set(os.listdir(arc_dir))
    pre_dated_existed = (date_str + ".html") in pre_sec
    pre_arc_dated_existed = (date_str + ".html") in pre_arc
    root_index_path = os.path.join(root, "index.html")
    manifest_path = os.path.join(root, "reports.json")
    pre_root_index_existed = os.path.exists(root_index_path)
    pre_manifest_existed = os.path.exists(manifest_path)

    touched = set(["securitynews/" + date_str + ".html",
                   "securitynews/index.html",
                   "index.html",
                   "reports.json"])
    moves_done = []       # dated names git mv'd securitynews/ -> archive/
    archive_removed = False
    commit_done = False

    def fail(code, reasons, rollback):
        for reason in reasons:
            print("ERROR: " + reason, file=sys.stderr)
        if rollback:
            _roll_back_publish(root, sec_dir, arc_dir, sec_dir_existed,
                               arc_dir_existed, pre_sec, pre_arc,
                               pre_dated_existed, pre_root_index_existed,
                               pre_manifest_existed, touched, moves_done,
                               archive_removed, date_str)
        return (code, reasons)

    # --- 1. Stage the dated report on disk ---------------------------------
    dated_path = os.path.join(sec_dir, date_str + ".html")
    with open(dated_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    # --- 2. Validate the staged file (on disk) ------------------------------
    if story_count is None:
        story_count = html_content.count(STORY_CARD_MARKER)
    reasons = validate_staged_file(dated_path, html_content, date_str, story_count)
    if reasons:
        # rollback=True: _roll_back_publish restores a PRE-EXISTING published
        # report from HEAD (republishing an existing date overwrites it in
        # step 1) and deletes the file only if this run created it. Deleting
        # unconditionally would wipe yesterday's live report on a bad rerun.
        return fail(4, reasons, rollback=True)

    # --- 3. Archive sweep: older dated reports go to archive/ via git mv ----
    for name in sorted(os.listdir(sec_dir)):
        match = DATED_FILE_RE.match(name)
        if not match or match.group(1) == date_str:
            continue
        src, dst = "securitynews/" + name, "archive/" + name
        res = _run_git(root, "mv", "-f", src, dst)
        if res.returncode != 0:
            return fail(1, ["git mv {} -> {} failed: {}".format(
                src, dst, res.stderr.strip())], rollback=True)
        moves_done.append(name)
        touched.add(src)
        touched.add(dst)
    # Republishing an old day: its stale archive copy is replaced by the
    # new file written into securitynews/, so drop the duplicate.
    if pre_arc_dated_existed:
        res = _run_git(root, "rm", "-f", "--", "archive/" + date_str + ".html")
        if res.returncode != 0:
            return fail(1, ["git rm archive/{}.html failed: {}".format(
                date_str, res.stderr.strip())], rollback=True)
        archive_removed = True
        touched.add("archive/" + date_str + ".html")

    # --- 4. Byte-identical securitynews/index.html + root redirect ----------
    with open(os.path.join(sec_dir, "index.html"), "wb") as out, \
            open(dated_path, "rb") as src:
        out.write(src.read())
    Path(root_index_path).write_text(ROOT_INDEX_HTML, encoding="utf-8")
    Path(manifest_path).write_text(
        build_reports_manifest(sec_dir, arc_dir), encoding="utf-8")

    # --- 5. Dirt guard: nothing but the touched paths may be dirty ----------
    # --untracked-files=all lists every untracked file individually: git
    # otherwise collapses an all-untracked dir to "?? dir/", which the
    # touched-path comparison would misread as a stray. Pathspecs are
    # limited to paths that exist, because git errors on a pathspec that
    # matches nothing (e.g. no archive/ was needed this run).
    specs = [p for p in ("securitynews", "archive", "reports.json",
                         "index.html")
             if os.path.exists(os.path.join(root, p))]
    res = _run_git(root, "status", "--porcelain", "--untracked-files=all",
                   "--", *specs)
    if res.returncode != 0:
        return fail(1, ["git status failed: " + res.stderr.strip()],
                    rollback=True)
    stray = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        # "XY PATH" or "XY ORIG -> PATH" (staged renames)
        parts = line[3:].split(" -> ")
        for part in parts:
            if part.endswith(".DS_Store") or part.endswith(".pyc"):
                continue
            if part not in touched:
                stray.append(part)
    if stray:
        return fail(1, ["unexpected changes in publish paths: "
                        + ", ".join(sorted(set(stray)))], rollback=True)

    # --- 6. Stage, commit, push current branch ------------------------------
    res = _run_git(root, "add", "-A", *specs)
    if res.returncode != 0:
        return fail(1, ["git add failed: " + res.stderr.strip()], rollback=True)
    res = _run_git(root, "status", "--porcelain", "--untracked-files=all",
                   "--", *specs)
    if res.returncode != 0:
        return fail(1, ["git status failed: " + res.stderr.strip()],
                    rollback=True)
    if res.stdout.strip():
        res = _run_git(root, "commit", "-m",
                       "Publish security news report {}".format(date_str))
        if res.returncode != 0:
            return fail(1, ["git commit failed: " + res.stderr.strip()],
                        rollback=True)
        commit_done = True
        res = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
        if res.returncode != 0:
            return fail(1, ["git rev-parse failed: " + res.stderr.strip()],
                        rollback=False)
        res = _run_git(root, "push", "origin", res.stdout.strip())
        if res.returncode != 0:
            # Commit succeeded: keep it, do NOT roll back, fail loud.
            return fail(1, ["git push failed: " + res.stderr.strip()],
                        rollback=False)
    else:
        print("No changes to publish for {} (already current).".format(date_str))
    return (0, [])


def _roll_back_publish(root, sec_dir, arc_dir, sec_dir_existed,
                       arc_dir_existed, pre_sec, pre_arc, pre_dated_existed,
                       pre_root_index_existed, pre_manifest_existed,
                       touched, moves_done, archive_removed, date_str):
    """Undo exactly what this run changed, in reverse forward order. Only
    called when the commit did NOT succeed. Never uses git reset --hard,
    git clean, or repo-wide checkout."""
    # Unstage everything this run staged (mixed reset, path-limited).
    # Pathspecs limited to paths that exist (git errors otherwise).
    specs = [p for p in ("securitynews", "archive", "reports.json",
                         "index.html")
             if os.path.exists(os.path.join(root, p))]
    _run_git(root, "reset", "--", *specs)
    root_index_path = os.path.join(root, "index.html")
    manifest_path = os.path.join(root, "reports.json")
    # Generated files: restore pre-existing copies from git, delete created ones.
    if os.path.exists(manifest_path):
        if pre_manifest_existed:
            _run_git(root, "checkout", "--", "reports.json")
        else:
            os.remove(manifest_path)
    if os.path.exists(root_index_path):
        if pre_root_index_existed:
            _run_git(root, "checkout", "--", "index.html")
        else:
            os.remove(root_index_path)
    sec_index = os.path.join(sec_dir, "index.html")
    if os.path.exists(sec_index):
        if "index.html" in pre_sec:
            _run_git(root, "checkout", "--", "securitynews/index.html")
        else:
            os.remove(sec_index)
    # Staged dated file: restore pre-existing copy, delete if created.
    dated_path = os.path.join(sec_dir, date_str + ".html")
    if os.path.exists(dated_path):
        if pre_dated_existed:
            _run_git(root, "checkout", "--", "securitynews/" + date_str + ".html")
        else:
            os.remove(dated_path)
    # Stale archive copy this run git rm'd: restore it.
    if archive_removed:
        _run_git(root, "checkout", "--", "archive/" + date_str + ".html")
    # Reverse each archive move. NOTE: the moves are already unstaged by the
    # path-limited reset above, so `archive/<name>` is UNTRACKED here and
    # `git mv` would refuse it ("not under version control") — move it back on
    # the filesystem and let git see it matches HEAD again.
    for name in reversed(moves_done):
        src, dst = os.path.join(arc_dir, name), os.path.join(sec_dir, name)
        if os.path.exists(src):
            os.replace(src, dst)
        if not os.path.exists(dst):
            _run_git(root, "checkout", "--", "securitynews/" + name)
    # Remove directories this run created, if they are empty again.
    for d, existed in ((arc_dir, arc_dir_existed), (sec_dir, sec_dir_existed)):
        if not existed and os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
    # Last-resort honesty: if anything this run touched is still dirty, say so
    # loudly instead of leaving the operator to discover a half-published repo.
    res = _run_git(root, "status", "--porcelain", "--untracked-files=all",
                   "--", *specs)
    leftover = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        for part in line[3:].split(" -> "):
            if part in touched and not (part.endswith(".DS_Store")
                                        or part.endswith(".pyc")):
                leftover.append(line.strip())
    if leftover:
        print("WARNING: rollback did not restore these publish-root paths, "
              "fix them by hand: {}".format("; ".join(sorted(set(leftover)))),
              file=sys.stderr)


# --------------------------------------------------------------------- main
def main(argv=None, out_dir=None):
    parser = argparse.ArgumentParser(
        description="Render the daily security briefing from clusters + "
                    "article pool.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes:\n"
               "  0  success (incl. idempotent no-change publish)\n"
               "  1  publish/git failure (a commit whose push failed is kept)\n"
               "  2  validation error (unknown id, empty cluster, non-article\n"
               "     URL, bad importance, unknown template, bad --date, bad\n"
               "     input) — every violation listed on stderr\n"
               "  3  too few stories (config min_stories, default 6)\n"
               "  4  staged-file validation failed: the file that would have\n"
               "     been published did not pass on-disk validation; the\n"
               "     staged file is deleted, nothing else is touched")
    parser.add_argument("--version", action="version",
                        version="cyber-news-bot " + read_version(),
                        help="print the version from the VERSION file and exit")
    parser.add_argument("--clusters", required=True,
                        help="clusters.json: [{headline, summary, source_ids}]")
    parser.add_argument("--pool", default=DEFAULT_POOL,
                        help="article pool JSON (default: data/articles_pool.json)")
    parser.add_argument("--config", default=CONFIG_PATH,
                        help="config.yaml path (default: project config)")
    parser.add_argument("--date", default=None,
                        help="report date YYYY-MM-DD (default: today); affects "
                             "filename, page header date and publish staging")
    parser.add_argument("--publish-root", default=None,
                        help="local GitHub Pages clone used by --publish and "
                             "dry-run staging (default: CYBER_NEWS_PUBLISH_REPO "
                             "env, else `publish_repo` from config.yaml)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=False,
                      help="stage + validate the report at the publish root, "
                           "then delete it; leaves the repo untouched (default)")
    mode.add_argument("--publish", action="store_true", default=False,
                      help="write to the GitHub Pages repo and push (opt-in)")
    args = parser.parse_args(argv)

    try:
        date_str = (validate_report_date(args.date) if args.date is not None
                    else datetime.now().strftime("%Y-%m-%d"))
        config = load_config(args.config)
        clusters = load_clusters(args.clusters)
        pool_index = load_pool(args.pool)
        template = get_template(config.get("template") or "cyberpunk-neon")
        resolved, errors = validate_and_resolve(clusters, pool_index)
        errors = errors + validate_importance(clusters)
    except (BotError, ConfigError) as exc:
        print("ERROR: {}".format(exc), file=sys.stderr)
        return 2

    if errors:
        print("ERROR: cluster validation failed ({} violation(s)):".format(len(errors)),
              file=sys.stderr)
        for error in errors:
            print("  - {}".format(error), file=sys.stderr)
        return 2

    min_stories = config.get("min_stories", DEFAULT_MIN_STORIES)
    try:
        min_stories = int(min_stories)
    except (TypeError, ValueError):
        min_stories = DEFAULT_MIN_STORIES
    message = check_min_stories(len(resolved), min_stories)
    if message:
        print("ERROR: {}".format(message), file=sys.stderr)
        return 3

    resolved = rank_stories(resolved, clusters, pool_index)
    html = template(resolved, config, date_str)
    story_count = len(resolved)
    # Publish root: --publish-root > CYBER_NEWS_PUBLISH_REPO env > config
    # publish_repo (fail-closed). Only resolved when the run can touch the
    # Pages repo — an out_dir-isolated dry-run never uses it.
    if args.publish or not out_dir:
        try:
            publish_root = resolve_publish_root(config, args.publish_root)
        except BotError as exc:
            print("ERROR: {}".format(exc), file=sys.stderr)
            return 2
    else:
        publish_root = args.publish_root
    if args.publish:
        code, reasons = publish_to_github(html, date_str, publish_root,
                                          story_count=story_count)
        if code != 0:
            print("Failed to publish report.", file=sys.stderr)
            return code
        print("Published: {}".format(os.path.join(
            publish_root, "securitynews", date_str + ".html")))
    else:
        # Dry-run: stage the report at the SAME path the publish flow uses
        # (out_dir wins for test isolation, else the resolved publish root),
        # validate the staged file on disk, then delete it. The publish root
        # is left untouched and no temp report files are ever written.
        stage_root = Path(out_dir) if out_dir else Path(publish_root)
        sec_dir = stage_root / "securitynews"
        sec_dir_existed = sec_dir.is_dir()
        sec_dir.mkdir(parents=True, exist_ok=True)
        dated_path = sec_dir / (date_str + ".html")
        dated_path.write_text(html, encoding="utf-8")
        reasons = validate_staged_file(str(dated_path), html, date_str,
                                       story_count)
        if reasons:
            dated_path.unlink()
            if not sec_dir_existed and sec_dir.is_dir() \
                    and not os.listdir(sec_dir):
                sec_dir.rmdir()
            for reason in reasons:
                print("ERROR: staged validation failed: " + reason,
                      file=sys.stderr)
            return 4
        print("STAGED VALIDATION PASSED: {}".format(dated_path))
        dated_path.unlink()
        if not sec_dir_existed and sec_dir.is_dir() and not os.listdir(sec_dir):
            sec_dir.rmdir()

    state_data = state.load_state(STATE_PATH)
    state_data["last_run_stories"] = len(resolved)
    state.save_state(STATE_PATH, state_data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
