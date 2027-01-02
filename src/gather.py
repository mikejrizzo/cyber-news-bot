#!/usr/bin/env python3
"""gather.py — feed aggregator (Deliverable 2). Stdlib only.

Fetches every source in sources.yaml (ThreadPoolExecutor, 6 workers,
25s timeout), parses RSS 2.0 / Atom / the CISA KEV JSON special cases, and
routes the NVD source's CVE records to the day-scoped dataset
data/cves.json instead of the pool. Articles are filtered by the lookback
window and deduped by normalized URL into data/articles_pool.json and
data/gather_report.json, then data/seen_urls.json is updated and
last_successful_run plus pool_date recorded in data/.state.json (unless
--keep-state, which reads state for dedupe/windowing but writes neither,
CVE dataset included). A source with a missing/null feed is an error, not
a skip. Per-source errors are reported, never fatal (exit 0). Two halt
rules fail the whole run BEFORE any data write, writing only
gather_report.json: exit 4 when every source failed (full outage), exit 5
when the run has no report material (empty pool AND empty day CVE store;
same-day-append with an existing pool and CVE-only days are fine). The
NVD feed gets one retry after NVD_RETRY_DELAY_S on a transient failure.

Same-day auto-append (no flag): a normal run that finds pool_date in
.state.json equal to today's local date (and a parseable pool on disk)
appends to that day's pool instead of replacing it — existing entries and
their ids are preserved byte-identical (cluster files stay valid), new
articles continue the id sequence, and the window start is clamped to
local midnight of that day. --keep-state skips the merge (it writes a
standalone delta pool and touches no state/seen); --force-full still
means a fresh pool, a cleared seen list, and reassigned ids.
"""
import argparse
import concurrent.futures
import email.utils
import html as html_mod
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import state
import logutil
from config import parse_config

REPO_DIR = Path(__file__).resolve().parent.parent  # repo root (this file lives in src/)
DEFAULT_CONFIG = REPO_DIR / "sources.yaml"
DEFAULT_APP_CONFIG = REPO_DIR / "config.yaml"
DATA_DIR = REPO_DIR / "data"
STATE_PATH = DATA_DIR / ".state.json"
SEEN_PATH = DATA_DIR / "seen_urls.json"
DEFAULT_LOGS_DIR = logutil.LOG_DIR

USER_AGENT = "Mozilla/5.0 (compatible; cyber-news-bot/1.0)"
TIMEOUT = 25
MAX_WORKERS = 6
DEFAULT_LOOKBACK_HOURS = 72
MAX_SEEN = 5000
SUMMARY_LIMIT = 300
KEV_URL = "https://www.cisa.gov/known-exploited-vulnerabilities-catalog"
KEV_FEED_MARKER = "known_exploited_vulnerabilities.json"
# NVD publishes no official RSS; sources.yaml carries the bare API 2.0
# endpoint and this marker dispatches it to fetch_nvd_api/build_cve_records,
# whose records go to the day-scoped data/cves.json — never the pool.
NVD_API_MARKER = "services.nvd.nist.gov/rest/json/cves/2.0"
NVD_PAGE_SIZE = 2000  # API 2.0 max results per request
# One throttled or failing NVD response gets exactly one retry after this
# delay: the API rate-limits (429 without a key, occasional 5xx), and an
# immediate retry would just trip the same limit. Tests monkeypatch to 0.
NVD_RETRY_DELAY_S = 10
NVD_RETRY_STATUSES = (429, 500, 502, 503, 504)


# ---------------------------------------------------------------- yaml parser
def _yaml_scalar(value):
    if value == "" or value == "null":
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_sources_yaml(text):
    """Parse the flat sources.yaml subset: `sources:` -> category keys ->
    list items of `key: value` pairs (quoted strings, bare strings, null).
    Returns {"sources": {category: [ {name, url, feed}, ... ]}}.
    """
    result = {"sources": {}}
    in_sources = False
    category = None
    item = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_sources = stripped.split(":", 1)[0].strip() == "sources"
            category = None
            item = None
            continue
        if not in_sources:
            continue
        if indent <= 2:
            category = stripped.split(":", 1)[0].strip()
            result["sources"].setdefault(category, [])
            item = None
            continue
        if stripped.startswith("- "):
            item = {}
            result["sources"][category].append(item)
            stripped = stripped[2:].strip()
        if item is not None and ":" in stripped:
            key, _, value = stripped.partition(":")
            item[key.strip()] = _yaml_scalar(value.strip())
    return result


# ------------------------------------------------------------------- helpers
def iso_utc(dt):
    return dt.astimezone(timezone.utc).isoformat()


