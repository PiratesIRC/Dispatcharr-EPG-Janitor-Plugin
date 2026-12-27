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

A second pass (``decide_by_id``) runs only for a channel the name pass left without a
guide, and only against the sources named for it. It starts from the guide ID (tvg_id)
the M3U provider put on the channel. Provider IDs can be wrong (a TNT Sports channel
carried the ID of Good News TV, measured 2026-11-28), so an equal ID is never enough:
the names must also be equal, a country code on the channel must equal the country in
the ID, a country code on the entry must equal that country too, and the Pacific and
West markers must agree. A channel name with no country code takes the country of its
ID. Checks 1, 5 and 6 apply unchanged.

A US local station is confirmed by its callsign instead, because its entry is named
"WLWT-DT" and its channel "NBC 5 Cincinnati (WLWT)". The callsign in brackets must equal
the one in the guide ID and in the entry name, and the network in the channel name must
be the only network the shipped station list gives that station. The network matters:
"CW 10 (WIS)" carried the ID of WIS, an NBC station, whose second feed is the CW one
(measured 2026-12-27). Subchannels, and feeds marked Pacific or
West, are never matched.
"""
from __future__ import annotations

import re
from collections.abc import Callable

from . import pinned_epg

# Codes read from a channel name prefix, and the spelling each one is compared as.
COUNTRY_CODES = {"CA": "CA", "UK": "UK", "GB": "UK", "US": "US", "AU": "AU", "NZ": "NZ", "PT": "PT"}

AUTO_OUTCOMES = ("auto_fill", "auto_tie_skipped", "auto_no_match", "auto_no_listings",
                 "auto_has_guide", "auto_other_dummy")
# Outcomes of the name pass that the guide ID pass may improve on.
ID_PASS_OUTCOMES = ("auto_tie_skipped", "auto_no_match", "auto_no_listings")
ID_DETAIL = "matched by guide ID"
STATION_DETAIL = ID_DETAIL + ", callsign and network"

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
# The country at the end of a guide ID: "hbo.us", "TSN.1.ca2", "WLTX-DT.us_locals1@es_all".
_TVG_COUNTRY_RE = re.compile(r"(?i)\.([a-z]{2})\d*(?:_[a-z0-9]+)?(?:@.*)?$")
# "Cinemax (East)" is the plain feed. Only the form in parentheses is removed: a bare
# "East" can be part of a name ("BBC News Middle East").
_EAST_RE = re.compile(r"(?i)\(\s*east\s*\)")

# ---- local stations. All of these read upper case callsigns only.
# "(WLWT)", "(WNET-DT)" or "(WOLO   COLUMBIA, SOUTH CAROLINA)" in a channel name.
# "(WOAI D2)" names a second feed and does not match.
_BRACKET_CALLSIGN_RE = re.compile(r"\(\s*([KW][A-Z]{2,3})(?:-?(?:TV|DT|LD|CD|LP))?(?!\s+D[A-Z]*\d)(?:\s[^()]*)?\)")
# The main feed's guide ID: "WLWT-DT.us_locals1@es_all". "WLWT-DT2..." and
# "WCVB.Satellite.ca2" are other feeds and do not match.
_ID_CALLSIGN_RE = re.compile(r"^([KW][A-Z]{2,3})(?:-(?:TV|DT|LD|CD|LP))?\.(?:us|ca)\d*(?:_[a-z0-9]+)?(?:@.*)?$")
_ENTRY_CALLSIGN_RE = re.compile(r"^([KW][A-Z]{2,3})(?:-(?:TV|DT|LD|CD|LP))?$")
# A Pacific or West feed of a station. A bare "West" is a city name ("West Palm Beach").
_STATION_REGION_RE = re.compile(r"(?i)\bpacific\b|\(\s*(?:west|w|p)\s*\)")
# A main feed in the shipped station list: "WLWT-DT (NBC)".
_LIST_STATION_RE = re.compile(r"^([KW][A-Z]{2,3})(?:-(?:TV|DT|LD|CD|LP))? \(([^()]+)\)$")
# A network word in a channel name, with the spelling the station list uses.
_NETWORK_RE = re.compile(r"(?i)(?<![a-z])(ABC|CBS|NBC|FOX|CW|PBS|ION|MY|MYTV|MYNET|MYNETWORKTV|"
                         r"TELEMUNDO|UNIVISION|UNIMAS)(?![a-z])")
_NETWORK_CODES = {"MY": "MNT", "MYTV": "MNT", "MYNET": "MNT", "MYNETWORKTV": "MNT",
                  "TELEMUNDO": "TELE", "UNIVISION": "UNI", "CWPLUS": "CW"}
# Canadian callsigns, as in "CTV Toronto (CFTO)".
_CA_CALLSIGN_RE = re.compile(r"\(\s*C[A-Z]{3}\s*\)")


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
    return _choose(row, found, listings_of)


def _choose(row, found, listings_of) -> dict:
    """The listings and tie checks, shared by the name pass and the guide ID pass."""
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


# ---- the guide ID pass -----------------------------------------------------

def tvg_id_country(tvg_id) -> str | None:
    """The country code a guide ID ends with, or None when it carries none we know."""
    found = _TVG_COUNTRY_RE.search(str(tvg_id or ""))
    return COUNTRY_CODES.get(found.group(1).upper()) if found else None


def build_id_index(entries) -> dict:
    """{tvg_id: [entry, ...]}. Entries without a tvg_id are left out."""
    index: dict = {}
    for entry in entries:
        if entry.get("tvg_id"):
            index.setdefault(entry["tvg_id"], []).append(entry)
    return index


def _confirm_key(name, normalize) -> str:
    """The name reduced to letters, digits and "+", so "Drive In" equals "Drive-In"."""
    text = _EAST_RE.sub(" ", str(name or ""))
    if channel_country(text)[0] == "CA":
        text = _CA_CALLSIGN_RE.sub(" ", text)
    key = autofill_key(text, normalize)
    return "".join(c for c in key if c.isalnum() or c == "+")


def station_networks(names) -> dict:
    """{callsign: {network, ...}} for the main feeds in the shipped station list, whose
    names look like "WLWT-DT (NBC)"."""
    out: dict = {}
    for name in names:
        found = _LIST_STATION_RE.match(str(name or ""))
        if found and not found.group(2).endswith(" Feed"):
            network = found.group(2).upper()
            out.setdefault(found.group(1), set()).add(_NETWORK_CODES.get(network, network))
    return out


def bracket_callsign(name) -> str | None:
    """The one US callsign written in brackets in a channel name, else None."""
    found = set(_BRACKET_CALLSIGN_RE.findall(str(name or "")))
    return found.pop() if len(found) == 1 else None


def station_candidates(channel, id_index, networks) -> list:
    """Entries with the channel's own guide ID, confirmed by callsign and network."""
    callsign = bracket_callsign(channel["name"])
    id_station = _ID_CALLSIGN_RE.match(str(channel.get("tvg_id") or ""))
    if callsign is None or not id_station or id_station.group(1) != callsign:
        return []
    code, rest = channel_country(channel["name"])
    if code not in (None, "US") or _STATION_REGION_RE.search(rest):
        return []
    named = {_NETWORK_CODES.get(n.upper(), n.upper())
             for n in _NETWORK_RE.findall(_BRACKET_CALLSIGN_RE.sub(" ", rest))}
    if len(named) != 1 or networks.get(callsign) != named:
        return []
    return [e for e in id_index.get(channel["tvg_id"], ())
            if (found := _ENTRY_CALLSIGN_RE.match(str(e.get("name") or ""))) and found.group(1) == callsign]


