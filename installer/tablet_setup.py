# SPDX-License-Identifier: BSD-2-Clause-Patent
"""OPD2404 内存安装器的本地事务和 Wi-Fi 下载入口。"""

import argparse
from contextlib import ExitStack, contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from installer import (apple_inputs, assemble, baseline, boot_slot, device_firmware, executor,
                       f2fs_shrink, layout, macos_seed, prebuilt)
from installer.state import atomic_write, file_sha256, work_lock

RUN = Path("/run/caihong")
DISK = Path("/dev/sda")
LABELS = Path("/dev/disk/by-partlabel")
INPUT = Path("/mnt/caihong-input")
ROOT = Path(__file__).resolve().parents[1]
MIB = 1 << 20
ACTIONS = ("install", "upgrade", "restore")


def _run(*args):
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True).stdout.strip()


def kernel_option(key, cmdline=None):
    text = Path("/proc/cmdline").read_text() if cmdline is None else cmdline
    return next((item.split("=", 1)[1] for item in text.split() if item.startswith(key + "=")), None)


def _escape_wpa_quoted(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def wifi_config(ssid, psk=None, *, security=None):
    if not ssid or len(ssid.encode()) > 32:
        raise ValueError("需要有效的 Wi-Fi 名称")
    sec = (security or "").strip().lower()
    if sec not in ("", "open", "wpa2-psk", "wpa3-sae"):
        raise ValueError(f"不支持的 Wi-Fi 安全类型 {security!r}")
    if sec == "open" and psk:
        raise ValueError("开放网络不能同时设置 Wi-Fi 密码")
    if not psk:
        if sec in ("wpa2-psk", "wpa3-sae"):
            raise ValueError("加密 Wi-Fi 需要提供密码")
        auth = "key_mgmt=NONE"
    elif sec == "wpa3-sae":
        raw_pw = psk.encode()
        if not (8 <= len(raw_pw) <= 64) or any(b < 0x20 or b == 0x7F for b in raw_pw):
            raise ValueError("WPA3-SAE 密码长度需为 8 至 64 字节可打印字符")
        quoted = _escape_wpa_quoted(psk)
        if len(raw_pw) <= 63:
            pmk = hashlib.pbkdf2_hmac("sha1", raw_pw, ssid.encode(), 4096, 32).hex()
            auth = f'key_mgmt=SAE WPA-PSK\n ieee80211w=1\n sae_password="{quoted}"\n psk={pmk}'
        else:
            auth = f'key_mgmt=SAE\n ieee80211w=2\n sae_password="{quoted}"'
    elif re.fullmatch("[0-9a-fA-F]{64}", psk):
        auth = "psk=" + psk
    elif 8 <= len(psk.encode()) <= 63:
        auth = "psk=" + hashlib.pbkdf2_hmac("sha1", psk.encode(), ssid.encode(), 4096, 32).hex()
    else:
        raise ValueError("Wi-Fi 密码长度无效")
    return f"network={{\n ssid={ssid.encode().hex()}\n scan_ssid=1\n {auth}\n}}\n".encode()


def _parse_seeded_wifi_profile(raw_bytes):
    """从内存暂存的 profile 字节提取 (ssid, psk, security)。"""
    values = {}
    for line in raw_bytes.decode("utf-8").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k] = v
    ssid = values.get("ssid", "")
    psk = values.get("psk", "")
    sec = values.get("security", "")
    macos_seed.format_wifi_profile(ssid, psk, sec)
    return ssid, psk, sec


def connect_wifi(ssid, psk=None, *, security=None, runner=subprocess.run, interface="wlan0", directory=RUN):
    """WCN7850 由基础系统加载。SSID 和密钥不经过 shell 或进程参数。"""
    content = wifi_config(ssid, psk, security=security)
    profile_blob = macos_seed.format_wifi_profile(ssid, psk, security)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        config = Path(tmp.name)
        tmp.write(content)
    try:
        dhcp = ["udhcpc", "-q", "-n", "-t", "15", "-i", interface]
        if Path("/etc/udhcpc.script").is_file():
            dhcp.extend(["-s", "/etc/udhcpc.script"])
        for command in (["ip", "link", "set", interface, "up"],
                        ["wpa_supplicant", "-B", "-D", "nl80211", "-i", interface, "-c", str(config)],
                        dhcp):
            runner(command, check=True, timeout=90)
        if profile_blob is not None:
            seed_path = Path(directory) / "wifi-seed.profile"
            atomic_write(seed_path, profile_blob)
            with suppress(OSError):
                seed_path.chmod(0o600)
    finally:
        config.unlink(missing_ok=True)


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _inspect_mounted_metadata_ota(root: Path) -> tuple[bool, bool]:
    """三态核查已挂载的 metadata 分区，返回 (pending, unknown)；任何 I/O 或结构异常均按未知阻断。"""
    try:
        list(root.iterdir())
        ota = root / "ota"
        if not ota.exists() and not ota.is_symlink():
            return False, False
        if ota.is_symlink() or not ota.is_dir():
            return False, True
        snapshots = ota / "snapshots"
        if snapshots.exists() or snapshots.is_symlink():
            if snapshots.is_symlink() or not snapshots.is_dir():
                return False, True
            files = [p.name for p in snapshots.iterdir()]
            pending, _ = baseline.inspect_ota_snapshot_state(snapshot_files=files)
            if pending:
                return True, False
        unknown = False
        for name in ("state", "merge_state"):
            path = ota / name
            if not path.exists() and not path.is_symlink():
                continue
            if path.is_symlink() or not path.is_file():
                return False, True
            with path.open("rb") as stream:
                raw = stream.read(4097)
            p_flag, u_flag = baseline.parse_ota_state_bytes(raw)
            if p_flag:
                return True, False
            if u_flag:
                unknown = True
        return False, unknown
    except OSError:
        return False, True


def _is_blank_zeroed_partition(node: Path, *, max_bytes: int = 128 * MIB) -> bool:
    """只读核查不可挂载的 metadata 分区是否整块全为零字节（例如上一事务已执行 blkdiscard 后中断重启）。"""
    try:
        with Path(node).open("rb") as stream:
            total = 0
            while True:
                chunk = stream.read(MIB)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes or any(chunk):
                    return False
            return total > 0
    except OSError:
        return False


def _metadata_ota_pending(root):
    pending, unknown = _inspect_mounted_metadata_ota(Path(root))
    return pending or unknown


def _active_cow(entry, sys_block):
    if "-cow" not in entry.name.lower() and entry.name.lower() != "cow":
        return False
    # 只有能确认映射没有使用者时才忽略遗留节点。
    try:
        name = entry.resolve().name
        if not entry.is_symlink() and not entry.is_block_device():
            return True
        if not re.fullmatch(r"dm-\d+", name) and entry.is_block_device() and hasattr(os, "major"):
            dev = entry.stat().st_rdev
            name = (Path("/sys/dev/block") / f"{os.major(dev)}:{os.minor(dev)}").resolve().name
        if re.fullmatch(r"dm-\d+", name):
            return any((sys_block / name / "holders").iterdir())
    except OSError:
        pass
    return True


def inspect_tablet_ota_snapshot_detailed(*, metadata_node=None, mapper_dir=Path("/dev/mapper"), runner=_run,
                                         sys_block=Path("/sys/class/block"),
                                         require_metadata: bool = False) -> tuple[bool, bool, str]:
    """返回 (ota_snapshot_pending, ota_snapshot_unknown, unknown_reason)，严格区分各未知来源。"""
    if mapper_dir is not None and Path(mapper_dir).exists():
        try:
            if any(_active_cow(entry, sys_block) for entry in Path(mapper_dir).iterdir()):
                return True, False, ""
        except OSError:
            return False, True, "mapper_error"
    if metadata_node is None:
        return False, bool(require_metadata), ("metadata_missing" if require_metadata else "")
    try:
        node = Path(metadata_node)
        if not node.exists() or not node.is_block_device():
            return False, bool(require_metadata), ("metadata_missing" if require_metadata else "")
        dev = _read(Path("/sys/class/block") / node.resolve().name / "dev")
        for row in _read(Path("/proc/self/mountinfo")).splitlines():
            fields = row.split()
            if len(fields) >= 5 and fields[2] == dev and fields[3] == "/":
                p_flag, u_flag = _inspect_mounted_metadata_ota(Path(fields[4]))
                return p_flag, u_flag, ("mounted_state_unknown" if u_flag else "")
    except OSError:
        return False, True, "metadata_stat_error"

    mountpoint = Path(tempfile.mkdtemp())
    try:
        for fs_type, opts in (("ext4", "ro,noload"), ("f2fs", "ro,norecovery")):
            try:
                runner("mount", "-t", fs_type, "-o", opts, node, mountpoint)
            except (OSError, subprocess.SubprocessError):
                continue
            try:
                p_flag, u_flag = _inspect_mounted_metadata_ota(mountpoint)
                return p_flag, u_flag, ("mounted_state_unknown" if u_flag else "")
            except OSError:
                return False, True, "mounted_state_unknown"
            finally:
                with suppress(OSError, subprocess.SubprocessError):
                    runner("umount", mountpoint)
        if _is_blank_zeroed_partition(node):
            return False, True, "metadata_blank"
        return False, True, "metadata_unmountable"
    finally:
        with suppress(OSError):
            mountpoint.rmdir()


