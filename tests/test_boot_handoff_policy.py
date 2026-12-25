# SPDX-License-Identifier: BSD-2-Clause-Patent
"""OPD2404 启动交接、双槽策略、打包及固件补丁的主机测试。"""

import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import build_pad_boot_switch as build
from scripts import prepare_pad_firmware as firmware
from scripts.stage_pad_dualmode import stage_boot_switch_into_addon

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "firmware/Platforms/OnePlus/caihongPkg"
CC = next((shutil.which(c) for c in ("gcc", "clang", "cc") if shutil.which(c)), None)

HARNESS = r"""
/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#include <assert.h>
#include <string.h>
#include "boot/handoff_policy.h"
#include "boot/picker_ui.h"

static const char *const ids[] = {"macos", "android", "linux", "fastboot", "poweroff"};
static unsigned char disk[BOOT_GUARD_SLOTS][BOOT_GUARD_RECORD_BYTES];

static int read_slot(void *ctx, unsigned slot, boot_guard_u8 *record)
{
    (void)ctx;
    assert(slot < BOOT_GUARD_SLOTS);
    memcpy(record, disk[slot], sizeof(disk[slot]));
    return 0;
}

static int write_slot(void *ctx, unsigned slot, const boot_guard_u8 *record)
{
    (void)ctx;
    assert(slot < BOOT_GUARD_SLOTS);
    memcpy(disk[slot], record, sizeof(disk[slot]));
    return 0;
}

static void mailbox(void)
{
    stage0_u32 page[STAGE0_MAILBOX_BYTES / 4] = {0};
    struct stage0_record h = {0}, out;
    volatile stage0_u32 *slot = stage0_handoff_slot(page);
    h.target = STAGE0_ID_ANDROID;
    h.flags = STAGE0_HF_REQ_CLEARED;
    stage0_handoff_write(page, &h);
    assert(pad_consume_stage0_record(page, &out));
    assert(!memcmp(&h, &out, sizeof(h)));
    assert(!slot[0] && !slot[1] && !pad_consume_stage0_record(page, &out));
    stage0_handoff_write(page, &h);
    slot[STAGE0_RECORD_BODY / 4] ^= 1;
    assert(!pad_consume_stage0_record(page, &out) && slot[0]);
    stage0_handoff_write(page, &h);
    slot[2]++;
    assert(!pad_consume_stage0_record(page, &out));
    assert(!pad_consume_stage0_record(NULL, &out));
}

static void paths(void)
{
    char path[100] = PAD_DARWIN_PRIMARY_KERNEL;
    const char *mixed = "/efi/unixnu/Payloads/kernel.macho";
    unsigned short wide[100], result[100];
    unsigned i;
    assert(pad_rewrite_prev_path(path, path, sizeof(PAD_DARWIN_PREV_KERNEL)));
    assert(!strcmp(path, PAD_DARWIN_PREV_KERNEL));
    assert(!pad_rewrite_prev_path(PAD_DARWIN_PREV_KERNEL, path, sizeof(path)) && !path[0]);
    assert(!pad_rewrite_prev_path(mixed, path, sizeof(PAD_DARWIN_PREV_KERNEL)-1) && !path[0]);
    assert(pad_rewrite_prev_path(mixed, path, sizeof(path)) && !strcmp(path, PAD_DARWIN_PREV_KERNEL));
    assert(pad_rewrite_prev_path("\\efi\\unixnu\\a.adt", path, sizeof(path)));
    assert(!strcmp(path, "\\EFI\\PREV\\UniXNU\\a.adt"));
    assert(!pad_rewrite_prev_path("\\EFI\\UniXNU2\\x", path, 100));
    assert(!pad_rewrite_prev_path(NULL, path, 1) && !path[0]);
    assert(!pad_rewrite_prev_path(mixed, NULL, 0));
    for (i=0; i<=strlen(mixed); ++i) wide[i] = (unsigned short)mixed[i];
    assert(pad_rewrite_prev_path16(wide, result, 100));
    for (i=0; i<sizeof(PAD_DARWIN_PREV_KERNEL); ++i)
        assert(result[i] == (unsigned short)PAD_DARWIN_PREV_KERNEL[i]);
    assert(!pad_rewrite_prev_path16(result, result, 100) && !result[0]);
    assert(!pad_rewrite_prev_path16(wide, result, 3) && !result[0]);
}

static void attempts(void)
{
    const struct boot_guard_io io = {read_slot, write_slot, NULL};
    struct boot_guard g = {1, 0, 0, 0};
    struct pad_menu_decision d;
    unsigned i;
    assert(boot_guard_write(&io, &g) == 0);
    for (i=0; i<=4; ++i) {
        boot_guard_read(&io, &g);
        assert(g.macos == i && g.boot_bin == (i < 2 ? i : 2));
        assert(!i || !g.launcher);
        d = pad_apply_handoff_policy(ids, 5, 0, 5, NULL, &g, 1);
        assert(d.default_index == 0 && d.menu_countdown_sec == (i == 4 ? -1 : 5));
        assert(d.use_prev_slot == (i >= 2));
        assert(pad_darwin_select_slot(g.boot_bin, 1) == (i < 2 ? PAD_SLOT_PRIMARY : PAD_SLOT_PREV));
        assert(d.notice_id == (i < 2 ? PICKER_NOTICE_NONE :
            i < 4 ? PICKER_NOTICE_PREV_FALLBACK : PICKER_NOTICE_PAUSED_MACOS));
        if (i != 4) assert(pad_darwin_record_attempt(&io, d.use_prev_slot) == 0);
    }
    assert(!boot_guard_clear(&io));
    for (i=0; i<=2; ++i) {
        boot_guard_read(&io, &g);
        d = pad_apply_handoff_policy(ids, 5, 0, 5, NULL, &g, 0);
        assert(!d.use_prev_slot && d.menu_countdown_sec == (i == 2 ? -1 : 5));
        assert(d.notice_id == (i == 2 ? PICKER_NOTICE_PAUSED_MACOS : PICKER_NOTICE_NONE));
        if (i != 2) assert(!pad_darwin_record_attempt(&io, 0));
    }
    assert(!boot_guard_clear(&io) && !pad_darwin_record_attempt(&io, 1));
    boot_guard_read(&io, &g);
    assert(g.boot_bin == BOOT_GUARD_MAX_ATTEMPTS && g.macos == 1);
    g.linux_os = 2;
    d = pad_apply_handoff_policy(ids, 5, 2, 0, NULL, &g, 1);
    assert(d.notice_id == PICKER_NOTICE_PAUSED_LINUX && d.menu_countdown_sec == -1);
    assert(!pad_entry_should_pause("android", &g, 0) && !pad_entry_should_pause("fastboot", &g, 0));
    assert(pad_select_auto_target(ids, 5, 1, 0, &g, 1, STAGE0_OS_ALL_MASK).entry_index == 1);
    assert(pad_select_auto_target(ids, 5, 2, 1, &g, 1, STAGE0_OS_ALL_MASK).entry_index == 1);
    assert(pad_select_auto_target(ids, 5, 0, 1, &g, 1, STAGE0_OS_LINUX).kind == PAD_AUTO_TERMINAL);
    assert(pad_decide_after_failure("macos", 0, 0, 0, 0) == PAD_FAIL_COLD_RESET);
    assert(pad_decide_after_failure("linux", 2, 2, 0, 1) == PAD_FAIL_MENU_FALLBACK);
    assert(pad_decide_after_failure("android", 1, 1, 0, 0) == PAD_FAIL_MENU_FALLBACK);
    g.macos = g.boot_bin = BOOT_GUARD_CAP;
    assert(!boot_guard_write(&io, &g) && !pad_darwin_record_attempt(&io, 0));
    boot_guard_read(&io, &g);
    assert(g.macos == BOOT_GUARD_CAP && g.boot_bin == BOOT_GUARD_CAP && g.linux_os == 2);
}

static void requests(void)
{
    struct stage0_record h = {0};
    struct pad_menu_decision d;
    stage0_u8 pair[STAGE0_SDAM_BYTES];
    unsigned target;
    stage0_pair_encode(STAGE0_ID_ANDROID, pair);
    assert(stage0_sdam_decode_request(pair, &target) && target == STAGE0_ID_ANDROID);
    h.target = target;
    h.flags = STAGE0_HF_REQ_CLEARED;
    d = pad_apply_handoff_policy(ids, 5, 0, 5, &h, NULL, 0);
    assert(d.default_index == 1 && !d.menu_countdown_sec && d.notice_id == PICKER_NOTICE_NONE);
    d = pad_apply_handoff_policy(ids, 1, 0, 5, &h, NULL, 0);
    assert(d.menu_countdown_sec == -1 && d.notice_id == PICKER_NOTICE_TARGET_MISSING);
    h.target = STAGE0_ID_FASTBOOT;
    assert(pad_handoff_wants_fastboot(&h));
    d = pad_apply_handoff_policy(ids, 5, 0, 5, &h, NULL, 0);
    assert(d.menu_countdown_sec == -1 && d.notice_id == PICKER_NOTICE_FASTBOOT_FAILED);
    h.flags = STAGE0_HF_REQ_CLEAR_ERR;
    assert(!pad_handoff_wants_fastboot(&h));
    d = pad_apply_handoff_policy(ids, 5, 0, 5, &h, NULL, 0);
    assert(d.menu_countdown_sec == -1 && d.notice_id == PICKER_NOTICE_CLEAR_ERR);
    h.flags = STAGE0_HF_FORCE_MENU;
    assert(!pad_handoff_wants_fastboot(&h));
    assert(pad_apply_handoff_policy(ids, 5, 0, 5, &h, NULL, 0).menu_countdown_sec == -1);
    h.flags = 0;
    h.keys = STAGE0_KEY_VOL_UP;
    assert(!pad_handoff_wants_fastboot(&h));
    h.keys = STAGE0_KEY_VOL_DOWN;
    assert(!pad_handoff_wants_fastboot(&h));
    h.target = STAGE0_ID_MACOS;
    d = pad_apply_handoff_policy(ids, 5, 1, 5, &h, NULL, 0);
    assert(!d.default_index && d.menu_countdown_sec == -1);
    h.keys = 0;
    h.target = STAGE0_ID_MENU;
    assert(pad_apply_handoff_policy(ids, 5, 1, 5, &h, NULL, 0).menu_countdown_sec == -1);
}

static void picker(void)
{
    struct picker_layout l;
    unsigned i, j;
    assert(picker_compute_layout(3000, 2120, 5, (1u<<3)|(1u<<4), &l));
    assert(l.count == 6 && l.os_count == 3 && l.lang_slot == 5);
    for (i=0; i<l.count; ++i) {
        const struct picker_slot *s = &l.slots[i];
        assert(s->w && s->h && s->x+s->w <= 3000 && s->y+s->h <= 2120);
        assert(picker_hit_test(&l, s->x+s->w/2, s->y+s->h/2) == (int)i);
        for (j=0; j<i; ++j) {
            const struct picker_slot *t = &l.slots[j];
            assert(s->x+s->w<=t->x || t->x+t->w<=s->x || s->y+s->h<=t->y || t->y+t->h<=s->y);
        }
    }
    assert(picker_hit_test(&l, 0, 0) == -1);
    assert(picker_resolve_tap(0, -1, 5) == PICKER_TAP_NONE);
    assert(picker_resolve_tap(0, 0, 5) == PICKER_TAP_ACTIVATE);
    assert(picker_resolve_tap(0, 1, 5) == PICKER_TAP_SELECT);
    assert(picker_resolve_tap(0, 5, 5) == PICKER_TAP_LANG);
    assert(picker_step_focus(0, 6, picker_resolve_key(PICKER_KEY_VOL_UP)) == 5);
    assert(picker_step_focus(5, 6, picker_resolve_key(PICKER_KEY_VOL_DOWN)) == 0);
    for (i=0; i<PICKER_LANG_COUNT; ++i) {
        enum picker_lang lang = (enum picker_lang)i;
        const struct picker_strings *s = picker_get_strings(lang);
        const char *labels[] = {s->title,s->os_macos,s->os_macos_prev_tag,s->os_android,s->os_linux,
            s->util_fastboot,s->util_poweroff,s->util_lang,s->hint_keys,s->countdown_prefix,s->countdown_suffix};
        for (j=0; j<sizeof(labels)/sizeof(labels[0]); ++j) assert(labels[j] && *labels[j]);
        for (j=PICKER_NOTICE_PREV_FALLBACK; j<=PICKER_NOTICE_FASTBOOT_FAILED; ++j) {
            const char *notice = picker_notice_text(lang, (enum picker_notice_id)j);
            assert(notice && *notice);
        }
    }
}

int main(void)
{
    mailbox();
    paths();
    attempts();
    requests();
    picker();
    return 0;
}
"""


