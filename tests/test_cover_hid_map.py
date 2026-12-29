# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host test for taking the cover keyboard's magnifier F23 usage out of a report."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")

SOURCE = r'''
#include <assert.h>
#include <string.h>
#include "package/coverd/CoverHidMap.h"

int main(void) {
    uint8_t report[8] = {0x08, 0, 0x72, 0x04, 0x72, 0, 0, 0};
    assert(opd2404_cover_take_magnifier(report));
    assert(report[0] == 0x08);
    assert(report[1] == 0);
    assert(report[2] == 0);
    assert(report[3] == 0x04);
    assert(report[4] == 0);
    uint8_t stable[8] = {0, 0, 0x39, 0x04, 0, 0, 0, 0};
    assert(!opd2404_cover_take_magnifier(stable));
    assert(memcmp(stable, (uint8_t[8]){0, 0, 0x39, 0x04, 0, 0, 0, 0}, 8) == 0);
    return 0;
}
'''


@unittest.skipUnless(CC, "a host C compiler is required")
class CoverMagnifierKeyMap(unittest.TestCase):
    def test_f23_is_removed_and_modifiers_stay_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test.c"
            exe = Path(tmp) / "test"
            src.write_text(SOURCE)
            subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(ROOT),
                            str(src), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
