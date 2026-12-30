"""coverage_check.py — list pool ids that appear in NO cluster.

Every id in data/articles_pool.json must either show up in some cluster's
source_ids or be a deliberate exclusion (non-security article, listicle,
promo). A stale cluster file passes story_audit, bot.py's gates and the
design gate while silently omitting the newest articles — run this after
clustering, before any build/publish:

    python3 src/coverage_check.py data/clusters_YYYY-MM-DD.json \
        [--pool data/articles_pool.json]

Prints each uncovered id (source | published | title) and exits 0 with
count 0 when coverage is complete; the listed ids still need a human call
(cluster them or accept them as exclusions). Exits 2 on unreadable or
malformed cluster/pool input (fail closed like the other pipeline gates).
"""
import argparse
import json
import sys


def uncovered_ids(clusters, pool_articles):
    """(uncovered, total): pool ids in pool order that no cluster lists."""
    clustered = set()
    for cluster in clusters:
        ids = cluster.get("source_ids") or []
        if not isinstance(ids, list):
            raise ValueError("cluster source_ids is not a list: {!r}"
                             .format(cluster.get("headline")))
        clustered.update(str(i) for i in ids)
    return ([a for a in pool_articles if str(a.get("id")) not in clustered],
            len(pool_articles))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Report pool ids missing from the day's cluster file.")
    ap.add_argument("clusters", help="data/clusters_YYYY-MM-DD.json")
    ap.add_argument("--pool", default="data/articles_pool.json",
                    help="article pool JSON (default: %(default)s)")
    args = ap.parse_args(argv)
    try:
        clusters = json.load(open(args.clusters, encoding="utf-8"))
        pool = json.load(open(args.pool, encoding="utf-8"))
        if not isinstance(clusters, list):
            raise ValueError("clusters file is not a list")
        articles = pool["articles"] if isinstance(pool, dict) else pool
        if not isinstance(articles, list):
            raise ValueError("pool has no articles list")
        missing, total = uncovered_ids(clusters, articles)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print("ERROR: {}".format(exc), file=sys.stderr)
        return 2
    for a in missing:
        print("{} | {} | {} | {}".format(
            a.get("id"), str(a.get("source", "?"))[:24],
            str(a.get("published", ""))[:10], str(a.get("title", ""))[:90]))
    print("COVERAGE: {}/{} pool ids uncovered; {} cluster rows checked"
          .format(len(missing), total, len(clusters)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
