"""An uploaded list: read with the desktop's own ingest.read_list, then thrown away.

The bytes and the name come from a stranger, so both are cut to size before
openpyxl or csv see them. What bounds the time and the memory is those limits
(a file at the limits takes a few seconds) and that one file is read at a time.
"""

from __future__ import annotations

import io
import logging
import re
import tempfile
import threading
import unicodedata
import zipfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote
from xml.parsers import expat

from ..ingest import ListError, ListPlan, read_list

MAX_UPLOAD = 5 * 1024 * 1024
MAX_SITES = 5_000
MAX_NAME = 120
_NAME_BYTES = 200                 # what a file system takes, with room to spare
MAX_URL = 2_000                   # longer doesn't fit a database index
UNUSABLE_SHOWN, _CELL_SHOWN = 10, 200

# CSV
MAX_LINES = 100_000
MAX_COMMAS = 600_000
# Excel: the zip, then what openpyxl would build from it
MAX_ENTRIES = 500
MAX_UNZIPPED = 30 * 1024 * 1024
MAX_CELLS = 200_000               # written in the file
MAX_GRID = 300_000                # last row x last column: openpyxl walks all of it
MAX_RANGES = 100_000              # cells under links and merges, each of which becomes an object
MAX_TEXT = 20_000_000             # characters, counting a shared string each time it is used

_TOO_BIG = "That spreadsheet is too large to read. Save only the list, as CSV, and try again. Nothing was saved."
_DAMAGED = ("{name} could not be read. It may be damaged or not really a CSV or .xlsx file. "
            "Nothing was saved.")
_CELL = re.compile(r"([A-Z]{1,3})([0-9]{1,7})")

_reading = threading.Semaphore(1)
_quiet = threading.local()


class Unusable(Exception):
    """The upload can't be used. `message` and `unusable` are for the person."""

    def __init__(self, message: str, unusable=()) -> None:
        super().__init__(message)
        self.message = message
        self.unusable = [{"line": line, "text": _text(cell)[:_CELL_SHOWN]} for line, cell in unusable[:UNUSABLE_SHOWN]]


class Busy(Exception):
    pass


# ingest logs a file it can't read with its path and traceback, which can quote
# what is in it. Not from here: the person is told instead.
logging.getLogger("author_crawler.ingest").addFilter(lambda record: not getattr(_quiet, "on", False))


def _text(value: str) -> str:
    """Without what Postgres can't hold."""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def safe_name(header: str) -> str:
    """A file name from the X-File-Name header: no path, no control characters,
    at most MAX_NAME characters, its ending kept."""
    name = unquote(header or "", errors="replace").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if not unicodedata.category(c).startswith("C")).strip().strip(".").strip()
    if not name:
        return "list.csv"
    suffix = Path(name).suffix if len(Path(name).suffix) <= 10 else ""
    stem = name[:len(name) - len(suffix)][:MAX_NAME - len(suffix)]
    while len((stem + suffix).encode("utf-8")) > _NAME_BYTES:
        stem = stem[:-1]
    return stem + suffix


def _column(letters: str) -> int:
    number = 0
    for c in letters:
        number = number * 26 + ord(c) - 64
    return number


