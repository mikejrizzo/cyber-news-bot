"""Tiny shared state persistence for the pipeline (Deliverable 3).

Writes data/.state.json with:
  {"last_successful_run": iso, "last_run_stories": N, "last_run_pool_size": N,
   "pool_date": "YYYY-MM-DD"}

gather.py records last_successful_run / last_run_pool_size / pool_date (the
local day of the pool currently on disk — gather uses it to auto-append to
that pool on a same-day re-run); bot.py records last_run_stories.
load_state tolerates a missing or corrupt file (returns {}).
"""
import json
import os

KEYS = ("last_successful_run", "last_run_stories", "last_run_pool_size",
        "pool_date")


def load_state(path):
    """Return the state dict, or {} if the file is missing/corrupt/not a dict."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_state(path, state):
    """Atomically write the state dict (default keys first, then any extras)."""
    payload = {}
    for key in KEYS:
        if key in state:
            payload[key] = state[key]
    for key, value in state.items():
        payload.setdefault(key, value)
    tmp = "{}.tmp".format(path)
    parent = os.path.dirname(str(path))
    if parent:
        # The data/ dir is gitignored, so a fresh clone has none until
        # gather.py runs; bot.py's end-of-run state write must not crash there.
        os.makedirs(parent, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    return payload
