#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并核验 OPD2404 的启动切换工具。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "userland/boot-switch/boot-switch.c"
IDENT = "org.opd2404.boot-switch"
BINARY = "bin/boot-switch"
PLIST = "Library/LaunchDaemons/org.opd2404.boot-healthy.plist"
BOOTD = "Library/LaunchDaemons/org.opd2404.bootd.plist"


def verify_macho_cdhash(data, expected_ident):
    """校验 thin arm64e 可执行文件的主 CodeDirectory，返回构建报告中的摘要字段。"""
    if len(data) < 32:
        raise ValueError("Mach-O 文件头不完整")
    magic, cpu, sub, kind, count, size = struct.unpack_from("<6I", data)
    if (magic, cpu, kind) != (0xFEEDFACF, 0x100000C, 2) or sub not in (2, 0x80000002, 0x81000002):
        raise ValueError("需要 arm64e Mach-O 可执行文件")
    at, end = 32, 32 + size
    if end > len(data):
        raise ValueError("Mach-O 加载命令越界")
    signature = None
    for _ in range(count):
        if at + 8 > end:
            raise ValueError("Mach-O 加载命令缺失")
        cmd, length = struct.unpack_from("<2I", data, at)
        if length < 8 or length % 8 or at + length > end:
            raise ValueError("Mach-O 加载命令长度错误")
        if cmd == 0x1D:
            if length != 16 or signature is not None:
                raise ValueError("LC_CODE_SIGNATURE 无效")
            signature = struct.unpack_from("<2I", data, at + 8)
        at += length
    if at != end or signature is None:
        raise ValueError("签名命令缺失或命令表长度错误")
    offset, length = signature
    if offset < end or length < 12 or offset + length > len(data):
        raise ValueError("签名范围无效")
    blob = data[offset:offset + length]
    magic, size, entries = struct.unpack_from(">3I", blob)
    table_end = 12 + entries * 8
    if magic != 0xFADE0CC0 or not table_end <= size <= length:
        raise ValueError("无效的签名 SuperBlob")
    cd = None
    for slot, pos in struct.iter_unpack(">2I", blob[12:table_end]):
        if pos < table_end or pos + 8 > size:
            raise ValueError("签名索引越界")
        tag, n = struct.unpack_from(">2I", blob, pos)
        if n < 8 or pos + n > size:
            raise ValueError("签名子块越界")
        if slot == 0:
            if cd is not None or tag != 0xFADE0C02 or n < 44:
                raise ValueError("主 CodeDirectory 无效")
            cd = blob[pos:pos + n]
    if cd is None:
        raise ValueError("缺少主 CodeDirectory")
    flags, hashes, ident, specials, pages, limit = struct.unpack_from(">6I", cd, 12)
    if not flags & 2 or limit != offset or cd[36:38] != b"\x20\x02" or not 12 <= cd[39] <= 16:
        raise ValueError("需要 SHA-256 临时签名及完整代码范围")
    page_size = 1 << cd[39]
    strings_end = hashes - specials * 32
    if not 44 <= ident < strings_end or hashes + pages * 32 > len(cd):
        raise ValueError("CodeDirectory 偏移越界")
    if not cd[ident:strings_end].startswith(expected_ident.encode() + b"\0"):
        raise ValueError("签名标识不匹配")
    if pages != (limit + page_size - 1) // page_size:
        raise ValueError("签名未覆盖全部代码页")
    for i in range(pages):
        start = hashes + 32 * i
        page = data[i * page_size:min((i + 1) * page_size, limit)]
        if cd[start:start + 32] != hashlib.sha256(page).digest():
            raise ValueError(f"代码页 {i} 的 SHA-256 不匹配")
    return dict(cdhash=hashlib.sha256(cd).hexdigest()[:40],
                sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
                code_directory_page_bytes=page_size)


def build_signed(description, package, src, ident, executable, resources, flags=()):
    """两个用户态程序共用交叉工具链、签名校验和发布清单格式。"""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--work", type=Path, default=ROOT / ".cache/pad-metal-linux")
    parser.add_argument("--output", type=Path, default=ROOT / "out/power-caihong" / package)
    args = parser.parse_args()
    work, out = args.work.resolve(), args.output.resolve()
    binary = out / executable
    binary.parent.mkdir(parents=True, exist_ok=True)
    llvm = work / "llvm-apt/sysroot/usr"
    sdk = work / "sdk-extract/Library/Developer/CommandLineTools/SDKs/MacOSX27.2.sdk"
    tools = work / "bin"
    llvm_bin = llvm / "lib/llvm-24/bin"
    env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", PAD_METAL_SDK=str(sdk),
               PAD_METAL_BIN=str(tools), PAD_METAL_LLVM=str(llvm_bin),
               LD_LIBRARY_PATH=f"{llvm}/lib/x86_64-linux-gnu:{llvm}/lib/llvm-24/lib")
    subprocess.run([tools / "clang", "-target", "arm64e-apple-macos27.0", "-isysroot", sdk,
                    "-O2", "-Wall", "-Wextra", "-Werror", *flags, "-o", binary, src], env=env, check=True)
    subprocess.run([llvm_bin / "llvm-strip", "-x", binary], env=env, check=True)
    subprocess.run([tools / "ldid-metal", f"-S{src.with_name('entitlements.plist')}",
                    "-Hsha256", f"-I{ident}", binary], env=env, check=True)
    info = verify_macho_cdhash(binary.read_bytes(), ident)
    files = {executable: info["sha256"]}
    for name in resources:
        dest = out / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src.with_name(dest.name), dest)
        files[name] = hashlib.sha256(dest.read_bytes()).hexdigest()
    report = dict(built=True, target="macos27", source=src.relative_to(ROOT).as_posix(), **info, files=files)
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{package} 构建完成，CDHash {info['cdhash']}")


def main():
    build_signed(__doc__, "boot-switch", SRC, IDENT, BINARY, (PLIST, BOOTD))


if __name__ == "__main__":
    main()