class _Sheets:
    """Counts, over every XML part of a workbook, what openpyxl would make of it."""

    def __init__(self) -> None:
        self.cells = self.ranges = self.text = 0
        self.strings: list[int] = []        # length of each shared string
        self.uses: dict[int, int] = {}      # shared string -> cells that show it

    def part(self, data: bytes) -> None:
        row = column = 0
        last_row = last_column = 0
        inside: list[str] = []
        shared = False
        length = 0
        value: list[str] = []

        def grid(r: int, c: int) -> None:
            nonlocal last_row, last_column
            last_row, last_column = max(last_row, r), max(last_column, c)
            if last_row * last_column > MAX_GRID:
                raise Unusable(_TOO_BIG)

        def start(tag, attributes):
            nonlocal row, column, shared, length
            tag = tag.rpartition(":")[2]
            inside.append(tag)
            if tag == "row":
                number = attributes.get("r", "")
                row, column = int(number) if number.isdigit() and len(number) <= 7 else row + 1, 0
            elif tag == "c":
                found = _CELL.match(attributes.get("r", ""))
                if found:
                    r, column = int(found[2]), _column(found[1])
                else:
                    r, column = max(row, 1), column + 1
                grid(r, column)
                shared = attributes.get("t") == "s"
                value.clear()
                self.cells += 1
                if self.cells > MAX_CELLS:
                    raise Unusable(_TOO_BIG)
            elif tag in ("hyperlink", "mergeCell") and attributes.get("ref"):
                ends = _CELL.findall(attributes["ref"].replace("$", ""))
                if not ends or len(ends) != attributes["ref"].count(":") + 1:
                    raise Unusable(_TOO_BIG)  # a whole row or column
                columns, rows = [_column(c) for c, _ in ends], [int(r) for _, r in ends]
                grid(max(rows), max(columns))
                self.ranges += (max(rows) - min(rows) + 1) * (max(columns) - min(columns) + 1)
                if self.ranges > MAX_RANGES:
                    raise Unusable(_TOO_BIG)
            elif tag == "si":
                length = 0

        def end(tag):
            nonlocal shared
            tag = tag.rpartition(":")[2]
            inside.pop()
            if tag == "si":
                self.strings.append(length)
            elif tag == "c":
                if shared:
                    index = "".join(value).strip()
                    if index.isdigit() and len(index) <= 7:
                        self.uses[int(index)] = self.uses.get(int(index), 0) + 1
                shared = False

        def characters(data):
            nonlocal length
            if not inside:
                return
            if inside[-1] == "v" and shared:
                value.append(data)
            elif inside[-1] in ("t", "v", "f"):
                if "si" in inside:
                    length += len(data)
                else:
                    self.text += len(data)
                    if self.text > MAX_TEXT:
                        raise Unusable(_TOO_BIG)

        def doctype(*args):  # a workbook never has one; entities live there
            raise Unusable(_TOO_BIG)

        parser = expat.ParserCreate()
        parser.StartElementHandler, parser.EndElementHandler = start, end
        parser.CharacterDataHandler, parser.StartDoctypeDeclHandler = characters, doctype
        try:
            parser.Parse(data, True)
        except expat.ExpatError:
            pass  # not XML, or broken: openpyxl stops where this did

    def check_shared(self) -> None:
        total = self.text + sum(self.strings[i] * n for i, n in self.uses.items() if i < len(self.strings))
        if total > MAX_TEXT:
            raise Unusable(_TOO_BIG)


def _check_workbook(data: bytes, name: str) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            # zipfile gives no more than the size an entry declares, so this holds.
            if len(entries) > MAX_ENTRIES or sum(e.file_size for e in entries) > MAX_UNZIPPED:
                raise Unusable(_TOO_BIG)
            sheets = _Sheets()
            for entry in entries:
                sheets.part(archive.read(entry))
            sheets.check_shared()
    except Unusable:
        raise
    except Exception:  # not a zip, encrypted, an unknown compression or encoding
        raise Unusable(_DAMAGED.format(name=name)) from None


def _clean(plan: ListPlan) -> ListPlan:
    """What the database can hold: no NUL bytes, no address too long to index."""
    kept = []
    for site in plan.sites:
        if len(site.url) > MAX_URL or _text(site.url) != site.url or _text(site.key) != site.key:
            plan.unusable.append((0, site.url))
            continue
        site.sources = list(dict.fromkeys(
            (url if len(url) <= MAX_URL else "", _text(award)[:MAX_URL]) for url, award in
            ((_text(u), a) for u, a in site.sources)))
        kept.append(site)
    plan.sites = kept
    plan.unusable = [(line, _text(cell)[:_CELL_SHOWN]) for line, cell in plan.unusable]
    return plan


@contextmanager
def one_at_a_time():
    """Held while an uploaded file is read. Raises Busy if the others don't finish."""
    if not _reading.acquire(timeout=20):
        raise Busy
    try:
        yield
    finally:
        _reading.release()


@contextmanager
def as_file(data: bytes, name: str):
    """The upload as a file called `name` (from safe_name), gone afterwards."""
    with tempfile.TemporaryDirectory(prefix="upload-") as folder:
        path = Path(folder) / name
        path.write_bytes(data)
        yield path


def read(data: bytes, header: str) -> ListPlan:
    """The list in an upload, named by its X-File-Name header. Raises Unusable,
    or Busy if other files are being read and don't finish."""
    name = safe_name(header)
    with one_at_a_time():
        if Path(name).suffix.lower() in (".xlsx", ".xlsm"):
            _check_workbook(data, name)
        elif data.count(b"\n") + data.count(b"\r") > 2 * MAX_LINES or data.count(b",") > MAX_COMMAS:
            raise Unusable(f"{name} has far more rows or columns than a list of websites. Nothing was saved.")
        with as_file(data, name) as path:
            _quiet.on = True
            try:
                plan = read_list(path)
            except ListError as exc:
                message = exc.message.replace(str(path), name).replace("Nothing was ingested", "Nothing was saved")
                raise Unusable(message, exc.unusable) from None
            finally:
                _quiet.on = False
    plan = _clean(plan)
    if not plan.sites:
        raise Unusable(f"{name} has no usable URL. Nothing was saved.", plan.unusable)
    if len(plan.sites) > MAX_SITES:
        raise Unusable(f"{name} has {len(plan.sites):,} websites. A search takes at most {MAX_SITES:,}: "
                       "split the list and upload each part. Nothing was saved.")
    return plan
