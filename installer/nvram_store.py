# SPDX-License-Identifier: BSD-2-Clause-Patent
# Copyright (c) 2026, UniXNU contributors. All rights reserved.
"""跨重启 NVRAM 常用项（音量、亮度、语言、静音）双槽原子持久化底座。

布局位于 macos_nvram 分区偏移 65536 起的两块 4 KiB 槽位（扇区 16 = 65536，扇区 17 = 69632），
与扇区 0..1 的 boot_guard、扇区 2 的 RTC 校准及扇区 3..9 的崩溃与运行轨迹完全物理隔离、互不覆盖。
每次写入交替落盘到旧槽并附带 IEEE 802.3 CRC-32 与单调 32 位序号，单槽掉电损坏自动回退另一槽。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
import struct
import zlib

from .boot_guard import PART_NAME as NVRAM_PART_NAME
from .boot_guard import PART_TYPE as NVRAM_PART_TYPE
from .boot_guard import SLOT_BYTES as BOOT_GUARD_SLOT_BYTES

NVRAM_BASE_OFFSET = 16 * BOOT_GUARD_SLOT_BYTES  # 65536：避开扇区 0..1 启动守卫、扇区 2 RTC 及扇区 3..9 崩溃/存活轨迹
NVRAM_SLOT_BYTES = 4096
NVRAM_SLOTS = 2
NVRAM_REGION_BYTES = NVRAM_SLOTS * NVRAM_SLOT_BYTES
NVRAM_RECORD_BYTES = 64
NVRAM_MAGIC = b"PNVR"
NVRAM_VERSION = 1

FLAG_MUTED = 0x01
VALID_FLAGS_MASK = FLAG_MUTED

LANG_TO_CODE = {"zh": 0, "en": 1}
CODE_TO_LANG = {0: "zh", 1: "en"}

DEFAULT_VOLUME_PCT = 50
DEFAULT_BRIGHTNESS_PCT = 60
DEFAULT_LANG = "zh"
DEFAULT_MUTED = False

_BODY = struct.Struct("<4sII4B44x")


@dataclass(frozen=True)
class NvramPrefs:
    volume_pct: int = DEFAULT_VOLUME_PCT
    brightness_pct: int = DEFAULT_BRIGHTNESS_PCT
    lang: str = DEFAULT_LANG
    muted: bool = DEFAULT_MUTED
    sequence: int = 0
    slot: int = -1


def _validate_prefs(prefs: NvramPrefs) -> tuple[int, int, int, int]:
    if not isinstance(prefs.volume_pct, int) or isinstance(prefs.volume_pct, bool) or not (0 <= prefs.volume_pct <= 100):
        raise ValueError(f"音量百分比越界: {prefs.volume_pct!r}")
    if (not isinstance(prefs.brightness_pct, int) or isinstance(prefs.brightness_pct, bool)
            or not (0 <= prefs.brightness_pct <= 100)):
        raise ValueError(f"亮度百分比越界: {prefs.brightness_pct!r}")
    if prefs.lang not in LANG_TO_CODE:
        raise ValueError(f"不支持的语言代码: {prefs.lang!r}")
    if not isinstance(prefs.muted, bool):
        raise ValueError(f"静音标志必须为布尔值: {prefs.muted!r}")
    flags = FLAG_MUTED if prefs.muted else 0
    return prefs.volume_pct, prefs.brightness_pct, LANG_TO_CODE[prefs.lang], flags


def encode(prefs: NvramPrefs) -> bytes:
    """将常用项编码为 64 字节小端记录并附加 IEEE 802.3 CRC-32。"""
    vol, bri, lang_code, flags = _validate_prefs(prefs)
    body = _BODY.pack(NVRAM_MAGIC, NVRAM_VERSION, prefs.sequence & 0xFFFFFFFF, vol, bri, lang_code, flags)
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def decode(record: bytes, slot: int = -1) -> NvramPrefs | None:
    """解码并校验 64 字节 NVRAM 记录；魔数、版本、保留位、范围或 CRC32 异常时返回 None。"""
    if len(record) < NVRAM_RECORD_BYTES:
        return None
    magic, version, sequence, vol, bri, lang_code, flags = _BODY.unpack_from(record)
    if magic != NVRAM_MAGIC or version != NVRAM_VERSION:
        return None
    if any(record[16:60]):
        return None
    if (zlib.crc32(record[:60]) & 0xFFFFFFFF) != struct.unpack_from("<I", record, 60)[0]:
        return None
    if vol > 100 or bri > 100 or lang_code not in CODE_TO_LANG or (flags & ~VALID_FLAGS_MASK):
        return None
    return NvramPrefs(
        volume_pct=vol,
        brightness_pct=bri,
        lang=CODE_TO_LANG[lang_code],
        muted=bool(flags & FLAG_MUTED),
        sequence=sequence,
        slot=slot,
    )


def next_slot(prefs: NvramPrefs) -> int:
    return 1 if prefs.slot == 0 else 0


def load_bytes(data: bytes | bytearray | memoryview, *, base_offset: int = NVRAM_BASE_OFFSET) -> NvramPrefs:
    """从原始分区镜像加载最新的有效 NVRAM 常用项；双槽皆无效时返回安全默认值。"""
    view = memoryview(data)
    if base_offset < 0 or len(view) < base_offset + NVRAM_REGION_BYTES:
        raise ValueError("NVRAM 镜像长度不足")
    current = NvramPrefs()
    for slot in range(NVRAM_SLOTS):
        start = base_offset + slot * NVRAM_SLOT_BYTES
        candidate = decode(bytes(view[start:start + NVRAM_RECORD_BYTES]), slot)
        if candidate is None:
            continue
        delta = (candidate.sequence - current.sequence) & 0xFFFFFFFF
        if current.slot < 0 or 0 < delta < 0x80000000:
            current = candidate
    return current


def update_bytes(
    data: bytes | bytearray,
    *,
    volume_pct: int | None = None,
    brightness_pct: int | None = None,
    lang: str | None = None,
    muted: bool | None = None,
    base_offset: int = NVRAM_BASE_OFFSET,
) -> tuple[bytes, NvramPrefs]:
    """在内存镜像上对 NVRAM 常用项执行双槽交替原子更新，不触碰 base_offset 之前的区域。"""
    current = load_bytes(data, base_offset=base_offset)
    target = replace(
        current,
        volume_pct=current.volume_pct if volume_pct is None else volume_pct,
        brightness_pct=current.brightness_pct if brightness_pct is None else brightness_pct,
        lang=current.lang if lang is None else lang,
        muted=current.muted if muted is None else muted,
    )
    _validate_prefs(target)
    if current.slot >= 0 and (
        target.volume_pct == current.volume_pct
        and target.brightness_pct == current.brightness_pct
        and target.lang == current.lang
        and target.muted == current.muted
    ):
        return bytes(data), current

    new_slot = next_slot(current)
    updated = replace(target, slot=new_slot, sequence=(current.sequence + 1) & 0xFFFFFFFF)
    encoded_slot = encode(updated).ljust(NVRAM_SLOT_BYTES, b"\0")
    buf = bytearray(data)
    start = base_offset + new_slot * NVRAM_SLOT_BYTES
    buf[start:start + NVRAM_SLOT_BYTES] = encoded_slot
    return bytes(buf), updated


class NvramStore:
    """面向文件或块设备的双槽原子 NVRAM 常用项读写器。"""

    def __init__(self, path: str | Path, *, base_offset: int = NVRAM_BASE_OFFSET):
        self.path = Path(path)
        self.base_offset = base_offset

    def _ensure_min_size(self) -> None:
        min_bytes = self.base_offset + NVRAM_REGION_BYTES
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("wb") as stream:
                stream.truncate(min_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            return
        if self.path.is_file() and self.path.stat().st_size < min_bytes:
            with self.path.open("r+b") as stream:
                stream.truncate(min_bytes)
                stream.flush()
                os.fsync(stream.fileno())

    def load(self) -> NvramPrefs:
        if not self.path.exists():
            return NvramPrefs()
        min_bytes = self.base_offset + NVRAM_REGION_BYTES
        with self.path.open("rb") as stream:
            stream.seek(self.base_offset)
            region = stream.read(NVRAM_REGION_BYTES)
        if len(region) < NVRAM_REGION_BYTES:
            return NvramPrefs()
        return load_bytes(region, base_offset=0)

    def update(
        self,
        *,
        volume_pct: int | None = None,
        brightness_pct: int | None = None,
        lang: str | None = None,
        muted: bool | None = None,
    ) -> NvramPrefs:
        self._ensure_min_size()
        with self.path.open("r+b") as stream:
            stream.seek(self.base_offset)
            region = stream.read(NVRAM_REGION_BYTES)
            if len(region) < NVRAM_REGION_BYTES:
                region = region.ljust(NVRAM_REGION_BYTES, b"\0")
            current = load_bytes(region, base_offset=0)
            new_region, updated = update_bytes(
                region,
                volume_pct=volume_pct,
                brightness_pct=brightness_pct,
                lang=lang,
                muted=muted,
                base_offset=0,
            )
            if updated == current and current.slot >= 0:
                return current
            slot_offset = updated.slot * NVRAM_SLOT_BYTES
            stream.seek(self.base_offset + slot_offset)
            stream.write(new_region[slot_offset:slot_offset + NVRAM_SLOT_BYTES])
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(self.base_offset + slot_offset)
            verify = decode(stream.read(NVRAM_RECORD_BYTES), updated.slot)
            if verify != updated:
                raise OSError("NVRAM 写入回读校验失败")
            return updated
