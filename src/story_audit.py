"""story_audit.py — print each story with its resolved source titles so a human
can eyeball semantic alignment between cluster text and pool articles.
Run after (re)building clusters: python3 src/story_audit.py data/clusters_YYYY-MM-DD.json"""
import json, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot

clusters = json.load(open(sys.argv[1]))
pool = json.load(open("data/articles_pool.json"))
index = {a["id"]: a for a in pool["articles"]}
resolved, errors = bot.validate_and_resolve(clusters, index)
if errors:
    print("VALIDATION ERRORS:", *errors, sep="\n  ")
    sys.exit(2)
for item in bot.rank_stories(resolved, clusters, index):
    print(f"\n=== {item['headline']}")
    for s in item["sources"]:
        print(f"    [{s['name']}] {s['title'][:95]}")
