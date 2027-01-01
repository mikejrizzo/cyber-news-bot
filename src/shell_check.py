"""Shell-preservation check: everything OUTSIDE the intel-feed <section> must stay
byte-identical to the approved baseline tests/golden/final_verified_report.html.

PHASE B additions (stripped before hashing, so the design shell is preserved):
- the widget block, from the exact marker <!--BRIEFING-WIDGET--> through
  <!--/BRIEFING-WIDGET--> (calendar + SOURCES LIST: CSS + overlay markup +
  JS + the build-time sources JSON, near </body>)
- the navbar button lines containing id="past-reports-btn" or
  id="sources-list-btn"

PHASE C normalization (content that legitimately varies per build):
- the header's <span id="generated-at" ...>…</span> element (attribute and
  text): the build instant, shown to each viewer in their own timezone.

CVE-BOX additions (stripped before hashing, same reason as the widget block):
- the CVE block, from the exact marker <!--CVE-BOX--> through
  <!--/CVE-BOX--> (severity-grouped collapsible list, detail-widget markup
  and the embedded per-run CVE JSON payload)

CLI (always exits 0; the printed line is the gate, not the exit code):
    python3 src/shell_check.py <report.html>
        baseline: <hash>
        candidate: <hash>
        SHELL IDENTICAL | SHELL CHANGED
    Exits 1 only for bad input (missing file, missing feed region).

Importable predicate (used by src/bot.py's staged-file validation):
    shell_check.shell_identical(candidate_path, baseline_path=None) -> bool
    baseline_path defaults to DEFAULT_BASELINE, which is CWD-relative, so
    callers must run from the repo root (same as the CLI).
"""
import hashlib, re, sys

DEFAULT_BASELINE = "tests/golden/final_verified_report.html"
WIDGET_BLOCK_RE = re.compile(r"\n[ \t]*<!--BRIEFING-WIDGET-->.*?<!--/BRIEFING-WIDGET-->", re.DOTALL)
CVE_BLOCK_RE = re.compile(r"\n[ \t]*<!--CVE-BOX-->.*?<!--/CVE-BOX-->", re.DOTALL)
NAVBAR_BUTTON_MARKERS = ('id="past-reports-btn"', 'id="sources-list-btn"')
GENERATED_AT_RE = re.compile(r'<span id="generated-at"[^>]*>.*?</span>', re.DOTALL)

def shell(path):
    with open(path, encoding="utf-8") as f:
        s = f.read()
    s = WIDGET_BLOCK_RE.sub("", s)
    s = CVE_BLOCK_RE.sub("", s)
    s = GENERATED_AT_RE.sub("GENERATED_AT", s)
    s = "\n".join(line for line in s.splitlines()
                  if not any(marker in line for marker in NAVBAR_BUTTON_MARKERS))
    m = re.search(r'<div class="intel-feed"', s)
    n = s.find("<footer", m.end()) if m else -1
    if not m or n == -1:
        raise SystemExit("feed region not found in " + path)
    return hashlib.md5(re.sub(r"\d{4}-\d{2}-\d{2}", "DATE",
                              (s[:m.start()] + s[n:])).encode()).hexdigest()

def shell_identical(candidate_path, baseline_path=None):
    """True when the candidate's shell matches the approved baseline.
    Raises SystemExit(1) when a file is missing or lacks the feed region
    (bad input, not a mismatch)."""
    if baseline_path is None:
        baseline_path = DEFAULT_BASELINE
    return shell(str(candidate_path)) == shell(str(baseline_path))

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python3 src/shell_check.py <report.html>")
    base = shell(DEFAULT_BASELINE)
    cand = shell(sys.argv[1])
    print("baseline:", base)
    print("candidate:", cand)
    print("SHELL IDENTICAL" if base == cand else "SHELL CHANGED")
