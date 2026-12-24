# SPDX-License-Identifier: BSD-2-Clause-Patent
"""为 OPD2404 生成带 newc 覆盖层的 Android v4 临时启动镜像。"""

import argparse
import gzip
import hashlib
from pathlib import Path, PurePosixPath
import stat
import struct
import tomllib
import zlib

ROOT = Path(__file__).resolve().parents[1]
PAGE = 4096
HEADER = 1580
SUMS = "PREBUILT-SHA256SUMS"
# 只收录运行时依赖，避免把主机工具、工作记录和设备配置带进镜像。
RUNTIME = {
    "installer": ("__init__", "apple_inputs", "assemble", "baseline", "boot_guard", "executor", "f2fs_shrink",
                  "host", "layout", "macos_seed", "prebuilt", "state", "tablet_server", "tablet_setup", "usb_transport",
                  "wizard_controller"),
    "scripts": ("pad_device_identity", "pad_install", "prelink_pad_kernel",
                "stage_pad_dualmode", "build_pad_boot_switch", "build_pad_companion", "build_pad_osk"),
    "tools": ("boot_hook", "apple_aea", "build_installer_img"),
}
PRIVATE_PARTS = {".git", "__pycache__", "evidence", "private", "device.local.json", "device.json", "local.toml"}


def _private(path):
    return any(part.lower() in PRIVATE_PARTS for part in path.parts)


def _add_binary(files, spec):
    # Windows 盘符中的冒号属于主机路径。归档只记录目标路径。
    spec = str(spec)
    split = spec.find(":", len(Path(spec).drive))
    source = Path(spec if split < 0 else spec[:split])
    dest = "bin/" + source.name if split < 0 else spec[split + 1:].removeprefix("/")
    path = PurePosixPath(dest)
    if (not dest or str(path) != dest or path.is_absolute() or ".." in path.parts or not path.name
            or "\\" in dest or ":" in dest or "\0" in dest or dest == "TRAILER!!!" or _private(path)):
        raise ValueError("附加程序目标路径无效")
    if (not source.is_file() or source.is_symlink() or _private(source.resolve())
            or not source.stat().st_size):
        raise ValueError("附加程序需要非空普通文件且禁止私有路径")
    if (dest in files or dest == "opt/caihong/" + SUMS or any(str(p) in files for p in path.parents)
            or dest.startswith("opt/caihong/" + SUMS + "/")
            or any(name.startswith(dest + "/") for name in files)):
        raise ValueError(f"附加程序路径冲突 {dest}")
    files[dest] = (0o755, source.read_bytes())


def _align(n, unit=PAGE):
    return n + (-n % unit)


def _newc(files):
    entries = {}
    for name, (mode, data) in files.items():
        for parent in PurePosixPath(name).parents:
            if str(parent) != ".":
                entries[str(parent)] = (stat.S_IFDIR | 0o755, b"")
        entries[name] = (stat.S_IFREG | mode, data)
    out = bytearray()
    for ino, (name, (mode, data)) in enumerate([*sorted(entries.items()), ("TRAILER!!!", (0, b""))], 1):
        raw = name.encode() + b"\0"
        numbers = (ino, mode, 0, 0, 2 if stat.S_ISDIR(mode) else 1, 0, len(data),
                   0, 0, 0, 0, len(raw), 0)
        out.extend(b"070701" + b"".join(b"%08x" % n for n in numbers) + raw)
        out.extend(bytes(-len(out) % 4))
        out.extend(data)
        out.extend(bytes(-len(out) % 4))
    return bytes(out) + bytes(-len(out) % 512)


