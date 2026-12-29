# SPDX-License-Identifier: BSD-2-Clause-Patent
"""ColorOS 17 Fastboot 限制诊断与未 Root Windows 主机传输兼容性测试。"""

from contextlib import redirect_stdout
import io
import subprocess
import unittest
from unittest.mock import patch

from installer import baseline, executor, host
from installer.layout import GIB, SECTOR
from scripts import pad_install as cli


def _make_transport(serial="PAD-C17-TEST"):
    tr = object.__new__(host.HostTransport)
    tr.serial = serial
    tr.helper = None
    tr.mode = None
    tr.active_slot = None
    tr.root = False
    tr.su = None
    tr.total = 0
    return tr


class WindowsShellExecOutTests(unittest.TestCase):
    def test_remote_nonzero_respects_check_flag(self):
        tr = _make_transport()
        tr.root = True
        with patch.object(host.os, "name", "nt"), patch.object(
            tr, "_run",
            return_value=subprocess.CompletedProcess(["adb"], 0, b"err-out__PAD_BIN_RC_1__", b""),
        ):
            self.assertEqual(tr._shell("cat /sys/missing", root=True, check=False), b"err-out")
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                tr._shell("cat /sys/missing", root=True)
            self.assertEqual(ctx.exception.returncode, 1)
            self.assertEqual(ctx.exception.output, b"err-out")

    def test_remote_zero_strips_rc_marker(self):
        tr = _make_transport()
        tr.root = True
        payload = b"\x00\x01binary\xffdata"
        with patch.object(host.os, "name", "nt"), patch.object(
            tr, "_run",
            return_value=subprocess.CompletedProcess(["adb"], 0, payload + b"__PAD_BIN_RC_0__", b""),
        ):
            self.assertEqual(tr._shell("dd if=/dev/zero", root=True), payload)

    def test_missing_marker_respects_check_flag(self):
        tr = _make_transport()
        tr.root = True
        with patch.object(host.os, "name", "nt"), patch.object(
            tr, "_run",
            return_value=subprocess.CompletedProcess(["adb"], 0, b"raw-bytes", b""),
        ):
            self.assertEqual(tr._shell("echo raw", root=True, check=False), b"raw-bytes")
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                tr._shell("echo raw", root=True, check=True)
            self.assertEqual(ctx.exception.output, b"raw-bytes")

    def test_adb_exec_out_failure_respects_check_flag(self):
        tr = _make_transport()
        tr.root = True

        def fake_run(*args, check=True, **kwargs):
            if check:
                raise subprocess.CalledProcessError(255, ["adb", *args], output=b"")
            return subprocess.CompletedProcess(["adb"], 255, b"transport-down", b"")

        with patch.object(host.os, "name", "nt"), patch.object(tr, "_run", side_effect=fake_run):
            self.assertEqual(tr._shell("true", root=True, check=False), b"transport-down")
            with self.assertRaises(subprocess.CalledProcessError):
                tr._shell("true", root=True, check=True)


