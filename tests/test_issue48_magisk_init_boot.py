# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Issue #48 回归测试：刷入 Magisk/Root 改写 init_boot 后的恢复、升级与重装基线校验。"""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from installer import executor as e
from tests import test_ab_slot_and_ota_snapshot as ab


class TestIssue48MagiskInitBoot(unittest.TestCase):
    def setUp(self) -> None:
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.disk = ab.DualSlotDevice()
        self.original = self.disk.parts.copy()
        self.raw = self.disk.raw
        self.backup = self.base / "work/backup"
        stage, uefi = ab.stage_files(self.base)
        self.opts = dict(
            work=self.base / "work",
            execute=True,
            erase_userdata=True,
            stage0=stage,
            uefi=uefi,
        )
        for key in ("root_image", "data_image", "esp_image"):
            self.opts[key] = self.base / key
            self.opts[key].write_bytes(b"test")
        self.enterContext(patch.object(e, "prepare_esp", lambda src, dest, **kw: shutil.copyfile(src, dest)))

    def _magisk_init_boot(self) -> bytes:
        orig = self.original["init_boot_b"]
        # 保留合法 ANDROID! 头部与原分区长度，模拟 Magisk 修补 ramdisk。
        return b"ANDROID!" + b"M" + orig[9:]

    def test_restore_blocks_modified_init_boot_by_default_and_allows_when_opted_in(self) -> None:
        e.cmd_install(self.disk, self.opts)
        self.disk.events.clear()
        self.disk.parts["init_boot_b"] = self._magisk_init_boot()

        # 底层 CLI 默认仍严格拦截并给出可执行的提示。
        with self.assertRaisesRegex(ValueError, "allow-modified-init-boot"):
            e.cmd_restore_android(self.disk, dict(self.opts, backup=self.backup))
        self.assertFalse(self.disk.events)

        # 明确放行后，因 boot_b/vendor_boot_b/版本/安全补丁/回滚索引完全匹配，成功恢复原厂单系统。
        e.cmd_restore_android(
            self.disk,
            dict(self.opts, backup=self.backup, allow_modified_init_boot=True),
        )
        self.assertEqual(self.disk.events, [*e.TRIPLET_B, "GPT", "erase userdata", "erase metadata"])
        self.assertEqual(self.disk.raw, self.raw)
        for name in e.ALL_BOOT_PARTITIONS:
            self.assertEqual(self.disk.parts[name], self.original[name])

    def test_restore_rejects_corrupted_init_boot_even_when_allowed(self) -> None:
        e.cmd_install(self.disk, self.opts)
        self.disk.events.clear()
        orig = self.original["init_boot_b"]
        self.disk.parts["init_boot_b"] = b"CORRUPT!" + orig[8:]

        with self.assertRaises(ValueError) as ctx:
            e.cmd_restore_android(
                self.disk,
                dict(self.opts, backup=self.backup, allow_modified_init_boot=True),
            )
        self.assertIn("ANDROID!", str(ctx.exception))
        self.assertNotIn("请使用 --allow-modified-init-boot", str(ctx.exception))
        self.assertFalse(self.disk.events)

    def test_restore_rejects_vendor_boot_change_even_when_init_boot_allowed(self) -> None:
        e.cmd_install(self.disk, self.opts)
        self.disk.events.clear()
        self.disk.parts["init_boot_b"] = self._magisk_init_boot()
        self.disk.parts["vendor_boot_b"] = b"VNDRBOOTN"

        with self.assertRaisesRegex(ValueError, "底包不配套"):
            e.cmd_restore_android(
                self.disk,
                dict(self.opts, backup=self.backup, allow_modified_init_boot=True),
            )
        self.assertFalse(self.disk.events)

    def test_verify_restore_source_reinstall_path_allows_valid_magisk_init_boot(self) -> None:
        e.cmd_install(self.disk, self.opts)
        current = e._parse(self.disk.info, self.disk.read_gpt())
        _, hashes = e._verify_backup(self.disk, self.backup, self.disk.info, current)
        self.disk.parts["init_boot_b"] = self._magisk_init_boot()

        # upgrade / reinstall 传入 allow_modified_init_boot=True 时正常通过。
        e.verify_restore_source(
            self.disk, self.backup, self.disk.info, "b", hashes,
            allow_modified_init_boot=True,
        )
        # 仍严格阻断 vendor_boot 改写。
        self.disk.parts["vendor_boot_b"] = b"VNDRBOOTN"
        with self.assertRaisesRegex(ValueError, "底包不配套"):
            e.verify_restore_source(
                self.disk, self.backup, self.disk.info, "b", hashes,
                allow_modified_init_boot=True,
            )

    def test_plan_bootstrap_rejects_init_boot_flags_for_non_restore(self) -> None:
        from types import SimpleNamespace
        from scripts import pad_install

        base_args = dict(
            action="upgrade",
            mode="host-usb",
            proxy=None,
            tablet_proxy=None,
            release_base="https://example.invalid/releases",
            version="0.6.69",
            cache_dir=self.base / "cache",
            ipsw="https://example.invalid/Restore.ipsw",
            installer_img=None,
            transport="auto",
            port=None,
            wifi_ssid=None,
            wifi_psk=None,
            wifi_security=None,
            account_user="pad",
            account_password="pw",
            no_auto_login=False,
            data_gib=None,
            android_gib=None,
            prompt_partition_size=False,
            keep_android_data=False,
            erase_userdata=False,
            allow_mismatched_baseline=False,
            allow_modified_init_boot=False,
            strict_init_boot=True,
            dry_run=True,
            yes=True,
        )
        info = {
            "mode": "device",
            "serial": "TEST-SERIAL",
            "current_slot": "a",
            "unlocked": True,
            "model": "OPD2404",
            "project_id": "23926",
            "android_api": 35,
            "os_version": "15",
            "ram_gib": 16,
            "battery_percent": 90,
        }
        with self.assertRaisesRegex(ValueError, "仅支持 restore"):
            pad_install.plan_bootstrap(SimpleNamespace(**base_args), info)


if __name__ == "__main__":
    unittest.main()
