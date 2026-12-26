# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 8 UX 夜览护眼（Night Shift）状态栏集成、pad-diag.sh 扩展与双语文档同步单测。"""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)
SH = shutil.which("sh")
DIAG_SH = ROOT / "userland/pad-companion/pad-diag.sh"

NIGHT_SHIFT_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    assert(opd2404_night_shift_clamp_kelvin(0) == 0);
    assert(opd2404_night_shift_clamp_kelvin(-100) == 0);
    assert(opd2404_night_shift_clamp_kelvin(2000) == 2700);
    assert(opd2404_night_shift_clamp_kelvin(3800) == 3800);
    assert(opd2404_night_shift_clamp_kelvin(9000) == 6500);

    assert(opd2404_night_shift_bucket_kelvin(0) == 0);
    assert(opd2404_night_shift_bucket_kelvin(2900) == 3000);
    assert(opd2404_night_shift_bucket_kelvin(3800) == 3800);
    assert(opd2404_night_shift_bucket_kelvin(4800) == 4800);
    assert(opd2404_night_shift_bucket_kelvin(6000) == 4800);

    assert(opd2404_night_shift_is_valid_preset(0) == true);
    assert(opd2404_night_shift_is_valid_preset(3000) == true);
    assert(opd2404_night_shift_is_valid_preset(3800) == true);
    assert(opd2404_night_shift_is_valid_preset(4800) == true);
    assert(opd2404_night_shift_is_valid_preset(4200) == false);

    assert(opd2404_sysctl_key_is_allowed_write(OPD2404_SYSCTL_NIGHT_SHIFT_K) == true);
    return 0;
}
'''


class Wave8UxNightShiftTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_night_shift_policy_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ns.c"
            exe = Path(tmp) / "ns"
            src.write_text(NIGHT_SHIFT_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_night_shift_policy_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ns.cpp"
            exe = Path(tmp) / "ns_cpp"
            src.write_text(NIGHT_SHIFT_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_companion_night_shift_source_contracts(self):
        hdr = (ROOT / "userland/pad-companion/CompanionPolicy.h").read_text(encoding="utf-8")
        src = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        self.assertIn("hw.opd2404_night_shift_kelvin", hdr)
        for token in (
            "OPD2404_SYSCTL_NIGHT_SHIFT_K",
            "actionSetNightShift:",
            "opd2404_night_shift_bucket_kelvin",
            "opd2404_night_shift_is_valid_preset",
            "夜览护眼",
            "需新版显示驱动",
            "Night Shift:",
        ):
            self.assertIn(token, src)

    @unittest.skipUnless(SH and os.name != "nt", "需要 POSIX sh 环境")
    def test_pad_diag_reports_night_shift(self):
        subprocess.run([SH, "-n", str(DIAG_SH)], check=True)
        with tempfile.TemporaryDirectory() as tmp:
            mock_sysctl = Path(tmp) / "sysctl"
            mock_sysctl.write_text(
                '#!/bin/sh\n[ "$2" = "hw.opd2404_night_shift_kelvin" ] && echo 3800 || exit 1\n',
                encoding="utf-8",
                newline="\n",
            )
            mock_sysctl.chmod(mock_sysctl.stat().st_mode | stat.S_IXUSR)
            env = dict(os.environ)
            env["PAD_DIAG_SYSCTL_BIN"] = str(mock_sysctl)
            env["PAD_DIAG_DEFAULTS_BIN"] = "/bin/false"
            res_json = subprocess.run([SH, str(DIAG_SH), "--json"], env=env, capture_output=True, text=True, check=True)
            data = json.loads(res_json.stdout)
            self.assertEqual(data["night_shift_kelvin"], "3800")
            res_txt = subprocess.run([SH, str(DIAG_SH)], env=env, capture_output=True, text=True, check=True)
            self.assertIn("Night Shift:         3800 K", res_txt.stdout)

    def test_four_docs_night_shift_alignment(self):
        for rel, token in (
            ("README.md", "夜览暖色温"),
            ("README.en.md", "Night Shift"),
            ("docs/FAQ.md", "夜览护眼"),
            ("docs/FAQ.en.md", "Night Shift"),
        ):
            self.assertIn(token, (ROOT / rel).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