def id_candidates(channel, id_index, normalize) -> list:
    """Entries with the channel's own guide ID whose name confirms it."""
    tvg_id = channel.get("tvg_id")
    found = id_index.get(tvg_id, ()) if tvg_id else ()
    if not found:
        return []
    code = channel_country(channel["name"])[0]
    id_code = tvg_id_country(tvg_id)
    if code is not None and id_code != code:
        return []
    key = _confirm_key(channel["name"], normalize)
    markers = region_markers(channel["name"])
    return [e for e in found if key and _confirm_key(e.get("name"), normalize) == key
            and channel_country(e.get("name"))[0] in (None, id_code)
            and region_markers(e.get("name")) == markers]


def needed_id_entries(channels, id_index, normalize, replace_source_id, networks=None) -> list:
    """Every entry whose listings the guide ID pass must read."""
    return [entry for channel in channels if not guide_gate(channel, replace_source_id)
            for entry in (id_candidates(channel, id_index, normalize)
                          or station_candidates(channel, id_index, networks or {}))]


def decide_by_id(channel, id_index, listings_of: Callable, normalize, replace_source_id, networks=None) -> dict:
    """The guide ID outcome for one channel, in the same form as ``decide``.

    networks is the result of ``station_networks``; without it no local station is matched
    by its callsign."""
    row = {"outcome": "", "target_epg_id": None, "target_label": "", "detail": ""}
    gate = guide_gate(channel, replace_source_id)
    if gate:
        row["outcome"] = gate
        return row
    how = ID_DETAIL
    found = id_candidates(channel, id_index, normalize)
    if not found:
        how = STATION_DETAIL
        found = station_candidates(channel, id_index, networks or {})
    if not found:
        row["outcome"] = "auto_no_match"
        row["detail"] = "no guide entry with this channel's guide ID and name in the guide ID sources"
        return row
    _choose(row, found, listings_of)
    if row["outcome"] == "auto_fill":
        row["detail"] = "; ".join(part for part in (how, row["detail"]) if part)
    return row
