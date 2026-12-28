// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include "VtWire.h"

namespace vtwire {

// 实时编码的属性可嵌在批量设置或单帧字典中，子对象仍引用原表。
struct RtProperties {
    const uint8_t *p;
    uint32_t n;

    template<class Visit>
    bool each(uint64_t offset, bool array, Visit visit) const {
        if (n < 40 || memcmp(p, "bplist00", 8)) return false;
        const uint64_t table = be64(p + n - 8);
        const uint32_t step = p[n - 25];
        if (table > n - 32 || step == 0 || step > 8) return false;
        auto resolve = [&](uint64_t index, uint64_t &at) {
            uint32_t refs;
            uint64_t objects;
            return plistObjOffset(p, n, index, at, refs, objects) && at >= 8 && at < table;
        };
        if (offset == UINT64_MAX && !resolve(be64(p + n - 16), offset)) return false;
        if (offset < 8 || offset >= table || (p[offset] >> 4) != (array ? 10 : 13)) return false;
        uint64_t count = p[offset++] & 15;
        auto number = [&](uint64_t at, unsigned bytes) {
            uint64_t v = 0;
            for (unsigned i = 0; i < bytes; ++i) v = (v << 8) | p[at + i];
            return v;
        };
        if (count == 15) {
            if (offset >= table || (p[offset] >> 4) != 1) return false;
            const unsigned bytes = 1u << (p[offset++] & 15);
            if (bytes > 8 || bytes > table - offset) return false;
            count = number(offset, bytes);
            offset += bytes;
        }
        if (count > (array ? 16u : 64u) || count * step * (array ? 1u : 2u) > table - offset) return false;
        for (unsigned i = 0; i < count; ++i) {
            uint64_t key, value;
            char name[96] = {};
            if (!array && (!resolve(number(offset + i * step, step), key) ||
                           !plistReadStringAt(p, n, key, name, sizeof name))) return false;
            if (!resolve(number(offset + (i + (array ? 0 : count)) * step, step), value) ||
                !visit(name, value)) return false;
        }
        return true;
    }
};

struct RtReference {
    int64_t pts = 0;
    int32_t scale = 0, number = 0, fromIdr = 0, type = 0;
};

// 每帧独立保存 SetDPB。异步完成时不能使用后一帧提交的引用表。
struct RtDpb {
    static constexpr unsigned Max = 16;
    RtReference entries[Max] = {};
    unsigned count = 0;
    int32_t fromIdr = 0, longTerm = 0, shortTerm = 0;
    bool supplied = false;

    bool parse(const RtProperties &props, uint64_t at) {
        int64_t refs = -1;
        bool seen = false;
        auto integer = [&](uint64_t off, int32_t &field) {
            int64_t v;
            if (!plistReadIntAt(props.p, props.n, off, v) || v < 0 || v >= INT32_MAX) return false;
            field = int32_t(v);
            return true;
        };
        auto item = [&](const char *, uint64_t off) {
            RtReference entry;
            if (!props.each(off, false, [&](const char *key, uint64_t value) {
                if (!strcmp(key, "FrameNumber")) return integer(value, entry.number);
                if (!strcmp(key, "FrameNumberFromIDR")) return integer(value, entry.fromIdr);
                if (!strcmp(key, "ReferenceType")) return integer(value, entry.type) && entry.type <= 2;
                if (!strcmp(key, "PresentationTimestamp")) return plistReadIntAt(props.p, props.n, value, entry.pts);
                if (!strcmp(key, "PTSTimescale")) return integer(value, entry.scale);
                return true;
            })) return false;
            if (entry.number && entry.type) {
                if (count >= Max) return false;
                entries[count++] = entry;
            }
            return true;
        };
        if (!props.each(at, false, [&](const char *key, uint64_t value) {
            if (!strcmp(key, "FrameNumberFromIDR")) return integer(value, fromIdr);
            if (!strcmp(key, "LongTermFrameNumberFromIDR")) return integer(value, longTerm);
            if (!strcmp(key, "HowManyShortTermFromIDR")) return integer(value, shortTerm);
            if (!strcmp(key, "NumberOfReferenceFrames"))
                return plistReadIntAt(props.p, props.n, value, refs) && refs >= 0 && refs < Max;
            if (!strcmp(key, "DPBReferenceFrames")) {
                if (seen) return false;
                seen = true;
                return props.each(value, true, item);
            }
            return true;
        })) return false;
        if (refs >= 0 && count > unsigned(refs + 1)) return false;
        supplied = seen || refs >= 0;
        return supplied;
    }

    void advance(bool key, bool nonRef, unsigned limit, int32_t &last, int32_t &distance, const uint8_t *pts) {
        if (!limit || limit > Max) limit = Max;
        if (key || !supplied) {
            count = 0;
            longTerm = 0;
            fromIdr = key || distance == INT32_MAX ? 0 : distance + 1;
            shortTerm = fromIdr;
        } else {
            ++fromIdr;
            if (!nonRef) ++shortTerm;
            while (count >= limit) {
                unsigned victim = 0;
                while (victim < count && entries[victim].type == 2) ++victim;
                if (victim == count) victim = 0;
                for (unsigned i = victim + 1; i < count; ++i) entries[i - 1] = entries[i];
                --count;
            }
        }
        for (unsigned i = 0; i < count; ++i)
            if (entries[i].number > last) last = entries[i].number;
        last = last == INT32_MAX ? 1 : last + 1;
        distance = fromIdr;
        entries[count++] = {int64_t(be64(pts)), int32_t(be32(pts + 8)), last, fromIdr,
                            supplied && !key && !nonRef ? 1 : 0};
    }
};

constexpr unsigned RtFillerBytes = 1028;
inline void appendRtFiller(uint8_t *dst, bool hevc) {
    // 为 hevc.rtvc / h264.rtvc 原地写入尾部扩展保留一个合法填充单元。
    put32(dst, RtFillerBytes - 4);
    memset(dst + 4, 0xff, RtFillerBytes - 5);
    dst[4] = hevc ? 0x4c : 0x0c;
    if (hevc) dst[5] = 1;
    dst[RtFillerBytes - 1] = 0x80;
}

template<class View>
inline bool encoderSurfaceFits(const View &v, uint32_t width, uint32_t height) {
    if (!width || !height || ((width | height) & 1u) || !v.base || v.size > UINT64_MAX - v.base) return false;
    auto fits = [&](unsigned i, uint64_t cols, uint64_t rows, unsigned bytes) {
        const auto &p = v.plane[i];
        if (p.width < cols || p.height < rows || p.offset > v.size || p.bytesPerRow < cols * bytes ||
            v.size - p.offset < cols * bytes) return false;
        return rows - 1 <= (v.size - p.offset - cols * bytes) / p.bytesPerRow;
    };
    if (v.format == cc("BGRA")) return v.planes <= 1 && fits(0, width, height, 4);
    const bool wide = v.format == cc("x420") || v.format == cc("xf20");
    if (!wide && v.format != cc("420v") && v.format != cc("420f")) return false;
    if (wide && ((v.base | v.plane[0].offset | v.plane[1].offset |
                  v.plane[0].bytesPerRow | v.plane[1].bytesPerRow) & 1u)) return false;
    return v.planes == 2 && fits(0, width, height, wide ? 2 : 1) && fits(1, width / 2, height / 2, wide ? 4 : 2) &&
           v.plane[1].offset >= v.plane[0].offset + (height - 1) * v.plane[0].bytesPerRow + uint64_t(width) * (wide ? 2 : 1);
}

} // namespace vtwire
