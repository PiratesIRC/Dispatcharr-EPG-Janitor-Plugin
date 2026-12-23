"""storage.bind rebinds the plugin's state constants to the data directory, once per import.

These tests drive storage.bind with a fake layout (storage._ps.resolve is replaced) and with
the legacy literals read from the source, so they never touch a real /data path.
"""
import os

import pytest
from storage_helpers import STATE_NAMES, Log, make_cfg, make_layout, source_literals, tmp_legacy


@pytest.fixture
def storage(plugin_impl):
    return plugin_impl.storage


def test_bind_rebinds_every_state_row_and_records_the_legacy_paths(storage, monkeypatch, tmp_path):
    legacy = tmp_legacy(tmp_path)
    cfg = make_cfg(dict(legacy, EXPORTS_DIR="/data/exports"))
    layout = make_layout(storage, str(tmp_path))
    monkeypatch.setattr(storage._ps, "resolve", lambda *a, **k: layout)

    got = storage.bind(cfg, str(tmp_path / "plugins" / "epg_janitor" / "plugin.py"), Log())

    assert got is layout
    assert cfg.LEGACY_PATHS == legacy
    assert cfg.RESULTS_FILE == os.path.join(layout.data_dir, "epg_janitor_results.json")
    assert cfg.PROGRESS_FILE == os.path.join(layout.plugins_dir, "_data", "epg_janitor.progress.json")
    assert cfg.MATCH_LEDGER_FILE == os.path.join(layout.data_dir, "epg_janitor_match_counts.jsonl")
    # User-facing paths are not table rows, so bind leaves them alone.
    assert cfg.EXPORTS_DIR == "/data/exports"
    assert cfg.STORAGE_MIGRATION is not None


def test_bind_names_the_legacy_paths_the_way_the_source_does(storage, monkeypatch, tmp_path):
    """The table row names must be PluginConfig attributes the source defines."""
    literals = source_literals()
    for name in STATE_NAMES:
        assert name in literals, f"{name} is not a PluginConfig literal"
        assert literals[name].startswith("/data/")


def test_legacy_mode_keeps_the_old_paths_exactly(storage, monkeypatch, tmp_path):
    literals = source_literals()
    cfg = make_cfg(dict(literals))
    monkeypatch.setattr(
        storage._ps, "resolve",
        lambda spec, plugin_dir, key, logger: storage.Layout(True, None, None, key, "test"))

    layout = storage.bind(cfg, str(tmp_path / "plugin.py"), Log())

    assert layout.legacy is True
    for name, value in literals.items():
        assert getattr(cfg, name) == value, name
    assert cfg.STORAGE_MIGRATION is None


def test_a_failed_carry_over_falls_back_to_the_legacy_paths(storage, monkeypatch, tmp_path):
    literals = source_literals()
    cfg = make_cfg(dict(literals))
    layout = make_layout(storage, str(tmp_path))
    monkeypatch.setattr(storage._ps, "resolve", lambda *a, **k: layout)

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(storage._ps, "migrate", boom)
    log = Log()
    result = storage.bind(cfg, str(tmp_path / "plugin.py"), log)

    assert result.legacy is True
    for name in STATE_NAMES:
        assert getattr(cfg, name) == literals[name], name
    assert log.errors, "a failed carry-over must be logged"


def test_the_session_plugin_runs_in_legacy_mode(plugin_impl):
    """No Dispatcharr sandbox in the test process, so the real module never resolves a directory."""
    assert plugin_impl.PluginConfig.STORAGE_LAYOUT.legacy is True


def test_the_plugin_reads_its_paths_from_the_rebound_constants(plugin_impl, monkeypatch, tmp_path):
    """The scan and its progress guard take their paths from PluginConfig when constructed."""
    cfg = plugin_impl.PluginConfig
    results = str(tmp_path / "rebound_results.json")
    progress = str(tmp_path / "rebound_progress.json")
    monkeypatch.setattr(cfg, "RESULTS_FILE", results)
    monkeypatch.setattr(cfg, "PROGRESS_FILE", progress)
    plugin = plugin_impl.Plugin()
    assert plugin.results_file == results
    assert plugin._progress_path == progress
    assert plugin.MATCH_LEDGER_FILE == cfg.MATCH_LEDGER_FILE