class UnrootedQueryAndInspectTests(unittest.TestCase):
    def _base_props(self):
        return (
            "[ro.product.model]: [OPD2404]\n"
            "[ro.product.vendor.model]: [OPD2404]\n"
            "[ro.soc.model]: [SM8650]\n"
            "[ro.boot.prjname]: [23927]\n"
            "[ro.boot.slot_suffix]: [_a]\n"
            "[ro.boot.flash.locked]: [0]\n"
            "[ro.boot.vbmeta.device_state]: [unlocked]\n"
            "[ro.build.version.sdk]: [37]\n"
            "[ro.build.version.release]: [17]\n"
            "[ro.build.display.id]: [OPD2404_17.0.0.101(CN01)]\n"
        )

    def test_unrooted_query_falls_back_to_dumpsys_and_proc_partitions(self):
        tr = _make_transport()
        calls = []

        def fake_adb(*args, **kwargs):
            if args == ("get-state",):
                return b"device\n"
            raise AssertionError(f"unexpected adb call: {args}")

        def fake_text(cmd, *, root=True, check=True, **kwargs):
            calls.append((cmd, root, check))
            if "blockdev" in cmd:
                raise AssertionError("unrooted query must not invoke blockdev")
            if cmd == "getprop":
                return self._base_props()
            if cmd == "id -u" or cmd.endswith("'id -u'"):
                return "2000"
            if "MemTotal" in cmd:
                return str(16 * 1024 * 1024)
            if "power_supply/battery/" in cmd or "class/block/sda/" in cmd:
                return ""
            if cmd == "dumpsys battery":
                return "Current Battery Service state:\n  level: 82\n  status: 2\n"
            if cmd == "cat /proc/partitions":
                return (
                    "major minor  #blocks  name\n\n"
                    "   8        0  498073600 sda\n"
                    "   8        1       4096 sda1\n"
                )
            return ""

        with patch.object(tr, "_adb", side_effect=fake_adb), patch.object(tr, "_text", side_effect=fake_text):
            info = tr.query()

        self.assertFalse(info["has_root"])
        self.assertEqual(info["battery_percent"], 82)
        self.assertTrue(info["charging"])
        self.assertEqual(info["storage_bytes"], 498073600 * 1024)
        self.assertEqual(info["total_sectors"], 498073600 * 1024 // SECTOR)
        self.assertEqual(info["sector_size"], SECTOR)
        self.assertEqual(info["display_id"], "OPD2404_17.0.0.101(CN01)")
        self.assertEqual(info["android_api"], 37)
        self.assertEqual(info["os_version"], "17")
        self.assertFalse(any("blockdev" in c[0] for c in calls))

    def test_unrooted_query_without_proc_partitions_sets_storage_none(self):
        tr = _make_transport()

        def fake_text(cmd, *, root=True, check=True, **kwargs):
            if "blockdev" in cmd:
                raise AssertionError("unrooted query must not invoke blockdev")
            if cmd == "getprop":
                return self._base_props()
            if cmd == "id -u" or cmd.endswith("'id -u'"):
                return "2000"
            if "MemTotal" in cmd:
                return str(12 * 1024 * 1024)
            if cmd == "dumpsys battery":
                return "  level: 50\n  status: 5\n"
            return ""

        with patch.object(tr, "_adb", return_value=b"device\n"), patch.object(tr, "_text", side_effect=fake_text):
            info = tr.query()

        self.assertFalse(info["has_root"])
        self.assertIsNone(info["storage_bytes"])
        self.assertEqual(info["total_sectors"], 0)
        self.assertEqual(info["sector_size"], SECTOR)
        self.assertEqual(info["battery_percent"], 50)
        self.assertTrue(info["charging"])

    def test_cmd_inspect_handles_unrooted_gpt_failure_and_prints_coloros17_notice(self):
        tr = _make_transport()
        tr.query = lambda: dict(
            mode="device",
            serial=tr.serial,
            model="OPD2404",
            ram_gib=16,
            storage_bytes=None,
            total_sectors=0,
            sector_size=SECTOR,
            current_slot="a",
            unlocked=True,
            has_root=False,
            android_api=37,
            os_version="17",
            display_id="OPD2404_17.0.0.101(CN01)",
        )
        tr.read_gpt = lambda: (_ for _ in ()).throw(ValueError("需要 Android Shell Root 权限"))

        buf = io.StringIO()
        with redirect_stdout(buf):
            info = executor.cmd_inspect(tr)
        out = buf.getvalue()

        self.assertEqual(info["model"], "OPD2404")
        self.assertIn("未获取 Android Root 权限", out)
        self.assertIn("基线提示:", out)
        self.assertIn("ColorOS 17", out)
        self.assertNotIn("#24", out)


class ColorOS17BaselineTests(unittest.TestCase):
    def test_android_version_fields_supports_android_17(self):
        self.assertEqual(
            baseline.android_version_fields({"ro.build.version.sdk": "37", "ro.build.version.release": "17"}),
            {"android_api": 37, "os_version": "17"},
        )
        with self.assertRaises(ValueError):
            baseline.android_version_fields({"ro.build.version.sdk": "37", "ro.build.version.release": "16"})
        with self.assertRaises(ValueError):
            baseline.android_version_fields({"ro.build.version.sdk": "36", "ro.build.version.release": "17"})

    def test_evaluate_baseline_maps_api_37_to_major_17(self):
        device = dict(
            model="OPD2404",
            soc="SM8650",
            project_id="23927",
            ram_gib=16,
            storage_bytes=512 * GIB,
            current_slot="a",
            unlocked=True,
            android_api=37,
            security_patch="2026-10-01",
            rollback_index=10,
        )
        pkg = baseline.PackageInspection(
            rollback_index=10,
            security_patch="2026-10-01",
            os_version="16",
        )
        res = baseline.evaluate_baseline_and_downgrade(device, pkg)
        self.assertEqual(res.status, "READY")

        older_pkg = baseline.PackageInspection(
            rollback_index=None,
            security_patch="2026-10-01",
            os_version="16",
        )
        res_risk = baseline.evaluate_baseline_and_downgrade(device, older_pkg)
        self.assertEqual(res_risk.status, "BLOCKED_ARB_RISK")

    def test_is_coloros17_or_newer(self):
        for positive in (
            {"ro.build.display.id": "OPD2404_17.0.0.101(CN01)"},
            {"display_id": "OPD2404_17.0.0.101(CN01)"},
            {"android_api": 37},
            {"ro.build.version.sdk": "37"},
            {"os_version": "17"},
            {"os_version": "17.1"},
            {"android_major": 17},
            {"ro.build.version.release": "18"},
            {"display_id": "17.0.0.101"},
        ):
            with self.subTest(positive=positive):
                self.assertTrue(baseline.is_coloros17_or_newer(positive))

        for negative in (
            None,
            {},
            {"ro.build.display.id": "OPD2404_16.0.0.400(CN01)", "ro.build.version.sdk": "36", "ro.build.version.release": "16"},
            {"display_id": "OPD2404_15.0.0.500(CN01)", "android_api": 35, "os_version": "15"},
            {"display_id": "OPD2404_117.0.0.1", "android_api": 36, "os_version": "16"},
        ):
            with self.subTest(negative=negative):
                self.assertFalse(baseline.is_coloros17_or_newer(negative))


class FastbootWaitTests(unittest.TestCase):
    def test_timeout_raises_timeout_error_with_coloros17_notice(self):
        now = [0.0]

        def monotonic():
            return now[0]

        def sleep(dt):
            now[0] += dt

        def probe(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "", "")

        with self.assertRaises(TimeoutError) as ctx:
            cli._wait_for_fastboot_device(
                "PAD-C17",
                subprocess.run,
                timeout=10.0,
                expect_bootloader_from_adb=True,
                info={"display_id": "OPD2404_17.0.0.101(CN01)"},
                run_probe=probe,
                sleep=sleep,
                monotonic=monotonic,
            )
        self.assertIn("ColorOS 17", str(ctx.exception))
        self.assertIn("abl", str(ctx.exception))

    def test_reappeared_in_adb_after_15s_raises_runtime_error_with_coloros17_notice(self):
        now = [0.0]
        adb_calls = []

        def monotonic():
            return now[0]

        def sleep(dt):
            now[0] += dt

        def probe(argv, **kwargs):
            if argv[0] == "fastboot":
                return subprocess.CompletedProcess(argv, 0, "", "")
            adb_calls.append(now[0])
            if now[0] >= 18.0:
                return subprocess.CompletedProcess(argv, 0, "List of devices attached\nPAD-C17\tdevice\n", "")
            return subprocess.CompletedProcess(argv, 0, "List of devices attached\n", "")

        with self.assertRaises(RuntimeError) as ctx:
            cli._wait_for_fastboot_device(
                "PAD-C17",
                subprocess.run,
                timeout=75.0,
                expect_bootloader_from_adb=True,
                info={"android_api": 37, "os_version": "17"},
                run_probe=probe,
                sleep=sleep,
                monotonic=monotonic,
            )
        self.assertIn("ColorOS 17", str(ctx.exception))
        self.assertIn("自动重启回 Android", str(ctx.exception))
        self.assertEqual(adb_calls, [15.0, 18.0])

    def test_reappeared_in_adb_non_coloros17_raises_generic_runtime_error(self):
        now = [0.0]

        def monotonic():
            return now[0]

        def sleep(dt):
            now[0] += dt

        def probe(argv, **kwargs):
            if argv[0] == "fastboot":
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 0, "List of devices attached\nPAD-C16\tdevice\n", "")

        with self.assertRaises(RuntimeError) as ctx:
            cli._wait_for_fastboot_device(
                "PAD-C16",
                subprocess.run,
                timeout=75.0,
                expect_bootloader_from_adb=True,
                info={"android_api": 36, "os_version": "16"},
                run_probe=probe,
                sleep=sleep,
                monotonic=monotonic,
            )
        self.assertNotIn("ColorOS 17", str(ctx.exception))
        self.assertIn("未能停留在 Fastboot 模式", str(ctx.exception))

    def test_fastboot_device_found_returns_early(self):
        calls = []

        def probe(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "PAD-OK\tfastboot\n", "")

        cli._wait_for_fastboot_device(
            "PAD-OK",
            subprocess.run,
            timeout=30.0,
            expect_bootloader_from_adb=True,
            info={"display_id": "OPD2404_17.0.0.101(CN01)"},
            run_probe=probe,
            sleep=lambda _: self.fail("should not sleep when fastboot found"),
            monotonic=lambda: 0.0,
        )
        self.assertEqual(calls, [["fastboot", "devices"]])


if __name__ == "__main__":
    unittest.main()
