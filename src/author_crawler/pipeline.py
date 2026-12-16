#!/usr/bin/env python3
"""
Author contact extraction pipeline.

Usage  (python3 -m author_crawler <command>)
-----
  ingest [-i FILE]       Load authors.csv (or FILE) into the database
  crawl                  Crawl pending author websites
  analyze                Analyze crawled markdown with LLM
  export [-a]            Write results to CSV (latest ingestion; -a for all)
  run [-i FILE] [-a]     Run ingest, crawl, analyze, rescan, export in sequence
  status                 Show per-stage row counts
  retry [--crawl] [--analyze]  Set failed rows (and crawls with a bad page) back to pending
  reset [--yes]          Wipe results and set all rows to pending (keeps URLs)
  reset --hard [--yes]   Back up, then delete the database
  debug-analyze <url>    Replay LLM call and print raw response
  dump-md [url]          Dump one or all authors' markdown to disk
  scrape RECIPE [--output CSV] [--input FILE] [--sample N]
                         Run a scraper recipe (recipes/NAME.json) to build an input CSV
  discover URL [--name NAME] [--output PATH] [--report-only] [--force] [--samples N] [--browser|--no-browser] [--no-llm]
                         Work out an award site's structure and write a recipe for it
                         (Claude is asked only where the page alone cannot decide; --no-llm never)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from . import db
from .config import INPUTS_DIR, LOGS_DIR, RECIPES_DIR
from .db import get_conn, init_db


# ── Logging ───────────────────────────────────────────────────────────────────

def _configure_logging() -> None:
    """
    Log to file only.  User-facing output uses print() so the terminal
    stays clean.  The log file captures everything for post-run auditing.
    """
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
        handlers=[
            logging.FileHandler(LOGS_DIR / "pipeline.log", encoding="utf-8"),
        ],
    )
    for name in ("httpx", "httpx2", "httpcore"):  # one INFO line per request otherwise
        logging.getLogger(name).setLevel(logging.WARNING)


# ── Command handlers ──────────────────────────────────────────────────────────

def _preflight(*, llm: bool, browser: bool) -> bool:
    """Check what the coming stages need. Prints problems; True if none."""
    problems = []
    if llm:
        from .analyze import check_llm
        problems.append(asyncio.run(check_llm()))
    if browser:
        from .crawl import check_browser
        problems.append(asyncio.run(check_browser()))
    problems = [p for p in problems if p]
    for problem in problems:
        print(f"Preflight: {problem}")
        logging.getLogger(__name__).error("Preflight: %s", problem)
    return not problems


def cmd_ingest(args: argparse.Namespace) -> int:
    from .ingest import ingest
    return ingest(args.input)


def cmd_crawl(args: argparse.Namespace) -> int:
    from .crawl import crawl
    if not _preflight(llm=False, browser=True):
        return 1
    return asyncio.run(crawl(concurrency=args.concurrency))


def cmd_analyze(args: argparse.Namespace) -> int:
    from .analyze import analyze
    if not _preflight(llm=True, browser=False):
        return 1
    return asyncio.run(analyze(concurrency=args.concurrency))


def cmd_export(args: argparse.Namespace) -> int:
    from .export import export
    return export(all_batches=args.all)


def _stage_header(name: str) -> None:
    print(f"\n{'─' * 40}")
    print(f"  {name.upper()}")
    print(f"{'─' * 40}")


def cmd_run(args: argparse.Namespace) -> int:
    """Run ingest, crawl, analyze, rescan, (analyze again), export.

    Stops early if ingest fails or analyze aborts (bad key, spend limit). A
    crawl or analyze where nothing succeeded does not stop the run: export
    still writes the reason for every site, and the run returns 1 at the end.
    """
    from .ingest  import ingest
    from .crawl   import crawl, rescan
    from .analyze import ABORTED, analyze
    from .export  import export

    if not _preflight(llm=True, browser=True):
        return 1

    nothing_succeeded = False

    def run_stage(name: str, fn, is_async: bool = True) -> int:
        _stage_header(name)
        return asyncio.run(fn()) if is_async else fn()

    def run_analyze(label: str) -> bool:
        """False if analyze aborted. Notes a stage where nothing succeeded."""
        nonlocal nothing_succeeded
        rc = run_stage(label, lambda: analyze(concurrency=args.concurrency))
        if rc == ABORTED:
            print("\nAnalyze stopped early. Pipeline aborted.")
            return False
        nothing_succeeded |= rc != 0
        return True

    rc = run_stage("ingest", lambda: ingest(args.input), is_async=False)
    if rc != 0:
        print(f"\nStage 'ingest' exited with code {rc}. Pipeline aborted.")
        return rc

    nothing_succeeded |= run_stage("crawl", lambda: crawl(concurrency=args.concurrency)) != 0
    if not run_analyze("analyze"):
        return 1

    try:
        found = run_stage("rescan", lambda: rescan(concurrency=args.concurrency))
    except Exception as exc:  # a failed bonus step must not cost the export
        print(f"Rescan failed ({exc}); continuing.")
        logging.getLogger(__name__).exception("Rescan failed")
        found = 0
    if found > 0 and not run_analyze("analyze (rescanned pages)"):
        return 1

    rc = run_stage("export", lambda: export(all_batches=args.all), is_async=False)
    if rc != 0:
        print(f"\nStage 'export' exited with code {rc}. Pipeline aborted.")
        return rc

    if nothing_succeeded:
        print("\nPipeline finished, but a stage had work and none of it succeeded. See the export notes.")
        return 1
    print("\nPipeline complete.")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM authors").fetchone()[0]

        crawl_rows = conn.execute(
            "SELECT crawl_status, COUNT(*) AS n FROM authors GROUP BY crawl_status"
        ).fetchall()

        analyze_rows = conn.execute(
            """SELECT analyze_status, COUNT(*) AS n
               FROM   authors
               WHERE  crawl_status = 'crawled'
               GROUP  BY analyze_status"""
        ).fetchall()

    print(f"\nTotal authors: {total}")

    print("\nCrawl status:")
    for row in crawl_rows:
        print(f"  {row['crawl_status']:<20} {row['n']}")

    print("\nAnalyze status (crawled authors only):")
    if analyze_rows:
        for row in analyze_rows:
            print(f"  {row['analyze_status']:<20} {row['n']}")
    else:
        print("  (none crawled yet)")

    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    """Set failed (and skipped) rows back to pending.

    Crawls also include sites that were crawled but had a bad page (crawl_error
    is set) and still have no email to send to. Earlier results stay until the
    new analysis replaces them.
    """
    both = not (args.crawl or args.analyze)
    n_crawl = n_analyze = 0
    with get_conn() as conn:
        if args.crawl or both:
            n_crawl = conn.execute(
                """UPDATE authors
                   SET crawl_status = 'pending', crawl_error = NULL,
                       updated_at = datetime('now')
                   WHERE crawl_status = 'failed'
                      OR (crawl_status = 'crawled'
                          AND COALESCE(crawl_error, '') != ''
                          AND COALESCE(author_emails, '') = ''
                          AND COALESCE(rep_emails, '') = '')"""
            ).rowcount
        if args.analyze or both:
            n_analyze = conn.execute(
                """UPDATE authors
                   SET analyze_status = 'pending', analyze_error = NULL,
                       updated_at = datetime('now')
                   WHERE crawl_status = 'crawled'
                     AND analyze_status IN ('failed', 'skipped')"""
            ).rowcount
    print(f"Set {n_crawl} crawl row(s) and {n_analyze} analyze row(s) back to pending.")
    if n_crawl or n_analyze:
        print("Run 'crawl' and then 'analyze' to process them.")
    return 0


def _confirm(warning: str, assume_yes: bool) -> int:
    """Return 0 to go ahead, or the exit code to stop with."""
    print(warning)
    if assume_yes:
        return 0
    if not sys.stdin.isatty():
        print("Not running in a terminal. Pass --yes to confirm.")
        return 2
    try:
        answer = input("Continue? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Cancelled. Nothing changed.")
        return 1
    return 0


def _count_rows() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM authors").fetchone()[0]


def _backup_db() -> Path:
    """Copy the database with SQLite's backup API, which includes WAL contents."""
    backup_dir = db.DB_PATH.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / ".gitignore").write_text("*\n")  # keep backups out of git
    target = backup_dir / f"pipeline-{datetime.now():%Y%m%d-%H%M%S-%f}.db"
    source = sqlite3.connect(db.DB_PATH)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    return target


