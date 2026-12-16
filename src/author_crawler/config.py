"""Project paths and configuration."""

from __future__ import annotations

from pathlib import Path
# Paths 
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
INPUTS_DIR = DATA_DIR / "inputs"
OUTPUTS_DIR = DATA_DIR / "outputs"
LOGS_DIR = PROJECT_ROOT / "logs"

AUTHORS_CSV = INPUTS_DIR / "authors.csv"
AUTHORS_CONTACTS_CSV = OUTPUTS_DIR / "export.csv"
DB_PATH = DATA_DIR / "pipeline.db"
# -------
# Crawl Settings
CRAWL_CONCURRENCY = 10
CRAWL_MAX_DEPTH = 2
CRAWL_MAX_PAGES = 8
CRAWL_KEYWORDS = ["contact","email"]
CRAWL_KEYWORD_WEIGHT = 0.7
CRAWL_RETRY_DELAY = 8.0   # seconds to wait before reading a blank or bot-wall page on the second try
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
    # Book catalogues (not author contact pages)
    "goodreads.com",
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
LLM_TOKEN_LIMIT = 60_000   # tiktoken tokens. Truncation cuts the bottom, where contact pages are appended, so keep it high; Claude counts ~30% more than tiktoken, and the price step is at 100K Claude tokens.
