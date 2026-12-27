"""Automatic guide fill for pinned channels that have no map rule (Phase 2 of the Hot plan).

Why it exists: channel group Hot (2008) is rebuilt from a trending M3U list on every refresh,
so a hand-written pinned map cannot keep up with its names. The auto-fill gives a regular
channel (not an event, not a 24/7 loop) a real guide when exactly one guide entry fits,
and leaves the channel on its dummy guide otherwise.

Every rule here fails toward "leave the channel alone": an exact match key only, a country
check before the tie rule, a tie accepted only when every tied entry lists the same
programmes, no Pacific or West feed unless the channel says so, at least one programme
ending after now, and only a channel whose guide is empty or the one replaceable dummy
source. Never resolve a tie by preferring the plain name: the plain Sky Sports F1 entry
carried only a placeholder while its HD twin carried the real schedule (measured 2026-11-27).

The pure rules in pinned_autofill.py are tested with plain dicts; guide_listings.py is tested
against small XMLTV files written to a temporary folder.
"""
import gzip
import importlib
import json
import logging
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from conftest import build_bare_plugin

NOW = datetime(2026, 11, 28, 19, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="session")
def auto(plugin_module):
    return importlib.import_module(plugin_module.__name__ + ".pinned_autofill")


@pytest.fixture(scope="session")
def listings_mod(plugin_module):
    return importlib.import_module(plugin_module.__name__ + ".guide_listings")


@pytest.fixture(scope="session")
def normalize(plugin_module):
    fuzzy = importlib.import_module(plugin_module.__name__ + ".fuzzy_matcher")
    pinned = importlib.import_module(plugin_module.__name__ + ".pinned_epg")
    matcher = fuzzy.FuzzyMatcher(plugin_dir=None)
    return lambda name: matcher.normalize_name(name, **pinned.MATCH_FLAGS)


SHOW = (("11-28 17:00", "Live: College Football"), ("11-28 20:30", "SportsCentre"))
OTHER = (("11-28 17:00", "Placeholder: in HD on 507"),)


def _entry(eid, name, source_id, source_name, tvg_id=None):
    return {"id": eid, "name": name, "tvg_id": tvg_id or f"t{eid}",
            "source_id": source_id, "source_name": source_name}


def _chan(cid, name, epg_id=None, source_id=None, source_type=None, tvg_id=""):
    return {"id": cid, "name": name, "epg_id": epg_id, "epg_label": "", "tvg_id": tvg_id,
            "epg_source_id": source_id, "epg_source_type": source_type}


def _decide(auto, normalize, channel, entries, listings, replace_source: int | None = 50):
    index = auto.build_index(entries, normalize)
    return auto.decide(channel, index, lambda e: listings.get(e["id"]), normalize,
                       replace_source_id=replace_source)


# --------------------------------------------------------------------------- #
# Country prefix
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name, code, rest", [
    ("CA TSN1 (FHD) (D)", "CA", "TSN1 (FHD) (D)"),
    ("CA: TSN 4", "CA", "TSN 4"),
    ("UK: Sky Sports F1", "UK", "Sky Sports F1"),
    ("(NZ) SKY Sport 1 (D)", "NZ", "SKY Sport 1 (D)"),
    ("PT: SPORT TV 5 FHD", "PT", "SPORT TV 5 FHD"),
    ("12 CA CP24 (P)", "CA", "CP24 (P)"),
    ("GB: BBC One", "UK", "BBC One"),
    ("UK FHD  ITV1", "UK", "ITV1"),
    ("UKUHD: Sky Sports F1 UHD", "UK", "Sky Sports F1 UHD"),
    ("UK FHD  Sky Sports Premier League FHD", "UK", "Sky Sports Premier League FHD"),
])
def test_an_allowlisted_country_code_is_read_with_or_without_a_colon(auto, name, code, rest):
    assert auto.channel_country(name) == (code, rest)


@pytest.mark.parametrize("name", ["CNN International", "TSN 3", "USA Network", "CAPITAL TV", "CA", "UK:"])
def test_a_first_word_that_is_not_a_country_code_is_left_alone(auto, name):
    code, rest = auto.channel_country(name)
    assert code is None
    assert rest == name.strip()


def test_leading_quality_words_are_removed_only_when_a_name_follows(auto):
    assert auto.channel_country("HEVC FHD Sky Sports F1") == (None, "Sky Sports F1")
    assert auto.channel_country("HD") == (None, "HD")
    assert auto.channel_country("HDNet Movies") == (None, "HDNet Movies")


def test_the_prefix_without_a_colon_now_reaches_the_plain_channel_key(auto, normalize):
    assert auto.autofill_key("CA TSN1 (FHD) (D)", normalize) == auto.autofill_key("TSN 1", normalize)
    assert auto.autofill_key("CA TSN1 (HD) (D)", normalize) == "tsn 1"


@pytest.mark.parametrize("source_name, code", [
    ("epgshare-CA", "CA"), ("guru-UK", "UK"), ("guru-US", "US"), ("guru-USLocals", "US"),
    ("epg.pw-GB", "UK"), ("ipt", None), ("ECM Managed Dummy", None), ("Plex", None),
])
def test_the_source_country_is_read_from_its_name(auto, source_name, code):
    assert auto.source_country(source_name) == code


# --------------------------------------------------------------------------- #
# The decision for one channel
# --------------------------------------------------------------------------- #

