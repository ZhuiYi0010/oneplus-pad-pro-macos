# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.53 启动 20% 进度条重启根因修复与 NVRAM 崩溃持久化回归测试。"""

import argparse
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from textwrap import dedent
from types import SimpleNamespace
import unittest

from installer import _toml, prebuilt
from tests.synthetic_fixtures import BOOT_TOML


ROOT = Path(__file__).resolve().parents[1]


def desktop_args(*flags):
    """执行构建脚本的实际参数分支，省去硬件采集、内核检查与镜像写入。"""
    source = (ROOT / "scripts/build_pad_storage_payload.py").read_text(encoding="utf-8")
    board = _toml.loads((ROOT / "board.toml").read_text(encoding="utf-8"))
    env = dict(argparse=argparse, os=os, Path=Path, ctx=SimpleNamespace(board=board),
               display=True, trace=True, ufs_poll=False, graphics_console=True,
               checkpoint="graphics-console-trace", payload=SimpleNamespace(check_args=" ".join))

    def run(start, stop):
        pos = source.index(start)
        exec(dedent(source[pos:source.index(stop, pos)]), env)

    run("    parser = argparse.ArgumentParser(", "    opts = parser.parse_args()")
    env["opts"] = env["parser"].parse_args([
        "--direct-ufs", "--graphics-console-trace", "--cpu-count", "8", "--spi-ipis",
        "--a750-graphics", "--a750-metal-runtime", "addon.json", "--panel-120hz", "--dpu-scanout", "2",
        *flags])
    run("    if opts.stay_in_macos:", "    args = cli.parser()")
    run('    ctx.board["payload"]["kernel_args"] += ["native-source-storage=1"', "        direct_args = ")
    run('    ctx.board["payload"]["kernel_args"] += ["data-persist=2"]', "    runtime_dir = ")
    run('        ctx.board["payload"]["kernel_args"].append("gpu-addon=1")', "    check_kernel_args(ctx.board)")
    run("def check_kernel_args(", "CHECK_LIVE_MMU =")
    return board, env["check_kernel_args"]


