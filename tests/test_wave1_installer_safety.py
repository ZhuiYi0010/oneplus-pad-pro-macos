# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 1B 刷机事务、防变砖、Stage0/UEFI 引导、USB ARQ 与主机脚本加固回归测试。"""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
import urllib.request
import zlib

from installer import (
    apple_inputs,
    boot_guard,
    boot_slot,
    executor,
    host,
    layout,
    prebuilt,
    tablet_server,
    tablet_setup,
    usb_transport,
    wizard_controller,
)
from scripts import build_pad_release, pad_install
from tests.test_installer_transactions import MemoryDevice
from tools import build_installer_img

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")


class RebootBlockAndEmergencyHoldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)

    def test_check_restart_blocks_reboot_block_and_suffixed_undo_dirs(self):
        with patch.object(boot_slot, "HOLD_PATH", self.run_dir / "installer-hold"):
            # Clean state passes
            boot_slot.check_restart(self.run_dir)

            # Global reboot-blocked lock blocks restart
            boot_slot.set_reboot_block("relock failed", root=self.run_dir)
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                boot_slot.check_restart(self.run_dir)
            boot_slot.clear_reboot_block(root=self.run_dir)
            boot_slot.check_restart(self.run_dir)

            # Suffixed upgrade-undo-* without exported marker blocks restart (R1-14)
            suffixed = self.run_dir / "upgrade-undo-deadbeef"
            suffixed.mkdir()
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                boot_slot.check_restart(self.run_dir)
            (suffixed / "exported").touch()
            boot_slot.check_restart(self.run_dir)

    def test_lock_read_only_failure_sets_global_reboot_block(self):
        rt = tablet_setup.TabletRuntime()
        rt.writable = True
        with patch.object(tablet_setup, "RUN", self.run_dir), \
                patch.object(tablet_setup.os, "sync", create=True), \
                patch.object(boot_slot, "HOLD_PATH", self.run_dir / "installer-hold"), \
                patch.object(tablet_setup, "_run", side_effect=RuntimeError("setro failed")):
            with self.assertRaises(RuntimeError):
                rt._lock_read_only()
            self.assertTrue((self.run_dir / boot_slot.REBOOT_BLOCK).is_file())
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                rt.check_reboot()

    def test_wizard_controller_blocks_touch_reboot_under_reboot_block(self):
        out = io.StringIO()
        reboot_mock = MagicMock()
        ctrl = wizard_controller.WizardController(
            out,
            device_info=lambda: {"model": "OPD2404", "ram_gib": 16, "total_sectors": 1000,
                                 "battery_percent": 90, "charging": True, "unlocked": True,
                                 "layout": "stock", "current_slot": "a"},
            reboot=reboot_mock,
            host_marker=self.run_dir / "no-host",
            beat=lambda: None,
        )
        ctrl.screen = "error"
        boot_slot.set_reboot_block("emergency", root=self.run_dir)
        with patch.object(tablet_setup, "RUN", self.run_dir), \
                patch.object(boot_slot, "HOLD_PATH", self.run_dir / "installer-hold"):
            ctrl.handle({"event": "reboot", "target": "fastboot"})
            reboot_mock.assert_not_called()

    def test_init_script_guards_all_reboot_block_sources(self):
        init_text = (ROOT / "boot/installer/init").read_text(encoding="utf-8")
        self.assertNotIn("\r", init_text)
        self.assertIn("reboot_blocked()", init_text)
        self.assertIn("/run/caihong/reboot-blocked", init_text)
        self.assertIn("/run/caihong/upgrade-undo-*", init_text)
        self.assertIn("while reboot_blocked; do sleep 60; done", init_text)
        self.assertIn("reboot_blocked && continue", init_text)


class RestoreOrderingAndHeaderZeroTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_host_restore_erases_before_committing_stock_gpt(self):
        self.assertTrue(callable(getattr(host.HostTransport, "discard_installed_volume", None)))

        class DiscardableDevice(MemoryDevice):
            def discard_installed_volume(self, table, name):
                self.events.append("discard " + name)

        t = DiscardableDevice()
        work = self.base / "work"
        stock_table = layout.parse_gpt(*t.read_gpt(), t.info["total_sectors"])
        plan = layout.plan_layout(stock_table)
        backup = work / "backup"
        backup.mkdir(parents=True)
        executor._backup(t, backup, t.query(), stock_table, None)
        t.raw = (plan.gpt.primary, plan.gpt.backup)
        t.parts["unixnu-boot"] = bytes(layout.GIB)
        t.parts["macos_nvram"] = boot_guard.initial_image(8 << 20)
        t.events.clear()

        opts = dict(work=self.base / "restore-work", backup=backup, execute=True, erase_userdata=True)
        executor.cmd_restore_android(t, opts)
        self.assertIn("discard userdata", t.events)
        self.assertIn("discard unixnu-root", t.events)
        self.assertIn("discard unixnu-data", t.events)
        self.assertIn("erase metadata", t.events)
        self.assertIn("GPT", t.events)
        self.assertLess(t.events.index("discard userdata"), t.events.index("GPT"))
        self.assertLess(t.events.index("erase metadata"), t.events.index("GPT"))

    def test_host_erase_userdata_zeros_head_after_discard(self):
        h = host.HostTransport.__new__(host.HostTransport)
        h.require_recovery = lambda: None
        h._check_target = lambda name: "/dev/block/sda42"
        cmds = []
        h._text = lambda cmd, **kw: cmds.append(cmd) or ""
        h.erase("userdata")
        self.assertEqual(len(cmds), 1)
        self.assertIn('blkdiscard "$dev"', cmds[0])
        self.assertIn('dd if=/dev/zero of="$dev" bs=4096 count=256 conv=notrunc,fsync', cmds[0])


class StreamingCapsAndHttpsDowngradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_apple_inputs_copy_truncates_and_rejects_oversized_stream(self):
        src = io.BytesIO(b"A" * 200)
        out = io.BytesIO()
        with self.assertRaisesRegex(ValueError, "超出声明长度"):
            apple_inputs._copy(src, out, None, 64)
        # Never wrote past the declared 64-byte cap!
        self.assertEqual(len(out.getvalue()), 64)

    def test_https_to_http_redirect_downgrade_rejected(self):
        handler = apple_inputs._NoHttpsDowngradeRedirect()
        req = urllib.request.Request("https://updates.cdn-apple.com/test.ipsw")
        with self.assertRaisesRegex(ValueError, "降级"):
            handler.redirect_request(req, None, 302, "Found", {}, "http://updates.cdn-apple.com/test.ipsw")
        with self.assertRaisesRegex(ValueError, "不支持的协议"):
            handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

        gh_handler = prebuilt._StripCrossOriginAuthRedirect()
        gh_req = urllib.request.Request("https://api.github.com/repos/a/b/releases/assets/1")
        with self.assertRaisesRegex(ValueError, "降级"):
            gh_handler.redirect_request(gh_req, None, 302, "Found", {}, "http://objects.githubusercontent.com/x")

    def test_prebuilt_zstd_raw_decode_enforces_max_bytes(self):
        # Craft a valid zstd RLE block claiming 64 KiB output, enforce 1024-byte cap
        rle_block_hdr = (1 | (1 << 1) | (65536 << 3)).to_bytes(3, "little")
        payload = prebuilt._ZSTD_MAGIC + b"\x00\x40" + rle_block_hdr + b"\x00"
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt._zstd_raw_decode(io.BytesIO(payload), io.BytesIO(), max_bytes=1024)

    def test_host_device_lock_blocks_concurrent_same_serial_allows_different(self):
        with pad_install.host_device_lock("DEV001", cache_dir=self.base):
            # Different serial succeeds concurrently
            with pad_install.host_device_lock("DEV002", cache_dir=self.base):
                pass
            # Same serial raises RuntimeError
            with self.assertRaisesRegex(RuntimeError, "并发"):
                with pad_install.host_device_lock("DEV001", cache_dir=self.base):
                    pass

    def test_install_windows_bat_hardened_escaping(self):
        bat = (ROOT / "install-windows.bat").read_text(encoding="utf-8")
        self.assertIn("DisableDelayedExpansion", bat)
        self.assertNotIn('"%PS_SCRIPT%" %*', bat)
        self.assertIn('"!PS_SCRIPT!"!PS_ARGS!', bat)

    def test_release_and_installer_builders_prioritize_repo_prelink_tools(self):
        rel_src = (ROOT / "scripts/build_pad_release.py").read_text(encoding="utf-8")
        img_src = (ROOT / "tools/build_installer_img.py").read_text(encoding="utf-8")
        self.assertIn('ROOT / "tools/xnuprelink"', rel_src)
        self.assertIn('"prelink_pad_kernel"', img_src)


class SerialArqAndZlibBoundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_upload_arq_duplicate_frame_after_lost_ack_is_idempotent(self):
        # Simulate sender resending seq=0 after OK 0 was lost, followed by seq=1 and UEND 2
        part0 = b"hello-frame-0"
        part1 = b"world-frame-1"
        full = part0 + part1
        digest = hashlib.sha256(full).hexdigest()
        crc0 = zlib.crc32(part0) & 0xFFFFFFFF
        crc1 = zlib.crc32(part1) & 0xFFFFFFFF
        wire_stream = (
            f"U 0 R {len(part0)} {len(part0)} {crc0:08x}\n".encode() + part0
            + f"U 0 R {len(part0)} {len(part0)} {crc0:08x}\n".encode() + part0  # duplicate seq=0
            + f"U 1 R {len(part1)} {len(part1)} {crc1:08x}\n".encode() + part1
            + b"UEND 2\n"
        )
        acks = []
        dest = self.base / "out.bin"
        got = tablet_server.receive(
            io.BytesIO(wire_stream),
            dest,
            len(full),
            digest,
            ack=acks.append,
            flow_window=4096,
        )
        self.assertEqual(got, digest)
        self.assertEqual(dest.read_bytes(), full)
        self.assertEqual(acks, ["OK 0", "OK 0", "OK 1"])

    def test_upload_arq_rejects_zlib_bomb_exceeding_raw_len(self):
        bomb = zlib.compress(b"\x00" * 65536, 9)
        crc = zlib.crc32(bomb) & 0xFFFFFFFF
        # Claim raw_len=16 while compressed stream expands to 65536
        wire_stream = f"U 0 Z 16 {len(bomb)} {crc:08x}\n".encode() + bomb
        dest = self.base / "bomb.bin"
        with self.assertRaises(EOFError):
            tablet_server.receive(
                io.BytesIO(wire_stream),
                dest,
                16,
                hashlib.sha256(b"\x00" * 16).hexdigest(),
                flow_window=4096,
            )

    def test_download_arq_duplicate_frame_after_lost_ack_is_idempotent(self):
        part0 = b"dl-frame-0"
        part1 = b"dl-frame-1"
        crc0 = zlib.crc32(part0) & 0xFFFFFFFF
        crc1 = zlib.crc32(part1) & 0xFFFFFFFF
        incoming = (
            f"F 0 R {len(part0)} {len(part0)} {crc0:08x}\n".encode() + part0
            + f"F 0 R {len(part0)} {len(part0)} {crc0:08x}\n".encode() + part0  # duplicate seq=0
            + f"F 1 R {len(part1)} {len(part1)} {crc1:08x}\n".encode() + part1
            + b"FEND 2\n"
        )
        written_acks = io.BytesIO()
        tr = usb_transport.FramedTransport(io.BytesIO(incoming), written_acks)
        dl = io.BytesIO()
        err = tr._recv_zdata(dl, len(part0) + len(part1), 4096)
        self.assertIsNone(err)
        self.assertEqual(dl.getvalue(), part0 + part1)
        self.assertEqual(written_acks.getvalue(), b"OK 0\nOK 0\nOK 1\n")


