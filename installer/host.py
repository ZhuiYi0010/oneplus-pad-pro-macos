# SPDX-License-Identifier: BSD-2-Clause-Patent
"""绑定单一 USB 序列号的 ADB、Recovery 与 Fastboot 传输。"""

import json
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import time
from uuid import uuid4

from scripts import pad_device_identity
from . import boot_guard, boot_slot
from .baseline import android_ota_snapshot_pending, inspect_android_ota_snapshot, normalize_slot
from .layout import GIB, SECTOR, START, region_sizes
from .state import file_sha256

DISK = "/dev/block/sda"
BY_NAME = "/dev/block/by-name/"
SWITCH = Path(__file__).resolve().parents[1] / "userland/boot-switch/android/pad-boot-switch.sh"


def root_command(su, command):
    if su is None:
        raise ValueError("需要 Android Shell Root 权限")
    return f"{su} -c {shlex.quote(command)}" if su else command


def detect_android_su(shell):
    # 空字符串表示当前 ADB 已是根用户。只用只读命令探测，避免重试有副作用的操作。
    for su in ("", "/debug_ramdisk/su", "su"):
        try:
            if shell(root_command(su, "id -u")) == "0":
                return su
        except (OSError, subprocess.SubprocessError):
            continue
    return None


_OTA_PROBE = r"""set -e
# inspect /metadata/ota/state and active Virtual A/B snapshot status
for dm in /sys/block/dm-*; do
    [ -d "$dm" ] || continue
    name=$(cat "$dm/dm/name")
    case "$name" in
        *cow*) holders=$(ls -1 "$dm/holders")
               if [ -n "$holders" ]; then printf 'cow:%s\n' "$name"; fi ;;
    esac
done
meta_root=""
temp_mnt=""
cleanup_ota_probe() {
    if [ -n "$temp_mnt" ]; then
        umount "$temp_mnt" >/dev/null 2>&1 || true
        rmdir "$temp_mnt" >/dev/null 2>&1 || true
    fi
}
trap cleanup_ota_probe EXIT
if [ ! -e /dev/block/by-name/metadata ]; then
    printf 'meta_err:metadata_missing\n'
else
    meta_dev=$(readlink -f /dev/block/by-name/metadata 2>/dev/null || true)
    if [ -z "$meta_dev" ] || [ ! -b "$meta_dev" ]; then
        printf 'meta_err:metadata_not_block\n'
    else
        mounted_src=$(awk '$2=="/metadata" {print $1; exit}' /proc/mounts 2>/dev/null || true)
        mounted_real=""
        if [ -n "$mounted_src" ]; then
            mounted_real=$(readlink -f "$mounted_src" 2>/dev/null || printf '%s' "$mounted_src")
        fi
        if [ "$mounted_real" = "$meta_dev" ] && [ -d /metadata ] && ls /metadata >/dev/null 2>&1; then
            meta_root="/metadata"
        else
            temp_mnt=$(mktemp -d /dev/caihong-meta.XXXXXX 2>/dev/null || mktemp -d 2>/dev/null || true)
            if [ -n "$temp_mnt" ] && (mount -t ext4 -o ro,noload "$meta_dev" "$temp_mnt" >/dev/null 2>&1 || mount -t f2fs -o ro,norecovery "$meta_dev" "$temp_mnt" >/dev/null 2>&1); then
                if ls "$temp_mnt" >/dev/null 2>&1; then
                    meta_root="$temp_mnt"
                else
                    printf 'meta_err:metadata_unreadable\n'
                fi
            else
                printf 'meta_err:metadata_unmounted\n'
            fi
        fi
    fi
fi
emit_ota_file() {
    tag="$1"
    target="$2"
    if [ ! -e "$target" ] && [ ! -L "$target" ]; then
        printf '%s:absent\n' "$tag"
        return 0
    fi
    if [ -L "$target" ] || [ ! -f "$target" ] || [ ! -r "$target" ]; then
        printf 'meta_err:%s_unreadable\n' "$tag"
        return 0
    fi
    tmp_buf=$(mktemp /dev/caihong-ota.XXXXXX 2>/dev/null || mktemp 2>/dev/null || true)
    if [ -z "$tmp_buf" ]; then
        printf 'meta_err:%s_tmp_failed\n' "$tag"
        return 0
    fi
    if ! dd if="$target" of="$tmp_buf" bs=4097 count=1 >/dev/null 2>&1; then
        rm -f "$tmp_buf"
        printf 'meta_err:%s_read_failed\n' "$tag"
        return 0
    fi
    byte_len=$(wc -c <"$tmp_buf" | tr -d ' \t\r\n')
    if [ -z "$byte_len" ]; then
        rm -f "$tmp_buf"
        printf 'meta_err:%s_stat_failed\n' "$tag"
        return 0
    fi
    if [ "$byte_len" -gt 4096 ]; then
        rm -f "$tmp_buf"
        printf 'meta_err:%s_truncated\n' "$tag"
        return 0
    fi
    if [ "$byte_len" -eq 0 ]; then
        rm -f "$tmp_buf"
        printf '%s:empty\n' "$tag"
        return 0
    fi
    hex_payload=$(od -An -tx1 -v "$tmp_buf" 2>/dev/null | tr -d ' \t\r\n' || true)
    rm -f "$tmp_buf"
    if [ -z "$hex_payload" ]; then
        printf 'meta_err:%s_encode_failed\n' "$tag"
        return 0
    fi
    printf '%s:ok:%s:%s\n' "$tag" "$byte_len" "$hex_payload"
}
if [ -n "$meta_root" ]; then
    if [ -L "$meta_root/ota" ] || { [ -e "$meta_root/ota" ] && [ ! -d "$meta_root/ota" ]; }; then
        printf 'meta_err:ota_not_dir\n'
    elif [ -d "$meta_root/ota" ]; then
        if [ -L "$meta_root/ota/snapshots" ] || { [ -e "$meta_root/ota/snapshots" ] && [ ! -d "$meta_root/ota/snapshots" ]; }; then
            printf 'meta_err:snapshots_not_dir\n'
        elif [ -d "$meta_root/ota/snapshots" ]; then
            if ! ls "$meta_root/ota/snapshots" >/dev/null 2>&1; then
                printf 'meta_err:snapshots_unreadable\n'
            else
                for file in "$meta_root"/ota/snapshots/*; do
                    [ -e "$file" ] || [ -L "$file" ] || continue
                    printf 'file:%s\n' "$(basename "$file")"
                done
            fi
        fi
        emit_ota_file merge_state "$meta_root/ota/merge_state"
        emit_ota_file state "$meta_root/ota/state"
    else
        printf 'merge_state:absent\nstate:absent\n'
    fi
fi
printf 'probe_done:1\n'"""


