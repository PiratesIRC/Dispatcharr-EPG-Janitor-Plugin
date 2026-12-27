"""
Dispatcharr EPG Janitor Plugin
Scans for channels with EPG assignments but no program data
Auto-matches EPG to channels using OTA and regular channel data
"""

import contextlib
import csv
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from glob import glob

# Django model imports
from apps.channels.models import (
    Channel,
    ChannelGroup,
    ChannelProfile,
    ChannelProfileMembership,
)
from apps.epg.models import EPGData, EPGSource, ProgramData
from celery import shared_task
from core.utils import log_system_event, send_websocket_update
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from . import (
    epg_watchdog,
    epgj_fields,
    guide_listings,
    notification_text,
    pinned_autofill,
    pinned_epg,
    progress_status,
    wildcard_match,
)
from .aliases import CHANNEL_ALIASES

# Import fuzzy matcher module
from .fuzzy_matcher import FuzzyMatcher

try:
    from . import storage
except ImportError:  # loaded as a bare module, as the test harness allows
    import storage

try:
    import fcntl
except ImportError:  # Windows: tests only; the container is Linux
    fcntl = None

# Setup logging
LOGGER = logging.getLogger("plugins.epg_janitor")

# The pinned auto-fill never reads a cached guide file larger than this. Two guru files
# measured 3.2 and 3.4 GB on 2026-11-28; the sources that matched Hot channels were 68
# and 296 MB.
AUTOFILL_MAX_FILE_BYTES = 600_000_000
DEFAULT_CACHED_EPG_DIR = "/app/media/cached_epg"
_listings_reader = None


def _get_listings_reader():
    """One ListingsReader per process, so its cache outlives a single run."""
    global _listings_reader
    if _listings_reader is None:
        _listings_reader = guide_listings.ListingsReader(AUTOFILL_MAX_FILE_BYTES, LOGGER)
    return _listings_reader


# The shipped channel list that names each US station's network ("WLWT-DT (NBC)").
STATION_LIST_FILE = "US_channels.json"
_station_networks_cache = None


def _get_station_networks(logger):
    """{callsign: networks} read once per process. An unreadable list is a warning and an
    empty result: local stations are then not matched by callsign, and all else still runs."""
    global _station_networks_cache
    if _station_networks_cache is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), STATION_LIST_FILE)
        try:
            with open(path, encoding="utf-8") as handle:
                channels = json.load(handle)["channels"]
            _station_networks_cache = pinned_autofill.station_networks(c.get("channel_name") for c in channels)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning(f"{PLUGIN_NAME}: station list {path} could not be read ({exc}); "
                           f"local stations are not matched by callsign")
            return {}
    return _station_networks_cache


def _apply_lock_supported():
    return fcntl is not None


@contextlib.contextmanager
def _pinned_apply_lock(path):
    """Yields True when this process holds the cross-process apply lock, else False.

    Two m3u_refresh events can run on two Celery worker processes at once. Without
    fcntl (Windows, tests only) it always yields True."""
    if fcntl is None:
        yield True
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    handle = open(path, "a+")
    acquired = False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
# Set once the rollout progress mirror has logged a failure in this process (see _publish_progress).
_progress_mirror_warned = False


def _plugin_key_for_dir(path):
    """The key Dispatcharr's loader gives a plugin installed in this folder."""
    return os.path.basename(os.path.normpath(path)).replace(" ", "_").lower()


# Dispatcharr keys a plugin's PluginConfig row by the folder it is installed in. Its zip
# importer and Hub installer turn "-" into "_" (since v0.23.0), so those installs live in
# "epg_janitor" while a hand-copied folder keeps "epg-janitor". The key is therefore
# computed from this file's own folder rather than written out.
PLUGIN_DB_KEY = _plugin_key_for_dir(os.path.dirname(os.path.abspath(__file__)))


class PluginConfig:
    """Where this plugin keeps its files. The literals are the legacy /data paths.

    storage.bind (below the class) moves the state constants into Dispatcharr's plugin data
    directory once per import and records these literals in LEGACY_PATHS, so the carry-over
    can read them. Legacy mode (Dispatcharr 0.33, the tests, a failed resolve) keeps them.
    EXPORTS_DIR and AUTOMATCH_PREVIEW_FILE are user-facing and stay in /data.
    """

    PLUGIN_DB_KEY = PLUGIN_DB_KEY
    # migrated.json records the version; None here, because a fourth version literal would
    # sit outside the version files release.json names.
    PLUGIN_VERSION = None

    # User-facing, shared with other plugins or read by the operator: these stay.
    # /data/exports is shared by at least five other plugins, so both the prefix and the
    # suffix gate every deletion.
    EXPORTS_DIR = "/data/exports"
    AUTOMATCH_PREVIEW_FILE = "/data/epg_automatch_preview.csv"

    # Private state, moved by storage.bind.
    RESULTS_FILE = "/data/epg_janitor_results.json"
    PROGRESS_FILE = "/data/epg_janitor_progress.json"
    # One JSON object per finished apply. Integers and one fixed action name only, so the
    # record names no channel, group, source or URL.
    MATCH_LEDGER_FILE = "/data/epg_janitor_match_counts.jsonl"


# Bind the state paths to the plugin data directory, once per import, before anything reads
# them (the Plugin class). Legacy mode leaves them as written.
storage.bind(PluginConfig, __file__, LOGGER)


# Configuration constants
FUZZY_MATCH_THRESHOLD = 85  # Percentage threshold for fuzzy matching (0-100)
PLUGIN_NAME = "EPG Janitor"

# ---- EPG freshness watchdog (scheduled self-heal of stale/errored EPG sources) ----
# Celery @shared_task registered at worker_ready; Beat fires it on the configured
# interval. Pure decision logic lives in epg_watchdog.py; the Django glue is here.
# TASK_PATH: the loader keys the module off the plugin FOLDER name (epg-janitor),
# sanitized to epg_janitor.
WATCHDOG_TASK_NAME = "epg_janitor_watchdog_check"
WATCHDOG_TASK_PATH = "_dispatcharr_plugin_epg_janitor.plugin.epg_janitor_watchdog_check"


def _wd_mapped_source_ids():
    return set(Channel.objects.filter(epg_data__isnull=False)
               .values_list("epg_data__epg_source_id", flat=True).distinct())


def _wd_horizon(source_id):
    return (ProgramData.objects.filter(epg__epg_source_id=source_id)
            .aggregate(mx=Max("end_time"))["mx"])


def _wd_collect_states():
    """Candidates = active, non-dummy EPG sources that have >=1 mapped channel
    (regardless of refresh_interval, so ri=0 sources like 'epgshare locals' are covered)."""
    mapped = _wd_mapped_source_ids()
    out = []
    for src in EPGSource.objects.filter(is_active=True).exclude(source_type="dummy"):
        if src.id not in mapped:
            continue
        out.append(epg_watchdog.SourceState(
            id=src.id, name=src.name, status=src.status or "", horizon=_wd_horizon(src.id)))
    return out


def _wd_reread_source(source_id):
    try:
        src = EPGSource.objects.get(id=source_id)
    except EPGSource.DoesNotExist:
        return None
    return epg_watchdog.SourceState(id=src.id, name=src.name, status=src.status or "",
                                    horizon=_wd_horizon(source_id))


def _wd_refresh_source(source_id):
    from apps.epg.tasks import refresh_epg_data  # lazy: heavy import graph
    refresh_epg_data(source_id)


def _wd_log_event(kind, before, after):
    def _iso(h):
        return h.isoformat() if h else "none"
    detail = {"source_id": after.id, "source_name": after.name, "status": after.status,
              "horizon_before": _iso(before.horizon), "horizon_after": _iso(after.horizon)}
    try:
        log_system_event(f"epg_watchdog_{kind}", **detail)
    except Exception:
        pass
    level = LOGGER.info if kind == "recovered" else LOGGER.warning
    level("epg_janitor watchdog %s: %s (%s) horizon %s -> %s", kind, after.name,
          after.status, _iso(before.horizon), _iso(after.horizon))


def _dispatcharr_has_settings_form_034():
    """True on Dispatcharr 0.34 or later, which can draw the pick-list form.

    The scheduled watchdog runs in a Celery process that never calls
    get_fields, so it cannot use the flag get_fields sets. 0.34.0 added
    apps.plugins.field_versions; its presence is the version signal.
    """
    import importlib.util
    try:
        return importlib.util.find_spec("apps.plugins.field_versions") is not None
    except (ImportError, ValueError):
        return False


def _wd_load_settings():
    from apps.plugins.models import PluginConfig
    try:
        settings = PluginConfig.objects.get(key=PLUGIN_DB_KEY).settings or {}
    except Exception:
        return {}
    # On 0.34 the excluded sources are saved as a pick list under a new id;
    # write it back into the text setting the watchdog parses.
    if _dispatcharr_has_settings_form_034():
        settings = epgj_fields.legacy_settings(settings)
    return settings


def watchdog_sync_schedule(settings):
    """Arm/disarm the Beat row from settings. Opt-in: creates the row only when
    watchdog_enabled is True; otherwise removes it. Never called at import/ready time."""
    from core.scheduling import create_or_update_periodic_task, delete_periodic_task
    cfg = epg_watchdog.coerce_settings(settings)
    if cfg["watchdog_enabled"]:
        create_or_update_periodic_task(
            WATCHDOG_TASK_NAME, WATCHDOG_TASK_PATH,
            interval_hours=cfg["watchdog_check_interval_hours"], enabled=True)
    else:
        delete_periodic_task(WATCHDOG_TASK_NAME)


@shared_task
def epg_janitor_watchdog_check():
    """Celery entry point (PREFORK queue — real process, no gevent, so an inline
    refresh_epg_data cannot wedge a uWSGI web worker). Reads settings from the DB so a
    Beat run always uses the latest values. Logs and re-raises on failure so Celery
    records it as failed rather than a green no-op."""
    from django.db import close_old_connections
    try:
        close_old_connections()
        settings = _wd_load_settings()
        return epg_watchdog.run_check(
            settings, collect_states=_wd_collect_states, refresh_source=_wd_refresh_source,
            reread_source=_wd_reread_source, now=timezone.now(), log_event=_wd_log_event)
    except Exception as exc:
        LOGGER.error("epg_janitor_watchdog_check failed: %s", exc)
        raise

