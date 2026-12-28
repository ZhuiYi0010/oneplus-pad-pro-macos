# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Shared VerifiedRoot and SHNGROOT checks for this board.

Wire format: VerifiedRoot 974f043d, SourceRootPolicies.cpp and _stage_windows.
The kernel still authenticates the policy independently at boot.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import struct
from uuid import UUID

from .layout import BOARD, CFG, SECTOR
from .state import stream_sha256

MIB = 1 << 20
MAX_POLICY = 128 * MIB
MAX_ADDON = 64 * MIB
SIGNED = 160 + 384
NAMES = ("OS", "SystemOS", "App")


def _need(ok, message):
    if not ok:
        raise ValueError(message)


def window_end(sizes):
    cursor = MIB
    for size in sizes:
        _need(type(size) is int and size > 0, "根窗口长度无效")
        cursor += (size + MIB - 1) // MIB * MIB
    _need(cursor <= CFG["root_gib"] << 30, "根窗口及哈希表超出分区容量")
    return cursor


def inspect_bundle(data, *, signed_headers=None):
    """Return name -> (length, SHA-256) for required root objects."""
    _need(32 <= len(data) <= MAX_POLICY, "根策略长度无效")
    magic, version, count, total = struct.unpack_from("<8sQQQ", data)
    cursor = 32 + count * 16
    _need((magic, version, count, total) == (b"VROOTB01", 1, len(NAMES), len(data))
          and cursor <= total, "根策略版本、对象数或索引无效")
    expected = {bytes.fromhex(BOARD["root"][name.lower() + "_image_sha256"]): name for name in NAMES}
    objects, tables = {}, {}
    key_id = None
    signed = []
    for i in range(count):
        offset, size = struct.unpack_from("<QQ", data, 32 + 16 * i)
        _need(offset == cursor and SIGNED <= size <= total - offset, "根策略条目偏移或长度错误")
        cursor += size
        entry = memoryview(data)[offset:cursor]
        tag, fmt, header, block, flags, length, blocks = struct.unpack_from("<8sIIIIQQ", entry)
        generation, = struct.unpack_from("<Q", entry, 152)
        _need((tag, fmt, header, block, flags) == (b"VROOT01\0", 1, 160, 4096, 0)
              and length and blocks == (length + block - 1) // block and generation,
              "VerifiedRoot 头部、块数或代次无效")
        digest = bytes(entry[56:88])
        name = expected.pop(digest, None)
        _need(name, "根策略镜像摘要与本版板级配置不匹配或重复")
        volume = UUID(BOARD["root"][name.lower() + "_volume_uuid"])
        _need(entry[40:56] == volume.bytes, f"{name} 根策略卷标识不匹配")
        owner = bytes(entry[120:152])
        _need(any(owner) and key_id in (None, owner) and any(entry[160:SIGNED]),
              "根策略签名缺失或所有者不一致")
        key_id = owner
        signed.append(bytes(entry[:SIGNED]))
        objects[name] = length, digest
        hashes = blocks * 32, bytes(entry[88:120])
        if size == SIGNED:
            tables[name + ".vroot"] = hashes
        else:
            _need((size - SIGNED, hashlib.sha256(entry[SIGNED:]).digest()) == hashes,
                  f"{name} 内置根哈希表不匹配")
    _need(cursor == total and not expected and len(tables) in (0, len(NAMES)), "根策略尾部或哈希表组合错误")
    objects.update(tables)
    window_end(size for size, _ in objects.values())
    if signed_headers is not None:
        signed_headers.extend(signed)
    return objects