def _reset_hard(assume_yes: bool) -> int:
    path = db.DB_PATH
    if not path.exists():
        print("No database found — nothing to delete.")
        return 0

    init_db()
    n = _count_rows()
    stop = _confirm(f"This will delete {path} ({n} row(s)), after backing it up.", assume_yes)
    if stop:
        return stop

    if n:
        print(f"Backup written to {_backup_db()}")
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    print(f"Deleted {path}.")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    if args.hard:
        return _reset_hard(args.yes)

    n = _count_rows()
    if not n:
        print("No rows to reset.")
        return 0
    stop = _confirm(
        f"This will wipe the crawled markdown and extracted results for all {n} row(s).",
        args.yes,
    )
    if stop:
        return stop

    with get_conn() as conn:
        conn.execute("""
            UPDATE authors
            SET crawl_status   = 'pending',
                analyze_status = 'pending',
                markdown       = NULL,
                emails         = NULL,
                author_emails  = NULL,
                rep_emails     = NULL,
                check_emails   = NULL,
                contact_links  = NULL,
                page_status    = NULL,
                contact_page_url = NULL,
                email_pages    = NULL,
                rescanned      = 0,
                crawl_error    = NULL,
                analyze_error  = NULL,
                updated_at     = datetime('now')
        """)
    print(f"Reset {n} row(s) to pending.")
    return 0


