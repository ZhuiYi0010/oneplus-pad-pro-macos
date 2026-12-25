# SPDX-License-Identifier: BSD-2-Clause-Patent
"""验证 A/B 引导槽启动成功持久化标记、跨机型移植特性与上游框架同步适配。"""

from contextlib import closing
from pathlib import Path
import plistlib
import io
import shutil
import subprocess
import struct
import tempfile
import unittest
import uuid
from unittest.mock import Mock, patch
import zlib

from installer import baseline, boot_slot, device_firmware, host, macos_seed, prebuilt, tablet_server, tablet_setup
from tests.test_boot_v2_and_device_firmware import _make_fdt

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
                self.trace = []

            def write(self, lba, data):
                self.trace.append(lba)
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
            self.assertEqual(disk.trace, [126, 127, 2, 1, 2, 1])
            backup = boot_slot.read_gpt_copy(disk, 127)
            self.assertEqual(backup.entries[backup.slot_byte_offset(2)], 0x7F)
        self.assertTrue(hold.is_file())
        self.assertIn("请勿重启或关机", hold.read_text(encoding="utf-8"))


    def test_malformed_but_crc_correct_tables_refused_before_backup(self):
        for changes in (dict(disk_guid=bytes(16)), dict(disk_guid=uuid.uuid4().bytes_le),
                        dict(entry_count=16, entry_size=256), dict(entry_count=2**31),
                        dict(entry_size=120), dict(first_usable=4), dict(last_usable=126),
                        dict(entries_lba=20), dict(my_lba=126), dict(alternate_lba=2)):
            with self.subTest(changes=changes):
                parts = _build_boot_lun_image(self.img)
                data = bytearray(self.img.read_bytes())
                offset = 127 * SECTOR
                if "entries_lba" in changes:
                    data[20 * SECTOR:21 * SECTOR] = data[2 * SECTOR:3 * SECTOR]
                fields = boot_slot.GptHeader._make(boot_slot.GPT_HEADER.unpack_from(data, offset))
                boot_slot.GPT_HEADER.pack_into(data, offset, *fields._replace(**changes, crc=0))
                struct.pack_into("<I", data, offset + 16, zlib.crc32(data[offset:offset + 92]))
                self.img.write_bytes(data)
                with closing(boot_slot.DirectSectorDisk(self.img, SECTOR)) as disk:
                    disk.write = Mock()
                    save = Mock()
                    with self.assertRaises(ValueError):
                        boot_slot.mark_boot_slot(disk, slot="a", expected_part=parts["boot_a"], backup_cb=save)
                    disk.write.assert_not_called()
                    save.assert_not_called()

    def test_impossible_flags_and_other_slot_mapping(self):
        for value in (0x04, 0x84, 0x87, 0xFF, 0x00):
            with self.subTest(value=value), self.assertRaises(ValueError):
                boot_slot.compute_marked_slot_byte(value)
        self.assertEqual(boot_slot.compute_marked_slot_byte(0x46), 0x46)
        parts = _build_boot_lun_image(self.img)
        with closing(boot_slot.DirectSectorDisk(self.img, SECTOR)) as disk:
            disk.write = Mock()
            with self.assertRaisesRegex(ValueError, "boot_b"):
                boot_slot.mark_boot_slot(disk, slot="a", expected_part=parts["boot_a"], other_part=(3, 44, 68))
            disk.total_sectors += 1
            with self.assertRaises(ValueError):
                boot_slot.mark_boot_slot(disk, slot="a", expected_part=parts["boot_a"])
            disk.write.assert_not_called()

    def test_each_interrupted_sector_is_recovered_or_preserves_other_copy(self):
        for slot in ("a", "b"):
            for fail in range(1, 5):
                for persistent in (False, True):
                    with self.subTest(slot=slot, fail=fail, persistent=persistent):
                        parts = _build_boot_lun_image(self.img, slot_a_byte=7 if slot == "a" else 1,
                                                     slot_b_byte=2 if slot == "a" else 0x16)
                        original = self.img.read_bytes()
                        with closing(boot_slot.DirectSectorDisk(self.img, SECTOR)) as disk:
                            calls, write = [], disk.write

                            def inject(lba, data):
                                calls.append(lba)
                                if len(calls) == fail or (persistent and len(calls) > fail):
                                    write(lba, bytes(SECTOR))
                                    raise OSError("interrupted")
                                write(lba, data)

                            disk.write = inject
                            with self.assertRaises(boot_slot.BootSlotDamagedError if persistent else ValueError):
                                boot_slot.mark_boot_slot(disk, slot=slot, expected_part=parts["boot_" + slot])
                            if persistent:
                                self.assertEqual(len(calls), fail + 1)
                                boot_slot.read_gpt_copy(disk, 1 if fail <= 2 else 127)
                            else:
                                self.assertEqual(self.img.read_bytes(), original)

    def test_failed_final_backup_read_restores_backup_first(self):
        parts = _build_boot_lun_image(self.img)
        original = self.img.read_bytes()
        with closing(boot_slot.DirectSectorDisk(self.img, SECTOR)) as disk:
            read, write, trace = disk.read, disk.write, []

            def flaky(lba, count):
                if len(trace) == 4 and lba == 127:
                    raise OSError("failure on final reread")
                return read(lba, count)

            disk.read = flaky
            disk.write = lambda lba, data: (trace.append(lba), write(lba, data))
            with self.assertRaisesRegex(ValueError, "已自动回滚"):
                boot_slot.mark_boot_slot(disk, slot="a", expected_part=parts["boot_a"])
            self.assertEqual(trace, [126, 127, 2, 1, 126, 127, 2, 1])
            self.assertEqual(self.img.read_bytes(), original)

    def test_direct_required_on_block_devices(self):
        with (patch.object(Path, "is_block_device", return_value=True),
              patch.object(boot_slot.os, "O_DIRECT", 16384, create=True),
              patch.object(boot_slot.os, "preadv", create=True), patch.object(boot_slot.os, "pwrite", create=True),
              patch.object(boot_slot.os, "open", side_effect=OSError("direct unavailable")) as opening):
            with self.assertRaises(OSError):
                boot_slot.DirectSectorDisk(self.img, SECTOR)
            opening.assert_called_once()
            with self.assertRaises(ValueError):
                boot_slot.DirectSectorDisk(self.img, SECTOR, use_direct=False)
            opening.assert_called_once()

    def test_real_tablet_marker_verified_noop_error_and_relock(self):
        parts = _build_boot_lun_image(self.img, slot_a_byte=1, slot_b_byte=0x16)
        disk = tablet_setup.LocalDisk()
        hold = self.folder / "hold"
        stages = []

        def run(tool, op, node):
            stages.append(op)
            return "1"

        with (patch.object(boot_slot, "HOLD_PATH", hold), patch.object(tablet_setup, "_run", run),
              patch.object(disk, "_boot_mapping", return_value=(self.img, SECTOR, parts["boot_b"], parts["boot_a"])),
              patch.object(disk, "node", return_value=self.folder / "esp"),
              patch.object(boot_slot, "save_copies_to_esp_image") as save):
            save.side_effect = OSError("esp")
            with self.assertRaises(OSError):
                disk.mark_boot_slot_successful("b")
            self.assertFalse(hold.exists())
            save.side_effect = None
            self.assertTrue(disk.mark_boot_slot_successful("b"))
            self.assertTrue(save.call_args.kwargs["verify_only"])
            self.assertFalse(disk.mark_boot_slot_successful("b"))
            self.assertEqual(stages, ["--getro", "--setrw", "--setro", "--getro"] * 3)
            self.assertFalse(hold.exists())

    def test_damage_keeps_hold_across_restart_and_blocks_reboot(self):
        hold = self.folder / "hold"
        with (patch.object(boot_slot, "HOLD_PATH", hold), patch.object(tablet_setup, "RUN", self.folder),
              patch.object(tablet_setup, "_run") as run):
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                with boot_slot.hold_during_write(hold):
                    self.assertTrue(hold.exists())
                    with patch.object(boot_slot, "atomic_write", side_effect=OSError("full")):
                        raise boot_slot.BootSlotDamagedError("failed verification")
            self.assertTrue(hold.exists())
            runtime = tablet_setup.TabletRuntime()
            for mode in ("normal", "fastboot", "macos", "android"):
                with self.assertRaises(boot_slot.BootSlotDamagedError):
                    runtime.reboot(mode)
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                runtime._begin({})
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                tablet_setup.LocalDisk().mark_boot_slot_successful("a")
            run.assert_not_called()

    @unittest.skipUnless(shutil.which("mkfs.fat") and shutil.which("mcopy"), "needs dosfstools/mtools")
    def test_esp_backup_is_readable_without_mutating_committed_image(self):
        parts = _build_boot_lun_image(self.img)
        esp = self.folder / "boot.fat"
        with esp.open("wb") as file:
            file.truncate(8 << 20)
        subprocess.run(["mkfs.fat", esp], check=True, capture_output=True)
        with closing(boot_slot.DirectSectorDisk(self.img, SECTOR)) as disk:
            pair = boot_slot.read_boot_pair(disk, "a", parts["boot_a"], parts["boot_b"])
            boot_slot.save_copies_to_esp_image(esp, pair)
            original = esp.read_bytes()
            boot_slot.save_copies_to_esp_image(esp, pair, verify_only=True)
            self.assertEqual(esp.read_bytes(), original)
            bad = pair[0].with_slot_byte(2, 0x7f)
            with self.assertRaisesRegex(ValueError, "读回校验"):
                boot_slot.save_copies_to_esp_image(esp, (bad, pair[1]), verify_only=True)
            self.assertEqual(esp.read_bytes(), original)

    def test_usb_refuses_reboot_before_ack(self):
        hold = self.folder / "hold"
        hold.touch()
        runtime = Mock()
        out = io.BytesIO()
        with (patch.object(boot_slot, "HOLD_PATH", hold), patch.object(tablet_server, "heartbeat")):
            tablet_server.serve(io.BytesIO(b"I1 reboot fastboot\n"), out, root=self.folder, runtime=runtime)
        self.assertIn(b"END I1 1", out.getvalue())
        runtime.reboot.assert_not_called()

    def test_prelink_exceptions_cannot_hide_payloads(self):
        for path in (prebuilt.PRELINK_PROFILE, "mach.board", "prelink/kits/XnuPrelink/fixtures/bad.json"):
            for raw in (b'\x00com.apple.kec.corecrypto',
                        b'[kernel.prelink]\nroots=["com.apple.kec.corecrypto"]\n',
                        b'[kernel.prelink]\nroots=["com.apple.kec.\\u0063orecrypto"]\n'):
                if path != prebuilt.PRELINK_PROFILE and b"\\u" in raw:
                    continue
                with self.subTest(path=path, raw=raw), self.assertRaises(prebuilt.ComplianceError):
                    prebuilt._scan(io.BytesIO(raw), path, "kernel")

    def test_adb_direct_io_backup_and_persistent_hold(self):
        for slot, poison in (("a", False), ("b", False), ("b", True)):
            with self.subTest(slot=slot, poison=poison):
                parts = _build_boot_lun_image(self.img, slot_a_byte=7 if slot == "a" else 1,
                                             slot_b_byte=2 if slot == "a" else 0x16)
                data = bytearray(self.img.read_bytes())
                transport = host.HostTransport("mock-pad")
                transport.active_slot = slot
                transport.require_recovery = Mock()
                transport._boot_mapping = lambda name: (("sdb", SECTOR, 128), parts[name])
                writes, remote = [], []

                def shell(cmd, **kwargs):
                    if cmd.startswith("mkdir "):
                        remote.append(cmd)
                    elif cmd.startswith("rmdir "):
                        remote.pop()
                    elif cmd.startswith("dd "):
                        fields = dict(x.split("=") for x in cmd.split()[1:])
                        count = int(fields["count"])
                        if "if" in fields and fields["if"] != "/dev/null":
                            self.assertEqual(fields["iflag"], "direct")
                            start = int(fields["skip"]) * SECTOR
                            return bytes(data[start:start + count * SECTOR])
                        self.assertEqual((fields["iflag"], fields["oflag"]), ("fullblock", "direct"))
                        if count:
                            self.assertTrue(remote)
                            lba = int(fields["seek"])
                            writes.append(lba)
                            corrupt = poison and 1 in writes
                            data[lba * SECTOR:(lba + 1) * SECTOR] = bytes(SECTOR) if corrupt else kwargs["input"]

                transport._shell = shell
                dst = self.folder / "backup"
                if poison:
                    with self.assertRaises(boot_slot.BootSlotDamagedError):
                        transport.mark_boot_slot_successful(slot, backup_dir=dst)
                    self.assertTrue((dst / "boot-lun-gpt/installer-hold").exists())
                    self.assertTrue(remote)
                    with self.assertRaises(boot_slot.BootSlotDamagedError):
                        transport.switch("android", False)
                    self.assertEqual(writes, [126, 127, 2, 1, 2, 1])
                else:
                    self.assertTrue(transport.mark_boot_slot_successful(slot, backup_dir=dst))
                    self.assertFalse(remote)
                    self.assertEqual(writes, [126, 127, 2, 1])
                    self.assertEqual(data[2 * SECTOR + (parts["boot_" + slot][0]-1) * 128 + 54],
                                     0x7F if slot == "a" else 0x7E)
                self.assertEqual(len(list((dst / "boot-lun-gpt").glob("sector-*.bin"))), 4)


