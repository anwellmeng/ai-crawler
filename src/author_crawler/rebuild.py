"""Rebuild the lists of app runs made before schema v2 (called by db._migrate)."""

from __future__ import annotations

import sqlite3


def rebuild_runs(conn: sqlite3.Connection) -> None:
    """Placeholder until the rebuild is written."""
