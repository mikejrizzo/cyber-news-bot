#!/usr/bin/env python3
"""Verify RSS/Atom/JSON feed health for cyber-news-bot's sources.yaml (stdlib only).

Usage: python3 feed_probe.py [sources.yaml]
Prints one line per feed: OK <name> <url> root=<tag> items=<n> | sample-title || sample-url
     / FAIL <reason> / NONE (no working candidate). Exits 0 always (health report, not a gate).
"""
import sys, json, urllib.request, xml.etree.ElementTree as ET

UA = {"User-Agent": "Mozilla/5.0 (compatible; cyber-news-bot/1.0)"}
A = "{http://www.w3.org/2005/Atom}"

def txt(el):
    return (el.text or "").strip() if el is not None else ""

def parse_sources(path):
    """Minimal parser for the flat sources.yaml subset (name:/url:/feed: list items)."""
    out, cur = [], None
    for line in open(path):
        s = line.strip()
        if s.startswith("- name:"):
            cur = {"name": s.split(":", 1)[1].strip().strip('"')}
            out.append(cur)
        elif cur is not None and (s.startswith("url:") or s.startswith("feed:")):
            k, v = s.split(":", 1)
            v = v.strip().strip('"')
            cur[k] = None if v in ("null", "~", "") else v
    return [(e["name"], e.get("feed")) for e in out if e.get("feed")]

def probe(name, u):
    try:
        with urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=25) as r:
            body = r.read()  # read FULL body — truncating breaks the XML parser
        if body.lstrip()[:1] == b"{":
            d = json.loads(body.decode("utf-8", "replace"))
            n = len(d.get("vulnerabilities", [])) or len(next(iter(d.values()), []))
            print(f"OK   {name:20s} JSON, entries={n}  {u}")
            return
        root = ET.fromstring(body)
        items = root.findall(".//item") or root.findall(f".//{A}entry")
        sample = ""
        if items:
            it = items[0]
            t = txt(it.find("title")) or txt(it.find(f"{A}title"))
            l = it.find("link")
            href = (l.get("href") if l is not None and l.get("href") else txt(l)) if l is not None else ""
            sample = f" | {t[:45]} || {href[:70]}"
        print(f"OK   {name:20s} root={root.tag.split('}')[-1]} items={len(items)}{sample}  {u}")
    except Exception as e:
        print(f"FAIL {name:20s} {type(e).__name__}: {str(e)[:70]}  {u}")

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(__doc__.strip())
        sys.exit(0)
    path = sys.argv[1] if len(sys.argv) > 1 else "sources.yaml"
    pairs = parse_sources(path)
    if not pairs:
        sys.exit("no feeds found — expected sources.yaml with name:/feed: entries")
    for name, url in pairs:
        probe(name, url)
