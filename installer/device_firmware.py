# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在平板内存中以只读方式从本机原厂分区提取 Linux 安装器与 macOS 运行时固件。"""

import argparse
from contextlib import contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from installer import baseline

FDT_MAGIC = 0xD00DFEED
DTBO_MAGIC = 0xD7B7AB1E
LP_METADATA_GEOMETRY_MAGIC = 0x616C4467
LP_METADATA_GEOMETRY_SIZE = 4096
LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_TARGET_TYPE_LINEAR = 0
LP_PARTITION_STRUCT = struct.Struct("<36sIIII")
LP_EXTENT_STRUCT = struct.Struct("<QIQI")
LP_BLOCK_DEVICE_STRUCT = struct.Struct("<QIIQ36sI")
SUPPORTED_GMU_HFI_VERSION = 0x20060001
GMU_DTCM_HFI_VERSION_ADDR = 0x10004000 + 0xFFC * 4
GMU_REGIONS = ((0, 0x4000, 1), (0x4000, 0xFFC000, 2), (0x10004000, 0x4000, 3))
NVT_MAX_PARTITIONS = 64
SENSOR_REGISTRY_MAGIC = b"PSNSREG1"
MAX_SENSOR_REGISTRY_BYTES = 2 << 20
MAX_SENSOR_REGISTRY_ENTRIES = 2048
DEFAULT_UPSTREAM_ATH12K_DIR = "/opt/caihong/upstream-ath12k"
LEGACY_UPSTREAM_ATH12K_DIR = "/run/upstream-ath12k"
STAGED_SLOT_MARKER = ".staged-slot.json"
EARLIEST_VALID_UTC = 1735689600  # 2025-01-01T00:00:00Z
MAX_RAW_PMIC_COUNTER = 10 * 365 * 86400  # 原始 PMIC 秒计数器上限（排除已叠加 Epoch 偏移的日历秒数）


