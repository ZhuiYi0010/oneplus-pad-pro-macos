# SPDX-License-Identifier: BSD-2-Clause-Patent
"""RFC 8878 streaming decoder for the stock macOS Python 3.9 runtime.

Each frame owns its entropy tables, repeat offsets, history and XXH64 state.
No dictionary is supplied by the updater. Never allocate a declared window or
content size up front, even for a single-segment frame.
"""

from __future__ import annotations

import io
import struct


_BLOCK_MAX = 128 << 10
_MASK = (1 << 64) - 1
_P1 = 11400714785074694791
_P2 = 14029467366897019727
_P3 = 1609587929392839161
_P4 = 9650029242287828579
_P5 = 2870177450012600261


def _rotl(value, shift):
    return ((value << shift) & _MASK) | (value >> (64 - shift))


def _round(acc, word):
    return _rotl((acc + word * _P2) & _MASK, 31) * _P1 & _MASK


class _XXH64:
    """Incremental XXH64 with seed zero, including stripes split across blocks."""

    def __init__(self):
        self.lanes = ((_P1 + _P2) & _MASK, _P2, 0, -_P1 & _MASK)
        self.length = 0
        self.tail = b""

    def update(self, data):
        self.length += len(data)
        if self.tail:
            data = self.tail + data
        end = len(data) & ~31
        self.tail = data[end:]
        a, b, c, d = self.lanes
        for w, x, y, z in struct.iter_unpack("<4Q", memoryview(data)[:end]):
            a = _round(a, w)
            b = _round(b, x)
            c = _round(c, y)
            d = _round(d, z)
        self.lanes = a, b, c, d

    def digest(self):
        if self.length >= 32:
            h = sum(_rotl(v, n) for v, n in zip(self.lanes, (1, 7, 12, 18))) & _MASK
            for v in self.lanes:
                h = ((h ^ _round(0, v)) * _P1 + _P4) & _MASK
        else:
            h = _P5
        h = (h + self.length) & _MASK
        tail = self.tail
        while len(tail) >= 8:
            h ^= _round(0, int.from_bytes(tail[:8], "little"))
            h = (_rotl(h, 27) * _P1 + _P4) & _MASK
            tail = tail[8:]
        if len(tail) >= 4:
            h ^= int.from_bytes(tail[:4], "little") * _P1 & _MASK
            h = (_rotl(h, 23) * _P2 + _P3) & _MASK
            tail = tail[4:]
        for v in tail:
            h ^= v * _P5 & _MASK
            h = _rotl(h, 11) * _P1 & _MASK
        h = (h ^ (h >> 33)) * _P2 & _MASK
        h = (h ^ (h >> 29)) * _P3 & _MASK
        return h ^ (h >> 32)


def _bit_count(data):
    if not data or not data[-1]:
        raise ValueError("Zstandard 反向比特流缺少结束位")
    return (len(data) - 1) * 8 + data[-1].bit_length() - 1


class _Bits:
    """Consume the most significant remaining bits of a little-endian stream."""

    def __init__(self, data):
        self.remaining = _bit_count(data)
        self.data = data
        self.pos = len(data) - 1
        self.word = data[-1]
        self.available = self.remaining & 7

    def read(self, n):
        if not n:
            return 0
        if n > self.remaining:
            raise ValueError("Zstandard 反向比特流截断")
        if self.available < n:
            pos = max(0, self.pos - 8)
            width = (self.pos - pos) * 8
            low = int.from_bytes(self.data[pos:self.pos], "little")
            self.word = ((self.word & ((1 << self.available) - 1)) << width) | low
            self.available += width
            self.pos = pos
        self.remaining -= n
        self.available -= n
        return (self.word >> self.available) & ((1 << n) - 1)


def _fse_table(log, counts):
    """RFC 8878 §4.1.1. Reserve high states for -1, then spread other symbols."""
    size = 1 << log
    high = size
    symbols = [0] * size
    for symbol, count in enumerate(counts):
        if count == -1:
            high -= 1
            symbols[high] = symbol
    step = (size >> 1) + (size >> 3) + 3
    pos = 0
    for symbol, count in enumerate(counts):
        for _ in range(count):
            symbols[pos] = symbol
            pos = (pos + step) & (size - 1)
            while pos >= high:
                pos = (pos + step) & (size - 1)

    next_state = list(map(abs, counts))
    table = []
    for symbol in symbols:
        state = next_state[symbol]
        next_state[symbol] += 1
        bits = log + 1 - state.bit_length()
        table.append((symbol, bits, (state << bits) - size))
    return log, table