def parse_date(value):
    """RFC-822 or ISO-8601 (trailing Z or offset) -> tz-aware UTC datetime."""
    if not value:
        return None
    value = value.strip()
    dt = None
    if "T" in value or re.match(r"^\d{4}-", value):
        candidate = value
        if candidate.endswith(("Z", "z")):
            candidate = candidate[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            dt = None
        if dt is None:
            # SQL-style timestamps without offset, e.g. Cisco PSIRT RSS
            # "2026-12-21 21:31:42.0" — 3.9's fromisoformat rejects them.
            # Naive values are read as UTC below.
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(value, fmt)
                    break
                except ValueError:
                    continue
    if dt is None:
        try:
            dt = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def clean_text(value, limit=SUMMARY_LIMIT):
    """Strip HTML tags, unescape entities, collapse whitespace, cap length."""
    if value is None:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(value))
    text = html_mod.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit].rstrip()


def _local(tag):
    return tag.split("}")[-1]


def _child_text(node, names):
    for child in node:
        if _local(child.tag) in names:
            return (child.text or "").strip()
    return ""


def _article(title, url, published, summary):
    return {
        "title": re.sub(r"\s+", " ", title or "").strip(),
        "url": (url or "").strip(),
        "published": iso_utc(published) if published else None,
        "summary": clean_text(summary),
    }


# ------------------------------------------------------------------ feed parse
def _rss_items(root):
    articles = []
    for item in root.iter():
        if _local(item.tag) != "item":
            continue
        title = _child_text(item, {"title"})
        link = _child_text(item, {"link"})
        if not title or not link:
            continue
        published = parse_date(_child_text(item, {"pubDate", "dc:date", "date"}))
        description = _child_text(item, {"description", "summary"})
        articles.append(_article(title, link, published, description))
    return articles


def _atom_entries(root):
    articles = []
    for entry in root.iter():
        if _local(entry.tag) != "entry":
            continue
        title = _child_text(entry, {"title"})
        links = [c for c in entry if _local(c.tag) == "link"]
        alternate = [c for c in links if c.get("rel", "alternate") == "alternate"]
        chosen = alternate or links
        link = chosen[0].get("href", "") if chosen else ""
        if not title or not link:
            continue
        published = parse_date(_child_text(entry, {"published", "updated"}))
        summary = _child_text(entry, {"summary"}) or _child_text(entry, {"content"})
        articles.append(_article(title, link, published, summary))
    return articles


def parse_feed(xml_text, now_dt=None):
    """Parse RSS 2.0 or Atom XML -> raw article dicts (published filled in
    with gather time when the entry has no date)."""
    now_dt = now_dt or datetime.now(timezone.utc)
    root = ET.fromstring(xml_text)
    if _local(root.tag) == "rss":
        articles = _rss_items(root)
    elif _local(root.tag) == "feed":
        articles = _atom_entries(root)
    else:
        raise ValueError("unrecognized feed root: {!r}".format(root.tag))
    for article in articles:
        if article["published"] is None:
            article["published"] = iso_utc(now_dt)
    return articles


def parse_kev_json(payload, now_dt, start_dt):
    """CISA KEV special case: one article per vuln added inside [start, now]."""
    articles = []
    for vuln in payload.get("vulnerabilities", []):
        added = parse_date(vuln.get("dateAdded") or "")
        if added is None or not (start_dt <= added <= now_dt):
            continue
        cve = vuln.get("cveID", "")
        title = "CISA KEV: {} — {} {}".format(
            cve, vuln.get("vendorProject", ""), vuln.get("product", ""))
        articles.append({
            "title": re.sub(r"\s+", " ", title).strip(),
            "url": KEV_URL,
            "published": iso_utc(added),
            "summary": "{} (added {})".format(vuln.get("name", ""), vuln.get("dateAdded", "")),
            "_kev": cve,
        })
    return articles


