#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""验证新装 macOS 预置磁吸键盘三指手势所需的 Dock 开关。"""

import plistlib
import unittest

from installer import macos_seed


GESTURE_KEYS = (
    "showMissionControlGestureEnabled",
    "showAppExposeGestureEnabled",
    "showDesktopGestureEnabled",
    "showLaunchpadGestureEnabled",
)


class DockThreeFingerGestureSeedTest(unittest.TestCase):
    def test_new_install_enables_all_four_gesture_switches(self):
        entries = {
            path: (blob, mode, uid, gid)
            for path, blob, mode, uid, gid in macos_seed.generate_seed_entries({})
        }
        path = "Users/pad/" + macos_seed.DOCK
        self.assertIn(path, entries)
        blob, mode, uid, gid = entries[path]
        self.assertEqual((mode, uid, gid), (0o600, 501, 20))
        preferences = plistlib.loads(blob)
        for key in GESTURE_KEYS:
            self.assertIs(preferences.get(key), True, key)

    def test_seed_merges_existing_dock_preferences(self):
        path = "Users/pad/" + macos_seed.DOCK
        original = plistlib.dumps(
            {
                "tilesize": 64,
                "autohide": True,
                "showMissionControlGestureEnabled": False,
                "showAppExposeGestureEnabled": False,
            },
            fmt=plistlib.FMT_BINARY,
        )
        entries = {
            rel: plistlib.loads(blob)
            for rel, blob, _mode, _uid, _gid in macos_seed.generate_seed_entries({}, {path: original})
            if rel == path
        }
        preferences = entries[path]
        self.assertEqual(preferences.get("tilesize"), 64)
        self.assertIs(preferences.get("autohide"), True)
        for key in GESTURE_KEYS:
            self.assertIs(preferences.get(key), True, key)


if __name__ == "__main__":
    unittest.main()
