# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在平板内存中以只读方式从本机原厂分区提取 Linux 安装器与 macOS 运行时固件。"""

from __future__ import annotations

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

from installer import baseline, layout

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
PAD_ZAP_PHYSICAL_BASE = layout.CFG["zap_base"]
PAD_ZAP_PHYSICAL_BYTES = layout.CFG["zap_bytes"]
BT_FIRMWARE_MIN_BYTES = 64
BT_FIRMWARE_MAX_BYTES = 2 << 20
NVT_MAX_PARTITIONS = 64
SENSOR_REGISTRY_MAGIC = b"PSNSREG1"
MAX_SENSOR_REGISTRY_BYTES = 2 << 20
MAX_SENSOR_REGISTRY_ENTRIES = 2048
DEFAULT_UPSTREAM_ATH12K_DIR = "/opt/caihong/upstream-ath12k"
LEGACY_UPSTREAM_ATH12K_DIR = "/run/upstream-ath12k"
STAGED_SLOT_MARKER = ".staged-slot.json"
EARLIEST_VALID_UTC = 1735689600  # 2025-01-01T00:00:00Z
MAX_RAW_PMIC_COUNTER = 10 * 365 * 86400  # 原始 PMIC 秒计数器上限（排除已叠加 Epoch 偏移的日历秒数）

ONLINE_GMU_CANDIDATES = (
    "/vendor/firmware/gmu_gen70900.bin",
    "/vendor/firmware/qcom/sm8650/Oneplus/caihong/gmu_gen70900.bin",
    "/vendor/firmware/qcom/sm8650/gmu_gen70900.bin",
    "/odm/firmware/gmu_gen70900.bin",
    "/odm/firmware/qcom/sm8650/Oneplus/caihong/gmu_gen70900.bin",
    "/odm/firmware/qcom/sm8650/gmu_gen70900.bin",
    "/vendor/firmware_mnt/image/gmu_gen70900.bin",
)
ONLINE_SQE_CANDIDATES = (
    "/vendor/firmware/gen70900_sqe.fw",
    "/vendor/firmware/qcom/sm8650/Oneplus/caihong/gen70900_sqe.fw",
    "/vendor/firmware/qcom/sm8650/gen70900_sqe.fw",
    "/odm/firmware/gen70900_sqe.fw",
    "/odm/firmware/qcom/sm8650/Oneplus/caihong/gen70900_sqe.fw",
    "/odm/firmware/qcom/sm8650/gen70900_sqe.fw",
    "/vendor/firmware_mnt/image/gen70900_sqe.fw",
)
ONLINE_ZAP_CANDIDATES = (
    "/vendor/firmware/gen70900_zap.mbn",
    "/vendor/firmware/qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn",
    "/vendor/firmware/qcom/sm8650/gen70900_zap.mbn",
    "/odm/firmware/gen70900_zap.mbn",
    "/odm/firmware/qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn",
    "/odm/firmware/qcom/sm8650/gen70900_zap.mbn",
    "/vendor/firmware_mnt/image/gen70900_zap.mbn",
)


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
    paths = set()
    while at + 4 <= end:
        token, = struct.unpack_from(">I", data, at)
        at += 4
        if token == 1:
            stop = data.index(b"\0", at, end)
            name = data[at:stop].decode("utf-8")
            if "/" in name or (not stack and (paths or name)) or (stack and not name):
                raise ValueError("FDT 节点名称或根节点无效")
            stack.append(name)
            path = "/".join(stack) or "/"
            if path in paths:
                raise ValueError(f"FDT 重复节点 {path}")
            paths.add(path)
            props_stack.append({})
            at = (stop + 4) & ~3
        elif token == 2:
            if not stack:
                raise ValueError("FDT 节点层级错误")
            yield "/".join(stack) or "/", props_stack.pop()
            stack.pop()
        elif token == 3:
            if at + 8 > end:
                raise ValueError("FDT 属性头截断")
            length, nameoff = struct.unpack_from(">II", data, at)
            at += 8
            if at + length > end or nameoff >= size_strings or not stack:
                raise ValueError("FDT 属性越界")
            stop = data.index(b"\0", off_strings + nameoff, names_end)
            name = data[off_strings + nameoff:stop].decode("utf-8", "replace")
            if name in props_stack[-1]:
                raise ValueError(f"FDT 重复属性 {name}")
            props_stack[-1][name] = data[at:at + length]
            at = (at + length + 3) & ~3
        elif token == 4:
            continue
        elif token == 9:
            if stack or "/" not in paths:
                raise ValueError("FDT 根节点不完整")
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
            if any(key in props and len(props[key]) != 4 for key in ("#address-cells", "#size-cells")):
                raise ValueError("FDT 根节点地址单元长度无效")
            if "#address-cells" in props and len(props["#address-cells"]) == 4:
                addr_cells = struct.unpack(">I", props["#address-cells"])[0]
            if "#size-cells" in props and len(props["#size-cells"]) == 4:
                size_cells = struct.unpack(">I", props["#size-cells"])[0]
        if node_path.count("/") != 1 or node_path == "/":
            continue
        leaf = node_path[1:]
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
            raise ValueError("FDT memory 节点 reg 属性长度未按地址与大小单元对齐")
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
                if base + size > (1 << 64):
                    raise ValueError("FDT 物理内存段地址溢出 64 位范围")
                banks.append((base, size))
    if not banks:
        raise ValueError("FDT 中未找到有效的物理内存段")
    ordered = sorted(banks)
    for idx in range(1, len(ordered)):
        prev_base, prev_size = ordered[idx - 1]
        cur_base, _cur_size = ordered[idx]
        if cur_base < prev_base + prev_size:
            raise ValueError(
                f"FDT 物理内存段存在地址重叠: [{prev_base:#x}, {prev_base + prev_size:#x}) 与 {cur_base:#x}"
            )
    return ordered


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
    """按内核 PadA750GpuDma padA750LoadSqeBytes 校验 SQE 4 字节前导头、4 字节对齐与微码体范围。"""
    size = len(payload)
    if size <= 4 or (size & 3) != 0:
        raise ValueError(f"Adreno 750 SQE 固件长度无效或未按 4 字节对齐: {size}")
    body = size - 4
    if not (4096 <= body <= 0x20000):
        raise ValueError(f"Adreno 750 SQE 固件微码载荷大小超出合法范围: {body}")
    if not any(payload[4:4 + min(body, 4096)]):
        raise ValueError("Adreno 750 SQE 固件微码体为空")


def validate_a750_zap_firmware(payload: bytes, *,
                               max_relocated_bytes: int | None = PAD_ZAP_PHYSICAL_BYTES) -> None:
    """按内核 PadA750Zap padLoadA750Zap 校验小端 ELF32 MBN 头部、哈希段、重定位加载段及物理预留区上限。"""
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
    load_end_aligned = (load_paddr + load_memsz + 4095) & ~4095
    if (metadata_bytes == 0 or metadata_bytes > 16384
            or hash_off > zap_size or hash_bytes > zap_size - hash_off
            or load_off > zap_size or load_filesz == 0 or load_filesz > zap_size - load_off
            or load_filesz > load_memsz or not (load_flags & (1 << 27))
            or (load_paddr & 4095) != 0 or load_end_aligned < load_paddr
            or load_end_aligned > (1 << 64)):
        raise ValueError("Adreno 750 ZAP 固件段边界、重定位属性或物理页对齐无效")
    relocated_bytes = load_end_aligned - load_paddr
    if relocated_bytes == 0 or (max_relocated_bytes is not None and relocated_bytes > max_relocated_bytes):
        raise ValueError(
            f"Adreno 750 ZAP 固件重定位段大小 {relocated_bytes:#x} 超出板级物理预留区上限 {max_relocated_bytes:#x}"
        )


