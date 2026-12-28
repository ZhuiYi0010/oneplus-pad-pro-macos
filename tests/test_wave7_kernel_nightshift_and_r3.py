# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 7A 硬件级夜览暖色温矩阵策略与 Gemini-R3-01（fastchg=0 养护上限）单测。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
CXX = shutil.which("g++") or shutil.which("clang++") or shutil.which("c++")


class Wave7KernelNightShiftAndR3Tests(unittest.TestCase):
    @unittest.skipUnless(CC and CXX, "C/C++ compiler required")
    def test_night_shift_policy_and_16_header_single_tu(self):
        harness = r"""
#include <assert.h>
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

int main(void) {
    assert(opd2404_night_shift_valid_kelvin(0));
    assert(opd2404_night_shift_valid_kelvin(2700));
    assert(opd2404_night_shift_valid_kelvin(4200));
    assert(opd2404_night_shift_valid_kelvin(6500));
    assert(!opd2404_night_shift_valid_kelvin(2699));
    assert(!opd2404_night_shift_valid_kelvin(6501));
    assert(!opd2404_night_shift_valid_kelvin(-100));

    PadNightShiftGain off = opd2404_night_shift_compute(0);
    assert(!off.active && off.r_q12 == 4096u && off.g_q12 == 4096u && off.b_q12 == 4096u);
    assert(off.matrix[0] == 4096u && off.matrix[4] == 4096u && off.matrix[8] == 4096u);
    assert(off.matrix[1] == 0u && off.matrix[2] == 0u);

    PadNightShiftGain warm = opd2404_night_shift_compute(2700);
    PadNightShiftGain mid = opd2404_night_shift_compute(4500);
    PadNightShiftGain cool = opd2404_night_shift_compute(6500);
    assert(warm.active && mid.active && !cool.active);
    assert(warm.r_q12 == 4096u && mid.r_q12 == 4096u && cool.r_q12 == 4096u);
    assert(warm.g_q12 < mid.g_q12 && mid.g_q12 < cool.g_q12);
    assert(warm.b_q12 < mid.b_q12 && mid.b_q12 < cool.b_q12);
    assert(warm.b_q12 < warm.g_q12);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            for comp, std, lang in ((CC, "-std=c11", "c"), (CXX, "-std=c++17", "c++")):
                exe = Path(tmp) / f"night_shift_{lang}"
                subprocess.run(
                    [comp, std, "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                     "-x", lang, "-", "-o", str(exe)],
                    input=harness, text=True, check=True,
                )
                subprocess.run([str(exe)], check=True)

    def test_night_shift_sysctl_and_dpu_color_integration(self):
        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("int opd2404_night_shift_kelvin = 0;", ks)
        self.assertIn("SYSCTL_PROC(_hw, OID_AUTO, opd2404_night_shift_kelvin, CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_LOCKED,", ks)
        blk = ks[ks.index("pad_night_shift_kelvin SYSCTL_HANDLER_ARGS"):ks.index("SYSCTL_PROC(_hw, OID_AUTO, opd2404_night_shift_kelvin")]
        self.assertIn("proc_suser(current_proc()) != 0", blk)
        self.assertIn("value != 0 && (value < 2700 || value > 6500)", blk)

        vblank = (ROOT / "package/PadDpuVblank.inc").read_text(encoding="utf-8")
        self.assertIn('#include "PadColorPolicy.h"', vblank)
        self.assertIn("opd2404_night_shift_kelvin", vblank)

        color = (ROOT / "package/PadDpuColor.inc").read_text(encoding="utf-8")
        self.assertIn("opd2404_night_shift_compute(nsKelvin)", color)
        self.assertIn("product.m.q[idx]", color)
        self.assertIn("OPD2404_NIGHT_SHIFT_Q12_ONE", color)
        # R4-04: 跟踪上次下发硬件的夜览色温，色温变更时跳过早退并强制刷新 PCC
        self.assertIn("int lastAppliedNightShiftKelvin;", color)
        self.assertIn("const bool nsChanged = (s.lastAppliedNightShiftKelvin != nsKelvin);", color)
        self.assertIn("if (!s.dirty && !nsChanged && swap && !memcmp(&s.swap,&m,sizeof(m))) return kIOReturnSuccess;", color)
        self.assertIn("s.lastAppliedNightShiftKelvin = nsKelvin;", color)

        if CXX:
            ns_block = color[
                color.index("if (nsKelvin != 0) {"):
                color.index("const bool use = !pad_dpu::isUnityAffine(product);")
            ]
            harness = (
                r"""
#include <cassert>
#include <cstdint>
#include "package/PadDpuColor.h"
#include "package/PadColorPolicy.h"

extern "C" { int opd2404_night_shift_kelvin = 0; }

static pad_dpu::AffineMatrix apply_ns(pad_dpu::AffineMatrix product, int nsKelvin) {
    opd2404_night_shift_kelvin = nsKelvin;
"""
                + ns_block
                + r"""
    return product;
}

int main() {
    auto off = apply_ns(pad_dpu::unityAffine, 0);
    assert(pad_dpu::isUnityAffine(off));

    auto warm = apply_ns(pad_dpu::unityAffine, 2700);
    assert(!pad_dpu::isUnityAffine(warm));
    assert(warm.m.q[0] == pad_dpu::one);
    assert(warm.m.q[4] > 0 && warm.m.q[4] < pad_dpu::one);
    assert(warm.m.q[8] > 0 && warm.m.q[8] < warm.m.q[4]);
    assert(warm.m.q[1] == 0 && warm.m.q[2] == 0);
    return 0;
}
"""
            )
            with tempfile.TemporaryDirectory() as tmp:
                exe = Path(tmp) / "dpu_color_nightshift"
                subprocess.run(
                    [CXX, "-std=c++17", "-Wall", "-Wextra", "-Wno-address", "-Werror", "-I", str(ROOT),
                     "-x", "c++", "-", "-o", str(exe)],
                    input=harness, text=True, check=True,
                )
                subprocess.run([str(exe)], check=True)

    def test_gemini_r3_01_fastchg_off_still_enforces_charge_limit(self):
        glink = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        off_branch = glink[glink.index("if (!enabled) {"):glink.index("++s->attachPolls;")]
        self.assertIn("opd2404_sc8547_eval_policy(socPct, tempDeciOff, 1u, vbusMvOff, ibusMaOff)", off_branch)
        # 温度异常或达到充电上限均须停充，恢复命令只能位于另一分支。
        stop, resume = off_branch.split("else if (s->weSuspendedCharger)", 1)
        stop = stop.split("if (!tempOkOff || !limitAllowOff)", 1)[1]
        self.assertIn("enqueueSetCmd(s, kBatterySet, kBattPropChgEnable, 0u);", stop)
        self.assertIn("enqueueSetCmd(s, kBatterySet, kBattPropChgEnable, 1u);", resume)


if __name__ == "__main__":
    unittest.main()
