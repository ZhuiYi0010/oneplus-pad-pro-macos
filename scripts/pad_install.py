# SPDX-License-Identifier: BSD-2-Clause-Patent
"""平板安装、检查与恢复。"""

import argparse
from contextlib import ExitStack, suppress
import getpass
import hashlib
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import urllib.request
from uuid import uuid4
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from installer import baseline, device_firmware, executor, f2fs_shrink, host, layout, macos_seed, prebuilt, tablet_setup, usb_transport
from installer.state import file_sha256
from scripts import pad_device_identity
from tools.build_installer_img import clone_with_extra_cmdline, extract_ramdisk_file, inspect_installer_img

# 主线 Linux 7.4 ath12k 所需公开上游 linux-firmware WCN7850 固件（仅在用户本机临时注入内存启动镜像）。
UPSTREAM_WCN7850_BASE = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/ath12k/WCN7850/hw2.0/"
UPSTREAM_WCN7850_FILES = (
    ("amss.bin", "fw_amss", "43aadfd3df887f27de74020273aee484bac6a31dd53068f91baf2a9b094d6a68"),
    ("m3.bin", "fw_m3", "0e72f44df7defc269fe92dcea25d4d409046c04b77d41c510c52879b3dfc1055"),
    ("board-2.bin", "fw_b2", "1480382c72a15c07bfd49881e50260150418f40459955662921e42198ec0d3ee"),
)


def _fetch_upstream_wcn7850(cache_dir: Path, proxy: str | None = None) -> dict[str, tuple[int, bytes]]:
    """按精确 SHA-256 缓存公开上游 WCN7850 无线固件，离线时优雅降级返回空字典。"""
    folder = Path(cache_dir) / "linux-firmware-wcn7850"
    handlers = [urllib.request.ProxyHandler({"https": proxy, "http": proxy})] if proxy else []
    opener = urllib.request.build_opener(*handlers)
    staged = {}
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for remote_name, staged_name, expected_sha in UPSTREAM_WCN7850_FILES:
            local = folder / staged_name
            if not (local.is_file() and file_sha256(local) == expected_sha):
                with tempfile.TemporaryDirectory(dir=folder) as tmp:
                    part = Path(tmp) / staged_name
                    req = urllib.request.Request(
                        UPSTREAM_WCN7850_BASE + remote_name,
                        headers={"User-Agent": "curl/8.5.0"},
                    )
                    with opener.open(req, timeout=60) as resp, part.open("wb") as out:
                        shutil.copyfileobj(resp, out)
                    if file_sha256(part) != expected_sha:
                        raise ValueError(f"{remote_name} SHA-256 校验失败")
                    part.replace(local)
            staged["opt/caihong/upstream-ath12k/" + staged_name] = (0o644, local.read_bytes())
    except (OSError, ValueError) as exc:
        print(f"提示：未能缓存上游 WCN7850 无线固件（{exc}），将回退使用平板原厂固件", file=sys.stderr)
        return {}
    return staged


def _bootstrap_options(sub):
    sub.add_argument("--action", choices=tablet_setup.ACTIONS, default="install")
    sub.add_argument("--mode", choices=("host-usb", "tablet-wifi", "tablet-wizard"), default="host-usb")
    sub.add_argument("--proxy", help="电脑下载代理")
    sub.add_argument("--release-base", default=prebuilt.DEFAULT_RELEASE_BASE)
    sub.add_argument("--version", default=(ROOT / "VERSION").read_text().strip())
    sub.add_argument("--cache-dir", type=Path, default=Path(".cache/pad-installer"))
    sub.add_argument("--ipsw", default=layout.BOARD["ipsw"]["url"])
    sub.add_argument("--installer-img", type=Path, help="本地安装镜像")
    sub.add_argument("--transport", choices=("auto", "serial", "adb"), default="auto")
    sub.add_argument("--port", help="安装器串口")
    sub.add_argument("--wifi-ssid")
    sub.add_argument("--wifi-psk")
    sub.add_argument("--wifi-security", choices=("open", "wpa2-psk", "wpa3-sae"),
                     help="预置给新 macOS 系统的 Wi-Fi 安全类型（默认按密码自动识别）")
    sub.add_argument("--account-user", default=macos_seed.DEFAULT_USER)
    sub.add_argument("--account-password", default=macos_seed.DEFAULT_PASSWORD)
    sub.add_argument("--no-auto-login", action="store_true")
    sub.add_argument("--tablet-proxy", help="平板可访问的下载代理")
    capacity = sub.add_mutually_exclusive_group()
    capacity.add_argument("--data-gib", type=int, help="macOS 数据分区容量")
    capacity.add_argument("--android-gib", type=int, help="Android 用户数据分区容量")
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument("--keep-android-data", action="store_true", help="保留 Android 数据（安装默认）")
    mode.add_argument("--erase-userdata", action="store_true", help="清空 Android 数据")
    sub.add_argument("--dry-run", action="store_true", help="只读预览")
    sub.add_argument("--yes", action="store_true", help="预览后直接执行")


def _tool(name, runner, serial, *args, timeout=15, check=True):
    result = runner([name, "-s", serial, *map(str, args)], capture_output=True,
                    text=True, timeout=timeout, check=check, errors="replace")
    if name == "adb":
        return result.stdout.strip()
    return "\n".join(s for s in (result.stdout, result.stderr) if s).strip()


