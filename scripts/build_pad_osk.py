#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并暂存 OPD2404 屏幕键盘代理。"""

if __package__:
    from . import build_pad_boot_switch as build
else:
    import build_pad_boot_switch as build

SRC = build.ROOT / "userland/osk/pad-osk.m"
IDENT = "org.opd2404.osk"
BINARY = "bin/pad-osk"
PLIST = "Library/LaunchAgents/org.opd2404.osk.plist"


def main():
    flags = ("-fobjc-arc", "-fblocks", "-I" + str(SRC.parent), "-Wno-unused-parameter",
             "-framework", "Foundation", "-framework", "CoreFoundation", "-framework", "IOKit")
    build.build_signed(__doc__, "pad-osk", SRC, IDENT, BINARY, (PLIST,), flags)


if __name__ == "__main__":
    main()
