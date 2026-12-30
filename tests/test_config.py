"""auto_publish config plumbing: parsing, defaulting and fail-closed shape
validation — this flag decides whether bot.py --publish commits + pushes or
stops after `git add` for a human to publish."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import config as app_config


def load(text):
    """Write `text` as a config.yaml into a tmp dir and load_config() it."""
    with tempfile.TemporaryDirectory(dir="/tmp",
                                     prefix="cfg-auto-publish-") as tmp:
        path = Path(tmp) / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return app_config.load_config(str(path))


class TestAutoPublishFlag(unittest.TestCase):
    def test_absent_key_defaults_to_true(self):
        cfg = load('template: "cyberpunk-neon"\nmin_stories: 6\n')
        self.assertNotIn("auto_publish", cfg)  # no injected default
        self.assertTrue(app_config.auto_publish_enabled(cfg))
        self.assertTrue(app_config.auto_publish_enabled({}))

    def test_bare_bools_parse_from_yaml(self):
        self.assertFalse(load("auto_publish: false\n")["auto_publish"])
        self.assertTrue(load("auto_publish: true\n")["auto_publish"])
        # bare True/False in any case parse to bools, like `logging:` does
        self.assertFalse(load("auto_publish: False\n")["auto_publish"])
        self.assertTrue(load("auto_publish: TRUE\n")["auto_publish"])
        self.assertFalse(app_config.auto_publish_enabled({"auto_publish": False}))
        self.assertTrue(app_config.auto_publish_enabled({"auto_publish": True}))

    def test_unparseable_values_raise_config_error(self):
        # only bare true/false parse to bools; anything else fails closed —
        # a garbage value must never silently pick the publishing mode
        for bad in ("maybe", "yes", "banana", "1", "0", "null", '"false"',
                    "true false"):
            with self.assertRaises(app_config.ConfigError, msg=bad):
                load("auto_publish: {}\n".format(bad))

    def test_accessor_rejects_non_bool_dict_values(self):
        for value in ("false", 0, [], None):
            with self.assertRaises(app_config.ConfigError, msg=repr(value)):
                app_config.auto_publish_enabled({"auto_publish": value})


if __name__ == "__main__":
    unittest.main()
