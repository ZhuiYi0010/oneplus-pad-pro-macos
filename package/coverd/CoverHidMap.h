// SPDX-License-Identifier: BSD-2-Clause-Patent
#ifndef OPD2404_COVER_HID_MAP_H
#define OPD2404_COVER_HID_MAP_H

#include <stdbool.h>
#include <stdint.h>

// The OPPO/OnePlus magnetic cover keyboard sends its bottom-row magnifier key
// as Keyboard F23 (usage 0x72) in its 8-byte boot-keyboard report. macOS has
// no action for F23. The wired keyboard reports this key as Consumer usage
// AC Search (0x0221), which the kernel already handles as the cover's
// Fn/Search modifier: a short tap switches input source and holding it remaps
// arrows/Backspace like Fn. Return whether the magnifier key is present in the
// keyboard usage array (keys[2..7]) and remove it from that report so the
// caller can feed the existing Consumer 0x0221 path without a stray F23.
static inline bool opd2404_cover_take_magnifier(uint8_t keys[8])
{
    bool present = false;
    for (unsigned i = 2; i < 8; ++i) {
        if (keys[i] == 0x72) {
            keys[i] = 0;
            present = true;
        }
    }
    return present;
}

#endif
