# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 3 Codex R1 刷机事务锁、防误重启、只读预览隔离、FDT 保留区校验与 WSL2 worktree 兼容测试。"""

import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from installer import boot_slot, tablet_setup, usb_transport
from scripts import pad_install, prepare_pad_firmware

ROOT = Path(__file__).resolve().parents[1]


class CodexR1InstallerParityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)

    def test_r1_01_install_pending_lock_blocks_restart_and_init_watchdog(self):
        with patch.object(boot_slot, "HOLD_PATH", self.run_dir / "installer-hold"):
            boot_slot.check_restart(self.run_dir)
            boot_slot.set_install_pending("action=install slot=a", root=self.run_dir)
            self.assertTrue(boot_slot.has_install_pending(root=self.run_dir))
            with self.assertRaises(boot_slot.BootSlotDamagedError):
                boot_slot.check_restart(self.run_dir)
            boot_slot.clear_install_pending(root=self.run_dir)
            self.assertFalse(boot_slot.has_install_pending(root=self.run_dir))
            boot_slot.check_restart(self.run_dir)

        init_text = (ROOT / "boot/installer/init").read_text(encoding="utf-8")
        self.assertIn("/run/caihong/install-pending", init_text)

    def test_r1_01_tablet_runtime_info_exposes_structured_recovery_state(self):
        rt = tablet_setup.TabletRuntime()
        rt.disk = MagicMock()
        rt.disk.query.return_value = {"serial": "TEST1", "model": "OPD2404"}
        with patch.object(tablet_setup, "RUN", self.run_dir), \
                patch.object(boot_slot, "HOLD_PATH", self.run_dir / "installer-hold"):
            boot_slot.set_install_pending("in-progress", root=self.run_dir)
            info = rt.info()
            self.assertTrue(info["install_pending"])
            self.assertTrue(info["reboot_blocked"])
            self.assertEqual(info["disk_lock"], "readonly")
            boot_slot.clear_install_pending(root=self.run_dir)
            info2 = rt.info()
            self.assertFalse(info2["install_pending"])
            self.assertFalse(info2["reboot_blocked"])

    def test_r1_02_pad_install_forbids_auto_reboot_and_hides_force_reboot_hint_on_hold(self):
        # Verify host exception cleanup checks structured tablet info and refuses auto-reboot under hold
        src = (ROOT / "scripts/pad_install.py").read_text(encoding="utf-8")
        self.assertIn("post_info.get(\"install_pending\")", src)
        self.assertIn("post_info.get(\"rollback_pending\")", src)
        self.assertIn("post_info.get(\"reboot_blocked\")", src)
        self.assertIn("已禁止自动重启", src)

    def test_r1_04_dry_run_preflight_never_recovers_idle_ram_installer(self):
        args = SimpleNamespace(serial=None, dry_run=True, action="install")
        empty_proc = SimpleNamespace(stdout="List of devices attached\n\n", stderr="")
        with patch.object(pad_install, "_try_recover_idle_ram_installer") as recover_mock, \
                patch.object(pad_install.subprocess, "run", return_value=empty_proc):
            with self.assertRaisesRegex(ValueError, "请连接一台平板|请允许 USB 调试"):
                pad_install.preflight_bootstrap(args)
            recover_mock.assert_not_called()

    def test_r1_05_win_install_ps1_gates_usb_driver_on_non_dry_run_action(self):
        ps1 = (ROOT / "scripts/win_install.ps1").read_text(encoding="utf-8")
        # Ensure-WindowsUsbDriver must not run unconditionally before Action/DryRun check
        idx_detect = ps1.index("Detect-SystemProxy")
        idx_call = ps1.index("Ensure-WindowsUsbDriver", idx_detect)
        idx_action_gate = ps1.index('if ($Action -in @("install", "upgrade", "restore") -and -not $DryRun)')
        self.assertGreater(idx_call, idx_action_gate)

    def test_r1_12_probe_reset_dxe_validates_all_fdt_reserved_regions(self):
        dxe = (
            ROOT / "firmware/Platforms/OnePlus/caihongPkg/Drivers/PadProbeResetDxe/PadProbeResetDxe.c"
        ).read_text(encoding="utf-8")
        self.assertIn("invalid reserve map count", dxe)
        self.assertIn("failed reading reserve map entry", dxe)
        self.assertIn("unsupported /reserved-memory cell widths", dxe)
        self.assertIn('AsciiStrnCmp (StatusProp, "disabled", 8) == 0', dxe)
        self.assertIn("(PropLen % StrideBytes) != 0", dxe)

    def test_wsl2_worktree_git_env_helper(self):
        fake_root = self.run_dir / "wt"
        fake_root.mkdir()
        (fake_root / ".git").write_text("gitdir: C:/nonexistent/path\n", encoding="utf-8")
        env = prepare_pad_firmware._git_env_for_root(fake_root)
        self.assertIsInstance(env, dict)
        if os.name == "posix":
            # Calling verify_patches() natively in WSL2 without explicit GIT_DIR must succeed
            prepare_pad_firmware.verify_patches()


if __name__ == "__main__":
    unittest.main()