def _read_fse(data, pos, max_log, symbols):
    # Forward, low bit first. Each probability uses at most 10 bits, plus
    # two-bit zero run lengths. Only load the bounded table prefix.
    prefix = data[pos:pos + 2 * symbols + 1]
    value = int.from_bytes(prefix, "little")
    log = 5 + (value & 15)
    if log > max_log:
        raise ValueError("Zstandard FSE 精度无效")
    bit = 4
    left = 1 << log
    counts = []
    while left:
        if len(counts) >= symbols:
            raise ValueError("Zstandard FSE 符号过多")
        # Encode 0..left+1. Small probabilities omit the top bit.
        width = (left + 1).bit_length()
        cutoff = (1 << width) - left - 2
        low = (value >> bit) & ((1 << (width - 1)) - 1)
        bit += width - 1
        if low >= cutoff:
            if (value >> bit) & 1:
                low += (1 << (width - 1)) - cutoff
            bit += 1
        count = low - 1
        counts.append(count)
        left -= abs(count)
        if count == 0:
            more = 3
            while more == 3:
                more = (value >> bit) & 3
                bit += 2
                counts.extend([0] * more)
        if bit > len(prefix) * 8:
            raise ValueError("Zstandard FSE 表截断")
    if sum(c != 0 for c in counts) < 2:
        raise ValueError("Zstandard FSE 表缺少符号")
    return _fse_table(log, counts), pos + (bit + 7) // 8


def _fse_weights(data):
    (log, table), pos = _read_fse(data, 0, 6, 12)
    bits = _Bits(data[pos:])
    first, second = bits.read(log), bits.read(log)
    weights = []
    while len(weights) < 255:
        weight, width, base = table[first]
        weights.append(weight)
        if width > bits.remaining:
            # The two interleaved states each emit one final symbol.
            if len(weights) < 255:
                weights.append(table[second][0])
                return weights
            break
        first, second = second, base + bits.read(width)
    raise ValueError("Zstandard Huffman 权重过多")


