#!/usr/bin/env python3
"""Run one pilot crawl attempt and watch it (docs/WEB.md). Standard library, and certifi if installed.

    export PILOT_ADMIN_TOKEN=...                       # the only place it is read from
    python3 deploy/pilot_run.py --service URL --urls FILE     # one URL a line
    python3 deploy/pilot_run.py --service URL --fake 12       # the service's own made-up sites
    python3 deploy/pilot_run.py --service URL --resume ID TOKEN
    python3 deploy/pilot_run.py --service URL compare ID_A ID_B

The job is started with `gcloud run jobs execute` (PROJECT and REGION from the
environment), or with --local as the crawl image in local Docker. A local job
can't crawl --fake sites of a service on this machine: the crawler's proxy
refuses every private address, as it should.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

DEPLOY = Path(__file__).resolve().parent
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
POLL = 5.0
NEVER_CLAIMED = 600.0   # seconds to wait for a job to take the attempt
SILENT = 120.0          # a job heartbeats every 20 s; this long means it is gone


def ssl_context() -> ssl.SSLContext | None:
    """certifi's list of authorities, for a Python that came without one (python.org's
    on a Mac). None means the default. Certificates are checked either way."""
    if os.environ.get("SSL_CERT_FILE"):
        return None  # the default context reads it
    try:
        import certifi
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())


class Service:
    def __init__(self, url: str, token: str) -> None:
        self.url, self._token = url.rstrip("/"), token
        self._context = ssl_context()

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(
            self.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                     "User-Agent": "pilot-run"})
        try:
            with urllib.request.urlopen(request, timeout=60, context=self._context) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as exc:
            sys.exit(f"Error: {method} {path}: HTTP {exc.code} {exc.read().decode(errors='replace')[:300]}")
        except urllib.error.URLError as exc:
            sys.exit(f"Error: {method} {path}: {exc.reason}")


def start_job(args, service_url: str, attempt_id: str, token: str) -> subprocess.Popen | None:
    """Start the job that will claim the attempt. Returns the local process, if any."""
    env = {"COORDINATOR_URL": service_url, "ATTEMPT_ID": attempt_id}
    if args.local:
        parts = urlsplit(service_url)
        if parts.hostname in LOCAL_HOSTS:
            port = f":{parts.port}" if parts.port else ""
            env["COORDINATOR_URL"] = urlunsplit(parts._replace(netloc="host.docker.internal" + port))
        command = ["docker", "run", "--rm", "--init",
                   "--security-opt", f"seccomp={DEPLOY / 'seccomp-chromium.json'}",
                   "--add-host", "host.docker.internal:host-gateway"]
        for name, value in env.items():
            command += ["-e", f"{name}={value}"]
        # By name only, so the token isn't in the command line.
        command += ["-e", "ATTEMPT_TOKEN", args.image, "python3", "-m", "author_crawler.web.worker"]
        print("+", shlex.join(command))
        return subprocess.Popen(command, env={**os.environ, "ATTEMPT_TOKEN": token})

    env["ATTEMPT_TOKEN"] = token
    command = ["gcloud", "run", "jobs", "execute", "pilot-crawl",
               f"--region={os.environ.get('REGION') or 'us-central1'}"]
    if os.environ.get("PROJECT"):
        command.append(f"--project={os.environ['PROJECT']}")
    command.append("--update-env-vars=" + ",".join(f"{k}={v}" for k, v in env.items()))
    print("+", shlex.join(command).replace(token, "<token>"))
    if args.print_only or not shutil.which("gcloud"):
        print("Not started. Run this yourself:")
        print(shlex.join(command))
    elif subprocess.run(command).returncode:
        sys.exit("Error: the job did not start.")
    return None


def watch(service: Service, attempt_id: str, before: int, process) -> dict:
    """Print a line on every change until the job that claims after generation
    `before` has finished, or has plainly died."""
    started, last = time.monotonic(), None
    while True:
        status = service.call("GET", f"/pilot/attempts/{attempt_id}")
        counts = status["counts"]
        line = (f"{status['state']} (generation {status['generation']}): "
                f"{counts['crawled']} crawled, {counts['failed']} failed, "
                f"{counts['unreported']} unreported, {counts['final']}/{counts['total']} final, "
                f"{status['blocked']} blocked")
        if line != last:
            print(f"[{time.monotonic() - started:6.0f}s] {line}", flush=True)
            last = line
        claimed = status["generation"] > before
        if claimed and status["state"] != "running":
            return status
        if claimed and (status["seconds_since_seen"] or 0) > SILENT:
            print("Nothing heard from the job for a while; it was probably killed. Use --resume.")
            return status
        if not claimed and process is not None and process.poll() is not None:
            print("The job ended without claiming the attempt.")
            return status
        if not claimed and time.monotonic() - started > NEVER_CLAIMED:
            print("No job has claimed the attempt.")
            return status
        time.sleep(POLL)


def compare(service: Service, first: str, second: str) -> None:
    """How two attempts over the same list differ, site by site."""
    sides = []
    for attempt_id in (first, second):
        rows = service.call("GET", f"/pilot/attempts/{attempt_id}/sites")["sites"]
        sides.append({r["url"]: (r["status"] or "unreported", "blocked:" in (r["error"] or ""))
                      for r in rows})
    a, b = sides
    shares = []
    for label, side in (("A", a), ("B", b)):
        crawled = sum(status == "crawled" for status, _ in side.values())
        failed = sum(status == "failed" for status, _ in side.values())
        blocked = sum(was for _, was in side.values())
        shares.append(100 * blocked / len(side) if side else 0.0)
        print(f"{label}: {len(side)} sites, {crawled} crawled, {failed} failed, "
              f"{blocked} blocked ({shares[-1]:.1f}%)")
    print(f"Blocked, B minus A: {shares[1] - shares[0]:+.1f} percentage points")
    if set(a) != set(b):
        print(f"The lists differ: {len(set(a) - set(b))} only in A, {len(set(b) - set(a))} only in B.")
    differing = [url for url in a if url in b and a[url] != b[url]]
    print(f"{len(differing)} site(s) differ:")
    for url in differing:
        shown = [f"{status}{', blocked' if blocked else ''}" for status, blocked in (a[url], b[url])]
        print(f"  {url}: A {shown[0]}; B {shown[1]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--service", default=os.environ.get("PILOT_SERVICE_URL"),
                        help="the web service's address (or PILOT_SERVICE_URL)")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--urls", type=Path, help="a file with one URL a line")
    what.add_argument("--fake", type=int, metavar="N", help="the service's first N made-up sites")
    what.add_argument("--resume", nargs=2, metavar=("ID", "TOKEN"))
    parser.add_argument("command", nargs="*", help="compare ID_A ID_B")
    parser.add_argument("--local", action="store_true", help="run the job in local Docker")
    parser.add_argument("--image", default="author-crawler-crawl:dev", help="the local crawl image")
    parser.add_argument("--print-only", action="store_true", help="print the gcloud command, don't run it")
    parser.add_argument("--concurrency", type=int, help="sites at a time (default: the service's)")
    parser.add_argument("--max-seconds", type=int, default=3600)
    parser.add_argument("--max-bytes", type=int)
    args = parser.parse_args()

    token = os.environ.get("PILOT_ADMIN_TOKEN")
    if not token:
        parser.error("PILOT_ADMIN_TOKEN is not set")
    if not args.service:
        parser.error("give --service or set PILOT_SERVICE_URL")
    service = Service(args.service, token)

    if args.command:
        if len(args.command) != 3 or args.command[0] != "compare":
            parser.error("the only command is: compare ID_A ID_B")
        compare(service, args.command[1], args.command[2])
        return 0

    if args.resume:
        attempt_id, attempt_token = args.resume
        before = service.call("GET", f"/pilot/attempts/{attempt_id}")["generation"]
    else:
        if args.urls:
            urls = [line.strip() for line in args.urls.read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")]
        elif args.fake:
            urls = [f"{service.url}/fake/{n}/" for n in range(args.fake)]
        else:
            parser.error("give --urls, --fake or --resume")
        wanted = {"urls": urls, "max_seconds": args.max_seconds, "max_bytes": args.max_bytes}
        if args.concurrency:
            wanted["concurrency"] = args.concurrency
        made = service.call("POST", "/pilot/attempts", wanted)
        attempt_id, attempt_token, before = made["id"], made["token"], 0
        print(f"Attempt {attempt_id} (to continue it: --resume {attempt_id} {attempt_token})")

    process = start_job(args, service.url, attempt_id, attempt_token)
    try:
        status = watch(service, attempt_id, before, process)
    finally:
        if process is not None:
            try:
                process.wait(timeout=30)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                process.terminate()
    print(json.dumps(status, indent=2))
    return 0 if status["state"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
