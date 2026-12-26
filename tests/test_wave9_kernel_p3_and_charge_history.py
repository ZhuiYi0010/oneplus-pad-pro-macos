# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 9A Display P3 广色域属性对齐与拔线后充电协议/峰值功率历史持久化单测。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
CXX = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")


class Wave9KernelP3AndChargeHistoryTests(unittest.TestCase):
    def test_display_p3_properties_and_night_shift_synergy(self):
        disp = (ROOT / "package/PadLegacyDisplay.cpp").read_text(encoding="utf-8")
        self.assertIn('nub->setProperty("DisplayColorSpace", "Display P3");', disp)
        self.assertIn('nub->setProperty("WideColorGamut", kOSBooleanTrue);', disp)
        self.assertIn('nub->setProperty("ColorPrimaries", prim);', disp)
        for coord in ('putPrim("rx", 6800u)', 'putPrim("gx", 2650u)', 'putPrim("bx", 1500u)', 'putPrim("wx", 3127u)'):
            self.assertIn(coord, disp)

        color = (ROOT / "package/PadDpuColor.inc").read_text(encoding="utf-8")
        # 确认 Display P3 (colorimetry=14) 与硬件夜览矩阵共同驻留且互不破坏
        self.assertIn("{kDisplayColorID + 2u,  8u, 0u, 0u, 14u}", color)
        self.assertIn("{kDisplayColorID + 3u, 10u, 0u, 0u, 14u}", color)
        self.assertIn("opd2404_night_shift_compute(nsKelvin)", color)

    def test_charge_history_retained_across_unplug(self):
        sc = (ROOT / "package/PadSc8547.cpp").read_text(encoding="utf-8")
        self.assertIn("uint8_t lastSessionProtocol = PAD_CHARGE_PROTO_NONE;", sc)
        self.assertIn("uint32_t lastSessionPeakMw = 0;", sc)
        self.assertIn('extern "C" void opd2404_sc8547_on_unplug(int socPct, int tempDeciC)', sc)
        self.assertIn("last_proto=%s last_peak_mw=%u", sc)
        self.assertIn("opd2404_charge_protocol_name(gSc.lastSessionProtocol)", sc)

        glink = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        self.assertIn("void opd2404_sc8547_on_unplug(int socPct, int tempDeciC) __attribute__((weak_import));", glink)
        unplug_blk = glink[glink.index("if (!online) {"):glink.index("if (!enabled) {")]
        self.assertIn("opd2404_sc8547_on_unplug(socPct, tempDeciUnplug);", unplug_blk)

    def test_codex_r3_d01_d02_d06_d07_d08_closure(self):
        # D01 + D02: evaluateFastCharge 中 socPct 仅声明一次且按 (v[Capacity] + 50) / 100 换算
        glink = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        fn = glink[glink.index("void evaluateFastCharge("):glink.index("void handleGlinkNotify(") if "void handleGlinkNotify(" in glink else glink.index("bool enqueueSetCmd(") + 25000]
        self.assertEqual(fn.count("int socPct =") + fn.count("int32_t socPct ="), 1)
        self.assertIn("static_cast<int>((v[Capacity] + 50) / 100)", fn)
        # D06: 发布新供电读数并释放锁后触发 opd2404_clamshell_reevaluate
        self.assertIn("if (!online && &opd2404_clamshell_reevaluate)", glink)

        # D07: powerd 先完成 CPU 上限与统一 LPM 标志写入，失败时不触碰 GPU 上限
        powerd = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        self.assertIn("if (!lpmFlagOk || !cpuCapOk)", powerd)
        self.assertLess(powerd.index("if (!lpmFlagOk || !cpuCapOk)"), powerd.index("PadLpmPlan plan = opd2404_lpm_plan("))

        # D08: pad-torch 获取互斥锁失败立即返回非零，禁止无锁修改状态
        torch_c = (ROOT / "userland/torch/pad-torch.c").read_text(encoding="utf-8")
        self.assertGreaterEqual(torch_c.count("if (lk < 0)"), 3)
        self.assertIn("if (lk < 0 || !has_owner_track)", torch_c)

    @unittest.skipUnless(CC and CXX, "C/C++ compiler required")
    def test_all_16_freestanding_headers_single_tu_c11_and_cpp17(self):
        src = r"""
#include "boot/stage0/handoff.h"
#include "boot/guard/boot_guard.h"
#include "boot/picker_ui.h"
#include "boot/handoff_policy.h"
#include "boot/ui_assets.h"
#include "userland/osk/OskPolicy.h"
#include "userland/pad-companion/CompanionPolicy.h"
#include "package/PadTouchRotation.h"
#include "userland/powerd/PowerPolicy.h"
#include "userland/rotate/AutoRotatePolicy.h"
#include "userland/torch/TorchArgs.h"
#include "userland/wifi-service/WifiProfile.h"
#include "userland/wifi-service/DesktopGate.h"
#include "package/PadChargePolicy.h"
#include "package/PadColorPolicy.h"
int main(void) { return 0; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            for comp, std, lang in ((CC, "-std=c11", "c"), (CXX, "-std=c++17", "c++")):
                exe = Path(tmp) / f"all16_{lang}"
                subprocess.run(
                    [comp, std, "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                     "-x", lang, "-", "-o", str(exe)],
                    input=src, text=True, check=True,
                )


if __name__ == "__main__":
    unittest.main()
