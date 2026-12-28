// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

namespace pad_iris {

struct Av1Sample {
    uint32_t delimiter = 0;
    bool sequence = false;
    bool key = false;
};

// Low-overhead AV1 samples. A size-less final OBU consumes the rest of the sample.
inline bool scanAv1(const uint8_t *data, uint32_t size, Av1Sample &info)
{
    info = {};
    if (!data) return false;
    bool picture = false;
    for (uint32_t at = 0; at < size;) {
        const bool first = at == 0;
        const uint8_t header = data[at++];
        if (header & 0x81u) return false;
        const unsigned type = (header >> 3) & 15u;
        if (header & 4u) {
            if (at == size) return false;
            ++at;
        }
        uint64_t bytes = size - at;
        if (header & 2u) {
            bytes = 0;
            for (unsigned shift = 0;; shift += 7) {
                if (shift >= 56 || at == size) return false;
                const uint8_t byte = data[at++];
                bytes |= uint64_t(byte & 127u) << shift;
                if (!(byte & 128u)) break;
            }
            if (bytes > size - at) return false;
        }
        if (type == 2) {
            if (bytes) return false;
            if (first) info.delimiter = at;
        } else if (type == 1) {
            if (!bytes) return false;
            info.sequence = true;
        } else if (type == 3 || type == 6) {
            if (!bytes) return false;
            if (!picture) info.key = (data[at] & 0xe0u) == 0;
            picture = true;
        }
        at += uint32_t(bytes);
    }
    return picture;
}

// Plan the entire access unit before allocating the V4L2 OUTPUT payload.
// A partial NAL or configuration-only sample cannot produce a frame.
struct AccessUnit {
    uint32_t prefix = 0;
    uint32_t bytes = 0;
    uint32_t skip = 0;
    uint32_t nalWidth = 0;
    uint8_t tid = 0;
    bool av1 = false;

    bool plan(const uint8_t *src, uint32_t size, uint32_t config, uint32_t limit,
              bool isAv1, bool vp9, bool hevc, uint32_t width, bool replay = false)
    {
        *this = {};
        if (!src || !size || size > limit) return false;
        av1 = isAv1;
        uint64_t total = config;
        if (av1) {
            Av1Sample info;
            if (!scanAv1(src, size, info)) return false;
            skip = info.delimiter;
            total = 2u + uint64_t(info.sequence ? 0 : config);
        }
        if (total > limit) return false;
        prefix = uint32_t(total);
        if (av1 || vp9 || replay) {
            total += size - skip; // replayed AVC/HEVC is already Annex B
        } else {
            if (!width || width > 4) return false;
            nalWidth = width;
            bool picture = false;
            for (uint32_t at = 0; at < size;) {
                if (size - at < width) return false;
                uint32_t n = 0;
                for (uint32_t i = 0; i < width; ++i) n = (n << 8) | src[at++];
                if (n < (hevc ? 2u : 1u) || n > size - at) return false;
                const unsigned type = hevc ? (src[at] >> 1) & 63u : src[at] & 31u;
                if (!picture && (hevc ? type < 32 : type >= 1 && type <= 5)) {
                    picture = true;
                    if (hevc && (src[at+1] & 7u)) tid = (src[at+1] & 7u) - 1u;
                }
                total += 4ull + n;
                at += n;
            }
            if (!picture) return false;
        }
        if (total > limit) return false;
        bytes = uint32_t(total);
        return true;
    }

    bool write(uint8_t *dst, const uint8_t *src, uint32_t size, const uint8_t *config) const
    {
        if (!dst || !src || !bytes || size < skip || bytes < prefix) return false;
        uint32_t remaining = bytes - prefix;
        if (!nalWidth && size - skip != remaining) return false;
        const uint32_t extra = prefix - (av1 ? 2u : 0u);
        if (extra && !config) return false;
        if (av1) {
            // One temporal delimiter, then av1C sequence data, then the frame.
            *dst++ = 0x12;
            *dst++ = 0;
        }
        if (extra) {
            __builtin_memcpy(dst, config, extra);
            dst += extra;
        }
        if (!nalWidth) {
            __builtin_memcpy(dst, src + skip, size - skip);
            return true;
        }
        // Check both bounds again when reading the client's NAL lengths.
        for (uint32_t at = 0; at < size;) {
            if (size - at < nalWidth || remaining < 4) return false;
            uint32_t n = 0;
            for (uint32_t i = 0; i < nalWidth; ++i) n = (n << 8) | src[at++];
            if (!n || n > size - at || n > remaining - 4) return false;
            dst[0] = dst[1] = dst[2] = 0;
            dst[3] = 1;
            __builtin_memcpy(dst + 4, src + at, n);
            at += n;
            dst += 4 + n;
            remaining -= 4 + n;
        }
        return remaining == 0;
    }
};

} // namespace pad_iris
