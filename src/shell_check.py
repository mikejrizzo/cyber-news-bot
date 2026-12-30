"""Shell-preservation check: everything OUTSIDE the intel-feed <section> must stay
byte-identical to the approved baseline tests/golden/final_verified_report.html.

PHASE B additions (stripped before hashing, so the design shell is preserved):
- the calendar widget block, from the exact marker <!--BRIEFING-WIDGET-->
  through <!--/BRIEFING-WIDGET--> (CSS + overlay markup + JS, near </body>)
- the single navbar button line containing id="past-reports-btn"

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

def shell(path):
    with open(path, encoding="utf-8") as f:
        s = f.read()
    s = WIDGET_BLOCK_RE.sub("", s)
    s = "\n".join(line for line in s.splitlines()
                  if 'id="past-reports-btn"' not in line)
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