def build_overlay(root=ROOT, *, sums=None, extra_bin=()):
    root = Path(root).resolve()

    def read(name):
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"覆盖层禁止外部链接 {name}")
        return path.read_bytes()

    init = read("boot/installer/init")
    dhcp = read("boot/installer/udhcpc.script")
    for script in (init, dhcp):
        if not script.startswith(b"#!/bin/sh\n") or b"\r" in script:
            raise ValueError("安装器脚本必须使用 /bin/sh 和 LF 换行")
    board = read("board.toml")
    spec = tomllib.loads(board.decode())["bootimg"]["image"]
    if (spec["header_version"], spec["pagesize"]) != (4, PAGE):
        raise ValueError("板级启动镜像配置不匹配")
    files = {"init": (0o755, init),
             "etc/udhcpc.script": (0o755, dhcp),
             "usr/share/udhcpc/default.script": (0o755, dhcp),
             "etc/installer-board": (0o644, b"DISK=/dev/sda\nSESSION_SECONDS=1800\n"),
             "opt/caihong/board.toml": (0o644, board),
             "opt/caihong/VERSION": (0o644, read("VERSION"))}
    for folder, modules in RUNTIME.items():
        for module in modules:
            name = f"{folder}/{module}.py"
            files["opt/caihong/" + name] = (0o644, read(name))
    core = root / "sources/UniXNU"
    profile = core / "profiles/os/macos-27.3-26C5035r/profile.toml"
    for path in [*sorted((core / "kits/XnuPrelink").glob("*.py")), profile]:
        if path.is_file():
            name = path.relative_to(root).as_posix()
            files["opt/caihong/" + name] = (0o644, read(name))
    for spec in extra_bin:
        _add_binary(files, spec)
    if sums is not None:
        checksums = Path(sums).read_bytes()
    elif (root / SUMS).is_file():
        checksums = read(SUMS)
    else:
        # 发布清单包含最终镜像，打包前只能为内置文件生成独立摘要。
        checksums = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                            for name, (_, data) in sorted(files.items())).encode()
    files["opt/caihong/" + SUMS] = (0o644, checksums)
    return _newc(files)


def _members(data, *, extract=None):
    """依次读取 Linux initramfs 中串接的原始或 gzip 压缩归档。"""
    pos = 0
    while pos < len(data):
        if data[pos] == 0:
            pos += 1
            continue
        if data[pos:pos+2] == b"\x1f\x8b":
            decoder = zlib.decompressobj(31)
            raw = decoder.decompress(data[pos:])
            if not decoder.eof or not raw:
                raise ValueError("压缩根文件系统不完整")
            yield from _members(raw, extract=extract)
            pos = len(data) - len(decoder.unused_data)
            continue
        start = pos
        while True:
            header = data[pos:pos+110]
            if len(header) != 110 or header[:6] not in (b"070701", b"070702"):
                raise ValueError("无效的 newc 文件头")
            fields = [int(header[i:i+8], 16) for i in range(6, 110, 8)]
            mode, size, length = fields[1], fields[6], fields[11]
            pos += 110
            end = pos + length
            if not length or end > len(data) or data[end-1] or b"\0" in data[pos:end-1]:
                raise ValueError("无效的 newc 路径")
            name = PurePosixPath(data[pos:end-1].decode("utf-8", "surrogateescape"))
            pos = start + _align(end - start, 4)
            if pos + size > len(data):
                raise ValueError("newc 文件截断")
            if name.is_absolute() or ".." in name.parts or _private(name):
                raise ValueError(f"根文件系统含私有路径 {name}")
            payload = data[pos:pos + size] if str(name) == extract else size
            pos = start + _align(pos + size - start, 4)
            if str(name) == "TRAILER!!!":
                break
            yield str(name), (mode, payload)


def inspect_installer_img(path):
    path = Path(path)
    with path.open("rb") as stream:
        header = stream.read(PAGE)
        if len(header) != PAGE or header[:8] != b"ANDROID!":
            raise ValueError("Android 启动镜像头无效")
        kernel, ramdisk, _, length = struct.unpack_from("<4I", header, 8)
        version, = struct.unpack_from("<I", header, 40)
        if version != 4 or length not in (HEADER, HEADER + 4) or not kernel or not ramdisk:
            raise ValueError("需要带内核和根文件系统的 v4 镜像")
        signature, = struct.unpack_from("<I", header, HEADER)
        offset = PAGE + _align(kernel)
        if path.stat().st_size != offset + _align(ramdisk) + _align(signature):
            raise ValueError("镜像长度或页对齐错误")
        stream.seek(offset)
        files = dict(_members(stream.read(ramdisk)))
    for name in ("init", "opt/caihong/board.toml"):
        mode, size = files.get(name, (0, 0))
        if not stat.S_ISREG(mode) or not size or (name == "init" and not mode & 0o111):
            raise ValueError(f"缺少有效的 /{name}")
    return dict(header_version=version, header_size=length, page_size=PAGE, kernel_size=kernel,
                ramdisk_size=ramdisk, files=sorted(files))