def detect_active_slot(abl_cmdline_path="/run/caihong/abl-cmdline",
                       proc_cmdline_path="/proc/cmdline", *,
                       strict: bool = False) -> str:
    """统一从 ABL 与内核启动参数识别活动槽位；冲突时报错，strict=True 时缺失也报错。"""
    chunks = []
    for candidate in (abl_cmdline_path, proc_cmdline_path):
        if not candidate:
            continue
        try:
            chunks.append(Path(candidate).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return baseline.parse_active_slot_from_cmdline(
        "\n".join(chunks),
        strict=strict,
        default=None if strict else "a",
    )


def _iter_fdt_nodes(data: bytes):
    if len(data) < 40:
        raise ValueError("FDT 数据过短")
    magic, size, off_struct, off_strings, _, _, _, _, size_strings, size_struct = struct.unpack_from(
        ">10I", data, 0
    )
    if magic != FDT_MAGIC or size > len(data) or off_struct + size_struct > size or off_strings + size_strings > size:
        raise ValueError("FDT 头部无效")
    at, end = off_struct, off_struct + size_struct
    names_end = off_strings + size_strings
    stack = []
    props_stack = []
    while at + 4 <= end:
        token, = struct.unpack_from(">I", data, at)
        at += 4
        if token == 1:
            stop = data.index(b"\0", at, end)
            stack.append(data[at:stop].decode("utf-8", "replace"))
            props_stack.append({})
            at = (stop + 4) & ~3
        elif token == 2:
            if not stack:
                raise ValueError("FDT 节点层级错误")
            yield "/".join(stack) or "/", props_stack.pop()
            stack.pop()
        elif token == 3:
            length, nameoff = struct.unpack_from(">II", data, at)
            at += 8
            if at + length > end or nameoff >= size_strings or not stack:
                raise ValueError("FDT 属性越界")
            stop = data.index(b"\0", off_strings + nameoff, names_end)
            name = data[off_strings + nameoff:stop].decode("utf-8", "replace")
            props_stack[-1][name] = data[at:at + length]
            at = (at + length + 3) & ~3
        elif token == 4:
            continue
        elif token == 9:
            return
        else:
            raise ValueError("未知的 FDT 令牌")
    raise ValueError("FDT 缺少结束令牌")


def parse_fdt_memory_banks(fdt_bytes: bytes) -> list[tuple[int, int]]:
    """从设备树 /memory 节点提取物理内存段 (base, size) 列表。"""
    addr_cells = 2
    size_cells = 2
    mem_regs: list[bytes] = []
    for node_path, props in _iter_fdt_nodes(fdt_bytes):
        if node_path == "/":
            if "#address-cells" in props and len(props["#address-cells"]) == 4:
                addr_cells = struct.unpack(">I", props["#address-cells"])[0]
            if "#size-cells" in props and len(props["#size-cells"]) == 4:
                size_cells = struct.unpack(">I", props["#size-cells"])[0]
        leaf = node_path.strip("/").split("/")[-1]
        dev_type = props.get("device_type", b"").rstrip(b"\0")
        if (leaf == "memory" or leaf.startswith("memory@") or dev_type == b"memory") and "reg" in props:
            status = props.get("status")
            if status is not None and status not in (b"ok\0", b"okay\0"):
                continue
            mem_regs.append(props["reg"])
    if addr_cells not in (1, 2) or size_cells not in (1, 2):
        raise ValueError("FDT 内存地址单元宽度不受支持")
    stride = (addr_cells + size_cells) * 4
    banks: list[tuple[int, int]] = []
    for reg in mem_regs:
        if len(reg) < stride or len(reg) % stride:
            continue
        for pos in range(0, len(reg), stride):
            if addr_cells == 2:
                base = struct.unpack_from(">Q", reg, pos)[0]
            else:
                base = struct.unpack_from(">I", reg, pos)[0]
            if size_cells == 2:
                size = struct.unpack_from(">Q", reg, pos + addr_cells * 4)[0]
            else:
                size = struct.unpack_from(">I", reg, pos + addr_cells * 4)[0]
            if size > 0:
                banks.append((base, size))
    if not banks:
        raise ValueError("FDT 中未找到有效的物理内存段")
    return sorted(banks)


def validate_nt36532_firmware(payload: bytes) -> None:
    """按内核 NvtProtocol nvt_fw_parse 与 PadTouchGpio 规则校验 NT36532 无闪存触控固件包结构。"""
    size = len(payload)
    if not (65536 <= size <= 524288):
        raise ValueError(f"NT36532 触控固件大小超出合法范围: {size}")
    end, = struct.unpack_from("<I", payload, 0)
    if end < 0x30 or end > size:
        raise ValueError(f"NT36532 触控固件分区表头边界无效: {end:#x}")
    cascade_2nd = (payload[0x20] & 0x02) >> 1
    info_sec_num = 0
    pos = 0x30
    if cascade_2nd:
        while pos < end // 2:
            info_sec_num += 1
            pos += 0x10
        info_sec_num += 1
    else:
        while pos < end:
            info_sec_num += 1
            pos += 0x10
    ovly_info = (payload[0x28] & 0x10) >> 4
    ovly_sec_num = (payload[0x28] & 0x0F) if ovly_info else 0
    partition_count = 2 + ovly_sec_num + info_sec_num
    if not (2 <= partition_count <= NVT_MAX_PARTITIONS):
        raise ValueError(f"NT36532 触控固件分段数量超出上限: {partition_count}")

    find_bin_header = False
    dlm_bin_addr = 0
    ilm_size = 0
    ilm_bin_addr = 0
    for idx in range(partition_count):
        if idx < 2:
            bin_addr, _sram_addr, part_size = struct.unpack_from("<III", payload, idx * 12)
            if idx == 0:
                ilm_bin_addr, ilm_size = bin_addr, part_size
            else:
                dlm_bin_addr = bin_addr
        elif idx < 2 + info_sec_num:
            rec_pos = (0x30 + 0x10 * (idx - 2)) if not find_bin_header else (end - 0x10 if cascade_2nd else 0x30 + 0x10 * (idx - 2))
            if rec_pos + 16 > size:
                raise ValueError("NT36532 触控固件 Info 分段头越界")
            _sram_addr, part_size, bin_addr, _crc = struct.unpack_from("<IIII", payload, rec_pos)
            if bin_addr < end and part_size != 0:
                find_bin_header = True
        else:
            rec_pos = dlm_bin_addr + 0x10 * (idx - 2 - info_sec_num)
            if rec_pos + 16 > size:
                raise ValueError("NT36532 触控固件 Ovly 分段头越界")
            _sram_addr, part_size, bin_addr, _crc = struct.unpack_from("<IIII", payload, rec_pos)
        if bin_addr + part_size > size:
            raise ValueError(f"NT36532 触控固件第 {idx} 分段越界")
    if ilm_size == 0 or not any(payload[ilm_bin_addr:ilm_bin_addr + min(ilm_size, 4096)]):
        raise ValueError("NT36532 触控固件缺少有效的 ILM 主代码段")


def validate_a750_gmu_firmware(payload: bytes) -> None:
    """按内核 AdrenoFirmwarePlanGmu 与 PadA750HfiStartup 校验 GMU 块结构及 DTCM HFI 2.6.1 协议字。"""
    total = len(payload)
    if total < 16384:
        raise ValueError(f"Adreno 750 GMU 固件过短: {total} 字节")
    offset = 0
    blocks: list[tuple[int, int, int, int]] = []
    while offset < total:
        if total - offset < 16:
            raise ValueError("GMU 固件块头截断")
        addr, length, _btype, _bval = struct.unpack_from("<IIII", payload, offset)
        if length > total - offset - 16:
            raise ValueError("GMU 固件块载荷越界")
        region_id = 0
        if length > 0:
            if (addr & 3) or (length & 3) or addr + length > 0x100000000:
                raise ValueError("GMU 固件块地址或长度未按 4 字节对齐")
            for r_base, r_bytes, r_id in GMU_REGIONS:
                if r_base <= addr and addr + length <= r_base + r_bytes:
                    region_id = r_id
                    break
            if region_id == 0:
                raise ValueError(f"GMU 固件块地址未映射: {addr:#x}+{length:#x}")
        blocks.append((addr, length, offset + 16, region_id))
        if len(blocks) > 32:
            raise ValueError("GMU 固件块数量超出 32 块上限")
        offset += 16 + length
    if not any(length > 0 and r_id in (1, 2) for _a, length, _p, r_id in blocks):
        raise ValueError("GMU 固件缺少有效的指令块")
    dtcm_matches = [
        (addr, p_off) for addr, length, p_off, _r in blocks
        if addr <= GMU_DTCM_HFI_VERSION_ADDR and GMU_DTCM_HFI_VERSION_ADDR + 4 <= addr + length
    ]
    if len(dtcm_matches) != 1:
        raise ValueError("GMU 固件缺少唯一的 DTCM HFI 版本信息字")
    blk_addr, blk_off = dtcm_matches[0]
    hfi_ver, = struct.unpack_from("<I", payload, blk_off + (GMU_DTCM_HFI_VERSION_ADDR - blk_addr))
    if hfi_ver != SUPPORTED_GMU_HFI_VERSION:
        raise ValueError(
            f"本机 GMU 固件 HFI 协议版本 {hfi_ver:#x} 与当前内核要求的 {SUPPORTED_GMU_HFI_VERSION:#x} 不兼容"
        )


def validate_a750_sqe_firmware(payload: bytes) -> None:
    """按内核 PadA750GpuDma padA750LoadSqeBytes 校验 SQE 微码对齐与长度范围。"""
    size = len(payload)
    if size <= 4 or (size & 3) != 0:
        raise ValueError(f"Adreno 750 SQE 固件长度无效或未按 4 字节对齐: {size}")
    body = size - 4
    if not (4096 <= body <= 0x20000):
        raise ValueError(f"Adreno 750 SQE 固件微码载荷大小超出合法范围: {body}")
    if struct.unpack_from("<I", payload, 0)[0] == 0 or not any(payload[4:4 + min(body, 4096)]):
        raise ValueError("Adreno 750 SQE 固件头部或微码体为空")


def validate_a750_zap_firmware(payload: bytes) -> None:
    """按内核 PadA750Zap padLoadA750Zap 校验小端 ELF32 MBN 头部、哈希段与重定位加载段。"""
    zap_size = len(payload)
    if zap_size < 52 or payload[:7] != b"\x7fELF\x01\x01\x01":
        raise ValueError("Adreno 750 ZAP 固件不是有效的小端 ELF32 MBN")
    phoff, = struct.unpack_from("<I", payload, 28)
    phentsize, phnum = struct.unpack_from("<HH", payload, 42)
    if phentsize != 32 or not (2 <= phnum <= 16) or phoff > zap_size or phentsize * phnum > zap_size - phoff:
        raise ValueError("Adreno 750 ZAP 固件 ELF32 程序头表无效")

    def read_ph(idx: int) -> tuple[int, ...]:
        return struct.unpack_from("<8I", payload, phoff + idx * 32)

    ph0 = read_ph(0)
    if ph0[0] == 1 or ph0[1] != 0 or ph0[4] < phoff + phentsize * phnum or ph0[4] > zap_size:
        raise ValueError("Adreno 750 ZAP 固件首段元数据头范围无效")

    hash_ph = None
    load_ph = None
    for idx in range(1, phnum):
        ph = read_ph(idx)
        is_hash = ((ph[6] >> 24) & 7) == 2
        if is_hash:
            if hash_ph is not None:
                raise ValueError("Adreno 750 ZAP 固件包含重复的哈希段")
            hash_ph = ph
        elif ph[0] == 1 and ph[5] != 0:
            if load_ph is not None:
                raise ValueError("Adreno 750 ZAP 固件包含重复的可加载段")
            load_ph = ph
    if hash_ph is None or load_ph is None:
        raise ValueError("Adreno 750 ZAP 固件缺少必需的哈希段或加载段")

    metadata_bytes = ph0[4] + hash_ph[4]
    hash_off, hash_bytes = hash_ph[1], hash_ph[4]
    load_off, load_paddr, load_filesz, load_memsz, load_flags = (
        load_ph[1], load_ph[3], load_ph[4], load_ph[5], load_ph[6]
    )
    if (metadata_bytes == 0 or metadata_bytes > 16384
            or hash_off > zap_size or hash_bytes > zap_size - hash_off
            or load_off > zap_size or load_filesz == 0 or load_filesz > zap_size - load_off
            or load_filesz > load_memsz or not (load_flags & (1 << 27))
            or (load_paddr & 4095) != 0):
        raise ValueError("Adreno 750 ZAP 固件段边界、重定位属性或物理页对齐无效")


def _extract_nt36532_from_fdt(fdt_bytes: bytes) -> bytes | None:
    fallback: bytes | None = None
    for node_path, props in _iter_fdt_nodes(fdt_bytes):
        status = props.get("status")
        if status is not None and status not in (b"ok\0", b"okay\0"):
            continue
        payload = props.get("firmware-data-0")
        if not payload or len(payload) < 65536:
            continue
        raw_compat = props.get("compatible")
        if raw_compat is not None:
            if b"novatek,nf_nt36532" in raw_compat.split(b"\0"):
                validate_nt36532_firmware(payload)
                return payload
            continue
        leaf = node_path.rsplit("/", 1)[-1].lower()
        if fallback is None and leaf.startswith("nt36532"):
            validate_nt36532_firmware(payload)
            fallback = payload
    return fallback


def extract_nt36532_from_dtbo(dtbo_bytes: bytes, *, live_fdt_bytes: bytes | None = None) -> bytes:
    """优先从本机生效 FDT 提取 NT36532 触控固件，缺失时再遍历单棵 FDT 或 Android DTBO 表。"""
    if live_fdt_bytes:
        with suppress(ValueError):
            live_found = _extract_nt36532_from_fdt(live_fdt_bytes)
            if live_found is not None:
                return live_found
    if len(dtbo_bytes) < 40:
        raise ValueError("DTBO 数据过短")
    magic, = struct.unpack_from(">I", dtbo_bytes, 0)
    if magic == FDT_MAGIC:
        found = _extract_nt36532_from_fdt(dtbo_bytes)
        if found is not None:
            return found
        raise ValueError("FDT 中未找到有效的 NT36532 触控固件")
    if magic != DTBO_MAGIC:
        raise ValueError("输入既不是 FDT 也不是 Android DTBO 表")
    _, total, header_size, entry_size, count, entries_off, _, version = struct.unpack_from(">8I", dtbo_bytes, 0)
    if version != 0 or header_size < 32 or entry_size < 32 or total > len(dtbo_bytes):
        raise ValueError("Android DTBO 表头无效")
    if entries_off + count * entry_size > total:
        raise ValueError("Android DTBO 条目表越界")
    for idx in range(count):
        length, offset = struct.unpack_from(">II", dtbo_bytes, entries_off + idx * entry_size)
        if not length or offset + length > total:
            continue
        try:
            found = _extract_nt36532_from_fdt(dtbo_bytes[offset:offset + length])
        except ValueError:
            continue
        if found is not None:
            return found
    raise ValueError("DTBO 表中未找到有效的 NT36532 触控固件")


def _read_lp_geometry(stream) -> tuple[int, int]:
    """按 AOSP liblp 规范读取主几何头（偏移 4096）或备几何头（偏移 8192）并强制验证对齐与非零 SHA-256。"""
    last_error = "super 分区几何头无效"
    for geom_offset in (LP_METADATA_GEOMETRY_SIZE, LP_METADATA_GEOMETRY_SIZE * 2):
        stream.seek(geom_offset)
        raw = stream.read(LP_METADATA_GEOMETRY_SIZE)
        if len(raw) < 52:
            last_error = "super 分区几何头截断"
            continue
        g_magic, g_size, g_checksum, metadata_max_size, metadata_slot_count = struct.unpack_from(
            "<II32sII", raw, 0
        )
        if (g_magic != LP_METADATA_GEOMETRY_MAGIC or not 52 <= g_size <= len(raw)
                or metadata_max_size < 512 or (metadata_max_size % 512) != 0
                or metadata_max_size > (16 << 20)
                or not 1 <= metadata_slot_count <= 8):
            last_error = "super 分区 LpMetadata 几何头无效或未按 512 字节扇区对齐"
            continue
        if not any(g_checksum):
            last_error = "super 分区几何头缺少有效 SHA-256 摘要"
            continue
        zeroed = raw[:8] + bytes(32) + raw[40:g_size]
        if hashlib.sha256(zeroed).digest() != g_checksum:
            last_error = "super 分区几何头 SHA-256 校验失败"
            continue
        return metadata_max_size, metadata_slot_count
    raise ValueError(last_error)


def _infer_lp_slot_number(partition_name: str, slot: str | None, slot_count: int) -> int:
    chosen = None
    if slot is not None:
        chosen = baseline.normalize_slot(slot)
    elif partition_name.endswith("_a"):
        chosen = "a"
    elif partition_name.endswith("_b"):
        chosen = "b"
    idx = 1 if chosen == "b" else 0
    if idx >= slot_count:
        raise ValueError(f"super 分区仅含 {slot_count} 个元数据槽位，无法访问 {(chosen or 'a').upper()} 槽")
    return idx


def _try_parse_lp_slot(stream, header_offset: int, metadata_max_size: int,
                       metadata_slot_count: int,
                       partition_name: str, total_file_size: int) -> list[tuple[int, int]]:
    stream.seek(header_offset)
    raw_hdr = stream.read(256)
    if len(raw_hdr) < 128:
        raise ValueError("LpMetadata 头截断")
    h_magic, major, _minor, header_size, h_checksum, tables_size, t_checksum = struct.unpack_from(
        "<IHHI32sI32s", raw_hdr, 0
    )
    if (h_magic != LP_METADATA_HEADER_MAGIC or major != 10
            or header_size < 128 or header_size + tables_size > metadata_max_size):
        raise ValueError("LpMetadata 头格式无效")
    if header_size > len(raw_hdr):
        stream.seek(header_offset)
        raw_hdr = stream.read(header_size)
        if len(raw_hdr) != header_size:
            raise ValueError("LpMetadata 扩展头截断")
    else:
        raw_hdr = raw_hdr[:header_size]
    if not any(h_checksum):
        raise ValueError("LpMetadata 头部缺少有效 SHA-256 摘要")
    zeroed_hdr = raw_hdr[:12] + bytes(32) + raw_hdr[44:header_size]
    if hashlib.sha256(zeroed_hdr).digest() != h_checksum:
        raise ValueError("LpMetadata 头部 SHA-256 校验失败")

    part_off, part_num, part_esz = struct.unpack_from("<III", raw_hdr, 80)
    ext_off, ext_num, ext_esz = struct.unpack_from("<III", raw_hdr, 92)
    bdev_off, bdev_num, bdev_esz = struct.unpack_from("<III", raw_hdr, 116)
    if (part_esz < LP_PARTITION_STRUCT.size or ext_esz < LP_EXTENT_STRUCT.size
            or bdev_num < 1 or bdev_esz < LP_BLOCK_DEVICE_STRUCT.size):
        raise ValueError("LpMetadata 表项长度或块设备表无效")
    if (part_off + part_num * part_esz > tables_size
            or ext_off + ext_num * ext_esz > tables_size
            or bdev_off + bdev_num * bdev_esz > tables_size):
        raise ValueError("LpMetadata 分区或区段表越界")
    stream.seek(header_offset + header_size)
    tables = stream.read(tables_size)
    if len(tables) != tables_size:
        raise ValueError("LpMetadata 表数据截断")
    if tables_size > 0 and (not any(t_checksum) or hashlib.sha256(tables).digest() != t_checksum):
        raise ValueError("LpMetadata 表数据 SHA-256 校验失败")

    min_metadata_end_bytes = LP_METADATA_GEOMETRY_SIZE * 3 + metadata_max_size * metadata_slot_count * 2
    block_devices: list[tuple[int, int, str]] = []
    for idx in range(bdev_num):
        pos = bdev_off + idx * bdev_esz
        first_logical, _al, _ao, bdev_bytes, raw_bname, _bflags = LP_BLOCK_DEVICE_STRUCT.unpack_from(tables, pos)
        bname = raw_bname.split(b"\0", 1)[0].decode("utf-8", "replace")
        if (not bname or bname == "super") and first_logical * 512 < min_metadata_end_bytes:
            raise ValueError("LpMetadata 首逻辑扇区未覆盖全部主备元数据保护区")
        block_devices.append((first_logical, bdev_bytes, bname))

    target_part = None
    for idx in range(part_num):
        pos = part_off + idx * part_esz
        raw_name, _attrs, first_ext, num_ext, _group = LP_PARTITION_STRUCT.unpack_from(tables, pos)
        name = raw_name.split(b"\0", 1)[0].decode("utf-8", "replace")
        if name == partition_name:
            target_part = (first_ext, num_ext)
            break
    if target_part is None:
        raise ValueError(f"super 分区中未找到逻辑分区 {partition_name}")
    first_ext, num_ext = target_part
    if first_ext + num_ext > ext_num or num_ext == 0:
        raise ValueError(f"逻辑分区 {partition_name} 的区段索引越界")
    extents = []
    for idx in range(first_ext, first_ext + num_ext):
        pos = ext_off + idx * ext_esz
        num_sectors, target_type, target_data, target_source = LP_EXTENT_STRUCT.unpack_from(tables, pos)
        if target_type != LP_TARGET_TYPE_LINEAR or num_sectors == 0:
            raise ValueError(f"逻辑分区 {partition_name} 包含非线性的区段类型 {target_type}")
        if target_source >= bdev_num:
            raise ValueError(f"逻辑分区 {partition_name} 的块设备索引 {target_source} 越界")
        first_logical, bdev_size, label = block_devices[target_source]
        if label and label != "super":
            raise ValueError(f"逻辑分区 {partition_name} 引用了外部块设备 {label}")
        if target_data < first_logical:
            raise ValueError(f"逻辑分区 {partition_name} 区段侵入 super 元数据保护区")
        if bdev_size and (target_data + num_sectors) * 512 > bdev_size:
            raise ValueError(f"逻辑分区 {partition_name} 区段超出 super 声明容量")
        extents.append((num_sectors, target_data))
    return extents


def parse_lp_linear_extents(super_path: Path, partition_name: str, *,
                            slot: str | None = None) -> list[tuple[int, int]]:
    """按 AOSP liblp 标准布局解析 Android super 动态分区，支持双几何头、A/B 槽位偏移与主备元数据回退。"""
    super_path = Path(super_path)
    with super_path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        total_bytes = stream.tell()
        metadata_max_size, metadata_slot_count = _read_lp_geometry(stream)
        slot_num = _infer_lp_slot_number(partition_name, slot, metadata_slot_count)
        # AOSP GetPrimaryMetadataOffset / GetBackupMetadataOffset:
        # 0..4095 保留空白，4096..8191 主几何头，8192..12287 备几何头，12288 起为各槽主元数据与各槽备元数据。
        base = LP_METADATA_GEOMETRY_SIZE * 3
        primary_off = base + metadata_max_size * slot_num
        backup_off = base + metadata_max_size * (metadata_slot_count + slot_num)
        errors = []
        for off in (primary_off, backup_off):
            try:
                extents = _try_parse_lp_slot(
                    stream, off, metadata_max_size, metadata_slot_count, partition_name, total_bytes
                )
                for num_sec, phys_start in extents:
                    if total_bytes and (phys_start + num_sec) * 512 > total_bytes:
                        raise ValueError(f"逻辑分区 {partition_name} 区段超出 super 实际大小")
                return extents
            except ValueError as exc:
                errors.append(str(exc))
        raise ValueError(errors[0] if errors else f"无法解析 super 中的 {partition_name}")


def _format_dm_linear_table(super_dev: Path, extents: list[tuple[int, int]]) -> str:
    lines = []
    logical = 0
    for num_sectors, phys_start in extents:
        lines.append(f"{logical} {num_sectors} linear {super_dev} {phys_start}")
        logical += num_sectors
    return "\n".join(lines) + "\n"


@contextmanager
def mount_super_partition_ro(super_dev: Path, partition_name: str, *,
                             slot: str | None = None, runner=subprocess.run):
    """以只读方式通过 dmsetup 线性映射并挂载 super 中的 EROFS/EXT4 逻辑分区，退出时彻底清理。"""
    extents = parse_lp_linear_extents(super_dev, partition_name, slot=slot)
    table = _format_dm_linear_table(super_dev, extents)
    dm_name = f"caihong_ro_{re.sub(r'[^A-Za-z0-9_]', '_', partition_name)}_{os.getpid()}"
    dm_node = Path("/dev/mapper") / dm_name
    mnt = Path(tempfile.mkdtemp(prefix=f"caihong-{partition_name}-"))
    created = False
    mounted = False
    try:
        runner(["dmsetup", "create", "--readonly", dm_name], input=table, text=True, check=True,
               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        created = True
        for fs_type in ("erofs", "ext4"):
            res = runner(["mount", "-t", fs_type, "-o", "ro", str(dm_node), str(mnt)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0:
                mounted = True
                break
        if not mounted:
            raise RuntimeError(f"无法以只读方式挂载 {partition_name}")
        yield mnt
    finally:
        if mounted:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["umount", str(mnt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if created:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["dmsetup", "remove", dm_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with suppress(OSError):
            mnt.rmdir()


@contextmanager
def mount_vfat_ro(device_path: Path, *, runner=subprocess.run):
    """以只读方式挂载 VFAT 分区，退出时自动卸载。"""
    mnt = Path(tempfile.mkdtemp(prefix="caihong-vfat-"))
    mounted = False
    try:
        runner(["mount", "-t", "vfat", "-o", "ro", str(device_path), str(mnt)],
               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        mounted = True
        yield mnt
    finally:
        if mounted:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["umount", str(mnt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with suppress(OSError):
            mnt.rmdir()


@contextmanager
def mount_ext4_ro(device_path: Path, *, runner=subprocess.run):
    """以只读无日志恢复模式挂载 ext4 分区（如 persist），退出时自动卸载。"""
    mnt = Path(tempfile.mkdtemp(prefix="caihong-ext4-"))
    mounted = False
    try:
        runner(["mount", "-t", "ext4", "-o", "ro,noload", str(device_path), str(mnt)],
               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        mounted = True
        yield mnt
    finally:
        if mounted:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["umount", str(mnt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with suppress(OSError):
            mnt.rmdir()


def _copy_if_exists(src: Path, dst: Path, copied: list[str], root: Path) -> bool:
    if not src.is_file():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    copied.append(dst.relative_to(root).as_posix())
    return True


def _write_bytes(dst: Path, data: bytes, copied: list[str], root: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    copied.append(dst.relative_to(root).as_posix())


def extract_nt36532_from_fwup(data: bytes) -> bytes:
    """从 OnePlus FwUp 封装或裸二进制中提取 NT36532 触控固件负载。"""
    if len(data) < 65536:
        raise ValueError("NT36532 触控固件数据过短")
    if data[:4] == b"FwUp":
        if len(data) < 80:
            raise ValueError("FwUp 触控固件头部截断")
        payload_len, = struct.unpack_from("<I", data, 12)
        if payload_len < 65536 or 80 + payload_len > len(data):
            raise ValueError(f"FwUp 触控固件负载长度异常: {payload_len}")
        payload = data[80:80 + payload_len]
        validate_nt36532_firmware(payload)
        return payload
    validate_nt36532_firmware(data)
    return data


def _read_runtime_board_hints(abl_cmdline_path="/run/caihong/abl-cmdline",
                              dt_root="/proc/device-tree") -> tuple[str, str | None]:
    """从本机启动参数与设备树读取真实项目号与蓝牙板级扩展标识。"""
    project_id = "23926"
    board_ext: str | None = None
    with suppress(OSError):
        text = Path(abl_cmdline_path).read_text(encoding="utf-8", errors="replace")
        args = dict(item.split("=", 1) for item in text.split() if "=" in item)
        prj = (args.get("oplusboot.prjname") or args.get("androidboot.project_name") or "").strip()
        if prj:
            project_id = prj
        bt_hint = (args.get("oplusboot.bt_nvm") or args.get("androidboot.bt_board") or "").strip()
        if bt_hint:
            board_ext = bt_hint
    if board_ext is None and dt_root:
        dt = Path(dt_root)
        with suppress(OSError):
            bid_path = dt / "qcom,board-id"
            if bid_path.is_file():
                raw = bid_path.read_bytes()
                if len(raw) >= 4:
                    bid = struct.unpack_from(">I", raw, 0)[0] & 0xFF
                    if bid:
                        board_ext = f"b{bid:02x}"
    return project_id, board_ext


def _copy_first_existing(candidates: tuple[Path, ...], dst: Path, copied: list[str], root: Path) -> bool:
    if dst.is_file():
        return True
    for src in candidates:
        if _copy_if_exists(src, dst, copied, root):
            return True
    return False


def _extract_from_vendor_tree(mnt: Path, dest: Path, copied: list[str], *,
                              project_id: str = "23926") -> None:
    fw = mnt / "firmware"
    search_roots = (
        fw,
        fw / "qcom/sm8650/Oneplus/caihong",
        fw / "qcom/sm8650",
        mnt / "firmware_mnt/image",
    )
    for name in ("gen70900_sqe.fw", "gen70900_aqe.fw", "gmu_gen70900.bin"):
        _copy_first_existing(tuple(r / name for r in search_roots), dest / "qcom" / name, copied, dest)
    for name in ("gen70900_zap.mbn", "vpu33_4v.mbn"):
        _copy_first_existing(
            tuple(r / name for r in search_roots),
            dest / "qcom/sm8650/Oneplus/caihong" / name,
            copied,
            dest,
        )
    tp_dir = fw / "tp"
    if tp_dir.is_dir():
        # 优先选择匹配本机项目号目录与华星屏标识的固件，再回退其它合法 NT36532 固件。
        candidates = sorted(
            (p for p in tp_dir.rglob("FW_NT36532*") if p.is_file()),
            key=lambda p: (
                0 if project_id and project_id in p.parts else 1,
                0 if "HUAXING" in p.name.upper() or "CSOT" in p.name.upper() else 1,
                p.as_posix(),
            ),
        )
        for item in candidates:
            try:
                payload = extract_nt36532_from_fwup(item.read_bytes())
            except (OSError, ValueError):
                continue
            _write_bytes(dest / "novatek/odm-nt36532.bin", payload, copied, dest)
            break
    for bt_dir in (fw, mnt / "bt_firmware", mnt / "bt_firmware/image"):
        if not bt_dir.is_dir():
            continue
        _copy_if_exists(bt_dir / "hmtbtfw20.tlv", dest / "qca/hmtbtfw20.tlv", copied, dest)
        for item in sorted(bt_dir.glob("hmtnv20*")):
            if item.is_file():
                _copy_if_exists(item, dest / "qca" / item.name, copied, dest)


def pack_sensor_registry_blob(entries: dict[str, bytes]) -> bytes:
    """将本机传感器注册表文件字典打包为紧凑的 PSNSREG1 二进制表，严格对齐内核 PadFastRpc 2 MiB/2048 项上限。"""
    items = sorted((k.encode("utf-8"), bytes(v)) for k, v in entries.items()
                   if k and "/" not in k and "\0" not in k and 0 < len(k.encode("utf-8")) <= 127 and len(v) <= 65536)
    if len(items) > MAX_SENSOR_REGISTRY_ENTRIES:
        raise ValueError(f"传感器注册表项数 {len(items)} 超出内核 {MAX_SENSOR_REGISTRY_ENTRIES} 项上限")
    out = bytearray(SENSOR_REGISTRY_MAGIC)
    out.extend(struct.pack("<I", len(items)))
    for k_bytes, v_bytes in items:
        out.extend(struct.pack("<HI", len(k_bytes), len(v_bytes)))
        out.extend(k_bytes)
        out.extend(v_bytes)
    if len(out) > MAX_SENSOR_REGISTRY_BYTES:
        raise ValueError(f"传感器注册表编码后总长度 {len(out)} 字节超出内核 {MAX_SENSOR_REGISTRY_BYTES} 字节上限")
    return bytes(out)


def _extract_persist_sensors(labels: Path, dest: Path, copied: list[str], warnings: list[str], *,
                             runner=subprocess.run) -> None:
    persist_dev = labels / "persist"
    if not persist_dev.exists():
        return
    with mount_ext4_ro(persist_dev, runner=runner) as mnt:
        reg_dir = mnt / "sensors/registry/registry"
        if not reg_dir.is_dir():
            return
        entries: dict[str, bytes] = {}
        encoded_bytes = 12  # PSNSREG1 (8) + uint32 count (4)
        truncated = 0
        for item in sorted(reg_dir.iterdir()):
            if not item.is_file() or item.is_symlink():
                continue
            name_bytes = item.name.encode("utf-8")
            if not name_bytes or len(name_bytes) > 127 or "/" in item.name or "\0" in item.name:
                continue
            data = item.read_bytes()
            if not data or len(data) > 65536:
                if data:
                    truncated += 1
                continue
            wire_cost = 6 + len(name_bytes) + len(data)
            if len(entries) + 1 > MAX_SENSOR_REGISTRY_ENTRIES or encoded_bytes + wire_cost > MAX_SENSOR_REGISTRY_BYTES:
                truncated += 1
                continue
            entries[item.name] = data
            encoded_bytes += wire_cost
        if truncated:
            warnings.append(f"persist: 传感器注册表有 {truncated} 个超大或超预算条目被跳过（已控制在 2 MiB/2048 项以内）")
        if entries:
            _write_bytes(dest / "sensors/persist-registry.bin", pack_sensor_registry_blob(entries), copied, dest)


def _resolve_upstream_dir(upstream_dir: str | Path | None) -> Path:
    if upstream_dir is not None:
        explicit = Path(upstream_dir)
        if explicit.is_dir() or str(upstream_dir) != DEFAULT_UPSTREAM_ATH12K_DIR:
            return explicit
    primary = Path(DEFAULT_UPSTREAM_ATH12K_DIR)
    if primary.is_dir():
        return primary
    legacy = Path(LEGACY_UPSTREAM_ATH12K_DIR)
    if legacy.is_dir():
        return legacy
    return primary


def _visible_source_labels(labels: Path, slot: str) -> list[str]:
    names = ("super", f"dtbo_{slot}", f"modem_{slot}", f"bluetooth_{slot}", f"bt_firmware_{slot}", "persist")
    return [name for name in names if (labels / name).exists()]


def _has_complete_core_files(fw_dir: Path) -> bool:
    has_tp = (fw_dir / "novatek/odm-nt36532.bin").is_file() or (fw_dir / "novatek/DT-novatek-nt36532.bin").is_file()
    has_gpu = all(
        (fw_dir / rel).is_file()
        for rel in ("qcom/gmu_gen70900.bin", "qcom/gen70900_sqe.fw", "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn")
    )
    return has_tp and has_gpu


def _staged_slot_matches(fw_dir: Path, slot: str, labels: Path | None = None) -> tuple[bool, bool]:
    """返回 (same_slot, reusable_without_restage)。同槽但半成品时保留已有文件并补提缺失项；跨槽时清空。"""
    marker = fw_dir / STAGED_SLOT_MARKER
    if not marker.is_file():
        return False, False
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, False
    if not isinstance(meta, dict) or meta.get("slot") != slot:
        return False, False
    if labels is None:
        return True, True
    visible = _visible_source_labels(labels, slot)
    if not visible:
        return True, True
    if "complete" not in meta and "sources" not in meta:
        # 兼容手工预置的单测标记
        return True, True
    prev_sources = set(meta.get("sources") or ())
    complete = bool(meta.get("complete")) and _has_complete_core_files(fw_dir)
    no_new_sources = set(visible) <= prev_sources
    no_warnings = not meta.get("warnings")
    return True, (complete and no_new_sources and no_warnings)


def stage_linux_firmware(dest_dir="/run/fw", *, slot=None, labels_dir="/dev/disk/by-partlabel",
                         upstream_dir=DEFAULT_UPSTREAM_ATH12K_DIR,
                         live_fdt_path="/sys/firmware/fdt",
                         project_id: str | None = None,
                         runner=subprocess.run) -> dict:
    """在内存中组装主线 Linux 安装器与 macOS 运行时所需的动态固件目录，严格按活动槽隔离。"""
    dest = Path(dest_dir)
    labels = Path(labels_dir)
    upstream = _resolve_upstream_dir(upstream_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot()
    detected_prj, detected_bt_ext = _read_runtime_board_hints()
    effective_prj = project_id or detected_prj
    same_slot, _ = _staged_slot_matches(dest, slot, labels)
    if dest.exists() and not same_slot:
        # 切换槽位或存在未标记旧缓存时彻底清空，严禁跨槽混用旧固件。
        for child in list(dest.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    warnings: list[str] = []

    live_fdt: bytes | None = None
    if live_fdt_path:
        with suppress(OSError):
            fdt_p = Path(live_fdt_path)
            if fdt_p.is_file():
                live_fdt = fdt_p.read_bytes()

    # 1. 从本机 FDT 或 dtbo_<slot> 提取 NT36532 触控固件
    dtbo_dev = labels / f"dtbo_{slot}"
    if dtbo_dev.exists():
        try:
            touch_fw = extract_nt36532_from_dtbo(dtbo_dev.read_bytes(), live_fdt_bytes=live_fdt)
            _write_bytes(dest / "novatek/DT-novatek-nt36532.bin", touch_fw, copied, dest)
        except (OSError, ValueError) as exc:
            warnings.append(f"dtbo_{slot}: {exc}")
    elif live_fdt:
        try:
            touch_fw = extract_nt36532_from_dtbo(live_fdt)
            _write_bytes(dest / "novatek/DT-novatek-nt36532.bin", touch_fw, copied, dest)
        except ValueError as exc:
            warnings.append(f"live_fdt: {exc}")
    else:
        warnings.append(f"缺少分区 dtbo_{slot}")

    # 2. 只读挂载 super 中的 vendor_<slot> 与 odm_<slot> 提取 GPU/VPU/蓝牙/触控固件
    super_dev = labels / "super"
    if super_dev.exists():
        for part_prefix in ("vendor", "odm"):
            part_name = f"{part_prefix}_{slot}"
            try:
                with mount_super_partition_ro(super_dev, part_name, slot=slot, runner=runner) as mnt:
                    _extract_from_vendor_tree(mnt, dest, copied, project_id=effective_prj)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                warnings.append(f"{part_name}: {exc}")
    else:
        warnings.append("缺少分区 super")

    # 3. 只读挂载 modem_<slot> 提取 WCN7850 板级配置、监管库、DSP、兜底 PIL 镜像与备用无线固件
    modem_dev = labels / f"modem_{slot}"
    ath_root = dest / "ath12k/WCN7850/hw2.0"
    ath_board = ath_root / "caihong"
    if modem_dev.exists():
        try:
            with mount_vfat_ro(modem_dev, runner=runner) as mnt:
                image_dir = mnt / "image"
                kiwi = image_dir / "kiwi"
                _copy_if_exists(kiwi / "bdwlan.elf", ath_root / "board.bin", copied, dest)
                _copy_if_exists(kiwi / "regdb.bin", ath_root / "regdb.bin", copied, dest)
                _copy_if_exists(kiwi / "regdb.bin", ath_board / "regdb.bin", copied, dest)
                _copy_if_exists(kiwi / "amss20.bin", dest / ".stock/amss20.bin", copied, dest)
                _copy_if_exists(kiwi / "amss.bin", dest / ".stock/amss.bin", copied, dest)
                _copy_if_exists(kiwi / "phy_ucode.elf", dest / ".stock/phy_ucode.elf", copied, dest)
                if image_dir.is_dir():
                    for name in ("gen70900_sqe.fw", "gen70900_aqe.fw", "gmu_gen70900.bin"):
                        _copy_first_existing((image_dir / name,), dest / "qcom" / name, copied, dest)
                    for name in ("gen70900_zap.mbn", "vpu33_4v.mbn"):
                        _copy_first_existing(
                            (image_dir / name,), dest / "qcom/sm8650/Oneplus/caihong" / name, copied, dest
                        )
                    for item in sorted(image_dir.glob("adsp.*")):
                        if item.is_file():
                            _copy_if_exists(item, dest / "qcom/sm8650/Oneplus/caihong" / item.name, copied, dest)
                    for item in sorted(image_dir.glob("cdsp.*")):
                        if item.is_file():
                            _copy_if_exists(item, dest / "qcom/sm8650/Oneplus/caihong" / item.name, copied, dest)
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"modem_{slot}: {exc}")
    else:
        warnings.append(f"缺少分区 modem_{slot}")

    # 3.5 只读挂载独立蓝牙固件分区 bluetooth_<slot> / bt_firmware_<slot>（若存在）
    for bt_label in (f"bluetooth_{slot}", f"bt_firmware_{slot}"):
        bt_dev = labels / bt_label
        if not bt_dev.exists():
            continue
        try:
            with mount_vfat_ro(bt_dev, runner=runner) as mnt:
                for bt_dir in (mnt, mnt / "image"):
                    if not bt_dir.is_dir():
                        continue
                    _copy_if_exists(bt_dir / "hmtbtfw20.tlv", dest / "qca/hmtbtfw20.tlv", copied, dest)
                    for item in sorted(bt_dir.glob("hmtnv20*")):
                        if item.is_file():
                            _copy_if_exists(item, dest / "qca" / item.name, copied, dest)
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"{bt_label}: {exc}")

    # 3.6 只读提取本机 persist 分区的出厂传感器校准注册表（失败时记入诊断警告，回退中性零偏置表）
    try:
        _extract_persist_sensors(labels, dest, copied, warnings, runner=runner)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        warnings.append(f"persist: {exc}")

    # 4. 合并主机端按需注入的 kernel.org 上游 WCN7850 固件（缺失时统一回退 amss.bin / amss20.bin）
    up_amss = upstream / "fw_amss"
    up_m3 = upstream / "fw_m3"
    up_b2 = upstream / "fw_b2"
    if up_amss.is_file():
        _copy_if_exists(up_amss, ath_root / "amss.bin", copied, dest)
        _copy_if_exists(up_amss, ath_board / "amss.bin", copied, dest)
    else:
        for stock_amss in (dest / ".stock/amss.bin", dest / ".stock/amss20.bin"):
            if stock_amss.is_file():
                _copy_if_exists(stock_amss, ath_root / "amss.bin", copied, dest)
                _copy_if_exists(stock_amss, ath_board / "amss.bin", copied, dest)
                break
    if up_m3.is_file():
        _copy_if_exists(up_m3, ath_root / "m3.bin", copied, dest)
        _copy_if_exists(up_m3, ath_board / "m3.bin", copied, dest)
    else:
        _copy_if_exists(dest / ".stock/phy_ucode.elf", ath_root / "m3.bin", copied, dest)
        _copy_if_exists(dest / ".stock/phy_ucode.elf", ath_board / "m3.bin", copied, dest)
    _copy_if_exists(up_b2, ath_root / "board-2.bin", copied, dest)

    report = {
        "slot": slot,
        "project_id": effective_prj,
        "bt_board_ext": detected_bt_ext,
        "sources": _visible_source_labels(labels, slot),
        "complete": _has_complete_core_files(dest),
        "files": sorted(set(copied)),
        "warnings": warnings,
    }
    (dest / STAGED_SLOT_MARKER).write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return report


def _ensure_slot_staged(fw: Path, slot: str, labels: Path, *,
                        upstream_dir=DEFAULT_UPSTREAM_ATH12K_DIR, runner=subprocess.run) -> None:
    visible = _visible_source_labels(labels, slot)
    _same, reusable = _staged_slot_matches(fw, slot, labels)
    if visible and not reusable:
        stage_linux_firmware(fw, slot=slot, labels_dir=labels, upstream_dir=upstream_dir, runner=runner)


def _select_bluetooth_nvm(qca_dir: Path, board_ext: str | None = None) -> bytes | None:
    if not qca_dir.is_dir():
        return None
    candidates: list[Path] = []
    if board_ext:
        ext = board_ext if board_ext.startswith(".") else "." + board_ext
        candidates.append(qca_dir / f"hmtnv20{ext}")
    candidates.append(qca_dir / "hmtnv20.bin")
    candidates.extend(sorted(p for p in qca_dir.glob("hmtnv20*") if p not in candidates))
    for path in candidates:
        if path.is_file():
            data = path.read_bytes()
            if data:
                return data
    return None


def collect_rtc_calibration_blob(*, rtc_counter_path="/sys/class/rtc/rtc0/since_epoch",
                                 reference_utc: int | None = None) -> bytes | None:
    """采集本机 PMK8550 原始 32 位秒计数器与当前真实 UTC 的差值，编码为 <uint32 counter, uint32 offset>。"""
    try:
        raw_text = Path(rtc_counter_path).read_text(encoding="utf-8").strip()
        counter = int(raw_text)
    except (OSError, ValueError):
        return None
    utc = int(time.time()) if reference_utc is None else int(reference_utc)
    # 仅接受未叠加现代 Epoch 偏移的硬件原始单调秒计数器（< 10 年），防止 Linux 驱动已加偏移导致双重校正或极小差值污染。
    if not (0 < counter < MAX_RAW_PMIC_COUNTER and EARLIEST_VALID_UTC <= utc <= 0xFFFFFFFF and utc > counter):
        return None
    offset = utc - counter
    if not (0 < offset < 0xFFFFFFFF):
        return None
    return struct.pack("<II", counter, offset)


def collect_macos_adt_firmware(*, slot=None, labels_dir="/dev/disk/by-partlabel",
                               linux_fw_dir="/run/fw",
                               upstream_dir=DEFAULT_UPSTREAM_ATH12K_DIR,
                               rtc_counter_path="/sys/class/rtc/rtc0/since_epoch",
                               reference_utc: int | None = None,
                               runner=subprocess.run) -> dict[str, bytes]:
    """收集需在平板本地注入 macOS board.adt /chosen 节点的本机专有固件、传感器校准与 RTC 校准。"""
    fw = Path(linux_fw_dir)
    labels = Path(labels_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot(strict=True)
    _ensure_slot_staged(fw, slot, labels, upstream_dir=upstream_dir, runner=runner)

    def _read_first(*candidates: Path) -> bytes | None:
        for path in candidates:
            if path.is_file():
                data = path.read_bytes()
                if data:
                    return data
        return None

    result: dict[str, bytes] = {}
    dt_touch = _read_first(fw / "novatek/DT-novatek-nt36532.bin")
    odm_touch = _read_first(fw / "novatek/odm-nt36532.bin")
    # 仅当 DTBO 探测固件与 ODM 正式固件同时存在且不相等时才分别注入双阶段属性；
    # 单份或同内容固件只注入主属性 opd2404-nt36532-fw，防止同一固件在探测阶段重复加载。
    main_touch = odm_touch or dt_touch
    if main_touch:
        validate_nt36532_firmware(main_touch)
        result["opd2404-nt36532-fw"] = main_touch
    if dt_touch and odm_touch and dt_touch != odm_touch:
        validate_nt36532_firmware(dt_touch)
        result["opd2404-nt36532-probe-fw"] = dt_touch

    for prop, path, validator in (
        ("opd2404-a750-gmu-fw", fw / "qcom/gmu_gen70900.bin", validate_a750_gmu_firmware),
        ("opd2404-a750-sqe-fw", fw / "qcom/gen70900_sqe.fw", validate_a750_sqe_firmware),
        ("opd2404-a750-zap-fw", fw / "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn", validate_a750_zap_firmware),
        ("opd2404-bt-rampatch", fw / "qca/hmtbtfw20.tlv", None),
        ("opd2404-sensor-registry", fw / "sensors/persist-registry.bin", None),
    ):
        blob = _read_first(path)
        if blob:
            if validator is not None:
                validator(blob)
            result[prop] = blob

    _, detected_bt_ext = _read_runtime_board_hints()
    bt_nvm = _select_bluetooth_nvm(fw / "qca", board_ext=detected_bt_ext)
    if bt_nvm:
        result["opd2404-bt-nvm"] = bt_nvm

    rtc_blob = collect_rtc_calibration_blob(rtc_counter_path=rtc_counter_path, reference_utc=reference_utc)
    if rtc_blob:
        result["opd2404-rtc-calibration"] = rtc_blob
    return result


def verify_required_firmware(*, slot: str, labels_dir="/dev/disk/by-partlabel",
                             linux_fw_dir="/run/fw",
                             upstream_dir=DEFAULT_UPSTREAM_ATH12K_DIR,
                             runner=subprocess.run) -> dict[str, bytes]:
    """在任何磁盘缩容、格式化或分区写入之前强制验证本槽核心启动固件完整可用且协议兼容。"""
    slot = baseline.normalize_slot(slot)
    blobs = collect_macos_adt_firmware(
        slot=slot,
        labels_dir=labels_dir,
        linux_fw_dir=linux_fw_dir,
        upstream_dir=upstream_dir,
        runner=runner,
    )
    required = (
        ("opd2404-nt36532-fw", "NT36532 触控屏固件"),
        ("opd2404-a750-gmu-fw", "Adreno 750 GMU 固件 (gmu_gen70900.bin)"),
        ("opd2404-a750-sqe-fw", "Adreno 750 SQE 固件 (gen70900_sqe.fw)"),
        ("opd2404-a750-zap-fw", "Adreno 750 ZAP 着色器固件 (gen70900_zap.mbn)"),
    )
    missing = [f"{desc} [{key}]" for key, desc in required if key not in blobs]
    if missing:
        fw_dir = Path(linux_fw_dir)
        detail = ""
        marker = fw_dir / STAGED_SLOT_MARKER
        if marker.is_file():
            with suppress(OSError, ValueError):
                warns = json.loads(marker.read_text(encoding="utf-8")).get("warnings") or []
                if warns:
                    detail = f"（提取诊断: {'; '.join(warns)}）"
        raise ValueError(
            f"当前活动槽位 {slot.upper()} 无法从本机分区提取必需的硬件固件，已在修改磁盘前安全终止: "
            f"{', '.join(missing)}{detail}"
        )
    return blobs


def stage_macos_vendor_addon(addon_dir: Path, *, slot=None, labels_dir="/dev/disk/by-partlabel",
                             linux_fw_dir="/run/fw",
                             upstream_dir=DEFAULT_UPSTREAM_ATH12K_DIR,
                             runner=subprocess.run) -> dict:
    """为 macOS XNU NGPUADD2 补齐本机原厂专有固件目录（校验活动槽一致后复用 /run/fw）。"""
    addon = Path(addon_dir)
    fw = Path(linux_fw_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot(strict=True)
    labels = Path(labels_dir)
    _ensure_slot_staged(fw, slot, labels, upstream_dir=upstream_dir, runner=runner)

    copied: list[str] = []
    mapping = (
        (fw / "qcom/sm8650/Oneplus/caihong/vpu33_4v.mbn", "firmware/qcom/sm8650/caihong/vpu33_4v.mbn"),
        (fw / "ath12k/WCN7850/hw2.0/board.bin", "firmware/ath12k/WCN7850/hw2.0/board.bin"),
        (fw / "ath12k/WCN7850/hw2.0/regdb.bin", "firmware/ath12k/WCN7850/hw2.0/regdb.bin"),
        (fw / "ath12k/WCN7850/hw2.0/m3.bin", "firmware/ath12k/WCN7850/hw2.0/m3.bin"),
    )
    for src, rel in mapping:
        if src.is_file():
            addon.mkdir(parents=True, exist_ok=True)
            _copy_if_exists(src, addon / rel, copied, addon)

    for amss_candidate in (fw / "ath12k/WCN7850/hw2.0/caihong/amss.bin",
                           fw / "ath12k/WCN7850/hw2.0/amss.bin",
                           fw / ".stock/amss20.bin", fw / ".stock/amss.bin"):
        if amss_candidate.is_file():
            addon.mkdir(parents=True, exist_ok=True)
            _copy_if_exists(amss_candidate, addon / "firmware/ath12k/WCN7850/hw2.0/amss.bin", copied, addon)
            break

    if any(item.startswith("firmware/ath12k/") for item in copied):
        _write_bytes(addon / "firmware/ath12k/WCN7850/hw2.0/join.txt", b"\n\n", copied, addon)

    return {"slot": slot, "files": sorted(set(copied))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-linux", type=Path, help="向指定内存目录提取主线 Linux 固件")
    parser.add_argument("--stage-macos-addon", type=Path, help="向指定目录提取 macOS NGPUADD2 专有固件")
    parser.add_argument("--verify-required", action="store_true", help="校验当前活动槽位核心启动固件是否齐全")
    parser.add_argument("--slot", help="显式指定活动槽位（a 或 b）")
    parser.add_argument("--labels-dir", type=Path, default=Path("/dev/disk/by-partlabel"))
    parser.add_argument("--upstream-dir", type=Path, default=Path(DEFAULT_UPSTREAM_ATH12K_DIR))
    parser.add_argument("--linux-fw-dir", type=Path, default=Path("/run/fw"))
    args = parser.parse_args(argv)
    if args.verify_required:
        slot = args.slot or detect_active_slot(strict=True)
        blobs = verify_required_firmware(
            slot=slot,
            labels_dir=args.labels_dir,
            linux_fw_dir=args.linux_fw_dir,
            upstream_dir=args.upstream_dir,
        )
        print(json.dumps({"slot": slot, "verified": sorted(blobs.keys())}, ensure_ascii=False))
        return 0
    if args.stage_linux:
        report = stage_linux_firmware(args.stage_linux, slot=args.slot,
                                      labels_dir=args.labels_dir, upstream_dir=args.upstream_dir)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if args.stage_macos_addon:
        report = stage_macos_vendor_addon(args.stage_macos_addon, slot=args.slot,
                                          labels_dir=args.labels_dir, linux_fw_dir=args.linux_fw_dir,
                                          upstream_dir=args.upstream_dir)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    parser.error("请指定 --stage-linux、--stage-macos-addon 或 --verify-required")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
