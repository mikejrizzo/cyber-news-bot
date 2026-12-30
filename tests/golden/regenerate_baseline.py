#!/usr/bin/env python3
"""Regenerate the approved design baseline tests/golden/final_verified_report.html.

Intentionally approved chrome changes ONLY (see SKILL.md "Design gate" and
README "Design guard"): land the build_html change, extend src/shell_check.py
stripping/normalization for content that legitimately varies per build, then
run THIS ONCE from the repo root — after all build_html changes have landed —
and re-confirm the gate:

    python3 tests/golden/regenerate_baseline.py
    python3 src/shell_check.py <fresh-report.html>    # must print SHELL IDENTICAL

Never hand-edit the baseline. The build is deterministic: unit-test fixtures
(tests/test_bot_validate.py) for the feed, fixed --date, fixed generation
instant and sources rows. The gate only hashes OUTSIDE the intel-feed region
(after stripping the widget block / navbar button lines and normalizing dates
and the generated-at span), so feed-fixture content never affects gate
semantics.

After regenerating, update BASELINE_SHELL_HASH in tests/test_phase_b.py to
the `baseline:` hash that src/shell_check.py prints.
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent
REPO_ROOT = GOLDEN_DIR.parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import bot
from test_bot_validate import make_clusters, make_pool

DATE = "2026-12-27"
GENERATED_AT = datetime(2026, 12, 27, 15, 4, 0, tzinfo=timezone.utc)
SOURCES = [
    {"name": "Example Outlet 1", "category": "news_sites", "count": 1, "status": "ok"},
    {"name": "Example Outlet 2", "category": "news_sites", "count": 1, "status": "ok"},
    {"name": "Example Authority 1", "category": "authorities", "count": 0, "status": "error"},
    {"name": "Example Authority 2", "category": "authorities", "count": 0, "status": "—"},
]


def build_baseline_html():
    pool = make_pool()
    index = {a["id"]: a for a in pool["articles"]}
    clusters = make_clusters([["a001"], ["a002"], ["a003"],
                              ["a004"], ["a005"], ["a006"]])
    resolved, errors = bot.validate_and_resolve(clusters, index)
    assert not errors, errors
    resolved = bot.rank_stories(resolved, clusters, index)
    return bot.build_html(resolved, {"sources": []}, DATE,
                          generated_at=GENERATED_AT, sources_data=SOURCES)


if __name__ == "__main__":
    out = GOLDEN_DIR / "final_verified_report.html"
    out.write_text(build_baseline_html(), encoding="utf-8")
    print("regenerated", out)
