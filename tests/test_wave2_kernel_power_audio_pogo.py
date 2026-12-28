# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 2A kernel/powerd/audio/pogo/bluetooth upgrade regression tests."""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(n) for n in ("clang", "gcc", "cc") if shutil.which(n)), None)
CXX = next((shutil.which(n) for n in ("clang++", "g++", "c++") if shutil.which(n)), None)

POWER_POLICY_HARNESS = r"""
#include <assert.h>
#include "userland/powerd/PowerPolicy.h"

int main(void) {
    /* LPM CPU sweetspot ceiling clamping */
    assert(opd2404_lpm_cpu_cap_mhz(false, 1800) == 0);
    assert(opd2404_lpm_cpu_cap_mhz(true, 0) == OPD2404_LPM_CPU_SWEETSPOT_MHZ);
    assert(opd2404_lpm_cpu_cap_mhz(true, 400) == OPD2404_LPM_CPU_MIN_CAP_MHZ);
    assert(opd2404_lpm_cpu_cap_mhz(true, 5000) == OPD2404_LPM_CPU_MAX_CAP_MHZ);
    assert(opd2404_lpm_cpu_cap_mhz(true, 2000) == 2000);

    /* Thermal pressure level mapping and edge-triggered notification guard */
    assert(opd2404_thermal_pressure_from_level(-1) == OPD2404_THERMAL_PRESSURE_UNKNOWN);
    assert(opd2404_thermal_pressure_from_level(0) == PAD_THERMAL_PRESSURE_NOMINAL);
    assert(opd2404_thermal_pressure_from_level(1) == PAD_THERMAL_PRESSURE_MODERATE);
    assert(opd2404_thermal_pressure_from_level(2) == PAD_THERMAL_PRESSURE_HEAVY);
    assert(opd2404_thermal_pressure_from_level(3) == PAD_THERMAL_PRESSURE_TRAPPING);
    assert(opd2404_thermal_pressure_from_level(4) == PAD_THERMAL_PRESSURE_SLEEPING);
    assert(opd2404_thermal_pressure_from_level(9) == PAD_THERMAL_PRESSURE_SLEEPING);

    assert(!opd2404_thermal_pressure_should_post(OPD2404_THERMAL_PRESSURE_UNKNOWN, OPD2404_THERMAL_PRESSURE_UNKNOWN));
    assert(opd2404_thermal_pressure_should_post(OPD2404_THERMAL_PRESSURE_UNKNOWN, PAD_THERMAL_PRESSURE_NOMINAL));
    assert(!opd2404_thermal_pressure_should_post(PAD_THERMAL_PRESSURE_NOMINAL, PAD_THERMAL_PRESSURE_NOMINAL));
    assert(opd2404_thermal_pressure_should_post(PAD_THERMAL_PRESSURE_NOMINAL, PAD_THERMAL_PRESSURE_MODERATE));
    assert(!opd2404_thermal_pressure_should_post(PAD_THERMAL_PRESSURE_MODERATE, OPD2404_THERMAL_PRESSURE_UNKNOWN));
    return 0;
}
"""


