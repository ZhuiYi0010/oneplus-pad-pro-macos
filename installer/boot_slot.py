# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在持有 boot_a / boot_b 的 UFS LUN GPT 中将当前活动引导槽持久化标记为启动成功。

高通 ABL 引导程序在刷写或切换槽位后会从 7 次开始递减活动槽的启动重试计数；
若用户长期默认直进 macOS 而不启动 Android，计数归零后 ABL 会将该槽标记为不可启动并停在 Fastboot。
本模块同时支持 A 槽（boot_a）与 B 槽（boot_b）自适应跟随：仅在主备两份 GPT 完好一致、内核观测范围匹配且
目标槽为唯一活动槽时，先备份原扇区，再按“备份表 -> 回读校验 -> 主表 -> 回读校验”顺序只改写目标槽的
1 个 A/B 属性字节与 2 个 CRC32（共 4 个物理扇区），任何异常立即逆序回滚。
"""

from collections import namedtuple
from contextlib import closing
from dataclasses import dataclass
import mmap
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import zlib

from .baseline import normalize_slot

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
    """保留当前活动槽非零优先级（1..3，若为 0 则置 3），置 active=1、retries=7、successful=1、unbootable=0。"""
    prio = (current_byte & ABL_PRIORITY_MASK) or ABL_PRIORITY_MASK
    return prio | ABL_ACTIVE_BYTE_BIT | ABL_RETRIES_FULL | ABL_SUCCESSFUL_BYTE_BIT


class DirectSectorDisk:
    """按整扇区访问块设备或镜像文件；Linux 块设备优先启用 O_DIRECT 绕过页缓存并配合 fsync 落盘。"""

    def __init__(self, path: str | os.PathLike, sector_size: int, *, use_direct: bool | None = None):
        _need(sector_size >= 512 and (sector_size & (sector_size - 1)) == 0, f"无效扇区大小 {sector_size}")
        self.path = Path(path)
        self.sector = sector_size
        o_direct = getattr(os, "O_DIRECT", 0)
        o_binary = getattr(os, "O_BINARY", 0)
        if use_direct is None:
            use_direct = bool(o_direct and self.path.exists() and self.path.is_block_device())
        flags = os.O_RDWR | o_binary | (o_direct if use_direct else 0)
        try:
            self.fd = os.open(self.path, flags)
            self._direct = bool(use_direct and o_direct)
        except OSError:
            if use_direct:
                self.fd = os.open(self.path, os.O_RDWR | o_binary)
                self._direct = False
            else:
                raise

    def close(self) -> None:
        os.close(self.fd)

    def read(self, lba: int, count: int) -> bytes:
        length = count * self.sector
        _need(lba >= 0 and count > 0, "无效的扇区读取范围")
        if self._direct and hasattr(os, "preadv"):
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

    def invariant_bytes(self, part_number: int) -> tuple[bytes, bytes]:
        """返回除 2 个 CRC32 与目标分区 A/B 属性字节外的全部字节，用于严格回读比对。"""
        header = bytearray(self.header)
        header[16:20] = b"\x00\x00\x00\x00"
        header[88:92] = b"\x00\x00\x00\x00"
        entries = bytearray(self.entries)
        entries[self.slot_byte_offset(part_number)] = 0
        return bytes(header), bytes(entries)


def read_gpt_copy(disk, header_lba: int) -> GptCopy:
    header = disk.read(header_lba, 1)
    fields = GptHeader._make(GPT_HEADER.unpack_from(header))
    _need(fields.signature == b"EFI PART", f"扇区 {header_lba} 缺少 GPT 签名")
    _need(GPT_HEADER.size <= fields.size <= disk.sector, f"GPT 头大小异常: {fields.size}")
    _need(_header_crc(header, fields.size) == fields.crc, f"扇区 {header_lba} 的 GPT 头 CRC 校验失败")
    _need(fields.my_lba == header_lba, f"扇区 {header_lba} 的 GPT 头自指 LBA ({fields.my_lba}) 不一致")
    _need(fields.entry_size >= GPT_ENTRY.size and fields.entry_size % 8 == 0,
          f"GPT 分区条目大小异常: {fields.entry_size}")
    _need(fields.entry_count > 0, "GPT 分区条目数量为空")
    total_entry_bytes = fields.entry_count * fields.entry_size
    entry_sectors = (total_entry_bytes + disk.sector - 1) // disk.sector
    entries = disk.read(fields.entries_lba, entry_sectors)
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
    damaged_lbas = []
    for original_copy in undo_list:
        ok = False
        try:
            _write_narrow_copy(disk, original_copy, part_number)
            ok = read_gpt_copy(disk, original_copy.fields.my_lba) == original_copy
        except Exception:
            ok = False
        if not ok:
            damaged_lbas.append(original_copy.fields.my_lba)
    if damaged_lbas:
        lba_str = ", ".join(str(x) for x in damaged_lbas)
        raise BootSlotDamagedError(
            f"位于扇区 {lba_str} 的 GPT 分区表副本未能自动恢复原状；另一份副本仍保持完整，请勿重启或关机以保留恢复现场"
        )


def mark_boot_slot(disk, *, slot: str, expected_part: tuple[int, int, int],
                   backup_cb=None) -> bool:
    """在 disk 上将活动槽 boot_<slot> 标记为启动成功。

    expected_part: 内核 sysfs 观测到的 (part_number, first_lba, last_lba)。
    返回 True 表示已完成双表写入与回读核实；返回 False 表示此前已具备成功标记而无需写入。
    """
    norm_slot = normalize_slot(slot)
    active_name = f"boot_{norm_slot}"
    inactive_name = "boot_b" if norm_slot == "a" else "boot_a"

    primary = read_gpt_copy(disk, 1)
    backup = read_gpt_copy(disk, primary.fields.alternate_lba)
    _need(backup.fields.alternate_lba == 1, "主备两份 GPT 头未互指")
    _need(primary.entries == backup.entries, "主备两份 GPT 分区条目不一致")

    touched_sectors = [
        lba + idx
        for copy in (backup, primary)
        for lba, blob in copy.runs()
        for idx in range(len(blob) // disk.sector)
    ]
    _need(len(set(touched_sectors)) == len(touched_sectors), "主备两份 GPT 扇区范围存在重叠")

    part_num, active_entry = primary.find_unique(active_name)
    _, inactive_entry = primary.find_unique(inactive_name)
    _need((part_num, active_entry.first_lba, active_entry.last_lba) == expected_part,
          f"{active_name} 在 GPT 中的范围 {(part_num, active_entry.first_lba, active_entry.last_lba)} "
          f"与内核当前映射 {expected_part} 不一致")
    _need(bool(active_entry.attributes & ABL_ACTIVE_ATTR_BIT)
          and not bool(inactive_entry.attributes & ABL_ACTIVE_ATTR_BIT),
          f"GPT 活动槽标志与当前槽位 {norm_slot.upper()} 不一致")

    slot_off = primary.slot_byte_offset(part_num)
    orig_byte = primary.entries[slot_off]
    target_byte = compute_marked_slot_byte(orig_byte)
    if orig_byte == target_byte:
        return False

    if backup_cb is not None:
        backup_cb((backup, primary))

    undo: list[GptCopy] = []
    try:
        for copy, do_write in ((backup, True), (primary, True), (backup, False)):
            undo = [copy] + [item for item in undo if item is not copy]
            if do_write:
                _write_narrow_copy(disk, copy.with_slot_byte(part_num, target_byte), part_num)
            verified = read_gpt_copy(disk, copy.fields.my_lba)
            _need(
                verified.entries[verified.slot_byte_offset(part_num)] == target_byte
                and verified.invariant_bytes(part_num) == copy.invariant_bytes(part_num),
                f"扇区 {copy.fields.my_lba} 的 GPT 副本回读校验不一致",
            )
    except BootSlotDamagedError:
        raise
    except Exception as exc:
        _rollback_copies(disk, undo, part_num)
        raise ValueError(f"{exc}（已自动回滚并验证原 GPT 分区表完好）") from exc
    return True


def save_copies_to_esp_image(esp_device: Path, copies: tuple[GptCopy, GptCopy], *, runner=subprocess.run) -> None:
    """使用 mtools 将原始 GPT 扇区写入未挂载的 ESP 分区并逐一读回比对，避免触发挂载锁。"""
    for folder in ("::/EFI", "::/EFI/CAIHONG", "::/EFI/CAIHONG/backup", ESP_BACKUP_DIR):
        if runner(["mdir", "-i", str(esp_device), folder], capture_output=True).returncode != 0:
            runner(["mmd", "-i", str(esp_device), folder], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for lba, blob in (run for copy in copies for run in copy.runs()):
            name = f"sector-{lba}.bin"
            src = tmp_dir / name
            chk = tmp_dir / f"verify-{name}"
            src.write_bytes(blob)
            dest_spec = f"{ESP_BACKUP_DIR}/{name}"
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
    parent_sys = sys_block_root / parent_name
    if not parent_sys.is_dir() and (part_sys.parent / "queue/logical_block_size").is_file():
        parent_sys = part_sys.parent
        parent_name = parent_sys.name
    sector = int((parent_sys / "queue/logical_block_size").read_text(encoding="utf-8").strip())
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


def record_hold_on_damage(exc: BootSlotDamagedError, *, hold_path: Path = HOLD_PATH) -> None:
    try:
        hold_path.parent.mkdir(parents=True, exist_ok=True)
        hold_path.write_text(str(exc) + "\n", encoding="utf-8")
    except OSError:
        pass
