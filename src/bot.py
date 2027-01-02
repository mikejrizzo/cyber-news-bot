#!/usr/bin/env python3
"""bot.py — renders the daily security briefing (Deliverable 4). Stdlib only.

CLI:
    python3 bot.py --clusters clusters.json --pool data/articles_pool.json
                  [--cves data/cves.json]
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
commit + push) against the GitHub Pages repo. With `auto_publish: false` in
config.yaml, --publish does everything except commit/push: the validated
content stays on disk, staged, and a banner prints the exact commands for a
human to review, commit and push (exit 0).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import shell_check
import state
from config import (ConfigError, auto_publish_enabled, load_config,
                    read_version)

# Presentation layer (template, widgets, SOURCES LIST collector);
# build_html/TEMPLATES are re-exported so callers keep importing bot.
from page_shell import (DATA_DIR, DEFAULT_POOL, TEMPLATES, build_html,
                        collect_sources_data, cve_vp_value)

REPO_DIR = Path(__file__).resolve().parent.parent  # repo root (this file lives in src/)
CONFIG_PATH = str(REPO_DIR / "config.yaml")
PUBLISH_REPO_ENV = "CYBER_NEWS_PUBLISH_REPO"  # overrides config publish_repo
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


def load_cve_data(path):
    """Read the CVE dataset (data/cves.json contract: {cve_date, updated,
    cves: {...}}). A missing file is NOT an error: it returns None and the
    page renders without the CVE box. Malformed JSON or a non-object payload
    fails closed (BotError, exit 2) — a half-parsed dataset must never
    render as an authoritative-looking empty box."""
    if not os.path.exists(path):
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise BotError("cves file not readable: {} ({})".format(path, exc))
    except ValueError as exc:
        raise BotError("cves file is not valid JSON: {} ({})".format(path, exc))
    if not isinstance(data, dict):
        raise BotError("cves file must contain a JSON object: {}".format(path))
    return data


def load_cve_annotations(path):
    """Read the agent-authored vendor/product sidecar (data/cve_annotations.json
    contract: {CVE-ID: {vendor: str|null, product: str|null}}; unknown keys
    ignored). Like load_cve_data, a missing file is NOT an error: it returns
    None and every CVE field renders as N/A. Malformed JSON, a non-object
    payload, a record that is not an object, or a vendor/product present but
    not a string or null fails closed (BotError, exit 2)."""
    if not os.path.exists(path):
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise BotError("cve annotations file not readable: {} ({})".format(path, exc))
    except ValueError as exc:
        raise BotError("cve annotations file is not valid JSON: {} ({})".format(path, exc))
    if not isinstance(data, dict):
        raise BotError("cve annotations file must contain a JSON object: {}".format(path))
    for cid, record in data.items():
        if not isinstance(record, dict):
            raise BotError("cve annotations record for {} must be a JSON "
                           "object: {}".format(cid, path))
        for field in ("vendor", "product"):
            if field in record and not isinstance(record[field], (str, type(None))):
                raise BotError("cve annotations record for {}: {} must be a "
                               "string or null: {}".format(cid, field, path))
    return data


def merge_cve_annotations(cve_data, annotations):
    """Attach merged vendor/product strings to each CVE record in place (the
    sidecar is the agent's judgement; the merge stays deterministic). Values
    arrive validated; cve_vp_value() stringifies, trims, caps at 120 chars and
    falls back to N/A, so after the merge every record's vendor/product is a
    non-empty string."""
    cves = cve_data.get("cves")
    if not isinstance(cves, dict):
        return
    for cid, record in cves.items():
        if not isinstance(record, dict):
            continue
        annotation = annotations.get(cid)
        vendor = annotation.get("vendor") if annotation else None
        product = annotation.get("product") if annotation else None
        record["vendor"] = cve_vp_value(vendor)
        record["product"] = cve_vp_value(product)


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


# --------------------------------------------------------------- templates
# Template callables live in page_shell (TEMPLATES registry there).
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


def publish_to_github(html_content, date_str, root, story_count=None,
                      auto_publish=True):
    """Publish flow against the GitHub Pages repo at root. The FILE WRITTEN TO
    DISK is the file that gets validated:

      1. verify worktree, best-effort pull
      2. stage securitynews/<date>.html on disk
      3. validate_staged_file on disk -> fail: (4, reasons), only the staged
         file is deleted, nothing else is touched
      4. ONLY after validation passes: archive sweep (git mv), byte-identical
         securitynews/index.html, root meta-refresh index.html, reports.json
      5. dirt guard: nothing but the touched paths may be dirty
      6. git add, then commit / push — or, when auto_publish is false
         (config.yaml), stop right after the git add: everything stays on
         disk and staged, and a banner prints the human review/commit/push
         commands (still (0, [])).

    Returns (exit_code, reasons): (0, []) on success (incl. idempotent
    no-change and stage-only staging), (4, [...]) staged validation failed,
    (1, [...]) any git/staging/dirt failure. A push failure after a
    successful commit keeps the commit (loud error, (1, [...])). Every other
    failure rolls back exactly what this run changed (no git reset --hard /
    git clean)."""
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
        xy = line[:2]
        parts = line[3:].split(" -> ")
        # A previous stage-only run may still own fully staged, worktree-clean
        # paths (Y blank, X set) from the same day; re-running must re-stage
        # them, so that residue is expected dirt. Stage-only never commits,
        # so this cannot sweep foreign content into a commit; with
        # auto_publish the guard is exactly as strict as it ever was.
        re_staged = not auto_publish and xy[0] != " " and xy[1] == " "
        for part in parts:
            if part.endswith(".DS_Store") or part.endswith(".pyc"):
                continue
            if part not in touched and not re_staged:
                stray.append(part)
    if stray:
        return fail(1, ["unexpected changes in publish paths: "
                        + ", ".join(sorted(set(stray)))], rollback=True)

    # --- 6. Stage, then commit/push — or stop staged (auto_publish false) ---
    res = _run_git(root, "add", "-A", *specs)
    if res.returncode != 0:
        return fail(1, ["git add failed: " + res.stderr.strip()], rollback=True)
    res = _run_git(root, "status", "--porcelain", "--untracked-files=all",
                   "--", *specs)
    if res.returncode != 0:
        return fail(1, ["git status failed: " + res.stderr.strip()],
                    rollback=True)
    if res.stdout.strip():
        if not auto_publish:
            # Stage-only: the validated content STAYS on disk and staged
            # (this is not dry-run); a human reviews and publishes it.
            staged = set()
            for line in res.stdout.splitlines():
                if line.strip():
                    staged.update(p for p in line[3:].split(" -> ") if p)
            print("STAGED ONLY (auto_publish: false): {} paths staged in {}. "
                  "Review with `git -C {} diff --cached`, then `git -C {} "
                  "commit -m 'Publish security news report {}'` and "
                  "`git -C {} push`.".format(len(staged), root, root, root,
                                             date_str, root))
            return (0, [])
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


GENERATED_AT_ATTR_RE = re.compile(r'data-generated-at="([^"]+)"')


def existing_generated_at(stage_root, date_str):
    """The generation instant already embedded in this date's staged or
    published page, or None. An identical re-run (stage-only follow-up, retry
    after a failed push, same-day re-issue) must render byte-identical so the
    publish flow hits its no-change path — reusing the stamp from the page
    being re-rendered is what keeps that true. A first-time render (no file,
    no stamp, unparsable stamp) returns None so build_html stamps now()."""
    if not stage_root:
        return None
    path = Path(stage_root) / "securitynews" / (date_str + ".html")
    if not path.is_file():
        return None
    try:
        match = GENERATED_AT_ATTR_RE.search(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    if not match:
        return None
    try:
        return datetime.fromisoformat(match.group(1))
    except ValueError:
        return None


def build_page(template, resolved, config, date_str, stage_root, fresh_at,
               sources_data, cve_data=None):
    """Render this run's page, picking the generated-at stamp content-aware.

    Same-day re-run semantics: when the freshly rendered page is identical
    to this date's staged/published page APART FROM the generated-at span
    (attribute + fallback text; same normalization shell_check applies),
    keep that page's stamp so the bytes stay identical and the publish flow
    hits its no-change path. If anything else differs (different clusters,
    different SOURCES LIST rows), stamp `fresh_at` so the regenerated page
    truthfully shows when it was rebuilt. No existing page, or one with no
    parsable stamp, stamps `fresh_at`. Deterministic given `fresh_at`;
    costs at most one extra render (only on a real content change).
    Returns (generated_at, html).
    """
    def render(at):
        return template(resolved, config, date_str, generated_at=at,
                        sources_data=sources_data, cve_data=cve_data)

    existing_at = existing_generated_at(stage_root, date_str)
    if existing_at is None:
        return fresh_at, render(fresh_at)
    html = render(existing_at)
    path = Path(stage_root) / "securitynews" / (date_str + ".html")
    try:
        existing_text = path.read_text(encoding="utf-8")
    except OSError:
        return existing_at, html
    if shell_check.GENERATED_AT_RE.sub("GENERATED_AT", existing_text) \
            == shell_check.GENERATED_AT_RE.sub("GENERATED_AT", html):
        return existing_at, html
    return fresh_at, render(fresh_at)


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
    parser.add_argument("--cves", default=str(DATA_DIR / "cves.json"),
                        help="CVE dataset JSON for the CVE box (default: "
                             "data/cves.json; a missing file renders the page "
                             "without the box)")
    parser.add_argument("--cve-annotations",
                        default=str(DATA_DIR / "cve_annotations.json"),
                        help="agent-authored CVE vendor/product sidecar JSON "
                             "(default: data/cve_annotations.json; a missing "
                             "file renders every vendor/product as N/A)")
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
                      help="write to the GitHub Pages repo and push (opt-in; "
                           "with `auto_publish: false` in config.yaml, stops "
                           "after git add and prints the manual commit/push "
                           "commands instead)")
    args = parser.parse_args(argv)

    try:
        date_str = (validate_report_date(args.date) if args.date is not None
                    else datetime.now().strftime("%Y-%m-%d"))
        config = load_config(args.config)
        # load_config already fails closed on a malformed value; this is the
        # single accessor bot.py uses to decide commit+push vs stage-only.
        auto_publish = auto_publish_enabled(config)
        clusters = load_clusters(args.clusters)
        pool_index = load_pool(args.pool)
        cve_data = load_cve_data(args.cves)
        if cve_data is not None:
            merge_cve_annotations(cve_data,
                                  load_cve_annotations(args.cve_annotations) or {})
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

    # Publish root: --publish-root > CYBER_NEWS_PUBLISH_REPO env > config
    # publish_repo (fail-closed). Only resolved when the run can touch the
    # Pages repo — an out_dir-isolated dry-run never uses it. Resolved
    # BEFORE the render: the stamp-reuse lookup below reads the page this
    # run would re-write from the same root (and dry-run stages into it).
    if args.publish or not out_dir:
        try:
            publish_root = resolve_publish_root(config, args.publish_root)
        except BotError as exc:
            print("ERROR: {}".format(exc), file=sys.stderr)
            return 2
    else:
        publish_root = args.publish_root

    resolved = rank_stories(resolved, clusters, pool_index)
    # ONE generation instant and ONE sources-data snapshot per run, injected
    # into the template so render -> write -> staged byte-compare (and any
    # re-render) always see identical bytes. The stamp is content-aware
    # (build_page): a re-run whose page is unchanged apart from the
    # generated-at span keeps that page's stamp (byte-identical no-change);
    # a page that actually differs stamps this run's fresh instant.
    stage_root = Path(out_dir) if out_dir else Path(publish_root)
    _run_at, html = build_page(
        template, resolved, config, date_str, stage_root,
        datetime.now(timezone.utc),
        sources_data=collect_sources_data(pool_path=args.pool,
                                          cves_path=args.cves),
        cve_data=cve_data)
    story_count = len(resolved)
    if args.publish:
        code, reasons = publish_to_github(html, date_str, publish_root,
                                          story_count=story_count,
                                          auto_publish=auto_publish)
        if code != 0:
            print("Failed to publish report.", file=sys.stderr)
            return code
        if auto_publish:
            print("Published: {}".format(os.path.join(
                publish_root, "securitynews", date_str + ".html")))
        # stage-only: publish_to_github already printed the STAGED ONLY
        # banner with the exact review/commit/push commands; the state
        # update below happens for it too.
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