def inspect_tablet_ota_snapshot(*, metadata_node=None, mapper_dir=Path("/dev/mapper"), runner=_run,
                                sys_block=Path("/sys/class/block"),
                                require_metadata: bool = False) -> tuple[bool, bool]:
    """返回 (ota_snapshot_pending, ota_snapshot_unknown)；metadata 缺失（真机）或无法挂载读取时按未知处理以保持只读。"""
    pending, unknown, _reason = inspect_tablet_ota_snapshot_detailed(
        metadata_node=metadata_node, mapper_dir=mapper_dir, runner=runner, sys_block=sys_block,
        require_metadata=require_metadata,
    )
    return pending, unknown


def detect_tablet_ota_snapshot(*, metadata_node=None, mapper_dir=Path("/dev/mapper"), runner=_run,
                               sys_block=Path("/sys/class/block"),
                               require_metadata: bool = False) -> bool:
    pending, unknown = inspect_tablet_ota_snapshot(
        metadata_node=metadata_node, mapper_dir=mapper_dir, runner=runner, sys_block=sys_block,
        require_metadata=require_metadata,
    )
    return pending or unknown


def device_info(*, allow_erased_metadata: bool = False):
    cmdline_text = _read(RUN / "abl-cmdline")
    args = dict(item.split("=", 1) for item in cmdline_text.split() if "=" in item)
    serial = args.get("androidboot.serialno") or args.get("oplusboot.serialno")
    try:
        slot = baseline.parse_active_slot_from_cmdline(cmdline_text, strict=False, default="")
    except ValueError:
        slot = ""
    project = args.get("oplusboot.prjname", args.get("androidboot.project_name"))
    model = args.get("androidboot.model", "")
    if not model:
        dt = _read(Path("/proc/device-tree/model")).strip("\0")
        compat = _read(Path("/proc/device-tree/compatible")).replace("\0", " ").lower()
        if "opd2403" in dt.lower() or "opd2403" in compat:
            model = "OPD2403"
        elif (project in layout.CFG["supported_project_ids"] or "OnePlus Pad Pro" in dt
              or "opd2404" in compat or "oneplus,caihong" in compat):
            model = "OPD2404"
    battery = Path("/sys/class/power_supply/battery")
    capacity = _read(battery / "capacity")
    disk = Path("/sys/class/block/sda")
    ram = re.search(r"MemTotal:\s+(\d+)", _read(Path("/proc/meminfo")))
    locked = args.get("androidboot.flash.locked")
    is_live_tablet = DISK.is_block_device() and (RUN / "abl-cmdline").is_file()
    metadata = LABELS / "metadata"
    ota_pending, ota_unknown, ota_reason = inspect_tablet_ota_snapshot_detailed(
        metadata_node=None if allow_erased_metadata else metadata,
        require_metadata=(False if allow_erased_metadata else is_live_tablet),
    )
    return dict(serial=serial, model=model, current_slot=slot, soc="SM8650",
                ota_snapshot_pending=ota_pending,
                ota_snapshot_unknown=ota_unknown,
                ota_unknown_reason=ota_reason,
                ota_metadata_blank=(ota_reason == "metadata_blank"),
                unlocked=(locked == "0" if locked is not None else
                          args.get("androidboot.vbmeta.device_state") == "unlocked"),
                battery_percent=int(capacity) if capacity.isdecimal() else None,
                charging=_read(battery / "status") in ("Charging", "Full"),
                sector_size=int(_read(disk / "queue/logical_block_size") or 0),
                total_sectors=int(_read(disk / "size") or 0) * 512 // layout.SECTOR,
                ram_gib=next((n for n in (8, 12, 16, 24)
                              if ram and n - 2 < int(ram[1]) / MIB <= n), 0))


def plan_install_layout(table, data_gib=None, android_gib=None):
    if layout.detect_layout(table) != "stock":
        raise ValueError("首次安装需要原厂布局")
    # 分区规划器接受整 GiB 总预算，预留启动、计数和根分区。
    extra = sum(item[2] for item in layout.TAIL[:-1])
    total = data_gib + (extra + layout.GIB - 1) // layout.GIB if data_gib else None
    return layout.plan_layout(table, macos_gib=total, android_gib=android_gib).gpt


def checked_layout(info, table, action, data_gib=None, android_gib=None):
    detected = layout.detect_layout(table)
    allow_blank_restore = bool(
        action == "restore"
        and detected == "installed_v2"
        and isinstance(info, dict)
        and info.get("ota_unknown_reason") == "metadata_blank"
        and not info.get("ota_snapshot_pending")
    )
    executor._preflight(info, allow_erased_metadata=allow_blank_restore)
    if action not in ACTIONS:
        raise ValueError("未知操作")
    if data_gib is not None and (action != "install" or type(data_gib) is not int
                                 or data_gib < layout.CFG["min_data_gib"]):
        raise ValueError("首次安装的 Data 分区至少需要 32 GiB")
    if android_gib is not None and (action != "install" or type(android_gib) is not int
                                    or android_gib < layout.CFG["min_android_gib"]):
        raise ValueError("首次安装的 Android 数据分区至少需要 24 GiB")
    if action == "install":
        if detected == "installed_legacy":
            raise ValueError("检测到旧版三分区双系统布局（缺少 macos_nvram 启动守卫分区），请连接电脑备份数据并先恢复原厂布局后再重新安装")
        return plan_install_layout(table, data_gib, android_gib)
    if detected == "installed_legacy":
        raise ValueError("检测到旧版三分区双系统布局（缺少 macos_nvram 启动守卫分区），请使用电脑端命令行恢复原厂布局后再安装新版双系统")
    if detected != "installed_v2":
        raise ValueError("需要已安装的双系统布局")
    return table