def _nvd_stamp(dt):
    """NVD API 2.0 timestamp: UTC with millisecond precision and Z suffix."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _nvd_api_url(base_url, start_dt, now_dt):
    """Windowed NVD API 2.0 query URL (server-side pubStartDate/pubEndDate)."""
    return "{}?resultsPerPage={}&pubStartDate={}&pubEndDate={}".format(
        base_url, NVD_PAGE_SIZE, _nvd_stamp(start_dt), _nvd_stamp(now_dt))


CVSS_METRIC_KEYS = ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30",
                    "cvssMetricV2")


def _nvd_cvss(metrics):
    """Best-available CVSS from an NVD metrics object: newest scheme first
    (V4.0 > V3.1 > V3.0 > v2), preferring the primary entry inside a list;
    the first non-empty list wins. None when the CVE has no metrics."""
    for key in CVSS_METRIC_KEYS:
        entries = [e for e in (metrics.get(key) or []) if isinstance(e, dict)]
        if not entries:
            continue
        entry = next((e for e in entries if e.get("primary") is True),
                     entries[0])
        data = entry.get("cvssData") or {}
        severity = data.get("baseSeverity") or data.get("severity") or ""
        return {"score": data.get("baseScore"),
                "severity": str(severity).upper()}
    return None


def build_cve_records(vulns, now_dt, start_dt):
    """NVD API 2.0 special case: one record per CVE published inside
    [start, now] (the query is windowed server-side; re-checked here).
    Records feed the day-scoped data/cves.json store, never the article
    pool; dates keep NVD's own format and `raw` carries the untouched
    cve object. Descriptions are whitespace-collapsed but uncapped."""
    records = []
    for vuln in vulns:
        cve = vuln.get("cve") or {}
        cve_id = (cve.get("id") or "").strip()
        published = parse_date(cve.get("published") or "")
        if published is None or not cve_id:
            continue
        if not (start_dt <= published <= now_dt):
            continue
        desc = ""
        for item in cve.get("descriptions", []):
            if item.get("lang", "").lower().startswith("en"):
                desc = item.get("value", "")
                break
        weaknesses = []
        for weakness in cve.get("weaknesses", []):
            for d in weakness.get("description", []):
                value = (d.get("value") or "").strip()
                if value and value != "None" and value not in weaknesses:
                    weaknesses.append(value)
        references = []
        for ref in cve.get("references", []):
            url = (ref.get("url") or "").strip()
            if url and url not in references:
                references.append(url)
        records.append({
            "id": cve_id,
            "published": cve.get("published", ""),
            "last_modified": cve.get("lastModified", ""),
            "status": cve.get("vulnStatus", ""),
            "source_identifier": cve.get("sourceIdentifier", ""),
            "description": re.sub(r"\s+", " ", desc).strip(),
            "cvss": _nvd_cvss(cve.get("metrics") or {}),
            "weaknesses": weaknesses,
            "references": references,
            "raw": cve,
        })
    return records


def load_cves(path):
    """Return the CVE payload dict from a cves.json, or None when the file
    is missing/unparseable/shaped-unexpectedly (the merge then starts
    fresh)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or "cve_date" not in data
            or not isinstance(data.get("cves"), dict)):
        return None
    return data


def merge_cves_file(existing, new_records, now_dt):
    """Day-scoped CVE merge (mirrors merge_pool semantics for records):
    missing/unreadable existing payload or a different cve_date starts a
    fresh store; same-day keeps existing records untouched — an id already
    present is never overwritten and counts as deduped — and appends the
    rest. `updated` is always the run time. Returns (payload, written,
    deduped)."""
    today = local_date(now_dt)
    cves = {}
    if isinstance(existing, dict) and existing.get("cve_date") == today:
        cves.update(existing.get("cves") or {})
    written = deduped = 0
    for record in new_records:
        cve_id = record.get("id")
        if cve_id in cves:
            deduped += 1
            continue
        cves[cve_id] = record
        written += 1
    return ({"cve_date": today, "updated": iso_utc(now_dt), "cves": cves},
            written, deduped)


def save_cves(path, payload):
    """Atomically write the CVE store (tmp + os.replace, state.py style)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = "{}.tmp".format(path)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def fetch_nvd_api(base_url, start_dt, now_dt):
    """Fetch the windowed CVE list from the NVD API 2.0, paginating via
    startRecord; returns the combined 'vulnerabilities' entries. Anonymous
    use is rate-limited at 5 requests/30s, so pause between pages unless
    NVD_API_KEY is set."""
    url = _nvd_api_url(base_url, start_dt, now_dt)
    headers = {"User-Agent": USER_AGENT}
    api_key = os.environ.get("NVD_API_KEY", "").strip()
    if api_key:
        headers["apiKey"] = api_key
    vulns, fetched, total = [], 0, None
    while total is None or fetched < total:
        page_url = url if fetched == 0 else "{}&startRecord={}".format(url, fetched)
        req = urllib.request.Request(page_url, headers=headers)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            page = json.loads(resp.read().decode("utf-8", "replace"))
        page_vulns = page.get("vulnerabilities", [])
        total = int(page.get("totalResults", 0))
        if not page_vulns:
            break
        vulns.extend(page_vulns)
        fetched += len(page_vulns)
        if fetched < total and not api_key:
            time.sleep(7)  # NIST anonymous limit: 5 requests per rolling 30s
    return vulns


# ------------------------------------------------------------- fetch + filter
def fetch_feed(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def _warn(logger, message):
    """WARNING-level gather line. logutil.GatherLogger (frozen) knows only
    info/error, so warnings go straight through logutil.log_line with the
    logger's own directory, enabled flag and clock; a missing or foreign
    logger (direct unit-test calls) drops the line instead of raising."""
    log_dir = getattr(logger, "_log_dir", None)
    if log_dir is None or not getattr(logger, "_enabled", False):
        return
    now_fn = getattr(logger, "_now", None)
    logutil.log_line(log_dir, "WARNING", message, now_fn() if now_fn else None)


def _nvd_retryable(exc):
    """Transient NVD failure worth exactly one retry: an HTTPError with a
    retry status, or a transport error/timeout (urlopen wraps transport
    failures in URLError; a stalled read leaks socket.timeout)."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in NVD_RETRY_STATUSES
    return isinstance(exc, (urllib.error.URLError, socket.timeout, OSError))