def _decode_ota_field(raw_text: str) -> tuple[bytes, bool]:
    text = raw_text.strip()
    if text in ("absent", "empty"):
        return b"", False
    if text.startswith("ok:"):
        parts = text.split(":", 2)
        if len(parts) != 3 or not parts[1].isdecimal():
            return b"", True
        expected_len = int(parts[1])
        if not 0 < expected_len <= 4096:
            return b"", True
        try:
            decoded = bytes.fromhex(parts[2].strip())
        except ValueError:
            return b"", True
        if len(decoded) != expected_len:
            return b"", True
        return decoded, False
    # 兼容旧版探测桩格式，但将模糊空输出或无字节计数的裸空 hex 标记为未证实读取，防止掩盖探测失败
    if not text:
        return b"", True
    if text.startswith("hex:"):
        hex_body = text[4:].strip()
        if not hex_body:
            return b"", True
        try:
            return bytes.fromhex(hex_body), False
        except ValueError:
            return b"", True
    return raw_text.encode("utf-8", errors="surrogateescape"), False


def inspect_android_ota(props, shell, su) -> tuple[bool, bool]:
    """三态查询运行态 Android / Recovery 的 OTA 快照状态，返回 (pending, unknown)。"""
    prop_pending, _ = inspect_android_ota_snapshot(props, "")
    if su is None or prop_pending:
        return prop_pending, False
    try:
        report = shell(root_command(su, _OTA_PROBE))
    except (OSError, subprocess.SubprocessError):
        return False, True
    lines = [line.strip() for line in report.splitlines() if line.strip()]
    has_done = "probe_done:1" in lines
    has_legacy_marker = any(line.startswith("state:") for line in lines)
    if not has_done and not has_legacy_marker:
        return False, True
    meta_err = any(line.startswith("meta_err:") for line in lines)
    state_bytes = b""
    saw_state = False
    merge_bytes = b""
    for line in lines:
        if line.startswith("state:"):
            saw_state = True
            tail = line[6:].split("meta_err:", 1)[0]
            if "meta_err:" in line[6:]:
                meta_err = True
            decoded, bad = _decode_ota_field(tail)
            if bad:
                meta_err = True
            else:
                state_bytes = decoded
        elif line.startswith("merge_state:"):
            decoded, bad = _decode_ota_field(line[12:])
            if bad:
                meta_err = True
            else:
                merge_bytes = decoded
        elif line.startswith("merge_hex:"):
            decoded, bad = _decode_ota_field("hex:" + line[10:])
            if bad:
                meta_err = True
            else:
                merge_bytes = decoded
    if not saw_state and not meta_err:
        meta_err = True
    return inspect_android_ota_snapshot(
        props,
        "",
        root_verified=True,
        ota_state_bytes=state_bytes,
        merge_state_bytes=merge_bytes,
        active_cow_entries=[s[4:] for s in lines if s.startswith("cow:")],
        snapshot_files=[s[5:] for s in lines if s.startswith("file:")],
        metadata_unreadable=meta_err,
    )


