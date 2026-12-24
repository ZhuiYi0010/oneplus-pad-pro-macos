# SPDX-License-Identifier: BSD-2-Clause-Patent
"""合成 GKI、Stage 0 及双槽启动计数测试。"""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import boot_guard as guard
from tools import boot_hook as hook

MIB = 1 << 20
PROPS = {"com.android.build.boot.os_version": "16.0.0",
         "com.android.build.boot.security_patch": "2026-04-05"}


def arm64():
    image = bytearray(8192)
    struct.pack_into("<IIQQQ", image, 0, 0xd503201f, 0x1400000f, 0, len(image), 8)
    image[56:60] = b"ARMd"
    return bytes(image)


def stock_boot(size=4*MIB):
    header = bytearray(4096)
    struct.pack_into("<8s4I", header, 0, b"ANDROID!", 8192, 3, (16 << 25) | (26 << 4) | 4, 1584)
    struct.pack_into("<I", header, 40, 4)
    struct.pack_into("<I", header, 1580, 7)
    raw = bytes(header) + arm64() + b"ram".ljust(4096, b"\0") + b"gki-sig".ljust(4096, b"\0")
    return hook.seal_boot_image(raw, size, dict(props=PROPS, rollback_index=43,
                                               rollback_index_location=2, flags=1))


def stage_files(folder):
    stage, uefi = folder / "stage0.bin", folder / "uefi.img"
    stage.write_bytes(bytes(64) + hook.STAGE0_META_MAGIC + bytes(256 + 8192))
    uefi.write_bytes(arm64())
    return stage, uefi


class BootHookTest(unittest.TestCase):
    def test_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            stage, uefi = stage_files(folder)
            args = ["--stage0", str(stage), "--uefi", str(uefi)]
            base, hooked, again = (folder / name for name in ("boot.img", "hook.img", "again.img"))
            for size in (64*MIB, 96*MIB):
                with self.subTest(size=size):
                    base.write_bytes(stock_boot(size))
                    hook.main(args + ["--android", str(base), "-o", str(hooked)])
                    self.assertEqual(hooked.stat().st_size, size)
                    output = io.StringIO()
                    with redirect_stdout(output):
                        hook.main(["--inspect", str(hooked)])
                    info = json.loads(output.getvalue())
                    self.assertTrue(info["hooked"] and info["have_android"])
                    self.assertEqual(info["rollback_index"], 43)
                    self.assertEqual(info["security_patch"], "2026-04-05")
                    meta = hook.parse_avb_footer(hooked.read_bytes())
                    self.assertEqual(meta["props"], PROPS)
                    self.assertEqual((meta["flags"], meta["rollback_index_location"]), (1, 2))
                    hook.main(args + ["--android", str(hooked), "-o", str(again)])
                    self.assertEqual(hooked.read_bytes(), again.read_bytes())
                    hook.main(["--unhook", str(hooked), "-o", str(again)])
                    self.assertEqual(base.read_bytes(), again.read_bytes())
                    self.assertEqual(hook.read_android_v4(again.read_bytes())["kernel"], arm64())

    def test_standalone_and_digest_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            stage, uefi = stage_files(folder)
            image = folder / "standalone.img"
            hook.main(["--no-android", "--stage0", str(stage), "--uefi", str(uefi),
                       "--boot-bytes", str(4*MIB), "-o", str(image)])
            data = image.read_bytes()
            info = hook.inspect_boot(data)
            self.assertTrue(info["hooked"])
            self.assertFalse(info["have_android"])
            with self.assertRaises(ValueError):
                hook.restore(hook.read_android_v4(data))
            with self.assertRaisesRegex(ValueError, "digest"):
                hook.read_android_v4(data[:4096] + b"x" + data[4097:])

    def test_duplicate_avb_property_idempotent_and_conflict_rejected(self):
        def make_boot_with_extra_prop(extra_key: str, extra_val: str) -> bytes:
            header = bytearray(4096)
            struct.pack_into("<8s4I", header, 0, b"ANDROID!", 8192, 3, (16 << 25) | (26 << 4) | 4, 1584)
            struct.pack_into("<I", header, 40, 4)
            struct.pack_into("<I", header, 1580, 7)
            payload = bytes(header) + arm64() + b"ram".ljust(4096, b"\0") + b"gki-sig".ljust(4096, b"\0")
            items = list(sorted(PROPS.items())) + [(extra_key, extra_val)]
            props = bytearray()
            for key, value in items:
                k, v = key.encode(), value.encode()
                props += hook.descriptor(0, struct.pack(">QQ", len(k), len(v)) + k + b"\0" + v + b"\0")
            salt = b"\x11" * 32
            import hashlib
            digest = hashlib.sha256(salt + payload).digest()
            hash_body = struct.pack(">Q32s4I60x", len(payload), b"sha256", 4, 32, 32, 0)
            table = hook.descriptor(2, hash_body + b"boot" + salt + digest) + props
            aux = table.ljust(hook.align(len(table), 64), b"\0")
            vb_hdr = struct.pack(">4s2I2QI11Q2I48s80x", b"AVB0", 1, 0, 0, len(aux), 0,
                                 0, 0, 0, 0, len(table), 0, len(table), 0, 0, len(table),
                                 43, 1, 2, b"test-dup-avb")
            vb = vb_hdr + aux
            capacity = 4 * MIB
            vb_off = hook.align(len(payload), 4096)
            footer = struct.pack(">4s2I3Q28x", b"AVBf", 1, 0, len(payload), vb_off, len(vb))
            image = bytearray(capacity)
            image[:len(payload)] = payload
            image[vb_off:vb_off + len(vb)] = vb
            image[-64:] = footer
            return bytes(image)

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            stage, uefi = stage_files(folder)
            dup_same = make_boot_with_extra_prop("com.android.build.boot.security_patch", "2026-04-05")
            meta = hook.parse_avb_footer(dup_same)
            self.assertEqual(meta["props"], PROPS)
            base, hooked, restored = (folder / n for n in ("dup.img", "hooked.img", "restored.img"))
            base.write_bytes(dup_same)
            hook.main(["--stage0", str(stage), "--uefi", str(uefi), "--android", str(base), "-o", str(hooked)])
            hook.main(["--unhook", str(hooked), "-o", str(restored)])
            self.assertEqual(restored.read_bytes(), dup_same)

            dup_conflict = make_boot_with_extra_prop("com.android.build.boot.security_patch", "2026-05-01")
            with self.assertRaisesRegex(ValueError, "duplicate AVB property"):
                hook.parse_avb_footer(dup_conflict)


