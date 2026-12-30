# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 4 UX 控制项、诊断导出摘要与英文排障手册 FAQ.en.md 专属单测。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

WAVE4_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    /* 1. 屏幕空闲自适应降频 vs 提笔防断触锁定高刷 */
    assert(opd2404_panel_idle_drop_is_enabled(30) == true);
    assert(opd2404_panel_idle_drop_is_enabled(60) == true);
    assert(opd2404_panel_idle_drop_is_enabled(120) == false);
    assert(opd2404_panel_idle_drop_is_enabled(0) == false);

    assert(opd2404_panel_idle_drop_toggle_target(30) == 120);
    assert(opd2404_panel_idle_drop_toggle_target(60) == 120);
    assert(opd2404_panel_idle_drop_toggle_target(120) == 30);
    assert(opd2404_panel_idle_drop_toggle_target(0) == 30);

    /* 2. 磁吸键盘 Mac 键位归位切换与 sysctl 写入白名单 */
    assert(opd2404_pogo_mac_keys_toggle_target(0) == 1);
    assert(opd2404_pogo_mac_keys_toggle_target(1) == 0);
    assert(opd2404_sysctl_key_is_allowed_write(OPD2404_SYSCTL_POGO_MAC_KEYS) == true);
    assert(opd2404_sysctl_key_is_allowed_write(OPD2404_SYSCTL_PANEL_AUTO_MIN) == true);
    assert(opd2404_sysctl_key_is_allowed_write("hw.opd2404_torch") == false);
    assert(opd2404_sysctl_key_is_allowed_write("kern.ostype;rm -rf /") == false);
    assert(opd2404_sysctl_key_is_allowed_write(NULL) == false);
    return 0;
}
'''


class Wave4UxControlsAndEnFaqTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_wave4_policy_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "wave4.c"
            exe = Path(tmp) / "wave4"
            src.write_text(WAVE4_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_wave4_policy_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "wave4.cpp"
            exe = Path(tmp) / "wave4_cpp"
            src.write_text(WAVE4_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_pad_companion_wave4_controls_and_diagnostics(self):
        src = "\n".join(
            (ROOT / "userland/pad-companion" / name).read_text(encoding="utf-8")
            for name in ("PadCompanion.m", "CaihongStatusPopover.h", "CaihongMetrics.h")
        )
        self.assertIn('#define OPD2404_SYSCTL_POGO_MAC_KEYS    "hw.opd2404_pogo_mac_mods"',
                      (ROOT / "userland/pad-companion/CompanionPolicy.h").read_text(encoding="utf-8"))
        for token in (
            "OPD2404_SYSCTL_POGO_MAC_KEYS",
            "OPD2404_SYSCTL_PANEL_AUTO_MIN",
            "OPD2404_SYSCTL_TOUCH_ROTATION",
            "actionToggleMacKeys:",
            "popoverSetPanelAutoMinHz:",
            "onSegPanelMinChanged:",
            "opd2404_sysctl_key_is_allowed_write",
            "需更新键盘驱动",
            "[UX & Companion Summary]",
            "Thermal Pressure:",
            "Auto-Rotate Lock:",
            "Touch Rotation:",
            "Update Preflight:",
        ):
            self.assertIn(token, src)

    def test_bilingual_faq_and_cross_links(self):
        faq_zh = (ROOT / "docs/FAQ.md").read_text(encoding="utf-8")
        faq_en = (ROOT / "docs/FAQ.en.md").read_text(encoding="utf-8")
        readme_en = (ROOT / "README.en.md").read_text(encoding="utf-8")
        install_en = (ROOT / "docs/INSTALL.en.md").read_text(encoding="utf-8")

        self.assertIn("[English](FAQ.en.md)", faq_zh)
        self.assertIn("[简体中文](FAQ.md)", faq_en)
        self.assertIn("docs/FAQ.en.md", readme_en)
        self.assertIn("FAQ.en.md", install_en)

        for fact in (
            "OPD2404",
            "OPD2403",
            "OnePlus Pad 2",
            "Regular Users",
            "Developers",
            "pad-osk",
            "PadCompanion",
            "pad-rotated",
            "pad-torch",
            "pad-powerd",
            "Stage 0",
            "EFI/PREV/",
        ):
            self.assertIn(fact, faq_en)


if __name__ == "__main__":
    unittest.main()
