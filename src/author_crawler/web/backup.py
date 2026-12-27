"""One private dump of the hosted database, put in a bucket (the job "backup").

    DATABASE_URL=... BACKUP_BUCKET=... python3 backup.py

Standard library only: the image (deploy/backup.Dockerfile) holds this file and
PostgreSQL's tools, none of the app. The job's account may only create objects,
so an earlier copy can't be read, changed or removed from here. Nothing printed
holds the URL, the token or what pg_dump said, which can quote both host and data.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.parse import quote, unquote, urlsplit

METADATA_URL = "http://metadata.google.internal"
STORAGE_URL = "https://storage.googleapis.com"
DUMP_SECONDS = 8 * 60
NETWORK_SECONDS = 60

# Without these a dump isn't one to rely on.
REQUIRED = ("app.users", "app.blocks", "app.export_digests", "public.schema_migrations")

# What a URL may name, and how libpq takes it from the environment.
_LIBPQ = {
    "host": "PGHOST", "hostaddr": "PGHOSTADDR", "port": "PGPORT", "user": "PGUSER",
    "password": "PGPASSWORD", "dbname": "PGDATABASE", "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY",
    "sslcrl": "PGSSLCRL", "sslsni": "PGSSLSNI", "sslnegotiation": "PGSSLNEGOTIATION",
    "ssl_min_protocol_version": "PGSSLMINPROTOCOLVERSION",
    "ssl_max_protocol_version": "PGSSLMAXPROTOCOLVERSION",
    "channel_binding": "PGCHANNELBINDING", "require_auth": "PGREQUIREAUTH",
    "gssencmode": "PGGSSENCMODE", "options": "PGOPTIONS", "application_name": "PGAPPNAME",
    "connect_timeout": "PGCONNECT_TIMEOUT", "target_session_attrs": "PGTARGETSESSIONATTRS",
}
_TABLE_DATA = re.compile(r"^\d+; \d+ \d+ TABLE DATA (\S+) (\S+)", re.MULTILINE)


class Failed(Exception):
    """Its text is printed, so it is only ever a step and a type or status code."""


def connection_env(url: str) -> dict[str, str]:
    """The URL as libpq's variables, so that the password is in no argument list."""
    unusable = Failed("DATABASE_URL is not a PostgreSQL URL this job can use")
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("postgres", "postgresql"):
            raise unusable
        userinfo, _, hostport = parts.netloc.rpartition("@")
        user, _, password = userinfo.partition(":")
        port = parts.port
        # Not parts.hostname, which lowercases: a socket's directory is a path.
        host = hostport[1:].partition("]")[0] if hostport.startswith("[") else hostport.partition(":")[0]
        found = {"host": unquote(host), "port": "" if port is None else str(port),
                 "user": unquote(user), "password": unquote(password),
                 "dbname": unquote(parts.path[1:])}
        for pair in filter(None, parts.query.split("&")):
            name, equals, value = pair.partition("=")
            name = unquote(name)
            if not equals or name not in _LIBPQ:
                raise unusable
            found[name] = unquote(value)  # not parse_qsl: to libpq a "+" is a "+"
    except ValueError:
        raise unusable from None
    env = {_LIBPQ[name]: value for name, value in found.items() if value}
    if "PGHOST" not in env or "PGDATABASE" not in env or any("\0" in v for v in env.values()):
        raise unusable
    # Added last, so that it wins over anything the URL's own options say.
    env["PGOPTIONS"] = f"{env.get('PGOPTIONS', '')} -c default_transaction_read_only=on".strip()
    env.setdefault("PGCONNECT_TIMEOUT", str(NETWORK_SECONDS))
    return env


