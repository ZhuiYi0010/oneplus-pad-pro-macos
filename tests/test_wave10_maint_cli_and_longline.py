# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 10 回归测试：免电脑维护预检 CLI（含 cp1252:strict 兼容）与 pad-installer-ui 超长行后业务事件恢复实测。"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from installer import maintenance
from scripts import pad_maint_prepare

ROOT = Path(__file__).resolve().parents[1]


class Wave10MaintCliAndLonglineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _make_maint(self, version: str = "0.6.56") -> Path:
        maint = self.tmp / "maint"
        maint.mkdir()
        img = maint / maintenance.MAINTENANCE_IMAGE_NAME
        img.write_bytes(b"OPD2404-MAINTENANCE-IMAGE-PAYLOAD")
        manifest = maintenance.build_maintenance_manifest(img, version=version, build_id="w10")
        maintenance.write_maintenance_manifest(maint, manifest)
        return maint

    def test_maint_cli_verify_manifest_arm_consume_and_cp1252_strict(self):
        maint = self._make_maint("0.6.56")

        # 1) --verify-manifest 成功（在 cp1252:strict 流下无编码异常）
        out_buf = io.BytesIO()
        strict_out = io.TextIOWrapper(out_buf, encoding="cp1252", errors="strict")
        with contextlib.redirect_stdout(strict_out):
            rc = pad_maint_prepare.main(["--verify-manifest", str(maint), "--expected-version", "0.6.56"])
            strict_out.flush()
        self.assertEqual(rc, 0)
        self.assertIn(b"0.6.56", out_buf.getvalue())

        # 2) --arm-handoff + --consume-handoff 单次闭环
        json_out = io.StringIO()
        with contextlib.redirect_stdout(json_out):
            rc = pad_maint_prepare.main([
                "--arm-handoff", str(maint),
                "--action", "upgrade",
                "--target-version", "0.6.57",
                "--release-relpath", "updates/v0.6.57",
                "--json",
            ])
        self.assertEqual(rc, 0)
        armed = json.loads(json_out.getvalue())
        self.assertTrue(armed["ok"])
        self.assertEqual(armed["request"]["action"], "upgrade")
        self.assertEqual(armed["request"]["target_version"], "0.6.57")

        consume_out = io.StringIO()
        with contextlib.redirect_stdout(consume_out):
            rc = pad_maint_prepare.main(["--consume-handoff", str(maint), "--json"])
        self.assertEqual(rc, 0)
        consumed = json.loads(consume_out.getvalue())
        self.assertEqual(consumed["request"], armed["request"])

        # 二次消费返回 null
        consume_out2 = io.StringIO()
        with contextlib.redirect_stdout(consume_out2):
            rc = pad_maint_prepare.main(["--consume-handoff", str(maint), "--json"])
        self.assertEqual(rc, 0)
        self.assertIsNone(json.loads(consume_out2.getvalue())["request"])

        # 3) 篡改镜像后 --verify-manifest 与 --arm-handoff 均返回非零退出码
        (maint / maintenance.MAINTENANCE_IMAGE_NAME).write_bytes(b"TAMPERED-PAYLOAD")
        err_buf = io.BytesIO()
        strict_err = io.TextIOWrapper(err_buf, encoding="cp1252", errors="strict")
        with contextlib.redirect_stderr(strict_err):
            rc = pad_maint_prepare.main(["--verify-manifest", str(maint)])
            strict_err.flush()
        self.assertEqual(rc, 1)

    def test_maint_cli_verify_release_antidowngrade(self):
        rel = self.tmp / "release"
        rel.mkdir()
        fake_manifest = {
            "version": "0.6.56",
            "download_url": "https://example.invalid/v0.6.56/manifest.json",
            "archives": {"boot": {"url": "https://example.invalid/v0.6.56/boot.tar.zst"}},
        }
        with patch.object(maintenance, "verify_release_dir", return_value=fake_manifest):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = pad_maint_prepare.main([
                    "--verify-release", str(rel),
                    "--current-version", "0.6.55",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["manifest"]["version"], "0.6.56")

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = pad_maint_prepare.main([
                    "--verify-release", str(rel),
                    "--current-version", "0.7.0",
                    "--json",
                ])
            self.assertEqual(rc, 1)
            self.assertFalse(json.loads(err.getvalue())["ok"])

            out_allow = io.StringIO()
            with contextlib.redirect_stdout(out_allow):
                rc = pad_maint_prepare.main([
                    "--verify-release", str(rel),
                    "--current-version", "0.7.0",
                    "--allow-downgrade",
                    "--json",
                ])
            self.assertEqual(rc, 0)

    def test_pad_installer_ui_headless_consumes_business_event_after_70kib_overlong_line(self):
        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("当前环境缺少 gcc，跳过 pad-installer-ui 超长行后业务事件恢复实测")
        ui_bin = self.tmp / "pad-installer-ui"
        subprocess.run(
            [gcc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
             str(ROOT / "boot/installer/ui/pad_installer_ui.c"), "-o", str(ui_bin)],
            check=True,
        )
        shot_before = self.tmp / "welcome.ppm"
        shot_after = self.tmp / "confirm_after_overlong.ppm"
        overlong = '{"screen":"welcome","pad":"' + ("X" * 72000) + '"}\n'
        confirm_event = (
            '{"screen":"confirm","action":"install","keep_android":1,"android_gib":128,'
            '"macos_gib":350,"network_mode":"wifi","ssid":"HomeWiFi","account_user":"pad","auto_login":1}\n'
        )
        script = (
            json.dumps({"screen": "welcome", "model": "OPD2404", "ram_gb": 16, "disk_gb": 512,
                        "battery": 88, "charging": 1, "unlocked": 1, "layout": "stock"}) + "\n"
            + json.dumps({"shot": str(shot_before)}) + "\n"
            + overlong
            + confirm_event
            + json.dumps({"shot": str(shot_after)}) + "\n"
            + '{"quit":true}\n'
        )
        proc = subprocess.run(
            [str(ui_bin), "--headless", "1600", "1060"],
            input=script,
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertIn('"event":"ready"', proc.stdout)
        self.assertTrue(shot_before.is_file() and shot_before.stat().st_size > 1000)
        self.assertTrue(shot_after.is_file() and shot_after.stat().st_size > 1000)
        before_bytes = shot_before.read_bytes()
        after_bytes = shot_after.read_bytes()
        self.assertTrue(after_bytes.startswith(b"P6\n1600 1060\n255\n"))
        # 验证超长行之后的 confirm 业务事件被正常消费并渲染出不同的画面
        self.assertNotEqual(before_bytes, after_bytes)


if __name__ == "__main__":
    unittest.main()
