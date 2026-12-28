#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""从锁定的 Ubuntu noble ARM64 包构建安装器基础 initramfs，可选生成 Android v4 镜像。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import io
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from typing import NamedTuple
from urllib.parse import urlsplit
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from installer.prebuilt import _zstd
from installer.state import file_sha256
from tools.build_installer_img import build_installer_img, installer_cmdline
from tools.patch_installer_dtb import patch_installer_dtb

REQUIRED = set("busybox-static python3.12-minimal f2fs-tools dmsetup dosfstools mtools e2fsprogs "
               "gdisk util-linux wpasupplicant iw zstd ca-certificates python3-cryptography python3-cffi-backend".split())
APPLETS = ("sh mount umount mkdir ln cat sed sleep sync stty watchdog blockdev dd gzip gunzip "
           "sha256sum cp mv rm reboot poweroff insmod ip udhcpc chown chmod env grep kill ps dmesg "
           "touch mktemp find sort head tail tr wc cut readlink ls df free date awk stat").split()
PROGRAMS = ("fsck.f2fs resize.f2fs dmsetup mkfs.fat fsck.fat mcopy mmd mdir mke2fs e2fsck sgdisk "
            "losetup blkdiscard blkid wipefs wpa_supplicant iw zstd lzfse tar cpio python3.12").split()
BIN_DIRS = ("bin", "sbin", "usr/bin", "usr/sbin")
MULTIARCH = "aarch64-linux-gnu"
LIB_DIRS = ("lib/" + MULTIARCH, "usr/lib/" + MULTIARCH, "lib")
STATIC = ("pad-installer-ui", "boot-switch", "reboot-bootloader", "pad-f2fs-online-shrink")
INSTALL_CAPABILITY_TOOLS = (
    "sh", "mount", "umount", "blockdev", "losetup", "blkdiscard", "dmsetup", "sgdisk",
    "mkfs.ext4", "fsck.ext4", "mkfs.fat", "fsck.fat", "fsck.f2fs", "resize.f2fs",
    "mcopy", "mmd", "mdir", "mdel", "mdeltree", "wpa_supplicant", "iw", "udhcpc",
    "zstd", "lzfse", "python3", "pad-installer-ui", "boot-switch", "reboot-bootloader",
    "pad-f2fs-online-shrink",
)
APFS_CAPABILITY_TOOLS = ("mkapfs", "apfsck")


def load_lockfile(path=ROOT / "pins/installer-rootfs.lock.toml"):
    with Path(path).open("rb") as stream:
        packages = tomllib.load(stream).get("deb")
    if not isinstance(packages, list):
        raise ValueError("锁文件缺少 [[deb]] 列表")
    names, filenames = set(), set()
    for entry in packages:
        if not isinstance(entry, dict) or any(
                not isinstance(entry.get(key), str) or not entry[key].strip()
                for key in ("name", "version", "url", "filename", "sha256")):
            raise ValueError("deb 条目缺少必要字段")
        name, filename = entry["name"], entry["filename"]
        url = urlsplit(entry["url"])
        if (not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name)
                or not re.fullmatch(r"[\w.+~-]+\.deb", filename, re.ASCII)
                or not entry["url"].startswith("https://") or not url.hostname
                or not re.fullmatch("[a-f0-9]{64}", entry["sha256"])):
            raise ValueError(f"无效的包名、文件名、网址或 SHA-256 {name}")
        if name in names or filename.casefold() in filenames:
            raise ValueError(f"重复的包名或文件名 {name}")
        names.add(name)
        filenames.add(filename.casefold())
    if REQUIRED - names:
        raise ValueError(f"缺少运行时包 {sorted(REQUIRED - names)}")
    return packages


def _fetch(entry, cache, proxy):
    path = cache / entry["filename"]
    if path.is_file() and file_sha256(path) == entry["sha256"]:
        return path
    handlers = [urllib.request.ProxyHandler({"https": proxy})] if proxy else []
    opener = urllib.request.build_opener(*handlers)
    with tempfile.TemporaryDirectory() as tmp:
        download = Path(tmp) / path.name
        with opener.open(entry["url"], timeout=90) as response, download.open("wb") as out:
            shutil.copyfileobj(response, out)
        if file_sha256(download) != entry["sha256"]:
            raise ValueError(f"{path.name} SHA-256 校验失败")
        shutil.move(download, path)
    return path


