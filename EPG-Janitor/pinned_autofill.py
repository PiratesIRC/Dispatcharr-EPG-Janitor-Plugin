"""Automatic guide fill for pinned channels with no map rule. Pure: no Django, no I/O.

The pinned map (pinned_epg.py) covers only the names typed into it. A group rebuilt
from a trending list changes its names on every refresh, so this fills the rest when,
and only when, exactly one guide entry fits. Every check fails toward leaving the
channel on the guide it has:

1. The channel's current guide must be empty or on the one replaceable dummy source
   (the guide the auto channel sync sets). A channel on any other dummy source is
   reported, never written: another plugin may own that source.
2. Exact match key only (pinned_epg.match_key after a leading country code is
   removed). There is no fuzzy score.
3. Country: a channel with a country code keeps only entries from a source whose
   name carries the same code. A source with no code in its name is dropped.
4. Region: an entry whose raw name carries Pacific, West, (W) or (P) is dropped
   unless the channel name carries the same marker.
5. Listings: an entry must list at least one programme in the next 24 hours.
   Unknown listings (file too large, missing or unreadable) count as none.
6. Ties: several entries left are accepted only when every one lists the same
   programmes (start and title); the lowest id is picked. Any other tie is skipped.
   A tie is never resolved by preferring the plain name: a plain entry can be a
   placeholder while its HD twin carries the real schedule.
"""
from __future__ import annotations

import re
from collections.abc import Callable

from . import pinned_epg

# Codes read from a channel name prefix, and the spelling each one is compared as.
COUNTRY_CODES = {"CA": "CA", "UK": "UK", "GB": "UK", "US": "US", "AU": "AU", "NZ": "NZ", "PT": "PT"}

AUTO_OUTCOMES = ("auto_fill", "auto_tie_skipped", "auto_no_match", "auto_no_listings",
                 "auto_has_guide", "auto_other_dummy")

_RANK_RE = re.compile(r"^\s*\d+\s+")
_CODES = "|".join(sorted(COUNTRY_CODES))
# "CA: X", "CA | X", "(NZ) X", "CA X" or "UKUHD: X": a code (a quality word may be glued
# to it), then a separator, then more text.
_PREFIX_RE = re.compile(rf"^(?:\((?P<p>{_CODES})\)\s*|(?P<c>{_CODES})(?:FHD|UHD|HD)?\s*[:|]\s*|(?P<s>{_CODES})\s+)(?=\S)")
# Quality words written before the channel name ("UK FHD  ITV1", "HEVC FHD Sky Sports F1").
# Removed only when more text follows, so the name itself is never emptied.
_LEAD_QUALITY_RE = re.compile(r"^(?:(?:HEVC|FHD|UHD|HD|SD|4K)\s+)+(?=\S)")
# A code in a source name: not glued to a letter before it, not followed by a lower-case
# letter ("guru-USLocals" is US, "CAPITAL" is not CA).
_SOURCE_RE = re.compile(rf"(?<![A-Za-z])({_CODES})(?![a-z])")
_REGION_RE = re.compile(r"(?i)\b(pacific|west)\b|\((w|p)\)")
_REGION_WORD = {"w": "west", "p": "pacific"}


def channel_country(name: str) -> tuple[str | None, str]:
    """(country code or None, the name without its rank number and country code)."""
    text = _RANK_RE.sub("", str(name or ""), count=1).strip()
    text = _LEAD_QUALITY_RE.sub("", text, count=1)
    found = _PREFIX_RE.match(text)
    if not found:
        return None, text
    code = found.group("p") or found.group("c") or found.group("s")
    return COUNTRY_CODES[code], _LEAD_QUALITY_RE.sub("", text[found.end():].strip(), count=1)


def source_country(source_name: str) -> str | None:
    found = _SOURCE_RE.search(str(source_name or ""))
    return COUNTRY_CODES[found.group(1)] if found else None


