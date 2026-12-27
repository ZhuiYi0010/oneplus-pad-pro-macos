# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在运行中的 macOS 内无损在线升级（免退回 Android，保留数据并备份 EFI/PREV）。"""

from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zlib

from . import apple_inputs, assemble, device_firmware, prebuilt, root_policy
from .layout import BOARD, CFG
from .state import file_sha256

DEFAULT_CACHE_DIR = Path("/private/var/db/opd2404-update")
DEFAULT_GITHUB_REPO = "xin1104/oneplus-pad-pro-macos"
BOOT_SWITCH_BIN = Path("/private/var/ngpu/bin/boot-switch")

# 从旧版已安装 ADT 无损继承的本机设备树属性（身份、内存布局与本机专有固件）
_INHERITED_ROOT_PROPS = ("serial-number",)
_INHERITED_CHOSEN_EXACT = (
    "unique-chip-id",
    "mlb-serial-number",
    "mlb",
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
        name = raw_line.strip().lstrip("./")
        if not name or name.endswith("/"):
            continue
        prebuilt.audit_member_name(name)
    dest_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["/usr/bin/tar", "-xf", str(archive_path), "-C", str(dest_root), "--no-same-owner"],
        check=True,
    )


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

    # 1. 复制根与蓝牙 MAC 等身份属性
    for prop in _INHERITED_ROOT_PROPS:
        _copy_prop((), prop)
    for prop in _INHERITED_BT_PROPS:
        _copy_prop(("arm-io", "bluetooth"), prop)

    # 2. 复制 /chosen 下身份、物理内存布局以及全部 opd2404-* 本机固件与校准属性
    prev_chosen = prev_nodes[("chosen",)][3]
    for prop in _INHERITED_CHOSEN_EXACT:
        _copy_prop(("chosen",), prop)
    for prop in sorted(prev_chosen.keys()):
        if prop.startswith("opd2404-") and prop != "opd2404-project-version":
            _copy_prop(("chosen",), prop)

    # 3. 核验核心本机身份与必需硬件固件均已完整继承
    final_nodes: dict = {}
    if assemble._walk_adt(adt, 0, (), final_nodes)[0] != len(adt):
        raise ValueError("合并后的 kernel.macho.adt 结构校验失败")
    final_chosen = final_nodes[("chosen",)][3]
    ecid_meta = final_chosen.get("unique-chip-id")
    if not ecid_meta or ecid_meta[1] != 8 or not any(adt[ecid_meta[0]:ecid_meta[0] + 8]):
        raise ValueError("旧版 ADT 缺少有效的 unique-chip-id，已中止在线升级")
    if "random-seed" in final_chosen and final_chosen["random-seed"][1] == 256:
        seed_off = final_chosen["random-seed"][0]
        adt[seed_off:seed_off + 256] = secrets.token_bytes(256)
    return bytes(adt)


