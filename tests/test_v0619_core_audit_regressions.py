# SPDX-License-Identifier: BSD-2-Clause-Patent
"""v0.6.19 双引擎核心审查回归测试：覆盖安装主路径、首启 Wi-Fi/OSK、F2FS 下界、三方 ROM 与窄编码容错。"""

import ast
import io
from pathlib import Path
import unittest
from unittest.mock import patch

from installer import baseline, executor, f2fs_shrink as fs, host, layout
from installer.wizard_controller import WizardController

ROOT = Path(__file__).resolve().parents[1]


class CoreAuditRegressionTests(unittest.TestCase):
    def test_pad_install_host_usb_does_not_clobber_raw_userdata_var(self):
        # Gemini-R1-01: 确保 prepare_encrypted_userdata_online 中 host-usb 循环不再覆写 raw 块设备变量
        src = (ROOT / "scripts/pad_install.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "prepare_encrypted_userdata_online")
        for node in ast.walk(fn):
            if isinstance(node, ast.For):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Assign):
                        for tgt in inner.targets:
                            if isinstance(tgt, ast.Name) and tgt.id == "raw":
                                self.fail("for 循环内覆写了外层 userdata 块设备路径变量 raw")

    def test_baseline_allows_third_party_marketing_name_but_rejects_model_conflict(self):
        # Gemini-R1-05: 第三方魔改 ColorOS 15 ROM 将 ro.product.model 改为营销名时采纳 vendor 型号
        hw = baseline.android_hardware({
            "ro.product.model": "OnePlus Pad Pro",
            "ro.product.vendor.model": "OPD2404",
            "ro.soc.model": "SM8650",
        })
        self.assertEqual(hw["model"], "OPD2404")
        # 仍严格拦截跨硬件型号混刷冲突
        with self.assertRaises(ValueError):
            baseline.android_hardware({"ro.product.model": "OPD2404", "ro.product.vendor.model": "OPD2403"})
        with self.assertRaises(ValueError):
            baseline.android_hardware({"ro.product.model": "PJD110", "ro.product.vendor.model": "OPD2404"})

    def test_detect_android_su_supports_magisk_ksu_apatch_paths(self):
        # Gemini-R1-10: 覆盖常见 Magisk/KSU/APatch su 路径
        self.assertIn("/data/adb/ksu/bin/su", host.ANDROID_SU_CANDIDATES)
        self.assertIn("/data/adb/ap/bin/su", host.ANDROID_SU_CANDIDATES)
        self.assertIn("/sbin/su", host.ANDROID_SU_CANDIDATES)
        detected = host.detect_android_su(lambda cmd: "0" if cmd.startswith("/data/adb/ksu/bin/su ") else "2000")
        self.assertEqual(detected, "/data/adb/ksu/bin/su")

    def test_f2fs_online_resize_checks_post_rounding_minimum_bound(self):
        # Codex-R1-05: 按 F2FS 区段向下取整后若低于安全下界，必须抛出 F2fsInsufficientSpaceError
        sb = {"block_count": (100 << 30) // 4096 + 100, "log_blocks_per_seg": 9, "segs_per_sec": 32}
        # 区段大小 = 512 * 32 = 16384 块 = 64 MiB；目标 32 GiB，向下取整后少于 32 GiB（含余量）
        target = 32 << 30
        with self.assertRaises(fs.F2fsInsufficientSpaceError):
            fs.compute_online_resize_blocks(sb, target, min_bytes=target)
        # 目标留有 64 MiB 以上区段余地时正常返回
        blocks = fs.compute_online_resize_blocks(sb, target + (64 << 20), min_bytes=target)
        self.assertIsNotNone(blocks)

    def test_wizard_allows_erase_mode_when_keep_space_insufficient(self):
        # Codex-R1-07 + Gemini-R1-07: 保留空间不足时应进入存储页禁用保留，且未显式点击清空前 erase_selected=0
        import json
        out = io.StringIO()
        info = dict(
            model="OPD2404", ram_gib=16, total_sectors=123_786_240,
            userdata_first_lba=layout.START, last_usable_lba=123_786_234,
            unlocked=True, current_slot="a", layout="stock",
            ota_snapshot_pending=False, ota_snapshot_unknown=False,
        )
        vol = fs.F2fsVolumeInfo("/dev/sda14", 4096, 1000, 400 << 30, 390 << 30, 1000, 999, 1)
        ctrl = WizardController(
            out,
            device_info=lambda: info,
            probe=lambda _p: vol,
            bounds=lambda *_a, **_kw: (_ for _ in ()).throw(fs.F2fsInsufficientSpaceError("space")),
        )
        ctrl.info = info
        ctrl.storage()
        sent = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        storage_msgs = [m for m in sent if m.get("screen") == "storage"]
        self.assertTrue(storage_msgs)
        self.assertEqual(storage_msgs[-1]["f2fs_locked"], 1)
        self.assertEqual(storage_msgs[-1]["keep_android"], 0)
        self.assertEqual(storage_msgs[-1]["erase_selected"], 0)

    def test_executor_say_survives_cp1252_stdout(self):
        # Codex-R1-10: 模拟 cp1252 窄代码页输出中文不抛出 UnicodeEncodeError
        buf = io.BytesIO()
        narrow = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        with patch("sys.stdout", narrow):
            executor._say("已核对 install 的中间状态")
            narrow.flush()
        self.assertIn(b"install", buf.getvalue())

    def test_wifi_osk_bootd_and_ui_source_contracts(self):
        # Gemini-R1-02 + Codex-R1-08: 首启迁移不因自动登录桌面无条件拒绝，重试重新查询接口
        wifi_src = (ROOT / "userland/wifi-service/pad-wifi-service.m").read_text(encoding="utf-8")
        self.assertNotIn("if (desktop || baseline != 0", wifi_src)
        self.assertGreaterEqual(wifi_src.count("copy_wifi_bsd_name()"), 3)

        # Gemini-R1-03: bootd 等待 launchctl 退出状态
        bootd_src = (ROOT / "userland/boot-switch/boot-switch.c").read_text(encoding="utf-8")
        self.assertIn("waitpid(pid, &status, 0)", bootd_src)
        self.assertIn('run_launchctl("print", target, NULL)', bootd_src)

        # 双层软键盘：pad-osk 负责锁屏/登录窗口系统键盘与桌面触控输入法互斥调度
        osk_src = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        self.assertIn("opd2404_osk_dual_target", osk_src)
        self.assertIn("OPD2404_TOUCH_KEYBOARD_TOGGLE_NOTIFY", osk_src)

        # Gemini-R1-04 + Codex-R1-13 + Codex-R1-14: UI 含 VolDown/Power 匹配、多点槽隔离与第二符号层
        ui_src = (ROOT / "boot/installer/ui/pad_installer_ui.c").read_text(encoding="utf-8")
        self.assertIn("KEY_VOLUMEDOWN / bpw", ui_src)
        self.assertIn("KEY_POWER / bpw", ui_src)
        self.assertIn("ABS_MT_SLOT", ui_src)
        self.assertIn("KB_LAYER_SYM2", ui_src)

    def test_uefi_desktop_release_spmi_keys_and_dualboot_menu_contracts(self):
        # v0.6.48: 桌面正式版 UEFI 必须禁用诊断截止复位与遗留跨内核看门狗，并启用 SPMI Observer 按键轮询与 Android 卡片归类
        from installer import prebuilt

        dsc = (ROOT / "firmware/Platforms/OnePlus/caihongPkg/caihong.dsc").read_text(encoding="utf-8")
        self.assertIn("DEFINE PAD_DESKTOP_RELEASE", dsc)
        self.assertIn("-DPAD_DESKTOP_RELEASE=$(PAD_DESKTOP_RELEASE)", dsc)

        probe_dxe = (ROOT / "firmware/Platforms/OnePlus/caihongPkg/Drivers/PadProbeResetDxe/PadProbeResetDxe.c").read_text(encoding="utf-8")
        self.assertIn("#elif PAD_DESKTOP_RELEASE", probe_dxe)
        self.assertIn("(PAD_PROBE_HANDOFF_WATCHDOG == 1 && !PAD_DESKTOP_RELEASE)", probe_dxe)
        self.assertIn("MapBoardEntryFdtRam", probe_dxe)
        self.assertIn("MapMemoryRegion (AlignedStart, SpanBytes, EfiConventionalMemory)", probe_dxe)

        picker_h = (ROOT / "boot/picker_ui.h").read_text(encoding="utf-8")
        self.assertIn("hi_w ? 340U : 290U", picker_h)

        probe_py = (ROOT / "scripts/build_pad_firmware_probe.py").read_text(encoding="utf-8")
        self.assertIn("--desktop-release", probe_py)
        self.assertIn("PAD_DESKTOP_RELEASE", probe_py)

        bridge_c = (ROOT / "firmware/Platforms/OnePlus/caihongPkg/Library/PadBootBridgeLib/PadBootBridge.c").read_text(encoding="utf-8")
        self.assertIn("PadBootBridgeKeysInit", bridge_c)
        self.assertIn("PadBootBridgePollKey", bridge_c)
        self.assertIn("0x013U", bridge_c)
        self.assertIn("0x18DU", bridge_c)

        guard_patch = (ROOT / "firmware/patches/unixnu-opd2404-boot-guard.patch").read_text(encoding="utf-8")
        self.assertIn('!pad_id_equal (Entry->Id, "android")', guard_patch)
        self.assertIn("PadBootBridgeKeysInit ()", guard_patch)
        self.assertIn("PadBootBridgePollKey (&Key)", guard_patch)

        sample_toml = (
            'version = 1\n'
            '[boot]\n'
            'timeout = 3\n'
            'default = "xnu"\n'
            '[kits]\n'
            'autoload = false\n'
            '[[entry]]\n'
            'id = "xnu"\n'
            'title = "OPD2404 macOS"\n'
            'type = "xnu"\n'
            'path = "Payloads/kernel.macho"\n'
            'args = "-v gpu-addon=1 opd2404-a750-clock-observe=1 '
            'offline-key-events=1 aks=1 aks-sls=3 aks-data-identity=1 aks-keybag=1 acm_fastsim=1"\n'
            '[[entry]]\n'
            'id = "android"\n'
            'title = "Android"\n'
            'type = "action"\n'
            'action = "reset"\n'
            '[[entry]]\n'
            'id = "fastboot"\n'
            'title = "Fastboot"\n'
            'type = "action"\n'
            'action = "reset"\n'
            '[[entry]]\n'
            'id = "shutdown"\n'
            'title = "Power off"\n'
            'type = "action"\n'
            'action = "shutdown"\n'
        )
        self.assertEqual(prebuilt.audit_boot_config(sample_toml), sample_toml)

    def test_v0651_boot_config_adt_profile_and_upgrade_guard_reset_contracts(self):
        from installer import assemble, boot_guard, prebuilt
        from tests.synthetic_fixtures import make_valid_adt_template

        # 1) unixnu.toml 必须拒绝 a750-bo 与 a750-client-vm 共存，以及 spi-ipi 缺少 self-ipi
        valid_smp_toml = (
            'version = 1\n'
            '[boot]\n'
            'timeout = 3\n'
            'default = "xnu"\n'
            '[[entry]]\n'
            'id = "xnu"\n'
            'title = "OPD2404 macOS"\n'
            'type = "xnu"\n'
            'path = "Payloads/kernel.macho"\n'
            'args = "-v cpus=8 armcpu-self-ipi=1 armcpu-spi-ipi=1 gpu-addon=1 '
            'opd2404-a750-clock-observe=1 opd2404-a750-client-vm=1 '
            'offline-key-events=1 aks=1 aks-sls=3 aks-data-identity=1 aks-keybag=1 acm_fastsim=1"\n'
        )
        self.assertEqual(prebuilt.audit_boot_config(valid_smp_toml), valid_smp_toml)
        with self.assertRaisesRegex(prebuilt.ComplianceError, "互斥"):
            prebuilt.audit_boot_config(
                valid_smp_toml.replace(
                    "opd2404-a750-client-vm=1",
                    "opd2404-a750-bo=1 opd2404-a750-client-vm=1",
                )
            )
        with self.assertRaisesRegex(prebuilt.ComplianceError, "armcpu-self-ipi=1"):
            prebuilt.audit_boot_config(valid_smp_toml.replace("armcpu-self-ipi=1 ", ""))
        with self.assertRaisesRegex(prebuilt.ComplianceError, "单核"):
            prebuilt.audit_boot_config(valid_smp_toml.replace("cpus=8", "cpus=1"))

        # 2) ADT 模板必须拒绝 amfi-only-platform-code=1（iOS 策略）
        base_adt, base_slots = make_valid_adt_template()
        prebuilt.audit_adt_template(base_adt, base_slots)
        bad_amfi = bytearray(base_adt)
        assemble._set_adt_property(bad_amfi, ("chosen",), "amfi-only-platform-code", (1).to_bytes(4, "little"))
        with self.assertRaisesRegex(prebuilt.ComplianceError, "amfi-only-platform-code"):
            prebuilt.audit_adt_template(bytes(bad_amfi), base_slots)

        # 3) 当 macos_nvram 已触发连续 2 次未确认启动回滚（previous）时，升级清零后必须恢复 primary 且保留后续扇区
        nvram = bytearray(boot_guard.initial_image(16384))
        nvram[8192:8200] = b"RTC_KEEP"
        st = boot_guard.load(nvram)
        for _ in range(2):
            st = boot_guard.note(st, "macos", used_prev=False)
            off = st.slot * boot_guard.SLOT_BYTES
            nvram[off:off + boot_guard.RECORD_BYTES] = boot_guard.encode(st)
        self.assertEqual(boot_guard.macos_action(boot_guard.load(nvram), has_previous=True), "previous")
        cleared = boot_guard.clear(boot_guard.load(nvram))
        off = cleared.slot * boot_guard.SLOT_BYTES
        nvram[off:off + boot_guard.RECORD_BYTES] = boot_guard.encode(cleared)
        reloaded = boot_guard.load(nvram)
        self.assertEqual((reloaded.macos, reloaded.boot_bin, reloaded.launcher), (0, 0, 0))
        self.assertEqual(boot_guard.macos_action(reloaded, has_previous=True), "primary")
        self.assertEqual(bytes(nvram[8192:8200]), b"RTC_KEEP")

    def test_v0652_kernel_timer_watchdog_unconditional_pet_and_spmi_ee0_guards(self):
        trace_src = (ROOT / "package/PadUfsBootTrace.inc").read_text(encoding="utf-8")
        # 1) Layer 1 armcpu_wdt_last_pet_cnt 必须在健康检查后无条件更新，不得嵌套在 PadGunyahWatchdog::refresh() 内部
        wdt_loop_start = trace_src.index("static void padRefreshBootWatchdog")
        wdt_loop_body = trace_src[wdt_loop_start:]
        pet_pos = wdt_loop_body.index("__atomic_store_n(&armcpu_wdt_last_pet_cnt")
        gunyah_refresh_pos = wdt_loop_body.index("if (PadGunyahWatchdog::refresh())")
        self.assertLess(pet_pos, gunyah_refresh_pos)
        sleep_tick_start = trace_src.index('extern "C" void opd2404_wdt_sleep_tick(void)')
        sleep_tick_end = trace_src.index('extern "C" void opd2404_wdt_sleep_prepare(void)')
        self.assertIn("armcpu_wdt_last_pet_cnt", trace_src[sleep_tick_start:sleep_tick_end])
        # 2) macos_nvram 崩溃快照只能通过专用单扇区接口写第 3 扇区，严禁触碰 0..1 启动守卫与 2 号 RTC 扇区
        self.assertGreaterEqual(trace_src.count("opd2404_nvram_panic_write(&sample)"), 2)
        for forbidden_slot in ("gPadNvramFirst + 0", "gPadNvramFirst + 1", "gPadNvramFirst + 2"):
            self.assertNotIn(forbidden_slot, trace_src)
        # 3) USB / Haptics / Camera 的 SPMI 0x0c500000 写通道必须校验 EE 0 所有权并单页 0x1000 映射
        usb_src = (ROOT / "package/PadUsbDwc3.cpp").read_text(encoding="utf-8")
        self.assertIn("bestOwner != 0", usb_src)
        self.assertIn("0x0c500000ULL + 0x1000ULL * static_cast<uint32_t>(s.apid), 0x1000ULL", usb_src)
        hap_src = (ROOT / "package/PadHaptics.cpp").read_text(encoding="utf-8")
        self.assertIn("s.cfgOwner == 0", hap_src)
        self.assertIn("kSpmiChnBase + 0x1000ULL * uint32_t(s.cfgApid), 0x1000u", hap_src)
        cam_src = (ROOT / "package/PadCamera.cpp").read_text(encoding="utf-8")
        self.assertIn("s.owner == 0", cam_src)
        self.assertIn("0x0c500000ULL + 0x1000ULL * uint32_t(s.apid), 0x1000u", cam_src)


if __name__ == "__main__":
    unittest.main()
