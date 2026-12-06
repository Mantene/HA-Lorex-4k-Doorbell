"""Tests for HACS/HA metadata, translations, syntax, and coordinator event logic."""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parent.parent
COMP = ROOT / "custom_components" / "lorex_doorbell"


def _install_ha_stubs() -> None:
    """Install minimal Home Assistant module stubs so coordinator.py can be unit tested."""
    if "homeassistant" in sys.modules:
        return
    ha = types.ModuleType("homeassistant")
    cfg = types.ModuleType("homeassistant.config_entries")
    cfg.ConfigEntry = object
    core = types.ModuleType("homeassistant.core")
    core.CALLBACK_TYPE = object
    core.HomeAssistant = object
    core.callback = lambda fn: fn
    helpers = types.ModuleType("homeassistant.helpers")
    dev_reg = types.ModuleType("homeassistant.helpers.device_registry")
    dev_reg.CONNECTION_NETWORK_MAC = "mac"
    dev_reg.DeviceInfo = dict

    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.config_entries"] = cfg
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.device_registry"] = dev_reg


def _load_coordinator_and_protocol():
    _install_ha_stubs()
    pkg_name = "lorex_coord_testpkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(COMP)]
        sys.modules[pkg_name] = pkg
        for mod_name in ("const", "protocol", "coordinator"):
            spec = importlib.util.spec_from_file_location(
                f"{pkg_name}.{mod_name}", COMP / f"{mod_name}.py"
            )
            mod = importlib.util.module_from_spec(spec)
            sys.modules[f"{pkg_name}.{mod_name}"] = mod
            assert spec.loader is not None
            spec.loader.exec_module(mod)
    return sys.modules[f"{pkg_name}.coordinator"], sys.modules[f"{pkg_name}.protocol"]


class _DummyLoop:
    def call_later(self, delay, callback):
        class _Handle:
            def cancel(self):
                pass
        return _Handle()


class _DummyHass:
    loop = _DummyLoop()


class _DummyEntry:
    unique_id = "NV012503015143"
    title = "The Front Door"


class TestIntegrationStructure(unittest.TestCase):
    """Validate HACS/HA manifest, translations, and Python syntax."""

    def test_manifest_and_hacs_json(self) -> None:
        manifest = json.loads((COMP / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "lorex_doorbell")
        self.assertTrue(manifest["config_flow"])
        self.assertEqual(manifest["iot_class"], "local_push")
        self.assertEqual(manifest["requirements"], [])
        self.assertIn("ffmpeg", manifest["dependencies"])
        self.assertIn("stream", manifest["dependencies"])

        hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertIn("name", hacs)

    def test_strings_match_english_translations(self) -> None:
        strings = json.loads((COMP / "strings.json").read_text(encoding="utf-8"))
        en = json.loads(
            (COMP / "translations" / "en.json").read_text(encoding="utf-8")
        )
        self.assertEqual(strings, en)
        for platform, keys in {
            "camera": ["main", "sub"],
            "event": ["doorbell"],
            "binary_sensor": ["ringing", "motion", "person", "night_light"],
            "switch": ["status_led", "silence_chime"],
            "number": ["ring_volume"],
        }.items():
            for k in keys:
                self.assertIn(k, strings["entity"][platform])

    def test_all_python_files_parse_cleanly(self) -> None:
        for py_file in COMP.glob("*.py"):
            source = py_file.read_text(encoding="utf-8")
            ast.parse(source, filename=str(py_file))


class TestCoordinatorEventStateMachine(unittest.TestCase):
    """Verify event state transitions and doorbell press deduplication."""

    def test_motion_person_ring_and_night_light(self) -> None:
        coord_mod, proto_mod = _load_coordinator_and_protocol()
        client = proto_mod.LorexDoorbellClient("192.168.1.20", "admin", "pw")
        coord = coord_mod.LorexDoorbellCoordinator(_DummyHass(), _DummyEntry(), client)

        rings: list[dict] = []
        coord.async_add_ring_listener(rings.append)

        # Motion Start / Stop
        coord._handle_event(
            proto_mod.LorexEvent("VideoMotion", "Start", 0, {"RegionName": ["Region1"]})
        )
        self.assertTrue(coord.state.motion)
        coord._handle_event(proto_mod.LorexEvent("VideoMotion", "Stop", 0, {}))
        self.assertFalse(coord.state.motion)

        # Person detection (CrossRegionDetection Human vs Vehicle)
        coord._handle_event(
            proto_mod.LorexEvent(
                "CrossRegionDetection",
                "Start",
                0,
                {"Name": "IVS-1", "Object": {"ObjectType": "Vehicle"}},
            )
        )
        self.assertFalse(coord.state.person)

        coord._handle_event(
            proto_mod.LorexEvent(
                "CrossRegionDetection",
                "Start",
                0,
                {"Name": "IVS-1", "Object": {"ObjectType": "Human"}},
            )
        )
        self.assertTrue(coord.state.person)
        self.assertEqual(coord.state.last_person_attrs["rule_name"], "IVS-1")
        coord._handle_event(
            proto_mod.LorexEvent(
                "CrossRegionDetection",
                "Stop",
                0,
                {"Name": "IVS-1", "Object": {"ObjectType": "Human"}},
            )
        )
        self.assertFalse(coord.state.person)

        # Doorbell press burst (all 3 events arrive together -> exactly 1 ring event!)
        coord._handle_event(
            proto_mod.LorexEvent("VideoTalk", "Pulse", 0, {"Type": "Invite"})
        )
        coord._handle_event(proto_mod.LorexEvent("AlarmLocal", "Start", 0, {}))
        coord._handle_event(
            proto_mod.LorexEvent("CallNoAnswered", "Start", 0, {"CallID": "9"})
        )
        self.assertTrue(coord.state.ringing)
        self.assertEqual(len(rings), 1)

        # Hangup / Stop clears ringing
        coord._handle_event(proto_mod.LorexEvent("CallNoAnswered", "Stop", 0, {}))
        self.assertFalse(coord.state.ringing)

        # White night light ("WightLight" firmware spelling)
        coord._handle_event(
            proto_mod.LorexEvent(
                "LeFunctionStatusSync",
                "Pulse",
                0,
                {"Function": "WightLight", "Status": True},
            )
        )
        self.assertTrue(coord.state.night_light)
        coord._handle_event(
            proto_mod.LorexEvent(
                "LeFunctionStatusSync",
                "Pulse",
                0,
                {"Function": "WightLight", "Status": False},
            )
        )
        self.assertFalse(coord.state.night_light)


if __name__ == "__main__":
    unittest.main()
