# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在运行中的 macOS 内无损在线升级（免退回 Android，保留数据并备份 EFI/PREV）。"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable
from contextlib import suppress
import errno
import hashlib
import json
import mmap
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
import zlib

from . import _toml as tomllib
from . import apple_inputs, assemble, device_firmware, prebuilt, root_policy
from .layout import BOARD
from .state import file_sha256, work_lock

DEFAULT_CACHE_DIR = Path("/private/var/db/opd2404-update")
DEFAULT_GITHUB_REPO = "xin1104/oneplus-pad-pro-macos"
BOOT_SWITCH_BIN = Path("/private/var/ngpu/bin/boot-switch")
_DISKUTIL = "/usr/sbin/diskutil"
_BOOT_NAMES = {"unixnupad", "unixnu-boot", "unixnu_boot", "opd2404 boot"}
_OLD_PAYLOADS = tuple("kernel.macho." + kind for kind in ("adt", "gpuaddon", "trustcache", "vroot"))
_BOOT_FIVE_PAYLOADS = ("kernel.macho", *_OLD_PAYLOADS)
Progress = Callable[[int, str], None]
DetailCallback = Callable[..., None]

# 协作式取消标志与提交临界区保护：处于启动目录交换/回读期间绝不允许 SIGTERM 中断事务。
_CANCEL_REQUESTED = False
_IN_COMMIT_CRITICAL = False


class UpdateCancelledError(RuntimeError):
    """用户主动请求取消更新（在安全边界退出并保留已下载断点）。"""


def _check_cancel_point() -> None:
    if _CANCEL_REQUESTED and not _IN_COMMIT_CRITICAL:
        raise UpdateCancelledError("已取消更新，已下载进度已保存")


def _emit_detail(detail_cb: DetailCallback | None, **fields) -> None:
    if detail_cb is None:
        return
    try:
        detail_cb(**fields)
    except Exception:
        pass


