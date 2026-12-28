# SPDX-License-Identifier: BSD-2-Clause-Patent
"""动态 GPT 和固件基线检查。"""

from pathlib import Path
import struct
import sys
import tempfile
import unittest
from uuid import UUID
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import baseline as b, layout as l
from tools import boot_hook
if __package__:
    from .test_boot_hook_and_guard import stock_boot
else:
    from test_boot_hook_and_guard import stock_boot


class LayoutTest(unittest.TestCase):
    def test_protective_mbr(self):
        total = 60_817_408
        primary, backup = l.build_synthetic_gpt(total)
        raw = bytearray(primary)
        for count in (total - 1, 0xffffffff):
            struct.pack_into("<II", raw, 454, 1, count)
            self.assertEqual(l.detect_layout(l.parse_gpt(raw, backup, total)), "stock")
        for start, count in ((0, total - 1), (2, 0xffffffff), (1, 0), (1, total)):
            struct.pack_into("<II", raw, 454, start, count)
            with self.assertRaisesRegex(ValueError, "MBR"):
                l.parse_gpt(raw, backup, total)
        for index in (446, 450, 462, 509, 510, 511):
            raw = bytearray(primary)
            raw[index] ^= 1
            with self.assertRaisesRegex(ValueError, "MBR"):
                l.parse_gpt(raw, backup, total)

    def test_qualcomm_32_entry_gpt_with_reserved_backup_tail(self):
        # 复现高通出厂 512 GB UFS 真实布局：32 个分区表项（1 扇区）+ 尾部预留 4 扇区，备分区数组位于 last_usable_lba + 1。
        total = 123_786_240
        disk = UUID("d59cd6ee-c6d1-91f0-aabb-ccddeeff0011")
        primary, backup = bytearray(3 * l.SECTOR), bytearray(5 * l.SECTOR)
        struct.pack_into("<B3sB3sII", primary, 446, 0, b"\0\1\0", 0xee, b"\xff" * 3, 1, 0xffffffff)
        primary[510:512] = b"\x55\xaa"
        end = total - 6
        l._HEADER.pack_into(primary, l.SECTOR, b"EFI PART", 0x10000, l._HEADER.size, 0, 0,
                            1, total - 1, 6, end, disk.bytes_le, 2, 32, 128, 0)
        l._HEADER.pack_into(backup, 4 * l.SECTOR, b"EFI PART", 0x10000, l._HEADER.size, 0, 0,
                            total - 1, 1, 6, end, disk.bytes_le, end + 1, 32, 128, 0)
        entries = bytearray(32 * 128)
        for i in range(1, l.USER):
            entries[(i - 1) * 128:i * 128] = l._entry(l.ANDROID, UUID(int=i), i * 128, i * 128 + 127, f"part{i}", 128)
        entries[(l.USER - 1) * 128:l.USER * 128] = l._entry(l.ANDROID, UUID(int=99), l.START, end, "userdata", 128)
        raw_p, raw_b = l._rebuild(primary, backup, entries)
        self.assertEqual(l.region_sizes(raw_p[l.SECTOR:2 * l.SECTOR]), (3, 5))
        gpt = l.parse_gpt(raw_p, raw_b, total)
        self.assertEqual(l.detect_layout(gpt), "stock")
        plan = l.plan_layout(gpt, android_gib=220)
        after = l.parse_gpt(plan.new_primary, plan.new_backup, total)
        self.assertEqual(l.detect_layout(after), "installed_v2")
        self.assertEqual(after.entry_count, 32)
        self.assertEqual(struct.unpack_from("<Q", plan.new_backup, 4 * l.SECTOR + 72)[0], end + 1)

    def test_dynamic_sizes(self):
        for total, gib in ((60_817_408, 64), (123_786_240, 128), (l.MIN_SECTORS, 32),
                           (30_000_000, 32), (400*l.GIB//4096, 128), (250_000_000, 128)):
            with self.subTest(total=total):
                gpt = l.parse_gpt(*l.build_synthetic_gpt(total), total)
                self.assertEqual(l.detect_layout(gpt), "stock")
                plan = l.plan_layout(gpt)
                after = l.parse_gpt(plan.new_primary, plan.new_backup, total)
                self.assertEqual(l.detect_layout(after), "installed_v2")
                self.assertEqual(plan.new_primary[:4096], gpt.primary[:4096])
                for i in range(1, 14):
                    self.assertEqual(after.partitions[i].raw, gpt.partitions[i].raw)
                self.assertTrue(0 <= after.partitions[14].size_bytes - gib*l.GIB < 8 << 20)
                for i in range(15, 19):
                    self.assertEqual(after.partitions[i].first_lba % 2048, 0)
                self.assertEqual(after.partitions[15].raw[:16], UUID(l.EFI).bytes_le)
                self.assertEqual(after.partitions[16].type_guid, l.NVRAM)
                self.assertEqual(after.partitions[18].last_lba, total-6)
                self.assertGreaterEqual(after.partitions[18].size_bytes, 32*l.GIB)
                self.assertIn("--change-name=16:macos_nvram", plan.sgdisk_commands()[0])
                self.assertEqual(l.plan_layout(after, keep_existing=True).sgdisk_commands(), [])

    def test_custom_and_legacy(self):
        total = 60_817_408
        gpt = l.parse_gpt(*l.build_synthetic_gpt(total, layout="installed_legacy"), total)
        self.assertEqual(l.detect_layout(gpt), "installed_legacy")
        android = l.plan_layout(gpt, android_gib=35).gpt
        self.assertEqual(android.partitions[14].size_bytes // l.GIB, 35)
        custom = l.plan_layout(gpt, macos_gib=100).gpt
        self.assertEqual(sum(custom.partitions[i].size_bytes for i in range(15, 19)) // l.GIB, 100)
        for options in (dict(android_gib=23), dict(macos_gib=50), dict(macos_gib=220),
                        dict(android_gib=210), dict(android_gib=24, macos_gib=100)):
            with self.assertRaises(ValueError):
                l.plan_layout(gpt, **options)

    def test_corruption(self):
        total = 60_817_408
        primary, backup = l.build_synthetic_gpt(total)
        for index, pos in ((0, 450), (0, 510), (0, 4096+16), (0, 8200), (1, 0), (1, -4096+16)):
            raw = [bytearray(primary), bytearray(backup)]
            raw[index][pos] ^= 1
            with self.assertRaises(ValueError):
                l.parse_gpt(*raw, total)
        bad = bytearray(backup)
        struct.pack_into("<Q", bad, len(bad)-4096+32, 7)
        struct.pack_into("<I", bad, len(bad)-4096+16, 0)
        struct.pack_into("<I", bad, len(bad)-4096+16, zlib.crc32(bad[-4096:-4096+92]))
        with self.assertRaisesRegex(ValueError, "LBA"):
            l.parse_gpt(primary, bad, total)
        with self.assertRaises(ValueError):
            l.parse_gpt(primary, backup, total, 512)
        # userdata 与前置保护分区重叠时必须拒绝
        with self.assertRaises(ValueError):
            l.parse_gpt(*l.build_synthetic_gpt(total, userdata_first_lba=13 * 128), total)
        with self.assertRaises(ValueError):
            l.parse_gpt(*l.build_synthetic_gpt(l.MIN_SECTORS-1), l.MIN_SECTORS-1)

    def test_non_default_userdata_index_and_start_lba(self):
        total = 60_817_408
        shifted_start = l.START + 4096
        gpt = l.parse_gpt(
            *l.build_synthetic_gpt(total, userdata_first_lba=shifted_start, userdata_index=16),
            total,
        )
        self.assertEqual(l.detect_layout(gpt), "stock")
        self.assertEqual((gpt.userdata_index, gpt.userdata.first_lba), (16, shifted_start))
        plan = l.plan_layout(gpt, android_gib=40)
        after = l.parse_gpt(plan.new_primary, plan.new_backup, total)
        self.assertEqual(l.detect_layout(after), "installed_v2")
        self.assertEqual(after.userdata_index, 16)
        self.assertEqual([after.partitions[i].name for i in range(17, 21)],
                         ["unixnu-boot", "macos_nvram", "unixnu-root", "unixnu-data"])
        for i in range(1, 16):
            self.assertEqual(after.partitions[i].raw, gpt.partitions[i].raw)


DEVICE = dict(model="OPD2403", ram_gib=12, storage_gib=232, current_slot="a", unlocked=True,
              rollback_index=43, os_version="16", security_patch="2026-04-05", android_api=36)


class BaselineTest(unittest.TestCase):
    def test_boot_and_vbmeta(self):
        data = stock_boot()
        info = b.parse_boot_header(data)
        self.assertEqual((info["os_version"], info["os_patch_level"]), ("16.0.0", "2026-04"))
        self.assertEqual(info["security_patch"], "2026-04-05")
        offset, size = struct.unpack_from(">QQ", data, len(data)-44)
        avb = data[offset:offset+size]
        parsed = b.parse_vbmeta(avb)
        self.assertEqual((parsed["rollback_index"], parsed["flags"]), (43, 1))
        self.assertEqual(parsed["properties"], boot_hook.parse_avb_footer(data)["props"])
        with self.assertRaises(ValueError):
            b.parse_vbmeta(avb[:-8])
        for version in range(5):
            header = bytearray(4096)
            header[:8] = b"ANDROID!"
            struct.pack_into("<I", header, 40, version)
            struct.pack_into("<I", header, 16 if version >= 3 else 44, (15 << 25) | (25 << 4) | 2)
            self.assertEqual(b.parse_boot_header(header)["security_patch"], "2025-02")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "vbmeta.img").write_bytes(avb)
            (path / "boot.img").write_bytes(data)
            package = b.inspect_stock_package(path)
            self.assertEqual(b.evaluate_baseline_and_downgrade(DEVICE, package).status, "READY")

        # 验证一加官方固件常见的重复同值 AVB 属性与 SM8650 GKI 2.0 (Android 14 boot + Android 15 system) 组合
        from installer import executor as ex
        dup_boot = boot_hook.seal_boot_image(b"ANDROID!" + bytes(4088), 65536, {
            "props": {"com.android.build.boot.os_version": "14",
                      "com.android.build.boot.security_patch": "2026-01-01"}
        })
        ex.verify_install_boot(dict(android_api=35, os_version="15"), dup_boot)
        # 验证 _backup 生成 manifest.json 后经 verify_restore_source 回读复核不会将 GKI 14 boot os_version 与系统 API 35/36 混装冲突
        with tempfile.TemporaryDirectory() as bk_dir:
            bk_path = Path(bk_dir)
            sectors = 60_817_408
            primary, backup = l.build_synthetic_gpt(sectors)
            parsed_gpt = l.parse_gpt(primary, backup, sectors)

            grf_boot_v4 = boot_hook.seal_boot_image(stock_boot()[:20480], 65536, {
                "props": {"com.android.build.boot.os_version": "14.0.0",
                          "com.android.build.boot.security_patch": "2026-01-01"}
            })

            class _FakeGrfDisk:
                parts = {
                    "init_boot_b": b"ANDROID!" + bytes(4088),
                    "vendor_boot_b": b"VNDRBOOT" + bytes(4088),
                    "boot_b": grf_boot_v4,
                }

                def read_partition(self, name):
                    return self.parts[name]

                def partition_size(self, name):
                    return len(self.parts[name])

            fake_disk = _FakeGrfDisk()
            grf_info = dict(serial="padtest01", current_slot="b", android_api=36, os_version="16", total_sectors=sectors)
            ex._backup(fake_disk, bk_path, grf_info, parsed_gpt, None)
            _, hashes = ex._verify_backup(fake_disk, bk_path, grf_info, parsed_gpt)
            ex.verify_restore_source(fake_disk, bk_path, grf_info, "b", hashes)
            # 同时验证旧版 manifest.json 将 boot "14" 混写入 os_version 时的兼容归一化
            import json as _json
            mf = _json.loads((bk_path / "manifest.json").read_text(encoding="utf-8"))
            mf["baseline"].pop("boot_os_version", None)
            mf["baseline"]["os_version"] = "14"
            (bk_path / "manifest.json").write_text(_json.dumps(mf), encoding="utf-8")
            ex.verify_restore_source(fake_disk, bk_path, grf_info, "b", hashes)

        with self.assertRaisesRegex(ValueError, "不配套|低于"):
            bad_gki = boot_hook.seal_boot_image(b"ANDROID!" + bytes(4088), 65536, {
                "props": {"com.android.build.boot.os_version": "16"}
            })
            ex.verify_install_boot(dict(android_api=35, os_version="15"), bad_gki)

    def test_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "payload.bin"
            manifest = b"\x18\x80\x01\x6a\x06\x0a\x04boot\x6a\x08\x0a\x06system"
            header = struct.pack(">4sQQI", b"CrAU", 2, len(manifest), 0)
            path.write_bytes(header + manifest)
            info = b.inspect_stock_package(path)
            self.assertEqual(info.partitions, ("boot", "system"))
            self.assertEqual(b.evaluate_baseline_and_downgrade(DEVICE, info).status, "BLOCKED_INCOMPLETE")
            for damaged in (manifest[:-1], bytes([128])*len(manifest), zlib.compress(manifest)):
                path.write_bytes(header + damaged)
                self.assertTrue(b.inspect_payload_bin(path).warnings)
            for magic, version, size in ((b"BAD!", 2, 1), (b"CrAU", 1, 1), (b"CrAU", 2, 1 << 50)):
                path.write_bytes(struct.pack(">4sQQI", magic, version, size, 0))
                with self.assertRaises(ValueError):
                    b.inspect_payload_bin(path)

    def test_blocking(self):
        for overrides, status in ((dict(ram_gib=6), "BLOCKED_UNSUPPORTED_HW"),
                                  (dict(storage_gib=99), "BLOCKED_UNSUPPORTED_HW"),
                                  (dict(ram_gib=8, storage_gib=112), "READY"),
                                  (dict(ram_gib=24, storage_gib=950), "READY"),
                                  (dict(model="other"), "BLOCKED_UNSUPPORTED_HW"),
                                  (dict(current_slot="b"), "READY"),
                                  (dict(current_slot="unknown"), "BLOCKED_SLOT"),
                                  (dict(ota_snapshot_unknown=True), "BLOCKED_OTA_UNKNOWN"),
                                  (dict(unlocked=False), "BLOCKED_LOCKED"),
                                  (dict(android_api=34), "BLOCKED_BASELINE")):
            result = b.evaluate_baseline_and_downgrade(dict(DEVICE, **overrides))
            self.assertEqual(result.status, status)
        self.assertEqual(b.parse_active_slot_from_cmdline("androidboot.slot=b", strict=True), "b")
        self.assertEqual(b.parse_active_slot_from_cmdline("oplusboot.slot_suffix=_a", strict=True), "a")
        with self.assertRaisesRegex(ValueError, "冲突"):
            b.parse_active_slot_from_cmdline("androidboot.slot_suffix=_a androidboot.slot=b", strict=True)
        with self.assertRaisesRegex(ValueError, "未识别到"):
            b.parse_active_slot_from_cmdline("console=tty0", strict=True)
        for info in (dict(rollback_index=42), dict(security_patch="2026-03-05"),
                     dict(os_version="15", rollback_index=44), dict(os_version="15")):
            result = b.evaluate_baseline_and_downgrade(DEVICE, info)
            self.assertEqual(result.status, "BLOCKED_ARB_RISK")
            self.assertFalse(result.commands)

    def test_flash_allowlist(self):
        for part in b.PROTECTED_CALIBRATION_PARTITIONS:
            for suffix in ("", "_a", "_b"):
                with self.assertRaises(ValueError):
                    b.generate_safe_fastboot_plan(b.PackageInspection(("boot", part+suffix)))
        plan = b.generate_safe_fastboot_plan(b.PackageInspection(("system", "boot", "userdata")))
        self.assertEqual([cmd[2] for cmd in plan], ["boot_a", "fastboot", "system_a"])


if __name__ == "__main__":
    unittest.main()
