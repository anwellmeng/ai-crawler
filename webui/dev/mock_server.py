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

Adding an award: adding (one of each: reading, five questions, the structure question, a sample, a
listing sample, a failed check, a refused site, nothing found, stopped), stale (the first answer and the
first check are answered with 409); hostile has one too. Adding your own goes reading, question,
reading, sample. A check in which you choose "None of these" finds no rule; any other one succeeds.
A name containing "refused" is turned away by its site.

Sharing: sharing (histories with names, and two removed awards); hostile has them too. While a state
runs, /__mock/do/remove/ID and /__mock/do/change/ID act as somebody else would. An imported file is
judged by its name: "new", "back" (was removed), "same", "builtin" (differs from a built-in), "differs"
(the shared one does), "input" (the same, winners pages), "copy"; with "stale" the first save gets 409,
with "lost" it is saved and the reply is 503; "bad" and anything else is refused. Restoring or removing
in Harbor Book Prize after /__mock/do/lose answers 503 once, having done it.

The do-not-email list (Settings): empty has nobody on it, results has 230 addresses more (for "Show more"),
hostile a stranger's entry. Block gmail.com or co.uk, or type rubbish, for a 422; removing
jane@sub.blocked.example leaves it covered by @sub.blocked.example. An imported file is really read; with
"stale" in its name the first add gets 409, with "lost" it is added and the reply is 503.