def test_a_unique_exact_entry_with_listings_is_filled(auto, normalize):
    row = _decide(auto, normalize, _chan(1, "CA: Sportsnet Ontario", 7, 50, "dummy"),
                  [_entry(422956, "Sportsnet Ontario", 51, "epgshare-CA")], {422956: SHOW})
    assert row["outcome"] == "auto_fill"
    assert row["target_epg_id"] == 422956


def test_an_identical_tie_is_accepted_and_picks_the_lowest_id(auto, normalize):
    entries = [_entry(423077, "TSN 3 HD", 51, "epgshare-CA"), _entry(422510, "TSN 3", 51, "epgshare-CA")]
    row = _decide(auto, normalize, _chan(1, "CA: TSN 3", None), entries, {422510: SHOW, 423077: SHOW})
    assert row["outcome"] == "auto_fill"
    assert row["target_epg_id"] == 422510


def test_a_tie_with_one_placeholder_entry_is_skipped(auto, normalize):
    entries = [_entry(205797, "Sky Sports F1", 35, "guru-UK"), _entry(205798, "Sky Sports F1 HD", 35, "guru-UK")]
    row = _decide(auto, normalize, _chan(1, "UK: Sky Sports F1"), entries, {205797: OTHER, 205798: SHOW})
    assert row["outcome"] == "auto_tie_skipped"
    assert row["target_epg_id"] is None


def test_the_country_check_runs_before_the_tie_rule(auto, normalize):
    entries = [_entry(422503, "CNN HD", 51, "epgshare-CA"), _entry(205900, "CNN", 35, "guru-UK"),
               _entry(205901, "CNN HD", 35, "guru-UK")]
    row = _decide(auto, normalize, _chan(1, "CA: CNN"), entries,
                  {422503: SHOW, 205900: OTHER, 205901: OTHER})
    assert row["outcome"] == "auto_fill"
    assert row["target_epg_id"] == 422503


def test_a_source_with_no_country_is_dropped_for_a_channel_with_one(auto, normalize):
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1"), [_entry(9, "TSN 1", 48, "ipt")], {9: SHOW})
    assert row["outcome"] == "auto_no_match"


def test_a_pacific_or_west_feed_is_refused_unless_the_channel_says_so(auto, normalize):
    entries = [_entry(1, "HBO (W)", 34, "guru-US")]
    assert _decide(auto, normalize, _chan(1, "US: HBO"), entries, {1: SHOW})["outcome"] == "auto_no_match"
    entries = [_entry(2, "HBO Pacific", 34, "guru-US")]
    assert _decide(auto, normalize, _chan(1, "US: HBO Pacific"), entries, {2: SHOW})["outcome"] == "auto_fill"


def test_an_entry_with_no_programme_after_now_is_not_used(auto, normalize):
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1"),
                  [_entry(422869, "TSN 1", 51, "epgshare-CA")], {422869: ()})
    assert row["outcome"] == "auto_no_listings"


def test_an_entry_whose_listings_could_not_be_read_is_not_used(auto, normalize):
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1"),
                  [_entry(422869, "TSN 1", 51, "epgshare-CA")], {})
    assert row["outcome"] == "auto_no_listings"


def test_a_near_name_does_not_match(auto, normalize):
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1 Extra"),
                  [_entry(422869, "TSN 1", 51, "epgshare-CA")], {422869: SHOW})
    assert row["outcome"] == "auto_no_match"


def test_a_channel_on_the_replaceable_dummy_or_no_guide_is_eligible(auto, normalize):
    entries = [_entry(422869, "TSN 1", 51, "epgshare-CA")]
    for chan in (_chan(1, "CA: TSN 1"), _chan(1, "CA: TSN 1", 77, 50, "dummy")):
        assert _decide(auto, normalize, chan, entries, {422869: SHOW})["outcome"] == "auto_fill"


def test_a_channel_on_another_dummy_source_is_never_touched(auto, normalize):
    # Source 18 is Event Channel Managarr's managed dummy: it must never be overwritten.
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1", 88, 18, "dummy"),
                  [_entry(422869, "TSN 1", 51, "epgshare-CA")], {422869: SHOW})
    assert row["outcome"] == "auto_other_dummy"
    assert row["target_epg_id"] is None


def test_a_channel_with_a_real_guide_is_left_alone(auto, normalize):
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1", 5, 35, "xmltv"),
                  [_entry(422869, "TSN 1", 51, "epgshare-CA")], {422869: SHOW})
    assert row["outcome"] == "auto_has_guide"


def test_with_no_replaceable_dummy_only_channels_without_a_guide_are_eligible(auto, normalize):
    entries = [_entry(422869, "TSN 1", 51, "epgshare-CA")]
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1", 77, 50, "dummy"), entries, {422869: SHOW},
                  replace_source=None)
    assert row["outcome"] == "auto_other_dummy"
    row = _decide(auto, normalize, _chan(1, "CA: TSN 1"), entries, {422869: SHOW}, replace_source=None)
    assert row["outcome"] == "auto_fill"


# --------------------------------------------------------------------------- #
# The second pass: the channel's own guide ID, confirmed by the name
# --------------------------------------------------------------------------- #

def _decide_id(auto, normalize, channel, entries, listings, replace_source=50):
    return auto.decide_by_id(channel, auto.build_id_index(entries), lambda e: listings.get(e["id"]),
                             normalize, replace_source_id=replace_source)


@pytest.mark.parametrize("tvg_id, code", [
    ("espn.us", "US"), ("cp24.ca", "CA"), ("skysportsnews.uk", "UK"), ("elevensports1.pt", "PT"),
    ("Cinemax.Classics.us2@es_all", "US"), ("WLTX-DT.us_locals1@es_all", "US"),
    ("TSN.CA", "CA"), ("cinemax.mx", None), ("400477", None), ("", None), (None, None),
])
def test_the_country_is_read_from_a_guide_id(auto, tvg_id, code):
    assert auto.tvg_id_country(tvg_id) == code


