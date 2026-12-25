"""A made-up service for looking at the page by hand. Not part of the build or the app.

    cd webui && npm run build && python3 dev/mock_server.py      # http://127.0.0.1:8765
    npm run dev                                                  # or with live reload

Open /__mock/NAME to start a state again: full (default), empty, nokey, signedout,
review, jobs, queued, waiting, failed, results, hostile, changed (the first start is
answered with 409), down (the job list fails). Sends the service's content policy.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

APP = Path(__file__).resolve().parents[2] / "src/author_crawler/web/static/app"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
       "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
NOW = "2026-12-25T10:00:00+00:00"
HOSTILE = '<img src=x onerror=alert(1)>'
LONG = "a-very-long-author-website-name-that-has-to-wrap-somewhere-on-a-narrow-screen-indeed.example.com"
STATUSES = ["ok", "form only", "check by hand", "nothing found", "do not email", "repeat"]


def job(n: int, **change) -> dict:
    base = {
        "id": f"job-{n}", "run_id": f"run-{n}", "kind": "search", "state": "running", "phase": "crawl", "position": None,
        "stopping": False, "sites": {"done": 26, "total": 170}, "progress": {"done": 26, "total": 170}, "charge_unknown": 0,
        "error": None, "created_at": f"2026-12-25T09:0{n}:00+00:00", "started_at": NOW, "ended_at": None,
        "starting": False, "step": 1, "cost": 0.0, "file_name": f"authors-{n}.csv", "name": None,
    }
    return {**base, **change}


def run(n: int, state: str, current: dict | None, **change) -> dict:
    base = {
        "id": f"run-{n}", "file_name": f"authors-{n}.csv", "name": None, "state": state,
        "created_at": f"2026-12-2{n % 5}T09:00:00+00:00", "started_at": NOW, "ended_at": None,
        "websites": 170, "cost": 0.0421, "error": current["error"] if current else None, "job": current,
    }
    return {**base, **change}


def review(rid: str, name: str, key: dict, **change) -> dict:
    base = {
        "id": rid, "file_name": name, "created_at": NOW, "stamp": "s1", "total": 170,
        "counts": {"new": 160, "reuse": 2, "outdated": 5, "retry": 3},
        "outdated": [{"url": f"https://older-{i}.example.com", "age_days": None if i == 4 else 190 + i * 30} for i in range(5)],
        "charge_unknown": ["https://unclear-one.example.com", f"https://{LONG}"],
        "unusable": [{"line": i + 2, "text": f"not a website {i}"} for i in range(10)], "unusable_count": 12,
        "blocked": 3, "repeated": 44, "reuse_days": 180,
        "estimate": {"per_site": 0.0012, "low_each": 0.0009, "high_each": 0.0016}, "key": key,
    }
    return {**base, **change}


def website(i: int) -> dict:
    status = STATUSES[i % len(STATUSES)] if i % 9 else "ok"
    url = f"https://author-{i:05d}.example.com"
    addresses = []
    if status == "ok":
        addresses = [{"address": f"jane{i}@author-{i:05d}.example.com", "type": "author", "state": "eligible", "page": url + "/contact"}]
        if i % 18 == 0:
            addresses.append({"address": f"agent{i}@agency.example.org", "type": "rep", "state": "eligible", "page": url + "/about"})
    elif status == "check by hand":
        addresses = [{"address": f"maybe{i}@nowhere.example.net", "type": "check", "state": "unverified", "page": None}]
    elif status == "do not email":
        addresses = [{"address": f"stop{i}@author-{i:05d}.example.com", "type": "author", "state": "listed", "page": url}]
    return {
        "url": url, "status": status, "note": "A contact page could not be read." if status == "check by hand" else "",
        "checked_on": "age unknown" if i % 13 == 5 else f"2026-12-{1 + i % 25:02d}", "addresses": addresses,
        "contact_links": [url + "/contact"] if status == "form only" else [],
        "sources": [{"source_url": f"https://awards.example.org/winners/{i}", "source_award": "awards.example.org"}],
    }


HOSTILE_SITE = {
    "url": f"https://{LONG}/{HOSTILE}", "status": HOSTILE, "note": f"{HOSTILE} <script>alert(2)</script>", "checked_on": "2026-12-25",
    "addresses": [{"address": f"{HOSTILE}@{LONG}", "type": HOSTILE, "state": "eligible", "page": "javascript:alert(3)"}],
    "contact_links": ["javascript:alert(4)", f"https://x.example.com/{HOSTILE}"],
    "sources": [{"source_url": "javascript:alert(5)", "source_award": HOSTILE}],
}


class State:
    def __init__(self, name: str = "full") -> None:
        self.name = name
        self.signed_in = name != "signedout"
        saved = name not in ("nokey", "empty")
        self.key = {"configured": saved, "state": "active" if saved else None, "set_at": NOW if saved else None}
        self.settings = {"reuse_days": 180, "time_zone": "UTC"}
        self.websites, self.unchecked, self.changed, self.starts = 170, 0, name == "changed", 0
        self.jobs: list[dict] = []
        self.runs: list[dict] = []
        self.reviews: dict[str, dict] = {}
        if name == "empty":
            return
        brief = {"configured": saved, "state": self.key["state"]}
        self.reviews = {"rev-1": review("rev-1", "spring winners (final).xlsx", brief)}
        crawling = job(1, name="Spring winners")
        starting = job(2, step=2, phase="analyze", starting=True, progress={"done": 0, "total": 40}, cost=0.0137)
        queued = job(3, state="queued", position=2, phase=None, step=None, progress={"done": 0, "total": 0})
        waiting = job(4, state="waiting", phase=None, step=None)
        failed = job(5, state="failed", phase=None, step=None, ended_at=NOW, charge_unknown=2, cost=0.21,
                     error="Anthropic said the account has no credit left. Add credit, then resume.")
        done = job(6, state="done", phase=None, step=None, ended_at=NOW, cost=0.1893)
        stopped = job(7, state="stopped", phase=None, step=None, ended_at=NOW)
        chosen = {
            "jobs": [crawling, starting], "queued": [crawling, starting, queued], "waiting": [crawling, waiting],
            "failed": [failed, stopped], "review": [], "results": [done], "hostile": [], "nokey": [],
            "changed": [], "down": [crawling], "signedout": [],
        }.get(name, [crawling, starting, queued, done])
        self.jobs = chosen
        states = {"queued": "running", "waiting": "running", "done": "finished"}
        self.runs = [run(int(j["id"][4:]), states.get(j["state"], j["state"]), j, name=j["name"]) for j in reversed(chosen)]
        self.runs.append(run(8, "finished", None, name="Last autumn", websites=170))
        if name == "results":
            self.websites, self.unchecked = 5000, 0
        if name == "hostile":
            self.websites = 12
            self.runs = [run(8, "failed", None, name=HOSTILE, file_name=f"{HOSTILE}{LONG}.csv", error=HOSTILE)]
            self.jobs = [job(9, state="failed", ended_at=NOW, error=f"{HOSTILE} {LONG}", name=f"{HOSTILE} {LONG}")]
            self.reviews = {"rev-1": review("rev-1", f"{HOSTILE}{LONG}.csv", brief,
                                            unusable=[{"line": 3, "text": HOSTILE}], unusable_count=1,
                                            charge_unknown=[HOSTILE], outdated=[{"url": HOSTILE, "age_days": 1}])}


STATE = State()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body=None, kind: str = "application/json", headers: dict | None = None) -> None:
        data = body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, status: int, detail: str, **more) -> None:
        self.reply(status, {"detail": detail, **more})

    def handle_request(self) -> None:
        global STATE
        url = urlsplit(self.path)
        path, method = url.path, self.command
        body = self.body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if path.startswith("/__mock/"):
            STATE = State(path.split("/")[-1])
            return self.reply(303, headers={"Location": "/"})
        if path == "/":
            return self.file(APP / "index.html")
        if path.startswith("/static/app/"):
            return self.file(APP / path[len("/static/app/"):])
        if path == "/auth/start":
            STATE.signed_in = True
            return self.reply(303, headers={"Location": "/"})
        if method != "GET" and self.headers.get("X-Requested-With") != "author-crawler":
            return self.refuse(403, "request not allowed")
        if path == "/auth/logout":
            STATE.signed_in = False
            return self.reply(204)
        if not STATE.signed_in:
            return self.refuse(401, "not signed in")
        self.api(method, path.split("/")[2:], json.loads(body) if body and body[:1] == b"{" else {})

    def file(self, path: Path) -> None:
        if not path.resolve().is_relative_to(APP) or not path.is_file():
            return self.refuse(404, "not found")
        kinds = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
        self.reply(200, path.read_bytes(), kinds.get(path.suffix, "application/octet-stream"))

    def api(self, method: str, parts: list[str], sent: dict) -> None:
        s = STATE
        match method, parts:
            case "GET", ["me"]:
                return self.reply(200, {"name": "Sample Person", "email": "sample@example.com"})
            case "GET", ["settings"]:
                return self.reply(200, s.settings)
            case "PUT", ["settings"]:
                s.settings = sent
                for item in s.reviews.values():  # a shorter reuse age makes more results older
                    item.update(reuse_days=sent["reuse_days"], stamp=f"s{sent['reuse_days']}")
                    if sent["reuse_days"] < 180:
                        item["counts"] = {"new": 160, "reuse": 0, "outdated": 7, "retry": 3}
                return self.reply(200, s.settings)
            case "GET", ["key"]:
                return self.reply(200, s.key)
            case "PUT", ["key"]:
                if not sent.get("key", "").startswith("sk-ant-"):
                    return self.refuse(422, "that doesn't look like a Claude key")
                s.key = {"configured": True, "state": "active", "set_at": NOW}
                for item in s.reviews.values():
                    item["key"] = {"configured": True, "state": "active"}
                return self.reply(200, s.key)
            case "DELETE", ["key"]:
                s.key = {"configured": False, "state": None, "set_at": None}
                return self.reply(200, s.key)
            case "GET", ["reviews"]:
                return self.reply(200, {"reviews": [{k: r[k] for k in ("id", "file_name", "created_at", "total")} for r in s.reviews.values()]})
            case "POST", ["reviews"]:
                name = unquote(self.headers.get("X-File-Name", ""))
                if not self.body:
                    return self.refuse(422, "The file is empty.")
                if "bad" in name:
                    return self.refuse(422, "No website addresses were found in this file.", unusable=[{"line": 2, "text": HOSTILE}])
                rid = f"rev-{len(s.reviews) + 2}"
                s.reviews[rid] = review(rid, name, {"configured": s.key["configured"], "state": s.key["state"]})
                return self.reply(201, s.reviews[rid])
            case "GET", ["reviews", rid] if rid in s.reviews:
                return self.reply(200, s.reviews[rid])
            case "DELETE", ["reviews", rid] if rid in s.reviews:
                del s.reviews[rid]
                return self.reply(204)
            case "POST", ["reviews", rid, "start"] if rid in s.reviews:
                item = s.reviews[rid]
                if s.changed:
                    s.changed = False
                    item.update(stamp="s2", counts={"new": 158, "reuse": 4, "outdated": 5, "retry": 3})
                    return self.refuse(409, "The list changed.", review=item)
                s.starts += 1
                new = job(9, starting=True, progress={"done": 0, "total": 0}, sites={"done": 0, "total": item["total"]},
                          file_name=item["file_name"], id=f"job-new-{s.starts}", run_id=f"run-new-{s.starts}")
                s.jobs.append(new)
                s.runs.insert(0, run(9, "running", new, id=new["run_id"], file_name=item["file_name"], cost=0))
                del s.reviews[rid]
                return self.reply(201, {"run_id": new["run_id"], "job": new})
            case "GET", ["runs"]:
                return self.reply(200, {"runs": s.runs})
            case "GET", ["runs", rid] | ["runs", rid, "results"]:
                found = next((r for r in s.runs if r["id"] == rid), None)
                if not found:
                    return self.refuse(404, "not found")
                if parts[-1] != "results":
                    return self.reply(200, found)
                sites = [HOSTILE_SITE] if s.name == "hostile" else []
                sites += [website(i) for i in range(s.websites)]
                return self.reply(200, {"run": found, "unchecked_domains": s.unchecked, "websites": sites,
                                        "counts": {"recipients": {"eligible": sum(a["state"] == "eligible" for w in sites for a in w["addresses"])}}})
            case "PATCH", ["runs", rid]:
                found = next(r for r in s.runs if r["id"] == rid)
                found["name"] = sent["name"]
                return self.reply(200, found)
            case "GET", ["jobs"]:
                if s.name == "down":
                    return self.refuse(503, "the database is unavailable; try again")
                return self.reply(200, {"jobs": s.jobs})
            case "POST", ["jobs", jid, "stop"]:
                found = next(j for j in s.jobs if j["id"] == jid)
                if found["state"] in ("queued", "waiting"):
                    found.update(state="stopped", ended_at=NOW)
                else:
                    found.update(state="stopping", stopping=True)
                return self.reply(200, found)
            case "POST", ["runs", rid, "resume" | "retry-charged"]:
                found = next(r for r in s.runs if r["id"] == rid)
                s.starts += 1
                new = job(9, id=f"job-again-{s.starts}", run_id=rid, starting=True, step=2 if parts[-1] == "retry-charged" else 1,
                          created_at="2026-12-25T11:00:00+00:00", file_name=found["file_name"], name=found["name"])
                s.jobs = [j for j in s.jobs if j["run_id"] != rid] + [new]
                found.update(job=new, state="running", error=None)
                return self.reply(200, new)
        self.refuse(404, "not found")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_request


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
