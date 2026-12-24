"""Fake award sites for the discovery tests (and for stage 3 to reuse).

Every builder returns a `Site`: `pages` (url -> html, for FakeFetcher), `start` (the URL to give
`discover`) and `authors` (the author URLs a correct recipe finds on a FULL run, nothing more).
All pages share realistic site chrome: a header with a nav menu, a footer with sponsors, the award's
own Facebook/Instagram and a newsletter link. Hosts are made up (award.test, *-books.test).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

HOST = "https://award.test"
NAMES = ["jane-doe", "sam-roe", "lin-park", "omar-vale", "tess-quill", "rui-moon", "ana-reyes",
         "bo-lindqvist", "kai-north", "mara-fell", "ed-sparrow", "iris-hale", "noor-ash", "paz-ortega",
         "vic-lane", "wren-ito", "zed-clay", "ola-berg", "uma-frost", "hal-brook"]
PUBLISHERS = ["quill-house", "red-door-press", "blue-ink", "north-star-books", "tall-tree-press", "moth-and-lamp",
              "paper-kite", "stone-hill", "lantern-books", "salt-marsh-press", "oak-leaf", "ferry-lane"]


def author_site(n: int) -> str:
    return f"https://{NAMES[n]}-books.test/"


def publisher_site(n: int) -> str:
    return f"https://{PUBLISHERS[n]}.test/"


def title_of(n: int) -> str:
    return f"Book {NAMES[n].replace('-', ' ').title()}"


@dataclass
class Site:
    pages: dict[str, str]
    start: str
    authors: set[str] = field(default_factory=set)   # what a full run must yield
    no_site: list[str] = field(default_factory=list) # detail pages without an author link


def page(title: str, body: str) -> str:
    """A page with the usual chrome around `body`."""
    return f"""<!DOCTYPE html><html><head><title>{title}</title></head>
