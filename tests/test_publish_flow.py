"""PHASE A3: publish staging flow, reports.json manifest, --date/--publish-root.

All publish tests run against a sandbox under /tmp: a bare 'origin' repo plus
a work clone on branch main, addressed via --publish-root or the
CYBER_NEWS_PUBLISH_REPO env. The operator's configured Pages repo is never
touched.
"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "src"))
sys.path.insert(0, str(_HERE))

import bot
from test_bot_validate import make_clusters, make_pool, write_json

SEED_DATE = "2026-12-27"
NEW_DATE = "2026-12-28"


def git(root, *args):
    res = subprocess.run(["git", "-C", str(root), *args],
                         capture_output=True, text=True)
    assert res.returncode == 0, "git {} failed: {}".format(" ".join(args), res.stderr)
    return res.stdout.strip()


class PublishFlowBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp",
                                                prefix="cyber-news-publish-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.origin = self.tmp / "origin.git"
        self.clone = self.tmp / "site"
        self._make_sandbox()
        self.config_path = self.tmp / "config.yaml"
        self.config_path.write_text('template: "cyberpunk-neon"\nmin_stories: 6\n',
                                    encoding="utf-8")
        # the sandbox clone stands in for the operator's publish_repo/env root
        self._old_env = os.environ.get(bot.PUBLISH_REPO_ENV)
        os.environ[bot.PUBLISH_REPO_ENV] = str(self.clone)

        def _restore_env():
            if self._old_env is None:
                os.environ.pop(bot.PUBLISH_REPO_ENV, None)
            else:
                os.environ[bot.PUBLISH_REPO_ENV] = self._old_env
        self.addCleanup(_restore_env)
        self.pool_path = write_json(self.tmp, "pool.json", make_pool())
        self._old_state_path = bot.STATE_PATH
        bot.STATE_PATH = str(self.tmp / ".state.json")
        self.addCleanup(lambda: setattr(bot, "STATE_PATH", self._old_state_path))

    def _make_sandbox(self):
        self.origin.mkdir()
        git(self.origin, "init", "--bare")
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")
        res = subprocess.run(["git", "clone", str(self.origin), str(self.clone)],
                             capture_output=True, text=True)
        assert res.returncode == 0, "git clone failed: {}".format(res.stderr)
        git(self.clone, "checkout", "-b", "main")
        git(self.clone, "config", "user.email", "bot@local")
        git(self.clone, "config", "user.name", "cyber-news-bot")
        sec = self.clone / "securitynews"
        sec.mkdir()
        (sec / (SEED_DATE + ".html")).write_text(
            "<html><body>Old report {}</body></html>".format(SEED_DATE),
            encoding="utf-8")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-m", "Seed old report {}".format(SEED_DATE))
        git(self.clone, "push", "-u", "origin", "main")

    def _clusters(self):
        return make_clusters([["a001"], ["a002"], ["a003"], ["a004"],
                               ["a005"], ["a006"]])

    def run_bot(self, clusters, date, publish=True):
        clusters_path = write_json(self.tmp, "clusters.json", clusters)
        argv = ["--clusters", clusters_path, "--pool", str(self.pool_path),
                "--config", str(self.config_path)]
        if publish:
            argv += ["--publish", "--publish-root", str(self.clone),
                     "--date", date]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = bot.main(argv)
        return code, err.getvalue()


class TestPublishFlow(PublishFlowBase):
    def test_publish_moves_old_report_to_archive(self):
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 0, err)
        sec, arc = self.clone / "securitynews", self.clone / "archive"
        self.assertEqual(sorted(os.listdir(sec)),
                         [NEW_DATE + ".html", "index.html"])
        self.assertEqual(sorted(os.listdir(arc)), [SEED_DATE + ".html"])
        # securitynews/index.html is a byte-copy of the dated report
        self.assertEqual((sec / "index.html").read_bytes(),
                         (sec / (NEW_DATE + ".html")).read_bytes())
        # --date drives the page header
        self.assertIn("Operational Report // {}".format(NEW_DATE),
                      (sec / (NEW_DATE + ".html")).read_text(encoding="utf-8"))
        # root index.html is the meta-refresh redirect
        root_index = (self.clone / "index.html").read_text(encoding="utf-8")
        self.assertIn('<meta http-equiv="refresh" content="0; url=/securitynews/">',
                      root_index)
        # committed and pushed to origin
        self.assertEqual(git(self.clone, "log", "--format=%s", "-1"),
                         "Publish security news report {}".format(NEW_DATE))
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"),
                         git(self.clone, "ls-remote", "origin", "main").split()[0])

    def test_reports_manifest_content_and_order(self):
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 0, err)
        text = (self.clone / "reports.json").read_text(encoding="utf-8")
        manifest = json.loads(text)
        self.assertEqual(manifest, {"reports": [
            {"date": NEW_DATE, "url": "/securitynews/{}.html".format(NEW_DATE)},
            {"date": SEED_DATE, "url": "/archive/{}.html".format(SEED_DATE)},
        ]})
        self.assertNotIn("index.html", text)

    def test_republish_same_date_is_idempotent(self):
        clusters = self._clusters()
        code, err = self.run_bot(clusters, NEW_DATE)
        self.assertEqual(code, 0, err)
        first_manifest = (self.clone / "reports.json").read_bytes()
        code, err = self.run_bot(clusters, NEW_DATE)
        self.assertEqual(code, 0, err)
        self.assertNotIn("git mv", err, err)  # no git mv error
        sec = self.clone / "securitynews"
        dated = [p.name for p in sec.iterdir()
                 if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.html", p.name)]
        self.assertEqual(dated, [NEW_DATE + ".html"])  # single copy
        # deterministic manifest: same bytes after the second run
        self.assertEqual((self.clone / "reports.json").read_bytes(), first_manifest)

    def test_republish_old_day_replaces_stale_archive_copy(self):
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 0, err)
        code, err = self.run_bot(self._clusters(), SEED_DATE)
        self.assertEqual(code, 0, err)
        sec, arc = self.clone / "securitynews", self.clone / "archive"
        self.assertEqual(sorted(os.listdir(sec)),
                         [SEED_DATE + ".html", "index.html"])
        self.assertEqual(sorted(os.listdir(arc)), [NEW_DATE + ".html"])
        manifest = json.loads((self.clone / "reports.json").read_text(encoding="utf-8"))
        # DESC date order: 2026-12-28 (archive) before 2026-12-27 (current)
        self.assertEqual([e["url"] for e in manifest["reports"]],
                         ["/archive/{}.html".format(NEW_DATE),
                          "/securitynews/{}.html".format(SEED_DATE)])


class TestPublishFailures(PublishFlowBase):
    def test_missing_origin_remote_push_fails(self):
        git(self.clone, "remote", "remove", "origin")
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertNotEqual(code, 0)
        self.assertIn("pull", err)    # pull warning tolerated, flow continued
        self.assertIn("push", err)    # push failure reported
        # staging work was still done locally
        self.assertTrue((self.clone / "securitynews" / (NEW_DATE + ".html")).exists())
        self.assertTrue((self.clone / "reports.json").exists())

    def test_bad_date_format_exit_2(self):
        for bad in ("not-a-date", "2026-1-1", "2026-13-01"):
            code, err = self.run_bot(self._clusters(), bad)
            self.assertEqual(code, 2, (bad, err))
            self.assertIn("--date", err)


class TestReportsManifestBuilder(unittest.TestCase):
    def test_scan_sort_and_exclude_index(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            sec, arc = Path(tmp) / "securitynews", Path(tmp) / "archive"
            sec.mkdir()
            arc.mkdir()
            (sec / "index.html").write_text("x")
            (sec / "notes.txt").write_text("x")
            (sec / "2026-12-28.html").write_text("new")
            (arc / "2026-12-27.html").write_text("old")
            (arc / "2026-12-26.html").write_text("older")
            manifest = json.loads(bot.build_reports_manifest(str(sec), str(arc)))
            self.assertEqual(manifest, {"reports": [
                {"date": "2026-12-28", "url": "/securitynews/2026-12-28.html"},
                {"date": "2026-12-27", "url": "/archive/2026-12-27.html"},
                {"date": "2026-12-26", "url": "/archive/2026-12-26.html"},
            ]})
            # deterministic: same tree -> same bytes
            self.assertEqual(bot.build_reports_manifest(str(sec), str(arc)),
                             bot.build_reports_manifest(str(sec), str(arc)))

    def test_missing_dirs_ok(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            text = bot.build_reports_manifest(Path(tmp) / "nope",
                                              Path(tmp) / "also-nope")
            self.assertEqual(json.loads(text), {"reports": []})


class TestDateValidation(unittest.TestCase):
    def test_valid_dates_accepted(self):
        self.assertEqual(bot.validate_report_date("2026-12-28"), "2026-12-28")
        self.assertEqual(bot.validate_report_date("2024-02-29"), "2024-02-29")

    def test_invalid_dates_rejected(self):
        for bad in ("2026-12-28x", "26-12-28", "2026/12/28", "2026-13-01",
                    "2026-02-30", ""):
            with self.assertRaises(bot.BotError, msg=bad):
                bot.validate_report_date(bad)


class TestStagedPublishGuards(PublishFlowBase):
    """Validation runs on the staged file; a failure must leave the Pages repo
    exactly as it found it — no commit, no stray file, clean porcelain."""

    def porcelain(self):
        return git(self.clone, "status", "--porcelain", "--untracked-files=all")

    def rev_count(self):
        return int(git(self.clone, "rev-list", "--count", "HEAD"))

    def test_dry_run_stages_validates_and_leaves_repo_clean(self):
        clusters_path = write_json(self.tmp, "clusters.json", self._clusters())
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bot.main(["--clusters", clusters_path, "--pool", str(self.pool_path),
                             "--config", str(self.config_path), "--dry-run",
                             "--publish-root", str(self.clone), "--date", NEW_DATE])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("STAGED VALIDATION PASSED", out.getvalue())
        self.assertEqual(self.porcelain(), "")
        self.assertFalse((self.clone / "securitynews" / (NEW_DATE + ".html")).exists())
        self.assertEqual(sorted(os.listdir(self.clone / "securitynews")),
                         [SEED_DATE + ".html"])

    def test_publish_leaves_no_temp_report_files(self):
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 0, err)
        self.assertEqual(list(_HERE.parent.glob("test_report_*.html")), [])
        self.assertEqual(list(Path.cwd().glob("test_report_*.html")), [])
        self.assertEqual(self.porcelain(), "")

    def test_staged_validation_failure_exits_4_and_changes_nothing(self):
        real = bot.validate_staged_file
        bot.validate_staged_file = lambda *args, **kwargs: ["injected: design drift"]
        self.addCleanup(setattr, bot, "validate_staged_file", real)
        before = self.rev_count()
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 4, err)
        self.assertIn("injected: design drift", err)
        self.assertEqual(self.rev_count(), before)
        self.assertEqual(self.porcelain(), "")
        self.assertFalse((self.clone / "securitynews" / (NEW_DATE + ".html")).exists())
        # validation gates the archive sweep: the old report never moved, and
        # the archive/ dir this run created is gone again
        self.assertEqual(sorted(os.listdir(self.clone / "securitynews")),
                         [SEED_DATE + ".html"])
        arc = self.clone / "archive"
        self.assertTrue(not arc.exists() or sorted(os.listdir(arc)) == [])

    def test_git_failure_after_archive_sweep_rolls_back(self):
        real = bot._run_git

        def flaky(root, *args):
            if args and args[0] == "commit":
                return subprocess.CompletedProcess(["git", "commit"], 128, "",
                                                   "injected commit failure")
            return real(root, *args)

        bot._run_git = flaky
        self.addCleanup(setattr, bot, "_run_git", real)
        before = self.rev_count()
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 1, err)
        self.assertIn("injected commit failure", err)
        self.assertEqual(self.rev_count(), before)
        self.assertEqual(self.porcelain(), "")
        # rollback put the archive move back and removed everything it wrote
        self.assertEqual(sorted(os.listdir(self.clone / "securitynews")),
                         [SEED_DATE + ".html"])
        arc = self.clone / "archive"
        self.assertTrue(not arc.exists() or sorted(os.listdir(arc)) == [])
        self.assertFalse((self.clone / "index.html").exists())
        self.assertFalse((self.clone / "reports.json").exists())

    def test_failed_republish_restores_the_existing_live_report(self):
        # publish once so the dated file is committed content
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 0, err)
        live = self.clone / "securitynews" / (NEW_DATE + ".html")
        before_bytes = live.read_bytes()
        commits = self.rev_count()
        # a FAILING re-publish of the same day must not delete the live report
        real = bot.validate_staged_file
        bot.validate_staged_file = lambda *args, **kwargs: ["injected: design drift"]
        self.addCleanup(setattr, bot, "validate_staged_file", real)
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 4, err)
        self.assertTrue(live.exists(), "live report was deleted by a failed run")
        self.assertEqual(live.read_bytes(), before_bytes)
        self.assertEqual(
            (self.clone / "securitynews" / "index.html").read_bytes(), before_bytes)
        self.assertEqual(self.rev_count(), commits)
        self.assertEqual(self.porcelain(), "")

    def test_unexpected_dirt_in_publish_paths_blocks_the_commit(self):
        stray = self.clone / "securitynews" / "surprise.html"
        stray.write_text("<html>not ours</html>", encoding="utf-8")
        self.addCleanup(stray.unlink)
        before = self.rev_count()
        code, err = self.run_bot(self._clusters(), NEW_DATE)
        self.assertEqual(code, 1, err)
        self.assertIn("securitynews/surprise.html", err)
        self.assertEqual(self.rev_count(), before)
        # the run rolled itself back; only the user's stray file remains
        self.assertEqual([line for line in self.porcelain().splitlines()
                          if "surprise" not in line], [])
        self.assertEqual(sorted(os.listdir(self.clone / "securitynews")),
                         [SEED_DATE + ".html", "surprise.html"])


class TestPublishRootResolution(PublishFlowBase):
    """Root precedence: --publish-root flag > CYBER_NEWS_PUBLISH_REPO env >
    config `publish_repo`. Unset/placeholder/non-existent roots fail closed
    (BotError / exit 2) BEFORE anything is staged."""

    def test_precedence_flag_beats_env_beats_config(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as cfg_dir:
            config = {"publish_repo": cfg_dir}
            # env points at the sandbox clone (setUp); the flag wins over both
            self.assertEqual(bot.resolve_publish_root(config, str(self.clone)),
                             str(self.clone))
            self.assertEqual(bot.resolve_publish_root(config), str(self.clone))
            with mock.patch.dict(os.environ, clear=False):
                os.environ.pop(bot.PUBLISH_REPO_ENV, None)
                # no flag, no env: config wins ('~' expands on the way out)
                self.assertEqual(bot.resolve_publish_root(
                    {"publish_repo": cfg_dir}), cfg_dir)

    def test_unset_placeholder_and_missing_dir_fail_closed(self):
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop(bot.PUBLISH_REPO_ENV, None)
            cases = [
                ({}, "not configured"),
                ({"publish_repo": "~/repos/<github-username>.github.io"},
                 "placeholder"),
                ({"publish_repo": str(self.tmp / "no-such-clone")},
                 "does not exist"),
            ]
            for config, expected in cases:
                with self.assertRaises(bot.BotError) as ctx:
                    bot.resolve_publish_root(config)
                self.assertIn(expected, str(ctx.exception))

    def test_dry_run_without_root_exits_2_and_touches_nothing(self):
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop(bot.PUBLISH_REPO_ENV, None)
            bare_cfg = self.tmp / "bare-config.yaml"
            bare_cfg.write_text('template: "cyberpunk-neon"\nmin_stories: 6\n',
                                encoding="utf-8")
            clusters_path = write_json(self.tmp, "clusters_bare.json",
                                       self._clusters())
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = bot.main(["--clusters", clusters_path, "--pool",
                                 str(self.pool_path), "--config", str(bare_cfg),
                                 "--dry-run", "--date", NEW_DATE])
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("publish root", err.getvalue())
        self.assertEqual(git(self.clone, "status", "--porcelain",
                             "--untracked-files=all"), "")
        self.assertEqual(sorted(os.listdir(self.clone / "securitynews")),
                         [SEED_DATE + ".html"])


if __name__ == "__main__":
    unittest.main()