class UpstreamAndPortableAdaptationsTests(unittest.TestCase):
    def test_model_and_soc_must_not_be_inferred_from_installer_template(self):
        fields = {"model": "OnePlus Pad Pro", "compatible": "oneplus,caihong\0qcom,sm8650\0"}
        with (patch.object(tablet_setup, "_read", side_effect=lambda p: fields.get(p.name, "")),
              patch.object(tablet_setup, "inspect_tablet_ota_snapshot_detailed", return_value=(False, False, ""))):
            for raw in ("", "oplusboot.prjname=23926"):
                fields["abl-cmdline"] = raw
                self.assertFalse(tablet_setup.device_info()["model"])
            for model in ("OPD2403", "OPD2404"):
                fields["abl-cmdline"] = f"androidboot.model={model} oplusboot.prjname=23926"
                self.assertEqual(tablet_setup.device_info()["model"], model)
            for conflict in ("oplusboot.prjname=99999", "androidboot.model=OPD2413",
                             "androidboot.model=OPD2404 androidboot.model=OPD2403",
                             "androidboot.model=OPD2403 androidboot.soc_model=SM8550"):
                fields["abl-cmdline"] = conflict
                with self.assertRaises(ValueError):
                    tablet_setup.device_info()
        with self.assertRaises(ValueError):
            baseline.android_hardware({"ro.product.model": "OPD2404", "ro.product.vendor.model": "OPD2403"})
        with self.assertRaises(ValueError):
            baseline.android_hardware({"ro.product.model": "OPD2404", "ro.soc.model": "SM8550"})

    def test_panel_selection_uses_abl_and_checks_ubwc_when_present(self):
        base = "msm_drm.dsi_display0=qcom," + device_firmware.PANEL_NAME + ":PanelID-0x00488000:"
        device_firmware.verify_panel_selection(base)
        with self.assertRaisesRegex(ValueError, "NT36532"):
            device_firmware.verify_panel_selection(base.replace("csot", "other"))
        for prop, value in (("ddr_device_type", 7), ("qcom,sde-ubwc-swizzle", 5),
                            ("qcom,sde-ubwc-version", 0x40030002), ("qcom,sde-highest-bank-bit", 3)):
            path = "memory" if prop == "ddr_device_type" else "soc/qcom,mdss_mdp@ae00000"
            with self.subTest(prop=prop), self.assertRaisesRegex(ValueError, "UBWC|DDR"):
                device_firmware.verify_display_profile(_make_fdt([(path, {prop: struct.pack(">I", value)})]))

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
        self.assertIn("/var/db/dslocal/nodes/Default/users", job["WatchPaths"])
        self.assertGreater(job["ThrottleInterval"], 0)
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