<body class="home page-template"><header class="site-header"><a class="logo" href="/"><img src="/logo.png" alt="Award"></a>
<nav><ul class="menu"><li><a href="/about/">About</a></li><li><a href="/enter/">Enter</a></li>
<li><a href="/contact/">Contact</a></li><li><a href="/winners/">Winners</a></li></ul></nav></header>
<main>{body}</main>
<footer><p class="about">The Award celebrates independent authors and small presses every year. Entries are read by a panel
of librarians, booksellers and teachers, and every winner receives a seal, a feature in our newsletter and a place in the catalogue.</p>
<div class="sponsors"><a href="https://big-sponsor.test/">Big Sponsor</a> <a href="https://print-co.test/">Print Co</a></div>
<ul class="social"><li><a href="https://www.facebook.com/awardtest">Facebook</a></li>
<li><a href="https://instagram.com/awardtest">Instagram</a></li></ul>
<a href="https://award.us1.list-manage.com/subscribe?u=1">Newsletter</a></footer></body></html>"""


def static_pages() -> dict[str, str]:
    """The pages the nav menu points to."""
    return {f"{HOST}/{name}/": page(name.title(), f"<h1>{name.title()}</h1><p>Some text about {name}.</p>")
            for name in ("about", "enter", "contact", "winners")}


def cards(slugs: list[str], prefix: str = "/book/") -> str:
    """Book cards the way themes do them: an image link and a title link to the same page."""
    return '<div class="grid">' + "".join(
        f'<article class="book-card"><a href="{prefix}{s}/"><img src="/c/{s}.jpg" alt=""></a>'
        f'<h3><a href="{prefix}{s}/">{s.replace("-", " ").title()}</a></h3></article>' for s in slugs) + "</div>"


def numbered(path: str, current: int, last: int) -> str:
    """A pagination widget with numbered links and Next (`path` ends with a slash, pages are path/page/N/)."""
    def url(n: int) -> str:
        return path if n == 1 else f"{path}page/{n}/"
    links = "".join(f'<a href="{url(n)}">{n}</a>' for n in range(1, last + 1) if n != current)
    nxt = f'<a class="next" href="{url(current + 1)}">Next</a>' if current < last else ""
    return f'<div class="pagination">{links}{nxt}</div>'


# ── (a) listing with /page/N/, detail pages with "Author's Website" ───────────

def paged_site(books: int = 12, per_page: int = 4, without_site: tuple[int, ...] = (3, 8)) -> Site:
    """Books spread over /books/ and /books/page/N/; some books have no author website."""
    pages = static_pages()
    last = -(-books // per_page)
    authors: set[str] = set()
    no_site = []
    for p in range(1, last + 1):
        chunk = list(range(books))[(p - 1) * per_page: p * per_page]
        url = f"{HOST}/books/" if p == 1 else f"{HOST}/books/page/{p}/"
        pages[url] = page("Books", f"<h1>Books</h1>{cards([NAMES[i] for i in chunk])}{numbered('/books/', p, last)}")
    for i in range(books):
        link = "" if i in without_site else f'<a href="{author_site(i)}">Author\'s Website</a>'
        pages[f"{HOST}/book/{NAMES[i]}/"] = page(title_of(i), (
            f'<div class="entry"><h1>{title_of(i)}</h1><p class="meta">Genre: Mystery</p>{link}'
            '<a href="https://www.amazon.com/dp/B000TEST">Buy on Amazon</a></div>'))
        if i in without_site:
            no_site.append(f"{HOST}/book/{NAMES[i]}/")
        else:
            authors.add(author_site(i))
    return Site(pages, f"{HOST}/books/", authors, no_site)


# ── (b) ?offset= pagination that repeats its last page; "Website:" label ─────

def offset_site(entries: int = 10, per_page: int = 4) -> Site:
    """/finalists/?offset=4, ?offset=8, ... and the server repeats the last page forever."""
    pages = static_pages()
    chunks = [list(range(entries))[i:i + per_page] for i in range(0, entries, per_page)]
    widget = "".join(f'<a href="/finalists/?offset={i * per_page}">{i + 1}</a>' for i in range(1, len(chunks)))
    for idx, chunk in enumerate(chunks):
        listing = page("Finalists", "<h1>Finalists</h1>" + cards([NAMES[i] for i in chunk], "/entry/")
                       + f'<div class="pager">{widget}</div>')
        pages[f"{HOST}/finalists/" if idx == 0 else f"{HOST}/finalists/?offset={idx * per_page}"] = listing
        if idx == len(chunks) - 1:   # past the end the server keeps answering with the last page
            for extra in range(1, 3):
                pages[f"{HOST}/finalists/?offset={(idx + extra) * per_page}"] = listing
    authors = set()
    for i in range(entries):
        authors.add(author_site(i))
        pages[f"{HOST}/entry/{NAMES[i]}/"] = page(title_of(i), (
            f'<div class="details"><h1>{title_of(i)}</h1><p><strong>Format:</strong> Paperback</p>'
            f'<p><strong>Website:</strong> <a href="{author_site(i)}">{NAMES[i]}-books.test</a></p></div>'))
    return Site(pages, f"{HOST}/finalists/", authors)


# ── (c) year page -> category pages -> winner pages ──────────────────────────

def year_site(years: tuple[int, ...] = (2024, 2023, 2022), categories: int = 3, winners: int = 3) -> Site:
    """/{year}-award-winners/ links its sibling years; each year has categories, each with winners.

    Winner pages hold nothing but the winner's name as link text; the only clue is the class `author-website` of its paragraph.
    """
    pages = static_pages()
    authors: set[str] = set()
    n = 0
    for year in years:
        siblings = "".join(f'<li><a href="/{y}-award-winners/">{y}</a></li>' for y in years)
        cat_links = []
        for c in range(categories):
            slug = f"cat{'abcdef'[c]}-{'fiction poetry memoir thriller'.split()[c % 4]}"
            cat_url = f"/{year}/category/{slug}/"
            cat_links.append(f'<h2><a href="{cat_url}">{slug.split("-")[1].title()}</a></h2>')
            items = []
            for w in range(winners):
                name = NAMES[n % len(NAMES)]
                wid = f"{year}-{name}-{n}"
                items.append(f'<li><a href="/winner/{wid}/">{name.title()}</a></li>')
                site_url = f"https://{name}-{n}.test/"
                authors.add(site_url)
                pages[f"{HOST}/winner/{wid}/"] = page(name, (
                    f'<div class="winner"><h1>{name.title()}, {year} winner</h1>'
                    f'<p class="author-website"><a href="{site_url}">{name.title()}</a></p>'
                    '<a href="https://www.amazon.com/dp/B000TEST">Buy on Amazon</a></div>'))
                n += 1
            pages[f"{HOST}{cat_url}"] = page(slug, f'<h1>{slug}</h1><ul class="winners">{"".join(items)}</ul>')
        pages[f"{HOST}/{year}-award-winners/"] = page(f"{year} winners", (
            f'<h1>{year} Winners</h1><ul class="years">{siblings}</ul><div class="cats">{"".join(cat_links)}</div>'))
    return Site(pages, f"{HOST}/{years[0]}-award-winners/", authors)


# ── (d) author links on the listing itself ───────────────────────────────────

def one_layer_site(authors_count: int = 12, pages_count: int = 1) -> Site:
    """/finalists/ (and /finalists/page/N/): image cards linking straight to the authors' sites.

    A strip of sponsor logos sits in the page body, not in the footer, and links the same way.
    """
    pages = static_pages()
    per = -(-authors_count // pages_count)
    authors = set()
    for p in range(1, pages_count + 1):
        chunk = list(range(authors_count))[(p - 1) * per: p * per]
        grid = '<div class="grid">' + "".join(
            f'<div class="card"><a href="{author_site(i)}"><img src="/f/{i}.jpg" alt=""></a><p>{title_of(i)}</p></div>'
            for i in chunk) + "</div>"
        strip = ('<div class="sponsors-strip"><a href="https://big-sponsor.test/"><img src="/s1.png"></a>'
                 '<a href="https://print-co.test/"><img src="/s2.png"></a>'
                 '<a href="https://media-partner.test/"><img src="/s3.png"></a></div>')
        widget = numbered("/finalists/", p, pages_count) if pages_count > 1 else ""
        pages[f"{HOST}/finalists/" if p == 1 else f"{HOST}/finalists/page/{p}/"] = page(
            "Finalists", f"<h1>Finalists</h1>{grid}{strip}{widget}")
        authors.update(author_site(i) for i in chunk)
    return Site(pages, f"{HOST}/finalists/", authors)


# ── (e) a WordPress listing: every entry has classes of its own ───────────────

CATEGORIES = [   # no digits: discovery ignores classes that hold a number
              "aging", "anthology", "humor", "memoir", "travel", "poetry", "fantasy", "health", "history", "parenting", "nature", "cooking"]


def entry_card(url: str, category: str) -> str:
    """One entry as a page builder writes it: a column of its own, and the category among the entry's classes."""
    return (f'<div class="post-column"><div class="grid-post hentry award_entry award_category-{category}">'
            f'<div class="entry-card"><p class="entry-card__web"><a href="{url}">{url.split("/")[2]}</a></p></div></div></div>')