# Channel names, their guide IDs and the entry names are from the live group, 2026-12-26.
@pytest.mark.parametrize("name, tvg_id, entry_name", [
    ("US: HBO", "hbo.us", "HBO"),
    ("CA: CP24", "cp24.ca", "Cp24"),
    ("US: Fox Sports 1", "foxsports1.us", "Fox Sports 1"),
    ("US: Cinemax (East)", "cinemax.us", "Cinemax"),
    ("US Disney XD (West) (H)", "disneyxdwest.us", "Disney XD West"),
    ("UK: TNT Sports 1", "tntsports1.uk", "TNT Sports 1"),
    ("PT: ELEVEN SPORTS 1 FHD", "elevensports1.pt", "Eleven Sports 1"),
    ("US: MGM+ Drive In", "MGM+.Drive-In.us2@es_all", "MGM+ Drive-In"),
    ("US: HBO", "hbo.us", "US: HBO"),
    # No country in the channel name: the provider's ID supplies it.
    ("HEVC FHD Sky Sports Cricket", "skysportscricket.uk", "Sky Sports Cricket"),
])
def test_a_guide_id_with_a_matching_name_is_filled(auto, normalize, name, tvg_id, entry_name):
    row = _decide_id(auto, normalize, _chan(1, name, 7, 50, "dummy", tvg_id),
                     [_entry(900, entry_name, 48, "ipt", tvg_id)], {900: SHOW})
    assert row["outcome"] == "auto_fill"
    assert row["target_epg_id"] == 900
    assert "guide ID" in row["detail"]


@pytest.mark.parametrize("name, tvg_id, entry_name", [
    # The provider's wrong ID measured 2026-11-28: the reason the name is checked at all.
    ("UK: TNT SPORT 1 HD", "Good.News.TV.uk", "Good News TV"),
    ("(NZ) SKY Sport 8 Premier League (D)", "skysportpremierleague.nz", "Sky Sport Premier League"),
    ("US ESPN 1 (A)", "espn.us", "ESPN"),
    # The ID names another country than the channel, or none.
    ("US: Cinemax", "cinemax.uk", "Cinemax"),
    ("US: Cinemax", "cinemax.mx", "Cinemax"),
    # The entry's own name carries another country than the channel, or than the ID.
    ("CA: ESPN", "espn.ca", "US: ESPN"),
    ("ESPN", "espn.ca", "US: ESPN"),
    # East and West are not interchangeable, in either direction.
    ("US: Disney XD (West)", "disneyxd.us", "Disney XD"),
    ("US: HBO", "hbo.us", "HBO West"),
    ("US: HBO", "hbo.us", "HBO (Pacific)"),
    # "East" outside parentheses can be part of the name.
    ("US: BBC News Middle East", "bbcnews.us", "BBC News Middle"),
    ("US: Disney", "disney.us", "Disney+"),
])
def test_a_guide_id_whose_name_or_country_disagrees_is_refused(auto, normalize, name, tvg_id, entry_name):
    row = _decide_id(auto, normalize, _chan(1, name, 7, 50, "dummy", tvg_id),
                     [_entry(900, entry_name, 48, "ipt", tvg_id)], {900: SHOW})
    assert row["outcome"] == "auto_no_match"
    assert row["target_epg_id"] is None


# --------------------------------------------------------------------------- #
# Local stations: the guide ID confirmed by callsign and network
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="session")
def networks(auto):
    return auto.station_networks([
        "WIS (NBC)", "WIS-DT (NBC)", "WIS-DT2 (CW)", "WLWT-DT (NBC)", "WOLO-DT (ABC)", "WRTV (ABC)",
        "WBFF-DT (FOX)", "WBFF-DT2 (MNT)", "WBFF-DT2 (SD Feed) (MNT)", "KTVU-DT (FOX)", "WCVB-DT (ABC)",
        "KRNV-DT (NBC)", "KRNV (ROARTV)", "KTMW-DT (TELE)", "KVCW-DT (CW)", "KVCW-DT2 (MNT)",
        "KDIN-DT (PBS)", "KDIN (SD Feed)", "WQCW-DT (CWPLUS)", "WPTV-DT (NBC)", "NFL on WISC", ""])


def _decide_station(auto, normalize, networks, name, tvg_id, entry_name):
    return auto.decide_by_id(
        _chan(1, name, 7, 50, "dummy", tvg_id), auto.build_id_index([_entry(900, entry_name, 48, "ipt", tvg_id)]),
        lambda e: SHOW, normalize, 50, networks)


def test_station_networks_reads_main_feeds_only(networks):
    assert networks["WBFF"] == {"FOX"}
    assert networks["WQCW"] == {"CW"}
    assert networks["KDIN"] == {"PBS"}
    assert networks["KRNV"] == {"NBC", "ROARTV"}
    assert "WISC" not in networks