def resolve_latest_release_version(
    *,
    repo: str = DEFAULT_GITHUB_REPO,
    proxy: str | None = None,
    timeout: int = 15,
) -> str:
    """查询 GitHub Releases 最新可用版本号（正式版优先，无正式版时回退最新非草稿预览版）。"""
    opener = apple_inputs.build_url_opener(proxy)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "oneplus-pad-pro-macos",
    }
    latest_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        req = urllib.request.Request(latest_url, headers=headers)
        with opener.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read(1 << 20))
                tag = data.get("tag_name") if isinstance(data, dict) else None
                if isinstance(tag, str) and tag.strip():
                    return prebuilt._version(tag.strip())
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
    list_url = f"https://api.github.com/repos/{repo}/releases?per_page=10"
    req = urllib.request.Request(list_url, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise ValueError(f"查询远端发布列表失败: HTTP {resp.status}")
        items = json.loads(resp.read(1 << 20))
    if not isinstance(items, list):
        raise ValueError("远端发布列表格式无效")
    for item in items:
        if not isinstance(item, dict) or item.get("draft"):
            continue
        tag = item.get("tag_name")
        if isinstance(tag, str) and tag.strip():
            return prebuilt._version(tag.strip())
    raise ValueError("未找到可用的远端发布版本")


def locate_macos_esp_mount() -> tuple[Path, str | None, bool]:
    """在运行中的 macOS 中查找并按需挂载 unixnu-boot 分区，返回 (mount_path, device_id, mounted_by_us)。"""
    if sys.platform != "darwin":
        raise RuntimeError("自动定位 unixnu-boot 分区仅支持在 macOS 内运行，请使用 --esp-dir 指定目录")
    out = subprocess.run(["/usr/sbin/diskutil", "list", "-plist"], capture_output=True, check=True).stdout
    listing = plistlib.loads(out)
    candidates: list[str] = []
    for disk in listing.get("AllDisksAndPartitions", []):
        for part in disk.get("Partitions", []):
            dev = part.get("DeviceIdentifier")
            vol = str(part.get("VolumeName") or "")
            content = str(part.get("Content") or "")
            if not dev:
                continue
            if vol.casefold() in ("unixnu-boot", "unixnu_boot", "unixnupad", "efi") or "DOS_FAT_32" in content or "EFI" in content:
                candidates.append(dev)
    for dev in candidates:
        info_raw = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", dev], capture_output=True, check=False).stdout
        if not info_raw:
            continue
        info = plistlib.loads(info_raw)
        mnt = info.get("MountPoint") or ""
        mounted_by_us = False
        if not mnt:
            res = subprocess.run(["/usr/sbin/diskutil", "mount", dev], capture_output=True, check=False)
            if res.returncode != 0:
                continue
            mounted_by_us = True
            info_raw2 = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", dev], capture_output=True, check=False).stdout
            if not info_raw2:
                continue
            mnt = plistlib.loads(info_raw2).get("MountPoint") or ""
        if not mnt:
            continue
        mnt_path = Path(mnt)
        if (mnt_path / "EFI/UniXNU/Payloads/kernel.macho.adt").is_file():
            return mnt_path, dev, mounted_by_us
        if mounted_by_us:
            subprocess.run(["/usr/sbin/diskutil", "unmount", dev], capture_output=True, check=False)
    raise RuntimeError("未找到包含 EFI/UniXNU/Payloads/kernel.macho.adt 的 unixnu-boot 启动分区")


def ensure_decompressed_kernelcache(
    cache_dir: Path,
    *,
    explicit_path: Path | None = None,
    ipsw: str | None = None,
    proxy: str | None = None,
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
        return cached_dec

    ipsw_source = ipsw or BOARD["ipsw"]["url"]
    _log("  -> 正在按需提取 Apple KernelCache（仅下载单个内核缓存成员，不下载整包 IPSW）...")
    fetcher = apple_inputs.IpswFetcher(ipsw_source, cache_dir=cache_dir, proxy=proxy)
    raw_kc = fetcher.extract_member("KernelCache")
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


def perform_online_update(
    *,
    release_dir: Path | None = None,
    version: str | None = None,
    release_base: str = prebuilt.DEFAULT_RELEASE_BASE,
    esp_dir: Path | None = None,
    kernelcache_path: Path | None = None,
    upstream_wifi_dir: Path | None = None,
    ipsw: str | None = None,
    proxy: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    dry_run: bool = False,
) -> dict:
    """执行免退回 Android 的 macOS 在线无损升级：备份 EFI/PREV 后原子替换 EFI/UniXNU。"""
    cache_root = Path(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)

    # 1. 获取并严格校验发布包（本地目录或在线 GitHub Release）
    if release_dir is not None:
        rel_path = Path(release_dir).resolve()
        manifest = prebuilt.verify_release_dir(rel_path, audit=False)
        target_version = manifest["version"]
        missing = {"boot", "kernel", "userland"} - set(manifest.get("archives", {}).keys())
        if missing:
            raise ValueError("发布包缺少必需归档: " + ", ".join(sorted(missing)))
    else:
        target_version = prebuilt._version(version) if version else resolve_latest_release_version(proxy=proxy)
        rel_path = cache_root / f"release-v{target_version}"
        manifest = None
        if not dry_run:
            _log(f"[1/5] 正在下载并校验 v{target_version} 发布包...")
            manifest = prebuilt.download_release(
                rel_path,
                version=target_version,
                release_base=release_base,
                assets=["boot", "kernel", "userland"],
                proxy=proxy,
            )
            missing = {"boot", "kernel", "userland"} - set(manifest.get("archives", {}).keys())
            if missing:
                raise ValueError("发布包缺少必需归档: " + ", ".join(sorted(missing)))

    # 2. 定位并挂载当前 macOS 正在使用的 unixnu-boot (ESP)
    mounted_dev: str | None = None
    mounted_by_us = False
    if esp_dir is not None:
        esp_root = Path(esp_dir).resolve()
    else:
        _log("[2/5] 正在定位当前 unixnu-boot 启动分区...")
        esp_root, mounted_dev, mounted_by_us = locate_macos_esp_mount()

    prev_unixnu = esp_root / "EFI/UniXNU"
    prev_payloads = prev_unixnu / "Payloads"
    for req in ("kernel.macho.adt", "kernel.macho.gpuaddon", "kernel.macho.trustcache", "kernel.macho.vroot"):
        if not (prev_payloads / req).is_file():
            raise ValueError(f"当前启动分区缺少 {req}，无法安全执行在线升级")

    try:
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "version": target_version,
                "esp_dir": str(esp_root),
                "release_dir": str(rel_path),
            }

        # 3. 准备明文 KernelCache 并在隔离临时目录解包新版本归档
        kc_file = ensure_decompressed_kernelcache(
            cache_root,
            explicit_path=kernelcache_path,
            ipsw=ipsw,
            proxy=proxy,
        )

        with tempfile.TemporaryDirectory(prefix="opd2404-online-upd-", dir=cache_root) as tmp_str:
            stage = Path(tmp_str)
            _log("[3/5] 正在校验并解压新版引导、内核与用户态组件...")
            for kind in ("boot", "kernel", "userland"):
                entry = manifest["archives"][kind]
                arc_file = rel_path / entry["filename"]
                if file_sha256(arc_file) != entry["sha256"]:
                    raise ValueError(f"{entry['filename']} SHA-256 校验失败")
                _extract_archive_compat(arc_file, stage / kind, kind=kind)

            # 校验用户态与内核完整性
            prebuilt.require_board_userland(stage / "userland")
            unixnu_toml_text = prebuilt.audit_boot_config(
                (stage / "boot/unixnu.toml").read_text(encoding="utf-8")
            )

            # 4. 预链接新版内核 + 继承旧 ADT / 固件 / Apple 基础 TrustCache / vroot
            _log("[4/5] 正在本地预链接新版内核并组装本机驱动插件...")
            kit, roots, native = assemble.validate_prelink_inputs(stage)
            spec = BOARD["kernel"]["prelink"]
            tree = stage / "prelink"
            script_path = tree / spec["tool"]
            script_path.parent.mkdir(parents=True)
            shutil.copyfile(apple_inputs.ROOT / spec["tool"], script_path)
            shutil.copytree(kit, tree / "kits/XnuPrelink")
            record = tree / "build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/osfmk/DEVELOPMENT/startup.o.json"
            record.parent.mkdir(parents=True)
            shutil.copyfile(stage / "kernel/startup.o.json", record)
            cmd = [
                sys.executable,
                str(script_path),
                "--kernel", str(native),
                "--prelinked", str(kc_file),
                "--slide=0",
                "--page-size", str(BOARD["arch"]["page_size"]),
                "--early-security-init", spec["early_security_init"],
            ]
            for root_name in roots:
                cmd.extend(["--root", root_name])
            subprocess.run([*cmd, "--output", str(stage / "kernel.macho")], check=True, cwd=tree)
            if not (stage / "kernel.macho").is_file():
                raise ValueError("内核预链接未产出 kernel.macho")

            # 合并旧版 ADT 中的本机唯一身份与硬件专有固件
            merged_adt = inherit_adt_from_previous(
                (stage / "boot/kernel.macho.adt").read_bytes(),
                (prev_payloads / "kernel.macho.adt").read_bytes(),
            )
            (stage / "board.adt").write_bytes(merged_adt)

            # 校验保留的 vroot 策略与新预链接内核兼容
            prev_vroot = prev_payloads / "kernel.macho.vroot"
            root_policy.load(prev_vroot, check_tables=False, kernel=stage / "kernel.macho")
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
            assemble._compose_components(tc_inputs, stage, install_id="-")

            # 5. 原子备份当前 EFI/UniXNU 至 EFI/PREV/UniXNU，并原子提交新版 EFI/UniXNU
            _log("[5/5] 正在备份旧版引导至 EFI/PREV 并原子写入新版本...")
            assemble.build_boot_fat_tree(
                esp_root,
                kernel_path=stage / "kernel.macho",
                adt_path=stage / "board.adt",
                addon_path=stage / "addon.bin",
                trustcache_path=stage / "trustcache",
                vroot_path=stage / "root.vroot",
                unixnu_toml_text=unixnu_toml_text,
                previous_efi_dir=prev_unixnu,
            )

            if sys.platform == "darwin":
                with suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(["/bin/sync"], check=False)
                if BOOT_SWITCH_BIN.is_file():
                    with suppress(OSError, subprocess.SubprocessError):
                        subprocess.run([str(BOOT_SWITCH_BIN), "clear-attempts"], check=False)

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
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["/usr/sbin/diskutil", "unmount", mounted_dev], capture_output=True, check=False)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="一加平板 Pro macOS 免退回 Android 在线无损升级工具")
    ap.add_argument("--version", help="目标版本号（省略则自动查询最新 GitHub Release）")
    ap.add_argument("--release-dir", type=Path, help="使用已下载并校验的本地发布目录")
    ap.add_argument("--release-base", default=prebuilt.DEFAULT_RELEASE_BASE, help="自定义发布基址")
    ap.add_argument("--esp-dir", type=Path, help="显式指定已挂载的 unixnu-boot 目录（默认自动定位）")
    ap.add_argument("--kernelcache", type=Path, help="显式指定本地 KernelCache 文件")
    ap.add_argument("--upstream-wifi-dir", type=Path, help="可选：上游 WCN7850 固件目录（含 fw_amss/fw_m3/fw_b2）")
    ap.add_argument("--ipsw", help="自定义 Apple IPSW URL 或本地路径")
    ap.add_argument("--proxy", help="HTTP(S) 代理地址")
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="本地缓存目录")
    ap.add_argument("--dry-run", action="store_true", help="仅检查版本与启动分区，不写入")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认直接执行")
    ap.add_argument("--reboot", action="store_true", help="升级完成后自动重启进入新版本")
    args = ap.parse_args(argv)

    if not args.dry_run and not args.yes:
        ans = input("即将在线无损升级当前 macOS 驱动与内核（保留所有数据并备份旧版到 EFI/PREV），继续？[y/N]: ")
        if ans.strip().lower() not in ("y", "yes"):
            print("已取消。")
            return 0

    try:
        perform_online_update(
            release_dir=args.release_dir,
            version=args.version,
            release_base=args.release_base,
            esp_dir=args.esp_dir,
            kernelcache_path=args.kernelcache,
            upstream_wifi_dir=args.upstream_wifi_dir,
            ipsw=args.ipsw,
            proxy=args.proxy,
            cache_dir=args.cache_dir,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"在线升级失败: {exc}", file=sys.stderr)
        return 1

    if args.reboot and not args.dry_run and sys.platform == "darwin":
        subprocess.run(["/sbin/shutdown", "-r", "now"], check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
