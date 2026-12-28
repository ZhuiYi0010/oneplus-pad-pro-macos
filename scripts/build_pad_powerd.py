#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并暂存低电量联动与极低电量休眠保护守护进程（pad-powerd）。"""

from __future__ import annotations

if __package__:
    from . import build_pad_boot_switch as build
else:
    import build_pad_boot_switch as build

SRC = build.ROOT / "userland/powerd/pad-powerd.m"
IDENT = "org.opd2404.powerd"
BINARY = "bin/pad-powerd"
PLIST = "Library/LaunchDaemons/org.opd2404.powerd.plist"


def main():
    flags = ("-fobjc-arc", "-fblocks", "-Wno-deprecated-declarations", "-Wno-unused-parameter",
             "-framework", "Foundation", "-framework", "IOKit")
    build.build_signed(__doc__, "pad-powerd", SRC, IDENT, BINARY, (PLIST,), flags)


if __name__ == "__main__":
    main()
