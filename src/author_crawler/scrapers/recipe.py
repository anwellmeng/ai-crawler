"""Scraper recipes: a JSON description of how to walk one award website.

A recipe says where to start (seeds), how to get from listing pages to detail
pages (layers) and which link on the last pages is the author's website
(extract). The engine (`engine.py`) runs any recipe; nothing here touches the
network.

Validation is strict on purpose. A recipe is meant to be written by a person or
a program and then run unattended over thousands of pages, so a typo such as
``"url_regx"`` must fail loudly instead of silently selecting every link.
Every error is a `RecipeError` whose message starts with the path of the bad
field, e.g. ``layers[0].follow[1].type: unknown rule type 'foo'``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import soupsieve

from ..utils import page_key

RULE_TYPES = ("link_text", "label", "css", "wraps_img", "url", "first_external")
PAGINATION_TYPES = ("none", "path", "query", "next")
FETCHERS = ("requests", "browser")

DEFAULT_CONCURRENCY = 5
DEFAULT_MAX_PAGES = 200

_TEMPLATE_VAR = re.compile(r"\{(\w+)\}")


class RecipeError(ValueError):
    """The recipe is invalid. The message names the offending field."""


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Rule:
    """One way of selecting anchors. Only the fields of its `type` are used."""

    type: str
    scope: str | None = None
    url_regex: str | None = None
    exclude_regex: str | None = None
    exclude_urls: tuple[str, ...] = ()
    text: str | None = None          # link_text
    match: str = "exact"             # link_text: "exact" | "contains"
    label: str | None = None         # label
    selector: str | None = None      # css


@dataclass(frozen=True)
class Pagination:
    type: str = "none"
    template: str | None = None      # path
    param: str | None = None         # query
    start: int = 1
    step: int = 1
    extra: tuple[tuple[str, str], ...] = ()
    first_bare: bool = False
    rule: Rule | None = None         # next


@dataclass(frozen=True)
class Layer:
    follow: tuple[Rule, ...]
    pagination: Pagination = field(default_factory=Pagination)
    max_pages: int = DEFAULT_MAX_PAGES


@dataclass(frozen=True)
class Extract:
    per_page: str
    rules: tuple[Rule, ...]
    pagination: Pagination = field(default_factory=Pagination)  # only with per_page "many"
    max_pages: int = DEFAULT_MAX_PAGES
    skip_publishers_authors: str | None = None  # CSS for author names; only with per_page "one"


@dataclass(frozen=True)
class Var:
    """A template variable: an inclusive integer range or a list of values."""

    range: tuple[int, int] | None = None
    values: tuple[str, ...] | None = None
    format: str | None = None        # "ordinal" (ranges only)


@dataclass(frozen=True)
class Seeds:
    """Exactly one of `urls`, `template` (with `vars`) or `input`."""

    urls: tuple[str, ...] | None = None
    template: str | None = None
    vars: tuple[tuple[str, Var], ...] = ()
    input: bool = False


@dataclass(frozen=True)
class Recipe:
    name: str
    site: str
    seeds: Seeds
    extract: Extract
    layers: tuple[Layer, ...] = ()
    fetcher: str = "requests"
    concurrency: int = DEFAULT_CONCURRENCY
    delay: float = 0.0
    discovery: dict[str, Any] | None = None


def ordinal(n: int) -> str:
    """19 -> "19th" (11, 12 and 13 take "th")."""
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def var_values(var: Var) -> list[str]:
    """The values a template variable takes, in order (a range counts down if it ends lower)."""
    if var.range is None:
        return list(var.values or ())
    first, last = var.range
    step = 1 if last >= first else -1
    return [ordinal(n) if var.format == "ordinal" else str(n) for n in range(first, last + step, step)]


# ── Loading and validation ────────────────────────────────────────────────────

def load_recipe(source: str | Path | dict) -> Recipe:
    """Read and validate a recipe from a JSON file path or an already parsed dict."""
    if isinstance(source, dict):
        return _parse_recipe(source)
    path = Path(source)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RecipeError(f"{path}: cannot read recipe ({exc.strerror or exc})") from exc
    except ValueError as exc:
        raise RecipeError(f"{path}: not valid JSON ({exc})") from exc
    try:
        return _parse_recipe(data)
    except RecipeError as exc:
        raise RecipeError(f"{path.name}: {exc}") from exc


def _fail(where: str, message: str) -> RecipeError:
    return RecipeError(f"{where}: {message}" if where else message)


def _join(where: str, key: str) -> str:
    return f"{where}.{key}" if where else key


def _object(value: Any, where: str, allowed: set[str], required: set[str] = frozenset()) -> dict:
    """A dict whose keys are all in `allowed` and include everything in `required`."""
    if not isinstance(value, dict):
        raise _fail(where, "must be an object")
    for key in value:
        if key not in allowed:
            raise _fail(_join(where, str(key)), f"unknown key (allowed: {', '.join(sorted(allowed))})")
    for key in sorted(required):
        if key not in value:
            raise _fail(_join(where, key), "is required")
    return value


def _string(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(where, "must be a non-empty string")
    return value


def _int(value: Any, where: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(where, "must be an integer")
    if minimum is not None and value < minimum:
        raise _fail(where, f"must be at least {minimum}")
    return value


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise _fail(where, "must be true or false")
    return value


def _http_url(value: Any, where: str) -> str:
    text = _string(value, where)
    if not re.match(r"https?://[^/\s]+", text, re.IGNORECASE):
        raise _fail(where, f"must be an http(s) URL, got {text!r}")
    return text


def _regex(value: Any, where: str) -> str:
    text = _string(value, where)
    try:
        re.compile(text)
    except re.error as exc:
        raise _fail(where, f"bad regular expression {text!r} ({exc})") from exc
    return text


def _css(value: Any, where: str) -> str:
    text = _string(value, where)
    try:
        soupsieve.compile(text)
    except Exception as exc:  # soupsieve raises SelectorSyntaxError and friends
        raise _fail(where, f"bad CSS selector {text!r} ({exc})") from exc
    return text


def _parse_recipe(data: Any) -> Recipe:
    top = _object(
        data, "",
        {"name", "site", "fetcher", "concurrency", "delay", "seeds", "layers", "extract", "discovery"},
        {"name", "site", "seeds", "extract"},
    )
    name = _string(top["name"], "name")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise _fail("name", f"may only contain letters, digits, '_' and '-', got {name!r}")
    fetcher = top.get("fetcher", "requests")
    if fetcher not in FETCHERS:
        raise _fail("fetcher", f"must be one of {', '.join(FETCHERS)}, got {fetcher!r}")
    delay = top.get("delay", 0.0)
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay < 0:
        raise _fail("delay", "must be a number of seconds, 0 or more")
    layers_data = top.get("layers", [])
    if not isinstance(layers_data, list):
        raise _fail("layers", "must be a list")
    discovery = top.get("discovery")
    if discovery is not None and not isinstance(discovery, dict):
        raise _fail("discovery", "must be an object")
    return Recipe(
        name=name,
        site=_http_url(top["site"], "site"),
        fetcher=fetcher,
        concurrency=_int(top.get("concurrency", DEFAULT_CONCURRENCY), "concurrency", 1),
        delay=float(delay),
        seeds=_parse_seeds(top["seeds"]),
        layers=tuple(_parse_layer(item, f"layers[{i}]") for i, item in enumerate(layers_data)),
        extract=_parse_extract(top["extract"]),
        discovery=discovery,
    )


def _parse_rule(data: Any, where: str, *, allow_first_external: bool) -> Rule:
    common = {"type", "scope", "url_regex", "exclude_regex", "exclude_urls"}
    if not isinstance(data, dict):
        raise _fail(where, "must be an object")
    rule_type = data.get("type")
    if rule_type is None:
        raise _fail(_join(where, "type"), "is required")
    if rule_type not in RULE_TYPES:
        raise _fail(_join(where, "type"), f"unknown rule type {rule_type!r} (known: {', '.join(RULE_TYPES)})")
    if rule_type == "first_external" and not allow_first_external:
        raise _fail(_join(where, "type"), "first_external can only be used in extract, not in follow or pagination")
    own = {"link_text": {"text", "match"}, "label": {"label"}, "css": {"selector"}}.get(rule_type, set())
    required = {"link_text": {"text"}, "label": {"label"}, "css": {"selector"}}.get(rule_type, set())
    _object(data, where, common | own, required)

    exclude_urls = data.get("exclude_urls", [])
    if not isinstance(exclude_urls, list):
        raise _fail(_join(where, "exclude_urls"), "must be a list of URLs")
    for i, url in enumerate(exclude_urls):
        item = f"{where}.exclude_urls[{i}]"
        _http_url(url, item)
        try:
            page_key(url)
        except ValueError as exc:
            raise _fail(item, f"malformed URL ({exc})") from exc

    match = data.get("match", "exact")
    if match not in ("exact", "contains"):
        raise _fail(_join(where, "match"), f"must be 'exact' or 'contains', got {match!r}")
    optional = lambda key, check: check(data[key], _join(where, key)) if key in data else None  # noqa: E731
    return Rule(
        type=rule_type,
        scope=optional("scope", _css),
        url_regex=optional("url_regex", _regex),
        exclude_regex=optional("exclude_regex", _regex),
        exclude_urls=tuple(exclude_urls),
        text=optional("text", _string),
        match=match,
        label=optional("label", _string),
        selector=optional("selector", _css),
    )


def _parse_rules(data: Any, where: str, *, allow_first_external: bool) -> tuple[Rule, ...]:
    """A rule, or a non-empty list of rules (their union)."""
    if isinstance(data, list):
        if not data:
            raise _fail(where, "must not be an empty list")
        return tuple(
            _parse_rule(item, f"{where}[{i}]", allow_first_external=allow_first_external)
            for i, item in enumerate(data)
        )
    return (_parse_rule(data, where, allow_first_external=allow_first_external),)


def _parse_pagination(data: Any, where: str) -> Pagination:
    if not isinstance(data, dict):
        raise _fail(where, "must be an object")
    kind = data.get("type")
    if kind is None:
        raise _fail(_join(where, "type"), "is required")
    if kind not in PAGINATION_TYPES:
        raise _fail(_join(where, "type"), f"unknown pagination type {kind!r} (known: {', '.join(PAGINATION_TYPES)})")
    if kind == "none":
        _object(data, where, {"type"})
        return Pagination()
    if kind == "path":
        _object(data, where, {"type", "template"}, {"template"})
        template = _string(data["template"], _join(where, "template"))
        found = _TEMPLATE_VAR.findall(template)
        if "url" not in found or "n" not in found or set(found) - {"url", "n"}:
            raise _fail(_join(where, "template"), "must contain {url} and {n} and no other {placeholders}")
        return Pagination(type="path", template=template)
    if kind == "query":
        _object(data, where, {"type", "param", "start", "step", "extra", "first_bare"}, {"param"})
        extra = data.get("extra", {})
        if not isinstance(extra, dict) or not all(isinstance(v, str) for v in extra.values()):
            raise _fail(_join(where, "extra"), "must be an object of string values")
        return Pagination(
            type="query",
            param=_string(data["param"], _join(where, "param")),
            start=_int(data.get("start", 1), _join(where, "start")),
            step=_int(data.get("step", 1), _join(where, "step"), 1),
            extra=tuple(extra.items()),
            first_bare=_bool(data.get("first_bare", False), _join(where, "first_bare")),
        )
    _object(data, where, {"type", "rule"}, {"rule"})
    rule = _parse_rule(data["rule"], _join(where, "rule"), allow_first_external=False)
    return Pagination(type="next", rule=rule)


def _parse_layer(data: Any, where: str) -> Layer:
    _object(data, where, {"pagination", "follow", "max_pages"}, {"follow"})
    return Layer(
        follow=_parse_rules(data["follow"], _join(where, "follow"), allow_first_external=False),
        pagination=_parse_pagination(data["pagination"], _join(where, "pagination"))
        if "pagination" in data else Pagination(),
        max_pages=_int(data.get("max_pages", DEFAULT_MAX_PAGES), _join(where, "max_pages"), 1),
    )


def _parse_extract(data: Any) -> Extract:
    _object(data, "extract", {"per_page", "rule", "pagination", "max_pages", "skip_publishers"}, {"per_page", "rule"})
    per_page = data["per_page"]
    if per_page not in ("one", "many"):
        raise _fail("extract.per_page", f"must be 'one' or 'many', got {per_page!r}")
    if per_page == "one":
        for key in ("pagination", "max_pages"):
            if key in data:
                raise _fail(f"extract.{key}", "only goes with per_page 'many' (a one-author page is not a list to page through)")
    authors = None
    if "skip_publishers" in data:
        if per_page != "one":
            raise _fail("extract.skip_publishers", "only goes with per_page 'one' (it needs each page's author names)")
        block = _object(data["skip_publishers"], "extract.skip_publishers", {"authors"}, {"authors"})
        authors = _css(block["authors"], "extract.skip_publishers.authors")
    return Extract(
        per_page=per_page,
        rules=_parse_rules(data["rule"], "extract.rule", allow_first_external=True),
        pagination=_parse_pagination(data["pagination"], "extract.pagination") if "pagination" in data else Pagination(),
        max_pages=_int(data.get("max_pages", DEFAULT_MAX_PAGES), "extract.max_pages", 1),
        skip_publishers_authors=authors,
    )


def _parse_var(data: Any, where: str) -> Var:
    _object(data, where, {"range", "values", "format"})
    if ("range" in data) == ("values" in data):
        raise _fail(where, "needs exactly one of 'range' or 'values'")
    fmt = data.get("format")
    if fmt is not None and fmt != "ordinal":
        raise _fail(_join(where, "format"), f"unknown format {fmt!r} (known: ordinal)")
    if "range" in data:
        bounds = data["range"]
        if not isinstance(bounds, list) or len(bounds) != 2:
            raise _fail(_join(where, "range"), "must be a list of two integers [first, last]")
        return Var(range=(_int(bounds[0], f"{where}.range[0]"), _int(bounds[1], f"{where}.range[1]")), format=fmt)
    values = data["values"]
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and v for v in values):
        raise _fail(_join(where, "values"), "must be a non-empty list of non-empty strings")
    if fmt is not None:
        raise _fail(_join(where, "format"), "only applies to a 'range'")
    return Var(values=tuple(values))


def _parse_seeds(data: Any) -> Seeds:
    allowed = {"urls", "template", "vars", "input"}
    _object(data, "seeds", allowed)
    forms = [key for key in ("urls", "template", "input") if key in data]
    if len(forms) != 1:
        found = ", ".join(forms) if forms else "none"
        raise _fail("seeds", f"needs exactly one of 'urls', 'template' or 'input' (found: {found})")
    if forms[0] == "urls":
        if "vars" in data:
            raise _fail("seeds.vars", "only goes with 'template'")
        urls = data["urls"]
        if not isinstance(urls, list) or not urls:
            raise _fail("seeds.urls", "must be a non-empty list of URLs")
        return Seeds(urls=tuple(_http_url(u, f"seeds.urls[{i}]") for i, u in enumerate(urls)))
    if forms[0] == "input":
        if "vars" in data:
            raise _fail("seeds.vars", "only goes with 'template'")
        if data["input"] is not True:
            raise _fail("seeds.input", "must be true")
        return Seeds(input=True)
    return _parse_template_seeds(data)


def _parse_template_seeds(data: dict) -> Seeds:
    template = _string(data["template"], "seeds.template")
    if not re.match(r"https?://", template, re.IGNORECASE):
        raise _fail("seeds.template", "must start with http:// or https://")
    var_data = data.get("vars")
    if not isinstance(var_data, dict) or not var_data:
        raise _fail("seeds.vars", "is required with 'template' and must be an object")
    in_template = list(dict.fromkeys(_TEMPLATE_VAR.findall(template)))  # first-appearance order
    for name in in_template:
        if name not in var_data:
            raise _fail("seeds.vars", f"template uses {{{name}}} but there is no variable {name!r}")
    for name in var_data:
        if name not in in_template:
            raise _fail(f"seeds.vars.{name}", f"is not used in the template (placeholders: {', '.join(in_template) or 'none'})")
    ordered = tuple((name, _parse_var(var_data[name], f"seeds.vars.{name}")) for name in in_template)
    return Seeds(template=template, vars=ordered)


# ── Saving ────────────────────────────────────────────────────────────────────

def _rule_to_dict(rule: Rule) -> dict:
    out: dict[str, Any] = {"type": rule.type}
    if rule.text is not None:
        out["text"] = rule.text
        if rule.match != "exact":
            out["match"] = rule.match
    if rule.label is not None:
        out["label"] = rule.label
    if rule.selector is not None:
        out["selector"] = rule.selector
    for key in ("scope", "url_regex", "exclude_regex"):
        if getattr(rule, key) is not None:
            out[key] = getattr(rule, key)
    if rule.exclude_urls:
        out["exclude_urls"] = list(rule.exclude_urls)
    return out


def _rules_to_json(rules: tuple[Rule, ...]) -> dict | list[dict]:
    dicts = [_rule_to_dict(r) for r in rules]
    return dicts[0] if len(dicts) == 1 else dicts


def _pagination_to_dict(p: Pagination, ) -> dict:
    if p.type == "path":
        return {"type": "path", "template": p.template}
    if p.type == "query":
        out: dict[str, Any] = {"type": "query", "param": p.param, "start": p.start, "step": p.step}
        if p.extra:
            out["extra"] = dict(p.extra)
        if p.first_bare:
            out["first_bare"] = True
        return out
    if p.type == "next":
        return {"type": "next", "rule": _rule_to_dict(p.rule)}
    return {"type": "none"}


def _var_to_dict(var: Var) -> dict:
    out: dict[str, Any] = {"range": list(var.range)} if var.range else {"values": list(var.values or ())}
    if var.format:
        out["format"] = var.format
    return out


def _seeds_to_dict(seeds: Seeds) -> dict:
    if seeds.urls is not None:
        return {"urls": list(seeds.urls)}
    if seeds.template is not None:
        return {"template": seeds.template, "vars": {name: _var_to_dict(v) for name, v in seeds.vars}}
    return {"input": True}


def _extract_to_dict(extract: Extract) -> dict:
    out: dict[str, Any] = {"per_page": extract.per_page, "rule": _rules_to_json(extract.rules)}
    if extract.pagination.type != "none":
        out["pagination"] = _pagination_to_dict(extract.pagination)
        out["max_pages"] = extract.max_pages
    if extract.skip_publishers_authors is not None:
        out["skip_publishers"] = {"authors": extract.skip_publishers_authors}
    return out


def recipe_to_dict(recipe: Recipe) -> dict:
    """The JSON form of `recipe`. `load_recipe(recipe_to_dict(r)) == r`."""
    out: dict[str, Any] = {
        "name": recipe.name,
        "site": recipe.site,
        "fetcher": recipe.fetcher,
        "concurrency": recipe.concurrency,
        "delay": recipe.delay,
        "seeds": _seeds_to_dict(recipe.seeds),
        "layers": [
            {
                "pagination": _pagination_to_dict(layer.pagination),
                "follow": _rules_to_json(layer.follow),
                "max_pages": layer.max_pages,
            }
            for layer in recipe.layers
        ],
        "extract": _extract_to_dict(recipe.extract),
    }
    if recipe.discovery is not None:
        out["discovery"] = recipe.discovery
    return out


def save_recipe(recipe: Recipe, path: str | Path) -> None:
    """Write `recipe` as pretty JSON (indent 2, trailing newline), creating parent folders."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(recipe_to_dict(recipe), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
