# AGENTS.md

Pipeline: `src/gather.py` → `data/articles_pool.json` → agent writes `data/clusters_YYYY-MM-DD.json` → `src/story_audit.py` + `src/coverage_check.py` → `src/bot.py` renders (page template lives in `src/page_shell.py`), **stages the ready-to-publish file and validates it on disk**, then (with `--publish`) commits and pushes to GitHub Pages. Code owns URLs; the agent only clusters and judges importance. All scripts live in `src/` and are run from the repo root. See README.md for the full diagram and live-site layout.

## Hard constraints

- **Python 3.9 stdlib only** — no third-party packages, no venv, no pip installs (`requirements.txt` documents that rule and installs nothing). No `match`, no `X | Y` unions. Match surrounding style (code mixes `.format()` and f-strings).
- **YAML is parsed by hand-rolled mini-parsers, NOT PyYAML**, and anything beyond the shapes below silently parses wrong:
  - `config.yaml` (`src/config.py:parse_config`, imported by `bot.py` and `gather.py`): top-level `key: value` scalars, or `key:` followed by `- ` list items of `key: value` pairs. No nested maps. Bare `true`/`false` parse to Python bools; everything else stays a string.
  - `sources.yaml` (`src/gather.py:parse_sources_yaml`): MUST start with top-level `sources:`, then category keys (`news_sites:`, `authorities:`, …), then `- name:/url:/feed:` items. Categories are flattened into one list at runtime; a missing `sources:` wrapper parses to ZERO sources. Every source MUST carry a `feed:` — a source without one fails the run like a failed fetch (status `error`, ERROR log line, `Failed` in the sources widget); there is no skip path.
- **Sources live only in `sources.yaml`** (`src/gather.py` is its only consumer). Never duplicate them in `config.yaml`.
- `config.yaml` `template: cyberpunk-neon` maps to the `TEMPLATES` registry in `src/page_shell.py` (`bot.py` re-exports `build_html`/`TEMPLATES`, so import from either) — it is NOT the `templates/electric-xtra/` directory (that just holds vendored CSS/JS that `build_html` inlines). New templates must be registered in `TEMPLATES`.

## Cluster file format (agent-authored)

`data/clusters_YYYY-MM-DD.json` is a JSON list of story objects: `headline` (str), `summary` (str, 1–3 grounded sentences), `source_ids` (pool ids only, non-empty), optional `importance` (number 0–10). When `importance` is present a non-empty `importance_rationale` is required — and a rationale WITHOUT importance also fails validation. Never put URLs/titles in clusters; ids resolve from the pool.

## Pipeline gotchas

