"""Read the next 24 hours of programmes for a few guide entries from a cached XMLTV file.

Dispatcharr stores programmes in its database only for guide entries assigned to a
channel, so an unassigned candidate can be judged only from the source's cached file.
Those files can be several gigabytes (two guru files measured 3.2 and 3.4 GB on
2026-11-28), so a file over ``max_bytes`` is never read and its entries count as
"listings unknown", which the auto-fill treats as no listings.

A parse keeps only the requested channels and only programmes ending after the parse
time, and the result is cached per file version (path, size, modification time), so a
second refresh against an unchanged file reads nothing. Stdlib only.
"""
from __future__ import annotations

import gzip
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

WINDOW = timedelta(hours=24)
YIELD_EVERY = 5000  # elements between pauses, so a gevent worker is never held


def parse_xmltv_time(text: str) -> datetime | None:
    """"20261128170000 +0000" (offset optional) as an aware UTC datetime, or None when
    the text is not a date or the offset moves it outside the years Python can hold."""
    text = str(text or "").strip()
    try:
        base = datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    rest = text[14:].strip()
    if len(rest) == 5 and rest[0] in "+-" and rest[1:].isdigit():
        offset = timedelta(hours=int(rest[1:3]), minutes=int(rest[3:5]))
        try:
            base = base - offset if rest[0] == "+" else base + offset
        except OverflowError:
            return None
    return base


def _open(path):
    with open(path, "rb") as head:
        magic = head.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


def _parse(path: str, tvg_ids: frozenset, since: datetime) -> dict:
    """{tvg_id: [(start, stop, title), ...]} for programmes ending after ``since``."""
    found: dict = {t: [] for t in tvg_ids}
    count = 0
    with _open(path) as handle:
        for _, element in ET.iterparse(handle, events=("end",)):
            count += 1
            if count % YIELD_EVERY == 0:
                time.sleep(0)
            if element.tag == "programme":
                channel = element.get("channel")
                if channel in found:
                    start = parse_xmltv_time(element.get("start"))
                    stop = parse_xmltv_time(element.get("stop"))
                    if start is not None and stop is not None and stop > since:
                        title = (element.findtext("title") or "").strip()
                        found[channel].append((start, stop, title))
                element.clear()
            elif element.tag == "channel":
                element.clear()
    return found


class ListingsReader:
    """One per process. ``listings`` never raises."""

    def __init__(self, max_bytes: int, logger):
        self.max_bytes = max_bytes
        self.logger = logger
        self._cache: dict = {}  # path -> (version, tvg_ids, parse time, parsed)

    def listings(self, path: str, tvg_ids, now: datetime):
        """{tvg_id: ((start "YYYYmmddHHMMSS" UTC, title), ...)} for programmes overlapping
        [now, now + 24 h], sorted by start; () for a requested id with none. None when
        the file is missing, too large or unreadable."""
        wanted = frozenset(t for t in tvg_ids if t)
        try:
            stat = os.stat(path)
        except OSError as exc:
            self.logger.warning(f"Guide file {path} cannot be read ({exc}); its entries are not used")
            return None
        if stat.st_size > self.max_bytes:
            self.logger.warning(
                f"Guide file {path} is {stat.st_size // 1_000_000} MB, over the "
                f"{self.max_bytes // 1_000_000} MB auto-fill limit; its entries are not used")
            return None
        version = (stat.st_size, stat.st_mtime_ns)
        cached = self._cache.get(path)
        if cached and cached[0] == version and wanted <= cached[1] and cached[2] <= now:
            parsed = cached[3]
        else:
            ids = wanted | (cached[1] if cached and cached[0] == version else frozenset())
            try:
                parsed = _parse(path, ids, now)
            except Exception as exc:
                # A damaged file fails in many ways (zlib.error, EOFError, ParseError, LookupError
                # for an unknown encoding), and none of them may stop the run for the other sources.
                self.logger.warning(f"Guide file {path} could not be parsed "
                                    f"({type(exc).__name__}: {exc}); its entries are not used")
                return None
            self._cache[path] = (version, ids, now, parsed)
        end = now + WINDOW
        out = {}
        for tvg_id in wanted:
            items = sorted((s, t) for s, e, t in parsed.get(tvg_id, ()) if e > now and s < end)
            out[tvg_id] = tuple((s.strftime("%Y%m%d%H%M%S"), t) for s, t in items)
        return out
