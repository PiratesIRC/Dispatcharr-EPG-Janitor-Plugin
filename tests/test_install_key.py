"""The install key: the folder name Dispatcharr keys this plugin's settings by.

Moved here from the usage-reporting tests when usage reporting was removed (2026-12-22). The
watchdog still reads its settings under this key, so these tests still guard live behaviour.
"""
import sys
import types

import pytest


@pytest.fixture
def module(plugin_impl):
    return plugin_impl


@pytest.mark.parametrize("folder, key", [
    ("/data/plugins/epg-janitor", "epg-janitor"),    # hand-copied folder
    ("/data/plugins/EPG-Janitor", "epg-janitor"),    # release zip unpacked by hand
    ("/data/plugins/epg_janitor", "epg_janitor"),    # zip import or Hub install
    ("/data/plugins/epg_janitor/", "epg_janitor"),   # trailing separator
    ("/data/plugins/EPG Janitor", "epg_janitor"),    # a space, as the loader rewrites it
])
def test_the_key_follows_the_install_folder(module, folder, key):
    assert module._plugin_key_for_dir(folder) == key


def test_the_key_is_computed_from_the_module_folder(module):
    import pathlib
    here = pathlib.Path(module.__file__).resolve().parent
    assert module.PLUGIN_DB_KEY == module._plugin_key_for_dir(str(here))


@pytest.mark.parametrize("key", ["epg-janitor", "epg_janitor"])
def test_the_watchdog_reads_settings_under_the_install_key(module, monkeypatch, key):
    seen = []

    class Rows:
        @staticmethod
        def get(key):
            seen.append(key)
            return types.SimpleNamespace(settings={"watchdog_exclude_source_ids": "7"})

    fake = types.SimpleNamespace(PluginConfig=types.SimpleNamespace(objects=Rows))
    monkeypatch.setitem(sys.modules, "apps.plugins.models", fake)
    monkeypatch.setattr(module, "PLUGIN_DB_KEY", key)
    assert module._wd_load_settings() == {"watchdog_exclude_source_ids": "7"}
    assert seen == [key]