class LocalDisk:
    """适配已有事务的块设备接口，只允许校验过的标签和 GPT 范围。"""

    readback_progress = None
    def query(self):
        return device_info()

    def require_recovery(self, mapped_dm=None):
        if not DISK.is_block_device() or not (RUN / "abl-cmdline").is_file():
            raise RuntimeError("需要平板内存安装环境")
        entries = list(Path("/sys/class/block").glob("sd*"))
        any_partname_visible = any(
            any(line.startswith("PARTNAME=") for line in _read(item / "uevent").splitlines())
            for item in entries
        )
        for entry in entries:
            holders = list((entry / "holders").iterdir())
            uevent_lines = _read(entry / "uevent").splitlines()
            if any(line.startswith("PARTNAME=") for line in uevent_lines):
                is_userdata = "PARTNAME=userdata" in uevent_lines
            elif (LABELS / "userdata").exists():
                is_userdata = (LABELS / "userdata").resolve().name == entry.name
            elif not any_partname_visible and not LABELS.exists() and mapped_dm:
                # 仅在完全无 uevent PARTNAME 与 by-partlabel 的隔离合成单测夹具中按持有者关系匹配，绝不硬编码分区号
                dm_name = Path(mapped_dm).resolve().name
                is_userdata = len(holders) == 1 and holders[0].name == dm_name
            else:
                is_userdata = False
            if mapped_dm and is_userdata:
                # 只允许本次探测到的单层、等长且空闲的 userdata 映射。
                dm = Path(mapped_dm).resolve()
                size = _read(entry / "size")
                if (len(holders) != 1 or holders[0].name != dm.name
                        or any((holders[0] / "holders").iterdir())
                        or not size or _read(holders[0] / "size") != size):
                    raise RuntimeError("Android 数据映射已改变或仍在使用")
                # status 只查询目标类型和范围，不读取密钥表。
                status = _run("dmsetup", "status", mapped_dm)
                if not re.fullmatch(rf"0\s+{size}\s+(?:default-key|crypt)(?:[ \t]+.*)?", status):
                    raise RuntimeError("userdata 需要覆盖整个分区的单一加密映射")
            elif holders:
                raise RuntimeError(f"设备正在使用 {entry.name}")
            dev = _read(entry / "dev")
            if any(row.split()[2] == dev for row in Path("/proc/self/mountinfo").read_text().splitlines()):
                raise RuntimeError(f"设备已挂载 {entry.name}")

    def read_gpt(self):
        with DISK.open("rb") as stream:
            stream.seek(layout.SECTOR)
            first, last = layout.region_sizes(stream.read(layout.SECTOR))
            stream.seek(0)
            primary = stream.read(first * layout.SECTOR)
            stream.seek(-last * layout.SECTOR, os.SEEK_END)
            return primary, stream.read(last * layout.SECTOR)

    def write_gpt(self, primary, backup):
        with DISK.open("r+b") as stream:
            for offset, whence, data in ((-len(backup), os.SEEK_END, backup), (0, os.SEEK_SET, primary)):
                stream.seek(offset, whence)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())

    def refresh(self, table):
        _run("blockdev", "--rereadpt", DISK)
        u_idx = table.userdata_index
        for index, part in table.partitions.items():
            if index < u_idx:
                continue
            node = Path(f"/dev/sda{index}")
            for _ in range(50):
                if node.is_block_device():
                    break
                time.sleep(0.1)
            base = Path("/sys/class/block") / node.name
            if (not node.is_block_device() or int(_read(base / "start")) * 512 != part.first_lba * layout.SECTOR
                    or int(_read(base / "size")) * 512 != part.size_bytes
                    or "PARTNAME=" + part.name not in _read(base / "uevent").splitlines()):
                raise ValueError("分区刷新失败")
            link = LABELS / part.name
            link.unlink(missing_ok=True)
            link.symlink_to(node)

    def node(self, name):
        lun0_names = ("userdata", "unixnu-boot", "macos_nvram", "unixnu-root", "unixnu-data")
        if name not in (*executor.ALL_BOOT_PARTITIONS, "metadata", *lun0_names):
            raise ValueError("禁止访问该分区")
        node = (LABELS / name).resolve(strict=True)
        entry = Path("/sys/class/block") / node.name / "uevent"
        pattern = r"sda[1-9][0-9]*" if name in lun0_names else r"sd[a-z][1-9][0-9]*"
        if (not node.is_block_device() or not re.fullmatch(pattern, node.name)
                or "PARTNAME=" + name not in _read(entry).splitlines()):
            raise ValueError(f"分区标签不符 {name}")
        matches = [
            blk.name for blk in Path("/sys/class/block").glob("sd[a-z][0-9]*")
            if "PARTNAME=" + name in _read(blk / "uevent").splitlines()
        ]
        if len(matches) > 1:
            raise ValueError(f"存在重复的分区标签 {name}: {', '.join(sorted(matches))}")
        return node

    def partition_size(self, name):
        return int(_run("blockdev", "--getsize64", self.node(name)))

    def read_partition(self, name):
        if self.partition_size(name) > 256 * MIB:
            raise ValueError("启动分区容量异常")
        return self.node(name).read_bytes()

    def dump_esp(self, path):
        if self.partition_size("unixnu-boot") != layout.GIB:
            raise ValueError("启动分区容量异常")
        shutil.copyfile(self.node("unixnu-boot"), path)

    def write_partition(self, name, path):
        if name in ("metadata", "userdata"):
            raise ValueError("禁止写入用户分区")
        with path.open("rb") as source, self.node(name).open("r+b") as dest:
            shutil.copyfileobj(source, dest, 4 * MIB)
            dest.flush()
            os.fsync(dest.fileno())

    def digest(self, name, size):
        digest = hashlib.sha256()
        total = size
        with self.node(name).open("rb") as source:
            while size:
                data = source.read(min(size, 4 * MIB))
                if not data:
                    raise ValueError("分区回读不完整")
                size -= len(data)
                digest.update(data)
                if self.readback_progress:
                    self.readback_progress(name, total - size)
        return digest.hexdigest()

    def erase(self, name):
        if name not in ("metadata", "userdata"):
            raise ValueError("禁止清除该分区")
        _run("blkdiscard", self.node(name))

    def mark_boot_slot_successful(self, slot: str) -> bool:
        if not (DISK.is_block_device() and (RUN / "abl-cmdline").is_file()):
            return False
        norm_slot = baseline.normalize_slot(slot)
        boot_name = f"boot_{norm_slot}"
        part_node = self.node(boot_name)
        esp_node = self.node("unixnu-boot")
        parent_dev, sector, expected_part = boot_slot.resolve_sysfs_boot_partition(part_node)
        was_ro = (_run("blockdev", "--getro", parent_dev) == "1")
        if was_ro:
            _run("blockdev", "--setrw", parent_dev)
        try:
            with closing(boot_slot.DirectSectorDisk(parent_dev, sector)) as lun_disk:
                return boot_slot.mark_boot_slot(
                    lun_disk,
                    slot=norm_slot,
                    expected_part=expected_part,
                    backup_cb=lambda copies: boot_slot.save_copies_to_esp_image(esp_node, copies),
                )
        except boot_slot.BootSlotDamagedError as exc:
            boot_slot.record_hold_on_damage(exc)
            raise
        except Exception as exc:
            print(f"WARNING: 未能将 {boot_name} 标记为启动成功（{exc}）；安装已完成，若连续启动 7 次后停在 Fastboot，"
                  f"请运行 fastboot --set-active={norm_slot} && fastboot reboot", flush=True)
            return False
        finally:
            os.sync()
            if was_ro:
                _run("blockdev", "--setro", parent_dev)
                if _run("blockdev", "--getro", parent_dev) != "1":
                    raise RuntimeError(f"引导盘 {parent_dev} 只读锁恢复失败")


@contextmanager
def _loop(part, *, offset=0, size=None, read_only=False):
    """只暴露目标 GPT 中的单一窗口，即使分区表尚未提交。"""
    size = part.size_bytes if size is None else size
    tail_names = {spec[0] for spec in layout.TAIL}
    if (part.name not in tail_names or part.index < 2
            or offset < 0 or size <= 0 or offset + size > part.size_bytes or (offset | size) % 512):
        raise ValueError("分区窗口范围无效")
    options = ["--read-only"] if read_only else []
    dev = _run("losetup", "--find", "--show", *options, "--offset",
               str(part.first_lba * layout.SECTOR + offset), "--sizelimit", str(size), DISK)
    try:
        if int(_run("blockdev", "--getsize64", dev)) != size:
            raise ValueError("窗口容量错误")
        yield Path(dev)
    finally:
        _run("losetup", "-d", dev)


def _stage_partition(part, source, digest):
    if (part.name not in ("unixnu-boot", "macos_nvram") or source.stat().st_size != part.size_bytes
            or file_sha256(source) != digest):
        raise ValueError("暂存分区或镜像校验失败")
    with _loop(part) as device:
        with source.open("rb") as stream, device.open("r+b") as dest:
            shutil.copyfileobj(stream, dest, 4 * MIB)
            dest.flush()
            os.fsync(dest.fileno())
        if file_sha256(device) != digest:
            raise ValueError(f"{part.name} 回读校验失败")


def _commit_boot(disk, boot, digest, stock, stock_digest, *, slot="a"):
    executor._commit_boot(disk, boot, digest, stock, stock_digest, slot=slot)


def _verify_roots(plan):
    """回读根分区中的三个窗口，确认暂存文件可以安全释放。"""
    if tuple(w.name for w in plan.windows) != tuple(apple_inputs.ROOT_COMPONENTS):
        raise ValueError("根窗口不完整")
    with plan.root_device.open("rb") as stream:
        for window in plan.windows:
            stream.seek(window.offset)
            remaining = window.size
            digest = hashlib.sha256()
            while remaining:
                chunk = stream.read(min(remaining, apple_inputs.CHUNK))
                if not chunk:
                    raise ValueError("根窗口回读不完整")
                digest.update(chunk)
                remaining -= len(chunk)
            if digest.hexdigest() != layout.BOARD["root"][window.name.lower() + "_image_sha256"]:
                raise ValueError(f"{window.name} 根窗口回读摘要错误")


