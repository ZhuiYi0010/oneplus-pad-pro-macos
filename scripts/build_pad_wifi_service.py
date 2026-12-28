#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并校验 OPD2404 原生 Wi-Fi 用户态协同服务。"""

from __future__ import annotations

if __package__:
    from . import build_pad_boot_switch as build
else:
    import build_pad_boot_switch as build

SRC = build.ROOT / "userland/wifi-service/pad-wifi-service.m"
IDENT = "org.opd2404.wifi-service"
BINARY = "bin/pad-wifi-service"
PLIST_KICK = "Library/LaunchDaemons/org.opd2404.airportd-kick.plist"
PLIST_CONTROLS = "Library/LaunchDaemons/org.opd2404.wifi-controls.plist"
PLIST_JOIN = "Library/LaunchDaemons/org.opd2404.wifi-join.plist"
RESOURCES = (PLIST_KICK, PLIST_CONTROLS, PLIST_JOIN)


def main():
    flags = (
        "-fobjc-arc",
        "-I" + str(SRC.parent),
        "-Wno-unused-parameter",
        "-framework", "Foundation",
        "-framework", "CoreFoundation",
        "-framework", "SystemConfiguration",
        "-framework", "CoreWLAN",
        "-framework", "Security",
        "-framework", "IOKit",
    )
    build.build_signed(__doc__, "wifi-service", SRC, IDENT, BINARY, RESOURCES, flags)


if __name__ == "__main__":
    main()