def cmd_debug_analyze(args: argparse.Namespace) -> int:
    """Replay the LLM call for a single URL and print the raw response."""
    from anthropic import APIError

    from .analyze import build_request, make_client, _truncate, _token_count
    from .config import LLM_TOKEN_LIMIT

    with get_conn() as conn:
        row = conn.execute(
            "SELECT url, markdown, analyze_status FROM authors WHERE url = ?",
            (args.url,),
        ).fetchone()

    if not row:
        print(f"URL not found in database: {args.url}")
        return 1

    print(f"analyze_status : {row['analyze_status']}")
    markdown = row["markdown"] or ""
    tok = _token_count(markdown)
    print(f"markdown tokens: {tok}")

    if tok > LLM_TOKEN_LIMIT:
        markdown = _truncate(markdown, LLM_TOKEN_LIMIT)
        print(f"(truncated to {LLM_TOKEN_LIMIT} tokens before sending)")

    client = make_client()
    if client is None:
        print("Error: ANTHROPIC_API_KEY is not set.")
        return 1

    async def _call():
        try:
            return await client.messages.create(**build_request(markdown))
        finally:
            await client.close()

    try:
        message = asyncio.run(_call())
    except APIError as exc:
        print(f"Request failed: {exc}")
        return 1

    # Join the text blocks directly (not via _reply_text) so a refusal or a
    # reply cut off at max_tokens still shows what came back.
    content = "".join(b.text for b in message.content if getattr(b, "type", None) == "text")
    print(f"stop_reason    : {message.stop_reason}")
    print("\n── raw LLM response ──────────────────────────────────────────────")
    print(content)
    print("──────────────────────────────────────────────────────────────────")
    return 0


