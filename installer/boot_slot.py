# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在持有 boot_a / boot_b 的 UFS LUN GPT 中将当前活动引导槽持久化标记为启动成功。

高通 ABL 引导程序在刷写或切换槽位后会从 7 次开始递减活动槽的启动重试计数；
若用户长期默认直进 macOS 而不启动 Android，计数归零后 ABL 会将该槽标记为不可启动并停在 Fastboot。
本模块同时支持 A 槽（boot_a）与 B 槽（boot_b）自适应跟随：仅在主备两份 GPT 完好一致、内核观测范围匹配且
目标槽为唯一活动槽时，先备份原扇区，再按“备份表 -> 回读校验 -> 主表 -> 回读校验”顺序只改写目标槽的
1 个 A/B 属性字节与 2 个 CRC32（共 4 个物理扇区），异常时先恢复并校验当前副本，失败则立即停止。
"""

from collections import namedtuple
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import mmap
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import zlib

from .baseline import normalize_slot
from .state import atomic_write

HOLD_PATH = Path("/run/installer-hold")
ESP_BACKUP_DIR = "::/EFI/CAIHONG/backup/boot-lun-gpt"

# UEFI 2.10 表 5.5 / 5.6 标准 GPT 头与分区条目结构
GPT_HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")
GptHeader = namedtuple(
    "GptHeader",
    "signature revision size crc reserved my_lba alternate_lba first_usable last_usable "
    "disk_guid entries_lba entry_count entry_size entries_crc",
)
GPT_ENTRY = struct.Struct("<16s16sQQQ72s")
GptEntry = namedtuple("GptEntry", "type_guid part_guid first_lba last_lba attributes name")

# 高通 ABL A/B 属性位位于 64 位 attributes 的第 6 字节（条目内偏移 48 + 6 = 54）：
# bit 48..49 (0x03): priority
# bit 50     (0x04): active
# bit 51..53 (0x38): retries_remaining (7 << 3 = 0x38)
# bit 54     (0x40): successful_boot
# bit 55     (0x80): unbootable
ABL_SLOT_BYTE_OFFSET = 48 + 6
ABL_PRIORITY_MASK = 0x03
ABL_ACTIVE_BYTE_BIT = 0x04
ABL_RETRIES_FULL = 0x38
ABL_SUCCESSFUL_BYTE_BIT = 0x40
ABL_ACTIVE_ATTR_BIT = 1 << 50
ABL_UNBOOTABLE = 0x80
MAX_TABLE_BYTES = 16 << 20


class BootSlotDamagedError(RuntimeError):
    """GPT 某一份副本写入异常且未能自动回滚恢复原状，必须阻止自动重启以保留另一份完好副本。"""


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _header_crc(header_sector: bytes | bytearray, header_size: int) -> int:
    zeroed = bytearray(header_sector[:header_size])
    zeroed[16:20] = b"\x00\x00\x00\x00"
    return zlib.crc32(zeroed) & 0xFFFFFFFF


def compute_marked_slot_byte(current_byte: int) -> int:
    """仅确认已被 ABL 选中的可启动槽，绝不提升优先级或重新启用禁用槽。"""
    _need(0 <= current_byte <= 255 and current_byte & ABL_ACTIVE_BYTE_BIT
          and current_byte & ABL_PRIORITY_MASK and not current_byte & ABL_UNBOOTABLE,
          "槽位非活动、优先级为零或不可启动，拒绝修改")
    if current_byte & ABL_SUCCESSFUL_BYTE_BIT:
        return current_byte
    return current_byte | ABL_RETRIES_FULL | ABL_SUCCESSFUL_BYTE_BIT


class DirectSectorDisk:
    """按整扇区访问块设备或镜像文件；Linux 块设备强制启用 O_DIRECT 绕过页缓存并配合 fsync 落盘。"""

    def __init__(self, path: str | os.PathLike, sector_size: int, *, use_direct: bool | None = None, read_only=False):
        _need(sector_size >= 512 and (sector_size & (sector_size - 1)) == 0, f"无效扇区大小 {sector_size}")
        self.path = Path(path)
        self.sector = sector_size
        o_direct = getattr(os, "O_DIRECT", 0)
        o_binary = getattr(os, "O_BINARY", 0)
        self.physical = self.path.is_block_device()
        self._direct = self.physical if use_direct is None else use_direct
        _need(not self.physical or self._direct, "引导盘不允许缓冲 I/O")
        _need(not self._direct or (o_direct and hasattr(os, "preadv") and hasattr(os, "pwrite")),
              "无法直接读写引导盘")
        flags = (os.O_RDONLY if read_only else os.O_RDWR) | o_binary | (o_direct if self._direct else 0)
        self.fd = os.open(self.path, flags)
        try:
            self.total_sectors, remainder = divmod(os.lseek(self.fd, 0, os.SEEK_END), self.sector)
            _need(not remainder and self.total_sectors >= 6, "引导盘容量异常")
        except BaseException:
            os.close(self.fd)
            raise

    def close(self) -> None:
        os.close(self.fd)

    def read(self, lba: int, count: int) -> bytes:
        length = count * self.sector
        _need(lba >= 0 and count > 0, "无效的扇区读取范围")
        if self._direct:
            with mmap.mmap(-1, length) as buf:
                _need(os.preadv(self.fd, [buf], lba * self.sector) == length, f"扇区 {lba} 读取不完整")
                return buf[:]
        os.lseek(self.fd, lba * self.sector, os.SEEK_SET)
        data = os.read(self.fd, length)
        _need(len(data) == length, f"扇区 {lba} 读取不完整")
        return data

    def write(self, lba: int, data: bytes) -> None:
        _need(lba >= 0 and len(data) > 0 and len(data) % self.sector == 0, "写入数据未按整扇区对齐")
        if self._direct:
            with mmap.mmap(-1, len(data)) as buf:
                buf[:] = data
                _need(os.pwrite(self.fd, buf, lba * self.sector) == len(data), f"扇区 {lba} 写入不完整")
            return
        os.lseek(self.fd, lba * self.sector, os.SEEK_SET)
        _need(os.write(self.fd, data) == len(data), f"扇区 {lba} 写入不完整")

    def flush(self) -> None:
        os.fsync(self.fd)


@dataclass(frozen=True)
class GptCopy:
    """GPT 的一份完整副本（1 个头扇区 + 若干条目扇区）。"""

    header: bytes
    entries: bytes

    @property
    def fields(self) -> GptHeader:
        return GptHeader._make(GPT_HEADER.unpack_from(self.header))

    def runs(self) -> tuple[tuple[int, bytes], tuple[int, bytes]]:
        return (self.fields.entries_lba, self.entries), (self.fields.my_lba, self.header)

    def find_unique(self, part_name: str) -> tuple[int, GptEntry]:
        size = self.fields.entry_size
        found = []
        for idx in range(self.fields.entry_count):
            entry = GptEntry._make(GPT_ENTRY.unpack_from(self.entries, idx * size))
            decoded = entry.name.decode("utf-16-le", "replace").split("\0", 1)[0]
            if decoded == part_name:
                found.append((idx + 1, entry))
        _need(len(found) == 1, f"GPT 中名为 {part_name} 的分区数量为 {len(found)}（预期为 1）")
        return found[0]

    def slot_byte_offset(self, part_number: int) -> int:
        return (part_number - 1) * self.fields.entry_size + ABL_SLOT_BYTE_OFFSET

    def with_slot_byte(self, part_number: int, slot_byte: int) -> "GptCopy":
        entries = bytearray(self.entries)
        entries[self.slot_byte_offset(part_number)] = slot_byte
        used_bytes = self.fields.entry_count * self.fields.entry_size
        entries_crc = zlib.crc32(entries[:used_bytes]) & 0xFFFFFFFF
        header = bytearray(self.header)
        struct.pack_into("<I", header, 88, entries_crc)
        struct.pack_into("<I", header, 16, _header_crc(header, self.fields.size))
        return GptCopy(bytes(header), bytes(entries))


def read_gpt_copy(disk, header_lba: int) -> GptCopy:
    last = disk.total_sectors - 1
    _need(last >= 5 and header_lba in (1, last), "GPT 头位置与实际容量不一致")
    header = disk.read(header_lba, 1)
    _need(len(header) == disk.sector, "GPT 头读取不完整")
    fields = GptHeader._make(GPT_HEADER.unpack_from(header))
    _need(fields.signature == b"EFI PART", f"扇区 {header_lba} 缺少 GPT 签名")
    _need(fields.revision == 0x10000 and fields.reserved == 0 and fields.size == GPT_HEADER.size, f"GPT 头大小异常: {fields.size}")
    _need(_header_crc(header, fields.size) == fields.crc, f"扇区 {header_lba} 的 GPT 头 CRC 校验失败")
    _need(fields.my_lba == header_lba, f"扇区 {header_lba} 的 GPT 头自指 LBA ({fields.my_lba}) 不一致")
    _need(fields.alternate_lba == (last if header_lba == 1 else 1), "主备 GPT 头未按实际盘容量互指")
    _need(any(fields.disk_guid) and 2 < fields.first_usable <= fields.last_usable < last - 1,
          "GPT 磁盘 GUID 或可用范围无效")
    _need(GPT_ENTRY.size <= fields.entry_size <= 4096 and not fields.entry_size & (fields.entry_size - 1),
          f"GPT 分区条目大小异常: {fields.entry_size}")
    _need(fields.entry_count > 0, "GPT 分区条目数量为空")
    total_entry_bytes = fields.entry_count * fields.entry_size
    entry_sectors = (total_entry_bytes + disk.sector - 1) // disk.sector
    _need(total_entry_bytes <= MAX_TABLE_BYTES, "GPT 条目区过大")
    end = fields.entries_lba + entry_sectors
    if header_lba == 1:
        _need(2 <= fields.entries_lba and end <= fields.first_usable, "主 GPT 条目区越界")
    else:
        _need(fields.last_usable < fields.entries_lba and end <= last, "备 GPT 条目区越界")
    entries = disk.read(fields.entries_lba, entry_sectors)
    _need(len(entries) == entry_sectors * disk.sector, "GPT 条目区读取不完整")
    actual_entries_crc = zlib.crc32(entries[:total_entry_bytes]) & 0xFFFFFFFF
    _need(actual_entries_crc == fields.entries_crc, f"扇区 {header_lba} 的 GPT 条目表 CRC 校验失败")
    return GptCopy(header=header, entries=entries)


def _write_narrow_copy(disk, copy: GptCopy, part_number: int) -> None:
    """只写目标分区条目所在的 1 个条目扇区与 1 个头扇区，不改写其余任何扇区。"""
    entry_sector_idx = copy.slot_byte_offset(part_number) // disk.sector
    start = entry_sector_idx * disk.sector
    disk.write(copy.fields.entries_lba + entry_sector_idx, copy.entries[start:start + disk.sector])
    disk.flush()
    disk.write(copy.fields.my_lba, copy.header)
    disk.flush()


def _rollback_copies(disk, undo_list: list[GptCopy], part_number: int) -> None:
    for original in undo_list:
        lba = original.fields.my_lba
        try:
            _write_narrow_copy(disk, original, part_number)
            _need(read_gpt_copy(disk, lba) == original, "回滚内容不一致")
        except BaseException as exc:
            # Never touch the other copy until this one is known to be intact.
            raise BootSlotDamagedError(
                f"无法确认扇区 {lba} 的 GPT 副本已恢复，已停止写入。请勿重启或关机，先导出备份。{exc}"
            ) from exc


def read_boot_pair(disk, slot, expected_part, other_part=None):
    active_name = "boot_" + normalize_slot(slot)
    inactive_name = "boot_b" if active_name == "boot_a" else "boot_a"
    primary = read_gpt_copy(disk, 1)
    backup = read_gpt_copy(disk, disk.total_sectors - 1)
    h, b = primary.fields, backup.fields
    for key in ("disk_guid", "first_usable", "last_usable", "entry_count", "entry_size"):
        _need(getattr(h, key) == getattr(b, key), f"主备 GPT {key} 不一致")
    _need(primary.entries == backup.entries, "主备两份 GPT 分区条目不一致")

    ranges, guids = [], set()
    for index in range(h.entry_count):
        entry = GptEntry._make(GPT_ENTRY.unpack_from(primary.entries, index * h.entry_size))
        if not any(entry.type_guid):
            continue
        _need(any(entry.part_guid) and entry.part_guid not in guids, "GPT 分区 GUID 无效或重复")
        guids.add(entry.part_guid)
        _need(h.first_usable <= entry.first_lba <= entry.last_lba <= h.last_usable, "GPT 分区越界")
        ranges.append((entry.first_lba, entry.last_lba))
    ranges.sort()
    _need(all(x[1] < y[0] for x, y in zip(ranges, ranges[1:])), "GPT 分区范围重叠")

    part_num, active_entry = primary.find_unique(active_name)
    other_num, inactive_entry = primary.find_unique(inactive_name)
    for name, number, entry, expected in ((active_name, part_num, active_entry, expected_part),
                                           (inactive_name, other_num, inactive_entry, other_part)):
        _need(any(entry.type_guid), f"{name} 是未使用的 GPT 条目")
        _need(expected is None or (number, entry.first_lba, entry.last_lba) == expected,
              f"{name} 与内核当前映射 {expected} 不一致")
    _need(expected_part is not None, "缺少活动分区映射")
    _need(active_entry.attributes & ABL_ACTIVE_ATTR_BIT and not inactive_entry.attributes & ABL_ACTIVE_ATTR_BIT,
          f"GPT 活动槽标志与当前槽位 {slot} 不一致")
    compute_marked_slot_byte(primary.entries[primary.slot_byte_offset(part_num)])
    return backup, primary


def describe_slot(copies, number):
    """Bind retries to both GPT copies, including bytes outside the selected entry."""
    def fingerprint(pair):
        return [hashlib.sha256(copy.header + copy.entries).hexdigest() for copy in pair]

    value = copies[0].entries[copies[0].slot_byte_offset(number)]
    target = compute_marked_slot_byte(value)
    after = [copy.with_slot_byte(number, target) for copy in copies]
    return dict(number=number, original=value, wanted=target,
                before=fingerprint(copies), after=fingerprint(after))


def verify_success(copies, number):
    for copy in copies:
        value = copy.entries[copy.slot_byte_offset(number)]
        _need(value == compute_marked_slot_byte(value), "当前启动槽尚未标记成功")


def mark_boot_slot(disk, *, slot: str, expected_part: tuple[int, int, int],
                   other_part=None, backup_cb=None) -> bool:
    """True 表示已写入并验证，False 仅表示两表已验证成功且无需修改。"""
    originals = read_boot_pair(disk, slot, expected_part, other_part)
    part_num = expected_part[0]
    orig_byte = originals[0].entries[originals[0].slot_byte_offset(part_num)]
    target = compute_marked_slot_byte(orig_byte)
    if orig_byte == target:
        return False
    _need(backup_cb is not None or not getattr(disk, "physical", True), "缺少引导盘备份方式")
    if backup_cb is not None:
        backup_cb(originals)
    _need(read_boot_pair(disk, slot, expected_part, other_part) == originals, "备份期间引导盘发生变化")

    updated = [copy.with_slot_byte(part_num, target) for copy in originals]
    undo = []
    try:
        for original, wanted in zip(originals, updated):
            undo.insert(0, original)
            _write_narrow_copy(disk, wanted, part_num)
            _need(read_gpt_copy(disk, wanted.fields.my_lba) == wanted, "引导盘 GPT 写后回读不一致")
        # Primary was just verified. If backup changed, restore it FIRST.
        undo = list(originals)
        _need(read_gpt_copy(disk, updated[0].fields.my_lba) == updated[0], "备 GPT 最终回读不一致")
    except BaseException as exc:
        _rollback_copies(disk, undo, part_num)
        try:
            _need(read_boot_pair(disk, slot, expected_part, other_part) == originals, "双表与备份不一致")
        except BaseException as verify:
            raise BootSlotDamagedError(f"回滚后无法核实双表，请勿重启或关机。{verify}") from verify
        if not isinstance(exc, Exception):
            raise
        raise ValueError(f"{exc}（已自动回滚并验证原 GPT 分区表完好）") from exc
    return True


def save_copies_to_esp_image(esp_device: Path, copies: tuple[GptCopy, GptCopy], *, runner=subprocess.run,
                             verify_only=False) -> None:
    """使用 mtools 将原始 GPT 扇区写入未挂载的 ESP 分区并逐一读回比对，避免触发挂载锁。"""
    for folder in ("::/EFI", "::/EFI/CAIHONG", "::/EFI/CAIHONG/backup", ESP_BACKUP_DIR):
        if runner(["mdir", "-i", str(esp_device), folder], capture_output=True).returncode != 0:
            _need(not verify_only, "ESP 缺少引导盘备份目录")
            runner(["mmd", "-i", str(esp_device), folder], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for lba, blob in (run for copy in copies for run in copy.runs()):
            name = f"sector-{lba}.bin"
            src = tmp_dir / name
            chk = tmp_dir / f"verify-{name}"
            src.write_bytes(blob)
            dest_spec = f"{ESP_BACKUP_DIR}/{name}"
            if not verify_only:
                runner(["mcopy", "-o", "-i", str(esp_device), str(src), dest_spec],
                       check=True, capture_output=True)
            runner(["mcopy", "-o", "-i", str(esp_device), dest_spec, str(chk)],
                   check=True, capture_output=True)
            _need(chk.read_bytes() == blob, f"ESP 上的 GPT 备份文件 {name} 读回校验不一致")


def resolve_sysfs_boot_partition(part_node: Path, *, sys_block_root: Path = Path("/sys/class/block"),
                                 dev_root: Path = Path("/dev")) -> tuple[Path, int, tuple[int, int, int]]:
    """根据 boot_<slot> 块设备节点反查父整盘路径、逻辑扇区大小与 (part_number, first_lba, last_lba)。"""
    real_part = Path(part_node).resolve()
    part_sys = sys_block_root / real_part.name
    _need(part_sys.is_dir(), f"缺少分区 sysfs 节点 {part_sys}")
    uevent = dict(
        line.split("=", 1)
        for line in (part_sys / "uevent").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    dev_name = uevent.get("DEVNAME") or real_part.name
    m = re.fullmatch(r"([a-z]+?)p?(\d+)", dev_name)
    if dev_name.startswith("sd"):
        m = re.fullmatch(r"(sd[a-z]+)(\d+)", dev_name)
    _need(m is not None, f"无法从分区设备名 {dev_name} 解析整盘名称")
    parent_name = m[1]
    part_num = int(uevent.get("PARTN") or m[2])
    _need(dev_name == real_part.name and part_num == int(m[2]), "引导盘节点与内核分区号不符")
    parent_sys = sys_block_root / parent_name
    if not parent_sys.is_dir() and (part_sys.parent / "queue/logical_block_size").is_file():
        parent_sys = part_sys.parent
        parent_name = parent_sys.name
    sector = int((parent_sys / "queue/logical_block_size").read_text(encoding="utf-8").strip())
    _need(sector in (512, 4096), "不支持的引导盘扇区大小")
    start_512 = int((part_sys / "start").read_text(encoding="utf-8").strip())
    size_512 = int((part_sys / "size").read_text(encoding="utf-8").strip())
    _need(start_512 > 0 and size_512 > 0 and (start_512 * 512) % sector == 0 and (size_512 * 512) % sector == 0,
          f"{dev_name} 的 sysfs 扇区边界未按 {sector} 字节对齐")
    first_lba = (start_512 * 512) // sector
    count_lba = (size_512 * 512) // sector
    parent_dev = dev_root / parent_name
    if not parent_dev.exists() and (dev_root / "block" / parent_name).exists():
        parent_dev = dev_root / "block" / parent_name
    return parent_dev, sector, (part_num, first_lba, first_lba + count_lba - 1)


UNDO_DIR = "upgrade-undo"
UNDO_FILES = ("previous-esp.fat", "previous-guard.img", "previous-boot.img", "install-state.json")
RELOCK = "disk-writable"
REBOOT_BLOCK = "reboot-blocked"
INSTALL_PENDING = "install-pending"


def set_install_pending(reason: str, *, root=Path("/run/caihong")) -> None:
    """首次破坏性写盘前建立独立事务锁，仅在 GPT/引导/槽位全部核实或明确恢复后解除。"""
    path = Path(root) / INSTALL_PENDING
    try:
        atomic_write(path, (str(reason).strip() + "\n").encode("utf-8"))
    except OSError:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError:
            pass


def clear_install_pending(*, root=Path("/run/caihong")) -> None:
    try:
        (Path(root) / INSTALL_PENDING).unlink(missing_ok=True)
    except OSError:
        pass


def has_install_pending(*, root=Path("/run/caihong")) -> bool:
    return (Path(root) / INSTALL_PENDING).exists()


def set_reboot_block(reason: str, *, root=Path("/run/caihong")) -> None:
    """在紧急恢复态（回滚失败保留内存备份或闪存回锁失败）持久化全局重启阻断锁。"""
    path = Path(root) / REBOOT_BLOCK
    try:
        atomic_write(path, (str(reason).strip() + "\n").encode("utf-8"))
    except OSError:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError:
            pass


def clear_reboot_block(*, root=Path("/run/caihong")) -> None:
    try:
        (Path(root) / REBOOT_BLOCK).unlink(missing_ok=True)
    except OSError:
        pass


def _unexported_undo_dirs(root: Path) -> list[Path]:
    found = []
    if not root.exists():
        return found
    candidates = []
    direct = root / UNDO_DIR
    if direct.exists():
        candidates.append(direct)
    for item in sorted(root.glob(f"{UNDO_DIR}-*")):
        if item.is_dir() and not item.is_symlink():
            candidates.append(item)
    for folder in candidates:
        if not (folder / "exported").is_file():
            found.append(folder)
    return found


def check_restart(root=Path("/run/caihong"), *, allow_install_pending: bool = False):
    root = Path(root)
    check_hold()
    if (root / REBOOT_BLOCK).exists():
        raise BootSlotDamagedError(f"紧急恢复态重启阻断锁已生效 {root / REBOOT_BLOCK}，请保持供电，切勿重启")
    if not allow_install_pending and (root / INSTALL_PENDING).exists():
        raise BootSlotDamagedError(f"安装写盘事务尚未核实完成 {root / INSTALL_PENDING}，请保持供电，切勿重启")
    pending_undo = _unexported_undo_dirs(root)
    if pending_undo:
        raise BootSlotDamagedError(f"请勿重启，先通过 USB 导出 {pending_undo[0]}")
    if (root / RELOCK).exists():
        raise BootSlotDamagedError("磁盘只读状态尚未核实，请勿重启或继续写入")


def check_hold(hold_path=None):
    path = HOLD_PATH if hold_path is None else Path(hold_path)
    try:
        path.stat()
    except FileNotFoundError:
        return
    raise BootSlotDamagedError(f"引导盘事务已挂起 {path}，禁止写入，请勿重启或关机")


def record_hold_on_damage(exc: BootSlotDamagedError, *, hold_path=None) -> None:
    path = HOLD_PATH if hold_path is None else Path(hold_path)
    try:
        atomic_write(path, (str(exc) + "\n").encode())
    except OSError as error:
        raise BootSlotDamagedError(f"{exc}，无法更新挂起记录 {path} {error}") from exc


@contextmanager
def hold_during_write(path):
    """先持久化保护标记。进程意外中止或恢复不确定时保留它。"""
    check_hold(path)
    atomic_write(path, "正在处理引导盘 GPT，请勿重启或关机\n".encode(), exclusive=True)
    release = True
    try:
        yield
    except BootSlotDamagedError as exc:
        release = False
        record_hold_on_damage(exc, hold_path=path)
        raise
    finally:
        # A full tmpfs must not turn a failed diagnostic write into permission to reboot.
        if release:
            try:
                path.unlink()
            except OSError as exc:
                raise BootSlotDamagedError(f"无法解除引导盘保护，请勿重启或关机。{exc}") from exc
