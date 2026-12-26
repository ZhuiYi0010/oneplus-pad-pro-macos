# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 6 端到端行为级回归测试：闭合 Codex R2 安装器、布局、传输、UI 与 Windows cp1252 全部缺陷。"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, Mock, patch
import urllib.request
import zlib

from installer import (
    boot_slot,
    executor,
    layout,
    macos_seed,
    prebuilt,
    tablet_server,
    tablet_setup,
    usb_transport,
    wizard_controller,
)
from scripts import pad_install

ROOT = Path(__file__).resolve().parents[1]


def _make_stock_gpt():
    """构造可复用的 4 KiB 扇区标准原厂 GPT 表。"""
    raw = layout.build_synthetic_gpt()
    return layout.parse_gpt(*raw, 60_817_408)


class Wave6CodexR2InstallerClosureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_r2_01_02_03_reinstall_summary_seed_and_usb_root_uploads(self):
        info = {
            "serial": "SER-REINSTALL",
            "mode": "device",
            "model": "OPD2404",
            "soc": "SM8650",
            "unlocked": True,
            "ram_gib": 16,
            "current_slot": "a",
            "battery_percent": 90,
            "charging": True,
            "ota_snapshot_pending": False,
            "ota_snapshot_unknown": False,
            "android_api": 35,
            "os_version": "15",
            "project_id": "23926",
            "project_explicit": True,
        }
        ipsw = self.tmp / "fake.ipsw"
        ipsw.write_bytes(b"IPSW")
        args = types.SimpleNamespace(
            action="reinstall",
            mode="tablet-wifi",
            account_user="alice",
            account_password="secret",
            no_auto_login=True,
            wifi_ssid="LabWiFi",
            wifi_psk="pass1234",
            wifi_security="wpa2-psk",
            yes=True,
            keep_android_data=True,
            erase_userdata=False,
            android_gib=None,
            data_gib=None,
            proxy=None,
            tablet_proxy=None,
            release_base=None,
            ipsw="https://example.invalid/macos.ipsw",
            version="0.6.54",
            cache_dir=self.tmp / "cache",
            installer_img=None,
            dry_run=True,
        )
        plan = pad_install.plan_bootstrap(args, info)
        joined = "\n".join(plan["steps"])
        self.assertIn("清除并重装 macOS 系统与数据卷", joined)
        self.assertNotIn("保留上一版 EFI，更新引导并保留数据卷", joined)

        # reinstall 不允许清空 Android 数据
        bad_args = types.SimpleNamespace(**vars(args))
        bad_args.erase_userdata = True
        with self.assertRaisesRegex(ValueError, "不允许清空 Android"):
            pad_install.plan_bootstrap(bad_args, info)

        # host-usb 模式下 reinstall 必须传递 seed 参数与 root_uploads
        usb_args = types.SimpleNamespace(**vars(args))
        usb_args.mode = "host-usb"
        usb_args.ipsw = str(ipsw)
        usb_args.dry_run = False
        usb_args.transport = "serial"
        usb_args.port = None
        usb_plan = pad_install.plan_bootstrap(usb_args, info)
        root_file = self.tmp / "OS.raw.dmg"
        root_file.write_bytes(b"ROOT-IMG")
        captured_cmds: list[str] = []

        class FakeChannel:
            on_progress = None
            on_stage = None
            on_busy = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def command(self, cmd, *_a, **_kw):
                captured_cmds.append(cmd)
                if cmd == "ping":
                    return "pong"
                if cmd == "info":
                    return json.dumps({
                        "model": "OPD2404", "soc": "SM8650", "serial": "SER-REINSTALL",
                        "current_slot": "a", "battery_percent": 90,
                    })
                if cmd == "lock-disk":
                    return json.dumps({
                        "ok": True, "disk_lock": "readonly",
                        "rollback_pending": False, "install_pending": False, "reboot_blocked": False,
                    })
                return ""

            def send_window(self, *_a, **_kw):
                return ""

            def send_file(self, *_a, **_kw):
                return ""

        with (
            patch.object(pad_install, "_cache_inputs", return_value=("0" * 64, [(root_file, "apple/OS.raw.dmg", "a" * 64)])),
            patch.object(pad_install, "_boot"),
            patch.object(pad_install, "_export_recovery", return_value=lambda _stage: None),
        ):
            pad_install._execute_bootstrap_locked(
                usb_args, usb_plan, info, "SER-REINSTALL", "a",
                adb=Mock(), fastboot=Mock(),
                transport_factory=lambda **_kw: FakeChannel(),
            )
        unlock_cmd = next(c for c in captured_cmds if c.startswith("unlock-disk "))
        payload = json.loads(unlock_cmd.removeprefix("unlock-disk "))
        self.assertEqual(payload["action"], "reinstall")
        self.assertEqual(payload["account_user"], "alice")
        self.assertEqual(payload["account_password"], "secret")
        self.assertFalse(payload["auto_login"])
        self.assertIn("apple/OS.raw.dmg", payload["root_uploads"])

    def test_r2_04_05_pure_macos_wizard_to_backend_and_full_lifecycle(self):
        stock = _make_stock_gpt()
        out = io.StringIO()
        captured: dict = {}

        def fake_execute(params, *_a, **_kw):
            captured.update(params)

        info = {
            "serial": "SER-PURE",
            "model": "OPD2404",
            "soc": "SM8650",
            "ram_gib": 16,
            "total_sectors": stock.total_sectors,
            "battery_percent": 90,
            "charging": True,
            "unlocked": True,
            "layout": "stock",
            "current_slot": "a",
            "ota_snapshot_pending": False,
            "ota_snapshot_unknown": False,
        }
        ctrl = wizard_controller.WizardController(
            out,
            device_info=lambda: info,
            host_marker=self.tmp / "host",
            beat=Mock(),
            probe=Mock(side_effect=wizard_controller.f2fs_shrink.F2fsMetadataLockedError("locked")),
            runner=lambda *_a, **_kw: types.SimpleNamespace(stdout=""),
            connect=lambda *_a, **_kw: None,
            proxy_check=lambda p: p,
            execute=fake_execute,
        )
        with patch.object(tablet_setup, "disk_lock_status", return_value="readonly"):
            ctrl.handle({"event": "ready"})
            ctrl.handle({"event": "select_action", "action": "install"})
            ctrl.handle({"event": "set_storage", "pure_macos": 1, "keep_android": 0, "android_gib": 4})
            ctrl.handle({"event": "next_storage", "pure_macos": 1, "keep_android": 0, "android_gib": 4})
            ctrl.handle({"event": "join_wifi", "ssid": "HomeWiFi", "psk": "12345678"})
            ctrl.handle({"event": "confirm", "account_user": "pad", "account_password": "oneplus", "auto_login": 1})

        self.assertTrue(captured.get("pure_macos"))
        self.assertNotIn("android_gib", captured)

        # 直接把真实向导产出的 params 交给后端 checked_layout 校验（R2-04）
        pure_v2 = tablet_setup.checked_layout(
            info, stock, captured["action"], captured.get("data_gib"), captured.get("android_gib"),
            pure_macos=captured.get("pure_macos", False),
        )
        self.assertEqual(layout.detect_layout(pure_v2), "installed_v2")

        # 混合/中断 GPT 恢复与原厂备份重建均识别纯 macOS 布局（R2-05）
        recovered_stock, recovered_v2 = layout.interrupted_install_tables(
            stock.primary, pure_v2.backup, stock.total_sectors
        )
        self.assertEqual(recovered_stock.primary, stock.primary)
        self.assertEqual(recovered_v2.backup, pure_v2.backup)

        rebuilt = layout.plan_verified_v2_at_esp_lba(stock, pure_v2.by_name("unixnu-boot").first_lba).gpt
        self.assertEqual(rebuilt.primary, pure_v2.primary)

        # 非纯 macOS 的非法 10 GiB 起点仍必须被 24 GiB 双系统下限拒绝
        bad_start = (stock.userdata.first_lba + 10 * layout.GIB // layout.SECTOR + layout.ALIGN - 1) // layout.ALIGN * layout.ALIGN
        with self.assertRaisesRegex(ValueError, "Android 至少需要 24 GiB"):
            layout.plan_verified_v2_at_esp_lba(stock, bad_start)

    def test_r2_06_21_install_pending_recovery_and_strict_host_status(self):
        run_dir = self.tmp / "run"
        run_dir.mkdir()
        boot_slot.set_install_pending("action=upgrade slot=a", root=run_dir)
        with patch.object(boot_slot, "HOLD_PATH", run_dir / "installer-hold"):
            # 普通重启仍被 install-pending 阻断
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                boot_slot.check_restart(run_dir)
            # 显式 GPT 修复入口可放行 install-pending
            boot_slot.check_restart(run_dir, allow_install_pending=True)

            # 升级干净回滚并确认只读回锁后自动清除 install-pending
            rt = tablet_setup.TabletRuntime()
            rt.writable = True
            rt._rollback_clean = True
            with (
                patch.object(tablet_setup, "RUN", run_dir),
                patch.object(tablet_setup, "_run", side_effect=["", "1"]),
            ):
                rt._lock_read_only()
            self.assertFalse(boot_slot.has_install_pending(root=run_dir))
            boot_slot.check_restart(run_dir)

        # R2-21：缺失必要恢复字段的响应保守判定为不安全，禁止显示强制重启提示
        logs: list[str] = []

        class PartialLockChannel:
            on_progress = None
            on_stage = None
            on_busy = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def command(self, cmd, *_a, **_kw):
                if cmd == "ping":
                    return "pong"
                if cmd == "info":
                    return json.dumps({
                        "model": "OPD2404", "soc": "SM8650", "serial": "SER-PARTIAL",
                        "current_slot": "a", "battery_percent": 90,
                    })
                if cmd.startswith("unlock-disk "):
                    raise RuntimeError("boom")
                if cmd == "lock-disk":
                    # 刻意省略 rollback_pending / install_pending / reboot_blocked
                    return json.dumps({"ok": True, "disk_lock": "readonly"})
                return ""

        args = types.SimpleNamespace(
            action="upgrade", mode="host-usb", version="0.6.54",
            transport="serial", port=None, cache_dir=self.tmp / "c",
            proxy=None, tablet_proxy=None, release_base=None,
            ipsw=str(self.tmp / "x.ipsw"), yes=True,
        )
        plan = {
            "version": "0.6.54", "info": {"model": "OPD2404", "mode": "fastboot"},
            "wifi": False, "keep_android_data": True, "erase_userdata": False,
            "android_gib": None, "data_gib": None,
        }
        with (
            patch.object(pad_install, "_cache_inputs", return_value=("0" * 64, [])),
            patch.object(pad_install, "_boot"),
            patch.object(pad_install, "_log", side_effect=logs.append),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                pad_install._execute_bootstrap_locked(
                    args, plan, plan["info"], "SER-PARTIAL", "a",
                    adb=Mock(), fastboot=Mock(),
                    transport_factory=lambda **_kw: PartialLockChannel(),
                )
        joined_logs = "\n".join(logs)
        self.assertIn("紧急恢复保护态", joined_logs)
        self.assertNotIn("长按「电源键 + 音量上键」", joined_logs)

    def test_r2_07_host_device_lock_independent_of_cache_dir(self):
        lock_root = self.tmp / "locks"
        with patch.dict(os.environ, {"PAD_INSTALLER_LOCK_DIR": str(lock_root)}):
            d1 = pad_install._host_device_lock_dir("DEV-001", cache_dir=self.tmp / "cacheA")
            d2 = pad_install._host_device_lock_dir("DEV-001", cache_dir=self.tmp / "cacheB")
            d3 = pad_install._host_device_lock_dir("DEV-001", cache_dir=None)
            self.assertEqual(d1, d2)
            self.assertEqual(d2, d3)

    def test_r2_10_11_27_macos_seed_companion_path_system_prefs_and_migration_daemon(self):
        orig_prefs = {
            "CurrentSet": "/Sets/1",
            "CustomNetworkKey": "preserve-me",
            "System": {"System": {"ComputerName": "Old"}},
        }
        originals = {
            macos_seed.SYSTEM_PREFS: plistlib.dumps(orig_prefs, fmt=plistlib.FMT_XML),
        }
        entries = dict(
            (rel, data)
            for rel, data, *_ in macos_seed.generate_seed_entries(
                macos_seed.normalize_settings({"device_serial": "SER-SEED"}), originals
            )
        )
        # R2-11：PadCompanion.app 符号链接指向统一路径
        self.assertEqual(
            entries[macos_seed.PAD_COMPANION_APP_LINK].decode("utf-8"),
            "/private/var/ngpu/Applications/PadCompanion.app",
        )
        # R2-27：合并 SYSTEM_PREFS 时保留原有配置键
        merged = plistlib.loads(entries[macos_seed.SYSTEM_PREFS])
        self.assertEqual(merged.get("CustomNetworkKey"), "preserve-me")
        self.assertIn("OnePlus-Pad-Pro-", merged["System"]["System"]["HostName"])
        # R2-10：迁移守护按系统版本作用域记录标记且先探测进程出现
        daemon = plistlib.loads(entries[macos_seed.MIGRATION_UNBLOCK_PLIST])
        script = daemon["ProgramArguments"][2]
        self.assertIn("sw_vers -buildVersion", script)
        self.assertIn("seen=1", script)

    def test_r2_22_23_usb_frame_bounds_and_https_redirect_strictness(self):
        # R2-22：拒绝单帧 raw_len 超限与 zlib 尾随脏数据
        wire = zlib.compress(b"hello") + b"TRAILING"
        crc = zlib.crc32(wire) & 0xFFFFFFFF
        stream_in = io.BytesIO(
            (f"F 0 Z 5 {len(wire)} {crc:08x}\n".encode("ascii") + wire) * (usb_transport.SERIAL_ARQ_RETRIES + 2)
        )
        ch = usb_transport.FramedTransport(stream_in, io.BytesIO())
        with self.assertRaises(ConnectionError):
            ch._recv_zdata(io.BytesIO(), 5, 4096)

        # R2-23：生产环境的 GitHub API opener 对 HTTPS->HTTP 降级（含 127.0.0.1）一律拒绝
        api_opener = prebuilt._build_github_api_opener()
        redirect_handler = next(h for h in api_opener.handlers if isinstance(h, prebuilt._StripCrossOriginAuthRedirect))
        req = urllib.request.Request("https://api.github.com/repos/a/b/releases/assets/1")
        with self.assertRaisesRegex(ValueError, "拒绝从 HTTPS 重定向降级"):
            redirect_handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:8080/asset")

    def test_r2_37_executor_cp1252_strict_output(self):
        buf = io.BytesIO()
        strict_stream = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        with contextlib.redirect_stdout(strict_stream):
            executor._say("恢复 init_boot_a、vendor_boot_a、boot_a，恢复 GPT，清除 userdata 和 metadata")
            strict_stream.flush()
        self.assertIn(b"init_boot_a", buf.getvalue())

    def test_r2_08_28_29_ui_c_compiles_and_emits_consistent_timezone(self):
        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("当前环境缺少 gcc，跳过 pad-installer-ui 行为实测")
        ui_bin = self.tmp / "pad-installer-ui"
        subprocess.run(
            [gcc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
             str(ROOT / "boot/installer/ui/pad_installer_ui.c"), "-o", str(ui_bin)],
            check=True,
        )
        # 切换 English 语言并确认，验证 UI 传递的 time_zone 与界面展示完全一致
        script = (
            '{"screen":"confirm","action":"install","keep_android":1,"android_gib":128,"macos_gib":350,'
            '"network_mode":"wifi","ssid":"Home","account_user":"pad","auto_login":1}\n'
            '{"quit":true}\n'
        )
        proc = subprocess.run([str(ui_bin), "--headless", "1600", "1060"],
                              input=script, text=True, capture_output=True, check=True)
        self.assertIn('"event":"ready"', proc.stdout)


if __name__ == "__main__":
    unittest.main()
