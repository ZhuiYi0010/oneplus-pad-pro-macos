#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并暂存状态栏启动切换工具。"""

if __package__:
    from . import build_pad_boot_switch as build
else:
    import build_pad_boot_switch as build

SRC = build.ROOT / "userland/pad-companion/PadCompanion.m"
IDENT = "org.opd2404.companion"
CONTENTS = "Applications/PadCompanion.app/Contents"
BINARY = CONTENTS + "/MacOS/PadCompanion"
INFO = CONTENTS + "/Info.plist"
PLIST = "Library/LaunchAgents/org.opd2404.companion.plist"


def main():
    flags = ("-fobjc-arc", "-fblocks", "-Wno-deprecated-declarations", "-Wno-unused-parameter",
             "-framework", "AppKit", "-framework", "Foundation", "-framework", "IOKit")
    build.build_signed(__doc__, "pad-companion", SRC, IDENT, BINARY, (INFO, PLIST), flags)


if __name__ == "__main__":
    main()
