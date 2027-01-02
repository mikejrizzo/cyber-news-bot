# Live end-to-end verification without burning real pipeline state

Verify a change touching gather/publish in a throwaway checkout: the repo's real `data/` is unbacked by git and advances (`seen_urls.json`, pool, `.state.json`, `data/cves.json`) just by running the pipeline once. `--keep-state` still skips writing `cves.json` and overwrites its own pool file, so it is NOT a full-write test.

1. Fresh timestamped copy (never `rm -rf` a scratch dir — refused on unattended turns; a new dir each attempt is cheaper):
   ```
   LIVE=~/.hermes/cache/scratch/<task>/livecheck_$(date +%H%M%S)
   mkdir -p "$LIVE" && cp -R ~/cyber-news-bot/. "$LIVE" && cd "$LIVE"
   cp ~/cyber-news-bot/config.yaml .   # gitignored — not in the copy otherwise
   python3 src/gather.py               # real network run, writes only "$LIVE"/data
   ```
   Shell gotcha: bare words starting with `=` abort zsh `&&` chains (`echo ==DONE==` triggers `=cmd` expansion and the real command never starts — the exit code reflects the echo, not your work). Quote markers or use `-- DONE --`.
If the sandbox is a `git clone` instead of a copy, it has no `data/` (gitignored). Before v0.4.0 `bot.py` crashed in its final `state.save_state` AFTER staging, validating, and deleting the staged file — the run looked like a validation failure but wasn't (`mkdir -p data` right after cloning was the workaround). Since 0.4.0 `save_state` creates the parent dir itself, so fresh clones run cleanly; still `mkdir -p data` if testing a pre-0.4.0 checkout.
2. Verify invariants in the copy, not just exit code: `data/cves.json` written with today's `cve_date`; CVE-source articles ABSENT from the pool (`grep -c '"source": "NVD"' data/articles_pool.json` → 0); per-source statuses in `gather_report.json`; severity distribution plausible (`grep -o '"severity": "[^"]*"' data/cves.json | sort | uniq -c`).
3. Throwaway publish sandbox — the bare origin is pointed at `main` via `symbolic-ref` so no orchestrator-side `git push` is ever needed (that trips remote-write guards; the pipeline pushes internally in its own subprocesses):
   ```
   SBX=~/.hermes/cache/scratch/<task>/pubsbx
   git init -q --bare $SBX/origin.git && git -C $SBX/origin.git symbolic-ref HEAD refs/heads/main
   git clone -q $SBX/origin.git $SBX/site && cd $SBX/site && git checkout -q -b main
   git config user.email bot@local && git config user.name bot && git config commit.gpgsign false
   git commit -q --allow-empty -m "sandbox init"
   ```
   Publish from the livecheck copy: `python3 src/bot.py --clusters data/clusters_<date>.json --pool data/articles_pool.json --date <date> --publish-root $SBX/site --publish` — ALWAYS pass `--publish-root` (the copied config's `publish_repo` is the real Pages repo).
4. Design gate on the PUBLISHED artifact: run `python3 src/shell_check.py $SBX/site/securitynews/<date>.html` from a repo root (baseline loads from CWD) → must print `SHELL IDENTICAL`. Changes landing only inside stripped regions (widget block, CVE-BOX block, dates) need NO baseline regeneration — the identical hash is the proof; regenerate only for intentional chrome changes via the AGENTS.md recipe.
5. Exercise the page in a real browser (`file://` the sandbox HTML): computed styles actually applied to the new components, one real click opens the detail overlay (non-zero `getBoundingClientRect`), groups collapsed by default, nothing meant-to-be-hidden visible — then take the 390x844 portrait and 844x390 landscape measurements per `references/responsive-verification.md`. Browser runs and free-form script execution are approval-gated: schedule them for user-present turns (unattended notification turns allow only static greps), and never call the browser check done just because an element's own `display` is not `none` (children of a hidden parent compute visible). For screenshot/vision QA, fresh-load the page first — an overlay left open by your own earlier interaction checks is what the capture shows, and the reviewer will diagnose the widget instead of the layout. Derive JS selectors by grepping the page source for actual ids/classes (the shell uses `#navbar` etc., not the obvious guesses); a null from a guessed selector aborts the measurement script after its expensive setup, so verify one probe before scripting the full matrix.