Exports (results): every new preview's first Save CSV is answered 202 (checking a mail domain); with
"changed" the first one then gets 409 with new numbers. One earlier export downloads, one answers 410 when
asked, one is already gone. /__mock/do/going and /__mock/do/ended start and end the search.
"""

from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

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
    if status == "ok" and i % 27 == 0:
        addresses.append({"address": f"author{i}@freemail.example", "type": "author", "state": "eligible", "page": url + "/about"})
    refused = i % 17 == 3
    failed = i % 11 == 4
    return {
        "refused": refused, "failed": False, "retryable": refused or failed, "refreshing": i == 6,
        "refresh_error": "2026-12-20: the homepage did not load" if i == 12 else None,
        "url": url, "status": status,
        "note": f"{url} refused our server." if refused else "A contact page could not be read." if status == "check by hand" else "",
        "checked_on": "age unknown" if i % 13 == 5 else f"2026-12-{1 + i % 25:02d}", "addresses": addresses,
        "contact_links": [url + "/contact"] if status == "form only" else [],
        "sources": [{"source_url": f"https://awards.example.org/winners/{i}", "source_award": "awards.example.org"}],
    }


HOSTILE_SITE = {
    "refused": True, "failed": False, "retryable": True, "refreshing": False, "refresh_error": HOSTILE,
    "url": f"https://{LONG}/{HOSTILE}", "status": HOSTILE, "note": f"{HOSTILE} <script>alert(2)</script>", "checked_on": "2026-12-25",
    "addresses": [{"address": f"{HOSTILE}@{LONG}", "type": HOSTILE, "state": "eligible", "page": "javascript:alert(3)"}],
    "contact_links": ["javascript:alert(4)", f"https://x.example.com/{HOSTILE}"],
    "sources": [{"source_url": "javascript:alert(5)", "source_award": HOSTILE}],
}


# ── Adding an award ──

def link(url: str, text: str = "", context: str = "", label: str = "") -> dict:
    return {"url": url, "text": text, "label": label, "context": context}


BOOKS = ["The Salt Orchard", "Nine Winters", "A Field Guide to Leaving", "Harbor Lights", "The Glass Year"]


def book_page(i: int, title: str) -> dict:
    author = f"https://author-{i + 1}.example.com"
    return {"page": f"https://harbor.example/books/{i + 1}", "title": title,
            "links": [link(author, "Visit " + title.split()[-1], "About the author: more at the link"),
                      link(f"https://press-{i + 1}.example.org/catalogue", "Order a copy", "Published by a small press")]}


def extract_question(qid: str = "q-extract") -> dict:
    return {"id": qid, "kind": "extract", "text": "Choose the author\u2019s own website on each page.",
            "pages": [book_page(i, t) for i, t in enumerate(BOOKS)]}


STRUCTURE = {"id": "q-structure", "kind": "structure", "text": "Which link on this page leads to the list of winners?",
             "page": "https://lantern.example/awards", "title": "Lantern Awards",
             "links": [{"url": "https://lantern.example/about", "text": "About us", "in_chrome_region": True},
                       {"url": "https://lantern.example/2025-winners", "text": "2025 winners", "in_chrome_region": False},
                       {"url": "https://lantern.example/enter", "text": "", "in_chrome_region": False}]}


def sample(rows: list, pages: list, **change) -> dict:
    base = {
        "ready": True, "per_page": "one", "rule": "links whose words are \u201cVisit\u2026\u201d", "confidence": "medium",
        "sample": {"rows": rows, "total": len(rows), "pages_fetched": len(pages) + 1, "failed": 0, "no_match": 1,
                   "ambiguous": 1, "publishers": [{"link": "https://press-1.example.org", "page": pages[0]["page"],
                                                   "reason": "the address holds no part of the author\u2019s name"}] if pages else []},
        "pages": pages,
        "findings": [{"step": "How the pages are laid out", "choice": "a list of books", "evidence": "5 links in one block",
                      "confidence": "high"}],
        "unsettled": [], "changes": [], "conflicts": [], "unchecked": [], "warnings": [], "reason": "", "labels_used": 0,
    }
    return {**base, **change}


def one_result(**change) -> dict:
    pages = [{**book_page(i, t), "current": f"https://author-{i + 1}.example.com" if i < 3 else None}
             for i, t in enumerate(BOOKS)]
    rows = [{"page": x["page"], "website": x["current"]} for x in pages if x["current"]]
    return sample(rows, pages, **change)


def many_result() -> dict:
    page = {"page": "https://quill.example/winners", "title": "Quill Prize winners", "current": None,
            "links": [link(f"https://writer-{i}.example.com", f"Writer {i}") for i in range(4)]
                     + [link("https://printer.example.org", "Our printer")]}
    rows = [{"page": page["page"], "website": x["url"]} for x in page["links"]]
    return sample(rows, [page], per_page="many", rule="every link in the winners table", confidence="low",
                  warnings=["One winners page was empty."])


NOTHING = sample([], [], ready=False, per_page=None, rule="", confidence="",
                 unsettled=[{"step": "extract", "message": "It could not tell which link on these pages is the author's own website.",
                             "detail": ""}])
REFUSED_SITE = ("The award's site refused our server. The desktop app may be able to add it from your own computer; "
                "then share its award file.")


class Adding:
    """One award being added. Its job ends one question of the job list after it starts to read."""

    def __init__(self, did: str, name: str, url: str, state: str, **change) -> None:
        self.id, self.name, self.url, self.state = did, name, url, state
        self.revision, self.error, self.question, self.result, self.check = 1, None, None, None, None
        self.jobs, self.asked, self.pages, self.next, self.listed = 0, 0, 12, None, True
        self.__dict__.update(change)
        self.outcome = {"question": "question", "result": "result"}.get(state)
        if state == "result" and self.result and not self.result["ready"] and not self.result["pages"]:
            self.outcome = "nothing"
        self.job_state = {"working": "running", "failed": "failed", "stopped": "stopped"}.get(state, "done")

    def read(self, **then) -> None:
        self.state, self.job_state, self.outcome, self.next, self.asked = "working", "running", None, then, 0
        self.jobs += 1
        self.error = None

    def advance(self) -> None:
        if self.state != "working":
            return
        self.asked += 1
        if self.job_state == "stopping":
            self.state = "result" if self.result else "stopped"
            self.job_state = "stopped"
        elif self.next is not None and self.asked >= 3:
            then = self.next
            self.__dict__.update(then)
            self.revision += 1
            self.job_state = "failed" if self.state == "failed" else "done"
            self.outcome = {"question": "question", "result": "result"}.get(self.state)
        else:
            self.pages += 1

    def job(self) -> dict:
        ended = self.job_state in ("done", "failed", "stopped")
        return {"id": f"{self.id}-job-{self.jobs}", "kind": "discover", "discovery_id": self.id, "run_id": None,
                "state": self.job_state, "phase": "discover", "position": None, "stopping": self.job_state == "stopping",
                "starting": self.job_state == "running" and self.asked < 1, "step": None, "error": self.error,
                "created_at": f"2026-12-25T09:4{self.jobs % 10}:00+00:00", "started_at": NOW,
                "ended_at": NOW if ended else None, "cost": 0, "charge_unknown": 0, "title": self.name,
                "pages": self.pages, "outcome": self.outcome}

    def view(self) -> dict:
        return {"id": self.id, "name": self.name, "url": self.url, "state": self.state, "revision": self.revision,
                "error": self.error, "job": self.job(), "created_at": NOW, "updated_at": NOW,
                "question": self.question if self.state == "question" else None,
                "result": self.result, "check": self.check}


def additions(name: str) -> dict:
    if name == "hostile":
        bad = f"{HOSTILE} {LONG}"
        evil = f"javascript:alert(1)//{LONG}"
        page = {"page": evil, "title": bad, "current": evil, "links": [link(evil, bad, bad, bad)]}
        result = sample([{"page": evil, "website": evil}], [page], rule=bad, reason=bad, warnings=[bad],
                        unchecked=[evil], conflicts=[{"page": evil, "problem": bad}],
                        unsettled=[{"step": "x", "message": bad, "detail": bad}],
                        findings=[{"step": bad, "choice": bad, "evidence": bad, "confidence": bad}],
                        changes=[{"page": evil, "status": "changed", "old": bad, "new": evil}])
        question = {"id": "q-bad", "kind": "extract", "text": bad, "pages": [{"page": evil, "title": bad, "links": page["links"]}]}
        return {x.id: x for x in [Adding("d-hostile", bad, evil, "result", result=result),
                                  Adding("d-badq", bad, evil, "question", question=question),
                                  Adding("d-badf", bad, evil, "failed", error=bad)]}
    if name not in ("adding", "stale"):
        return {}
    made = [
        Adding("d-question", "Harbor Book Prize", "https://harbor.example/winners", "question", question=extract_question()),
        Adding("d-working", "Lantern Awards", "https://lantern.example/awards", "working"),
        Adding("d-structure", "Lantern Shorts", "https://lantern.example/shorts", "question", question=STRUCTURE),
        Adding("d-result", "Juniper Medal", "https://juniper.example/winners", "result", result=one_result()),
        Adding("d-many", "Quill Prize", "https://quill.example/winners", "result", result=many_result()),
        Adding("d-checkfail", "Cedar Honors", "https://cedar.example/list", "result", result=one_result(),
               check={"reason": "No rule picks exactly the links you chose. Undo some of your corrections and check again, or discard.",
                      "conflicts": [{"page": "https://harbor.example/books/2", "problem": "Your choice on this page doesn't fit your other choices."}],
                      "unchecked": ["https://harbor.example/books/5"], "warnings": [], "labels_used": 3}),
        Adding("d-refused", "Walled Garden Prize", "https://walled.example/winners", "failed", error=REFUSED_SITE, pages=0),
        Adding("d-nothing", "Plain Page Prize", "https://plain.example/winners", "result", result=NOTHING),
        Adding("d-stopped", "Stopped Prize", "https://stopped.example/winners", "stopped"),
    ]
    for x in made:  # the strip shows one of each kind of job
        x.listed = x.id in ("d-question", "d-working", "d-result", "d-nothing")
    return {x.id: x for x in made}


# ── The do-not-email list ──

SHARED_MAIL = ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "co.uk")
ENTRY = re.compile(r"[\w.%+'\-]*@(?:[\w\-]+\.)+[\w\-]+")


def block(entry: str, who: dict) -> dict:
    return {"entry": entry, "domain": entry.startswith("@"), **who}


def made_blocks(name: str) -> list[dict]:
    if name == "empty":
        return []
    made = [block("@blocked.example", by("Ann")), block("jane@sub.blocked.example", by(None, True)),
            block("@sub.blocked.example", by("Ben")), block(f"press@{LONG}", by(None))]
    if name == "hostile":
        made.append(block(f"a@{HOSTILE}", by(HOSTILE)))
    return made + [block(f"reader{i:03d}@author-{i:03d}.example", by("Ann", at=f"2026-12-{1 + i % 24:02d}T09:00:00+00:00"))
                   for i in range(230 if name == "results" else 9)]


def mask(entry: str) -> str:
    at = entry.rfind("@")
    return f"{entry[0]}•••{entry[at:]}" if at > 0 else entry


def is_covered(entry: str, entries: set[str]) -> bool:
    labels = entry.rsplit("@", 1)[1].split(".")
    above = {f"@{'.'.join(labels[i:])}" for i in range(len(labels) - 1)} - {entry}
    return bool(above & entries)


# ── Sharing ──

def by(name: str | None, you: bool = False, at: str = NOW) -> dict:
    return {"by": name, "you": you, "at": at}


def version(n: int, change: str, who: dict, snapshot: dict | None, usable: bool = True) -> dict:
    return {"version": n, "change": change, "snapshot": snapshot, "usable": usable and snapshot is not None, **who}


def removed_entry(found: dict, number: int, restore: int, who: dict) -> dict:
    return {"id": found["id"], "name": found["name"], "site": found["site"], "version": number, "restore": restore, **who}


def differences(**change) -> dict:
    return {"only_in_file": [], "only_here": [], "in_both": ["Winners"], "recipe_same": True, "name_same": True,
            "start_pages_kept": False, **change}


def preview_of(file_name: str) -> dict | None:
    """What an import of a file with this name would do."""
    seasons = [f"{season} {year}" for year in range(2026, 2020, -1) for season in ("Spring", "Fall")]
    base = {"award": {"id": "lantern", "name": "Lantern Prize", "site": "https://lantern.example", "editions": 12,
                      "first_labels": seasons[:10], "input": False},
            "case": "new", "choices": ["save"], "stamp": "st1", "version": 0, "removed": None, "last_change": None,
            "comparison": None, "copy": None}
    harbor = {"id": "harbor", "name": "Harbor Book Prize", "site": "https://harbor.example", "editions": 1,
              "first_labels": ["Winners"], "input": False}
    if "back" in file_name:
        return {**base, "version": 3, "removed": by("Ann")}
    if "new" in file_name:
        return base
    if "same" in file_name:
        return {**base, "award": harbor, "case": "same_local", "choices": [], "version": 1}
    if "builtin" in file_name:
        return {**base, "case": "differs_builtin",
                "award": {**harbor, "id": "bookfest", "name": "BookFest, our way", "editions": 14, "first_labels": seasons[:10]},
                "comparison": differences(only_in_file=seasons, only_here=["Spring 2020"], recipe_same=False, name_same=False)}
    if "input" in file_name:
        return {**base, "case": "differs_local", "choices": ["replace", "keep_both"], "last_change": by(None),
                "award": {**harbor, "id": "ibpa", "name": "IBPA Book Awards", "editions": 0, "first_labels": [], "input": True},
                "comparison": differences(only_in_file=["ibpabookaward.org/2025"], start_pages_kept=True)}
    if "copy" in file_name:
        return {**base, "award": harbor, "case": "differs_local", "choices": ["replace"], "version": 1,
                "last_change": by("Ben"), "copy": {"id": "harbor_2", "name": "Harbor Book Prize (imported)"},
                "comparison": differences(name_same=False)}
    if "differs" in file_name:
        return {**base, "award": {**harbor, "editions": 2, "first_labels": ["Winners", "Finalists"]},
                "case": "differs_local", "choices": ["replace", "keep_both"], "version": 1, "last_change": by("Ann"),
                "comparison": differences(only_in_file=["Finalists"], recipe_same=False)}
    return None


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
        self.adding = additions(name)
        self.answer_changed = self.check_changed = name == "stale"
        self.history: dict[str, list[dict]] = {}
        self.removed: list[dict] = []
        self.lose = self.import_stale = False
        self.stale_done: set[str] = set()
        self.excluded: set[str] = set()
        # Lower-case address to when it was in a file.
        self.exported: dict[str, dict] = {"agent0@agency.example.org": {"date": None},
                                          "author0@freemail.example": {"date": "2026-11-02"}}
        self.previews: dict[str, dict] = {}
        self.previews_made = 0
        self.changed_export = name == "changed"
        self.exports = [{"id": f"export-{kind}", "file_name": f"mailing-list-{kind}.csv", "written": n,
                         "created_at": f"2026-12-{d}T09:00:00+00:00", "available": kind != "old"}
                        for kind, n, d in (("first", 12, 24), ("blocked", 7, 23), ("old", 30, 10))] if name == "results" else []
        self.passes: dict[str, dict] = {}
        self.blocks = made_blocks(name)
        self.block_history = [{"change": "added", "entries": [b["entry"] for b in self.blocks], **by("Ann")}] if self.blocks else []
        by_name = {a["id"]: a for a in self.awards}
        if name in ("sharing", "hostile"):
            harbor, copy = by_name["harbor"], by_name["mca_store"]
            older = {**harbor, "name": "Harbor Prize (first try)"}
            who = HOSTILE + LONG if name == "hostile" else "Ann"
            self.history["harbor"] = [version(1, "added", by(who), older)]
            harbor["version"] = 2
            self.history["harbor"].insert(0, version(2, "start pages", by(None, True), dict(harbor)))
            self.history["mca_store"] = [version(2, "restored", by("Ben"), dict(copy)),
                                         version(1, "restored", by(None), None)]
            gone = award("cedar", HOSTILE + LONG if name == "hostile" else "Cedar Honors",
                         "javascript:alert(1)" if name == "hostile" else "https://cedar.example",
                         [edition("Winners")], origin="added", version=2)
            other = award("juniper", "Juniper Medal", "https://juniper.example", [edition("Winners")],
                          origin="added", version=4)
            self.history["cedar"] = [version(2, "removed", by(who), None), version(1, "added", by(who), gone)]
            self.history["juniper"] = [version(4, "removed", by(None, True), None), version(3, "imported", by("Ben"), other)]
            self.removed = [removed_entry(gone, 2, 1, by(who)), removed_entry(other, 4, 3, by(None, True))]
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

    def save(self, found: dict, change: str, who: dict) -> None:
        """A new version of an award, which is now the one in the library."""
        history = self.history.setdefault(found["id"], [])
        found["version"] = (history[0]["version"] if history else found["version"]) + 1
        history.insert(0, version(found["version"], change, who, json.loads(json.dumps(found))))
        self.awards = [a for a in self.awards if a["id"] != found["id"]] + [found]
        self.removed = [r for r in self.removed if r["id"] != found["id"]]

    def remove(self, aid: str, who: dict) -> dict:
        found = next(a for a in self.awards if a["id"] == aid)
        history = self.history.setdefault(aid, [version(found["version"], "added", who, dict(found))])
        number = history[0]["version"] + 1
        history.insert(0, version(number, "removed", who, None))
        self.awards.remove(found)
        entry = removed_entry(found, number, number - 1, who)
        self.removed.insert(0, entry)
        return entry

    def block_list(self, show: bool) -> dict:
        seen = (lambda e: e) if show else mask
        entries = sorted(sorted(self.blocks, key=lambda b: b["entry"]), key=lambda b: b["at"], reverse=True)
        return {"addresses": sum(not b["domain"] for b in entries), "domains": sum(b["domain"] for b in entries),
                "shown": show, "entries": [{**b, "entry": seen(b["entry"])} for b in entries],
                "history": [{**h, "count": len(h["entries"]), "entries": [seen(e) for e in h["entries"][:20]]}
                            for h in self.block_history[:50]]}

    def change_blocks(self, change: str, entries: list[str]) -> None:
        if not entries:
            return
        if change == "added":
            self.blocks += [block(e, by(None, True)) for e in entries]
        else:
            self.blocks = [b for b in self.blocks if b["entry"] not in entries]
        self.block_history.insert(0, {"change": change, "entries": entries, **by(None, True)})

    def sites(self) -> list[dict]:
        sites = [HOSTILE_SITE] if self.name == "hostile" else []
        return sites + [website(i) for i in range(self.websites)]

    def recipients(self, sites: list[dict]) -> list[dict]:
        entries = {b["entry"] for b in self.blocks}
        before = self.exported
        found: dict[str, dict] = {}
        for site in sites:
            for a in site["addresses"]:
                address = a["address"]
                if a["state"] != "eligible" or is_covered(address, entries) or address in entries:
                    continue
                kept = found.setdefault(address, {
                    "address": address, "type": "rep" if a["type"] == "rep" else "author",
                    "publisher_possible": a["type"] == "rep", "sites": [], "excluded": address.lower() in self.excluded,
                    "selected_by_default": address.lower() not in self.excluded and address.lower() not in before,
                    "free_mail": address.endswith("@freemail.example"), "previously_exported": before.get(address.lower())})
                kept["sites"].append(site["url"])
        return list(found.values())

    def preview_export(self, selection: list[str]) -> dict:
        wanted = {a.lower() for a in selection}
        people = self.recipients(self.sites())
        chosen = [r for r in people if r["address"].lower() in wanted and not r["excluded"]]
        keys = [r["address"].lower() for r in chosen]
        left = {"excluded": 0, "exported_before": 0, "unticked": 0}
        for r in people:
            if r["address"].lower() not in keys:
                left["excluded" if r["excluded"] else "exported_before" if r["previously_exported"] else "unticked"] += 1
        self.previews_made += 1
        preview = {"id": f"preview-{self.previews_made}", "file_name": "mailing-list-Last autumn.csv", "total": len(chosen),
                   "authors": sum(r["type"] == "author" for r in chosen), "reps": sum(r["type"] == "rep" for r in chosen),
                   "publisher_possible": sum(r["publisher_possible"] for r in chosen),
                   "again": sum(bool(r["previously_exported"]) for r in chosen), "not_included": left,
                   "blocked": {"listed": 3, "dead": 0, "unverified": 2, "repeat": 0}}
        self.previews[preview["id"]] = {"view": preview, "selection": selection, "addresses": keys}
        return preview

    def confirm_export(self, pid: str) -> tuple[int, dict]:
        item = self.previews.get(pid)
        if not item:
            return 404, {"detail": "not found"}
        if "export" in item:
            return 200, item["export"]
        if not item.get("checked"):
            item["checked"] = True
            return 202, {"checking": 1}
        if self.changed_export:
            self.changed_export = False
            newer = self.preview_export(item["selection"])
            newer.update(total=max(0, newer["total"] - 1), authors=max(0, newer["authors"] - 1))
            self.previews[newer["id"]]["checked"] = True
            return 409, {"detail": "Something changed since the preview. Check the new numbers.", "preview": newer}
        view = {"id": f"export-{pid}", "file_name": item["view"]["file_name"], "written": item["view"]["total"],
                "created_at": NOW, "available": True}
        item["export"] = view
        self.exports.insert(0, view)
        for address in item["addresses"]:
            self.exported[address] = {"date": "2026-12-25"}
        return 201, view

    def queued(self, action: str, urls: list[str] | None) -> list[dict]:
        return [w for w in self.sites() if (urls is None or w["url"] in urls)
                and (w["retryable"] if action == "retry" else w["checked_on"] and not w["refreshing"])]

    def all_jobs(self) -> list[dict]:
        found = [self.collections[j["id"]].job() if j["id"] in self.collections else j for j in self.jobs]
        # As the service does: only the unfinished ones, but the mock keeps the latest of each for the strip.
        return found + [a.job() for a in self.adding.values() if a.listed or a.state == "working"]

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
        if path.startswith("/__mock/do/"):
            what, _, aid = path[len("/__mock/do/"):].partition("/")
            if what == "remove":
                STATE.remove(aid, by("Ann"))
            elif what == "change":
                STATE.save(dict(next(a for a in STATE.awards if a["id"] == aid)), "edited", by("Ann"))
            elif what in ("going", "ended"):
                STATE.runs[0].update(state="running" if what == "going" else "finished")
                STATE.jobs = [job(1, run_id=STATE.runs[0]["id"])] if what == "going" else []
                STATE.runs[0]["job"] = STATE.jobs[0] if STATE.jobs else None
            elif what == "lose":
                STATE.lose = True
            return self.reply(204)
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

    def discovery(self, method: str, item: Adding, rest: list[str], sent: dict) -> None:
        s = STATE
        match method, rest:
            case "GET", []:
                return self.reply(200, item.view())
            case "DELETE", []:
                del s.adding[item.id]
                return self.reply(204)
            case "POST", ["answer"]:
                if s.answer_changed:
                    s.answer_changed = False
                    item.question, item.revision = extract_question("q-newer"), item.revision + 1
                    return self.refuse(409, "That question is no longer open.", discovery=item.view())
                question = item.question
                if item.state != "question" or sent.get("question_id") != question["id"]:
                    return self.refuse(409, "That question is no longer open.", discovery=item.view())
                missing = (sum(p["page"] not in (sent.get("picks") or {}) for p in question["pages"])
                           if question["kind"] == "extract" else int(sent.get("index") is None))
                if missing:
                    return self.refuse(422, f"{missing} questions still need an answer.")
                item.read(state="result", result=one_result())
                return self.reply(200, item.view())
            case "POST", ["check"]:
                if s.check_changed:
                    s.check_changed = False
                    item.revision += 1
                    return self.refuse(409, "The sample has changed since.", discovery=item.view())
                if sent.get("revision") != item.revision:
                    return self.refuse(409, "The sample has changed since.", discovery=item.view())
                labels, result = sent["labels"], json.loads(json.dumps(item.result))
                if any(v is None for v in labels.values()):
                    item.read(state="result", check={
                        "reason": "No rule picks exactly the links you chose.", "labels_used": len(labels), "warnings": [],
                        "conflicts": [{"page": p, "problem": "Your choice here doesn't fit your other choices."}
                                      for p, v in labels.items() if v is None], "unchecked": []})
                    return self.reply(200, item.view())
                changes = []
                for page in result["pages"]:
                    value = labels.get(page["page"])
                    if value is None:
                        continue
                    rows = result["sample"]["rows"]
                    if isinstance(value, dict):
                        for url, ok in value.items():
                            if not ok:
                                rows[:] = [r for r in rows if r["website"] != url]
                                page["links"] = [x for x in page["links"] if x["url"] != url]
                                changes.append({"page": page["page"], "status": "removed", "old": url, "new": None})
                        continue
                    changes.append({"page": page["page"], "status": "changed" if page["current"] else "new",
                                    "old": page["current"], "new": value})
                    rows[:] = [r for r in rows if r["page"] != page["page"]] + [{"page": page["page"], "website": value}]
                    page["current"] = value
                result.update(changes=changes, ready=True)
                result["sample"]["total"] = len(result["sample"]["rows"])
                item.read(state="result", result=result, check=None)
                return self.reply(200, item.view())
            case "POST", ["again"]:
                item.read(state="question", question=extract_question())
                return self.reply(200, item.view())
            case "POST", ["save"]:
                if sent.get("revision") != item.revision or not (item.result and item.result["ready"]):
                    return self.refuse(409, "The sample has changed since.", discovery=item.view())
                new = award(f"new_{len(s.awards)}", item.name, item.url, [edition("Winners")], origin="added", version=1)
                s.awards.append(new)
                del s.adding[item.id]
                return self.reply(200, {"award": new})
        self.refuse(404, "not found")

    def add_blocks(self, text: str) -> None:
        s = STATE
        pieces = [p for p in re.split(r"[\s,]+", text) if p]
        bad = [p[:100] for p in pieces if p.startswith((".", "'")) or not ENTRY.fullmatch(p)]
        if not pieces or bad:
            return self.refuse(422, "Nothing was added. Not an email address or @domain.com: " + ", ".join(bad[:5])
                               if bad else "Type an email address or @domain.com first.")
        wanted = sorted({p.lower() for p in pieces})
        for domain in (w[1:] for w in wanted if w.startswith("@")):
            if domain in SHARED_MAIL:
                return self.refuse(422, f"{domain} is shared by many people. Block single addresses instead.")
        added = [w for w in wanted if w not in {b["entry"] for b in s.blocks}]
        s.change_blocks("added", added)
        self.reply(200, {"added": added, "already": len(wanted) - len(added), "list": s.block_list(True)})

    def import_blocks(self) -> None:
        """Takes every address and @domain in the file. A name with "stale": the first add gets 409; "lost": added, then 503."""
        s = STATE
        name = unquote(self.headers.get("X-File-Name", ""))
        query = dict(parse_qsl(urlsplit(self.path).query))
        found = sorted({m.lower() for m in ENTRY.findall(self.body.decode("utf-8", "replace"))})
        if not found:
            return self.refuse(422, f"{name} has no email address or @domain.com entry in it.")
        have = {b["entry"] for b in s.blocks}
        shared = [e[1:] for e in found if e.startswith("@") and e[1:] in SHARED_MAIL]
        new = [e for e in found if e not in have and not (e.startswith("@") and e[1:] in SHARED_MAIL)]
        stamp = f"s{hash(tuple(new))}"
        preview = {"file_name": name, "addresses": sum(not e.startswith("@") for e in new),
                   "domains": sum(e.startswith("@") for e in new), "already": sum(e in have for e in found),
                   "shared": shared[:10], "examples": new[:5], "stamp": stamp}
        if "stamp" not in query:
            return self.reply(200, preview)
        if "stale" in name and name not in s.stale_done:
            s.stale_done.add(name)
            s.change_blocks("added", new[:1])
            new = new[1:]
            preview.update(addresses=sum(not e.startswith("@") for e in new), domains=sum(e.startswith("@") for e in new),
                           already=preview["already"] + 1, examples=new[:5], stamp=f"s{hash(tuple(new))}")
            return self.refuse(409, "The list has changed since you looked. Nothing was added. Check the file again.",
                               preview=preview)
        if query["stamp"] != stamp:
            return self.refuse(409, "The list has changed since you looked. Nothing was added. Check the file again.",
                               preview=preview)
        s.change_blocks("added", new)
        if "lost" in name:
            return self.refuse(503, "try again")
        self.reply(200, {"added": len(new), "list": s.block_list(True)})

    def imported(self) -> None:
        s = STATE
        name = unquote(self.headers.get("X-File-Name", ""))
        query = dict(parse_qsl(urlsplit(self.path).query))
        preview = preview_of(name)
        if preview is None:
            return self.refuse(422, f"{HOSTILE if 'bad' in name else name} is not an award file.")
        aid = preview["award"]["id"]
        if "stale" in name and name in s.stale_done:
            preview.update(stamp="st2", last_change=by("Ben"))
        if aid == "lantern" and any(a["id"] == aid for a in s.awards):
            preview.update(case="same_local", choices=[], removed=None)
        if "choice" not in query:
            return self.reply(200, preview)
        if "stale" in name and name not in s.stale_done:
            s.stale_done.add(name)
            preview.update(stamp="st2", last_change=by("Ben"))
            return self.refuse(409, "The library has changed since you looked. Nothing was saved. Check the file again.",
                               preview=preview)
        if query["choice"] not in preview["choices"] or query.get("stamp") != preview["stamp"]:
            return self.refuse(422, "That choice isn't offered.")
        new_id = f"{aid}_2" if query["choice"] == "keep_both" else aid
        title = preview["award"]["name"] + (" (imported)" if query["choice"] == "keep_both" else "")
        known = next((a for a in s.awards if a["id"] == aid), None)
        made = award(new_id, title, preview["award"]["site"], [edition(x) for x in preview["award"]["first_labels"]],
                     origin="copy" if known and known["origin"] != "added" else "added", version=preview["version"])
        s.save(made, "imported", by(None, True))
        if "lost" in name:
            return self.refuse(503, "try again")
        self.reply(201, {"award": made})

    def file(self, path: Path) -> None:
        if not path.resolve().is_relative_to(APP) or not path.is_file():
            return self.refuse(404, "not found")
        kinds = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
        self.reply(200, path.read_bytes(), kinds.get(path.suffix, "application/octet-stream"))

    def api(self, method: str, parts: list[str], sent: dict) -> None:
        s = STATE
        match method, parts:
            case "GET", ["blocks"]:
                return self.reply(200, s.block_list("show=1" in self.path))
            case "POST", ["blocks"]:
                return self.add_blocks(sent.get("text", ""))
            case "POST", ["blocks", "import"]:
                return self.import_blocks()
            case "POST", ["blocks", "remove"]:
                removed = [b["entry"] for b in s.blocks if b["entry"] in sent["entries"]]
                s.change_blocks("removed", removed)
                left = {b["entry"] for b in s.blocks}
                return self.reply(200, {"removed": removed, "covered": [e for e in removed if is_covered(e, left)],
                                        "list": s.block_list(True)})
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
                sites = s.sites()
                recipients = s.recipients(sites)
                going = found["state"] == "running"
                actions = {kind: 0 if going else len(s.queued(kind, None)) for kind in ("retry", "refresh")}
                return self.reply(200, {"run": found, "unchecked_domains": s.unchecked, "websites": sites,
                                        "recipients": recipients, "actions": actions,
                                        "counts": {"recipients": {"eligible": len(recipients)}}})
            case "POST", ["runs", rid, "exclusions"]:
                known = {r["address"].lower() for r in s.recipients(s.sites())}
                wanted = {a.lower() for a in sent["addresses"]} & known
                changed = wanted - s.excluded if sent["excluded"] else wanted & s.excluded
                s.excluded = s.excluded | changed if sent["excluded"] else s.excluded - changed
                return self.reply(200, {"changed": len(changed)})
            case "POST", ["runs", rid, "export-preview"]:
                return self.reply(200, s.preview_export(sent["selection"]))
            case "POST", ["exports"]:
                status, body = s.confirm_export(sent.get("preview", ""))
                return self.reply(status, body)
            case "GET", ["exports", fid, "file"]:
                found = next((e for e in s.exports if e["id"] == fid), None)
                if not found:
                    return self.refuse(404, "not found")
                if not found["available"] or fid == "export-blocked":
                    found["available"] = False
                    return self.refuse(410, "An address in this file is now on the do-not-email list, so the file was "
                                            "withdrawn. Preview the mailing list again.")
                return self.reply(200, b"email,type\r\njane@author-00000.example.com,author\r\n", "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="{found["file_name"]}"'})
            case "GET", ["runs", rid, "exports"]:
                return self.reply(200, {"exports": s.exports})
            case "GET", ["runs", rid, "report.csv"]:
                found = next((r for r in s.runs if r["id"] == rid), None)
                if found and found["state"] == "running":
                    return self.refuse(409, "This search is still going. Export when it ends.")
                rows = "".join(f"{w['url']},{w['status']}\r\n" for w in s.sites())
                return self.reply(200, f"url,status\r\n{rows}".encode(), "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="websites-Last autumn.csv"'})
            case "POST", ["runs", rid, "pass-preview"]:
                n = len(s.queued(sent["action"], sent["urls"]))
                few = s.name == "nokey"
                return self.reply(200, {"websites": n, "updated": 0, "estimate": {
                    "per_site": None if few else 0.008, "low_each": None if few else 0.005, "high_each": None if few else 0.012,
                    "low": None if few else 0.005 * n, "high": None if few else 0.012 * n}})
            case "POST", ["runs", rid, "retry" | "refresh"]:
                key = self.headers.get("Idempotency-Key")
                if not key:
                    return self.refuse(422, "an Idempotency-Key header is needed")
                if key not in s.passes:
                    if not s.key["configured"]:
                        return self.refuse(409, "Save your Claude key in Settings first.")
                    if not s.queued(parts[-1], sent["urls"]):
                        return self.refuse(409, f"There is nothing in this search to {parts[-1]}.")
                    found = next(r for r in s.runs if r["id"] == rid)
                    s.starts += 1
                    new = job(9, id=f"job-pass-{s.starts}", run_id=rid, starting=True,
                              created_at="2026-12-25T11:00:00+00:00", file_name=found["file_name"], name=found["name"])
                    s.jobs = [j for j in s.jobs if j["run_id"] != rid] + [new]
                    found.update(job=new, state="running", error=None)
                    s.passes[key] = new
                return self.reply(201, s.passes[key])
            case "GET", ["runs", rid, "refused.csv"]:
                rows = "".join(f"{w['url']},{w['sources'][0]['source_url']},{w['sources'][0]['source_award']}\r\n"
                               for w in s.sites() if w["refused"])
                return self.reply(200, f"author_website_url,source_url,source_award\r\n{rows}".encode(),
                                  "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="refused-Last autumn.csv"'})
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
                for item in s.adding.values():
                    item.advance()
                return self.reply(200, {"jobs": s.all_jobs()})
            case "POST", ["jobs", jid, "stop"] if "-job-" in jid:
                item = s.adding[jid.rsplit("-job-", 1)[0]]
                if item.job_state == "running":
                    item.job_state = "stopping"
                return self.reply(200, item.job())
            case "GET", ["discoveries"]:
                keys = ("id", "name", "url", "state", "updated_at", "job")
                return self.reply(200, {"discoveries": [{k: a.view()[k] for k in keys} for a in s.adding.values()]})
            case "POST", ["discoveries"]:
                key = self.headers.get("Idempotency-Key")
                if key not in s.keys:
                    if not sent.get("url", "").startswith("http"):
                        return self.refuse(422, "Give the web address of the winners, finalists or books page (http:// or https://).")
                    s.starts += 1
                    item = Adding(f"d-new-{s.starts}", sent["name"], sent["url"], "working", pages=0)
                    item.read(**({"state": "failed", "error": REFUSED_SITE} if "refused" in sent["name"].lower()
                                 else {"state": "question", "question": extract_question()}))
                    s.adding = {item.id: item, **s.adding}
                    s.keys[key] = item.id
                return self.reply(201, s.adding[s.keys[key]].view())
            case _, ["discoveries", did, *rest] if did in s.adding:
                return self.discovery(method, s.adding[did], rest, sent)
            case "POST", ["jobs", jid, "stop"] if jid in s.collections:
                made = s.collections[jid]
                if made.state == "running":
                    made.state = "stopping"
                return self.reply(200, made.job())
            case "GET", ["awards"]:
                problems = [] if s.name == "empty" else [
                    {"id": "old_prize", "message": "It was made by a newer version of the app."}]
                return self.reply(200, {"awards": s.awards, "problems": problems, "removed": s.removed})
            case "GET", ["awards", aid, "file"]:
                if not any(a["id"] == aid for a in s.awards):
                    return self.refuse(404, "not found")
                return self.reply(200, {"format": "author-crawler-award", "version": 1, "id": aid},
                                  headers={"Content-Disposition": f'attachment; filename="{aid}.award.json"'})
            case "GET", ["awards", aid, "versions"]:
                found = next((a for a in s.awards if a["id"] == aid), None)
                history = s.history.get(aid, [])
                if not found and not history:
                    return self.refuse(404, "not found")
                current = history[0]["version"] if history else 0
                return self.reply(200, {"id": aid, "version": current, "built_in": bool(found) and aid in
                                        ("bookfest", "pageturner", "niea", "ibpa", "mca_store"), "versions": [
                    {**{k: v[k] for k in ("version", "change", "by", "you", "at", "usable")},
                     "removed": v["snapshot"] is None, "current": v["version"] == current,
                     "name": v["snapshot"] and v["snapshot"]["name"],
                     "editions": v["snapshot"] and len(v["snapshot"]["editions"])} for v in history]})
            case "POST", ["awards", aid, "restore" | "remove"]:
                found = next((a for a in s.awards if a["id"] == aid), None)
                history = s.history.get(aid, [])
                current = history[0]["version"] if history else (found["version"] if found else 0)
                if sent.get("version") != current:
                    return self.refuse(409, "Somebody has changed this award since you looked at it.", award=found)
                lose, s.lose = s.lose, False
                if parts[-1] == "remove":
                    if found["origin"] != "added":
                        return self.refuse(422, "A built-in award can't be removed.")
                    entry = s.remove(aid, by(None, True))
                    return self.refuse(503, "try again") if lose else self.reply(200, {"removed": entry})
                if sent["to"] == 0:
                    s.save({**found, "origin": "built in"}, "restored", by(None, True))
                    s.history[aid][0].update(snapshot=None, usable=False)
                else:
                    old = next((v for v in history if v["version"] == sent["to"] and v["usable"]), None)
                    if not old:
                        return self.refuse(422, "That version can't be restored.")
                    s.save(json.loads(json.dumps(old["snapshot"])), "restored", by(None, True))
                restored = next(a for a in s.awards if a["id"] == aid)
                return self.refuse(503, "try again") if lose else self.reply(200, restored)
            case "POST", ["awards", "import"]:
                return self.imported()
            case "GET", ["awards", aid, "collections"]:
                made = [c for c in s.collections.values() if any(r["award"] == aid for r in c.rows)]
                return self.reply(200, {"collections": [{
                    "job": c.id, "date": NOW, "sample": c.sample,
                    "websites": sum(r["sites_final"] for r in c.rows if r["award"] == aid), "editions": []}
                    for c in made]})
            case "POST", ["awards", aid, "start-pages"]:
                found = next((a for a in s.awards if a["id"] == aid), None)
                if not found:
                    return self.refuse(409, "That award was removed.", award=None)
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
                if any(c["id"] not in {a["id"] for a in s.awards} for c in sent["awards"]):
                    return self.refuse(409, "That award was removed.", award=None)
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
                    if any(i not in {a["id"] for a in s.awards} for i in ids):
                        return self.refuse(409, "That award was removed.", award=None)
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
