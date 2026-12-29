# SPDX-License-Identifier: BSD-2-Clause-Patent
# 移植自 yzddmr6/onepluspad-2pro-macos @ f28ed30f854dd3304d0c65c71bffe3bf76ce8f70
"""OPD2404 / OPD2403 Android GKI v4 启动镜像挂接和恢复。"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import zlib

REPO = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(REPO))
from installer import _toml as tomllib

DEFAULT_BOARD = REPO / 'board.toml'
MAX_BYTES = 256 << 20
PAGE = 4096
SHIM_ALIGN = 2 << 20
BRANCH_LIMIT = 1 << 27
V4_HEADER_BYTES = 1584
STAGE0_LIMIT = 65536
STAGE0_META_MAGIC = b'STAGE0-META-V1\0\0'
STAGE0_META_BYTES = 272
STAGE0_BOOTARG_CAP = 64
STAGE0_STACK_BYTES = 8192
# struct stage0_meta after the 16-byte magic (256 bytes total -> 272 with magic):
#   Q   stage0_offset
#   I   orig_code1
#   I   have_android
#   4Q  uefi_offset, uefi_size, orig_image_size, orig_kernel_size
#   7Q  spmi_core, spmi_cnfg, spmi_obsv, mailbox_base, splash_base, splash_size, spmi_chnl
#   3H  pon_ppid, gpio_ppid, sdam_ppid
#   7B11x sdam_offset, pon_power_bit, pon_vol_up_bit, pon_vol_down_bit, gpio_vol_up_bit, gpio_vol_down_bit, sdam_stage_offset
#   64s charger_args
#   64s recovery_args
META_TAIL = struct.Struct('<QII4Q7QHHH7B11x64s64s')
assert 16 + META_TAIL.size == STAGE0_META_BYTES


def fail(message):
    raise ValueError(message)


def need(condition, message):
    if not condition:
        fail(message)


def align(size, boundary=PAGE):
    return (size + boundary - 1) // boundary * boundary


def u32(data, offset):
    return struct.unpack_from('<I', data, offset)[0]


def read_regular(path, limit):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as handle:
        st = os.fstat(handle.fileno())
        need(stat.S_ISREG(st.st_mode), f'{path}: input must be a regular file')
        need(st.st_size <= limit, f'{path}: file size ({st.st_size}) exceeds limit ({limit})')
        data = handle.read(limit + 1)
        need(len(data) <= limit, f'{path}: input exceeds limit ({limit})')
        return data


def encode_bootarg_tokens(tokens, field_name):
    need(isinstance(tokens, list) and all(isinstance(t, str) and t and not any(c.isspace() for c in t) for t in tokens),
         f'{field_name}: expected a list of non-empty whitespace-free strings')
    joined = ' '.join(tokens).encode('ascii')
    need(len(joined) < STAGE0_BOOTARG_CAP,
         f'{field_name}: encoded tokens ({len(joined)} bytes) exceed {STAGE0_BOOTARG_CAP - 1} bytes')
    return joined.ljust(STAGE0_BOOTARG_CAP, b'\0')



def load_board_config(board_path=DEFAULT_BOARD):
    with Path(board_path).open('rb') as stream:
        raw = tomllib.load(stream)
    board = {**raw['spmi'], **raw['input'], **raw['boot']['stage0']}
    for key in ('spmi_core', 'spmi_cnfg', 'spmi_obsv', 'spmi_chnl', 'mailbox_base'):
        need(board[key] > 0 and board[key] % PAGE == 0, f'{key} 地址无效')
    for key in ('pon_ppid', 'gpio_ppid', 'sdam_ppid'):
        need(0 < board[key] <= 0xfff, f'{key} 无效')
    request, stage = board['sdam_offset'], board['sdam_stage_offset']
    need(0x45 <= request <= 0x7e and 0x45 <= stage <= 0x7e and abs(stage - request) >= 2,
         'SDAM 偏移无效')
    for mode in ('charger', 'recovery'):
        key = mode + '_bootargs'
        need(board[key], f'{key} 为空')
        board[mode + '_args'] = encode_bootarg_tokens(board[key], key)
    return board


def validate_stage0_template(stage0):
    need(STAGE0_META_BYTES + STAGE0_STACK_BYTES < len(stage0) <= STAGE0_LIMIT and len(stage0) % 4 == 0,
         f'invalid stage0 binary length ({len(stage0)} bytes)')
    pos = stage0.find(STAGE0_META_MAGIC)
    need(pos >= 0 and stage0.find(STAGE0_META_MAGIC, pos + 1) < 0,
         'stage0 metadata marker not found exactly once')
    need(pos % 16 == 0, 'stage0 metadata block is not 16-byte aligned')
    need(pos + STAGE0_META_BYTES + STAGE0_STACK_BYTES <= len(stage0),
         'stage0 metadata or stack extends past the binary')
    need(not any(stage0[pos + 16:pos + STAGE0_META_BYTES]),
         'stage0 template metadata is already populated')
    stack_off = pos + STAGE0_META_BYTES
    need(not any(stage0[stack_off:stack_off + STAGE0_STACK_BYTES]),
         'stage0 stack region is non-zero')
    return pos


def parse_avb_footer(data):
    """Parse and digest-verify an AVB footer when present; return None if unsealed."""
    if len(data) < 64 or data[-64:-60] != b'AVBf':
        return None
    footer = data[-64:]
    major, _, orig_size, vb_off, vb_size = struct.unpack_from('>IIQQQ', footer, 4)
    need(major == 1 and 0 < orig_size <= vb_off and 256 <= vb_size and vb_off + vb_size <= len(data) - 64,
         'invalid AVB footer bounds')
    vb = data[vb_off:vb_off + vb_size]
    need(vb[:4] == b'AVB0', 'AVB footer points to missing AVB0 header')
    fields = struct.unpack_from('>IIQQIQQQQQQQQQQQII', vb, 4)
    auth_size, aux_size, alg = fields[2], fields[3], fields[4]
    desc_off, desc_size = fields[13], fields[14]
    rollback, flags, rollback_loc = fields[15], fields[16], fields[17]
    need(fields[0] == 1 and not (auth_size % 64 or aux_size % 64)
         and 256 + auth_size + aux_size <= vb_size, 'invalid AVB authentication/auxiliary bounds')
    need(desc_off + desc_size <= aux_size and desc_off % 8 == 0 and desc_size % 8 == 0,
         'invalid AVB descriptor table bounds')

    pos = 256 + auth_size + desc_off
    end = pos + desc_size
    props = {}
    partition_name = None
    while pos < end:
        need(end - pos >= 16, 'truncated AVB descriptor header')
        tag, num_bytes = struct.unpack_from('>QQ', vb, pos)
        pos += 16
        need(num_bytes % 8 == 0 and num_bytes <= end - pos, 'invalid AVB descriptor size')
        body = vb[pos:pos + num_bytes]
        pos += num_bytes
        if tag == 0:  # AvbPropertyDescriptor
            need(num_bytes >= 16, 'truncated AVB property descriptor')
            klen, vlen = struct.unpack_from('>QQ', body, 0)
            kend = 16 + klen
            vend = kend + 1 + vlen
            need(klen > 0 and vend < num_bytes and body[kend] == 0 and body[vend] == 0,
                 'malformed AVB property descriptor bounds')
            try:
                key = body[16:kend].decode('utf-8')
                val = body[kend + 1:vend].decode('utf-8')
            except UnicodeDecodeError as exc:
                fail(f'invalid UTF-8 in AVB property descriptor: {exc}')
            need((key not in props or props[key] == val) and '\0' not in key and '\0' not in val and ':' not in key,
                 f'invalid or duplicate AVB property key {key!r}')
            props[key] = val
        elif tag == 2:  # AvbHashDescriptor
            need(num_bytes >= 116 and partition_name is None, 'invalid or duplicate AVB hash descriptor')
            img_len = struct.unpack_from('>Q', body, 0)[0]
            hash_alg = body[8:40].split(b'\0', 1)[0].decode('ascii', errors='replace')
            nlen, slen, dlen, hash_flags = struct.unpack_from('>IIII', body, 40)
            nend = 116 + nlen
            send = nend + slen
            dend = send + dlen
            need(img_len == orig_size and nlen > 0 and dend <= num_bytes and hash_alg in ('sha256', 'sha512'),
                 'invalid AVB hash descriptor fields')
            try:
                partition_name = body[116:nend].decode('utf-8')
            except UnicodeDecodeError as exc:
                fail(f'invalid UTF-8 in AVB partition name: {exc}')
            hasher = hashlib.new(hash_alg, body[nend:send])
            need(dlen == hasher.digest_size, 'unexpected AVB digest length')
            hasher.update(memoryview(data)[:orig_size])
            need(hmac.compare_digest(hasher.digest(), body[send:dend]), 'AVB payload digest mismatch')

    need(partition_name == 'boot', f'expected AVB partition "boot", got {partition_name!r}')
    return dict(
        original_size=orig_size,
        partition_size=len(data),
        algorithm=alg,
        rollback_index=rollback,
        rollback_index_location=rollback_loc,
        flags=flags,
        hash_flags=hash_flags,
        props=props,
    )


def unhook_kernel(kernel):
    """If `kernel` already carries Stage 0, validate and return (have_android, orig_kernel, shim); else None."""
    pos = kernel.find(STAGE0_META_MAGIC)
    if pos < 0:
        return None
    need(kernel.find(STAGE0_META_MAGIC, pos + 1) < 0, 'corrupt image: multiple Stage 0 metadata markers')
    need(len(kernel) >= pos + STAGE0_META_BYTES and len(kernel) >= 64 and kernel[56:60] == b'ARMd',
         'corrupt Stage 0 hooked kernel image')
    fields = META_TAIL.unpack_from(kernel, pos + 16)
    stage0_off, orig_code1, have_android, uefi_off, uefi_size, orig_img_size, orig_kern_size = fields[:7]
    code1 = u32(kernel, 4)
    need(code1 >> 26 == 0b000101 and 4 + ((code1 & 0x03FFFFFF) << 2) == stage0_off,
         'hooked kernel code1 does not branch to stage0_offset')
    need(have_android in (0, 1) and stage0_off <= pos and pos + STAGE0_META_BYTES <= uefi_off
         and uefi_off % SHIM_ALIGN == 0 and uefi_size > 0 and uefi_off + uefi_size == len(kernel),
         'hooked kernel Stage 0 / UEFI bounds are invalid')
    shim = bytes(kernel[uefi_off:uefi_off + uefi_size])
    if not have_android:
        need(orig_code1 == 0 and orig_kern_size == 0, 'standalone Stage 0 image has unexpected Android fields')
        return 0, None, shim

    need(64 <= orig_kern_size <= orig_img_size <= stage0_off, 'invalid original Android kernel bounds in metadata')
    need(not any(kernel[orig_kern_size:stage0_off]), 'non-zero bytes between Android kernel and Stage 0')
    restored = bytearray(kernel[:orig_kern_size])
    struct.pack_into('<I', restored, 4, orig_code1)
    struct.pack_into('<Q', restored, 16, orig_img_size)
    need(STAGE0_META_MAGIC not in restored, 'restored Android kernel still contains Stage 0 marker')
    return 1, bytes(restored), shim


def inspect_arm64_kernel(kernel, label='kernel'):
    need(len(kernel) >= 64 and kernel[56:60] == b'ARMd', f'{label}: not an uncompressed arm64 Image')
    code1, text_off, image_size, flags = struct.unpack_from('<IQQQ', kernel, 4)
    need((flags & 1) == 0, f'{label}: big-endian arm64 Image is unsupported')
    need(image_size >= len(kernel), f'{label}: image_size ({image_size:#x}) smaller than file ({len(kernel):#x})')
    return code1, text_off, image_size


def inspect_android_kernel(kernel):
    code1, _, image_size = inspect_arm64_kernel(kernel, 'Android kernel')
    need(code1 >> 26 == 0b000101, 'Android kernel code1 is not an unconditional branch to primary_entry')
    imm = code1 & 0x03FFFFFF
    if imm & 0x02000000:
        imm -= 0x04000000
    target = 4 + imm * 4
    need(64 <= target <= len(kernel) - 4, 'Android kernel primary_entry branch target outside kernel')
    return code1, image_size



def descriptor(tag, data):
    body = data.ljust(align(len(data), 8), b'\0')
    return struct.pack('>QQ', tag, len(body)) + body


def seal_boot_image(payload, capacity, avb_meta=None):
    """AVB 算法 NONE，启动分区使用带盐的 SHA-256 哈希描述符。"""
    meta = avb_meta or {}
    props = bytearray()
    for key, value in sorted(meta.get('props', {}).items()):
        k, v = key.encode(), value.encode()
        props += descriptor(0, struct.pack('>QQ', len(k), len(v)) + k + b'\0' + v + b'\0')
    salt = hashlib.sha256(b'opd2404\0boot\0' + hashlib.sha256(payload).digest() + props).digest()
    digest = hashlib.sha256(salt)
    digest.update(payload)
    hash_body = struct.pack('>Q32s4I60x', len(payload), b'sha256', 4, 32, 32,
                            meta.get('hash_flags', 0))
    table = descriptor(2, hash_body + b'boot' + salt + digest.digest()) + props
    aux = table.ljust(align(len(table), 64), b'\0')
    location = meta.get('rollback_index_location', 0)
    minor = 2 if location else int(bool(meta.get('hash_flags')))
    header = struct.pack('>4s2I2QI11Q2I48s80x', b'AVB0', 1, minor, 0, len(aux), 0,
                         0, 0, 0, 0, len(table), 0, len(table), 0, 0, len(table),
                         meta.get('rollback_index', 0), meta.get('flags', 0), location,
                         b'opd2404 boot_hook 1')
    vbmeta = header + aux
    offset = align(len(payload))
    need(capacity % PAGE == 0 and offset + align(len(vbmeta)) + PAGE <= capacity,
         'boot 分区空间不足或未按 4 KiB 对齐')
    footer = struct.pack('>4sIIQQQ28x', b'AVBf', 1, 0, len(payload), offset, len(vbmeta))
    image = bytearray(capacity)
    image[:len(payload)] = payload
    image[offset:offset + len(vbmeta)] = vbmeta
    image[-64:] = footer
    return bytes(image)


def inflate(data, limit, wbits=zlib.MAX_WBITS):
    stream = zlib.decompressobj(wbits)
    result = stream.decompress(data, limit + 1)
    need(stream.eof and len(result) <= limit, '压缩数据截断或过大')
    return result


def read_android_v4(data):
    avb = parse_avb_footer(data)
    size = avb['original_size'] if avb else len(data)
    need(size >= PAGE and data[:8] == b'ANDROID!' and u32(data, 40) == 4, '需要 Android v4 镜像')
    ksize, rsize, version, hsize = struct.unpack_from('<4I', data, 8)
    need(hsize == V4_HEADER_BYTES and ksize > 0, 'v4 头无效')
    roff = PAGE + align(ksize)
    end = roff + align(rsize) + align(u32(data, V4_HEADER_BYTES - 4))
    need(end <= size, 'v4 分段截断')
    kernel = data[PAGE:PAGE + ksize]
    compressed = kernel.startswith(b'\x1f\x8b')
    if compressed:
        kernel = inflate(kernel, MAX_BYTES, 31)
    return dict(header=data[:PAGE], kernel=kernel, ramdisk=data[roff:roff + rsize],
                avb=avb, os_version=version, compressed=compressed, extra=data[end:size],
                hook=unhook_kernel(kernel))


# 原始签名、AVB 尾部、页填充和压缩流属于恢复数据。跳过可从合并镜像重建的部分。
# 恢复数据放在 v4 分段之后，纳入 AVB 哈希，不进入内核或 ramdisk。
RESTORE = struct.Struct('<8sII32s')
RESTORE_MAGIC = b'OPDREST1'


def recovery_data(stock, boot):
    ksize = u32(stock, 8)
    roff = PAGE + align(ksize)
    start = PAGE if boot['compressed'] else PAGE + ksize
    saved = stock[:PAGE] + stock[start:roff] + stock[roff + len(boot['ramdisk']):]
    compressed = zlib.compress(saved, 9)
    return RESTORE.pack(RESTORE_MAGIC, len(stock), len(compressed),
                        hashlib.sha256(stock).digest()) + compressed


def restore(boot):
    need(boot['hook'] and boot['hook'][0], '镜像未挂接 Android')
    kernel = boot['hook'][1]
    inspect_android_kernel(kernel)
    extra = boot['extra']
    if not extra.startswith(RESTORE_MAGIC):
        # 兼容上游仅保存原始内核字段的镜像。
        need(not any(extra), '恢复数据无效')
        payload = write_android_v4(boot['header'], kernel, boot['ramdisk'])
        if boot['avb']:
            return seal_boot_image(payload, boot['avb']['partition_size'], boot['avb'])
        return payload
    _, size, length, digest = RESTORE.unpack_from(extra)
    need(PAGE <= size <= MAX_BYTES and length <= len(extra) - RESTORE.size, '恢复数据越界')
    saved = inflate(extra[RESTORE.size:RESTORE.size + length], size)
    need(len(saved) >= PAGE, '恢复头截断')
    ksize = u32(saved, 8)
    raw = b'' if boot['compressed'] else kernel
    split = PAGE + align(ksize) - len(raw)
    need(PAGE <= split <= len(saved), '恢复分段越界')
    stock = b''.join((saved[:PAGE], raw, saved[PAGE:split], boot['ramdisk'], saved[split:]))
    need(len(stock) == size and hashlib.sha256(stock).digest() == digest, '恢复摘要不匹配')
    original = read_android_v4(stock)
    need(not original['hook'] and original['kernel'] == kernel, '原始内核不匹配')
    return stock


def write_android_v4(header, kernel, ramdisk):
    hdr = bytearray(header)
    struct.pack_into('<I', hdr, 8, len(kernel))
    struct.pack_into('<I', hdr, V4_HEADER_BYTES - 4, 0)  # GKI boot signature does not cover hooked kernel
    out = bytearray(hdr) + bytes(PAGE - len(hdr))
    for section in (kernel, ramdisk):
        if section:
            out += section + bytes((-len(section)) % PAGE)
    return bytes(out)


def read_v2_boot(data):
    if len(data) < PAGE or data[:8] != b'ANDROID!' or u32(data, 40) != 2 or u32(data, 36) != PAGE:
        return None
    ksize, rsize, ssize = u32(data, 8), u32(data, 16), u32(data, 24)
    need(u32(data, 1644) == 1660, 'unexpected Android v2 header size')
    dsize, daddr = struct.unpack_from('<IQ', data, 1648)
    roff = PAGE + align(ksize)
    soff = roff + align(rsize)
    doff = soff + align(ssize)
    need(doff + align(dsize) <= len(data), 'truncated Android v2 boot image sections')
    cmdline = bytes(data[64:576]).partition(b'\0')[0]
    raw_kernel = bytes(data[PAGE:PAGE + ksize])
    dtb = bytes(data[doff:doff + dsize])
    compressed = raw_kernel[:2] == b'\x1f\x8b'
    if compressed:
        try:
            dec = zlib.decompressobj(wbits=31)
            raw_kernel = dec.decompress(raw_kernel, MAX_BYTES + 1)
            need(dec.eof and len(raw_kernel) <= MAX_BYTES, 'UEFI 压缩数据无效')
            if not dtb and dec.unused_data[:4] == b'\xd0\x0d\xfe\xed':
                dtb = dec.unused_data
        except zlib.error:
            return None
    return dict(
        kernel=raw_kernel,
        compressed=compressed,
        ramdisk=bytes(data[roff:roff + rsize]),
        second=bytes(data[soff:soff + ssize]),
        dtb=dtb,
        cmdline=cmdline,
        version=u32(data, 44),
        addresses=(u32(data, 12), u32(data, 20), u32(data, 32), daddr),
    )


def read_uefi_input(data):
    """Extract BootShim (+ optional v2 container metadata) from v2, v4 or raw arm64 Image input."""
    avb = parse_avb_footer(data)
    body = data[:avb['original_size']] if avb else data
    v2 = read_v2_boot(body)
    if v2 is not None:
        need(not v2['ramdisk'] and not v2['second'], 'UEFI v2 input must not carry a ramdisk')
        shim = v2['kernel']
        unhooked = unhook_kernel(shim)
        if unhooked is not None:
            shim = unhooked[2]
        _, _, img_size = inspect_arm64_kernel(shim, 'BootShim')
        need(img_size == len(shim), 'BootShim image_size must match its byte length')
        return dict(shim=shim, dtb=v2['dtb'], version=v2['version'], addresses=v2['addresses'], avb=avb)

    if len(body) >= PAGE and body[:8] == b'ANDROID!' and u32(body, 40) == 4:
        ksize, rsize, osv, hsize = struct.unpack_from('<4I', body, 8)
        need(hsize == V4_HEADER_BYTES and rsize == 0 and PAGE + align(ksize) <= len(body),
             'invalid or ramdisk-bearing UEFI v4 image')
        boot = read_android_v4(data)
        shim = boot['hook'][2] if boot['hook'] else boot['kernel']
        inspect_arm64_kernel(shim, 'BootShim')
        return dict(shim=shim, dtb=b'', version=osv, addresses=(0x8000, 0x1000000, 0x100, 0x1F00000), avb=avb)

    unhooked = unhook_kernel(body)
    shim = unhooked[2] if unhooked is not None else bytes(body)
    inspect_arm64_kernel(shim, 'BootShim')
    return dict(shim=shim, dtb=b'', version=0, addresses=(0x8000, 0x1000000, 0x100, 0x1F00000), avb=avb)


def pack_meta(stage0, meta_pos, board, *, stage0_off, orig_code1, have_android, uefi_off, uefi_size,
              orig_img_size, orig_kern_size):
    buf = bytearray(stage0)
    META_TAIL.pack_into(
        buf, meta_pos + 16,
        stage0_off,
        orig_code1,
        have_android,
        uefi_off,
        uefi_size,
        orig_img_size,
        orig_kern_size,
        board['spmi_core'],
        board['spmi_cnfg'],
        board['spmi_obsv'],
        board['mailbox_base'],
        board['splash_base'],
        board['splash_size'],
        board['spmi_chnl'],
        board['pon_ppid'],
        board['gpio_ppid'],
        board['sdam_ppid'],
        board['sdam_offset'],
        board['pon_power_bit'],
        board['pon_vol_up_bit'],
        board['pon_vol_down_bit'],
        board['gpio_vol_up_bit'],
        board['gpio_vol_down_bit'],
        board['sdam_stage_offset'],
        board['charger_args'],
        board['recovery_args'],
    )
    return bytes(buf)


def compose_with_android(kernel, stage0, meta_pos, shim, board, ramdisk_len):
    orig_code1, orig_img_size = inspect_android_kernel(kernel)
    stage0_off = align(orig_img_size, PAGE)
    need(stage0_off - 4 < BRANCH_LIMIT, 'Stage 0 placement exceeds arm64 unconditional branch range')
    uefi_off = align(stage0_off + len(stage0), SHIM_ALIGN)
    end = uefi_off + len(shim)
    total_img_size = align(end, PAGE)
    window_limit = board['initrd_top'] - board['dtb_window'] - align(ramdisk_len, PAGE)
    need(board['kernel_load'] + total_img_size <= window_limit,
         f'combined kernel image ({total_img_size:#x}) overflows bootloader load window')

    populated = pack_meta(
        stage0, meta_pos, board,
        stage0_off=stage0_off,
        orig_code1=orig_code1,
        have_android=1,
        uefi_off=uefi_off,
        uefi_size=len(shim),
        orig_img_size=orig_img_size,
        orig_kern_size=len(kernel),
    )
    out = bytearray(end)
    out[:len(kernel)] = kernel
    out[stage0_off:stage0_off + len(populated)] = populated
    out[uefi_off:end] = shim
    struct.pack_into('<I', out, 4, 0x14000000 | ((stage0_off - 4) >> 2))
    struct.pack_into('<Q', out, 16, total_img_size)
    return bytes(out)


def compose_standalone(stage0, meta_pos, shim, board):
    stage0_off = PAGE
    uefi_off = align(stage0_off + len(stage0), SHIM_ALIGN)
    end = uefi_off + len(shim)
    total_img_size = align(end, PAGE)
    need(board['kernel_load'] + total_img_size <= board['initrd_top'] - board['dtb_window'],
         f'standalone kernel image ({total_img_size:#x}) overflows bootloader load window')

    populated = pack_meta(
        stage0, meta_pos, board,
        stage0_off=stage0_off,
        orig_code1=0,
        have_android=0,
        uefi_off=uefi_off,
        uefi_size=len(shim),
        orig_img_size=0,
        orig_kern_size=0,
    )
    out = bytearray(end)
    # Standard 64-byte arm64 Linux Image header: nop, b stage0, text_offset=0, image_size, flags=8, "ARMd".
    struct.pack_into('<IIQQQ', out, 0, 0xD503201F, 0x14000000 | ((stage0_off - 4) >> 2), 0, total_img_size, 0x8)
    out[56:60] = b'ARMd'
    out[stage0_off:stage0_off + len(populated)] = populated
    out[uefi_off:end] = shim
    return bytes(out)


def place_ramoops(dtb: bytes, base: int) -> bytes:
    """将 FDT v17 设备树中 /reserved-memory/ramoops@* 节点的 64 位起始物理地址更新为 base。"""
    need(isinstance(base, int) and not isinstance(base, bool) and base >= 0 and base % PAGE == 0,
         f'ramoops 基地址无效或未按 4 KiB 对齐: {base!r}')
    need(len(dtb) >= 40 and dtb[:4] == b'\xd0\x0d\xfe\xed', '无效的 FDT 设备树数据')
    off_struct, off_strings = struct.unpack_from('>2I', dtb, 8)
    size_struct = struct.unpack_from('>I', dtb, 36)[0]
    end = off_struct + size_struct
    need(off_struct <= end <= len(dtb) and off_strings <= len(dtb), 'FDT 结构块或字符串表越界')
    pos, path = off_struct, []
    while pos + 4 <= end:
        tag = struct.unpack_from('>I', dtb, pos)[0]
        pos += 4
        if tag == 1:  # FDT_BEGIN_NODE
            stop = dtb.index(b'\0', pos, end)
            path.append(dtb[pos:stop].decode('utf-8', errors='replace'))
            pos = align(stop + 1, 4)
        elif tag == 2:  # FDT_END_NODE
            need(bool(path), 'FDT 节点嵌套不平衡')
            path.pop()
        elif tag == 3:  # FDT_PROP
            need(pos + 8 <= end, 'FDT 属性头截断')
            length, name_off = struct.unpack_from('>2I', dtb, pos)
            val_start = pos + 8
            val_end = val_start + length
            need(val_end <= end, 'FDT 属性数据截断')
            if (path[:2] == ['', 'reserved-memory'] and len(path) == 3
                    and path[2].startswith('ramoops@')
                    and off_strings + name_off < len(dtb)
                    and dtb.startswith(b'reg\0', off_strings + name_off)):
                need(length == 16, 'ramoops 节点的 reg 属性长度必须为 16 字节 (<base64 size64>)')
                return dtb[:val_start] + struct.pack('>Q', base) + dtb[val_start + 8:]
            pos = align(val_end, 4)
        elif tag == 4:  # FDT_NOP
            continue
        elif tag == 9:  # FDT_END
            break
        else:
            fail(f'未知的 FDT 结构标签: {tag}')
    fail('设备树中未找到 /reserved-memory/ramoops@* 节点')


def write_file(payload, output_path):
    output_path = Path(output_path)
    if os.path.lexists(output_path):
        need(stat.S_ISREG(os.lstat(output_path).st_mode), f'{output_path}: refusing to overwrite a symlink or non-regular file')
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.boot-hook.', dir=output_path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
        os.replace(tmp_name, output_path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)



def inspect_boot(data):
    boot = read_android_v4(data)
    meta = boot['avb'] or {}
    props = meta.get('props', {})
    version = boot['os_version']
    os_version = '.'.join(str((version >> shift) & 127) for shift in (25, 18, 11))
    patch = f'{2000 + ((version >> 4) & 127):04d}-{version & 15:02d}'
    return dict(hooked=bool(boot['hook']), header_version=4, avb_footer=bool(meta),
                have_android=not boot['hook'] or bool(boot['hook'][0]),
                os_version=props.get('com.android.build.boot.os_version', os_version if version >> 11 else None),
                security_patch=props.get('com.android.build.boot.security_patch', patch if version & 15 else None),
                rollback_index=meta.get('rollback_index', 0), flags=meta.get('flags', 0),
                total_size=len(data))


def hook_boot_image(*, stage0_path, uefi_path, android_path=None, boot_bytes=None, board_path=DEFAULT_BOARD):
    board = load_board_config(board_path)
    stage0 = read_regular(stage0_path, STAGE0_LIMIT)
    pos = validate_stage0_template(stage0)
    uefi = read_uefi_input(read_regular(uefi_path, MAX_BYTES))
    shim = uefi['shim']
    capacity = board['boot_bytes']
    if android_path is not None:
        stock = read_regular(android_path, MAX_BYTES)
        if len(stock) >= 32 << 20:
            capacity = len(stock)
        boot = read_android_v4(stock)
        if boot['hook']:
            stock = restore(boot)
            boot = read_android_v4(stock)
        kernel = compose_with_android(boot['kernel'], stage0, pos, shim, board, len(boot['ramdisk']))
        if boot['compressed']:
            kernel = zlib.compress(kernel, level=9, wbits=31)
        payload = write_android_v4(boot['header'], kernel, boot['ramdisk'])
        payload += recovery_data(stock, boot)
        payload = payload.ljust(align(len(payload)), b'\0')
        meta = boot['avb']
    else:
        kernel = compose_standalone(stage0, pos, shim, board)
        header = bytearray(PAGE)
        struct.pack_into('<8s4I', header, 0, b'ANDROID!', 0, 0, uefi['version'], V4_HEADER_BYTES)
        struct.pack_into('<I', header, 40, 4)
        payload = write_android_v4(header, kernel, b'')
        meta = uefi['avb']
    if boot_bytes is not None:
        capacity = boot_bytes
    need(0 < capacity <= MAX_BYTES, 'boot 分区大小无效')
    return seal_boot_image(payload, capacity, meta)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--android', type=Path)
    mode.add_argument('--no-android', action='store_true')
    mode.add_argument('--unhook', type=Path)
    mode.add_argument('--inspect', type=Path)
    parser.add_argument('--stage0', type=Path)
    parser.add_argument('--uefi', type=Path)
    parser.add_argument('--board', type=Path, default=DEFAULT_BOARD)
    parser.add_argument('--boot-bytes', type=lambda n: int(n, 0))
    parser.add_argument('-o', '--output', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.inspect:
            print(json.dumps(inspect_boot(read_regular(args.inspect, MAX_BYTES)), indent=2))
            return
        need(args.output, '缺少 -o')
        if args.unhook:
            image = restore(read_android_v4(read_regular(args.unhook, MAX_BYTES)))
        else:
            need(args.stage0 and args.uefi, '需要 --stage0 和 --uefi')
            image = hook_boot_image(android_path=args.android, stage0_path=args.stage0,
                                    uefi_path=args.uefi, boot_bytes=args.boot_bytes, board_path=args.board)
        write_file(image, args.output)
    except (ValueError, OSError, KeyError, TypeError, struct.error, zlib.error) as exc:
        parser.exit(1, f'boot_hook: {exc}\n')


if __name__ == '__main__':
    main()