def verify_kernel(headers, stream):
    """Pair the three headers with the public anchor linked into this kernel.

    The native verifier uses verified_root_key from SourceRootPolicies.cpp.
    This extra compatibility check does not authenticate the release itself.
    """
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
    except ImportError as exc:
        raise ValueError("校验根策略签名需要 Python cryptography") from exc
    _need(len(headers) == len(NAMES), "根策略签名头不完整")
    owner = headers[0][120:152]
    prefix = b"VROOTKEY"
    key_size = len(prefix) + 384 + 3
    overlap = b""
    while block := stream.read(MIB):
        data = overlap + block
        position = data.find(prefix)
        while position >= 0:
            anchor = data[position:position + key_size]
            if len(anchor) == key_size and hashlib.sha256(anchor).digest() == owner:
                _need(anchor[8] & 128 and anchor[-4] & 1 and anchor[-3:] == b"\x01\x00\x01",
                      "内核根策略公钥格式错误")
                key = rsa.RSAPublicNumbers(65537, int.from_bytes(anchor[8:-3], "big")).public_key()
                for header in headers:
                    _need(header[120:152] == owner, "根策略所有者不一致")
                    try:
                        key.verify(header[160:], header[:160], padding.PKCS1v15(), hashes.SHA256())
                    except InvalidSignature as exc:
                        raise ValueError("根策略签名与目标内核不匹配") from exc
                return
            position = data.find(prefix, position + 1)
        overlap = data[1 - key_size:]
    raise ValueError("目标内核缺少与根策略配套的公钥")


def load(path, *, check_tables=True, kernel=None):
    path = Path(path)
    _need(path.is_file() and not path.is_symlink() and 32 <= path.stat().st_size <= MAX_POLICY,
          "缺少有效的根策略文件")
    headers = []
    objects = inspect_bundle(path.read_bytes(), signed_headers=headers)
    if kernel is not None:
        with Path(kernel).open("rb") as stream:
            verify_kernel(headers, stream)
    if check_tables:
        for name in NAMES:
            table = path.with_name(name + ".vroot")
            required = objects.get(table.name)
            if not required:
                _need(not table.exists(), "内置哈希表与外部表同时存在")
                continue
            _need(table.is_file() and not table.is_symlink() and table.stat().st_size == required[0],
                  f"{name} 根哈希表长度不符")
            with table.open("rb") as stream:
                _need(stream_sha256(stream).digest() == required[1], f"{name} 根哈希表摘要不符")
    return objects


def validate_index(header, capacity, objects):
    windows = []
    _need(len(header) == SECTOR and hashlib.sha256(header[:-32]).digest() == header[-32:],
          "根窗口索引摘要错误")
    magic, version, count, end = struct.unpack_from("<8sIIQ", header)
    _need(magic == b"SHNGROOT" and count == len(objects) and version == (2 if count == 6 else 1)
          and end <= min(capacity, CFG["root_gib"] << 30), "根窗口索引无效")
    cursor = MIB
    remaining = objects.copy()
    for i in range(count):
        raw, start, length, unit, flags, digest = struct.unpack_from("<32sQQII32s", header, 24 + i * 128)
        name = raw.rstrip(b"\0").decode("ascii")
        _need((i < len(NAMES)) == (name in NAMES)
              and remaining.pop(name, None) == (length, digest) and start == cursor
              and (unit, flags) == ((512, 1) if name in NAMES else (SECTOR, 3))
              and start + length <= end, f"根窗口与策略不匹配 {name}")
        cursor += (length + MIB - 1) // MIB * MIB
        windows.append((name, start, length, digest))
    _need(not remaining and cursor == end, "根窗口边界不符")
    return windows


def check_windows(path, objects, *, verify_images=False):
    """Read the header and external tables from the target, without writing it."""
    with Path(path).open("rb") as stream:
        header = stream.read(SECTOR)
        for name, start, length, digest in validate_index(header, stream.seek(0, 2), objects):
            if verify_images or name not in NAMES:
                stream.seek(start)
                actual = hashlib.sha256()
                while length:
                    chunk = stream.read(min(length, 4 * MIB))
                    _need(chunk, f"根窗口回读截断 {name}")
                    actual.update(chunk)
                    length -= len(chunk)
                _need(actual.digest() == digest, f"根窗口内容错误 {name}")