def _fastboot_info(serial, runner, model=None):
    def variable(name):
        text = _tool("fastboot", runner, serial, "getvar", name)
        value = re.search(rf"(?m)\b{re.escape(name)}:\s*(\S+)", text)
        return value[1] if value else ""

    ram_raw = ""
    with suppress(Exception):
        ram_raw = variable("ram-size")
    ram_gib = host.parse_fastboot_ram_gib(ram_raw)
    return dict(serial=serial, mode="fastboot", model=model or variable("product"),
                current_slot=variable("current-slot").lstrip("_").lower(),
                unlocked=variable("unlocked").lower() in ("yes", "true", "1"),
                ram_gib=ram_gib,
                battery_percent=None, charging=False)


def _check_device(info, *, action=None):
    if info["model"] not in ("OPD2404", "OPD2403"):
        raise ValueError("仅支持 OPD2404 和 OPD2403")
    if info.get("mode") in ("device", "recovery") and info.get("ram_gib") is None:
        raise ValueError("无法读取平板运行内存容量，已中止操作以保护数据")
    if info.get("ram_gib") is not None and info["ram_gib"] < layout.CFG["min_ram_gib"]:
        raise ValueError(f"运行内存不足，至少需要 {layout.CFG['min_ram_gib']} GiB")
    if info.get("current_slot") not in baseline.VALID_SLOTS:
        raise ValueError("未识别到有效的活动槽位（需要 A 槽或 B 槽）")
    # The tablet rechecks the disk layout, backup and OTA state before unlocking.
    reason = info.get("ota_unknown_reason")
    defer = (reason == "root_unavailable" or (action == "restore" and reason == "metadata_blank"))
    if info.get("ota_snapshot_unknown") and not defer:
        raise ValueError(baseline.OTA_UNKNOWN_MESSAGE)
    if info.get("ota_snapshot_pending"):
        raise ValueError("检测到未合并完成的系统 OTA 动态分区快照，请先正常开机进入 Android 桌面等待合并完成")
    if not info["unlocked"]:
        raise ValueError("请先解锁引导加载程序")
    level = info.get("battery_percent")
    minimum = 15 if info.get("charging") else 30
    if info.get("mode") in ("device", "recovery") and level is None:
        raise ValueError("无法读取平板当前电量，已中止操作以保护数据")
    if level is not None and not minimum <= level <= 100:
        raise ValueError(f"电量过低，请充电至 {minimum}% 以上")
    return info


