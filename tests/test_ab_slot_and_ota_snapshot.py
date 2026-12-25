# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Synthetic A/B devices and Virtual A/B metadata. No physical device access."""

from contextlib import ExitStack, nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from installer import assemble, baseline, executor as e, host, tablet_setup as tablet
from installer.wizard_controller import WizardController
from scripts import pad_install as cli
from tests.test_boot_hook_and_guard import stage_files
from tests.test_installer_transactions import MemoryDevice
from tools import boot_hook


class SlotPolicy(unittest.TestCase):
    def test_names_and_manifests(self):
        self.assertEqual(e.TRIPLET, e.TRIPLET_A)
        self.assertEqual(e.BOOT_FILES, e.slot_boot_files("a"))
        self.assertEqual(e.ALL_BOOT_PARTITIONS, e.TRIPLET_A + e.TRIPLET_B)
        for slot in ("a", "b"):
            for value in (slot, slot.upper(), "_" + slot, f"  _{slot.upper()}  "):
                self.assertEqual(baseline.normalize_slot(value), slot)
                self.assertEqual(e.slot_triplet(value), (f"init_boot_{slot}", f"vendor_boot_{slot}", f"boot_{slot}"))
                self.assertEqual(e.slot_boot_partition(value), f"boot_{slot}")
                self.assertEqual(e.manifest_slot({"slot": value}), slot)
            self.assertEqual(e.manifest_slot({"sha256": {f"boot_{slot}.img": "hash"}}), slot)
        for invalid in ("c", "", "__b", None, 1, "a/b"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "无效的活动槽位"):
                e.manifest_slot({"slot": invalid, "sha256": {"boot_a.img": "old"}})
            with self.assertRaises(ValueError):
                e.slot_triplet(invalid)
        with self.assertRaisesRegex(ValueError, "备份清单缺少槽位信息"):
            e.manifest_slot({"sha256": {"init_boot_b.img": "hash"}})

    def test_snapshot_signals(self):
        detect = baseline.detect_ota_snapshot_state
        self.assertFalse(detect())
        for name in ("system_b-cow", "product-cow-img", "cow"):
            self.assertTrue(detect(mapper_entries=["control", name]))
        for target in ("snapshot", "snapshot-merge", "snapuserd"):
            self.assertTrue(detect(dm_statuses=[f"0 1234 {target} 1/2"]))
        for state in ("MERGING", "state=unverified", "Initiated", "snapshotted", "system-cow", "merge_pending"):
            self.assertTrue(detect(ota_state_text=state))
        self.assertTrue(detect(snapshot_files=[".hidden", "system_b"]))
        for state in ("", " NONE ", "merged", "Cancelled", "0", "false"):
            self.assertFalse(detect(merge_state_prop=state, ota_state_text=state, snapshot_files=[".", "..", ".tmp"],
                                    mapper_entries=["control", "system_b", "cowboy"], dm_statuses=["0 128 linear"]))
        self.assertTrue(detect(merge_state_prop=" Unknown "))

    def test_android_verified_cow_and_services(self):
        pending = baseline.android_ota_snapshot_pending
        self.assertTrue(pending({}, "system_b-cow"))
        self.assertFalse(pending({}, "system_b-cow", root_verified=True, active_cow_entries=[]))
        for key in ("init.svc.snapuserd", "init.svc.snapuserd_proxy"):
            self.assertTrue(pending({key: "running"}, root_verified=True))
            self.assertFalse(pending({key: "stopped"}))
        for key in ("ro.virtual_ab.merge_state", "sys.snapshot.merge_state"):
            self.assertTrue(pending({key: "merging"}, root_verified=True))
        for kwargs in (dict(active_cow_entries=["system_b-cow"]), dict(snapshot_files=["system_b"]),
                       dict(ota_state_text="merge_pending")):
            self.assertTrue(pending({}, root_verified=True, **kwargs))

    def test_baseline_and_flash_plan(self):
        info = MemoryDevice().query()
        for slot in ("a", "_A", "b", "_b"):
            self.assertTrue(baseline.evaluate_baseline_and_downgrade(dict(info, current_slot=slot)).ready)
            result = baseline.evaluate_baseline_and_downgrade(dict(info, current_slot=slot, ota_snapshot_pending=True))
            self.assertEqual(result.status, "BLOCKED_OTA_SNAPSHOT")
            self.assertIn("Android 桌面", result.message)
        for slot in ("", "unknown", None):
            result = baseline.evaluate_baseline_and_downgrade(dict(info, current_slot=slot))
            self.assertEqual(result.status, "BLOCKED_SLOT")
        pkg = baseline.PackageInspection(("boot", "vendor_boot_b", "init_boot_a", "system"))
        self.assertEqual(baseline.generate_safe_fastboot_plan(pkg, slot="b"),
                         [["fastboot", "flash", "vendor_boot_b", "vendor_boot_b.img"],
                          ["fastboot", "flash", "boot_b", "boot.img"], ["fastboot", "reboot", "fastboot"],
                          ["fastboot", "flash", "system_b", "system.img"]])
        with self.assertRaises(ValueError):
            baseline.generate_safe_fastboot_plan(pkg, "x")


