# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 6 UX 收口单测：Codex-R2-32（OSK 焦点查询失败与手动隐藏保护）、Codex-R2-34（授权结果核验）与 hw.opd2404_pen_status。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

OSK_R2_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include <string.h>
#include "userland/osk/OskPolicy.h"

int main(void) {
    PadOskPolicy p;
    opd2404_osk_init(&p);

    /* 1. 焦点模式下 AX 查询临时失败：保持现状，绝不把已弹出的软键盘误收起 */
    PadOskDecision d = opd2404_osk_evaluate_focus(
        &p, 0, 0, true, false, PAD_OSK_MODE_FOCUS, true,
        PAD_OSK_FOCUS_QUERY_FAILED, false, false);
    assert(d.action == PAD_OSK_NONE && strcmp(d.reason, "focus-query-failed") == 0);

    /* 2. 焦点模式下用户手动隐藏软键盘后，停留在输入框内不被轮询覆盖强弹 */
    d = opd2404_osk_evaluate_focus(
        &p, 0, 0, false, false, PAD_OSK_MODE_FOCUS, true,
        PAD_OSK_FOCUS_TEXT_INPUT, true, false);
    assert(d.action == PAD_OSK_NONE && strcmp(d.reason, "focus-manual-hidden") == 0);

    /* 3. 清除手动隐藏后点击输入框正常唤出 */
    d = opd2404_osk_evaluate_focus(
        &p, 0, 0, false, false, PAD_OSK_MODE_FOCUS, true,
        PAD_OSK_FOCUS_TEXT_INPUT, false, false);
    assert(d.action == PAD_OSK_SHOW && strcmp(d.reason, "focus-text-input") == 0);

    /* 4. 明确失焦后正常收起 */
    d = opd2404_osk_evaluate_focus(
        &p, 0, 0, true, false, PAD_OSK_MODE_FOCUS, true,
        PAD_OSK_FOCUS_NOT_TEXT, false, false);
    assert(d.action == PAD_OSK_HIDE && strcmp(d.reason, "focus-lost") == 0);

    /* 5. 登录页或未授辅助功能权限仍安全降级为常驻模式 */
    opd2404_osk_init(&p);
    d = opd2404_osk_evaluate_focus(
        &p, 0, 0, false, false, PAD_OSK_MODE_FOCUS, true,
        PAD_OSK_FOCUS_QUERY_FAILED, true, true);
    assert(d.action == PAD_OSK_SHOW && strcmp(d.reason, "startup-no-keyboard") == 0);
    return 0;
}
'''

COMPANION_R2_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    /* 1. Codex-R2-34 管理员授权结果核验 */
    assert(opd2404_classify_priv_exec(true, 0, false, true, 80, 80) == PAD_PRIV_OK);
    assert(opd2404_classify_priv_exec(true, 0, false, false, 80, 0) == PAD_PRIV_OK);
    assert(opd2404_classify_priv_exec(false, -1, false, false, 80, 0) == PAD_PRIV_LAUNCH_FAILED);
    assert(opd2404_classify_priv_exec(true, 1, true, false, 80, 0) == PAD_PRIV_CANCELLED);
    assert(opd2404_classify_priv_exec(true, 1, false, false, 80, 0) == PAD_PRIV_EXEC_FAILED);
    assert(opd2404_classify_priv_exec(true, 0, false, true, 80, 100) == PAD_PRIV_VERIFY_MISMATCH);

    /* 2. hw.opd2404_pen_status / hw.opd2404_pencil_status 统一兼容解析 */
    PadPencilSummary ps;
    assert(opd2404_parse_pencil_summary("OPD2404 pen: attached=1 battery=92\n", &ps));
    assert(ps.present && ps.attached && ps.soc_percent == 92);

    assert(opd2404_parse_pencil_summary("OPD2404 pen: present=1 docked=0 pct=-1\n", &ps));
    assert(ps.present && !ps.attached && ps.soc_percent == -1);
    return 0;
}
'''


class Wave6UxCodexR2ClosureTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_osk_focus_r2_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "osk_r2.c"
            exe = Path(tmp) / "osk_r2"
            src.write_text(OSK_R2_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_osk_focus_r2_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "osk_r2.cpp"
            exe = Path(tmp) / "osk_r2_cpp"
            src.write_text(OSK_R2_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_companion_priv_and_pen_r2_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "comp_r2.c"
            exe = Path(tmp) / "comp_r2"
            src.write_text(COMPANION_R2_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_companion_priv_and_pen_r2_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "comp_r2.cpp"
            exe = Path(tmp) / "comp_r2_cpp"
            src.write_text(COMPANION_R2_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_wave6_source_contracts(self):
        osk = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        osk_hdr = (ROOT / "userland/osk/OskPolicy.h").read_text(encoding="utf-8")
        comp = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        for token in (
            "PAD_OSK_FOCUS_QUERY_FAILED",
            "opd2404_osk_evaluate_focus",
        ):
            self.assertIn(token, osk_hdr)
        self.assertIn("opd2404_osk_dual_target", osk)
        for token in (
            "OPD2404_SYSCTL_PEN_STATUS",
            "opd2404_classify_priv_exec",
            "runAuthorizedShellCommand:",
            "reportPrivilegedOutcome:",
            "User canceled",
            "PAD_PRIV_VERIFY_MISMATCH",
        ):
            self.assertIn(token, comp)


if __name__ == "__main__":
    unittest.main()