def cmd_dump_md(args: argparse.Namespace) -> int:
    from .export import dump_markdown
    return dump_markdown(args.url)


def _resolve_recipe(name: str) -> Path:
    """`name` as a path if such a file exists, else a bare name in RECIPES_DIR."""
    path = Path(name)
    if path.is_file() or path.suffix == ".json" or "/" in name or "\\" in name:
        return path
    return RECIPES_DIR / f"{name}.json"


def cmd_scrape(args: argparse.Namespace) -> int:
    """Run a recipe and write (or, with --sample, print) its author URLs."""
    from .scrapers import engine
    from .scrapers.fetch import FetchError
    from .scrapers.recipe import RecipeError, load_recipe

    if (args.start_year is None) != (args.end_year is None):
        print("scrape: --start-year and --end-year go together")
        return 1
    try:
        recipe = load_recipe(_resolve_recipe(args.recipe))
        if args.input and not recipe.seeds.input:
            raise engine.EngineError(f"recipe '{recipe.name}' does not read a file: drop --input")
        input_urls = engine.read_input_urls(args.input) if args.input else None
        year_range = (args.start_year, args.end_year) if args.start_year is not None else None
        result = asyncio.run(engine.scrape(
            recipe, input_urls=input_urls, sample=args.sample, year_range=year_range, progress=print,
        ))
    except (RecipeError, engine.EngineError, FetchError, OSError) as exc:
        print(f"scrape: {exc}")
        logging.getLogger(__name__).error("scrape %s: %s", args.recipe, exc)
        return 1
    for line in engine.summary_lines(result):
        print(line)
    if not result.rows:
        print("No author URLs found; nothing written.")
        return 1
    if args.sample and not args.output:
        for author, source in result.rows:
            print(f"{author}\t{source}")
        return 0
    output = Path(args.output) if args.output else INPUTS_DIR / f"{recipe.name}_authors.csv"
    engine.write_rows(result.rows, output)
    print(f"Wrote {len(result.rows)} rows to {output}")
    return 0


def _print_discovery(result, limit: int = 10) -> None:
    """The findings, the open questions and the sample rows of a discovery."""
    print("Findings:")
    for f in result.findings:
        print(f"  [{f.confidence}] {f.step}: {f.choice}")
        print(f"      {f.evidence}")
    for u in result.unsettled:
        print(f"Unsettled ({u.step}): {u.question}")
        for cand in u.candidates[:6]:
            if cand.get("kind") == "page_links":
                shown = "; ".join(f"{l['text'] or '(no text)'} -> {l['url']}" for l in cand["links"][:4])
                print(f"      {cand['page']}: {shown}")
            elif cand.get("kind") == "group":
                print(f"      {cand['size']} links like {cand['template']} at {cand['signature']}: {cand['reason']}")
            else:
                print(f"      {cand}")
    if any(f.confidence == "low" for f in result.findings):
        print("Low-confidence step(s): check the sample rows above before running the full scrape.")
    _print_llm(result)
    sample = result.sample
    if sample is not None:
        print(f"Sample: {len(sample.rows)} author URLs from {sample.pages_fetched} pages "
              f"({len(sample.failed)} failed, {len(sample.no_match)} without a match, {len(sample.ambiguous)} ambiguous)")
        for author, source in sample.rows[:limit]:
            print(f"  {author}\t{source}")
        if len(sample.rows) > limit:
            print(f"  ... and {len(sample.rows) - limit} more")


def _print_llm(result) -> None:
    """How many questions went to Claude, which model, and what came of each."""
    if not result.llm:
        return
    n = len(result.llm)
    print(f"Claude ({result.llm[0]['model']}) was asked {n} question{'s' if n != 1 else ''}:")
    for q in result.llm:
        print(f"  {q['kind']}: {q['outcome']}")
        if q.get("reason"):
            print(f"      Claude: {q['reason']}")
    if result.llm_error:
        print(f"Claude could not be asked: {result.llm_error}")