def _deb_payload(path):
    with path.open("rb") as stream:
        if stream.read(8) != b"!<arch>\n":
            raise ValueError("deb 文件头错误")
        while header := stream.read(60):
            if len(header) != 60 or header[-2:] != b"\x60\n" or not header[48:58].strip().isdigit():
                raise ValueError("ar 成员头损坏")
            size = int(header[48:58])
            name = header[:16].rstrip(b" /")
            if name in (b"data.tar.gz", b"data.tar.xz", b"data.tar.bz2", b"data.tar.zst"):
                data = stream.read(size)
                if len(data) != size:
                    raise ValueError("deb 数据截断")
                if name == b"data.tar.zst":
                    with tempfile.TemporaryDirectory() as tmp:
                        source, raw = Path(tmp) / "data.tar.zst", Path(tmp) / "data.tar"
                        source.write_bytes(data)
                        _zstd(source, raw, decode=True)
                        return raw.read_bytes()
                return data
            stream.seek(size + size % 2, 1)
    raise ValueError("deb 缺少 data.tar 成员")


def _inside(root, path):
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法解析路径 {path}") from exc
    if not resolved.is_relative_to(root):
        raise ValueError(f"路径越界 {path}")
    return resolved


def _link(path, target, root):
    """无符号链接权限的 Windows 使用文件副本，打包时由显式链接表还原。"""
    try:
        path.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        source = root / target[1:] if target.startswith("/") else path.parent / target
        source = _inside(root, source)
        if source.is_file():
            shutil.copyfile(source, path)
        elif target == "/run/resolv.conf":
            # DHCP 会在启动后创建目标，归档中始终写为链接。
            path.touch(exist_ok=False)


def extract_deb(package_path, destination, *, use_dpkg_deb=False):
    """只接受普通文件、目录和受限链接。解包时不运行维护脚本。"""
    package = Path(package_path)
    root = Path(destination).resolve()
    root.mkdir(parents=True, exist_ok=True)
    # noble 中这两个系统链接需要以目标根目录为基准重新定位。
    known_links = {"usr/lib/python3.12/sitecustomize.py": "/etc/python3.12/sitecustomize.py",
                   "etc/rmt": "/usr/sbin/rmt"}
    if use_dpkg_deb:
        subprocess.run(["dpkg-deb", "-x", package.resolve(), root], check=True)
        for name, target in known_links.items():
            path = root / name
            if path.is_symlink() and path.readlink().as_posix() == target:
                _inside(root, path.parent)
                path.unlink()
                path.symlink_to(posixpath.relpath(target[1:], posixpath.dirname(name)))
        return
    links = {}
    with tarfile.open(fileobj=io.BytesIO(_deb_payload(package)), mode="r:*") as archive:
        for item in archive:
            rel = PurePosixPath(item.name)
            if (rel.is_absolute() or ".." in rel.parts or "\\" in item.name or ":" in item.name
                    or (not rel.parts and not item.isdir())
                    or any(part.endswith((" ", ".")) for part in rel.parts)):
                raise ValueError(f"不安全的 deb 路径 {item.name}")
            if not rel.parts and item.isdir():
                continue
            path = root
            for part in rel.parts:
                path /= part
                if path.is_symlink() or path.is_junction() or path in links:
                    raise ValueError(f"禁止通过链接写入 {item.name}")
            path.parent.mkdir(parents=True, exist_ok=True)
            if item.isdir():
                path.mkdir(exist_ok=True)
            elif item.isfile():
                # 不覆盖已有硬链接所指向的内容。
                if path.is_file():
                    path.unlink()
                with archive.extractfile(item) as source, path.open("xb") as out:
                    shutil.copyfileobj(source, out)
                path.chmod(0o755 if item.mode & 0o111 else 0o644)
            elif item.issym():
                target = item.linkname
                if known_links.get(str(rel)) == target:
                    target = posixpath.relpath(target[1:], str(rel.parent))
                if not target or target.startswith("/") or "\\" in target or ":" in target or path.exists():
                    raise ValueError(f"不安全的 deb 链接 {item.name}")
                _inside(root, path.parent / target)
                links[path] = target
            else:
                raise ValueError(f"不支持的 deb 成员 {item.name}")
    # 允许目标排在链接之后，先建立被其他链接引用的目标。
    while links:
        count = len(links)
        for path, target in list(links.items()):
            if _inside(root, path.parent / target) not in links:
                _link(path, target, root)
                del links[path]
        if len(links) == count:
            raise ValueError("deb 含循环链接")


