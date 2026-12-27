# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.60 桌面真机六项修复与 macOS 热推/日志通道回归测试。"""

import hashlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zipimport
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from scripts import build_pad_boot_switch as switch
from scripts import build_pad_companion as companion
from scripts import pad_install


def _make_minimal_arm64_macho() -> bytes:
    """构造最小合法 64 位 ARM64 Mach-O（含 __TEXT + __LINKEDIT + 占位 LC_CODE_SIGNATURE）。"""
    page = 0x4000
    text_seg = struct.pack(
        "<II16sQQQQIIII",
        0x19,  # LC_SEGMENT_64
        72,
        b"__TEXT".ljust(16, b"\0"),
        0x100000000,
        page,
        0,
        page,
        5,
        5,
        0,
        0,
    )
    linkedit_seg = struct.pack(
        "<II16sQQQQIIII",
        0x19,
        72,
        b"__LINKEDIT".ljust(16, b"\0"),
        0x100004000,
        page,
        page,
        16,
        1,
        1,
        0,
        0,
    )
    sig_cmd = struct.pack("<IIII", 0x1D, 16, page, 16)
    cmds = text_seg + linkedit_seg + sig_cmd
    hdr = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0x80000002, 2, 3, len(cmds), 0, 0)
    return (hdr + cmds).ljust(page, b"\0") + b"\0" * 16