def cmd_discover(args: argparse.Namespace) -> int:
    """Work out a recipe for an award site; write it unless --report-only."""
    import re

    from .scrapers import discover as dsc

    if not re.match(r"https?://[^/\s]+", args.url, re.IGNORECASE):
        print(f"discover: not an http(s) URL: {args.url}")
        return 1
    name = args.name or dsc.derive_name(args.url)
    target = Path(args.output) if args.output else RECIPES_DIR / f"{name}.json"
    if not args.report_only and target.exists() and not args.force:
        print(f"discover: {target} already exists; use --force to overwrite it, --output to write elsewhere, or --report-only")
        return 1
    mode = True if args.browser else False if args.no_browser else None

    asked_for_key = False

    async def go():
        nonlocal asked_for_key
        asker = None
        if not args.no_llm:
            from .scrapers import discover_llm
            asker = discover_llm.make_asker()
            asked_for_key = asker is None
        fetchers = dsc.make_fetchers(mode)
        try:
            return await dsc.discover(args.url, fetchers, name=name, max_samples=args.samples, ask=asker)
        finally:
            for fetcher in fetchers.values():
                await fetcher.close()
            if asker is not None:
                await asker.close()

    try:
        result = asyncio.run(go())
    except (ValueError, OSError) as exc:
        print(f"discover: {exc}")
        logging.getLogger(__name__).error("discover %s: %s", args.url, exc)
        return 1
    _print_discovery(result)
    if asked_for_key and any(u.step in ("extract", "structure") for u in result.unsettled):
        print("Claude was not asked: set ANTHROPIC_API_KEY (see .env.example) to let Claude settle this, or write the recipe by hand (see recipes/ for examples). (--no-llm hides this note.)")
    if result.recipe is None:
        print("No recipe: the structure is not settled by the page alone; nothing written.")
        return 1
    if result.sample is None or not result.sample.rows:
        print("The proposed recipe found no author URLs on the sample; nothing written.")
        return 1
    if args.report_only:
        print(f"Report only: would write {target}")
        return 0
    from .scrapers.recipe import load_recipe, save_recipe
    save_recipe(load_recipe(result.recipe), target)
    print(f"Wrote recipe to {target}")
    shown = name if not args.output else str(target)
    print(f"Run it with: python3 -m author_crawler scrape {shown}")
    return 0


# ── CLI wiring ────────────────────────────────────────────────────────────────

_COMMANDS = {
    "ingest":   cmd_ingest,
    "crawl":    cmd_crawl,
    "analyze":  cmd_analyze,
    "export":   cmd_export,
    "run":      cmd_run,
    "status":   cmd_status,
    "retry":    cmd_retry,
    "reset":          cmd_reset,
    "debug-analyze":  cmd_debug_analyze,
    "dump-md":        cmd_dump_md,
    "scrape":         cmd_scrape,
    "discover":       cmd_discover,
}