class ElfDeps(NamedTuple):
    interpreter: str | None
    needed: tuple[str, ...]


def inspect_elf64_deps(elf_bytes):
    """由程序头定位动态字符串表，支持已剥离节表的 ELF64。"""
    data = elf_bytes

    def region(offset, size):
        if offset + size > len(data):
            raise ValueError("ELF 段越界")
        return data[offset:offset + size]

    def string(table, offset):
        end = table.find(b"\0", offset)
        if end <= offset:
            raise ValueError("ELF 字符串无效")
        return table[offset:end].decode("utf-8")

    if len(data) < 64 or data[:6] != b"\x7fELF\x02\x01":
        raise ValueError("需要小端 ELF64 文件")
    phoff, = struct.unpack_from("<Q", data, 32)
    stride, count = struct.unpack_from("<HH", data, 54)
    if (count and stride < 56) or phoff + stride * count > len(data):
        raise ValueError("ELF 程序头无效")
    interp = address = size = None
    loads, offsets = [], []
    for index in range(count):
        kind, _, offset, va, _, length, _, _ = struct.unpack_from("<II6Q", data, phoff + index * stride)
        if kind == 1:
            if offset + length > len(data):
                raise ValueError("ELF 加载段越界")
            loads.append((va, offset, length))
        elif kind == 3:
            interp = string(region(offset, length), 0)
        elif kind == 2:
            dyn = region(offset, length)
            if len(dyn) % 16:
                raise ValueError("ELF 动态段截断")
            for tag, value in struct.iter_unpack("<qQ", dyn):
                if tag == 0:
                    break
                if tag == 1:
                    offsets.append(value)
                elif tag == 5:
                    address = value
                elif tag == 10:
                    size = value
    if not offsets:
        return ElfDeps(interp, ())
    if address is not None and size:
        for va, offset, length in loads:
            if va <= address and address + size <= va + length:
                table = region(offset + address - va, size)
                return ElfDeps(interp, tuple(string(table, i) for i in offsets))
    raise ValueError("ELF 动态字符串表无法映射")


def verify_rootfs_runnable(root):
    root = Path(root).resolve()

    def executable(path):
        path = _inside(root, path)
        return path.is_file() and (os.name == "nt" or path.stat().st_mode & 0o111)

    def interpreter(name, path):
        if not name.startswith("/") or not executable(root / name[1:]):
            raise ValueError(f"{path} 缺少可执行解释器 {name}")

    for path in (root / "bin").iterdir():
        if not executable(path):
            raise ValueError(f"程序不存在或不可执行 {path}")
    for path in root.rglob("*"):
        if path.is_symlink() or path.suffix == ".ko" or not path.is_file():
            continue
        with path.open("rb") as stream:
            magic = stream.read(4)
            if magic == b"\x7fELF":
                loader, needed = inspect_elf64_deps(magic + stream.read())
                if loader:
                    interpreter(loader, path)
                for name in needed:
                    if (any(c in name for c in "/\\:") or not any(
                            _inside(root, root / folder / name).is_file() for folder in LIB_DIRS)):
                        raise ValueError(f"{path} 缺少动态库 {name}")
            elif magic.startswith(b"#!") and executable(path):
                if os.name == "nt" and path.suffix == ".py" and path.is_relative_to(root / "opt/caihong"):
                    continue
                stream.seek(2)
                args = stream.readline(4096).decode().split()
                if not args:
                    raise ValueError(f"{path} 缺少脚本解释器")
                interpreter(args[0], path)
                if args[0] == "/usr/bin/env":
                    if len(args) < 2 or "/" in args[1] or not any(
                            executable(root / folder / args[1]) for folder in BIN_DIRS):
                        raise ValueError(f"{path} 找不到 env 指定的程序 {args[1:]}")