class Wave2KernelPowerAudioPogoTests(unittest.TestCase):
    @unittest.skipUnless(CC, "no C compiler in PATH")
    def test_power_policy_c11_and_cpp17_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            c_src = Path(tmp) / "harness.c"
            c_exe = Path(tmp) / "harness_c"
            c_src.write_text(POWER_POLICY_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(c_src), "-o", str(c_exe)],
                check=True,
            )
            subprocess.run([str(c_exe)], check=True)
            if CXX:
                cpp_src = Path(tmp) / "harness.cpp"
                cpp_exe = Path(tmp) / "harness_cpp"
                cpp_src.write_text(POWER_POLICY_HARNESS, encoding="utf-8")
                subprocess.run(
                    [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(cpp_src), "-o", str(cpp_exe)],
                    check=True,
                )
                subprocess.run([str(cpp_exe)], check=True)

    def test_lpm_cpu_cap_and_thermal_pressure_bridge(self):
        powerd = (ROOT / "userland/powerd/pad-powerd.m").read_text(encoding="utf-8")
        self.assertIn("hw.opd2404_cpu_lpm_max_mhz", powerd)
        self.assertIn("hw.opd2404_lpm", powerd)
        self.assertIn("hw.opd2404_thermal_pressure", powerd)
        self.assertIn("notify_register_check", powerd)
        self.assertIn("notify_set_state", powerd)
        self.assertIn("notify_post", powerd)
        self.assertIn("OPD2404_THERMAL_NOTIFY_NAME", powerd)

        cpufreq = (ROOT / "package/PadCpuFreq.cpp").read_text(encoding="utf-8")
        self.assertIn("volatile int opd2404_lpm_mode = 0;", cpufreq)
        self.assertIn("volatile int opd2404_cpu_lpm_max_mhz = 1800;", cpufreq)
        self.assertIn("if (lpmActive && l.count > 1)", cpufreq)
        self.assertIn("if (lpmActive && gL3Levels.count > 1)", cpufreq)
        self.assertIn("if (lpmActive && wantDdr > 4u) wantDdr = 4u;", cpufreq)

        tl = (ROOT / "package/PadThermalLevel.cpp").read_text(encoding="utf-8")
        self.assertIn("extern \"C\" int opd2404_thermal_get_pressure_level(void)", tl)

        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        for fn in ("pad_lpm_mode", "pad_cpu_lpm_max_mhz", "pad_pogo_mac_mods"):
            m = re.search(rf"static int\s+{fn}\b.*?\n\}}", ks, re.S)
            self.assertIsNotNone(m, f"missing {fn} in KernelSupport.c")
            self.assertIn("proc_suser(current_proc())", m.group(0), f"{fn} missing proc_suser check")
        self.assertIn("opd2404_thermal_pressure", ks)

    def test_audio_4way_rotation_and_low_volume_loudness(self):
        audio = (ROOT / "package/PadAudio.cpp").read_text(encoding="utf-8")
        self.assertIn("opd2404_touch_get_rotation", audio)
        self.assertIn("speakerLoudnessGainQ12(", audio)
        self.assertIn("applyLoudnessQ12(", audio)
        self.assertIn("mapSpeakerTdmSlots(", audio)
        for angle in ("case 180:", "case 90:", "case 270:"):
            self.assertIn(angle, audio)
        self.assertIn("diag->volume_milli", audio)

    def test_pogo_mac_modifiers_and_search_key_combo(self):
        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        uart = (ROOT / "package/PadPogoUart.inc").read_text(encoding="utf-8")
        self.assertIn("static volatile int32_t gPogoMacMods = 1;", hid)
        self.assertIn("opd2404_pogo_get_mac_mods", hid)
        self.assertIn("opd2404_pogo_set_mac_mods", hid)
        self.assertIn("remapPogoModifiers(", hid)
        self.assertIn("0x0221", hid)
        self.assertIn("pulseWirelessInputSourceSwitch", hid)
        self.assertIn("0x0221", uart)
        self.assertIn("searchDownTicks", uart)
        self.assertIn("0x2cu", uart)

    def test_bluetooth_mtu512_bluetool_guard_and_sleep_recovery(self):
        shim = (ROOT / "package/PadBluetoothHciShim.inc").read_text(encoding="utf-8")
        bt = (ROOT / "package/PadBluetooth.cpp").read_text(encoding="utf-8")
        self.assertIn("kBtLargeDescMtu = 512u", shim)
        self.assertIn("uint8_t txBuf[PAD_BT_PKT_MAX];", shim)
        self.assertIn("uint8_t rxBuf[kRxBufCap];", shim)
        self.assertIn("opcode == 0x2022u", shim)
        for op in ("case 0xfc2e:", "case 0xfc4c:", "case 0xfc4e:"):
            self.assertIn(op, shim)

        self.assertIn('setProperty("FirmwareLoaded", true)', bt)
        self.assertIn('setProperty("BluetoothNoFirmwareDownload", true)', bt)
        self.assertIn('setProperty("BlueToolSkipFirmwareUpdate", true)', bt)
        self.assertIn('setProperty("BluetoothMaxAttMtu"', bt)
        self.assertIn("opd2404_system_sleep_in_progress", bt)
        self.assertIn("sleepRecoveries", bt)


if __name__ == "__main__":
    unittest.main()