# Commands that never touch the database (and so must not create it).
_NO_DB_COMMANDS = {"scrape", "discover"}


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m author_crawler",
        description="Author contact extraction pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True

    _input_help = "CSV or .xlsx file to ingest (default: data/inputs/authors.csv)"

    ingest_p = sub.add_parser("ingest", help="Load a list of author URLs into the database")
    ingest_p.add_argument("--input", "-i", metavar="FILE", default=None, help=_input_help)

    _all_help = "Export every analyzed row, not just the most recent ingestion"

    crawl_p = sub.add_parser("crawl", help="Crawl pending author websites")
    analyze_p = sub.add_parser("analyze", help="Analyze crawled markdown with LLM")
    export_p = sub.add_parser("export", help="Write results to CSV")
    export_p.add_argument("--all", "-a", action="store_true", help=_all_help)

    run_p = sub.add_parser("run", help="Run all stages in sequence")
    run_p.add_argument("--input", "-i", metavar="FILE", default=None, help=_input_help)
    run_p.add_argument("--all", "-a", action="store_true", help=_all_help)

    for stage_p in (crawl_p, analyze_p, run_p):
        stage_p.add_argument(
            "--concurrency", type=_positive_int, metavar="N", default=None,
            help="Parallel sites/requests",
        )

    sub.add_parser("status",  help="Show per-stage row counts")

    retry_p = sub.add_parser("retry", help="Set failed and skipped rows back to pending")
    retry_p.add_argument("--crawl", action="store_true", help="Only failed crawls, and crawled sites with a bad page and no email")
    retry_p.add_argument("--analyze", action="store_true", help="Only failed/skipped analyses")

    reset = sub.add_parser("reset", help="Reset pipeline state for a fresh run")
    reset.add_argument(
        "--hard",
        action="store_true",
        help="Back up, then delete the database instead of resetting rows",
    )
    reset.add_argument("--yes", "-y", action="store_true", help="Don't ask for confirmation")

    debug = sub.add_parser("debug-analyze", help="Replay LLM call for one URL and print raw response")
    debug.add_argument("url", help="Author URL to debug")

    dump = sub.add_parser("dump-md", help="Write markdown to disk for inspection")
    dump.add_argument(
        "url",
        nargs="?",
        default=None,
        help="Author URL to dump (omit to dump all)",
    )

    scrape = sub.add_parser("scrape", help="Run a scraper recipe to build an input CSV of author URLs")
    scrape.add_argument("recipe", help="Recipe file, or the name of one in recipes/ (e.g. bookfest)")
    scrape.add_argument("--output", "-o", metavar="CSV", default=None,
                        help="Output CSV (default: data/inputs/NAME_authors.csv)")
    scrape.add_argument("--input", "-i", metavar="FILE", default=None,
                        help="CSV of start URLs, for recipes whose seeds are 'input'")
    scrape.add_argument("--sample", type=_positive_int, metavar="N", default=None,
                        help="Dry run: a small slice of the site; prints rows instead of writing")
    scrape.add_argument("--start-year", type=int, metavar="Y", default=None, help="Override the recipe's year range")
    scrape.add_argument("--end-year", type=int, metavar="Y", default=None, help="Override the recipe's year range")

    disc = sub.add_parser("discover", help="Work out an award site's structure and write a scraper recipe (Claude settles what the page cannot)")
    disc.add_argument("url", help="An award site page that lists the authors or their books")
    disc.add_argument("--name", default=None, help="Recipe name (default: derived from the host)")
    disc.add_argument("--output", "-o", metavar="PATH", default=None, help="Recipe file (default: recipes/NAME.json)")
    disc.add_argument("--report-only", action="store_true", help="Print the report; write nothing")
    disc.add_argument("--force", action="store_true", help="Overwrite an existing recipe file")
    disc.add_argument("--samples", type=_positive_int, metavar="N", default=5, help="Pages sampled per decision (default 5)")
    disc.add_argument("--no-llm", action="store_true", help="Never ask Claude, even where the page alone cannot decide")
    browser = disc.add_mutually_exclusive_group()
    browser.add_argument("--browser", action="store_true", help="Use the browser for every page")
    browser.add_argument("--no-browser", action="store_true", help="Never start a browser")

    return parser


def main(argv: list[str] | None = None) -> int:
    # Parse first, so --help and typos create no log file or database.
    args = _build_parser().parse_args(argv)
    _configure_logging()
    # reset --hard must not create the database it is about to delete.
    if not (args.command == "reset" and args.hard) and args.command not in _NO_DB_COMMANDS:
        init_db()
    try:
        return _COMMANDS[args.command](args)
    except KeyboardInterrupt:
        print("\nInterrupted. Finished rows are saved; re-run the same command to resume.")
        return 130