def fetch_source(name, feed_url, now_dt, start_dt, logger=None):
    """Fetch + parse one source. Returns (status, count, articles, error).
    For an NVD-marked feed the third slot carries CVE records, not
    articles; the collect loop dispatches on the feed marker. A transient
    NVD failure logs one WARNING and retries once after NVD_RETRY_DELAY_S;
    any other failure — or a second failure — returns the ordinary error
    path, so exactly one ERROR line is logged for the source downstream."""
    if not feed_url:
        return "error", 0, [], "no feed configured for source {}".format(name)
    if NVD_API_MARKER in feed_url:
        try:
            vulns = fetch_nvd_api(feed_url, start_dt, now_dt)
            records = build_cve_records(vulns, now_dt, start_dt)
        except Exception as exc:
            if not _nvd_retryable(exc):
                return "error", 0, [], _fetch_error(exc)
            _warn(logger, "gather source={} phase=fetch retry=1 delay_s={} "
                  "error={}".format(name, NVD_RETRY_DELAY_S, _fetch_error(exc)))
            time.sleep(NVD_RETRY_DELAY_S)
            try:
                vulns = fetch_nvd_api(feed_url, start_dt, now_dt)
                records = build_cve_records(vulns, now_dt, start_dt)
            except Exception as exc2:
                return "error", 0, [], _fetch_error(exc2)
            if logger is not None:
                logger.info("gather source={} phase=fetch retried=1".format(name))
        return "ok", len(records), records, None
    try:
        raw = fetch_feed(feed_url)
    except Exception as exc:
        return "error", 0, [], _fetch_error(exc)
    try:
        text = raw.decode("utf-8", "replace")
        if KEV_FEED_MARKER in feed_url:
            articles = parse_kev_json(json.loads(text), now_dt, start_dt)
        else:
            articles = parse_feed(text, now_dt)
    except Exception as exc:
        snippet = _body_snippet(text)
        return "error", 0, [], "parse {}: {} | body: {}".format(
            type(exc).__name__, exc, snippet)
    return "ok", len(articles), articles, None


def _body_snippet(body_bytes, limit=400):
    """First `limit` chars of a response body, whitespace collapsed, with an
    explicit …(+N bytes) truncation marker. '' when no body is available."""
    if body_bytes is None:
        return ""
    text = re.sub(r"\s+", " ", body_bytes.decode("utf-8", "replace")).strip()
    if len(text) <= limit:
        return text
    return "{}…(+{} bytes)".format(text[:limit], len(text) - limit)


def _fetch_error(exc):
    """Enriched error string for a failed fetch: exception type, HTTPError
    status+reason / URLError reason (plain message otherwise), plus a body
    snippet when one is readable (body=<unavailable> when it is not)."""
    extra = ""
    body = None
    if isinstance(exc, urllib.error.HTTPError):
        extra = " {} {}".format(exc.code, exc.reason)
        try:
            body = exc.read()
        except Exception:
            body = None
    elif isinstance(exc, urllib.error.URLError):
        extra = " {}".format(exc.reason)
    if not extra:
        extra = " {}".format(exc)
    snippet = _body_snippet(body)
    body_part = "body: {}".format(snippet) if snippet else "body=<unavailable>"
    return "{}:{} | {}".format(type(exc).__name__, extra, body_part)


def _timed_fetch(name, feed_url, now_dt, start_dt, logger=None):
    """fetch_source wrapper adding elapsed_ms: (status, count, articles,
    error, elapsed_ms). Keeps fetch_source's pinned 4-tuple untouched;
    the logger only feeds the NVD retry WARNING."""
    started = time.monotonic()
    status, count, articles, error = fetch_source(
        name, feed_url, now_dt, start_dt, logger=logger)
    return status, count, articles, error, int((time.monotonic() - started) * 1000)


def _print_source_table(sources, results):
    """Machine-parseable stdout per-source table (name, status, count, and
    the error text when one landed). Printed on healthy AND halted runs."""
    for src in sources:
        status, count, _, error, _ = results[src.get("name")]
        line = "{:<36} {:<8} {:>4}".format(src.get("name") or "?", status, count)
        if error:
            line += "  {}".format(error)
        print(line)


