"""One bounded owner for every Bun subprocess the board service starts."""

import os
import signal
import subprocess
import threading
from pathlib import Path

_REPO = Path(__file__).resolve().parents[4]
# Layout and raster processes share this host-wide bound across all requests.
_SLOTS = threading.BoundedSemaphore(2)


def run(argv, payload, timeout, stdout, stderr):
    """Run argv in the repo with payload on stdin; return its exit code.

    On timeout the whole process group is killed and TimeoutExpired propagates.
    """
    with _SLOTS:
        process = subprocess.Popen(
            argv,
            cwd=_REPO,
            env={"PATH": os.environ.get("PATH", "")},
            stdin=subprocess.PIPE,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        try:
            process.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return process.returncode
