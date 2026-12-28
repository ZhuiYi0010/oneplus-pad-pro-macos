# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.10 第三轮严格复查报告全部可复现反例与边界回归测试。"""

from contextlib import contextmanager, redirect_stdout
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
from unittest.mock import Mock, patch

from installer import (
    assemble,
    baseline,
    device_firmware as df,
    executor,
    host,
    prebuilt,
    tablet_setup as tablet,
)
from installer.wizard_controller import WizardController
from scripts import pad_install as cli
from tests.synthetic_fixtures import make_policy_anchor, make_root_policy, wifi_kernel
from tests.synthetic_fixtures import BOOT_TOML
from tests.synthetic_fixtures import (
    make_board_userland,
    make_valid_adt_template,
    make_valid_gmu_fw,
    make_valid_nt36532_fw,
    make_valid_sqe_fw,
    make_valid_zap_fw,
    pack_adt_prop,
)
from tests.test_boot_hook_and_guard import stage_files
from tests.test_boot_v2_and_device_firmware import _make_dtbo, _make_fdt
from tests.test_installer_transactions import MemoryDevice


GIB = 1 << 30


class StrictRecheckRegressionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_missing_ota_values_and_conflicting_locks(self):
        for data in (b" ", b"state=", b"status= \n", b"merge_state=\0"):
            self.assertEqual(baseline.parse_ota_state_bytes(data), (False, True))
        self.assertEqual(baseline.parse_ota_state_bytes(b"\x08\x03"), (True, False))
        self.assertEqual(baseline.parse_ota_state_bytes(b"\x08\x05"), (False, False))
        self.assertFalse(baseline.flash_unlocked([("androidboot.flash.locked", "0"),
                                                  ("androidboot.vbmeta.device_state", "locked")]))

    def test_failed_relock_retries_even_after_session_teardown(self):
        runtime = tablet.TabletRuntime()
        runtime.writable, runtime.read_only = True, False
        with (patch.object(tablet, "RUN", self.base),
              patch.object(tablet.os, "sync", create=True),
              patch.object(tablet, "_run", side_effect=[OSError("setro"), "", "1"]) as command):
            with self.assertRaises(OSError):
                runtime.close()
            self.assertTrue(runtime.writable)
            runtime.execute("lock-disk", {})
            self.assertEqual([call.args[1] for call in command.call_args_list], ["--setro", "--setro", "--getro"])
            self.assertTrue(runtime.read_only)
            self.assertFalse(runtime.writable)

    def test_invalid_profile_and_compile_arguments(self):
        kernel = self.base / "kernel"
        kit = kernel / "prelink/kits/XnuPrelink"
        profile = kernel / "prelink/profiles/os" / tablet.layout.BOARD["board"]["os_profile"] / "profile.toml"
        shutil.copytree(assemble.ROOT / "tools/xnuprelink", kit)
        (kernel / "mach.release").write_bytes(wifi_kernel())
        (kernel / "startup.o.json").write_bytes(b"{}")
        profile.parent.mkdir(parents=True)
        profile.write_bytes(b"bad key 12")
        with self.assertRaises(ValueError):
            assemble.validate_prelink_inputs(self.base)
        profile.write_bytes(b"[kernel.prelink]\nroots=['test']\n")
        with self.assertRaisesRegex(ValueError, "startup.o.json"):
            assemble.validate_prelink_inputs(self.base)

    def test_absolute_zap_reference_and_memory_scope(self):
        def fdt(base, size, reference=17):
            return _make_fdt([
                ("reserved-memory/memory@9b09a000", {
                    "phandle": struct.pack(">I", 17), "reg": struct.pack(">QQ", base, size), "no-map": b""}),
                ("gpu@100000/zap-shader", {"memory-region": struct.pack(">I", reference)}),
                ("memory@80000000", {"reg": struct.pack(">QQ", 2 * GIB, 12 * GIB)}),
            ])

        base, size = df.PAD_ZAP_PHYSICAL_BASE, df.PAD_ZAP_PHYSICAL_BYTES
        zap = make_valid_zap_fw()
        df.verify_live_fdt_zap_compatibility(fdt(base, size), zap)
        self.assertEqual(df.parse_fdt_memory_banks(fdt(base, size)), [(2 * GIB, 12 * GIB)])
        for broken in (fdt(base + 4096, size), fdt(base, size // 2), fdt(base, size, 18)):
            with self.assertRaises(ValueError):
                df.verify_live_fdt_zap_compatibility(broken, zap)

    def test_invalid_supplicant_and_diagnostic_arguments(self):
        make_board_userland(self.base)
        prebuilt.require_board_userland(self.base)
        (self.base / "addon" / prebuilt.WIFI_SUPPLICANT[0]).write_bytes(b"placeholder")
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.require_board_userland(self.base)
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.audit_kernel_args({"boot": {"args": ["-v", "wifi-aj=2"]}})

    def test_sec2_first_write_blocked_before_mkfs_on_missing_verifier_or_bad_fdt(self):
        """第 1、2 节：缺少用户态组件校验模块、坏 FDT 内存布局或 IPSW 引导组件失败时，严禁提前改写或格式化原盘暂存窗口。"""
        disk = MemoryDevice()
        disk.node = Mock(return_value=self.base / "meta")
        runtime = tablet.TabletRuntime()
        runtime.disk = disk
        run_dir = self.base / "run"
        in_dir = self.base / "input"
        commands = []

        def fake_run(*args):
            commands.append(args)
            if args[:2] == ("blockdev", "--getro"):
                return "1"
            return ""

        # 先构造完整三归档发布目录（使用本机真实压缩工具或原生兜底），再注入模拟命令环境
        rel_staging = self.base / "prebuilt_rel"
        stages = {}
        for k in ("boot", "kernel", "userland"):
            d = self.base / f"pkg_{k}"
            d.mkdir()
            stages[k] = d
        adt_bytes, adt_slots = make_valid_adt_template()
        _, uefi = stage_files(stages["boot"])
        uefi.rename(stages["boot"] / "uefi.bin")
        (stages["boot"] / "unixnu.toml").write_bytes(BOOT_TOML)
        (stages["boot"] / "kernel.macho.adt").write_bytes(adt_bytes)
        (stages["boot"] / "identity-offsets.json").write_text(json.dumps(adt_slots), encoding="utf-8")
        (stages["boot"] / "root-policies.bin").write_bytes(make_root_policy())
        (stages["kernel"] / "mach.development").write_bytes(wifi_kernel() + make_policy_anchor())
        arguments = ["-mkernel", "-fptrauth-function-pointer-type-discrimination",
                     "-fptrauth-block-descriptor-pointers", "-DXNU_BOARD_OPD2404=1",
                     "--target=arm64e-apple-ios27.0"]
        (stages["kernel"] / "startup.o.json").write_text(json.dumps({"arguments": arguments}), encoding="utf-8")
        for rel in assemble.PRELINK_FILES:
            dest = stages["kernel"] / "prelink/kits/XnuPrelink" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(assemble.ROOT / "tools/xnuprelink" / rel, dest)
        os_prof = tablet.layout.BOARD["board"]["os_profile"]
        (stages["kernel"] / f"prelink/profiles/os/{os_prof}").mkdir(parents=True)
        (stages["kernel"] / f"prelink/profiles/os/{os_prof}/profile.toml").write_text(
            "[kernel.prelink]\nroots=['test.bundle']\n", encoding="utf-8"
        )
        (stages["userland"] / "addon/bin").mkdir(parents=True)
        (stages["userland"] / "addon/bin/initd").write_bytes(b"bin")
        make_board_userland(stages["userland"])
        prebuilt.pack_release(stages, rel_staging, version="0.6.11")
        orig_which = shutil.which

        with (
            patch.object(tablet, "RUN", run_dir),
            patch.object(tablet, "INPUT", in_dir),
            patch.object(tablet.os, "sync", create=True),
            patch.object(tablet, "_run", side_effect=fake_run),
            patch.object(tablet.shutil, "which", side_effect=lambda t: orig_which("zstd") if t == "zstd" else f"/bin/{t}"),
        ):
            params = dict(
                action="install",
                serial=disk.info["serial"],
                confirmed=True,
                erase_userdata=True,
                keep_android_data=False,
                version="0.6.11",
            )
            runtime.execute("unlock-disk", params)
            self.addCleanup(runtime.close)
            for item in rel_staging.iterdir():
                shutil.copyfile(item, runtime.release / item.name)

            # 模拟镜像覆盖层漏打包 build_pad_wifi_service 导致校验抛出 ModuleNotFoundError
            with patch(
                "scripts.stage_pad_dualmode.stage_wifi_service_into_addon",
                side_effect=ModuleNotFoundError("No module named 'build_pad_wifi_service'"),
            ):
                with self.assertRaises(ModuleNotFoundError):
                    runtime.prepare_storage()

            # 确认磁盘从未解锁写权限、从未调用 losetup 或 mkfs.ext4，阶段记录为空
            self.assertFalse(runtime.writable)
            self.assertEqual(runtime.persistent_stages, [])
            self.assertFalse(any(cmd[0] in ("mkfs.ext4", "losetup") or "--setrw" in cmd for cmd in commands))

    def test_sec3_failure_hints_called_process_error_and_blank_metadata_restore(self):
        """第 3 节：ESP 未提交前不谎报备份位置，CalledProcessError 不变成 TypeError，刷新失败仍记 gpt_written，全零 metadata 允许恢复。"""
        disk = MemoryDevice()
        disk.node = Mock(return_value=self.base / "meta2")
        runtime = tablet.TabletRuntime()
        runtime.disk = disk
        run_dir = self.base / "run2"

        with (
            patch.object(tablet, "RUN", run_dir),
            patch.object(tablet.os, "sync", create=True),
            patch.object(tablet, "_run", side_effect=lambda *a: "1" if a[:2] == ("blockdev", "--getro") else ""),
        ):
            params = dict(
                action="install",
                serial=disk.info["serial"],
                confirmed=True,
                erase_userdata=True,
                keep_android_data=False,
                version="0.6.11",
            )
            runtime.execute("unlock-disk", params)

            # 1) 仅完成 scratch_staged 时抛出 ValueError：不得声称备份已在 unixnu-boot 分区生效
            runtime._record_stage("scratch_staged")
            msg_note = runtime.format_stage_note()
            self.assertIn("scratch_staged", msg_note)
            self.assertIn("尚未提交", msg_note)
            self.assertNotIn("原厂备份已核实位于 unixnu-boot", msg_note)

            # 2) 同一阶段外部命令返回非零退出码（CalledProcessError）：不得抛出缺少 cmd 参数的 TypeError
            cpe = subprocess.CalledProcessError(2, ["mkapfs", "/dev/loop0"])
            wrapped = runtime.wrap_failure(cpe)
            self.assertIsInstance(wrapped, RuntimeError)
            self.assertIs(wrapped.__cause__, cpe)
            self.assertIn("scratch_staged", str(wrapped))
            self.assertTrue((run_dir / "last-transaction.json").is_file())
            runtime.close()
            persisted = json.loads((run_dir / "last-transaction.json").read_bytes())
            self.assertIn("mkapfs", persisted["error"])

        # 3) GPT write_gpt 已成功落盘但 refresh 抛错：必须记录 gpt_written
        disk2 = MemoryDevice()
        disk2.node = Mock(return_value=self.base / "meta3")
        disk2.refresh = Mock(side_effect=ValueError("分区刷新失败"))
        runtime2 = tablet.TabletRuntime()
        runtime2.disk = disk2
        stage0, uefi = stage_files(self.base)
        with (
            patch.object(tablet, "RUN", self.base / "run3"),
            patch.object(tablet.os, "sync", create=True),
            patch.object(tablet, "_run", side_effect=lambda *a: "1" if a[:2] == ("blockdev", "--getro") else ""),
            patch.object(tablet, "_stage_partition"),
        ):
            params2 = dict(
                action="install",
                serial=disk2.info["serial"],
                confirmed=True,
                erase_userdata=True,
                keep_android_data=False,
                version="0.6.11",
            )
            runtime2.execute("unlock-disk", params2)
            boot = runtime2.work / "boot_a.img"
            esp = runtime2.work / "boot.fat"
            executor._hook(dict(stage0=stage0, uefi=uefi), runtime2.backup / "boot_a.img", boot)
            esp.write_bytes(b"esp")
            runtime2.hashes = {p.name: executor.file_sha256(p) for p in (boot, esp)}
            runtime2.assembled = True
            with self.assertRaisesRegex(ValueError, "gpt_written"):
                runtime2.execute("run-apply", params2)
            journal = json.loads((self.base / "run3/last-transaction.json").read_bytes())
            self.assertIn("gpt_written", journal["stages"])

        # 4) 擦除 metadata 后断电重启（整块全零无法挂载）：保留安装与升级阻断，但双系统布局下恢复原厂放行
        blank_meta = self.base / "blank_meta.img"
        blank_meta.write_bytes(bytes(4 * 1024 * 1024))
        with (
            patch.object(Path, "is_block_device", return_value=True),
            patch.object(tablet, "_read", return_value=""),
        ):
            mount_fail = Mock(side_effect=subprocess.CalledProcessError(1, "mount"))
            p_flag, u_flag, reason = tablet.inspect_tablet_ota_snapshot_detailed(
                metadata_node=blank_meta, mapper_dir=self.base / "empty_mapper", runner=mount_fail
            )
        self.assertEqual((p_flag, u_flag, reason), (False, True, "metadata_blank"))

        # 非空未知原因（如 mapper_error）即使 allow_erased_metadata=True 也必须阻断
        bad_info = dict(disk.query(), ota_snapshot_unknown=True, ota_unknown_reason="mapper_error")
        with self.assertRaisesRegex(ValueError, "BLOCKED_OTA_UNKNOWN"):
            executor._preflight(bad_info, allow_erased_metadata=True)

        # 全零 metadata 在 installed_v2 下允许 restore，拒绝 upgrade
        v2_gpt = tablet.plan_install_layout(executor._parse(disk.query(), disk.raw), android_gib=64)
        blank_info = dict(disk.query(), ota_snapshot_unknown=True, ota_unknown_reason="metadata_blank")
        self.assertEqual(tablet.checked_layout(blank_info, v2_gpt, "restore"), v2_gpt)
        with self.assertRaisesRegex(ValueError, "BLOCKED_OTA_UNKNOWN"):
            tablet.checked_layout(blank_info, v2_gpt, "upgrade")

    def test_sec4_host_tablet_parity_unknown_battery_corrupt_vendor_and_restage(self):
        """第 4 节：未知电量在电脑端立即拒绝；vendor 3 字节坏 SQE + ODM 好 SQE 双端一致选好文件；同槽修复后重试更新缓存。"""
        # 1) 未知电量在 ADB device/recovery 模式必须拒绝
        info_no_batt = dict(
            serial="PAD-1",
            mode="device",
            model="OPD2404",
            ram_gib=12,
            current_slot="a",
            ota_snapshot_pending=False,
            ota_snapshot_unknown=False,
            unlocked=True,
            battery_percent=None,
            charging=False,
        )
        with self.assertRaisesRegex(ValueError, "电量"):
            cli._check_device(info_no_batt)

        # 2) vendor 的 SQE 仅 3 字节（损坏），ODM 有一份合法 4,100 字节 SQE（首字全零）
        labels = self.base / "labels"
        labels.mkdir()
        (labels / "super").write_bytes(b"super")
        (labels / "dtbo_a").write_bytes(_make_dtbo([_make_fdt([
            ("novatek@0", {
                "compatible": b"novatek,nf_nt36532\0",
                "status": b"okay\0",
                "firmware-data-0": make_valid_nt36532_fw(seed=3),
            })
        ])]))
        vendor_mnt = self.base / "vendor_a"
        odm_mnt = self.base / "odm_a"
        (vendor_mnt / "firmware").mkdir(parents=True)
        (odm_mnt / "firmware").mkdir(parents=True)
        gmu_ok = make_valid_gmu_fw()
        zap_ok = make_valid_zap_fw()
        sqe_ok = make_valid_sqe_fw(header_word=0, body_bytes=4096)  # 4,100 字节
        self.assertEqual(len(sqe_ok), 4100)
        (vendor_mnt / "firmware/gmu_gen70900.bin").write_bytes(gmu_ok)
        (vendor_mnt / "firmware/gen70900_zap.mbn").write_bytes(zap_ok)
        (vendor_mnt / "firmware/gen70900_sqe.fw").write_bytes(b"SQE")  # 3 字节损坏固件
        (odm_mnt / "firmware/gen70900_sqe.fw").write_bytes(b"BAD")     # 先令两边都坏，测同槽重试

        @contextmanager
        def fake_super(_dev, name, **_kw):
            yield vendor_mnt if name == "vendor_a" else odm_mnt

        fw_cache = self.base / "fw_cache"
        with patch.object(df, "mount_super_partition_ro", side_effect=fake_super):
            with self.assertRaisesRegex(ValueError, "gen70900_sqe.fw"):
                df.verify_required_firmware(slot="a", labels_dir=labels, linux_fw_dir=fw_cache)

            # 修复 ODM 中的 SQE 为合法 4,100 字节（vendor 仍保持 3 字节坏文件），在同一缓存目录同槽重试
            (odm_mnt / "firmware/gen70900_sqe.fw").write_bytes(sqe_ok)
            verified = df.verify_required_firmware(slot="a", labels_dir=labels, linux_fw_dir=fw_cache)
            self.assertEqual(verified["opd2404-a750-sqe-fw"], sqe_ok)

    def test_sec5_ota_probe_rejects_unconfirmed_empty_and_all_zero_blobs(self):
        """第 5 节：复现报告表格中全部模拟状态输入，严格区分已确认空文件与未读到/全零/截断。"""
        for active_report in ("merge_state:absent\nstate:ok:2:0803\nprobe_done:1", "merge_state:absent\nstate:ok:2:0802\nprobe_done:1"):
            self.assertEqual(host.inspect_android_ota({}, lambda _c: active_report, "su"), (True, False))

        for unknown_report in (
            "state:absent",
            "state:absent\nprobe_done:1",
            "merge_state:absent\nstate:absent",
            "merge_state:absent\nstate:absent\nstate:absent\nprobe_done:1",
            "state:ok:1:08\nprobe_done:1",
            "meta_err:metadata_unmounted\nprobe_done:1",
            "meta_err:state_read_failed\nprobe_done:1",
            "meta_err:state_truncated\nprobe_done:1",
            "state:",
            "state:hex:",
            "state:hex:000000",
            "state:ok:3:000000\nprobe_done:1",
        ):
            with self.subTest(report=unknown_report):
                self.assertEqual(host.inspect_android_ota({}, lambda _c: unknown_report, "su"), (False, True))

        for safe_report in (
            "merge_state:absent\nstate:absent\nprobe_done:1",
            "merge_state:absent\nstate:empty\nprobe_done:1",
            "merge_state:absent\nstate:ok:2:0805\nprobe_done:1",
        ):
            with self.subTest(report=safe_report):
                self.assertEqual(host.inspect_android_ota({}, lambda _c: safe_report, "su"), (False, False))

        # 超出 4096 字节的状态字节流必须按截断/未知阻断
        self.assertEqual(baseline.parse_ota_state_bytes(b"\x08\x05" + bytes(4096)), (False, True))
        self.assertEqual(baseline.parse_ota_state_bytes(b"\x00\x00\x00"), (False, True))

    def test_sec6_adt_duplicate_props_nodes_missing_pair_and_overlapping_memory(self):
        """第 6 节：复现同节点重名属性、双 chosen 子节点、双缺失 boot 包以及重叠/空洞 FDT 内存段。"""
        base_adt, base_slots = make_valid_adt_template()
        prebuilt.audit_adt_template(base_adt, base_slots)

        # 1) 在合法清零 unique-chip-id 前再插入一个同名非零 unique-chip-id
        dup_prop_adt = bytearray(base_adt)
        root_count, _root_children = struct.unpack_from("<II", dup_prop_adt, 0)
        pos = 8
        for _ in range(root_count):
            _, plen = struct.unpack_from("<32sI", dup_prop_adt, pos)
            pos += 36 + ((plen + 3) & ~3)
        chosen_start = pos
        chosen_count, chosen_children = struct.unpack_from("<II", dup_prop_adt, chosen_start)
        injected = pack_adt_prop("unique-chip-id", b"\x11\x22\x33\x44\x55\x66\x77\x88")
        struct.pack_into("<II", dup_prop_adt, chosen_start, chosen_count + 1, chosen_children)
        dup_prop_adt[chosen_start + 8:chosen_start + 8] = injected
        shifted_slots = {
            k: [off + (len(injected) if off > chosen_start + 8 else 0) for off in v]
            for k, v in base_slots.items()
        }
        with self.assertRaisesRegex(prebuilt.ComplianceError, "重复属性"):
            prebuilt.audit_adt_template(bytes(dup_prop_adt), shifted_slots)

        # 2) 在根节点下先放一个携带 opd2404-rtc-calibration 的 chosen，再放正常 chosen
        fake_chosen = (
            struct.pack("<II", 2, 0)
            + pack_adt_prop("name", b"chosen\0")
            + pack_adt_prop("opd2404-rtc-calibration", struct.pack("<II", 100, 1770000000))
        )
        dup_node_adt = bytearray(base_adt)
        struct.pack_into("<II", dup_node_adt, 0, root_count, 3)
        dup_node_adt[chosen_start:chosen_start] = fake_chosen
        shifted_node_slots = {
            k: [off + (len(fake_chosen) if off >= chosen_start else 0) for off in v]
            for k, v in base_slots.items()
        }
        with self.assertRaisesRegex(prebuilt.ComplianceError, "重复节点路径|重复的同名子节点"):
            prebuilt.audit_adt_template(bytes(dup_node_adt), shifted_node_slots)

        # 3) boot 归档中两份 ADT 模板文件同时缺失，公共校验器 verify_release_dir 必须拦截
        empty_boot = self.base / "empty_boot"
        empty_boot.mkdir()
        (empty_boot / "stage0.bin").write_bytes(b"s0")
        rel_dir = self.base / "bad_rel"
        prebuilt.pack_release({"boot": empty_boot}, rel_dir, version="0.6.11")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "kernel.macho.adt"):
            prebuilt.verify_release_dir(rel_dir, audit=True)

        # 4) FDT 内存段：(2,2)+(4,10) 通过；(2,2)+(4,6)+(4,6) 重叠拒绝；(2,2)+(4,4)+(16,6) 巨型空洞拒绝
        def fdt_for_banks(pairs_gib: list[tuple[int, int]]) -> Path:
            reg = b"".join(struct.pack(">QQ", b * GIB, s * GIB) for b, s in pairs_gib)
            p = self.base / f"mem_{len(pairs_gib)}_{pairs_gib[-1][0]}.dtb"
            p.write_bytes(_make_fdt([("memory@80000000", {"device_type": b"memory\0", "reg": reg})]))
            return p

        adt_probe = bytearray(base_adt)
        nodes = {}
        assemble._walk_adt(adt_probe, 0, (), nodes)
        with patch.dict("os.environ", {"CAIHONG_LIVE_FDT_PATH": str(fdt_for_banks([(2, 2), (4, 10)]))}):
            assemble._apply_live_memory_envelope(adt_probe, nodes[("chosen",)][3], require_hw=True)
        dram_sz = struct.unpack_from("<Q", adt_probe, nodes[("chosen",)][3]["dram-size"][0])[0]
        win_sz = struct.unpack_from("<Q", adt_probe, nodes[("chosen",)][3]["darwinboot-memory-size"][0])[0]
        self.assertEqual((dram_sz, win_sz), (12 * GIB, 10 * GIB))

        with self.assertRaisesRegex(ValueError, "重叠"):
            df.parse_fdt_memory_banks(fdt_for_banks([(2, 2), (4, 6), (4, 6)]).read_bytes())

        with patch.dict("os.environ", {"CAIHONG_LIVE_FDT_PATH": str(fdt_for_banks([(2, 2), (4, 4), (16, 6)]))}):
            with self.assertRaisesRegex(ValueError, "空洞"):
                assemble._apply_live_memory_envelope(bytearray(base_adt), nodes[("chosen",)][3], require_hw=True)

        # 4b) 真机 16 GB SM8650 高地址 14.00 GiB 窗口含 170 MiB 原厂固件预留间隙（13.83 GiB 实际物理容量）必须通过
        real_16g_reg = b"".join(struct.pack(">QQ", b, s) for b, s in (
            (0x816e0000, 0x320000),
            (0x84a00000, 0x7b600000),
            (0x880000000, 0x2f700000),
            (0x8b0000000, 0x5f00000),
            (0x8c0000000, 0x140000000),
            (0xa00000000, 0x200000000),
        ))
        real_16g_fdt = self.base / "real_16g_sm8650.dtb"
        real_16g_fdt.write_bytes(_make_fdt([("memory@80000000", {"device_type": b"memory\0", "reg": real_16g_reg})]))
        real_adt = bytearray(base_adt)
        with patch.dict("os.environ", {"CAIHONG_LIVE_FDT_PATH": str(real_16g_fdt)}):
            assemble._apply_live_memory_envelope(real_adt, nodes[("chosen",)][3], require_hw=True)
        self.assertEqual(struct.unpack_from("<Q", real_adt, nodes[("chosen",)][3]["darwinboot-memory-size"][0])[0],
                         14 * GIB)

        # 4c) 低内存 4 GB 拒绝；真机 8 GB SM8650（低段 532 MiB + 高段 6 GiB 含 170 MiB 间隙）与 24 GB 扩容机（高段 22 GiB）通过
        with patch.dict("os.environ", {"CAIHONG_LIVE_FDT_PATH": str(fdt_for_banks([(2, 1), (4, 3)]))}):
            with self.assertRaisesRegex(ValueError, "8 GiB"):
                assemble._apply_live_memory_envelope(bytearray(base_adt), nodes[("chosen",)][3], require_hw=True)

        real_8g_reg = b"".join(struct.pack(">QQ", b, s) for b, s in (
            (0x816e0000, 0x320000),
            (0x84a00000, 0x21100000),
            (0x880000000, 0x2f700000),
            (0x8b0000000, 0x5f00000),
            (0x8c0000000, 0x140000000),
        ))
        real_8g_fdt = self.base / "real_8g_sm8650.dtb"
        real_8g_fdt.write_bytes(_make_fdt([("memory@80000000", {"device_type": b"memory\0", "reg": real_8g_reg})]))
        adt_8g = bytearray(base_adt)
        with patch.dict("os.environ", {"CAIHONG_LIVE_FDT_PATH": str(real_8g_fdt)}):
            assemble._apply_live_memory_envelope(adt_8g, nodes[("chosen",)][3], require_hw=True)
        self.assertEqual(struct.unpack_from("<Q", adt_8g, nodes[("chosen",)][3]["darwinboot-memory-size"][0])[0],
                         6 * GIB)

        real_24g_reg = b"".join(struct.pack(">QQ", b, s) for b, s in (
            (0x816e0000, 0x320000),
            (0x84a00000, 0x21100000),
            (0x880000000, 0x2f700000),
            (0x8b0000000, 0x5f00000),
            (0x8c0000000, 0x540000000),
        ))
        real_24g_fdt = self.base / "real_24g_sm8650.dtb"
        real_24g_fdt.write_bytes(_make_fdt([("memory@80000000", {"device_type": b"memory\0", "reg": real_24g_reg})]))
        adt_24g = bytearray(base_adt)
        with patch.dict("os.environ", {"CAIHONG_LIVE_FDT_PATH": str(real_24g_fdt)}):
            assemble._apply_live_memory_envelope(adt_24g, nodes[("chosen",)][3], require_hw=True)
        self.assertEqual(struct.unpack_from("<Q", adt_24g, nodes[("chosen",)][3]["darwinboot-memory-size"][0])[0],
                         22 * GIB)

        # 5) 升级时旧 ADT 损坏或全零 unique-chip-id 必须显式报错，禁止静默换身份
        corrupt_adt = self.base / "corrupt_old.adt"
        corrupt_adt.write_bytes(b"NOT_AN_ADT")
        self.assertEqual(assemble._inspect_existing_adt_chip_id(corrupt_adt), (None, "invalid"))
        zero_ecid_adt = self.base / "zero_old.adt"
        zero_ecid_adt.write_bytes(base_adt)
        self.assertEqual(assemble._inspect_existing_adt_chip_id(zero_ecid_adt), (None, "invalid"))

    def test_sec7_zap_relocated_limit_touch_priority_and_bt_nvm_guard(self):
        """第 7 节：ZAP 装载长度 0x20001 拒绝；vendor 本机项目触控不被 ODM 异项目覆盖；未知板号不混用异板蓝牙 NVM。"""
        # 1) 构造 8,192 字节 ELF32 ZAP，文件段长 4,096，内存段长 0x20001 -> relocated 0x21000 > 0x2000，必须拒绝
        bad_zap = bytearray(make_valid_zap_fw())
        phoff = 52
        struct.pack_into(
            "<8I", bad_zap, phoff + 2 * 32,
            1, 4096, 0x00000000, 0x00000000, 4096, 0x20001, (1 << 27) | 5, 4096,
        )
        with self.assertRaisesRegex(ValueError, "超出板级物理预留区上限"):
            df.validate_a750_zap_firmware(bytes(bad_zap))

        # 2) 触控：vendor 精确匹配 23926，ODM 只有另一项目 99999，最终必须保留 vendor 的 23926 固件
        tp_23926 = make_valid_nt36532_fw(seed=26)
        tp_99999 = make_valid_nt36532_fw(seed=99)
        tp_live = make_valid_nt36532_fw(seed=55)
        labels = self.base / "labels_tp"
        labels.mkdir()
        (labels / "super").write_bytes(b"super")
        live_fdt = self.base / "live.fdt"
        live_fdt.write_bytes(_make_fdt([
            ("novatek@0", {
                "compatible": b"novatek,nf_nt36532\0",
                "status": b"okay\0",
                "firmware-data-0": tp_live,
            })
        ]))
        v_mnt = self.base / "v_tp"
        o_mnt = self.base / "o_tp"
        (v_mnt / "firmware/tp/23926").mkdir(parents=True)
        (v_mnt / "firmware/tp/23926/FW_NT36532_HUAXING.bin").write_bytes(tp_23926)
        (o_mnt / "firmware/tp/99999").mkdir(parents=True)
        (o_mnt / "firmware/tp/99999/FW_NT36532_CSOT.bin").write_bytes(tp_99999)

        @contextmanager
        def fake_super_tp(_dev, name, **_kw):
            yield v_mnt if name == "vendor_a" else o_mnt

        dest_tp = self.base / "fw_tp"
        with patch.object(df, "mount_super_partition_ro", side_effect=fake_super_tp):
            rep = df.stage_linux_firmware(
                dest_tp, slot="a", labels_dir=labels, live_fdt_path=live_fdt, project_id="23926"
            )
        self.assertIn("23926", rep["selected_touch_source"])
        self.assertEqual((dest_tp / "novatek/odm-nt36532.bin").read_bytes(), tp_23926)

        # 若移走 23926，仅剩异项目 99999 而 live_fdt 有效，必须保留 live_fdt 拒绝异项目降级覆盖
        shutil.rmtree(v_mnt / "firmware/tp/23926")
        dest_tp2 = self.base / "fw_tp2"
        with patch.object(df, "mount_super_partition_ro", side_effect=fake_super_tp):
            rep2 = df.stage_linux_firmware(
                dest_tp2, slot="a", labels_dir=labels, live_fdt_path=live_fdt, project_id="23926"
            )
        self.assertEqual(rep2["selected_touch_source"], "live_fdt")
        self.assertFalse((dest_tp2 / "novatek/odm-nt36532.bin").exists())
        self.assertEqual((dest_tp2 / "novatek/DT-novatek-nt36532.bin").read_bytes(), tp_live)

        # 3) 蓝牙：未知板号且仅有异板专用 hmtnv20.b99（无通用 hmtnv20.bin）时，返回 None 并记录警告
        qca = self.base / "qca_only_other"
        qca.mkdir()
        (qca / "hmtnv20.b99").write_bytes(b"N" * 128)
        warns = []
        self.assertIsNone(df._select_bluetooth_nvm(qca, board_ext=None, warnings=warns))
        self.assertTrue(any("拒绝混用异板专用射频参数" in w for w in warns))

    def test_sec10_12_13_rtc_anchor_wizard_resilience_and_fastboot_ram_mib(self):
        """第 10、12、13 节：RTC 单调时间成对推算零慢偏；触控控制器容忍坏 JSON 行与改密重连；Fastboot 裸 MiB 内存解析。"""
        # 1) RTC 单调锚点：锚点建立后经过 300 秒组装，采样出的 UTC 必须同步前进 300 秒
        rtc_node = self.base / "rtc_since_epoch"
        rtc_node.write_text("2000\n", encoding="utf-8")
        with patch.object(df.time, "monotonic", return_value=400.0):
            blob = df.collect_rtc_calibration_blob(
                rtc_counter_path=rtc_node,
                reference_utc_anchor=(1_770_000_000.0, 100.0),
            )
        self.assertEqual(struct.unpack("<II", blob), (2000, 1_770_000_300 - 2000))

        # 2) WizardController：单条损坏 JSON 事件不崩溃；代理失败后修改密码重试同一 SSID 必须重新连接
        out = io.StringIO()
        connect_calls = []
        proxy_ok = [False]

        def fake_connect(ssid, psk=None):
            connect_calls.append((ssid, psk))

        def fake_proxy(val):
            if not proxy_ok[0]:
                raise ValueError("proxy_down")
            return ""

        wiz = WizardController(
            out,
            device_info=lambda: dict(
                model="OPD2404", ram_gib=16, total_sectors=60_817_408, battery_percent=80,
                charging=True, unlocked=True, layout="installed_v2", current_slot="a",
                ota_snapshot_pending=False, ota_snapshot_unknown=False, android_gib=64, macos_gib=120,
            ),
            connect=fake_connect,
            proxy_check=fake_proxy,
            runner=Mock(return_value=subprocess.CompletedProcess([], 0, "", "")),
            host_marker=self.base / "no_host",
            beat=Mock(),
        )
        stream = io.StringIO(
            '\n'
            '{"event":"ready"}\n'
            '{"broken_utf8_or_json":\n'
            '{"event":"select_action","action":"upgrade"}\n'
            '{"event":"join_wifi","ssid":"中文网络","psk":"wrongpass123","proxy":"127.0.0.1:7890"}\n'
        )
        wiz.run(stream)
        self.assertEqual(wiz.screen, "network")
        self.assertEqual(connect_calls, [("中文网络", "wrongpass123")])
        proxy_ok[0] = True
        wiz.handle({"event": "join_wifi", "ssid": "中文网络", "psk": "correctpass456", "proxy": ""})
        self.assertEqual(connect_calls, [("中文网络", "wrongpass123"), ("中文网络", "correctpass456")])
        self.assertEqual(wiz.screen, "confirm")

        # 3) Fastboot ram-size 裸 MiB（8192 / 12288 / 16384 / 24576）及带单位格式识别
        for raw_val, expected_gib in (
            ("8", 8),
            ("8GB", 8),
            ("12", 12),
            ("16", 16),
            ("24", 24),
            ("8192", 8),
            ("12288", 12),
            ("16384", 16),
            ("24576", 24),
            ("12288MB", 12),
            ("16384 MiB", 16),
            ("24576MB", 24),
            ("16GB", 16),
            ("24GB", 24),
            (str(16 * GIB), 16),
            (str(24 * GIB), 24),
        ):
            with self.subTest(raw=raw_val):
                self.assertEqual(host.parse_fastboot_ram_gib(raw_val), expected_gib)

    @unittest.skipUnless(
        next((shutil.which(c) for c in ("gcc", "clang", "cc") if shutil.which(c)), None),
        "PATH 中没有 C 编译器",
    )
    def test_headless_ui_utf8_codepoint_backspace(self):
        """第 10 节：选中含中文的 SSID 后单次退格必须删除整个 UTF-8 汉字，不得留下不完整 UTF-8 字节。"""
        cc = next(shutil.which(c) for c in ("gcc", "clang", "cc") if shutil.which(c))
        root_dir = Path(__file__).resolve().parents[1]
        exe = self.base / ("ui_utf8.exe" if os.name == "nt" else "ui_utf8")
        subprocess.run(
            [cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
             str(root_dir / "boot/installer/ui/pad_installer_ui.c"), "-o", str(exe)],
            check=True,
        )
        with subprocess.Popen(
            [str(exe), "--headless", "1600", "1060"],
            cwd=self.base,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding="utf-8",
        ) as ui:
            timer = threading.Timer(15, ui.kill)
            timer.start()
            try:
                ready = json.loads(ui.stdout.readline())
                self.assertEqual(ready["event"], "ready")
                net_frame = {
                    "screen": "network",
                    "wifi_scanning": 0,
                    "wifi_status": "idle",
                    "wifi_connected": "",
                    "proxy": "",
                    "networks": [{"ssid": "Pad 测试", "signal": 95, "secure": 1}],
                }
                ui.stdin.write(json.dumps(net_frame, ensure_ascii=False) + "\n")
                for btn in ("field_ssid", "kb_bksp", "kb_done", "btn_join_wifi"):
                    ui.stdin.write(json.dumps({"tap_id": btn}) + "\n")
                ui.stdin.flush()
                join_msg = json.loads(ui.stdout.readline())
                self.assertEqual(join_msg["event"], "join_wifi")
                self.assertEqual(join_msg["ssid"], "Pad 测")
                ui.stdin.write('{"quit":true}\n')
                ui.stdin.flush()
                self.assertEqual(ui.wait(timeout=10), 0)
            finally:
                timer.cancel()
                if ui.poll() is None:
                    ui.kill()


if __name__ == "__main__":
    unittest.main()