def load_app_config(path):
    """Read the app config (config.yaml). A missing/unreadable file returns {}
    so callers can apply defaults; parsing itself never raises (mini-parser)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return {}
    return parse_config(text)


def normalize_url(url):
    """Lowercase scheme+host, drop utm_*/fbclid/ref params, strip trailing /."""
    p = urllib.parse.urlsplit(url.strip())
    host = (p.hostname or "").lower()
    netloc = host + (":{}".format(p.port) if p.port else "")
    path = p.path or ""
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    kept = []
    for k, v in urllib.parse.parse_qsl(p.query):
        kl = k.lower()
        if kl.startswith("utm_") or kl in ("fbclid", "ref"):
            continue
        kept.append((k, v))
    query = urllib.parse.urlencode(kept)
    out = "{}://{}{}".format(p.scheme.lower(), netloc, path)
    return out + ("?" + query if query else "")


def dedupe_key(article):
    key = normalize_url(article["url"])
    if article.get("_kev"):
        # KEV articles all share the catalog URL; key by CVE so one article
        # survives per addition (spec step 4) while staying dedupe-safe.
        key += "#" + article["_kev"]
    return key


def _seen_set(entries):
    seen = set()
    for entry in (entries or ()):
        # seen_urls stores normalized keys; normalize defensively, but leave
        # KEV keys (which carry a #cve fragment) untouched.
        seen.add(entry if "#" in entry else normalize_url(entry))
    return seen


def dedupe(articles, seen=None):
    """Drop URL duplicates and previously-seen items. Returns (kept, fresh)."""
    seen_set = _seen_set(seen)
    kept, fresh = [], set()
    for article in articles:
        key = dedupe_key(article)
        if key in seen_set or key in fresh:
            continue
        fresh.add(key)
        kept.append(article)
    return kept, fresh


def filter_window(articles, start_dt):
    return [a for a in articles
            if parse_date(a["published"]) is not None
            and parse_date(a["published"]) >= start_dt]


def compute_window(now_dt, state_data, lookback_hours, force_full):
    """Effective window start. Explicit --lookback-hours wins; --force-full
    (and missing state) mean the full default 72h; otherwise the state-based
    max(last_successful_run - 12h, now - 168h)."""
    if lookback_hours is not None:
        return now_dt - timedelta(hours=lookback_hours), float(lookback_hours)
    if not force_full:
        last = state_data.get("last_successful_run")
        last_dt = parse_date(last) if last else None
        if last_dt is not None:
            start = max(last_dt - timedelta(hours=12),
                        now_dt - timedelta(hours=168))
            hours = round((now_dt - start).total_seconds() / 3600, 1)
            return start, hours
    return now_dt - timedelta(hours=DEFAULT_LOOKBACK_HOURS), float(DEFAULT_LOOKBACK_HOURS)


def local_date(dt):
    """Local calendar day (YYYY-MM-DD) of a tz-aware datetime."""
    return dt.astimezone().strftime("%Y-%m-%d")


def local_midnight(dt):
    """Start of dt's local calendar day, as a tz-aware datetime."""
    local = dt.astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _id_sort_key(a):
    dt = parse_date(a["published"]) or datetime.min.replace(tzinfo=timezone.utc)
    return (dt, a["url"])


def assign_ids(articles, start_id=1):
    ordered = sorted(articles, key=_id_sort_key, reverse=True)
    return [{"id": "a{:03d}".format(start_id + i), "source": a["source"], "title": a["title"],
             "url": a["url"], "published": a["published"], "summary": a["summary"]}
            for i, a in enumerate(ordered)]


def merge_pool(existing, new_articles):
    """Same-day append: existing entries are kept untouched (byte-identical,
    ids included); new articles get ids continuing after the highest
    existing numeric id, ordered by the same key assign_ids uses. The
    merged list is existing + new."""
    highest = 0
    for entry in existing:
        m = re.fullmatch(r"a(\d+)", str(entry.get("id", "")))
        if m:
            highest = max(highest, int(m.group(1)))
    return list(existing) + assign_ids(new_articles, start_id=highest + 1)


