# SPDX-License-Identifier: BSD-2-Clause-Patent
"""内存传输模拟整套安装、更新、恢复和断电续跑。"""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import boot_guard, executor as e, host, layout
from installer.state import InstallState, sha256
if __package__:
    from .test_boot_hook_and_guard import stage_files, stock_boot
else:
    from test_boot_hook_and_guard import stage_files, stock_boot
from tools import boot_hook


class MemoryDevice:
    def __init__(self):
        self.info = dict(serial="synthetic-usb", model="OPD2404", current_slot="a",
                         ram_gib=12, total_sectors=60_817_408, sector_size=4096,
                         unlocked=True, battery_percent=30, charging=False, mode="recovery")
        self.raw = layout.build_synthetic_gpt()
        self.parts = dict(boot_a=stock_boot(), init_boot_a=b"ANDROID!", vendor_boot_a=b"VNDRBOOT")
        self.events = []
        self.trial = True
        self.interrupt = None
        self.mismatch = False

    def query(self):
        return self.info.copy()

    def mark_boot_slot_successful(self, slot, *, backup_dir):
        if slot != self.info["current_slot"]:
            raise ValueError("模拟设备槽位已改变")
        return False  # Synthetic LUN starts in a verified successful state.

    def verify_boot_success(self, slot):
        if slot != self.info["current_slot"]:
            raise ValueError("模拟设备槽位已改变")

    def require_recovery(self):
        if self.info["mode"] != "recovery":
            raise ValueError("需要 Recovery")

    def read_gpt(self):
        return self.raw

    def write_gpt(self, primary, backup):
        self.events.append("GPT")
        self.raw = self.raw[0], backup
        if self.interrupt == "GPT":
            raise InterruptedError()
        self.raw = primary, backup

    def refresh(self, gpt):
        if layout.detect_layout(gpt) == "installed_v2" and "unixnu-boot" not in self.parts:
            self.parts.update({"unixnu-root": b"0000", "unixnu-data": b"0000",
                               "unixnu-boot": b"0000", "macos_nvram": bytes(8 << 20)})

    def partition_size(self, name):
        if name == "userdata":
            return layout.parse_gpt(*self.raw, self.info["total_sectors"]).userdata.size_bytes
        return len(self.parts[name])

    def read_partition(self, name):
        return self.parts[name]

    def write_partition(self, name, path):
        self.events.append(name)
        if name == self.interrupt:
            raise InterruptedError()
        self.parts[name] = path.read_bytes()

    def digest(self, name, size):
        if name == "boot_a" and self.mismatch and self.events[-1:] == [name]:
            self.mismatch = False
            return "corrupt"
        return sha256(self.parts[name][:size])

    def dump_esp(self, path):
        self.events.append("backup_esp")
        path.write_bytes(self.parts["unixnu-boot"])

    def erase(self, name):
        self.events.append("erase " + name)

    def shrink(self, before, new_size):
        if before.userdata.size_bytes <= new_size:
            raise ValueError("缩容大小无效")
        self.events.append("shrink")

    def trial_boot(self, image):
        self.events.append("trial")
        return self.trial and boot_hook.inspect_boot(image.read_bytes())["hooked"]

    def switch(self, target, no_reboot):
        self.events.append((target, no_reboot))


