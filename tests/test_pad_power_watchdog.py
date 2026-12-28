# SPDX-License-Identifier: BSD-2-Clause-Patent
"""The watchdog of the power chip (package/PadUfsBootTrace.inc): an answer that comes while the thread is off its core counts, and a
set-up that could not be verified is still refreshed. The functions are taken from the source and run against a made-up bus."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

CXX = os.environ.get("CXX", "c++")
ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "package/PadUfsBootTrace.inc").read_text(encoding="utf-8")
SLEEP = (ROOT / "package/PadSleep.cpp").read_text(encoding="utf-8")


def function(name):
    start = SOURCE.index(re.search(r"^static \w+ " + name + r"\(", SOURCE, re.M)[0])
    return SOURCE[start:SOURCE.index("\n}\n", start) + 3]


MOCK = r"""
#include <cassert>
#include <cstdint>
static uint64_t now = 1, jump;                  // jump: the thread loses this time after its first look at the bus
static volatile uint32_t bus[8];
static uint32_t answer; static int writes; static bool silent;
namespace PadGunyahWatchdog {
static uint64_t frequency() { return 19200000; }
static uint64_t counter() { static int calls; now += 10; if (jump && ++calls % 2 == 0) { now += jump; if (!silent) bus[2] = answer; } return now; }
}
static volatile uint32_t gPmicWdtLate, gPmicWdtPets, gPmicWdtErrors; static volatile int32_t gPmicWdtStage;
static constexpr uint8_t kPmicRegWdPet = 0x50, kPmicRegWdS2Ctl2 = 0x57, kPmicWdResetHard = 7;
static unsigned programs, failures;
static uint8_t control;
static bool padPmicWdtProgramSplitRaw(uint8_t s1, uint8_t s2, uint8_t kind, bool enable) {
    assert(s1 == 20 && s2 == 20 && kind == kPmicWdResetHard);
    if (++programs > failures) control = enable ? 0x80 : 0;
    return true;  // bus acknowledged the write, but the bit may not have changed
}
static bool padPmicSpmiRead8Raw(uint8_t reg, uint8_t *out) {
    assert(reg == kPmicRegWdS2Ctl2); *out = control; return true;
}
static bool padPmicSpmiAcquire(bool) { return true; }
static void padPmicSpmiRelease() {}
static bool padPmicSpmiWrite8Raw(uint8_t reg, uint8_t value) { assert(reg == 0x50 && value == 1); ++writes; return true; }
"""
MAIN = r"""
int main()
{
    answer = 1; jump = 19200000 / 100; bus[2] = 0;                      // 10 ms off the core, the answer is there
    assert(padPmicSpmiWait(bus) && gPmicWdtLate == 1);
    answer = 3; bus[2] = 0; assert(!padPmicSpmiWait(bus));               // an answer that says "failed"
    silent = true; bus[2] = 0; assert(!padPmicSpmiWait(bus));            // no answer at all
    gPmicWdtStage = 1; assert(padPmicWdtPet() && writes == 1);
    gPmicWdtStage = -9; assert(padPmicWdtPet() && writes == 2);          // it may be running: refresh it
    gPmicWdtStage = -4; assert(!padPmicWdtPet() && writes == 2);         // no channel of ours
    gPmicWdtStage = -9; assert(padPmicWdtPet() && writes == 3);
    failures = 2; control = 0x80; padPmicWdtSleepEnable(false); assert(programs == 3 && !control);
    padPmicWdtSleepEnable(true); assert(programs == 4 && control == 0x80);
    failures = 99; padPmicWdtSleepEnable(false); assert(programs == 7 && gPmicWdtErrors == 1);
}
"""


SLEEP_MOCK = r"""
static uintptr_t gTlmm = 1;
static uint32_t pins[kGpioCount][4];
static uint32_t &hall = pins[kHallGpio][kRegIo / 4];
static bool charger, latched, mayPark;
static unsigned swallows, parks, unparks, votes, clears;
static int commands;
static constexpr uint32_t kIpccIntid = 32U + 229U;
static int opd2404_sleep_ready = 0;
static bool gPrepared = false, gParked = false, gRtcArmed = false, gClientsReady = false, gRtcAvailable = false;
static uint32_t gAlarmTicks = 0, gAborted = 0, gDiskFailures = 0;
static void drainDoorbells() {}
static volatile uint32_t *tlmmReg(uint32_t pin, uint32_t offset) { return &pins[pin][offset / 4]; }
static uint32_t readHallRaw() { return *tlmmReg(kHallGpio, kRegIo) & 1u; }
static bool readChargerOnline() { return charger; }
static bool opd2404_power_button_irq_clear() { bool press = latched; latched = false; return press; }
static int opd2404_power_button_pressed_raw() { return 0; }
static void opd2404_power_button_swallow() { ++swallows; }
static bool opd2404_usb_device_enumerated() { return false; }
static bool opd2404_sleep_usbin_online_raw(int *out) { if (out) *out = charger ? 1 : 0; return true; }
static bool opd2404_gop_asleep() { return true; }
static bool opd2404_gpu_sleep_ready() { return true; }
static bool opd2404_ufs_sleep_park() { ++parks; return mayPark; }
static bool opd2404_ufs_sleep_unpark() { ++unparks; return true; }
static bool opd2404_ufs_sleep_ready() { return true; }
static bool opd2404_sleep_rtc_arm() { return true; }
static bool opd2404_sleep_rtc_fired() { return false; }
static void opd2404_sleep_rtc_disarm() {}
static void opd2404_bcast_sleep_disarm() {}
static void opd2404_wdt_sleep_prepare() {}
static void opd2404_wdt_sleep_tick() {}
static void opd2404_wdt_restore_guard() {}
static void opd2404_wdt_sleep_resume() {}
static bool opd2404_ufs_park() { ++parks; return mayPark; }
static bool opd2404_ufs_unpark() { ++unparks; return true; }
static int opd2404_rpmh_program_sleep_wake(bool enable) { if (enable) ++votes; else ++clears; return commands; }
"""
SLEEP_MAIN = r"""
int main() {
    gButtonIrqRc = 0;
    hall = 1;
    sleepPrepare();
    assert((*tlmmReg(66, kRegIntrCfg) & (7U << 8)) == (3U << 8));
    assert(!opd2404_deep_sleep_ready() && !parks && !votes);
    hall = 0; *tlmmReg(66, kRegIntrStatus) = 1;
    assert(!sleepShouldWake(240) && !*tlmmReg(66, kRegIntrStatus));
    hall = 1;
    assert(sleepShouldWake(240) && gWakeSource == kWakeHall);
    sleepRestore();
    sleepPrepare();
    assert(!sleepShouldWake(513));
    charger = true;
    assert(sleepShouldWake(513) && gWakeSource == kWakeCharger);
    sleepRestore();
    swallows = 0;
    sleepPrepare();
    latched = true;  // released before the line was serviced
    assert(sleepShouldWake(513) && gWakeSource == kWakePower && !latched);
    sleepRestore();
    assert(swallows == 1);
    sleepPrepare();
    gDeepSleepMode = 1; gWifiSuspendStatus = -1;
    assert(!opd2404_deep_sleep_ready() && !parks);
    gWifiSuspendStatus = 0;
    assert(!opd2404_deep_sleep_ready() && parks == 1 && !votes);
    mayPark = true;
    assert(!opd2404_deep_sleep_ready() && votes == 1 && clears == 1 && unparks == 1);
    commands = 2;
    assert(opd2404_deep_sleep_ready() && gUfsParked && votes == 2);
    latched = true;
    sleepRestore();  // cold PSCI return skips sleepShouldWake
    assert(!gUfsParked && clears == 2 && unparks == 2);
    assert(gWakeSource == kWakePower && swallows == 2 && !latched);
}
"""


class PowerWatchdog(unittest.TestCase):
    @unittest.skipUnless(shutil.which(CXX), "C++ compiler required")
    def test_late_answer_and_unverified_setup(self):
        body = "".join(function(n) for n in ("padPmicSpmiWait", "padPmicWdtUsable", "padPmicWdtPet", "padPmicWdtSleepEnable"))
        self.compile_and_run(MOCK + body + MAIN)

    def compile_and_run(self, code):
        code = re.sub(r"__asm__ volatile\([^;]*\);", ";", code)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "test.cpp"
            source.write_text(code, encoding="utf-8", newline="\n")
            binary = Path(folder) / ("test.exe" if os.name == "nt" else "test")
            subprocess.run([CXX, "-std=c++17", "-Wall", "-Wno-address", "-o", binary, source], check=True)
            subprocess.run([binary], check=True, timeout=10)

    def test_sleep_defaults(self):
        armcpu = (ROOT / "patches/armcpu/opd2404-spi-ipi-routes.patch").read_text(encoding="utf-8")
        self.assertIn("+    unsigned deepSleep = 1;", armcpu)
        self.assertIn("gDeepSleepEnabled = (deepSleep != 0)", armcpu)
        self.assertIn(
            "gDeepSleepEnabled && !abortSleep && &opd2404_sleep_can_collapse && opd2404_sleep_can_collapse ()",
            armcpu,
        )
        prepare_body = SLEEP[SLEEP.index("void sleepPrepare()"):SLEEP.index("int sleepShouldWake(")]
        self.assertLess(
            prepare_body.index("opd2404_ufs_sleep_park()"),
            prepare_body.index("opd2404_rpmh_program_sleep_wake(true)"),
        )
        self.assertIn("armcpu_spi_mask(kSpmiPeriphIntid, false)", SLEEP)
        self.assertIn("opd2404_wifi_system_will_sleep()", SLEEP)
        self.assertIn("gClamshellActive", SLEEP)

    @unittest.skipUnless(shutil.which(CXX), "C++ compiler required")
    def test_wake_sources_and_storage_gate(self):
        def section(first, last):
            start = SLEEP.index(first)
            return SLEEP[start:SLEEP.index(last, start)]

        board = section("constexpr uint32_t kGpioCount", "constexpr IOOptionBits kWakeEventSource")
        board += section("enum PadWakeSource", "OSSharedPtr<IOMemoryMap> gTlmmMap")
        board += section("uint32_t gSavedIntrCfg", "volatile uint32_t gStartOnce")
        board += section("volatile uint32_t gHallRawAtSleep", "uint32_t gPdcVer")
        board += section("inline bool pinUsable", "inline volatile uint32_t *tlmmReg")
        functions = section("void sleepPrepare()", "void sleepTick()")
        start = SLEEP.index('extern "C" bool opd2404_deep_sleep_ready(void)')
        functions += SLEEP[start:SLEEP.index("\n}", start) + 2]
        self.compile_and_run("#include <cassert>\n#include <cstdint>\n" + board + SLEEP_MOCK + functions + SLEEP_MAIN)

    def test_failed_setup_is_repeated_and_refreshed(self):
        setup = function("padPmicWdtInit")
        self.assertIn("gPmicWdtTries < 3u", setup)
        for phase in ("prepare", "resume", "tick"):
            start = SOURCE.index('extern "C" void opd2404_wdt_sleep_' + phase + '(void)')
            self.assertIn("padPmicWdtUsable()", SOURCE[start:SOURCE.index("\n}", start)])
        # Only the test modes, which reprogram the timer, may insist on a verified set-up.
        rest = SOURCE[SOURCE.index("static bool padPmicWdtPet()"):]
        self.assertEqual(len(re.findall(r"gPmicWdtStage, __ATOMIC_ACQUIRE\) [!=]= 1", rest)), 2)


if __name__ == "__main__":
    unittest.main()
