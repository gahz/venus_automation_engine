#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
    echo "Missing .env - copy .env.example to .env and fill in real coordinates first." >&2
    exit 1
fi

if [ ! -d venv ]; then
    python3 -m venv venv
fi

# shellcheck disable=SC1091
source venv/bin/activate
# `python3 -m pip`, not bare `pip` - on some distros a freshly-created
# venv doesn't get a `pip` script on PATH (missing/partial python3-venv
# package) even though the venv's own python3 always exists; this fails
# with a clearer "No module named pip" instead of "command not found" if
# pip is truly missing from the venv itself.
python3 -m pip install -q -r requirements.txt

set -a
# shellcheck disable=SC1091
source .env
set +a

# $$ still refers to this shell's own PID here, and `exec` below replaces
# this process with python3 in place (same PID), so recording it now is
# what lets shutdown.sh signal the real service process directly. This
# matters because macOS's `screen` wraps detached sessions in a BSD
# `login` process for pty/session accounting, and that `login` process
# does not forward SIGHUP to the child it's waiting on - `screen -X quit`
# was found to kill the session bookkeeping while silently orphaning the
# actual running service (port still bound) rather than stopping it.
echo $$ > /tmp/automation_engine.pid
# python3 -u: when stdout is a file (startup.sh's redirect), not a
# terminal, Python switches from line-buffered to fully-buffered - output
# only actually reaches the log file once the buffer fills, defeating the
# log file's whole purpose (`tail -f` showing the bootstrap process live).
exec python3 -u app.py