class DualSlotDevice(MemoryDevice):
    def __init__(self):
        super().__init__()
        self.info["current_slot"] = "b"
        self.parts.update(boot_b=self.parts["boot_a"], init_boot_b=b"ANDROID!B", vendor_boot_b=b"VNDRBOOTB")
        self.node = Mock()

    def digest(self, name, size):
        if name == "boot_b" and self.mismatch:
            self.mismatch = False
            return "bad"
        return super().digest(name, size)


class SlotTransactions(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.disk = DualSlotDevice()
        self.original = self.disk.parts.copy()
        self.raw = self.disk.raw
        self.backup = self.base / "work/backup"
        self.manifest = self.backup / "manifest.json"
        stage, uefi = stage_files(self.base)
        self.opts = dict(work=self.base / "work", execute=True, erase_userdata=True, stage0=stage, uefi=uefi)
        for key in ("root_image", "data_image", "esp_image"):
            self.opts[key] = self.base / key
            self.opts[key].write_bytes(b"test")
        self.enterContext(patch.object(e, "prepare_esp", lambda src, dest, **kw: shutil.copyfile(src, dest)))

    def test_install_restore_b(self):
        e.cmd_install(self.disk, dict(self.opts, execute=False))
        self.assertIn("跟随 B 槽 boot_b", self.output.getvalue())
        self.assertFalse(self.disk.events)
        state = e.cmd_install(self.disk, self.opts)
        self.assertIn("commit_boot_b", state.completed_steps)
        manifest = json.loads(self.manifest.read_bytes())
        self.assertEqual(manifest["slot"], "b")
        self.assertEqual(set(manifest["sha256"]), set(e.GPT_FILES + e.slot_boot_files("b")))
        for name in e.TRIPLET_B:
            self.assertEqual((self.backup / (name + ".img")).read_bytes(), self.original[name])
        self.assertTrue(boot_hook.inspect_boot(self.disk.parts["boot_b"])["hooked"])
        self.assertEqual(e._stock(self.disk.parts["boot_b"]), self.original["boot_b"])
        self.assertFalse(set(e.TRIPLET_A).intersection(self.disk.events))
        self.disk.events.clear()
        e.cmd_restore_android(self.disk, dict(self.opts, backup=self.backup))
        self.assertEqual(self.disk.events, [*e.TRIPLET_B, "GPT", "erase userdata", "erase metadata"])
        self.assertEqual(self.disk.raw, self.raw)
        for name in e.ALL_BOOT_PARTITIONS:
            self.assertEqual(self.disk.parts[name], self.original[name])

    def test_install_rollback_resume_and_slot_change(self):
        self.disk.mismatch = True
        with self.assertRaisesRegex(ValueError, "回读"):
            e.cmd_install(self.disk, self.opts)
        self.assertEqual(self.disk.events[-2:], ["boot_b", "boot_b"])
        self.assertEqual(self.disk.parts["boot_b"], self.original["boot_b"])
        self.disk.events.clear()
        self.disk.info["current_slot"] = "a"
        with self.assertRaisesRegex(ValueError, "槽位"):
            e.cmd_install(self.disk, self.opts)
        self.assertFalse(self.disk.events)
        self.disk.info["current_slot"] = "b"
        e.cmd_install(self.disk, self.opts)
        self.assertEqual(self.disk.events, ["boot_b"])

    def test_trial_slot_change_stops_commit(self):
        def trial(_):
            self.disk.info["current_slot"] = "a"
            return True

        self.disk.trial_boot = trial
        with self.assertRaisesRegex(ValueError, "活动槽位已改变"):
            e.cmd_install(self.disk, self.opts)
        self.assertFalse(set(e.ALL_BOOT_PARTITIONS).intersection(self.disk.events))

    def test_update_rollback_and_retry(self):
        e.cmd_install(self.disk, self.opts)
        self.disk.events.clear()
        old = self.disk.parts["boot_b"]
        stage = self.opts["stage0"]
        stage.write_bytes(b"ABCD" + stage.read_bytes()[4:])
        self.disk.mismatch = True
        opts = dict(self.opts, update_boot=True)
        with self.assertRaisesRegex(ValueError, "回读"):
            e.cmd_update(self.disk, opts)
        self.assertEqual(self.disk.events[-2:], ["boot_b", "boot_b"])
        self.assertEqual(self.disk.parts["boot_b"], old)
        state = e.cmd_update(self.disk, opts)
        self.assertIn("commit_boot_b", state.completed_steps)
        self.assertNotEqual(self.disk.parts["boot_b"], old)
        self.assertEqual(e._stock(self.disk.parts["boot_b"]), self.original["boot_b"])
        self.assertNotIn("boot_a", self.disk.events)

    def test_cross_slot_update_and_restore_refused_before_writes(self):
        e.cmd_install(self.disk, self.opts)
        self.disk.events.clear()
        self.disk.info["current_slot"] = "a"
        for command, options in ((e.cmd_update, {}), (e.cmd_update, dict(backup=self.backup)),
                                 (e.cmd_restore_android, dict(backup=self.backup))):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, "A .*B 槽不一致"):
                command(self.disk, dict(self.opts, update_boot=True, **options))
        self.assertFalse(self.disk.events)

    def test_reuse_backup_and_validate_headers(self):
        info = self.disk.query()
        table = e._parse(info, self.raw)
        e._backup(self.disk, self.backup, info, table, None)
        e._backup(self.disk, self.backup, info, table, None)
        with self.assertRaisesRegex(ValueError, "不一致"):
            e._backup(self.disk, self.backup, dict(info, current_slot="a"), table, None)
        self.disk.parts["vendor_boot_b"] = b"badmagic!"
        with self.assertRaisesRegex(ValueError, "固件不同"):
            e._backup(self.disk, self.backup, info, table, None)
        manifest = json.loads(self.manifest.read_bytes())
        (self.backup / "vendor_boot_b.img").write_bytes(b"badmagic!")
        manifest["sha256"]["vendor_boot_b.img"] = e.sha256(b"badmagic!")
        self.manifest.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "启动头"):
            e._verify_backup(self.disk, self.backup, info, table)

    def test_restore_legacy_a(self):
        self.disk.info["current_slot"] = "a"
        e.cmd_install(self.disk, self.opts)
        manifest = json.loads(self.manifest.read_bytes())
        del manifest["slot"]
        self.manifest.write_text(json.dumps(manifest))
        self.disk.events.clear()
        e.cmd_restore_android(self.disk, dict(self.opts, backup=self.backup))
        self.assertEqual(self.disk.events, [*e.TRIPLET_A, "GPT", "erase userdata", "erase metadata"])
        self.assertEqual(self.raw, self.disk.raw)
        self.assertEqual(self.disk.parts["boot_a"], self.original["boot_a"])

    def runtime(self):
        runtime = tablet.TabletRuntime()
        runtime.disk = self.disk
        self.enterContext(patch.object(tablet, "RUN", self.base / "run"))
        self.enterContext(patch.object(tablet.os, "sync", create=True))
        self.extracted = []

        def command(*args):
            if args[0] == "mcopy" and args[1] == "-i":
                name = Path(args[-2]).name
                self.extracted.append(name)
                shutil.copyfile(self.backup / name, args[-1] / name)
            if args[:2] == ("blockdev", "--getro"):
                return "1"

        self.commands = self.enterContext(patch.object(tablet, "_run", side_effect=command))
        self.addCleanup(runtime.close)
        return runtime

    def params(self, action):
        return dict(action=action, serial=self.disk.info["serial"], confirmed=True,
                    erase_userdata=action != "upgrade", version="0.6.0")

    def test_tablet_install_commit_rollback(self):
        runtime = self.runtime()
        params = self.params("install")
        runtime.execute("unlock-disk", params)
        self.assertEqual(runtime.slot, "b")
        self.assertFalse(runtime.writable)
        boot, esp = runtime.work / "boot_b.img", runtime.work / "boot.fat"
        e._hook(self.opts, runtime.backup / boot.name, boot)
        esp.write_bytes(b"test")
        runtime.hashes = {p.name: e.file_sha256(p) for p in (boot, esp)}
        runtime.assembled = True
        self.disk.mismatch = True
        with patch.object(tablet, "_stage_partition"), self.assertRaisesRegex(ValueError, "回读"):
            runtime.execute("run-apply", params)
        self.assertFalse(runtime.writable)
        self.assertEqual(self.disk.events[-2:], ["boot_b", "boot_b"])
        self.assertEqual(self.disk.parts["boot_b"], self.original["boot_b"])

    def test_tablet_upgrade_and_restore(self):
        e.cmd_install(self.disk, self.opts)
        runtime = self.runtime()
        params = self.params("upgrade")
        runtime.execute("unlock-disk", params)
        self.assertEqual(self.extracted, ["manifest.json", *e.GPT_FILES, *e.slot_boot_files("b")])
        self.assertEqual(runtime.slot, "b")
        self.assertFalse(runtime.writable)
        self.disk.events.clear()
        previous = self.disk.parts["boot_b"]
        stage = self.opts["stage0"]
        stage.write_bytes(b"XYZ" + stage.read_bytes()[3:])

        def build(step, plan):
            self.assertEqual(plan.slot, "b")
            if step == "hook_boot_a":
                e._hook(self.opts, plan.firmware_dir / "boot_b.img", plan.work_dir / "boot_b.img")
            if step == "build_boot_fat":
                plan.boot_device.write_bytes(b"new!")

        release = dict(version=params["version"], archives=dict(boot={}, kernel={}, userland={}))
        with (patch.object(assemble, "verify_release_dir", return_value=release),
              patch.object(assemble, "_apple_files", return_value={}),
              patch.object(assemble, "_LocalRunner", return_value=Mock(side_effect=build)),
              patch.object(tablet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0))):
            runtime.execute("run-assemble", params)
        runtime.execute("run-apply", params)
        self.assertEqual(self.disk.events[-1], "boot_b")
        self.assertNotEqual(self.disk.parts["boot_b"], previous)
        self.assertFalse(runtime.writable)
        self.disk.events.clear()
        params = self.params("restore")
        runtime.execute("unlock-disk", params)
        runtime.execute("run-apply", params)
        self.assertEqual(self.disk.events, ["backup_esp", *e.TRIPLET_B, "GPT", "erase userdata", "erase metadata"])
        self.assertEqual(self.disk.raw, self.raw)

    def test_tablet_mismatch_reads_only_manifest(self):
        e.cmd_install(self.disk, self.opts)
        runtime = self.runtime()
        self.disk.info["current_slot"] = "a"
        for action in ("upgrade", "restore"):
            self.extracted.clear()
            with self.assertRaisesRegex(ValueError, "不一致"):
                runtime.execute("unlock-disk", self.params(action))
            self.assertEqual(self.extracted, ["manifest.json"])
            self.assertFalse(runtime.writable)
        self.assertFalse(any("--setrw" in c.args for c in self.commands.call_args_list))

    def test_pending_snapshot_keeps_disk_read_only(self):
        runtime = self.runtime()
        self.disk.info["ota_snapshot_pending"] = True
        for action in tablet.ACTIONS:
            with self.assertRaisesRegex(ValueError, "BLOCKED_OTA_SNAPSHOT"):
                runtime.execute("unlock-disk", self.params(action))
            self.assertFalse(runtime.writable)
        self.assertFalse(self.disk.events)
        self.commands.assert_not_called()
        self.disk.info["ota_snapshot_pending"] = False
        runtime.execute("unlock-disk", self.params("install"))
        self.disk.info["ota_snapshot_pending"] = True
        with self.assertRaisesRegex(ValueError, "BLOCKED_OTA_SNAPSHOT"):
            runtime._unlock()
        self.assertFalse(runtime.writable)
        self.assertFalse(any("--setrw" in c.args for c in self.commands.call_args_list))