def parse_fdt_zap_reservation(fdt_bytes: bytes) -> tuple[int, int]:
    """核实本机 GPU zap-shader 的专用 reserved-memory 并提取 (physical_base, physical_bytes)。"""
    nodes = dict(_iter_fdt_nodes(fdt_bytes))
    refs = []
    for path, props in nodes.items():
        if path.rsplit("/", 1)[-1].split("@")[0] != "zap-shader":
            continue
        if props.get("status", b"okay").rstrip(b"\0") not in (b"ok", b"okay"):
            continue
        parent = path.rpartition("/")[0]
        gpu = nodes.get(parent, {})
        compatible = gpu.get("compatible", b"").split(b"\0")
        if "compatible" in gpu:
            if not any(tag in compatible for tag in (b"qcom,adreno-gpu-gen7-9-1", b"qcom,adreno-43051401")):
                continue
        elif parent.rsplit("/", 1)[-1].split("@")[0] not in ("gpu", "kgsl-3d0"):
            continue
        ancestor = parent
        while ancestor:
            if nodes.get(ancestor, {}).get("status", b"okay").rstrip(b"\0") not in (b"ok", b"okay"):
                raise ValueError("ZAP 的 GPU 或上层节点已被禁用")
            ancestor = ancestor.rpartition("/")[0]
        refs.append(props.get("memory-region"))
    if len(refs) != 1 or not refs[0] or len(refs[0]) != 4 or int.from_bytes(refs[0], "big") in (0, 0xffffffff):
        raise ValueError("无法唯一确定 zap-shader 的 memory-region")
    matches = [(path, props) for path, props in nodes.items()
               if refs[0] in (props.get("phandle"), props.get("linux,phandle"))]
    if len(matches) != 1 or matches[0][0].rpartition("/")[0] != "/reserved-memory":
        raise ValueError("ZAP 引用没有唯一的 /reserved-memory 子节点")
    _, region = matches[0]
    if region.get("no-map") != b"" or "reusable" in region:
        raise ValueError("ZAP 缺少专用的 no-map 预留区")
    if (region.get("status", b"okay").rstrip(b"\0") not in (b"ok", b"okay")
            or any(region.get(k, refs[0]) != refs[0] for k in ("phandle", "linux,phandle"))):
        raise ValueError("ZAP 预留区被禁用或引用冲突")
    parent = nodes["/reserved-memory"]
    if parent.get("status", b"okay").rstrip(b"\0") not in (b"ok", b"okay"):
        raise ValueError("ZAP 预留区父节点被禁用")
    if parent.get("ranges"):
        raise ValueError("不支持需要地址转换的 ZAP 预留区")
    def cells(key):
        raw = parent.get(key, nodes["/"].get(key, struct.pack(">I", 2)))
        if len(raw) != 4 or int.from_bytes(raw, "big") not in (1, 2):
            raise ValueError(f"ZAP 地址单元无效 {key}")
        return int.from_bytes(raw, "big")

    addr_cells, size_cells = cells("#address-cells"), cells("#size-cells")
    reg = region.get("reg")
    if not reg or len(reg) != (addr_cells + size_cells) * 4:
        raise ValueError("本机设备树 zap-shader reserved-memory reg 属性无效")
    base = struct.unpack_from(">Q" if addr_cells == 2 else ">I", reg, 0)[0]
    size = struct.unpack_from(">Q" if size_cells == 2 else ">I", reg, addr_cells * 4)[0]
    if not size or base + size > 1 << 64:
        raise ValueError("ZAP 预留区范围无效")
    return base, size


