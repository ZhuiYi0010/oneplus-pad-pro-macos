# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 6A 手写笔双屏内屏绑定/状态导出与音频引用计数/环形缓冲边界加固测试。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")


class Wave6KernelPenAudioHardeningTests(unittest.TestCase):
    def test_pen_status_sysctl_and_dual_screen_internal_binding(self):
        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        self.assertIn("extern unsigned opd2404_pen_status_report(", ks)
        self.assertIn(
            "SYSCTL_PROC(_hw, OID_AUTO, opd2404_pen_status, CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_LOCKED,",
            ks,
        )

        pen = (ROOT / "package/PadPanelPen.inc").read_text(encoding="utf-8")
        self.assertIn('setProperty("Built-In", true);', pen)
        self.assertIn('setProperty("HIDDefaultBehavior", true);', pen)
        self.assertIn('setProperty("DisplayIntegrated", true)', pen)
        self.assertIn('setProperty("displayUUID", uuid);', pen)
        self.assertIn("opd2404_dp_is_ready", pen)
        self.assertIn("gPenBoundInternalOnly", pen)
        self.assertIn("gPenDualScreenClamps", pen)
        self.assertIn("opd2404_pen_status_report", pen)
        self.assertIn("last_contact_ms=%llu", pen)

        charger = (ROOT / "package/PadPencilCharger.cpp").read_text(encoding="utf-8")
        self.assertIn("extern \"C\" bool opd2404_pencil_dock_state(bool *attachedOut, int *socOut)", charger)

        digitizer = (ROOT / "package/PadTouchDigitizer.inc").read_text(encoding="utf-8")
        self.assertIn("extern \"C\" bool opd2404_get_builtin_display_uuid(char out[37])", digitizer)

    def test_codex_r1_17_audio_stream_refcount_and_session_isolation(self):
        svc = (ROOT / "package/PadAudioService.cpp").read_text(encoding="utf-8")
        self.assertIn("uint32_t activeStreams = 0;", svc)
        self.assertIn("const uint32_t owned = __atomic_exchange_n(&activeStreams, 0u, __ATOMIC_ACQ_REL);", svc)
        self.assertIn("if (owned & ShengAudioOutputRunning) opd2404_audio_request(ShengAudioStopOutput);", svc)

        audio = (ROOT / "package/PadAudio.cpp").read_text(encoding="utf-8")
        self.assertIn("static volatile uint32_t gAudioStreamRefs[4];", audio)
        self.assertIn("static void audioRefStart(", audio)
        self.assertIn("static void audioRefStop(", audio)
        self.assertIn("if (cur == 1u)", audio)

    def test_codex_r1_31_audio_input_ring_lower_and_upper_bounds(self):
        hal = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        self.assertIn("const uint64_t written = __atomic_load_n(&gControl->in_written, __ATOMIC_ACQUIRE);", hal)
        self.assertIn(
            "const uint64_t oldest = (written > SHENG_AUDIO_RING_FRAMES) ? (written - SHENG_AUDIO_RING_FRAMES) : 0ULL;",
            hal,
        )
        self.assertIn("if (t < oldest || t + frames > written) diag->in_misses += 1;", hal)
        self.assertIn("if (t >= oldest && t < written)", hal)
        self.assertIn("(t >= oldest && t < written) ? gIn[t % SHENG_AUDIO_RING_FRAMES]", hal)

    def test_codex_r2_kernel_and_driver_closure(self):
        # Codex-R2-13 & R2-14: 空闲 120Hz 下限钳制 & 入笔升频/抬笔恢复闭环
        scanout = (ROOT / "package/PadDpuScanout.inc").read_text(encoding="utf-8")
        self.assertIn("if (target && target < minHz)", scanout)
        panel = (ROOT / "package/PadDpuPanel.inc").read_text(encoding="utf-8")
        self.assertIn("padPenSavedHz", panel)
        self.assertIn("if (padActivePanelHz != 120u)", panel)

        # Codex-R2-15: 物理供电接入与 Clamshell 动态重评估
        sleep_cpp = (ROOT / "package/PadSleep.cpp").read_text(encoding="utf-8")
        self.assertIn("opd2404_external_power_connected", sleep_cpp)
        self.assertIn("opd2404_clamshell_reevaluate", sleep_cpp)
        glink = (ROOT / "package/PadPmicGlink.cpp").read_text(encoding="utf-8")
        self.assertIn("extern \"C\" bool opd2404_external_power_connected(void)", glink)
        self.assertIn("opd2404_clamshell_reevaluate();", glink)

        # Codex-R2-16: 蓝牙自愈不落入 UINT64_MAX 无限等待且不覆盖关闭请求
        bt = (ROOT / "package/PadBluetooth.cpp").read_text(encoding="utf-8")
        self.assertIn("if (__atomic_compare_exchange_n(&request, &expectedZero, 1u,", bt)
        self.assertIn("deadline = 0;", bt)

        # Codex-R2-17: LPM 跨端提交追踪与显式 0 语义保留
        if CC:
            harness = r"""
#include <assert.h>
#include "userland/powerd/PowerPolicy.h"
int main(void) {
    assert(opd2404_lpm_cpu_cap_mhz_ex(true, true, 0) == 0);
    assert(opd2404_lpm_cpu_cap_mhz_ex(true, false, 0) == OPD2404_LPM_CPU_SWEETSPOT_MHZ);
    assert(opd2404_lpm_cpu_cap_mhz_ex(true, true, 1600) == 1600);
    assert(opd2404_lpm_cpu_cap_mhz_ex(false, true, 1600) == 0);
    return 0;
}
"""
            with tempfile.TemporaryDirectory() as tmp:
                exe = Path(tmp) / "lpm_ex"
                subprocess.run(
                    [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                     "-x", "c", "-", "-o", str(exe)],
                    input=harness, text=True, check=True,
                )
                subprocess.run([str(exe)], check=True)
        powerd = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        self.assertIn("opd2404_lpm_cpu_cap_mhz_ex(enabled, haveCpuCap, curCpuCap)", powerd)
        self.assertIn("gLpmRetryPending = !allOk;", powerd)

        # Codex-R2-18 / R2-19 / R2-20 / R2-30 / R2-31 / R2-40
        cam = (ROOT / "package/PadCamera.cpp").read_text(encoding="utf-8")
        self.assertIn("const uint32_t staleCam = gCam.streamCamIdx;", cam)
        uvc = (ROOT / "package/PadVirtualUvc.cpp").read_text(encoding="utf-8")
        self.assertIn("bool grabOk = (openCam < kOpdCamCount);", uvc)
        torch_c = (ROOT / "userland/torch/pad-torch.c").read_text(encoding="utf-8")
        self.assertIn("flock(fd, LOCK_EX)", torch_c)
        self.assertIn("if (lk < 0 || !has_owner_track)", torch_c)
        hal = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        self.assertIn("setClock(PadAudioClkSpeaker, 0);", hal)
        self.assertIn("__atomic_store(&gLastValidClk[idx], &initial, __ATOMIC_RELEASE);", hal)
        self.assertIn("__atomic_compare_exchange(&gLastValidClk[idx]", hal)
        uart = (ROOT / "package/PadPogoUart.inc").read_text(encoding="utf-8")
        self.assertIn("capsHoldDeadline", uart)
        self.assertIn("opd2404_pogo_peek_led", uart)
        self.assertIn("backAsEsc = false;\n                searchHeld = false;", uart)
        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        self.assertIn("else (void)submitWirelessMergedKeys(wirelessCover);", hid)
        sc = (ROOT / "package/PadSc8547.cpp").read_text(encoding="utf-8")
        self.assertIn("IOLock *l = __atomic_load_n(&gSc.lock, __ATOMIC_ACQUIRE);", sc)


if __name__ == "__main__":
    unittest.main()