def extract_ramdisk_file(image_path: Path, target_name: str) -> bytes:
    info = inspect_installer_img(image_path)
    target_name = target_name.lstrip("/")
    with Path(image_path).open("rb") as stream:
        stream.seek(PAGE + _align(info["kernel_size"]))
        data = stream.read(info["ramdisk_size"])
    result = None
    for name, (mode, payload) in _members(data, extract=target_name):
        if name == target_name:
            result = payload if stat.S_ISREG(mode) else None
    if result is None:
        raise ValueError(f"镜像缺少文件 /{target_name}")
    return result


def clone_with_extra_cmdline(image_path: Path, output_path: Path, extra_cmdline: str) -> Path:
    inspect_installer_img(image_path)
    if (not isinstance(extra_cmdline, str) or not extra_cmdline.strip()
            or any(c in extra_cmdline for c in "\0\r\n")):
        raise ValueError("附加启动参数无效")
    source, output = Path(image_path), Path(output_path)
    if output.exists() and output.samefile(source):
        raise ValueError("临时镜像不得覆盖原镜像")
    image = bytearray(source.read_bytes())
    existing = image[44:44 + 1536].split(b"\0", 1)[0].decode()
    cmdline = (existing + " " + extra_cmdline.strip()).strip().encode()
    if len(cmdline) >= 1536:
        raise ValueError("启动参数过长")
    image[44:44 + 1536] = cmdline.ljust(1536, b"\0")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(image)
    inspect_installer_img(output)
    return output


def build_installer_img(kernel, output, *, dtb=None, base_ramdisk=None, root=ROOT,
                        gzip_overlay=False, sums=None, cmdline="", extra_bin=()):
    image = Path(kernel).read_bytes()
    if not image or b"\0" in cmdline.encode() or len(cmdline.encode()) >= 1536:
        raise ValueError("内核为空或启动参数无效")
    if dtb:
        image += Path(dtb).read_bytes()
    ramdisk = Path(base_ramdisk).read_bytes() if base_ramdisk else b""
    if ramdisk:
        dict(_members(ramdisk))
    overlay = build_overlay(root, sums=sums, extra_bin=extra_bin)
    if gzip_overlay:
        overlay = gzip.compress(overlay, compresslevel=9, mtime=0)
        overlay = overlay[:9] + b"\xff" + overlay[10:]
    ramdisk += bytes(-len(ramdisk) % 4) + overlay
    header = bytearray(PAGE)
    struct.pack_into("<8s4I16xI1536sI", header, 0, b"ANDROID!", len(image), len(ramdisk),
                     0, HEADER, 4, cmdline.encode(), 0)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as stream:
        for part in (header, image, ramdisk):
            stream.write(part)
            stream.write(bytes(-len(part) % PAGE))
    return inspect_installer_img(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--dtb", type=Path)
    parser.add_argument("--base-ramdisk", type=Path)
    parser.add_argument("--output", "-o", type=Path, default=Path("installer.img"))
    parser.add_argument("--gzip", action="store_true", dest="gzip_overlay")
    parser.add_argument("--sums", type=Path)
    parser.add_argument("--extra-bin", action="append", default=[], metavar="HOST_PATH[:DEST_PATH]",
                        help="额外打包的可执行文件，可重复指定，默认放入 /bin")
    parser.add_argument("--cmdline", default="")
    args = parser.parse_args()
    build_installer_img(**vars(args))
    print(f"已生成 {args.output}")


if __name__ == "__main__":
    main()