def category_site(per_page: int = 12, shared: int = 0, extra: str = "") -> Site:
    """Two editions of winners pages that hold the authors' links themselves, reached from a home page whose menu
    mixes them with other pages. `shared` entries of a page have the same category; `extra` goes among the entries.
    """
    pages, authors = {}, set()
    names = {"rules-guidelines": "Rules", "2nd-annual-winners": "2nd Annual Winners", "1st-annual-winners": "1st Annual Winners",
             "sponsor-prizes": "Sponsorships", "contact-us": "Contact"}
    menu = '<nav><ul class="menu">' + "".join(f'<li><a href="/{s}/">{t}</a></li>' for s, t in names.items()) + "</ul></nav>"
    for edition, slug in ((2, "2nd-annual-winners"), (1, "1st-annual-winners")):
        cards_html = []
        for i in range(per_page):
            url = f"https://{NAMES[i]}-{edition}-books.test/"
            authors.add(url)
            cards_html.append(entry_card(url, "fiction" if i < shared else CATEGORIES[i]))
        pages[f"{HOST}/{slug}/"] = page(names[slug], f'{menu}<h1>{names[slug]}</h1><div class="grid">{"".join(cards_html)}{extra}</div>')
    for slug in ("rules-guidelines", "contact-us"):
        pages[f"{HOST}/{slug}/"] = page(names[slug], f"{menu}<h1>{names[slug]}</h1><p>Some text.</p>")
    logos = "".join(f'<figure class="logo"><a href="https://partner-{n}.test/">Visit</a></figure>' for n in range(5))
    pages[f"{HOST}/sponsor-prizes/"] = page("Sponsorships", f'{menu}<h1>Sponsorships</h1><div class="logos">{logos}</div>')
    pages[f"{HOST}/"] = page("Award", f"{menu}<h1>The Award</h1><p>Welcome.</p>")
    # the only menu is the one above: the usual one leads to pages this site doesn't have
    pages = {url: re.sub(r"<nav><ul class=\"menu\"><li><a href=\"/about/\">.*?</nav>", "", html, flags=re.S) for url, html in pages.items()}
    return Site(pages, f"{HOST}/2nd-annual-winners/", authors)


