# SPDX-License-Identifier: BSD-2-Clause-Patent
"""内存安装器的平板控制台与 USB 状态回归。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tools import build_installer_img as image, build_installer_rootfs as rootfs

ROOT = Path(__file__).resolve().parents[1]
INIT = ROOT / "boot/installer/init"


class InstallerConsole(unittest.TestCase):
    def test_kernel_options(self):
        options = "console=tty0 fbcon=nodefer consoleblank=0"
        self.assertEqual(rootfs.installer_cmdline(""), options)
        before = "rdinit=/init console=ttyS0,115200 console=tty1 consoleblank=30 fbcon=defer fbcon=rotate:1 -- boot"
        expected = "rdinit=/init console=ttyS0,115200 fbcon=rotate:1 " + options + " -- boot"
        self.assertEqual(image.installer_cmdline(before), expected)
        self.assertEqual(image.installer_cmdline(expected), expected)
        with self.assertRaises(ValueError):
            image.installer_cmdline("quiet\nbad")

    @unittest.skipUnless(shutil.which("sh"), "需要主机 shell")
    def test_status_is_visible_before_udc_and_separate_from_acm(self):
        subprocess.run(["sh", "-n", INIT], check=True)
        init = INIT.read_text(encoding="utf-8")
        self.assertIn('"pad.host_usb=1" if args.mode == "host-usb"', (ROOT / "scripts/pad_install.py").read_text(encoding="utf-8"))
        usb = init.split("elif grep -qw 'pad\\.host_usb=1'", 1)[1].split("elif [ -x /bin/pad-installer-ui", 1)[0]
        self.assertIn("wake_display_backlight\n        usb_status", usb)
        self.assertLess(init.index(usb), init.index('echo "$udc_name" >"$g/UDC"'))
        self.assertIn("</dev/ttyGS0 >/dev/ttyGS0", init)
        funcs = init[init.index("installer_status()"):init.index("DISK=/dev/sda")]
        funcs += init[init.index("usb_status()"):init.index("load_modules storage")]
        self.assertNotIn("ttyGS", funcs)
        with tempfile.TemporaryDirectory() as folder:
            script = funcs.replace("/run/installer-host", "marker").replace("-c /dev/tty0", "-f tty0")
            script = script.replace("/dev/tty0", "tty0").replace("/dev/console", "console")
            run = lambda: subprocess.run(["sh", "-c", script + "\nusb_status"], cwd=folder, check=True)
            run()
            self.assertIn("Waiting for USB", (Path(folder) / "console").read_text())
            (Path(folder) / "marker").touch()
            (Path(folder) / "tty0").touch()
            run()
            self.assertIn("USB connected", (Path(folder) / "tty0").read_text())