def verify_installer_capabilities(root, *, require_apfs=False):
    """核验组装后的安装器根文件系统具备首次安装、无损升级与恢复所需的全部可执行命令。"""
    root = Path(root).resolve()

    def has_cmd(name):
        for folder in BIN_DIRS:
            candidate = root / folder / name
            if not (candidate.exists() or candidate.is_symlink()):
                continue
            resolved = _inside(root, candidate)
            if resolved.is_file() and (os.name == "nt" or resolved.stat().st_mode & 0o111):
                return True
        return False

    needed = list(INSTALL_CAPABILITY_TOOLS)
    if require_apfs:
        needed.extend(APFS_CAPABILITY_TOOLS)
    missing = [name for name in needed if not has_cmd(name)]
    if missing:
        raise ValueError(f"安装器根文件系统缺少运行命令: {', '.join(missing)}")


REBOOT = b"""\
#define _GNU_SOURCE
#include <linux/reboot.h>
#include <sys/syscall.h>
#include <unistd.h>
int main(void) {
    return syscall(SYS_reboot, LINUX_REBOOT_MAGIC1, LINUX_REBOOT_MAGIC2,
                   LINUX_REBOOT_CMD_RESTART2, "bootloader") < 0;
}
"""


def build_static_arm64_binaries(output_dir, *, cross_prefix="aarch64-linux-gnu-"):
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    compiler = shutil.which(cross_prefix + "gcc") or cross_prefix + "gcc"
    strip = shutil.which(cross_prefix + "strip")
    sources = (ROOT / "boot/installer/ui/pad_installer_ui.c",
               ROOT / "userland/boot-switch/boot-switch.c", None,
               ROOT / "boot/installer/f2fs_online_shrink.c")

    def compile_one(name, source):
        dest = output / name
        cmd = [compiler, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-static"]
        cmd += [source] if source else ["-x", "c", "-"]
        subprocess.run([*cmd, "-o", dest], input=None if source else REBOOT, check=True)
        if strip:
            subprocess.run([strip, "--strip-debug", dest], check=True)

    with ThreadPoolExecutor(len(STATIC)) as pool:
        list(pool.map(compile_one, STATIC, sources))


def _ramdisk(root, archive, links):
    """固定文件顺序、时间和属主，权限按目标机布局设置，不继承宿主的 umask。"""
    entries = {p.relative_to(root).as_posix(): p for p in root.rglob("*")}
    with archive.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb",
                                                  compresslevel=9, mtime=0) as out:
        for ino, name in enumerate([*sorted(entries), "TRAILER!!!"], 1):
            path = entries.get(name)
            if path is None:
                mode, data = 0, b""
            elif name in links or path.is_symlink():
                target = links[name] if name in links else path.readlink().as_posix()
                mode, data = stat.S_IFLNK | 0o777, target.encode()
            elif path.is_dir():
                mode, data = stat.S_IFDIR | 0o755, b""
            else:
                program = name.startswith(("bin/", "usr/bin/")) or path.name.startswith("ld-linux-")
                mode, data = stat.S_IFREG | (0o755 if program else 0o644), path.read_bytes()
            encoded = name.encode() + b"\0"
            numbers = (ino, mode, 0, 0, 2 if stat.S_ISDIR(mode) else 1, 0, len(data),
                       0, 0, 0, 0, len(encoded), 0)
            out.write(b"070701" + b"".join(b"%08x" % n for n in numbers) + encoded)
            out.write(bytes(-out.tell() % 4))
            out.write(data)
            out.write(bytes(-out.tell() % 4))
        out.write(bytes(-out.tell() % 512))


