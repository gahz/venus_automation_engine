import json
import os
import tempfile

import orjson

# automation_engine/ (parent of service/, where this file lives) - data/
# sits at the repo root as a sibling of service/, not nested inside it.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Top-level: ephemeral computed state (latest snapshot, current
# recommendation) presented directly inside data/. Gitignored (just the
# files directly here, not the trends/ subfolder below): rebuilt fresh from
# trends/'s own inputs, nothing lost by deleting these.
DATA_DIR = os.environ.get("AUTOMATION_DATA_DIR", os.path.join(REPO_ROOT, "data"))

# Subfolder of DATA_DIR: durable daily-rotating data, tracked in git on
# purpose (not disposable runtime state) - the data actually used to derive
# the ephemeral files above. Named "trends", not "logs": this is real data
# the model learns from - "logs" undersells what's actually useful here.
TRENDS_DIR = os.environ.get("AUTOMATION_TRENDS_DIR", os.path.join(DATA_DIR, "trends"))


def _path(name):
    return os.path.join(DATA_DIR, name)


def read_json(name, default=None):
    path = _path(name)
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def write_json(name, obj):
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=DATA_DIR)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp_path, _path(name))


def daily_log_path(prefix, when, directory=None):
    # directory override lets a caller keep the exact same daily-rotating
    # {prefix}-{date}.jsonl scheme while writing somewhere other than
    # TRENDS_DIR (see app.py's /log - written to /tmp since nothing ever
    # reads it back, so it doesn't need TRENDS_DIR's durability/git-
    # tracking) - defaults to TRENDS_DIR so every other caller is unaffected.
    directory = directory or TRENDS_DIR
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f"{prefix}-{when.strftime('%Y-%m-%d')}.jsonl")


def daily_log_exists(prefix, when, directory=None):
    return os.path.exists(daily_log_path(prefix, when, directory))


def append_daily_jsonl(prefix, when, obj, directory=None):
    with open(daily_log_path(prefix, when, directory), "a") as f:
        f.write(json.dumps(obj) + "\n")


def read_daily_jsonl(prefix, when):
    # orjson, not stdlib json - a real day's telemetry file is tens of
    # thousands of lines (one every few seconds), and /history parses the
    # whole thing fresh on every request (see build_reality_series_in_window) -
    # confirmed ~4.7x faster than stdlib json.loads on this project's own
    # real telemetry (2.67s -> 0.57s for one day's ~30k lines), which is
    # what actually made the dashboard's chart filter look "stuck loading"
    # (not a missing/wrong param - see app.py's get_history docstring).
    # orjson.JSONDecodeError subclasses ValueError, so the except below
    # still catches a malformed line the same way stdlib json's did.
    path = daily_log_path(prefix, when)
    if not os.path.exists(path):
        return
    with open(path, "rb") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield orjson.loads(line)
            except ValueError:
                continue