def _seed(os_device, target, settings=None):
    macos_seed.format_and_seed_data(os_device, target, settings, runner=_run, run_dir=RUN)


def fetch_apple(ipsw, directory, action, proxy=None, *, host=False, progress=None, before_roots=None):
    """主机缓存原始成员。平板联网时先在内存中取齐并校验引导输入，准备暂存卷后再流式解密根镜像。"""
    files = {}
    target_dir = Path(directory)
    with apple_inputs.IpswFetcher(ipsw, cache_dir=target_dir, proxy=proxy) as fetcher:
        # 打开 IPSW 后立即确认本次所需的全部引导与根组件条目均存在于归档清单中
        required_members = list(assemble.BOOT_INPUTS)
        if action == "install":
            required_members.extend(apple_inputs.ROOT_COMPONENTS)
        for key in required_members:
            fetcher.member(key)
        # 按 ZIP 成员的实际压缩字节累计，跳过目录和重复请求的流量。
        if progress and fetcher.remote:
            sizes = {key: fetcher.zip.getinfo(fetcher.member(key)).compress_size for key in required_members}
            total = sum(sizes.values())
            completed = 0
            fetcher.stream.progress = lambda n: progress(completed + n, total)
        for component in assemble.BOOT_INPUTS:
            source = fetcher.extract_member(component)
            files[component] = source
            if progress and fetcher.remote:
                completed += sizes[component]
        if action == "install":
            if before_roots is not None:
                new_dir = before_roots()
                if new_dir is not None:
                    target_dir = Path(new_dir)
                    fetcher.cache_dir = target_dir
                    for comp in assemble.BOOT_INPUTS:
                        migrated = target_dir / files[comp].name
                        if migrated.is_file():
                            files[comp] = migrated
            for name in apple_inputs.ROOT_COMPONENTS:
                digest = layout.BOARD["root"][name.lower() + "_image_sha256"]
                dest = name + ".raw.dmg"
                if not host:
                    files[dest] = fetcher.extract_to_file_or_window(
                        name, target_dir / dest, expected_sha256=digest)
                elif fetcher.member(name).lower().endswith(".aea"):
                    source = fetcher.extract_member(name)
                    key = target_dir / (name + ".pem")
                    subprocess.run([sys.executable, ROOT / "tools/apple_aea.py", "fetch-key",
                                    source, "-o", key], env=apple_inputs._proxy_env(proxy), check=True)
                    files[name + ".aea"] = source
                    files[key.name] = key
                else:
                    files[dest] = fetcher.extract_member(name, expected_sha256=digest)
                if progress and fetcher.remote:
                    completed += sizes[name]
    return files


def _prepare_roots(cache):
    for name in apple_inputs.ROOT_COMPONENTS:
        digest = layout.BOARD["root"][name.lower() + "_image_sha256"]
        archive = cache / (name + ".aea")
        output = cache / (name + ".raw.dmg")
        if archive.exists():
            key = cache / (name + ".pem")
            subprocess.run([sys.executable, ROOT / "tools/apple_aea.py", "decrypt", archive,
                            "--key-file", key, "--expected-sha256", digest, "-o", output], check=True)
            key.unlink()
            archive.unlink()
        if file_sha256(output) != digest:
            raise ValueError(f"{name} 明文摘要错误")


def _policies(stage, cache):
    # 使用与预构建内核信任锚配套的已签名头和外部哈希表。
    source = stage / "boot/root-policies.bin"
    if not source.exists():
        source = ROOT / "root-policies.bin"
    if not source.is_file():
        raise ValueError("缺少与内核配套的 root-policies.bin")
    with source.open("rb") as stream:
        header = stream.read(32)
    if header[:8] != b"VROOTB01" or int.from_bytes(header[24:32], "little") != source.stat().st_size:
        raise ValueError("根策略头无效")
    tables = [source.parent / (name + ".vroot") for name in apple_inputs.ROOT_COMPONENTS]
    if any(p.is_file() for p in tables) and not all(p.is_file() for p in tables):
        raise ValueError("根策略哈希表不完整")
    shutil.copyfile(source, cache / source.name)
    for name in apple_inputs.ROOT_COMPONENTS:
        table = source.parent / (name + ".vroot")
        if table.is_file():
            shutil.copyfile(table, cache / table.name)


