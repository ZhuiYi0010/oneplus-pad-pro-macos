# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 11 最终收官检查：pad-diag.sh --check 实测、CHANGELOG 洁净度与 CI 工作流无 BOM 校验。"""

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DIAG_SH = ROOT / "userland/pad-companion/pad-diag.sh"
SH = shutil.which("sh")


class Wave11FinalPolishTests(unittest.TestCase):
    @unittest.skipUnless(SH and os.name != "nt", "需要 POSIX sh 环境")
    def test_pad_diag_check_mode(self):
        subprocess.run([SH, "-n", str(DIAG_SH)], check=True)
        with tempfile.TemporaryDirectory() as tmp:
            mock_sysctl = Path(tmp) / "sysctl"
            mock_sysctl.write_text(
                "#!/bin/sh\n"
                'case "$2" in\n'
                "  hw.opd2404_panel_hz) echo 144 ;;\n"
                "  hw.opd2404_charge_policy_status) echo 'limit=80% suspended=0' ;;\n"
                "  hw.opd2404_thermal_status) echo 'd0=40.0/50.0' ;;\n"
                "  hw.opd2404_cpufreq_status) echo 'mode=4' ;;\n"
                "  hw.opd2404_touch_rotation) echo 0 ;;\n"
                "  hw.opd2404_night_shift_kelvin) echo 3800 ;;\n"
                "  hw.opd2404_pen_status) echo 'attached=1 battery=90' ;;\n"
                "  hw.opd2404_crashlog_status) echo 'state=clean' ;;\n"
                "  *) exit 1 ;;\n"
                "esac\n",
                encoding="utf-8",
                newline="\n",
            )
            mock_sysctl.chmod(mock_sysctl.stat().st_mode | stat.S_IXUSR)

            env_full = dict(os.environ)
            env_full["PAD_DIAG_SYSCTL_BIN"] = str(mock_sysctl)
            env_full["PAD_DIAG_DEFAULTS_BIN"] = "/bin/false"
            res_full = subprocess.run(
                [SH, str(DIAG_SH), "--check"], env=env_full, capture_output=True, text=True, check=True
            )
            self.assertIn("Quick Health Check (read-only)", res_full.stdout)
            self.assertIn("[OK]  display_hz", res_full.stdout)
            self.assertIn("Summary: ready=8/8", res_full.stdout)

            env_empty = dict(os.environ)
            env_empty["PAD_DIAG_SYSCTL_BIN"] = "/bin/false"
            env_empty["PAD_DIAG_DEFAULTS_BIN"] = "/bin/false"
            res_empty = subprocess.run(
                [SH, str(DIAG_SH), "--check"], env=env_empty, capture_output=True, text=True, check=True
            )
            self.assertIn("[N/A] display_hz", res_empty.stdout)
            self.assertIn("Summary: ready=0/8", res_empty.stdout)

            # --json 与 --check 互斥返回码 2
            res_conflict = subprocess.run(
                [SH, str(DIAG_SH), "--json", "--check"], capture_output=True, text=True
            )
            self.assertEqual(res_conflict.returncode, 2)

    def test_changelog_no_control_chars_and_no_duplicate_version_headers(self):
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        for idx, ch in enumerate(changelog):
            code = ord(ch)
            if code < 0x20 and ch not in ("\n", "\r", "\t"):
                self.fail(f"CHANGELOG.md 第 {idx} 字符包含非法控制字符: 0x{code:02x}")
        headers = re.findall(r"^##\s+\[?(v?\d+\.\d+\.\d+)\]?", changelog, flags=re.MULTILINE)
        self.assertGreater(len(headers), 0)
        self.assertEqual(len(headers), len(set(headers)), f"CHANGELOG.md 存在重复版本头: {headers}")

    def test_github_workflows_have_no_utf8_bom(self):
        wf_dir = ROOT / ".github/workflows"
        files = sorted(wf_dir.glob("*.yml")) + sorted(wf_dir.glob("*.yaml"))
        self.assertGreater(len(files), 0)
        for wf in files:
            raw = wf.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{wf.name} 不应包含 UTF-8 BOM")


if __name__ == "__main__":
    unittest.main()