def region_markers(name: str) -> frozenset:
    out = set()
    for word, short in _REGION_RE.findall(str(name or "")):
        out.add(word.casefold() if word else _REGION_WORD[short.casefold()])
    return frozenset(out)


def autofill_key(name: str, normalize: Callable[[str], str]) -> str:
    return pinned_epg.match_key(channel_country(name)[1], normalize)


def build_index(entries, normalize: Callable[[str], str]) -> dict:
    """{match key: [entry, ...]}. Entries are dicts with id, name, tvg_id, source_id,
    source_name. Each entry gains source_country."""
    index: dict = {}
    for entry in entries:
        key = pinned_epg.match_key(entry.get("name") or "", normalize)
        if not key:
            continue
        item = dict(entry)
        item["source_country"] = source_country(entry.get("source_name"))
        index.setdefault(key, []).append(item)
    return index


def guide_gate(channel, replace_source_id) -> str:
    """"" when auto-fill may write this channel, else the outcome that leaves it alone."""
    if channel.get("epg_id") is None:
        return ""
    if replace_source_id is not None and channel.get("epg_source_id") == replace_source_id:
        return ""
    if channel.get("epg_source_type") == "dummy":
        return "auto_other_dummy"
    return "auto_has_guide"


def candidates(channel, index, normalize) -> list:
    """Entries left after the exact key, country and region checks."""
    code, rest = channel_country(channel["name"])
    key = pinned_epg.match_key(rest, normalize)
    found = list(index.get(key, ())) if key else []
    if code is not None:
        found = [e for e in found if e.get("source_country") == code]
    markers = region_markers(channel["name"])
    return [e for e in found if region_markers(e.get("name")) <= markers]


def needed_entries(channels, index, normalize, replace_source_id) -> list:
    """Every candidate entry of every channel the gate lets through: the only entries
    whose listings must be read."""
    seen = {}
    for channel in channels:
        if guide_gate(channel, replace_source_id):
            continue
        for entry in candidates(channel, index, normalize):
            seen.setdefault(entry["id"], entry)
    return list(seen.values())


def _label(entry) -> str:
    return f"{entry.get('name') or ''} ({entry.get('source_name') or 'no source'}) [id {entry.get('id')}]"


def decide(channel, index, listings_of: Callable, normalize, replace_source_id) -> dict:
    """The auto-fill outcome for one channel: outcome, target_epg_id, target_label, detail.

    listings_of(entry) returns a tuple of (start, title) for the next 24 hours, () for
    none, or None when the listings could not be read.
    """
    row = {"outcome": "", "target_epg_id": None, "target_label": "", "detail": ""}
    gate = guide_gate(channel, replace_source_id)
    if gate:
        row["outcome"] = gate
        row["detail"] = (f"on dummy source {channel.get('epg_source_id')}, which auto-fill may not replace"
                         if gate == "auto_other_dummy" else "already has a guide")
        return row
    found = candidates(channel, index, normalize)
    if not found:
        row["outcome"] = "auto_no_match"
        row["detail"] = "no guide entry with this exact name in the auto-fill sources and country"
        return row
    live = []
    for entry in found:
        listings = listings_of(entry)
        if listings:
            live.append((entry, tuple(listings)))
    if not live:
        row["outcome"] = "auto_no_listings"
        row["detail"] = "matching entries list no programme in the next 24 hours: " + \
            ", ".join(str(e["id"]) for e in found)
        return row
    if len(live) > 1 and any(lst != live[0][1] for _, lst in live[1:]):
        row["outcome"] = "auto_tie_skipped"
        row["detail"] = "entries with this name list different programmes: " + \
            ", ".join(str(e["id"]) for e, _ in live)
        return row
    chosen = min((e for e, _ in live), key=lambda e: e["id"])
    row["outcome"] = "auto_fill"
    row["target_epg_id"] = chosen["id"]
    row["target_label"] = _label(chosen)
    if len(live) > 1:
        row["detail"] = f"{len(live)} entries list the same programmes; lowest id picked"
    return row
