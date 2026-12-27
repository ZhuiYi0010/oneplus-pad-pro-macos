# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.60 桌面真机六项修复与 macOS 热推/日志通道回归测试。"""

import hashlib
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zipimport
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from scripts import build_pad_boot_switch as switch
from scripts import build_pad_companion as companion
from scripts import pad_install


def _make_minimal_arm64_macho() -> bytes:
    """构造最小合法 64 位 ARM64 Mach-O（含 __TEXT + __LINKEDIT + 占位 LC_CODE_SIGNATURE）。"""
    page = 0x4000
    text_seg = struct.pack(
        "<II16sQQQQIIII",
        0x19,  # LC_SEGMENT_64
        72,
        b"__TEXT".ljust(16, b"\0"),
        0x100000000,
        page,
        0,
        page,
        5,
        5,
        0,
        0,
    )
    linkedit_seg = struct.pack(
        "<II16sQQQQIIII",
        0x19,
        72,
        b"__LINKEDIT".ljust(16, b"\0"),
        0x100004000,
        page,
        page,
        16,
        1,
        1,
        0,
        0,
    )
    sig_cmd = struct.pack("<IIII", 0x1D, 16, page, 16)
    cmds = text_seg + linkedit_seg + sig_cmd
    hdr = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0x80000002, 2, 3, len(cmds), 0, 0)
    return (hdr + cmds).ljust(page, b"\0") + b"\0" * 16


class DesktopV0660FixesTests(unittest.TestCase):
    def test_resign_macho_adhoc_v0x20400_execseg_and_der(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            bin_path = td / "sample"
            ent_path = td / "ent.plist"
            bin_path.write_bytes(_make_minimal_arm64_macho())
            ent_path.write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<plist version="1.0"><dict><key>com.apple.security.get-task-allow</key><true/></dict></plist>'
            )
            info_plist = (
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<plist version="1.0"><dict><key>CFBundleIdentifier</key><string>org.opd2404.test</string></dict></plist>'
            )
            resigned = switch.resign_macho_adhoc(
                bin_path,
                "org.opd2404.test",
                entitlements_plist=ent_path,
                special_slots={1: hashlib.sha256(info_plist).digest()},
            )
            info = switch.verify_macho_cdhash(resigned, "org.opd2404.test", require_execseg=True)
            self.assertEqual(info["identifier"], "org.opd2404.test")
            self.assertGreaterEqual(info["version"], 0x20400)
            self.assertEqual(info["exec_seg_limit"], 0x4000)
            self.assertTrue(info["exec_seg_flags"] & 0x1)
            # 确认 SuperBlob 内含 DER entitlements (slot 7)
            sig_off = 0x4000
            smagic, _, scount = struct.unpack_from(">3I", resigned, sig_off)
            self.assertEqual(smagic, 0xFADE0CC0)
            slots = {struct.unpack_from(">2I", resigned, sig_off + 12 + i * 8)[0] for i in range(scount)}
            self.assertIn(0, slots)
            self.assertIn(5, slots)
            self.assertIn(7, slots)

    def test_pad_update_zipapp_uses_deflated_and_imports_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "pad-update"
            companion.build_self_contained_pad_update(out)
            with zipfile.ZipFile(out, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("installer/macos_online_update.py", names)
                self.assertIn("installer/boot_guard.py", names)
                for zi in zf.infolist():
                    self.assertEqual(zi.compress_type, zipfile.ZIP_DEFLATED)
            importer = zipimport.zipimporter(str(out))
            self.assertIsNotNone(importer.find_spec("installer"))
            res = subprocess.run([sys.executable, str(out), "--help"], capture_output=True, text=True, check=True)
            self.assertIn("pad-update", res.stdout + res.stderr)

    def test_push_macos_dry_run_and_logs_macos_parser(self):
        p = pad_install.parser()
        args = p.parse_args(["push-macos", "--host", "192.168.1.99", "--payload-dir", str(ROOT), "--dry-run"])
        plan = pad_install.execute_push_macos(args)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["version"], "local-payload")

        log_args = p.parse_args(["logs-macos", "--host", "192.168.1.99", "--minutes", "5", "--lines", "80"])
        self.assertEqual(log_args.command, "logs-macos")
        self.assertEqual(log_args.host, "192.168.1.99")
        self.assertEqual(log_args.minutes, 5)
        self.assertEqual(log_args.lines, 80)


if __name__ == "__main__":
    unittest.main()
