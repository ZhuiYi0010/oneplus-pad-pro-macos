#!/usr/bin/env python3
"""Exercise the staged VideoToolbox transport during and after client shutdown."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.build_pad_iris_video import DEVICE, IRIS_PATCHES, stage_iris_sources
from tests.test_pad_video_size_change import IRIS

HEADERS = ("IOKit/IOService.h", "IOKit/IOUserClient.h", "IOKit/IOBufferMemoryDescriptor.h", "IOKit/IOSharedDataQueue.h", "IOKit/IOLib.h",
           "libkern/c++/OSMetaClass.h", "mach/kmod.h", "pexpert/pexpert.h", "sys/errno.h", "sys/sysctl.h")


@unittest.skipUnless(IRIS.is_dir(), "needs the pinned sources of the video driver")
class LateCalls(unittest.TestCase):
    def test_calls_end_before_the_sessions_go(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            stage_iris_sources(IRIS, stage)
            for header in HEADERS:      # the test file declares what the driver needs of the kernel
                (stage / "stub" / header).parent.mkdir(parents=True, exist_ok=True)
                (stage / "stub" / header).touch()
            program = stage / "late"
            subprocess.run(["c++", "-std=gnu++20", "-w", "-g", "-pthread", "-fsanitize=address,undefined", f"-I{stage / 'stub'}",
                            f"-I{stage / 'kernel'}", DEVICE / "tests/pad_video_late_calls.cpp", "-o", program], check=True)
            result = subprocess.run([program], text=True, capture_output=True, timeout=60)
            self.assertEqual((result.returncode, result.stdout), (0, "ok\n"), result.stderr[-2000:])

    def test_decoder_headers(self):
        with tempfile.TemporaryDirectory() as temporary:
            for name in ("interlace", "stream_size", "pieces"):
                with self.subTest(name=name):
                    program = Path(temporary) / name
                    subprocess.run(["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror",
                                    "-I", IRIS / "kernel", "-I", DEVICE / "package/iris33",
                                    DEVICE / f"tests/pad_video_{name}.cpp", "-o", program], check=True)
                    subprocess.run([program], check=True, capture_output=True, timeout=30)


class IrisStack(unittest.TestCase):
    def test_stack_includes_all_board_patches_once(self):
        self.assertCountEqual(IRIS_PATCHES, (p.name for p in (DEVICE / "patches/iris33").glob("*.patch")))

    @unittest.skipUnless(IRIS.is_dir(), "needs the pinned sources of the video driver")
    def test_complete_access_units_for_live_and_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            stage_iris_sources(IRIS, stage)
            host = (stage / "kernel/VtHost.cpp").read_text(encoding="utf-8")
            self.assertIn('#include "PadIrisAccessUnit.h"', host)
            self.assertEqual(host.count("pad_iris::AccessUnit unit;"), 2)
            self.assertIn("s->inputBytes, av1Session(s)", host)
            self.assertIn("s->pieces.take(h, m, n, joinedLimit(s->inputBytes))", host)
            self.assertIn("freeStuckFrame(s)", host)


if __name__ == "__main__":
    unittest.main()