# Names and IDs measured on the provider's list, 2026-12-27.
@pytest.mark.parametrize("name, tvg_id, entry_name", [
    ("US NBC 10 (WIS) Columbia (H)", "WIS-DT.us_locals1@es_all", "WIS-DT"),
    ("US: NBC 5 Cincinnati (WLWT)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: ABC 6 Indianapolis (WRTV)", "WRTV-DT.us_locals1@es_all", "WRTV-DT"),
    ("US : ABC (WOLO   COLUMBIA, SOUTH CAROLINA)", "WOLO-DT.us_locals1@es_all", "WOLO-DT"),
    ("US FOX2 (KTVU) San Francisco (A)", "KTVU-LD.us_locals1@es_all", "KTVU-LD"),
    ("US Telemundo 20 (KTMW) Salt Lake City (A)", "KTMW-DT.us_locals1@es_all", "KTMW-DT"),
    ("US CW 4 (WQCW) Portsmouth (H)", "WQCW-DT.us_locals1@es_all", "WQCW-DT"),
    # The callsign names one station, so the country in the ID and "West" in a city do not matter.
    ("US ABC 5 (WCVB) Boston (A)", "WCVB-DT.ca2@es_all", "WCVB-DT"),
    ("US NBC 5 (WPTV) West Palm Beach (A)", "WPTV-DT.us_locals1@es_all", "WPTV-DT"),
])
def test_a_local_station_is_filled_by_callsign_and_network(auto, normalize, networks, name, tvg_id, entry_name):
    row = _decide_station(auto, normalize, networks, name, tvg_id, entry_name)
    assert row["outcome"] == "auto_fill"
    assert row["detail"].startswith(auto.ID_DETAIL)
    assert "callsign" in row["detail"]