def _huffman_table(data):
    if not data:
        raise ValueError("Zstandard 缺少 Huffman 树")
    header = data[0]
    if header >= 128:
        count = header - 127
        end = 1 + (count + 1) // 2
        if end > len(data):
            raise ValueError("Zstandard Huffman 权重截断")
        weights = [(data[1 + i // 2] >> (4 if i % 2 == 0 else 0)) & 15 for i in range(count)]
    else:
        end = 1 + header
        weights = _fse_weights(data[1:end])

    # The unrepresented final symbol completes a power-of-two table.
    total = sum(1 << (w - 1) for w in weights if w)
    log = total.bit_length()
    rest = (1 << log) - total
    if not 1 <= log <= 11 or rest & (rest - 1):
        raise ValueError("Zstandard Huffman 权重无效")
    weights.append(rest.bit_length())
    if weights.count(1) < 2:
        raise ValueError("Zstandard Huffman 树深度无效")
    table = []
    for w in range(1, log + 1):
        for symbol, weight in enumerate(weights):
            if weight == w:
                table.extend([(symbol, log + 1 - w)] * (1 << (w - 1)))
    return (log, table), end


def _huffman_stream(data, size, tree, output):
    log, table = tree
    # A fixed-width lookup can look past the last symbol into zero padding.
    # The actual code lengths must consume exactly the original bit count.
    end = 32 - log
    bit = _bit_count(data) + end
    data = b"\0" * 4 + data + b"\0" * 3
    mask = (1 << log) - 1
    read = struct.Struct("<I").unpack_from
    for _ in range(size):
        if bit <= end:
            raise ValueError("Zstandard Huffman 比特流截断")
        symbol, width = table[(read(data, bit >> 3)[0] >> (bit & 7)) & mask]
        output.append(symbol)
        bit -= width
    if bit != end:
        raise ValueError("Zstandard Huffman 比特流长度不符")


def _literals(data, tree, limit):
    if not data:
        raise ValueError("Zstandard 缺少字面量段")
    kind = data[0] & 3
    fmt = (data[0] >> 2) & 3
    if kind < 2:
        start = (1, 2, 1, 3)[fmt]
        size = int.from_bytes(data[:start], "little") >> (4 if fmt & 1 else 3)
        end = start + (size if kind == 0 else 1)
        if end >= len(data) or size > limit:
            raise ValueError("Zstandard 字面量段截断或超过上限")
        raw = data[start:end]
        return (raw if kind == 0 else raw * size), end, tree

    start = (3, 3, 4, 5)[fmt]
    width = (start * 8 - 4) // 2
    header = int.from_bytes(data[:start], "little") >> 4
    size = header & ((1 << width) - 1)
    end = start + (header >> width)
    if end >= len(data) or size > limit:
        raise ValueError("Zstandard 压缩字面量段截断或超过上限")
    if kind == 2:
        tree, used = _huffman_table(data[start:end])
        start += used
    elif tree is None:
        raise ValueError("Zstandard 缺少可复用的 Huffman 树")

    literals = bytearray()
    if fmt:
        segment = (size + 3) // 4
        if start + 6 > end or 3 * segment > size:
            raise ValueError("Zstandard Huffman 跳转表无效")
        lengths = struct.unpack_from("<3H", data, start)
        start += 6
        if start + sum(lengths) >= end:
            raise ValueError("Zstandard Huffman 跳转表越界")
        for length in lengths:
            _huffman_stream(data[start:start + length], segment, tree, literals)
            start += length
    _huffman_stream(data[start:end], size - len(literals), tree, literals)
    return literals, end, tree


# RFC 8878 §3.1.1.3.2.2, in header order LL, OF, ML.
_DEFAULTS = (
    _fse_table(6, [4, 3] + [2] * 11 + [1] * 3 + [2] * 9 + [3, 2] + [1] * 5 + [-1] * 4),
    _fse_table(5, [1] * 6 + [2] * 3 + [1] * 15 + [-1] * 5),
    _fse_table(6, [1, 4, 3] + [2] * 6 + [1] * 37 + [-1] * 7),
)


def _length_codes(base, widths):
    codes = []
    for width in widths:
        codes.append((base, width))
        base += 1 << width
    return codes


_LL = _length_codes(0, [0] * 16 + [1] * 4 + [2, 2, 3, 3, 4] + list(range(6, 17)))
_ML = _length_codes(3, [0] * 32 + [1] * 4 + [2, 2, 3, 3, 4, 4, 5] + list(range(7, 17)))


def _sequence_tables(data, pos, previous):
    if pos >= len(data) or data[pos] & 3:
        raise ValueError("Zstandard 序列模式无效")
    modes = data[pos]
    pos += 1
    tables = []
    for i, (symbols, max_log) in enumerate(((len(_LL), 9), (32, 8), (len(_ML), 9))):
        mode = (modes >> (6 - 2 * i)) & 3
        if mode == 0:
            table = _DEFAULTS[i]
        elif mode == 1:
            if pos >= len(data) or data[pos] >= symbols:
                raise ValueError("Zstandard RLE 序列符号无效")
            table = 0, [(data[pos], 0, 0)]
            pos += 1
        elif mode == 2:
            table, pos = _read_fse(data, pos, max_log, symbols)
        else:
            if previous is None:
                raise ValueError("Zstandard 缺少可复用的序列表")
            table = previous[i]
        tables.append(table)
    return tables, pos


class _Frame:
    def __init__(self, window):
        self.window = window
        self.history = bytearray()
        self.reps = (1, 4, 8)
        self.tree = None
        self.tables = None

    def compressed_block(self, data, limit):
        literals, pos, self.tree = _literals(data, self.tree, limit)
        count = data[pos]
        pos += 1
        if not count:
            if pos != len(data):
                raise ValueError("Zstandard 空序列段有多余数据")
            self.history.extend(literals)
            return
        if count == 255:
            if pos + 2 > len(data):
                raise ValueError("Zstandard 序列计数截断")
            count = 0x7F00 + int.from_bytes(data[pos:pos + 2], "little")
            pos += 2
        elif count >= 128:
            if pos >= len(data):
                raise ValueError("Zstandard 序列计数截断")
            count = ((count - 128) << 8) + data[pos]
            pos += 1
        # Every literal is emitted exactly once. Reserve space for the final
        # literal run too, before allowing any match to expand the history.
        budget = limit - len(literals)
        if not count or 3 * count > budget:
            raise ValueError("Zstandard 序列数无效或超过解压上限")
        self.tables, pos = _sequence_tables(data, pos, self.tables)
        (ll_log, ll_table), (of_log, of_table), (ml_log, ml_table) = self.tables
        bits = _Bits(data[pos:])
        read = bits.read
        ll_state, of_state, ml_state = read(ll_log), read(of_log), read(ml_log)
        history = self.history
        r1, r2, r3 = self.reps
        used = 0
        for remaining in range(count - 1, -1, -1):
            ll, ll_bits, ll_base = ll_table[ll_state]
            of, of_bits, of_base = of_table[of_state]
            ml, ml_bits, ml_base = ml_table[ml_state]
            # Additional bits: offset, match, literal. State updates: LL, ML, OF.
            offset = (1 << of) + read(of)
            length, extra = _ML[ml]
            length += read(extra)
            literal, extra = _LL[ll]
            literal += read(extra)
            if remaining:
                ll_state = ll_base + read(ll_bits)
                ml_state = ml_base + read(ml_bits)
                of_state = of_base + read(of_bits)
            if used + literal > len(literals) or length > budget:
                raise ValueError("Zstandard 序列越界或超过解压上限")
            budget -= length
            if literal:
                history.extend(literals[used:used + literal])
                used += literal

            if offset > 3:
                r1, r2, r3 = offset - 3, r1, r2
            else:
                # With no literals the repeat codes select r2, r3, r1-1.
                repeat = offset + (literal == 0)
                if repeat == 2:
                    r1, r2 = r2, r1
                elif repeat == 3:
                    r1, r2, r3 = r3, r1, r2
                elif repeat == 4:
                    r1, r2, r3 = r1 - 1, r1, r2
            src = len(history) - r1
            if r1 <= 0 or src < 0 or r1 > self.window:
                raise ValueError("Zstandard 匹配偏移超出窗口")
            # Slicing stops at the current end. On overlap the available
            # periodic prefix doubles after each copy.
            dest = len(history) + length
            while len(history) < dest:
                history.extend(history[src:src + dest - len(history)])
        if bits.remaining:
            raise ValueError("Zstandard 序列比特流有多余数据")
        history.extend(literals[used:])
        self.reps = r1, r2, r3


def _read(raw, n):
    data = raw.read(n)
    if len(data) == n:
        return data
    buf = bytearray(data)
    while len(buf) < n:
        chunk = raw.read(n - len(buf))
        if not chunk:
            raise ValueError("Zstandard 帧截断")
        buf.extend(chunk)
    return bytes(buf)


def _uint(raw, n):
    return int.from_bytes(_read(raw, n), "little")


def _write_block(output, block):
    # A raw file or pipe can accept only part of a block in one write.
    pending = memoryview(block)
    while pending:
        n = output.write(pending)
        if n is None:
            if isinstance(output, io.RawIOBase):
                raise BlockingIOError("Zstandard 解压输出暂时不可写")
            # Some write-only sinks (e.g. hash collectors) have no return value.
            return
        if not 0 < n <= len(pending):
            raise OSError("Zstandard 解压输出写入失败")
        pending = pending[n:]


def _decode_frame(raw, output, max_bytes):
    descriptor = _uint(raw, 1)
    if descriptor & 8:
        raise ValueError("Zstandard 帧头保留位无效")
    single = bool(descriptor & 32)
    if not single:
        wd = _uint(raw, 1)
        base = 1 << (10 + (wd >> 3))
        window = base + (base >> 3) * (wd & 7)
    if _uint(raw, (0, 1, 2, 4)[descriptor & 3]):
        raise ValueError("Zstandard 不支持未知 Dictionary_ID")
    width = (int(single), 2, 4, 8)[descriptor >> 6]
    size = _uint(raw, width) if width else None
    if width == 2:
        size += 256
    if size is not None:
        if size > max_bytes:
            raise ValueError("Zstandard 帧内容超过解压上限")
        max_bytes = size
    if single:
        window = size
    frame = _Frame(window)
    block_max = min(window, _BLOCK_MAX)
    checksum = _XXH64() if descriptor & 4 else None
    written = 0
    while True:
        header = _uint(raw, 3)
        kind = (header >> 1) & 3
        length = header >> 3
        limit = min(max_bytes - written, block_max)
        if length > block_max or (kind < 2 and length > limit):
            raise ValueError("Zstandard 块大小超过窗口或解压上限")
        history = frame.history
        start = len(history)
        if kind == 0:
            history.extend(_read(raw, length))
        elif kind == 1:
            history.extend(_read(raw, 1) * length)
        elif kind == 2:
            frame.compressed_block(_read(raw, length), limit)
        else:
            raise ValueError("Zstandard 保留块类型无效")
        block = history[start:]
        written += len(block)
        if checksum is not None:
            checksum.update(block)
        _write_block(output, block)
        if header & 1:
            break
        if len(history) > window:
            del history[:len(history) - window]
    if size is not None and written != size:
        raise ValueError("Zstandard 帧内容长度不符")
    if checksum is not None and _uint(raw, 4) != (checksum.digest() & 0xFFFFFFFF):
        raise ValueError("Zstandard XXH64 校验和不匹配")
    return written


def decompress_stream(raw, output, *, max_bytes=512 << 20):
    """Write at most max_bytes across all frames, returning the decoded size."""
    if max_bytes < 0:
        raise ValueError("Zstandard 解压上限不能为负数")
    total = 0
    magic = _uint(raw, 4)
    while True:
        if magic == 0xFD2FB528:
            total += _decode_frame(raw, output, max_bytes - total)
        elif 0x184D2A50 <= magic <= 0x184D2A5F:
            left = _uint(raw, 4)
            while left:
                left -= len(_read(raw, min(_BLOCK_MAX, left)))
        else:
            raise ValueError("不是有效的 Zstandard 帧")
        first = raw.read(1)
        if not first:
            return total
        magic = first[0] | (_uint(raw, 3) << 8)


def decompress_bytes(data, *, max_bytes=512 << 20):
    output = io.BytesIO()
    decompress_stream(io.BytesIO(data), output, max_bytes=max_bytes)
    return output.getvalue()
