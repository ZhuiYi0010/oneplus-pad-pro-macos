# SPDX-License-Identifier: BSD-2-Clause-Patent
"""只读探测 Android 数据卷，在离线状态下校验并缩小 F2FS。"""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess

from . import layout

F2FS_MAGIC = 0xF2F52010
F2FS_SUPER_OFFSET = 1024
F2FS_SUPER_BACKUP_OFFSET = 4096 + 1024
F2FS_BLOCK_SIZE = 4096
ALIGN_8M = 8 << 20
MIN_ANDROID_BYTES = 24 << 30
MIN_HEADROOM_BYTES = 4 << 30
_MOUNTINFO = Path("/proc/self/mountinfo")
_LOCKED = ("Android userdata 已启用元数据加密且当前未解锁，为保护原厂数据已拒绝修改分区；"
           "请在已解锁 Recovery 缩容或显式选择清空模式")


class F2fsShrinkError(RuntimeError):
    """无法安全缩容。"""


class F2fsMetadataLockedError(F2fsShrinkError):
    """没有可读的明文超级块。"""


@dataclass(frozen=True)
class F2fsVolumeInfo:
    device: str
    block_size: int
    block_count: int
    total_bytes: int
    used_bytes: int
    user_block_count: int
    valid_block_count: int
    segment_count_main: int
    mapped_dm: str | None = None


@dataclass(frozen=True)
class AndroidSpaceBounds:
    min_android_bytes: int
    max_android_bytes: int
    default_android_bytes: int
    used_bytes: int
    total_disk_bytes: int
    macos_overhead_bytes: int


def parse_f2fs_superblock(raw: bytes) -> dict:
    fields = ("magic", "major_ver", "minor_ver", "log_sectorsize", "log_sectors_per_block",
              "log_blocksize", "log_blocks_per_seg", "segs_per_sec", "secs_per_zone",
              "block_count", "section_count", "segment_count", "segment_count_ckpt",
              "segment_count_sit", "segment_count_nat", "segment_count_ssa",
              "segment_count_main", "cp_blkaddr")
    # 跳过 checksum_offset 和 segment0_blkaddr。
    header = struct.Struct("<IHH6I4xQ7I4xI")
    found = False
    for offset in (F2FS_SUPER_OFFSET, F2FS_SUPER_BACKUP_OFFSET):
        if raw[offset:offset + 4] != struct.pack("<I", F2FS_MAGIC):
            continue
        found = True
        if len(raw) >= offset + header.size:
            sb = dict(zip(fields, header.unpack_from(raw, offset), strict=True))
            if sb["log_blocksize"] == 12:
                return sb
    if found:
        raise F2fsShrinkError("F2FS 超级块截断或块大小不是 4096 字节")
    raise F2fsMetadataLockedError(_LOCKED)


def _dm_devices(device):
    """只查找由本分区单独支撑的映射，避免误用其他磁盘的明文卷。"""
    if not device.is_block_device():
        return
    name = device.resolve().name
    for holder in (Path("/sys/class/block") / name / "holders").glob("dm-*"):
        if {p.name for p in (holder / "slaves").iterdir()} != {name}:
            continue
        for folder in (Path("/dev"), Path("/dev/block")):
            path = folder / holder.name
            if path.is_block_device():
                yield path
                break
        else:
            path = Path("/dev/mapper") / (holder / "dm/name").read_text().strip()
            if path.is_block_device():
                yield path


def _require_unmounted(devices, mountinfo_path):
    paths = {p.resolve() for p in devices}
    numbers = set()
    for path in paths:
        if path.is_block_device():
            dev = path.stat().st_rdev
            numbers.add(f"{os.major(dev)}:{os.minor(dev)}")
    try:
        rows = Path(mountinfo_path).read_text(errors="surrogateescape").splitlines()
    except OSError as exc:
        if not numbers and os.name == "nt" and Path(mountinfo_path) == _MOUNTINFO:
            return
        raise F2fsShrinkError("无法核对挂载状态") from exc
    for row in rows:
        before, _, after = row.partition(" - ")
        fields, fs = before.split(), after.split()
        if len(fields) < 3 or len(fs) < 2:
            raise F2fsShrinkError("挂载信息格式无效")
        source = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fs[1])
        if fields[2] in numbers or Path(source).resolve() in paths:
            raise F2fsShrinkError("Android 数据卷或其映射已挂载，请先卸载")


