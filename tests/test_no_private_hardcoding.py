# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Regression tests verifying generic device identity resolution and zero private hardcoding."""

import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import gen_pad_sensor_registry as sensor_gen
import pad_device_identity as identity


UPSTREAM_HISTORY_ALLOWLIST = set()
FORBIDDEN_PATTERNS = {
    "personal_tablet_serial": re.compile(r"e04f9d16|5e07380e", re.IGNORECASE),
    "personal_phone_serial": re.compile(r"ea5d37f8|XIGUADBG001", re.IGNORECASE),
    "personal_host_path": re.compile(r"/root/unixnuPad|/root/UniXNU"),
    "personal_lan_ip": re.compile(r"\b192\.168\.2\.(7|9|10|12|73)\b|\b10\.247\.91\.\d+\b"),
    "personal_bt_mac": re.compile(r"AC:7A:94:29:2D:42|7c:6c:f0:c9:1c:5a|68:7A:64:9B:A3:7E", re.IGNORECASE),
}
FORBIDDEN_DOC_PROMISES = ("开发路线图", "正在开发中", "开发中", "规划中", "第一阶段优先推进")


class GenericRepositoryTest(unittest.TestCase):
    def test_no_private_hardcoding_remains(self):
        violations = []
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT)
            if ".git" in rel.parts or rel.parts[0] in ("out", "evidence", ".cache", "sources", "private"):
                continue
            if rel.name in UPSTREAM_HISTORY_ALLOWLIST or rel.name in ("ROADMAP.local.md", "device.local.json"):
                continue
            if path.suffix not in (".py", ".sh", ".toml", ".json", ".c", ".cpp", ".h", ".inc", ".md", ".service", ".rules", ".cjs"):
                continue
            if rel.as_posix() == "tests/test_no_private_hardcoding.py":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for label, rx in FORBIDDEN_PATTERNS.items():
                if rx.search(text):
                    violations.append(f"{rel.as_posix()}: matched {label}")
        self.assertEqual(violations, [], "Found leftover private hardcoding:\n" + "\n".join(violations))

    def test_public_docs_have_no_roadmap_promises_and_valid_links(self):
        public_docs = ("README.md", "CONTRIBUTING.md", "SECURITY.md", "NOTICE")
        for doc_name in public_docs:
            doc_path = ROOT / doc_name
            text = doc_path.read_text(encoding="utf-8")
            for phrase in FORBIDDEN_DOC_PROMISES:
                self.assertNotIn(phrase, text, f"{doc_name} must not contain roadmap/promise phrase '{phrase}'")
            for target in re.findall(r"\]\(([^)#]+)", text):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                resolved = (doc_path.parent / target).resolve()
                self.assertTrue(resolved.exists(), f"Broken relative link in {doc_name}: {target}")

    def test_device_json_template_is_unbound(self):
        cfg = json.loads((ROOT / "device.json").read_text(encoding="utf-8"))
        self.assertIsNone(cfg.get("adb_serial"))
        self.assertIsNone(cfg.get("fastboot_serial"))
        self.assertEqual(cfg.get("excluded_serials"), [])
        self.assertIn("OPD2404", cfg.get("supported_models", []))

    def test_resolve_serial_precedence_and_autodetect(self):
        base = {
            "device_key": "unixnupad",
            "label": "OPD2404",
            "adb_serial": None,
            "fastboot_serial": None,
            "excluded_serials": ["skip001"],
        }
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(identity.resolve_serial("adb", explicit="cli999", identity=base), "cli999")
            with patch.dict(os.environ, {"OPD2404_SERIAL": "env888"}):
                self.assertEqual(identity.resolve_serial("adb", identity=base), "env888")
            with patch.object(identity, "discover_usb_serials", return_value=["skip001", "auto777"]):
                self.assertEqual(identity.resolve_serial("adb", identity=base), "auto777")
            with patch.object(identity, "discover_usb_serials", return_value=["devA", "devB"]):
                with self.assertRaisesRegex(RuntimeError, "multiple adb USB devices"):
                    identity.resolve_serial("adb", identity=base)
            with patch.object(identity, "discover_usb_serials", return_value=[]):
                with self.assertRaisesRegex(RuntimeError, "no adb USB tablet detected"):
                    identity.resolve_serial("adb", identity=base)

    def test_local_identity_override_isolated_from_tracked_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            cfg = tmp_root / "device.json"
            local_cfg = tmp_root / "device.local.json"
            cfg.write_text(json.dumps({
                "device_key": "unixnupad",
                "label": "OPD2404",
                "adb_serial": None,
                "fastboot_serial": None,
                "excluded_serials": [],
            }), encoding="utf-8")
            with patch.object(identity, "CONFIG", cfg), patch.object(identity, "LOCAL_CONFIG", local_cfg):
                identity.save_local_identity({"adb_serial": "my_pad_01", "fastboot_serial": "my_pad_01"})
                loaded = identity.load_identity()
                self.assertEqual(loaded["adb_serial"], "my_pad_01")
                raw_tracked = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertIsNone(raw_tracked["adb_serial"])

    def test_builtin_sensor_registry_has_zero_per_device_calibration(self):
        header_text = (ROOT / "package/PadSensorsRegistryData.h").read_text(encoding="utf-8")
        blob = bytes(int(x, 16) for x in re.findall(r"0x([0-9a-fA-F]{2})", header_text))
        entries = re.findall(r'\{\s*"([^"]+)",\s*(\d+)u,\s*(\d+)u,\s*(\d+)LL\s*\}', header_text)
        self.assertGreaterEqual(len(entries), 421)
        checked_cal = 0
        for name, off_s, sz_s, _mt in entries:
            if not sensor_gen.is_per_device_calibration_entry(name):
                continue
            checked_cal += 1
            raw = blob[int(off_s):int(off_s) + int(sz_s)]
            self.assertEqual(raw, sensor_gen.sanitize_registry_entry(name, raw),
                             f"Sensor registry entry {name} still contains unsanitized per-device calibration")
            obj = json.loads(raw.decode("utf-8"))
            for grp_name, grp in obj.items():
                if not isinstance(grp, dict):
                    continue
                for key, item in grp.items():
                    if not isinstance(item, dict):
                        continue
                    self.assertEqual(item.get("ver"), "0", f"{name}.{key} version not neutralized")
                    if key in ("x", "y", "z", "bias", "bias_0", "bias_1", "bias_2") and not grp_name.endswith(".scale"):
                        if item.get("type") != "grp":
                            self.assertEqual(item.get("data"), "0", f"{name}.{key} bias is non-zero")
        self.assertGreaterEqual(checked_cal, 45)


if __name__ == "__main__":
    unittest.main()