def preflight_bootstrap(args, *, adb=subprocess.run, fastboot=subprocess.run):
    serial = pad_device_identity.resolve_serial(explicit=args.serial, autodetect=False)
    if not serial:
        found = set()
        for tool, runner in (("adb", adb), ("fastboot", fastboot)):
            try:
                result = runner([tool, "devices"], capture_output=True, text=True, check=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                continue
            for line in result.stdout.splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[1] in ("device", "recovery", "fastboot") and ":" not in fields[0]:
                    found.add(fields[0])
        if len(found) != 1:
            raise ValueError("请连接一台平板或用 --serial 指定设备")
        serial = pad_device_identity.resolve_serial(explicit=found.pop(), autodetect=False)

    def query(*command):
        return _tool("adb", adb, serial, *command)

    try:
        mode = query("get-state")
    except (OSError, subprocess.SubprocessError):
        return _check_device(_fastboot_info(serial, fastboot))
    if mode not in ("device", "recovery"):
        raise ValueError("请允许 USB 调试或进入引导加载程序")
    props = dict(re.findall(r"(?m)^\[([^]]+)\]: \[([^\r\n]*)\]", query("shell", "getprop")))
    locked = props.get("ro.boot.flash.locked")
    unlocked = locked == "0" if locked else props.get("ro.boot.vbmeta.device_state") == "unlocked"
    try:
        battery = query("shell", "dumpsys", "battery")
    except subprocess.SubprocessError:
        battery = ""
    level = re.search(r"\blevel:\s*(\d+)", battery)
    charging = bool(re.search(r"\bstatus:\s*(?:2|5)\b", battery))
    percent = int(level[1]) if level else None
    if percent is None:
        try:
            raw = query("shell", "cat", "/sys/class/power_supply/battery/capacity")
            percent = int(raw) if raw.isdecimal() else None
            charging = query("shell", "cat", "/sys/class/power_supply/battery/status") in ("Charging", "Full")
        except subprocess.SubprocessError:
            pass

    def shell(command):
        return query("shell", command)

    nominal_ram = host._integer(props.get("ro.boot.ram_size", ""))
    ram_gib = nominal_ram if nominal_ram in (8, 12, 16, 24) else None
    if ram_gib is None:
        with suppress(OSError, ValueError, subprocess.SubprocessError, TypeError):
            mem_match = re.search(r"MemTotal:\s+(\d+)", shell("cat /proc/meminfo"))
            if mem_match:
                mem_kb = int(mem_match[1])
                if mem_kb > 0:
                    ram_bytes = mem_kb << 10
                    ram_gib = next((n for n in (8, 12, 16, 24) if n * layout.GIB >= ram_bytes > (n - 2) * layout.GIB),
                                   ram_bytes / layout.GIB)
    slot_suffix = props.get("ro.boot.slot_suffix", "").strip().lower().removeprefix("_")
    slot_plain = props.get("ro.boot.slot", "").strip().lower().removeprefix("_")
    current_slot = "" if (slot_suffix and slot_plain and slot_suffix != slot_plain) else (slot_suffix or slot_plain)
    ota_pending, ota_unknown, ota_reason = host.inspect_android_ota_detailed(
        props, shell, host.detect_android_su(shell))
    project_raw = props.get("ro.boot.prjname") or props.get("ro.separate.soft") or ""
    return _check_device(dict(serial=serial, mode=mode, unlocked=unlocked,
                              ram_gib=ram_gib,
                              ota_snapshot_pending=ota_pending,
                              ota_snapshot_unknown=ota_unknown, ota_unknown_reason=ota_reason,
                              project_id=project_raw,
                              project_explicit=bool(project_raw.strip()),
                              model=props.get("ro.product.model") or props.get("ro.product.vendor.model"),
                              current_slot=current_slot,
                              battery_percent=percent, charging=charging), action=args.action)


def plan_bootstrap(args, info):
    _check_device(info, action=args.action)
    wizard = args.mode == "tablet-wizard"
    if args.action not in tablet_setup.ACTIONS:
        raise ValueError("未知操作")
    if args.action == "install" and not wizard:
        seed_check = dict(
            user=args.account_user,
            password=args.account_password,
            auto_login=not args.no_auto_login,
        )
        if args.wifi_ssid:
            seed_check.update(
                wifi_ssid=args.wifi_ssid,
                wifi_psk=args.wifi_psk or "",
                wifi_security=getattr(args, "wifi_security", None) or "",
            )
        macos_seed.normalize_settings(seed_check)
    if args.action == "restore" and args.keep_android_data:
        raise ValueError("恢复原厂布局需要清空数据")
    if args.action == "upgrade" and args.erase_userdata:
        raise ValueError("升级不允许清空 Android 数据")
    erase = args.action == "restore" or args.erase_userdata
    if args.android_gib is not None and (args.action != "install" or
                                         args.android_gib < layout.CFG["min_android_gib"]):
        raise ValueError("首次安装的 Android 数据分区至少需要 24 GiB")
    if args.data_gib is not None and (args.action != "install" or args.data_gib < layout.CFG["min_data_gib"]):
        raise ValueError("首次安装的 Data 分区至少需要 32 GiB")
    wifi = args.mode == "tablet-wifi" and args.action != "restore"
    for url in (args.proxy, args.tablet_proxy, args.release_base):
        if url and (urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname):
            raise ValueError("请使用 HTTP 或 HTTPS 地址")
    if not wizard and args.action != "restore" and not args.ipsw.startswith(("https://", "http://")):
        if wifi:
            raise ValueError("平板下载需要可访问的 IPSW 网址")
        if not Path(args.ipsw).expanduser().is_file():
            raise ValueError("找不到本地 IPSW 文件")
    version = prebuilt._version(args.version)
    cache = args.cache_dir / ("v" + version)
    release = cache / "release"
    image = args.installer_img or release / prebuilt.INSTALLER_NAME
    if args.installer_img:
        inspect_installer_img(image)
    steps = ["校验本地安装镜像" if args.installer_img else "下载或校验缓存中的安装镜像"]
    plan = dict(info=info, cache=cache, release=release, image=image, version=version, wifi=wifi,
                steps=steps, keep_android_data=not erase, erase_userdata=erase,
                android_gib=args.android_gib, data_gib=args.data_gib)
    if not wizard and not wifi and args.action != "restore":
        steps.append("在电脑缓存并校验发布包和所需的 IPSW 组件")
    if info["mode"] == "device" and args.action == "install" and not erase:
        steps.append("检测 Android 硬件元数据加密，按需在当前系统执行内核在线无损预缩容")
    if info["mode"] != "fastboot":
        steps.append("重启到引导加载程序，复查解锁状态和活动槽位")
    if wizard:
        steps.append("通过 fastboot 临时启动平板触控安装向导，在平板屏幕上完成容量分配、网络配置与确认")
        return plan
    steps.extend(["通过 fastboot 临时启动安装镜像", "连接平板安装器并核对序列号"])
    if wifi:
        steps.append("交接 Wi-Fi 配置，平板独立执行后续步骤")
    steps.append("检查电量、磁盘和分区表，核对原厂备份")
    if args.action == "install" and not erase:
        steps.append("核实 Android 数据卷、剩余空间和加密卷预缩容凭证")
    if args.action == "restore":
        steps.append("恢复原厂引导和分区表，清空 Android 与 macOS 数据")
    else:
        steps.append("平板下载并校验发布包" if wifi else "通过 USB 传输并校验发布包")
        if args.action == "install":
            if erase:
                steps.append("清空 Android 数据，使用 unixnu-data 暂存安装文件")
            else:
                steps.append("保留 Android 数据，复核预缩容结果或离线缩小 F2FS 后使用 unixnu-data 暂存安装文件")
            steps.append("平板下载并校验根镜像" if wifi else "通过 USB 分块写入并校验根镜像")
            steps.append("组装根镜像和 Data 卷，提交分区表及双系统引导")
        else:
            steps.append("保留上一版 EFI，更新引导并保留数据卷")
    steps.append("校验写入结果并锁定磁盘")
    return plan


def _cache_inputs(args, plan):
    release = plan["release"]
    cache_release = args.mode == "host-usb" and args.action != "restore"
    uploads = []
    if cache_release or not args.installer_img:
        manifest = prebuilt.download_release(
            release, version=plan["version"], release_base=args.release_base,
            assets=None if cache_release else [prebuilt.INSTALLER_NAME], proxy=args.proxy)
        if (args.action != "restore"
                and isinstance(manifest, dict) and isinstance(manifest.get("archives"), dict)
                and not {"boot", "kernel", "userland"} <= manifest["archives"].keys()):
            raise ValueError("发布包缺少启动、内核或用户组件")
        if cache_release:
            prebuilt.verify_release_dir(release, audit=True)
            names = [prebuilt.SUMS_NAME, prebuilt.MANIFEST_NAME]
            names += [item["filename"] for item in manifest["archives"].values()]
            if "installer" in manifest:
                names.append(prebuilt.INSTALLER_NAME)
            uploads.extend((release / name, "release/" + name) for name in names)
    image = plan["image"]
    inspect_installer_img(image)
    embedded = extract_ramdisk_file(image, "opt/caihong/VERSION").decode("ascii").strip()
    if embedded != plan["version"]:
        raise ValueError(f"安装镜像内置版本 {embedded!r} 与所选版本 {plan['version']!r} 不一致")
    digest = file_sha256(image)
    if args.installer_img:
        sidecar = image.with_name(image.name + ".sha256")
        sums = image.parent / prebuilt.SUMS_NAME
        if sidecar.is_file():
            if not sidecar.read_text().lower().startswith(digest):
                raise ValueError("本地安装镜像 SHA-256 不符")
        elif sums.is_file() and image.name == prebuilt.INSTALLER_NAME:
            if prebuilt._parse_sums(sums.read_bytes()).get(image.name) != digest:
                raise ValueError("本地安装镜像 SHA-256 不符")
    if cache_release:
        apple = tablet_setup.fetch_apple(args.ipsw, plan["cache"] / "apple", args.action, args.proxy, host=True)
        # 确保全部引导组件与 AEA 解密密钥排在根镜像窗口之前上传，使平板在首次改盘前完成全套预检
        small_apple = []
        window_apple = []
        for name, path in apple.items():
            entry = (path, "apple/" + name)
            if name.endswith((".aea", ".raw.dmg")):
                window_apple.append(entry)
            else:
                small_apple.append(entry)
        uploads.extend(small_apple)
        uploads.extend(window_apple)
    return digest, [(path, target, file_sha256(path)) for path, target in uploads]


def _online_target_bytes(table, args, minimum):
    gib, align = layout.GIB, f2fs_shrink.ALIGN_8M
    android = args.android_gib
    automatic = android is None and args.data_gib is None
    if automatic:
        android = (minimum + gib - 1) // gib
        if args.mode != "tablet-wizard":
            android = max(android, 128 if table.total_sectors * layout.SECTOR >= 400 * gib else 64)
    planned = tablet_setup.plan_install_layout(table, args.data_gib, android)
    # 原厂分区起点未按 8 MiB 对齐，凭证向上对齐后仍须完全落在目标分区内。
    limit = planned.userdata.size_bytes // align * align
    if limit < minimum:
        raise ValueError("目标分区不足以保留 Android 数据、预留块和安全余量")
    return minimum if automatic and args.mode == "tablet-wizard" else limit


def _online_superblocks(raw):
    block = f2fs_shrink.F2FS_BLOCK_SIZE
    primary = f2fs_shrink.parse_f2fs_superblock(raw[:block])
    backup = f2fs_shrink.parse_f2fs_superblock(raw[block:2 * block])
    if not primary["block_count"] or primary != backup:
        raise ValueError("F2FS 主备超级块无效或不一致")
    return primary


def _run_online_resize(image, blocks, root, push):
    binary = extract_ramdisk_file(image, "bin/pad-f2fs-online-shrink")
    remote = "/data/local/tmp/pad-f2fs-online-shrink-" + uuid4().hex
    with tempfile.TemporaryDirectory() as folder:
        local = Path(folder) / "pad-f2fs-online-shrink"
        local.write_bytes(binary)
        try:
            push(local, remote)
            if root(f"sha256sum {remote}").split()[:1] != [hashlib.sha256(binary).hexdigest()]:
                raise ValueError("在线缩容工具传输摘要不符")
            root(f"chmod 700 {remote}")
            try:
                result = json.loads(root(f"{remote} /data {blocks}", timeout=7200))
            except subprocess.CalledProcessError as exc:
                raise ValueError(f"内核在线缩容失败，{exc.stderr or exc.returncode}") from exc
            if not isinstance(result, dict) or result.get("ok") is not True or result.get("requested_blocks") != blocks:
                raise ValueError("内核在线缩容结果无效")
        finally:
            root(f"rm -f {remote}")


def _verify_online_required_firmware(slot: str, info: dict, root, read_remote) -> None:
    """在执行任何在线 F2FS 缩容前，用与平板端和内核驱动完全一致的规则校验本机设备树内存图与四件必需固件。"""
    try:
        part_state = root(f"test -e /dev/block/by-name/super -a -e /dev/block/by-name/dtbo_{slot} && echo OK")
    except subprocess.SubprocessError as exc:
        raise ValueError("在线预缩容前固件预检未通过，缺少 super 或当前槽位 dtbo 分区，已保持原盘不动") from exc
    if part_state.strip() != "OK":
        raise ValueError("在线预缩容前固件预检未通过，缺少 super 或当前槽位 dtbo 分区，已保持原盘不动")

    live_fdt = read_remote("/sys/firmware/fdt", max_bytes=4 << 20)
    if not live_fdt:
        raise ValueError("在线预缩容前无法读取本机设备树，已保持原盘不动")
    try:
        device_firmware.memory_envelope(device_firmware.parse_fdt_memory_banks(live_fdt))
    except ValueError as exc:
        raise ValueError(f"在线预缩容前设备树内存核验未通过（{exc}），已保持原盘不动") from exc

    def first_valid(candidates: tuple[str, ...], validator, label: str) -> bytes:
        last_err = "未找到文件"
        for remote_path in candidates:
            blob = read_remote(remote_path)
            if not blob:
                continue
            try:
                validator(blob)
                return blob
            except ValueError as exc:
                last_err = f"{remote_path}: {exc}"
        raise ValueError(f"在线预缩容前固件预检未通过（{label}: {last_err}），已保持原盘不动")

    first_valid(
        device_firmware.ONLINE_GMU_CANDIDATES,
        device_firmware.validate_a750_gmu_firmware,
        "Adreno 750 GMU 固件",
    )
    first_valid(
        device_firmware.ONLINE_SQE_CANDIDATES,
        device_firmware.validate_a750_sqe_firmware,
        "Adreno 750 SQE 固件",
    )
    first_valid(
        device_firmware.ONLINE_ZAP_CANDIDATES,
        lambda blob: device_firmware.verify_live_fdt_zap_compatibility(live_fdt or None, blob),
        "Adreno 750 ZAP 固件",
    )

    tp_ok = False
    tp_listing = root(
        "find /odm/firmware/tp /vendor/firmware/tp -type f -name 'FW_NT36532*' 2>/dev/null || true"
    ).splitlines()
    raw_prj = str(info.get("project_id") or "").strip()
    prj_explicit = bool(info.get("project_explicit", bool(raw_prj)))
    prj = raw_prj or "23926"
    tp_candidates = sorted(
        (line.strip() for line in tp_listing if line.strip()),
        key=lambda p: device_firmware.score_nt36532_candidate_path(
            p,
            prj,
            project_explicit=prj_explicit,
            source_rank=(0 if p.startswith("/odm/") else 1),
        ),
    )
    for tp_path in tp_candidates:
        blob = read_remote(tp_path, max_bytes=1 << 20)
        if not blob:
            continue
        with suppress(ValueError):
            device_firmware.extract_nt36532_from_fwup(blob)
            tp_ok = True
            break
    if not tp_ok:
        dtbo_blob = read_remote(f"/dev/block/by-name/dtbo_{slot}", max_bytes=32 << 20)
        try:
            if dtbo_blob:
                device_firmware.extract_nt36532_from_dtbo(dtbo_blob, live_fdt_bytes=live_fdt or None)
                tp_ok = True
            elif live_fdt:
                device_firmware.extract_nt36532_from_dtbo(live_fdt)
                tp_ok = True
        except ValueError as exc:
            raise ValueError(f"在线预缩容前固件预检未通过（NT36532 触控固件: {exc}），已保持原盘不动") from exc
    if not tp_ok:
        raise ValueError("在线预缩容前固件预检未通过（未找到可用的 NT36532 触控固件），已保持原盘不动")


def prepare_encrypted_userdata_online(info, args, plan, *, adb=subprocess.run) -> str | None:
    if info["mode"] != "device" or args.action != "install" or not plan["keep_android_data"]:
        return None
    if info.get("ram_gib") is None or info["ram_gib"] < layout.CFG["min_ram_gib"]:
        raise ValueError(f"在线预缩容要求至少 {layout.CFG['min_ram_gib']} GiB 已确认内存，已保持原盘不动")
    serial = info["serial"]

    def shell(command, **kwargs):
        return _tool("adb", adb, serial, "shell", command, **kwargs)

    su = host.detect_android_su(shell)
    if su is None:
        if args.mode == "tablet-wizard":
            print("未获得 Android Shell Root 权限，无法在线预缩容加密卷。可在平板上选择清空模式并分配容量。")
            return None
        raise ValueError("保留原厂数据需要 Android Shell Root 权限，或使用 --erase-userdata 清空数据")

    def root(command, **kwargs):
        return shell(host.root_command(su, command), **kwargs)

    def push(local, remote):
        _tool("adb", adb, serial, "push", local, remote, timeout=60)

    block = f2fs_shrink.F2FS_BLOCK_SIZE
    head_blocks = f2fs_shrink.RAW_SUPER_HEAD_BYTES // block

    def read(node, count, skip=0):
        command = f"dd if={node} bs={block} skip={skip} count={count} 2>/dev/null"
        result = adb(["adb", "-s", serial, "shell", "-T", host.root_command(su, command)],
                     capture_output=True, check=True, timeout=30)
        if len(result.stdout) != count * block:
            raise ValueError(f"读取 {node} 的数据不完整")
        return result.stdout

    def read_remote_file(remote_path: str, *, max_bytes: int = 2 << 20) -> bytes:
        quoted = host.shlex.quote(remote_path)
        command = f"test -r {quoted} && dd if={quoted} bs=65536 count={max(1, max_bytes // 65536)} 2>/dev/null"
        res = adb(["adb", "-s", serial, "shell", "-T", host.root_command(su, command)],
                  capture_output=True, check=False, timeout=30)
        return res.stdout if res.returncode == 0 else b""

    raw = root("readlink -f /dev/block/by-name/userdata")
    if not re.fullmatch(r"/dev/block/sd[a-z][1-9][0-9]*", raw):
        raise ValueError("userdata 分区映射不符")
    head = read(raw, head_blocks)
    if any(struct.unpack_from("<I", head, pos)[0] == f2fs_shrink.F2FS_MAGIC
           for pos in (f2fs_shrink.F2FS_SUPER_OFFSET, f2fs_shrink.F2FS_SUPER_BACKUP_OFFSET)):
        return None
    raw_uevent = root(f"cat /sys/class/block/{Path(raw).name}/uevent || true").splitlines()
    if raw_uevent and "PARTNAME=userdata" not in raw_uevent:
        raise ValueError("userdata 分区标签不符")
    slot = baseline.normalize_slot(info["current_slot"])
    _verify_online_required_firmware(slot, info, root, read_remote_file)

    holders = root(f"ls -1 /sys/class/block/{Path(raw).name}/holders").split()
    if len(holders) != 1 or not re.fullmatch(r"dm-[0-9]+", holders[0]):
        raise ValueError("加密 userdata 缺少唯一的明文映射")
    dm = holders[0]
    node = "/dev/block/" + dm
    mounted = root('readlink -f "$(awk \'$2=="/data" && $3=="f2fs" {print $1}\' /proc/mounts)"')
    if mounted != node or root(f"ls -1 /sys/class/block/{dm}/slaves") != Path(raw).name:
        raise ValueError("挂载的 /data 与 userdata 明文映射不符")

    total_bytes = int(root(f"blockdev --getsize64 {host.DISK}"))
    if total_bytes % block or int(root(f"blockdev --getss {host.DISK}")) != block:
        raise ValueError("UFS 容量或扇区大小无效")
    total = total_bytes // block
    first, last = layout.region_sizes(read(host.DISK, 1, 1))
    table = layout.parse_gpt(read(host.DISK, first), read(host.DISK, last, total - last), total)
    u_part = table.userdata
    original = u_part.size_bytes
    if raw != f"{host.DISK}{u_part.index}":
        raise ValueError("userdata 分区编号与 GPT 不一致")
    if int(root(f"blockdev --getsize64 {raw}")) != original or int(root(f"blockdev --getsize64 {node}")) != original:
        raise ValueError("加密映射或 userdata 容量与 GPT 不符")

    prefix = read(node, (64 << 10) // block)
    sb = _online_superblocks(prefix)
    if sb["block_count"] * block > original:
        raise ValueError("F2FS 超出原始分区范围")

    def checkpoint(index):
        offset = index * block
        if offset + block <= len(prefix):
            return prefix[offset:offset + block]
        return read(node, 1, index)

    counts = f2fs_shrink.checkpoint_counts(sb, checkpoint)
    if counts is None:
        raise ValueError("无法读取 F2FS 检查点计数")
    user, valid = counts
    used = valid * block
    reserved = root(f"cat /sys/fs/f2fs/{dm}/current_reserved_blocks 2>/dev/null || true")
    minimum = f2fs_shrink.compute_online_min_android_bytes(
        sb, used, user_block_count=user, reserved_blocks=int(reserved or "0") + 32768)
    target = _online_target_bytes(table, args, minimum)
    blocks = f2fs_shrink.compute_online_resize_blocks(sb, target)
    if blocks is not None:
        # 下载期间可能出现电量下降、槽位切换或新的 OTA 快照，执行首次在线缩容前实时全量复核。
        props = dict(re.findall(r"(?m)^\[([^]]+)\]: \[([^\r\n]*)\]", shell("getprop")))
        locks = [props[key] == expected for key, expected in (
            ("ro.boot.flash.locked", "0"), ("ro.boot.vbmeta.device_state", "unlocked"))
            if key in props]
        if not locks or not all(locks):
            raise ValueError("引导加载程序未处于解锁状态，已中止在线缩容")
        s_suf = props.get("ro.boot.slot_suffix", "").strip().lower().removeprefix("_")
        s_pln = props.get("ro.boot.slot", "").strip().lower().removeprefix("_")
        live_slot = "" if (s_suf and s_pln and s_suf != s_pln) else (s_suf or s_pln)
        if not live_slot:
            raise ValueError("实时活动槽位缺失或冲突，已中止在线缩容")
        if live_slot != slot:
            raise ValueError(f"下载期间平板活动槽位已从 {slot.upper()} 变为 {live_slot.upper()}，已中止在线缩容")
        live_batt = ""
        with suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
            live_batt = shell("dumpsys battery")
        lvl_m = re.search(r"\blevel:\s*(\d+)", live_batt)
        live_chg = bool(re.search(r"\bstatus:\s*(?:2|5)\b", live_batt))
        live_pct = int(lvl_m[1]) if lvl_m else None
        if live_pct is None:
            with suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
                cap_raw = shell("cat /sys/class/power_supply/battery/capacity").strip()
                if cap_raw.isdecimal():
                    live_pct = int(cap_raw)
                    live_chg = shell("cat /sys/class/power_supply/battery/status").strip() in ("Charging", "Full")
        if live_pct is None:
            raise ValueError("无法读取缩容前实时电量，已保持原盘不动")
        min_pct = 15 if live_chg else 30
        if live_pct is None or not min_pct <= live_pct <= 100:
            raise ValueError(f"执行缩容前实时电量不足（至少需要 {min_pct}%），已保持原盘不动")
        ota_p, ota_u = host.inspect_android_ota(props, shell, su)
        if ota_u:
            raise ValueError(baseline.OTA_UNKNOWN_MESSAGE)
        if ota_p:
            raise ValueError(baseline.OTA_SNAPSHOT_MESSAGE)
        if (int(root(f"blockdev --getsize64 {host.DISK}")) != total_bytes
                or int(root(f"blockdev --getss {host.DISK}")) != block
                or read(host.DISK, first) != table.primary
                or read(host.DISK, last, total - last) != table.backup
                or root("readlink -f /dev/block/by-name/userdata") != raw
                or root(f"ls -1 /sys/class/block/{Path(raw).name}/holders").split() != [dm]
                or int(root(f"blockdev --getsize64 {node}")) != original):
            raise ValueError("在线缩容前磁盘布局或数据映射已改变")
        _run_online_resize(plan["image"], blocks, root, push)
    root("sync", timeout=120)
    root(f"blockdev --flushbufs {raw}", timeout=120)
    new_sb = _online_superblocks(read(node, head_blocks))
    size = new_sb["block_count"] * block
    align = f2fs_shrink.ALIGN_8M
    shrunk = (size + align - 1) // align * align
    lower = blocks if blocks is not None else sb["block_count"]
    if not used <= size <= target or shrunk > target or not lower <= new_sb["block_count"] <= sb["block_count"]:
        raise ValueError("在线缩容后的 F2FS 容量与目标不符")
    digest = hashlib.sha256(read(raw, head_blocks)).hexdigest()
    token = f2fs_shrink.format_pre_shrunk_token(shrunk, used, digest)
    return f"{f2fs_shrink.PRE_SHRUNK_CMDLINE_KEY}={token}"


def _boot(args, plan, digest, adb, fastboot, *, extra_cmdline=None, extra_files=None):
    info = plan["info"]
    serial = info["serial"]
    if file_sha256(plan["image"]) != digest:
        raise ValueError("安装镜像已改变")
    with ExitStack() as stack:
        image = plan["image"]
        if extra_cmdline is not None or extra_files:
            folder = stack.enter_context(tempfile.TemporaryDirectory())
            image = clone_with_extra_cmdline(
                image, Path(folder) / "installer-boot.img",
                extra_cmdline or "", extra_files=extra_files)
        if info["mode"] != "fastboot":
            _tool("adb", adb, serial, "reboot", "bootloader")
        live = _check_device(_fastboot_info(serial, fastboot, info["model"]))
        if live["current_slot"] != info["current_slot"]:
            raise ValueError("引导加载程序活动槽位与预检不一致")
        _tool("fastboot", fastboot, serial, "boot", image, timeout=180)


def execute_bootstrap(args, plan=None, *, adb=subprocess.run, fastboot=subprocess.run,
                      transport_factory=usb_transport.open_tablet_transport, confirm=input):
    if plan is None:
        plan = plan_bootstrap(args, preflight_bootstrap(args, adb=adb, fastboot=fastboot))
    info = plan["info"]
    serial = info["serial"]
    slot = info["current_slot"]
    print(f"{info['model']}  {serial}  {slot.upper()} 槽  v{plan['version']}")
    print(f"缓存目录  {plan['cache']}")
    state = "已存在" if plan["image"].is_file() else "待下载"
    print(f"安装镜像  {plan['image']}（{state}）")
    if args.action == "install":
        if plan["android_gib"] is not None:
            print(f"Android 容量  至少 {plan['android_gib']} GiB")
        elif plan["data_gib"] is not None:
            print(f"Data 容量  至少 {plan['data_gib']} GiB")
        elif args.mode == "tablet-wizard":
            if plan["keep_android_data"]:
                print("保留加密数据时将在重启前在线收缩 Android /data 文件系统至安全下界（最终分区容量在平板屏幕上确认；未提交新分区表前取消不会改动原厂分区表与引导）")
            else:
                print("分区容量在平板上选择")
        else:
            print("Data 容量  按磁盘大小分配")
    for index, step in enumerate(plan["steps"], 1):
        print(f"{index}. {step}")
    if args.dry_run:
        print("只读预览完成")
        return plan
    if not args.yes and confirm("确认继续？[y/N] ").strip().lower() not in ("y", "yes"):
        print("已取消")
        return plan
    params = dict(action=args.action, version=plan["version"], serial=serial, confirmed=True,
                  keep_android_data=plan["keep_android_data"], erase_userdata=plan["erase_userdata"],
                  android_gib=plan["android_gib"], data_gib=plan["data_gib"],
                  host_utc=int(time.time()))
    if args.action == "install":
        params.update(account_user=args.account_user, account_password=args.account_password,
                      auto_login=not args.no_auto_login)
        if not plan["wifi"] and args.wifi_ssid:
            params.update(wifi_ssid=args.wifi_ssid, wifi_psk=args.wifi_psk or "")
            if getattr(args, "wifi_security", None):
                params["wifi_security"] = args.wifi_security
    if plan["wifi"]:
        ssid = args.wifi_ssid or (None if args.yes else input("Wi-Fi 名称  ").strip())
        if not ssid:
            raise ValueError("请通过 --wifi-ssid 指定网络")
        psk = args.wifi_psk
        if psk is None and not args.yes:
            psk = getpass.getpass("Wi-Fi 密码（开放网络留空）  ")
        tablet_setup.wifi_config(ssid, psk, security=getattr(args, "wifi_security", None))
        params.update(wifi_ssid=ssid, wifi_psk=psk, proxy=args.tablet_proxy,
                      ipsw=args.ipsw, release_base=args.release_base)
        if getattr(args, "wifi_security", None):
            params["wifi_security"] = args.wifi_security
    digest, uploads = _cache_inputs(args, plan)
    extra = prepare_encrypted_userdata_online(info, args, plan, adb=adb)
    extra_files = None
    if args.mode in ("tablet-wizard", "tablet-wifi") and args.action != "restore":
        extra_files = _fetch_upstream_wcn7850(args.cache_dir, proxy=args.proxy) or None
    _boot(args, plan, digest, adb, fastboot, extra_cmdline=extra, extra_files=extra_files)
    if args.mode == "tablet-wizard":
        print("平板触控安装向导已启动，请在平板屏幕上完成容量分配与后续操作")
        return plan
    request = json.dumps(params, separators=(",", ":"))
    with transport_factory(transport=args.transport, port=args.port, serial=serial, timeout=120) as channel:
        if channel.command("ping") != "pong":
            raise ValueError("无法连接平板安装器")
        live = json.loads(channel.command("info"))
        if live.get("serial") != serial:
            raise ValueError("连接的平板与预检设备不一致")
        if "current_slot" in live and baseline.normalize_slot(live["current_slot"]) != slot:
            raise ValueError("平板活动槽位与预检不一致")
        if live.get("ota_snapshot_unknown") and not (
                args.action == "restore" and live.get("ota_unknown_reason") == "metadata_blank"):
            raise ValueError(baseline.OTA_UNKNOWN_MESSAGE)
        if live.get("ota_snapshot_pending"):
            raise ValueError(baseline.OTA_SNAPSHOT_MESSAGE)
        if plan["wifi"]:
            params["host_utc"] = int(time.time())
            channel.command("wifi-setup " + json.dumps(params, separators=(",", ":")))
            print("平板已接手下载与安装")
            return plan
        try:
            channel.command("unlock-disk " + request)
            for path, target, sha in uploads:
                if target.endswith((".aea", ".raw.dmg")):
                    channel.send_window(path, target, 0, sha)
                else:
                    channel.send_file(path, target, sha)
            if args.action != "restore":
                params["host_utc"] = int(time.time())
                assemble_req = json.dumps(params, separators=(",", ":"))
                channel.command("run-assemble " + assemble_req)
            channel.command("run-apply " + json.dumps(params, separators=(",", ":")))
        finally:
            channel.command("lock-disk")
    print("操作完成")
    return plan


def parser():
    root = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    root.add_argument("--serial", help="USB 序列号")
    commands = root.add_subparsers(dest="command", required=True)

    def command(name, help_text, aliases=()):
        sub = commands.add_parser(name, aliases=aliases, help=help_text, allow_abbrev=False)
        sub.set_defaults(command=name)
        sub.add_argument("--serial", default=argparse.SUPPRESS, help="USB 序列号")
        return sub

    _bootstrap_options(command("bootstrap", "临时启动平板安装器"))
    command("inspect", "只读检查设备", ["status"])
    baseline = command("baseline-check", "检查原厂系统基线与降级风险")
    baseline.add_argument("package_path", nargs="?", type=Path, help="官方全量包 payload.bin 或解包镜像目录")
    baseline.add_argument("--package", "--ota", dest="package", type=Path, help="官方全量包 payload.bin 或解包镜像目录")
    switch = command("switch", "设置下次启动目标")
    switch.add_argument("target", choices=["android", "macos", "menu", "fastboot"])
    switch.add_argument("--no-reboot", action="store_true", help="仅设置目标")
    install = command("install", "安装 macOS")
    preview = command("plan", "只读预览安装布局")
    update = command("update", "更新启动文件", ["upgrade"])
    restore = command("restore-android", "恢复 Android", ["restore"])
    for sub in (install, update, restore, preview):
        sub.add_argument("--work", type=Path, default=Path("out/install"), help="事务目录")
        if sub is not preview:
            sub.add_argument("--execute", action="store_true", help="执行操作，默认只读预览")
    preview.set_defaults(command="install", execute=False)
    capacity = preview.add_mutually_exclusive_group()
    capacity.add_argument("--macos-gib", type=int)
    capacity.add_argument("--android-gib", type=int)
    for sub in (install, update):
        sub.add_argument("--esp-image", type=Path, help="1 GiB FAT32 启动镜像")
        sub.add_argument("--stage0", type=Path)
        sub.add_argument("--uefi", type=Path)
    sizes = install.add_mutually_exclusive_group()
    sizes.add_argument("--macos-gib", type=int, help="macOS 四个分区合计容量")
    sizes.add_argument("--android-gib", type=int, help="Android 用户数据容量")
    mode = install.add_mutually_exclusive_group()
    mode.add_argument("--erase-userdata", action="store_true", help="清除 Android 数据")
    mode.add_argument("--keep-android-data", action="store_true", help="缩小 F2FS")
    install.add_argument("--f2fs-shrink", type=Path, help="Recovery 缩容工具")
    install.add_argument("--stock-boot-backup", type=Path)
    install.add_argument("--boot-mode", choices=["stage0", "tethered"], default="stage0")
    install.add_argument("--root-image", type=Path)
    install.add_argument("--data-image", type=Path)
    update.add_argument("--update-boot", "--update-boot-a", action="store_true", help="重新生成并更新活动槽位的 boot")
    update.add_argument("--backup", type=Path, help="含 manifest.json 的原厂备份目录")
    update.add_argument("--boot-image", type=Path, help="更新为指定的挂接镜像")
    restore.add_argument("--backup", required=True, type=Path, help="含 manifest.json 的原厂备份目录")
    restore.add_argument("--erase-userdata", action="store_true", help="清除 Android 数据")
    restore.add_argument("--allow-mismatched-baseline", action="store_true",
                         help="当同槽 Android 已更新导致 init_boot/vendor_boot 变化时仍强制写回旧备份引导")
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "bootstrap":
            execute_bootstrap(args)
            return 0
        t = executor.HostTransport(args.serial, getattr(args, "f2fs_shrink", None))
        if args.command == "inspect":
            executor.cmd_inspect(t)
        elif args.command == "baseline-check":
            result = executor.cmd_baseline_check(t, args.package or args.package_path)
            return 0 if result.ready else 2
        elif args.command == "switch":
            executor.cmd_switch(t, args.target, args.no_reboot)
        else:
            actions = {"install": executor.cmd_install, "update": executor.cmd_update,
                       "restore-android": executor.cmd_restore_android}
            actions[args.command](t, args)
    except subprocess.SubprocessError as exc:
        print("外部命令执行失败", exc.cmd[0], file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, struct.error, zlib.error,
            EOFError, zipfile.BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
