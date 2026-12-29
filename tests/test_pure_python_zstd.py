# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Offline RFC 8878 vectors. No encoder, native decoder or third-party modules required."""

import io
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from installer import _zstd, prebuilt


MAGIC = bytes.fromhex("28b52ffd")


def frame(*blocks, header=b"\x00\x40"):
    data = bytearray(MAGIC + header)
    for i, (kind, payload) in enumerate(blocks):
        if kind == 1:
            length, payload = payload
        else:
            length = len(payload)
        tag = length << 3 | kind << 1 | (i == len(blocks) - 1)
        data.extend(tag.to_bytes(3, "little") + payload)
    return bytes(data)


def huffman(*, reuse=False):
    # Direct weights [1, implied 1]. Each stream codes 01010101 and a stop bit.
    stream = b"\x55\x01"
    if reuse:
        payload = struct.pack("<3H", 2, 2, 2) + stream * 4
        tag = 7 | 32 << 4  # four streams, treeless
    else:
        payload = b"\x80\x10" + stream
        tag = 2 | 8 << 4  # one stream, new tree
    return (tag | len(payload) << 14).to_bytes(3, "little") + payload + b"\0"


class PurePythonZstdTests(unittest.TestCase):
    def setUp(self):
        for context in (
            patch("shutil.which", return_value=None),
            patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": None}),
        ):
            context.start()
            self.addCleanup(context.stop)

    def test_concatenation_skips_and_short_io(self):
        class ShortReader(io.BytesIO):
            def read(self, n=-1):
                if not 0 <= n <= 131072:
                    raise AssertionError("unbounded read")
                return super().read(min(n, 57))

        class ShortWriter(io.BytesIO):
            def write(self, chunk):
                return super().write(chunk[:17])

        skip = struct.pack("<II", 0x184D2A50, 150000) + b"!" * 150000
        empty = struct.pack("<II", 0x184D2A5F, 0)
        data = frame((0, b"abc"), (1, (300, b"Z"))) + skip + frame((0, b"d"), header=b"\x20\x01")
        output = ShortWriter()
        size = _zstd.decompress_stream(ShortReader(empty + data + empty), output, max_bytes=304)
        self.assertEqual(size, 304)
        self.assertEqual(output.getvalue(), b"abc" + b"Z" * 300 + b"d")

    def test_content_size_encodings_and_zero_dictionary(self):
        self.assertEqual(_zstd.decompress_bytes(frame((0, b""), header=b"\x20\0")), b"")
        for header in (b"\x60\x01\0", b"\x80\x00\x01\x01\0\0", b"\xe3" + struct.pack("<IQ", 0, 257)):
            self.assertEqual(_zstd.decompress_bytes(frame((1, (257, b"x")), header=header)), b"x" * 257)
        for size in (2, 4):
            with self.assertRaises(ValueError):
                _zstd.decompress_bytes(frame((0, b"abc"), header=bytes([32, size])))

    def test_direct_huffman_four_stream_reuse_and_frame_reset(self):
        first, repeat = huffman(), huffman(reuse=True)
        data = frame((2, first), (0, b"-"), (2, repeat))
        self.assertEqual(_zstd.decompress_bytes(data), b"\0\1" * 4 + b"-" + b"\0\1" * 16)
        with self.assertRaisesRegex(ValueError, "Huffman"):
            _zstd.decompress_bytes(data + frame((2, repeat)))
        with self.assertRaisesRegex(ValueError, "Huffman"):
            _zstd.decompress_bytes(frame((2, first), (2, repeat[:3] + b"\xff\xff" + repeat[5:])))

    def test_zstd_9_fse_weights_and_sequence_tables(self):
        # zstd -9 -c on the two deterministic inputs below. The first has
        # FSE-coded Huffman weights, the second has custom LL/OF and default ML.
        literals = bytes.fromhex(
            "28b52ffd046015010002840707f0393249f80509ba12ad838a167cc4db99f088304f373488e5094f050100503c78f1"
        )
        self.assertEqual(_zstd.decompress_bytes(literals), bytes((i**3 % 251) % 6 + 97 for i in range(64)))
        sequences = bytes.fromhex(
            "28b52ffd0460c50200f40278417878427878784378787878447845784178427843454243447845424478784178424441"
            "7878437844414378784511a01068abdacf60423b0fb2d020bcdc690d20bcb4db1b4078b9db3a98793fa6ad76f4d9b9c565edcda8e2"
        )
        expected = b"".join(b"x" * (i % 7 + 1) + bytes([65 + i % 5]) for i in range(40))
        self.assertEqual(_zstd.decompress_bytes(sequences), expected)

    def test_rle_literals_nonoverlap_and_repeat_modes(self):
        # RLE tables select LL=4, OF=2 (+3 -> distance 4), ML=1 (length 4).
        first = b"\x20abcd\x01\x54\x04\x02\x01\x07"
        repeat = b"\x20wxyz\x01\xfc\x07"
        data = frame((2, first), (2, b"\x29!\0"), (2, repeat))
        self.assertEqual(_zstd.decompress_bytes(data), b"abcdabcd!!!!!wxyzwxyz")
        with self.assertRaisesRegex(ValueError, "序列表"):
            _zstd.decompress_bytes(data + frame((2, repeat)))

    def test_zero_literal_repeat_offsets(self):
        # Initial [1,4,8] -> [4,1,8] -> [8,4,1] -> [7,8,4].
        second = b"\x00\x01\x54\x00\x00\x00\x01"
        third = b"\x00\x01\x54\x00\x01\x00\x02"
        minus_one = b"\x00\x01\xfc\x03"
        encoded = frame((0, b"abcdefgh"), (2, second), (2, third), (2, minus_one))
        self.assertEqual(_zstd.decompress_bytes(encoded), b"abcdefgh" + b"efg" + b"def" + b"hef")
        with self.assertRaisesRegex(ValueError, "偏移"):
            _zstd.decompress_bytes(frame((0, b"abcd"), (2, third[:-1] + b"\x03")))

    def test_predefined_overlap_and_output_budget(self):
        encoded = bytes.fromhex("28b52ffd046065000020616263640100f9ffbb23027a2dbd45")
        self.assertEqual(_zstd.decompress_bytes(encoded, max_bytes=32768), b"abcd" * 8192)
        for data in (encoded, frame((1, (32768, b"y"))), frame((0, b"a"), header=b"\xe0" + b"\xff" * 8)):
            output = io.BytesIO()
            with self.assertRaisesRegex(ValueError, "上限"):
                _zstd.decompress_stream(io.BytesIO(data), output, max_bytes=32767)
            self.assertEqual(output.getvalue(), b"")
        with self.assertRaises(ValueError):
            _zstd.decompress_bytes(encoded * 2, max_bytes=65535)

    def test_window_descriptor_and_cross_block_distance(self):
        # Distance 1025. WD=1 permits 1152 bytes, WD=0 permits only 1024.
        blocks = ((0, b"a" * 1024), (0, b"b"), (2, b"\0\x01\x54\0\x0a\0\x04\x04"))
        self.assertEqual(_zstd.decompress_bytes(frame(*blocks, header=b"\0\1")), b"a" * 1024 + b"baaa")
        with self.assertRaisesRegex(ValueError, "窗口"):
            _zstd.decompress_bytes(frame(*blocks, header=b"\0\0"))

    def test_checksum_split_stripes_and_corruption(self):
        data = bytes(range(79))
        encoded = frame((0, data[:15]), (0, data[15:44]), (0, data[44:]), header=b"\x24\x4f")
        encoded += bytes.fromhex("51b6a41b")  # low 32 bits from the reference encoder
        self.assertEqual(_zstd.decompress_bytes(encoded * 2), data * 2)
        with self.assertRaisesRegex(ValueError, "XXH64"):
            _zstd.decompress_bytes(encoded[:-1] + b"\0" + encoded)

    def test_truncation_invalid_dictionary_and_reserved_fields(self):
        valid = bytes.fromhex("28b52ffd046065000020616263640100f9ffbb23027a2dbd45")
        for i in range(len(valid)):
            with self.subTest(i=i), self.assertRaises(ValueError):
                _zstd.decompress_bytes(valid[:i])
        for flag, width in ((1, 1), (2, 2), (3, 4)):
            with self.assertRaisesRegex(ValueError, "Dictionary_ID"):
                _zstd.decompress_bytes(frame((0, b"a"), header=bytes([flag, 0]) + b"\1" * width))
        for data in (valid + b"x", struct.pack("<II", 0x184D2A55, 100), frame((3, b"x")),
                     frame((0, b"x"), header=b"\x08\0"), frame((2, b"\0\1\x03")),
                     frame((2, b"\0\1\x54\0\0\0\0")), frame((2, b"\0\1\x80\xff"))):
            with self.subTest(data=data), self.assertRaises(ValueError):
                _zstd.decompress_bytes(data)

    def test_prebuilt_extracts_real_compressed_tar_and_enforces_limit(self):
        packed = bytes.fromhex(
            "28b52ffd0460850200340362696e2f746f6f6c0030303030363434003031303436373431360020300075737461720030"
            "30007061642d7570646174650a000900cc84eb8548b8f47e0ea803708977ba7053a3950ec07070024717f934b1"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "test.tar.zst"
            archive.write_bytes(packed)
            with patch.object(_zstd, "decompress_stream", wraps=_zstd.decompress_stream) as decode:
                prebuilt.extract_archive(archive, root / "out", kind="host_tools")
                decode.assert_called_once()
            self.assertEqual((root / "out/bin/tool").read_bytes(), b"pad-update\n" * 400)
            with self.assertRaises(prebuilt.ComplianceError):
                prebuilt._zstd(archive, root / "small", decode=True, max_bytes=10239)