class Boot20RegressionTests(unittest.TestCase):
    def test_boot_config_requires_acm_but_accepts_aks_from_adt(self):
        base = BOOT_TOML.decode("utf-8")
        self.assertEqual(prebuilt.audit_boot_config(base), base)
        for token in ("aks-data-identity=1", "aks-keybag=1"):
            key = token.split("=", 1)[0]
            with self.subTest(duplicate=key), self.assertRaises(prebuilt.ComplianceError):
                prebuilt.audit_boot_config(base.replace(token, f"{token} {token}"))
            with self.subTest(conflict=key), self.assertRaises(prebuilt.ComplianceError):
                prebuilt.audit_boot_config(base.replace(token, f"{key}=0"))
            base = base.replace(token + " ", "")
        self.assertEqual(prebuilt.audit_boot_config(base), base)
        for token in ("offline-key-events=1", "aks=1", "aks-sls=3", "acm_fastsim=1"):
            key, val = token.split("=", 1)
            bad = f"{key}=0"
            for replacement in ("", bad, f"{token} {token}"):
                with self.subTest(required=token, replacement=replacement), self.assertRaises(prebuilt.ComplianceError):
                    prebuilt.audit_boot_config(base.replace(token, replacement))

    def test_firmware_handoff_budget(self):
        template = BOOT_TOML.decode()
        args = _toml.loads(template)["entry"][0]["args"]
        full = args + " " + "x" * (999 - len(args))
        self.assertEqual(len(full.encode()), 1000)
        self.assertLess(len((full + " pad-attempt=1").encode()), 1024)
        prebuilt.audit_boot_config(template.replace(args, full))
        with self.assertRaisesRegex(prebuilt.ComplianceError, "1000"):
            prebuilt.audit_boot_config(template.replace(args, full + "x"))

    def test_resident_desktop_boot_budget(self):
        for stay in ((), ("--stay-in-macos",)):
            for ca in ((), ("--triple-buffer",), ("--triple-buffer", "--free-wakeup")):
                with self.subTest(stay=stay, ca=ca):
                    board, check = desktop_args(*stay, *ca)
                    line = check(board)
                    self.assertEqual(len(board["payload"]["text_fixups"]), 2)
                    self.assertNotIn("text-fixup", line)
                    self.assertNotIn("dyld_shared_cache", line)
                    self.assertLessEqual(len(line.encode()), 1000)
                    self.assertLess(len((line + " pad-attempt=1").encode()), 1024)
                    for arg in ("serial=3", "exec-log=1", "opd2404-page-diag=1", "opd2404-boot-trace=1"):
                        self.assertEqual(line.split().count(arg), 1)
                    if stay:
                        self.assertIn("opd2404-desktop-window=1", line.split())
                        self.assertTrue("opd2404-scanout-capture=1" in line.split() or
                                        board["adt"]["defaults"]["u32"].get("opd2404-scanout-capture") == 1)
                    template = BOOT_TOML.decode()
                    prebuilt.audit_boot_config(template.replace(_toml.loads(template)["entry"][0]["args"], line))
                    board["payload"]["kernel_args"].append("x" * (1000 - len(line.encode())))
                    with self.assertRaisesRegex(SystemExit, "1000"):
                        check(board)

    def test_direct_ufs_data_nvram_panic_write_and_bounded_volume_wait(self):
        src = (ROOT / "package/DirectUfsData.inc").read_text(encoding="utf-8")
        self.assertIn("extern \"C\" int opd2404_nvram_slot_write (unsigned slot, const void *page4k, bool emergency)", src)
        self.assertIn("extern \"C\" int opd2404_nvram_panic_write (const void *page4k)", src)
        self.assertIn("if (!page4k || slot < 3U || slot >= kPadNvramBlocks) return EINVAL;", src)
        self.assertIn("if (targetLba < gPadNvramFirst + 3ULL || targetLba > gPadNvramLast || targetLba > 0xffffffffULL) return EINVAL;", src)
        self.assertIn("gHostPanic = true;", src)
        self.assertIn("kMaxAttempts = 200U", src)
        self.assertIn("IOSleep (50);", src)

    def test_v0654_dynamic_vnodes_watchdog_decouple_and_lf_guard(self):
        series = (ROOT / "patches/xnu/series").read_text(encoding="utf-8").splitlines()
        self.assertIn("opd2404-dynamic-vnodes.patch", series)
        self.assertIn("opd2404-prune-legacy-vulkan-dylib.patch", series)
        patch_src = (ROOT / "patches/xnu/opd2404-dynamic-vnodes.patch").read_text(encoding="utf-8")
        self.assertIn("#if defined(XNU_PAD_DIRECT_UFS) && XNU_PAD_DIRECT_UFS", patch_src)
        self.assertIn("263168", patch_src)
        self.assertNotIn("kern.maxvnodes=", patch_src)
        prune_src = (ROOT / "patches/xnu/opd2404-prune-legacy-vulkan-dylib.patch").read_text(encoding="utf-8")
        self.assertIn("libvulkan_freedreno.dylib", prune_src)
        self.assertIn("pruned stale legacy libvulkan_freedreno.dylib", prune_src)

        r3_src = (ROOT / "scripts/build_pad_native_metal_r3.py").read_text(encoding="utf-8")
        self.assertIn('NativeAdrenoMetal.publish', r3_src)
        self.assertIn('write_bytes(b"1\\n")', r3_src)

        from scripts import build_pad_release
        from tests.synthetic_fixtures import make_board_userland
        import shutil
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stage_dir = root / "stage"
            make_board_userland(stage_dir)
            good_arc = root / "good.tar.zst"
            prebuilt.pack_archive(stage_dir, good_arc, kind="userland")
            build_pad_release._audit_userland_archive(good_arc, require_all_packages=True)

            # 缺少 NativeAdrenoMetal.publish 必须拦截
            marker = stage_dir / "addon/GPUBundles/NativeAdrenoMetal.publish"
            marker.unlink()
            bad_no_marker = root / "no-marker.tar.zst"
            prebuilt.pack_archive(stage_dir, bad_no_marker, kind="userland")
            with self.assertRaises(prebuilt.ComplianceError):
                build_pad_release._audit_userland_archive(bad_no_marker, require_all_packages=True)
            marker.write_bytes(b"1\n")

            # 混入旧版 libvulkan_freedreno.dylib 必须拦截
            bundle_bin = stage_dir / "addon/GPUBundles/NativeAdrenoMetal.bundle/Contents/MacOS/NativeAdrenoMetal"
            legacy_vk = bundle_bin.parent / "libvulkan_freedreno.dylib"
            legacy_vk.write_bytes(b"legacy")
            bad_legacy = root / "legacy-vk.tar.zst"
            prebuilt.pack_archive(stage_dir, bad_legacy, kind="userland")
            with self.assertRaises(prebuilt.ComplianceError):
                build_pad_release._audit_userland_archive(bad_legacy, require_all_packages=True)
            legacy_vk.unlink()

            # 主程序无有效 Mach-O 签名必须拦截
            orig_bin = bundle_bin.read_bytes()
            bundle_bin.write_bytes(b"stub")
            bad_stub = root / "bad-stub.tar.zst"
            prebuilt.pack_archive(stage_dir, bad_stub, kind="userland")
            with self.assertRaises(prebuilt.ComplianceError):
                build_pad_release._audit_userland_archive(bad_stub, require_all_packages=True)
            bundle_bin.write_bytes(orig_bin)

            # 整个 GPU bundle 缺失在 require_all_packages=True 下必须拦截
            shutil.rmtree(stage_dir / "addon/GPUBundles/NativeAdrenoMetal.bundle")
            bad_missing_bundle = root / "missing-bundle.tar.zst"
            prebuilt.pack_archive(stage_dir, bad_missing_bundle, kind="userland")
            with self.assertRaises(prebuilt.ComplianceError):
                build_pad_release._audit_userland_archive(bad_missing_bundle, require_all_packages=True)

        wdt_src = (ROOT / "package/PadWatchdog.cpp").read_text(encoding="utf-8")
        self.assertNotIn("if (!frequency || frequency > UINT32_MAX || !PadGunyahWatchdog::enabled())", wdt_src)
        self.assertIn("gPadGunyahProbed", wdt_src)
        self.assertIn("gPadGunyahAvailable", wdt_src)
        self.assertIn("__atomic_store_n(&opd2404_watchdog_last_extend_tick, 0ULL, __ATOMIC_RELEASE);", wdt_src)

        base = BOOT_TOML.decode("utf-8")
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.audit_boot_config(base.replace("\n", "\r\n"))
        with self.assertRaises(prebuilt.ComplianceError):
            prebuilt.audit_boot_config("\ufeff" + base)
        for forbidden in ("opd2404-panic-to-android=1", "opd2404-autoverify-sec=95"):
            with self.subTest(forbidden=forbidden), self.assertRaises(prebuilt.ComplianceError):
                prebuilt.audit_boot_config(base.replace("gpu-addon=1", f"gpu-addon=1 {forbidden}"))

    def test_boot_trace_uses_nvram_panic_write_and_safe_pmic_wdt_rollback(self):
        src = (ROOT / "package/PadUfsBootTrace.inc").read_text(encoding="utf-8")
        self.assertIn("opd2404_nvram_panic_write(&sample);", src)
        self.assertNotIn("hostWrite4k(0, gPadNvramFirst + 3ULL", src)
        self.assertIn("const bool cfgMatched =", src)
        self.assertIn("return stage == 1 || stage == -9;", src)
        self.assertIn("if (padPmicWdtUsable()) padPmicWdtSleepEnable(false);", src)
        self.assertIn("armcpu_wdt_cpu0_cnt, __ATOMIC_ACQUIRE) > initCpu0Cnt", src)

    def test_gpu_state_machine_and_dpu_clock_and_error_code_contracts(self):
        gfx = (ROOT / "package/PadA750Graphics.inc").read_text(encoding="utf-8")
        self.assertIn("if (status == kIOReturnSuccess && padA750GraphicsLive)", gfx)
        self.assertIn("padA750GraphicsLive = false;", gfx)

        coh = (ROOT / "package/PadA750Coherence.inc").read_text(encoding="utf-8")
        self.assertIn("native_adreno_owned_coherent = 0;", coh)
        self.assertIn("native_adreno_io_coherent = 0;", coh)

        vblank = (ROOT / "package/PadDpuVblank.inc").read_text(encoding="utf-8")
        self.assertIn("mrs %0, cntvct_el0", vblank)
        self.assertNotIn("mrs %0, cntpct_el0", vblank)

        tables = (ROOT / "package/PadDpuTables.inc").read_text(encoding="utf-8")
        self.assertNotIn("0xdead00", tables.lower())
        self.assertIn("0x7ead0010", tables)

        for rel in ("package/PadDpuScanout.inc", "package/PadDp.cpp", "package/PadExternalDisplay.cpp"):
            body = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("0xFFFF0000u", body)

        ks = (ROOT / "package/keystore/PadKeyStoreProbe.cpp").read_text(encoding="utf-8")
        self.assertIn('PE_get_default("aks"', ks)
        self.assertIn('PE_get_default("aks-sls"', ks)
        self.assertIn('PE_get_default("offline-key-events"', ks)

    def test_read_pad_boot_trace_nvram_panic_parser(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            nvram = bytearray(10 * 4096)
            msg = b"OPD2404 WATCHDOG RESET: reason=test-case uptime_ms=12345\n"
            hdr = struct.pack("<8sQIIII", b"PADBTPAN", 0x4F50443234303450, 255, len(msg), 4, 9)
            nvram[3 * 4096:3 * 4096 + len(hdr)] = hdr
            nvram[3 * 4096 + len(hdr):3 * 4096 + len(hdr) + len(msg)] = msg

            dmesg = b"[38.100000]: kernel msgbuf sample ok\n"
            mhdr = struct.pack("<8sII", b"PADBTMSG", 0, len(dmesg))
            nvram[4 * 4096:4 * 4096 + len(mhdr)] = mhdr
            nvram[4 * 4096 + len(mhdr):4 * 4096 + len(mhdr) + len(dmesg)] = dmesg

            halt = b"OPD2404 HALT TRACE: uptime_ms=95000\n"
            hhdr = struct.pack("<8sQIIII", b"PADBTHLT", 0x4F50443234303450, 254, len(halt), 5, 9)
            nvram[8 * 4096:8 * 4096 + len(hhdr)] = hhdr
            nvram[8 * 4096 + len(hhdr):8 * 4096 + len(hhdr) + len(halt)] = halt

            live = b"OPD2404 LIVE: uptime_ms=96000 desktop=1\n"
            lhdr = struct.pack("<8sQIIII", b"PADBTLIV", 0x4F50443234303450, 24, len(live), 5, 9)
            nvram[9 * 4096:9 * 4096 + len(lhdr)] = lhdr
            nvram[9 * 4096 + len(lhdr):9 * 4096 + len(lhdr) + len(live)] = live

            img = tmp / "macos_nvram.bin"
            img.write_bytes(nvram)
            out_dir = tmp / "out"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts/read_pad_boot_trace.py"),
                 "--nvram-panic", str(img), "--output", str(out_dir)],
                capture_output=True, text=True, check=True,
            )
            parsed = json.loads(proc.stdout)
            self.assertTrue(parsed["present"])
            self.assertEqual(parsed["display_stage"], 4)
            self.assertEqual(parsed["ufs_step"], 9)
            self.assertIn("reason=test-case", parsed["text"])
            self.assertEqual((out_dir / "xnu-panic.log").read_text(encoding="utf-8"), parsed["text"])
            self.assertIn("kernel msgbuf sample ok", parsed["msgbuf"])
            self.assertIn("uptime_ms=95000", parsed["halt"]["text"])
            self.assertIn("desktop=1", parsed["live"]["text"])

    def test_hide_no_effaceable_storage_and_ufs_bist_mask(self):
        series = (ROOT / "patches/xnu/series").read_text(encoding="utf-8").splitlines()
        self.assertIn("opd2404-hide-no-effaceable-storage.patch", series)
        patch = (ROOT / "patches/xnu/opd2404-hide-no-effaceable-storage.patch").read_text(encoding="utf-8")
        self.assertIn('removeProperty("no-effaceable-storage")', patch)
        self.assertIn("opd2404-apfs-no-effaceable", patch)
        self.assertIn("#if defined(XNU_PAD_DIRECT_UFS) && XNU_PAD_DIRECT_UFS", patch)
        # Preserve template ADT compatibility for existing v0.6.66-v0.6.70 online updaters.
        board = (ROOT / "board.toml").read_text(encoding="utf-8")
        self.assertIn("no-effaceable-storage = 1", board)
        self.assertIn("aks-data-identity = 1", board)
        recover = (ROOT / "package/PadUfsRecover.inc").read_text(encoding="utf-8")
        self.assertIn("read32 (ice, kPadIceRegBist) & 0xf0000000U", recover)
        trace = (ROOT / "package/PadUfsBootTrace.inc").read_text(encoding="utf-8")
        self.assertIn("if (!padNvramLayoutValid() || !gHost.ready || gHost.poisoned || gSlotCount < 2) return;", trace)
        self.assertIn("if (opd2404_nvram_panic_write(&sample) == 0)", trace)


if __name__ == "__main__":
    unittest.main()
