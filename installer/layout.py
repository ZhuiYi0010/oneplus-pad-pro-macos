# SPDX-License-Identifier: BSD-2-Clause-Patent
"""按 LUN 0 实际容量校验和规划 4 KiB GPT。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import struct
from uuid import UUID, uuid4, uuid5
from zlib import crc32

from . import _toml as tomllib
from .boot_guard import PART_TYPE

with (Path(__file__).resolve().parents[1] / "board.toml").open("rb") as stream:
    BOARD = tomllib.load(stream)
CFG = BOARD["installer"]
SECTOR = CFG["sector_bytes"]
GIB = 1 << 30
ALIGN = CFG["alignment_bytes"] // SECTOR
USER = CFG["userdata_index"]
START = CFG["userdata_first_lba"]
MIN_SECTORS = CFG["min_storage_gib"] * GIB // SECTOR
if (SECTOR != 4096 or BOARD["userdata"]["lba_bytes"] != SECTOR or USER != 14
        or BOARD["userdata"]["first_lba"] != START or ALIGN != 2048):
    raise ValueError("板级分区参数不一致")

EFI = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
APFS = "7C3457EF-0000-11AA-AA11-00306543ECAC"
ANDROID = "1B81E7E6-F50D-419B-A739-2AEEF8DA3335"
NVRAM = PART_TYPE.upper()
MIN_PURE_MACOS_ANDROID_GIB = 4
TAIL = (
    ("unixnu-boot", EFI, CFG["boot_gib"] * GIB),
    ("macos_nvram", NVRAM, CFG["macos_nvram_mib"] << 20),
    ("unixnu-root", APFS, CFG["root_gib"] * GIB),
    ("unixnu-data", APFS, CFG["min_data_gib"] * GIB),
)
_HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")
_ENTRY = struct.Struct("<16s16sQQQ72s")


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _guid(raw):
    return str(UUID(bytes_le=raw)).upper()


@dataclass(frozen=True)
class Partition:
    index: int
    name: str
    first_lba: int
    last_lba: int
    type_guid: str
    guid: str
    attributes: int
    raw: bytes

    @property
    def size_bytes(self):
        return (self.last_lba - self.first_lba + 1) * SECTOR


@dataclass(frozen=True)
class GPT:
    primary: bytes
    backup: bytes
    total_sectors: int
    disk_guid: str
    first_usable_lba: int
    last_usable_lba: int
    entry_count: int
    entry_size: int
    partitions: dict[int, Partition]

    def get_by_name(self, name: str) -> Partition | None:
        matches = [p for p in self.partitions.values() if p.name == name]
        if len(matches) > 1:
            raise ValueError(f"存在重复的分区名称 {name}")
        return matches[0] if matches else None

    def by_name(self, name: str) -> Partition:
        found = self.get_by_name(name)
        if found is None:
            raise ValueError(f"缺少分区 {name}")
        return found

    @property
    def userdata(self) -> Partition:
        return self.by_name("userdata")

    @property
    def userdata_index(self) -> int:
        return self.userdata.index


@dataclass(frozen=True)
class LayoutPlan:
    original: GPT
    gpt: GPT

    @property
    def new_primary(self):
        return self.gpt.primary

    @property
    def new_backup(self):
        return self.gpt.backup

    @property
    def summary_rows(self):
        u_idx = self.gpt.userdata_index
        return [f"{p.index:2} {p.name:14} {p.first_lba}..{p.last_lba}  "
                f"{p.size_bytes / GIB:.3f} GiB"
                for p in self.gpt.partitions.values() if p.index >= u_idx]

    def sgdisk_commands(self, disk="/dev/block/sda"):
        if self.original == self.gpt:
            return []
        u_idx = self.original.userdata_index
        args = ["sgdisk", "--set-alignment=1"]
        args.extend(f"--delete={i}" for i in sorted(self.original.partitions, reverse=True)
                    if i >= u_idx)
        for i, p in self.gpt.partitions.items():
            if i >= u_idx:
                args.extend([f"--new={i}:{p.first_lba}:{p.last_lba}",
                             f"--change-name={i}:{p.name}", f"--typecode={i}:{p.type_guid}",
                             f"--partition-guid={i}:{p.guid}",
                             f"--attributes={i}:=:0x{p.attributes:016x}"])
        return [args + [str(disk)]]


def region_sizes(header):
    """先限制数组大小，再根据主表头读取两端扇区。"""
    _require(len(header) == SECTOR and header[:8] == b"EFI PART", "GPT 头无效")
    here, other, _first, last = struct.unpack_from("<4Q", header, 24)
    count, size = struct.unpack_from("<II", header, 80)
    _require(count >= 6 and size >= 128 and size & (size - 1) == 0
             and count * size <= 16 << 20, "GPT 分区数组大小无效")
    blocks = (count * size + SECTOR - 1) // SECTOR
    # 高通出厂 32 项 GPT 在尾部仍预留 4 个 4 KiB 扇区，备分区数组常位于 last_usable_lba + 1。
    backup_sectors = blocks + 1
    if here == 1 and other > last:
        tail_span = other - last
        _require(blocks + 1 <= tail_span <= (16 << 20) // SECTOR + 1, "GPT 备份区域大小无效")
        backup_sectors = tail_span
    return blocks + 2, backup_sectors


def _check_header(header, total, primary):
    (_, rev, length, checksum, reserved, here, other, first, last,
     guid, array_lba, count, size, array_crc) = _HEADER.unpack_from(header)
    _require(count >= 6 and size >= 128 and size & (size - 1) == 0
             and count * size <= 16 << 20, "GPT 分区数组大小无效")
    blocks = (count * size + SECTOR - 1) // SECTOR
    _require(rev == 0x10000 and _HEADER.size <= length <= SECTOR and not reserved,
             "GPT 头格式无效")
    _require(crc32(header[:16] + bytes(4) + header[20:length]) == checksum, "GPT 头 CRC 错误")
    array_ok = (array_lba == 2) if primary else (last < array_lba <= total - 1 - blocks)
    _require((here, other) == ((1, total - 1) if primary else (total - 1, 1))
             and array_ok
             and blocks + 2 <= first <= last < total - 1 - blocks and any(guid),
             "GPT LBA 或磁盘 GUID 无效")
    return (first, last, guid, count, size, array_crc), array_lba


def default_android_gib(total_bytes: int) -> int:
    """按 UFS 总容量选择默认的 Android userdata 分区大小（GiB）。"""
    if total_bytes >= 400 * GIB:
        return 128
    if total_bytes >= 200 * GIB:
        return 64
    return 32


def parse_gpt(primary_bytes, backup_bytes, total_sectors, sector_size=4096):
    _require(sector_size == SECTOR and total_sectors >= MIN_SECTORS,
             f"需要 4 KiB 扇区和至少 {CFG['min_storage_gib']} GiB")
    primary, backup = bytes(primary_bytes), bytes(backup_bytes)
    mbr = primary[:SECTOR]
    _require(len(mbr) >= 512, "保护 MBR 无效")
    start_lba, mbr_sectors = struct.unpack_from("<II", mbr, 454)
    _require(mbr[510:512] == b"\x55\xaa" and mbr[446] == 0 and mbr[450] == 0xee
             and start_lba == 1 and mbr_sectors in (min(total_sectors - 1, 0xffffffff), 0xffffffff)
             and not any(mbr[462:510]), "保护 MBR 无效")
    header = primary[SECTOR:2 * SECTOR]
    a, b = region_sizes(header)
    _require((len(primary), len(backup)) == (a * SECTOR, b * SECTOR), "GPT 区域长度错误")
    values, _ = _check_header(header, total_sectors, True)
    backup_values, backup_array_lba = _check_header(backup[-SECTOR:], total_sectors, False)
    _require(values == backup_values, "主备 GPT 头不一致")
    first, last, guid, count, size, checksum = values
    entries = primary[2 * SECTOR:2 * SECTOR + count * size]
    backup_base_lba = total_sectors - b
    backup_offset = (backup_array_lba - backup_base_lba) * SECTOR
    _require(0 <= backup_offset and backup_offset + count * size <= len(backup) - SECTOR,
             "备 GPT 分区数组偏移越界")
    backup_entries = backup[backup_offset:backup_offset + count * size]
    _require(entries == backup_entries and crc32(entries) == checksum, "主备 GPT 数组或 CRC 错误")
    parts = {}
    seen = set()
    for i in range(count):
        raw = entries[i * size:(i + 1) * size]
        kind, ident, start, end, flags, name = _ENTRY.unpack_from(raw)
        if not any(kind):
            continue
        name = name.decode("utf-16-le").rstrip("\0")
        _require("\0" not in name and first <= start <= end <= last
                 and any(ident) and ident not in seen, f"GPT 分区 {i+1} 无效")
        seen.add(ident)
        parts[i+1] = Partition(i+1, name, start, end, _guid(kind), _guid(ident), flags, raw)
    previous = first - 1
    for part in sorted(parts.values(), key=lambda p: p.first_lba):
        _require(part.first_lba > previous, "GPT 分区重叠")
        previous = part.last_lba
    userdata_matches = [p for p in parts.values() if p.name == "userdata"]
    _require(len(userdata_matches) == 1, "GPT 必须包含唯一的 userdata 分区")
    u_part = userdata_matches[0]
    u_idx = u_part.index
    _require(u_idx >= 2 and count >= u_idx + len(TAIL), "GPT 分区表槽位不足以容纳双系统分区")
    _require(all(i in parts and parts[i].last_lba < u_part.first_lba for i in range(1, u_idx)),
             "保护分区或 userdata 起点错误")
    _require(all(p.name not in {"userdata", *(spec[0] for spec in TAIL)}
                 for i, p in parts.items() if i < u_idx), "保护分区名称冲突")
    return GPT(primary, backup, total_sectors, _guid(guid), first, last, count, size, parts)


def detect_layout(gpt):
    parts = gpt.partitions
    n = len(parts)
    u_idx = gpt.userdata_index
    _require(set(parts) == set(range(1, n + 1)) and parts[n].last_lba == gpt.last_usable_lba,
             "分区编号或尾部范围异常")
    if n == u_idx:
        return "stock"
    _require(n in (u_idx + 3, u_idx + 4), "未知分区布局")
    specs = TAIL if n == u_idx + 4 else (TAIL[0], *TAIL[2:])
    for i, (name, kind, size) in enumerate(specs, u_idx + 1):
        part = parts[i]
        _require(part.name == name and part.first_lba == parts[i-1].last_lba + 1
                 and (part.size_bytes >= size if i == n else part.size_bytes == size)
                 and (name not in ("macos_nvram", "unixnu-boot") or part.type_guid == kind),
                 f"{name} 分区不匹配")
    return "installed_v2" if n == u_idx + 4 else "installed_legacy"


def _rebuild(primary, backup, entries):
    backup_hdr_offset = len(backup) - SECTOR
    backup_here = struct.unpack_from("<Q", backup, backup_hdr_offset + 24)[0]
    backup_array_lba = struct.unpack_from("<Q", backup, backup_hdr_offset + 72)[0]
    backup_base_lba = backup_here + 1 - len(backup) // SECTOR
    backup_start = (backup_array_lba - backup_base_lba) * SECTOR
    _require(0 <= backup_start and backup_start + len(entries) <= backup_hdr_offset,
             "备 GPT 分区数组偏移越界")
    for region, offset, start in ((primary, SECTOR, 2 * SECTOR), (backup, backup_hdr_offset, backup_start)):
        region[start:start+len(entries)] = entries
        length = struct.unpack_from("<I", region, offset + 12)[0]
        struct.pack_into("<I", region, offset + 88, crc32(entries))
        struct.pack_into("<I", region, offset + 16, 0)
        struct.pack_into("<I", region, offset + 16, crc32(region[offset:offset+length]))
    return bytes(primary), bytes(backup)


def _entry(kind, guid, first, last, name, size):
    return _ENTRY.pack(UUID(kind).bytes_le, guid.bytes_le, first, last, 0,
                       name.encode("utf-16-le")).ljust(size, b"\0")


def build_synthetic_gpt(total_sectors=60_817_408, *, userdata_first_lba=START,
                        userdata_index=USER, disk_guid=None,
                        layout="stock", sector_size=4096):
    """生成独立主备区，支持任意合法 userdata 分区编号与起始 LBA。"""
    _require(sector_size == SECTOR, "需要 4096 字节扇区")
    disk = UUID(str(disk_guid)) if disk_guid else uuid4()
    primary, backup = bytearray(6 * SECTOR), bytearray(5 * SECTOR)
    struct.pack_into("<B3sB3sII", primary, 446, 0, b"\0\2\0", 0xee, b"\xff"*3,
                     1, min(total_sectors-1, 0xffffffff))
    primary[510:512] = b"\x55\xaa"
    end = total_sectors - 6
    for region, offset, here, other, array in (
            (primary, SECTOR, 1, total_sectors-1, 2),
            (backup, 4 * SECTOR, total_sectors-1, 1, total_sectors-5)):
        _HEADER.pack_into(region, offset, b"EFI PART", 0x10000, _HEADER.size, 0, 0,
                          here, other, 6, end, disk.bytes_le, array, 128, 128, 0)
    entries = bytearray(128 * 128)
    for i in range(1, userdata_index):
        entries[(i-1)*128:i*128] = _entry(ANDROID, uuid4(), i*128, i*128+127, f"part{i}", 128)
    entries[(userdata_index-1)*128:userdata_index*128] = _entry(
        ANDROID, uuid4(), userdata_first_lba, end, "userdata", 128)
    raw = _rebuild(primary, backup, entries)
    if layout == "stock":
        return raw
    _require(layout in ("installed_legacy", "installed_v2"), "未知布局")
    plan = plan_layout(parse_gpt(*raw, total_sectors))
    if layout == "installed_v2":
        return plan.new_primary, plan.new_backup
    entries[:] = plan.new_primary[2*SECTOR:]
    nvram_slot = userdata_index + 1  # 0-based index of macos_nvram (userdata_index + 2 in 1-based)
    entries[nvram_slot*128:(nvram_slot+3)*128] = entries[(nvram_slot+1)*128:(nvram_slot+3)*128] + bytes(128)
    for idx in (nvram_slot, nvram_slot + 1):
        start, last = struct.unpack_from("<QQ", entries, idx*128 + 32)
        delta = TAIL[1][2] // SECTOR
        struct.pack_into("<QQ", entries, idx*128 + 32, start-delta, last-delta if idx == nvram_slot else last)
    return _rebuild(primary, backup, entries)


def pure_macos_esp_lba(gpt):
    """返回纯 macOS 单系统布局（4 GiB Android 占位）的确定性 ESP 起始 LBA。"""
    u_start = gpt.userdata.first_lba
    return (u_start + MIN_PURE_MACOS_ANDROID_GIB * GIB // SECTOR + ALIGN - 1) // ALIGN * ALIGN


def plan_verified_v2_at_esp_lba(gpt, start):
    """按已核验的起始 LBA 重建 v2 布局：精确匹配纯 macOS 起点时允许 4 GiB 占位，其余仍严守 24 GiB 下限。"""
    if type(start) is int and start == pure_macos_esp_lba(gpt):
        return plan_at_esp_lba(gpt, start, min_android_gib=MIN_PURE_MACOS_ANDROID_GIB)
    return plan_at_esp_lba(gpt, start)


def plan_layout(gpt, *, macos_gib=None, android_gib=None, keep_existing=False, pure_macos=False):
    current = detect_layout(gpt)
    u_part = gpt.userdata
    u_start = u_part.first_lba
    _require(sum(x is not None for x in (macos_gib, android_gib)) + bool(keep_existing) + bool(pure_macos) <= 1,
             "分区大小选项互斥")
    if keep_existing:
        _require(current != "stock" and u_part.size_bytes >= MIN_PURE_MACOS_ANDROID_GIB * GIB,
                 "没有可保留的安装布局")
        return LayoutPlan(gpt, gpt)
    for value in (macos_gib, android_gib):
        _require(value is None or type(value) is int and value > 0, "容量必须为正整数")
    end = gpt.last_usable_lba + 1
    if pure_macos:
        return plan_at_esp_lba(gpt, pure_macos_esp_lba(gpt), min_android_gib=MIN_PURE_MACOS_ANDROID_GIB)
    if macos_gib is not None:
        # macos_gib 是四个分区的总预算，向前对齐以保证至少分到请求的容量。
        start = (end - macos_gib * GIB // SECTOR) // ALIGN * ALIGN
    else:
        if android_gib is None:
            android_gib = default_android_gib(gpt.total_sectors * SECTOR)
        start = (u_start + android_gib * GIB // SECTOR + ALIGN - 1) // ALIGN * ALIGN
    return plan_at_esp_lba(gpt, start)


def interrupted_install_tables(primary, backup, total):
    """Recognize only a stock primary and the exact deterministic v2 secondary."""
    _require(len(primary) >= 2 * SECTOR and len(backup) >= SECTOR and
             backup[-SECTOR:][:8] == b"EFI PART", "缺少有效的两份 GPT 头")
    header = primary[SECTOR:2 * SECTOR]
    a, b = region_sizes(header)
    _require((len(primary), len(backup)) == (a * SECTOR, b * SECTOR), "GPT 区域长度错误")
    p, _ = _check_header(header, total, True)
    q, lba = _check_header(backup[-SECTOR:], total, False)
    _require(p[:-1] == q[:-1] and p[-1] != q[-1], "分区表不属于同一磁盘或未发生切换")
    count, size = p[3:5]
    entries = primary[2 * SECTOR:2 * SECTOR + count * size]
    original = _rebuild(bytearray(primary), bytearray(backup), entries)
    _require(original[0] == primary, "原厂主表摘要不符")
    stock = parse_gpt(*original, total)
    _require(detect_layout(stock) == "stock" and stock.userdata_index < count, "非原厂主表")
    offset = (lba - total + b) * SECTOR
    _require(0 <= offset and offset + count * size <= len(backup) - SECTOR, "备表数组越界")
    esp_lba = _ENTRY.unpack_from(backup, offset + stock.userdata_index * size)[2]
    target = plan_verified_v2_at_esp_lba(stock, esp_lba).gpt
    _require(target.backup == backup, "备表与原厂表推导出的安装目标不符")
    return stock, target


def plan_at_esp_lba(gpt, start, *, min_android_gib=None):
    """Recreate the deterministic v2 entries from a verified stock table."""
    _require(not any(p.name in {"boot_a", "boot_b"} for p in gpt.partitions.values()),
             "主盘含引导槽，不支持在同一 LUN 上重分区")
    u_idx = gpt.userdata_index
    u_start = gpt.userdata.first_lba
    end = gpt.last_usable_lba + 1
    android_floor = CFG["min_android_gib"] if min_android_gib is None else min_android_gib
    _require(type(start) is int and start % ALIGN == 0 and u_idx + len(TAIL) <= gpt.entry_count,
             "ESP 对齐或分区表容量无效")
    _require((start - u_start) * SECTOR >= android_floor * GIB, f"Android 至少需要 {android_floor} GiB")
    _require((end - start) * SECTOR >= sum(s[2] for s in TAIL), "数据分区至少需要 32 GiB")
    size = gpt.entry_size
    entries = bytearray(gpt.primary[2*SECTOR:2*SECTOR + size*gpt.entry_count])
    struct.pack_into("<Q", entries, (u_idx-1)*size + 40, start-1)
    for i, (name, kind, length) in enumerate(TAIL, u_idx+1):
        stop = end if name == "unixnu-data" else start + length // SECTOR
        ident = uuid5(UUID(gpt.disk_guid), name)
        entries[(i-1)*size:i*size] = _entry(kind, ident, start, stop-1, name, size)
        start = stop
    raw = _rebuild(bytearray(gpt.primary), bytearray(gpt.backup), entries)
    result = parse_gpt(*raw, gpt.total_sectors)
    _require(detect_layout(result) == "installed_v2" and all(
        result.partitions[i].raw == gpt.partitions[i].raw for i in range(1, u_idx)),
        "保护分区发生变化")
    return LayoutPlan(gpt, result)