def load_pool(path):
    """Return the articles list from an articles_pool.json, or None when the
    file is missing/unparseable/shaped-unexpectedly (same-day mode then
    falls back to a fresh pool)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("articles"), list):
        return None
    for entry in data["articles"]:
        if not isinstance(entry, dict) or "id" not in entry or "url" not in entry:
            return None
    return data["articles"]


# -------------------------------------------------------------------- outputs
def load_seen(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x) for x in data]
    except (OSError, ValueError):
        pass
    return []


def save_seen(path, keys):
    unique = list(dict.fromkeys(keys))[-MAX_SEEN:]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(unique) + "\n", encoding="utf-8")


class _Progress:
    """Cosmetic stderr progress for the orchestrator to watch: one
    newline-terminated line per completed source, plus a start line and a
    final `done in Ns` line. Never \r-overwritten, never tqdm, never touches
    stdout, and never raises — progress is optional output."""

    BAR_WIDTH = 20

    def __init__(self, total, enabled=True):
        self.total = total
        self.enabled = bool(enabled) and total > 0
        self.done = 0
        self.ok = 0
        self.err = 0
        self._start = time.monotonic()
        self._last_name = "-"
        self._last_count = 0
        self._last_secs = 0.0
        if self.enabled:
            self._emit()

    def update(self, name, count, status, elapsed_ms):
        if not self.enabled:
            return
        self.done += 1
        self._last_name = name or "?"
        self._last_count = count
        self._last_secs = elapsed_ms / 1000.0
        if status == "ok":
            self.ok += 1
        elif status == "error":
            self.err += 1
        self._emit()

    def _emit(self):
        try:
            filled = int(self.done * self.BAR_WIDTH / self.total)
            bar = "█" * filled + "░" * (self.BAR_WIDTH - filled)
            head = "[{}/{}] {} {}% ok={} err={}".format(
                self.done, self.total, bar, int(round(self.done * 100 / self.total)),
                self.ok, self.err)
            if self.done == 0:
                tail = "last=- eta=-"
            elif self.done < self.total:
                eta = ((time.monotonic() - self._start) / self.done
                       * (self.total - self.done))
                tail = "last={} ({} arts, {:.1f}s) eta={}s".format(
                    self._last_name, self._last_count, self._last_secs, int(eta))
            else:
                tail = "last={} ({} arts, {:.1f}s) done in {:.1f}s".format(
                    self._last_name, self._last_count, self._last_secs,
                    time.monotonic() - self._start)
            sys.stderr.write(head + " " + tail + "\n")
        except Exception:
            pass  # cosmetic only: a write failure must never break the run


# ----------------------------------------------------------------------- main
def run(config_path=DEFAULT_CONFIG, lookback_hours=None, force_full=False,
        now_dt=None, data_dir=DATA_DIR, state_path=STATE_PATH, seen_path=SEEN_PATH,
        app_config_path=DEFAULT_APP_CONFIG, logs_dir=None, progress=True,
        now_fn=None, keep_state=False):
    run_started = time.monotonic()
    now_dt = now_dt or datetime.now(timezone.utc)
    data_dir = Path(data_dir)
    config_text = Path(config_path).read_text(encoding="utf-8")
    parsed = parse_sources_yaml(config_text)
    sources = []
    for category in sorted(parsed["sources"]):
        sources.extend(parsed["sources"][category])
    state_data = state.load_state(state_path)
    start_dt, hours = compute_window(now_dt, state_data, lookback_hours, force_full)

    # Same-day auto-append (no flag): a normal second-or-later run of the
    # same local day grows the existing pool instead of replacing it, so the
    # pool ids today's cluster file references stay valid. --keep-state
    # (exploratory) and --force-full skip it; a missing/unparseable pool
    # falls back to fresh.
    today = local_date(now_dt)
    same_day = (not force_full and not keep_state
                and state_data.get("pool_date") == today)
    existing_pool = []
    if same_day:
        loaded_pool = load_pool(data_dir / "articles_pool.json")
        if loaded_pool is None:
            same_day = False
        else:
            existing_pool = loaded_pool
    mode = "same-day-append" if same_day else "fresh"
    if same_day:
        # "New since the previous run" means new *today*: clamp the window
        # start to local midnight (seen_urls still drops anything re-served
        # by the feeds from earlier in the day).
        midnight = local_midnight(now_dt)
        if midnight > start_dt:
            start_dt = midnight
            hours = round((now_dt - start_dt).total_seconds() / 3600, 1)

    # App config is optional: a missing file just means defaults
    # (logging on, 7-day retention) — sources.yaml is the only required one.
    app_config = load_app_config(app_config_path)
    logging_on = logutil.log_enabled(app_config)
    retention = logutil.retention_days(app_config)
    log_dir = Path(logs_dir) if logs_dir is not None else DEFAULT_LOGS_DIR
    if logging_on:
        logutil.rotate_logs(log_dir, retention)
    logger = logutil.GatherLogger(log_dir, logging_on, now_fn=now_fn)
    logger.info(
        "START window_start={} hours={} force_full={} mode={} sources={} "
        "sources_yaml={} log_file={} retention_days={} logging={}".format(
            iso_utc(start_dt), hours, force_full, mode, len(sources), config_path,
            logutil.daily_log_path(log_dir, now_dt), retention, logging_on))

    progresser = _Progress(len(sources), progress)

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(_timed_fetch, s.get("name"), s.get("feed"),
                               now_dt, start_dt, logger): s for s in sources}
        for future in concurrent.futures.as_completed(futures):
            src = futures[future]
            name = src.get("name")
            try:
                status, count, articles, error, elapsed_ms = future.result()
            except Exception as exc:  # a worker must never crash the run
                status, count, articles, error, elapsed_ms = \
                    "error", 0, [], "unexpected: {}".format(exc), 0
            results[name] = (status, count, articles, error, elapsed_ms)
            progresser.update(name, count, status, elapsed_ms)
            # Logged the moment the source finishes (not after the pool drains)
            # so a slow or hung feed is visible while the run is still going;
            # in_window/kept are only known after dedupe -> phase=collect line.
            logger.info(
                "source={} status={} feed={} fetched={} elapsed_ms={} "
                "phase=fetch".format(
                    name, status, src.get("feed"), count, elapsed_ms))
            if status == "error" and error:
                if src.get("feed"):
                    logger.error(
                        "source={} GET {} User-Agent: {} elapsed_ms={} | {}".format(
                            name, src.get("feed"), USER_AGENT, elapsed_ms, error))
                else:
                    # No fetch was ever attempted: log the reason, not a GET.
                    logger.error(
                        "source={} no-feed elapsed_ms={} | {}".format(
                            name, elapsed_ms, error))

    # Day-scoped CVE dataset: NVD records never reach the pool. The file's
    # own cve_date decides append-vs-fresh (mirroring pool_date for the
    # pool); --force-full rebuilds it from scratch, --keep-state leaves the
    # file untouched (the running store above still merges for counts).
    cve_path = data_dir / "cves.json"
    cve_store = None if force_full else load_cves(cve_path)
    saw_cve_source = False

    # Per-source window + first-seen dedupe in source order: the same ordered
    # stream the old global dedupe saw, so kept/fresh are unchanged, while
    # each source keeps its own in_window/kept counts for logging.
    seen_set = _seen_set([] if force_full else load_seen(seen_path))
    kept, fresh = [], set()
    per_source = {}
    for src in sources:
        name = src.get("name")
        feed = src.get("feed")
        status, count, articles, error, elapsed_ms = results.get(
            name, ("error", 0, [], "no result", 0))
        if feed and NVD_API_MARKER in feed:
            # CVE records: window-filtered at build time, id-merged here;
            # no source annotation, no URL dedupe, never the pool.
            saw_cve_source = True
            cve_store, cve_written, cve_deduped = merge_cves_file(
                cve_store, articles, now_dt)
            per_source[name] = (status, count, cve_written, cve_deduped,
                                error, elapsed_ms)
            logger.info(
                "source={} status={} feed={} fetched={} cves_written={} "
                "cves_deduped={} elapsed_ms={} phase=collect".format(
                    name, status, feed, count, cve_written, cve_deduped,
                    elapsed_ms))
            continue
        for article in articles:
            article["source"] = name
        windowed = filter_window(articles, start_dt)
        source_kept = 0
        for article in windowed:
            key = dedupe_key(article)
            if key in seen_set or key in fresh:
                continue
            fresh.add(key)
            kept.append(article)
            source_kept += 1
        per_source[name] = (status, count, len(windowed), source_kept,
                            error, elapsed_ms)
        logger.info(
            "source={} status={} feed={} fetched={} in_window={} kept={} "
            "elapsed_ms={} phase=collect".format(
                name, status, src.get("feed"), count, len(windowed),
                source_kept, elapsed_ms))
        # Failure detail is logged the moment the fetch fails (completion
        # loop above), so a hung pool still leaves every finished error on disk.

    if same_day:
        logger.info(
            "phase=collect mode=same-day-append existing={} new={}".format(
                len(existing_pool), len(kept)))

    if same_day:
        pool_articles = merge_pool(existing_pool, kept)
    else:
        pool_articles = assign_ids(kept)

    # HALT rules. A run that produced nothing publishable must not masquerade
    # as a healthy day. Evaluated BEFORE any data_dir write, in order:
    #   all sources failed              -> exit 4 (full outage)
    #   empty pool AND empty CVE store  -> exit 5 (no report material)
    # A same-day-append with a non-empty pool on disk already has material
    # and never halts on rule 2; an empty pool with CVE records renders a
    # CVE-only page and likewise does not halt. A halted run writes ONLY
    # gather_report.json — articles_pool.json, cves.json, seen_urls.json and
    # .state.json stay untouched so the next run re-fetches the same window.
    # --keep-state evaluates the same conditions; its halt writes the health
    # report too (the report is not pipeline state).
    statuses = [per_source[s.get("name")][0] for s in sources]
    cve_count = len((cve_store or {}).get("cves") or {})
    halt_reason = None
    if sources and all(s == "error" for s in statuses):
        halt_reason = "all_sources_failed"
    elif (not pool_articles and not cve_count
          and not (same_day and existing_pool)):
        halt_reason = "no_report_material"

    data_dir.mkdir(parents=True, exist_ok=True)
    generated_at = iso_utc(now_dt)
    report_json = json.dumps(
        {"generated_at": generated_at, "lookback_hours": hours, "mode": mode,
         "new_articles": len(kept),
         "sources": [{"name": s.get("name"), "feed": s.get("feed"),
                      "status": per_source[s.get("name")][0],
                      "count": per_source[s.get("name")][1],
                      "error": per_source[s.get("name")][4],
                      "elapsed_ms": per_source[s.get("name")][5]}
                     for s in sources]},
        indent=2) + "\n"
    contributing = len({a["source"] for a in kept})
    pool_line = "POOL: {} articles from {}/{} sources".format(
        len(pool_articles), contributing, len(sources))
    if same_day:
        pool_line += " ({} new this run)".format(len(kept))
    if halt_reason:
        exit_code = 4 if halt_reason == "all_sources_failed" else 5
        elapsed_s = time.monotonic() - run_started
        logger.error(
            "gather phase=halt HALT reason={} pool={} cves={} ok={} err={} "
            "new={}".format(halt_reason, len(pool_articles), cve_count,
                            statuses.count("ok"), statuses.count("error"),
                            len(kept)))
        logger.info(
            "END pool={} ok={} err={} new={} elapsed_s={:.1f} pool_file={} "
            "report_file={} exit={}".format(
                len(pool_articles), statuses.count("ok"),
                statuses.count("error"), len(kept), elapsed_s,
                data_dir / "articles_pool.json",
                data_dir / "gather_report.json", exit_code))
        logger.close()
        (data_dir / "gather_report.json").write_text(report_json,
                                                     encoding="utf-8")
        _print_source_table(sources, results)
        print(pool_line)
        print("HALT: {}".format(halt_reason))
        return exit_code
    if saw_cve_source and not keep_state:
        # Atomic: the dataset is a deliverable other steps may read while a
        # later run is merging (same reason state.py writes via os.replace).
        save_cves(cve_path, cve_store)
    (data_dir / "articles_pool.json").write_text(
        json.dumps({"generated_at": generated_at, "articles": pool_articles},
                   indent=2) + "\n", encoding="utf-8")
    (data_dir / "gather_report.json").write_text(report_json, encoding="utf-8")
    if keep_state:
        # Exploratory run: dedupe/windowing above still used the state, but
        # nothing is written back — pool URLs stay re-discoverable. Same-day
        # mode is skipped too, so the pool is a standalone delta, never a
        # merge into the day's pool. The CVE dataset is left untouched for
        # the same reason: an experiment must not grow the day's dataset.
        logger.info("STATE KEPT: seen_urls.json, .state.json and cves.json "
                    "left unchanged (--keep-state)")
    else:
        old_seen = [] if force_full else load_seen(seen_path)
        save_seen(seen_path, old_seen + list(fresh))

        state_data["last_successful_run"] = generated_at
        state_data["last_run_pool_size"] = len(pool_articles)
        state_data["pool_date"] = today
        state.save_state(state_path, state_data)

    contributing = len({a["source"] for a in kept})
    elapsed_s = time.monotonic() - run_started
    logger.info(
        "END pool={} ok={} err={} new={} elapsed_s={:.1f} pool_file={} "
        "report_file={} exit=0".format(
            len(pool_articles), statuses.count("ok"), statuses.count("error"),
            len(kept), elapsed_s,
            data_dir / "articles_pool.json", data_dir / "gather_report.json"))
    logger.close()

    _print_source_table(sources, results)
    print(pool_line)
    if keep_state:
        print("NOTE: --keep-state: dedupe state left unchanged "
              "(seen_urls.json, .state.json, cves.json not written)",
              file=sys.stderr)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Gather cyber news feeds into an article pool.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="sources.yaml path")
    parser.add_argument("--lookback-hours", type=int, default=None,
                        help="override the effective lookback window (hours)")
    parser.add_argument("--force-full", action="store_true",
                        help="ignore state (full 72h window), rebuild the seen "
                             "list, and rebuild cves.json from scratch")
    parser.add_argument("--keep-state", action="store_true",
                        help="read state for dedupe/windowing but leave "
                             "seen_urls.json, .state.json and cves.json "
                             "untouched (exploratory runs; pool URLs stay "
                             "re-discoverable, and the same-day pool append "
                             "is skipped)")
    parser.add_argument("--app-config", default=str(DEFAULT_APP_CONFIG),
                        help="app config path (logging settings)")
    parser.add_argument("--no-progress", action="store_true",
                        help="suppress the per-source progress line on stderr")
    args = parser.parse_args(argv)
    try:
        return run(config_path=args.config, lookback_hours=args.lookback_hours,
                   force_full=args.force_full, app_config_path=args.app_config,
                   progress=not args.no_progress, keep_state=args.keep_state)
    except FileNotFoundError as exc:
        print("error: config not found: {}".format(exc.filename or exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
