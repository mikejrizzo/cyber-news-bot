"""pool_dump.py — print the current article pool for clustering:
python3 pool_dump.py [--published-since YYYY-MM-DD]
Lines: id | source | published | title. Ids are only valid for the CURRENT
data/articles_pool.json (a full gather reassigns them)."""
import argparse, json, os

ap = argparse.ArgumentParser()
ap.add_argument("--published-since", default=None)
args = ap.parse_args()
REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
path = os.path.join(REPO_DIR, "data", "articles_pool.json")
pool = json.load(open(path))
arts = pool["articles"] if isinstance(pool, dict) else pool
for a in sorted(arts, key=lambda a: (a.get("published") or "", a["id"]), reverse=True):
    if args.published_since and (a.get("published") or "")[:10] < args.published_since:
        continue
    print(f'{a["id"]} | {a.get("source", a.get("source_name", "?"))[:24]} | '
          f'{(a.get("published") or "")[:16]} | {a["title"][:100]}')