def _detect_macos_system_proxy() -> str | None:
    """在 macOS 下读取系统代理配置（scutil --proxy），供 root 更新进程自动继承代理设置。"""
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["/usr/sbin/scutil", "--proxy"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    kv: dict[str, str] = {}
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        kv[k.strip()] = v.strip()
    for prefix in ("HTTPS", "HTTP"):
        if kv.get(f"{prefix}Enable") != "1":
            continue
        host = kv.get(f"{prefix}Proxy", "").strip()
        port_s = kv.get(f"{prefix}Port", "").strip()
        if not host or not re.fullmatch(r"[A-Za-z0-9._:\[\]-]+", host):
            continue
        if not port_s.isdecimal():
            continue
        port = int(port_s)
        if not (1 <= port <= 65535):
            continue
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{port}"
    return None

# 从旧版已安装 ADT 继承本机设备树属性。序列号和 MLB 由继承后的 ECID 统一生成。
_INHERITED_CHOSEN_EXACT = (
    "unique-chip-id",
    "system-uuid",
    "system-id",
    "mac-address-wifi0",
    "mac-address-bluetooth0",
    "dram-base",
    "dram-size",
    "darwinboot-memory-size",
)
_INHERITED_BT_PROPS = ("local-mac-address",)


def _log(msg: str) -> None:
    print(msg, flush=True)


def _extract_archive_compat(archive_path: Path, dest_root: Path, *, kind: str | None = None) -> None:
    """优先使用 prebuilt.extract_archive；macOS 缺少 zstd 时安全回退系统 bsdtar。"""
    try:
        prebuilt.extract_archive(archive_path, dest_root, kind=kind)
        return
    except RuntimeError:
        if sys.platform != "darwin" or not Path("/usr/bin/tar").is_file():
            raise
    # 使用 macOS 系统自带 bsdtar（原生支持 zstd），先全量审计成员路径防止越界或注入
    listing = subprocess.run(
        ["/usr/bin/tar", "-tf", str(archive_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    for raw_line in listing.stdout.splitlines():
        name = raw_line.removeprefix("./").removesuffix("/")
        prebuilt.audit_member_name(name)
    dest_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["/usr/bin/tar", "-xf", str(archive_path), "-C", str(dest_root), "--no-same-owner"],
        check=True,
    )
    prebuilt.audit_prebuilt_tree(dest_root, kind=kind)


def parse_ngpuadd2_entries(addon_path: Path) -> dict[str, tuple[int, bytes]]:
    """纯 Python 解析 NGPUADD2 容器，返回 {rel_path: (mode, raw_bytes)}。"""
    data = Path(addon_path).read_bytes()
    if len(data) < 24 or data[:8] != b"NGPUADD2":
        raise ValueError("旧版 kernel.macho.gpuaddon 格式无效（缺少 NGPUADD2 头）")
    count, _flags, total_size = struct.unpack_from("<IIQ", data, 8)
    if total_size > len(data) or count > 4096:
        raise ValueError("旧版 kernel.macho.gpuaddon 头长度或条目数无效")
    entries: dict[str, tuple[int, bytes]] = {}
    pos = 24
    for _ in range(count):
        if pos + 24 > total_size:
            raise ValueError("旧版 kernel.macho.gpuaddon 条目头截断")
        name_len, mode, orig_size, comp_size = struct.unpack_from("<IIQQ", data, pos)
        pos += 24
        name_pad = (name_len + 7) & ~7
        if pos + name_pad > total_size or name_len < 2 or name_len > 160:
            raise ValueError("旧版 kernel.macho.gpuaddon 条目路径越界")
        raw_name = data[pos:pos + name_len]
        if not raw_name.endswith(b"\0"):
            raise ValueError("旧版 kernel.macho.gpuaddon 条目路径缺少终止符")
        name = raw_name[:-1].decode("utf-8")
        if (not name or name in entries or "\0" in name or "\\" in name or ":" in name
                or any(p in ("", ".", "..") for p in name.split("/"))):
            raise ValueError("旧版 kernel.macho.gpuaddon 条目路径无效或重复")
        pos += name_pad
        comp_pad = (comp_size + 7) & ~7
        if pos + comp_pad > total_size:
            raise ValueError(f"旧版 kernel.macho.gpuaddon 条目载荷截断: {name}")
        body = zlib.decompress(data[pos:pos + comp_size])
        if len(body) != orig_size:
            raise ValueError(f"旧版 kernel.macho.gpuaddon 解压长度不符: {name}")
        pos += comp_pad
        entries[name] = (mode, body)
    return entries


def extract_base_trustcache_modules(trustcache_path: Path) -> list[bytes]:
    """从现有 4 模块 compacted trustcache 提取前 3 个 Apple 官方 v2 基础信任模块。"""
    data = Path(trustcache_path).read_bytes()
    if len(data) < 20:
        raise ValueError("旧版 kernel.macho.trustcache 截断")
    count = struct.unpack_from("<I", data, 0)[0]
    if count < 3 or count > 16 or len(data) < 4 + count * 4:
        raise ValueError(f"旧版 kernel.macho.trustcache 模块数量异常: {count}")
    offsets = list(struct.unpack_from(f"<{count}I", data, 4))
    ends = offsets[1:] + [len(data)]
    modules: list[bytes] = []
    for idx in range(3):
        start, end = offsets[idx], ends[idx]
        if start < 4 + count * 4 or start >= end or end > len(data):
            raise ValueError(f"旧版 trustcache 模块 {idx} 偏移越界")
        mod = data[start:end]
        assemble._check_module(mod)
        modules.append(mod)
    return modules


def inherit_adt_from_previous(template_adt_bytes: bytes, previous_adt_bytes: bytes) -> bytes:
    """将旧版已安装 ADT 中的本机唯一身份、内存跨度与硬件专有固件无损合并到新版模板 ADT。"""
    prev_nodes: dict = {}
    if assemble._walk_adt(previous_adt_bytes, 0, (), prev_nodes)[0] != len(previous_adt_bytes):
        raise ValueError("旧版 kernel.macho.adt 结构损坏")
    if () not in prev_nodes or ("chosen",) not in prev_nodes:
        raise ValueError("旧版 kernel.macho.adt 缺少根节点或 /chosen 节点")
    old_ecid = prev_nodes[("chosen",)][3].get("unique-chip-id")
    if not old_ecid or old_ecid[1] != 8 or not any(previous_adt_bytes[old_ecid[0]:old_ecid[0] + 8]):
        raise ValueError("旧版 ADT 缺少有效的 unique-chip-id，已中止在线升级")

    adt = bytearray(template_adt_bytes)
    new_nodes: dict = {}
    if assemble._walk_adt(adt, 0, (), new_nodes)[0] != len(adt) or ("chosen",) not in new_nodes:
        raise ValueError("新版模板 kernel.macho.adt 结构无效")

    def _copy_prop(node_path: tuple[str, ...], prop_name: str) -> bool:
        if node_path not in prev_nodes or node_path not in new_nodes:
            return False
        prev_props = prev_nodes[node_path][3]
        if prop_name not in prev_props:
            return False
        off, length = prev_props[prop_name]
        val = bytes(previous_adt_bytes[off:off + length])
        assemble._set_adt_property(adt, node_path, prop_name, val)
        return True

    # 1. 复制蓝牙 MAC
    for prop in _INHERITED_BT_PROPS:
        _copy_prop(("arm-io", "bluetooth"), prop)

    # 2. 复制 /chosen 下身份、物理内存布局以及全部 opd2404-* 本机固件与校准属性
    prev_chosen = prev_nodes[("chosen",)][3]
    for prop in _INHERITED_CHOSEN_EXACT:
        _copy_prop(("chosen",), prop)
    for prop in sorted(prev_chosen.keys()):
        if prop.startswith("opd2404-") and prop != "opd2404-project-version":
            _copy_prop(("chosen",), prop)

    # 3. 以最终 ECID 和已安装的 Wi-Fi 地址构造身份与 V3 NVRAM，再重新获取偏移。
    assemble.apply_board_identity(adt)
    final_nodes: dict = {}
    if assemble._walk_adt(adt, 0, (), final_nodes)[0] != len(adt):
        raise ValueError("合并后的 kernel.macho.adt 结构校验失败")
    final_chosen = final_nodes[("chosen",)][3]
    ecid_meta = final_chosen.get("unique-chip-id")
    if (not ecid_meta or ecid_meta[1] != 8
            or adt[ecid_meta[0]:ecid_meta[0] + 8] != previous_adt_bytes[old_ecid[0]:old_ecid[0] + 8]):
        raise ValueError("合并后的 ADT 未保留本机 unique-chip-id")
    if "random-seed" in final_chosen and final_chosen["random-seed"][1] == 256:
        seed_off = final_chosen["random-seed"][0]
        adt[seed_off:seed_off + 256] = secrets.token_bytes(256)
    prebuilt.audit_adt_runtime(adt, nodes=final_nodes)
    return bytes(adt)


def _release_version(tag: str) -> str:
    # 和原生检测端一致，禁止把任意 Git 标签传给下载器。
    number = r"(?:0|[1-9][0-9]*)"
    identifier = rf"(?:{number}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    version = (rf"v?{number}\.{number}\.{number}(?:-{identifier}(?:\.{identifier})*)?"
               rf"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")
    if not isinstance(tag, str) or not re.fullmatch(version, tag):
        raise ValueError("GitHub Release 版本号无效")
    return tag.removeprefix("v")


def _compare_semver_versions(a: str, b: str) -> int:
    """按 SemVer 2.0 规则比较两个已校验版本号（忽略 +build 元数据），a < b 返回 -1，相等返回 0，a > b 返回 1。"""
    def _split(ver: str):
        core_pre = ver.removeprefix("v").split("+", 1)[0]
        if "-" in core_pre:
            core_s, pre_s = core_pre.split("-", 1)
            pre_parts = pre_s.split(".")
        else:
            core_s, pre_parts = core_pre, None
        return tuple(int(x) for x in core_s.split(".")), pre_parts

    ca, pa = _split(a)
    cb, pb = _split(b)
    if ca != cb:
        return -1 if ca < cb else 1
    if pa is None and pb is None:
        return 0
    if pa is None:
        return 1
    if pb is None:
        return -1
    for xa, xb in zip(pa, pb):
        na, nb = xa.isdigit(), xb.isdigit()
        if na and nb:
            ia, ib = int(xa), int(xb)
            if ia != ib:
                return -1 if ia < ib else 1
        elif na != nb:
            return -1 if na else 1
        elif xa != xb:
            return -1 if xa < xb else 1
    if len(pa) != len(pb):
        return -1 if len(pa) < len(pb) else 1
    return 0


def resolve_latest_release_version(
    *,
    repo: str = DEFAULT_GITHUB_REPO,
    proxy: str | None = None,
    timeout: int = 15,
    allow_prerelease: bool = False,
    max_retries: int = 4,
    retry_base_delay: float = 1.0,
) -> str:
    """查询 GitHub Releases 最新版本号。默认严格忽略草稿与任何 prerelease/beta 预览版；开启 allow_prerelease 时纳入预览版并按 SemVer 2.0 选最高版本。"""
    opener = apple_inputs.build_url_opener(proxy)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "oneplus-pad-pro-macos",
    }
    base = f"https://api.github.com/repos/{repo}/releases"
    suffixes = ("?per_page=20",) if allow_prerelease else ("/latest", "?per_page=10")
    retries = max(0, int(max_retries))
    for suffix in suffixes:
        latest = suffix == "/latest"
        data = None
        missing_latest = False
        for attempt in range(retries + 1):
            req = urllib.request.Request(base + suffix, headers=headers)
            try:
                with opener.open(req, timeout=timeout) as resp:
                    if latest and resp.status == 404:
                        missing_latest = True
                        break
                    if resp.status != 200:
                        raise ValueError(f"查询远端发布失败: HTTP {resp.status}")
                    data = json.loads(resp.read(1 << 20))
                break
            except urllib.error.HTTPError as err:
                if latest and err.code == 404:
                    err.close()
                    missing_latest = True
                    break
                if prebuilt._is_retryable_download_error(err) and attempt < retries:
                    err.close()
                    delay = prebuilt._retry_delay(retry_base_delay, attempt)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise
            except Exception as exc:
                if prebuilt._is_retryable_download_error(exc) and attempt < retries:
                    delay = prebuilt._retry_delay(retry_base_delay, attempt)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise
        if missing_latest:
            continue
        if not isinstance(data, dict if latest else list):
            raise ValueError("远端发布格式无效")
        best_ver: str | None = None
        for item in ([data] if latest else data):
            if not isinstance(item, dict):
                continue
            if item.get("draft", False) is not False:
                continue
            pre_flag = item.get("prerelease", False)
            if not isinstance(pre_flag, bool):
                continue
            if not allow_prerelease and pre_flag:
                continue
            try:
                ver = _release_version(item.get("tag_name"))
            except ValueError:
                continue
            if not allow_prerelease:
                if "-" in ver.split("+", 1)[0]:
                    continue
                return ver
            if best_ver is None or _compare_semver_versions(best_ver, ver) < 0:
                best_ver = ver
        if best_ver is not None:
            return best_ver
        break
    raise ValueError("未找到可用的远端发布版本")


def _payload_dir(unixnu: Path, *, discovery: bool = False) -> Path | None:
    """一次选择一整套载荷，避免混用不同版本的文件。"""
    if unixnu.is_symlink() or unixnu.parent.is_symlink():
        return None
    required = _OLD_PAYLOADS[:1] if discovery else _OLD_PAYLOADS
    for directory in (unixnu / "Payloads", unixnu):
        if not directory.is_symlink() and all(
            (directory / name).is_file() and not (directory / name).is_symlink() for name in required
        ):
            return directory
    return None


def _boot_priority(entry: dict) -> int:
    labels = {str(entry.get(key, "")).strip().casefold() for key in (
        "VolumeName", "MediaName", "DeviceName", "IORegistryEntryName", "Content",
        "FilesystemName", "FilesystemType",
    )}
    labels.add(Path(entry.get("MountPoint") or "/").name.casefold())
    if labels & _BOOT_NAMES:
        return 0
    if labels & {"efi", "dos_fat_32", "windows_fat_32", "ms-dos fat32", "fat32", "msdos"}:
        return 1
    return 2


def _disk_info(dev: str) -> dict:
    info = subprocess.run([_DISKUTIL, "info", "-plist", dev], capture_output=True, check=False)
    if info.returncode or not info.stdout:
        return {}
    with suppress(plistlib.InvalidFileException, ValueError):
        value = plistlib.loads(info.stdout)
        if isinstance(value, dict):
            return value
    return {}


def _unmount(dev: str) -> None:
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run([_DISKUTIL, "unmount", dev], capture_output=True, check=False)


def locate_macos_esp_mount() -> tuple[Path, str | None, bool]:
    """在运行中的 macOS 中查找并按需挂载 unixnu-boot 分区，返回 (mount_path, device_id, mounted_by_us)。"""
    if sys.platform != "darwin":
        raise RuntimeError("自动定位 unixnu-boot 分区仅支持在 macOS 内运行，请使用 --esp-dir 指定目录")
    out = subprocess.run([_DISKUTIL, "list", "-plist"], capture_output=True, check=True).stdout
    listing = plistlib.loads(out)
    candidates = []
    for disk in listing.get("AllDisksAndPartitions", []):
        # DirectUfsData 的 OPD2404 Boot 是整盘 FAT32，无分区表。
        for entry in (disk, *(disk.get("Partitions") or [])):
            dev = entry.get("DeviceIdentifier", "")
            if not isinstance(dev, str) or not re.fullmatch(r"disk[0-9]+(?:s[0-9]+)*", dev):
                continue
            priority = _boot_priority(entry)
            info = None
            if priority == 2:
                if entry is not disk or entry.get("Partitions"):
                    continue
                # 有些整盘条目只有大小和 BSD 名，卷标只在 info 中。
                info = _disk_info(dev)
                priority = _boot_priority(info)
            if priority < 2:
                candidates.append((priority, dev, entry.get("MountPoint"), info))
    for _, dev, mount, info in sorted(candidates, key=lambda item: item[0]):
        mounted = False
        try:
            if not mount:
                if info is None:
                    info = _disk_info(dev)
                if not info:
                    continue
                mount = info.get("MountPoint")
            if not mount:
                res = subprocess.run([_DISKUTIL, "mount", dev], capture_output=True, check=False)
                if res.returncode:
                    continue
                mounted = True
                mount = _disk_info(dev).get("MountPoint")
            if not mount or not Path(mount).is_absolute():
                continue
            if _payload_dir(Path(mount) / "EFI/UniXNU", discovery=True):
                owned, mounted = mounted, False  # 由调用者在升级结束时卸载
                return Path(mount), dev, owned
        finally:
            if mounted:
                _unmount(dev)
    raise RuntimeError("未找到含 EFI/UniXNU/[Payloads/]kernel.macho.adt 的 unixnu-boot 启动分区")


def ensure_decompressed_kernelcache(
    cache_dir: Path,
    *,
    explicit_path: Path | None = None,
    ipsw: str | None = None,
    proxy: str | None = None,
    detail_cb: DetailCallback | None = None,
) -> Path:
    """获取并核验与当前板级版本匹配的明文 KernelCache（优先复用本地缓存，否则按需 Range 拉取单个成员）。"""
    spec = BOARD["kernel"]["prelink"]
    expected_sha = spec["kernelcache_sha256"].lower()
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_dec = cache_dir / "kernelcache.decompressed"

    def _try_candidate(cand: Path) -> Path | None:
        if not cand.is_file():
            return None
        if file_sha256(cand) == expected_sha:
            if cand.resolve() != cached_dec.resolve():
                shutil.copyfile(cand, cached_dec)
            return cached_dec
        try:
            apple_inputs.decode_kernelcache(cand.read_bytes(), cached_dec, expected_sha256=expected_sha)
            return cached_dec
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    if explicit_path is not None:
        res = _try_candidate(Path(explicit_path))
        if res is None:
            raise ValueError(f"指定的 KernelCache 文件与板级摘要不匹配: {explicit_path}")
        return res

    if cached_dec.is_file() and file_sha256(cached_dec) == expected_sha:
        _log("  -> 命中本地已校验 KernelCache 缓存。")
        _emit_detail(detail_cb, phase="kernelcache", file="kernelcache.decompressed", msg="命中本地缓存", exact=50)
        return cached_dec

    ipsw_source = ipsw or BOARD["ipsw"]["url"]
    _log("  -> 正在按需提取 Apple KernelCache（仅下载单个内核缓存成员，不下载整包 IPSW）...")
    kc_start = time.monotonic()
    last_emit = [0.0]

    def _kc_progress(done: int, total: int) -> None:
        now = time.monotonic()
        if done < total and now - last_emit[0] < 0.25:
            return
        last_emit[0] = now
        elapsed = max(0.001, now - kc_start)
        bps = int(done / elapsed)
        exact = 40 + (10 * done // max(1, total))
        _emit_detail(
            detail_cb,
            phase="kernelcache",
            file="KernelCache",
            done=done,
            total=total,
            bps=bps,
            exact=min(50, exact),
            msg="正在按需提取内核基础缓存",
        )

    with apple_inputs.IpswFetcher(ipsw_source, cache_dir=cache_dir, proxy=proxy) as fetcher:
        raw_kc = fetcher.extract_member("KernelCache", progress_cb=_kc_progress)
    apple_inputs.decode_kernelcache(raw_kc.read_bytes(), cached_dec, expected_sha256=expected_sha)
    return cached_dec


def _stage_vendor_firmware_from_previous(
    previous_addon_path: Path,
    vendor_addon_dir: Path,
    *,
    upstream_wifi_dir: Path | None = None,
) -> None:
    """从旧版 NGPUADD2 提取本机 firmware/，并按需融合新版上游 WCN7850 固件（含 board-2.bin）。"""
    old_entries = parse_ngpuadd2_entries(previous_addon_path)
    stock_radio: dict[str, bytes] = {}
    for name, (_mode, body) in old_entries.items():
        if not name.startswith("firmware/"):
            continue
        if name.startswith(device_firmware.RADIO_DIR + "/"):
            leaf = name[len(device_firmware.RADIO_DIR) + 1:]
            if "/" not in leaf:
                stock_radio[leaf] = body
        dest = vendor_addon_dir / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)

    # 若提供了上游 WCN7850 目录（含 fw_amss/fw_m3/fw_b2），优先刷新配套固件与 board-2.bin
    if upstream_wifi_dir and Path(upstream_wifi_dir).is_dir():
        up_dir = Path(upstream_wifi_dir)

        def _read_up(key: str) -> bytes | None:
            p = up_dir / key
            return p.read_bytes() if p.is_file() and p.stat().st_size <= device_firmware.WIFI_MAX_BYTES else None

        def _read_old(key: str) -> bytes | None:
            mapping = {
                "amss20.bin": "amss.bin",
                "amss.bin": "amss.bin",
                "phy_ucode20.elf": "m3.bin",
                "phy_ucode.elf": "m3.bin",
                "bdwlan.elf": "board.bin",
                "regdb.bin": "regdb.bin",
            }
            return stock_radio.get(mapping.get(key, key))

        wifi = device_firmware.select_wifi_firmware(_read_old, _read_up)
        if set(device_firmware.WIFI_FIRMWARE) <= set(wifi):
            vpu = None
            vpu_path = vendor_addon_dir / device_firmware.VPU_ADDON
            if vpu_path.is_file():
                vpu = vpu_path.read_bytes()
            device_firmware.stage_verified_addon(vendor_addon_dir, wifi, vpu)

    device_firmware.require_wifi_firmware(vendor_addon_dir)


def _verify_root_policy(policy: Path, kernel: Path) -> None:
    """原生 Python 包无 cryptography 时仍须校验内核锚点和全部三个签名。"""
    try:
        root_policy.load(policy, check_tables=False, kernel=kernel)
        return
    except ValueError as exc:
        if not isinstance(exc.__cause__, ImportError):
            raise

    headers = []
    root_policy.inspect_bundle(policy.read_bytes(), signed_headers=headers)
    owner = headers[0][120:152]
    with kernel.open("rb") as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as image:
        pos = image.find(b"VROOTKEY")
        while pos >= 0:
            anchor = image[pos:pos + 8 + 384 + 3]
            if len(anchor) == 395 and hashlib.sha256(anchor).digest() == owner:
                break
            pos = image.find(b"VROOTKEY", pos + 1)
        else:
            raise ValueError("目标内核缺少与根策略配套的公钥")
    modulus = anchor[8:-3]
    if not (modulus[0] & 128 and modulus[-1] & 1 and anchor[-3:] == b"\x01\x00\x01"):
        raise ValueError("内核根策略公钥格式错误")
    # 与 root_policy.verify_kernel 一致的 RSA-3072 / 65537 SubjectPublicKeyInfo。
    prefix = bytes.fromhex("308201a2300d06092a864886f70d01010105000382018f003082018a0282018100")
    der = prefix + modulus + b"\x02\x03\x01\x00\x01"
    with tempfile.TemporaryDirectory(dir=kernel.parent) as tmp:
        key, sig = Path(tmp) / "key.pem", Path(tmp) / "signature"
        key.write_bytes(b"-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(der) + b"-----END PUBLIC KEY-----\n")
        for header in headers:
            sig.write_bytes(header[160:])
            result = subprocess.run(
                ["/usr/bin/openssl", "dgst", "-sha256", "-verify", key, "-signature", sig],
                input=header[:160], capture_output=True, check=False,
            )
            if result.returncode:
                raise ValueError("根策略签名与目标内核不匹配")


def _swap_dirs(first: Path, second: Path) -> bool:
    """在支持 RENAME_SWAP 的 macOS 文件系统中一次性交换两个目录。"""
    import ctypes
    swap = getattr(ctypes.CDLL(None, use_errno=True), "renamex_np", None)
    if not swap:
        return False
    swap.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    if swap(os.fsencode(first), os.fsencode(second), 0x02) == 0:
        return True
    code = ctypes.get_errno()
    if code in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL}:
        return False
    raise OSError(code, os.strerror(code))


def _publish_boot(candidate: Path, current: Path, *, verify_fn: Callable[[], None] | None = None) -> None:
    """同卷提交并纳入提交后回读校验事务：校验通过前绝不删除旧备份，失败立即原子回滚。"""
    global _IN_COMMIT_CRITICAL
    previous = current.parent / "PREV/UniXNU"
    if (previous.parent.is_symlink() or previous.is_symlink()
            or (previous.exists() and not previous.is_dir())):
        raise ValueError("EFI/PREV 备份路径无效")
    previous.parent.mkdir(exist_ok=True)
    retired = previous.with_name(".retired-" + secrets.token_hex(8))
    prev_in_critical = _IN_COMMIT_CRITICAL
    _IN_COMMIT_CRITICAL = True
    try:
        if previous.exists():
            previous.replace(retired)
        swapped = False
        committed = False
        try:
            # 交换成功即同时发布新版和备份。FAT 不支持交换时，先将完整旧树
            # 移至固件可启动的 PREV，再用同卷 rename 提交已校验的候选目录。
            if sys.platform == "darwin":
                candidate.replace(previous)
                try:
                    swapped = _swap_dirs(previous, current)
                    if swapped:
                        committed = True
                finally:
                    if not swapped:
                        previous.replace(candidate)
            if not swapped:
                current.replace(previous)
                try:
                    candidate.replace(current)
                    committed = True
                except BaseException:
                    if not current.exists():
                        previous.replace(current)
                    raise
            if sys.platform == "darwin":
                os.sync()
            if verify_fn is not None:
                verify_fn()
        except BaseException as orig_exc:
            # 仅在确实执行过提交（committed=True）时才回滚 current/previous，
            # 防止正向交换未成功却误把原主目录移入临时 candidate 后清理！
            rollback_errors: list[BaseException] = []
            if committed and previous.exists():
                if current.exists():
                    swapped_back = False
                    if swapped and sys.platform == "darwin":
                        try:
                            if _swap_dirs(previous, current):
                                # 反向交换已成功恢复原 current，绝不可再走 rename 回退以免把损坏新版重新换回主目录。
                                swapped_back = True
                                previous.replace(candidate)
                        except BaseException as rb_exc:
                            rollback_errors.append(rb_exc)
                    if not swapped_back:
                        try:
                            if not candidate.exists():
                                current.replace(candidate)
                            previous.replace(current)
                        except BaseException as rb_exc:
                            rollback_errors.append(rb_exc)
                            if not current.exists() and previous.exists():
                                try:
                                    previous.replace(current)
                                except BaseException as rb2:
                                    rollback_errors.append(rb2)
                else:
                    try:
                        previous.replace(current)
                    except BaseException as rb_exc:
                        rollback_errors.append(rb_exc)
            if retired.exists() and not previous.exists():
                try:
                    retired.replace(previous)
                except BaseException as rb_exc:
                    rollback_errors.append(rb_exc)
            if rollback_errors:
                raise RuntimeError(
                    f"提交校验失败且回滚未完全恢复（原异常: {orig_exc}; 回滚异常: {rollback_errors[0]}）"
                ) from orig_exc
            raise
    finally:
        _IN_COMMIT_CRITICAL = prev_in_critical
    if retired.exists():
        shutil.rmtree(retired, ignore_errors=True)


def _verify_committed_boot(esp: Path, expected_hashes: dict[str, str], config_bytes: bytes,
                           *, expected_prev_hashes: dict[str, str] | None = None,
                           require_prev_payloads: bool = True) -> None:
    """提交后从 EFI/UniXNU 与固件实际回退路径 EFI/PREV/UniXNU/Payloads 回读校验全部五载荷摘要。"""
    current = esp / "EFI/UniXNU"
    previous = esp / "EFI/PREV/UniXNU"
    if not previous.is_dir():
        raise ValueError("回退槽 EFI/PREV/UniXNU 备份缺失")
    if require_prev_payloads:
        prev_payload_dir = previous / "Payloads"
        if not prev_payload_dir.is_dir():
            raise ValueError("回退槽 EFI/PREV/UniXNU/Payloads 备份目录缺失")
        if expected_prev_hashes:
            for name, old_sha in expected_prev_hashes.items():
                old_file = prev_payload_dir / name
                if not old_file.is_file() or not old_file.stat().st_size:
                    raise ValueError(f"回退槽备份缺少载荷文件: {name}")
                if file_sha256(old_file) != old_sha:
                    raise ValueError(f"回退槽备份载荷摘要不匹配: {name}")
        else:
            if not all((prev_payload_dir / n).is_file() and (prev_payload_dir / n).stat().st_size > 0 for n in _BOOT_FIVE_PAYLOADS):
                raise ValueError("回退槽 EFI/PREV/UniXNU/Payloads 备份不完整")
    committed_cfg = current / "unixnu.toml"
    if not committed_cfg.is_file() or committed_cfg.read_bytes() != config_bytes:
        raise ValueError("提交后 unixnu.toml 回读不一致")
    dest_dir = _payload_dir(current)
    if dest_dir is None:
        raise ValueError("提交后 EFI/UniXNU 载荷目录不完整")
    for name, expected_sha in expected_hashes.items():
        target = dest_dir / name
        if not target.is_file() or not target.stat().st_size:
            raise ValueError(f"提交后缺少载荷文件: {name}")
        if file_sha256(target) != expected_sha:
            raise ValueError(f"提交后载荷摘要不匹配: {name}")


def _stage_boot(esp: Path, stage: Path, config: str, progress: Progress,
                detail_cb: DetailCallback | None = None,
                *, require_prev_payloads: bool | None = None) -> None:
    efi = esp / "EFI"
    current = efi / "UniXNU"
    if efi.is_symlink() or current.is_symlink() or any(p.is_symlink() for p in current.rglob("*")):
        raise ValueError("旧 EFI 树包含链接")
    paths = {entry.get("path", "Payloads/kernel.macho") for entry in tomllib.loads(config)["entry"]
             if entry.get("type") == "xnu"}
    if paths not in ({"Payloads/kernel.macho"}, {"kernel.macho"}):
        raise ValueError("新版 XNU 引导入口的载荷路径无效或不一致")
    files = {
        "kernel.macho": stage / "kernel.macho",
        "kernel.macho.adt": stage / "board.adt",
        "kernel.macho.gpuaddon": stage / "addon.bin",
        "kernel.macho.trustcache": stage / "trustcache",
        "kernel.macho.vroot": stage / "root.vroot",
    }
    prev_dir = _payload_dir(current)
    prev_had_payloads = (prev_dir is not None) if require_prev_payloads is None else require_prev_payloads
    if require_prev_payloads is True:
        if prev_dir is None or not all((prev_dir / n).is_file() and (prev_dir / n).stat().st_size > 0 for n in _BOOT_FIVE_PAYLOADS):
            raise ValueError("当前启动分区缺少完整旧五载荷（含 kernel.macho），中止覆盖")
    expected_prev_hashes: dict[str, str] | None = None
    if prev_dir is not None and all((prev_dir / n).is_file() and (prev_dir / n).stat().st_size > 0 for n in _BOOT_FIVE_PAYLOADS):
        expected_prev_hashes = {n: file_sha256(prev_dir / n) for n in _BOOT_FIVE_PAYLOADS}
    expected_hashes: dict[str, str] = {}
    # build_boot_fat_tree 在 stage_dir.parent 创建临时目录，不能直接传挂载点。
    with tempfile.TemporaryDirectory(prefix=".ota-", dir=efi) as tmp:
        candidate = assemble.build_boot_fat_tree(
            Path(tmp) / "next", kernel_path=files["kernel.macho"], adt_path=files["kernel.macho.adt"],
            addon_path=files["kernel.macho.gpuaddon"], trustcache_path=files["kernel.macho.trustcache"],
            vroot_path=files["kernel.macho.vroot"], unixnu_toml_text=config,
        )
        if (current / "Resources").is_dir():
            shutil.copytree(current / "Resources", candidate / "Resources", copy_function=shutil.copyfile)
        if (candidate / "unixnu.toml").read_bytes() != config.encode():
            raise ValueError("启动配置回读不一致")
        if paths == {"kernel.macho"}:
            for name in files:
                (candidate / "Payloads" / name).replace(candidate / name)
            (candidate / "Payloads").rmdir()
        destination = candidate if paths == {"kernel.macho"} else candidate / "Payloads"
        for name, source in files.items():
            dst_sha = file_sha256(destination / name)
            src_sha = file_sha256(source)
            if not source.stat().st_size or dst_sha != src_sha:
                raise ValueError(f"启动载荷回读不一致: {name}")
            expected_hashes[name] = src_sha

        # 固件的 PAD_DARWIN_PREV_KERNEL 固定指向 PREV/UniXNU/Payloads。
        # 仅旧版平铺且有完整旧内核时，额外准备该入口，保留所有原始路径。
        compat = Path(tmp) / "fallback"
        old_payloads = current / "Payloads"
        flat = (not old_payloads.exists() and (current / "kernel.macho").is_file())
        if flat:
            compat.mkdir()
            for name in files:
                shutil.copyfile(current / name, compat / name)
                if file_sha256(compat / name) != file_sha256(current / name):
                    raise ValueError(f"旧版回退载荷回读不一致: {name}")
        _check_cancel_point()
        if sys.platform == "darwin":
            os.sync()
        progress(96, "switch")
        _emit_detail(detail_cb, phase="switch", exact=96, msg="正在切换启动分区并保留旧版回退槽")

        def _do_verify() -> None:
            _emit_detail(detail_cb, phase="verify_commit", exact=98, msg="正在回读校验新系统载荷")
            _verify_committed_boot(
                esp,
                expected_hashes,
                config.encode(),
                expected_prev_hashes=expected_prev_hashes,
                require_prev_payloads=prev_had_payloads,
            )

        global _IN_COMMIT_CRITICAL
        _IN_COMMIT_CRITICAL = True
        try:
            if flat:
                compat.replace(old_payloads)
            try:
                _publish_boot(candidate, current, verify_fn=_do_verify)
            except BaseException:
                if flat and candidate.exists() and old_payloads.is_dir():
                    old_payloads.replace(compat)
                raise
        finally:
            _IN_COMMIT_CRITICAL = False


def perform_online_update(
    *,
    release_dir: Path | None = None,
    version: str | None = None,
    allow_prerelease: bool = False,
    release_base: str = prebuilt.DEFAULT_RELEASE_BASE,
    esp_dir: Path | None = None,
    kernelcache_path: Path | None = None,
    upstream_wifi_dir: Path | None = None,
    ipsw: str | None = None,
    proxy: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    dry_run: bool = False,
    progress_cb: Progress | None = None,
    detail_cb: DetailCallback | None = None,
    max_retries: int = 8,
    retry_base_delay: float = 1.0,
) -> dict:
    """执行免退回 Android 的 macOS 在线无损升级：备份 EFI/PREV 后原子替换 EFI/UniXNU 并回读校验。"""
    progress = progress_cb or (lambda percent, stage: None)
    progress(1, "release")
    auto_proxy_used = False
    effective_proxy = proxy
    if not effective_proxy and not dry_run:
        detected = _detect_macos_system_proxy()
        if detected:
            effective_proxy = detected
            auto_proxy_used = True
            _log(f"  -> 检测到系统代理，自动使用 {effective_proxy}")
            _emit_detail(detail_cb, phase="release", exact=2, msg="已继承系统代理配置")
    _emit_detail(detail_cb, phase="release", exact=2, msg="正在解析目标发布版本")
    cache_root = Path(cache_dir).resolve()
    cache_root.mkdir(parents=True, exist_ok=True)

    # 1. 获取并严格校验发布包（本地目录或在线 GitHub Release）
    if release_dir is not None:
        rel_path = Path(release_dir).resolve()
        manifest = prebuilt.verify_release_dir(rel_path, audit=False)
        target_version = manifest["version"]
        missing = {"boot", "kernel", "userland"} - set(manifest.get("archives", {}).keys())
        if missing:
            raise ValueError("发布包缺少必需归档: " + ", ".join(sorted(missing)))
        _emit_detail(detail_cb, phase="release", version=target_version, exact=34, msg="已校验本地更新包")
    else:
        if version:
            target_version = _release_version(version)
        else:
            try:
                target_version = resolve_latest_release_version(
                    proxy=effective_proxy,
                    allow_prerelease=allow_prerelease,
                    max_retries=min(4, max_retries),
                    retry_base_delay=retry_base_delay,
                )
            except Exception as exc:
                if auto_proxy_used and prebuilt._is_retryable_download_error(exc):
                    _log("  -> 系统代理连接失败，正在自动切换直连重试...")
                    _emit_detail(detail_cb, phase="release", retry=1, max_retry=max_retries, msg="代理连接失败，切换直连")
                    effective_proxy = "direct"
                    auto_proxy_used = False
                    target_version = resolve_latest_release_version(
                        proxy=effective_proxy,
                        allow_prerelease=allow_prerelease,
                        max_retries=min(4, max_retries),
                        retry_base_delay=retry_base_delay,
                    )
                else:
                    raise
        rel_path = cache_root / f"release-v{target_version}"
        manifest = None
        if not dry_run:
            _log(f"[1/5] 正在下载并校验 v{target_version} 发布包...")
            progress(4, "download")
            _emit_detail(detail_cb, phase="download", version=target_version, exact=4, retry=0, max_retry=max_retries, msg="正在连接 GitHub 下载更新包")
            names = [prebuilt.ARCHIVE_NAMES[k] for k in ("boot", "kernel", "userland")]
            reported = 4
            dl_start = time.monotonic()
            last_detail_at = [0.0]
            file_done_map: dict[str, int] = {}
            file_total_map: dict[str, int] = {}
            resumed_map: dict[str, int] = {}
            already_done_names: set[str] = set()
            for n in names:
                partial_file = rel_path / (n + ".partial")
                full_file = rel_path / n
                if full_file.is_file():
                    already_done_names.add(n)
                elif partial_file.is_file():
                    resumed_map[n] = partial_file.stat().st_size
            base_bytes = sum(resumed_map.values())

            def download_progress(name, done, size):
                nonlocal reported
                _check_cancel_point()
                if name in names and size:
                    file_done_map[name] = done
                    file_total_map[name] = size
                    percent = 4 + 10 * names.index(name) + min(10, 10 * done // size)
                    if percent > reported:
                        progress(percent, "download")
                        reported = percent
                    now = time.monotonic()
                    if done < size and now - last_detail_at[0] < 0.25:
                        return
                    last_detail_at[0] = now
                    net_done = sum(v for k, v in file_done_map.items() if k not in already_done_names)
                    elapsed = max(0.001, now - dl_start)
                    bps = int(max(0, net_done - base_bytes) / elapsed)
                    # 用真实文件已下载字节比例推进细节百分比（4..34），保持旧版 PROGRESS 单调点不变
                    frac = 0.0
                    for n in names:
                        fd = file_done_map.get(n, 0)
                        ft = file_total_map.get(n, 0)
                        if ft > 0:
                            frac += (fd / ft) / len(names)
                    exact = min(34, 4 + int(round(frac * 30.0)))
                    _emit_detail(
                        detail_cb,
                        phase="download",
                        version=target_version,
                        file=name,
                        done=done,
                        total=size,
                        resumed=resumed_map.get(name, 0),
                        bps=bps,
                        retry=0,
                        max_retry=max_retries,
                        exact=exact,
                        msg="正在下载并校验更新包",
                    )

            def download_retry(name, attempt, limit, delay, reason):
                _check_cancel_point()
                _log(f"  -> {name} 网络波动（{reason}），第 {attempt}/{limit} 次自动重连并续传...")
                _emit_detail(
                    detail_cb,
                    phase="download",
                    version=target_version,
                    file=name,
                    done=file_done_map.get(name, 0),
                    total=file_total_map.get(name, 0),
                    resumed=resumed_map.get(name, 0),
                    bps=0,
                    retry=attempt,
                    max_retry=limit,
                    msg=f"网络波动，第 {attempt}/{limit} 次自动重连",
                )

            try:
                manifest = prebuilt.download_release(
                    rel_path,
                    version=target_version,
                    release_base=release_base,
                    assets=["boot", "kernel", "userland"],
                    proxy=effective_proxy,
                    progress_cb=download_progress,
                    retry_cb=download_retry,
                    max_retries=max_retries,
                    retry_base_delay=retry_base_delay,
                )
            except Exception as exc:
                if auto_proxy_used and prebuilt._is_retryable_download_error(exc):
                    _log("  -> 经系统代理下载失败，正在自动切换直连续传...")
                    _emit_detail(detail_cb, phase="download", version=target_version, retry=1, max_retry=max_retries, msg="代理连接失败，切换直连续传")
                    effective_proxy = "direct"
                    auto_proxy_used = False
                    manifest = prebuilt.download_release(
                        rel_path,
                        version=target_version,
                        release_base=release_base,
                        assets=["boot", "kernel", "userland"],
                        proxy=effective_proxy,
                        progress_cb=download_progress,
                        retry_cb=download_retry,
                        max_retries=max_retries,
                        retry_base_delay=retry_base_delay,
                    )
                else:
                    raise
            missing = {"boot", "kernel", "userland"} - set(manifest.get("archives", {}).keys())
            if missing:
                raise ValueError("发布包缺少必需归档: " + ", ".join(sorted(missing)))

    # 2. 定位并挂载当前 macOS 正在使用的 unixnu-boot (ESP)
    progress(36, "esp")
    _emit_detail(detail_cb, phase="esp", version=target_version, exact=36, retry=0, msg="正在定位启动分区")
    mounted_dev: str | None = None
    mounted_by_us = False
    if esp_dir is not None:
        esp_root = Path(esp_dir).resolve()
    else:
        _log("[2/5] 正在定位当前 unixnu-boot 启动分区...")
        esp_root, mounted_dev, mounted_by_us = locate_macos_esp_mount()

    try:
        prev_payloads = _payload_dir(esp_root / "EFI/UniXNU")
        if prev_payloads is None:
            raise ValueError("当前启动分区缺少完整的 ADT、gpuaddon、trustcache 或 vroot 载荷")
        if dry_run:
            progress(100, "dry_run")
            _emit_detail(detail_cb, phase="complete", version=target_version, exact=100, msg="预检通过")
            return {
                "ok": True,
                "dry_run": True,
                "version": target_version,
                "esp_dir": str(esp_root),
                "release_dir": str(rel_path),
            }

        # 3. 准备明文 KernelCache 并在隔离临时目录解包新版本归档
        progress(40, "kernelcache")
        _emit_detail(detail_cb, phase="kernelcache", version=target_version, exact=40, msg="正在准备内核基础缓存")
        try:
            kc_file = ensure_decompressed_kernelcache(
                cache_root,
                explicit_path=kernelcache_path,
                ipsw=ipsw,
                proxy=effective_proxy,
                detail_cb=detail_cb,
            )
        except Exception as exc:
            if auto_proxy_used and prebuilt._is_retryable_download_error(exc):
                _log("  -> 经系统代理获取 KernelCache 失败，正在自动切换直连重试...")
                _emit_detail(detail_cb, phase="kernelcache", version=target_version, retry=1, max_retry=max_retries, msg="代理连接失败，切换直连")
                effective_proxy = "direct"
                auto_proxy_used = False
                kc_file = ensure_decompressed_kernelcache(
                    cache_root,
                    explicit_path=kernelcache_path,
                    ipsw=ipsw,
                    proxy=effective_proxy,
                    detail_cb=detail_cb,
                )
            else:
                raise

        with tempfile.TemporaryDirectory(prefix="opd2404-online-upd-", dir=cache_root) as tmp_str:
            stage = Path(tmp_str)
            _log("[3/5] 正在校验并解压新版引导、内核与用户态组件...")
            for idx, kind in enumerate(("boot", "kernel", "userland")):
                pct = 52 + 5 * idx
                progress(pct, "verify_" + kind)
                _emit_detail(detail_cb, phase="verify_" + kind, version=target_version, file=prebuilt.ARCHIVE_NAMES[kind], exact=pct, msg="正在校验并解压更新包")
                entry = manifest["archives"][kind]
                arc_file = rel_path / entry["filename"]
                if file_sha256(arc_file) != entry["sha256"]:
                    raise ValueError(f"{entry['filename']} SHA-256 校验失败")
                _extract_archive_compat(arc_file, stage / kind, kind=kind)

            # 校验用户态与内核完整性
            prebuilt.require_board_userland(stage / "userland")
            template_adt = (stage / "boot/kernel.macho.adt").read_bytes()
            offsets = json.loads((stage / "boot/identity-offsets.json").read_bytes())
            prebuilt.audit_adt_template(template_adt, offsets)
            unixnu_toml_text = prebuilt.audit_boot_config(
                (stage / "boot/unixnu.toml").read_text(encoding="utf-8")
            )

            # 4. 预链接新版内核 + 继承旧 ADT / 固件 / Apple 基础 TrustCache / vroot
            _log("[4/5] 正在本地预链接新版内核并组装本机驱动插件...")
            progress(68, "prelink")
            _emit_detail(detail_cb, phase="prelink", version=target_version, exact=68, msg="正在本地预链接新版内核")
            assemble._prelink(SimpleNamespace(inputs={"KernelCache": kc_file}), stage)

            # 合并旧版 ADT 中的本机唯一身份与硬件专有固件
            progress(78, "inherit")
            _emit_detail(detail_cb, phase="inherit", version=target_version, exact=78, msg="正在继承本机硬件身份与固件")
            merged_adt = inherit_adt_from_previous(
                template_adt,
                (prev_payloads / "kernel.macho.adt").read_bytes(),
            )
            (stage / "board.adt").write_bytes(merged_adt)

            # 校验保留的 vroot 策略与新预链接内核兼容
            prev_vroot = prev_payloads / "kernel.macho.vroot"
            _verify_root_policy(prev_vroot, stage / "kernel.macho")
            shutil.copyfile(prev_vroot, stage / "root.vroot")

            # 从旧 gpuaddon 提取本机 firmware/（按需融合新版上游 WCN7850 固件）
            _stage_vendor_firmware_from_previous(
                prev_payloads / "kernel.macho.gpuaddon",
                stage / "vendor/addon",
                upstream_wifi_dir=upstream_wifi_dir,
            )

            # 从旧 trustcache 提取 3 个 Apple 基础信任模块并与新用户态 cdhashes 合并
            base_mods = extract_base_trustcache_modules(prev_payloads / "kernel.macho.trustcache")
            tc_inputs = {}
            for idx, key in enumerate(assemble.TRUST):
                mod_file = stage / f"base-tc-{idx}.bin"
                mod_file.write_bytes(base_mods[idx])
                tc_inputs[key] = mod_file
            progress(84, "compose")
            _emit_detail(detail_cb, phase="compose", version=target_version, exact=84, msg="正在封装驱动与信任清单")
            assemble._compose_components(tc_inputs, stage, install_id="-")

            # 5. 原子备份当前 EFI/UniXNU 至 EFI/PREV/UniXNU，并原子提交新版 EFI/UniXNU
            _check_cancel_point()
            _log("[5/5] 正在备份旧版引导至 EFI/PREV 并原子写入新版本...")
            progress(90, "backup")
            _emit_detail(detail_cb, phase="backup", version=target_version, exact=90, msg="正在备份旧版引导并写入新版本")
            if os.environ.get("OPD2404_OTA_HANDSHAKE") == "1":
                # 与父进程 boot-switch 进行 1 字节同步握手，彻底消除取消请求与进入提交临界区的异步竞态。
                reply_ch = sys.stdin.read(1)
                if reply_ch != "G":
                    raise UpdateCancelledError("已取消更新，未修改启动分区")
            _stage_boot(esp_root, stage, unixnu_toml_text, progress, detail_cb=detail_cb, require_prev_payloads=True)

            if sys.platform == "darwin":
                with suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(["/bin/sync"], check=False)
                if mounted_dev and BOOT_SWITCH_BIN.is_file():
                    with suppress(OSError, subprocess.SubprocessError):
                        subprocess.run([str(BOOT_SWITCH_BIN), "clear-attempts"], check=False)

        progress(100, "complete")
        _emit_detail(detail_cb, phase="complete", version=target_version, exact=100, msg="新版本已写入并校验通过，重启后生效")
        _log(f"在线升级至 v{target_version} 已完成！旧版本已备份到 EFI/PREV，重启后即生效。")
        return {
            "ok": True,
            "dry_run": False,
            "version": target_version,
            "esp_dir": str(esp_root),
            "release_dir": str(rel_path),
        }
    finally:
        if mounted_by_us and mounted_dev:
            _unmount(mounted_dev)


def migrate_esp_identity_if_needed(
    *,
    esp_dir: Path | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> dict:
    """幂等原子迁移当前 ESP 内的旧格式 ADT 至 10 位序列号 / 17 位 MLB / 64 KiB V3 NVRAM。"""
    Path(cache_dir).resolve().mkdir(parents=True, exist_ok=True)
    mounted_dev: str | None = None
    mounted_by_us = False
    if esp_dir is not None:
        esp_root = Path(esp_dir).resolve()
    else:
        esp_root, mounted_dev, mounted_by_us = locate_macos_esp_mount()

    try:
        payloads = _payload_dir(esp_root / "EFI/UniXNU")
        if payloads is None:
            raise ValueError("当前启动分区缺少完整的 EFI/UniXNU 载荷目录")
        adt_path = payloads / "kernel.macho.adt"
        raw_adt = adt_path.read_bytes()
        prev_nodes: dict = {}
        if assemble._walk_adt(raw_adt, 0, (), prev_nodes)[0] != len(raw_adt) or ("chosen",) not in prev_nodes:
            raise ValueError("当前启动分区 kernel.macho.adt 结构无效")
        old_ecid = prev_nodes[("chosen",)][3].get("unique-chip-id")
        if not old_ecid or old_ecid[1] != 8 or not any(raw_adt[old_ecid[0]:old_ecid[0] + 8]):
            raise ValueError("当前启动分区 ADT 缺少有效的 unique-chip-id")
        expected_ecid = raw_adt[old_ecid[0]:old_ecid[0] + 8]

        candidate = bytearray(raw_adt)
        assemble.apply_board_identity(candidate)
        migrated_bytes = bytes(candidate)
        if migrated_bytes == raw_adt:
            return {"ok": True, "migrated": False, "esp_dir": str(esp_root)}

        final_nodes: dict = {}
        if assemble._walk_adt(migrated_bytes, 0, (), final_nodes)[0] != len(migrated_bytes):
            raise ValueError("迁移后的 kernel.macho.adt 结构校验失败")
        new_ecid = final_nodes.get(("chosen",), (0, 0, 0, {}))[3].get("unique-chip-id")
        if not new_ecid or new_ecid[1] != 8 or migrated_bytes[new_ecid[0]:new_ecid[0] + 8] != expected_ecid:
            raise ValueError("迁移后的 kernel.macho.adt 未保留本机 unique-chip-id")

        tmp_adt = payloads / ".kernel.macho.adt.migrating"
        try:
            with tmp_adt.open("wb") as out:
                out.write(migrated_bytes)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_adt, adt_path)
            if sys.platform == "darwin":
                with suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(["/bin/sync"], check=False)
        finally:
            with suppress(OSError):
                if tmp_adt.exists():
                    tmp_adt.unlink()
        return {"ok": True, "migrated": True, "esp_dir": str(esp_root)}
    finally:
        if mounted_by_us and mounted_dev:
            _unmount(mounted_dev)


def main(argv: list[str] | None = None, *, progress_cb: Progress | None = None,
         detail_cb: DetailCallback | None = None) -> int:
    ap = argparse.ArgumentParser(description="一加平板 Pro macOS 免退回 Android 在线无损升级工具")
    ap.add_argument("--version", help="目标版本号（省略则自动查询最新 GitHub Release）")
    ap.add_argument("--prerelease", "--beta", dest="prerelease", action="store_true",
                    help="允许检测并升级至 GitHub Pre-release（-beta.x）预览版")
    ap.add_argument("--release-dir", type=Path, help="使用已下载并校验的本地发布目录")
    ap.add_argument("--release-base", default=prebuilt.DEFAULT_RELEASE_BASE, help="自定义发布基址")
    ap.add_argument("--esp-dir", type=Path, help="显式指定已挂载的 unixnu-boot 目录（默认自动定位）")
    ap.add_argument("--kernelcache", type=Path, help="显式指定本地 KernelCache 文件")
    ap.add_argument("--upstream-wifi-dir", type=Path, help="可选：上游 WCN7850 固件目录（含 fw_amss/fw_m3/fw_b2）")
    ap.add_argument("--ipsw", help="自定义 Apple IPSW URL 或本地路径")
    ap.add_argument("--proxy", help="HTTP(S) 代理地址")
    ap.add_argument("--no-proxy", action="store_true", help="强制直连，不使用系统代理")
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="本地缓存目录")
    ap.add_argument("--dry-run", action="store_true", help="仅检查版本与启动分区，不写入")
    ap.add_argument("--migrate-esp-identity", action="store_true",
                    help="幂等检查并将旧格式 ESP ADT 原地原子迁移为新版身份与 64 KiB V3 NVRAM")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认直接执行")
    ap.add_argument("--reboot", action="store_true", help="升级完成后自动重启进入新版本")
    args = ap.parse_args(argv)

    if args.migrate_esp_identity:
        try:
            with work_lock(args.cache_dir):
                migrate_esp_identity_if_needed(esp_dir=args.esp_dir, cache_dir=args.cache_dir)
        except Exception as exc:
            print(f"ESP 身份迁移失败: {exc}", file=sys.stderr)
            return 1
        return 0

    if not args.dry_run and not args.yes:
        ans = input("即将在线无损升级当前 macOS 驱动与内核（保留所有数据并备份旧版到 EFI/PREV），继续？[y/N]: ")
        if ans.strip().lower() not in ("y", "yes"):
            print("已取消。")
            return 0

    global _CANCEL_REQUESTED
    _CANCEL_REQUESTED = False
    prev_term = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(_signum, _frame):
        global _CANCEL_REQUESTED
        _CANCEL_REQUESTED = True
        # 提交临界区内绝不抛出异常打断目录切换与回读校验。

    signal.signal(signal.SIGTERM, _handle_sigterm)
    effective_proxy = "direct" if args.no_proxy else args.proxy
    try:
        with work_lock(args.cache_dir):
            perform_online_update(
                release_dir=args.release_dir,
                version=args.version,
                allow_prerelease=args.prerelease,
                release_base=args.release_base,
                esp_dir=args.esp_dir,
                kernelcache_path=args.kernelcache,
                upstream_wifi_dir=args.upstream_wifi_dir,
                ipsw=args.ipsw,
                proxy=effective_proxy,
                cache_dir=args.cache_dir,
                dry_run=args.dry_run,
                progress_cb=progress_cb,
                detail_cb=detail_cb,
            )
    except UpdateCancelledError as exc:
        _emit_detail(detail_cb, phase="cancelled", msg=str(exc))
        print(str(exc), file=sys.stderr)
        return 130
    except Exception as exc:
        reason = str(exc).replace("\r", " ").replace("\n", " ").strip()[:160]
        _emit_detail(detail_cb, phase="failed", msg=reason or exc.__class__.__name__)
        print(f"在线升级失败: {exc}", file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGTERM, prev_term)

    if args.reboot and not args.dry_run and sys.platform == "darwin":
        subprocess.run(["/sbin/shutdown", "-r", "now"], check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
