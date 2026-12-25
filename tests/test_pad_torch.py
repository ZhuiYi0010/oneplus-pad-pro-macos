# SPDX-License-Identifier: BSD-2-Clause-Patent
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from installer import assemble
from scripts import build_pad_boot_switch as switch
from scripts import build_pad_release, build_pad_torch, stage_pad_dualmode as stage
from tests.test_touch_wizard_and_companion import signed_fixture
from tools import build_installer_img

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")


HARNESS = r'''
#include <assert.h>
#include <stdio.h>
#include "userland/torch/TorchArgs.h"

int main(void) {
    /* 1. 无参和帮助命令 */
    const char *a0[] = {"pad-torch"};
    PadTorchRequest r = opd2404_torch_parse_args(1, a0);
    assert(r.cmd == PAD_TORCH_CMD_HELP && r.error == NULL);

    const char *aHelp[] = {"pad-torch", "--help"};
    r = opd2404_torch_parse_args(2, aHelp);
    assert(r.cmd == PAD_TORCH_CMD_HELP);

    /* 2. status / off 及其多余参数拒绝 */
    const char *aStatus[] = {"pad-torch", "status"};
    r = opd2404_torch_parse_args(2, aStatus);
    assert(r.cmd == PAD_TORCH_CMD_STATUS);

    const char *aStatusExtra[] = {"pad-torch", "status", "1"};
    r = opd2404_torch_parse_args(3, aStatusExtra);
    assert(r.cmd == PAD_TORCH_CMD_INVALID && r.error != NULL);

    const char *aOff[] = {"pad-torch", "off"};
    r = opd2404_torch_parse_args(2, aOff);
    assert(r.cmd == PAD_TORCH_CMD_OFF && r.percent == 0);

    const char *aOffExtra[] = {"pad-torch", "off", "0"};
    r = opd2404_torch_parse_args(3, aOffExtra);
    assert(r.cmd == PAD_TORCH_CMD_INVALID && r.error != NULL);

    /* 3. on 默认值、自定义亮度、自定义定时与非法边界 */
    const char *aOnDef[] = {"pad-torch", "on"};
    r = opd2404_torch_parse_args(2, aOnDef);
    assert(r.cmd == PAD_TORCH_CMD_ON && r.percent == 50 && r.timeout_sec == 0);

    const char *aOnPct[] = {"pad-torch", "on", "80"};
    r = opd2404_torch_parse_args(3, aOnPct);
    assert(r.cmd == PAD_TORCH_CMD_ON && r.percent == 80 && r.timeout_sec == 0);

    const char *aOnTimed[] = {"pad-torch", "on", "100", "1800"};
    r = opd2404_torch_parse_args(4, aOnTimed);
    assert(r.cmd == PAD_TORCH_CMD_ON && r.percent == 100 && r.timeout_sec == 1800);

    const char *badOn[][5] = {
        {"pad-torch", "on", "0", NULL},
        {"pad-torch", "on", "101", NULL},
        {"pad-torch", "on", "-5", NULL},
        {"pad-torch", "on", "+50", NULL},
        {"pad-torch", "on", "50x", NULL},
        {"pad-torch", "on", "50", "0"},
        {"pad-torch", "on", "50", "1801"},
        {"pad-torch", "on", "50", "99999999999999999999"},
    };
    for (size_t i = 0; i < sizeof(badOn) / sizeof(badOn[0]); ++i) {
        int n = badOn[i][3] ? 4 : 3;
        r = opd2404_torch_parse_args(n, badOn[i]);
        assert(r.cmd == PAD_TORCH_CMD_INVALID && r.error != NULL);
    }

    const char *aOnTooMany[] = {"pad-torch", "on", "50", "10", "extra"};
    r = opd2404_torch_parse_args(5, aOnTooMany);
    assert(r.cmd == PAD_TORCH_CMD_INVALID);

    /* 4. toggle 逻辑与目标值计算 */
    const char *aTogDef[] = {"pad-torch", "toggle"};
    r = opd2404_torch_parse_args(2, aTogDef);
    assert(r.cmd == PAD_TORCH_CMD_TOGGLE && r.percent == 50);

    const char *aTogPct[] = {"pad-torch", "toggle", "35"};
    r = opd2404_torch_parse_args(3, aTogPct);
    assert(r.cmd == PAD_TORCH_CMD_TOGGLE && r.percent == 35);

    assert(opd2404_torch_toggle_target(0, 35) == 35);
    assert(opd2404_torch_toggle_target(40, 35) == 0);
    assert(opd2404_torch_toggle_target(0, 0) == OPD2404_TORCH_DEFAULT_PCT);
    assert(opd2404_torch_toggle_target(0, 200) == OPD2404_TORCH_MAX_PCT);

    /* 5. 未知子命令 */
    const char *aUnknown[] = {"pad-torch", "blink"};
    r = opd2404_torch_parse_args(2, aUnknown);
    assert(r.cmd == PAD_TORCH_CMD_INVALID && r.error != NULL);
    return 0;
}
'''


class PadTorchTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_torch_args_c_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test_torch_args.c"
            exe = Path(tmp) / "test_torch_args"
            src.write_text(HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_torch_build_stage_compose_and_sleep_contract(self):
        self.assertIn("build_pad_torch", build_installer_img.RUNTIME["scripts"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "userland/pad-torch"
            with patch.object(switch, "IDENT", build_pad_torch.IDENT):
                data, cdhash = signed_fixture()

            def tool(cmd, *, env, check):
                if Path(cmd[0]).name == "ldid-metal":
                    Path(cmd[-1]).write_bytes(data)

            with patch.object(sys, "argv", ["build", "--output", str(out)]), \
                    patch.object(subprocess, "run", tool), patch("builtins.print"):
                build_pad_torch.main()

            files, hashes = {}, []
            report = stage.stage_torch_into_addon(files, hashes, out, required=True)
            self.assertEqual(set(files), {build_pad_torch.BINARY})
            self.assertEqual(files[build_pad_torch.BINARY][0], 0o755)
            self.assertEqual(report["cdhash"], cdhash)

            # 端到端验证 assemble._compose_components 自动把可选 pad-torch 编入 addon.bin 与 trustcache
            (root / "userland/cdhashes.json").write_text(json.dumps(hashes), encoding="utf-8")
            base = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose_components(dict.fromkeys(assemble.TRUST, base), root)
            addon = (root / "addon.bin").read_bytes()
            self.assertIn(b"bin/pad-torch", addon)
            cache = (root / "trustcache").read_bytes()
            count, _, _, _, offset = struct.unpack_from("<5I", cache)
            self.assertEqual(count, 4)
            self.assertIn(cdhash, [cache[i:i + 20].hex() for i in range(offset + 24, len(cache), 24)])

            # 验证 build_pad_release 已将 pad-torch 纳入可选组件审计清单
            opt_labels = {label for label, _ in build_pad_release.OPTIONAL_USERLAND_PACKAGES}
            self.assertIn("pad-torch", opt_labels)

        # 验证内核睡眠路径自动熄灯护栏与并发锁定
        sleep_cpp = (ROOT / "package/PadSleep.cpp").read_text(encoding="utf-8")
        self.assertIn("opd2404_camera_set_torch(0)", sleep_cpp)
        cam_cpp = (ROOT / "package/PadCamera.cpp").read_text(encoding="utf-8")
        self.assertIn("opd2404_system_sleep_in_progress", cam_cpp)
        torch_c = (ROOT / "userland/torch/pad-torch.c").read_text(encoding="utf-8")
        self.assertIn("SIGPIPE", torch_c)
        self.assertIn("!install_timer_signals()", torch_c)


if __name__ == "__main__":
    unittest.main()