def signed_fixture(payload=b""):
    """两页代码，最后一页不满，签名区从第二页中间开始。"""
    name = build.IDENT.encode() + b"\0"
    code = bytearray(4096 + 128)
    code[128:128 + len(payload)] = payload
    hashes = 44 + len(name)
    cd = bytearray(hashes + 64)
    size = 20 + len(cd)
    struct.pack_into("<8I", code, 0, 0xFEEDFACF, 0x100000C, 0x81000002, 2, 1, 16, 0, 0)
    struct.pack_into("<4I", code, 32, 0x1D, 16, len(code), size)
    struct.pack_into(">9I4B", cd, 0, 0xFADE0C02, len(cd), 0x20001, 2, hashes, 44, 0, 2,
                     len(code), 32, 2, 0, 12)
    cd[44:hashes] = name
    cd[hashes:] = hashlib.sha256(code[:4096]).digest() + hashlib.sha256(code[4096:]).digest()
    blob = struct.pack(">5I", 0xFADE0CC0, size, 1, 0, 20)
    return bytes(code + blob + cd), hashlib.sha256(cd).hexdigest()[:40]


class BootHandoffTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 gcc、clang 或 cc")
    def test_freestanding_policy_and_picker(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "policy.c"
            exe = Path(tmp) / ("policy.exe" if os.name == "nt" else "policy")
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", ROOT,
                            src, "-o", exe], check=True)
            subprocess.run([exe], check=True)

    def test_header_constants_and_copy(self):
        picker = (ROOT / "boot/picker_ui.h").read_text(encoding="utf-8")
        policy = (ROOT / "boot/handoff_policy.h").read_text(encoding="utf-8")
        self.assertRegex(picker, r"PICKER_PANEL_W\s+3000U")
        self.assertRegex(picker, r"PICKER_PANEL_H\s+2120U")
        self.assertRegex(policy, r"PAD_STAGE0_MAILBOX_BASE\s+0x81CF2000ULL")
        self.assertIn(r'"\\EFI\\UniXNU\\Payloads\\kernel.macho"', policy)
        self.assertIn(r'"\\EFI\\PREV\\UniXNU\\Payloads\\kernel.macho"', policy)
        for text in (picker, policy):
            self.assertNotRegex(text, r"(?i)\b(roadmap|debug|dev|developer|todo|fixme|experimental|preview)\b"
                                r"|路线图|开发版|调试|待实现|开发中|规划中|第一阶段优先推进")
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "caihongPkg"
            shutil.copytree(PKG / "Library/PadBootBridgeLib", pkg / "Library/PadBootBridgeLib")
            firmware.stage_bridge_headers(pkg)
            for name in ("stage0/handoff.h", "guard/boot_guard.h", "picker_ui.h", "handoff_policy.h"):
                self.assertEqual((ROOT / "boot" / name).read_bytes(), (pkg / "Include/PadBoot" / name).read_bytes())
            self.assertTrue((pkg / "Include/Library/PadBootBridgeLib.h").is_file())

    def test_launch_daemon(self):
        config = plistlib.loads(build.SRC.with_name(Path(build.PLIST).name).read_bytes())
        self.assertEqual(config["Label"], "org.opd2404.boot-healthy")
        self.assertIs(config["RunAtLoad"], True)
        self.assertEqual(config["StandardErrorPath"], "/private/var/log/opd2404-boot-healthy.log")
        self.assertEqual(config["ProgramArguments"][:2], ["/bin/sh", "-c"])
        script = config["ProgramArguments"][2]
        self.assertIn("[ -x /private/var/ngpu/bin/boot-switch ]", script)
        self.assertLess(script.index("/private/var/ngpu/bin/boot-switch clear-attempts"),
                        script.index("/usr/local/bin/boot-switch clear-attempts"))
        self.assertEqual(plistlib.loads(build.SRC.with_name("entitlements.plist").read_bytes()), {})

    def test_macho_cdhash(self):
        data, expected = signed_fixture()
        info = build.verify_macho_cdhash(data, build.IDENT)
        self.assertEqual(info, dict(cdhash=expected, sha256=hashlib.sha256(data).hexdigest(),
                                    bytes=len(data), code_directory_page_bytes=4096))
        for pos in (0, 8, 48, 4100, -1, len(data) - 64):
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                bad = bytearray(data)
                bad[pos] ^= 1
                build.verify_macho_cdhash(bad, build.IDENT)
        for invalid in (data[:-1], data[:3], data[:40]):
            with self.assertRaises(ValueError):
                build.verify_macho_cdhash(invalid, build.IDENT)
        with self.assertRaises(ValueError):
            build.verify_macho_cdhash(data, "org.opd2404.other")

    def test_build_report_and_signing_arguments(self):
        binary, cdhash = signed_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            work, out = Path(tmp) / "tools", Path(tmp) / "package"
            calls = []

            def tool(command, *, env, check):
                self.assertTrue(check)
                self.assertEqual(env["PAD_METAL_BIN"], str(work / "bin"))
                calls.append([str(part) for part in command])
                if Path(command[0]).name == "ldid-metal":
                    Path(command[-1]).write_bytes(binary)

            args = ["build", "--work", str(work), "--output", str(out)]
            with patch.object(sys, "argv", args), patch.object(build.subprocess, "run", tool), patch("builtins.print"):
                build.main()
            self.assertEqual([Path(c[0]).name for c in calls], ["clang", "llvm-strip", "ldid-metal"])
            self.assertIn("arm64e-apple-macos27.0", calls[0])
            self.assertEqual(calls[2][1:], [f"-S{build.SRC.with_name('entitlements.plist')}", "-Hsha256",
                                           "-Iorg.opd2404.boot-switch", str(out / build.BINARY)])
            report = json.loads((out / "report.json").read_bytes())
            self.assertEqual(report["source"], "userland/boot-switch/boot-switch.c")
            self.assertEqual(report["target"], "macos27")
            self.assertEqual(report["cdhash"], cdhash)
            self.assertEqual(report["bytes"], len(binary))
            self.assertEqual(report["code_directory_page_bytes"], 4096)
            self.assertEqual(stage_boot_switch_into_addon({}, [], out, True), report)

    def test_addon_staging(self):
        binary, cdhash = signed_fixture()
        plist = build.SRC.with_name(Path(build.PLIST).name).read_bytes()
        files, hashes = {}, []
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.assertIsNone(stage_boot_switch_into_addon(files, hashes, folder))
            with self.assertRaises(FileNotFoundError):
                stage_boot_switch_into_addon(files, hashes, folder, required=True)
            report = dict(built=True, cdhash=cdhash, sha256=hashlib.sha256(binary).hexdigest(), files={})
            bootd = build.SRC.with_name(Path(build.BOOTD).name).read_bytes()
            for name, data in ((build.BINARY, binary), (build.PLIST, plist), (build.BOOTD, bootd)):
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_bytes(data)
                report["files"][name] = hashlib.sha256(data).hexdigest()
            path = folder / "report.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            for name in (build.PLIST, build.BOOTD, build.BINARY):
                file = folder / name
                saved = file.read_bytes()
                file.write_bytes(saved + b"!")
                with self.assertRaises(ValueError):
                    stage_boot_switch_into_addon(files, hashes, folder)
                self.assertEqual((files, hashes), ({}, []))
                file.write_bytes(saved)
            for _ in range(2):
                self.assertEqual(stage_boot_switch_into_addon(files, hashes, folder, True), report)
            self.assertEqual(files, {build.BINARY: (0o755, binary), build.PLIST: (0o644, plist),
                                     build.BOOTD: (0o644, bootd)})
            self.assertEqual(hashes, [cdhash])
            for key, invalid in (("built", False), ("cdhash", "xyz"), ("sha256", "0" * 64)):
                path.write_text(json.dumps({**report, key: invalid}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    stage_boot_switch_into_addon(files, hashes, folder)

    def test_firmware_patches(self):
        subprocess.run([sys.executable, ROOT / "scripts/prepare_pad_firmware.py", "--verify-patches"],
                       cwd=ROOT, check=True, stdout=subprocess.PIPE)
        patches = set((ROOT / "firmware/patches").glob("*.patch"))
        self.assertEqual(patches, set(firmware.list_firmware_patches()))
        self.assertEqual(firmware.DARWIN_PATCHES[-1], "darwinboot-opd2404-prev-slot.patch")
        for patch in patches:
            with self.subTest(name=patch.name):
                data = patch.read_bytes()
                self.assertNotIn(b"\r", data)
                self.assertRegex(data, rb"(?m)^--- a/[^\n]+\n\+\+\+ b/[^\n]+\n@@ -\d+")
        dsc = (PKG / "caihong.dsc").read_text(encoding="utf-8")
        self.assertIn("PadBootBridgeLib|caihongPkg/Library/PadBootBridgeLib/PadBootBridgeLib.inf", dsc)
        self.assertIn("-DPAD_BOOT_BRIDGE=1", dsc)
        bridge = (PKG / "Library/PadBootBridgeLib/PadBootBridge.c").read_text(encoding="utf-8")
        self.assertRegex(bridge, r"stage0_pair_encode\s*\(STAGE0_ID_ANDROID,\s*pair\)")
        self.assertIn("0x86000007", bridge)
        self.assertIn("gEfiPartitionInfoProtocolGuid", bridge)
        self.assertIn("gEfiBlockIoProtocolGuid", bridge)


if __name__ == "__main__":
    unittest.main()
