// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>

// QCOM sleep_stats, little endian, 19.2 MHz architected counter.
// Use volatile byte reads: the SMEM item need not be 64-bit aligned.
typedef struct { uint32_t type, count; uint64_t entered, exited, ticks; } PadSmemStats;
static inline uint64_t padSmemLe(const volatile uint8_t *p, unsigned bytes) {
    uint64_t v = 0;
    for (unsigned i = 0; i < bytes; ++i) v |= (uint64_t)p[i] << (8*i);
    return v;
}
static inline bool padSmemDecode(const volatile uint8_t *p, size_t size, uint64_t now, PadSmemStats *out) {
    if (!p || !out || size < 32) return false;
    for (unsigned tries = 0; tries < 3; ++tries) {
        PadSmemStats s;
        s.type = (uint32_t)padSmemLe(p,4);
        s.count = (uint32_t)padSmemLe(p+4,4);
        s.entered = padSmemLe(p+8,8);
        s.exited = padSmemLe(p+16,8);
        s.ticks = padSmemLe(p+24,8);
        if (s.count != padSmemLe(p+4,4) || s.exited != padSmemLe(p+16,8) ||
            s.entered != padSmemLe(p+8,8) || s.ticks != padSmemLe(p+24,8)) continue;
        if (s.entered > s.exited) {
            if (s.entered > now || UINT64_MAX - s.ticks < now - s.entered) return false;
            s.ticks += now - s.entered;
        }
        *out = s;
        return true;
    }
    return false;
}