class Transactions(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.t = MemoryDevice()
        self.original = self.t.parts["boot_a"]
        self.raw = self.t.raw
        self.work = self.base / "work"
        self.backup = self.work / "backup"
        stage, uefi = stage_files(self.base)
        self.opts = dict(work=self.work, execute=True, erase_userdata=True,
                         stage0=stage, uefi=uefi, boot_mode="stage0")
        for key in ("root_image", "data_image", "esp_image"):
            path = self.base / key
            path.write_bytes(key[:4].encode())
            self.opts[key] = path
        self.enterContext(patch.object(e, "prepare_esp", self.prepare))

    def prepare(self, source, output, *, previous=None, backup=None):
        if previous:
            self.assertEqual(previous.read_bytes(), self.t.parts["unixnu-boot"])
            self.t.events.append("EFI/PREV/")
        else:
            self.assertTrue((backup / "manifest.json").is_file())
        output.write_bytes(source.read_bytes())

    def install(self, **kwargs):
        return e.cmd_install(self.t, {**self.opts, **kwargs})

    def restore(self, **kwargs):
        return e.cmd_restore_android(self.t, dict(self.opts, backup=self.backup) | kwargs)

    def test_only_exact_stock_to_v2_secondary_can_locate_recovery_esp(self):
        stock = e._parse(self.t.info, self.raw)
        self.install()
        installed = e._parse(self.t.info, self.t.read_gpt())
        self.assertEqual(layout.interrupted_install_tables(stock.primary, installed.backup,
                                                          stock.total_sectors), (stock, installed))
        bad = bytearray(installed.backup)
        bad[-layout.SECTOR + 16] ^= 1
        for primary, secondary in (e._raw(stock), e._raw(installed), (stock.primary, bad),
                                   (installed.primary, stock.backup)):
            with self.assertRaises(ValueError):
                layout.interrupted_install_tables(primary, secondary, stock.total_sectors)


    def test_resume_only_the_recorded_secondary_gpt(self):
        from installer import tablet_setup as setup
        target = e._parse(self.t.info, self.t.read_gpt())
        self.install()
        before = e._parse(self.t.info, self.t.read_gpt())
        info = dict(self.t.info, ota_snapshot_unknown=True, ota_unknown_reason="metadata_blank")
        record = setup._restore_receipt(before, target, info, info["current_slot"], "manifest")
        mixed = (before.primary, target.backup)
        self.assertEqual(e._raw(setup._interrupted_restore(info, mixed, record)), e._raw(before))
        for change in ({"serial": "another"}, {"ota_unknown_reason": "probe_failed"}, {"ota_snapshot_pending": True}):
            with self.assertRaises(ValueError):
                setup._interrupted_restore(info | change, mixed, record)
        for raw in (e._raw(before), e._raw(target)):
            with self.assertRaises(ValueError):
                setup._interrupted_restore(info, raw, record)

    def test_blank_metadata_restore_without_old_workdir(self):
        self.install()
        self.t.events.clear()
        self.t.info.update(ota_snapshot_unknown=True, ota_unknown_reason="metadata_blank")
        self.restore(work=self.base / "after-reboot")
        self.assertEqual(self.t.raw, self.raw)
        self.assertEqual(self.t.events[-2:], ["erase userdata", "erase metadata"])

    def test_restore_rechecks_unknown_reason_before_first_write(self):
        self.install()
        self.t.events.clear()
        blank = dict(self.t.info, ota_snapshot_unknown=True, ota_unknown_reason="metadata_blank")
        unreadable = dict(blank, ota_unknown_reason="probe_failed")
        with patch.object(self.t, "query", side_effect=[blank, unreadable]):
            with self.assertRaisesRegex(ValueError, "BLOCKED_OTA_UNKNOWN"):
                self.restore(work=self.base / "after-reboot")
        self.assertFalse(self.t.events)

    def test_esp_write_failure_prevents_discard(self):
        self.t.interrupt = "unixnu-boot"
        with self.assertRaises(InterruptedError):
            self.install()
        self.assertNotIn("erase userdata", self.t.events)
        self.assertNotIn("erase metadata", self.t.events)

    def test_preview_and_gates(self):
        self.install(execute=False, erase_userdata=False)
        self.assertFalse(self.work.exists())
        with self.assertRaises(ValueError):
            self.install(erase_userdata=False)
        for percent, charging in ((29, False), (14, True)):
            self.t.info.update(battery_percent=percent, charging=charging)
            with self.assertRaises(ValueError):
                self.install()
        self.assertEqual(self.t.events, [])

    def test_install_automatic_unhook_and_restore(self):
        source = self.base / "stock.img"
        source.write_bytes(self.original)
        self.t.parts["boot_a"] = boot_hook.hook_boot_image(
            stage0_path=self.opts["stage0"], uefi_path=self.opts["uefi"], android_path=source,
            boot_bytes=len(self.original))
        self.install()
        self.assertEqual(self.t.events, ["GPT", "unixnu-boot", "macos_nvram", "erase userdata",
                                         "erase metadata", "unixnu-root", "unixnu-data", "trial", "boot_a"])
        self.assertEqual((self.backup / "boot_a.img").read_bytes(), self.original)
        self.assertEqual(boot_guard.load(self.t.parts["macos_nvram"]), boot_guard.BootGuard(sequence=1, slot=0))
        self.t.events.clear()
        self.restore(execute=False)
        with self.assertRaises(ValueError):
            self.restore(erase_userdata=False)
        self.assertFalse(self.t.events)
        self.restore()
        self.assertEqual(self.t.events, ["init_boot_a", "vendor_boot_a", "boot_a", "GPT",
                                         "erase userdata", "erase metadata"])
        self.assertEqual(self.t.raw, self.raw)
        self.t.events.clear()
        self.restore()
        self.assertFalse(self.t.events)
        self.assertEqual(self.t.parts["boot_a"], self.original)

    def test_standalone_requires_stock(self):
        self.t.parts["boot_a"] = boot_hook.hook_boot_image(
            stage0_path=self.opts["stage0"], uefi_path=self.opts["uefi"], boot_bytes=len(self.original))
        with self.assertRaisesRegex(ValueError, "stock-boot-backup"):
            self.install()
        self.assertFalse((self.backup / "manifest.json").exists())
        self.assertFalse(self.t.events)
        stock = self.base / "saved.img"
        stock.write_bytes(self.original)
        self.install(stock_boot_backup=stock)
        self.assertEqual((self.backup / "boot_a.img").read_bytes(), self.original)

    def test_trial_failure_and_resume(self):
        self.t.trial = False
        with self.assertRaisesRegex(ValueError, "试启动"):
            self.install()
        self.assertNotIn("boot_a", self.t.events)
        self.assertEqual(self.t.parts["boot_a"], self.original)
        self.assertNotIn("trial_boot", InstallState.load(self.work).completed_steps)
        self.t.trial = True
        self.install()
        self.assertEqual(self.t.events[-3:], ["trial", "trial", "boot_a"])
        self.assertEqual(self.t.events.count("GPT"), 1)

    def test_resume_shrink_and_tethered(self):
        self.t.info.update(charging=True, battery_percent=15)
        opts = dict(erase_userdata=False, keep_android_data=True, boot_mode="tethered")
        self.t.interrupt = "unixnu-data"
        with self.assertRaises(InterruptedError):
            self.install(**opts)
        manifest = self.backup / "manifest.json"
        before = manifest.stat().st_mtime_ns
        self.t.interrupt = None
        with self.assertRaises(ValueError):
            self.install(android_gib=70, **opts)
        self.install(**opts)
        self.assertEqual(manifest.stat().st_mtime_ns, before)
        self.assertEqual(self.t.events, ["shrink", "GPT", "unixnu-boot", "macos_nvram",
                                         "unixnu-root", "unixnu-data", "unixnu-data"])

    def test_power_loss_between_gpt_copies(self):
        self.t.interrupt = "GPT"
        with self.assertRaises(InterruptedError):
            self.install()
        self.t.interrupt = None
        self.install()
        self.assertEqual(self.t.events.count("erase userdata"), 1)
        self.assertEqual(self.t.events.count("GPT"), 2)
        self.assertEqual(self.t.events[-1], "boot_a")

    def test_manifest_never_replaced(self):
        self.backup.mkdir(parents=True)
        path = self.backup / "manifest.json"
        path.write_bytes(b'{"serial":"different"}')
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(path.read_bytes(), b'{"serial":"different"}')
        self.assertEqual(self.t.events, [])

    def test_restore_rechecks_stock_boot_and_current_version_even_in_preview(self):
        self.install()
        self.t.events.clear()
        self.t.info.update(android_api=35, os_version="15")
        for execute in (False, True):
            with self.assertRaisesRegex(ValueError, "版本"):
                self.restore(execute=execute)
        self.t.info.update(android_api=36, os_version="16")
        self.t.parts["boot_a"] = self.original[:-1] + bytes([self.original[-1] ^ 1])
        with self.assertRaises(ValueError):
            self.restore()
        self.assertEqual(self.t.events, [])

    def test_ctrl_c_restores_partial_esp_and_stale_completion_never_writes(self):
        self.install()
        saved = self.t.parts["unixnu-boot"]
        self.opts["esp_image"].write_bytes(b"new!")
        write = self.t.write_partition
        writes = []

        def partial(name, path):
            writes.append(name)
            if writes == ["unixnu-boot"]:
                self.t.parts[name] = path.read_bytes()[:2] + saved[2:]
                raise KeyboardInterrupt
            return write(name, path)

        with patch.object(self.t, "write_partition", partial), self.assertRaises(KeyboardInterrupt):
            e.cmd_update(self.t, self.opts)
        self.assertEqual(self.t.parts["unixnu-boot"], saved)
        e.cmd_update(self.t, self.opts)
        self.t.events.clear()
        self.t.parts["unixnu-boot"] = b"????"
        with self.assertRaisesRegex(ValueError, "历史记录"):
            e.cmd_update(self.t, self.opts)
        self.assertEqual(self.t.events, [])

    def test_confirm_after_slot_commit_on_full_journal(self):
        self.install()
        self.opts["esp_image"].write_bytes(b"new!")
        self.opts["stage0"].write_bytes(b"ABCD" + self.opts["stage0"].read_bytes()[4:])
        opts = dict(self.opts, update_boot=True)
        calls = []
        def mark(slot, **kwargs):
            calls.append(slot)
            return True

        self.t.mark_boot_slot_successful = mark
        save = e.InstallState.save

        def interrupted(state, folder):
            if "complete" in state.completed_steps:
                raise OSError("journal full")
            save(state, folder)

        with patch.object(e.InstallState, "save", interrupted), self.assertRaises(e.UpdateRollbackError):
            e.cmd_update(self.t, opts)
        self.assertEqual(self.t.parts["unixnu-boot"], b"new!")
        committed = self.t.parts.copy()
        self.t.events.clear()
        e.cmd_update(self.t, opts)
        self.assertEqual(calls, ["a", "a"])
        self.assertEqual(self.t.parts, committed)
        self.assertEqual(self.t.events, [])

    def test_matching_tables_do_not_prove_boot_commit(self):
        self.install()
        table = e._parse(self.t.info, self.t.raw)
        hooked = self.t.parts["boot_a"]
        manifest = (self.backup / "manifest.json").read_bytes()
        record = dict(format="opd2404-install-gpt-v2", action="install", serial=self.t.info["serial"],
                      disk_guid=table.disk_guid, slot="a", planned_gpt=e._gpt_hash(table),
                      keep_android_data=False, commit_boot_sha256=sha256(hooked),
                      files={"manifest.json": {"sha256": sha256(manifest)},
                             "boot_a.img": {"sha256": sha256(self.original)}})

        def copy(args, **kwargs):
            dest = args[-1]
            dest.write_bytes(manifest if dest.name == "manifest.json" else json.dumps(record).encode())

        def size(name):
            return len(hooked) if name == "boot_a" else table.by_name(name).size_bytes

        with patch.object(subprocess, "check_output", return_value=b"manifest.json\ninstall.json\n"), \
             patch.object(subprocess, "run", side_effect=copy), patch.object(self.t, "partition_size", size):
            for keep in (True, False):
                record["keep_android_data"] = keep
                self.t.parts["boot_a"] = self.original
                with self.assertRaises(ValueError):
                    e.require_install_commit(self.base, self.t, table, self.t.info)
                self.t.parts["boot_a"] = hooked
                e.require_install_commit(self.base, self.t, table, self.t.info)

    def test_reconnected_partial_update_requires_exact_provenance(self):
        part = "macos_nvram"
        sector = layout.SECTOR
        before, after = self.base / "old", self.base / "new"
        before.write_bytes(b"A" * (4 * sector))
        after.write_bytes(b"B" * (4 * sector))

        def verify(raw, writing=True, restoring=False):
            self.t.update_blocks = lambda name, size: (raw[:sector], raw[sector:])
            e._verify_interrupted_write(self.t, part, before, after, sha256(raw),
                                        writing=writing, restoring=restoring)

        verify(b"B" * (sector + 23) + b"A" * (3 * sector - 23))
        verify((b"A" * sector + b"B" * (2 * sector) + b"A" * sector), restoring=True)
        verify(b"A" * sector + b"B" * (3 * sector), writing=False, restoring=True)
        with self.assertRaises(ValueError):
            verify(b"B" * sector + b"A" * sector + b"B" * (2 * sector))
        with self.assertRaises(ValueError):
            verify(b"B" * sector + b"?" + b"A" * (3 * sector - 1))

    def test_reconnect_after_interruption_inside_active_boot(self):
        self.install()
        self.opts["esp_image"].write_bytes(b"new!")
        opts = dict(self.opts, update_boot=True)
        # A partial hook has no valid Android header of its own.
        self.t.parts["boot_a"] = self.original
        original = self.t.parts.copy()
        write = self.t.write_partition
        query = self.t.query
        self.t.update_blocks = lambda name, size: [self.t.parts[name]]

        def disconnected():
            raise ConnectionError("USB disconnected")

        def partial(name, path):
            if name != "boot_a":
                return write(name, path)
            cut = layout.SECTOR + 17
            self.t.parts[name] = path.read_bytes()[:cut] + original[name][cut:]
            self.t.query = disconnected
            raise OSError("short boot write")

        with patch.object(self.t, "write_partition", partial), self.assertRaises(e.UpdateRollbackError):
            e.cmd_update(self.t, opts)
        self.t.query = query
        self.t.events.clear()
        live = self.t.parts["boot_a"]
        self.t.parts["boot_a"] = live[:-1] + b"?"
        with self.assertRaisesRegex(ValueError, "事务外数据"):
            e.cmd_update(self.t, opts)
        self.assertEqual(self.t.events, [])
        self.t.parts["boot_a"] = live
        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            e.cmd_update(self.t, opts)
        self.assertEqual(self.t.parts, original)

    def test_update_rollback(self):
        self.install()
        self.t.events.clear()
        self.t.parts["macos_nvram"] = boot_guard.encode(boot_guard.BootGuard(macos=2)).ljust(8 << 20, b"\0")
        before = self.t.parts.copy()
        self.opts["stage0"].write_bytes(b"ABCD" + self.opts["stage0"].read_bytes()[4:])
        self.opts["esp_image"].write_bytes(b"new!")
        opts = dict(self.opts, update_boot_a=True)
        e.cmd_update(self.t, dict(opts, execute=False))
        self.assertFalse(self.t.events)
        self.t.mismatch = True
        with self.assertRaisesRegex(ValueError, "回读"):
            e.cmd_update(self.t, opts)
        self.assertEqual(self.t.events, ["backup_esp", "EFI/PREV/", "unixnu-boot", "macos_nvram",
                                         "boot_a", "boot_a", "macos_nvram", "unixnu-boot"])
        self.assertEqual(self.t.parts["macos_nvram"], before["macos_nvram"])
        self.assertEqual(self.t.parts["unixnu-boot"], before["unixnu-boot"])
        self.assertEqual(self.t.parts["boot_a"], before["boot_a"])
        e.cmd_update(self.t, opts)
        self.assertNotEqual(self.t.parts["boot_a"], before["boot_a"])
        self.assertEqual(self.t.events.count("backup_esp"), 1)
        for name in ("unixnu-root", "unixnu-data", "userdata"):
            self.assertNotIn(name, self.t.events)

    def test_restore_mismatch_and_damaged_backup(self):
        self.install()
        self.t.events.clear()
        path = self.backup / "manifest.json"
        manifest = json.loads(path.read_bytes())
        for field in ("serial", "disk_guid"):
            path.write_bytes(json.dumps(manifest | {field: "different"}).encode())
            with self.assertRaisesRegex(ValueError, "GUID"):
                self.restore()
        path.write_bytes(json.dumps(manifest).encode())
        (self.backup / "init_boot_a.img").write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "摘要"):
            self.restore()
        self.assertFalse(self.t.events)

    def test_inspect_and_switch(self):
        self.assertEqual(e.cmd_inspect(self.t)["layout"], "stock")
        self.assertTrue(e.cmd_baseline_check(self.t).ready)
        e.cmd_switch(self.t, "menu", True)
        self.assertEqual(self.t.events, [("menu", True)])