def overview_site() -> Site:
    """category_site whose home page leads only to an overview page, and that to the winners pages.

    The overview page's own links are in its menu too, after others, as real sites have it.
    """
    site = category_site()
    pages = {url: re.sub(r'<nav><ul class="menu">.*?</nav>', "", html, flags=re.S) for url, html in site.pages.items()}
    pages[f"{HOST}/"] = page("Award", '<h1>The Award</h1><p><a href="/annual-contest/">2nd Annual</a></p>')
    pages[f"{HOST}/annual-contest/"] = page("2nd Annual Contest", (
        '<nav class="years"><a href="/1st-annual-winners/">Winners</a> <a href="/contact-us/">Contact</a> <a href="/2nd-annual-winners/">Winners</a></nav>'
        '<h1>2nd Annual Contest</h1><p><a href="/2nd-annual-winners/">Winners</a> <a href="/rules-guidelines/">Rules</a></p>'))
    return Site(pages, f"{HOST}/", site.authors)


# ── (f) two outside links per page, nothing to tell them apart ───────────────

def ambiguous_site(books: int = 6) -> Site:
    """Author site and publisher site, both with the same text and in the same place."""
    pages = static_pages()
    pages[f"{HOST}/books/"] = page("Books", "<h1>Books</h1>" + cards([NAMES[i] for i in range(books)]))
    for i in range(books):
        pages[f"{HOST}/book/{NAMES[i]}/"] = page(title_of(i), (
            f'<div class="entry"><h1>{title_of(i)}</h1><p class="links">'
            f'<a href="{author_site(i)}">Visit site</a> <a href="{publisher_site(i)}">Visit site</a></p></div>'))
    return Site(pages, f"{HOST}/books/", set())


# ── byline / imprint: author and publisher told apart only by label or Claude ─

def byline_site(books: int = 6, labelled: bool = False) -> Site:
    """Author link in `p.byline`, publisher link in `p.imprint`; anchor texts are names that vary per page.

    With `labelled` each author link is preceded by "Website:" and each publisher link by "Publisher:".
    A different publisher for every book (a publisher repeated on several pages would count as site chrome).
    """
    pages = static_pages()
    pages[f"{HOST}/books/"] = page("Books", "<h1>Books</h1>" + cards([NAMES[i] for i in range(books)]))
    authors = set()
    for i in range(books):
        by_label = "Website: " if labelled else ""
        pub_label = "Publisher: " if labelled else ""
        pages[f"{HOST}/book/{NAMES[i]}/"] = page(title_of(i), (
            f'<div class="entry"><h1>{title_of(i)}</h1>'
            f'<p class="byline">{by_label}<a href="{author_site(i)}">{NAMES[i].replace("-", " ").title()}</a></p>'
            f'<p class="imprint">{pub_label}<a href="{publisher_site(i)}">{PUBLISHERS[i].replace("-", " ").title()}</a></p></div>'))
        authors.add(author_site(i))
    return Site(pages, f"{HOST}/books/", authors)


# ── one outside link per page: whose is it? ──────────────────────────────────

def single_link_site(inner, books: int = 6, authors: bool = False, sponsors_in_main: bool = False) -> Site:
    """Every book page has exactly one outside link; `inner(i)` is the html that holds it.

    `authors` says whether that link really is the author's (then a correct recipe finds those URLs).
    `sponsors_in_main` adds a sponsor link inside `main` (not in a chrome region) to every page.
    """
    pages = static_pages()
    pages[f"{HOST}/books/"] = page("Books", "<h1>Books</h1>" + cards([NAMES[i] for i in range(books)]))
    sponsor = '<div class="sponsors"><a href="https://main-sponsor.test/">Main Sponsor</a></div>' if sponsors_in_main else ""
    for i in range(books):
        pages[f"{HOST}/book/{NAMES[i]}/"] = page(title_of(i), f'<div class="entry"><h1>{title_of(i)}</h1>{inner(i)}{sponsor}</div>')
    return Site(pages, f"{HOST}/books/", {author_site(i) for i in range(books)} if authors else set())


