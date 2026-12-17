"""Technical text that is safe to show: secrets and private addresses removed.

Used for the "Show details" text on the page, which a user may copy into a
support request. Pure apart from reading ANTHROPIC_API_KEY and the home folder.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

DETAILS_LENGTH = 2000

_KEY = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")
_AT = r"(?:@|%40|&#0*64;|&#x0*40;)"
_EMAIL = re.compile(rf"[A-Za-z0-9._%+\-]+{_AT}[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+", re.IGNORECASE)
_OTHER_HOME = re.compile(r"(/Users/|/home/|[A-Za-z]:\\Users\\)([^/\\\s'\"]+)")


def redact(text: str | None) -> str:
    if not text:
        return ""
    text = str(text)
    secret = os.environ.get("ANTHROPIC_API_KEY", "")
    if len(secret) >= 8:
        text = text.replace(secret, "[key]")
    text = _KEY.sub("[key]", text)
    text = _EMAIL.sub("[email]", text)
    home = str(Path.home())
    if len(home) > 1:
        text = re.sub(re.escape(home) + r"(?![\w.\-])", "~", text)  # not /rootfs for /root
    return _OTHER_HOME.sub(lambda m: m[1] + "[user]", text)