class GuardTest(unittest.TestCase):
    def test_ping_pong_wrap_and_corruption(self):
        disk = bytearray(2 * guard.SLOT_BYTES)

        def store(state):
            pos = state.slot * guard.SLOT_BYTES
            disk[pos:pos+64] = guard.encode(state)
            self.assertEqual(guard.load(disk), state)

        first = guard.BootGuard(sequence=0xffffffff, slot=0)
        store(first)
        second = guard.note(first, "macos")
        self.assertEqual((second.sequence, second.slot), (0, 1))
        store(second)
        disk[guard.SLOT_BYTES+8] ^= 1
        self.assertEqual(guard.load(disk), first)
        store(second)
        cleared = guard.clear(second)
        self.assertEqual((cleared.sequence, cleared.slot), (1, 0))
        store(cleared)
        self.assertEqual(guard.clear(cleared), cleared)
        self.assertTrue(guard.confirmed_trial(disk, first))
        self.assertFalse(guard.confirmed_trial(disk, cleared))
        self.assertFalse(guard.confirmed_trial(bytes(8192), first))

    def test_primary_previous_pause(self):
        self.assertEqual(guard.BOOT_GUARD_MAX_ATTEMPTS, 2)
        state = guard.note(guard.BootGuard(), "macos")
        self.assertEqual(guard.macos_action(state, has_previous=True), "primary")
        self.assertFalse(guard.decide_fallback(state, "macos"))
        state = guard.note(state, "macos")
        self.assertTrue(guard.decide_fallback(state, "boot_bin"))
        self.assertEqual(guard.macos_action(state, has_previous=False), "pause")
        for count in (3, 4):
            self.assertEqual(guard.macos_action(state, has_previous=True), "previous")
            state = guard.note(state, "macos", used_prev=True)
            self.assertEqual(state.macos, count)
            self.assertEqual(state.boot_bin, 2)
        self.assertEqual(guard.macos_action(state, has_previous=True), "pause")
        self.assertTrue(guard.decide_fallback(state, "macos"))
        self.assertFalse(guard.decide_fallback(state, "android"))
        self.assertFalse(guard.decide_fallback(guard.clear(state), "macos"))


if __name__ == "__main__":
    unittest.main()