class TabletRuntime:
    def __init__(self):
        self.disk = LocalDisk()
        self.session = None
        self.writable = False
        self.assembled = False
        self.keep_android_data = True
        self.mapped_dm = None
        self.pre_shrunk_volume = None
        self.metadata_erased = False
        self.persistent_stages: list[str] = []
        self.reference_utc = None
        self.reference_utc_anchor: tuple[float, float] | None = None
        self.action = None
        self.params = None
        self.device = None
        self.slot = None
        self.before = None
        self.after = None
        self.work = None
        self.backup = None

    def _set_reference_utc(self, utc_value) -> None:
        self.reference_utc = utc_value
        if isinstance(utc_value, (int, float)) and utc_value >= device_firmware.EARLIEST_VALID_UTC:
            self.reference_utc_anchor = (float(utc_value), time.monotonic())
        elif utc_value is None:
            self.reference_utc_anchor = None

    def _current_reference_utc(self) -> int | None:
        if self.reference_utc_anchor is not None:
            base_utc, base_mono = self.reference_utc_anchor
            return int(base_utc + max(0.0, time.monotonic() - base_mono))
        return int(self.reference_utc) if isinstance(self.reference_utc, (int, float)) else None

    def _record_stage(self, stage_name: str) -> None:
        if stage_name not in self.persistent_stages:
            self.persistent_stages.append(stage_name)
        self._persist_session_journal()

    def _sync_executor_stages(self) -> None:
        if self.work is None:
            return
        state_file = self.work / "transaction/install-state.json"
        if not state_file.is_file():
            return
        with suppress(OSError, ValueError, TypeError):
            raw_state = json.loads(state_file.read_bytes())
            details = raw_state.get("details") or {}
            if details.get("gpt_written") and "gpt_committed" not in self.persistent_stages:
                if "gpt_written" not in self.persistent_stages:
                    self.persistent_stages.append("gpt_written")
            for step in raw_state.get("completed_steps") or ():
                if step in ("preflight", "complete"):
                    continue
                tag = f"tx:{step}"
                if tag not in self.persistent_stages:
                    self.persistent_stages.append(tag)

    def _backup_readable_on_esp(self) -> bool:
        """仅在实际确认 unixnu-boot 分区已生效且内含可读原厂备份清单时返回 True。"""
        stages = set(self.persistent_stages)
        if self.action in ("upgrade", "restore"):
            has_esp_part = "tx:partition" not in stages
        else:
            has_esp_part = "esp_and_nvram_staged" in stages and bool(stages & {"gpt_committed", "gpt_written", "tx:partition"})
        if not has_esp_part:
            return False
        if isinstance(self.disk, LocalDisk):
            with suppress(Exception):
                esp_node = self.disk.node("unixnu-boot")
                res = subprocess.run(
                    ["mdir", "-i", str(esp_node), "::/EFI/CAIHONG/backup/manifest.json"],
                    capture_output=True,
                    timeout=10,
                )
                return res.returncode == 0
            return False
        return True

    def _persist_session_journal(self, *, failed_error: str | None = None) -> None:
        if not self.persistent_stages and failed_error is None:
            return
        payload = {
            "action": self.action,
            "serial": (self.device or {}).get("serial"),
            "slot": self.slot,
            "disk_guid": getattr(self.before, "disk_guid", None),
            "stages": list(self.persistent_stages),
            "metadata_erased": bool(self.metadata_erased),
            "updated_utc": int(time.time()),
        }
        if failed_error:
            payload["error"] = failed_error
        with suppress(OSError):
            RUN.mkdir(parents=True, exist_ok=True)
            atomic_write(RUN / "last-transaction.json", json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))

    def format_stage_note(self) -> str:
        self._sync_executor_stages()
        if not self.persistent_stages:
            return ""
        stages = tuple(self.persistent_stages)
        stage_Set = set(stages)
        if self._backup_readable_on_esp():
            backup_hint = "原厂备份已核实位于 unixnu-boot 分区 EFI/CAIHONG/backup/"
        elif not (stage_Set & {"gpt_committed", "gpt_written", "tx:partition", "boot_committed"}):
            if "scratch_staged" in stage_Set and "userdata_shrunk" not in stage_Set:
                backup_hint = "原厂分区表与 Android 引导分区尚未改动，但原 userdata 尾部暂存区间已写入数据（unixnu-boot 备份分区尚未提交）"
            elif "userdata_shrunk" in stage_Set:
                backup_hint = "原厂分区表与 Android 引导分区尚未改动，Android userdata 文件系统已完成缩容（unixnu-boot 备份分区尚未提交）"
            else:
                backup_hint = "原厂分区表与引导分区尚未提交（unixnu-boot 备份分区尚未生效）"
        else:
            backup_hint = "分区表已发生变更，但未能确认 unixnu-boot 分区内的备份可读，请先检查 /run/caihong/last-transaction.json"
        return f"（中止前已执行的写盘阶段: {', '.join(stages)}；磁盘现已锁回只读，{backup_hint}）"

    def wrap_failure(self, exc: Exception) -> Exception:
        note = self.format_stage_note()
        self._persist_session_journal(failed_error=str(exc))
        if not note:
            return exc
        if isinstance(exc, subprocess.SubprocessError):
            base = f"外部工具执行失败: {exc}"
        else:
            base = str(exc)
        cleaned = base.replace("，已保持只读以保护数据", "")
        if note in cleaned:
            return exc
        message = f"{cleaned}{note}"
        with suppress(Exception):
            exc.add_note(note)
        if type(exc) in (ValueError, RuntimeError, f2fs_shrink.F2fsShrinkError, f2fs_shrink.F2fsMetadataLockedError):
            wrapped = type(exc)(message)
        else:
            wrapped = RuntimeError(message)
        wrapped.__cause__ = exc
        return wrapped

    def info(self, *, allow_erased_metadata: bool = False):
        if isinstance(self.disk, LocalDisk):
            info = device_info(allow_erased_metadata=allow_erased_metadata)
        else:
            info = self.disk.query()
            if (allow_erased_metadata and info.get("ota_snapshot_unknown")
                    and not info.get("ota_snapshot_pending")):
                reason = info.get("ota_unknown_reason")
                if reason in (None, "", "metadata_unmountable", "metadata_blank", "metadata_erased", "metadata_missing"):
                    info = dict(info, ota_snapshot_unknown=False)
        info["setup_status"] = _read(RUN / "setup-status")
        return info

    def close(self):
        if self.session is not None:
            self._sync_executor_stages()
            self._persist_session_journal()
            try:
                self.windows.close()
            finally:
                try:
                    if self.writable:
                        os.sync()
                        _run("blockdev", "--setro", DISK)
                        self.writable = False
                finally:
                    self.session.close()
                    self.session = None
                    self.assembled = False
                    self.metadata_erased = False

    def reboot(self, mode):
        with work_lock(RUN):
            os.sync()
            if mode == "fastboot":
                _run("reboot-bootloader")
            else:
                if mode in ("android", "macos") and shutil.which("boot-switch"):
                    subprocess.run(["boot-switch", "set-next", mode], check=False, stdin=subprocess.DEVNULL)
                _run("reboot", "-f")

    def _begin(self, params):
        if self.session is not None or params.get("confirmed") is not True:
            raise ValueError("需要明确确认安装事务")
        action = params["action"]
        self._set_reference_utc(params.get("host_utc"))
        self.seed_settings = {}
        if action == "install":
            seed_raw = {
                "user": params.get("account_user", macos_seed.DEFAULT_USER),
                "password": params.get("account_password", macos_seed.DEFAULT_PASSWORD),
                "auto_login": params.get("auto_login", True),
                "language": params.get("language", macos_seed.DEFAULT_LANGUAGE),
            }
            if "time_zone" in params and params["time_zone"]:
                seed_raw["time_zone"] = params["time_zone"]
            if params.get("wifi_ssid"):
                seed_raw["wifi_ssid"] = params["wifi_ssid"]
                seed_raw["wifi_psk"] = params.get("wifi_psk") or ""
                seed_raw["wifi_security"] = params.get("wifi_security") or ""
            elif (RUN / "wifi-seed.profile").is_file():
                with suppress(OSError, UnicodeDecodeError, ValueError):
                    w_ssid, w_psk, w_sec = _parse_seeded_wifi_profile((RUN / "wifi-seed.profile").read_bytes())
                    if w_ssid:
                        seed_raw.update(wifi_ssid=w_ssid, wifi_psk=w_psk, wifi_security=w_sec)
            self.seed_settings = macos_seed.normalize_settings(seed_raw)
        erase = params.get("erase_userdata", False)
        keep = params.get("keep_android_data", erase is not True)
        if type(erase) is not bool or type(keep) is not bool or keep == erase:
            raise ValueError("请明确选择保留或清空 Android 数据")
        if action == "restore" and not erase:
            raise ValueError("恢复需要确认清空数据")
        if action == "upgrade" and erase:
            raise ValueError("升级不允许清空 Android 数据")
        self.keep_android_data = keep
        self.mapped_dm = None
        self.pre_shrunk_volume = None
        self.metadata_erased = False
        self.persistent_stages = []
        self.session = ExitStack()
        self.windows = ExitStack()
        self.session.enter_context(work_lock(RUN))
        self.work = Path(self.session.enter_context(tempfile.TemporaryDirectory(dir=RUN)))
        self.backup = self.work / "backup"
        self.backup.mkdir()
        self.action = action
        self.params = params.copy()
        self.device = self.info()
        if params.get("serial") != self.device["serial"]:
            raise ValueError("平板序列号不匹配")
        self.before = executor._parse(self.device, self.disk.read_gpt())
        data_gib, android_gib = params.get("data_gib"), params.get("android_gib")
        self.after = checked_layout(self.device, self.before, action, data_gib, android_gib)
        if _run("blockdev", "--getro", DISK) != "1":
            raise ValueError("安装前磁盘必须只读")
        if action == "install" and keep:
            self.userdata_node = self.disk.node("userdata")
            if isinstance(self.disk, LocalDisk):
                expected_name = f"sda{self.before.userdata_index}"
                sys_ud = Path("/sys/class/block") / self.userdata_node.name
                if (self.userdata_node.name != expected_name
                        or int(_read(sys_ud / "start") or -1) * 512 != self.before.userdata.first_lba * layout.SECTOR
                        or int(_read(sys_ud / "size") or -1) * 512 != self.before.userdata.size_bytes):
                    raise ValueError("userdata 块设备范围与主盘 GPT 不一致")
            volume = f2fs_shrink.probe_f2fs_volume(self.userdata_node)
            self.pre_shrunk_volume = volume if volume.pre_shrunk_encrypted else None
            self.mapped_dm = volume.mapped_dm
            bounds = f2fs_shrink.compute_safe_android_bounds(
                self.before.total_sectors, volume,
                userdata_first_lba=self.before.userdata.first_lba,
                last_usable_lba=self.before.last_usable_lba,
            )
            if android_gib is None and data_gib is None:
                default = (bounds.default_android_bytes + layout.GIB - 1) // layout.GIB
                self.after = checked_layout(self.device, self.before, action, android_gib=default)
            target = self.after.userdata.size_bytes
            if volume.pre_shrunk_encrypted:
                if not max(bounds.min_android_bytes, volume.total_bytes) <= target <= bounds.max_android_bytes:
                    raise f2fs_shrink.F2fsShrinkError("目标容量超出预缩容后的安全分配范围")
            elif not bounds.min_android_bytes <= target <= volume.total_bytes:
                raise f2fs_shrink.F2fsShrinkError("目标容量超出 Android 数据卷的安全缩容范围")
        self._require_recovery()
        if action == "install":
            self.slot = baseline.normalize_slot(self.device.get("current_slot"))
            # 在打开磁盘写权限或调整任何分区之前，强制核验本机当前活动槽的必需硬件固件齐全可用。
            if isinstance(self.disk, LocalDisk) or any((LABELS / p).exists() for p in ("super", f"dtbo_{self.slot}")):
                device_firmware.verify_required_firmware(slot=self.slot, labels_dir=LABELS)
            executor._backup(self.disk, self.backup, self.device, self.before, None)
            executor._verify_backup(self.disk, self.backup, self.device, self.before)
            if erase:
                self.disk.node("metadata")
            if any((LABELS / p).exists() for p in ("super", f"dtbo_{self.slot}", f"modem_{self.slot}")):
                device_firmware.stage_macos_vendor_addon(self.backup / "addon", slot=self.slot, labels_dir=LABELS)
        else:
            esp = self.work / "boot.fat"
            self.disk.dump_esp(esp)
            prefix = "::/EFI/CAIHONG/backup/"
            _run("mcopy", "-i", esp, prefix + "manifest.json", self.backup)
            manifest = json.loads((self.backup / "manifest.json").read_bytes())
            self.slot = executor._check_manifest_slot(manifest, self.device)
            for name in (*executor.GPT_FILES, *executor.slot_boot_files(self.slot)):
                _run("mcopy", "-i", esp, prefix + name, self.backup)
            executor._verify_backup(self.disk, self.backup, self.device, self.before)
            if action == "upgrade":
                if isinstance(self.disk, LocalDisk) or any((LABELS / p).exists() for p in ("super", f"dtbo_{self.slot}")):
                    device_firmware.verify_required_firmware(slot=self.slot, labels_dir=LABELS)
                if any((LABELS / p).exists() for p in ("super", f"dtbo_{self.slot}", f"modem_{self.slot}")):
                    device_firmware.stage_macos_vendor_addon(self.backup / "addon", slot=self.slot, labels_dir=LABELS)
        self.release = self.work / "release"
        self.cache = self.work / "apple"
        self.release.mkdir(parents=True)
        self.cache.mkdir()

    def _require_recovery(self):
        if self.mapped_dm:
            self.disk.require_recovery(mapped_dm=self.mapped_dm)
        else:
            self.disk.require_recovery()

    def _unlock(self):
        current = self.info(allow_erased_metadata=self.metadata_erased)
        allow_blank_restore = bool(
            self.action == "restore"
            and layout.detect_layout(self.before) == "installed_v2"
            and current.get("ota_unknown_reason") == "metadata_blank"
            and not current.get("ota_snapshot_pending")
        )
        executor._preflight(
            current,
            expected_slot=self.slot,
            allow_erased_metadata=(self.metadata_erased or allow_blank_restore),
        )
        if current["serial"] != self.device["serial"]:
            raise ValueError("平板序列号已改变")
        if self.disk.read_gpt() != executor._raw(self.before):
            raise ValueError("磁盘布局已改变")
        if not self.writable:
            _run("blockdev", "--setrw", DISK)
            self.writable = True

    def preflight_release_and_environment(self, *, check_boot_inputs: bool = False):
        """在打开磁盘写权限或格式化任何暂存区前，完整校验发布包、用户态签名模块、内核预链接套件与本机设备树内存布局。"""
        if self.action == "restore":
            return
        manifest = prebuilt.verify_release_dir(self.release, audit=True)
        if (manifest["version"] != self.params["version"]
                or not {"boot", "kernel", "userland"} <= manifest["archives"].keys()):
            raise ValueError("发布包不完整或版本不符")
        tools = ["losetup", "mount", "umount", "mkfs.fat", "mcopy", "mmd", "mdir", "mdeltree"]
        if self.action == "install":
            tools.extend(["mkfs.ext4", "mkapfs", "apfsck"])
            if not self.keep_android_data:
                tools.append("blkdiscard")
            elif self.pre_shrunk_volume is None:
                tools.extend(["fsck.f2fs", "resize.f2fs"])
            if self.mapped_dm:
                tools.append("dmsetup")
        for tool in tools:
            if not shutil.which(tool):
                raise ValueError(f"基础系统缺少 {tool}")
        require_dev = (
            isinstance(self.disk, LocalDisk)
            or any((LABELS / p).exists() for p in ("super", f"dtbo_{self.slot}"))
        )
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            stage = Path(tmp)
            kernel_entry = manifest["archives"].get("kernel") or {}
            if "filename" in kernel_entry:
                prebuilt.extract_archive(self.release / kernel_entry["filename"],
                                         stage / "kernel", kind="kernel")
                for rel_item in (
                    "kits/XnuPrelink/fileset_segmented.py",
                    f"profiles/os/{layout.BOARD['board']['os_profile']}/profile.toml",
                ):
                    assemble._prelink_file(stage, rel_item)
                prelink_tool = ROOT / layout.BOARD["kernel"]["prelink"]["tool"]
                if not prelink_tool.is_file():
                    raise ValueError(f"基础系统缺少预链接工具 {layout.BOARD['kernel']['prelink']['tool']}")
                natives = [p for p in (stage / "kernel").rglob("mach.*") if p.is_file()]
                if len(natives) != 1 or not (stage / "kernel/startup.o.json").is_file():
                    raise ValueError("内核包缺少唯一的 mach.* 原生内核或 startup.o.json")
            else:
                item = "kits/XnuPrelink/fileset_segmented.py"
                if not (ROOT / "sources/UniXNU" / item).is_file():
                    raise ValueError(f"内核包和基础系统均缺少 {item}")

            userland_entry = manifest["archives"].get("userland") or {}
            cdhashes = []
            if "filename" in userland_entry:
                prebuilt.extract_archive(self.release / userland_entry["filename"],
                                         stage / "userland", kind="userland")
                cdhashes_path = stage / "userland/cdhashes.json"
                if not cdhashes_path.is_file():
                    raise ValueError("用户态归档缺少 cdhashes.json")
                cdhashes = json.loads(cdhashes_path.read_bytes())
                from scripts.stage_pad_dualmode import (
                    stage_boot_switch_into_addon,
                    stage_companion_into_addon,
                    stage_osk_into_addon,
                    stage_wifi_service_into_addon,
                )
                has_any_entry = any(p.is_file() for p in (stage / "userland/addon").rglob("*")) if (stage / "userland/addon").is_dir() else False
                for pkg_name, verifier in (
                    ("boot-switch", stage_boot_switch_into_addon),
                    ("pad-companion", stage_companion_into_addon),
                    ("pad-osk", stage_osk_into_addon),
                    ("wifi-service", stage_wifi_service_into_addon),
                ):
                    pkg_dir = stage / "userland" / pkg_name
                    if pkg_dir.is_dir():
                        verified: dict = {}
                        verifier(verified, cdhashes, pkg_dir, required=True)
                        if verified:
                            has_any_entry = True
                if not has_any_entry:
                    raise ValueError("用户态归档缺少可用插件条目")

            prebuilt.extract_archive(self.release / manifest["archives"]["boot"]["filename"],
                                     stage / "boot", kind="boot")
            for name in ("stage0.bin", "uefi.bin", "unixnu.toml", "kernel.macho.adt", "identity-offsets.json"):
                if not (stage / "boot" / name).is_file():
                    raise ValueError(f"启动包缺少 {name}")
            adt_raw = (stage / "boot/kernel.macho.adt").read_bytes()
            offsets_raw = json.loads((stage / "boot/identity-offsets.json").read_bytes())
            prebuilt.audit_adt_template(adt_raw, offsets_raw)
            adt_probe = bytearray(adt_raw)
            nodes_probe = {}
            if assemble._walk_adt(adt_probe, 0, (), nodes_probe)[0] != len(adt_probe) or ("chosen",) not in nodes_probe:
                raise ValueError("模板 kernel.macho.adt 结构无效")
            assemble._apply_live_memory_envelope(
                adt_probe,
                nodes_probe[("chosen",)][3],
                require_hw=require_dev,
            )
            if self.action == "install":
                _policies(stage, self.cache)

            if check_boot_inputs:
                boot_files = {}
                for comp in assemble.BOOT_INPUTS:
                    candidates = [self.cache / comp]
                    if comp == "KernelCache":
                        candidates.insert(0, self.cache / "kernelcache.decompressed")
                    found = next((p for p in candidates if p.is_file() and p.stat().st_size > 0), None)
                    if found is None:
                        # 进一步通过 assemble._apple_files 支持收据或别名匹配
                        break
                    boot_files[comp] = found
                if len(boot_files) < len(assemble.BOOT_INPUTS):
                    boot_files = assemble._apple_files(self.cache, "upgrade")
                assemble.merge_compacted_trustcache(
                    [boot_files[k] for k in assemble.TRUST],
                    cdhashes,
                    stage / "trustcache.preflight",
                )
                kc_path = boot_files["KernelCache"]
                kc_pin = layout.BOARD["kernel"]["prelink"]["kernelcache_sha256"]
                if kc_path.name == "kernelcache.decompressed":
                    if file_sha256(kc_path) != kc_pin:
                        raise ValueError("KernelCache 与板级摘要不匹配")
                else:
                    apple_inputs.decode_kernelcache(
                        kc_path.read_bytes(),
                        stage / "kernelcache.preflight",
                        expected_sha256=kc_pin,
                    )

    def prepare_storage(self, *, check_boot_inputs: bool = False):
        """收到第一份大镜像前完成全部发布包、签名组件、设备树内存图与引导输入核验，避免因缺少安装依赖提前缩容或改写数据。"""
        if self.action != "install" or self.cache.parent == INPUT:
            return
        has_all_boot_inputs = all((self.cache / c).is_file() for c in assemble.BOOT_INPUTS)
        self.preflight_release_and_environment(check_boot_inputs=(check_boot_inputs or has_all_boot_inputs))
        self._require_recovery()
        if self.keep_android_data and self.pre_shrunk_volume is not None:
            volume = self.pre_shrunk_volume
            original = self.before.userdata.size_bytes
            target = self.after.userdata.size_bytes
            f2fs_shrink.verify_pre_shrunk_volume(
                self.userdata_node, (volume.total_bytes, volume.used_bytes, volume.raw_head_sha256),
                partition_bytes=original)
            if not volume.total_bytes <= target <= original:
                raise f2fs_shrink.F2fsShrinkError("预缩容容量与目标分区不符")
        self._unlock()
        if self.keep_android_data and self.pre_shrunk_volume is None:
            target = self.after.userdata.size_bytes
            volume = f2fs_shrink.shrink_f2fs_volume(self.userdata_node, target)
            if volume.mapped_dm != self.mapped_dm or volume.total_bytes > target:
                raise f2fs_shrink.F2fsShrinkError("缩容回读与计划不符")
            self._record_stage("userdata_shrunk")
            if self.mapped_dm:
                # 刷新分区表前释放旧范围，避免映射继续覆盖 macOS 分区。
                _run("dmsetup", "remove", self.mapped_dm)
                self.mapped_dm = None
                self.disk.require_recovery()
        # 只借用未来的 Data，禁用块级 discard，根窗口回读完成后单独关闭暂存挂载及其 loop。
        self.scratch = self.windows.enter_context(ExitStack())
        self.scratch_device = self.scratch.enter_context(_loop(self.after.by_name("unixnu-data")))
        _run("mkfs.ext4", "-F", "-q", "-m", "0", "-E", "nodiscard", self.scratch_device)
        self._record_stage("scratch_staged")
        INPUT.mkdir(parents=True, exist_ok=True)
        _run("mount", "-t", "ext4", "-o", "nodev,nosuid", self.scratch_device, INPUT)
        self.scratch.callback(_run, "umount", INPUT)
        apple_inputs._guard_target(INPUT)
        self.cache = shutil.copytree(self.cache, INPUT / "apple")

    def upload_path(self, name, offset, size):
        if not self.session or self.assembled or self.action == "restore":
            raise ValueError("当前事务未开放上传")
        release = (prebuilt.MANIFEST_NAME, prebuilt.SUMS_NAME, prebuilt.INSTALLER_NAME,
                   *prebuilt.ARCHIVE_NAMES.values())
        if name in ("release/" + n for n in release) and offset is None and not self.writable:
            return self.work / name
        if name in ("apple/" + n for n in assemble.BOOT_INPUTS) and offset is None:
            return self.cache / Path(name).name
        if self.action == "install" and name.startswith("apple/"):
            for component in apple_inputs.ROOT_COMPONENTS:
                if name == f"apple/{component}.pem" and offset is None:
                    return self.cache / Path(name).name
                if name in (f"apple/{component}.raw.dmg", f"apple/{component}.aea"):
                    if offset is None or offset < 0 or size <= 0 or offset + size > layout.CFG["root_gib"] << 30:
                        raise ValueError("根窗口范围无效")
                    self.prepare_storage()
                    path = self.cache / Path(name).name
                    apple_inputs._guard_target(path)
                    with path.open("a+b") as stream:
                        if stream.tell() < offset + size:
                            stream.truncate(offset + size)
                    return path
        raise ValueError("上传目标不在本次安装计划内")

    def _assemble(self):
        if self.action == "restore":
            raise ValueError("恢复无需组装")
        install = self.action == "install"
        devices = {}
        if install:
            if not self.writable or self.cache.parent != INPUT:
                raise ValueError("尚未接收根镜像")
            _prepare_roots(self.cache)
            devices["root_device"] = self.windows.enter_context(_loop(self.after.by_name("unixnu-root")))
            devices["data_device"] = self.scratch_device
        require_dev = any((LABELS / p).exists() for p in ("super", f"dtbo_{self.slot}"))
        plan = assemble.plan_assembly(self.release, self.cache, self.work, mode=self.action,
                                      serial=self.device["serial"], firmware_dir=self.backup,
                                      seed_settings=self.seed_settings, slot=self.slot,
                                      require_device_inputs=require_dev,
                                      reference_utc=self._current_reference_utc(),
                                      reference_utc_anchor=self.reference_utc_anchor, **devices)
        if plan.manifest["version"] != self.params["version"]:
            raise ValueError("发布版本不匹配")
        with ExitStack() as stack:
            local = assemble._LocalRunner(plan, stack)

            def step(name, current):
                if name == "seed_data_volume":
                    _verify_roots(current)
                    self.scratch.close()
                    os_window = current.windows[0]
                    with (_loop(self.after.by_name("unixnu-data")) as data,
                          _loop(self.after.by_name("unixnu-root"), offset=os_window.offset,
                                size=os_window.size, read_only=True) as system):
                        _seed(system, data, settings=current.seed_settings)
                else:
                    local(name, current)

            assemble.run_assembly(plan, runner=step)
            local.publish()
        boot = self.work / f"boot_{self.slot}.img"
        if executor._stock(boot.read_bytes()) != (self.backup / boot.name).read_bytes():
            raise ValueError("启动镜像与原厂备份不符")
        esp = self.work / "boot.fat"
        for directory in ("::/EFI/CAIHONG", "::/EFI/CAIHONG/backup"):
            if subprocess.run(["mdir", "-i", esp, directory], capture_output=True).returncode:
                _run("mmd", "-i", esp, directory)
        for item in self.backup.iterdir():
            if item.is_file():
                _run("mcopy", "-o", "-i", esp, item, "::/EFI/CAIHONG/backup/")
        self.hashes = {p.name: file_sha256(p) for p in (boot, esp)}
        self.assembled = True

    def _apply(self):
        if self.action != "restore" and not self.assembled:
            raise ValueError("请先完成组装")
        self.windows.close()
        self.disk.require_recovery()
        self._unlock()
        opts = dict(execute=True, work=self.work / "transaction", backup=self.backup,
                    keep_android_data=self.keep_android_data, erase_userdata=not self.keep_android_data)
        if self.action == "restore":
            executor.cmd_restore_android(self.disk, opts)
            self._record_stage("restore_committed")
            return
        esp = self.work / "boot.fat"
        boot_part = executor.slot_boot_partition(self.slot)
        boot = self.work / f"{boot_part}.img"
        if any(file_sha256(p) != self.hashes[p.name] for p in (esp, boot)):
            raise ValueError("待提交的启动镜像发生变化")
        if self.action == "upgrade":
            executor.cmd_update(self.disk, dict(opts, esp_image=esp, boot_image=boot, esp_preassembled=True))
            self._record_stage("upgrade_committed")
            return
        tx = executor._Transaction(self.disk, opts, "install", opts["work"])
        if tx.slot != self.slot:
            raise ValueError("事务期间活动槽位已改变")
        tx.start(self.after, self.backup, self.hashes)
        _, original = executor._verify_backup(self.disk, self.backup, self.device, self.before)
        guard = self.work / "guard.img"
        nvram_part = self.after.by_name("macos_nvram")
        boot_esp_part = self.after.by_name("unixnu-boot")
        atomic_write(guard, bytes(nvram_part.size_bytes))
        # 先把含完整原厂备份的启动卷落到目标范围，再发布指向该范围的 GPT。
        tx.step("write_boot_esp", lambda: _stage_partition(boot_esp_part, esp,
                                                          self.hashes[esp.name]))
        tx.step("init_nvram", lambda: _stage_partition(nvram_part, guard,
                                                       file_sha256(guard)))
        self._record_stage("esp_and_nvram_staged")
        tx.partition(self.after, on_gpt_written=lambda: self._record_stage("gpt_written"))
        self._record_stage("gpt_committed")
        if not self.keep_android_data:
            for name in ("userdata", "metadata"):
                def _do_erase(target_name=name):
                    self.disk.erase(target_name)
                    self._record_stage(f"{target_name}_erased")
                    if target_name == "metadata":
                        self.metadata_erased = True
                        tx.state.details["metadata_erased"] = True
                        tx.state.save(tx.work)
                tx.step("erase_" + name, _do_erase)
            if "erase_metadata" in tx.state.completed_steps:
                self.metadata_erased = True
        executor._preflight(
            self.info(allow_erased_metadata=self.metadata_erased),
            expected_slot=self.slot,
            allow_erased_metadata=self.metadata_erased,
        )
        if self.disk.read_gpt() != executor._raw(self.after):
            raise ValueError("提交启动镜像前 GPT 发生变化")
        tx.step(f"commit_{boot_part}", lambda: _commit_boot(self.disk, boot, self.hashes[boot.name],
                                                          self.backup / boot.name, original[boot.name],
                                                          slot=self.slot))
        self._record_stage("boot_committed")
        if hasattr(self.disk, "mark_boot_slot_successful"):
            tx.step(f"mark_{boot_part}_successful",
                    lambda: self.disk.mark_boot_slot_successful(self.slot))
            self._record_stage("boot_slot_marked")
        tx.finish()

    def _same_transaction_params(self, incoming: dict) -> bool:
        if not isinstance(incoming, dict) or self.params is None:
            return False
        ignore = {"host_utc"}
        left = {k: v for k, v in incoming.items() if k not in ignore}
        right = {k: v for k, v in self.params.items() if k not in ignore}
        return left == right

    def execute(self, verb, params):
        try:
            if verb == "lock-disk":
                self.close()
            elif verb == "unlock-disk":
                self._begin(params)
            elif verb == "wifi-setup" and not self.session:
                if (params.get("action") not in ACTIONS or params.get("confirmed") is not True
                        or params.get("serial") != self.info()["serial"]):
                    raise ValueError("未确认本机安装请求")
                wifi_config(params.get("wifi_ssid"), params.get("wifi_psk"),
                            security=params.get("wifi_security"))
                if _read(RUN / "setup-status") == "running":
                    raise RuntimeError("平板正在安装")
                # 内核参数启动的协调器等待 USB 交接。其余情况启动独立进程。
                if (RUN / "waiting").exists():
                    atomic_write(RUN / "setup.json", json.dumps(params).encode())
                    return {"started": True}
                with (RUN / "setup.log").open("ab") as log:
                    child = subprocess.Popen([sys.executable, __file__, "--stdin"], stdin=subprocess.PIPE,
                                             stdout=log, stderr=log, start_new_session=True)
                    child.stdin.write(json.dumps(params).encode())
                    child.stdin.close()
                return {"started": True}
            elif not self.session or not self._same_transaction_params(params):
                raise ValueError("事务参数不匹配")
            elif verb == "run-assemble" and not self.assembled:
                if params.get("host_utc") is not None:
                    self._set_reference_utc(params["host_utc"])
                    self.params["host_utc"] = params["host_utc"]
                self._assemble()
            elif verb == "run-apply":
                self._apply()
                self.close()
            else:
                raise ValueError("事务步骤无效")
            return {"ok": True}
        except Exception as exc:
            wrapped = self.wrap_failure(exc)
            self.close()
            if isinstance(wrapped, BaseException) and wrapped is not exc:
                raise wrapped from exc
            raise
        except BaseException:
            self.close()
            raise


