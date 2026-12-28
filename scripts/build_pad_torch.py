#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并暂存命令行手电筒控制工具（pad-torch）。"""

from __future__ import annotations

if __package__:
    from . import build_pad_boot_switch as build
else:
    import build_pad_boot_switch as build

SRC = build.ROOT / "userland/torch/pad-torch.c"
IDENT = "org.opd2404.torch"
BINARY = "bin/pad-torch"


def main():
    flags = ("-std=c11", "-Wall", "-Wextra", "-Wno-unused-parameter")
    build.build_signed(__doc__, "pad-torch", SRC, IDENT, BINARY, (), flags)


if __name__ == "__main__":
    main()
