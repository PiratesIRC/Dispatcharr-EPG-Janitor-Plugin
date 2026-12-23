"""The package sends no usage counts or other telemetry.

The operator removed usage reporting from every plugin on 2026-12-22 (registry audit
Dispatcharr/Plugins#722). This test is the guard: it fails if a reporting client, its
endpoint, its setting or its wording comes back into any file a user installs.
"""
import pathlib

from conftest import PLUGIN_DIR, build_bare_plugin, declared_settings

FORBIDDEN = ("plugin-stats", "usage_client", "UsageReporter", "share_usage_counts")
SETTING_ID = "share_usage_counts"


def _shipped_files():
    return sorted(p for p in pathlib.Path(PLUGIN_DIR).rglob("*")
                  if p.is_file() and p.suffix in (".py", ".json"))


def test_no_shipped_file_names_a_reporting_client():
    files = _shipped_files()
    assert len(files) > 3, f"the scan found only {len(files)} file(s); the folder is wrong"
    hits = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for word in FORBIDDEN:
            if word in text:
                hits.append(f"{path.name}: {word}")
    assert not hits, "usage reporting is back: " + "; ".join(hits)


def test_the_served_settings_have_no_usage_switch(plugin_module):
    assert SETTING_ID not in [f.get("id") for f in declared_settings(plugin_module)]
    served = build_bare_plugin(plugin_module).fields
    assert SETTING_ID not in [f.get("id") for f in served]
    assert not [f for f in served if f.get("id") == "_section_usage"]


def test_the_scan_reads_the_plugin_module():
    """Positive control: the scan reaches the real plugin.py, so a clean result means something."""
    names = [p.name for p in _shipped_files()]
    assert "plugin.py" in names and "storage.py" in names
