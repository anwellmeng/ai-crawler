"""The app's Anthropic key, kept in the system keychain.

The key is never logged or written to a file. keyring is imported inside a
function: only the app needs it. Errors carry a sentence for the user; only the
exception's type is logged, in case its text holds the key.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

SERVICE = "Author Crawler"
_USER = "anthropic-api-key"
ENV_VAR = "ANTHROPIC_API_KEY"

_applied = False  # True while the variable holds a key that came from the keychain


class KeychainError(Exception):
    """Its text is meant for the user."""


def _call(action: str, work):
    try:
        import keyring

        return work(keyring)
    except Exception as exc:
        logger.error("Keychain %s failed: %s", action, type(exc).__name__)
        raise KeychainError(f"Could not {action} the API key in this computer's keychain.") from None


def get_key() -> str | None:
    return _call("read", lambda k: k.get_password(SERVICE, _USER)) or None


def save_key(key: str) -> None:
    _call("save", lambda k: k.set_password(SERVICE, _USER, key))


def delete_key() -> None:
    """Remove the key from the keychain and from this process's environment."""
    global _applied
    if get_key() is not None:
        _call("delete", lambda k: k.delete_password(SERVICE, _USER))
    os.environ.pop(ENV_VAR, None)
    _applied = False


def apply_key() -> bool:
    """Put the stored key into the environment, over any value already there.
    Call before a run. True if a key is set, from either place.

    analyze.py must be imported first: it loads .env, which must not bring back
    a key deleted here.
    """
    global _applied
    key = get_key()
    if key:
        os.environ[ENV_VAR] = key
        _applied = True
    elif _applied:  # removed from the keychain by something else
        os.environ.pop(ENV_VAR, None)
        _applied = False
    return bool(os.environ.get(ENV_VAR))
