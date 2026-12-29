// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

class IOMemoryDescriptor;
namespace pad_dpu {
struct UbwcEntry {
    uint64_t physical;
    IOMemoryDescriptor *compDesc;
    uint32_t totalBytes, pixelOffset, pixelPitch, flagPitch, users;
};

// One flag byte per 16x4 BGRA block. Both pitches are programmed in
// 16-bit fields. Do bounds checks on the far edge of the actual crop.
inline bool ubwcCovers(uint32_t bytes, uint32_t offset, uint32_t pitch, uint32_t flags,
                      uint64_t right, uint64_t bottom) {
    return bytes<=(64u<<20) && offset>=4096 && offset<bytes && !(offset&4095u) &&
           pitch && pitch<=0xffff && !(pitch&255u) && flags && flags<=0xffff && !(flags&63u) &&
           right && bottom && right<=pitch/4 && bottom<=(bytes-offset)/pitch &&
           (right+15)/16<=flags && (bottom+3)/4<=offset/flags;
}

enum class Registration { Rejected, Added, Shared };
// The owner keeps a layout alive until BO_FREE. Dropping the least
// recently registered entry would silently reinterpret compressed data
// as linear on its next flip. A full table refuses the new association.
template<unsigned N>
Registration registerUbwc(UbwcEntry (&entries)[N], const UbwcEntry &incoming) {
    if (!incoming.physical || (incoming.physical&4095u) ||
        !ubwcCovers(incoming.totalBytes,incoming.pixelOffset,incoming.pixelPitch,incoming.flagPitch,
                   incoming.pixelPitch/4,1)) return Registration::Rejected;
    UbwcEntry *empty=nullptr;
    for (auto &entry:entries) {
        if (!entry.physical) {
            if (!empty) empty=&entry;
            continue;
        }
        if (entry.physical!=incoming.physical) {
            if (incoming.compDesc && entry.compDesc==incoming.compDesc) return Registration::Rejected;
            continue;
        }
        if (entry.compDesc!=incoming.compDesc || entry.totalBytes!=incoming.totalBytes ||
            entry.pixelOffset!=incoming.pixelOffset || entry.pixelPitch!=incoming.pixelPitch ||
            entry.flagPitch!=incoming.flagPitch || entry.users==UINT32_MAX) return Registration::Rejected;
        // A companion is released by its own unique descriptor. Direct
        // registrations are released independently by each importing BO.
        if (!entry.compDesc) ++entry.users;
        return Registration::Shared;
    }
    if (!empty) return Registration::Rejected;
    *empty=incoming;
    empty->users=1;
    return Registration::Added;
}

template<unsigned N>
bool releaseDirect(UbwcEntry (&entries)[N], uint64_t physical) {
    for (auto &entry:entries) {
        if (entry.physical!=physical || entry.compDesc || !entry.users) continue;
        if (!--entry.users) {
            entry={};
            return true;
        }
        return false;
    }
    return false;
}

enum class AnchorClear { None, Direct, Companion };

// 按锚点物理页清理条目：companion 直接清空并返回旧描述符供调用方在锁外释放，
// direct 按引用计数递减，归零时清空。
template<unsigned N>
AnchorClear clearByAnchor(UbwcEntry (&entries)[N], uint64_t physical,
                          IOMemoryDescriptor **outDetachedComp = nullptr) {
    if (outDetachedComp) *outDetachedComp = nullptr;
    if (!physical) return AnchorClear::None;
    for (auto &entry:entries) {
        if (entry.physical!=physical) continue;
        if (entry.compDesc) {
            if (outDetachedComp) *outDetachedComp = entry.compDesc;
            entry = {};
            return AnchorClear::Companion;
        }
        if (entry.users) {
            if (!--entry.users) {
                entry = {};
                return AnchorClear::Direct;
            }
        }
        return AnchorClear::None;
    }
    return AnchorClear::None;
}

// 当同一锚点物理页被新的线性或 companion IOSurface 复用时，摘除陈旧的 companion 条目
// 并返回其描述符（供调用方在锁外 complete + release），避免花块与 128 槽位表耗尽。
template<unsigned N>
IOMemoryDescriptor *detachStaleCompanion(UbwcEntry (&entries)[N], uint64_t physical,
                                         const IOMemoryDescriptor *incomingComp) {
    if (!physical) return nullptr;
    for (auto &entry:entries) {
        if (entry.physical!=physical || !entry.compDesc || entry.compDesc==incomingComp) continue;
        IOMemoryDescriptor *stale = entry.compDesc;
        entry = {};
        return stale;
    }
    return nullptr;
}
} // namespace pad_dpu
