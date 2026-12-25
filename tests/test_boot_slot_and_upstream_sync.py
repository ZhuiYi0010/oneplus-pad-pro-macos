# SPDX-License-Identifier: BSD-2-Clause-Patent
"""验证 A/B 引导槽启动成功持久化标记、跨机型移植特性与上游框架同步适配。"""

from contextlib import closing
from pathlib import Path
import plistlib
import struct
import tempfile
import unittest
import uuid
import zlib

from installer import boot_slot, macos_seed

ROOT = Path(__file__).resolve().parents[1]
SECTOR = 4096


def _build_boot_lun_image(
    path: Path,
    *,
    total_sectors: int = 128,
    slot_a_byte: int = 0x3F,
    slot_b_byte: int = 0x3A,
) -> dict[str, tuple[int, int, int]]:
    """构造含 boot_a 与 boot_b 的 4 KiB 扇区标准主备双份 GPT 镜像。"""
    entry_count = 32
    entry_size = 128
    entry_sectors = (entry_count * entry_size + SECTOR - 1) // SECTOR  # 1 sector
    primary_entries_lba = 2
    backup_header_lba = total_sectors - 1
    backup_entries_lba = backup_header_lba - entry_sectors
    first_usable = primary_entries_lba + entry_sectors
    last_usable = backup_entries_lba - 1
    disk_guid = uuid.uuid4().bytes_le
    type_guid = uuid.uuid4().bytes_le

    entries = bytearray(entry_sectors * SECTOR)
    parts = {
        "xbl_a": (1, 10, 19, 0),
        "boot_a": (2, 20, 43, slot_a_byte << 48),
        "boot_b": (3, 44, 67, slot_b_byte << 48),
    }
    for name, (idx, first, last, attrs) in parts.items():
        packed = boot_slot.GPT_ENTRY.pack(
            type_guid,
            uuid.uuid4().bytes_le,
            first,
            last,
            attrs,
            name.encode("utf-16-le").ljust(72, b"\x00"),
        )
        off = (idx - 1) * entry_size
        entries[off:off + entry_size] = packed

    entries_crc = zlib.crc32(entries[:entry_count * entry_size]) & 0xFFFFFFFF

    def _make_header(my_lba: int, alt_lba: int, ent_lba: int) -> bytes:
        hdr = bytearray(SECTOR)
        raw = boot_slot.GPT_HEADER.pack(
            b"EFI PART",
            0x00010000,
            92,
            0,
            0,
            my_lba,
            alt_lba,
            first_usable,
            last_usable,
            disk_guid,
            ent_lba,
            entry_count,
            entry_size,
            entries_crc,
        )
        hdr[:92] = raw
        crc = zlib.crc32(hdr[:92]) & 0xFFFFFFFF
        struct.pack_into("<I", hdr, 16, crc)
        return bytes(hdr)

    image = bytearray(total_sectors * SECTOR)
    image[1 * SECTOR:2 * SECTOR] = _make_header(1, backup_header_lba, primary_entries_lba)
    image[primary_entries_lba * SECTOR:(primary_entries_lba + entry_sectors) * SECTOR] = entries
    image[backup_entries_lba * SECTOR:(backup_entries_lba + entry_sectors) * SECTOR] = entries
    image[backup_header_lba * SECTOR:(backup_header_lba + 1) * SECTOR] = _make_header(
        backup_header_lba, 1, backup_entries_lba
    )
    path.write_bytes(image)
    return {k: (v[0], v[1], v[2]) for k, v in parts.items()}


class BootSlotSuccessfulTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name)
        self.img = self.folder / "lun4.img"

    def tearDown(self):
        self._tmp.cleanup()

    def test_marks_slot_a_and_is_idempotent(self):
        # 0x07: priority=3, active=1, retries=0, successful=0
        parts = _build_boot_lun_image(self.img, slot_a_byte=0x07, slot_b_byte=0x02)
        saved = []
        with closing(boot_slot.DirectSectorDisk(self.img, SECTOR, use_direct=False)) as disk:
            changed = boot_slot.mark_boot_slot(
                disk,
                slot="a",
                expected_part=parts["boot_a"],
                backup_cb=lambda copies: saved.append(copies),
            )
            self.assertTrue(changed)
            self.assertEqual(len(saved), 1)
            p_copy = boot_slot.read_gpt_copy(disk, 1)
            b_copy = boot_slot.read_gpt_copy(disk, p_copy.fields.alternate_lba)
            self.assertEqual(p_copy.entries, b_copy.entries)
            self.assertEqual(p_copy.entries[p_copy.slot_byte_offset(parts["boot_a"][0])], 0x7F)
            # 第二次调用应幂等返回 False 且不再触发写前备份或写盘
            changed_again = boot_slot.mark_boot_slot(
                disk,
                slot="a",
                expected_part=parts["boot_a"],
                backup_cb=lambda _c: self.fail("已标记的槽位不应再次触发写盘备份"),
            )
            self.assertFalse(changed_again)

    def test_marks_slot_b_and_preserves_nonzero_priority(self):
        # B 槽为活动槽且 priority=2 (0x16: prio=2, active=1, retries=2, successful=0)，A 槽非活动 (prio=1 -> 0x01)
        parts = _build_boot_lun_image(self.img, slot_a_byte=0x01, slot_b_byte=0x16)
        with closing(boot_slot.DirectSectorDisk(self.img, SECTOR, use_direct=False)) as disk:
            changed = boot_slot.mark_boot_slot(disk, slot="b", expected_part=parts["boot_b"])
            self.assertTrue(changed)
            p_copy = boot_slot.read_gpt_copy(disk, 1)
            # prio=2 | active(0x04) | retries=7(0x38) | successful(0x40) == 0x7E
            self.assertEqual(p_copy.entries[p_copy.slot_byte_offset(parts["boot_b"][0])], 0x7E)
            self.assertEqual(p_copy.entries[p_copy.slot_byte_offset(parts["boot_a"][0])], 0x01)

    def test_refuses_without_writing_when_inactive_or_mismatched(self):
        # B 槽实际为活动槽，请求标记 A 槽时应零写入拒绝
        parts = _build_boot_lun_image(self.img, slot_a_byte=0x02, slot_b_byte=0x3F)
        original = self.img.read_bytes()
        with closing(boot_slot.DirectSectorDisk(self.img, SECTOR, use_direct=False)) as disk:
            with self.assertRaisesRegex(ValueError, "活动槽标志"):
                boot_slot.mark_boot_slot(disk, slot="a", expected_part=parts["boot_a"])
            # 范围不匹配同样零写入拒绝
            with self.assertRaisesRegex(ValueError, "映射.*不一致"):
                boot_slot.mark_boot_slot(disk, slot="b", expected_part=(3, 44, 99))
        self.assertEqual(self.img.read_bytes(), original)

    def test_rolls_back_cleanly_on_primary_corruption_and_raises_damaged_if_rollback_fails(self):
        parts = _build_boot_lun_image(self.img, slot_a_byte=0x3F, slot_b_byte=0x02)
        original = self.img.read_bytes()

        class FaultyPrimaryDisk(boot_slot.DirectSectorDisk):
            def __init__(self, path, sector):
                super().__init__(path, sector, use_direct=False)
                self.fail_primary_once = True

            def write(self, lba, data):
                if lba == 1 and self.fail_primary_once:
                    self.fail_primary_once = False
                    bad = bytearray(data)
                    bad[0:8] = b"CORRUPT!"
                    super().write(lba, bytes(bad))
                    return
                super().write(lba, data)

        with closing(FaultyPrimaryDisk(self.img, SECTOR)) as disk:
            with self.assertRaisesRegex(ValueError, "已自动回滚"):
                boot_slot.mark_boot_slot(disk, slot="a", expected_part=parts["boot_a"])
        # 回滚后整盘字节与初始状态完全一致
        self.assertEqual(self.img.read_bytes(), original)

        class UnrecoverableDisk(boot_slot.DirectSectorDisk):
            def __init__(self, path, sector):
                super().__init__(path, sector, use_direct=False)
                self.poison = False

            def write(self, lba, data):
                if lba == 1:
                    self.poison = True
                if self.poison:
                    bad = bytearray(data)
                    bad[0:8] = b"BROKEN!!"
                    super().write(lba, bytes(bad))
                    return
                super().write(lba, data)

        hold = self.folder / "installer-hold"
        with closing(UnrecoverableDisk(self.img, SECTOR)) as disk:
            try:
                boot_slot.mark_boot_slot(disk, slot="a", expected_part=parts["boot_a"])
                self.fail("预期抛出 BootSlotDamagedError")
            except boot_slot.BootSlotDamagedError as exc:
                boot_slot.record_hold_on_damage(exc, hold_path=hold)
        self.assertTrue(hold.is_file())
        self.assertIn("请勿重启或关机", hold.read_text(encoding="utf-8"))


class UpstreamAndPortableAdaptationsTests(unittest.TestCase):
    def test_software_update_badge_suppressed_and_reserved_users_rejected(self):
        for reserved in ("root", "daemon", "shared", "windowserver", "sshd", "_www"):
            with self.assertRaises(ValueError):
                macos_seed.normalize_settings({"user": reserved})

        entries = {path: plistlib.loads(blob) for path, blob, *_ in macos_seed.generate_seed_entries({})
                   if path.endswith(".plist")}
        disabled_user = entries[macos_seed.DISABLED_USER]
        self.assertIs(disabled_user.get("com.apple.SoftwareUpdateNotificationManager"), True)
        sw_update = entries[macos_seed.UPDATE]
        self.assertNotIn("AutomaticCheckEnabled", sw_update)
        self.assertIs(sw_update.get("AutomaticDownload"), False)
        self.assertIs(sw_update.get("AutomaticallyInstallMacOSUpdates"), False)
        self.assertIs(sw_update.get("ConfigDataInstall"), True)

    def test_securetoken_disable_daemon_plist_is_valid_and_idempotent(self):
        raw = macos_seed.securetoken_disable_daemon_plist()
        job = plistlib.loads(raw)
        self.assertEqual(job["Label"], "org.unixnu.securetoken-disable")
        self.assertTrue(job["RunAtLoad"])
        script = job["ProgramArguments"][2]
        self.assertIn(";DisabledTags;SecureToken", script)
        self.assertIn("SoftwareUpdateNotificationManager", script)

    def test_upstream_xnu_patches_and_cursor_plane_present(self):
        edge = (ROOT / "patches/xnu/edge-series").read_text(encoding="utf-8").splitlines()
        for patch_name in (
            "opd2404-pmap-batch-wimg-flush.patch",
            "upstream-jetsam-thread-wake-guard.patch",
            "upstream-kqueue-wl-discover-only.patch",
            "upstream-prelinked-corecrypto-start.patch",
            "upstream-rootvnode-union-refcount.patch",
        ):
            self.assertIn(patch_name, edge)
            self.assertTrue((ROOT / "patches/xnu" / patch_name).is_file(), f"Missing {patch_name}")
        display_py = (ROOT / "scripts/build_pad_display.py").read_text(encoding="utf-8")
        self.assertIn('CursorPlane', display_py)
        self.assertTrue((ROOT / "scripts/build_pad_armdtplatform.py").is_file())


if __name__ == "__main__":
    unittest.main()
