# SPDX-License-Identifier: BSD-2-Clause-Patent
"""用合成超级块、内存 GPT 和临时文件验证保留 Android 数据的安装事务。"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from installer import assemble, f2fs_shrink as fs, layout, tablet_setup as tablet
from scripts import pad_install as cli
from tools import build_installer_img as builder
if __package__:
    from .test_installer_transactions import MemoryDevice
else:
    from test_installer_transactions import MemoryDevice


GIB = 1 << 30
BLOCK = 4096
BLOCKS = 512_000_000_000 // BLOCK
VALID = 48 * GIB // BLOCK
CP = 512


def image(shift=9, blocks=BLOCKS, valid=VALID):
    # 只创建两组检查点所需的前缀，卷容量由超级块描述。
    raw = bytearray((CP + 513) * BLOCK)
    segments = (blocks - CP) // 512
    main = segments - 1024
    for start in (1024, 5120):
        struct.pack_into("<IHH", raw, start, 0xF2F52010, 1, 15)
        struct.pack_into("<6I", raw, start + 8, shift, 12 - shift, 12, 9, 1, 1)
        struct.pack_into("<Q", raw, start + 36, blocks)
        struct.pack_into("<7I", raw, start + 44, main, segments, 2, 32, 512, 478, main)
        struct.pack_into("<II", raw, start + 72, CP, CP)
    struct.pack_into("<QQQ", raw, CP * BLOCK, 23, main * 500, valid)
    struct.pack_into("<QQQ", raw, (CP + 512) * BLOCK, 22, main * 500, valid - 1)
    return raw


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.node = self.base / "userdata"
        self.mountinfo = self.base / "mountinfo"
        self.mountinfo.touch()


class F2fsTests(TemporaryCase):
    def probe(self, **kwargs):
        return fs.probe_f2fs_volume(self.node, mountinfo_path=self.mountinfo, **kwargs)

    def shrink(self, runner, size=96 * GIB):
        return fs.shrink_f2fs_volume(self.node, size, runner=runner, mountinfo_path=self.mountinfo)

    def test_superblocks_and_newer_checkpoint(self):
        raw = image()
        sb = fs.parse_f2fs_superblock(raw)
        self.assertEqual((sb["major_ver"], sb["minor_ver"], sb["log_sectorsize"],
                          sb["log_blocksize"], sb["cp_blkaddr"]), (1, 15, 9, 12, CP))
        self.assertEqual(sb["segment_count_main"], (BLOCKS - CP) // 512 - 1024)
        self.assertEqual(sb["block_count"], BLOCKS)
        raw[1024:1028] = bytes(4)
        self.assertEqual(fs.parse_f2fs_superblock(raw), sb)
        self.node.write_bytes(raw)
        info = self.probe()
        self.assertEqual((info.device, info.mapped_dm), (str(self.node), None))
        self.assertEqual((info.total_bytes, info.used_bytes), (512_000_000_000, 48 * GIB))
        self.assertEqual(info.user_block_count, sb["segment_count_main"] * 500)
        struct.pack_into("<Q", raw, (CP + 512) * BLOCK, 24)
        self.node.write_bytes(raw)
        self.assertEqual(self.probe().valid_block_count, VALID - 1)
        struct.pack_into("<I", raw, 5120 + 16, 13)
        with self.assertRaises(fs.F2fsShrinkError):
            fs.parse_f2fs_superblock(raw)

    def test_bounds_alignment_headroom_and_insufficient_space(self):
        self.node.write_bytes(image())
        info = self.probe()
        bounds = fs.compute_safe_android_bounds(BLOCKS, info)
        align = 8 << 20
        used = 48 * GIB
        usable = (BLOCKS - 5 - layout.START) * BLOCK
        self.assertEqual(bounds.macos_overhead_bytes, 18 * GIB + align)
        self.assertEqual(bounds.min_android_bytes, (used + used // 10 + align - 1) // align * align)
        self.assertEqual(bounds.max_android_bytes, (usable - 50 * GIB - align) // align * align)
        self.assertEqual(bounds.default_android_bytes, 128 * GIB)
        for used, minimum in ((1, 24), (28, 32)):
            bounds = fs.compute_safe_android_bounds(60_817_408, replace(info, used_bytes=used * GIB))
            self.assertEqual((bounds.min_android_bytes, bounds.default_android_bytes),
                             (minimum * GIB, 64 * GIB))
        with self.assertRaises(fs.F2fsShrinkError):
            fs.compute_safe_android_bounds(BLOCKS, replace(info, used_bytes=450 * GIB))

    def test_locked_volume_untouched_and_mapped_plaintext(self):
        encrypted = os.urandom(64 << 10)
        self.node.write_bytes(encrypted)
        runner = Mock()
        with self.assertRaisesRegex(fs.F2fsMetadataLockedError, "当前未解锁"):
            self.shrink(runner)
        runner.assert_not_called()
        self.assertEqual(self.node.read_bytes(), encrypted)
        dm = self.base / "dm-1"
        dm.write_bytes(image())
        self.assertEqual(self.probe(dm_candidates=[dm]).mapped_dm, str(dm))
        self.mountinfo.write_text(f"23 0 252:1 / /data rw - f2fs {dm} rw\n")
        with self.assertRaisesRegex(fs.F2fsShrinkError, "已挂载"):
            self.probe(dm_candidates=[dm])

    def test_unreadable_checkpoint_dump_or_fail_closed(self):
        self.node.write_bytes(image()[:65536])
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "valid_block_count = 0x1000\n", ""))
        with patch.object(fs.shutil, "which", return_value="dump.f2fs"):
            self.assertEqual(self.probe(runner=runner).used_bytes, 0x1000 * BLOCK)
            runner.return_value.stdout = "valid_block_count    \t[0x    1abc : 6844]\n"
            self.assertEqual(self.probe(runner=runner).valid_block_count, 6844)
        with patch.object(fs.shutil, "which", return_value=None):
            self.assertEqual(self.probe().used_bytes, BLOCKS * BLOCK)
            with self.assertRaises(fs.F2fsShrinkError):
                self.shrink(runner)
        self.assertEqual(runner.call_count, 2)

    def test_mounted_unsafe_targets_and_missing_tools(self):
        self.node.write_bytes(image())
        runner = Mock()
        self.mountinfo.write_text(f"24 0 8:14 / /data ro - f2fs {self.node} ro\n")
        with self.assertRaisesRegex(fs.F2fsShrinkError, "已挂载"):
            self.shrink(runner)
        self.mountinfo.write_text("")
        with patch.object(fs.shutil, "which", side_effect=lambda tool: tool):
            for target in (24 * GIB - BLOCK, 96 * GIB + 1, 52 * GIB, BLOCKS * BLOCK + BLOCK):
                with self.subTest(target=target), self.assertRaises(fs.F2fsShrinkError):
                    self.shrink(runner, target)
        with patch.object(fs.shutil, "which", return_value=None), self.assertRaisesRegex(
                fs.F2fsShrinkError, "fsck.f2fs"):
            self.shrink(runner)
        runner.assert_not_called()

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_sector_units_and_legacy_retry(self):
        target = 96 * GIB
        for shift, fallback in ((9, False), (12, True)):
            self.node.write_bytes(image(shift))
            commands = []

            def run(argv, **kwargs):
                commands.append(argv)
                if argv[0] == "resize.f2fs":
                    if fallback and "-s" in argv:
                        return subprocess.CompletedProcess(argv, 1, "", "invalid option -- 's'")
                    self.node.write_bytes(image(shift, target // BLOCK))
                return subprocess.CompletedProcess(argv, 0, "", "")

            result = self.shrink(run, target)
            path = str(self.node)
            resize = ["resize.f2fs", "-s", "-t", str(target >> shift), path]
            expected = [["fsck.f2fs", "-a", path], resize]
            if fallback:
                expected.append([resize[0], *resize[2:]])
            self.assertEqual(commands, [*expected, ["fsck.f2fs", "-f", path]])
            self.assertEqual(result.block_count * BLOCK, target)

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_fsck_changes_headroom(self):
        self.node.write_bytes(image())

        def repair(argv, **kwargs):
            self.node.write_bytes(image(valid=92 * GIB // BLOCK))
            return subprocess.CompletedProcess(argv, 0, "", "")

        runner = Mock(side_effect=repair)
        with self.assertRaisesRegex(fs.F2fsShrinkError, "可用空间"):
            self.shrink(runner)
        runner.assert_called_once()

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_device_sector_size_mismatch_stops_resize(self):
        self.node.write_bytes(image(shift=9))
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        ioctl = Mock(return_value=struct.pack("=I", 4096))
        with (patch.object(fs, "_dm_devices", return_value=[]),
              patch.object(fs, "_require_unmounted"),
              patch.object(Path, "is_block_device", return_value=True),
              patch.dict(sys.modules, {"fcntl": Mock(ioctl=ioctl)}),
              self.assertRaisesRegex(fs.F2fsShrinkError, "逻辑扇区大小不一致")):
            self.shrink(runner)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[0][:2], ["fsck.f2fs", "-a"])

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_shrink_only_uses_plaintext_mapping(self):
        encrypted = os.urandom(65536)
        self.node.write_bytes(encrypted)
        dm = self.base / "dm-1"
        dm.write_bytes(image())

        def run(argv, **kwargs):
            self.assertEqual(argv[-1], str(dm))
            if argv[0] == "resize.f2fs":
                dm.write_bytes(image(blocks=96 * GIB // BLOCK))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(fs, "_dm_devices", return_value=[dm]):
            self.assertEqual(self.shrink(run).mapped_dm, str(dm))
        self.assertEqual(self.node.read_bytes(), encrypted)

    @patch.object(fs.shutil, "which", lambda tool: tool)
    def test_failed_resize_and_unchanged_superblock(self):
        self.node.write_bytes(image())
        ok = subprocess.CompletedProcess([], 0, "", "")
        runner = Mock(side_effect=[ok, subprocess.CompletedProcess([], 1, "", "I/O error")])
        with self.assertRaisesRegex(fs.F2fsShrinkError, "I/O error"):
            self.shrink(runner)
        self.assertEqual(runner.call_count, 2)
        with self.assertRaisesRegex(fs.F2fsShrinkError, "仍超过"):
            self.shrink(Mock(return_value=ok))


class BootstrapTests(TemporaryCase):
    def test_flags_and_handoff(self):
        parser = cli.parser()
        info = dict(model="OPD2404", serial="synthetic", current_slot="a", mode="fastboot",
                    unlocked=True, battery_percent=90)
        for flags, erase in (([], False), (["--keep-android-data"], False), (["--erase-userdata"], True)):
            args = parser.parse_args(["bootstrap", "--yes", "--android-gib", "88", *flags])
            plan = cli.plan_bootstrap(args, info)
            factory = MagicMock()
            channel = factory.return_value.__enter__.return_value
            channel.command.side_effect = lambda cmd: {"ping": "pong", "info": json.dumps(info)}.get(cmd)
            with (patch.object(cli, "_cache_inputs", return_value=("digest", [])),
                  patch.object(cli, "_boot"), redirect_stdout(io.StringIO())):
                cli.execute_bootstrap(args, plan, transport_factory=factory)
            params = json.loads(channel.command.call_args_list[2].args[0].split(" ", 1)[1])
            self.assertEqual((params["keep_android_data"], params["erase_userdata"],
                              params["android_gib"], params["data_gib"]), (not erase, erase, 88, None))
        for flags in (["--keep-android-data", "--erase-userdata"], ["--android-gib", "64", "--data-gib", "32"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(["bootstrap", *flags])
        with self.assertRaises(ValueError):
            cli.plan_bootstrap(parser.parse_args(["bootstrap", "--action", "restore", "--keep-android-data"]), info)

    def test_extra_bin_cli_permissions_and_private_exclusion(self):
        kernel, output = self.base / "Image", self.base / "installer.img"
        kernel.write_bytes(b"kernel")
        argv = ["builder", "--kernel", str(kernel), "-o", str(output)]
        names = ["fsck.f2fs", "resize.f2fs", "pad-installer-ui"]
        for name in names:
            source = self.base / name
            source.write_bytes(name.encode())
            argv.extend(["--extra-bin", str(source) + (":/bin/" + name if name == names[-1] else "")])
        private = self.base / "device.local.json"
        private.write_bytes(b"PRIVATE_MARKER")
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
            builder.main()
        raw = output.read_bytes()
        members = dict(builder._members(raw[2 * builder.PAGE:]))
        for name in names:
            mode, length = members["bin/" + name]
            self.assertEqual((stat.S_IMODE(mode), length), (0o755, len(name)))
        self.assertIn("opt/caihong/installer/f2fs_shrink.py", members)
        self.assertNotIn(str(self.base).encode(), raw)
        self.assertNotIn(b"PRIVATE_MARKER", raw)
        for spec in (f"{private}:bin/program", f"{kernel}:../file", f"{kernel}:init",
                     f"{kernel}:private/secret"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                builder.build_overlay(extra_bin=[spec])


class RuntimeTests(TemporaryCase):
    def setUp(self):
        super().setUp()
        self.enterContext(redirect_stdout(io.StringIO()))
        self.runtime = tablet.TabletRuntime()
        self.runtime.disk = self.disk = MemoryDevice()
        self.disk.node = Mock(return_value=self.node)
        self.params = dict(action="install", confirmed=True, serial=self.disk.info["serial"],
                           version="0.4.0", android_gib=80)
        self.events = self.disk.events
        self.enterContext(patch.object(tablet, "ROOT", self.base))
        self.enterContext(patch.object(tablet, "RUN", self.base / "run"))
        self.enterContext(patch.object(tablet, "INPUT", self.base / "input"))
        self.enterContext(patch.object(tablet.os, "sync", create=True))
        self.sizes = {}
        self.enterContext(patch.object(tablet, "_run", self.command))
        self.addCleanup(self.runtime.close)

    def command(self, *args):
        self.events.append(args)
        # 模拟挂载和卸载时的目录切换，真实执行 Data 模板复制和账户初始化。
        if args[:3] == ("mount", "-t", "apfs") and "ro,cknodes" in args:
            (args[-1] / tablet.macos_seed.TEMPLATE).mkdir(parents=True)
        if args[0] == "umount" and args[1] != tablet.INPUT:
            point = args[1]
            point.rename(self.base / ("apfs-" + point.name))
            point.mkdir()
        if args[:2] == ("blockdev", "--getro"):
            return "1"
        if args[0] == "losetup" and "--find" in args:
            device = self.base / f"loop{len(self.sizes)}"
            self.sizes[device] = args[args.index("--sizelimit") + 1]
            return str(device)
        if args[:2] == ("blockdev", "--getsize64"):
            return self.sizes[Path(args[-1])]

    def test_locked_stays_read_only(self):
        encrypted = os.urandom(65536)
        self.node.write_bytes(encrypted)
        before = self.disk.raw
        with self.assertRaises(fs.F2fsMetadataLockedError):
            self.runtime.execute("unlock-disk", self.params)
        self.assertEqual(self.events, [("blockdev", "--getro", tablet.DISK)])
        self.assertFalse(self.runtime.writable)
        self.assertEqual(self.disk.raw, before)
        self.assertEqual(self.node.read_bytes(), encrypted)

    def test_conflicting_or_implicit_wipe_refused(self):
        for params in (dict(keep_android_data=False), dict(erase_userdata=True, keep_android_data=True),
                       dict(erase_userdata=1), dict(action="restore")):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.runtime.execute("unlock-disk", self.params | params)
        self.assertEqual(self.events, [])

    def test_default_size_grows_to_preserve_headroom(self):
        self.node.write_bytes(image(blocks=200 * GIB // BLOCK, valid=100 * GIB // BLOCK))
        del self.params["android_gib"]
        self.params["keep_android_data"] = True
        self.runtime.execute("unlock-disk", self.params)
        self.assertGreaterEqual(self.runtime.after.partitions[14].size_bytes, 110 * GIB)
        self.assertFalse(self.runtime.writable)

    def test_recovery_only_accepts_full_encrypted_mapping(self):
        tablet.RUN.mkdir()
        (tablet.RUN / "abl-cmdline").touch()
        entry = self.base / "sda14"
        dm = entry / "holders/dm-2"
        (dm / "holders").mkdir(parents=True)
        disk = tablet.LocalDisk()
        with (patch.object(tablet, "DISK", Mock()), patch.object(Path, "glob", return_value=[entry]),
              patch.object(tablet, "_read", return_value="2048"),
              patch.object(Path, "read_text", return_value=""), patch.object(tablet, "_run") as run):
            for kind in ("crypt", "default-key"):
                run.return_value = "0 2048 " + kind
                disk.require_recovery(mapped_dm=str(dm))
            for status in ("0 2048 linear", "0 1024 crypt", "0 1024 crypt\n1024 1024 crypt"):
                run.return_value = status
                with self.assertRaisesRegex(RuntimeError, "单一加密映射"):
                    disk.require_recovery(mapped_dm=str(dm))

    def prepare(self, erase=False, fail=False):
        if erase:
            self.params["erase_userdata"] = True
        self.node.write_bytes(image(blocks=200 * GIB // BLOCK))
        info = fs.probe_f2fs_volume(self.node, mountinfo_path=self.mountinfo)

        def shrink(device, target):
            self.assertEqual(device, self.node)
            self.assertEqual(target, self.runtime.after.partitions[14].size_bytes)
            self.events.append("shrink")
            if fail:
                raise fs.F2fsShrinkError("模拟缩容失败")
            return replace(info, total_bytes=target, block_count=target // BLOCK)

        def extract(source, directory, **kwargs):
            directory.mkdir()
            for name in ("stage0.bin", "uefi.bin", "unixnu.toml", "kernel.macho.adt", "identity-offsets.json"):
                (directory / name).touch()

        path = self.base / "sources/UniXNU/kits/XnuPrelink/fileset_segmented.py"
        path.parent.mkdir(parents=True)
        path.touch()
        manifest = dict(version="0.4.0", archives={"boot": {"filename": "boot"}, "kernel": {}, "userland": {}})
        self.enterContext(patch.object(tablet.prebuilt, "verify_release_dir", return_value=manifest))
        self.enterContext(patch.object(assemble, "verify_release_dir", return_value=manifest))
        self.enterContext(patch.object(tablet.prebuilt, "extract_archive", extract))
        self.enterContext(patch.object(tablet, "_policies"))
        self.enterContext(patch.object(tablet.shutil, "which", side_effect=lambda tool: tool))
        self.enterContext(patch.object(tablet.apple_inputs, "_guard_target"))
        self.enterContext(patch.object(assemble, "_guard_target"))
        self.enterContext(patch.object(fs, "shrink_f2fs_volume", shrink))
        probe = self.enterContext(patch.object(fs, "probe_f2fs_volume", return_value=info))
        self.runtime.execute("unlock-disk", self.params)
        self.assertEqual(probe.call_count, int(not erase))
        self.runtime.prepare_storage()
        self.runtime.prepare_storage()

    def assemble_and_apply(self, corrupt=False):
        runtime = self.runtime
        hashes = {}
        for name in tablet.apple_inputs.ROOT_COMPONENTS:
            data = name.encode().ljust(BLOCK, b"\0")
            (runtime.cache / (name + ".raw.dmg")).write_bytes(data)
            hashes[name.lower() + "_image_sha256"] = hashlib.sha256(data).hexdigest()
        for name in assemble.BOOT_INPUTS:
            (runtime.cache / name).write_bytes(b"input")
        self.enterContext(patch.dict(layout.BOARD["root"], hashes))

        def stage(name, plan):
            if name == "stage_root_windows":
                assemble._stage_windows(plan, plan.root_device, runtime.cache)
                self.events.append("root")
                if corrupt:
                    with plan.root_device.open("r+b") as stream:
                        stream.seek(plan.windows[-1].offset)
                        stream.write(b"X")
            if name == "build_boot_fat":
                plan.boot_device.write_bytes(b"boot")
            if name == "hook_boot_a":
                (runtime.work / "boot_a.img").write_bytes(self.disk.parts["boot_a"])

        seed = tablet.macos_seed
        with (patch.object(assemble, "_LocalRunner", return_value=Mock(side_effect=stage)),
              patch.object(seed, "copy_tree", wraps=seed.copy_tree) as copy_tree,
              patch.object(tablet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
              patch.object(tablet, "_stage_partition")):
            runtime.execute("run-assemble", self.params)
            runtime.execute("run-apply", self.params)
        copy_tree.assert_called_once()
        data = self.base / "apfs-data"
        self.assertTrue((data / "Users/pad/.skipbuddy").is_file())
        self.assertEqual((data / "private/etc/kcpassword").read_bytes(), seed.encode_kcpassword("oneplus"))

    def test_no_tail_writes_after_shrink_failure(self):
        with self.assertRaisesRegex(fs.F2fsShrinkError, "模拟缩容失败"):
            self.prepare(fail=True)
        self.assertEqual(self.events[-1], "shrink")
        self.assertNotIn("GPT", self.events)
        self.assertFalse(self.sizes)

    def test_root_readback_failure_prevents_apfs_and_commit(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "回读摘要错误"):
            self.assemble_and_apply(corrupt=True)
        self.assertNotIn("GPT", self.events)
        self.assertFalse(any(event[0] == "mkapfs" for event in self.events))

    def check_storage(self):
        events = self.events
        partitions = self.runtime.after.partitions
        self.assertGreaterEqual(partitions[14].size_bytes, 80 * GIB)
        loops = [e for e in events if e[0] == "losetup" and "--find" in e]
        self.assertEqual([int(e[e.index("--offset") + 1]) for e in loops],
                         [partitions[i].first_lba * BLOCK for i in (18, 17, 18)]
                         + [partitions[17].first_lba * BLOCK + tablet.MIB])
        self.assertIn("--read-only", loops[-1])
        scratch, root, data, system = self.sizes
        self.assertEqual(int(self.sizes[system]), BLOCK)
        self.assertEqual(int(self.sizes[scratch]), partitions[18].size_bytes)
        self.assertEqual([e[-1] for e in events if e[0] == "mkfs.ext4"], [scratch])
        apfs, = [e for e in events if e[0] == "mkapfs"]
        self.assertEqual(apfs[-1], data)
        mount, = [e for e in events if e[0] == "mount" and "ro,cknodes" in e]
        self.assertEqual(mount[-2], system)
        expected = [loops[0], "root", ("umount", tablet.INPUT), ("losetup", "-d", str(scratch)),
                    loops[2], apfs, mount, ("apfsck", data), "GPT", ("blockdev", "--setro", tablet.DISK)]
        # 两次打开第 18 分区的 losetup 参数相同，需要按出现顺序核对。
        self.assertEqual([event for event in events if event in expected], expected)

    def test_default_preserves_android_before_gpt(self):
        self.prepare()
        self.assemble_and_apply()
        self.check_storage()
        self.assertEqual(self.events.count("shrink"), 1)
        self.assertLess(self.events.index("shrink"), next(i for i, e in enumerate(self.events)
                                                        if e[0] == "losetup"))
        self.assertFalse(any(e[0] == "blkdiscard" or str(e).startswith("erase ") for e in self.events))

    def test_explicit_wipe_uses_same_scratch(self):
        self.prepare(erase=True)
        self.assemble_and_apply()
        self.check_storage()
        self.assertNotIn("shrink", self.events)
        self.assertEqual(self.events[-4:-1], ["erase userdata", "erase metadata", "boot_a"])


if __name__ == "__main__":
    unittest.main()