class Stage0UefiAndUiTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_stage0_fdt_allows_trailing_nul_padding_and_rejects_embedded_garbage(self):
        harness = r"""
#include <assert.h>
#include <string.h>
#include "boot/stage0/stage0_fdt.h"

static void put_be32(stage0_u8 *p, unsigned v) {
    p[0] = (stage0_u8)(v >> 24);
    p[1] = (stage0_u8)(v >> 16);
    p[2] = (stage0_u8)(v >> 8);
    p[3] = (stage0_u8)v;
}

static unsigned build_fdt(stage0_u8 *buf, const stage0_u8 *val, unsigned val_len) {
    unsigned pos = 40;
    unsigned struct_off = 40;
    put_be32(buf + pos, 1); pos += 4; /* FDT_BEGIN_NODE "" */
    buf[pos] = 0; pos += 4;
    put_be32(buf + pos, 1); pos += 4; /* FDT_BEGIN_NODE "chosen" */
    memcpy(buf + pos, "chosen", 7); pos += 8;
    put_be32(buf + pos, 3); pos += 4; /* FDT_PROP */
    put_be32(buf + pos, val_len); pos += 4;
    put_be32(buf + pos, 0); pos += 4; /* nameoff = 0 */
    memcpy(buf + pos, val, val_len);
    pos += (val_len + 3u) & ~3u;
    put_be32(buf + pos, 2); pos += 4; /* FDT_END_NODE chosen */
    put_be32(buf + pos, 2); pos += 4; /* FDT_END_NODE root */
    put_be32(buf + pos, 9); pos += 4; /* FDT_END */
    unsigned struct_size = pos - struct_off;
    unsigned strings_off = pos;
    memcpy(buf + pos, "bootargs", 9); pos += 9;
    unsigned total = pos;
    put_be32(buf + 0, 0xd00dfeed);
    put_be32(buf + 4, total);
    put_be32(buf + 8, struct_off);
    put_be32(buf + 12, strings_off);
    put_be32(buf + 16, 40);
    put_be32(buf + 20, 17);
    put_be32(buf + 24, 16);
    put_be32(buf + 28, 0);
    put_be32(buf + 32, 9);
    put_be32(buf + 36, struct_size);
    return total;
}

int main(void) {
    stage0_u8 buf[512];
    const char charger[] = "androidboot.mode=charger";
    const char recovery[] = "androidboot.mode=recovery";

    /* Multi-byte trailing NUL padding must succeed */
    memset(buf, 0, sizeof(buf));
    const stage0_u8 padded[] = "console=tty0 androidboot.mode=charger\0\0\0\0";
    unsigned total = build_fdt(buf, padded, (unsigned)(sizeof(padded) - 1));
    assert(stage0_fdt_bootmode(buf, total, charger, sizeof(charger), recovery, sizeof(recovery)) == STAGE0_MODE_CHARGER);

    /* Embedded NUL followed by non-NUL garbage must still fail */
    memset(buf, 0, sizeof(buf));
    const stage0_u8 bad[] = "console=tty0\0garbage\0";
    total = build_fdt(buf, bad, (unsigned)(sizeof(bad) - 1));
    assert(stage0_fdt_bootmode(buf, total, charger, sizeof(charger), recovery, sizeof(recovery)) == STAGE0_MODE_INVALID);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "fdt_test.c"
            exe = Path(tmp) / ("fdt_test.exe" if os.name == "nt" else "fdt_test")
            src.write_text(harness, encoding="utf-8")
            subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT), str(src), "-o", str(exe)],
                           check=True)
            subprocess.run([str(exe)], check=True)

    def test_uefi_picker_hint_and_reboot_entry_and_guard_contracts(self):
        picker_h = (ROOT / "boot/picker_ui.h").read_text(encoding="utf-8")
        self.assertNotIn("轻触确认", picker_h)
        self.assertNotIn("or tap to boot", picker_h)
        self.assertIn("音量键切换 · 电源键确认", picker_h)
        self.assertIn("Volume to select · Power to boot", picker_h)
        self.assertIn("util_reboot", picker_h)

        picker_c = (ROOT / "firmware/Platforms/OnePlus/caihongPkg/Library/PadBootBridgeLib/PadUiPicker.c").read_text(encoding="utf-8")
        self.assertIn('AsciiEqCi (EntryId, "reboot")', picker_c)
        self.assertIn("Str->util_reboot", picker_c)

        bridge_c = (ROOT / "firmware/Platforms/OnePlus/caihongPkg/Library/PadBootBridgeLib/PadBootBridge.c").read_text(encoding="utf-8")
        self.assertIn("SlotReadErr", bridge_c)
        self.assertIn("AllSlotsReadFailed", bridge_c)
        self.assertIn("Decision.menu_countdown_sec = -1;", bridge_c)

        prev_patch = (ROOT / "firmware/patches/darwinboot-opd2404-prev-slot.patch").read_text(encoding="utf-8")
        self.assertIn("goto Fail;", prev_patch)

        probe_dxe = (ROOT / "firmware/Platforms/OnePlus/caihongPkg/Drivers/PadProbeResetDxe/PadProbeResetDxe.c").read_text(encoding="utf-8")
        self.assertIn("SegOverflow", probe_dxe)
        self.assertIn("MAX_UINT64 - 0x3FFFULL", probe_dxe)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_pad_installer_ui_json_depth_focus_clamp_and_long_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / ("pad-installer-ui.exe" if os.name == "nt" else "pad-installer-ui")
            subprocess.run(
                [CC, "-std=c11", "-Wall", "-Wextra", "-Werror",
                 str(ROOT / "boot/installer/ui/pad_installer_ui.c"), "-o", str(exe)],
                check=True,
            )
            # Send a >5000 byte status frame + nested networks with conflicting keys, then open/close keyboard
            long_detail = "X" * 4500
            frames = [
                json.dumps({
                    "screen": "network",
                    "wifi_status": "idle",
                    "networks": [
                        {"ssid": "NetA", "signal": 90, "secure": 1, "security": "wpa2-psk"},
                        {"ssid": "NetB", "signal": 75, "secure": 0, "security": "open"},
                    ],
                }),
                json.dumps({"tap_id": "wifi_1"}),
                json.dumps({"tap_id": "field_psk"}),
                json.dumps({"tap_id": "kb_done"}),
                json.dumps({"screen": "error", "code": "runtime_error", "detail": long_detail, "disk_lock": "readonly"}),
                json.dumps({"quit": 1}),
            ]
            proc = subprocess.run(
                [str(exe), "--headless", "1600", "900"],
                input="\n".join(frames) + "\n",
                text=True,
                capture_output=True,
                check=True,
                timeout=30,
            )
            self.assertIn('"event":"ready"', proc.stdout)


if __name__ == "__main__":
    unittest.main()
