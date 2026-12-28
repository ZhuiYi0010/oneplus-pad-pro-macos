# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Touch wake-resume regression tests (OPD2404 NT36532).

Covers two field failures on OPD2404:
1. Touch recovers seconds after display wake because resume waits a fixed 500 ms
   after backlight-on and downloads firmware with per-bit `dsb sy` barriers.
2. Rapid power-button presses permanently kill touch within the same boot because
   `failedReloads < 3` caps recovery attempts while `resumePending` keeps looping
   on `IOSleep(50); continue` and never reads touch packets again.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOUCH = ROOT / "package/PadTouchGpio.inc"
CXX = shutil.which("clang++") or shutil.which("g++") or shutil.which("c++")


def resume_block(text: str) -> str:
    start = text.index("if (resumePending")
    end = text.index("const int online = __atomic_load_n(&padTouchCharger", start)
    return text[start:end]


def normal_modes_source(text: str) -> str:
    end = text.index("static void padRunTouchWire(")
    name_pos = text.index("padTouchNormalModes(nvt_chip &chip, int &appliedPower)")
    start = text.rindex("static ", 0, name_pos)
    return text[start:end]


class TouchWakeRecoveryTests(unittest.TestCase):
    def test_source_has_no_retry_cap_or_starving_continue(self):
        block = resume_block(TOUCH.read_text(encoding="utf-8"))
        self.assertNotIn("failedReloads < 3", block, "resume retries must never be permanently capped")
        self.assertNotIn("IOSleep(50); continue;", block, "resumePending must not starve packet reads")

    def test_source_removes_fixed_500ms_wake_gate(self):
        text = TOUCH.read_text(encoding="utf-8")
        self.assertNotIn("clock_interval_to_deadline(500, kMillisecondScale, &nextReload)", text,
                         "wake must not wait a fixed 500 ms after gop_asleep clears")

    def test_source_fast_bulk_write_keeps_clock_timing_and_sleep_abort(self):
        text = TOUCH.read_text(encoding="utf-8")
        self.assertIn("wire.loading != nullptr && !rx && bytes > 255", text,
                      "barrier removal must be scoped to bulk SRAM writes only")
        self.assertIn("padTouchHalfPeriod(bulk)", text, "SPI clock half period must be unchanged")
        self.assertIn("padTouchResumeLoading", text, "re-sleep abort must guard only resume downloads")

    @unittest.skipUnless(CXX, "需要 C++17 编译器")
    def test_normal_modes_waits_for_a3_and_sends_independently(self):
        text = TOUCH.read_text(encoding="utf-8")
        func = normal_modes_source(text)
        harness = r"""
#include <cstdint>
#include <cstring>
#include <vector>
#include <cassert>

struct nvt_chip { int unused; };
static uint32_t padTouchModeAcks = 0, padTouchControllerState = 0;
static int padTouchCharger = 1;
static int cmdCalls = 0, readCalls = 0, sawA3ReadCount = 0;
static int cmdCallsBeforeA3 = 0, firstFailIndex = -1;
static std::vector<int> cmdFirstBytes;
static int statusMode = 0; // 0: stuck in bootloader 0xA0; 1: reaches 0xA3 immediately

static void IOSleep(int) {}
static int nvt_read(nvt_chip *, uint32_t addr, uint8_t *out, size_t) {
    if (addr == 0x125860) {
        ++readCalls;
        *out = (statusMode == 1) ? 0xa3 : 0xa0;
        if (*out >= 0xa3 && *out <= 0xaf) sawA3ReadCount = readCalls;
    }
    return 0;
}
static bool padTouchCommand(nvt_chip &, const uint8_t *bytes, unsigned) {
    int idx = cmdCalls++;
    cmdFirstBytes.push_back(bytes[0]);
    if (sawA3ReadCount == 0) cmdCallsBeforeA3++;
    if (idx == firstFailIndex) return false;
    return true;
}
__attribute__((unused)) static void __dummy_unused() {}

""" + func + r"""

int main() {
    nvt_chip chip{};
    // 1) Controller stuck in bootloader (0xA0): must NOT send normalModes commands at all.
    padTouchCharger = 1; statusMode = 0; cmdCalls = 0; readCalls = 0; sawA3ReadCount = 0; cmdCallsBeforeA3 = 0;
    firstFailIndex = -1; cmdFirstBytes.clear(); int appliedPower = -1;
    padTouchNormalModes(chip, appliedPower);
    assert(cmdCalls == 0 && "commands sent before controller reached 0xA3");

    // 2) Chip at 0xA3 but first command NACKs: remaining stock commands must still be sent.
    padTouchCharger = 1; statusMode = 1; cmdCalls = 0; readCalls = 0; sawA3ReadCount = 0; cmdCallsBeforeA3 = 0;
    firstFailIndex = 0; cmdFirstBytes.clear();
    padTouchNormalModes(chip, appliedPower);
    assert(cmdCalls == 7 && "a single NACK skipped subsequent normalModes commands");
    assert(cmdCallsBeforeA3 == 0 && "commands sent before observing 0xA3");
    // 0x7e (index 2) and 0x53/0x51 power command (index 1) must have been attempted after the failed 0x7c.
    bool saw7e = false, sawPower = false;
    for (int b : cmdFirstBytes) { if (b == 0x7e) saw7e = true; if (b == 0x53 || b == 0x51) sawPower = true; }
    assert(saw7e && sawPower);

    // 3) Unknown charger state (online < 0): optional power command skipped, remaining 6 still sent after failed first.
    padTouchCharger = -1; cmdCalls = 0; readCalls = 0; sawA3ReadCount = 0; cmdCallsBeforeA3 = 0;
    firstFailIndex = 0; cmdFirstBytes.clear();
    padTouchNormalModes(chip, appliedPower);
    assert(cmdCalls == 6);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test.cpp"
            exe = Path(tmp) / "test"
            src.write_text(harness, encoding="utf-8")
            subprocess.run([CXX, "-std=c++17", "-Wall", "-Wextra", str(src), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