def _checkpoint(stream, sb):
    first = sb["cp_blkaddr"]
    shift = sb["log_blocks_per_seg"]
    if first < 2 or not 0 < shift < 32:
        return None
    latest = None
    for block in (first, first + (1 << shift)):
        if block >= sb["block_count"]:
            continue
        try:
            stream.seek(block * F2FS_BLOCK_SIZE)
            raw = stream.read(F2FS_BLOCK_SIZE)
        except OSError:
            continue
        if len(raw) < 24:
            continue
        version, user, valid = struct.unpack_from("<QQQ", raw)
        if not user or not valid <= user <= sb["block_count"]:
            continue
        # 检查点版本为可回绕的无符号 64 位数。
        if latest is None or 0 < (version - latest[0]) % (1 << 64) < (1 << 63):
            latest = version, user, valid
    return latest[1:] if latest else None


def _dump_counts(device, blocks, runner):
    if not shutil.which("dump.f2fs"):
        return None
    try:
        result = runner(["dump.f2fs", "-d", "1", str(device)], stdin=subprocess.DEVNULL,
                        capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    counts = {}
    # 上游 DISP_u64 输出 [0x     abc : 2748]，部分版本直接输出键值对。
    for key, value in re.findall(r"\b(user_block_count|valid_block_count)\s*"
                                 r"(?:\[0x\s*[\da-fA-F]+\s*:|[:=])\s*(0x[\da-fA-F]+|\d+)", output):
        counts[key] = int(value, 16 if value.startswith("0x") else 10)
    user = counts.get("user_block_count", blocks)
    valid = counts.get("valid_block_count", -1)
    if user and 0 <= valid <= user <= blocks:
        return user, valid


def probe_f2fs_volume(device_path, *, runner=subprocess.run, dm_candidates=None,
                      mountinfo_path=_MOUNTINFO) -> F2fsVolumeInfo:
    info, _ = _probe(device_path, runner, dm_candidates, mountinfo_path)
    return info


def _probe(device_path, runner, dm_candidates, mountinfo_path):
    device = Path(device_path)
    candidates = list(_dm_devices(device)) if dm_candidates is None else list(map(Path, dm_candidates))
    _require_unmounted([device, *candidates], mountinfo_path)
    for path in (device, *candidates):
        try:
            with path.open("rb") as stream:
                sb = parse_f2fs_superblock(stream.read(64 << 10))
                counts = _checkpoint(stream, sb)
        except F2fsMetadataLockedError:
            continue
        except OSError as exc:
            if path != device:
                continue
            raise F2fsShrinkError("无法读取 Android 数据卷") from exc
        blocks = sb["block_count"]
        if not blocks:
            raise F2fsShrinkError("F2FS 卷容量无效")
        # 无可信计数时按全满处理，绝不将未知空间算作可释放空间。
        user, valid = counts or _dump_counts(path, blocks, runner) or (blocks, blocks)
        info = F2fsVolumeInfo(str(device), F2FS_BLOCK_SIZE, blocks, blocks * F2FS_BLOCK_SIZE,
                              valid * F2FS_BLOCK_SIZE, user, valid, sb["segment_count_main"],
                              str(path) if path != device else None)
        return info, sb
    raise F2fsMetadataLockedError(_LOCKED)


def _minimum(used):
    return max(MIN_ANDROID_BYTES, used + max(MIN_HEADROOM_BYTES, used // 10))


def _target_sectors(info, sb, target_bytes):
    if not _minimum(info.used_bytes) <= target_bytes <= info.total_bytes:
        raise F2fsShrinkError("目标容量超过当前卷容量或未保留足够的 Android 可用空间")
    shift = sb["log_sectorsize"]
    if not 9 <= shift <= 12 or shift + sb["log_sectors_per_block"] != 12:
        raise F2fsShrinkError("F2FS 逻辑扇区大小无效")
    return target_bytes // (1 << shift)


def _check_device_sector_size(device, sb):
    # resize.f2fs 对块设备使用 BLKSSZGET，单位不一致会导致目标容量成倍偏差。
    if not Path(device).is_block_device():
        return
    import fcntl
    try:
        with Path(device).open("rb") as stream:
            raw = fcntl.ioctl(stream, 0x1268, bytes(4))  # Linux BLKSSZGET
    except OSError as exc:
        raise F2fsShrinkError("无法读取设备逻辑扇区大小") from exc
    if struct.unpack("=I", raw)[0] != 1 << sb["log_sectorsize"]:
        raise F2fsShrinkError("设备与 F2FS 超级块的逻辑扇区大小不一致")


def compute_safe_android_bounds(total_disk_sectors: int, f2fs_info: F2fsVolumeInfo, *,
                                sector_size: int = 4096) -> AndroidSpaceBounds:
    if sector_size != layout.SECTOR:
        raise F2fsShrinkError("板级 GPT 需要 4096 字节扇区")
    total = total_disk_sectors * sector_size
    # 与板级标准 GPT 一致，尾部保留备份分区数组和表头。
    last_usable_lba = total_disk_sectors - 6
    usable = (last_usable_lba - layout.START + 1) * sector_size
    fixed = sum(item[2] for item in layout.TAIL[:-1])
    minimum = (_minimum(f2fs_info.used_bytes) + ALIGN_8M - 1) // ALIGN_8M * ALIGN_8M
    maximum = (usable - fixed - layout.TAIL[-1][2]) // ALIGN_8M * ALIGN_8M
    if minimum > maximum:
        raise F2fsShrinkError("保留 Android 数据和安全余量后，剩余空间不足以安装 macOS")
    default = (128 if total >= 400 * layout.GIB else 64) * layout.GIB
    return AndroidSpaceBounds(minimum, maximum, min(max(default, minimum), maximum),
                              f2fs_info.used_bytes, total, fixed)


def shrink_f2fs_volume(device_path, target_bytes: int, *, runner=subprocess.run,
                       mountinfo_path=_MOUNTINFO) -> F2fsVolumeInfo:
    if type(target_bytes) is not int or target_bytes % F2FS_BLOCK_SIZE or target_bytes < MIN_ANDROID_BYTES:
        raise F2fsShrinkError("Android 目标容量必须按 4096 字节对齐且至少为 24 GiB")
    info, sb = _probe(device_path, runner, None, mountinfo_path)
    _target_sectors(info, sb, target_bytes)
    device = info.mapped_dm or info.device
    for tool in ("fsck.f2fs", "resize.f2fs"):
        if not shutil.which(tool):
            raise F2fsShrinkError(f"缺少 {tool}")

    def run(*args, allow_unsupported=False):
        try:
            result = runner([*args, device], stdin=subprocess.DEVNULL, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            result = exc
        except OSError as exc:
            raise F2fsShrinkError(f"无法运行 {args[0]}") from exc
        if result.returncode:
            message = f"{result.stderr or ''}\n{result.stdout or ''}".strip()
            if allow_unsupported and re.search(
                    r"(?:invalid|unknown|unrecognized) option\s*(?:(?:--|:)\s*)?['\x60\"]?-?s\b", message, re.I):
                return False
            raise F2fsShrinkError(f"{args[0]} 执行失败 ({result.returncode}) {message[-512:]}")
        return True

    run("fsck.f2fs", "-a")
    # fsck 可能更新占用量并修正逻辑扇区大小，按修正后的单位计算 -t。
    checked, sb = _probe(device_path, runner, None, mountinfo_path)
    if checked.mapped_dm != info.mapped_dm:
        raise F2fsShrinkError("检查期间 Android 数据映射已变化")
    sectors = str(_target_sectors(checked, sb, target_bytes))
    _check_device_sector_size(device, sb)
    if not run("resize.f2fs", "-s", "-t", sectors, allow_unsupported=True):
        run("resize.f2fs", "-t", sectors)
    run("fsck.f2fs", "-f")
    result = probe_f2fs_volume(device_path, runner=runner, mountinfo_path=mountinfo_path)
    if result.mapped_dm != info.mapped_dm or result.total_bytes > target_bytes:
        raise F2fsShrinkError("缩容后 F2FS 映射变化或超级块容量仍超过目标分区")
    return result
