"""Shared config.yaml reader (hand-rolled mini-parser, stdlib only).

config.yaml is NOT parsed by PyYAML; only the flat subset below is supported:
top-level `key: value` scalars, or a `key:` followed by `- ` list items of
their own `key: value` pairs. Anything deeper silently parses wrong, so keep
the file within this shape. bot.py and gather.py both read this file; this
module is the single owner of the reader.
"""
import re
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent  # repo root (this file lives in src/)
CONFIG_PATH = str(REPO_DIR / "config.yaml")
VERSION_PATH = REPO_DIR / "VERSION"

# Single source of truth for the app version is the VERSION file at the repo
# root (major.minor.revision, semver-style). Bump it in the same commit as the
# change it releases, then `git tag v<version>` for a released version.


class ConfigError(Exception):
    """Config read error (fail-closed)."""


def _scalar(value):
    value = value.strip()
    if value == "" or value.lower() == "null":
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def parse_config(text):
    """Robust parser for the flat config subset actually used: top-level
    `key: value` scalars and a `key:` followed by an indented list of
    `- ` items with their own `key: value` pairs (e.g. sources)."""
    config = {}
    list_key = None
    current_item = None
    for raw in text.splitlines():
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()
        if indent == 0:
            list_key = None
            current_item = None
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip()
            config[key] = [] if value == "" else _scalar(value)
            list_key = key if value == "" else None
            continue
        if list_key is None:
            continue  # stray indented line outside a known list
        if stripped.startswith("- "):
            current_item = {}
            config[list_key].append(current_item)
            stripped = stripped[2:].strip()
        if current_item is not None and ":" in stripped:
            key, _, value = stripped.partition(":")
            current_item[key.strip()] = _scalar(value)
    return config


def auto_publish_enabled(config):
    """Resolve the `auto_publish` flag from a parsed config dict. The key is
    optional and defaults to True, so existing installs keep committing and
    pushing; bot.py --publish stops after `git add` only when it is set to
    bare false. Fail-closed like the other keys: the value must have parsed
    to a real bool (the config subset turns bare true/false into bools);
    anything else raises ConfigError rather than silently deciding how
    --publish behaves."""
    value = config.get("auto_publish", True)
    if isinstance(value, bool):
        return value
    raise ConfigError(
        "auto_publish must be bare true or false in config.yaml, got: "
        "{!r}".format(value))


def load_config(path=CONFIG_PATH):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(
            "config not found: {} — first run? copy the template and edit it: "
            "cp {} {}".format(path, REPO_DIR / "config.example.yaml", path))
    except OSError as exc:
        raise ConfigError("config not readable: {} ({})".format(path, exc))
    config = parse_config(text)
    if not isinstance(config.get("sources"), list):
        config["sources"] = []
    # Fail closed on a malformed auto_publish at LOAD time: a garbage value
    # must never silently choose between committing and stage-only.
    auto_publish_enabled(config)
    return config


def read_version(path=VERSION_PATH):
    """Return the version string from the VERSION file (fail-closed)."""
    try:
        version = Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError("VERSION not readable: {} ({})".format(path, exc))
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ConfigError(
            "VERSION must be major.minor.revision (e.g. 0.1.0), got: "
            "{!r}".format(version))
    return version