def memory_envelope(banks, *, require_hw=True):
    """Validate the DDR window used by online shrink and DarwinBoot (with excluded carveout slots)."""
    upper_segments = sorted((max(b, 1 << 32), b + s) for b, s in banks if b + s > (1 << 32))
    if not upper_segments:
        if require_hw:
            raise ValueError("本机设备树未报告 4 GiB 以上的高地址物理内存段")
        return
    total_ram = sum(s for _b, s in banks)
    upper_ram = sum(end - start for start, end in upper_segments)
    if require_hw and (total_ram < (6 << 30) or upper_ram < (5 << 30)):
        raise ValueError(f"本机设备树可用物理内存总量不足 8 GiB 档位要求: {total_ram / (1 << 30):.2f} GiB")
    low = min(b for b, _s in banks)
    upper_start = min(seg[0] for seg in upper_segments)
    high = max(seg[1] for seg in upper_segments)
    if high > 0x1000000000:
        raise ValueError(
            f"本机高地址物理内存终点 ({high:#x}) 超出 SM8650 36-bit SMMU 寻址上限 (0x1000000000)"
        )
    window = high - upper_start
    # SM8650 原厂固件在高地址 DDR 窗口内保留约 170 MiB 系统预留区（如 14.00 GiB 跨度中 13.83 GiB 可用），
    # 24 GB 扩容双 Rank 颗粒间亦可能存在 <= 4 GiB 对齐空洞；
    # DarwinBoot 通过 /chosen/darwinboot-memory-excluded（64 槽位）自动排除间隙与固件占用页；
    # 仍严格校验间隙总大小（常规 <= 1 GiB，24 GB 档 <= 4 GiB）、间隙段数（<= 32）及首段连续头部满足内核装载与页表预留要求。
    holes = [
        upper_segments[idx][0] - upper_segments[idx - 1][1]
        for idx in range(1, len(upper_segments))
        if upper_segments[idx][0] > upper_segments[idx - 1][1]
    ]
    hole_bytes = window - upper_ram
    max_hole_bytes = (4 << 30) if upper_ram >= (18 << 30) else (1 << 30)
    if hole_bytes < 0 or hole_bytes > max_hole_bytes or len(holes) > 32:
        raise ValueError(
            f"本机高地址物理内存窗口跨度 ({window / (1 << 30):.2f} GiB) 与实际物理容量 "
            f"({upper_ram / (1 << 30):.2f} GiB) 存在异常空洞，无法安全生成连续 DarwinBoot 窗口"
        )
    if holes and require_hw:
        first_run = upper_segments[0][1] - upper_segments[0][0]
        min_head_bytes = max(window // 64, 32 << 20) + (256 << 20)
        if first_run < min_head_bytes:
            raise ValueError(
                f"本机高地址首段连续物理内存 ({first_run / (1 << 20):.1f} MiB) 小于 DarwinBoot 头部预留要求 "
                f"({min_head_bytes / (1 << 20):.1f} MiB)"
            )
    if not (0x10000000 <= window <= 0x780000000 and (window & 0x1FFFFF) == 0 and high > low):
        raise ValueError(f"本机物理内存窗口超出 DarwinBoot 支持范围: {window:#x}")
    if require_hw and (upper_start & 0x1FFFFF or high - low >= 1 << 64):
        raise ValueError("DarwinBoot 高地址内存起点未对齐或地址跨度溢出")
    return low, high, window



def _validate_staged_zap(live_fdt, blob):
    if live_fdt is None:
        validate_a750_zap_firmware(blob, max_relocated_bytes=PAD_ZAP_PHYSICAL_BYTES)
    else:
        verify_live_fdt_zap_compatibility(live_fdt, blob)


def verify_live_fdt_zap_compatibility(fdt_bytes: bytes | None, zap_payload: bytes) -> None:
    """结合本机运行设备树 reserved-memory、内核编译常量与当前 ZAP 固件载荷核对三方一致性。"""
    validate_a750_zap_firmware(zap_payload, max_relocated_bytes=PAD_ZAP_PHYSICAL_BYTES)
    if not fdt_bytes:
        raise ValueError("缺少实时设备树，不能确认 GPU ZAP 预留区")
    fdt_base, fdt_bytes_len = parse_fdt_zap_reservation(fdt_bytes)
    if fdt_base != PAD_ZAP_PHYSICAL_BASE or fdt_bytes_len < PAD_ZAP_PHYSICAL_BYTES:
        raise ValueError(
            f"本机设备树 ZAP 物理预留区 ({fdt_base:#x}+{fdt_bytes_len:#x}) 与当前内核驱动构建配置 "
            f"({PAD_ZAP_PHYSICAL_BASE:#x}+{PAD_ZAP_PHYSICAL_BYTES:#x}) 不兼容"
        )
    validate_a750_zap_firmware(zap_payload, max_relocated_bytes=min(PAD_ZAP_PHYSICAL_BYTES, fdt_bytes_len))


def validate_bt_firmware_blob(payload: bytes, label: str = "蓝牙固件") -> None:
    """对齐内核 PadBluetooth getFirmware 的 64 字节至 2 MiB 有效范围约束。"""
    size = len(payload)
    if not (BT_FIRMWARE_MIN_BYTES <= size <= BT_FIRMWARE_MAX_BYTES):
        raise ValueError(f"{label}大小 {size} 字节超出驱动要求的 [{BT_FIRMWARE_MIN_BYTES}, {BT_FIRMWARE_MAX_BYTES}] 范围")


class TouchConflict(ValueError):
    """Ambiguous live evidence must never turn into a fallback."""


def _enabled(nodes, path):
    while True:
        if nodes.get(path, {}).get("status", b"okay").rstrip(b"\0") not in (b"ok", b"okay"):
            return False
        if path == "/":
            return True
        path = path.rpartition("/")[0] or "/"


def _extract_nt36532_from_fdt(fdt_bytes: bytes) -> bytes | None:
    nodes = dict(_iter_fdt_nodes(fdt_bytes))
    tiers = (set(), set())
    for path, props in nodes.items():
        payload = props.get("firmware-data-0")
        if not payload or not _enabled(nodes, path):
            continue
        compat = props.get("compatible")
        if compat is not None:
            if b"novatek,nf_nt36532" in compat.split(b"\0"):
                tiers[0].add(payload)
        elif path.rsplit("/", 1)[-1].lower().startswith("nt36532"):
            tiers[1].add(payload)
    for tier in tiers:
        if len(tier) > 1:
            raise TouchConflict("同一设备树存在多个不同的 NT36532 固件")
        if tier:
            payload = next(iter(tier))
            validate_nt36532_firmware(payload)
            return payload
    return None


PANEL_NAME = "mdss_dsi_panel_csot_nt36532_2120_3000_dual_dsc_144hz_vid"


def verify_panel_selection(command_line):
    # Stock FDT contains dozens of candidate panels. Its default phandle
    # differs from the one actually selected by ABL on the CSOT tablet.
    for token in command_line.split():
        key, _, value = token.partition("=")
        if key in ("msm_drm.dsi_display0", "oplus_bsp_tp_custom.dsi_display0") and value:
            if value.split(":", 1)[0].removeprefix("qcom,") != PANEL_NAME:
                raise ValueError("本机所选内屏不匹配 CSOT NT36532")


def verify_display_profile(fdt_bytes):
    """Reject contradictory live evidence without inferring a SKU from the installer DT."""
    if not fdt_bytes:
        return
    nodes = dict(_iter_fdt_nodes(fdt_bytes))
    chosen = nodes.get("/chosen", {})
    for prop in ("bootargs", "caihong,abl-bootargs"):
        verify_panel_selection(chosen.get(prop, b"").replace(b"\0", b" ").decode("ascii", "replace"))
    for path, props in nodes.items():
        if path == "/memory" or path.startswith("/memory@"):
            if "ddr_device_type" in props and props["ddr_device_type"] != struct.pack(">I", 8):
                raise ValueError("本机 DDR 类型不匹配 SM8650 UBWC 配置")
    for path, mdp in nodes.items():
        if not _enabled(nodes, path):
            continue
        compat = mdp.get("compatible", b"").split(b"\0")
        display = (re.fullmatch(r"(?:qcom,)?(?:mdss[_-]mdp|display-controller|dpu)@0*ae00000",
                                path.rsplit("/", 1)[-1].lower()) or
                   any(c in (b"qcom,sde-kms", b"qcom,mdss_mdp", b"qcom,sm8650-dpu") for c in compat) or
                   any(k.startswith(("qcom,sde-ubwc-", "qcom,sde-highest-bank-bit", "qcom,sde-macrotile-mode"))
                       for k in mdp))
        if not display:
            continue
        for key, expected in (("ubwc-swizzle", 6), ("macrotile-mode", 1), ("ubwc-static", 1),
                              ("ubwc-version", 0x40030001)):
            data = mdp.get("qcom,sde-" + key)
            if data is not None and data != struct.pack(">I", expected):
                raise ValueError(f"本机 UBWC 配置不匹配 {key}")
        banks = mdp.get("qcom,sde-highest-bank-bit")
        if banks is not None and (len(banks) % 8 or
                                  [b for d, b in struct.iter_unpack(">II", banks) if d == 8] != [3]):
            raise ValueError("本机 UBWC bank 不匹配")


def _extract_fdt_board_id_word(fdt_bytes: bytes | None) -> int | None:
    if not fdt_bytes:
        return None
    for node_path, props in _iter_fdt_nodes(fdt_bytes):
        if node_path == "/":
            raw = props.get("qcom,board-id")
            if raw is None:
                return None
            if len(raw) < 4 or len(raw) % 4:
                raise ValueError("触控 FDT 板号被截断")
            word = struct.unpack_from(">I", raw)[0]
            return word or None
    return None


def extract_nt36532_from_dtbo(dtbo_bytes: bytes, *, live_fdt_bytes: bytes | None = None) -> bytes:
    """优先从本机生效 FDT 提取 NT36532 触控固件，缺失时按板号匹配优先遍历单棵 FDT 或 Android DTBO 表。"""
    if live_fdt_bytes:
        live_found = _extract_nt36532_from_fdt(live_fdt_bytes)
        if live_found is not None:
            return live_found
    if len(dtbo_bytes) < 40:
        raise ValueError("DTBO 数据过短")
    magic, = struct.unpack_from(">I", dtbo_bytes, 0)
    live_bid = _extract_fdt_board_id_word(live_fdt_bytes)
    if magic == FDT_MAGIC:
        candidate = _extract_fdt_board_id_word(dtbo_bytes)
        if live_bid is not None and candidate not in (None, 0, live_bid):
            raise ValueError("触控 FDT 板号与本机不匹配")
        found = _extract_nt36532_from_fdt(dtbo_bytes)
        if found is not None:
            return found
        raise ValueError("FDT 中未找到有效的 NT36532 触控固件")
    if magic != DTBO_MAGIC:
        raise ValueError("输入既不是 FDT 也不是 Android DTBO 表")
    _, total, header_size, entry_size, count, entries_off, _, version = struct.unpack_from(">8I", dtbo_bytes, 0)
    if version != 0 or header_size < 32 or entry_size < 32 or total > len(dtbo_bytes):
        raise ValueError("Android DTBO 表头无效")
    if entries_off < header_size or entries_off + count * entry_size > total:
        raise ValueError("Android DTBO 条目表越界")
    scored_entries: list[tuple[int, int, bytes]] = []
    for idx in range(count):
        e_pos = entries_off + idx * entry_size
        length, offset, entry_id, _entry_rev = struct.unpack_from(">IIII", dtbo_bytes, e_pos)
        if not length or offset < entries_off + count * entry_size or offset + length > total:
            continue
        blob_slice = dtbo_bytes[offset:offset + length]
        # A revision is not a board ID. An explicit contradiction is a
        # rejection, never a fallback after trying the right board.
        try:
            fdt_bid = _extract_fdt_board_id_word(blob_slice)
        except ValueError:
            continue
        ids = {value for value in (entry_id, fdt_bid) if value}
        if len(ids) > 1 or (live_bid is not None and ids and ids != {live_bid}):
            continue
        rank = 0 if live_bid is not None and live_bid in ids else 1
        scored_entries.append((rank, idx, blob_slice))
    for rank in (0, 1):
        selected = None
        for priority, _, blob_slice in scored_entries:
            if rank != priority:
                continue
            try:
                found = _extract_nt36532_from_fdt(blob_slice)
            except TouchConflict:
                raise
            except ValueError:
                continue
            if found is not None:
                if selected is not None and selected != found:
                    raise TouchConflict("同优先级的 NT36532 固件不一致，无法确认触控板型")
                selected = found
        if selected is not None:
            return selected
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


def _resolve_dm_block_node(dm_name: str, *,
                           mapper_dir: Path = Path("/dev/mapper"),
                           sys_block: Path = Path("/sys/class/block"),
                           dev_dirs: tuple[Path, ...] = (Path("/dev"), Path("/dev/block")),
                           wait_seconds: float = 0.0) -> Path:
    """在无 udevd 的极简内存安装环境中优先从 sysfs 反查 /dev/dm-* 原生块设备节点，并兼容 /dev/mapper/<name>。"""
    mapper_node = Path(mapper_dir) / dm_name
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        if sys_block.is_dir():
            with suppress(OSError):
                for entry in sorted(sys_block.glob("dm-*"), key=lambda p: p.name):
                    name_file = entry / "dm/name"
                    if not name_file.is_file():
                        continue
                    with suppress(OSError):
                        if name_file.read_text(encoding="utf-8", errors="replace").strip() == dm_name:
                            for d_root in dev_dirs:
                                cand = Path(d_root) / entry.name
                                if cand.exists():
                                    return cand
        if mapper_node.exists():
            return mapper_node
        if time.monotonic() >= deadline:
            return mapper_node
        time.sleep(0.05)


@contextmanager
def mount_super_partition_ro(super_dev: Path, partition_name: str, *,
                             slot: str | None = None, runner=subprocess.run,
                             mapper_dir: Path = Path("/dev/mapper"),
                             sys_block: Path = Path("/sys/class/block"),
                             dev_dirs: tuple[Path, ...] = (Path("/dev"), Path("/dev/block"))):
    """以只读方式通过 dmsetup 线性映射并挂载 super 中的 EROFS/EXT4/F2FS 逻辑分区，退出时彻底清理。"""
    extents = parse_lp_linear_extents(super_dev, partition_name, slot=slot)
    table = _format_dm_linear_table(super_dev, extents)
    dm_name = f"caihong_ro_{re.sub(r'[^A-Za-z0-9_]', '_', partition_name)}_{os.getpid()}"
    mnt = Path(tempfile.mkdtemp(prefix=f"caihong-{partition_name}-"))
    dm_kwargs = {"env": {**os.environ, "DM_DISABLE_UDEV": "1"}} if runner is subprocess.run else {}
    created = False
    mounted = False
    try:
        runner(["dmsetup", "create", "--readonly", dm_name], input=table, text=True, check=True,
               stdout=subprocess.PIPE, stderr=subprocess.PIPE, **dm_kwargs)
        created = True
        dm_node = _resolve_dm_block_node(
            dm_name,
            mapper_dir=mapper_dir,
            sys_block=sys_block,
            dev_dirs=dev_dirs,
            wait_seconds=1.0 if runner is subprocess.run else 0.0,
        )
        if runner is subprocess.run and not dm_node.exists():
            with suppress(OSError, subprocess.SubprocessError):
                runner(["dmsetup", "mknodes", dm_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, **dm_kwargs)
            dm_node = _resolve_dm_block_node(
                dm_name, mapper_dir=mapper_dir, sys_block=sys_block, dev_dirs=dev_dirs, wait_seconds=0.5
            )
        mount_errors: list[str] = []
        for fs_type, opts in (("erofs", "ro"), ("ext4", "ro,noload"), ("f2fs", "ro,norecovery")):
            res = runner(["mount", "-t", fs_type, "-o", opts, str(dm_node), str(mnt)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0:
                mounted = True
                break
            err_msg = (getattr(res, "stderr", "") or "").strip()
            if err_msg:
                mount_errors.append(f"{fs_type}: {err_msg.splitlines()[-1]}")
        if not mounted:
            detail = f" ({'; '.join(mount_errors)})" if mount_errors else ""
            raise RuntimeError(f"无法以只读方式挂载 {partition_name} [{dm_node}]{detail}")
        yield mnt
    finally:
        if mounted:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["umount", str(mnt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if created:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["dmsetup", "remove", dm_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **dm_kwargs)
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


PROJECT_PROPS = ("oplus,project-id", "oplus,prjversion")
PROJECT_KEYS = ("oplusboot.prjname", "androidboot.project_name", "androidboot.prjname", "pad.project_id")


def _project_value(raw):
    if not raw:
        return None
    if re.fullmatch(rb"(?:[0-9]{5,6}|(?:0[xX])?[0-9a-fA-F]{4})\0?", raw):
        return baseline.normalize_project_id(raw.rstrip(b"\0").decode())
    if len(raw) == 4:
        value, = struct.unpack(">I", raw)
        return baseline.normalize_project_id(str(value)) if value else None
    raise ValueError("设备树项目号编码无效")


def dt_identity(model, compatible):
    """Match the installer-supplied DT root, independently of ABL identity."""
    return hashlib.sha256(model.rstrip(b"\0") + b"\0" + compatible.rstrip(b"\0")).hexdigest()


def resolve_project(text, properties):
    values = {
        norm
        for k, _, v in (token.partition("=") for token in text.split())
        if k in PROJECT_KEYS and (norm := baseline.normalize_project_id(v))
    }
    for key in PROJECT_PROPS:
        if key in properties:
            value = _project_value(properties[key])
            if value:
                values.add(value)
    if len(values) > 1:
        raise ValueError("Android、启动参数与设备树的项目号相互冲突")
    return next(iter(values), None)


def _read_runtime_board_hints_ex(abl_cmdline_path="/run/caihong/abl-cmdline",
                                 dt_root="/proc/device-tree") -> tuple[str | None, bool, str | None]:
    text = ""
    with suppress(FileNotFoundError):
        text = Path(abl_cmdline_path).read_text(encoding="utf-8", errors="replace")
    args = dict(item.split("=", 1) for item in text.split() if "=" in item)
    board_ext = args.get("oplusboot.bt_nvm") or args.get("androidboot.bt_board") or None
    properties = {}
    if dt_root:
        dt = Path(dt_root)
        for key in PROJECT_PROPS:
            with suppress(FileNotFoundError):
                properties[key] = (dt / key).read_bytes()
        if board_ext is None:
            with suppress(OSError):
                bid_path = dt / "qcom,board-id"
                if bid_path.is_file():
                    raw = bid_path.read_bytes()
                    if len(raw) >= 4:
                        bid = struct.unpack_from(">I", raw, 0)[0] & 0xFF
                        if bid:
                            board_ext = f"b{bid:02x}"
    project_id = resolve_project(text, properties)
    return project_id, bool(project_id), board_ext


def _read_runtime_board_hints(abl_cmdline_path="/run/caihong/abl-cmdline",
                              dt_root="/proc/device-tree") -> tuple[str | None, str | None]:
    """兼容二元组返回 (project_id, board_ext)。"""
    project_id, _explicit, board_ext = _read_runtime_board_hints_ex(
        abl_cmdline_path=abl_cmdline_path, dt_root=dt_root
    )
    return project_id, board_ext


def _extract_fdt_touch_firmware_name(fdt_bytes: bytes | None) -> str | None:
    if not fdt_bytes:
        return None
    with suppress(ValueError):
        nodes = dict(_iter_fdt_nodes(fdt_bytes))
        for path, props in nodes.items():
            if not _enabled(nodes, path):
                continue
            compat = props.get("compatible", b"")
            if b"novatek,nf_nt36532" in compat.split(b"\0"):
                raw = props.get("firmware_name", b"").split(b"\0", 1)[0].strip()
                if raw:
                    return raw.decode("ascii", "ignore").upper() or None
    return None


def score_nt36532_candidate_path(posix_path: str, project_id: str | None, *,
                                 project_explicit: bool = True,
                                 source_rank: int = 1,
                                 fdt_firmware_name: str | None = None) -> tuple[int | float, int | float, int, str]:
    """统一为电脑端与平板端的 NT36532 触控固件路径打分：精确项目号 > 原厂同板共享目录(23926) > 通用路径 > 拒绝异项目。"""
    parts = [seg for seg in posix_path.replace("\\", "/").split("/") if seg]
    filename_upper = parts[-1].upper() if parts else ""
    stem_upper, dot, ext_upper = filename_upper.rpartition(".")
    if not dot or ext_upper not in ("IMG", "BIN"):
        return (2, 9, source_rank, posix_path)
    prj = baseline.normalize_project_id(project_id) or ""
    dir_parts = parts[:-1]
    ids = {seg for seg in dir_parts if re.fullmatch(r"\d{5,6}", seg)}
    ids.update(re.findall(r"(?:^|[_-])(?:PRJ|PROJECT)[_-]?(\d{5,6})(?=[_.-]|$)", filename_upper))
    # A leading project field followed by the panel vendor is unambiguous.
    # Keep bare version/date suffixes out of board selection.
    ids.update(re.findall(r"^FW_NT36532[_-](\d{5,6})[_-](?:CSOT|HUAXING)(?:[_.-]|$)", filename_upper))
    shared_dirs = set(baseline.CFG.get("shared_touch_project_dirs", ("23926",)))
    supported_prjs = set(baseline.CFG.get("supported_project_ids", ("23926",)))
    if ids:
        if not project_explicit or not prj:
            prj_rank: int | float = 2
        elif ids == {prj}:
            prj_rank = 0
        elif prj in supported_prjs and ids <= shared_dirs:
            prj_rank = 0.5
        else:
            prj_rank = 2
    else:
        prj_rank = 1

    clean_stem = re.sub(r"[_-](?:(?:PRJ|PROJECT)[_-]?)?\d{5,6}(?=[_-]|$)", "", stem_upper)
    is_test_variant = bool(
        re.search(r"(?:^|[_-])(?:AGING|MP|FACTORY|TEST|DEBUG|SAMPLE|BASELINE|OLD|BAK)(?:[_-]|$)", stem_upper)
    )
    if is_test_variant:
        base_panel = 0.8
    elif clean_stem == "FW_NT36532_HUAXING":
        base_panel = 0.0
    elif clean_stem == "FW_NT36532_CSOT":
        base_panel = 0.1
    elif "HUAXING" in stem_upper:
        base_panel = 0.3
    elif "CSOT" in stem_upper:
        base_panel = 0.4
    elif clean_stem == "FW_NT36532":
        base_panel = 0.9
    else:
        base_panel = 1.0

    fw_hint = (fdt_firmware_name or "").strip().upper()
    hint_bias = 0.0
    if fw_hint and base_panel in (0.3, 0.4):
        short_hint = fw_hint.removeprefix("0X")
        if fw_hint in stem_upper or (len(short_hint) >= 6 and short_hint in stem_upper):
            hint_bias = -0.25
        elif re.search(r"0X[0-9A-Z]{6,}", stem_upper):
            hint_bias = 0.25

    ext_bias = 0.0 if ext_upper == "IMG" else 0.02
    tp_idx = next((i for i, seg in enumerate(dir_parts) if seg.lower() == "tp"), -1)
    extra_subdirs = [
        seg for seg in (dir_parts[tp_idx + 1:] if tp_idx >= 0 else ())
        if not re.fullmatch(r"\d{5,6}", seg)
    ]
    depth_bias = 0.2 if extra_subdirs else 0.0
    panel_rank = round(max(0.0, base_panel + hint_bias) + ext_bias + depth_bias, 4)
    return (prj_rank, panel_rank, source_rank, posix_path)


def build_nt36532_candidate(posix_path: str, raw_blob: bytes, project_id: str | None, *,
                            project_explicit: bool = True,
                            source_rank: int = 1,
                            live_fdt: bytes | None = None) -> tuple[tuple, bytes, str] | None:
    """结合路径层级、本板硬件 PID(0x5F91)、生效设备树 firmware_name 与 FwUp 容器元数据构建确定性候选记录。"""
    fdt_fw_name = _extract_fdt_touch_firmware_name(live_fdt)
    base_score = score_nt36532_candidate_path(
        posix_path, project_id,
        project_explicit=project_explicit,
        source_rank=source_rank,
        fdt_firmware_name=fdt_fw_name,
    )
    if base_score[0] >= 2:
        return None
    payload = extract_nt36532_from_fwup(raw_blob)
    # XNU PadTouchGpio padTouchValidFirmware 要求本板 CSOT/华星面板 PID 0x5F91（小端 \x91\x5f）
    pid_rank = 0 if b"\x91\x5f" in payload else 1
    fwup_exact_header_path = 0
    fwup_version = 0
    if len(raw_blob) >= 80 and raw_blob[:4] == b"FwUp":
        fwup_version = struct.unpack_from("<I", raw_blob, 4)[0]
        embedded_rel = raw_blob[20:80].split(b"\0", 1)[0].decode("ascii", "ignore").strip().replace("\\", "/")
        norm_posix = posix_path.replace("\\", "/")
        if embedded_rel and norm_posix.endswith("/" + embedded_rel.lstrip("/")):
            fwup_exact_header_path = 1
    prj_rank, panel_rank, src_rank, path_key = base_score
    full_score = (prj_rank, pid_rank, panel_rank, src_rank, -fwup_exact_header_path, -fwup_version, path_key)
    return (full_score, payload, posix_path)


def choose_touch_firmware(candidates):
    def tier_key(score):
        return score[:-1] if len(score) > 4 else score[:3]

    best = min(candidates, key=lambda item: item[0])
    best_tier = tier_key(best[0])
    conflicts = [
        path for score, payload, path in candidates
        if tier_key(score) == best_tier and payload != best[1]
    ]
    if conflicts:
        conflict_list = ", ".join(sorted({best[2], *conflicts}))
        raise TouchConflict(f"同一项目、面板和来源存在多份不同的 NT36532 固件: {conflict_list}")
    return best


def _copy_first_valid(candidates: tuple[Path, ...], dst: Path, copied: list[str], root: Path, *,
                      validator=None, warnings: list[str] | None = None) -> bool:
    if dst.is_file():
        if validator is None:
            return True
        try:
            validator(dst.read_bytes())
            return True
        except (OSError, ValueError):
            dst.unlink(missing_ok=True)
    for src in candidates:
        if not src.is_file():
            continue
        try:
            blob = src.read_bytes()
            if not blob:
                continue
            if validator is not None:
                validator(blob)
        except (OSError, ValueError) as exc:
            if warnings is not None:
                warnings.append(f"跳过无效固件候选 {src}: {exc}")
            continue
        _write_bytes(dst, blob, copied, root)
        return True
    return False


def _copy_first_existing(candidates: tuple[Path, ...], dst: Path, copied: list[str], root: Path) -> bool:
    return _copy_first_valid(candidates, dst, copied, root, validator=None)


def _extract_from_vendor_tree(mnt: Path, dest: Path, copied: list[str], *,
                              project_id: str | None = None,
                              project_explicit: bool = True,
                              source_name: str = "vendor",
                              tp_pool: list[tuple[tuple[int, int, int, str], bytes, str]] | None = None,
                              live_fdt: bytes | None = None,
                              warnings: list[str] | None = None) -> None:
    fw = mnt / "firmware"
    search_roots = (
        fw,
        fw / "qcom/sm8650/Oneplus/caihong",
        fw / "qcom/sm8650",
        mnt / "firmware_mnt/image",
    )
    validated_map = {
        "gen70900_sqe.fw": validate_a750_sqe_firmware,
        "gen70900_aqe.fw": None,
        "gmu_gen70900.bin": validate_a750_gmu_firmware,
    }
    for name, validator in validated_map.items():
        _copy_first_valid(
            tuple(r / name for r in search_roots),
            dest / "qcom" / name,
            copied,
            dest,
            validator=validator,
            warnings=warnings,
        )
    _copy_first_valid(
        tuple(r / "gen70900_zap.mbn" for r in search_roots),
        dest / "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn",
        copied,
        dest,
        validator=lambda blob: _validate_staged_zap(live_fdt, blob),
        warnings=warnings,
    )
    _copy_first_valid(
        tuple(r / "vpu33_4v.mbn" for r in search_roots),
        dest / "qcom/sm8650/Oneplus/caihong/vpu33_4v.mbn",
        copied,
        dest,
        validator=None,
    )
    dsp_dest = dest / "qcom/sm8650/Oneplus/caihong"
    for r in search_roots:
        if not r.is_dir():
            continue
        for stem in ("adsp", "adsp_dtb", "cdsp", "cdsp_dtb"):
            for item in sorted(r.glob(f"{stem}.*")):
                if item.is_file() and not (dsp_dest / item.name).exists():
                    _copy_if_exists(item, dsp_dest / item.name, copied, dest)
            mdt_src = dsp_dest / f"{stem}.mdt"
            mbn_dst = dsp_dest / f"{stem}.mbn"
            if mdt_src.is_file() and mdt_src.stat().st_size > 0 and not mbn_dst.exists():
                _copy_if_exists(mdt_src, mbn_dst, copied, dest)
    tp_dir = fw / "tp"
    if tp_dir.is_dir():
        src_rank = 0 if source_name.startswith("odm") else 1
        local_candidates: list[tuple[tuple[int, int, int, str], bytes, str]] = []
        for item in tp_dir.rglob("FW_NT36532*"):
            if not item.is_file():
                continue
            rel = f"{source_name}/{item.relative_to(mnt).as_posix()}"
            pre_score = score_nt36532_candidate_path(
                rel, project_id, project_explicit=project_explicit, source_rank=src_rank,
                fdt_firmware_name=_extract_fdt_touch_firmware_name(live_fdt),
            )
            if pre_score[0] >= 2:
                if warnings is not None:
                    warnings.append(f"跳过异项目或非标准触控固件 {rel}，目标项目 {project_id}")
                continue
            try:
                if item.stat().st_size > 1 << 20:
                    raise ValueError("触控固件超出 1 MiB 读取限制")
                cand = build_nt36532_candidate(
                    rel, item.read_bytes(), project_id,
                    project_explicit=project_explicit, source_rank=src_rank, live_fdt=live_fdt,
                )
            except (OSError, ValueError) as exc:
                if warnings is not None:
                    warnings.append(f"跳过无效触控固件 {rel}: {exc}")
                continue
            if cand is not None:
                local_candidates.append(cand)
        if tp_pool is not None:
            tp_pool.extend(local_candidates)
        elif local_candidates:
            best_score, best_payload, _best_rel = choose_touch_firmware(local_candidates)
            _write_bytes(dest / "novatek/odm-nt36532.bin", best_payload, copied, dest)
    for bt_dir in (fw, mnt / "bt_firmware", mnt / "bt_firmware/image"):
        if not bt_dir.is_dir():
            continue
        _copy_first_valid(
            (bt_dir / "hmtbtfw20.tlv",),
            dest / "qca/hmtbtfw20.tlv",
            copied,
            dest,
            validator=lambda b: validate_bt_firmware_blob(b, "蓝牙 Rampatch 固件"),
            warnings=warnings,
        )
        for item in sorted(bt_dir.glob("hmtnv20*")):
            if item.is_file():
                _copy_first_valid(
                    (item,),
                    dest / "qca" / item.name,
                    copied,
                    dest,
                    validator=lambda b: validate_bt_firmware_blob(b, f"蓝牙 NVM ({item.name})"),
                    warnings=warnings,
                )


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
        warnings.append("persist: 未找到本机 persist 分区，传感器将回退型号级默认零偏置表")
        return
    with mount_ext4_ro(persist_dev, runner=runner) as mnt:
        reg_dir = mnt / "sensors/registry/registry"
        if not reg_dir.is_dir():
            warnings.append("persist: 未找到 sensors/registry/registry 目录，传感器将回退型号级默认零偏置表")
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
        else:
            warnings.append("persist: 本机传感器注册表为空，传感器将回退型号级默认零偏置表")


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


WIFI_FIRMWARE = ("amss.bin", "m3.bin", "board.bin", "regdb.bin")
OPTIONAL_WIFI_FIRMWARE = ("board-2.bin",)
ATH12K_BOARD_MAGIC = b"QCA-ATH12K-BOARD\x00"
ATH12K_BOARD_HEADER_LEN = 20
ATH12K_BD_IE_BOARD = 0
ATH12K_BD_IE_REGDB = 1
ATH12K_BD_SUB_NAME = 0
ATH12K_BD_SUB_DATA = 1
WCN7850_FALLBACK_BDF_NAME = (
    "bus=pci,vendor=17cb,device=1107,subsystem-vendor=17cb,"
    "subsystem-device=1107,qmi-chip-id=2,qmi-board-id=255"
)


WIFI_SOURCES = {
    "amss.bin": ("fw_amss", ("amss20.bin", "amss.bin")),
    "m3.bin": ("fw_m3", ("phy_ucode20.elf", "phy_ucode.elf")),
    "board.bin": (None, ("bdwlan.elf",)),
    "regdb.bin": (None, ("regdb.bin",)),
}
WIFI_MAX_BYTES = 32 << 20


def parse_ath12k_board2(data: bytes) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """解析上游 QCA-ATH12K-BOARD (board-2.bin) 容器，返回 (boards, regdbs) 映射。"""
    if not (64 <= len(data) <= WIFI_MAX_BYTES) or not data.startswith(ATH12K_BOARD_MAGIC):
        raise ValueError("WCN7850 board-2.bin 魔数或长度无效")
    boards: dict[str, bytes] = {}
    regdbs: dict[str, bytes] = {}
    pos = ATH12K_BOARD_HEADER_LEN
    total = len(data)
    while pos + 8 <= total:
        ie_id, ie_len = struct.unpack_from("<II", data, pos)
        pos += 8
        if ie_len > total - pos:
            raise ValueError("WCN7850 board-2.bin 顶层 IE 截断")
        ie_end = pos + ie_len
        if ie_id in (ATH12K_BD_IE_BOARD, ATH12K_BD_IE_REGDB):
            sub_pos = pos
            cur_name: str | None = None
            target = boards if ie_id == ATH12K_BD_IE_BOARD else regdbs
            while sub_pos + 8 <= ie_end:
                sub_id, sub_len = struct.unpack_from("<II", data, sub_pos)
                sub_pos += 8
                if sub_len > ie_end - sub_pos:
                    raise ValueError("WCN7850 board-2.bin 子 IE 截断")
                payload = data[sub_pos:sub_pos + sub_len]
                sub_pos += (sub_len + 3) & ~3
                if sub_id == ATH12K_BD_SUB_NAME:
                    cur_name = payload.rstrip(b"\0").decode("ascii", errors="strict")
                elif sub_id == ATH12K_BD_SUB_DATA:
                    if cur_name:
                        target[cur_name] = payload
                    cur_name = None
        pos += (ie_len + 3) & ~3
    if not boards:
        raise ValueError("WCN7850 board-2.bin 缺少有效 BDF 条目")
    return boards, regdbs


def validate_ath12k_board2(data: bytes) -> None:
    """校验 board-2.bin 容器完整性。"""
    parse_ath12k_board2(data)


def _extract_upstream_wifi_fallbacks(board2_bytes: bytes) -> tuple[bytes | None, bytes | None]:
    """从上游 board-2.bin 中提取与上游 amss.bin 同源配套的 WCN7850 PCIe 通用 BDF 与 regdb。"""
    boards, regdbs = parse_ath12k_board2(board2_bytes)
    bdf = boards.get(WCN7850_FALLBACK_BDF_NAME)
    if bdf is None:
        matches = [
            blob for name, blob in boards.items()
            if "vendor=17cb,device=1107" in name and "qmi-board-id=255" in name
        ]
        if len(matches) == 1:
            bdf = matches[0]
    if bdf is not None:
        try:
            validate_wifi_blob("board.bin", bdf)
        except ValueError:
            bdf = None
    regdb = regdbs.get("bus=pci")
    if regdb is None and len(regdbs) == 1:
        regdb = next(iter(regdbs.values()))
    if regdb is not None:
        try:
            validate_wifi_blob("regdb.bin", regdb)
        except ValueError:
            regdb = None
    return bdf, regdb


def validate_wifi_blob(name: str, data: bytes) -> None:
    # Some releases supply raw MHI/board data, others use a Qualcomm ELF.
    # Check the ELF file ranges when present, without imposing one build size.
    if not 64 <= len(data) <= WIFI_MAX_BYTES or not data[:4096].strip(b"\0\xff"):
        raise ValueError(f"WCN7850 {name} 长度或内容无效")
    if not data.startswith(b"\x7fELF"):
        if (len(set(data[:4096])) < 4 or data.lstrip().startswith(b"<")
                or all(c in (9, 10, 13) or 32 <= c <= 126 for c in data)):
            raise ValueError(f"WCN7850 {name} 数据异常")
        return
    if data[4] not in (1, 2) or data[5:7] != b"\x01\x01":
        raise ValueError(f"WCN7850 {name} ELF 标识无效")
    wide = data[4] == 2
    off, = struct.unpack_from("<Q" if wide else "<I", data, 32 if wide else 28)
    stride, count = struct.unpack_from("<HH", data, 54 if wide else 42)
    if (off < (64 if wide else 52) or not count or stride < (56 if wide else 32)
            or off + count * stride > len(data)):
        raise ValueError(f"WCN7850 {name} ELF 段表截断")
    payload = False
    for i in range(count):
        at = off + i * stride
        start, size = struct.unpack_from("<Q16xQ" if wide else "<I8xI", data, at + (8 if wide else 4))
        # A first PT_LOAD may legitimately start at offset zero.
        payload |= bool(size and start + size > off + count * stride
                        and int.from_bytes(data[at:at+4], "little") == 1)
        if size and start + size > len(data):
            raise ValueError(f"WCN7850 {name} ELF 数据段截断")


    if not payload:
        raise ValueError(f"WCN7850 {name} ELF 缺少可加载的固件段")


VPU_FILE = "qcom/sm8650/Oneplus/caihong/vpu33_4v.mbn"
VPU_ADDON = "firmware/qcom/sm8650/caihong/vpu33_4v.mbn"
RADIO_DIR = "firmware/ath12k/WCN7850/hw2.0"
ONLINE_VPU_CANDIDATES = tuple(p.replace("gen70900_zap.mbn", "vpu33_4v.mbn") for p in ONLINE_ZAP_CANDIDATES)
REQUIRED_ADT = ("opd2404-nt36532-fw", "opd2404-a750-gmu-fw", "opd2404-a750-sqe-fw", "opd2404-a750-zap-fw")


def firmware_digest(blobs, wifi, vpu=None):
    entries = {key: blobs[key] for key in REQUIRED_ADT}
    probe = "opd2404-nt36532-probe-fw"
    if probe in blobs:
        entries[probe] = blobs[probe]
    entries.update({f"{RADIO_DIR}/{key}": wifi[key] for key in WIFI_FIRMWARE})
    for opt in OPTIONAL_WIFI_FIRMWARE:
        if opt in wifi and wifi[opt]:
            entries[f"{RADIO_DIR}/{opt}"] = wifi[opt]
    if vpu:
        entries[VPU_ADDON] = vpu
    digest = hashlib.sha256()
    for name, data in sorted(entries.items()):
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def stage_verified_addon(addon, wifi, vpu=None):
    wifi_digest(wifi)
    copied = []
    if vpu:
        _write_bytes(addon / VPU_ADDON, vpu, copied, addon)
    for name in WIFI_FIRMWARE:
        _write_bytes(addon / RADIO_DIR / name, wifi[name], copied, addon)
    for opt in OPTIONAL_WIFI_FIRMWARE:
        if opt in wifi and wifi[opt]:
            validate_ath12k_board2(wifi[opt])
            _write_bytes(addon / RADIO_DIR / opt, wifi[opt], copied, addon)
    _write_bytes(addon / RADIO_DIR / "join.txt", b"\n\n", copied, addon)
    require_wifi_firmware(addon)
    return sorted(copied)


def wifi_digest(files):
    names = list(WIFI_FIRMWARE) + [opt for opt in OPTIONAL_WIFI_FIRMWARE if opt in files and files[opt]]
    hashes = [hashlib.sha256(files[name]).digest() for name in names]
    if len(set(hashes)) != len(hashes):
        raise ValueError("WCN7850 不同用途的固件内容重复")
    return hashlib.sha256(b"".join(hashes)).hexdigest()


def select_wifi_firmware(read_stock, read_upstream, *, sources=None):
    """Android 预缩容与平板安装共享候选顺序和格式校验。"""
    selected = {}
    upstream_b2 = None
    upstream_bdf = None
    upstream_regdb = None
    raw_b2 = read_upstream("fw_b2")
    if raw_b2:
        try:
            upstream_bdf, upstream_regdb = _extract_upstream_wifi_fallbacks(raw_b2)
            upstream_b2 = raw_b2
        except ValueError:
            upstream_b2 = None
            upstream_bdf = None
            upstream_regdb = None

    amss_from_upstream = False
    for name in ("amss.bin", "m3.bin"):
        upstream, stock = WIFI_SOURCES[name]
        for key in ([upstream] if upstream else []) + list(stock):
            blob = read_upstream(key) if key == upstream else read_stock(key)
            if not blob:
                continue
            try:
                validate_wifi_blob(name, blob)
            except ValueError:
                continue
            selected[name] = blob
            if name == "amss.bin" and key == upstream:
                amss_from_upstream = True
            if sources is not None:
                sources[name] = ("upstream/" if key == upstream else "modem/kiwi/") + key
            break

    if upstream_b2 is not None:
        selected["board-2.bin"] = upstream_b2
        if sources is not None:
            sources["board-2.bin"] = "upstream/fw_b2"

    upstream_override = {
        "board.bin": (upstream_bdf, "upstream/fw_b2#board"),
        "regdb.bin": (upstream_regdb, "upstream/fw_b2#regdb"),
    }
    for name in ("board.bin", "regdb.bin"):
        cand_blob, cand_src = upstream_override[name]
        if amss_from_upstream and cand_blob is not None:
            selected[name] = cand_blob
            if sources is not None:
                sources[name] = cand_src
            continue
        _, stock = WIFI_SOURCES[name]
        for key in stock:
            blob = read_stock(key)
            if not blob:
                continue
            try:
                validate_wifi_blob(name, blob)
            except ValueError:
                continue
            selected[name] = blob
            if sources is not None:
                sources[name] = "modem/kiwi/" + key
            break

    if set(WIFI_FIRMWARE) <= set(selected):
        wifi_digest(selected)
    return selected


def _missing_wifi_files(fw):
    root = Path(fw) / "ath12k/WCN7850/hw2.0"
    bad = []
    files = {}
    for name in WIFI_FIRMWARE:
        p = root / name
        try:
            if not p.is_file() or p.is_symlink() or p.stat().st_size > WIFI_MAX_BYTES:
                raise ValueError
            files[name] = p.read_bytes()
            validate_wifi_blob(name, files[name])
        except (OSError, ValueError):
            bad.append(name)
    if not bad:
        wifi_digest(files)
    return bad


def require_wifi_firmware(addon):
    missing = _missing_wifi_files(Path(addon) / "firmware")
    if missing:
        raise ValueError("WCN7850 固件缺失或无效，已中止安装 " + ", ".join(missing))


def _has_complete_core_files(fw_dir: Path) -> bool:
    tp_valid = False
    for tp_rel in ("novatek/odm-nt36532.bin", "novatek/DT-novatek-nt36532.bin"):
        tp_path = fw_dir / tp_rel
        if tp_path.is_file():
            try:
                validate_nt36532_firmware(tp_path.read_bytes())
                tp_valid = True
            except (OSError, ValueError):
                return False
    if not tp_valid:
        return False
    for rel, validator in (
        ("qcom/gmu_gen70900.bin", validate_a750_gmu_firmware),
        ("qcom/gen70900_sqe.fw", validate_a750_sqe_firmware),
        ("qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn", validate_a750_zap_firmware),
    ):
        p = fw_dir / rel
        if not p.is_file():
            return False
        try:
            validator(p.read_bytes())
        except (OSError, ValueError):
            return False
    return not _missing_wifi_files(fw_dir)


def _replace_directory_contents(staging: Path, dest: Path) -> None:
    """Publish a whole generation. Linux can atomically swap two directory names."""
    if dest.is_symlink():
        raise ValueError("固件目录不能是符号链接")
    if not dest.exists() or (os.name == "posix" and not any(dest.iterdir())):
        staging.replace(dest)
        return
    if any(dest.iterdir()) and not (dest / STAGED_SLOT_MARKER).is_file():
        raise ValueError("拒绝替换未由安装器管理的非空固件目录")
    if sys.platform == "linux":
        import ctypes
        # RENAME_EXCHANGE leaves the old tree under TemporaryDirectory for cleanup.
        exchange = ctypes.CDLL(None, use_errno=True).renameat2
        if exchange(-100, os.fsencode(staging), -100, os.fsencode(dest), 2):
            raise OSError(ctypes.get_errno(), "无法原子切换固件目录")
        return
    # Non-device developer hosts need not support renameat2.
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        old = Path(tmp) / "previous"
        dest.rename(old)
        try:
            staging.rename(dest)
        except BaseException:
            old.rename(dest)
            raise


def stage_linux_firmware(dest_dir="/run/fw", *, slot=None, labels_dir="/dev/disk/by-partlabel",
                         upstream_dir=DEFAULT_UPSTREAM_ATH12K_DIR,
                         live_fdt_path="/sys/firmware/fdt",
                         project_id: str | None = None,
                         runner=subprocess.run) -> dict:
    """在独立暂存树中完整提取并校验本机当前活动槽固件，完成后原子替换目标目录。"""
    final_dest = Path(dest_dir)
    final_dest.parent.mkdir(parents=True, exist_ok=True)
    labels = Path(labels_dir)
    upstream = _resolve_upstream_dir(upstream_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot(strict=True)
    detected_prj, prj_explicit, detected_bt_ext = _read_runtime_board_hints_ex()
    if prj_explicit and project_id and detected_prj != project_id:
        raise ValueError("固件项目号与本机不一致")
    effective_prj = project_id or detected_prj
    effective_prj_explicit = True if project_id else prj_explicit
    if effective_prj_explicit and effective_prj not in baseline.CFG["supported_project_ids"]:
        raise ValueError("固件来源项目号未获当前板级配置支持")

    with tempfile.TemporaryDirectory(dir=final_dest.parent, prefix=".fw-stage-") as tmp_root:
        dest = Path(tmp_root)
        copied: list[str] = []
        warnings: list[str] = []

        live_fdt: bytes | None = None
        if live_fdt_path:
            with suppress(OSError):
                fdt_p = Path(live_fdt_path)
                if fdt_p.is_file():
                    live_fdt = fdt_p.read_bytes()

        verify_display_profile(live_fdt)
        # 1. 从本机生效 FDT 或 dtbo_<slot> 提取 NT36532 触控固件，并记录是否直接来自本机生效 FDT
        live_fdt_touch: bytes | None = None
        if live_fdt:
            live_fdt_touch = _extract_nt36532_from_fdt(live_fdt)
        dtbo_dev = labels / f"dtbo_{slot}"
        if dtbo_dev.exists():
            try:
                touch_fw = (
                    live_fdt_touch
                    if live_fdt_touch is not None
                    else extract_nt36532_from_dtbo(dtbo_dev.read_bytes(), live_fdt_bytes=live_fdt)
                )
                _write_bytes(dest / "novatek/DT-novatek-nt36532.bin", touch_fw, copied, dest)
            except TouchConflict:
                raise
            except (OSError, ValueError) as exc:
                warnings.append(f"dtbo_{slot}: {exc}")
        elif live_fdt:
            if live_fdt_touch is not None:
                _write_bytes(dest / "novatek/DT-novatek-nt36532.bin", live_fdt_touch, copied, dest)
            else:
                warnings.append("live_fdt: FDT 中未找到有效的 NT36532 触控固件")
        else:
            warnings.append(f"缺少分区 dtbo_{slot}")

        # 2. 只读挂载 super 中的 vendor_<slot> 与 odm_<slot>，汇集全部分区候选后按板级优先级择优
        tp_pool: list[tuple[tuple[int, int, int, str], bytes, str]] = []
        super_dev = labels / "super"
        if super_dev.exists():
            for part_prefix in ("vendor", "odm"):
                part_name = f"{part_prefix}_{slot}"
                try:
                    with mount_super_partition_ro(super_dev, part_name, slot=slot, runner=runner) as mnt:
                        _extract_from_vendor_tree(
                            mnt,
                            dest,
                            copied,
                            project_id=effective_prj,
                            project_explicit=effective_prj_explicit,
                            source_name=part_name,
                            tp_pool=tp_pool,
                            live_fdt=live_fdt,
                            warnings=warnings,
                        )
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    warnings.append(f"{part_name}: {exc}")
        else:
            warnings.append("缺少分区 super")

        selected_tp_source: str | None = None
        if tp_pool:
            _, best_tp_payload, best_tp_rel = choose_touch_firmware(tp_pool)
            _write_bytes(dest / "novatek/odm-nt36532.bin", best_tp_payload, copied, dest)
            selected_tp_source = best_tp_rel
        elif live_fdt_touch is not None:
            selected_tp_source = "live_fdt"
        elif (dest / "novatek/DT-novatek-nt36532.bin").is_file():
            selected_tp_source = f"dtbo_{slot}"

        # 3. 只读挂载 modem_<slot> 提取 WCN7850 板级配置、监管库、DSP、兜底 PIL 镜像与备用无线固件
        modem_dev = labels / f"modem_{slot}"
        ath_root = dest / "ath12k/WCN7850/hw2.0"
        ath_board = ath_root / "caihong"
        stock_wifi = {}
        if modem_dev.exists():
            try:
                with mount_vfat_ro(modem_dev, runner=runner) as mnt:
                    image_dir = mnt / "image"
                    kiwi = image_dir / "kiwi"
                    for _, names in WIFI_SOURCES.values():
                        for name in names:
                            path = kiwi / name
                            if path.is_file() and path.stat().st_size <= WIFI_MAX_BYTES:
                                stock_wifi[name] = path.read_bytes()
                    if image_dir.is_dir():
                        for name, validator in (
                            ("gen70900_sqe.fw", validate_a750_sqe_firmware),
                            ("gen70900_aqe.fw", None),
                            ("gmu_gen70900.bin", validate_a750_gmu_firmware),
                        ):
                            _copy_first_valid(
                                (image_dir / name,),
                                dest / "qcom" / name,
                                copied,
                                dest,
                                validator=validator,
                                warnings=warnings,
                            )
                        _copy_first_valid(
                            (image_dir / "gen70900_zap.mbn",),
                            dest / "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn",
                            copied,
                            dest,
                            validator=lambda blob: _validate_staged_zap(live_fdt, blob),
                            warnings=warnings,
                        )
                        _copy_first_valid(
                            (image_dir / "vpu33_4v.mbn",),
                            dest / "qcom/sm8650/Oneplus/caihong/vpu33_4v.mbn",
                            copied,
                            dest,
                            validator=None,
                        )
                        dsp_dest = dest / "qcom/sm8650/Oneplus/caihong"
                        for stem in ("adsp", "adsp_dtb", "cdsp", "cdsp_dtb"):
                            for item in sorted(image_dir.glob(f"{stem}.*")):
                                if item.is_file():
                                    _copy_if_exists(item, dsp_dest / item.name, copied, dest)
                            mdt_src = dsp_dest / f"{stem}.mdt"
                            mbn_dst = dsp_dest / f"{stem}.mbn"
                            if mdt_src.is_file() and mdt_src.stat().st_size > 0 and not mbn_dst.exists():
                                _copy_if_exists(mdt_src, mbn_dst, copied, dest)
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
                        _copy_first_valid(
                            (bt_dir / "hmtbtfw20.tlv",),
                            dest / "qca/hmtbtfw20.tlv",
                            copied,
                            dest,
                            validator=lambda b: validate_bt_firmware_blob(b, "蓝牙 Rampatch 固件"),
                            warnings=warnings,
                        )
                        for item in sorted(bt_dir.glob("hmtnv20*")):
                            if item.is_file():
                                _copy_first_valid(
                                    (item,),
                                    dest / "qca" / item.name,
                                    copied,
                                    dest,
                                    validator=lambda b: validate_bt_firmware_blob(b, f"蓝牙 NVM ({item.name})"),
                                    warnings=warnings,
                                )
            except (OSError, subprocess.SubprocessError) as exc:
                warnings.append(f"{bt_label}: {exc}")

        # 3.6 只读提取本机 persist 分区的出厂传感器校准注册表（缺失或为空时明示诊断原因）
        try:
            _extract_persist_sensors(labels, dest, copied, warnings, runner=runner)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            warnings.append(f"persist: {exc}")

        # 4. 合并主机端按需注入的 kernel.org 上游 WCN7850 固件（缺失时统一回退 amss.bin / amss20.bin）
        def load(path):
            return path.read_bytes() if path.is_file() and path.stat().st_size <= WIFI_MAX_BYTES else None

        wifi_sources = {}
        wifi = select_wifi_firmware(stock_wifi.get, lambda name: load(upstream / name), sources=wifi_sources)
        for name, data in wifi.items():
            _write_bytes(ath_root / name, data, copied, dest)
            if name not in ("board.bin", "board-2.bin"):
                _write_bytes(ath_board / name, data, copied, dest)
        if "board-2.bin" not in wifi:
            _copy_if_exists(upstream / "fw_b2", ath_root / "board-2.bin", copied, dest)

        report = {
            "slot": slot,
            "project_id": effective_prj,
            "project_explicit": effective_prj_explicit,
            "bt_board_ext": detected_bt_ext,
            "selected_touch_source": selected_tp_source,
            "wifi_sources": wifi_sources,
            "wifi_sha256": {name: hashlib.sha256(blob).hexdigest() for name, blob in wifi.items()},
            "sources": _visible_source_labels(labels, slot),
            "complete": _has_complete_core_files(dest),
            "files": sorted(set(copied)),
            "warnings": warnings,
        }
        (dest / STAGED_SLOT_MARKER).write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        if (not report["complete"] and (final_dest / STAGED_SLOT_MARKER).is_file()
                and _has_complete_core_files(final_dest)):
            raise ValueError("新固件提取不完整，已保留旧目录并停止本次使用 " + " ".join(warnings))
        _replace_directory_contents(dest, final_dest)
    return report


def _ensure_slot_staged(fw: Path, slot: str, labels: Path, *,
                        upstream_dir=DEFAULT_UPSTREAM_ATH12K_DIR, runner=subprocess.run) -> None:
    visible = _visible_source_labels(labels, slot)
    if visible:
        # A slot and its labels do not identify an OTA build. Re-read once for
        # each transaction, then consume the immutable per-transaction copy.
        stage_linux_firmware(fw, slot=slot, labels_dir=labels, upstream_dir=upstream_dir, runner=runner)
        return
    if Path("/sys/firmware/fdt").is_file() and labels == Path("/dev/disk/by-partlabel"):
        raise ValueError("本次安装无法读取活动槽固件，拒绝复用旧缓存")
    marker = fw / STAGED_SLOT_MARKER
    if not marker.is_file():
        raise ValueError("当前固件缺少可核验的槽位来源")
    meta = json.loads(marker.read_bytes())
    if not isinstance(meta, dict) or meta.get("slot") != slot:
        raise ValueError("本机固件缓存与活动槽位不符")
    project, explicit, _ = _read_runtime_board_hints_ex()
    if explicit and meta.get("project_id") != project:
        raise ValueError("缓存固件项目号与本机不符")


def _select_bluetooth_nvm(qca_dir: Path, board_ext: str | None = None, *,
                          warnings: list[str] | None = None) -> bytes | None:
    """按本机板级标识选择精确匹配或通用 hmtnv20.bin；未知板号且仅有其他板专用 NVM 时停用并告警。"""
    if not qca_dir.is_dir():
        return None
    candidates: list[Path] = []
    if board_ext:
        clean_ext = board_ext.lstrip(".")
        candidates.append(qca_dir / f"hmtnv20.{clean_ext}")
        # 兼容 b0f <-> bf 的板级十六进制扩展变体
        if re.fullmatch(r"b0[0-9a-fA-F]", clean_ext):
            candidates.append(qca_dir / f"hmtnv20.b{clean_ext[2:].lower()}")
        elif re.fullmatch(r"b[0-9a-fA-F]", clean_ext):
            candidates.append(qca_dir / f"hmtnv20.b0{clean_ext[1:].lower()}")
    candidates.append(qca_dir / "hmtnv20.bin")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
            validate_bt_firmware_blob(data, f"蓝牙 NVM ({path.name})")
            return data
        except (OSError, ValueError) as exc:
            if warnings is not None:
                warnings.append(f"跳过无效蓝牙 NVM {path.name}: {exc}")
    other_specific = sorted(p.name for p in qca_dir.glob("hmtnv20*") if p.is_file() and p.name != "hmtnv20.bin")
    if other_specific and warnings is not None:
        warnings.append(
            f"bt: 未找到与本机板号 {board_ext or '未知'} 匹配的蓝牙 NVM 或通用 hmtnv20.bin，"
            f"已拒绝混用异板专用射频参数 ({', '.join(other_specific)})"
        )
    return None


def collect_rtc_calibration_blob(*, rtc_counter_path="/sys/class/rtc/rtc0/since_epoch",
                                 reference_utc: int | None = None,
                                 reference_utc_anchor: tuple[float, float] | None = None,
                                 diagnostics: list[str] | None = None) -> bytes | None:
    """在同一时刻采样本机 PMK8550 原始 32 位秒计数器并推算当下精确 UTC，避免组装耗时引入分钟级慢偏。"""
    try:
        raw_text = Path(rtc_counter_path).read_text(encoding="utf-8").strip()
        counter = int(raw_text)
    except (OSError, ValueError) as exc:
        if diagnostics is not None:
            diagnostics.append(f"rtc: 未读取到 {rtc_counter_path} ({exc})")
        return None
    if reference_utc_anchor is not None:
        base_utc, base_mono = reference_utc_anchor
        utc = int(base_utc + max(0.0, time.monotonic() - base_mono))
    elif reference_utc is not None:
        utc = int(reference_utc)
    else:
        utc = int(time.time())
    # 仅接受未叠加现代 Epoch 偏移的硬件原始单调秒计数器（< 10 年），防止 Linux 驱动已加偏移导致双重校正或极小差值污染。
    if not (0 < counter < MAX_RAW_PMIC_COUNTER):
        if diagnostics is not None:
            diagnostics.append(f"rtc: 计数器值 {counter} 超出原始 PMIC 单调计数范围，已跳过偏移注入")
        return None
    if not (EARLIEST_VALID_UTC <= utc <= 0xFFFFFFFF and utc > counter):
        if diagnostics is not None:
            diagnostics.append(f"rtc: 基准 UTC {utc} 无效，已跳过偏移注入")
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
                               reference_utc_anchor: tuple[float, float] | None = None,
                               live_fdt_path="/sys/firmware/fdt",
                               runner=subprocess.run) -> dict[str, bytes]:
    """收集需在平板本地注入 macOS board.adt /chosen 节点的本机专有固件、传感器校准与 RTC 校准。"""
    fw = Path(linux_fw_dir)
    labels = Path(labels_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot(strict=True)
    _ensure_slot_staged(fw, slot, labels, upstream_dir=upstream_dir, runner=runner)

    live_fdt: bytes | None = None
    if live_fdt_path:
        with suppress(OSError):
            lp = Path(live_fdt_path)
            if lp.is_file():
                live_fdt = lp.read_bytes()
    verify_display_profile(live_fdt)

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
        (
            "opd2404-a750-zap-fw",
            fw / "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn",
            lambda b: _validate_staged_zap(live_fdt, b),
        ),
        (
            "opd2404-bt-rampatch",
            fw / "qca/hmtbtfw20.tlv",
            lambda b: validate_bt_firmware_blob(b, "蓝牙 Rampatch 固件"),
        ),
        ("opd2404-sensor-registry", fw / "sensors/persist-registry.bin", None),
    ):
        blob = _read_first(path)
        if blob:
            if validator is not None:
                validator(blob)
            result[prop] = blob

    _, detected_bt_ext = _read_runtime_board_hints()
    warnings = []
    bt_nvm = _select_bluetooth_nvm(fw / "qca", board_ext=detected_bt_ext, warnings=warnings)
    for warning in warnings:
        print(warning, file=sys.stderr)
    if bt_nvm:
        result["opd2404-bt-nvm"] = bt_nvm

    rtc_blob = collect_rtc_calibration_blob(
        rtc_counter_path=rtc_counter_path,
        reference_utc=reference_utc,
        reference_utc_anchor=reference_utc_anchor,
    )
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
    if Path(labels_dir) == Path("/dev/disk/by-partlabel"):
        verify_live_fdt_zap_compatibility(Path("/sys/firmware/fdt").read_bytes(), blobs["opd2404-a750-zap-fw"])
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

    return copy_verified_addon(addon, fw, slot)


def copy_verified_addon(addon: Path, fw: Path, slot: str) -> dict:
    """仅从当前事务验证过的固件目录复制，不重新探测或混用缓存。"""
    invalid = _missing_wifi_files(fw)
    if invalid:
        raise ValueError("WCN7850 固件缺失或无效 " + ", ".join(invalid))
    ath_dir = fw / "ath12k/WCN7850/hw2.0"
    wifi = {name: (ath_dir / name).read_bytes() for name in WIFI_FIRMWARE}
    for opt in OPTIONAL_WIFI_FIRMWARE:
        opt_path = ath_dir / opt
        if opt_path.is_file():
            raw_opt = opt_path.read_bytes()
            with suppress(ValueError):
                validate_ath12k_board2(raw_opt)
                wifi[opt] = raw_opt
    vpu = (fw / VPU_FILE).read_bytes() if (fw / VPU_FILE).is_file() else None
    return {"slot": slot, "files": stage_verified_addon(addon, wifi, vpu)}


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