class Plugin:
    """Dispatcharr EPG Janitor Plugin"""

    name = "EPG Janitor"
    version = "1.26.3611438"
    description = "Scan for channels with EPG assignments but no program data. Auto-match EPG to channels using OTA and regular channel data."

    # Where CSV exports are written, and how this plugin's own exports are
    # recognised there. /data/exports is SHARED with at least five other
    # plugins, so both the prefix and the suffix gate every deletion.
    EXPORTS_DIR = PluginConfig.EXPORTS_DIR
    # One JSON object per finished apply (PluginConfig).
    MATCH_LEDGER_FILE = PluginConfig.MATCH_LEDGER_FILE
    CSV_EXPORT_PREFIX = "epg_janitor_"
    CSV_EXPORT_SUFFIX = ".csv"
    SECONDS_PER_DAY = 86400

    # Settings rendered by UI
    _base_fields = [
        {"id": "_section_quickstart", "label": "Quick Start", "type": "info",
         "description": "New here? Typical workflow. 1) ✅ Validate. 2) 🔍 Scan Missing finds channels whose EPG has no program data. 3) 👁️ Preview Auto-Match, then 🎯 Apply Auto-Match to assign EPG. 4) 🧹 Preview Heal, then 🧹 Apply Heal to repair stale assignments. Every action that changes data has a Preview, so run that first. Long jobs keep running in the background, and 📊 Status / Results shows their progress. Button colour tells you the consequence: red can remove a guide assignment, orange writes data but removes none, green runs an operation that writes no channel data, blue only reads."},
        {"id": "_section_databases", "label": "📚 Channel Databases", "type": "info",
         "description": "Which shipped channel databases the matcher may draw names from. These are reference lists of known channel names by country, not your Dispatcharr channels, and they are separate from the EPG sources set under Scope. Enabling a country you do not carry costs match accuracy rather than gaining coverage, because it adds names that can be matched against."},
        {"id": "_section_scope", "label": "Scope", "type": "info",
         "description": "Limit which channels and EPG sources this plugin touches. Leaving EPG Sources to Match empty does not mean no filter is applied to a sensible default: it makes every active EPG source eligible, foreign-country guides included, and the matcher has no country awareness, so scope this to your own region."},
        {"id": "channel_profile_name", "label": "Channel Profile Names", "type": "text", "default": "",
         "placeholder": "e.g. All, Favorites",
         "help_text": "Comma-separated profile names. Actions like 'Remove EPG from Hidden Channels' use the first profile."},
        {"id": "selected_groups", "label": "Channel Groups", "type": "text", "default": "",
         "placeholder": "e.g. DTV: All, DISH: All",
         "help_text": "Only process channels in these groups. Leave empty to include all groups. Supports * and ? wildcards (e.g. US*, *Sports*); wildcard matches are case-insensitive."},
        {"id": "ignore_groups", "label": "Ignore Groups", "type": "text", "default": "",
         "placeholder": "e.g. PPV Live Events, 24/7 Streams",
         "help_text": "Exclude channels in these groups. Applied after 'Channel Groups' filter. Supports * and ? wildcards (e.g. PPV*); wildcard matches are case-insensitive."},
        {"id": "epg_sources_to_match", "label": "EPG Sources to Match", "type": "text", "default": "",
         "placeholder": "leave empty for all sources",
         "help_text": "Comma-separated EPG source names to use (a filter, not a priority list). Supports * and ? wildcards (e.g. *EPG*); wildcard matches are case-insensitive. Leave empty to match against every active source, including foreign-country ones, so on a single-region install scope this to your region to avoid foreign guide matches. Match priority follows each source's Dispatcharr priority (higher number wins); disabled EPG sources are skipped."},
        {"id": "check_hours", "label": "Hours to Check Ahead", "type": "number", "default": 12,
         "help_text": "Window (in hours) used to validate that a matched EPG actually has program data."},
        {"id": "_section_automatch", "label": "Auto-Match", "type": "info",
         "description": "Fuzzy-match EPG entries to channels using callsign, state, city and network scoring alongside the four-stage name pipeline. Apply Auto-Match is not additive: it OVERWRITES an existing assignment whenever a new match scores above the threshold, so a channel already on the right guide can be moved to a different one. Preview first, and read the CSV it writes."},
        {"id": "automatch_confidence_threshold", "label": "Auto-Match Confidence Threshold", "type": "number", "default": 95,
         "help_text": "0-100. Matches below this score are rejected. 95 is strict; lower values accept more matches at higher false-positive risk."},
        {"id": "allow_epg_without_programs", "label": "Allow EPG Without Program Data", "type": "boolean", "default": False,
         "help_text": "When ON, auto-match accepts EPG entries even if they carry no current program schedule. Usually OFF, but turn ON for the first auto-match against a freshly added EPG source: Dispatcharr only imports program data for EPG channels already mapped to a Dispatcharr channel, so a brand-new source starts with zero programs and every match would be rejected. After the first auto-match assigns EPG IDs, refresh the EPG source to backfill program data, then you can turn this OFF again."},
        {"id": "_section_heal", "label": "Scan & Heal", "type": "info",
         "description": "Detect channels whose existing EPG assignment carries no program data and replace it with one that does. Heal only touches assignments it can prove are empty, so a channel with a working guide is never moved, and a channel for which no replacement is found is left exactly as it was rather than cleared."},
        {"id": "heal_fallback_sources", "label": "Heal Fallback EPG Sources", "type": "text", "default": "",
         "placeholder": "e.g. Schedules Direct, xmltv.net",
         "help_text": "Comma-separated EPG source names that heal is allowed to pick replacements from. Supports * and ? wildcards (e.g. guru-*); wildcard matches are case-insensitive. Leave empty to use EPG Sources to Match, and when that is empty too, every active source."},
        {"id": "heal_confidence_threshold", "label": "Heal Confidence Threshold", "type": "number", "default": 95,
         "help_text": "Minimum score for a replacement EPG to be applied during heal."},
        {"id": "_section_cleanup", "label": "Cleanup & Maintenance", "type": "info",
         "description": "Actions that rename channels or strip EPG assignments. The leading space in Bad EPG Suffix is deliberate and is part of the value, so removing it joins the suffix to the channel name."},
        {"id": "epg_regex_to_remove", "label": "EPG Name REGEX to Remove", "type": "string", "default": "",
         "placeholder": "e.g. ^XYZ_\\d+$",
         "help_text": "Python regex. Channels whose current EPG name matches get their EPG removed by '❌ Remove by REGEX'."},
        {"id": "bad_epg_suffix", "label": "Bad EPG Suffix", "type": "string", "default": " [BadEPG]",
         "help_text": "Suffix appended to channel names by 'Add Bad EPG Suffix to Channels'. Leading space matters."},
        {"id": "remove_epg_with_suffix", "label": "Also Remove EPG When Adding Suffix", "type": "boolean", "default": False,
         "help_text": "When ON, 'Add Bad EPG Suffix' also strips the channel's EPG assignment in the same pass."},
        {"id": "_section_normalization", "label": "Normalization Toggles", "type": "info",
         "description": "Control which kinds of tags are stripped from channel and guide names before they are compared. This affects matching only. Channel names in Dispatcharr are never rewritten by these settings, and the only action that changes a channel name is Suffix Bad EPG."},
        {"id": "ignore_quality_tags", "label": "Ignore Quality Tags", "type": "boolean", "default": True,
         "help_text": "Strip [HD], [4K], [UHD], [SD], (Backup) etc. before comparing names."},
        {"id": "ignore_regional_tags", "label": "Ignore Regional Tags", "type": "boolean", "default": True,
         "help_text": "Strip East/West/Pacific/Central/Mountain/Atlantic from names. The regional differentiation filter still runs when a lineup explicitly carries a regional marker, regardless of this setting."},
        {"id": "ignore_geographic_tags", "label": "Ignore Geographic Prefixes", "type": "boolean", "default": True,
         "help_text": "Strip country-code prefixes like 'US:', 'UK:', '[CA]'."},
        {"id": "ignore_misc_tags", "label": "Ignore Miscellaneous Tags", "type": "boolean", "default": True,
         "help_text": "Strip single-letter tags like (A), (CX), and other parenthesized noise."},
        {"id": "_section_aliases", "label": "Custom Aliases", "type": "info",
         "description": "A JSON object merged on top of the built-in channel alias table of more than 200 entries. Keys are channel names as they appear in your lineup and values are arrays of alternate names. An entry REPLACES the built-in list for that key rather than adding to it, so include the built-in variants you still want."},
        {"id": "custom_aliases", "label": "Custom Channel Aliases (JSON)", "type": "text", "default": "",
         "placeholder": "{\"FOX News Channel\": [\"FOX NEWS HD\", \"FoxNews\"]}",
         "help_text": "JSON object. Leave empty to use built-in aliases only. Malformed JSON is ignored with a warning in the job log."},
        {"id": "_section_pinned", "label": "Pinned EPG rules", "type": "info",
         "description": "A fixed map of channel name to guide, for channels that a refresh keeps resetting. The map is applied to the channels in the pinned groups, and again after every refresh of a pinned account, so a guide set here survives the refresh. Matching is exact after tags are removed (rank number, country, quality, (A) style tags), with no fuzzy scoring, so a near name does not match. Apply never clears a guide and never sets one to an entry that does not exist."},
        {"id": "pinned_epg_groups", "label": "Pinned Channel Groups", "type": "text", "default": "",
         "placeholder": "e.g. !Hot",
         "help_text": "Channel groups the pinned map applies to. Same syntax as Channel Groups, including * and ? wildcards. Empty means the pinned rules do nothing."},
        {"id": "pinned_epg_accounts", "label": "Pinned M3U Accounts", "type": "text", "default": "",
         "placeholder": "e.g. ipt-hot",
         "help_text": "Comma-separated M3U account names. After a refresh of one of these accounts the pinned map is applied again. Exact name match, case-insensitive."},
        {"id": "pinned_epg_map", "label": "Pinned EPG Map (JSON)", "type": "text", "default": "",
         "placeholder": "{\"NBC Columbia\": 17, \"CityTV Toronto\": {\"tvg_id\": \"CityTV.ca\", \"source\": \"guru-CA\"}}",
         "help_text": "JSON object of channel name to rule. A rule is an EPG entry id (a number), {\"epg_data_id\": N}, or {\"tvg_id\": \"...\", \"source\": \"optional source name or id\"}. A tvg_id held by more than one source needs the source. A malformed map is an error and changes nothing."},
        {"id": "pinned_autofill_sources", "label": "Auto-fill Guide Sources", "type": "text", "default": "", "placeholder": "e.g. 51, 35", "help_text": "Comma-separated EPG source IDs. When set, a pinned channel with no map rule gets a guide automatically, but only when exactly one entry in these sources has the same name after tags are removed, comes from a source whose name carries the channel's country code, and lists programmes in the next 24 hours. HD and SD twins are accepted only when they list the same programmes. Empty turns the auto-fill off. A source whose cached guide file is over 600 MB is not read."},
        {"id": "pinned_autofill_id_sources", "label": "Auto-fill Guide ID Sources", "type": "text", "default": "", "placeholder": "e.g. 48", "help_text": "Comma-separated EPG source IDs, usually the guide your M3U provider supplies. Used only for a pinned channel that Auto-fill Guide Sources gave no guide. The channel gets the entry in these sources with the same guide ID (tvg_id) as the channel, but only when the names also match after tags are removed, the ID ends with the channel's country when the channel name starts with a country code, Pacific and West markers agree, and the entry lists programmes in the next 24 hours. A US local station with its callsign in brackets, such as (WLWT), is matched by that callsign and its network instead of by its name. Empty turns this off. A source whose cached guide file is over 600 MB is not read."},
        {"id": "pinned_autofill_dummy_source", "label": "Auto-fill May Replace Dummy Source ID", "type": "text", "default": "", "placeholder": "e.g. 50", "help_text": "The ID of the dummy EPG source the auto channel sync puts on the pinned channels. The auto-fill writes only to a channel with no guide or a guide from this source. A channel on any other dummy source is left alone and named in a warning in the log. Empty means only channels with no guide are filled."},
        {"id": "_section_watchdog", "label": "EPG Freshness Watchdog", "type": "info",
         "description": "An optional background job. Every few hours it checks each active EPG source and, if one is errored or its guide is about to run dry, triggers Dispatcharr's own refresh and records what it did as a System Event. It never edits channels. It is off by default, and turning it on is not enough on its own: click ✅ Validate once afterwards, which is what arms the schedule."},
        {"id": "watchdog_enabled", "label": "Enable Scheduled Watchdog", "type": "boolean", "default": False,
         "help_text": "When on, runs the freshness check on the interval below. Click Validate Settings once after enabling to arm it."},
        {"id": "watchdog_check_interval_hours", "label": "Check Interval (Hours)", "type": "number", "default": 6,
         "help_text": "How often the scheduled check runs. Applied when you Validate Settings."},
        {"id": "watchdog_horizon_threshold_hours", "label": "Refresh When Guide Ends Within (Hours)", "type": "number", "default": 12,
         "help_text": "If a source's newest programme ends within this many hours, refresh it now."},
        {"id": "watchdog_exclude_source_ids", "label": "Excluded EPG Source IDs", "type": "string", "default": "",
         "help_text": "Comma-separated EPGSource IDs the watchdog must never touch, e.g. '39, 21'."},
        {"id": "watchdog_log_on_recovery", "label": "Log a System Event On Self-Heal", "type": "boolean", "default": True,
         "help_text": "Write a System Event when the watchdog fixes a source (failures are always logged)."},
        {"id": "_section_housekeeping", "label": "Housekeeping", "type": "info",
         "description": "Optional age-based tidying of the CSV files this plugin writes to /data/exports. It is off unless you set a number of days. That directory is shared with other Dispatcharr plugins, so only files this plugin wrote are ever considered, and the file a run has just written is always kept."},
        {"id": "csv_retention_days", "label": "Delete CSV Exports Older Than (Days)", "type": "number", "default": 0,
         "help_text": "After each export, this plugin's own exports older than this many days are deleted. 0 keeps every file, which is the default, so nothing is removed unless you ask for it. The file just written is never deleted, and at least one file always survives. Only files named epg_janitor_*.csv are touched, because that directory is shared with other plugins."},
    ]

    # Actions for Dispatcharr UI
    actions = [
        {"id": "validate_settings", "label": "Validate Settings", "button_label": "✅ Validate", "description": "Validate all plugin settings and database connectivity", "button_variant": "outline", "button_color": "blue"},
        {"id": "scan_missing_epg", "async": True, "label": "Scan for Missing Program Data", "button_label": "🔍 Scan Missing", "description": "Find channels with EPG assignments but no program data", "button_variant": "outline", "button_color": "blue"},
        {"id": "get_summary", "label": "Status / Last Results", "button_label": "📊 Status / Results", "description": "Watch a running job's progress, or show the last scan's summary", "button_variant": "outline", "button_color": "blue"},
        {"id": "export_results", "label": "Export Results to CSV", "button_label": "📄 Export CSV", "description": "Export the last scan results to a CSV file", "button_variant": "outline", "button_color": "green"},
        {"id": "preview_auto_match", "async": True, "label": "Preview Auto-Match (Dry Run)", "button_label": "👁️ Preview Auto-Match", "description": "Preview intelligent EPG auto-matching with program data validation", "button_variant": "outline", "button_color": "blue"},
        {"id": "apply_auto_match", "async": True, "label": "Apply Auto-Match EPG Assignments", "button_label": "🎯 Apply Auto-Match", "description": "Automatically match and assign EPG to channels using intelligent weighted scoring", "button_variant": "filled", "button_color": "red", "confirm": {"message": "This will assign EPG data to matched channels. Continue?"}},
        {"id": "scan_and_heal_dry_run", "async": True, "label": "Scan & Heal (Dry Run)", "button_label": "🧹 Preview Heal", "description": "Find broken EPG assignments and search for working replacements (preview only)", "button_variant": "outline", "button_color": "blue"},
        {"id": "scan_and_heal_apply", "async": True, "label": "Scan & Heal (Apply Changes)", "button_label": "🧹 Apply Heal", "description": "Automatically find and fix broken EPG assignments", "button_variant": "filled", "button_color": "orange", "confirm": {"message": "This will replace broken EPG assignments with working ones. Continue?"}},
        {"id": "add_bad_epg_suffix", "label": "Add Bad EPG Suffix to Channels", "button_label": "🏷️ Suffix Bad EPG", "description": "Add suffix to channels with missing EPG program data, and remove their EPG when the matching setting is on", "button_variant": "filled", "button_color": "red", "confirm": {"message": "This will rename channels that have missing EPG program data. If Also Remove EPG When Adding Suffix is on, it will REMOVE their EPG assignments as well. Continue?"}},
        {"id": "remove_epg_assignments", "label": "Remove EPG Assignments (Missing Program Data)", "button_label": "❌ Remove Bad EPG", "description": "Remove EPG assignments from channels with missing program data", "button_variant": "filled", "button_color": "red", "confirm": {"message": "This will permanently remove EPG assignments from channels with missing program data. Are you sure?"}},
        {"id": "remove_epg_from_hidden", "label": "Remove EPG from Hidden Channels", "button_label": "🙈 Strip Hidden EPG", "description": "Remove all EPG data from channels hidden in the selected profile", "button_variant": "filled", "button_color": "red", "confirm": {"message": "This will remove EPG assignments from every channel hidden in the selected profile. Continue?"}},
        {"id": "remove_epg_by_regex", "label": "Remove EPG Assignments matching REGEX", "button_label": "❌ Remove by REGEX", "description": "Remove EPG from channels matching REGEX pattern within groups", "button_variant": "filled", "button_color": "red", "confirm": {"message": "This will permanently remove EPG assignments from channels matching the REGEX pattern. Are you sure?"}},
        {"id": "remove_all_epg_from_groups", "label": "Remove ALL EPG Assignments from Groups", "button_label": "❌ Remove All in Groups", "description": "Remove EPG from all channels in specified groups", "button_variant": "filled", "button_color": "red", "confirm": {"message": "This will permanently remove EPG from EVERY channel in the specified groups. This cannot be undone. Are you sure?"}},
        {"id": "preview_pinned_epg", "label": "Preview Pinned EPG (Dry Run)", "button_label": "Preview Pinned EPG", "description": "Show what the pinned EPG map would set on the channels in the pinned groups, and write a CSV. Changes nothing", "button_variant": "outline", "button_color": "blue"},
        {"id": "apply_pinned_epg", "label": "Apply Pinned EPG Rules", "button_label": "Apply Pinned EPG", "description": "Set the guide on channels in the pinned groups to the pinned map. Also runs by itself after each refresh of a pinned M3U account", "button_variant": "filled", "button_color": "orange", "events": ["m3u_refresh"], "confirm": {"message": "This will set the guide on channels in the pinned groups to the pinned map. Continue?"}},
        {"id": "clear_csv_exports", "label": "Clear CSV Exports", "button_label": "🗑️ Clear Exports", "description": "Delete all CSV export files created by this plugin", "button_variant": "filled", "button_color": "orange", "confirm": {"message": "Delete all EPG Janitor CSV exports?"}},
        {"id": "watchdog_run_check_now", "label": "Run EPG Watchdog Now", "button_label": "🐕 Run Watchdog", "description": "Immediately check every active EPG source and refresh any that are errored or about to run dry", "button_variant": "outline", "button_color": "green"},
    ]

    @property
    def fields(self):
        """Dynamically generate settings fields including channel database selection."""

        # The channel-database toggles are built at runtime, so they cannot be
        # declared in _base_fields. They are inserted after the _section_databases
        # heading rather than prepended, because prepending them put twelve
        # unlabelled country checkboxes above every heading on the form.
        database_fields = []

        # Add dynamic channel database boolean fields
        try:
            databases = self._get_channel_databases()

            if databases:
                # Determine default state for databases
                # If only one database exists, enable it by default
                # Otherwise, only enable US database by default
                single_database = len(databases) == 1

                # Create individual boolean fields for each database
                for db in databases:
                    # Default to True if: single database OR it's the US database
                    default_enabled = single_database or db['id'].upper() == 'US'

                    db_field = {
                        "id": f"enable_db_{db['id']}",
                        "label": f"📚 {db['label']}",
                        "type": "boolean",
                        "default": default_enabled,
                        "help_text": f"Enable {db['label']} channel database for matching operations."
                    }
                    database_fields.append(db_field)
            else:
                # Show warning if no databases found
                no_db_field = {
                    "id": "channel_database_warning",
                    "label": "📚 Channel Databases",
                    "type": "info",
                    "value": "⚠️ No channel databases found. Please ensure *_channels.json files exist in the plugin directory."
                }
                database_fields.append(no_db_field)

        except Exception as e:
            LOGGER.warning(f"{PLUGIN_NAME}: Error loading channel databases for settings: {e}")
            error_db_field = {
                "id": "channel_database_error",
                "label": "📚 Channel Databases",
                "type": "info",
                "value": f"⚠️ Error loading channel databases: {e}"
            }
            database_fields.append(error_db_field)

        # Add all base fields (shallow-copied so callers cannot mutate the class
        # list), splicing the database toggles in under their own heading.
        ordered = []
        placed = False
        for field in self._base_fields:
            ordered.append(field.copy())
            if field["id"] == "_section_databases":
                ordered.extend(database_fields)
                placed = True
        if not placed and database_fields:
            # The heading was removed from _base_fields. Losing the toggles
            # silently would leave twelve settings stored but uneditable, so
            # show them at the end and say why in the log.
            LOGGER.warning(f"{PLUGIN_NAME}: the channel database section heading is "
                           f"missing, so the database toggles are shown last")
            ordered.extend(database_fields)
        return ordered

    def get_fields(self, context=None):
        """The settings form for Dispatcharr 0.34 and later, in collapsible sections.

        Dispatcharr 0.34 calls this at discovery and on a reload instead of
        reading ``fields``; 0.33 and earlier never call it and keep the flat form.
        The layout is ``epgj_fields.build_form``. The loader does not catch an
        exception raised here, so any failure falls back to the flat form rather
        than breaking discovery of the plugin.

        Channel profiles, the four wildcard group and source settings, excluded
        watchdog sources and custom aliases are drawn as pick lists and a table
        under new ids. ``_uses_pick_lists`` tells
        ``run`` to write those back into the old text settings; it stays False
        on 0.33, which never calls this, and on the flat fallback.
        """
        self._uses_pick_lists = False
        flat = self.fields
        try:
            settings = (context or {}).get("settings") or {}
            profiles, sources, groups = self._form_names()
            form = epgj_fields.build_form(flat, settings, profiles, sources, groups)
            self._uses_pick_lists = True
            return form
        except Exception as exc:
            LOGGER.warning(f"{PLUGIN_NAME}: sectioned settings form failed, using the flat form: {exc}")
            return flat

    @staticmethod
    def _form_names():
        """Channel profile names, (id, name) of active non-dummy EPG sources, and
        names of channel groups that hold a channel, for the 0.34 form. Read once
        when the plugin loads. Never raises: on a database error the lists are
        empty and the saved values still show."""
        try:
            profiles = list(ChannelProfile.objects.values_list("name", flat=True))
            sources = list(EPGSource.objects.filter(is_active=True)
                           .exclude(source_type="dummy")
                           .values_list("id", "name"))
            groups = list(Channel.objects.exclude(channel_group__isnull=True)
                          .values_list("channel_group__name", flat=True).distinct())
            return profiles, sources, groups
        except Exception as exc:
            LOGGER.warning(f"{PLUGIN_NAME}: could not read profiles, sources and groups for the settings form: {exc}")
            return [], [], []

    def _with_legacy_settings(self, context):
        """The run context with 0.34 pick-list and table values written back into
        the old text settings, only when get_fields built the 0.34 form."""
        if not getattr(self, "_uses_pick_lists", False) or not isinstance(context, dict):
            return context
        context = dict(context)
        context["settings"] = epgj_fields.legacy_settings(context.get("settings") or {})
        return context

    def __init__(self):
        self.results_file = PluginConfig.RESULTS_FILE
        self.automatch_preview_file = PluginConfig.AUTOMATCH_PREVIEW_FILE
        self.last_results = []
        self.scan_progress = {"current": 0, "total": 0, "status": "idle", "start_time": None}
        self._progress_path = PluginConfig.PROGRESS_FILE
        self._scan_lock = threading.Lock()
        # True while a scan is running in its background thread. This
        # in-process flag plus the persisted progress file form the
        # single-flight guard (see _run_scan_adaptive / _scan_busy).
        self._sync_scan_active = False
        # Dispatcharr 0.34 progress reporter, set only while a scan runs
        # inline in a Celery task (see _run_scan_inline).
        self._task_reporter = None
        # Stale-normalize: a freshly loaded process can't have a live run.
        try:
            progress_status.save_progress_atomic(
                self._progress_path,
                progress_status.normalize_stale_progress(
                    progress_status.load_progress(self._progress_path)
                ),
            )
        except OSError:
            pass
        self.pending_status_message = None
        self.completion_message = None

        # Initialize fuzzy matcher with channel databases
        # Note: Category settings will be configured per-run based on user settings
        plugin_dir = os.path.dirname(__file__)
        self.fuzzy_matcher = FuzzyMatcher(
            plugin_dir=plugin_dir,
            match_threshold=FUZZY_MATCH_THRESHOLD,
            logger=LOGGER
        )

        LOGGER.info(f"{PLUGIN_NAME}: Plugin v{self.version} initialized")

    def _get_channel_databases(self):
        """
        Scan the plugin directory for available channel database files.
        Returns a list of dictionaries with database information.
        """
        databases = []
        plugin_dir = os.path.dirname(__file__)
        pattern = os.path.join(plugin_dir, "*_channels.json")
        channel_files = glob(pattern)

        for channel_file in sorted(channel_files):
            try:
                filename = os.path.basename(channel_file)
                # Extract country code from filename (e.g., "US" from "US_channels.json")
                country_code = filename.replace('_channels.json', '')

                # Read the JSON file to get metadata (with backwards compatibility)
                with open(channel_file, encoding='utf-8') as f:
                    data = json.load(f)

                    # Backwards compatibility: handle missing metadata fields
                    country_name = data.get('country_name')
                    version = data.get('version')

                    # If country_name is missing, use filename as fallback
                    if not country_name:
                        # Fallback: show filename when metadata is missing
                        label = f"{filename}"
                    elif version:
                        label = f"{country_code} - {country_name} (v{version})"
                    else:
                        label = f"{country_code} - {country_name}"

                databases.append({
                    'id': country_code,
                    'label': label,
                    'filename': filename
                })
            except Exception as e:
                LOGGER.warning(f"Error reading channel database {channel_file}: {e}")

        return databases

    def _get_bool_setting(self, settings, key, default=False):
        """
        Safely get a boolean setting, handling string/bool conversions.

        Web frameworks sometimes store boolean values as strings ("True", "False", "on", "off").
        In Python, non-empty strings evaluate to True, so "False" would incorrectly be True.
        This helper ensures proper boolean conversion.

        Args:
            settings: Settings dictionary
            key: Setting key name
            default: Default value if key not found (default: False)

        Returns:
            Boolean value
        """
        value = settings.get(key, default)

        # If already a boolean, return it
        if isinstance(value, bool):
            return value

        # Handle string values
        if isinstance(value, str):
            # Convert common string representations to boolean
            return value.lower() in ('true', '1', 'yes', 'on')

        # Handle numeric values (0 = False, anything else = True)
        if isinstance(value, (int, float)):
            return bool(value)

        # Fallback to default for None or other types
        return default

    @staticmethod
    def _order_by_priority(epg_list, source_info, active_ids):
        """Keep only entries from active sources, then stable-sort by source
        priority descending (higher Dispatcharr priority wins). source_info maps
        source id -> {'priority': int, 'is_active': bool, ...}. active_ids is the
        set of source ids with is_active True. list.sort is stable, so entries
        within the same priority keep their prior relative order."""
        active = [e for e in epg_list if e.get('epg_source') in active_ids]
        active.sort(
            key=lambda e: source_info.get(e.get('epg_source'), {}).get('priority', 0),
            reverse=True,
        )
        return active

    @staticmethod
    def _priority_order_log(epg_list, source_info):
        """Human-readable 'Name (priority)' list, high->low, deduplicated, for
        the source ids actually present in epg_list."""
        present = {e.get('epg_source') for e in epg_list}
        rows = [source_info[sid] for sid in present if sid in source_info]
        rows.sort(key=lambda s: s.get('priority', 0), reverse=True)
        return ', '.join(f"{s.get('name', '?')} ({s.get('priority', 0)})" for s in rows)

    def _get_filtered_epg_data(self, settings, logger):
        """Fetch EPG data, restrict to active sources, order by Dispatcharr
        source priority (higher wins). 'epg_sources_to_match' is a name/glob
        filter only; its list order no longer sets priority."""
        try:
            all_epg_data = list(EPGData.objects.all().values('id', 'name', 'epg_source'))
            logger.info(f"{PLUGIN_NAME}: Fetched {len(all_epg_data)} EPG data entries")

            # Build source info (id -> {id,name,priority,is_active}) and active set.
            try:
                epg_sources = self._get_epg_sources(logger)
            except Exception as source_error:
                logger.warning(f"{PLUGIN_NAME}: Error fetching EPG sources, proceeding without source filtering or priority: {source_error}")
                return all_epg_data
            if not epg_sources:
                logger.warning(f"{PLUGIN_NAME}: No EPG sources found, proceeding with all EPG data (no priority/active filter)")
                return all_epg_data

            source_info = {s['id']: s for s in epg_sources}
            active_ids = {sid for sid, s in source_info.items() if s.get('is_active', True)}

            epg_sources_str = settings.get("epg_sources_to_match", "").strip()
            if epg_sources_str:
                # Name/glob filter selects WHICH sources (order here is irrelevant).
                source_names_input = [s.strip() for s in re.split(r'[,\n]+', epg_sources_str) if s.strip()]
                available_sources = {src.get('name', '').strip(): src['id'] for src in epg_sources if src.get('name')}

                matched_sources, invalid_sources = wildcard_match.expand_patterns(
                    source_names_input, list(available_sources), ci_plain=True)
                valid_source_ids = {available_sources[n] for n in matched_sources}

                if invalid_sources:
                    logger.warning(f"{PLUGIN_NAME}: ⚠️ Invalid EPG source name(s): {', '.join(invalid_sources)}")
                    logger.info(f"{PLUGIN_NAME}: Available EPG sources: {', '.join(sorted(available_sources.keys()))}")

                if valid_source_ids:
                    candidate = [epg for epg in all_epg_data if epg.get('epg_source') in valid_source_ids]
                else:
                    logger.warning(f"{PLUGIN_NAME}: No valid EPG sources found in: {epg_sources_str}")
                    logger.info(f"{PLUGIN_NAME}: Proceeding with all EPG data")
                    candidate = all_epg_data
            else:
                candidate = all_epg_data

            before = len(candidate)
            ordered = self._order_by_priority(candidate, source_info, active_ids)
            excluded = before - len(ordered)
            logger.info(f"{PLUGIN_NAME}: ✓ {len(ordered)} EPG entries from active source(s)")
            logger.info(f"{PLUGIN_NAME}: Priority order (Dispatcharr): {self._priority_order_log(ordered, source_info)}")
            if excluded:
                logger.info(f"{PLUGIN_NAME}: Excluded {excluded} EPG entr{'y' if excluded == 1 else 'ies'} from inactive EPG source(s)")
            return ordered

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error fetching EPG data: {e}")
            raise

    def _build_alias_map(self, settings, logger):
        """Merge built-in channel aliases with user-supplied custom_aliases JSON.
        Malformed JSON or entries are logged on the per-request logger and skipped."""
        effective = dict(CHANNEL_ALIASES)
        raw = ((settings or {}).get("custom_aliases") or "").strip()
        if not raw:
            return effective
        try:
            custom = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning(f"{PLUGIN_NAME}: custom_aliases is not valid JSON, ignoring and using built-in aliases only", exc_info=True)
            return effective
        if not isinstance(custom, dict):
            logger.warning(f"{PLUGIN_NAME}: custom_aliases must be a JSON object, got {type(custom).__name__}; using built-in aliases only")
            return effective
        for key, value in custom.items():
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                logger.warning(f"{PLUGIN_NAME}: custom_aliases entry {key!r} is not a list of strings; skipping")
                continue
            effective[key] = list(value)
        return effective

    def _auto_match_channels(self, settings, logger, dry_run=True):
        """Auto-match EPG to channels"""
        try:
            # Validate channel databases - with fallback loading for backward compatibility
            if not self.fuzzy_matcher.broadcast_channels and not self.fuzzy_matcher.premium_channels:
                # Try to load databases directly if they're empty (handles old cached versions)
                logger.warning(f"{PLUGIN_NAME}: Channel databases are empty, attempting to load...")
                try:
                    if hasattr(self.fuzzy_matcher, '_load_channel_databases'):
                        success = self.fuzzy_matcher._load_channel_databases()
                        if not success or (not self.fuzzy_matcher.broadcast_channels and not self.fuzzy_matcher.premium_channels):
                            return {"status": "error", "message": "No channel databases found. Please ensure *_channels.json files exist in the plugin directory and restart Dispatcharr to clear the module cache.", "error": "No channel databases found. Please ensure *_channels.json files exist in the plugin directory and restart Dispatcharr to clear the module cache."}
                        logger.info(f"{PLUGIN_NAME}: Successfully loaded channel databases as fallback")
                    else:
                        return {"status": "error", "message": "No channel databases found. Please restart Dispatcharr to reload the plugin code.", "error": "No channel databases found. Please restart Dispatcharr to reload the plugin code."}
                except Exception as load_error:
                    logger.error(f"{PLUGIN_NAME}: Failed to load channel databases: {load_error}")
                    return {"status": "error", "message": f"Failed to load channel databases: {str(load_error)}. Please restart Dispatcharr.", "error": f"Failed to load channel databases: {str(load_error)}. Please restart Dispatcharr."}

            # Get filtered EPG data
            logger.info("Fetching EPG data...")
            epg_data_list = self._get_filtered_epg_data(settings, logger)

            if not epg_data_list:
                return {"status": "error", "message": "No EPG data found. Please check your EPG sources.", "error": "No EPG data found. Please check your EPG sources."}

            # Get channels to process
            channels_query = Channel.objects.all().select_related('channel_group', 'logo', 'epg_data')

            logger.info(f"{PLUGIN_NAME}: Creating initial channels query...")

            # Apply group filters
            try:
                logger.info(f"{PLUGIN_NAME}: Starting group filtering...")
                channels_query, group_filter_info, groups_used = self._validate_and_filter_groups(
                    settings, logger, channels_query
                )
                logger.info(f"{PLUGIN_NAME}: Group filtering completed. Filter info: {group_filter_info}")
            except ValueError as e:
                logger.error(f"{PLUGIN_NAME}: ValueError during group filtering: {e}")
                return {"status": "error", "message": str(e), "error": str(e)}
            except Exception as e:
                logger.error(f"{PLUGIN_NAME}: Unexpected error during group filtering: {e}")
                import traceback
                logger.error(f"{PLUGIN_NAME}: Traceback: {traceback.format_exc()}")
                return {"status": "error", "message": f"Error during filtering: {str(e)}", "error": f"Error during filtering: {str(e)}"}

            logger.info(f"{PLUGIN_NAME}: About to execute channels query...")
            try:
                channels = list(channels_query)
                logger.info(f"{PLUGIN_NAME}: Channels query executed successfully, got {len(channels)} channels")
            except Exception as query_error:
                logger.error(f"{PLUGIN_NAME}: Error executing channels query: {query_error}")
                import traceback
                logger.error(f"{PLUGIN_NAME}: Query error traceback: {traceback.format_exc()}")
                return {"status": "error", "message": f"Database query error: {str(query_error)}", "error": f"Database query error: {str(query_error)}"}

            total_channels = len(channels)

            logger.info(f"{PLUGIN_NAME}: Starting auto-match for {total_channels} channels{group_filter_info}")
            logger.info(f"{PLUGIN_NAME}: Check Dispatcharr logs for detailed progress...")

            # Set up time window for program data validation
            check_hours = settings.get("check_hours", 12)
            automatch_confidence_threshold = settings.get("automatch_confidence_threshold", 95)
            allow_epg_without_programs = self._get_bool_setting(settings, "allow_epg_without_programs", False)
            now = timezone.now()
            end_time = now + timedelta(hours=check_hours)
            if allow_epg_without_programs:
                logger.info(f"{PLUGIN_NAME}: Program data validation DISABLED - EPG assignments allowed without program data")
            else:
                logger.info(f"{PLUGIN_NAME}: Validating EPG matches have program data for next {check_hours} hours")
            logger.info(f"{PLUGIN_NAME}: Using confidence threshold: {automatch_confidence_threshold}%")

            # Initialize progress
            self.scan_progress = {"current": 0, "total": total_channels, "status": "running", "start_time": time.time()}
            self._automatch_action_id = "preview_auto_match" if dry_run else "apply_auto_match"
            self._publish_progress("running", action=self._automatch_action_id, current=0, total=total_channels)

            match_results = []
            matched_count = 0
            validated_count = 0

            # Build EPG source name lookup
            epg_source_map = {s['id']: s['name'] for s in self._get_epg_sources(logger)}

            # Pre-fetch EPG IDs that have program data in the time window (avoids N+1 queries)
            if not allow_epg_without_programs:
                epg_ids_with_programs = set(
                    ProgramData.objects.filter(
                        end_time__gte=now, start_time__lt=end_time
                    ).values_list('epg_id', flat=True).distinct()
                )
                logger.info(f"{PLUGIN_NAME}: Pre-fetched {len(epg_ids_with_programs)} EPG IDs with program data")
            else:
                epg_ids_with_programs = None

            # Build alias map from built-ins + user custom JSON (once per run)
            alias_map = self._build_alias_map(settings, logger)

            # Warm the matcher's normalization caches before the channel loop
            epg_names_for_cache = [e.get('name', '') for e in epg_data_list if e.get('name')]
            try:
                self.fuzzy_matcher.precompute_normalizations(epg_names_for_cache)
            except Exception:
                logger.warning(f"{PLUGIN_NAME}: precompute_normalizations failed, continuing without cache", exc_info=True)

            # Pre-extract EPG callsigns/locations once (big perf win).
            epg_attr_cache = self._build_epg_attr_cache(epg_data_list)

            # Process each channel
            for i, channel in enumerate(channels):
                self.scan_progress["current"] = i + 1
                if time.time() - getattr(self, "_last_progress_flush", 0) >= 2:
                    self._publish_progress("running", action=self._automatch_action_id,
                                           current=i + 1, total=total_channels)
                progress_pct = int((i + 1) / total_channels * 100)

                # Log progress every 10 channels or at completion
                if (i + 1) % 10 == 0 or (i + 1) == total_channels:
                    logger.info(f"{PLUGIN_NAME}: Auto-match progress: {progress_pct}% ({i + 1}/{total_channels} channels processed, {validated_count} validated)")

                # Use intelligent weighted scoring with program data validation
                epg_match, confidence_score, match_method = self._find_best_epg_match(
                    channel.name,
                    epg_data_list,
                    now,
                    end_time,
                    logger,
                    exclude_epg_id=None,
                    allow_without_programs=allow_epg_without_programs,
                    epg_ids_with_programs=epg_ids_with_programs,
                    alias_map=alias_map,
                    epg_attr_cache=epg_attr_cache,
                )

                # Check if match meets confidence threshold
                meets_threshold = epg_match and confidence_score >= automatch_confidence_threshold

                if epg_match:
                    matched_count += 1
                    if meets_threshold:
                        validated_count += 1
                        if (i + 1) % 50 == 0:
                            logger.info(f"{PLUGIN_NAME}: Validated matches so far: {validated_count} channels")

                # Extract callsign for reporting
                extracted_callsign = self.fuzzy_matcher.extract_callsign(channel.name)

                # Generate reason for match result
                reason = self._generate_match_reason(
                    epg_match,
                    confidence_score,
                    match_method,
                    meets_threshold,
                    automatch_confidence_threshold,
                    allow_without_programs=allow_epg_without_programs
                )

                # Store result
                result = {
                    "channel_id": channel.id,
                    "channel_name": channel.name,
                    "channel_number": float(channel.channel_number) if channel.channel_number else None,
                    "channel_group": channel.channel_group.name if channel.channel_group else "No Group",
                    "match_method": match_method or "None",
                    "confidence_score": confidence_score if confidence_score else 0,
                    "extracted_callsign": extracted_callsign or "N/A",
                    "epg_source_name": None,
                    "epg_data_id": None,
                    "epg_channel_name": None,
                    "current_epg_id": channel.epg_data.id if channel.epg_data else None,
                    "current_epg_name": channel.epg_data.name if channel.epg_data else None,
                    "has_program_data": "Yes" if meets_threshold else "No",
                    "reason": reason
                }

                if meets_threshold:
                    # Get EPG source name
                    epg_source_id = epg_match.get('epg_source')
                    epg_source_name = epg_source_map.get(epg_source_id)

                    result["epg_source_name"] = epg_source_name
                    result["epg_data_id"] = epg_match.get('id')
                    result["epg_channel_name"] = epg_match.get('name')

                match_results.append(result)

            # Mark scan as complete
            self.scan_progress['status'] = 'idle'

            # Calculate different types of matches
            callsigns_extracted = sum(1 for r in match_results if r['extracted_callsign'] != 'N/A')
            epg_found = sum(1 for r in match_results if r['epg_data_id'] is not None)
            validated_matches = sum(1 for r in match_results if r['has_program_data'] == 'Yes')

            logger.info(f"{PLUGIN_NAME}: Auto-match completed: {callsigns_extracted} callsigns extracted, {validated_matches} validated EPG matches (with program data) out of {total_channels} channels")
            self._publish_progress(
                "done", action=self._automatch_action_id,
                current=self.scan_progress.get("current", 0),
                total=self.scan_progress.get("total", 0),
                summary={"mode": "applied" if not dry_run else "preview",
                         "matched": validated_matches,
                         "total": total_channels,
                         "callsigns": callsigns_extracted})

            # Export results to CSV
            timestamp = progress_status.format_local_now(fmt="%Y%m%d_%H%M%S")
            csv_filename = f"epg_janitor_automatch_{'preview' if dry_run else 'applied'}_{timestamp}.csv"
            csv_filepath = os.path.join(self.EXPORTS_DIR, csv_filename)
            os.makedirs(self.EXPORTS_DIR, exist_ok=True)

            with open(csv_filepath, 'w', newline='', encoding='utf-8') as csvfile:
                header_comments = self._generate_csv_header_comments(
                    settings, total_channels,
                    report_title=("Auto-Match Preview Report" if dry_run
                                  else "Auto-Match Applied Report"),
                    results=[
                        ("Channels with a match found", epg_found),
                        ("Matches carrying program data", validated_matches),
                        ("Callsigns extracted", callsigns_extracted),
                        ("Assignments this run applies",
                         "none, this was a preview" if dry_run
                         else sum(1 for r in match_results if r['epg_data_id'])),
                    ] + ([] if dry_run else [
                        ("Note", "this file is written before the assignments are "
                                 "applied, so the number Dispatcharr confirmed is in "
                                 "the plugin log, not here"),
                    ]))
                for comment_line in header_comments:
                    csvfile.write(comment_line + '\n')

                fieldnames = [
                    'channel_id', 'channel_name', 'channel_number', 'channel_group',
                    'match_method', 'confidence_score', 'extracted_callsign',
                    'epg_source_name', 'epg_data_id', 'epg_channel_name',
                    'current_epg_id', 'current_epg_name', 'has_program_data', 'reason'
                ]
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                for result in match_results:
                    writer.writerow(result)

            logger.info(f"{PLUGIN_NAME}: Results exported to {csv_filepath}")

            # Apply matches if not dry run
            if not dry_run:
                associations = []
                for result in match_results:
                    if result['epg_data_id']:
                        associations.append({
                            'channel_id': int(result['channel_id']),
                            'epg_data_id': int(result['epg_data_id'])
                        })

                if associations:
                    logger.info(f"{PLUGIN_NAME}: Applying {len(associations)} EPG assignments...")

                    channels_updated = 0
                    try:
                        response = self._batch_set_epg(associations, logger)

                        channels_updated = response.get('channels_updated', 0)

                        if channels_updated == 0:
                            logger.warning(f"{PLUGIN_NAME}: 0 channels updated!")
                            return {"status": "error", "message": "EPG assignments failed: 0 channels updated. Check EPG data validity.", "error": "EPG assignments failed: 0 channels updated. Check EPG data validity."}

                        logger.info(f"{PLUGIN_NAME}: EPG assignments applied successfully: {channels_updated} channels updated")
                    except Exception as e:
                        logger.error(f"{PLUGIN_NAME}: Failed to apply EPG assignments: {e}")
                        return {"status": "error", "message": f"Failed to apply EPG assignments: {e}", "error": f"Failed to apply EPG assignments: {e}"}
                    finally:
                        self._record_assignments_written("auto_match", channels_updated)

                    # Trigger frontend refresh
                    self._trigger_frontend_refresh(settings, logger)
                else:
                    logger.warning(f"{PLUGIN_NAME}: No associations to apply - no channels had valid epg_data_id")

            # Pruned only now: deleting older exports before an apply that then
            # fails would throw away the history while this run produced nothing.
            self._prune_after_export(settings, csv_filename)

            # Build summary message
            mode_text = "Preview" if dry_run else "Applied"

            # Count by method
            method_counts = {}
            for result in match_results:
                method = result['match_method']
                method_counts[method] = method_counts.get(method, 0) + 1

            # Build method breakdown string
            method_breakdown = " • ".join([f"{method}: {count}" for method, count in sorted(method_counts.items(), key=lambda x: x[1], reverse=True)])

            message_parts = [
                f"Auto-match {mode_text}: {validated_matches}/{total_channels} matched{group_filter_info} • {method_breakdown}",
                f"CSV: {csv_filepath}"
            ]

            # Add recommendation to lower threshold if no validated matches but fuzzy matches exist
            has_fuzzy_matches = method_counts.get('Fuzzy', 0) > 0
            if validated_matches == 0 and has_fuzzy_matches:
                # Find the highest confidence score from fuzzy matches
                fuzzy_scores = [r['confidence_score'] for r in match_results if r['match_method'] == 'Fuzzy' and r['confidence_score'] > 0]
                if fuzzy_scores:
                    max_score = max(fuzzy_scores)
                    message_parts.append("")
                    message_parts.append(f"💡 0 channels meet {automatch_confidence_threshold}% threshold (highest fuzzy match: {max_score}%)")
                    message_parts.append(f"Lower 'Auto-Match Confidence Threshold' to ~{max(50, int(max_score) - 5)}% and retry.")

            if dry_run:
                if not (validated_matches == 0 and has_fuzzy_matches):
                    message_parts.append("")
                message_parts.append("ℹ️ Click '🎯 Apply Auto-Match' to apply these matches.")
            else:
                if not (validated_matches == 0 and has_fuzzy_matches):
                    message_parts.append("")
                message_parts.append("✓ EPG assignments validated and applied.")

            return {
                "status": "success",
                "message": "\n".join(message_parts),
                "results": {
                    "total_channels": total_channels,
                    "matched": epg_found,
                    "csv_file": csv_filepath
                }
            }

        except Exception as e:
            self.scan_progress['status'] = 'idle'
            self._publish_progress("done", action=getattr(self, "_automatch_action_id", "preview_auto_match"),
                                   current=self.scan_progress.get("current", 0),
                                   total=self.scan_progress.get("total", 0))
            logger.error(f"{PLUGIN_NAME}: Error during auto-match: {str(e)}")
            return {"status": "error", "message": f"Error during auto-match: {str(e)}", "error": f"Error during auto-match: {str(e)}"}

    def _build_epg_attr_cache(self, epg_data_list):
        """Pre-extract EPG callsigns/locations once (big perf win).

        Returns a dict mapping EPG name -> (callsign, location).
        """
        epg_attr_cache = {}
        for e in epg_data_list:
            name = e.get('name', '')
            if name:
                epg_attr_cache[name] = (
                    self.fuzzy_matcher.extract_callsign(name),
                    self._extract_location(name),
                )
        return epg_attr_cache

    def _extract_location(self, channel_name):
        """
        Extract geographic location (city and state) from channel name.

        Patterns supported:
        - "ABC - IL Harrisburg (WSIL)" -> {"state": "IL", "city": "Harrisburg"}
        - "NBC (WKBW) NY Buffalo" -> {"state": "NY", "city": "Buffalo"}
        - "CBS - OH Cleveland" -> {"state": "OH", "city": "Cleveland"}

        Returns:
            dict: {"state": str, "city": str} or {"state": None, "city": None}
        """
        if not channel_name:
            return {"state": None, "city": None}

        # Pattern 1: "- STATE CITY" (most common)
        # Example: "ABC - IL Harrisburg (WSIL)"
        pattern1 = r'-\s*([A-Z]{2})\s+([A-Za-z\s]+?)(?:\s*\(|$)'
        match = re.search(pattern1, channel_name)
        if match:
            state = match.group(1)
            city = match.group(2).strip()
            return {"state": state, "city": city}

        # Pattern 2: "(CALLSIGN) STATE CITY" or "STATE CITY (CALLSIGN)"
        # Example: "NBC (WKBW) NY Buffalo"
        pattern2 = r'(?:\([A-Z]{4}\)\s*)?([A-Z]{2})\s+([A-Za-z\s]+)'
        match = re.search(pattern2, channel_name)
        if match:
            state = match.group(1)
            city = match.group(2).strip()
            # Remove trailing parentheses content
            city = re.sub(r'\s*\(.*$', '', city).strip()
            if city and len(city) > 2:  # Valid city name
                return {"state": state, "city": city}

        # Pattern 3: Just look for two-letter state code
        pattern3 = r'\b([A-Z]{2})\b'
        match = re.search(pattern3, channel_name)
        if match:
            state = match.group(1)
            # Common state codes
            valid_states = [
                'AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'FL', 'GA',
                'HI', 'ID', 'IL', 'IN', 'IA', 'KS', 'KY', 'LA', 'ME', 'MD',
                'MA', 'MI', 'MN', 'MS', 'MO', 'MT', 'NE', 'NV', 'NH', 'NJ',
                'NM', 'NY', 'NC', 'ND', 'OH', 'OK', 'OR', 'PA', 'RI', 'SC',
                'SD', 'TN', 'TX', 'UT', 'VT', 'VA', 'WA', 'WV', 'WI', 'WY', 'DC'
            ]
            if state in valid_states:
                return {"state": state, "city": None}

        return {"state": None, "city": None}

    def _generate_match_reason(self, epg_match, confidence_score, match_method, meets_threshold, automatch_confidence_threshold, allow_without_programs=False):
        """
        Generate a human-readable reason for the match result.

        Args:
            epg_match: The EPG match object (or None if no match)
            confidence_score: The confidence score (0-100)
            match_method: The match method string (or None)
            meets_threshold: Whether the match meets the confidence threshold
            automatch_confidence_threshold: The threshold value being used
            allow_without_programs: Whether program data validation is disabled

        Returns:
            String describing the reason for the match/no-match result
        """
        if not epg_match:
            return "No matching EPG found"

        if not meets_threshold:
            return f"Match found but confidence score {confidence_score}% below threshold ({automatch_confidence_threshold}%)"

        # Match meets threshold - categorize by confidence level
        if confidence_score >= 95:
            reason = f"Excellent match ({confidence_score}%)"
        elif confidence_score >= 85:
            reason = f"High confidence match ({confidence_score}%)"
        elif confidence_score >= 75:
            reason = f"Good match ({confidence_score}%)"
        elif confidence_score >= 60:
            reason = f"Moderate confidence match ({confidence_score}%)"
        else:
            reason = f"Low confidence match ({confidence_score}%)"

        # Add method information
        if match_method:
            reason += f" - {match_method}"

        # Add note if program data validation was skipped
        if allow_without_programs:
            reason += " [program data check skipped]"

        return reason

    def _generate_heal_reason(self, status, confidence, match_method, confidence_threshold, allow_without_programs=False):
        """
        Generate a human-readable reason for the Scan & Heal result.

        Args:
            status: The status string (NO_REPLACEMENT_FOUND, REPLACEMENT_PREVIEW, HEALED, SKIPPED_LOW_CONFIDENCE)
            confidence: The confidence score (0-100)
            match_method: The match method string
            confidence_threshold: The threshold value being used
            allow_without_programs: Whether program data validation is disabled

        Returns:
            String describing the reason for the heal result
        """
        if status == "NO_REPLACEMENT_FOUND":
            return "No working replacement EPG found"

        if status == "SKIPPED_LOW_CONFIDENCE":
            return f"Replacement found but confidence {confidence}% below threshold ({confidence_threshold}%)"

        # REPLACEMENT_PREVIEW or HEALED
        if confidence >= 95:
            reason = f"Excellent replacement match ({confidence}%)"
        elif confidence >= 85:
            reason = f"High confidence replacement ({confidence}%)"
        elif confidence >= 75:
            reason = f"Good replacement match ({confidence}%)"
        elif confidence >= 60:
            reason = f"Moderate confidence replacement ({confidence}%)"
        else:
            reason = f"Low confidence replacement ({confidence}%)"

        # Add method information
        if match_method:
            reason += f" - {match_method}"

        # Add note if program data validation was skipped
        if allow_without_programs:
            reason += " [program data check skipped]"

        return reason

    def _find_best_epg_match(self, channel_name, all_epg_data, now, end_time, logger, exclude_epg_id=None, allow_without_programs=False, epg_ids_with_programs=None, alias_map=None, epg_attr_cache=None):
        """
        Find the best EPG match for a channel using intelligent weighted scoring and program data validation.

        This is a shared matching function used by both Auto-Match and Scan & Heal.

        Uses a weighted scoring system:
        - Callsign match: 50 points (highest priority)
        - State match: 30 points (medium-high priority)
        - City match: 20 points (medium priority)
        - Network match: 10 points (low priority)

        Validates that the matched EPG has actual program data (unless allow_without_programs is True).

        Args:
            channel_name: Name of the channel to match
            all_epg_data: List of all available EPG data entries
            now: Current time for program data validation
            end_time: End of scan window for program data validation
            logger: Logger instance
            exclude_epg_id: Optional EPG ID to exclude from matching (for Scan & Heal)
            allow_without_programs: If True, allows EPG assignment without program data validation
            epg_ids_with_programs: Optional pre-fetched set of EPG IDs that have program data in the time window
            alias_map: Optional dict of channel aliases to boost fuzzy-fallback matches.
            epg_attr_cache: Optional dict mapping EPG name -> (callsign, location). When provided, avoids per-candidate regex extraction.

        Returns:
            Tuple of (epg_dict, confidence_score, match_method) or (None, 0, None)
        """
        try:
            # Extract clues from channel name
            callsign = self.fuzzy_matcher.extract_callsign(channel_name)
            location = self._extract_location(channel_name)

            # Extract network name (ABC, NBC, CBS, FOX, etc.)
            network = None
            network_pattern = r'\b(ABC|NBC|CBS|FOX|PBS|CW|ION|MNT|IND)\b'
            network_match = re.search(network_pattern, channel_name, re.IGNORECASE)
            if network_match:
                network = network_match.group(1).upper()

            # Pre-compute Lineuparr-style fuzzy scores for all EPG candidates.
            # This replaces the per-candidate difflib.SequenceMatcher call and
            # gains alias-table hits for free.
            fuzzy_scores_by_name = {}
            if alias_map is None:
                alias_map = {}
            # Build user-ignored-tags set from the matcher's current settings.
            # Without this, the matcher's regional/quality/etc. filters fire
            # unconditionally and can eliminate legitimate matches.
            ignored_tags = set()
            if getattr(self.fuzzy_matcher, 'ignore_quality', True):
                ignored_tags.add("quality")
            if getattr(self.fuzzy_matcher, 'ignore_regional', True):
                ignored_tags.add("regional")
            if getattr(self.fuzzy_matcher, 'ignore_geographic', True):
                ignored_tags.add("geographic")
            if getattr(self.fuzzy_matcher, 'ignore_misc', True):
                ignored_tags.add("misc")
            try:
                epg_names = [e.get('name', '') for e in all_epg_data if e.get('name')]
                ranked = self.fuzzy_matcher.match_all_streams(
                    channel_name,
                    epg_names,
                    alias_map=alias_map,
                    channel_number=None,
                    user_ignored_tags=ignored_tags,
                    min_score=FUZZY_MATCH_THRESHOLD,
                )
                for name, score, mtype in ranked:
                    # Keep the highest-scoring entry per name (match_all_streams
                    # already returns one entry per candidate, so this loop is
                    # idempotent; using dict assignment is sufficient).
                    fuzzy_scores_by_name[name] = (score, mtype)
            except Exception:
                logger.warning(f"{PLUGIN_NAME}: match_all_streams pre-compute failed, falling back to legacy fuzzy", exc_info=True)
                fuzzy_scores_by_name = None

            # Score all EPG candidates
            candidates = []

            for epg in all_epg_data:
                # Skip excluded EPG if specified
                if exclude_epg_id and epg.get('id') == exclude_epg_id:
                    continue

                epg_name = epg.get('name', '')

                # Compute structural score (callsign / state / city / network)
                # independently, then compute the Lineuparr-pipeline fuzzy score
                # independently, then take the max. Previously these were gated
                # (fuzzy only ran when structural == 0), which meant obvious
                # name-exact matches were suppressed by weak structural signals
                # like bare "Network" (+10) or coincidental "State" (+30) hits,
                # capping them at 60 when the fuzzy pipeline would score 100.
                score_struct = 0
                components_struct = []

                # Per-EPG structural attributes (cached across channel loop
                # when epg_attr_cache is provided — a big perf win on large
                # EPG datasets).
                if epg_attr_cache is not None:
                    cached = epg_attr_cache.get(epg_name)
                    if cached is not None:
                        epg_callsign, epg_location = cached
                    else:
                        epg_callsign = self.fuzzy_matcher.extract_callsign(epg_name)
                        epg_location = self._extract_location(epg_name)
                else:
                    epg_callsign = self.fuzzy_matcher.extract_callsign(epg_name)
                    epg_location = self._extract_location(epg_name)

                if callsign:
                    if epg_callsign and epg_callsign.upper() == callsign.upper():
                        score_struct += 50
                        components_struct.append("Callsign")

                if location['state']:
                    if epg_location['state'] and epg_location['state'] == location['state']:
                        score_struct += 30
                        components_struct.append("State")
                        if location['city'] and epg_location['city']:
                            if location['city'].upper() in epg_location['city'].upper() or \
                               epg_location['city'].upper() in location['city'].upper():
                                score_struct += 20
                                components_struct.append("City")

                # Network only scores as a tie-breaker on top of stronger
                # structural signals (callsign/state/city). Bare Network
                # keyword match is too weak to identify a channel — 859/2950
                # channels produced a Network-only score-10 "match" that
                # never validated.
                if network and score_struct > 0 and network in epg_name.upper():
                    score_struct += 10
                    components_struct.append("Network")

                score_fuzzy = 0
                components_fuzzy = []
                if fuzzy_scores_by_name is not None:
                    result = fuzzy_scores_by_name.get(epg_name)
                    if result:
                        fuzzy_score, fuzzy_type = result
                        # match_all_streams output range is 85-100 (min_score
                        # floor is FUZZY_MATCH_THRESHOLD). Pass through as-is —
                        # an exact-after-normalize hit IS 100% confidence.
                        score_fuzzy = fuzzy_score
                        components_fuzzy.append("Alias" if fuzzy_type == "alias" else "Fuzzy")
                else:
                    # Legacy difflib fallback when the pre-compute failed.
                    from difflib import SequenceMatcher
                    similarity = SequenceMatcher(None, channel_name.upper(), epg_name.upper()).ratio()
                    if similarity >= 0.85:
                        score_fuzzy = int(similarity * 100)
                        components_fuzzy.append("Fuzzy")

                # Strict '>' on ties prefers the structural components label
                # (e.g. "Callsign + State" over "Fuzzy") — same score, more
                # interpretable in the CSV report.
                if score_fuzzy > score_struct:
                    score = score_fuzzy
                    match_components = components_fuzzy
                else:
                    score = score_struct
                    match_components = components_struct

                # Only consider candidates with some score
                if score > 0:
                    candidates.append({
                        'epg': epg,
                        'score': score,
                        'components': match_components
                    })

            # Sort candidates by score (highest first)
            candidates.sort(key=lambda x: x['score'], reverse=True)

            # Validate candidates in order until we find one with program data
            for candidate in candidates:
                epg = candidate['epg']
                epg_id = epg.get('id')

                if allow_without_programs:
                    # Skip program data validation - accept match regardless
                    match_method = " + ".join(candidate['components'])
                    confidence = min(candidate['score'], 100)  # Cap at 100

                    logger.debug(f"{PLUGIN_NAME}: Found EPG match for {channel_name}: {epg.get('name')} (confidence: {confidence}%, method: {match_method}) [program data check skipped]")

                    return epg, confidence, match_method
                else:
                    # Check program data using pre-fetched set or fallback to query
                    if epg_ids_with_programs is not None:
                        has_programs = epg_id in epg_ids_with_programs
                    else:
                        has_programs = ProgramData.objects.filter(
                            epg_id=epg_id,
                            end_time__gte=now,
                            start_time__lt=end_time
                        ).exists()

                    if has_programs:
                        # Found a working match!
                        match_method = " + ".join(candidate['components'])
                        confidence = min(candidate['score'], 100)  # Cap at 100

                        logger.debug(f"{PLUGIN_NAME}: Found EPG match for {channel_name}: {epg.get('name')} (confidence: {confidence}%, method: {match_method})")

                        return epg, confidence, match_method

            # No working match found
            logger.debug(f"{PLUGIN_NAME}: No working EPG match found for {channel_name} (tried {len(candidates)} candidates)")
            return None, 0, None

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error finding EPG match for {channel_name}: {e}")
            return None, 0, None

    def _find_working_replacement(self, channel, all_epg_data, now, end_time, logger, allow_without_programs=False, epg_ids_with_programs=None, alias_map=None, epg_attr_cache=None):
        """
        Find a working EPG replacement for a broken channel.

        This is a wrapper around _find_best_epg_match that excludes the original broken EPG.

        Args:
            channel: The broken channel object
            all_epg_data: List of all available EPG data entries
            now: Current time
            end_time: End of scan window
            logger: Logger instance
            allow_without_programs: If True, allows EPG assignment without program data validation
            epg_ids_with_programs: Optional pre-fetched set of EPG IDs with program data
            alias_map: Optional dict of channel aliases to boost fuzzy-fallback matches.
            epg_attr_cache: Optional dict mapping EPG name -> (callsign, location). When provided, avoids per-candidate regex extraction.

        Returns:
            Tuple of (epg_dict, confidence_score, match_method) or (None, 0, None)
        """
        original_epg_id = channel.epg_data.id if channel.epg_data else None
        return self._find_best_epg_match(
            channel.name,
            all_epg_data,
            now,
            end_time,
            logger,
            exclude_epg_id=original_epg_id,
            allow_without_programs=allow_without_programs,
            epg_ids_with_programs=epg_ids_with_programs,
            alias_map=alias_map,
            epg_attr_cache=epg_attr_cache,
        )

    def _scan_and_heal_worker(self, settings, logger, context, dry_run=True):
        """
        Scan for broken EPG assignments and find working replacements.

        Steps:
        1. Find channels with EPG but no program data (broken channels)
        2. Gather all available EPG data from all sources
        3. For each broken channel, search for a working replacement
        4. Validate that replacement has actual program data
        5. Apply fixes if not dry run and confidence >= threshold
        6. Generate detailed CSV report and summary message
        """
        try:
            check_hours = settings.get("check_hours", 12)
            allow_epg_without_programs = self._get_bool_setting(settings, "allow_epg_without_programs", False)
            now = timezone.now()
            end_time = now + timedelta(hours=check_hours)

            if allow_epg_without_programs:
                logger.info(f"{PLUGIN_NAME}: Starting Scan & Heal for next {check_hours} hours (program data validation DISABLED)...")
            else:
                logger.info(f"{PLUGIN_NAME}: Starting Scan & Heal for next {check_hours} hours...")

            # STEP 1: Find broken channels (reuse scan logic)
            logger.info(f"{PLUGIN_NAME}: Step 1/6: Finding channels with broken EPG assignments...")

            channels_query = Channel.objects.filter(
                epg_data__isnull=False
            ).select_related('epg_data', 'epg_data__epg_source', 'channel_group')

            # Validate and filter groups
            try:
                channels_query, group_filter_info, groups_used = self._validate_and_filter_groups(
                    settings, logger, channels_query
                )
            except ValueError as e:
                return {"status": "error", "message": str(e), "error": str(e)}

            channels_with_epg = list(channels_query)
            total_channels = len(channels_with_epg)

            # Initialize progress tracking
            self.scan_progress = {"current": 0, "total": total_channels, "status": "running", "start_time": time.time()}
            self._heal_action_id = "scan_and_heal_dry_run" if dry_run else "scan_and_heal_apply"
            self._publish_progress("running", action=self._heal_action_id, current=0, total=total_channels)

            broken_channels = []

            # Pre-fetch EPG IDs that have program data in the time window (avoids N+1 queries)
            epg_ids_with_programs = set(
                ProgramData.objects.filter(
                    end_time__gte=now, start_time__lt=end_time
                ).values_list('epg_id', flat=True).distinct()
            )

            # Find channels with no program data
            for i, channel in enumerate(channels_with_epg):
                self.scan_progress["current"] = i + 1
                if time.time() - getattr(self, "_last_progress_flush", 0) >= 2:
                    self._publish_progress("running", action=self._heal_action_id,
                                           current=i + 1, total=total_channels)

                has_programs = channel.epg_data_id in epg_ids_with_programs

                if not has_programs:
                    broken_channels.append(channel)

            # If no channels are found based on filters
            if total_channels == 0:
                self.scan_progress['status'] = 'idle'
                self._publish_progress("done", action=getattr(self, "_heal_action_id", "scan_and_heal_dry_run"),
                                       current=self.scan_progress.get("current", 0),
                                       total=self.scan_progress.get("total", 0))
                return {
                    "status": "success",
                    "message": "No channels have EPG assignments in the selected groups/profiles. Check your filter settings or assign EPGs to channels first.",
                    "results": {"total_scanned": 0, "broken": 0, "healed": 0}
                }

            logger.info(f"{PLUGIN_NAME}: Found {len(broken_channels)} channels with broken EPG assignments")

            if not broken_channels:
                self.scan_progress['status'] = 'idle'
                self._publish_progress("done", action=getattr(self, "_heal_action_id", "scan_and_heal_dry_run"),
                                       current=self.scan_progress.get("current", 0),
                                       total=self.scan_progress.get("total", 0))
                return {
                    "status": "success",
                    "message": f"No broken EPG assignments found! All {total_channels} channels have program data.",
                    "results": {"total_scanned": total_channels, "broken": 0, "healed": 0}
                }

            # STEP 2: Gather all available EPG data
            logger.info(f"{PLUGIN_NAME}: Step 2/6: Gathering all available EPG data...")

            # Determine which EPG sources to search
            heal_sources_str = settings.get("heal_fallback_sources", "").strip()
            if not heal_sources_str:
                heal_sources_str = settings.get("epg_sources_to_match", "").strip()

            # Get all EPG data with source filtering
            # Create a copy of settings and override epg_sources_to_match if needed
            epg_settings = settings.copy()
            if heal_sources_str:
                epg_settings["epg_sources_to_match"] = heal_sources_str

            all_epg_data = self._get_filtered_epg_data(epg_settings, logger)

            logger.info(f"{PLUGIN_NAME}: Loaded {len(all_epg_data)} EPG entries from available sources")

            if not all_epg_data:
                self.scan_progress['status'] = 'idle'
                self._publish_progress("done", action=getattr(self, "_heal_action_id", "scan_and_heal_dry_run"),
                                       current=self.scan_progress.get("current", 0),
                                       total=self.scan_progress.get("total", 0))
                return {
                    "status": "error",
                    "message": "No EPG data available to search for replacements. Check your EPG sources.", "error": "No EPG data available to search for replacements. Check your EPG sources."
                }

            # STEP 3: Hunt for replacements
            logger.info(f"{PLUGIN_NAME}: Step 3/6: Searching for working replacements...")

            heal_results = []
            replacements_found = 0
            high_confidence_replacements = 0
            confidence_threshold = settings.get("heal_confidence_threshold", 95)

            # Build EPG source name lookup
            epg_source_map = {s['id']: s['name'] for s in self._get_epg_sources(logger)}

            # Build alias map from built-ins + user custom JSON (once per run)
            alias_map = self._build_alias_map(settings, logger)

            # Warm the matcher's normalization caches before the channel loop
            epg_names_for_cache = [e.get('name', '') for e in all_epg_data if e.get('name')]
            try:
                self.fuzzy_matcher.precompute_normalizations(epg_names_for_cache)
            except Exception:
                logger.warning(f"{PLUGIN_NAME}: precompute_normalizations failed, continuing without cache", exc_info=True)

            # Pre-extract EPG callsigns/locations once (big perf win).
            epg_attr_cache = self._build_epg_attr_cache(all_epg_data)

            for i, channel in enumerate(broken_channels):
                self.scan_progress["current"] = total_channels + i + 1
                self.scan_progress["total"] = total_channels + len(broken_channels)

                if (i + 1) % 10 == 0 or (i + 1) == len(broken_channels):
                    logger.info(f"{PLUGIN_NAME}: Processing {i + 1}/{len(broken_channels)} broken channels...")

                # Try to find a working replacement
                replacement_epg, confidence, match_method = self._find_working_replacement(
                    channel, all_epg_data, now, end_time, logger, allow_without_programs=allow_epg_without_programs,
                    epg_ids_with_programs=epg_ids_with_programs,
                    alias_map=alias_map,
                    epg_attr_cache=epg_attr_cache,
                )

                result = {
                    "channel_id": channel.id,
                    "channel_name": channel.name,
                    "channel_number": float(channel.channel_number) if channel.channel_number else None,
                    "channel_group": channel.channel_group.name if channel.channel_group else "No Group",
                    "original_epg_id": channel.epg_data.id,
                    "original_epg_name": channel.epg_data.name,
                    "original_epg_source": channel.epg_data.epg_source.name if channel.epg_data.epg_source else "Unknown",
                    "new_epg_id": None,
                    "new_epg_name": None,
                    "new_epg_source": None,
                    "match_confidence": 0,
                    "match_method": "NO_REPLACEMENT_FOUND",
                    "status": "NO_REPLACEMENT_FOUND",
                }

                if replacement_epg:
                    replacements_found += 1
                    result["new_epg_id"] = replacement_epg.get('id')
                    result["new_epg_name"] = replacement_epg.get('name')

                    # Get source name
                    epg_source_id = replacement_epg.get('epg_source')
                    if epg_source_id:
                        result["new_epg_source"] = epg_source_map.get(epg_source_id, "Unknown")

                    result["match_confidence"] = confidence
                    result["match_method"] = match_method

                    # Determine status based on mode and confidence
                    if dry_run:
                        result["status"] = "REPLACEMENT_PREVIEW"
                    else:
                        if confidence >= confidence_threshold:
                            result["status"] = "HEALED"
                            high_confidence_replacements += 1
                        else:
                            result["status"] = "SKIPPED_LOW_CONFIDENCE"

                # Generate reason for the heal result
                result["reason"] = self._generate_heal_reason(
                    result["status"],
                    result["match_confidence"],
                    result["match_method"],
                    confidence_threshold,
                    allow_without_programs=allow_epg_without_programs
                )

                heal_results.append(result)

            logger.info(f"{PLUGIN_NAME}: Search complete. Found {replacements_found} potential replacements ({high_confidence_replacements} high-confidence)")

            # STEP 4: Process results (already done above)

            # STEP 5: Apply fixes if not dry run
            channels_healed = 0
            if not dry_run and high_confidence_replacements > 0:
                logger.info(f"{PLUGIN_NAME}: Step 4/6: Applying {high_confidence_replacements} high-confidence EPG replacements...")

                associations = []
                for result in heal_results:
                    if result['status'] == 'HEALED' and result['new_epg_id']:
                        associations.append({
                            'channel_id': int(result['channel_id']),
                            'epg_data_id': int(result['new_epg_id'])
                        })

                if associations:
                    try:
                        response = self._batch_set_epg(associations, logger)

                        channels_updated = response.get('channels_updated', 0)
                        channels_healed = channels_updated
                        logger.info(f"{PLUGIN_NAME}: Successfully healed {channels_updated} channels")

                        # Trigger frontend refresh
                        self._trigger_frontend_refresh(settings, logger)
                    except Exception as e:
                        logger.error(f"{PLUGIN_NAME}: Failed to apply EPG replacements: {e}")
                        return {"status": "error", "message": f"Failed to apply EPG replacements: {e}", "error": f"Failed to apply EPG replacements: {e}"}
                    finally:
                        self._record_assignments_written("heal", channels_healed)

            # STEP 6: Generate CSV report and summary
            logger.info(f"{PLUGIN_NAME}: Step 5/6: Generating report...")

            timestamp = progress_status.format_local_now(fmt="%Y%m%d_%H%M%S")
            csv_filename = f"epg_janitor_heal_results_{timestamp}.csv"
            csv_filepath = os.path.join(self.EXPORTS_DIR, csv_filename)
            os.makedirs(self.EXPORTS_DIR, exist_ok=True)

            with open(csv_filepath, 'w', newline='', encoding='utf-8') as csvfile:
                # Write comment header with plugin options
                # A separate name: replacements_found is the counter the summary
                # toast, the progress record and the return payload all read.
                replacements_listed = sum(1 for r in heal_results if r.get('new_epg_id'))
                header_comments = self._generate_csv_header_comments(
                    settings, total_channels,
                    report_title=("Scan and Heal Preview Report" if dry_run
                                  else "Scan and Heal Applied Report"),
                    results=[
                        ("Broken assignments examined", len(heal_results)),
                        ("Replacements found", replacements_listed),
                        ("Replacements written",
                         "none, this was a preview" if dry_run else channels_healed),
                    ])
                for comment_line in header_comments:
                    csvfile.write(comment_line + '\n')

                fieldnames = [
                    'channel_id', 'channel_name', 'channel_number', 'channel_group',
                    'original_epg_name', 'original_epg_source',
                    'new_epg_name', 'new_epg_source',
                    'match_confidence', 'match_method', 'status', 'reason'
                ]
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                for result in heal_results:
                    writer.writerow({
                        'channel_id': result['channel_id'],
                        'channel_name': result['channel_name'],
                        'channel_number': result['channel_number'],
                        'channel_group': result['channel_group'],
                        'original_epg_name': result['original_epg_name'],
                        'original_epg_source': result['original_epg_source'],
                        'new_epg_name': result['new_epg_name'] or 'N/A',
                        'new_epg_source': result['new_epg_source'] or 'N/A',
                        'match_confidence': result['match_confidence'],
                        'match_method': result['match_method'],
                        'status': result['status'],
                        'reason': result['reason']
                    })

            logger.info(f"{PLUGIN_NAME}: Report exported to {csv_filepath}")

            self._prune_after_export(settings, csv_filename)

            # Mark scan as complete
            self.scan_progress['status'] = 'idle'
            self._publish_progress(
                "done", action=getattr(self, "_heal_action_id", "scan_and_heal_dry_run"),
                current=self.scan_progress.get("current", 0),
                total=self.scan_progress.get("total", 0),
                summary={"mode": "applied" if not dry_run else "preview",
                         "healed": high_confidence_replacements if not dry_run else 0,
                         "candidates": replacements_found,
                         "broken": len(broken_channels)})

            # Build summary message
            mode_text = "Dry Run" if dry_run else "Applied"

            message_parts = [
                f"Scan & Heal {mode_text} completed{group_filter_info}:",
                f"• Total channels scanned: {total_channels}",
                f"• Broken EPG assignments: {len(broken_channels)}",
                f"• Working replacements found: {replacements_found}",
            ]

            if not dry_run:
                message_parts.append(f"• High-confidence fixes applied: {high_confidence_replacements}")
                skipped = replacements_found - high_confidence_replacements
                if skipped > 0:
                    message_parts.append(f"• Skipped (low confidence): {skipped}")
                not_fixed = len(broken_channels) - high_confidence_replacements
                if not_fixed > 0:
                    message_parts.append(f"• Could not fix: {not_fixed}")
            else:
                high_conf = sum(1 for r in heal_results if r['match_confidence'] >= confidence_threshold and r['new_epg_id'])
                message_parts.append(f"• Would apply (confidence ≥{confidence_threshold}%): {high_conf}")

            message_parts.append("")
            message_parts.append(f"CSV: {csv_filepath}")

            if dry_run:
                message_parts.append("")
                message_parts.append("Click '🧹 Apply Heal' to apply these fixes.")
            else:
                message_parts.append("")
                message_parts.append("GUI refresh triggered - changes should be visible shortly.")

            return {
                "status": "success",
                "message": "\n".join(message_parts),
                "results": {
                    "total_scanned": total_channels,
                    "broken": len(broken_channels),
                    "replacements_found": replacements_found,
                    "healed": high_confidence_replacements if not dry_run else 0,
                    "csv_file": csv_filepath
                }
            }

        except Exception as e:
            self.scan_progress['status'] = 'idle'
            self._publish_progress("done", action=getattr(self, "_heal_action_id", "scan_and_heal_dry_run"),
                                   current=self.scan_progress.get("current", 0),
                                   total=self.scan_progress.get("total", 0))
            logger.error(f"{PLUGIN_NAME}: Error during Scan & Heal: {str(e)}")
            import traceback
            logger.error(f"{PLUGIN_NAME}: Traceback: {traceback.format_exc()}")
            return {"status": "error", "message": f"Error during Scan & Heal: {str(e)}", "error": f"Error during Scan & Heal: {str(e)}"}

    @staticmethod
    def _filter_phrase(items, lead, noun, parens=False):
        """Notification-safe filter description. Delegates to the Django-free
        ``notification_text`` module (this stays as the historical call site)."""
        return notification_text.filter_phrase(items, lead, noun, parens=parens)

    def _validate_and_filter_groups(self, settings, logger, channels_query):
        """Validate group settings and filter channels accordingly"""
        selected_groups_str = settings.get("selected_groups", "").strip()
        ignore_groups_str = settings.get("ignore_groups", "").strip()
        channel_profile_names_str = settings.get("channel_profile_name", "").strip()

        # Validation: both cannot be used together
        if selected_groups_str and ignore_groups_str:
            raise ValueError("Cannot use both 'Channel Groups' and 'Ignore Groups' at the same time. Please use only one.")

        # Get channel groups via ORM
        try:
            api_groups = list(ChannelGroup.objects.all().values('id', 'name'))
            logger.info(f"{PLUGIN_NAME}: Fetched {len(api_groups)} groups via ORM")
            group_name_to_id = {g['name']: g['id'] for g in api_groups if 'name' in g and 'id' in g}
        except Exception as e:
            logger.warning(f"{PLUGIN_NAME}: Error fetching groups: {e}")
            group_name_to_id = {}

        group_filter_info = ""
        profile_filter_info = ""

        # Handle Channel Profile filtering (supports multiple comma-separated profiles)
        if channel_profile_names_str:
            try:
                # Parse comma-separated profile names
                profile_names = [name.strip() for name in re.split(r'[,\n]+', channel_profile_names_str) if name.strip()]
                logger.info(f"{PLUGIN_NAME}: Filtering by Channel Profile(s): {', '.join(profile_names)}")

                # Fetch all channel profiles via ORM
                profiles = list(ChannelProfile.objects.all().values('id', 'name'))

                # Build a mapping of profile names to IDs (case-insensitive)
                profile_name_to_id = {p['name'].strip().upper(): p['id'] for p in profiles if p.get('name')}

                # Collect all visible channel IDs from all requested profiles
                all_visible_channel_ids = set()
                found_profiles = []
                not_found_profiles = []

                for profile_name in profile_names:
                    profile_name_upper = profile_name.upper()
                    profile_id = profile_name_to_id.get(profile_name_upper)

                    if not profile_id:
                        not_found_profiles.append(profile_name)
                        continue

                    # Fetch visible channel IDs from profile membership via ORM
                    visible_channel_ids = list(
                        ChannelProfileMembership.objects.filter(
                            channel_profile_id=profile_id,
                            enabled=True
                        ).values_list('channel_id', flat=True)
                    )

                    if visible_channel_ids:
                        all_visible_channel_ids.update(visible_channel_ids)
                        found_profiles.append(profile_name)
                        logger.info(f"{PLUGIN_NAME}: Profile '{profile_name}' has {len(visible_channel_ids)} visible channels")

                # Report any profiles that weren't found
                if not_found_profiles:
                    available_profiles = ', '.join([p['name'] for p in profiles if p.get('name')])
                    logger.warning(f"{PLUGIN_NAME}: Profile(s) not found: {', '.join(not_found_profiles)}. Available profiles: {available_profiles}")

                # Check if we found at least one profile with channels
                if not all_visible_channel_ids:
                    if not_found_profiles and not found_profiles:
                        available_profiles = ', '.join([p['name'] for p in profiles if p.get('name')])
                        raise ValueError(f"None of the specified Channel Profiles were found: {', '.join(profile_names)}. Available profiles: {available_profiles}")
                    else:
                        raise ValueError(f"The specified Channel Profile(s) have no visible channels: {', '.join(found_profiles if found_profiles else profile_names)}")

                logger.info(f"{PLUGIN_NAME}: Total unique channels across {len(found_profiles)} profile(s): {len(all_visible_channel_ids)}")

                # Filter channels to only those visible in any of the profiles
                channels_query = channels_query.filter(id__in=list(all_visible_channel_ids))

                if len(found_profiles) == 1:
                    profile_filter_info = f" in profile '{found_profiles[0]}'"
                else:
                    profile_filter_info = self._filter_phrase(found_profiles, "in", "profiles")

            except ValueError:
                # Re-raise ValueError for proper error handling
                raise
            except Exception as e:
                logger.error(f"{PLUGIN_NAME}: Error filtering by Channel Profile(s): {e}")
                import traceback
                logger.error(f"{PLUGIN_NAME}: Traceback: {traceback.format_exc()}")
                raise ValueError(f"Error filtering by Channel Profile(s) '{channel_profile_names_str}': {e}") from e

        # Handle selected groups (include only these)
        if selected_groups_str:
            selected_groups = [g.strip() for g in re.split(r'[,\n]+', selected_groups_str) if g.strip()]
            if group_name_to_id:
                matched_groups, _ = wildcard_match.expand_patterns(
                    selected_groups, list(group_name_to_id), ci_plain=False)
                valid_group_ids = [group_name_to_id[name] for name in matched_groups]
                if not valid_group_ids:
                    raise ValueError(f"None of the specified groups were found: {', '.join(selected_groups)}")
                channels_query = channels_query.filter(channel_group_id__in=valid_group_ids)
                resolved = matched_groups
            else:
                channels_query = channels_query.filter(channel_group__name__in=selected_groups)
                resolved = selected_groups

            logger.info(f"{PLUGIN_NAME}: Filtering to groups: {', '.join(resolved)}")
            group_filter_info = self._filter_phrase(resolved, "in", "groups")

        # Handle ignore groups (exclude these)
        elif ignore_groups_str:
            ignore_groups = [g.strip() for g in re.split(r'[,\n]+', ignore_groups_str) if g.strip()]
            if group_name_to_id:
                matched_ignore, _ = wildcard_match.expand_patterns(
                    ignore_groups, list(group_name_to_id), ci_plain=False)
                ignore_group_ids = [group_name_to_id[name] for name in matched_ignore]
                if ignore_group_ids:
                    channels_query = channels_query.exclude(channel_group_id__in=ignore_group_ids)
                else:
                    logger.warning(f"{PLUGIN_NAME}: None of the ignore groups were found: {', '.join(ignore_groups)}")
                resolved = matched_ignore or ignore_groups
            else:
                channels_query = channels_query.exclude(channel_group__name__in=ignore_groups)
                resolved = ignore_groups

            logger.info(f"{PLUGIN_NAME}: Ignoring groups: {', '.join(resolved)}")
            group_filter_info = self._filter_phrase(resolved, "ignoring", "groups", parens=True)

        # Combine filter info messages
        combined_filter_info = profile_filter_info + group_filter_info

        return channels_query, combined_filter_info, selected_groups_str or ignore_groups_str or channel_profile_names_str

    def _get_epg_sources(self, logger):
        """Fetch all EPG sources via Django ORM."""
        return list(EPGSource.objects.all().values('id', 'name', 'priority', 'is_active'))

    def _batch_set_epg(self, associations, logger, skip_current_parse=False):
        """Set EPG data on channels via Django ORM.

        Args:
            associations: list of dicts with 'channel_id' and 'epg_data_id'

        Returns:
            dict with 'channels_updated' and 'programs_queued' counts

        bulk_update sends no post_save signal, and that signal is what makes
        Dispatcharr parse programmes for a newly assigned EPG entry. Without
        the explicit dispatch below, an assigned channel shows no guide until
        its source's next scheduled refresh.
        """
        if not associations:
            return {'channels_updated': 0, 'programs_queued': 0}
        channel_ids = [a['channel_id'] for a in associations]
        channels = {ch.id: ch for ch in Channel.objects.filter(id__in=channel_ids)}
        to_update = []
        changed_epg_ids = set()
        for a in associations:
            ch = channels.get(a['channel_id'])
            if ch:
                if ch.epg_data_id != a['epg_data_id'] and a['epg_data_id']:
                    changed_epg_ids.add(a['epg_data_id'])
                ch.epg_data_id = a['epg_data_id']
                to_update.append(ch)
        if to_update:
            with transaction.atomic():
                Channel.objects.bulk_update(to_update, ['epg_data_id'])
        logger.info(f"{PLUGIN_NAME}: Batch set EPG for {len(to_update)} channels")
        if skip_current_parse and changed_epg_ids:
            # Dispatcharr re-parses every id it is given (2 min each on a large guru
            # file); an entry that already has programmes ending after now needs none.
            try:
                current = set(ProgramData.objects.filter(
                    epg_id__in=changed_epg_ids, end_time__gt=timezone.now()
                ).values_list("epg_id", flat=True).distinct())
                changed_epg_ids -= current
            except Exception as e:
                logger.warning(f"{PLUGIN_NAME}: Could not check existing programmes ({e}); "
                               f"queueing the parse for every newly assigned entry")
        queued = self._queue_program_parse(changed_epg_ids, logger)
        return {'channels_updated': len(to_update), 'programs_queued': queued}

    def _queue_program_parse(self, epg_ids, logger):
        """Queue Dispatcharr's programme parse for newly assigned EPG ids.

        A failure here is logged and never raised: the assignment is already
        committed, and the source's scheduled refresh still parses it later.
        """
        if not epg_ids:
            return 0
        try:
            from apps.epg.tasks import dispatch_program_refresh_for_epg_ids  # lazy: heavy import graph
            queued = dispatch_program_refresh_for_epg_ids(sorted(epg_ids))
        except Exception as e:
            logger.warning(f"{PLUGIN_NAME}: Could not queue the programme parse for "
                           f"{len(epg_ids)} newly assigned EPG entries ({e}); they "
                           f"get programmes at their source's next refresh")
            return 0
        logger.info(f"{PLUGIN_NAME}: Queued the programme parse for {queued} EPG entries")
        return queued

    def _bulk_update_channels(self, updates, fields, logger):
        """Bulk update Channel instances via Django ORM.

        Args:
            updates: list of dicts with 'id' and fields to update
            fields: list of field names to update
        """
        if not updates:
            return
        channel_ids = [u['id'] for u in updates]
        channels = {ch.id: ch for ch in Channel.objects.filter(id__in=channel_ids)}
        to_update = []
        for u in updates:
            ch = channels.get(u['id'])
            if ch:
                for field in fields:
                    if field in u:
                        setattr(ch, field, u[field])
                to_update.append(ch)
        if to_update:
            with transaction.atomic():
                Channel.objects.bulk_update(to_update, fields)
        logger.info(f"{PLUGIN_NAME}: Bulk updated {len(to_update)} channels (fields: {', '.join(fields)})")

    def _trigger_frontend_refresh(self, settings, logger):
        """Trigger frontend channel list refresh via WebSocket"""
        try:
            send_websocket_update('updates', 'update', {
                "type": "plugin",
                "plugin": self.name,
                "message": "Channels updated by EPG Janitor"
            })
            logger.info(f"{PLUGIN_NAME}: Frontend refresh triggered via WebSocket")
            return True
        except Exception as e:
            logger.warning(f"{PLUGIN_NAME}: Could not trigger frontend refresh: {e}")
        return False

    # The watchdog settings govern a background job that writes no export, so
    # they would be noise in a report about a matching run. Everything else the
    # form declares is reported, derived rather than listed by hand: an
    # inclusion list means a setting added later is absent from every export
    # until somebody remembers it, which is a silent omission. This fails
    # towards reporting too much instead.
    _REPORT_EXCLUDED_PREFIXES = ("_section_", "watchdog_")

    @classmethod
    def _reported_settings(cls):
        return tuple(f["id"] for f in cls._base_fields
                     if not f["id"].startswith(cls._REPORT_EXCLUDED_PREFIXES))

    @staticmethod
    def _select_enabled_databases(available_databases, settings):
        """Which channel databases a run may draw names from.

        The one place this is decided. run() uses it to configure the matcher and
        the CSV preamble uses it to report what the run did, so the report cannot
        name a database the run never loaded.

        Only databases that actually ship are considered, and a stored value must
        be exactly True: Dispatcharr never prunes a stored setting when its field
        is removed, so a dropped country would otherwise be reported forever.
        When no toggle has ever been saved, the field defaults apply, which is
        every database if only one ships and otherwise the United States one.
        """
        settings = settings or {}
        has_any_db_setting = any(key.startswith("enable_db_") for key in settings)
        enabled = []
        if available_databases:
            single_database = len(available_databases) == 1
            for db in available_databases:
                db_key = f"enable_db_{db['id']}"
                if db_key in settings:
                    if settings[db_key] is True:
                        enabled.append(db['id'])
                elif not has_any_db_setting:
                    if single_database or db['id'].upper() == 'US':
                        enabled.append(db['id'])
        enabled.sort()
        return enabled

    def _enabled_databases(self, settings):
        """The databases the run could draw names from, rendered for the report."""
        try:
            available = self._get_channel_databases()
        except Exception as exc:
            LOGGER.warning(f"{PLUGIN_NAME}: could not list channel databases for the "
                           f"report: {exc}")
            return "(could not be read)"
        enabled = self._select_enabled_databases(available, settings)
        return ", ".join(enabled) if enabled else "none"

    @classmethod
    def _declared_field(cls, setting_id):
        for field in cls._base_fields:
            if field.get("id") == setting_id:
                return field
        return {}

    def _report_setting_value(self, setting_id, settings):
        """One setting, rendered for a person reading the export.

        The value shown is the value the run USED, so a setting left at its
        default reports that default rather than "(not set)". Booleans read as
        Yes and No, and a bare threshold number is given its scale.
        """
        field = self._declared_field(setting_id)
        default = field.get("default", "")

        if field.get("type") == "boolean":
            # _get_bool_setting is the class's one rule for reading a stored
            # boolean, and it already handles the strings Dispatcharr sometimes
            # saves instead of a bool. A second rule here would drift from it.
            return "Yes" if self._get_bool_setting(settings, setting_id, default) else "No"

        value = settings.get(setting_id, default)
        if value is None:
            value = default

        if setting_id in ("automatch_confidence_threshold", "heal_confidence_threshold"):
            return f"{value} out of 100, higher is stricter"

        if setting_id == "check_hours":
            return f"{value} hours ahead of now"

        if setting_id == "csv_retention_days":
            days = self._retention_days(value)
            if days <= 0:
                return "0, so every export is kept"
            return f"{days} days, older exports of this plugin are deleted after each run"

        if setting_id == "custom_aliases":
            raw = str(value).strip()
            if not raw:
                return "(not set)"
            try:
                parsed = json.loads(raw)
            except ValueError:
                return "(not valid JSON, so it was ignored and the built-in aliases used)"
            if not isinstance(parsed, dict):
                return "(not a JSON object, so it was ignored)"
            return f"{len(parsed)} custom alias key(s): " + ", ".join(sorted(parsed))

        if setting_id == "bad_epg_suffix":
            # Its leading space is part of the value and the form says so,
            # so show it quoted rather than stripping it away. Newlines are
            # collapsed for the same reason as below.
            suffix = " ".join(str(value).split(chr(10)))
            return f'"{suffix}"' if str(value) else "(not set)"

        # One preamble line per setting, so any newline inside the value has to
        # go: a textarea holding one channel group per line would otherwise emit
        # continuation lines carrying no # at all, which a spreadsheet reads as
        # data and the analysis tool in tools/ reads as the column header row.
        text = ", ".join(part.strip() for part in str(value).splitlines() if part.strip())
        if not text:
            if setting_id == "epg_sources_to_match":
                return ("(not set, so every active EPG source is eligible, "
                        "including foreign-country guides)")
            return "(not set)"
        return text

    def _generate_csv_header_comments(self, settings, total_channels,
                                      report_title="Export Report", results=None):
        """Build the commented preamble that opens every CSV this plugin writes.

        Args:
            settings: the live settings dictionary passed to run()
            total_channels: how many channels the run processed
            report_title: what this particular export is, shown on the first line
            results: optional sequence of (label, value) pairs saying what the
                run DID, printed above the settings because that is what a
                reader wants first

        Returns:
            List of comment strings, every one of them starting with a #.

        Everything here is plain ASCII on purpose. A spreadsheet opening a CSV
        under a different codepage turns a non-ASCII character into mojibake.
        No credential is recorded, and this plugin holds none.
        """
        header_lines = []
        header_lines.append(f"# EPG Janitor v{self.version} - {report_title}")
        header_lines.append(
            "# This file was written by the EPG Janitor plugin for Dispatcharr. "
            "Every line starting with a # is a description of the run, not data: "
            "tell your spreadsheet to skip comment lines, and read the column "
            "headings from the first line that does not start with a #.")
        header_lines.append(
            f"# Generated: {progress_status.format_local_now(fmt='%Y-%m-%d %H:%M:%S %Z')}")
        header_lines.append("#")

        header_lines.append("# What this run did:")
        header_lines.append(f"#   Channels processed: {total_channels}")
        for label, value in (results or []):
            header_lines.append(f"#   {label}: {value}")
        header_lines.append("#")

        header_lines.append("# Settings used:")
        header_lines.append(f"#   Channel Databases: {self._enabled_databases(settings)}")
        for setting_id in self._reported_settings():
            label = self._declared_field(setting_id).get("label", setting_id)
            header_lines.append(
                f"#   {label}: {self._report_setting_value(setting_id, settings)}")

        header_lines.append("#")
        return header_lines

    def run(self, action, params, context):
        """Main plugin entry point"""
        # An m3u_refresh event for an account that is not pinned returns before any
        # other work: no settings rewrite, no schedule sync and no database read.
        # Every refresh of every account reaches this method.
        if action == pinned_epg.APPLY_ACTION:
            account = pinned_epg.event_account(params)
            if account is not None and not self._pinned_account_applies(account, context):
                return {"status": "ok",
                        "message": "Pinned EPG: this event is not from a pinned account, so nothing was done."}
        context = self._with_legacy_settings(context)
        try:
            storage.check_context(PluginConfig.STORAGE_LAYOUT, context, LOGGER)
        except Exception:
            pass  # a diagnostic warning must never fail the action
        return self._run_action(action, params, context)

    def _run_action(self, action, params, context):
        """Main plugin entry point"""
        LOGGER.info(f"{PLUGIN_NAME}: run called with action: {action}")

        try:
            # Get settings from context
            settings = context.get("settings", {})
            logger = context.get("logger", LOGGER)

            # Arm/disarm the freshness watchdog Beat schedule from current settings.
            # A scheduling hiccup must never break an action.
            try:
                watchdog_sync_schedule(settings)
            except Exception as e:
                LOGGER.warning(f"{PLUGIN_NAME}: watchdog schedule sync failed: {e}")

            # Handle channel database selection from boolean fields
            # Get list of available databases
            available_databases = self._get_channel_databases()

            # Determine if this is first run (no database settings saved yet)
            enabled_databases = self._select_enabled_databases(
                available_databases, settings)

            # Ensure fuzzy matcher has country_codes attribute (backward compatibility)
            if not hasattr(self.fuzzy_matcher, 'country_codes'):
                self.fuzzy_matcher.country_codes = None
                LOGGER.warning(f"{PLUGIN_NAME}: FuzzyMatcher missing country_codes attribute, initialized to None")

            # Check if fuzzy matcher has reload_databases method (backward compatibility)
            if not hasattr(self.fuzzy_matcher, 'reload_databases'):
                LOGGER.warning(f"{PLUGIN_NAME}: FuzzyMatcher missing reload_databases method. Please update fuzzy_matcher.py to the latest version.")
            else:
                if enabled_databases:
                    # Reload fuzzy matcher with enabled databases
                    current_codes = self.fuzzy_matcher.country_codes
                    new_codes = enabled_databases

                    # Only reload if the selection has changed
                    if current_codes != new_codes:
                        LOGGER.info(f"{PLUGIN_NAME}: Loading channel databases for: {', '.join(enabled_databases)}")
                        success = self.fuzzy_matcher.reload_databases(country_codes=new_codes)
                        if not success:
                            return {
                                "status": "error",
                                "message": f"Failed to load channel databases: {', '.join(enabled_databases)}. Please verify the database files exist.", "error": f"Failed to load channel databases: {', '.join(enabled_databases)}. Please verify the database files exist."
                            }
                        LOGGER.info(f"{PLUGIN_NAME}: Successfully loaded {len(enabled_databases)} channel database(s)")
                else:
                    # If no databases are enabled, ensure all databases are loaded
                    if self.fuzzy_matcher.country_codes is not None:
                        LOGGER.info(f"{PLUGIN_NAME}: No databases enabled, loading all available databases")
                        self.fuzzy_matcher.reload_databases(country_codes=None)

            # Update fuzzy matcher category settings from user preferences
            self.fuzzy_matcher.ignore_quality = self._get_bool_setting(settings, "ignore_quality_tags", True)
            self.fuzzy_matcher.ignore_regional = self._get_bool_setting(settings, "ignore_regional_tags", True)
            self.fuzzy_matcher.ignore_geographic = self._get_bool_setting(settings, "ignore_geographic_tags", True)
            self.fuzzy_matcher.ignore_misc = self._get_bool_setting(settings, "ignore_misc_tags", True)

            action_map = {
                "validate_settings": self.validate_settings_action,
                "preview_auto_match": self.preview_auto_match_action,
                "apply_auto_match": self.apply_auto_match_action,
                "scan_missing_epg": self.scan_missing_epg_action,
                "scan_and_heal_dry_run": self.scan_and_heal_dry_run_action,
                "scan_and_heal_apply": self.scan_and_heal_apply_action,
                "export_results": self.export_results_action,
                "get_summary": self.get_summary_action,
                "remove_epg_assignments": self.remove_epg_assignments_action,
                "remove_epg_by_regex": self.remove_epg_by_regex_action,
                "remove_all_epg_from_groups": self.remove_all_epg_from_groups_action,
                "add_bad_epg_suffix": self.add_bad_epg_suffix_action,
                "remove_epg_from_hidden": self.remove_epg_from_hidden_action,
                "preview_pinned_epg": self.preview_pinned_epg_action,
                "apply_pinned_epg": self.apply_pinned_epg_action,
                "clear_csv_exports": self.clear_csv_exports_action,
                "watchdog_run_check_now": self.watchdog_run_check_now_action,
            }

            if action not in action_map:
                return {
                    "status": "error",
                    "message": f"Unknown action: {action}", "error": f"Unknown action: {action}",
                    "available_actions": list(action_map.keys())
                }

            # Pass context to actions that need it
            if action in ["scan_missing_epg", "preview_auto_match", "apply_auto_match", "scan_and_heal_dry_run", "scan_and_heal_apply"]:
                return action_map[action](settings, logger, context)
            else:
                return action_map[action](settings, logger)

        except Exception as e:
            self.scan_progress['status'] = 'idle'
            LOGGER.error(f"Error in plugin run: {str(e)}")
            return {"status": "error", "message": str(e), "error": str(e)}

    # How long _run_scan_adaptive blocks the HTTP response waiting for a
    # worker before handing it off to the 📊 Status / Results button. Jobs
    # shorter than this feel synchronous — their results are returned inline.
    _ADAPTIVE_WAIT_SECONDS = 10

    def _run_scan_adaptive(self, worker, context=None):
        """Run a scan worker adaptively: synchronous-feeling for fast jobs,
        background for slow ones.

        The worker always runs in a background thread, but the request
        blocks for up to _ADAPTIVE_WAIT_SECONDS. If the worker finishes in
        that window its real result dict is returned inline and the action
        card shows it directly. If it is still running, a 'started' message
        is returned and the user watches it via 📊 Status / Results — the
        worker keeps updating the progress file and results as it goes.

        Single-flight: an overlapping run is rejected. The flag is claimed
        under the lock; the worker thread clears it when it finishes.
        """
        with self._scan_lock:
            if self._scan_busy():
                return {"status": "ok",
                        "message": "⏳ A scan is already running — "
                                   "click 📊 Status / Results to watch it."}
            self._sync_scan_active = True

        # Dispatcharr 0.34 runs actions inside a Celery task whose banner
        # shows the returned result. A daemon thread would end that task at
        # once, so inside a task the scan runs here and returns its result.
        if self._in_celery_task():
            return self._run_scan_inline(worker, context)

        holder = {}

        def _run():
            self._scan_worker_body(worker, holder)

        t = threading.Thread(target=_run, daemon=True, name="epgj-scan")
        t.start()
        t.join(timeout=self._ADAPTIVE_WAIT_SECONDS)

        if not t.is_alive():
            # Finished inside the wait window — return the real result inline.
            return holder.get("result",
                              {"status": "ok", "message": "Scan complete."})
        # Still running — hand off to the Status / Results button.
        return {"status": "ok",
                "message": "▶️ Scan started — this one is taking a while. "
                           "Click 📊 Status / Results to watch progress and "
                           "see the results when it finishes."}

    @staticmethod
    def _in_celery_task():
        """True when this code runs inside a Celery task.

        Dispatcharr 0.34 runs every plugin action through the
        run_plugin_action task; 0.33 and earlier run them in the uWSGI
        request. Never raises; False when Celery is absent.
        """
        try:
            from celery import current_task
            if current_task is None:
                return False
            # A real task id is a string. The test stub of celery answers any
            # attribute with a MagicMock, which must not count as a task.
            task_id = getattr(current_task.request, "id", None)
            return isinstance(task_id, str) and bool(task_id)
        except Exception:
            return False

    def _scan_worker_body(self, worker, holder):
        """Run one scan worker and do the bookkeeping every scan needs: the
        error record, clearing the single-flight flag and closing this
        thread's DB connections. Shared by the thread and inline paths."""
        try:
            holder["result"] = worker()
        except Exception as e:
            LOGGER.error(f"{PLUGIN_NAME}: scan thread failed: {e}")
            holder["result"] = {"status": "error",
                                "message": f"Scan failed: {e}"}
            # Clear any 'running' record the worker left behind, otherwise
            # _scan_busy() stays stuck and blocks every later scan.
            try:
                self._publish_progress("done", summary={"error": str(e)[:200]})
            except Exception:
                pass
        finally:
            with self._scan_lock:
                self._sync_scan_active = False
            # A manually-spawned thread never gets Django's
            # request_finished signal, so close this thread's DB
            # connections explicitly or they leak per scan.
            try:
                from django.db import connections
                connections.close_all()
            except Exception:
                pass

    def _run_scan_inline(self, worker, context):
        """Run a scan in the calling Celery task and return its real result,
        so Dispatcharr's task banner shows the outcome. Progress goes to the
        task's report_progress callable when the context carries one."""
        reporter = context.get("report_progress") if isinstance(context, dict) else None
        self._task_reporter = reporter if callable(reporter) else None
        holder = {}
        try:
            self._scan_worker_body(worker, holder)
        finally:
            self._task_reporter = None
        return holder.get("result", {"status": "ok", "message": "Scan complete."})

    def _forward_task_progress(self, status, action, current, total):
        """Send a progress record to the task reporter, if this scan has one.
        Never raises."""
        reporter = getattr(self, "_task_reporter", None)
        if reporter is None:
            return
        label = progress_status.ACTION_LABELS.get(action, "Scan")
        try:
            if status == "done":
                reporter(100, f"{label} finished")
            elif status == "running" and total:
                cur = int(current or 0)
                tot = int(total)
                pct = max(0, min(100, int(cur * 100 / tot)))
                reporter(pct, f"{label} {cur}/{tot}")
        except Exception as e:
            LOGGER.debug(f"{PLUGIN_NAME}: task progress report failed: {e}")

    def preview_auto_match_action(self, settings, logger, context=None):
        """Preview auto-match without applying changes."""
        return self._run_scan_adaptive(
            lambda: self._auto_match_channels(settings, logger, dry_run=True), context)

    def apply_auto_match_action(self, settings, logger, context=None):
        """Apply auto-match and assign EPG to channels."""
        return self._run_scan_adaptive(
            lambda: self._auto_match_channels(settings, logger, dry_run=False), context)

    def scan_and_heal_dry_run_action(self, settings, logger, context=None):
        """Scan for broken EPG and find replacements (preview only)."""
        return self._run_scan_adaptive(
            lambda: self._scan_and_heal_worker(settings, logger, context, dry_run=True), context)

    def scan_and_heal_apply_action(self, settings, logger, context=None):
        """Scan for broken EPG and apply validated replacements."""
        return self._run_scan_adaptive(
            lambda: self._scan_and_heal_worker(settings, logger, context, dry_run=False), context)

    def scan_missing_epg_action(self, settings, logger, context=None):
        """Scan for channels with EPG assignments but no program data."""
        return self._run_scan_adaptive(
            lambda: self._scan_missing_epg_worker(settings, logger, context), context)

    def _scan_missing_epg_worker(self, settings, logger, context=None):
        """Scan for channels with EPG but no program data"""
        try:
            check_hours = settings.get("check_hours", 12)
            now = timezone.now()
            end_time = now + timedelta(hours=check_hours)

            logger.info(f"{PLUGIN_NAME}: Starting EPG scan for next {check_hours} hours...")

            # Get all channels that have EPG data assigned
            channels_query = Channel.objects.filter(
                epg_data__isnull=False
            ).select_related('epg_data', 'epg_data__epg_source', 'channel_group')

            # Validate and filter groups
            try:
                channels_query, group_filter_info, groups_used = self._validate_and_filter_groups(
                    settings, logger, channels_query
                )
            except ValueError as e:
                return {"status": "error", "message": str(e), "error": str(e)}

            channels_with_epg = list(channels_query)
            total_channels = len(channels_with_epg)
            logger.info(f"{PLUGIN_NAME}: Found {total_channels} channels with EPG assignments")

            # Initialize progress tracking
            self.scan_progress = {"current": 0, "total": total_channels, "status": "running", "start_time": time.time()}
            self._publish_progress("running", action="scan_missing_epg", current=0, total=total_channels)

            channels_with_no_data = []

            # Pre-fetch EPG IDs that have program data in the time window (avoids N+1 queries)
            epg_ids_with_programs = set(
                ProgramData.objects.filter(
                    end_time__gte=now, start_time__lt=end_time
                ).values_list('epg_id', flat=True).distinct()
            )

            # Check each channel for program data in the specified timeframe
            for i, channel in enumerate(channels_with_epg):
                self.scan_progress["current"] = i + 1
                if time.time() - getattr(self, "_last_progress_flush", 0) >= 2:
                    self._publish_progress("running", action="scan_missing_epg",
                                           current=i + 1, total=total_channels)

                has_programs = channel.epg_data_id in epg_ids_with_programs

                if not has_programs:
                    channel_info = {
                        "channel_id": channel.id,
                        "channel_name": channel.name,
                        "channel_number": float(channel.channel_number) if channel.channel_number else None,
                        "channel_group": channel.channel_group.name if channel.channel_group else "No Group",
                        "epg_channel_id": channel.epg_data.tvg_id,
                        "epg_channel_name": channel.epg_data.name,
                        "epg_source": channel.epg_data.epg_source.name if channel.epg_data.epg_source else "No Source",
                        "scanned_at": datetime.now().isoformat()
                    }
                    channels_with_no_data.append(channel_info)

            # If no channels are found based on filters
            if total_channels == 0:
                self.scan_progress['status'] = 'idle'
                self._publish_progress("done", action="scan_missing_epg",
                                       current=self.scan_progress.get("current", 0),
                                       total=self.scan_progress.get("total", 0))
                return {
                    "status": "success",
                    "message": "No channels have EPG assignments in the selected groups/profiles. Check your filter settings or assign EPGs to channels first.",
                }

            # Mark scan as complete
            self.scan_progress['status'] = 'idle'
            self._publish_progress("done", action="scan_missing_epg",
                                   current=self.scan_progress.get("current", 0),
                                   total=self.scan_progress.get("total", 0))

            # Save results
            results = {
                "scan_time": progress_status.format_local_now(fmt="%Y-%m-%d %H:%M %Z"),
                "check_hours": check_hours,
                "selected_groups": settings.get("selected_groups", "").strip(),
                "ignore_groups": settings.get("ignore_groups", "").strip(),
                "total_channels_with_epg": total_channels,
                "channels_missing_data": len(channels_with_no_data),
                "channels": channels_with_no_data
            }

            storage.atomic_write_json(self.results_file, results)

            self.last_results = channels_with_no_data

            logger.info(f"{PLUGIN_NAME}: EPG scan complete. Found {len(channels_with_no_data)} channels with missing program data")

            # Set completion message
            self.completion_message = f"EPG scan completed. Found {len(channels_with_no_data)} channels with missing program data."

            # Create summary message
            if channels_with_no_data:
                message_parts = [
                    f"🔍 EPG scan complete — next {check_hours}h{group_filter_info}",
                    f"• Channels with EPG: {total_channels}",
                    f"• Missing program data: {len(channels_with_no_data)}",
                    "",
                    "Click 📄 Export CSV for the full list, "
                    "or ❌ Remove Bad EPG to clear them.",
                ]
            else:
                message_parts = [
                    f"🔍 EPG scan complete — next {check_hours}h{group_filter_info}",
                    f"• Channels with EPG: {total_channels}",
                    "✅ All channels have program data — no issues found.",
                ]

            return {
                "status": "success",
                "message": "\n".join(message_parts),
                "results": {
                    "total_scanned": total_channels,
                    "missing_data": len(channels_with_no_data)
                }
            }

        except Exception as e:
            self.scan_progress['status'] = 'idle'
            self._publish_progress("done", action="scan_missing_epg",
                                   current=self.scan_progress.get("current", 0),
                                   total=self.scan_progress.get("total", 0))
            logger.error(f"{PLUGIN_NAME}: Error during EPG scan: {str(e)}")
            return {"status": "error", "message": f"Error during EPG scan: {str(e)}", "error": f"Error during EPG scan: {str(e)}"}

    def remove_epg_assignments_action(self, settings, logger):
        """Remove EPG assignments from channels that were found missing program data in the last scan"""
        if not os.path.exists(self.results_file):
            return {"status": "error", "message": "No scan results found. Please click '🔍 Scan Missing' first.", "error": "No scan results found. Please click '🔍 Scan Missing' first."}

        try:
            # Load the last scan results
            with open(self.results_file) as f:
                results = json.load(f)

            channels_with_missing_data = results.get('channels', [])
            if not channels_with_missing_data:
                return {"status": "success", "message": "No channels with missing EPG data found in the last scan."}

            # Extract channel IDs that need EPG removal
            channel_ids_to_update = [channel['channel_id'] for channel in channels_with_missing_data]

            logger.info(f"{PLUGIN_NAME}: Removing EPG assignments from {len(channel_ids_to_update)} channels...")

            # Prepare bulk update payload to remove EPG assignments (set epg_data_id to null)
            payload = []
            for channel_id in channel_ids_to_update:
                payload.append({
                    'id': channel_id,
                    'epg_data_id': None  # This removes the EPG assignment
                })

            # Perform bulk update via ORM
            if payload:
                logger.info(f"{PLUGIN_NAME}: Removing EPG assignments for {len(payload)} channels")
                self._bulk_update_channels(payload, ['epg_data_id'], logger)
                logger.info(f"{PLUGIN_NAME}: Successfully removed EPG assignments from {len(payload)} channels")

                # Trigger M3U refresh to update the GUI
                self._trigger_frontend_refresh(settings, logger)

                return {
                    "status": "success",
                    "message": f"Successfully removed EPG assignments from {len(payload)} channels with missing program data.\n\nGUI refresh triggered - the changes should be visible in the interface shortly."
                }
            else:
                return {"status": "success", "message": "No channels needed EPG assignment removal."}

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error removing EPG assignments: {str(e)}")
            return {"status": "error", "message": f"Error removing EPG assignments: {str(e)}", "error": f"Error removing EPG assignments: {str(e)}"}

    def add_bad_epg_suffix_action(self, settings, logger):
        """Add suffix to channels that were found missing program data in the last scan"""
        if not os.path.exists(self.results_file):
            return {"status": "error", "message": "No scan results found. Please click '🔍 Scan Missing' first.", "error": "No scan results found. Please click '🔍 Scan Missing' first."}

        try:
            bad_epg_suffix = settings.get("bad_epg_suffix", " [BadEPG]")
            if not bad_epg_suffix:
                return {"status": "error", "message": "Please configure a Bad EPG Suffix in the plugin settings.", "error": "Please configure a Bad EPG Suffix in the plugin settings."}

            # Check if EPG removal is also requested
            remove_epg_enabled = settings.get("remove_epg_with_suffix", False)

            # Load the last scan results
            with open(self.results_file) as f:
                results = json.load(f)

            channels_with_missing_data = results.get('channels', [])
            if not channels_with_missing_data:
                return {"status": "success", "message": "No channels with missing EPG data found in the last scan."}

            # Get current channel names via ORM to ensure we have the latest data
            channel_ids = [ch['channel_id'] for ch in channels_with_missing_data]
            channel_id_to_name = dict(
                Channel.objects.filter(id__in=channel_ids).values_list('id', 'name')
            )

            # Prepare bulk update payload to add suffix (and optionally remove EPG)
            payload = []

            for channel in channels_with_missing_data:
                channel_id = channel['channel_id']
                current_name = channel_id_to_name.get(channel_id, channel['channel_name'])

                # Only add suffix if it is not already present
                if not current_name.endswith(bad_epg_suffix):
                    new_name = f"{current_name}{bad_epg_suffix}"
                    update_payload = {
                        'id': channel_id,
                        'name': new_name
                    }

                    # Also remove EPG if enabled
                    if remove_epg_enabled:
                        update_payload['epg_data_id'] = None

                    payload.append(update_payload)
                else:
                    logger.info(f"{PLUGIN_NAME}: Channel '{current_name}' already has the suffix, skipping")

            if not payload:
                return {"status": "success", "message": f"No channels needed the suffix '{bad_epg_suffix}' - all channels already have it or no channels found."}

            action_description = f"Adding suffix '{bad_epg_suffix}' to {len(payload)} channels"
            if remove_epg_enabled:
                action_description += " and removing their EPG assignments"
            logger.info(f"{PLUGIN_NAME}: {action_description}...")

            # Perform bulk update via ORM
            update_fields = ['name']
            if remove_epg_enabled:
                update_fields.append('epg_data_id')
            self._bulk_update_channels(payload, update_fields, logger)
            logger.info(f"{PLUGIN_NAME}: Successfully completed bulk update for {len(payload)} channels")

            # Trigger M3U refresh to update the GUI
            self._trigger_frontend_refresh(settings, logger)

            # Per-channel detail lives in the channel grid; the UI caps
            # notification text at ~380 chars, so keep this short.
            message_parts = [
                f"🏷️ Added suffix '{bad_epg_suffix}' to {len(payload)} "
                f"channels with missing EPG data."
            ]
            if remove_epg_enabled:
                message_parts.append("Also removed their EPG assignments.")
            message_parts.append("")
            message_parts.append("GUI refresh triggered — changes should be visible shortly.")

            return {
                "status": "success",
                "message": "\n".join(message_parts)
            }

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error adding Bad EPG suffix: {str(e)}")
            return {"status": "error", "message": f"Error adding Bad EPG suffix: {str(e)}", "error": f"Error adding Bad EPG suffix: {str(e)}"}

    def remove_epg_from_hidden_action(self, settings, logger):
        """Remove EPG data from all hidden/disabled channels in the selected profile(s) and set to dummy EPG"""
        try:
            logger.info(f"{PLUGIN_NAME}: Starting EPG removal from hidden channels...")

            # Validate required settings
            channel_profile_name = settings.get("channel_profile_name", "").strip()
            if not channel_profile_name:
                return {
                    "status": "error",
                    "message": "Channel Profile Name is required. Please configure it in settings.", "error": "Channel Profile Name is required. Please configure it in settings."
                }

            # Support comma-separated profile names (consistent with other actions)
            profile_names = [p.strip() for p in re.split(r'[,\n]+', channel_profile_name) if p.strip()]
            profile_ids = []
            for pname in profile_names:
                try:
                    profile = ChannelProfile.objects.get(name=pname)
                    profile_ids.append(profile.id)
                    logger.info(f"{PLUGIN_NAME}: Found profile: {pname} (ID: {profile.id})")
                except ChannelProfile.DoesNotExist:
                    return {
                        "status": "error",
                        "message": f"Channel profile '{pname}' not found", "error": f"Channel profile '{pname}' not found"
                    }

            # Get all channel memberships in these profiles that are disabled
            hidden_memberships = ChannelProfileMembership.objects.filter(
                channel_profile_id__in=profile_ids,
                enabled=False
            ).select_related('channel')

            if not hidden_memberships.exists():
                return {
                    "status": "success",
                    "message": "No hidden channels found in the selected profile(s). No EPG data to remove."
                }

            hidden_count = hidden_memberships.count()
            logger.info(f"{PLUGIN_NAME}: Found {hidden_count} hidden channels")

            # Collect EPG removal results
            results = []
            total_epg_removed = 0
            channels_to_clear = []

            for membership in hidden_memberships:
                channel = membership.channel
                channel_id = channel.id
                channel_name = channel.name or 'Unknown'
                channel_number = channel.channel_number or 'N/A'

                if channel.epg_data:
                    deleted_count = ProgramData.objects.filter(epg=channel.epg_data).delete()[0]
                    total_epg_removed += deleted_count
                    if deleted_count > 0:
                        logger.info(f"{PLUGIN_NAME}: Removed {deleted_count} EPG entries from channel {channel_number} - {channel_name}")

                    channels_to_clear.append(channel)

                    results.append({
                        'channel_id': channel_id,
                        'channel_name': channel_name,
                        'channel_number': channel_number,
                        'epg_entries_removed': deleted_count,
                        'status': 'set_to_dummy'
                    })
                else:
                    results.append({
                        'channel_id': channel_id,
                        'channel_name': channel_name,
                        'channel_number': channel_number,
                        'epg_entries_removed': 0,
                        'status': 'already_dummy'
                    })

            # Bulk clear EPG assignments in a single transaction
            channels_set_to_dummy = len(channels_to_clear)
            if channels_to_clear:
                channel_ids_to_clear = [ch.id for ch in channels_to_clear]
                with transaction.atomic():
                    Channel.objects.filter(id__in=channel_ids_to_clear).update(epg_data=None)
                logger.info(f"{PLUGIN_NAME}: Bulk cleared EPG for {channels_set_to_dummy} channels")

            # Export results to CSV
            timestamp = progress_status.format_local_now(fmt='%Y%m%d_%H%M%S')
            csv_filename = f"epg_janitor_removal_{timestamp}.csv"
            csv_filepath = os.path.join(self.EXPORTS_DIR, csv_filename)

            os.makedirs(self.EXPORTS_DIR, exist_ok=True)

            with open(csv_filepath, 'w', newline='', encoding='utf-8') as csvfile:
                for comment_line in self._generate_csv_header_comments(
                        settings, len(results),
                        report_title="Hidden Channel EPG Removal Report",
                        results=[
                            ("Hidden channels processed", hidden_count),
                            ("Channels set to a dummy EPG", channels_set_to_dummy),
                            ("EPG entries removed", total_epg_removed),
                        ]):
                    csvfile.write(comment_line + '\n')

                fieldnames = ['channel_id', 'channel_name', 'channel_number', 'epg_entries_removed', 'status']
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                for result in results:
                    writer.writerow(result)

            logger.info(f"{PLUGIN_NAME}: EPG removal results exported to {csv_filepath}")

            self._prune_after_export(settings, csv_filename)

            # Trigger frontend refresh
            self._trigger_frontend_refresh(settings, logger)

            # Build summary message
            message_parts = [
                "EPG Removal Complete:",
                f"• Hidden channels processed: {hidden_count}",
                f"• Channels set to dummy EPG: {channels_set_to_dummy}",
                f"• Total EPG entries removed: {total_epg_removed}",
                f"• Channels already using dummy EPG: {sum(1 for r in results if r['status'] == 'already_dummy')}",
                "",
                f"Results exported to: {csv_filepath}",
                "",
                "Frontend refresh triggered - GUI should update shortly."
            ]

            return {
                "status": "success",
                "message": "\n".join(message_parts),
                "results": {
                    "hidden_channels": hidden_count,
                    "channels_set_to_dummy": channels_set_to_dummy,
                    "total_epg_removed": total_epg_removed,
                    "csv_file": csv_filepath
                }
            }

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error removing EPG from hidden channels: {str(e)}")
            import traceback
            logger.error(f"{PLUGIN_NAME}: Traceback: {traceback.format_exc()}")
            return {"status": "error", "message": f"Error removing EPG: {str(e)}", "error": f"Error removing EPG: {str(e)}"}

    def _prune_after_export(self, settings, protect):
        """Delete older exports, immediately after writing one.

        Tidying up here rather than on a schedule keeps the directory bounded at
        all times, because files only accumulate when one is written. The file
        just written is protected regardless of what the age arithmetic says.
        """
        return self._prune_csv_exports(settings.get("csv_retention_days"),
                                       protect=protect)

    def _record_assignments_written(self, action, count):
        """Append one line recording guide assignments this run actually wrote.

        Counts what Dispatcharr confirmed, not what the matcher proposed, and
        only from a run that applied something: a preview writes nothing and so
        records nothing.

        NEVER RAISES. It runs from a finally, after the database has already
        been changed, so losing a counter must not turn a completed apply into a
        failure. Nothing identifying may be written here: the record holds counts only.
        """
        try:
            written = int(count)
        except (TypeError, ValueError):
            return
        if written <= 0:
            return

        record = {
            "ts": int(time.time()),
            "action": str(action),
            "assignments_written": written,
        }
        if not self._storage_is_legacy():
            # An old-code worker may have appended to the old tally since the copy: bring it in first.
            try:
                storage.sync_tally_tail(PluginConfig.STORAGE_LAYOUT, self.MATCH_LEDGER_FILE, LOGGER)
            except Exception as exc:
                LOGGER.debug(f"{PLUGIN_NAME}: could not append the old tally tail: {exc}")
        try:
            with open(self.MATCH_LEDGER_FILE, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + chr(10))
        except OSError as exc:
            LOGGER.warning(f"{PLUGIN_NAME}: could not record {written} assignment(s) "
                           f"for the match tally: {exc}")

    @classmethod
    def _is_our_export(cls, name):
        """Whether a file in the shared export directory was written by us.

        One definition, used by the age rule and by the Clear Exports button.
        They each decided this separately, so a change to the naming had to be
        made twice and the two disagreed in between.
        """
        return (name.startswith(cls.CSV_EXPORT_PREFIX)
                and name.endswith(cls.CSV_EXPORT_SUFFIX))

    @classmethod
    def _csv_exports_to_delete(cls, entries, retention_days, now, protect=None):
        """Which of this plugin's CSV exports are old enough to remove.

        entries is a sequence of (filename, modification time) pairs, normally
        the whole export directory. Returns the names to delete, sorted. Pure:
        it touches no filesystem, which is where the tests live.

        Nothing is deleted unless a positive number of days is configured, so an
        installation that never asked for this keeps every file. The file just
        written is never deleted. At least one of this plugin's files always
        survives, so a small number cannot empty the directory.
        """
        days = cls._retention_days(retention_days)
        if days <= 0:
            return []

        mine = []
        for name, mtime in entries:
            if not cls._is_our_export(name):
                continue
            try:
                stamp = float(mtime)
            except (TypeError, ValueError):
                continue
            if stamp != stamp:
                # Not a number. Keeping it would let it win the "newest" test
                # below, because every comparison against it is false, and then
                # every real file would be deleted instead of one surviving.
                continue
            mine.append((name, stamp))
        if not mine:
            return []

        # One file is guaranteed to survive. The file just written is the
        # natural choice when it is here, otherwise the most recent one.
        survivor = protect if any(name == protect for name, _ in mine) else None
        if survivor is None:
            survivor = max(mine, key=lambda pair: (pair[1], pair[0]))[0]

        cutoff = float(now) - days * cls.SECONDS_PER_DAY
        return sorted(name for name, stamp in mine
                      if stamp < cutoff and name != survivor)

    @staticmethod
    def _retention_days(value):
        """The configured retention in whole days, or 0 meaning keep everything.

        One reading of the setting for both the pure selector and the wrapper,
        so the wrapper cannot decide the feature is on while the selector
        decides it is off.
        """
        try:
            return int(value)
        except (TypeError, ValueError):
            if value not in (None, ""):
                # Saying nothing here makes an unreadable value look exactly like
                # a deliberate 0, and the export preamble then reports that every
                # file is kept, which reinforces the wrong conclusion.
                LOGGER.warning(f"{PLUGIN_NAME}: could not read the CSV export "
                               f"retention setting {value!r}; keeping every export")
            return 0

    @classmethod
    def _prune_csv_exports(cls, retention_days, protect=None):
        """Delete this plugin's CSV exports older than retention_days.

        Returns how many were removed. NEVER raises: this runs immediately after
        a successful export, and a failure to tidy up must not turn that export
        into a reported error.
        """
        if cls._retention_days(retention_days) <= 0:
            # Off is the default, and this directory is shared with other
            # plugins, so listing it and asking for every entry's timestamp
            # would be work done only to discover the feature is disabled.
            return 0

        directory = cls.EXPORTS_DIR
        try:
            names = os.listdir(directory)
        except OSError:
            return 0

        entries = []
        for name in names:
            try:
                entries.append((name, os.path.getmtime(os.path.join(directory, name))))
            except OSError:
                # It vanished between listing and asking, so there is nothing
                # left to delete.
                continue

        removed = 0
        for name in cls._csv_exports_to_delete(entries, retention_days,
                                               time.time(), protect):
            try:
                os.remove(os.path.join(directory, name))
                removed += 1
                LOGGER.info(f"{PLUGIN_NAME}: Deleted CSV export older than {retention_days} days: {name}")
            except OSError as exc:
                LOGGER.warning(f"{PLUGIN_NAME}: Could not delete old CSV export {name}: {exc}")
        return removed

    def clear_csv_exports_action(self, settings, logger):
        """Delete all CSV export files created by this plugin"""
        try:
            export_dir = self.EXPORTS_DIR

            if not os.path.exists(export_dir):
                return {
                    "status": "success",
                    "message": "No export directory found. No files to delete."
                }

            # Find all CSV files created by this plugin
            deleted_count = 0
            deleted_files = []

            for filename in os.listdir(export_dir):
                if self._is_our_export(filename):
                    filepath = os.path.join(export_dir, filename)
                    try:
                        os.remove(filepath)
                        deleted_count += 1
                        deleted_files.append(filename)
                        logger.info(f"{PLUGIN_NAME}: Deleted CSV file: {filename}")
                    except Exception as e:
                        logger.warning(f"{PLUGIN_NAME}: Failed to delete {filename}: {e}")

            if deleted_count == 0:
                return {
                    "status": "success",
                    "message": "No CSV export files found to delete."
                }

            # Create summary message
            return {
                "status": "success",
                "message": f"✅ Deleted {deleted_count} CSV export file(s)"
            }

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error clearing CSV exports: {e}")
            return {"status": "error", "message": f"Error clearing CSV exports: {e}", "error": f"Error clearing CSV exports: {e}"}


    def remove_epg_by_regex_action(self, settings, logger):
        """Remove EPG assignments from channels in groups where EPG name matches a REGEX."""
        try:
            regex_pattern = settings.get("epg_regex_to_remove", "").strip()
            if not regex_pattern:
                return {"status": "error", "message": "Please provide a REGEX pattern in the settings.", "error": "Please provide a REGEX pattern in the settings."}

            try:
                compiled_regex = re.compile(regex_pattern)
            except re.error as e:
                return {"status": "error", "message": f"Invalid REGEX pattern: {e}", "error": f"Invalid REGEX pattern: {e}"}

            # Fetch channels that have EPG
            channels_query = Channel.objects.filter(epg_data__isnull=False).select_related('epg_data', 'channel_group', 'epg_data__epg_source')

            # Validate and filter groups
            try:
                channels_query, group_filter_info, groups_used = self._validate_and_filter_groups(
                    settings, logger, channels_query
                )
            except ValueError as e:
                return {"status": "error", "message": str(e), "error": str(e)}

            channels_to_check = list(channels_query)
            if not channels_to_check:
                return {"status": "success", "message": f"No channels with EPG assignments found{group_filter_info}."}

            channel_ids_to_update = []
            for channel in channels_to_check:
                epg_name = channel.epg_data.name if channel.epg_data else ""
                if epg_name and compiled_regex.search(epg_name):
                    channel_ids_to_update.append(channel.id)

            if not channel_ids_to_update:
                return {"status": "success", "message": f"No EPG assignments matched the REGEX '{regex_pattern}'{group_filter_info}."}

            # Prepare and send bulk update via ORM
            payload = [{'id': cid, 'epg_data_id': None} for cid in channel_ids_to_update]
            self._bulk_update_channels(payload, ['epg_data_id'], logger)
            self._trigger_frontend_refresh(settings, logger)

            message_parts = [
                f"❌ Removed EPG assignments from {len(channel_ids_to_update)} "
                f"channels{group_filter_info} matching REGEX: '{regex_pattern}'",
                "",
                "GUI refresh triggered — changes should be visible shortly.",
            ]
            return {"status": "success", "message": "\n".join(message_parts)}

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error removing EPG by REGEX: {e}")
            return {"status": "error", "message": f"An error occurred: {e}", "error": f"An error occurred: {e}"}

    def remove_all_epg_from_groups_action(self, settings, logger):
        """Remove EPG assignments from ALL channels in the specified groups or all except ignored groups"""
        try:
            # Get all channels that have EPG data assigned
            channels_query = Channel.objects.filter(
                epg_data__isnull=False
            ).select_related('epg_data', 'epg_data__epg_source', 'channel_group')

            # Validate and filter groups
            try:
                channels_query, group_filter_info, groups_used = self._validate_and_filter_groups(
                    settings, logger, channels_query
                )
            except ValueError as e:
                return {"status": "error", "message": str(e), "error": str(e)}

            channels_with_epg = list(channels_query)
            total_channels = len(channels_with_epg)

            if total_channels == 0:
                return {"status": "success", "message": f"No channels with EPG assignments found{group_filter_info}."}

            logger.info(f"{PLUGIN_NAME}: Found {total_channels} channels with EPG assignments{group_filter_info}")

            # Extract channel IDs that need EPG removal
            channel_ids_to_update = [channel.id for channel in channels_with_epg]

            logger.info(f"{PLUGIN_NAME}: Removing EPG assignments from {len(channel_ids_to_update)} channels...")

            # Prepare bulk update payload to remove EPG assignments (set epg_data_id to null)
            payload = []
            for channel_id in channel_ids_to_update:
                payload.append({
                    'id': channel_id,
                    'epg_data_id': None  # This removes the EPG assignment
                })

            # Perform bulk update via ORM
            if payload:
                logger.info(f"{PLUGIN_NAME}: Removing EPG assignments for {len(payload)} channels")
                self._bulk_update_channels(payload, ['epg_data_id'], logger)
                logger.info(f"{PLUGIN_NAME}: Successfully removed EPG assignments from {len(payload)} channels")

                # Trigger M3U refresh to update the GUI
                self._trigger_frontend_refresh(settings, logger)

                return {
                    "status": "success",
                    "message": f"Successfully removed EPG assignments from {len(payload)} channels{group_filter_info}.\n\nGUI refresh triggered - the changes should be visible in the interface shortly."
                }
            else:
                return {"status": "success", "message": "No channels needed EPG assignment removal."}

        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error removing all EPG assignments from groups: {str(e)}")
            return {"status": "error", "message": f"Error removing EPG assignments from groups: {str(e)}", "error": f"Error removing EPG assignments from groups: {str(e)}"}

    # ---- Pinned EPG rules -------------------------------------------------

    def _pinned_normalize(self, name):
        """The name normaliser pinned matching uses. See pinned_epg.MATCH_FLAGS."""
        return self.fuzzy_matcher.normalize_name(name, **pinned_epg.MATCH_FLAGS)

    def _pinned_account_applies(self, account, context):
        """Whether an m3u_refresh event for this account should apply the pinned map.
        Reads the settings from the run context only: no database access."""
        settings = context.get("settings") if isinstance(context, dict) else None
        if not isinstance(settings, dict):
            return False
        return pinned_epg.is_trigger_account(account, settings.get("pinned_epg_accounts", ""))

    def _pinned_channel_scope(self, settings, logger):
        """The channels in the pinned groups, as dicts, read the way the Dispatcharr UI
        shows them: a ChannelOverride's group and name win over the stored ones (DR-012).
        Group patterns use the same wildcard rules as Channel Groups.

        override_epg_id is the guide a ChannelOverride sets, or None. A channel with one
        is never written (see _pinned_plan): the override, not the stored guide, is shown."""
        group_ids = self._pinned_group_ids(settings, logger)
        query = (Channel.objects
                 .select_related("epg_data", "epg_data__epg_source", "override")
                 .filter(Q(override__channel_group_id__in=group_ids)
                         | (Q(channel_group_id__in=group_ids)
                            & (Q(override__isnull=True) | Q(override__channel_group__isnull=True)))))
        out = []
        for ch in query:
            try:
                override = ch.override
            except Exception:  # reverse one-to-one with no row raises DoesNotExist
                override = None
            epg = ch.epg_data
            source = epg.epg_source if epg else None
            name = (override.name if override is not None and override.name else ch.name)
            out.append({"id": ch.id, "name": name, "epg_id": ch.epg_data_id,
                        "epg_label": epg.name if epg else "",
                        "tvg_id": (override.tvg_id if override is not None and override.tvg_id
                                   else ch.tvg_id) or "",
                        "epg_source_id": epg.epg_source_id if epg else None,
                        "epg_source_type": source.source_type if source else None,
                        "override_epg_id": override.epg_data_id if override is not None else None})
        return out

    def _pinned_group_ids(self, settings, logger):
        """Ids of the channel groups the pinned group patterns name. Raises ValueError
        when none is found, as Channel Groups does."""
        patterns = [g.strip() for g in re.split(r"[,\n]+", str(settings.get("pinned_epg_groups") or ""))
                    if g.strip()]
        name_to_id = {g["name"]: g["id"] for g in ChannelGroup.objects.all().values("id", "name")
                      if g.get("name")}
        matched, _ = wildcard_match.expand_patterns(patterns, list(name_to_id), ci_plain=False)
        if not matched:
            raise ValueError(f"None of the specified groups were found: {', '.join(patterns)}")
        logger.info(f"{PLUGIN_NAME}: Pinned EPG groups: {', '.join(matched)}")
        return [name_to_id[name] for name in matched]

    def _pinned_epg_lookup(self, rules):
        """The EPG entries the rules name, by id or by tvg_id, as dicts."""
        ids = {r.epg_data_id for r in rules.values() if r.epg_data_id is not None}
        tvg_ids = {r.tvg_id for r in rules.values() if r.tvg_id}
        if not ids and not tvg_ids:
            return []
        query = EPGData.objects.filter(Q(id__in=ids) | Q(tvg_id__in=tvg_ids)).select_related("epg_source")
        return [{"id": e.id, "tvg_id": e.tvg_id, "source_id": e.epg_source_id,
                 "source_name": e.epg_source.name if e.epg_source else ""}
                for e in query]

    @staticmethod
    def _autofill_settings(settings):
        """(name source ids, guide ID source ids, replaceable dummy source id or None).
        Raises ValueError when a setting holds something other than whole numbers."""
        def source_ids(key, label):
            ids = []
            for part in epgj_fields.split_list(settings.get(key, "")):
                if not part.isdigit():
                    raise ValueError(f"{label} must be EPG source ID numbers; '{part}' is not one.")
                if int(part) not in ids:
                    ids.append(int(part))
            return ids
        pool_ids = source_ids("pinned_autofill_sources", "Auto-fill Guide Sources")
        id_pool_ids = source_ids("pinned_autofill_id_sources", "Auto-fill Guide ID Sources")
        raw = str(settings.get("pinned_autofill_dummy_source") or "").strip()
        if raw and not raw.isdigit():
            raise ValueError(f"Auto-fill May Replace Dummy Source ID must be one EPG source ID number; '{raw}' is not.")
        return pool_ids, id_pool_ids, (int(raw) if raw else None)

    def _autofill_sources(self, ids, logger):
        """{id: (name, usable)} for the pool ids that exist. Usable means active and not dummy."""
        return {row["id"]: (row["name"], bool(row["is_active"]) and row["source_type"] != "dummy")
                for row in EPGSource.objects.filter(id__in=ids).values("id", "name", "is_active", "source_type")}

    def _autofill_entries(self, source_ids):
        """Every guide entry in the given sources, as dicts."""
        return [{"id": row["id"], "name": row["name"], "tvg_id": row["tvg_id"],
                 "source_id": row["epg_source_id"], "source_name": row["epg_source__name"]}
                for row in EPGData.objects.filter(epg_source_id__in=source_ids).values(
                    "id", "name", "tvg_id", "epg_source_id", "epg_source__name")]

    def _autofill_id_entries(self, source_ids, tvg_ids):
        """The guide entries in the given sources that carry one of the given tvg_ids."""
        return [{"id": row["id"], "name": row["name"], "tvg_id": row["tvg_id"],
                 "source_id": row["epg_source_id"], "source_name": row["epg_source__name"]}
                for row in EPGData.objects.filter(epg_source_id__in=source_ids, tvg_id__in=tvg_ids).values(
                    "id", "name", "tvg_id", "epg_source_id", "epg_source__name")]

    @staticmethod
    def _cached_guide_path(source):
        for path in (getattr(source, "extracted_file_path", None), getattr(source, "file_path", None)):
            if path and os.path.isfile(path):
                return path
        return os.path.join(DEFAULT_CACHED_EPG_DIR, f"{source.id}.xml")

    def _autofill_listings_lookup(self, entries, logger, now=None):
        """A function entry -> listings tuple, () or None, reading only the files and
        the tvg_ids the given entries need."""
        now = now or timezone.now()
        by_source = {}
        for entry in entries:
            if entry.get("tvg_id"):
                by_source.setdefault(entry["source_id"], set()).add(entry["tvg_id"])
        reader = _get_listings_reader()
        reader.logger = logger
        results = {}
        for source in EPGSource.objects.filter(id__in=list(by_source)):
            started = time.monotonic()
            results[source.id] = reader.listings(self._cached_guide_path(source), by_source[source.id], now)
            logger.info(f"{PLUGIN_NAME}: Pinned EPG auto-fill read listings for "
                        f"{len(by_source[source.id])} entries from source {source.id} "
                        f"in {time.monotonic() - started:.1f} s")

        def lookup(entry):
            found = results.get(entry.get("source_id"))
            if found is None or not entry.get("tvg_id"):
                return None
            return found.get(entry["tvg_id"])
        return lookup

    def _pinned_autofill(self, settings, logger, channels, rows, pool_ids, id_pool_ids, replace_id):
        """Fill the auto-fill fields of every row the map left unmatched. Changes rows in place."""
        wanted = list(dict.fromkeys([*pool_ids, *id_pool_ids]))
        sources = self._autofill_sources(wanted, logger)
        missing = [i for i in wanted if i not in sources]
        unusable = [i for i in wanted if i in sources and not sources[i][1]]
        if missing:
            logger.warning(f"{PLUGIN_NAME}: Pinned EPG auto-fill skips source ID(s) that do not exist: "
                           f"{', '.join(map(str, missing))}")
        if unusable:
            logger.warning(f"{PLUGIN_NAME}: Pinned EPG auto-fill skips inactive or dummy source(s): "
                           + ", ".join(f"{i} {sources[i][0]}" for i in unusable))
        usable = [i for i in pool_ids if i in sources and sources[i][1]]
        normalize = self._pinned_normalize
        entries = self._autofill_entries(usable) if usable else []
        index = pinned_autofill.build_index(entries, normalize)
        pairs = [(ch, row) for ch, row in zip(channels, rows, strict=True) if row["outcome"] == "unmatched"]
        needed = pinned_autofill.needed_entries([ch for ch, _ in pairs], index, normalize, replace_id)
        lookup = self._autofill_listings_lookup(needed, logger) if needed else (lambda entry: None)
        other = []
        for ch, row in pairs:
            decision = pinned_autofill.decide(ch, index, lookup, normalize, replace_id)
            row.update(decision)
            if decision["outcome"] == "auto_other_dummy":
                other.append(f"'{ch['name']}' (source {ch.get('epg_source_id')})")
        self._pinned_autofill_by_id(
            logger, [(ch, row) for ch, row in pairs if row["outcome"] in pinned_autofill.ID_PASS_OUTCOMES],
            [i for i in id_pool_ids if i in sources and sources[i][1]], normalize, replace_id)
        if other:
            shown = ", ".join(other[:5]) + (f" and {len(other) - 5} more" if len(other) > 5 else "")
            logger.warning(f"{PLUGIN_NAME}: Pinned EPG auto-fill left {len(other)} channel(s) on another "
                           f"dummy guide, which it never replaces: {shown}")

    def _pinned_autofill_by_id(self, logger, pairs, source_ids, normalize, replace_id):
        """The second pass: the channel's own guide ID, confirmed by its name, or for a US
        local station by its callsign and network. A row changes
        only when this pass finds a guide, so the name pass's reason stays otherwise."""
        tvg_ids = {ch["tvg_id"] for ch, _ in pairs if ch.get("tvg_id")}
        if not source_ids or not tvg_ids:
            return
        index = pinned_autofill.build_id_index(self._autofill_id_entries(source_ids, tvg_ids))
        stations = any(pinned_autofill.bracket_callsign(ch["name"]) for ch, _ in pairs)
        networks = _get_station_networks(logger) if stations else {}
        needed = pinned_autofill.needed_id_entries(
            [ch for ch, _ in pairs], index, normalize, replace_id, networks)
        if not needed:
            return
        lookup = self._autofill_listings_lookup(needed, logger)
        for ch, row in pairs:
            decision = pinned_autofill.decide_by_id(ch, index, lookup, normalize, replace_id, networks)
            if decision["outcome"] == "auto_fill":
                row.update(decision)

    def _pinned_plan(self, settings, logger):
        """Shared by the preview and the apply. Returns (rules, rows, summary, associations, autofill_on).

        Raises ValueError with the operator-facing reason when the settings cannot be used;
        nothing is written in that case, by the map or by the auto-fill."""
        try:
            rules = pinned_epg.parse_map(settings.get("pinned_epg_map", ""), self._pinned_normalize)
        except pinned_epg.MapError as exc:
            raise ValueError(str(exc)) from exc
        pool_ids, id_pool_ids, replace_id = self._autofill_settings(settings)
        if not str(settings.get("pinned_epg_groups") or "").strip():
            raise ValueError("Set Pinned Channel Groups before using the pinned EPG rules.")
        autofill_on = bool(pool_ids or id_pool_ids)
        if not rules and not autofill_on:
            return rules, [], {}, [], False
        channels = self._pinned_channel_scope(settings, logger)
        resolutions = {}
        if rules:
            epg_rows = self._pinned_epg_lookup(rules)
            for key, rule in rules.items():
                resolutions[key] = pinned_epg.resolve_rule(rule, epg_rows)
        rows, summary, associations = pinned_epg.plan(channels, rules, resolutions, self._pinned_normalize)
        for name in pinned_autofill.AUTO_OUTCOMES:
            summary[name] = 0
        if autofill_on:
            self._pinned_autofill(settings, logger, channels, rows, pool_ids, id_pool_ids, replace_id)
        # A ChannelOverride that sets a guide is what Dispatcharr shows; writing the stored
        # guide under it would change nothing visible, so such a channel is never written.
        for ch, row in zip(channels, rows, strict=True):
            if ch.get("override_epg_id") is not None and row["outcome"] in ("apply", "auto_fill"):
                row["outcome"] = "override_guide"
                row["detail"] = (f"a channel override sets this channel's guide (EPG id "
                                 f"{ch['override_epg_id']}), so it is left alone")
        for name in (*pinned_epg.OUTCOMES, *pinned_autofill.AUTO_OUTCOMES, "override_guide"):
            summary[name] = sum(1 for row in rows if row["outcome"] == name)
        associations = [{"channel_id": row["channel_id"], "epg_data_id": row["target_epg_id"]}
                        for row in rows if row["outcome"] in ("apply", "auto_fill")]
        return rules, rows, summary, associations, autofill_on

    def _pinned_lock_path(self):
        base = os.path.dirname(getattr(PluginConfig, "RESULTS_FILE", "") or "") or tempfile.gettempdir()
        return os.path.join(base, "epg_janitor_pinned_apply.lock")

    @staticmethod
    def _pinned_problem_names(rows, limit=5):
        """Channel names that were left alone for a missing or ambiguous guide, for a toast."""
        names = [row["channel_name"] for row in rows
                 if row["outcome"] in ("missing_guide", "ambiguous_guide")]
        shown = ", ".join(names[:limit])
        if len(names) > limit:
            shown += f" and {len(names) - limit} more"
        return shown

    def preview_pinned_epg_action(self, settings, logger):
        """Dry run of the pinned map. Writes a CSV to the exports folder and no channel data."""
        try:
            rules, rows, summary, _, autofill_on = self._pinned_plan(settings, logger)
        except ValueError as exc:
            return {"status": "error", "message": str(exc), "error": str(exc)}
        if not rules and not autofill_on:
            return {"status": "ok", "message": "No pinned EPG rules are set, so there is nothing to preview."}

        timestamp = progress_status.format_local_now(fmt="%Y%m%d_%H%M%S")
        filename = f"epg_janitor_pinned_preview_{timestamp}.csv"
        filepath = os.path.join(self.EXPORTS_DIR, filename)
        os.makedirs(self.EXPORTS_DIR, exist_ok=True)
        results = [("Would apply", summary["apply"]),
                   ("Already correct", summary["already_correct"]),
                   ("Unmatched channels", summary["unmatched"]),
                   ("Missing guides", summary["missing_guide"]),
                   ("Ambiguous guides", summary["ambiguous_guide"]),
                   ("Map entries with no channel", summary["rules_without_channel"]),
                   ("Would auto-fill", summary["auto_fill"]),
                   ("Auto-fill tie skipped", summary["auto_tie_skipped"]),
                   ("Auto-fill no exact match", summary["auto_no_match"]),
                   ("Auto-fill no listings", summary["auto_no_listings"]),
                   ("Auto-fill left on another dummy guide", summary["auto_other_dummy"]),
                   ("Left alone: a channel override sets the guide", summary["override_guide"])]
        fieldnames = ["channel_id", "channel_name", "matched_key", "current_epg_id",
                      "current_epg_label", "target_epg_id", "target_label", "outcome", "detail"]
        with open(filepath, "w", newline="", encoding="utf-8") as csvfile:
            for comment_line in self._generate_csv_header_comments(
                    settings, len(rows), report_title="Pinned EPG Preview", results=results):
                csvfile.write(comment_line + "\n")
            writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        logger.info(f"{PLUGIN_NAME}: Pinned EPG preview written to {filepath}")
        self._prune_after_export(settings, filename)

        message = (f"Pinned EPG preview written to {filepath}\n\n"
                   f"Would apply {summary['apply']}, already correct {summary['already_correct']}, "
                   f"unmatched {summary['unmatched']}, missing guides {summary['missing_guide']}, "
                   f"ambiguous guides {summary['ambiguous_guide']}.")
        if autofill_on:
            message += (f"\nAuto-fill: would fill {summary['auto_fill']}, tie skipped {summary['auto_tie_skipped']}, "
                        f"no exact match {summary['auto_no_match']}, no listings {summary['auto_no_listings']}, "
                        f"on another dummy guide {summary['auto_other_dummy']}.")
        return {"status": "success", "message": message, "file_path": filepath}

    def apply_pinned_epg_action(self, settings, logger):
        """Set the pinned guides, then the auto-filled ones. Writes only resolved EPG ids,
        on the pinned channels in scope. One apply at a time across worker processes."""
        with _pinned_apply_lock(self._pinned_lock_path()) as held:
            if not held:
                logger.info(f"{PLUGIN_NAME}: Pinned EPG apply skipped: another apply is already running")
                return {"status": "ok",
                        "message": "Pinned EPG: another apply is already running, so this one did nothing."}
            return self._apply_pinned_epg_locked(settings, logger)

    def _apply_pinned_epg_locked(self, settings, logger):
        try:
            rules, rows, summary, associations, autofill_on = self._pinned_plan(settings, logger)
        except ValueError as exc:
            return {"status": "error", "message": str(exc), "error": str(exc)}
        if not rules and not autofill_on:
            return {"status": "ok", "message": "No pinned EPG rules are set, so nothing was changed."}

        written = 0
        if associations:
            written = self._batch_set_epg(associations, logger, skip_current_parse=True).get("channels_updated", 0)
            self._trigger_frontend_refresh(settings, logger)
        for row in rows:
            if row["outcome"] == "auto_fill":
                how = " by guide ID" if row["detail"].startswith(pinned_autofill.ID_DETAIL) else ""
                logger.info(f"{PLUGIN_NAME}: Pinned EPG auto-filled '{row['channel_name']}' "
                            f"(channel {row['channel_id']}) with guide {row['target_epg_id']} "
                            f"{row['target_label']}{how}")
        logger.info(f"{PLUGIN_NAME}: Pinned EPG applied to {written} channel(s)")

        message = (f"Pinned EPG applied: applied {written}, already correct {summary['already_correct']}, "
                   f"unmatched {summary['unmatched']}, missing guides {summary['missing_guide']}, "
                   f"ambiguous guides {summary['ambiguous_guide']}, "
                   f"map entries without a channel {summary['rules_without_channel']}.")
        if autofill_on:
            message += (f" Of those, auto-filled {summary['auto_fill']}; tie skipped {summary['auto_tie_skipped']}, "
                        f"no exact match {summary['auto_no_match']}, no listings {summary['auto_no_listings']}, "
                        f"on another dummy guide {summary['auto_other_dummy']}.")
        if summary["override_guide"]:
            message += (f" Left alone because a channel override sets the guide: "
                        f"{summary['override_guide']}.")
        left_alone = self._pinned_problem_names(rows)
        if left_alone:
            message += f"\n\nLeft unchanged for a missing or ambiguous guide: {left_alone}."
        return {"status": "success", "message": message}

    def export_results_action(self, settings, logger):
        """Export results to CSV"""
        if not os.path.exists(self.results_file):
            return {"status": "error", "message": "No results to export. Click '🔍 Scan Missing' first.", "error": "No results to export. Click '🔍 Scan Missing' first."}

        try:
            with open(self.results_file) as f:
                results = json.load(f)

            channels = results.get('channels', [])
            if not channels:
                return {"status": "error", "message": "No channel data found in results.", "error": "No channel data found in results."}

            timestamp = progress_status.format_local_now(fmt="%Y%m%d_%H%M%S")
            filename = f"epg_janitor_results_{timestamp}.csv"
            filepath = os.path.join(self.EXPORTS_DIR, filename)

            # Ensure export directory exists
            os.makedirs(self.EXPORTS_DIR, exist_ok=True)

            with open(filepath, 'w', newline='', encoding='utf-8') as csvfile:
                for comment_line in self._generate_csv_header_comments(
                        settings, len(channels),
                        report_title="Missing Program Data Report",
                        results=[("Channels listed below, each of which has an EPG "
                                  "assignment carrying no program data", len(channels))]):
                    csvfile.write(comment_line + '\n')

                fieldnames = [
                    'channel_id',
                    'channel_name',
                    'channel_number',
                    'channel_group',
                    'epg_channel_id',
                    'epg_channel_name',
                    'epg_source',
                    'scanned_at'
                ]
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)

                writer.writeheader()
                for channel in channels:
                    writer.writerow(channel)

            logger.info(f"{PLUGIN_NAME}: Results exported to {filepath}")

            self._prune_after_export(settings, filename)

            return {
                "status": "success",
                "message": f"Results exported to {filepath}\n\nExported {len(channels)} channels with missing EPG data.",
                "file_path": filepath,
                "total_channels": len(channels)
            }
        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error exporting CSV: {str(e)}")
            return {"status": "error", "message": f"Error exporting results: {str(e)}", "error": f"Error exporting results: {str(e)}"}

    def _storage_is_legacy(self):
        """True while this process keeps using the old /data paths (storage.bind did not rebind)."""
        layout = getattr(PluginConfig, "STORAGE_LAYOUT", None)
        return layout is None or bool(layout.legacy)

    # A progress record an old-code worker wrote counts as running only while its file is this
    # fresh. Old workers flush at least every 2 s while a scan runs, so a stale record (a worker
    # that died mid-scan) cannot block scans for ever.
    _ROLLOUT_PROGRESS_FRESH_SECONDS = 900

    def _rollout_old_progress_path(self):
        """The old progress file previous-release workers use, or None when no rollout copy applies.

        Only during the rollout (storage.ROLLOUT_DUAL_PATHS) and only in a non-legacy process.
        """
        if not storage.ROLLOUT_DUAL_PATHS or self._storage_is_legacy():
            return None
        old = (getattr(PluginConfig, "LEGACY_PATHS", None) or {}).get("PROGRESS_FILE")
        if not old or old == self._progress_path:
            return None
        return old

    def _progress_file_running(self, path):
        """True when the progress file at path says running and was written within the freshness
        window. One rule for both files: a worker that died mid-scan stops blocking after 900 s."""
        try:
            if time.time() - os.path.getmtime(path) > self._ROLLOUT_PROGRESS_FRESH_SECONDS:
                return False
        except OSError:
            return False
        return progress_status.load_progress(path).get("status") == "running"

    def _scan_busy(self):
        """True if a scan is running in this process, or a fresh persisted record (the new file,
        or the old one during the rollout) says running (authoritative across plugin instances)."""
        if getattr(self, "_sync_scan_active", False):
            return True
        if self._progress_file_running(self._progress_path):
            return True
        old = self._rollout_old_progress_path()
        return old is not None and self._progress_file_running(old)

    def _publish_progress(self, status, action=None, current=None, total=None,
                          summary=None):
        """Mirror self.scan_progress into the persisted progress file.

        Best-effort: a write failure must never break the scan itself.
        `summary` is a small dict of scalar counts, stored only on 'done'.
        """
        rec = {"status": status}
        if action is not None:
            rec["action"] = action
        if current is not None:
            rec["current"] = int(current)
        if total is not None:
            rec["total"] = int(total)
        if status == "running":
            rec["start_time"] = self.scan_progress.get("start_time") or time.time()
        if status == "done":
            rec["finished_at"] = time.time()
            if isinstance(summary, dict) and summary:
                rec["summary"] = summary
        try:
            progress_status.save_progress_atomic(self._progress_path, rec)
        except OSError:
            pass
        # During the rollout, previous-release workers read only the old file: mirror the record
        # there so their single-flight guard sees this scan. A failed mirror is never fatal.
        old = self._rollout_old_progress_path()
        if old is not None:
            try:
                progress_status.save_progress_atomic(old, rec)
            except Exception as e:
                # Any failure, not only OSError: a value the JSON writer rejects must not skip the
                # flush below. Logged once per process, because this runs on every flush.
                global _progress_mirror_warned
                if not _progress_mirror_warned:
                    _progress_mirror_warned = True
                    LOGGER.warning(f"{PLUGIN_NAME}: could not mirror progress to {old}: {e}")
        self._last_progress_flush = time.time()
        self._forward_task_progress(status, action, current, total)

    def _load_progress(self):
        return progress_status.load_progress(self._progress_path)

    def get_summary_action(self, settings, logger):
        """Status / Last-Results button: live progress if a run is active,
        otherwise the last-results summary with a timestamp header."""
        try:
            progress = self._load_progress()
            results = None
            if os.path.exists(self.results_file):
                try:
                    with open(self.results_file) as f:
                        results = json.load(f)
                except (json.JSONDecodeError, ValueError, OSError):
                    results = None
            message = progress_status.build_status_or_summary(progress, results)
            return {"status": "success", "message": message}
        except Exception as e:
            logger.error(f"{PLUGIN_NAME}: Error building status/summary: {str(e)}")
            return {"status": "error", "message": f"Error reading status: {str(e)}", "error": f"Error reading status: {str(e)}"}

    def watchdog_run_check_now_action(self, settings, logger):
        """Run the EPG freshness watchdog immediately: audit every active source and
        refresh any that are errored or about to run dry. Also (re-)arms the schedule."""
        try:
            watchdog_sync_schedule(settings)
        except Exception as e:
            logger.warning(f"{PLUGIN_NAME}: watchdog schedule sync failed: {e}")
        try:
            summary = epg_watchdog.run_check(
                settings, collect_states=_wd_collect_states,
                refresh_source=_wd_refresh_source, reread_source=_wd_reread_source,
                now=timezone.now(), log_event=_wd_log_event)
        except Exception as e:
            return {"status": "error", "message": f"Watchdog check failed: {e}", "error": f"Watchdog check failed: {e}"}
        armed = epg_watchdog.coerce_settings(settings)["watchdog_enabled"]
        note = "armed" if armed else "NOT scheduled (enable it in settings, then Validate)"
        return {"status": "success", "message": (
            f"Watchdog {note}. Checked {summary['checked']} sources; refreshed "
            f"{len(summary['refreshed'])} (recovered {len(summary['recovered'])}, "
            f"still broken {len(summary['still_broken'])}).")}

    def validate_settings_action(self, settings, logger):
        """Validate all plugin settings and database connectivity"""
        validation_results = []
        all_valid = True

        # 1. Validate database connectivity
        logger.info(f"{PLUGIN_NAME}: Validating database connectivity...")
        try:
            channel_count = Channel.objects.count()
            group_count = ChannelGroup.objects.count()
            epg_data_count = EPGData.objects.count()
            validation_results.append(
                f"✅ DB OK ({channel_count} channels, {group_count} groups, {epg_data_count} EPG entries)"
            )
        except Exception as e:
            validation_results.append(f"❌ DB error: {str(e)[:50]}")
            all_valid = False
            return {
                "status": "error",
                "message": "\n".join(validation_results) + "\n\nFix database connectivity first.", "error": "\n".join(validation_results) + "\n\nFix database connectivity first."
            }

        # 2. Validate Channel Profile Names (if provided)
        channel_profile_name = settings.get("channel_profile_name", "").strip()
        if channel_profile_name:
            profile_names = [name.strip() for name in re.split(r'[,\n]+', channel_profile_name) if name.strip()]
            try:
                # Fetch all available profiles via ORM
                all_profiles = {p.name: p for p in ChannelProfile.objects.all()}
                found_profiles = []
                missing_profiles = []

                for profile_name in profile_names:
                    if profile_name in all_profiles:
                        found_profiles.append(profile_name)
                    else:
                        missing_profiles.append(profile_name)

                if missing_profiles:
                    validation_results.append(f"❌ Profile not found: {', '.join(missing_profiles)}")
                    all_valid = False
                else:
                    profile_list = ', '.join(found_profiles)
                    validation_results.append(f"✅ Profile: {profile_list}")
            except Exception as e:
                validation_results.append(f"❌ Profile error: {str(e)}")
                all_valid = False
        else:
            validation_results.append("ℹ️ Profile: All channels")

        # 3. Validate Channel Groups (if provided)
        selected_groups = settings.get("selected_groups", "").strip()
        ignore_groups = settings.get("ignore_groups", "").strip()

        # Check for conflict between selected_groups and ignore_groups
        if selected_groups and ignore_groups:
            validation_results.append("❌ Groups: Can't use both selected and ignore")
            all_valid = False
        elif selected_groups or ignore_groups:
            groups_to_validate = selected_groups if selected_groups else ignore_groups
            group_type = "Groups" if selected_groups else "Ignore Groups"

            try:
                # Fetch all available groups via ORM
                all_groups = set(ChannelGroup.objects.values_list('name', flat=True))

                # Parse and validate configured groups
                configured_groups = [g.strip() for g in re.split(r'[,\n]+', groups_to_validate) if g.strip()]
                found_names, missing_groups = wildcard_match.expand_patterns(
                    configured_groups, list(all_groups), ci_plain=False)
                found_groups = found_names

                if missing_groups:
                    shown = ', '.join(missing_groups[:8])
                    if len(missing_groups) > 8:
                        shown += f" +{len(missing_groups) - 8} more"
                    validation_results.append(f"⚠️ {group_type} not found: {shown}")
                    if found_groups:
                        validation_results.append(f"✅ {group_type}: {', '.join(found_groups)}")
                else:
                    group_list = ', '.join(found_groups)
                    validation_results.append(f"✅ {group_type}: {group_list}")
            except Exception as e:
                validation_results.append(f"❌ {group_type} error: {str(e)}")
                all_valid = False
        else:
            validation_results.append("ℹ️ Groups: All groups")

        # 4. Validate Fuzzy Match Threshold
        try:
            fuzzy_threshold = FUZZY_MATCH_THRESHOLD
            if 0 <= fuzzy_threshold <= 100:
                validation_results.append(f"✅ Fuzzy Threshold: {fuzzy_threshold}")
            else:
                validation_results.append(f"❌ Fuzzy Threshold invalid: {fuzzy_threshold}")
                all_valid = False
        except Exception as e:
            validation_results.append(f"❌ Fuzzy Threshold: {str(e)}")
            all_valid = False

        # 5. Validate Fuzzy Matcher Initialization
        try:
            if hasattr(self, 'fuzzy_matcher') and self.fuzzy_matcher is not None:
                validation_results.append("✅ Fuzzy Matcher: Ready")
            else:
                validation_results.append("❌ Fuzzy Matcher: Not initialized")
                all_valid = False
        except Exception as e:
            validation_results.append(f"❌ Fuzzy Matcher: {str(e)}")
            all_valid = False

        # 6. Report on Ignore Tags Settings
        ignore_tags_info = []
        if self._get_bool_setting(settings, "ignore_quality_tags", True):
            ignore_tags_info.append("Quality")
        if self._get_bool_setting(settings, "ignore_regional_tags", True):
            ignore_tags_info.append("Regional")
        if self._get_bool_setting(settings, "ignore_geographic_tags", True):
            ignore_tags_info.append("Geographic")
        if self._get_bool_setting(settings, "ignore_misc_tags", True):
            ignore_tags_info.append("Misc")

        if ignore_tags_info:
            validation_results.append(f"ℹ️ Ignore Tags: {', '.join(ignore_tags_info)}")
        else:
            validation_results.append("ℹ️ Ignore Tags: None")

        # 7. Report on other optional settings
        if settings.get("remove_epg_with_suffix", False):
            validation_results.append("ℹ️ Remove EPG with suffix enabled")

        # 8. Validate numeric settings
        check_hours = settings.get("check_hours", 12)
        if 1 <= check_hours <= 168:
            validation_results.append(f"✅ Check Hours: {check_hours}")
        else:
            validation_results.append(f"⚠️ Check Hours out of range: {check_hours}")

        heal_confidence = settings.get("heal_confidence_threshold", 95)
        if 0 <= heal_confidence <= 100:
            validation_results.append(f"✅ Heal Threshold: {heal_confidence}")
        else:
            validation_results.append(f"⚠️ Heal Threshold out of range: {heal_confidence}")

        # Build final message (concise version)
        if all_valid:
            # For success, show only a brief summary
            final_message = "✅ All settings validated. You're ready to run 🔍 Scan Missing and 👁️ Preview Auto-Match."
        else:
            # For errors, show only the error/warning lines
            error_lines = [line for line in validation_results if line.startswith(("❌", "⚠️"))]
            final_message = "❌ Validation errors:\n" + "\n".join(error_lines) + "\n\nFix errors first."

        return {
            "status": "success" if all_valid else "error",
            "message": final_message
        }