class HostAdapterTest(unittest.TestCase):
    def test_serial_and_fastboot_inspection(self):
        response = b"""(bootloader) product: OPD2404
(bootloader) current-slot: a
(bootloader) unlocked: yes
(bootloader) partition-size:unixnu-boot: 0x40000000
(bootloader) partition-size:unixnu-root: 0x440000000
(bootloader) partition-size:unixnu-data: 0x800000000
(bootloader) partition-size:macos_nvram: 0x800000
"""
        with patch.object(host.pad_device_identity, "resolve_serial", return_value="synthetic-usb"), \
                patch.object(host.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            run.side_effect = [subprocess.CalledProcessError(1, ["adb"]),
                               subprocess.CompletedProcess([], 0, b"", response),
                               subprocess.CompletedProcess([], 1, b"", b"")]
            state = e.cmd_inspect(e.HostTransport())
            self.assertEqual(state["layout"], "installed_v2")
            self.assertEqual(state["current_slot"], "a")
            self.assertIsNone(state["guard"])
            for call in run.call_args_list:
                self.assertEqual(call.args[0][1:3], ["-s", "synthetic-usb"])
                self.assertNotIn("flash", call.args[0])

    def test_backup_region_verified_before_primary(self):
        t = e.HostTransport("synthetic-usb")
        t.total = 60_817_408
        with patch.object(t, "require_recovery"), patch.object(t, "_text", return_value=""), \
                patch.object(t, "_shell") as shell, patch.object(t, "_region", return_value=b"bad"):
            primary, backup = layout.build_synthetic_gpt()
            with self.assertRaisesRegex(RuntimeError, "回读"):
                t.write_gpt(primary, backup)
            shell.assert_called_once()
            self.assertEqual(shell.call_args.kwargs["input"], backup)

    def test_esp_previous_directory_is_staged(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            old, new, staged = (folder / n for n in ("old.img", "new.img", "out.img"))
            old.write_bytes(b"old")
            new.write_bytes(b"new")
            copies = []

            def run(argv, **kwargs):
                if argv[0] == "mcopy" and argv[2] == str(old):
                    efi = Path(argv[-1]) / "EFI"
                    (efi / "PREV").mkdir(parents=True)
                    (efi / "BOOT.BIN").write_bytes(b"old")
                elif argv[0] == "mcopy":
                    self.assertFalse((Path(argv[-2]) / "PREV").exists())
                    copies.append((argv[-1], (Path(argv[-2]) / "BOOT.BIN").read_bytes()))
                return subprocess.CompletedProcess(argv, int(argv[-1] == "::/EFI/PREV" and argv[0] == "mdir"))

            with patch.object(host, "_fat32"), patch.object(host.subprocess, "run", side_effect=run):
                host.prepare_esp(new, staged, previous=old)
            self.assertEqual(copies, [("::/EFI/PREV", b"old")])
            self.assertEqual(staged.read_bytes(), b"new")


if __name__ == "__main__":
    unittest.main()