def query_android_ota(props, shell, su):
    pending, unknown = inspect_android_ota(props, shell, su)
    if unknown:
        raise ValueError("无法核实 Android OTA 快照状态")
    return pending


def _integer(text):
    return int(text, 16 if text.startswith("0x") else 10) if re.fullmatch(r"(0x[0-9a-fA-F]+|[0-9]+)", text) else None


def parse_fastboot_ram_gib(raw_text: str | None) -> int | float | None:
    """解析不同版本 Bootloader 返回的 ram-size（兼容 GiB/MiB/KiB/Bytes 带单位及裸 MiB/字节数值）。"""
    if not raw_text:
        return None
    cleaned = str(raw_text).strip()
    if not cleaned:
        return None
    match = re.fullmatch(r"(0x[0-9a-fA-F]+|[0-9]+)\s*([A-Za-z]*)", cleaned)
    if not match:
        return None
    num_text, unit_raw = match[1], match[2].lower()
    val = int(num_text, 16 if num_text.lower().startswith("0x") else 10)
    if val <= 0:
        return None
    if unit_raw in ("g", "gb", "gib"):
        ram_bytes = val * GIB
    elif unit_raw in ("m", "mb", "mib"):
        ram_bytes = val << 20
    elif unit_raw in ("k", "kb", "kib"):
        ram_bytes = val << 10
    elif unit_raw in ("b", "byte", "bytes"):
        ram_bytes = val
    elif unit_raw == "":
        if val <= 128:
            ram_bytes = val * GIB
        elif 1024 <= val <= 131072:
            ram_bytes = val << 20
        elif (1 << 20) <= val < GIB:
            ram_bytes = val << 10
        else:
            ram_bytes = val
    else:
        return None
    return next((n for n in (8, 12, 16, 24) if n * GIB >= ram_bytes > (n - 2) * GIB), ram_bytes / GIB)


def _fat32(path):
    with path.open("rb") as stream:
        boot = stream.read(512)
    if (path.stat().st_size != GIB or boot[510:512] != b"\x55\xaa"
            or boot[82:90] != b"FAT32   " or struct.unpack_from("<H", boot, 11)[0] != SECTOR
            or struct.unpack_from("<I", boot, 32)[0] * SECTOR != GIB):
        raise ValueError("需要 1 GiB、4 KiB 扇区的 FAT32 ESP")


