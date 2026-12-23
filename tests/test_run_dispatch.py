"""run() hands each action's result back to Dispatcharr, errors and unknown actions included.

Moved here from the usage-reporting tests when usage reporting was removed (2026-12-22). The
result pass-through is behaviour the plugin keeps; the reporting asserts are gone with the code.
"""
import types

import pytest
from conftest import build_bare_plugin


@pytest.fixture
def plugin(plugin_impl, monkeypatch):
    p = build_bare_plugin(plugin_impl)
    p.scan_progress = {"current": 0, "total": 0, "status": "idle", "start_time": None}
    p.fuzzy_matcher = types.SimpleNamespace(country_codes=None,
                                            reload_databases=lambda **k: True)
    monkeypatch.setattr(plugin_impl, "watchdog_sync_schedule", lambda settings: None)
    monkeypatch.setattr(p, "_get_channel_databases", lambda: [])
    return p


def test_an_action_returns_its_result(plugin):
    settings = {"x": 1}
    plugin.validate_settings_action = lambda s, logger: {"status": "success", "message": "ok"}
    result = plugin.run("validate_settings", {}, {"settings": settings, "logger": None})
    assert result == {"status": "success", "message": "ok"}


def test_an_action_that_returns_an_error_passes_it_on(plugin):
    plugin.validate_settings_action = lambda s, logger: {"status": "error", "message": "no", "error": "no"}
    result = plugin.run("validate_settings", {}, {"settings": {"x": 1}, "logger": None})
    assert result["status"] == "error"


def test_an_action_that_raises_comes_back_as_an_error(plugin):
    def explode(s, logger):
        raise RuntimeError("handler failed")

    plugin.validate_settings_action = explode
    result = plugin.run("validate_settings", {}, {"settings": {"x": 1}, "logger": None})
    assert result["status"] == "error"


def test_an_action_that_takes_a_context_returns_its_result(plugin):
    plugin.apply_auto_match_action = lambda s, logger, c=None: {"status": "ok", "message": "started"}
    result = plugin.run("apply_auto_match", {}, {"settings": {"x": 1}, "logger": None})
    assert result == {"status": "ok", "message": "started"}


def test_a_context_without_settings_still_runs_the_action(plugin):
    plugin.validate_settings_action = lambda s, logger: {"status": "success", "message": "ok"}
    assert plugin.run("validate_settings", {}, {"logger": None})["status"] == "success"
