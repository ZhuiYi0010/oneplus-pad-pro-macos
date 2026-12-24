# SPDX-License-Identifier: BSD-2-Clause-Patent
"""平板安装、检查与恢复。"""

import argparse
from pathlib import Path
import struct
import subprocess
import sys
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import executor


def parser():
    root = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    root.add_argument("--serial", help="USB 序列号")
    commands = root.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        sub = commands.add_parser(name, help=help_text, allow_abbrev=False)
        sub.add_argument("--serial", default=argparse.SUPPRESS, help="USB 序列号")
        return sub

    command("inspect", "只读检查设备")
    baseline = command("baseline-check", "检查原厂系统基线与降级风险")
    baseline.add_argument("package_path", nargs="?", type=Path, help="官方全量包 payload.bin 或解包镜像目录")
    baseline.add_argument("--package", "--ota", dest="package", type=Path, help="官方全量包 payload.bin 或解包镜像目录")
    switch = command("switch", "设置下次启动目标")
    switch.add_argument("target", choices=["android", "macos", "menu", "fastboot"])
    switch.add_argument("--no-reboot", action="store_true", help="仅设置目标")
    install = command("install", "安装 macOS")
    update = command("update", "更新启动文件")
    restore = command("restore-android", "恢复 Android")
    for sub in (install, update, restore):
        sub.add_argument("--work", type=Path, default=Path("out/install"), help="事务目录")
        sub.add_argument("--execute", action="store_true", help="执行操作，默认只读预览")
    for sub in (install, update):
        sub.add_argument("--esp-image", type=Path, help="1 GiB FAT32 启动镜像")
        sub.add_argument("--stage0", type=Path)
        sub.add_argument("--uefi", type=Path)
    sizes = install.add_mutually_exclusive_group()
    sizes.add_argument("--macos-gib", type=int, help="macOS 四个分区合计容量")
    sizes.add_argument("--android-gib", type=int, help="Android 用户数据容量")
    mode = install.add_mutually_exclusive_group()
    mode.add_argument("--erase-userdata", action="store_true", help="清除 Android 数据")
    mode.add_argument("--keep-android-data", action="store_true", help="缩小 F2FS")
    install.add_argument("--f2fs-shrink", type=Path, help="Recovery 缩容工具")
    install.add_argument("--stock-boot-backup", type=Path)
    install.add_argument("--boot-mode", choices=["stage0", "tethered"], default="stage0")
    install.add_argument("--root-image", type=Path)
    install.add_argument("--data-image", type=Path)
    update.add_argument("--update-boot-a", action="store_true", help="重新生成并更新 boot_a")
    update.add_argument("--boot-image", type=Path, help="更新为指定的挂接镜像")
    restore.add_argument("--backup", required=True, type=Path, help="含 manifest.json 的原厂备份目录")
    restore.add_argument("--erase-userdata", action="store_true", help="清除 Android 数据")
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        t = executor.HostTransport(args.serial, getattr(args, "f2fs_shrink", None))
        if args.command == "inspect":
            executor.cmd_inspect(t)
        elif args.command == "baseline-check":
            result = executor.cmd_baseline_check(t, args.package or args.package_path)
            return 0 if result.ready else 2
        elif args.command == "switch":
            executor.cmd_switch(t, args.target, args.no_reboot)
        else:
            actions = {"install": executor.cmd_install, "update": executor.cmd_update,
                       "restore-android": executor.cmd_restore_android}
            actions[args.command](t, args)
    except subprocess.SubprocessError as exc:
        print("外部命令执行失败", exc.cmd[0], file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, struct.error, zlib.error) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