class DesktopV0660FixesTests(unittest.TestCase):
    def test_caps_lock_keyboard_properties_and_uart_contract(self):
        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        kb = hid[hid.index("class PadPogoKeyboard :"):hid.index("OSDefineMetaClassAndStructors(PadPogoKeyboard,")]
        self.assertNotIn("AppleVendorSupported", kb)
        self.assertIn('isWireless() ? "Bluetooth" : "Serial"', kb)
        self.assertIn('setProperty("CapsLockDelayOverride", 0ULL, 64);', kb)
        self.assertIn('setProperty("HIDDefaultBehavior", true);', kb)
        self.assertIn('0x09,0x02, 0x91,0x02', kb)  # LED Caps Lock, bit 1
        self.assertIn('setProperty("CaihongCapsLockIndicator", (data[2] & 1) != 0)', kb)
        uart = (ROOT / "package/PadPogoUart.inc").read_text(encoding="utf-8")
        self.assertIn("keys[slot] == 0x39", uart)
        self.assertIn("minCapsTicks = (timerHz * 95u) / 1000u", uart)
        self.assertIn("capsHoldDeadline = capsPressTicks + minCapsTicks", uart)
        self.assertIn("opd2404_pogo_peek_led(keyboard", uart)
        self.assertIn("uint8_t(targetCaps & 1u)", uart)

    @unittest.skipUnless(shutil.which("c++"), "需要 C++17 编译器")
    def test_caps_lock_dual_mode_reports(self):
        hid = (ROOT / "package/PadPogoHid.inc").read_text(encoding="utf-8")
        kb = hid[hid.index("class PadPogoKeyboard :"):]
        # 模拟 HID 设备边界和定时器，直接运行两路按键处理及灯状态读写。
        handlers = [
            kb[kb.index("    int indicatorState"):kb.index("    bool attachTrackpad(")],
            kb[kb.index("    IOReturn getReport("):kb.index("    bool start(")],
            "};",
            hid[hid.index("static volatile int32_t gPogoMacMods"):hid.index('extern "C" bool opd2404_pogo_consumer(')],
            hid[hid.index("static bool wirelessBackAsEsc"):hid.index("static void pulseWirelessInputSourceSwitch(")],
        ]
        harness = r"""
#include <cassert>
#include <cstdint>
#include <cstring>
using IOReturn = int;
using IOHIDReportType = int;
using IOOptionBits = unsigned;
using IOByteCount = size_t;
enum { kIOReturnSuccess, kIOReturnError, kIOReturnUnsupported, kIOReturnBadArgument,
       kIOReturnNotReady, kIOReturnOffline, kIOReturnNoSpace, kIOReturnNoMemory, kIOHIDReportTypeOutput };
struct IOMemoryDescriptor {
    uint8_t bytes[2];
    size_t len;
    size_t getLength() { return len; }
    size_t readBytes(int, void *p, size_t n) { memcpy(p, bytes, n); return n; }
    size_t writeBytes(int, const void *p, size_t n) { memcpy(bytes, p, n); return n; }
};
struct OSObject {};
struct IOService : OSObject {
    virtual int getReport(IOMemoryDescriptor *, int, unsigned) = 0;
    virtual int setReport(IOMemoryDescriptor *, int, unsigned) = 0;
};
#define OSDynamicCast(T, p) static_cast<T *>(p)
struct IOWorkLoop {
    template<class F> int runAction(F f, OSObject *o, void *p, void *q) {
        return f(o, p, q, nullptr, nullptr);
    }
} workLoop;
struct IOTimerEventSource {
    int delay = 0;
    int setTimeoutMS(int ms) { delay = ms; return kIOReturnSuccess; }
    void cancelTimeout() { delay = 0; }
} timer;
static void IOLockLock(void *p) { assert(p); }
static void IOLockUnlock(void *p) { assert(p); }
void opd2404_pogo_wake_worker() __attribute__((weak));
static uint8_t last[9];
static int sends;
static bool pogoSubmit(IOService *, const uint8_t *p, size_t n) {
    assert(n == sizeof(last) && p[0] == 1 && p[1] == 0 && p[2] == 0);
    memcpy(last, p, n);
    ++sends;
    return true;
}
struct PadPogoKeyboard : IOService {
    IOWorkLoop *loop = &workLoop;
    void *serialLock = this, *engine = this;
    bool wireless = false, led = false;
    bool isWireless() const { return wireless; }
    bool setProperty(const char *key, bool value) {
        assert(wireless && !strcmp(key, "CaihongCapsLockTarget"));
        led = value;
        return true;
    }
""" + "\n".join(handlers) + r"""
int main() {
    PadPogoKeyboard wired, bt;
    bt.wireless = true;
    bt.serialLock = nullptr;
    bt.capsTimer = &timer;
    wirelessLastKeys[2] = 0x39;
    assert(opd2404_pogo_keys(&wired, wirelessLastKeys) && last[3] == 0x39);
    assert(submitWirelessMergedKeys(&bt) && last[3] == 0x39 && timer.delay == 95);
    wirelessLastKeys[2] = 0;
    assert(submitWirelessMergedKeys(&bt) && last[3] == 0x39);
    wirelessLastKeys[2] = 4; // 展宽期间其他按键照常通过，定时释放仅去掉 Caps Lock
    assert(submitWirelessMergedKeys(&bt) && last[3] == 4 && last[4] == 0x39);
    bt.capsTimeout(&bt, &timer);
    assert(last[3] == 4 && last[4] == 0);
    assert(!wirelessSearchHeld && !wirelessSearchCombo && wirelessSearchDownAbs == 0);
    wirelessLastKeys[2] = 0x39;
    assert(submitWirelessMergedKeys(&bt));
    uint8_t clear[9] = {1};
    assert(bt.submitWirelessKeys(clear, true) && timer.delay == 0 && last[3] == 0);
    int before = sends;
    bt.capsTimeout(&bt, &timer);
    assert(sends == before);
    assert(submitWirelessMergedKeys(&bt));
    bt.capsTimeout(&bt, &timer); // 物理长按不提前松开
    assert(sends == before + 1 && last[3] == 0x39);
    wirelessLastKeys[2] = 0;
    assert(submitWirelessMergedKeys(&bt) && last[3] == 0);
    wirelessLastKeys[2] = 0x39;
    assert(submitWirelessMergedKeys(&bt));
    for (int i = 2; i < 8; ++i) wirelessLastKeys[i] = i + 2;
    assert(submitWirelessMergedKeys(&bt));
    assert(!memcmp(last + 1, wirelessLastKeys, 8)); // 满六键时不挤掉真实按键
    before = sends;
    bt.capsTimeout(&bt, &timer);
    assert(sends == before);
    IOMemoryDescriptor on{{1, 2}, 2}, off{{0, 0}, 1}, out{{}, 2};
    const int type = kIOHIDReportTypeOutput;
    assert(wired.setReport(&on, type, 1) == 0 && wired.ledReqSeq == 1 && wired.ledTargetCaps == 1);
    assert(wired.getReport(&out, type, 1) == kIOReturnNotReady);
    wired.indicatorState = 1;
    assert(wired.getReport(&out, type, 1) == 0 && out.bytes[1] == 2);
    assert(bt.getReport(&out, type, 1) == kIOReturnNotReady);
    assert(bt.setReport(&on, type, 1) == 0 && bt.led && !bt.ledReqSeq);
    assert(bt.getReport(&out, type, 1) == 0 && out.bytes[1] == 2);
    assert(bt.setReport(&off, type, 1) == 0 && !bt.led);
    assert(bt.getReport(&out, type, 1) == 0 && out.bytes[1] == 0);
    assert(bt.setReport(&on, type, 3) == kIOReturnUnsupported);
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "pogo_caps_lock"
            subprocess.run(
                ["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                 "-x", "c++", "-", "-o", str(exe)],
                input=harness, text=True, check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_resign_macho_adhoc_v0x20400_execseg_and_der(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            bin_path = td / "sample"
            ent_path = td / "ent.plist"
            bin_path.write_bytes(_make_minimal_arm64_macho())
            ent_path.write_bytes(
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<plist version="1.0"><dict><key>com.apple.security.get-task-allow</key><true/></dict></plist>'
            )
            info_plist = (
                b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<plist version="1.0"><dict><key>CFBundleIdentifier</key><string>org.opd2404.test</string></dict></plist>'
            )
            resigned = switch.resign_macho_adhoc(
                bin_path,
                "org.opd2404.test",
                entitlements_plist=ent_path,
                special_slots={1: hashlib.sha256(info_plist).digest()},
            )
            info = switch.verify_macho_cdhash(resigned, "org.opd2404.test", require_execseg=True)
            self.assertEqual(info["identifier"], "org.opd2404.test")
            self.assertGreaterEqual(info["version"], 0x20400)
            self.assertEqual(info["exec_seg_limit"], 0x4000)
            self.assertTrue(info["exec_seg_flags"] & 0x1)
            # 确认 SuperBlob 内含 DER entitlements (slot 7)
            sig_off = 0x4000
            smagic, _, scount = struct.unpack_from(">3I", resigned, sig_off)
            self.assertEqual(smagic, 0xFADE0CC0)
            slots = {struct.unpack_from(">2I", resigned, sig_off + 12 + i * 8)[0] for i in range(scount)}
            self.assertIn(0, slots)
            self.assertIn(5, slots)
            self.assertIn(7, slots)

    def test_pad_update_zipapp_uses_deflated_and_imports_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "pad-update"
            companion.build_self_contained_pad_update(out)
            with zipfile.ZipFile(out, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("installer/macos_online_update.py", names)
                self.assertIn("installer/boot_guard.py", names)
                for zi in zf.infolist():
                    self.assertEqual(zi.compress_type, zipfile.ZIP_DEFLATED)
            importer = zipimport.zipimporter(str(out))
            self.assertIsNotNone(importer.find_spec("installer"))
            res = subprocess.run([sys.executable, str(out), "--help"], capture_output=True, text=True, check=True)
            self.assertIn("pad-update", res.stdout + res.stderr)

    def test_push_macos_dry_run_and_logs_macos_parser(self):
        p = pad_install.parser()
        args = p.parse_args(["push-macos", "--host", "192.168.1.99", "--payload-dir", str(ROOT), "--dry-run"])
        plan = pad_install.execute_push_macos(args)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["version"], "local-payload")

        log_args = p.parse_args(["logs-macos", "--host", "192.168.1.99", "--minutes", "5", "--lines", "80"])
        self.assertEqual(log_args.command, "logs-macos")
        self.assertEqual(log_args.host, "192.168.1.99")
        self.assertEqual(log_args.minutes, 5)
        self.assertEqual(log_args.lines, 80)


if __name__ == "__main__":
    unittest.main()
