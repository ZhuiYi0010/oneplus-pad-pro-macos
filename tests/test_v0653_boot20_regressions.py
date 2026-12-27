# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.53 启动 20% 进度条重启根因修复与 NVRAM 崩溃持久化回归测试。"""

import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

from installer import prebuilt
from tests.synthetic_fixtures import BOOT_TOML


ROOT = Path(__file__).resolve().parents[1]


class Boot20RegressionTests(unittest.TestCase):
    def test_boot_config_requires_aks_and_acm_fastsim_args(self):
        base = BOOT_TOML.decode("utf-8")
        self.assertEqual(prebuilt.audit_boot_config(base), base)
        for token in ("offline-key-events=1", "aks=1", "aks-sls=3", "acm_fastsim=1"):
            with self.subTest(missing=token), self.assertRaises(prebuilt.ComplianceError):
                prebuilt.audit_boot_config(base.replace(token, "").replace("  ", " "))
            key = token.split("=", 1)[0]
            with self.subTest(conflict=key), self.assertRaises(prebuilt.ComplianceError):
                prebuilt.audit_boot_config(base.replace(token, f"{key}=0"))

    def test_direct_ufs_data_nvram_panic_write_and_bounded_volume_wait(self):
        src = (ROOT / "package/DirectUfsData.inc").read_text(encoding="utf-8")
        self.assertIn("extern \"C\" int opd2404_nvram_panic_write (const void *page4k)", src)
        self.assertIn("constexpr unsigned kPanicNvramSlot = 3U;", src)
        self.assertIn("if (targetLba != gPadNvramLast || targetLba > 0xffffffffULL) return EINVAL;", src)
        self.assertIn("gHostPanic = true;", src)
        self.assertIn("kMaxAttempts = 200U", src)
        self.assertIn("IOSleep (50);", src)

    def test_boot_trace_uses_nvram_panic_write_and_safe_pmic_wdt_rollback(self):
        src = (ROOT / "package/PadUfsBootTrace.inc").read_text(encoding="utf-8")
        self.assertIn("opd2404_nvram_panic_write(&sample);", src)
        self.assertNotIn("hostWrite4k(0, gPadNvramFirst + 3ULL", src)
        self.assertIn("const bool cfgMatched =", src)
        self.assertIn("const bool stillEnabled = (gPmicWdtCurEn & 0x80u) != 0u;", src)
        self.assertIn("armcpu_wdt_cpu0_cnt, __ATOMIC_ACQUIRE) > initCpu0Cnt", src)

    def test_gpu_state_machine_and_dpu_clock_and_error_code_contracts(self):
        gfx = (ROOT / "package/PadA750Graphics.inc").read_text(encoding="utf-8")
        self.assertIn("if (status == kIOReturnSuccess && padA750GraphicsLive)", gfx)
        self.assertIn("padA750GraphicsLive = false;", gfx)

        coh = (ROOT / "package/PadA750Coherence.inc").read_text(encoding="utf-8")
        self.assertIn("native_adreno_owned_coherent = 0;", coh)
        self.assertIn("native_adreno_io_coherent = 0;", coh)

        vblank = (ROOT / "package/PadDpuVblank.inc").read_text(encoding="utf-8")
        self.assertIn("mrs %0, cntvct_el0", vblank)
        self.assertNotIn("mrs %0, cntpct_el0", vblank)

        tables = (ROOT / "package/PadDpuTables.inc").read_text(encoding="utf-8")
        self.assertNotIn("0xdead00", tables.lower())
        self.assertIn("0x7ead0010", tables)

        for rel in ("package/PadDpuScanout.inc", "package/PadDp.cpp", "package/PadExternalDisplay.cpp"):
            body = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("0xFFFF0000u", body)

        ks = (ROOT / "package/keystore/PadKeyStoreProbe.cpp").read_text(encoding="utf-8")
        self.assertIn('PE_get_default("aks"', ks)
        self.assertIn('PE_get_default("aks-sls"', ks)
        self.assertIn('PE_get_default("offline-key-events"', ks)

    def test_read_pad_boot_trace_nvram_panic_parser(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            nvram = bytearray(16384)
            msg = b"OPD2404 WATCHDOG RESET: reason=test-case uptime_ms=12345\n"
            hdr = struct.pack("<8sQIIII", b"PADBTPAN", 0x4F50443234303450, 255, len(msg), 4, 9)
            nvram[3 * 4096:3 * 4096 + len(hdr)] = hdr
            nvram[3 * 4096 + len(hdr):3 * 4096 + len(hdr) + len(msg)] = msg
            img = tmp / "macos_nvram.bin"
            img.write_bytes(nvram)
            out_dir = tmp / "out"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts/read_pad_boot_trace.py"),
                 "--nvram-panic", str(img), "--output", str(out_dir)],
                capture_output=True, text=True, check=True,
            )
            parsed = json.loads(proc.stdout)
            self.assertTrue(parsed["present"])
            self.assertEqual(parsed["display_stage"], 4)
            self.assertEqual(parsed["ufs_step"], 9)
            self.assertIn("reason=test-case", parsed["text"])
            self.assertEqual((out_dir / "xnu-panic.log").read_text(encoding="utf-8"), parsed["text"])


if __name__ == "__main__":
    unittest.main()