def setup_wifi(params, *, runtime=None, runner=subprocess.run, connected=False, progress=None):
    runtime = runtime or TabletRuntime()
    proxy = params.get("proxy") or kernel_option("pad.http_proxy")
    action = params["action"]
    if action != "restore" and not connected:
        connect_wifi(params.get("wifi_ssid"), params.get("wifi_psk"),
                     security=params.get("wifi_security"), runner=runner)
    try:
        runtime.execute("unlock-disk", params)
        if action != "restore":
            downloads = {}
            total = None

            def release_progress(name, done, size):
                nonlocal total
                if size is None:
                    return
                if total is None:
                    manifest = json.loads((runtime.release / prebuilt.MANIFEST_NAME).read_bytes())
                    total = sum(entry["size"] for entry in manifest["archives"].values())
                    total += manifest.get("installer", {}).get("size", 0)
                downloads[name] = done
                progress(0, sum(downloads.values()), total)

            prebuilt.download_release(runtime.release, version=params["version"],
                                      release_base=params.get("release_base", prebuilt.DEFAULT_RELEASE_BASE),
                                      proxy=proxy, progress_cb=release_progress if progress else None)
            runtime.preflight_release_and_environment(check_boot_inputs=False)
            if progress:
                progress(1)

            def _prepare_before_roots():
                runtime.prepare_storage(check_boot_inputs=True)
                return runtime.cache

            fetch_kwargs = {}
            if action == "install":
                fetch_kwargs["before_roots"] = _prepare_before_roots
            try:
                if progress:
                    progress(2)
                    fetch_apple(params.get("ipsw"), runtime.cache, action, proxy,
                                progress=lambda done, total: progress(2, done, total),
                                **fetch_kwargs)
                    progress(3)
                else:
                    fetch_apple(params.get("ipsw"), runtime.cache, action, proxy, **fetch_kwargs)
            except TypeError:
                # 兼容测试中未声明 before_roots 参数的自定义 fetch_apple 桩函数
                runtime.prepare_storage()
                if progress:
                    fetch_apple(params.get("ipsw"), runtime.cache, action, proxy,
                                progress=lambda done, total: progress(2, done, total))
                    progress(3)
                else:
                    fetch_apple(params.get("ipsw"), runtime.cache, action, proxy)
            if action == "install" and runtime.cache.parent != INPUT:
                runtime.prepare_storage(check_boot_inputs=True)
            assemble_params = dict(params)
            live_utc = apple_inputs.latest_network_utc() or int(time.time())
            if live_utc >= device_firmware.EARLIEST_VALID_UTC:
                assemble_params["host_utc"] = live_utc
            runtime.execute("run-assemble", assemble_params)
        if progress:
            progress(4)
            if action == "restore":
                # 恢复完全离线，按三个原厂引导分区的实际回读量计进度。
                verified = {}
                total_bytes = sum((runtime.backup / name).stat().st_size
                                  for name in executor.slot_boot_files(runtime.slot))

                def readback(name, done):
                    verified[name] = done
                    progress(4, sum(verified.values()), total_bytes)

                runtime.disk.readback_progress = readback
        runtime.execute("run-apply", params)
    except Exception as exc:
        wrapped = runtime.wrap_failure(exc)
        if isinstance(wrapped, BaseException) and wrapped is not exc:
            raise wrapped from exc
        raise
    finally:
        if progress and action == "restore":
            runtime.disk.readback_progress = None
        runtime.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdin", action="store_true")
    parser.add_argument("--proxy")
    parser.add_argument("--wifi-ssid")
    parser.add_argument("--wifi-psk")
    parser.add_argument("--config", type=Path, default=RUN / "setup.json")
    args = parser.parse_args()
    if args.stdin:
        params = json.load(sys.stdin)
    elif args.config.is_file():
        params = json.loads(args.config.read_bytes())
    elif args.wifi_ssid or kernel_option("pad.wifi_ssid"):
        params = dict(action=kernel_option("pad.action") or "install",
                      confirmed=kernel_option("pad.apply") == "1",
                      erase_userdata=kernel_option("pad.erase_userdata") == "1",
                      wifi_ssid=kernel_option("pad.wifi_ssid"))
    else:
        marker = RUN / "waiting"
        marker.touch()
        try:
            while not args.config.is_file():
                time.sleep(0.25)
            params = json.loads(args.config.read_bytes())
            args.config.unlink()
        finally:
            marker.unlink(missing_ok=True)
    for key in ("proxy", "wifi_ssid", "wifi_psk"):
        if getattr(args, key):
            params[key] = getattr(args, key)
    params.setdefault("version", (ROOT / "VERSION").read_text().strip())
    params.setdefault("serial", device_info()["serial"])
    from installer.tablet_server import heartbeat
    done = threading.Event()

    def watch():
        while not done.wait(10):
            heartbeat()

    threading.Thread(target=watch, daemon=True).start()
    atomic_write(RUN / "setup-status", b"running\n")
    try:
        setup_wifi(params)
        atomic_write(RUN / "setup-status", b"complete\n")
    except Exception:
        atomic_write(RUN / "setup-status", b"failed\n")
        raise
    finally:
        done.set()


if __name__ == "__main__":
    main()
