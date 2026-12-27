# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 5B 回归测试：免电脑维护自升级底座、跨重启双槽 NVRAM 持久化与 CI 头文件门禁。"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

from installer import assemble, boot_guard, macos_seed, maintenance, nvram_store, tablet_server, usb_transport

ROOT = Path(__file__).resolve().parents[1]


class Wave5MaintenanceAndNvramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _make_maint_dir(self, name: str = "maint", *, version: str = "0.6.50", payload: bytes = b"MAINT-IMG-DATA") -> Path:
        maint = self.tmp / name
        maint.mkdir(parents=True, exist_ok=True)
        img = maint / maintenance.MAINTENANCE_IMAGE_NAME
        img.write_bytes(payload)
        manifest = maintenance.build_maintenance_manifest(img, version=version, build_id="2026.05B")
        maintenance.write_maintenance_manifest(maint, manifest)
        return maint

    def test_maintenance_manifest_build_verify_and_tamper_rejection(self):
        maint = self._make_maint_dir()
        verified = maintenance.verify_maintenance_dir(maint, expected_version="0.6.50")
        self.assertEqual(verified["schema"], maintenance.MAINTENANCE_SCHEMA)
        self.assertEqual(verified["version"], "0.6.50")

        with self.assertRaisesRegex(ValueError, "版本不匹配"):
            maintenance.verify_maintenance_dir(maint, expected_version="0.6.51")

        with self.assertRaisesRegex(ValueError, "板型不匹配"):
            maintenance.verify_maintenance_dir(maint, expected_board="OTHER")

        # 篡改镜像内容必须触发 SHA-256 校验失败
        img = maint / maintenance.MAINTENANCE_IMAGE_NAME
        img.write_bytes(b"MAINT-IMG-XATA")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            maintenance.verify_maintenance_dir(maint)

        # 截断镜像触发大小校验失败
        img.write_bytes(b"SHORT")
        with self.assertRaisesRegex(ValueError, "大小不匹配"):
            maintenance.verify_maintenance_dir(maint)

    def test_desktop_release_bundle_version_and_https_checks(self):
        release_dir = self.tmp / "release"
        release_dir.mkdir()
        fake_manifest = {
            "version": "0.6.51",
            "download_url": "https://example.invalid/releases/v0.6.51/manifest.json",
            "archives": {
                "boot": {"url": "https://example.invalid/releases/v0.6.51/boot.tar.gz"},
            },
        }
        with patch.object(maintenance, "verify_release_dir", return_value=fake_manifest):
            result = maintenance.verify_desktop_release_bundle(
                release_dir, current_version="0.6.50", expected_version="0.6.51"
            )
            self.assertEqual(result["version"], "0.6.51")

            with self.assertRaisesRegex(ValueError, "拒绝静默降级"):
                maintenance.verify_desktop_release_bundle(release_dir, current_version="0.7.0")

            allowed = maintenance.verify_desktop_release_bundle(
                release_dir, current_version="0.7.0", allow_downgrade=True
            )
            self.assertEqual(allowed["version"], "0.6.51")

        insecure_manifest = dict(fake_manifest, download_url="http://example.invalid/insecure.json")
        with patch.object(maintenance, "verify_release_dir", return_value=insecure_manifest):
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                maintenance.verify_desktop_release_bundle(release_dir, current_version="0.6.50")

    def test_oneshot_maintenance_handoff_arm_read_consume_and_anti_loop(self):
        maint = self._make_maint_dir()
        req = maintenance.arm_maintenance_reboot(
            maint,
            action="upgrade",
            target_version="0.6.51",
            release_relpath="updates/v0.6.51",
        )
        self.assertEqual(req["action"], "upgrade")
        self.assertEqual(req["release_relpath"], "updates/v0.6.51")
        self.assertEqual(maintenance.read_maintenance_request(maint), req)

        # 消费后返回原请求并立即清除，二次消费返回 None
        consumed = maintenance.consume_maintenance_request(maint)
        self.assertEqual(consumed, req)
        self.assertIsNone(maintenance.read_maintenance_request(maint))
        self.assertIsNone(maintenance.consume_maintenance_request(maint))

        # 路径穿越参数拒绝写入
        with self.assertRaisesRegex(ValueError, "路径穿越"):
            maintenance.arm_maintenance_reboot(maint, action="upgrade", release_relpath="../escape")

        # 损坏单次请求消费时抛错且依然删除文件，防止无限重启循环
        req_path = maint / maintenance.MAINTENANCE_REQUEST_NAME
        bad = dict(req, action="restore")  # 修改内容但未更新 CRC32
        req_path.write_text(json.dumps(bad), encoding="ascii")
        with self.assertRaisesRegex(ValueError, "CRC32"):
            maintenance.consume_maintenance_request(maint)
        self.assertFalse(req_path.exists())

        # 维护镜像损坏时拒绝武装单次请求
        (maint / maintenance.MAINTENANCE_IMAGE_NAME).write_bytes(b"CORRUPT")
        with self.assertRaises(ValueError):
            maintenance.arm_maintenance_reboot(maint, action="upgrade")
        self.assertFalse(req_path.exists())

    def test_build_boot_fat_tree_backward_compatible_and_optional_maint_dir(self):
        src = self.tmp / "payloads"
        src.mkdir()
        for name in ("kernel", "adt", "addon", "trustcache", "vroot"):
            (src / name).write_bytes(f"data-{name}".encode("ascii"))

        # 默认省略 maintenance_dir 保持与旧调用 100% 兼容
        stage_plain = self.tmp / "stage-plain"
        assemble.build_boot_fat_tree(
            stage_plain,
            kernel_path=src / "kernel",
            adt_path=src / "adt",
            addon_path=src / "addon",
            trustcache_path=src / "trustcache",
            vroot_path=src / "vroot",
            unixnu_toml_text="[boot]\ntimeout = 3\n",
        )
        self.assertTrue((stage_plain / "EFI/UniXNU/Payloads/kernel.macho").is_file())
        self.assertFalse((stage_plain / "EFI/MAINT").exists())

        # 传入 maintenance_dir 时同步校验并发布 EFI/MAINT
        maint = self._make_maint_dir("maint-fat")
        stage_maint = self.tmp / "stage-maint"
        assemble.build_boot_fat_tree(
            stage_maint,
            kernel_path=src / "kernel",
            adt_path=src / "adt",
            addon_path=src / "addon",
            trustcache_path=src / "trustcache",
            vroot_path=src / "vroot",
            unixnu_toml_text="[boot]\ntimeout = 3\n",
            maintenance_dir=maint,
        )
        verified = maintenance.verify_maintenance_dir(stage_maint / "EFI/MAINT")
        self.assertEqual(verified["version"], "0.6.50")

    def test_nvram_dual_slot_crc32_wraparound_fallback_and_boot_guard_isolation(self):
        # 构造完整分区镜像：前 16 个扇区保留给 boot_guard/RTC/崩溃轨迹，扇区 16..17 放 nvram_store
        total_bytes = nvram_store.NVRAM_BASE_OFFSET + nvram_store.NVRAM_REGION_BYTES
        image = boot_guard.initial_image(total_bytes)
        self.assertEqual(nvram_store.load_bytes(image), nvram_store.NvramPrefs())

        image, p1 = nvram_store.update_bytes(image, volume_pct=80, brightness_pct=75, lang="en", muted=False)
        self.assertEqual((p1.slot, p1.sequence, p1.volume_pct, p1.brightness_pct, p1.lang), (0, 1, 80, 75, "en"))
        # 重复写入相同值不推进槽位或序号
        image_same, p_same = nvram_store.update_bytes(image, volume_pct=80, brightness_pct=75, lang="en", muted=False)
        self.assertEqual(p_same, p1)
        self.assertEqual(image_same, image)

        # 第二次更新写入槽 1
        image, p2 = nvram_store.update_bytes(image, volume_pct=35, muted=True)
        self.assertEqual((p2.slot, p2.sequence, p2.volume_pct, p2.brightness_pct, p2.lang, p2.muted),
                         (1, 2, 35, 75, "en", True))
        self.assertEqual(nvram_store.load_bytes(image), p2)

        # 模拟槽 1 掉电撕裂（破坏 1 字节）后自动回退到槽 0
        corrupt = bytearray(image)
        corrupt[nvram_store.NVRAM_BASE_OFFSET + nvram_store.NVRAM_SLOT_BYTES + 12] ^= 0xFF
        recovered = nvram_store.load_bytes(corrupt)
        self.assertEqual(recovered, p1)

        # boot_guard（0..8191）及 RTC/崩溃轨迹区（8192..40959）丝毫未受影响
        bg = boot_guard.load(image)
        self.assertEqual((bg.slot, bg.sequence), (0, 1))
        self.assertEqual(image[8192:40960], bytes(40960 - 8192))

        # 32 位序号回绕（0xFFFFFFFF -> 0）仍选择新槽
        wrap_img = bytearray(total_bytes)
        old_rec = nvram_store.encode(nvram_store.NvramPrefs(volume_pct=20, sequence=0xFFFFFFFF, slot=0))
        new_rec = nvram_store.encode(nvram_store.NvramPrefs(volume_pct=90, sequence=0, slot=1))
        wrap_img[nvram_store.NVRAM_BASE_OFFSET:nvram_store.NVRAM_BASE_OFFSET + 64] = old_rec
        slot1_off = nvram_store.NVRAM_BASE_OFFSET + nvram_store.NVRAM_SLOT_BYTES
        wrap_img[slot1_off:slot1_off + 64] = new_rec
        loaded_wrap = nvram_store.load_bytes(wrap_img)
        self.assertEqual((loaded_wrap.slot, loaded_wrap.volume_pct, loaded_wrap.sequence), (1, 90, 0))

        # 非法参数拒绝
        for kwargs in ({"volume_pct": 101}, {"brightness_pct": -1}, {"lang": "jp"}, {"muted": "yes"}):
            with self.assertRaises(ValueError):
                nvram_store.update_bytes(image, **kwargs)

    def test_nvram_store_file_persistence(self):
        backing = self.tmp / "macos_nvram.img"
        total_bytes = nvram_store.NVRAM_BASE_OFFSET + nvram_store.NVRAM_REGION_BYTES
        backing.write_bytes(boot_guard.initial_image(total_bytes))
        store = nvram_store.NvramStore(backing)
        self.assertEqual(store.load(), nvram_store.NvramPrefs())
        saved = store.update(volume_pct=65, brightness_pct=90, lang="en", muted=False)
        self.assertEqual(store.load(), saved)
        saved2 = store.update(muted=True)
        self.assertEqual((saved2.slot, saved2.sequence, saved2.muted), (1, 2, True))
        self.assertEqual(store.load(), saved2)
        # boot_guard 前 8 KiB 完好无损
        self.assertEqual(boot_guard.load(backing.read_bytes()).sequence, 1)

    def test_freestanding_c11_and_cpp17_maintenance_handoff_policy(self):
        gcc = shutil.which("gcc")
        gxx = shutil.which("g++")
        if not gcc or not gxx:
            self.skipTest("当前环境缺少 gcc/g++，跳过 C11/C++17 freestanding 实测")
        harness = r"""
#include <assert.h>
#include <string.h>
#include "boot/handoff_policy.h"
#include "boot/picker_ui.h"

int main(void) {
    struct stage0_record h;
    struct pad_maintenance_decision d;

    assert(strcmp(picker_get_strings(PICKER_LANG_ZH)->util_maintenance, "维护与升级") == 0);
    assert(strcmp(picker_get_strings(PICKER_LANG_EN)->util_maintenance, "Maintenance") == 0);
    assert(picker_notice_text(PICKER_LANG_ZH, PICKER_NOTICE_MAINTENANCE_MISSING) != NULL);
    assert(picker_notice_text(PICKER_LANG_EN, PICKER_NOTICE_MAINTENANCE_ARMED) != NULL);

    stage0_record_zero(&h);
    d = pad_apply_maintenance_handoff(1, 0, 1, &h, 5);
    assert(d.boot_maintenance == 0 && d.menu_countdown_sec == 5 && d.notice_id == PICKER_NOTICE_NONE);

    d = pad_apply_maintenance_handoff(1, 1, 1, &h, 5);
    assert(d.boot_maintenance == 1 && d.menu_countdown_sec == 0 && d.notice_id == PICKER_NOTICE_MAINTENANCE_ARMED);
    assert(pad_maintenance_should_boot(1, 1, 1, &h) == 1);

    /* 单次请求清除失败必须暂停菜单，防重启循环 */
    d = pad_apply_maintenance_handoff(1, 1, 0, &h, 5);
    assert(d.boot_maintenance == 0 && d.menu_countdown_sec == -1 && d.notice_id == PICKER_NOTICE_CLEAR_ERR);

    /* 维护镜像缺失必须暂停菜单并提示 */
    d = pad_apply_maintenance_handoff(0, 1, 1, &h, 5);
    assert(d.boot_maintenance == 0 && d.menu_countdown_sec == -1 && d.notice_id == PICKER_NOTICE_MAINTENANCE_MISSING);

    /* 音量键按住强制停在菜单 */
    h.keys = STAGE0_KEY_VOL_UP;
    d = pad_apply_maintenance_handoff(1, 1, 1, &h, 5);
    assert(d.boot_maintenance == 0 && d.menu_countdown_sec == -1);
    return 0;
}
"""
        src_c = self.tmp / "maint_handoff.c"
        src_cpp = self.tmp / "maint_handoff.cpp"
        bin_c = self.tmp / "maint_handoff_c"
        bin_cpp = self.tmp / "maint_handoff_cpp"
        src_c.write_text(harness, encoding="utf-8")
        src_cpp.write_text(harness, encoding="utf-8")
        subprocess.run([gcc, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src_c), "-o", str(bin_c)],
                       check=True)
        subprocess.run([gxx, "-std=c++17", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src_cpp), "-o", str(bin_cpp)],
                       check=True)
        subprocess.run([str(bin_c)], check=True)
        subprocess.run([str(bin_cpp)], check=True)

    def test_host_tests_workflow_tracks_charge_policy_header(self):
        workflow = (ROOT / ".github/workflows/host-tests.yml").read_text(encoding="utf-8")
        self.assertGreaterEqual(workflow.count("package/PadChargePolicy.h"), 2)
        self.assertIn("python3 -m compileall -q scripts toolchain tools installer tests", workflow)

    def test_r2_02_usb_transport_last_frame_duplicate_ack_before_fend(self):
        chunk0 = b"HEAD-BLOCK-0"
        chunk1 = b"TAIL-BLOCK-1"
        crc0 = zlib.crc32(chunk0) & 0xFFFFFFFF
        crc1 = zlib.crc32(chunk1) & 0xFFFFFFFF
        stream_in = io.BytesIO(
            f"F 0 R {len(chunk0)} {len(chunk0)} {crc0:08x}\n".encode("ascii") + chunk0
            + f"F 1 R {len(chunk1)} {len(chunk1)} {crc1:08x}\n".encode("ascii") + chunk1
            # 模拟尾帧 OK 1 丢失导致发送方重传最后一帧，随后再发送 FEND 2
            + f"F 1 R {len(chunk1)} {len(chunk1)} {crc1:08x}\n".encode("ascii") + chunk1
            + b"FEND 2\n"
        )
        stream_out = io.BytesIO()
        channel = usb_transport.FramedTransport(stream_in, stream_out)
        downloaded = io.BytesIO()
        err = channel._recv_zdata(downloaded, len(chunk0) + len(chunk1), 4096)
        self.assertIsNone(err)
        self.assertEqual(downloaded.getvalue(), chunk0 + chunk1)
        self.assertEqual(stream_out.getvalue(), b"OK 0\nOK 1\nOK 1\n")

    def test_r2_02_tablet_server_last_frame_duplicate_ack_before_uend(self):
        chunk0 = b"UP-HEAD-0"
        chunk1 = b"UP-TAIL-1"
        crc0 = zlib.crc32(chunk0) & 0xFFFFFFFF
        crc1 = zlib.crc32(chunk1) & 0xFFFFFFFF
        payload = chunk0 + chunk1
        digest = hashlib.sha256(payload).hexdigest()
        reader = io.BytesIO(
            f"U 0 R {len(chunk0)} {len(chunk0)} {crc0:08x}\n".encode("ascii") + chunk0
            + f"U 1 R {len(chunk1)} {len(chunk1)} {crc1:08x}\n".encode("ascii") + chunk1
            + f"U 1 R {len(chunk1)} {len(chunk1)} {crc1:08x}\n".encode("ascii") + chunk1
            + b"UEND 2\n"
        )
        acks: list[str] = []
        dest = self.tmp / "uploaded.bin"
        tablet_server.receive(reader, dest, len(payload), digest, flow_window=4096, ack=acks.append)
        self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual(acks, ["OK 0", "OK 1", "OK 1"])

    def test_r2_05_macos_seed_first_boot_uchg_fallback(self):
        entries = dict(
            (rel, data)
            for rel, data, *_ in macos_seed.generate_seed_entries(macos_seed.normalize_settings({}), {})
        )
        self.assertIn(macos_seed.MIGRATION_UNBLOCK_PLIST, entries)
        plist = plistlib.loads(entries[macos_seed.MIGRATION_UNBLOCK_PLIST])
        script = plist["ProgramArguments"][2]
        self.assertIn("chflags uchg /private/var/db/.AppleSetupDone", script)
        self.assertIn("SetupAssistant.managed.plist", script)
        self.assertLess(script.index("touch /private/var/db/.AppleSetupDone"),
                        script.index("chflags uchg /private/var/db/.AppleSetupDone"))

    def test_r2_06_ui_overlong_line_drop_state_and_headless_recovery(self):
        ui_src = (ROOT / "boot/installer/ui/pad_installer_ui.c").read_text(encoding="utf-8")
        self.assertIn("int drop_line = 0;", ui_src)
        self.assertIn("drop_line = 1;", ui_src)
        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("当前环境缺少 gcc，跳过 pad-installer-ui 超长行实测")
        ui_bin = self.tmp / "pad-installer-ui"
        subprocess.run(
            [gcc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
             str(ROOT / "boot/installer/ui/pad_installer_ui.c"), "-o", str(ui_bin)],
            check=True,
        )
        overlong = '{"screen":"welcome","pad":"' + ("A" * 70000) + '"}\n{"quit":true}\n'
        proc = subprocess.run(
            [str(ui_bin), "--headless", "1600", "1060"],
            input=overlong,
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertIn('"event":"ready"', proc.stdout)


if __name__ == "__main__":
    unittest.main()