def prepare_esp(source, output, *, previous=None, backup=None):
    """仅修改主机副本，mtools 失败时不发布镜像。"""
    from .executor import GPT_FILES, manifest_slot, slot_boot_files

    _fat32(source)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        tmp = Path(folder)
        image = tmp / "new.img"
        shutil.copyfile(source, image)

        def tool(name, *args, volume=image, check=True):
            return subprocess.run([name, "-i", str(volume), *args], check=check,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE).returncode

        def mkdir(directory):
            if tool("mdir", directory, check=False):
                tool("mmd", directory)

        tool("mdir", "::/EFI")
        if previous:
            _fat32(previous)
            tool("mcopy", "-s", "::/EFI", tmp, volume=previous)
            efi = tmp / "EFI"
            for item in efi.iterdir():
                if item.name.upper() == "PREV":
                    shutil.rmtree(item)
                if item.name.upper() == "CAIHONG":
                    for entry in item.iterdir():
                        if entry.name.lower() == "backup":
                            # 原厂镜像只保存一份，避免把整套备份再复制进 EFI/PREV。
                            backup = entry.rename(tmp / "backup")
            if not tool("mdir", "::/EFI/PREV", check=False):
                tool("mdeltree", "::/EFI/PREV")
            tool("mcopy", "-s", efi, "::/EFI/PREV")
        if backup:
            mkdir("::/EFI/CAIHONG")
            mkdir("::/EFI/CAIHONG/backup")
            manifest = json.loads((backup / "manifest.json").read_bytes())
            for name in ("manifest.json", *GPT_FILES, *slot_boot_files(manifest_slot(manifest))):
                if (backup / name).is_file():
                    tool("mcopy", "-o", backup / name, "::/EFI/CAIHONG/backup/")
        image.replace(output)


