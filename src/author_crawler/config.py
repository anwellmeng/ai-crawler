"""Project paths and configuration."""

from __future__ import annotations

import os
import sys
from pathlib import Path
# Paths 
PROJECT_ROOT = Path(__file__).resolve().parents[2]
# The app sets AUTHOR_CRAWLER_HOME; the terminal commands leave it unset and use the repo.
_HOME = os.environ.get("AUTHOR_CRAWLER_HOME", "").strip()
_BASE = Path(_HOME).expanduser() if _HOME else PROJECT_ROOT
DATA_DIR = _BASE / "data"
INPUTS_DIR = DATA_DIR / "inputs"
OUTPUTS_DIR = DATA_DIR / "outputs"
LOGS_DIR = _BASE / "logs"
RECIPES_DIR = PROJECT_ROOT / "recipes"  # scraper recipes (committed), run by `scrape`


def bundled_recipes_dir() -> Path:
    """The recipes that ship with the code: the repo's `recipes/`, or in the built app the
    copy PyInstaller put at author_crawler/recipes. A function so a test can fake a built app."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "author_crawler" / "recipes"
    return RECIPES_DIR


AUTHORS_CSV = INPUTS_DIR / "authors.csv"
DO_NOT_EMAIL = INPUTS_DIR / "do_not_email.csv"  # export also reads a .txt of this name
AUTHORS_CONTACTS_CSV = OUTPUTS_DIR / "export.csv"
DB_PATH = DATA_DIR / "pipeline.db"
# -------
# Crawl Settings
CRAWL_CONCURRENCY = 10
CRAWL_MAX_PAGES = 8
CRAWL_KEYWORDS = ["contact","email"]
CRAWL_PAGE_TIMEOUT = 30.0  # seconds a page may take to load (crawl4ai's own default is 60)
CRAWL_SITE_BUDGET = 120.0  # seconds per site; once spent, its remaining contact pages are skipped
CRAWL_RETRY_DELAY = 8.0   # seconds to wait before reading a blank or bot-wall page on the second try
# Hosted only: sites at a time on a crawl job's 2 vCPUs. At 10 the processor can't keep
# up: pages run out of time or lose their connection, and a list takes longer.
HOSTED_CRAWL_CONCURRENCY = 4
HOSTED_MARKDOWN_LIMIT = 1_000_000  # hosted only: characters of page text kept per site; workers cut at it too
CRAWL_RECONNECT_CONCURRENCY = 3  # hosted only: sites at a time when lost connections are tried again
CRAWL_SECOND_PASS_PAUSE = 5.0  # seconds before each site in the second pass, which takes blocked sites one at a time
# -------
# Blocked domains — URLs on these domains are skipped at ingest and stripped
# from contact_links at export. Subdomains (e.g. m.facebook.com) are matched too.
BLOCKED_DOMAINS: frozenset = frozenset([
    # Amazon storefronts and shorteners
    "amazon.com", "amazon.co.uk", "amazon.ca", "amazon.com.au",
    "amazon.de", "amazon.fr", "amazon.es", "amazon.it",
    "amzn.to", "a.co",
    # Social media
    "facebook.com", "fb.com",
    "instagram.com",
    "twitter.com", "x.com",
    "linkedin.com",
    "youtube.com", "youtu.be",
    "tiktok.com",
    "pinterest.com",
    # Book catalogues and bookstores (not author contact pages)
    "goodreads.com",
    "bookshop.org", "barnesandnoble.com", "indiebound.org", "booksamillion.com",
    "powells.com", "waterstones.com", "thriftbooks.com", "abebooks.com",
    "books.google.com", "play.google.com", "books.apple.com", "kobo.com",
    "audible.com", "target.com", "walmart.com",
    # Share-button services: a link to one is never an author's website
    "addtoany.com", "addthis.com", "sharethis.com", "shareaholic.com",
])
# Newsletter and website-builder hosts: stripped from contact_links at export
# only (an author's own site may well be hosted there, so ingest keeps them).
BLOCKED_LINK_DOMAINS: frozenset = frozenset([
    "mailerlite.com", "mailchimp.com", "mailchi.mp", "list-manage.com", "eepurl.com",
    "ck.page", "convertkit.com", "kit.com", "e2ma.net", "sibforms.com", "icpage.net",
    "constantcontact.com", "constantcontactpages.com", "substack.com", "beehiiv.com",
    "flodesk.com", "wix.com",
])
# -------
# Junk email domains — placeholders and website platforms. Addresses on these
# (or their subdomains) are dropped from the model's answer.
JUNK_EMAIL_DOMAINS: frozenset = frozenset([
    "example.com", "example.org", "example.net",
    "domain.com", "yourdomain.com", "yoursite.com", "mysite.com", "xyz.com",
    "wix.com", "wixpress.com", "squarespace.com", "godaddy.com",
    "wordpress.com", "weebly.com", "sentry.io",
])

# Free-mail providers. A bare "name at gmail.com" is a plausible obfuscated
# address, but "visit me at janedoe.com" is just a sentence.
FREE_MAIL_DOMAINS: frozenset = frozenset([
    "gmail.com", "googlemail.com",
    "yahoo.com", "yahoo.co.uk", "ymail.com",
    "hotmail.com", "hotmail.co.uk", "outlook.com", "live.com", "msn.com",
    "aol.com", "icloud.com", "me.com", "mac.com",
    "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "cox.net",
    "proton.me", "protonmail.com", "gmx.com", "mail.com",
])
# -------
# LLM Settings
LLM_MODEL       = "claude-haiku-5-5"
LLM_EFFORT      = "medium" # "low" saves ~10% but lists carts and homepages as contact links
LLM_MAX_TOKENS  = 4_000    # thinking tokens count toward this
LLM_CONCURRENCY = 10       # simultaneous API calls
LLM_PRICE_INPUT  = 0.10    # US dollars per million input tokens (Haiku 5.5, prompts up to 100K tokens)
LLM_PRICE_OUTPUT = 0.50    # US dollars per million output tokens; thinking counts as output
LLM_TOKEN_LIMIT = 60_000   # tiktoken tokens. Truncation cuts the bottom, where contact pages are appended, so keep it high; Claude counts ~30% more than tiktoken, and the price step is at 100K Claude tokens.

# Scraper discovery (stage 3): Claude labels links where the DOM cannot decide; at most 2 calls per `discover` run
DISCOVER_LLM_MODEL  = "claude-sonnet-5-5" # a few calls per award site; the user's choice (Dec 2026), cheaper than Opus 5.5
# List prices of DISCOVER_LLM_MODEL (checked December 2026). They only feed the cost shown for adding an
# award: discovery's own Claude cost, kept apart from analysis cost.
DISCOVER_LLM_PRICE_INPUT  = 2.00   # US dollars per million input tokens
DISCOVER_LLM_PRICE_OUTPUT = 10.00  # US dollars per million output tokens; thinking counts as output
DISCOVER_QUESTIONS = 2             # discovery asks Claude at most one "extract" and one "structure" question
DISCOVER_ESTIMATE_INPUT_TOKENS = 20_000    # a fixed guess per question, for the cost shown before starting
DISCOVER_ESTIMATE_OUTPUT_TOKENS = 4_000
DISCOVER_LLM_EFFORT = "high"              # always adaptive thinking on this model; effort is the only dial
