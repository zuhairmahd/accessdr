"""Per-band / per-channel squelch on/off override (Phase 1a)."""

from __future__ import annotations

import json
import types
from unittest import mock

import pytest

from config.bands import BANDS
from config.channels import Channel, ChannelMap, ChannelMapStore
from config.scenes import Scene, SceneStore, default_scenes

BROADCAST_NO_SQ = {"AM Radio"} | {n for n in BANDS if n.endswith("m SW")}


# ---------------------------------------------------------------------------
# Shipped defaults
# ---------------------------------------------------------------------------

def test_broadcast_am_and_sw_bands_ship_with_squelch_off():
    scenes = {s.name: s for s in default_scenes()}
    assert len(BROADCAST_NO_SQ) == 12
    for name in BROADCAST_NO_SQ:
        assert scenes[name].squelch_enabled is False, name


@pytest.mark.parametrize("name", ["Airband", "CB 27m", "FM Radio", "2m Ham", "40m Ham"])
def test_intermittent_and_other_bands_use_the_global_setting(name):
    scenes = {s.name: s for s in default_scenes()}
    assert scenes[name].squelch_enabled is None


# ---------------------------------------------------------------------------
# Migration of an existing scenes.json
# ---------------------------------------------------------------------------

def _old_format(scene: Scene) -> dict:
    """A scene as saved before squelch_enabled existed (no key at all)."""
    from dataclasses import asdict
    d = asdict(scene)
    d.pop("squelch_enabled")
    return d


def test_migration_applies_shipped_default_to_existing_bands(tmp_path):
    shipped = {s.name: s for s in default_scenes()}
    path = tmp_path / "scenes.json"
    path.write_text(json.dumps([
        _old_format(shipped["AM Radio"]),
        _old_format(shipped["Airband"]),
        _old_format(Scene("My band", 1_000_000, 2_000_000, "AM")),
    ]), encoding="utf-8")
    store = SceneStore()
    store.load(str(path))
    assert store.by_name("AM Radio").squelch_enabled is False
    assert store.by_name("Airband").squelch_enabled is None
    assert store.by_name("My band").squelch_enabled is None   # user band untouched


def test_migration_preserves_a_later_user_choice(tmp_path):
    """After saving, the key exists (null = Default) and is never overridden."""
    path = tmp_path / "scenes.json"
    store = SceneStore()
    store.scenes = default_scenes()
    store.by_name("AM Radio").squelch_enabled = None      # user picked "Default"
    store.by_name("31m SW").squelch_enabled = True        # user picked "On"
    store.save(str(path))

    reloaded = SceneStore()
    reloaded.load(str(path))
    assert reloaded.by_name("AM Radio").squelch_enabled is None
    assert reloaded.by_name("31m SW").squelch_enabled is True


def test_fresh_install_gets_defaults(tmp_path):
    store = SceneStore()
    store.load(str(tmp_path / "missing.json"))
    assert store.by_name("AM Radio").squelch_enabled is False


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, True, False])
def test_channel_squelch_enabled_round_trips(tmp_path, value):
    path = tmp_path / "channels.json"
    store = ChannelMapStore()
    store.maps = [ChannelMap("Test", [Channel(1, "One", 1_000_000, "AM", 10_000,
                                              squelch_enabled=value)])]
    store.save(str(path))
    reloaded = ChannelMapStore()
    reloaded.load(str(path))
    m = next(m for m in reloaded.maps if m.name == "Test")
    assert m.channels[0].squelch_enabled is value


def test_old_channel_without_field_loads_as_default(tmp_path):
    ch = Channel(1, "One", 1_000_000)
    assert ch.squelch_enabled is None


# ---------------------------------------------------------------------------
# Live application in MainWindow (logic only — no wx.App needed)
# ---------------------------------------------------------------------------

@pytest.fixture
def window():
    from ui.main_window import MainWindow
    w = types.SimpleNamespace(
        _settings=types.SimpleNamespace(squelch_enabled=True, squelch_sensitivity=5),
        _audio=types.SimpleNamespace(squelch_enabled=True),
        _sq_off_btn=mock.MagicMock(),
        _sq_slider=mock.MagicMock(),
        _sq_lbl=mock.MagicMock(),
        _monitor_active=False,
        _squelch_override=None,
    )
    for name in ("_effective_squelch", "_apply_squelch_override",
                 "_sync_squelch_ui", "_set_squelch_enabled",
                 "_squelch_override_suffix"):
        setattr(w, name, types.MethodType(getattr(MainWindow, name), w))
    return w


def test_band_override_off_disables_live_squelch_but_not_global(window):
    window._apply_squelch_override(False)
    assert window._audio.squelch_enabled is False
    assert window._settings.squelch_enabled is True
    window._sq_off_btn.SetValue.assert_called_with(True)
    assert window._squelch_override_suffix() != ""


def test_switching_to_default_band_restores_global(window):
    window._apply_squelch_override(False)
    window._apply_squelch_override(None)
    assert window._audio.squelch_enabled is True
    assert window._squelch_override_suffix() == ""


def test_manual_toggle_on_overridden_band_leaves_global_alone(window):
    window._apply_squelch_override(False)
    with mock.patch("ui.main_window.speech"):
        window._set_squelch_enabled(True)
    assert window._audio.squelch_enabled is True
    assert window._settings.squelch_enabled is True
    assert window._squelch_override is True
    window._settings.squelch_enabled = True
    with mock.patch("ui.main_window.speech"):
        window._apply_squelch_override(None)
        window._set_squelch_enabled(False)
    assert window._settings.squelch_enabled is False        # no override: global


def test_monitor_hold_is_not_overridden_by_sync(window):
    window._monitor_active = True
    window._audio.squelch_enabled = False                    # monitor defeats squelch
    window._apply_squelch_override(True)
    assert window._audio.squelch_enabled is False


@pytest.mark.parametrize("tab,expected", [(0, None), (1, False)])
def test_tab_switch_applies_the_active_contexts_override(window, tab, expected):
    """Switching VFO/Channels re-applies that context's squelch override."""
    from ui.main_window import MainWindow
    from core.operating_mode import OpMode
    ch = types.SimpleNamespace(squelch_enabled=False)
    window._opstate = types.SimpleNamespace(
        mode=OpMode.MR, scene=types.SimpleNamespace(squelch_enabled=None),
        current_channel=lambda: ch)
    window._squelch_override = False if tab == 0 else None   # stale value
    window._notebook = mock.MagicMock()
    window._notebook.GetSelection.return_value = tab
    window._sweeping = False
    for name in ("_set_vfo_widgets_visible", "_update_context_anchor",
                 "_persist_op_state"):
        setattr(window, name, mock.MagicMock())
    for name in ("_context_squelch_override", "_on_tab_changed"):
        setattr(window, name, types.MethodType(getattr(MainWindow, name), window))
    window._on_tab_changed(mock.MagicMock())
    assert window._squelch_override is expected
    assert window._audio.squelch_enabled is (expected is not False)