@pytest.mark.parametrize("name, tvg_id, entry_name", [
    # The provider puts the NBC station's ID on its CW channel, and FOX's on its MyTV channel.
    ("US CW 10 (WIS) Columbia (H)", "WIS-DT.us_locals1@es_all", "WIS-DT"),
    ("US mytv 45 (WBFF) Baltimore (A)", "WBFF-DT.us_locals1@es_all", "WBFF-DT"),
    # Subchannels are never used, on the ID or on the entry.
    ("US: MY Las Vegas (KVCW)", "KVCW-DT2.us_locals1@es_all", "KVCW-DT2"),
    ("US: CW Las Vegas (KVCW)", "KVCW-DT.us_locals1@es_all", "KVCW-DT2"),
    ("US NBC 35 (WLWT D2) Cincinnati (A)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    # The ID or the entry names another station.
    ("US: NBC 5 Cincinnati (WLWT)", "WIS-DT.us_locals1@es_all", "WIS-DT"),
    ("US: NBC 5 Cincinnati (WLWT)", "WLWT-DT.us_locals1@es_all", "WIS-DT"),
    ("US ABC 5 (WCVB) Boston", "WCVB.Satellite.ca2@es_all", "WCVB"),
    # No network, two networks, two callsigns, an unknown station, two known networks.
    ("US: Channel 5 Cincinnati (WLWT)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: NBC CW 5 Cincinnati (WLWT)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: NBC (WLWT) (WIS)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: NBC 9 (KZZZ)", "KZZZ-DT.us_locals1@es_all", "KZZZ-DT"),
    ("US: NBC 4 Reno (KRNV)", "KRNV-DT.us_locals1@es_all", "KRNV-DT"),
    # A feed marked Pacific or West does not follow the station's own schedule.
    ("US: NBC 5 Cincinnati (WLWT) Pacific", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: NBC 5 Cincinnati (WLWT) (W)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: NBC 5 Cincinnati (WLWT) (P)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: NBC (West) (WLWT)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    # Another country, or a callsign that is not in brackets.
    ("CA: NBC 5 Cincinnati (WLWT)", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
    ("US: NBC 5 WLWT Cincinnati", "WLWT-DT.us_locals1@es_all", "WLWT-DT"),
])
def test_a_station_whose_callsign_or_network_disagrees_is_refused(
        auto, normalize, networks, name, tvg_id, entry_name):
    assert _decide_station(auto, normalize, networks, name, tvg_id, entry_name)["outcome"] == "auto_no_match"


def test_without_station_data_no_callsign_match_is_made(auto, normalize):
    row = _decide_station(auto, normalize, {}, "US: NBC 5 Cincinnati (WLWT)", "WLWT-DT.us_locals1@es_all", "WLWT-DT")
    assert row["outcome"] == "auto_no_match"


def test_a_canadian_callsign_in_brackets_does_not_block_the_name(auto, normalize):
    def outcome(name, tvg_id, entry_name):
        return _decide_id(auto, normalize, _chan(1, name, 7, 50, "dummy", tvg_id),
                          [_entry(900, entry_name, 48, "ipt", tvg_id)], {900: SHOW})["outcome"]
    assert outcome("CA: CTV Toronto (CFTO)", "ctvtoronto.ca", "CTV Toronto") == "auto_fill"
    assert outcome("CA: CTV Ottawa (CJOH)", "ctvtoronto.ca", "CTV Toronto") == "auto_no_match"
    assert outcome("US: Toronto (CFTO)", "toronto.us", "Toronto") == "auto_no_match"


def test_the_guide_id_must_be_equal_and_not_empty(auto, normalize):
    entries = [_entry(900, "HBO", 48, "ipt", "hbo.us")]
    for tvg_id in ("", None, "hbo2.us"):
        row = _decide_id(auto, normalize, _chan(1, "US: HBO", 7, 50, "dummy", tvg_id), entries, {900: SHOW})
        assert row["outcome"] == "auto_no_match"


def test_a_guide_id_match_keeps_the_gate_listings_and_tie_rules(auto, normalize):
    entry = _entry(900, "HBO", 48, "ipt", "hbo.us")
    twin = _entry(901, "HBO", 49, "other", "hbo.us")
    ok = _chan(1, "US: HBO", 7, 50, "dummy", "hbo.us")
    other_dummy = _chan(1, "US: HBO", 7, 18, "dummy", "hbo.us")
    assert _decide_id(auto, normalize, other_dummy, [entry], {900: SHOW})["outcome"] == "auto_other_dummy"
    assert _decide_id(auto, normalize, ok, [entry], {900: ()})["outcome"] == "auto_no_listings"
    assert _decide_id(auto, normalize, ok, [entry], {})["outcome"] == "auto_no_listings"
    assert _decide_id(auto, normalize, ok, [entry, twin], {900: SHOW, 901: OTHER})["outcome"] == "auto_tie_skipped"
    assert _decide_id(auto, normalize, ok, [entry, twin], {900: SHOW, 901: SHOW})["target_epg_id"] == 900


# --------------------------------------------------------------------------- #
# Reading listings from a cached XMLTV file
# --------------------------------------------------------------------------- #

def _xmltv(programmes):
    body = "".join(
        f'<programme start="{s}" stop="{e}" channel="{c}"><title>{t}</title></programme>'
        for c, s, e, t in programmes)
    return f'<?xml version="1.0"?><tv><channel id="TSN.3.ca2"/>{body}</tv>'


def test_listings_are_the_programmes_overlapping_the_next_24_hours(listings_mod, tmp_path):
    path = tmp_path / "51.xml"
    path.write_text(_xmltv([
        ("TSN.3.ca2", "20261128170000 +0000", "20261128203000 +0000", "Live: College Football"),
        ("TSN.3.ca2", "20261128120000 +0000", "20261128150000 +0000", "Ended before now"),
        ("TSN.3.ca2", "20261130120000 +0000", "20261130150000 +0000", "Beyond 24 hours"),
        ("TSN.3.ca2", "20261128150000 -0500", "20261128160000 -0500", "Offset: 20:00 UTC"),
        ("Other.ca2", "20261128170000 +0000", "20261128203000 +0000", "Not asked for"),
    ]), encoding="utf-8")
    reader = listings_mod.ListingsReader(max_bytes=10_000_000, logger=logging.getLogger("t"))
    got = reader.listings(str(path), {"TSN.3.ca2", "Missing.ca2"}, NOW)
    assert got["TSN.3.ca2"] == (("20261128170000", "Live: College Football"),
                                ("20261128200000", "Offset: 20:00 UTC"))
    assert got["Missing.ca2"] == ()
    assert "Other.ca2" not in got


def test_a_gzipped_cached_file_is_read(listings_mod, tmp_path):
    path = tmp_path / "51.xml"
    path.write_bytes(gzip.compress(_xmltv([
        ("TSN.3.ca2", "20261128170000 +0000", "20261128203000 +0000", "Show")]).encode()))
    reader = listings_mod.ListingsReader(max_bytes=10_000_000, logger=logging.getLogger("t"))
    assert reader.listings(str(path), {"TSN.3.ca2"}, NOW)["TSN.3.ca2"] == (("20261128170000", "Show"),)


def test_a_file_over_the_size_cap_is_not_read_and_gives_no_listings(listings_mod, tmp_path):
    path = tmp_path / "34.xml"
    path.write_text(_xmltv([("A", "20261128170000 +0000", "20261128203000 +0000", "Show")]), encoding="utf-8")
    reader = listings_mod.ListingsReader(max_bytes=10, logger=MagicMock())
    assert reader.listings(str(path), {"A"}, NOW) is None


def test_a_missing_or_broken_file_gives_no_listings(listings_mod, tmp_path):
    reader = listings_mod.ListingsReader(max_bytes=10_000_000, logger=MagicMock())
    assert reader.listings(str(tmp_path / "nope.xml"), {"A"}, NOW) is None
    bad = tmp_path / "bad.xml"
    bad.write_text("<tv><programme", encoding="utf-8")
    assert reader.listings(str(bad), {"A"}, NOW) is None


def _corrupt_gzip():
    data = bytearray(gzip.compress(_xmltv(
        [("A", "20261128170000 +0000", "20261128203000 +0000", f"Show {i}") for i in range(500)]).encode()))
    data[15] ^= 0xFF
    data[20] ^= 0xFF
    return bytes(data)


@pytest.mark.parametrize("content", [
    _corrupt_gzip(),
    b"<?xml version='1.0' encoding='bogus'?><tv></tv>",
    b"",
], ids=["corrupt gzip data", "unknown encoding", "empty"])
def test_a_damaged_file_is_reported_and_never_raises(listings_mod, tmp_path, content):
    path = tmp_path / "damaged.xml"
    path.write_bytes(content)
    log = MagicMock()
    reader = listings_mod.ListingsReader(max_bytes=10_000_000, logger=log)
    assert reader.listings(str(path), {"A"}, NOW) is None
    assert "damaged.xml" in log.warning.call_args.args[0]


def test_an_impossible_date_skips_that_programme_only(listings_mod, tmp_path):
    path = tmp_path / "51.xml"
    path.write_text(_xmltv([("A", "00010101000000 +0500", "00010101000000 +0500", "Too early"),
                            ("A", "99991231235959 -0500", "99991231235959 -0500", "Too late"),
                            ("A", "20261128170000 +0000", "20261128203000 +0000", "Show")]), encoding="utf-8")
    reader = listings_mod.ListingsReader(max_bytes=10_000_000, logger=MagicMock())
    assert reader.listings(str(path), {"A"}, NOW) == {"A": (("20261128170000", "Show"),)}


def test_a_second_read_of_an_unchanged_file_uses_the_cache(listings_mod, tmp_path, monkeypatch):
    path = tmp_path / "51.xml"
    path.write_text(_xmltv([("A", "20261128170000 +0000", "20261128203000 +0000", "Show")]), encoding="utf-8")
    reader = listings_mod.ListingsReader(max_bytes=10_000_000, logger=logging.getLogger("t"))
    first = reader.listings(str(path), {"A"}, NOW)
    monkeypatch.setattr(listings_mod, "_parse", lambda *a, **k: pytest.fail("parsed twice"))
    assert reader.listings(str(path), {"A"}, NOW) == first


# --------------------------------------------------------------------------- #
# The apply and preview actions with the auto-fill on
# --------------------------------------------------------------------------- #

class Seams:
    def __init__(self, channels, entries, listings, sources):
        self.channels = channels
        self.entries = entries
        self.listings = listings
        self.sources = sources
        self.writes = []

    def write(self, associations, logger, skip_current_parse=False):
        self.writes.extend(associations)
        return {"channels_updated": len(associations), "programs_queued": 0}


def _settings(pinned_map=None, sources="51, 35", dummy="50", id_sources=""):
    return {"pinned_epg_groups": "Hot", "pinned_epg_accounts": "ipt-hot",
            "pinned_epg_map": json.dumps(pinned_map or {}),
            "pinned_autofill_sources": sources, "pinned_autofill_id_sources": id_sources,
            "pinned_autofill_dummy_source": dummy}


@pytest.fixture
def inst(bare_plugin, plugin_impl, monkeypatch, tmp_path):
    bare_plugin.fuzzy_matcher = plugin_impl.FuzzyMatcher(plugin_dir=None)
    monkeypatch.setattr(plugin_impl.PluginConfig, "RESULTS_FILE", str(tmp_path / "results.json"),
                        raising=False)
    return bare_plugin


@pytest.fixture
def seams(inst, monkeypatch):
    def install(channels, entries=(), listings=None, sources=None, epg_rows=()):
        seam = Seams(list(channels), list(entries), dict(listings or {}),
                     sources if sources is not None else {51: ("epgshare-CA", True), 35: ("guru-UK", True)})
        monkeypatch.setattr(inst, "_pinned_channel_scope", lambda s, lg: list(seam.channels))
        monkeypatch.setattr(inst, "_pinned_epg_lookup", lambda rules: list(epg_rows))
        monkeypatch.setattr(inst, "_autofill_sources", lambda ids, lg: {
            i: seam.sources[i] for i in ids if i in seam.sources})
        monkeypatch.setattr(inst, "_autofill_entries", lambda ids: [
            e for e in seam.entries if e["source_id"] in ids])
        monkeypatch.setattr(inst, "_autofill_id_entries", lambda ids, tvg_ids: [
            e for e in seam.entries if e["source_id"] in ids and e["tvg_id"] in tvg_ids])
        monkeypatch.setattr(inst, "_autofill_listings_lookup", lambda entries, lg, now=None: (
            lambda e: seam.listings.get(e["id"])))
        monkeypatch.setattr(inst, "_batch_set_epg", seam.write)
        monkeypatch.setattr(inst, "_trigger_frontend_refresh", lambda s, lg: True)
        return seam
    return install


HOT = [
    _chan(1, "CA: TSN 3", 7001, 50, "dummy"),
    _chan(2, "UK: Sky Sports F1", 7002, 50, "dummy"),
    _chan(3, "CA: TSN 1", 9001, 18, "dummy"),
    _chan(4, "NHL: Leafs @ Habs (11.28 7:00PM ET)", 7004, 50, "dummy"),
]
ENTRIES = [
    _entry(422510, "TSN 3", 51, "epgshare-CA"), _entry(423077, "TSN 3 HD", 51, "epgshare-CA"),
    _entry(205797, "Sky Sports F1", 35, "guru-UK"), _entry(205798, "Sky Sports F1 HD", 35, "guru-UK"),
    _entry(422869, "TSN 1", 51, "epgshare-CA"),
]
LISTINGS = {422510: SHOW, 423077: SHOW, 205797: OTHER, 205798: SHOW, 422869: SHOW}


def test_apply_fills_only_the_safe_channel_and_never_the_other_dummy(inst, seams):
    seam = seams(HOT, ENTRIES, LISTINGS)
    log = MagicMock()
    result = inst.apply_pinned_epg_action(_settings(), log)
    assert seam.writes == [{"channel_id": 1, "epg_data_id": 422510}]
    assert "error" not in result
    assert "auto-filled 1" in result["message"]


def test_a_channel_on_another_dummy_logs_one_warning(inst, seams):
    seams(HOT, ENTRIES, LISTINGS)
    log = MagicMock()
    inst.apply_pinned_epg_action(_settings(), log)
    warnings = [c.args[0] for c in log.warning.call_args_list]
    assert len([w for w in warnings if "another dummy guide" in w]) == 1
    assert any("CA: TSN 1" in w and "source 18" in w for w in warnings)


def test_each_automatic_assignment_logs_one_info_line(inst, seams):
    seams(HOT, ENTRIES, LISTINGS)
    log = MagicMock()
    inst.apply_pinned_epg_action(_settings(), log)
    lines = [c.args[0] for c in log.info.call_args_list if "auto-filled" in c.args[0].lower()
             and "422510" in c.args[0]]
    assert len(lines) == 1
    assert "CA: TSN 3" in lines[0]


def test_a_map_rule_wins_over_the_auto_fill(inst, seams):
    seam = seams(HOT, ENTRIES, LISTINGS,
                 epg_rows=[{"id": 423077, "tvg_id": "t423077", "source_id": 51, "source_name": "epgshare-CA"}])
    inst.apply_pinned_epg_action(_settings(pinned_map={"TSN 3": 423077}), MagicMock())
    assert seam.writes == [{"channel_id": 1, "epg_data_id": 423077}]


def test_a_broken_map_writes_nothing_even_with_auto_fill_on(inst, seams):
    seam = seams(HOT, ENTRIES, LISTINGS)
    settings = _settings()
    settings["pinned_epg_map"] = "{not json"
    result = inst.apply_pinned_epg_action(settings, MagicMock())
    assert seam.writes == []
    assert result["message"] and result["error"]


def test_auto_fill_off_with_no_map_changes_nothing(inst, seams):
    seam = seams(HOT, ENTRIES, LISTINGS)
    result = inst.apply_pinned_epg_action(_settings(sources=""), MagicMock())
    assert seam.writes == []
    assert "nothing was changed" in result["message"]


def test_a_deleted_or_inactive_pool_source_is_skipped_with_a_warning(inst, seams):
    seam = seams(HOT, ENTRIES, LISTINGS, sources={51: ("epgshare-CA", True), 35: ("guru-UK", False)})
    log = MagicMock()
    inst.apply_pinned_epg_action(_settings(sources="51, 35, 99"), log)
    warnings = " ".join(c.args[0] for c in log.warning.call_args_list)
    assert "99" in warnings and "35" in warnings
    assert seam.writes == [{"channel_id": 1, "epg_data_id": 422510}]


def test_the_preview_lists_auto_fill_rows_and_writes_nothing(inst, seams, plugin_impl, tmp_path):
    seam = seams(HOT, ENTRIES, LISTINGS)
    inst.EXPORTS_DIR = str(tmp_path)
    inst._prune_after_export = MagicMock()
    inst._generate_csv_header_comments = lambda *a, **k: ["# test"]
    result = inst.preview_pinned_epg_action(_settings(), MagicMock())
    assert seam.writes == []
    text = open(result["file_path"], encoding="utf-8").read()
    assert "auto_fill" in text and "auto_tie_skipped" in text and "auto_other_dummy" in text


def test_a_second_apply_while_one_runs_does_nothing(inst, seams, plugin_impl):
    seam = seams(HOT, ENTRIES, LISTINGS)
    if not plugin_impl._apply_lock_supported():
        pytest.skip("no fcntl on this platform; the lock is a no-op here")
    with plugin_impl._pinned_apply_lock(inst._pinned_lock_path()) as held:
        assert held
        result = inst.apply_pinned_epg_action(_settings(), MagicMock())
    assert seam.writes == []
    assert "already running" in result["message"]


ID_SOURCES = {51: ("epgshare-CA", True), 35: ("guru-UK", True), 48: ("ipt", True)}
ID_CHANNELS = [
    _chan(1, "CA: TSN 3", 7001, 50, "dummy", "tsn3.ca"),
    _chan(2, "UK: Sky Sports F1", 7002, 50, "dummy", "skysportsf1.uk"),
    _chan(5, "US: HBO", 7005, 50, "dummy", "hbo.us"),
    _chan(6, "UK: TNT SPORT 1 HD", 7006, 50, "dummy", "Good.News.TV.uk"),
]
ID_ENTRIES = [*ENTRIES, _entry(801, "TSN 3", 48, "ipt", "tsn3.ca"),
              _entry(802, "Sky Sports F1", 48, "ipt", "skysportsf1.uk"),
              _entry(805, "HBO", 48, "ipt", "hbo.us"),
              _entry(806, "Good News TV", 48, "ipt", "Good.News.TV.uk")]
ID_LISTINGS = {**LISTINGS, 801: SHOW, 802: SHOW, 805: SHOW, 806: SHOW}


def test_the_id_pass_fills_what_the_name_pass_left_and_never_replaces_its_choice(inst, seams):
    seam = seams(ID_CHANNELS, ID_ENTRIES, ID_LISTINGS, sources=ID_SOURCES)
    log = MagicMock()
    result = inst.apply_pinned_epg_action(_settings(id_sources="48"), log)
    assert seam.writes == [{"channel_id": 1, "epg_data_id": 422510}, {"channel_id": 2, "epg_data_id": 802},
                           {"channel_id": 5, "epg_data_id": 805}]
    assert "auto-filled 3" in result["message"]
    lines = [c.args[0] for c in log.info.call_args_list if "auto-filled '" in c.args[0]]
    assert sum("by guide ID" in line for line in lines) == 2


def test_the_id_pass_is_off_when_its_setting_is_empty(inst, seams):
    seam = seams(ID_CHANNELS, ID_ENTRIES, ID_LISTINGS, sources=ID_SOURCES)
    inst.apply_pinned_epg_action(_settings(), MagicMock())
    assert seam.writes == [{"channel_id": 1, "epg_data_id": 422510}]


def test_the_id_pass_works_with_no_name_sources(inst, seams):
    seam = seams(ID_CHANNELS, ID_ENTRIES, ID_LISTINGS, sources=ID_SOURCES)
    inst.apply_pinned_epg_action(_settings(sources="", id_sources="48"), MagicMock())
    assert [w["epg_data_id"] for w in seam.writes] == [801, 802, 805]


def test_apply_fills_a_local_station_from_the_shipped_station_list(inst, seams):
    channels = [_chan(1, "US: NBC 5 Cincinnati (WLWT)", 7001, 50, "dummy", "WLWT-DT.us_locals1@es_all"),
                _chan(2, "US CW 10 (WIS) Columbia (H)", 7002, 50, "dummy", "WIS-DT.us_locals1@es_all")]
    entries = [_entry(901, "WLWT-DT", 48, "ipt", "WLWT-DT.us_locals1@es_all"),
               _entry(902, "WIS-DT", 48, "ipt", "WIS-DT.us_locals1@es_all")]
    seam = seams(channels, entries, {901: SHOW, 902: SHOW}, sources=ID_SOURCES)
    inst.apply_pinned_epg_action(_settings(id_sources="48"), MagicMock())
    assert seam.writes == [{"channel_id": 1, "epg_data_id": 901}]


def test_an_unreadable_station_list_is_a_warning_and_other_channels_are_filled(inst, seams, plugin_impl, monkeypatch):
    monkeypatch.setattr(plugin_impl, "_station_networks_cache", None)
    monkeypatch.setattr(plugin_impl, "STATION_LIST_FILE", "no_such_file.json")
    channels = [_chan(1, "US: NBC 5 Cincinnati (WLWT)", 7001, 50, "dummy", "WLWT-DT.us_locals1@es_all"),
                ID_CHANNELS[2]]
    entries = [*ID_ENTRIES, _entry(901, "WLWT-DT", 48, "ipt", "WLWT-DT.us_locals1@es_all")]
    seam = seams(channels, entries, {**ID_LISTINGS, 901: SHOW}, sources=ID_SOURCES)
    log = MagicMock()
    inst.apply_pinned_epg_action(_settings(id_sources="48"), log)
    assert [w["channel_id"] for w in seam.writes] == [5]
    assert any("no_such_file.json" in c.args[0] for c in log.warning.call_args_list)


def test_an_inactive_id_source_is_skipped_with_a_warning(inst, seams):
    seam = seams(ID_CHANNELS, ID_ENTRIES, ID_LISTINGS, sources={**ID_SOURCES, 48: ("ipt", False)})
    log = MagicMock()
    inst.apply_pinned_epg_action(_settings(id_sources="48"), log)
    assert seam.writes == [{"channel_id": 1, "epg_data_id": 422510}]
    assert any("48 ipt" in c.args[0] for c in log.warning.call_args_list)


def test_a_channel_override_guide_blocks_the_id_pass_too(inst, seams):
    channel = {**ID_CHANNELS[2], "override_epg_id": 5}
    seam = seams([channel], ID_ENTRIES, ID_LISTINGS, sources=ID_SOURCES)
    inst.apply_pinned_epg_action(_settings(id_sources="48"), MagicMock())
    assert seam.writes == []


def test_a_malformed_id_source_setting_is_an_error_and_writes_nothing(inst, seams):
    seam = seams(ID_CHANNELS, ID_ENTRIES, ID_LISTINGS, sources=ID_SOURCES)
    result = inst.apply_pinned_epg_action(_settings(id_sources="ipt"), MagicMock())
    assert seam.writes == []
    assert "Auto-fill Guide ID Sources" in result["error"]


# --------------------------------------------------------------------------- #
# Declarations
# --------------------------------------------------------------------------- #

def test_the_auto_fill_settings_sit_in_the_pinned_section(plugin_module):
    ids = [f.get("id") for f in build_bare_plugin(plugin_module).fields]
    start = ids.index("_section_pinned")
    under = []
    for fid in ids[start + 1:]:
        if str(fid).startswith("_section_"):
            break
        under.append(fid)
    assert under == ["pinned_epg_groups", "pinned_epg_accounts", "pinned_epg_map",
                     "pinned_autofill_sources", "pinned_autofill_id_sources",
                     "pinned_autofill_dummy_source"]


def test_the_manifest_declares_the_auto_fill_settings_like_the_class(manifest, plugin_module):
    class_by_id = {f["id"]: f for f in build_bare_plugin(plugin_module).fields}
    manifest_by_id = {f["id"]: f for f in manifest["fields"]}
    for fid in ("pinned_autofill_sources", "pinned_autofill_id_sources", "pinned_autofill_dummy_source"):
        assert manifest_by_id[fid] == class_by_id[fid]


def test_the_034_form_offers_the_pool_as_a_source_pick_list(plugin_module):
    epgj = importlib.import_module(plugin_module.__name__ + ".epgj_fields")
    flat = build_bare_plugin(plugin_module).fields
    form = epgj.build_form(flat, {"pinned_autofill_sources": "51, 99"}, (),
                           [(51, "epgshare-CA"), (35, "guru-UK")], ())
    field = next(f for f in form if f.get("id") == "pinned_autofill_source_list")
    assert field["type"] == "multiselect"
    assert field["default"] == ["51", "99"]
    values = {o["value"]: o["label"] for o in field["options"]}
    assert values["51"] == "51 - epgshare-CA"
    assert values["99"] == "99 - (not found)"
    assert epgj.legacy_settings({"pinned_autofill_source_list": ["51", "35"]})[
        "pinned_autofill_sources"] == "51, 35"


def test_the_034_form_offers_the_id_sources_as_a_source_pick_list(plugin_module):
    epgj = importlib.import_module(plugin_module.__name__ + ".epgj_fields")
    flat = build_bare_plugin(plugin_module).fields
    form = epgj.build_form(flat, {"pinned_autofill_id_sources": "48"}, (), [(48, "ipt")], ())
    field = next(f for f in form if f.get("id") == "pinned_autofill_id_source_list")
    assert field["type"] == "multiselect"
    assert field["default"] == ["48"]
    assert epgj.legacy_settings({"pinned_autofill_id_source_list": ["48"]})["pinned_autofill_id_sources"] == "48"
