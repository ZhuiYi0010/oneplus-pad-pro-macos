# SPDX-License-Identifier: BSD-2-Clause-Patent
"""低电量模式硬件降频联动与极低电量防掉电自动休眠保护测试。"""

import json
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from installer import assemble
from scripts import build_pad_boot_switch as switch, build_pad_powerd as powerd, stage_pad_dualmode as stage
from tests.test_boot_handoff_policy import signed_fixture
from tools import build_installer_img

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)

HARNESS = r'''
#include <assert.h>
#include "userland/powerd/PowerPolicy.h"

int main(void) {
    /* 1. 极低电量 3 次防抖（每次至少间隔 10s）+ 90s 唤醒宽限期 + 冷却防死循环休眠 */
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

    /* M2-005: 1 秒内连打多次高频通知不得推进超过 1 次确认计数 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample burst1 = {2, true, false, false, -800, 200000ULL};
    PadPowerSample burst2 = {2, true, false, false, -800, 200500ULL};
    PadPowerSample burst3 = {2, true, false, false, -800, 201000ULL};
    assert(opd2404_power_step(&g, &burst1) == PAD_PWR_ACTION_NONE);
    assert(opd2404_power_step(&g, &burst2) == PAD_PWR_ACTION_NONE);
    assert(opd2404_power_step(&g, &burst3) == PAD_PWR_ACTION_NONE);
    assert(g.critical_streak == 1);

    /* 插上充电器立即清零连续计数并允许恢复 */
    PadPowerSample chg = {3, true, true, true, 2500, 300000ULL};
    assert(opd2404_power_step(&g, &chg) == PAD_PWR_ACTION_NONE);
    assert(g.critical_streak == 0);

    /* 2. M2-004: 唤醒与无效采样必须清零弱充计时状态 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample w0 = {2, true, true, false, -200, 100000ULL};
    assert(opd2404_power_step(&g, &w0) == PAD_PWR_ACTION_NONE);
    assert(g.weak_drain_active);
    opd2404_power_guard_on_wake(&g, 110000ULL);
    assert(!g.weak_drain_active);

    /* 外接弱充连续净放电 >= 30s 且满 3 次间隔确认后触发休眠 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample wd0 = {2, true, true, false, -200, 100000ULL};
    assert(opd2404_power_step(&g, &wd0) == PAD_PWR_ACTION_NONE);
    PadPowerSample wd1 = {2, true, true, false, -200, 130000ULL};
    assert(opd2404_power_step(&g, &wd1) == PAD_PWR_ACTION_NONE);
    PadPowerSample wd2 = {2, true, true, false, -200, 145000ULL};
    assert(opd2404_power_step(&g, &wd2) == PAD_PWR_ACTION_NONE);
    PadPowerSample wd3 = {2, true, true, false, -200, 160000ULL};
    assert(opd2404_power_step(&g, &wd3) == PAD_PWR_ACTION_SLEEP);

    /* 3. 低电量警告仅触发一次，电量回升后复位 */
    opd2404_power_guard_init(&g, 0ULL);
    PadPowerSample warn1 = {10, true, false, false, -600, 200000ULL};
    assert(opd2404_power_step(&g, &warn1) == PAD_PWR_ACTION_WARN);
    PadPowerSample warn2 = {9, true, false, false, -600, 215000ULL};
    assert(opd2404_power_step(&g, &warn2) == PAD_PWR_ACTION_NONE);

    /* 4. M2-002 & M2-003 & R2-01: 仅无损联动 GPU 档位，读取或写入失败时均不提交状态 */
    PadLpmState st;
    opd2404_lpm_init(&st);
    PadLpmPlan pReadFailIn = opd2404_lpm_plan(&st, true, false, 0);
    assert(pReadFailIn.defer_commit && !pReadFailIn.write_gpu);
    opd2404_lpm_commit(&st, &pReadFailIn, true);
    assert(!st.active && !st.gpu_overridden);

    PadLpmPlan p1 = opd2404_lpm_plan(&st, true, true, 0);
    assert(!p1.defer_commit && p1.write_gpu && p1.gpu_max_level == OPD2404_LPM_GPU_MAX_LEVEL);
    opd2404_lpm_commit(&st, &p1, false); /* 模拟写入失败 */
    assert(!st.active && !st.gpu_overridden);

    opd2404_lpm_commit(&st, &p1, true); /* 写入成功 */
    assert(st.active && st.gpu_overridden && st.saved_gpu_max_level == 0);

    /* 退出 LPM 时若临时读取失败，必须保留覆盖状态待后续重试 */
    PadLpmPlan pReadFailOut = opd2404_lpm_plan(&st, false, false, 0);
    assert(pReadFailOut.defer_commit && !pReadFailOut.write_gpu);
    opd2404_lpm_commit(&st, &pReadFailOut, true);
    assert(st.active && st.gpu_overridden && st.saved_gpu_max_level == 0);

    /* 退出 LPM 还原失败时保留保存状态以供重试 */
    PadLpmPlan p2 = opd2404_lpm_plan(&st, false, true, OPD2404_LPM_GPU_MAX_LEVEL);
    assert(!p2.defer_commit && p2.write_gpu && p2.gpu_max_level == 0);
    opd2404_lpm_commit(&st, &p2, false);
    assert(st.active && st.gpu_overridden);
    opd2404_lpm_commit(&st, &p2, true);
    assert(!st.active && !st.gpu_overridden);

    /* 用户原本 GPU 已锁 2 档时开启 LPM 不得反向拔高 */
    PadLpmPlan p3 = opd2404_lpm_plan(&st, true, true, 2);
    assert(!p3.write_gpu);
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

    def test_powerd_build_stage_and_compose_integration(self):
        self.assertIn("build_pad_powerd", build_installer_img.RUNTIME["scripts"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "userland/pad-powerd"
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

            # 端到端验证 assemble._compose_components 自动把可选 pad-powerd 编入 addon.bin 与 trustcache
            (root / "userland/cdhashes.json").write_text(json.dumps(hashes), encoding="utf-8")
            base = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose_components(dict.fromkeys(assemble.TRUST, base), root)
            addon = (root / "addon.bin").read_bytes()
            self.assertIn(b"bin/pad-powerd", addon)
            self.assertIn(b"Library/LaunchDaemons/org.opd2404.powerd.plist", addon)
            cache = (root / "trustcache").read_bytes()
            count, _, _, _, offset = struct.unpack_from("<5I", cache)
            self.assertEqual(count, 4)
            self.assertIn(cdhash, [cache[i:i + 20].hex() for i in range(offset + 24, len(cache), 24)])

        batt_cpp = (ROOT / "package/PadBattery.cpp").read_text(encoding="utf-8")
        self.assertIn("setAtWarnLevel(false);", batt_cpp)
        self.assertIn("setAtCriticalLevel(false);", batt_cpp)
        powerd_m = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        self.assertNotIn("hw.opd2404_panel_hz", powerd_m)
        self.assertIn("opd2404_lpm_commit", powerd_m)


if __name__ == "__main__":
    unittest.main()