def repeated_author_site(books: int = 5, authors_of=(0, 1, 0, 3, 0), publishers_of=None) -> Site:
    """Labelled "Website:" / "Publisher:"; author 0 wrote books 0, 2 and 4, so the same author site is on 3 pages.

    `publishers_of` lists the publisher index of each book (default: all different); repeat one to
    show a publisher on several pages in the main content.
    """
    publishers_of = publishers_of or list(range(books))
    pages = static_pages()
    pages[f"{HOST}/books/"] = page("Books", "<h1>Books</h1>" + cards([NAMES[i] for i in range(books)]))
    for i in range(books):
        a, p = authors_of[i], publishers_of[i]
        pages[f"{HOST}/book/{NAMES[i]}/"] = page(title_of(i), (
            f'<div class="entry"><h1>{title_of(i)}</h1>'
            f'<p class="byline">Website: <a href="{author_site(a)}">{NAMES[a].replace("-", " ").title()}</a></p>'
            f'<p class="imprint">Publisher: <a href="{publisher_site(p)}">{PUBLISHERS[p].replace("-", " ").title()}</a></p></div>'))
    return Site(pages, f"{HOST}/books/", {author_site(a) for a in authors_of[:books]})


# ── a shop: a plain-list category menu on every page ─────────────────────────

def _mega_menu(count: int) -> str:
    """A menu built from a bare `ul`, with no nav/header/aside to give it away."""
    return '<ul class="mega">' + "".join(f'<li><a href="/category/c{chr(97 + c // 26)}{chr(97 + c % 26)}/">Category {c}</a></li>'
                                         for c in range(count)) + "</ul>"


def _shop_category(c: int) -> str:
    return f"{HOST}/category/c{chr(97 + c // 26)}{chr(97 + c % 26)}/"


def menu_shop_site(categories: int = 30, products: int = 8) -> Site:
    """/winners-shelf/ lists the winning products; a bigger category menu is on every page, and the
    categories sell other things whose makers must not be collected."""
    pages = static_pages()
    menu = _mega_menu(categories)
    pages[f"{HOST}/winners-shelf/"] = page("Winners", menu + "<h1>Winners</h1>" + cards([NAMES[i] for i in range(products)]))
    for i in range(products):
        pages[f"{HOST}/book/{NAMES[i]}/"] = page(title_of(i), menu + (
            f'<div class="entry"><h1>{title_of(i)}</h1><a href="{author_site(i)}">Author\'s Website</a></div>'))
    for c in range(categories):
        pages[_shop_category(c)] = page(f"Category {c}", menu + f'<h1>Category {c}</h1><ul class="stock">' + "".join(
            f'<li><a href="/item/{c}-{k}/">Item {k}</a></li>' for k in range(4)) + "</ul>")
        for k in range(4):
            pages[f"{HOST}/item/{c}-{k}/"] = page("Item", menu + (
                f'<h1>Item</h1><a href="https://maker-{c}-{k}.test/">Author\'s Website</a>'))
    return Site(pages, f"{HOST}/winners-shelf/", {author_site(i) for i in range(products)})


def menu_only_site(categories: int = 6, winners: int = 3) -> Site:
    """The category menu on every page is the only way to the books."""
    pages = static_pages()
    menu = _mega_menu(categories)
    pages[f"{HOST}/shelf/"] = page("Shelf", menu + "<h1>Pick a category</h1>")
    authors = set()
    for c in range(categories):
        slugs = [f"{NAMES[(c * winners + w) % len(NAMES)]}-{c}-{w}" for w in range(winners)]
        pages[_shop_category(c)] = page(f"Category {c}", menu + f"<h1>Category {c}</h1>" + cards(slugs))
        for slug in slugs:
            url = f"https://{slug}-books.test/"
            authors.add(url)
            pages[f"{HOST}/book/{slug}/"] = page(slug, menu + (
                f'<div class="entry"><h1>{slug}</h1><a href="{url}">Author\'s Website</a></div>'))
    return Site(pages, f"{HOST}/shelf/", authors)


# ── (g) a home page without any list ─────────────────────────────────────────

def plain_home_site() -> Site:
    pages = static_pages()
    pages[f"{HOST}/"] = page("Award", "<h1>The Award</h1><p>Welcome. Entries open in spring.</p>")
    return Site(pages, f"{HOST}/", set())


def js_shell() -> str:
    """What a plain HTTP request gets from a single-page app."""
    return '<!DOCTYPE html><html><head><title>Award</title></head><body><div id="root"></div><script src="/app.js"></script></body></html>'
