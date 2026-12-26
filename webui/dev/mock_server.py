"""A made-up service for looking at the page by hand. Not part of the build or the app.

    cd webui && npm run build && python3 dev/mock_server.py      # http://127.0.0.1:8765
    npm run dev                                                  # or with live reload

Open /__mock/NAME to start a state again: full (default), empty, nokey, signedout,
review, jobs, queued, waiting, failed, results, hostile, changed (the first start is
answered with 409), down (the job list fails). Sends the service's content policy.

Award library: collected (the example of 170 websites, ended), collecting (it moves as the job list
is asked, about 10 seconds an edition), three (three jobs at once), sample, nothing (a collection that
found nothing), and changed (the first collect and the first saving of winners pages get 409).
hostile has an award, a collection and a sample written by a stranger. A start of your own moves too.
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
        "source": None,
        "id": rid, "file_name": name, "created_at": NOW, "stamp": "s1", "total": 170,
        "counts": {"new": 160, "reuse": 2, "outdated": 5, "retry": 3},
        "outdated": [{"url": f"https://older-{i}.example.com", "age_days": None if i == 4 else 190 + i * 30} for i in range(5)],
        "charge_unknown": ["https://unclear-one.example.com", f"https://{LONG}"],
        "unusable": [{"line": i + 2, "text": f"not a website {i}"} for i in range(10)], "unusable_count": 12,
        "blocked": 3, "repeated": 44, "reuse_days": 180,
        "estimate": {"per_site": 0.0012, "low_each": 0.0009, "high_each": 0.0016}, "key": key,
    }
    return {**base, **change}


# ── The award library ──

SEASONS = ["Fall 2024", "Spring 2023", "Fall 2023", "Spring 2022", "Fall 2022", "Spring 2021", "Fall 2021",
           "Spring 2020", "Fall 2020"]
# The owner's example: (label, state, websites, unread pages, error)
BOOKFEST = [("Fall 2024", "complete", 24, 0, None), ("Spring 2023", "complete", 21, 0, None),
            ("Fall 2023", "complete", 35, 0, None), ("Spring 2022", "complete", 25, 0, None),
            ("Fall 2022", "complete", 32, 0, None), ("Spring 2021", "partial", 1, 1, "1 page could not be read."),
            ("Fall 2021", "failed", 0, 3, "No websites were found. 3 pages could not be read."),
            ("Spring 2020", "failed", 0, 0, "No websites were found."),
            ("Fall 2020", "failed", 0, 1, "No websites were found. 1 page could not be read.")]
PAGETURNER = [("2024", "partial", 45, 1, "1 page could not be read.")]


def key_of(label: str) -> str:
    return label.lower().replace(" ", "-")


def edition(label: str, state: str | None = None, sites: int = 0, unread: int = 0, error: str | None = None) -> dict:
    """An edition as the library lists it."""
    complete = {"date": NOW, "sites": sites} if state == "complete" else None
    attempt = state and {"state": state, "date": NOW, "sites": sites, "failed_pages": unread, "error": error}
    return {"key": key_of(label), "label": label, "complete": complete, "attempt": attempt or None}


def award(aid: str, name: str, site: str, editions: list, **change) -> dict:
    return {"id": aid, "name": name, "site": site, "origin": "built in", "version": 0, "built_in_changed": False,
            "verified": None, "input": False, "needs_start_pages": False, "editions": editions, "saved": None, **change}


def library(collected: bool, hostile: bool) -> list[dict]:
    saved = lambda sites, n: {"job": "col-1", "date": NOW, "sites": sites, "editions": n}
    found = [
        award("bookfest", "The BookFest", "https://www.thebookfest.com",
              [edition(*row) if collected else edition(row[0]) for row in BOOKFEST], verified="sample",
              saved=saved(125, 6) if collected else None),
        award("pageturner", "Page Turner Awards", "https://pageturnerawards.com",
              [edition(*row) if collected else edition(row[0]) for row in PAGETURNER] + [edition("2023")],
              saved=saved(45, 1) if collected else None),
        award("niea", "National Indie Excellence Awards", "https://www.indieexcellence.com",
              [edition("19th", "failed", 0, 1, "The site showed a robot check."), edition("18th")]),
        award("ibpa", "IBPA Book Awards", "https://ibpabookaward.org", [], input=True, needs_start_pages=True),
        award("mca_store", "Mom\u2019s Choice Awards", "https://store.momschoiceawards.com",
              [edition("All", "complete", 214)], origin="copy", version=2, built_in_changed=True,
              saved={"job": "col-2", "date": NOW, "sites": 214, "editions": 1}),
        award("harbor", "Harbor Book Prize", "https://harbor.example", [edition("Winners")], origin="added", version=1),
    ]
    if hostile:
        found.insert(0, award("hostile", f"{HOSTILE} {LONG}", f"javascript:alert(1)//{LONG}",
                              [edition(f"{HOSTILE} {LONG}", "partial", 3, 2, f"{HOSTILE} <script>alert(2)</script>")],
                              origin="added", saved=saved(3, 1)))
    return found


class Collecting:
    """A collect job. One edition is finished every `every` questions about the jobs."""

    def __init__(self, jid: str, chosen: list[dict], sample: bool, rows: list[dict], ended: bool = False,
                 request: list | None = None) -> None:
        self.id, self.sample, self.rows, self.chosen = jid, sample, rows, request or chosen
        self.state = "done" if ended else "running"
        self.asked, self.every = 0, 2
        self.created = f"2026-12-25T09:3{jid[-1]}:00+00:00"
        if ended:
            for row in rows:
                row.update(state=row["final"], started=True)

    def advance(self) -> None:
        if self.state in ("done", "stopped", "failed"):
            return
        self.asked += 1
        if self.state == "stopping":
            self.stop()
            return
        current = next((r for r in self.rows if r["state"] == "running"), None)
        if current and self.asked % self.every == 0:
            current["state"] = current["final"]
            current = None
        if current is None and self.asked > 1:
            waiting = next((r for r in self.rows if r["state"] == "waiting"), None)
            if waiting:
                waiting.update(state="running", started=True)
            else:
                self.state = "done"

    def stop(self) -> None:
        self.state = "stopped"
        for row in self.rows:
            if row["state"] in ("waiting", "running"):
                row["state"] = "stopped"

    def job(self) -> dict:
        count = lambda state: sum(r["state"] == state for r in self.rows)
        counts = {s: count(s) for s in ("complete", "partial", "failed", "stopped")}
        names = list(dict.fromkeys(r["name"] for r in self.rows))
        current = next((r for r in self.rows if r["state"] == "running"), None)
        ended = self.state in ("done", "stopped", "failed")
        return {"id": self.id, "kind": "collect", "run_id": None, "state": self.state, "phase": None, "position": None,
                "stopping": self.state == "stopping", "starting": self.state == "running" and self.asked < 2 and not ended,
                "step": None, "error": None, "created_at": self.created, "started_at": NOW,
                "ended_at": NOW if ended else None, "cost": 0, "charge_unknown": 0,
                "title": names[0] + (f" and {len(names) - 1} more" if len(names) > 1 else ""), "sample": self.sample,
                "editions": {"done": counts["complete"] + counts["partial"] + counts["failed"], "total": len(self.rows),
                             **counts},
                "current": current and {"award": current["name"], "label": current["label"], "pages": self.asked},
                "websites": unique(self.rows)}

    def outcome(self) -> dict:
        awards: dict = {}
        for r in self.rows:
            entry = awards.setdefault(r["award"], {"id": r["award"], "name": r["name"], "websites": 0, "editions": []})
            finished = r["state"] in ("complete", "partial", "failed")
            entry["websites"] = unique([x for x in self.rows if x["award"] == r["award"]])
            entry["editions"].append({
                "key": r["key"], "label": r["label"], "state": r["state"], "started": r["started"],
                "sites": r["sites_final"] if finished else None,
                "failed_pages": r["unread"] if finished else None,
                "refused_pages": r["refused"] if finished else None, "limited": False,
                "error": r["error"] if finished else None})
        pairs = []
        if self.sample:
            n = sum(r["sites_final"] for r in self.rows if r["state"] in ("complete", "partial"))
            pairs = [{"url": f"https://sample-author-{i}.example.com",
                      "source": f"https://awards.example.org/book/{i}"} for i in range(n)]
            if any(r["award"] == "hostile" for r in self.rows):
                pairs = [{"url": f"javascript:alert(1)//{HOSTILE}{LONG}", "source": f"{HOSTILE} {LONG}"}]
        job = self.job()
        states = ("complete", "partial", "failed", "stopped", "waiting", "running")
        return {"job": job, "sample": self.sample, "websites": job["websites"],
                "counts": {x: sum(r["state"] == x for r in self.rows) for x in states},
                "awards": list(awards.values()), "pairs": pairs, "chosen": self.chosen}


def unique(rows: list[dict]) -> int:
    """Websites counted once. In the owner's example 13 of The BookFest's are in two editions."""
    found = sum(r["sites_final"] for r in rows if r["state"] in ("complete", "partial"))
    twice = 13 if any(r["award"] == "bookfest" and r["key"] == "spring-2023" and r["state"] == "complete" for r in rows) else 0
    return found - twice


def rows_for(found: dict, keys: list[str], sample: bool = False) -> list[dict]:
    table = {key_of(r[0]): r for r in {"bookfest": BOOKFEST, "pageturner": PAGETURNER}.get(found["id"], [])}
    rows = []
    for e in found["editions"]:
        if e["key"] not in keys:
            continue
        _, state, sites, unread, error = table.get(e["key"], (e["label"], "complete", 14, 0, None))
        refused = 0
        if found["id"] == "niea":
            state, sites, unread, error, refused = "failed", 0, 1, "The site refused our server.", 1
        if sample and state == "complete":
            sites = 5
        rows.append({"award": found["id"], "name": found["name"], "key": e["key"], "label": e["label"],
                     "state": "waiting", "final": state, "sites_final": sites, "unread": unread, "error": error,
                     "refused": refused, "started": False})
    return rows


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
        self.keys: dict[str, str] = {}
        self.jobs: list[dict] = []
        self.runs: list[dict] = []
        self.reviews: dict[str, dict] = {}
        self.awards = library(name not in ("empty", "nokey"), name == "hostile")
        self.collections: dict[str, Collecting] = {}
        self.page_changed = name == "changed"
        self.collect_changed = name == "changed"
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
        by_id = {a["id"]: a for a in self.awards}
        example = lambda: [a for k in ("bookfest", "pageturner")
                           for a in rows_for(by_id[k], [key_of(r[0]) for r in {"bookfest": BOOKFEST, "pageturner": PAGETURNER}[k]])]
        chosen = lambda rows: [{"id": k, "version": by_id[k]["version"], "mode": "custom",
                                "editions": [r["key"] for r in rows if r["award"] == k]}
                               for k in dict.fromkeys(r["award"] for r in rows)]

        def add(jid, rows, *, sample=False, ended=True, listed=True, request=None):
            made = Collecting(jid, chosen(rows), sample, rows, ended, request)
            self.collections[jid] = made
            if listed:
                self.jobs.append(made.job())

        add("col-1", example(), listed=name == "collected")
        add("col-2", rows_for(by_id["mca_store"], ["all"]), listed=False)
        if name in ("collecting", "three"):
            self.jobs = [] if name == "collecting" else self.jobs[:2]
            add("col-3", example(), ended=False)
        if name == "sample":
            self.jobs = []
            add("col-4", rows_for(by_id["bookfest"], ["fall-2024"], True), sample=True,
                request=[{"id": "bookfest", "version": 0, "mode": "custom",
                          "editions": [key_of(x) for x in SEASONS]}])
        if name == "nothing":
            self.jobs = []
            add("col-5", rows_for(by_id["niea"], ["19th", "18th"]))
        if name == "hostile":
            add("col-6", rows_for(by_id["hostile"], [by_id["hostile"]["editions"][0]["key"]]), listed=False)
            add("col-7", rows_for(by_id["hostile"], [by_id["hostile"]["editions"][0]["key"]], True), sample=True,
                listed=False)
            for row in self.collections["col-6"].rows:
                row.update(state="partial", error=f"{HOSTILE} {LONG}", unread=2)

    def all_jobs(self) -> list[dict]:
        return [self.collections[j["id"]].job() if j["id"] in self.collections else j for j in self.jobs]

    def review_of(self, rid: str, ids: list[str]) -> dict:
        key = {"configured": self.key["configured"], "state": self.key["state"]}
        found = []
        for a in self.awards:
            if a["id"] in ids:
                found.append({"id": a["id"], "name": a["name"], "editions": [
                    {"key": e["key"], "label": e["label"], "state": e["attempt"]["state"],
                     "failed_pages": e["attempt"]["failed_pages"], "sites": e["attempt"]["sites"]}
                    for e in a["editions"] if e["attempt"] and e["attempt"]["state"] in ("complete", "partial")]})
        name = " + ".join(f"{a['name']}: {', '.join(e['label'] for e in a['editions'])}" for a in found)[:120]
        return review(rid, name, key, counts={"new": 168, "reuse": 2, "outdated": 0, "retry": 0}, outdated=[],
                      charge_unknown=[], unusable=[], unusable_count=0, blocked=0, source={"awards": found})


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
                for item in s.jobs:
                    if item["id"] in s.collections:
                        s.collections[item["id"]].advance()
                return self.reply(200, {"jobs": s.all_jobs()})
            case "POST", ["jobs", jid, "stop"] if jid in s.collections:
                made = s.collections[jid]
                if made.state == "running":
                    made.state = "stopping"
                return self.reply(200, made.job())
            case "GET", ["awards"]:
                problems = [] if s.name == "empty" else [
                    {"id": "old_prize", "message": "It was made by a newer version of the app."}]
                return self.reply(200, {"awards": s.awards, "problems": problems})
            case "GET", ["awards", aid, "collections"]:
                made = [c for c in s.collections.values() if any(r["award"] == aid for r in c.rows)]
                return self.reply(200, {"collections": [{
                    "job": c.id, "date": NOW, "sample": c.sample,
                    "websites": sum(r["sites_final"] for r in c.rows if r["award"] == aid), "editions": []}
                    for c in made]})
            case "POST", ["awards", aid, "start-pages"]:
                found = next(a for a in s.awards if a["id"] == aid)
                if s.page_changed:
                    s.page_changed = False
                    found["version"] += 1
                    return self.refuse(409, "Somebody has changed this award since you looked at it.", award=found)
                lines = [x.strip() for x in sent.get("text", "").splitlines() if x.strip()]
                for n, line in enumerate(lines, 1):
                    if not line.startswith("http"):
                        return self.refuse(422, f"Line {n}: not a web address that starts with http:// or https://.")
                found["editions"] += [edition(x.split("//")[1]) for x in lines]
                found.update(needs_start_pages=False, origin="copy", version=found["version"] + 1)
                return self.reply(200, found)
            case "POST", ["awards", "collect"]:
                if s.collect_changed:
                    s.collect_changed = False
                    found = next(a for a in s.awards if a["id"] == sent["awards"][0]["id"])
                    found["version"] += 1
                    return self.refuse(409, "Somebody has changed this award since you looked at it.", award=found)
                key = self.headers.get("Idempotency-Key")
                if key not in s.keys:
                    by_id = {a["id"]: a for a in s.awards}
                    rows = [r for c in sent["awards"]
                            for r in rows_for(by_id[c["id"]], c["editions"][:1] if sent["sample"] else c["editions"],
                                              sent["sample"])]
                    s.starts += 1
                    jid = f"col-new-{s.starts}"
                    made = Collecting(jid, sent["awards"], sent["sample"], rows)
                    made.created = f"2026-12-25T12:00:{s.starts:02d}+00:00"
                    s.collections[jid] = made
                    s.jobs.append(made.job())
                    s.keys[key] = jid
                return self.reply(201, s.collections[s.keys[key]].job())
            case "POST", ["awards", "review"]:
                if "job" in sent:
                    made = s.collections[sent["job"]]
                    ids = [sent["award"]] if sent.get("award") else [r["award"] for r in made.rows]
                else:
                    ids = [a["id"] for a in sent["awards"]]
                rid = f"rev-{len(s.reviews) + 2}"
                s.reviews[rid] = s.review_of(rid, ids)
                return self.reply(201, s.reviews[rid])
            case "GET", ["collections", jid]:
                if jid not in s.collections:
                    return self.refuse(404, "no such collection")
                return self.reply(200, s.collections[jid].outcome())
            case "GET", ["reviews", rid, "websites.csv"] if rid in s.reviews:
                return self.reply(200, b"author_website_url,source_url\r\n", "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="websites.csv"'})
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