def assemble_rootfs(sysroot_dir, output_root, *, binaries_dir=None, apfs_tools_dir=None, kmods=()):
    """组装到空目录，返回与该目录同级的 base-ramdisk.cpio.gz。"""
    src, root = Path(sysroot_dir).resolve(), Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("基础文件系统输出目录必须为空")
    for directory in ("bin", "lib/modules", "proc", "sys", "dev", "run", "tmp",
                      "usr/bin", "usr/lib/ssl", "etc/ssl/certs"):
        (root / directory).mkdir(parents=True, exist_ok=True)

    def copy(source, dest, mode=0o644):
        target = root / dest
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(mode)

    def program(name):
        for folder in BIN_DIRS:
            path = _inside(src, src / folder / name)
            if path.is_file():
                return path
        raise ValueError(f"缺少 ARM64 程序 {name}")

    links = {"bin/" + name: "busybox" for name in APPLETS}
    links.update({"bin/mkfs.ext4": "mke2fs", "bin/fsck.ext4": "e2fsck",
                  "bin/mdeltree": "mcopy", "bin/mdel": "mcopy",
                  "bin/python3": "../usr/bin/python3.12",
                  "usr/bin/python3": "python3.12", "usr/bin/env": "../../bin/busybox",
                  "etc/resolv.conf": "/run/resolv.conf",
                  "usr/lib/ssl/cert.pem": "../../../etc/ssl/certs/ca-certificates.crt"})
    for name in ["busybox", *PROGRAMS]:
        # Python 以可执行文件的真实路径定位 /usr/lib/python3.12。
        if name == "python3.12":
            copy(program(name), "usr/bin/" + name, 0o755)
            links["bin/" + name] = "../usr/bin/" + name
        else:
            copy(program(name), "bin/" + name, 0o755)
    if binaries_dir is None:
        build_static_arm64_binaries(root / "bin")
    else:
        for name in STATIC:
            copy(Path(binaries_dir) / name, "bin/" + name, 0o755)
    if apfs_tools_dir:
        for name in ("mkapfs", "apfsck"):
            copy(Path(apfs_tools_dir) / name, "bin/" + name, 0o755)
    for module in map(Path, kmods):
        dest = root / "lib/modules" / module.name
        if module.suffix != ".ko" or dest.exists():
            raise ValueError(f"模块名无效或重复 {module.name}")
        copy(module, dest)

    for folder in LIB_DIRS:
        for lib in (src / folder).glob("*.so*"):
            resolved = _inside(src, lib)
            if resolved.is_file():
                copy(resolved, Path(folder) / lib.name, 0o755 if lib.name.startswith("ld-linux-") else 0o644)
        for extra in ("ossl-modules", "gconv"):
            if (src / folder / extra).is_dir():
                shutil.copytree(src / folder / extra, root / folder / extra)
        # gconv 的编码转换模块还会按 SONAME 加载同目录的辅助库。
        for helper in (src / folder / "gconv").glob("lib*.so"):
            links[folder + "/" + helper.name] = "gconv/" + helper.name
    loader = "ld-linux-aarch64.so.1"
    if not (root / "lib" / loader).exists():
        for folder in LIB_DIRS[:2]:
            if (root / folder / loader).is_file():
                links["lib/" + loader] = posixpath.relpath(folder + "/" + loader, "lib")
                break

    for folder in ("usr/lib/python3.12", "usr/lib/python3/dist-packages"):
        if folder.endswith("dist-packages") and not (src / folder).is_dir():
            continue
        shutil.copytree(src / folder, root / folder, ignore=shutil.ignore_patterns(
            "test", "tkinter", "idlelib", "venv", "__pycache__", "*.pyc"))
    for notice in src.glob("usr/share/doc/*/copyright"):
        if not notice.parent.is_symlink() and notice.is_file():
            copy(_inside(src, notice), notice.relative_to(src))
    if (src / "etc/mke2fs.conf").is_file():
        copy(_inside(src, src / "etc/mke2fs.conf"), "etc/mke2fs.conf")

    bundle = "etc/ssl/certs/ca-certificates.crt"
    if (src / bundle).is_file():
        copy(src / bundle, bundle)
    else:
        certs = sorted((src / "usr/share/ca-certificates").rglob("*.crt"), key=lambda p: p.as_posix())
        if not certs:
            raise ValueError("缺少 CA 证书")
        (root / bundle).write_bytes(b"".join(c.read_bytes().rstrip(b"\n") + b"\n" for c in certs))
    for name, data in {"passwd": b"root:x:0:0:root:/run:/bin/sh\n", "group": b"root:x:0:\n",
                       "hosts": b"127.0.0.1 localhost\n::1 localhost\n"}.items():
        (root / "etc" / name).write_bytes(data)
    for name, target in links.items():
        _link(root / name, target, root)
    verify_rootfs_runnable(root)
    verify_installer_capabilities(root, require_apfs=bool(apfs_tools_dir))
    archive = root.parent / "base-ramdisk.cpio.gz"
    _ramdisk(root, archive, links)
    return archive


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check-lock", action="store_true")
    modes.add_argument("--build-binaries-only", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--cache-dir", type=Path, default=ROOT / ".cache/installer-debs")
    parser.add_argument("--proxy")
    parser.add_argument("--cross-prefix", default="aarch64-linux-gnu-")
    parser.add_argument("--use-dpkg-deb", action="store_true")
    parser.add_argument("--apfs-tools-dir", type=Path)
    parser.add_argument("--kmod", action="append", type=Path, default=[])
    parser.add_argument("--kernel", type=Path)
    parser.add_argument("--dtb", type=Path)
    parser.add_argument("--installer-img", type=Path)
    parser.add_argument("--header-version", type=int, choices=(2, 4),
                        help="Android 启动镜像头版本（提供 --dtb 时默认 2，否则默认 4）")
    parser.add_argument("--cmdline", default="", help="写入安装器启动镜像的内核启动参数")
    args = parser.parse_args(argv)
    if args.check_lock:
        print(f"已校验 {len(load_lockfile())} 个 Ubuntu noble ARM64 运行时包")
        return
    if not args.output:
        parser.error("构建需要 --output")
    if args.build_binaries_only:
        build_static_arm64_binaries(args.output, cross_prefix=args.cross_prefix)
        return
    if (args.installer_img or args.dtb) and not args.kernel:
        parser.error("生成镜像需要 --kernel")
    if args.kernel and not args.apfs_tools_dir:
        parser.error("生成完整安装镜像需要提供 --apfs-tools-dir（含 mkapfs 与 apfsck）")
    packages = load_lockfile()
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        with ThreadPoolExecutor(6) as pool:
            downloads = pool.map(lambda row: _fetch(row, args.cache_dir, args.proxy), packages)
            build_static_arm64_binaries(work / "bin", cross_prefix=args.cross_prefix)
            for package in downloads:
                extract_deb(package, work / "sysroot", use_dpkg_deb=args.use_dpkg_deb)
        archive = assemble_rootfs(work / "sysroot", work / "rootfs", binaries_dir=work / "bin",
                                  apfs_tools_dir=args.apfs_tools_dir, kmods=args.kmod)
        dest = args.output / archive.name
        shutil.copyfile(archive, dest)
        print(f"已生成 {dest}")
        if args.kernel:
            image = args.installer_img or args.output / "installer.img"
            header_version = args.header_version if args.header_version is not None else (2 if args.dtb else 4)
            dtb_input = args.dtb
            if dtb_input is not None and header_version == 2:
                patched_dtb = work / "caihong-installer-abl.dtb"
                patched_dtb.write_bytes(patch_installer_dtb(Path(dtb_input).read_bytes()))
                dtb_input = patched_dtb
            build_installer_img(args.kernel, image, dtb=dtb_input, base_ramdisk=dest,
                                gzip_overlay=True, cmdline=installer_cmdline(args.cmdline),
                                header_version=header_version)
            print(f"已生成 {image}")


if __name__ == "__main__":
    main()