- **Pool ids (`a001`…) are only valid for the CURRENT `data/articles_pool.json`.** A same-day `gather.py` re-run auto-appends: existing entries and ids stay byte-identical and new articles continue the sequence, so same-day cluster files remain valid. Everything else reassigns ids — a new-day run, `--force-full`, or a source-list change — and existing `data/clusters_*.json` files then point at wrong articles and must be remapped (git history has several remap commits). Always re-run `src/story_audit.py` after any pool rebuild.
- `--force-full` also **clears the `data/seen_urls.json` dedupe list**, so previously-seen articles re-enter the pool (pool grows, ids shift). Normal runs are incremental: window starts at `last_successful_run` minus 12h overlap, capped at 168h (7 days); the 72h window is only the default when state is missing or `--force-full` is passed. Same-day re-runs auto-append to today's pool (`mode=same-day-append` in `data/gather_report.json`): the window start clamps to local midnight and `seen_urls` dedupe keeps it new-only. `--keep-state` (exploratory) never merges or writes state — and does NOT write `data/cves.json`.
- **CVE-native sources write `data/cves.json`, never the pool.** A feed URL containing `gather.NVD_API_MARKER` (NVD API 2.0) fetches CVE records into the day-scoped store `data/cves.json` (id-keyed; a same-day re-run appends but never overwrites an existing id; `--force-full` rebuilds). CVEs never enter the pool, clustering, or coverage checks. `bot.py --cves` (default `data/cves.json`) renders the day's dataset as the "Newly Published CVEs" card below the stories; a missing file means no box, malformed JSON exits 2. The whole rendered block sits between `<!--CVE-BOX-->` markers that `shell_check` strips, so per-run CVE data never trips the design gate and needs no baseline regeneration.
- Mandatory order per day: `python3 src/gather.py` → `python3 src/pool_dump.py` → write `data/clusters_YYYY-MM-DD.json` → `python3 src/story_audit.py data/clusters_YYYY-MM-DD.json` (exit 2 on validation errors) → `python3 src/coverage_check.py data/clusters_YYYY-MM-DD.json` (every pool id must be clustered or a deliberate exclusion — a stale cluster file passes every other gate) → `python3 src/bot.py --clusters … --dry-run` (stages the real file, validates it including the design guard, deletes it) → only then `--publish`. `src/shell_check.py <report.html>` stays available as a manual check of any saved report. `story_audit.py`, `coverage_check.py` and `shell_check.py` read CWD-relative paths (`data/…`, `tests/golden/final_verified_report.html`) — run everything from the repo root.
- `src/bot.py` defaults to dry-run and writes no throwaway report: it stages the exact publish-path file (`<publish-root>/securitynews/<date>.html`), validates those bytes, prints `STAGED VALIDATION PASSED: <path>`, then deletes it. `--publish` validates first and only then archives/commits/pushes to the configured Pages clone (the publish root resolves as `--publish-root` flag > `CYBER_NEWS_PUBLISH_REPO` env > `publish_repo` in `config.yaml`; unset/placeholder/non-existent root exits 2 before anything is staged); any failure before the commit rolls back exactly the paths the run touched (never `git reset --hard`/`git clean`). With `auto_publish: false` in `config.yaml`, `--publish` stops after the `git add`: it prints a `STAGED ONLY` banner with the manual review/commit/push commands, exits 0, and leaves the paths staged (the dirt guard tolerates a prior stage-only run's staged residue — only in stage-only mode). For experiments pass `--publish-root` at a throwaway dir and never publish to the real repo during development. `--date YYYY-MM-DD` controls filename, page header, and publish staging.
- `src/bot.py` exit codes: 0 ok (incl. idempotent no-change and the `auto_publish: false` stage-only stop), 1 publish/git failure or unexpected dirt in the publish paths, 2 validation (unknown pool id, homepage/section URL per `SECTION_BLOCKLIST`, bad `--date`, importance out of 0–10 or missing `importance_rationale`, publish root unset/placeholder/nonexistent), 3 below `min_stories` (config `min_stories`, default 6), 4 staged-file validation failed (the file was deleted; a report that was already published stays published). Gates fail closed — keep it that way.
- `src/gather.py` exits 0 even when individual feeds fail — per-source status and errors go to `data/gather_report.json` and `logs/YYYY-MM-DD.log`; exit 1 only for a missing config file. It logs one line per source as it finishes (`status=ok feed=… fetched=N elapsed_ms=…`, `phase=fetch` then `phase=collect` with `in_window=`/`kept=`) and an `ERROR` line per failure with the request as made (`GET <url>` + `User-Agent`) plus the status and first ~400 bytes of the response. `logging: true|false` and `log_retention_days` (default 7) come from `config.yaml` via `--app-config` (default `config.yaml`); one file per local day, appended across runs, older files rotated out. Progress bars go to **stderr** (`--no-progress` silences them) so stdout's per-source table + `POOL: N articles from X/Y sources` stay machine-parseable.
- **`TIMEOUT` in `src/gather.py` is a per-socket-operation timeout, not a total** — one slow-dripping feed can legitimately hold a run for 400s (a full 31-source run measured 451s). Also `POOL: … from 21/31 sources` counts sources that CONTRIBUTED articles while the log's `END … ok=27` counts successful FETCHES; a healthy feed with nothing new logs `in_window=0 kept=0`.
- `data/` is the gitignored runtime directory: article pool, feed-health report, dedupe list, gather window (`.state.json`), and the agent-authored day clusters. Deleting it changes gather behavior (falls back to the 72h default window, resets dedupe).
- `logs/` is gitignored too and is safe to delete at any time; nothing in the pipeline reads logs back. Nothing else may write into it (rotation only removes `YYYY-MM-DD.log` names).

## Design guard

The page shell outside the intel-feed `<section>` is frozen against `tests/golden/final_verified_report.html` (the approved design baseline, a git-tracked golden file — not a runtime artifact, so it never lives in `data/`). The gate now runs automatically: staged-file validation calls `shell_check.shell_identical(path)` (`src/shell_check.py`, called from `validate_staged_file()` in `src/bot.py`) on the bytes it just wrote, so any build (dry-run or publish) fails on drift with exit 4 before a commit. To check a saved report by hand:

```bash
python3 src/shell_check.py <report.html>   # must print SHELL IDENTICAL
```

All additive UI goes between the `<!--BRIEFING-WIDGET-->` … `<!--/BRIEFING-WIDGET-->` markers (plus the two navbar button lines, `id="past-reports-btn"` / `id="sources-list-btn"`, and the header `generated-at` span — content that legitimately varies per build) — `src/shell_check.py` strips exactly those before hashing. Only update the baseline when a design change is intentional: extend the stripping/normalization first, then regenerate once from a deterministic build (`python3 tests/golden/regenerate_baseline.py`, run once from the repo root after all `build_html` changes have landed) and update `BASELINE_SHELL_HASH` in `tests/test_phase_b.py` to the printed `baseline:` hash — never hand-edit the baseline.

### Page widgets & layout invariants

Both navbar widgets (Past Reports calendar, SOURCES LIST) share one overlay controller in `src/page_shell.py` — bind a new panel through `window.bwBindOverlay(btnId, overlayId, closeId, onOpen)` and the shared `OVERLAY_CSS` chrome instead of copying open/close/Escape code. Per-run data (the sources rows JSON, the generated-at stamp) is embedded INSIDE the markers so the gate strips it. Deliberate rules pinned by `tests/test_phase_c.py` and the baseline — never "fix" them:

- Calendar day links navigate in the **same tab** (no `target`/`rel`); only story source links in the feed open a new tab.
- The current day gets **exactly one** orange box: `.bw-day.bw-today` sets only `color`; the anchor's `border-color` draws the box, and report-less days get `.bw-bare` so the cell itself draws it. Never add a border to `.bw-day.bw-today` or the double-box blur returns.
- The calendar fetches the manifest via the absolute site path (`window.BRIEFING_MANIFEST_URL || '/reports.json'`) so archived pages keep working after reports move.
- The generated-at stamp reuses the existing page's instant when a re-run's content is otherwise identical — that is what makes the byte-identical no-change publish path work (`build_page()`).

## Design & style (Monitor surface)

- **Archetype**: Monitor — density and glanceability over marketing elements; no centered hero or CTA buttons; the feed starts immediately below the header.
- **Visuals**: deep charcoal/black with grid/scanline overlays; neon cyan `#00B2FF` for data/labels, neon orange `#FF5E00` for headlines/alerts; Orbitron for headers/accents, Rajdhani for body text.
- **Composition**: fixed navbar `z-index: 1000` with `backdrop-filter: blur`; brand is fluid (`clamp(0.55rem, 2.2vw, 24px)`, nowrap) so the navbar never exceeds ~90px at any width; `.main-container` top margin 100px (120px at ≤768px) so the navbar never covers the "Security Intelligence" header; widget overlay panels cap at `max-height: calc(100vh - 24px)` with scroll for short landscape viewports.

## Versioning

Single source of truth is the `VERSION` file at the repo root (`major.minor.revision`, trailing newline): `src/config.py:read_version()` reads and strictly validates it (fails closed via `ConfigError`), `bot.py --version` prints it. Deliberately NO `pyproject.toml`/`setup.py` version machinery — this is a stdlib-only app, not an installable package. Release rules: bump `VERSION` in the same commit as the change it releases, then `git tag -a v<version>` for released versions (tags reconstruct history; the file is what running code reads). Bump semantics: `major` = breaking output/publish behavior or config shape, `minor` = new features, `revision` = fixes.

## Testing

```bash
python3 -m unittest discover -s tests   # stdlib unittest, seconds
```

Tests are plain `unittest`; run from the repo root — they add `src/` to `sys.path` themselves. Publish tests build throwaway `/tmp` sandboxes with a local bare git origin via `--publish-root`; they never touch the real Pages repo, and they assert the staged file's content, the rollback (injected validation/git failures) and that no temporary report files survive. The render-regression check is part of every dry-run now; `src/shell_check.py` remains for manual checks.

## Repo notes

- No CI, no linter/formatter config — match surrounding style.
- README.md + code are the current truth. The daily workflow skill is in-repo at `skills/cyber-news-bot/SKILL.md` — keep it in sync when commands change. The Hermes `security-news` profile follows it, its `SOUL.md` mission identity is shipped as `SOUL.example.md` at the repo root, and its cron job invokes the `src/` scripts.
- `requirements.txt` documents the zero-dependency rule rather than enabling a pip install.
