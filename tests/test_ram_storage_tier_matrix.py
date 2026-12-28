# SPDX-License-Identifier: BSD-2-Clause-Patent
"""8 GB 低配版（含 128 GB / 256 GB）与 24 GB + 1 TB 第三方硬件扩容版全栈分级回归测试。"""

import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from installer import baseline, device_firmware, f2fs_shrink, host, layout
from installer.wizard_controller import WizardController
import detect_pad_device
import pad_install

GIB = layout.GIB
SECTOR = layout.SECTOR


def _base_device(**overrides):
    data = dict(
        model="OPD2404",
        soc="SM8650",
        project_id="23927",
        ram_gib=16,
        storage_gib=460,
        current_slot="a",
        unlocked=True,
        rollback_index=43,
        os_version="16",
        security_patch="2026-04-05",
        android_api=36,
    )
    data.update(overrides)
    return data


def _f2fs_info(total_bytes: int, used_bytes: int) -> f2fs_shrink.F2fsVolumeInfo:
    blocks = total_bytes // f2fs_shrink.F2FS_BLOCK_SIZE
    valid = (used_bytes + f2fs_shrink.F2FS_BLOCK_SIZE - 1) // f2fs_shrink.F2FS_BLOCK_SIZE
    return f2fs_shrink.F2fsVolumeInfo(
        device="/dev/block/by-name/userdata",
        block_size=f2fs_shrink.F2FS_BLOCK_SIZE,
        block_count=blocks,
        total_bytes=total_bytes,
        used_bytes=used_bytes,
        user_block_count=blocks,
        valid_block_count=valid,
        segment_count_main=max(1, blocks // 512),
    )


def _check_unified_diff_hunks(patch_text: str):
    """验证补丁文件每个 hunk 的旧/新行数与 hunk 头严格吻合。"""
    lines = patch_text.split("\n")
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    found = 0
    idx = 0
    while idx < len(lines):
        m = hunk_re.match(lines[idx])
        if not m:
            idx += 1
            continue
        found += 1
        exp_old = int(m.group(2)) if m.group(2) is not None else 1
        exp_new = int(m.group(4)) if m.group(4) is not None else 1
        got_old = 0
        got_new = 0
        idx += 1
        while idx < len(lines) and (got_old < exp_old or got_new < exp_new):
            line = lines[idx]
            if line.startswith(" "):
                got_old += 1
                got_new += 1
            elif line.startswith("-"):
                got_old += 1
            elif line.startswith("+"):
                got_new += 1
            elif line.startswith("\\ No newline"):
                pass
            else:
                raise AssertionError(f"Hunk #{found} 意外行: {line!r}")
            idx += 1
        if (got_old, got_new) != (exp_old, exp_new):
            raise AssertionError(f"Hunk #{found} 行数不符: expected ({exp_old}, {exp_new}), got ({got_old}, {got_new})")
    return found


class RamStorageTierMatrixTest(unittest.TestCase):
    def test_ram_class_and_preflight_for_8g_and_24g_upgraded(self):
        # 1) 8 GB 真机（扣除 carveout 后 7.15~7.55 GiB）与 24 GB 扩容机（21.6~23.4 GiB）精确归档
        for gib_val in (7.15, 7.55):
            self.assertEqual(baseline.ram_class(int(gib_val * GIB)), 8)
            self.assertEqual(detect_pad_device.parse_ram_gib(f"MemTotal: {int(gib_val * 1024 * 1024)} kB\n"), 8)
            dev_only_bytes = _base_device(storage_gib=112)
            dev_only_bytes.pop("ram_gib")
            dev_only_bytes["ram_bytes"] = int(gib_val * GIB)
            self.assertEqual(baseline.evaluate_baseline_and_downgrade(dev_only_bytes).status, "READY")

        for gib_val in (21.6, 22.5, 23.4):
            self.assertEqual(baseline.ram_class(int(gib_val * GIB)), 24)
            self.assertEqual(detect_pad_device.parse_ram_gib(f"MemTotal: {int(gib_val * 1024 * 1024)} kB\n"), 24)

        # 2) 24 GB 扩容机残留原厂 ro.boot.ram_size="8" / "12" 时，HostTransport.query 与 preflight_bootstrap 严禁压低
        for stale_nominal in ("8", "12"):
            with self.subTest(stale_nominal=stale_nominal):
                props = {
                    "ro.product.model": "OPD2404",
                    "ro.product.vendor.model": "OPD2404",
                    "ro.soc.model": "SM8650",
                    "ro.boot.prjname": "23927",
                    "ro.boot.slot_suffix": "_a",
                    "ro.boot.flash.locked": "0",
                    "ro.boot.vbmeta.device_state": "unlocked",
                    "ro.boot.ram_size": stale_nominal,
                    "ro.build.version.sdk": "36",
                    "ro.build.version.release": "16",
                }
                mem_kb = int(22.3 * 1024 * 1024)

                # HostTransport.query
                tr = object.__new__(host.HostTransport)
                tr.serial = "PAD24G01"
                tr.helper = None
                tr.mode = None
                tr.active_slot = None
                tr.root = False
                tr.su = None
                tr.total = 0

                def fake_adb(*args, **kwargs):
                    if args == ("get-state",):
                        return b"device\n"
                    raise AssertionError(f"unexpected adb {args}")

                def fake_text(cmd, **_kw):
                    if cmd == "getprop":
                        return "\n".join(f"[{k}]: [{v}]" for k, v in props.items())
                    if "MemTotal" in cmd:
                        return str(mem_kb)
                    if cmd == "id -u":
                        return "0"
                    if "/metadata/ota/state" in cmd:
                        return "merge_state:absent\nstate:absent\nprobe_done:1"
                    if "battery/capacity" in cmd:
                        return "88"
                    if "battery/status" in cmd:
                        return "Charging"
                    if "logical_block_size" in cmd:
                        return "4096"
                    if "block/sda/size" in cmd:
                        return str(250_000_000 * 8)
                    return ""

                tr._adb = fake_adb
                tr._text = fake_text
                info = tr.query()
                self.assertEqual(info["ram_gib"], 24)
                self.assertEqual(info["total_sectors"], 250_000_000)

                # pad_install.preflight_bootstrap
                def fake_tool(argv, **_kw):
                    tail = argv[3:]
                    out = ""
                    if tail == ["get-state"]:
                        out = "device"
                    elif tail == ["shell", "getprop"]:
                        out = "\n".join(f"[{k}]: [{v}]" for k, v in props.items())
                    elif tail == ["shell", "cat /proc/meminfo"]:
                        out = f"MemTotal:       {mem_kb} kB\n"
                    elif tail == ["shell", "dumpsys", "battery"]:
                        out = "level: 85\nstatus: 2\n"
                    elif tail == ["shell", "id -u"]:
                        out = "0"
                    elif tail[0] == "shell" and "/metadata/ota/state" in tail[-1]:
                        out = "merge_state:absent\nstate:absent\nprobe_done:1"
                    return subprocess.CompletedProcess(argv, 0, out, "")

                args = pad_install.parser().parse_args(["bootstrap", "--serial", "PAD24G01", "--dry-run"])
                boot_info = pad_install.preflight_bootstrap(args, adb=fake_tool, fastboot=fake_tool)
                self.assertEqual(boot_info["ram_gib"], 24)

        # 3) 触控向导欢迎页输出整数 ram_gb = 24
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            wiz = WizardController(
                out,
                device_info=lambda: dict(
                    model="OPD2404", ram_gib=24, total_sectors=250_000_000, battery_percent=90,
                    charging=True, unlocked=True, layout="stock", current_slot="a",
                    ota_snapshot_pending=False, ota_snapshot_unknown=False,
                ),
                host_marker=Path(tmp) / "no-host",
                beat=Mock(),
            )
            wiz.handle({"event": "ready"})
        welcome = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(welcome["screen"], "welcome")
        self.assertIs(type(welcome["ram_gb"]), int)
        self.assertEqual(welcome["ram_gb"], 24)

    def test_128gb_storage_planning_online_shrink_and_insufficient_space(self):
        # 112 GiB 总盘 = 29,360,128 个 4 KiB 扇区
        total_sectors = 112 * GIB // SECTOR
        gpt = layout.parse_gpt(*layout.build_synthetic_gpt(total_sectors), total_sectors)
        self.assertEqual(layout.default_android_gib(total_sectors * SECTOR), 32)

        # 1) 默认规划：Android 32 GiB，macOS Data >= 45 GiB（> 32 GiB）
        plan = layout.plan_layout(gpt)
        after = plan.gpt
        self.assertTrue(0 <= after.userdata.size_bytes - 32 * GIB < 8 << 20)
        self.assertGreaterEqual(after.by_name("unixnu-data").size_bytes, 45 * GIB)

        # 2) 纯 macOS 模式在 128 GB 盘上顺利规划
        pure = layout.plan_layout(gpt, pure_macos=True).gpt
        self.assertEqual(pure.userdata.size_bytes // GIB, layout.MIN_PURE_MACOS_ANDROID_GIB)
        self.assertGreaterEqual(pure.by_name("unixnu-data").size_bytes, 70 * GIB)

        # 3) 保留 15 GiB Android 数据：compute_safe_android_bounds 与 _online_target_bytes 全部无越界通过
        vol_15g = _f2fs_info(gpt.userdata.size_bytes, 15 * GIB)
        bounds = f2fs_shrink.compute_safe_android_bounds(
            total_sectors, vol_15g, userdata_first_lba=gpt.userdata.first_lba, last_usable_lba=gpt.last_usable_lba
        )
        self.assertEqual(bounds.default_android_bytes, 32 * GIB)
        self.assertLessEqual(bounds.min_android_bytes, bounds.default_android_bytes)
        self.assertLessEqual(bounds.default_android_bytes, bounds.max_android_bytes)

        auto_args = SimpleNamespace(android_gib=None, data_gib=None, mode="host-usb")
        target = pad_install._online_target_bytes(gpt, auto_args, bounds.min_android_bytes)
        self.assertGreaterEqual(target, 32 * GIB)
        self.assertLessEqual(target, bounds.max_android_bytes)

        # 4) 触控向导 128 GB 保留数据与加密锁盘（清空模式）默认均落到 32 GiB 且无异常
        for locked in (False, True):
            out = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp:
                probe_fn = (
                    Mock(side_effect=f2fs_shrink.F2fsMetadataLockedError("locked"))
                    if locked else Mock(return_value=vol_15g)
                )
                wiz = WizardController(
                    out,
                    device_info=lambda: dict(
                        model="OPD2404", ram_gib=8, total_sectors=total_sectors, battery_percent=80,
                        charging=True, unlocked=True, layout="stock", current_slot="a",
                        ota_snapshot_pending=False, ota_snapshot_unknown=False,
                        userdata_first_lba=gpt.userdata.first_lba, last_usable_lba=gpt.last_usable_lba,
                    ),
                    probe=probe_fn,
                    host_marker=Path(tmp) / "no-host",
                    beat=Mock(),
                )
                wiz.handle({"event": "ready"})
                wiz.handle({"event": "select_action", "action": "install"})
            frame = json.loads(out.getvalue().splitlines()[-1])
            self.assertEqual(frame["screen"], "storage")
            self.assertEqual(frame["android_gib"], 32)
            self.assertGreaterEqual(frame["macos_gib"], 32)

        # 5) Android 已用 55 GiB（超出 128 GB 保留空间安全上限）时优雅报空间不足
        vol_55g = _f2fs_info(gpt.userdata.size_bytes, 55 * GIB)
        with self.assertRaises(f2fs_shrink.F2fsInsufficientSpaceError):
            f2fs_shrink.compute_safe_android_bounds(
                total_sectors, vol_55g, userdata_first_lba=gpt.userdata.first_lba, last_usable_lba=gpt.last_usable_lba
            )

    def test_1tb_storage_64bit_planning_and_large_custom_budgets(self):
        # 250,000,000 个 4 KiB 扇区 ≈ 953.67 GiB (标称 1 TB UFS)
        total_sectors = 250_000_000
        gpt = layout.parse_gpt(*layout.build_synthetic_gpt(total_sectors), total_sectors)
        self.assertEqual(layout.default_android_gib(total_sectors * SECTOR), 128)

        # 默认规划：Android 128 GiB，macOS Data ~790+ GiB
        default_plan = layout.plan_layout(gpt).gpt
        self.assertTrue(0 <= default_plan.userdata.size_bytes - 128 * GIB < 8 << 20)
        self.assertGreater(default_plan.by_name("unixnu-data").size_bytes, 780 * GIB)

        # 手动超大自定义分区预算（data_gib = 850 / android_gib = 800）
        big_data = layout.plan_layout(gpt, macos_gib=850 + 19).gpt
        self.assertGreaterEqual(big_data.by_name("unixnu-data").size_bytes, 850 * GIB)
        big_android = layout.plan_layout(gpt, android_gib=800).gpt
        self.assertEqual(big_android.userdata.size_bytes // GIB, 800)

        # F2FS 64 位在线缩容块数无截断
        sb_1tb = {
            "block_count": gpt.userdata.size_bytes // f2fs_shrink.F2FS_BLOCK_SIZE,
            "log_blocks_per_seg": 9,
            "segs_per_sec": 1,
        }
        ioctl_blocks = f2fs_shrink.compute_online_resize_blocks(sb_1tb, 500 * GIB, min_bytes=128 * GIB)
        self.assertIsNotNone(ioctl_blocks)
        self.assertLessEqual(ioctl_blocks * f2fs_shrink.F2FS_BLOCK_SIZE, 500 * GIB)
        self.assertGreaterEqual(ioctl_blocks * f2fs_shrink.F2FS_BLOCK_SIZE, 499 * GIB)

        # _probe_online_layout_budget 允许最高 850+ GiB 的 data/android
        def fake_1tb_adb(argv, **_kw):
            cmd = argv[-1]
            if "block/sda/size" in cmd:
                return subprocess.CompletedProcess(argv, 0, f"{total_sectors * 8}\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "")

        budget = pad_install._probe_online_layout_budget(
            dict(mode="device", serial="PAD1TB01"),
            keep_android_data=False,
            adb=fake_1tb_adb,
        )
        self.assertIsNotNone(budget)
        self.assertEqual(budget["auto_android_gib"], 128)
        self.assertGreaterEqual(budget["max_data_gib"], 850)
        self.assertGreaterEqual(budget["max_android_gib"], 800)

        # 触控向导 1 TB 盘无 512 GiB 上限截断
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            wiz = WizardController(
                out,
                device_info=lambda: dict(
                    model="OPD2404", ram_gib=24, total_sectors=total_sectors, battery_percent=95,
                    charging=True, unlocked=True, layout="stock", current_slot="a",
                    ota_snapshot_pending=False, ota_snapshot_unknown=False,
                    userdata_first_lba=gpt.userdata.first_lba, last_usable_lba=gpt.last_usable_lba,
                ),
                probe=Mock(side_effect=f2fs_shrink.F2fsMetadataLockedError("locked")),
                host_marker=Path(tmp) / "no-host",
                beat=Mock(),
            )
            wiz.handle({"event": "ready"})
            wiz.handle({"event": "select_action", "action": "install"})
        frame = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(frame["screen"], "storage")
        self.assertEqual(frame["android_gib"], 128)
        self.assertGreaterEqual(frame["macos_gib"], 780)
        self.assertGreaterEqual(frame["max_android_gib"], 800)

    def test_board_toml_owned_memory_and_memory_envelope_tiers(self):
        board = tomllib.loads((ROOT / "board.toml").read_text(encoding="utf-8"))
        owned_size = int(board["payload"]["adt"]["owned_memory_size"], 0)
        self.assertLessEqual(owned_size, 0x180000000)
        self.assertEqual(board["installer"]["min_ram_gib"], 8)
        self.assertEqual(board["installer"]["min_storage_gib"], 100)

        # 1) 8 GB（低段 ~532 MiB + 高段 6 GiB 含 170 MiB 空洞）
        banks_8g = [
            (0x816e0000, 0x320000),
            (0x84a00000, 0x21100000),
            (0x880000000, 0x2f700000),
            (0x8b0000000, 0x5f00000),
            (0x8c0000000, 0x140000000),
        ]
        low, high, window = device_firmware.memory_envelope(banks_8g, require_hw=True)
        self.assertEqual(window, 6 * GIB)
        self.assertEqual(high, 0xa00000000)
        self.assertEqual(low, 0x816e0000)

        # 2) 24 GB 紧凑（高段 22 GiB：0x880000000..0xE00000000）
        banks_24g_compact = [
            (0x84a00000, 0x21400000),
            (0x880000000, 0x2f700000),
            (0x8b0000000, 0x5f00000),
            (0x8c0000000, 0x540000000),
        ]
        _, high24, win24 = device_firmware.memory_envelope(banks_24g_compact, require_hw=True)
        self.assertEqual((high24, win24), (0xe00000000, 22 * GIB))

        # 3) 24 GB 非对称双 Rank（含 2 GiB 及 4 GiB Rank 间隙，终点 <= 64 GiB）
        banks_24g_gap2g = [
            (0x84a00000, 0x21400000),
            (0x880000000, 14 * GIB),       # 0x880000000..0xC00000000
            (0xc80000000, 8 * GIB),        # 跳过 2 GiB 空洞，0xC80000000..0xE80000000
        ]
        _, high_g2, win_g2 = device_firmware.memory_envelope(banks_24g_gap2g, require_hw=True)
        self.assertEqual((high_g2, win_g2), (0xe80000000, 24 * GIB))

        banks_24g_gap4g = [
            (0x84a00000, 0x21400000),
            (0x880000000, 14 * GIB),       # 0x880000000..0xC00000000
            (0xd00000000, 8 * GIB),        # 跳过 4 GiB 空洞，0xD00000000..0xF00000000 (60 GiB <= 64 GiB)
        ]
        _, high_g4, win_g4 = device_firmware.memory_envelope(banks_24g_gap4g, require_hw=True)
        self.assertEqual((high_g4, win_g4), (0xf00000000, 26 * GIB))

        # 4) 超过 36-bit SMMU 64 GiB PA 上限（0x1000000000）必须拒绝
        banks_over_64g = [
            (0x84a00000, 0x21400000),
            (0x880000000, 14 * GIB),
            (0xe80000000, 8 * GIB),        # 终点 0x1080000000 (66 GiB > 64 GiB)
        ]
        with self.assertRaisesRegex(ValueError, "36-bit|0x1000000000"):
            device_firmware.memory_envelope(banks_over_64g, require_hw=True)

        # 5) UEFI PadProbeResetDxe.c 已声明并应用 PAD_SMMU_PA_LIMIT 36-bit 钳制
        dxe_src = (
            ROOT / "firmware/Platforms/OnePlus/caihongPkg/Drivers/PadProbeResetDxe/PadProbeResetDxe.c"
        ).read_text(encoding="utf-8")
        self.assertIn("PAD_SMMU_PA_LIMIT", dxe_src)
        self.assertIn("0x1000000000ULL", dxe_src)

    def test_pad_memory_tiers_header_c_runtime_and_static_contract(self):
        header_path = ROOT / "package/PadMemoryTiers.h"
        slab_path = ROOT / "package/PadA750SlabPool.inc"
        header_src = header_path.read_text(encoding="utf-8")
        slab_src = slab_path.read_text(encoding="utf-8")

        self.assertIn("opd2404_clamp_compressor_limit_pages", header_src)
        self.assertIn("opd2404_select_a750_slab_tiers", header_src)
        self.assertIn('#include "PadMemoryTiers.h"', slab_src)
        self.assertIn("opd2404_select_a750_slab_tiers(max_mem", slab_src)
        self.assertIn("constexpr uint32_t kMaxSlabs = 2048u;", slab_src)

        cc = next((shutil.which(c) for c in ("gcc", "clang", "cc", "g++") if shutil.which(c)), None)
        if cc is None:
            return

        c_code = r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include "PadMemoryTiers.h"

int main(void) {
    const uint32_t page = 16384u;
    const uint32_t cfg = 524288u; /* 8 GiB in 16 KiB pages */
    uint32_t boot = 0, cap = 0;

    /* 8 GB SKU (~6.35 GiB usable) */
    const uint64_t mem_8g = (uint64_t)(6.35 * 1024.0 * 1024.0 * 1024.0);
    uint32_t comp_8g = opd2404_clamp_compressor_limit_pages(cfg, mem_8g, page);
    assert(comp_8g == (uint32_t)((mem_8g / page) / 2ULL));
    assert(comp_8g < 210000u && comp_8g > 200000u);
    opd2404_select_a750_slab_tiers(mem_8g, &boot, &cap);
    assert(boot == 256u && cap == 640u);

    /* 12 GB SKU (~10.35 GiB usable) */
    const uint64_t mem_12g = (uint64_t)(10.35 * 1024.0 * 1024.0 * 1024.0);
    uint32_t comp_12g = opd2404_clamp_compressor_limit_pages(cfg, mem_12g, page);
    assert(comp_12g == (uint32_t)((mem_12g / page) / 2ULL));
    opd2404_select_a750_slab_tiers(mem_12g, &boot, &cap);
    assert(boot == 768u && cap == 1280u);

    /* 16 GB SKU (~14.35 GiB usable): strictly preserve 16 GB baseline */
    const uint64_t mem_16g = (uint64_t)(14.35 * 1024.0 * 1024.0 * 1024.0);
    uint32_t comp_16g = opd2404_clamp_compressor_limit_pages(cfg, mem_16g, page);
    assert(comp_16g == (uint32_t)((mem_16g / page) / 2ULL));
    opd2404_select_a750_slab_tiers(mem_16g, &boot, &cap);
    assert(boot == 1408u && cap == 1792u);

    /* Unknown (0) fallback keeps 16 GB baseline */
    opd2404_select_a750_slab_tiers(0ULL, &boot, &cap);
    assert(boot == 1408u && cap == 1792u);
    assert(opd2404_clamp_compressor_limit_pages(cfg, 0ULL, page) == cfg);

    /* 24 GB SKU (~22.35 GiB usable): capped at 8 GiB VA budget (524288) */
    const uint64_t mem_24g = (uint64_t)(22.35 * 1024.0 * 1024.0 * 1024.0);
    uint32_t comp_24g = opd2404_clamp_compressor_limit_pages(cfg, mem_24g, page);
    assert(comp_24g == cfg);
    opd2404_select_a750_slab_tiers(mem_24g, &boot, &cap);
    assert(boot == 1536u && cap == 2048u);

    printf("OK\n");
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test_tiers.c"
            exe = Path(tmp) / ("test_tiers.exe" if os.name == "nt" else "test_tiers")
            src.write_text(c_code, encoding="utf-8", newline="\n")
            std_flag = "-std=c++17" if Path(cc).stem.lower().endswith("++") else "-std=c11"
            subprocess.run(
                [cc, std_flag, "-O2", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT / "package"), str(src), "-o", str(exe)],
                check=True,
            )
            res = subprocess.run([str(exe)], check=True, capture_output=True, text=True)
            self.assertEqual(res.stdout.strip(), "OK")

    def test_patches_lf_format_hunk_integrity_and_registration(self):
        patch_files = (
            ROOT / "patches/xnu/opd2404-dynamic-compressor-limit.patch",
            ROOT / "firmware/patches/darwinboot-opd2404-window.patch",
            ROOT / "patches/adreno-metal/opd2404-surface-cache-budget.patch",
        )
        for path in patch_files:
            with self.subTest(patch=path.name):
                raw = path.read_bytes()
                self.assertNotIn(b"\r", raw, f"{path.name} 包含 CRLF 换行")
                text = raw.decode("utf-8")
                self.assertGreater(_check_unified_diff_hunks(text), 0)

        # 验证登记关系
        xnu_series = (ROOT / "patches/xnu/series").read_text(encoding="utf-8").splitlines()
        self.assertIn("opd2404-dynamic-compressor-limit.patch", xnu_series)

        xnu_patch = (ROOT / "patches/xnu/opd2404-dynamic-compressor-limit.patch").read_text(encoding="utf-8")
        self.assertIn("\t\tuint64_t dynamic_max_pages = (max_mem / PAGE_SIZE) / 2;", xnu_patch)

        win_patch = (ROOT / "firmware/patches/darwinboot-opd2404-window.patch").read_text(encoding="utf-8")
        self.assertIn("0x780000000ULL", win_patch)
        payload_script = (ROOT / "scripts/build_pad_storage_payload.py").read_text(encoding="utf-8")
        self.assertIn("0x780000000", payload_script)

        surf_patch = (ROOT / "patches/adreno-metal/opd2404-surface-cache-budget.patch").read_text(encoding="utf-8")
        self.assertIn("padSurfaceCacheBytes()", surf_patch)
        self.assertIn("128ull<<20", surf_patch)
        self.assertIn("256ull<<20", surf_patch)
        surf_script = (ROOT / "scripts/build_pad_surface_cache.py").read_text(encoding="utf-8")
        self.assertIn("opd2404-surface-cache-budget.patch", surf_script)


if __name__ == "__main__":
    unittest.main()