class EntryPoints(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_host_preserves_complete_esp_backup(self):
        image = self.base / "esp.img"
        image.write_bytes(b"esp")
        backup = self.base / "backup"
        backup.mkdir()
        (backup / "manifest.json").write_text(json.dumps({"slot": "b"}))
        for name in (*e.GPT_FILES, *e.slot_boot_files("b"), "boot_a.img"):
            (backup / name).write_bytes(b"data")
        copied = []

        def run(args, **kwargs):
            if args[0] == "mcopy":
                if args[-2] == "::/EFI":
                    shutil.copytree(backup, Path(args[-1]) / "EFI/CAIHONG/backup")
                elif args[-1] == "::/EFI/PREV":
                    self.assertFalse((args[-2] / "CAIHONG/backup").exists())
                else:
                    self.assertEqual(args[-1], "::/EFI/CAIHONG/backup/")
                    copied.append(args[-2].name)
            return subprocess.CompletedProcess(args, 0)

        with patch.object(host, "_fat32"), patch.object(host.subprocess, "run", side_effect=run):
            for options in (dict(backup=backup), dict(previous=image)):
                copied.clear()
                host.prepare_esp(image, self.base / "new.img", **options)
                self.assertEqual(copied, ["manifest.json", *e.GPT_FILES, *e.slot_boot_files("b")])

    def test_assembly_slot_b_refuses_boot_a_fallback(self):
        vendor = self.base / "vendor"
        vendor.mkdir()
        (vendor / "boot_a.img").write_bytes(b"legacy")
        work = self.base / "work"
        work.mkdir()
        archive = self.base / "archive"
        archive.write_bytes(b"test")
        release = dict(archives={key: dict(filename=archive.name, sha256=e.file_sha256(archive))
                                 for key in ("kernel", "boot", "userland")})
        with (patch.object(assemble, "verify_release_dir", return_value=release),
              patch.object(assemble, "_apple_files", return_value={}),
              patch.object(assemble, "extract_archive"),
              patch.object(boot_hook, "hook_boot_image", side_effect=lambda **kw: kw["android_path"].read_bytes())):
            plan = assemble.plan_assembly(self.base, self.base, work, mode="upgrade", serial="mock-pad",
                                          firmware_dir=vendor, slot="_B")
            self.assertEqual(plan.slot, "b")
            with ExitStack() as stack:
                local = assemble._LocalRunner(plan, stack)
                with self.assertRaisesRegex(ValueError, "boot_b.img"):
                    local("extract_vendor_firmware", plan)
            (vendor / "boot_b.img").write_bytes(b"native")
            with ExitStack() as stack:
                local = assemble._LocalRunner(plan, stack)
                local("extract_vendor_firmware", plan)
                local("hook_boot_a", plan)
                local.publish()
            self.assertEqual(local.outputs, {"boot_image": work / "boot_b.img", "boot_b": work / "boot_b.img"})
            self.assertEqual((work / "boot_b.img").read_bytes(), b"native")
            self.assertFalse((work / "boot_a.img").exists())
            with self.assertRaisesRegex(ValueError, "重叠"):
                assemble.plan_assembly(self.base, self.base, work, mode="upgrade", serial="mock-pad",
                                       slot="b", boot_device=work / "boot_b.img")

    def test_metadata_and_mapper(self):
        mapper = self.base / "mapper"
        mapper.mkdir()
        (mapper / "vendor_b-cow").touch()
        self.assertTrue(tablet.detect_tablet_ota_snapshot(mapper_dir=mapper))
        holders = self.base / "sys/dm-42/holders"
        holders.mkdir(parents=True)
        with (patch.object(Path, "is_symlink", return_value=True),
              patch.object(Path, "resolve", return_value=self.base / "dm-42")):
            opts = dict(mapper_dir=mapper, sys_block=self.base / "sys")
            self.assertFalse(tablet.detect_tablet_ota_snapshot(**opts))
            (holders / "dm-43").touch()
            self.assertTrue(tablet.detect_tablet_ota_snapshot(**opts))
            (holders / "dm-43").unlink()
            holders.rmdir()
            self.assertTrue(tablet.detect_tablet_ota_snapshot(**opts))
        (mapper / "vendor_b-cow").unlink()
        node = self.base / "metadata"
        node.touch()
        probe = Mock()
        self.assertFalse(tablet.detect_tablet_ota_snapshot(metadata_node=node, mapper_dir=mapper, runner=probe))
        probe.assert_not_called()

        def run(*args):
            root = args[-1] / "ota"
            if args[0] == "mount":
                self.assertEqual(args[1:-1], ("-t", "ext4", "-o", "ro,noload", node))
                (root / "snapshots").mkdir(parents=True)
                (root / "state").write_text("none")
                (root / "merge_state").write_text(state)
                (root / "snapshots" / filename).touch()
            else:
                self.assertEqual(args[0], "umount")
                shutil.rmtree(root)

        with patch.object(Path, "is_block_device", return_value=True), patch.object(tablet, "_read", return_value=""):
            for state, filename, expected in (("merged", ".hidden", False), ("merging", ".hidden", True),
                                              ("none", "system_a", True)):
                runner = Mock(side_effect=run)
                self.assertEqual(tablet.detect_tablet_ota_snapshot(
                    metadata_node=node, mapper_dir=mapper, runner=runner), expected)
                self.assertEqual([c.args[0] for c in runner.call_args_list], ["mount", "umount"])
                self.assertFalse(runner.call_args.args[-1].exists())
            # ext4 与 f2fs 挂载均失败时必须按 Fail-Closed 返回未知状态以保持只读
            runner = Mock(side_effect=subprocess.CalledProcessError(1, "mount"))
            self.assertEqual(tablet.inspect_tablet_ota_snapshot(
                metadata_node=node, mapper_dir=mapper, runner=runner), (False, True))
            self.assertTrue(tablet.detect_tablet_ota_snapshot(
                metadata_node=node, mapper_dir=mapper, runner=runner))
            self.assertEqual(runner.call_count, 4)  # 两次调用各尝试 ext4 + f2fs

        (self.base / "ota/snapshots").mkdir(parents=True)
        (self.base / "ota/snapshots/system_b").touch()
        mounts = f"42 1 8:1 / {self.base} ro - ext4 /dev/sda1 ro"
        with (patch.object(Path, "is_block_device", return_value=True),
              patch.object(tablet, "_read", side_effect=["8:1", mounts])):
            self.assertTrue(tablet.detect_tablet_ota_snapshot(metadata_node=node, mapper_dir=mapper, runner=probe))
        probe.assert_not_called()

    def test_wizard_blocks_before_probe_and_maps_late_refusal(self):
        info = dict(DualSlotDevice().query(), layout="stock", ota_snapshot_pending=True)
        output, probe = io.StringIO(), Mock()
        wizard = WizardController(output, device_info=lambda: info, host_marker=self.base / "host", beat=Mock(),
                                  probe=probe, execute=Mock(side_effect=ValueError("BLOCKED_OTA_SNAPSHOT")))
        wizard.handle(dict(event="ready"))
        welcome = json.loads(output.getvalue())
        self.assertEqual((welcome["slot"], welcome["ota_snapshot"]), ("b", 1))
        wizard.handle(dict(event="select_action", action="install"))
        self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["code"], "ota_snapshot")
        probe.assert_not_called()
        wizard.execute.assert_not_called()
        info.update(ota_snapshot_pending=False, layout="installed_v2", android_gib=64, macos_gib=120)
        wizard.handle(dict(event="back"))
        wizard.handle(dict(event="select_action", action="restore"))
        wizard.handle(dict(event="confirm"))
        wizard.execute.assert_called_once()
        error = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual((error["screen"], error["code"]), ("error", "ota_snapshot"))

    def test_host_query_and_recovery_slot(self):
        transport = host.HostTransport("mock-pad")
        fields = {"getprop": "[ro.bootmode]: [recovery]\n[ro.boot.slot_suffix]: [_b]\n"
                             "[ro.virtual_ab.merge_state]: [none]\n[sys.snapshot.merge_state]: [merging]",
                  "id -u": "0", "getprop ro.boot.slot_suffix": "_b", "getprop ro.bootmode": "recovery",
                  "getprop sys.boot_completed": "0", "cat /sys/class/block/sda/queue/logical_block_size": "4096",
                  "cat /sys/class/block/sda/size": "800", "blockdev --getss /dev/block/sda": "4096",
                  "blockdev --getsize64 /dev/block/sda": "409600",
                  "readlink -f /dev/block/by-name/boot_b": "/dev/block/sdb2",
                  "cat /sys/class/block/sdb2/uevent": "PARTNAME=boot_b"}
        with (patch.object(transport, "_adb", return_value=b"recovery"),
              patch.object(transport, "_text", side_effect=lambda cmd, **kw: fields.get(cmd, "0"))):
            self.assertTrue(transport.query()["ota_snapshot_pending"])
            self.assertEqual(transport.active_slot, "b")
            transport.require_recovery()
            self.assertEqual(transport._check_target("boot_b"), "/dev/block/sdb2")
            fields["getprop ro.boot.slot_suffix"] = "_a"
            with self.assertRaisesRegex(RuntimeError, "槽位"):
                transport.require_recovery()

    def test_host_prefers_magisk_and_reuses_selected_su(self):
        transport = host.HostTransport("mock-pad")
        calls = []

        def adb(*args, **kwargs):
            cmd = args[-1]
            calls.append(cmd)
            if cmd == "get-state":
                return b"device"
            if cmd == "id -u":
                return b"2000"
            if cmd == "/debug_ramdisk/su -c 'id -u'":
                return b"0"
            if "/metadata/ota/state" in cmd:
                self.assertTrue(cmd.startswith("/debug_ramdisk/su -c "))
                self.assertIn("$dm/holders", cmd)
                return b"file:product_b\nstate:"
            if cmd == "getprop":
                return b"[ro.boot.slot_suffix]: [_a]"
            return b"4096"

        with patch.object(transport, "_adb", side_effect=adb):
            self.assertTrue(transport.query()["ota_snapshot_pending"])
            transport._shell("cat /proc/mounts")
        self.assertEqual(calls[-1], "/debug_ramdisk/su -c 'cat /proc/mounts'")
        self.assertNotIn("su -c 'id -u'", calls)
        self.assertEqual(calls.count("/debug_ramdisk/su -c 'id -u'"), 1)

    def test_bootstrap_b_and_ota_refusal(self):
        args = cli.parser().parse_args(["bootstrap", "--serial", "mock-pad", "--action", "restore", "--yes"])
        props = {"ro.product.model": "OPD2404", "ro.boot.slot_suffix": "_b", "ro.boot.flash.locked": "0"}
        replies = {"get-state": "device", "battery": "level: 60", "current-slot": "current-slot: b",
                   "unlocked": "unlocked: yes", "ls -1 /dev/block/mapper 2>/dev/null || true": "system_b"}

        def tool(argv, **kwargs):
            self.assertEqual(argv[1:3], ["-s", "mock-pad"])
            replies["getprop"] = "\n".join(f"[{k}]: [{v}]" for k, v in props.items())
            return subprocess.CompletedProcess(argv, 0, replies.get(argv[-1], ""), "")

        image = self.base / "installer.img"
        image.write_bytes(b"test")
        args.installer_img = image
        factory = Mock()
        channel = Mock()
        channel.command.side_effect = lambda cmd: {"ping": "pong", "info": json.dumps(
            dict(serial="mock-pad", current_slot="b"))}.get(cmd, "{}")
        with (patch.object(cli, "inspect_installer_img"), patch.object(cli, "_cache_inputs",
              return_value=(e.file_sha256(image), [])), redirect_stdout(io.StringIO()) as output):
            factory.return_value = nullcontext(channel)
            plan = cli.execute_bootstrap(args, adb=tool, fastboot=tool, transport_factory=factory)
            self.assertEqual(plan["info"]["current_slot"], "b")
            self.assertIn("B 槽", output.getvalue())
            self.assertIn("run-apply", channel.command.call_args_list[-2].args[0])
            replies["current-slot"] = "current-slot: a"
            with self.assertRaisesRegex(ValueError, "槽位"):
                cli.execute_bootstrap(args, adb=tool, fastboot=tool, transport_factory=factory)
        for key in ("ro.virtual_ab.merge_state", "sys.snapshot.merge_state"):
            with patch.dict(props, {key: "merging"}), self.assertRaisesRegex(ValueError, "OTA"):
                cli.preflight_bootstrap(args, adb=tool)
        replies["ls -1 /dev/block/mapper 2>/dev/null || true"] = "system_b-cow"
        self.assertFalse(cli.preflight_bootstrap(args, adb=tool)["ota_snapshot_pending"])
        replies["/debug_ramdisk/su -c 'id -u'"] = "0"
        probe = host.root_command("/debug_ramdisk/su", host._OTA_PROBE)
        replies[probe] = "state:"
        self.assertFalse(cli.preflight_bootstrap(args, adb=tool)["ota_snapshot_pending"])
        replies[probe] = "cow:system_b-cow\nstate:"
        with self.assertRaisesRegex(ValueError, "OTA"):
            cli.preflight_bootstrap(args, adb=tool)
        for flag in ("--update-boot", "--update-boot-a"):
            self.assertTrue(cli.parser().parse_args(["upgrade", flag]).update_boot)


if __name__ == "__main__":
    unittest.main()
