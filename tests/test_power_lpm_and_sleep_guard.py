# SPDX-License-Identifier: BSD-2-Clause-Patent
"""低电量模式硬件降频联动与极低电量防掉电自动休眠保护测试。"""

from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import build_pad_boot_switch as switch, build_pad_powerd as powerd, stage_pad_dualmode as stage
from tests.test_boot_handoff_policy import signed_fixture

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)

HARNESS = r'''
#include <assert.h>
#include "userland/powerd/PowerPolicy.h"

int main(void) {
    /* 1. 极低电量 3 次防抖 + 90s 唤醒宽限期 + 冷却防死循环休眠 */
    PadPowerGuard g;
    opd2404_power_guard_init(&g, 1000ULL);

    /* 刚唤醒 90s 宽限期内即使连续 3 次 2% 也不立即重睡 */
    for (unsigned i = 0; i < 4; ++i) {
        PadPowerSample s = {2, true, false, false, -800, 10000ULL + i * 15000ULL};
        assert(opd2404_power_step(&g, &s) == PAD_PWR_ACTION_NONE);
    }

    /* 超过 90s 宽限期，确认连续达到阈值触发休眠 */
    PadPowerSample crit = {3, true, false, false, -900, 100000ULL};
    assert(opd2404_power_step(&g, &crit) == PAD_PWR_ACTION_SLEEP);

    /* 冷却 120s 内不重复触发 */
    PadPowerSample crit2 = {2, true, false, false, -900, 150000ULL};
    assert(opd2404_power_step(&g, &crit2) == PAD_PWR_ACTION_NONE);

    /* 插上充电器立即清零连续计数并允许恢复 */
    PadPowerSample chg = {3, true, true, true, 2500, 300000ULL};
    assert(opd2404_power_step(&g, &chg) == PAD_PWR_ACTION_NONE);
    assert(g.critical_streak == 0);

    /* 2. 外接弱充但仍净放电 >= 30s 触发保护 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample w0 = {2, true, true, false, -200, 100000ULL};
    assert(opd2404_power_step(&g, &w0) == PAD_PWR_ACTION_NONE);
    PadPowerSample w1 = {2, true, true, false, -200, 130000ULL};
    assert(opd2404_power_step(&g, &w1) == PAD_PWR_ACTION_NONE); /* streak 1 */
    PadPowerSample w2 = {2, true, true, false, -200, 145000ULL};
    assert(opd2404_power_step(&g, &w2) == PAD_PWR_ACTION_NONE); /* streak 2 */
    PadPowerSample w3 = {2, true, true, false, -200, 160000ULL};
    assert(opd2404_power_step(&g, &w3) == PAD_PWR_ACTION_SLEEP); /* streak 3 -> SLEEP */

    /* 3. 低电量警告仅触发一次，电量回升后复位 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample warn1 = {10, true, false, false, -600, 200000ULL};
    assert(opd2404_power_step(&g, &warn1) == PAD_PWR_ACTION_WARN);
    PadPowerSample warn2 = {9, true, false, false, -600, 215000ULL};
    assert(opd2404_power_step(&g, &warn2) == PAD_PWR_ACTION_NONE);

    /* 4. 低电量模式硬件降频与恢复，尊重用户更保守档位与期间手动改动 */
    PadLpmState st;
    opd2404_lpm_init(&st);
    PadLpmApply a1 = opd2404_lpm_plan(&st, true, true, 0, true, 120);
    assert(a1.write_gpu && a1.gpu_max_level == OPD2404_LPM_GPU_MAX_LEVEL);
    assert(a1.write_panel && a1.panel_hz == OPD2404_LPM_PANEL_HZ);

    /* 退出 LPM 时：若用户手动把刷新率改成了 48Hz，不应覆写刷新率，但应还原 GPU 档位 */
    PadLpmApply a2 = opd2404_lpm_plan(&st, false, true, OPD2404_LPM_GPU_MAX_LEVEL, true, 48);
    assert(a2.write_gpu && a2.gpu_max_level == 0);
    assert(!a2.write_panel);

    /* 若用户原本 GPU 已锁 2 档、刷新率已锁 30Hz，开启 LPM 不得反向拔高 */
    PadLpmApply a3 = opd2404_lpm_plan(&st, true, true, 2, true, 30);
    assert(!a3.write_gpu && !a3.write_panel);
    return 0;
}
'''


class PowerLpmAndSleepGuardTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_power_policy_c_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test_power_policy.c"
            exe = Path(tmp) / "test_power_policy"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_powerd_build_and_stage_contracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "powerd"
            with patch.object(switch, "IDENT", powerd.IDENT):
                data, cdhash = signed_fixture()

            def tool(cmd, *, env, check):
                if Path(cmd[0]).name == "ldid-metal":
                    Path(cmd[-1]).write_bytes(data)

            with patch.object(sys, "argv", ["build", "--output", str(out)]), \
                    patch.object(subprocess, "run", tool), patch("builtins.print"):
                powerd.main()

            files, hashes = {}, []
            report = stage.stage_powerd_into_addon(files, hashes, out, required=True)
            self.assertEqual(report["cdhash"], cdhash)
            self.assertEqual(files[powerd.BINARY][0], 0o755)
            job = plistlib.loads(files[powerd.PLIST][1])
            self.assertEqual(job["Label"], "org.opd2404.powerd")
            self.assertEqual(job["UserName"], "root")
            self.assertEqual(job["ProgramArguments"], ["/private/var/ngpu/bin/pad-powerd"])
            self.assertTrue(job["RunAtLoad"])

        batt_cpp = (ROOT / "package/PadBattery.cpp").read_text(encoding="utf-8")
        self.assertIn("setAtWarnLevel(", batt_cpp)
        self.assertIn("setAtCriticalLevel(", batt_cpp)


if __name__ == "__main__":
    unittest.main()
