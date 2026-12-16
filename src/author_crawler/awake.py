"""Keep the computer from sleeping while a run is going."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


@contextmanager
def keep_awake():
    """Hold off idle sleep for the length of the block. Failing to is only logged.

    Windows ties the request to the calling thread, so enter and leave the block
    on one thread that stays alive in between.
    """
    release = None
    try:
        release = _hold()
    except Exception:
        logger.warning("Could not keep the computer awake", exc_info=True)
    try:
        yield
    finally:
        if release:
            try:
                release()
            except Exception:
                logger.warning("Could not let the computer sleep again", exc_info=True)


def _hold():
    """Start holding off sleep. Returns the call that undoes it, or None."""
    if sys.platform == "darwin":
        # -w: caffeinate also exits if this process dies.
        process = subprocess.Popen(
            ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        def release():
            process.terminate()
            process.wait(timeout=5)

        return release
    if sys.platform == "win32":
        import ctypes

        state = ctypes.windll.kernel32.SetThreadExecutionState
        state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
        return lambda: state(_ES_CONTINUOUS)
    return None