class HostTransport:
    def __init__(self, serial=None, f2fs_shrink=None):
        resolve = pad_device_identity.resolve_serial
        try:
            self.serial = resolve("adb", explicit=serial)
        except (RuntimeError, FileNotFoundError) as exc:
            if isinstance(exc, RuntimeError) and not str(exc).startswith("no adb USB"):
                raise
            self.serial = resolve("fastboot", explicit=serial)
        self.helper = f2fs_shrink
        self.mode = None
        self.active_slot = None
        self.root = False
        self.su = None
        self.total = 0

    def _run(self, tool, *args, **kwargs):
        kwargs.setdefault("timeout", 30)
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("check", True)
        return subprocess.run([tool, "-s", self.serial, *args], stderr=subprocess.PIPE, **kwargs)

    def _adb(self, *args, **kwargs):
        return self._run("adb", *args, **kwargs).stdout

    def _shell(self, command, *, root=True, **kwargs):
        if root and not self.root:
            if self.su is None:
                self.su = detect_android_su(lambda cmd: self._text(cmd, root=False))
            command = root_command(self.su, command)
        return self._adb("shell", "-T", command, **kwargs)

    def _text(self, command, **kwargs):
        return self._shell(command, **kwargs).decode().strip()

    def _fastboot_state(self):
        result = self._run("fastboot", "getvar", "all", timeout=10)
        text = (result.stderr + result.stdout).decode(errors="replace")
        fields = dict(re.findall(r"(?m)^(?:\(bootloader\)\s*)?([\w-]+(?::[\w-]+)?):[ \t]*([^\r\n]+)", text))
        sizes = {k.split(":")[1]: _integer(v) for k, v in fields.items() if k.startswith("partition-size:")}
        layout = None
        if sizes.get("unixnu-boot") == GIB and sizes.get("unixnu-root") == 17 * GIB and (
                sizes.get("unixnu-data") or 0) >= 32 * GIB:
            layout = "installed_v2" if sizes.get("macos_nvram") == 8 << 20 else "installed_legacy"
        elif sizes.get("userdata") and not any(k.startswith("unixnu-") for k in sizes):
            layout = "stock"
        self.mode = "fastboot"
        raw_slot = fields.get("current-slot", "")
        self.active_slot = raw_slot.strip().lower().removeprefix("_") if raw_slot else None
        raw_ram = fields.get("ram-size", "")
        ram_bytes = _integer(raw_ram)
        ram_gib = parse_fastboot_ram_gib(raw_ram)
        return dict(serial=self.serial, mode=self.mode, model=fields.get("model") or fields.get("product"),
                    ram_bytes=ram_bytes, ram_gib=ram_gib, layout=layout,
                    storage_bytes=_integer(fields.get("storage-size", "")),
                    current_slot=self.active_slot, unlocked=fields.get("unlocked") == "yes",
                    rollback_index=_integer(fields.get("rollback-index", "")),
                    security_patch=fields.get("security-patch"), os_version=fields.get("os-version"))

    def fetch_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "guard.img"
            result = self._run("fastboot", "fetch", "macos_nvram", str(target), check=False)
            if result.returncode or not target.exists() or target.stat().st_size != 8 << 20:
                return None
            return vars(boot_guard.load(target.read_bytes()))

    def rollback_index(self):
        if self.mode == "fastboot":
            return None
        text = self._text("avbctl get-rollback-index 0", check=False)
        match = re.fullmatch(r"(?:Rollback Index \(0\) is )?([0-9]+)", text, re.I)
        return int(match[1]) if match else None

    def query(self):
        try:
            self.mode = self._adb("get-state", timeout=8).decode().strip()
        except (FileNotFoundError, subprocess.CalledProcessError):
            return self._fastboot_state()
        props = dict(re.findall(r"(?m)^\[([^]]+)\]: \[([^\r\n]*)\]", self._text("getprop", root=False)))
        if props.get("ro.bootmode") == "recovery":
            self.mode = "recovery"

        def shell(command):
            return self._text(command, root=False)

        self.su = detect_android_su(shell)
        self.root = self.su == ""
        model = props.get("ro.product.model") or props.get("ro.product.vendor.model")
        slot_suffix = props.get("ro.boot.slot_suffix", "").strip().lower().removeprefix("_")
        slot_plain = props.get("ro.boot.slot", "").strip().lower().removeprefix("_")
        if slot_suffix and slot_plain and slot_suffix != slot_plain:
            slot = ""
        else:
            slot = slot_suffix or slot_plain
        pending, ota_unknown = inspect_android_ota(props, shell, self.su)
        ram = int(self._text("awk '/^MemTotal:/{print $2}' /proc/meminfo", root=False)) << 10
        # MemTotal 已扣除保留内存，优先读取标称值。
        nominal = _integer(props.get("ro.boot.ram_size", ""))
        gib = nominal if nominal in (8, 12, 16, 24) else next(
            (n for n in (8, 12, 16, 24) if n * GIB >= ram > (n-2)*GIB), ram / GIB)
        battery = _integer(self._text("cat /sys/class/power_supply/battery/capacity", root=False, check=False))
        status = self._text("cat /sys/class/power_supply/battery/status", root=False, check=False)
        sector = _integer(self._text("cat /sys/class/block/sda/queue/logical_block_size", root=False, check=False))
        blocks = _integer(self._text("cat /sys/class/block/sda/size", root=False, check=False))
        if not sector or not blocks:
            sector = int(self._text(f"blockdev --getss {DISK}"))
            blocks = int(self._text(f"blockdev --getsz {DISK}"))
        self.total = blocks * 512 // sector
        self.active_slot = slot
        return dict(mode=self.mode, serial=self.serial, model=model, ram_gib=gib, ram_bytes=ram,
                    storage_bytes=blocks*512, total_sectors=self.total, sector_size=sector,
                    ota_snapshot_pending=pending,
                    ota_snapshot_unknown=ota_unknown,
                    current_slot=slot, unlocked=props.get("ro.boot.flash.locked") == "0"
                    or (not props.get("ro.boot.flash.locked") and props.get("ro.boot.vbmeta.device_state") == "unlocked"),
                    battery_percent=battery, charging=status in ("Charging", "Full"),
                    android_api=_integer(props.get("ro.build.version.sdk", "")),
                    os_version=props.get("ro.build.version.release"),
                    security_patch=props.get("ro.build.version.security_patch"),
                    rollback_index=_integer(props.get("ro.boot.rollback_index", "")))

    def require_recovery(self):
        if (self.mode != "recovery" or not self.root or self._text("getprop ro.bootmode") != "recovery"
                or self._text("getprop sys.boot_completed") == "1"):
            raise RuntimeError("请进入已解锁的 A 槽或 B 槽 root Recovery")
        raw_suffix = self._text("getprop ro.boot.slot_suffix").strip().lower().removeprefix("_")
        if raw_suffix in ("a", "b"):
            live_slot = raw_suffix
        else:
            raw_plain = self._text("getprop ro.boot.slot", check=False).strip().lower().removeprefix("_")
            if raw_plain not in ("a", "b"):
                raise RuntimeError("Recovery 活动槽位无效或已改变")
            live_slot = raw_plain
        if self.active_slot is not None and live_slot != self.active_slot:
            raise RuntimeError("Recovery 活动槽位无效或已改变")
        self.active_slot = live_slot
        if (int(self._text(f"blockdev --getss {DISK}")) != SECTOR
                or int(self._text(f"blockdev --getsize64 {DISK}")) != self.total * SECTOR):
            raise RuntimeError("UFS 容量或扇区大小变化")

    def _region(self, start, count):
        return self._shell(f"dd if={DISK} bs=4096 skip={start} count={count} status=none")

    def read_gpt(self):
        a, b = region_sizes(self._region(1, 1))
        return self._region(0, a), self._region(self.total-b, b)

    def write_gpt(self, primary, backup):
        self.require_recovery()
        if self._text("awk '$2==\"/data\" {print $1}' /proc/mounts"):
            self._shell("sync && umount /data")
        for start, data in ((self.total-len(backup)//SECTOR, backup), (0, primary)):
            self._shell(f"dd of={DISK} bs=4096 seek={start} conv=notrunc,fsync status=none", input=data)
            if self._region(start, len(data)//SECTOR) != data:
                raise RuntimeError("GPT 回读失败，请保留 Recovery")

    def refresh(self, gpt):
        u_idx = gpt.userdata_index
        if self._text("blockdev --getsize64 " + BY_NAME + "userdata", check=False) != str(
                gpt.userdata.size_bytes):
            self._adb("reboot", "recovery")
            self._wait_recovery()
        for index, p in gpt.partitions.items():
            if index < u_idx:
                continue
            node = BY_NAME + p.name
            if (self._text("readlink -f " + node) != DISK + str(index)
                    or self.partition_size(p.name) != p.size_bytes
                    or int(self._text(f"cat /sys/class/block/sda{index}/start")) != p.first_lba * 8):
                raise RuntimeError(f"{p.name} 映射未刷新，请重新进入 Recovery")

    def partition_size(self, name):
        return int(self._text("blockdev --getsize64 " + BY_NAME + name))

    def read_partition(self, name):
        if self.partition_size(name) > 256 << 20:
            raise ValueError("分区超出内存读取限制")
        return self._shell(f"dd if={BY_NAME}{name} bs=1M status=none", timeout=180)

    def dump_esp(self, path):
        with path.open("wb") as stream:
            self._shell(f"dd if={BY_NAME}unixnu-boot bs=4M status=none", stdout=stream, timeout=600)
        if self.digest("unixnu-boot", GIB) != file_sha256(path):
            raise RuntimeError("原 ESP 读取校验失败")

    def _check_target(self, name):
        from .executor import ALL_BOOT_PARTITIONS

        if name not in {"userdata", "metadata", *ALL_BOOT_PARTITIONS,
                        "unixnu-root", "unixnu-data", "unixnu-boot", "macos_nvram"}:
            raise ValueError("写入目标不在许可范围")
        path = self._text("readlink -f " + BY_NAME + name)
        if not re.fullmatch(r"/dev/block/sd[a-z][1-9][0-9]*", path):
            raise RuntimeError("分区节点无效")
        labels = self._text(f"cat /sys/class/block/{Path(path).name}/uevent").splitlines()
        lun0_only = name in {"userdata", "unixnu-boot", "macos_nvram", "unixnu-root", "unixnu-data"}
        if f"PARTNAME={name}" not in labels or (lun0_only and not path.startswith(DISK)):
            raise RuntimeError(f"{name} 分区映射不符")
        return path

    def write_partition(self, name, path):
        self.require_recovery()
        if name in ("userdata", "metadata"):
            raise ValueError("禁止直接写入 Android 数据分区")
        node = self._check_target(name)
        with path.open("rb") as stream:
            self._shell(f"dd of={node} bs=4M conv=notrunc,fsync status=none",
                        stdin=stream, timeout=14400)

    def digest(self, name, size):
        return self._text(f"set -o pipefail; dd if={BY_NAME}{name} bs=4M iflag=count_bytes "
                          f"count={size} status=none | sha256sum", timeout=7200).split()[0]

    def erase(self, name):
        self.require_recovery()
        if name not in ("userdata", "metadata"):
            raise ValueError("禁止清除该分区")
        mount = "/data" if name == "userdata" else "/metadata"
        node = self._check_target(name)
        self._text(f"set -e; if grep -q ' {mount} ' /proc/mounts; then umount {mount}; fi; "
                   f"dev=$(readlink -f {node}); test -b \"$dev\"; "
                   'test -z "$(ls /sys/class/block/$(basename "$dev")/holders)"; '
                   'blkdiscard "$dev"; sync', timeout=900)

    def shrink(self, old_size, new_size):
        self.require_recovery()
        raw = self._check_target("userdata")
        raw_name = Path(raw).name
        start_sectors = int(self._text(f"cat /sys/class/block/{raw_name}/start"))
        if start_sectors <= 0 or start_sectors % 8:
            raise RuntimeError("userdata 起始扇区对齐异常")
        tool = "f2fs-shrink"
        if self.helper:
            tool = "/tmp/f2fs-shrink-" + uuid4().hex
            self._adb("push", str(self.helper), tool)
            if self._text("sha256sum " + tool).split()[0] != file_sha256(self.helper):
                raise RuntimeError("缩容工具摘要不符")
            self._shell("chmod 700 " + tool)
        probe = json.loads(self._text(f"{tool} probe {raw}"))
        blocks = int(probe["blocks"])
        limit = new_size // SECTOR
        if probe["partition_bytes"] != old_size or limit >= old_size // SECTOR:
            raise RuntimeError("F2FS 原始容量不符")
        expected = blocks - max(0, (blocks-limit + 511)//512)*512
        self._shell(f"{tool} shrink {raw} {old_size} {blocks} {limit}", timeout=7200)
        self._shell("sync && umount /data")
        self._shell(f"{tool} offline {raw} {old_size} {expected} {limit} "
                    + shlex.quote(probe["mapped"]))

    def _wait_recovery(self):
        time.sleep(3)
        self._adb("wait-for-recovery", timeout=600)
        old_total, old_slot = self.total, self.active_slot
        device = self.query()
        if old_slot != device["current_slot"]:
            raise RuntimeError("重新连接后的活动槽位已改变")
        if not device["unlocked"] or self.total != old_total:
            raise RuntimeError("重新连接后的设备状态变化")
        self.require_recovery()

    def trial_boot(self, image):
        before = boot_guard.load(self.read_partition("macos_nvram"))
        self._adb("reboot", "bootloader")
        self._run("fastboot", "boot", str(image), timeout=150)
        print(f"试启动后请等待桌面加载，再返回 {self.active_slot.upper()} 槽 Recovery 读取启动计数。", flush=True)
        self._wait_recovery()
        return boot_guard.confirmed_trial(self.read_partition("macos_nvram"), before)

    def switch(self, target, no_reboot):
        command = "sh -s -- next " + target + (" --no-reboot" if no_reboot else "")
        self._shell(command, input=SWITCH.read_bytes().replace(b"\r\n", b"\n"))

    def mark_boot_slot_successful(self, slot: str, *, backup_dir: Path | None = None) -> bool:
        self.require_recovery()
        norm_slot = normalize_slot(slot)
        boot_name = f"boot_{norm_slot}"
        node = self._check_target(boot_name)
        part_dev = Path(node).name
        m = re.fullmatch(r"(sd[a-z]+)(\d+)", part_dev)
        if not m:
            print(f"WARNING: 跳过 {boot_name} 启动成功标记（非标准 UFS 分区节点 {node}）", flush=True)
            return False
        parent_name, fallback_partn = m[1], int(m[2])
        parent_dev = f"/dev/block/{parent_name}"

        class _AdbSectorDisk:
            def __init__(self, host_tx, dev_path: str, sector_bytes: int):
                self.tx = host_tx
                self.dev = dev_path
                self.sector = sector_bytes

            def read(self, lba: int, count: int) -> bytes:
                data = self.tx._shell(
                    f"dd if={self.dev} bs={self.sector} skip={lba} count={count} status=none"
                )
                if len(data) != count * self.sector:
                    raise ValueError(f"远端扇区 {lba} 读取不完整")
                return data

            def write(self, lba: int, data: bytes) -> None:
                if not data or len(data) % self.sector != 0:
                    raise ValueError("远端扇区写入长度未对齐")
                count = len(data) // self.sector
                self.tx._shell(
                    f"dd of={self.dev} bs={self.sector} seek={lba} count={count} conv=notrunc,fsync status=none",
                    input=data,
                )

            def flush(self) -> None:
                self.tx._shell("sync")

        try:
            uevent = dict(
                line.split("=", 1)
                for line in self._text(f"cat /sys/class/block/{part_dev}/uevent").splitlines()
                if "=" in line
            )
            part_num = int(uevent.get("PARTN") or fallback_partn)
            sector = int(self._text(f"cat /sys/class/block/{parent_name}/queue/logical_block_size"))
            start_512 = int(self._text(f"cat /sys/class/block/{part_dev}/start"))
            size_512 = int(self._text(f"cat /sys/class/block/{part_dev}/size"))
            if start_512 <= 0 or size_512 <= 0 or (start_512 * 512) % sector or (size_512 * 512) % sector:
                raise ValueError(f"{part_dev} 扇区边界未按 {sector} 对齐")
            first_lba = (start_512 * 512) // sector
            last_lba = first_lba + (size_512 * 512) // sector - 1

            def _save_host_backup(copies):
                if backup_dir is None:
                    return
                dst = Path(backup_dir) / "boot-lun-gpt"
                dst.mkdir(parents=True, exist_ok=True)
                for lba, blob in (run for copy in copies for run in copy.runs()):
                    p = dst / f"sector-{lba}.bin"
                    p.write_bytes(blob)
                    if p.read_bytes() != blob:
                        raise ValueError(f"主机端 GPT 扇区备份 {p.name} 校验失败")

            remote_disk = _AdbSectorDisk(self, parent_dev, sector)
            return boot_slot.mark_boot_slot(
                remote_disk,
                slot=norm_slot,
                expected_part=(part_num, first_lba, last_lba),
                backup_cb=_save_host_backup,
            )
        except boot_slot.BootSlotDamagedError:
            raise
        except Exception as exc:
            print(f"WARNING: 未能将 {boot_name} 标记为启动成功（{exc}）；安装已完成，若连续启动 7 次后停在 Fastboot，"
                  f"请运行 fastboot --set-active={norm_slot} && fastboot reboot", flush=True)
            return False