def _tool(step: str, args: list[str], env: dict[str, str], seconds: int) -> str:
    try:
        done = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=seconds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Failed(f"{step}: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise Failed(f"{step}: exit status {done.returncode}")
    return done.stdout.decode("utf-8", "replace")


def dump(path: str, database: dict[str, str]) -> int:
    """Write the dump and look into it; how many tables' data it lists."""
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("PG") and name != "DATABASE_URL"}
    # Row security stays as pg_dump sets it (off): it fails rather than leave rows out.
    _tool("pg_dump", ["pg_dump", "--format=custom", "--no-owner", "--no-password", "--file", path],
          {**env, **database}, DUMP_SECONDS)
    listing = _tool("pg_restore --list", ["pg_restore", "--list", path], env, NETWORK_SECONDS)
    tables = {f"{schema}.{table}" for schema, table in _TABLE_DATA.findall(listing)}
    missing = [name for name in REQUIRED if name not in tables]
    if missing:
        raise Failed(f"check: no data for {', '.join(missing)}")
    return len(tables)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # the token goes nowhere else
        return None


# No proxy from the environment either.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _request(request: urllib.request.Request) -> dict:
    """The reply's JSON. HTTPError, a connection's error or ValueError."""
    with _OPENER.open(request, timeout=NETWORK_SECONDS) as reply:
        found = json.load(reply)
    if not isinstance(found, dict):
        raise ValueError
    return found


def access_token(metadata_url: str) -> str:
    request = urllib.request.Request(
        f"{metadata_url}/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"})
    try:
        token = _request(request)["access_token"]
    except urllib.error.HTTPError as exc:
        raise Failed(f"token: HTTP {exc.code}") from None
    except (OSError, HTTPException, ValueError, KeyError) as exc:
        raise Failed(f"token: {type(exc).__name__}") from None
    if not isinstance(token, str) or not token:
        raise Failed("token: no token in the reply")
    return token


def upload(path: str, bucket: str, name: str, token: str, storage_url: str) -> int:
    """Create the object, never replacing one; returns its size."""
    size = os.path.getsize(path)
    with open(path, "rb") as file:
        digest = hashlib.md5(usedforsecurity=False)
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    url = (f"{storage_url}/upload/storage/v1/b/{quote(bucket, safe='')}/o"
           f"?uploadType=media&ifGenerationMatch=0&name={quote(name, safe='')}")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream",
               "Content-Length": str(size)}
    for attempt in (1, 2):
        try:
            with open(path, "rb") as file:  # sent in blocks, not read whole
                reply = _request(urllib.request.Request(url, data=file, headers=headers, method="POST"))
            break
        except urllib.error.HTTPError as exc:
            # The name is new each run: it can only be there from the first try.
            if exc.code == 412 and attempt == 2:
                return size
            if exc.code < 500 or attempt == 2:
                raise Failed(f"upload: HTTP {exc.code}") from None
        except (OSError, HTTPException) as exc:
            if attempt == 2:
                raise Failed(f"upload: {type(exc).__name__}") from None
        except ValueError:
            raise Failed("upload: unreadable reply") from None
    if str(reply.get("size")) != str(size):
        raise Failed("upload: the stored size differs")
    if reply.get("md5Hash") != base64.b64encode(digest.digest()).decode("ascii"):
        raise Failed("upload: the stored checksum differs")
    return size


def main(metadata_url: str = METADATA_URL, storage_url: str = STORAGE_URL) -> int:
    started = time.monotonic()
    step = "settings"
    try:
        url = os.environ.get("DATABASE_URL", "").strip()
        bucket = os.environ.get("BACKUP_BUCKET", "").strip()
        if not url or not bucket:
            raise Failed("DATABASE_URL and BACKUP_BUCKET must be set")
        database = connection_env(url)
        with tempfile.TemporaryDirectory() as folder:  # removed however this ends
            path = os.path.join(folder, "crawler.dump")
            step = "dump"
            tables = dump(path, database)
            step = "upload"
            name = f"crawler-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.dump"
            size = upload(path, bucket, name, access_token(metadata_url), storage_url)
    except Failed as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # no traceback: it could quote the URL or the token
        print(f"backup failed: {step}: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "bytes": size, "tables": tables,
                      "seconds": round(time.monotonic() - started, 1)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
