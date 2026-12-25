// SPDX-License-Identifier: BSD-2-Clause-Patent
// Stock caihong keeps wall-time correction outside the PMK8550 RTC. Load the
// per-device calibration injected at install/upgrade time or persisted in
// macos_nvram slot 2, and re-anchor cleanly across PMIC counter resets.
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IODeviceTreeSupport.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/IOLib.h>
#include <kern/thread.h>
#include <libkern/c++/OSData.h>
#include <mach/mach_time.h>
#include <machine/machine_routines.h>
#include <string.h>
#include <sys/errno.h>
#include "BoardClock.h"

extern "C" void armdt_platform_clock_register(int (*)(uint64_t *), void (*)(uint64_t));
extern "C" int get_preemption_level(void);
extern "C" int opd2404_nvram_rtc_io(int write, uint8_t record64[64]) __attribute__((weak_import));

namespace {
constexpr uint32_t kRtcNvramMagic = 0x43545250u; // 'PRTC'
constexpr uint32_t kRtcNvramVersion = 1u;

struct __attribute__((packed)) RtcNvramRecord {
    uint32_t magic;
    uint32_t version;
    uint32_t reference;
    uint32_t offset;
    uint64_t savedUtc;
    uint32_t crc32;
    uint8_t reserved[36];
};
static_assert(sizeof(RtcNvramRecord) == 64, "RtcNvramRecord must be 64 bytes");

br_arbiter arbiter{};
volatile uint32_t *observer;
int rtc = -1;
uint8_t busy;
uint32_t reference = PAD_RTC_REFERENCE, offset = PAD_RTC_OFFSET;
uint64_t floorUtc = (uint64_t(PAD_RTC_REFERENCE) + uint64_t(PAD_RTC_OFFSET) >= BC_EARLIEST &&
                     uint64_t(PAD_RTC_REFERENCE) + uint64_t(PAD_RTC_OFFSET) <= UINT32_MAX)
                        ? (uint64_t(PAD_RTC_REFERENCE) + uint64_t(PAD_RTC_OFFSET))
                        : uint64_t(BC_EARLIEST);
uint32_t firstCounter, firstTime, reads, lastError;
uint32_t dtLoaded, nvramLoaded, nvramUnsupported, syncStarted;
uint32_t pendingSaveSeq, savedSeq;

uint32_t crc32Bytes(const void *data, size_t len)
{
    const auto *p = static_cast<const uint8_t *>(data);
    uint32_t crc = 0xffffffffu;
    for (size_t i = 0; i < len; ++i) {
        crc ^= p[i];
        for (unsigned b = 0; b < 8; ++b)
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
    }
    return ~crc;
}

bool safeThreadContext()
{
    return !ml_at_interrupt_context() && ml_get_interrupts_enabled() && get_preemption_level() == 0;
}

volatile uint32_t *mapWindow(uint64_t base, uint32_t bytes)
{
    auto *memory = IODeviceMemory::withRange(base, bytes);
    auto *mapping = memory ? memory->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
    OSSafeReleaseNULL(memory);
    return mapping ? reinterpret_cast<volatile uint32_t *>(mapping->getVirtualAddress()) : nullptr;
}

int readCounter(uint32_t *value)
{
    if (rtc < 0) {
        if (!arbiter.core) arbiter.core = mapWindow(0xc400000, 0x3000);
        if (!arbiter.cnfg) arbiter.cnfg = mapWindow(0xc42d000, 0x4000);
        if (!arbiter.core || !arbiter.cnfg) return BC_NOT_TRIED;
        const uint32_t version = arbiter.core[0];
        const uint32_t count = arbiter.core[BR_FEATURES / 4] & BR_FEATURES_APIDS_MASK;
        if (version < BR_VERSION_V7_MIN || version >= BR_VERSION_V8_MIN || !count || count > 1024)
            return BC_NOT_TRIED;
        if (!observer) observer = mapWindow(0xc440000, (count * BR_OBS_APID_STRIDE + 0xfff) & ~0xfffu);
        if (!observer) return BC_NOT_TRIED;
        int owner = -1;
        rtc = bc_find(&arbiter, count, BC_RTC_PPID, &owner);
        if (rtc < 0) return BC_NOT_TRIED;
    }
    return bc_counter(observer, &arbiter, rtc, value);
}

bool acquireRtcForSample()
{
    for (unsigned attempt = 0; ; ++attempt) {
        if (!__atomic_test_and_set(&busy, __ATOMIC_ACQUIRE)) return true;
        if (attempt == 5 || !safeThreadContext()) return false;
        IOSleep(1);
    }
}

void reanchorForResetLocked(uint32_t raw, uint64_t minUtc)
{
    uint64_t target = floorUtc;
    if (minUtc > target && minUtc <= UINT32_MAX) target = minUtc;
    const uint64_t curSum = uint64_t(reference) + uint64_t(offset);
    if (curSum >= BC_EARLIEST && curSum <= UINT32_MAX && curSum > target) target = curSum;
    if (target < BC_EARLIEST || target > UINT32_MAX) target = BC_EARLIEST;
    reference = raw;
    offset = target > raw ? uint32_t(target - raw) : 1u;
    floorUtc = uint64_t(reference) + uint64_t(offset);
}

void loadChosenCalibrationOnce()
{
    uint32_t expected = 0;
    if (!safeThreadContext() ||
        !__atomic_compare_exchange_n(&dtLoaded, &expected, 1u, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return;
    uint32_t pair[2]{};
    bool havePair = false;
    if (auto *chosen = IORegistryEntry::fromPath("/chosen", gIODTPlane)) {
        if (auto *prop = OSDynamicCast(OSData, chosen->getProperty("opd2404-rtc-calibration"))) {
            if (prop->getLength() == sizeof(pair)) {
                memcpy(pair, prop->getBytesNoCopy(), sizeof(pair));
                const uint64_t sum = uint64_t(pair[0]) + uint64_t(pair[1]);
                havePair = pair[1] != 0 && sum >= BC_EARLIEST && sum <= UINT32_MAX;
            }
        }
        chosen->release();
    }
    if (!havePair || !acquireRtcForSample()) return;
    if (__atomic_load_n(&pendingSaveSeq, __ATOMIC_ACQUIRE) == 0 &&
        __atomic_load_n(&nvramLoaded, __ATOMIC_ACQUIRE) == 0) {
        reference = pair[0];
        offset = pair[1];
        const uint64_t sum = uint64_t(pair[0]) + uint64_t(pair[1]);
        if (sum > floorUtc) floorUtc = sum;
    }
    __atomic_clear(&busy, __ATOMIC_RELEASE);
}

void rtcSyncThread(void *, wait_result_t)
{
    thread_set_thread_name(current_thread(), "opd2404-rtc-nvram");
    loadChosenCalibrationOnce();

    if (opd2404_nvram_rtc_io) {
        for (unsigned attempt = 0; attempt < 120 && !__atomic_load_n(&nvramLoaded, __ATOMIC_ACQUIRE); ++attempt) {
            uint8_t raw64[64]{};
            const int ioRc = opd2404_nvram_rtc_io(0, raw64);
            if (ioRc == ENOTSUP || ioRc == EINVAL) {
                __atomic_store_n(&nvramUnsupported, 1u, __ATOMIC_RELEASE);
                __atomic_store_n(&nvramLoaded, 2u, __ATOMIC_RELEASE);
                break;
            }
            if (ioRc == 0) {
                RtcNvramRecord rec{};
                memcpy(&rec, raw64, sizeof(rec));
                const uint32_t sumCrc = crc32Bytes(&rec, 24);
                const uint64_t recUtc = uint64_t(rec.reference) + uint64_t(rec.offset);
                if (rec.magic == kRtcNvramMagic && rec.version == kRtcNvramVersion &&
                    rec.crc32 == sumCrc && rec.offset != 0 &&
                    recUtc >= BC_EARLIEST && recUtc <= UINT32_MAX) {
                    if (acquireRtcForSample()) {
                        if (__atomic_load_n(&pendingSaveSeq, __ATOMIC_ACQUIRE) == 0) {
                            uint32_t curRaw = 0;
                            if (!readCounter(&curRaw)) {
                                if (curRaw < rec.reference) {
                                    // PMIC 硬重置使秒计数器归零回退：以已持久化的最近 UTC 重新建立单调起点并回写。
                                    reanchorForResetLocked(curRaw, rec.savedUtc >= recUtc ? rec.savedUtc : recUtc);
                                    __atomic_add_fetch(&pendingSaveSeq, 1u, __ATOMIC_RELEASE);
                                } else if (uint64_t(curRaw) + uint64_t(rec.offset) <= UINT32_MAX) {
                                    reference = rec.reference;
                                    offset = rec.offset;
                                    if (rec.savedUtc > floorUtc && rec.savedUtc <= UINT32_MAX) floorUtc = rec.savedUtc;
                                    if (recUtc > floorUtc) floorUtc = recUtc;
                                }
                            }
                        }
                        __atomic_clear(&busy, __ATOMIC_RELEASE);
                    }
                }
                __atomic_store_n(&nvramLoaded, 1u, __ATOMIC_RELEASE);
                break;
            }
            IOSleep(500);
        }
    }

    if (!opd2404_nvram_rtc_io || __atomic_load_n(&nvramUnsupported, __ATOMIC_ACQUIRE)) {
        thread_terminate(current_thread());
        return;
    }

    for (;;) {
        const uint32_t targetSeq = __atomic_load_n(&pendingSaveSeq, __ATOMIC_ACQUIRE);
        if (targetSeq != savedSeq) {
            uint32_t snapRef = 0, snapOff = 0;
            uint64_t snapUtc = 0;
            if (acquireRtcForSample()) {
                snapRef = reference;
                snapOff = offset;
                uint32_t curRaw = snapRef;
                if (!readCounter(&curRaw) && curRaw >= snapRef)
                    snapUtc = uint64_t(curRaw) + uint64_t(snapOff);
                else
                    snapUtc = uint64_t(snapRef) + uint64_t(snapOff);
                __atomic_clear(&busy, __ATOMIC_RELEASE);
            }
            if (snapOff != 0 && snapUtc >= BC_EARLIEST && snapUtc <= UINT32_MAX) {
                RtcNvramRecord rec{};
                rec.magic = kRtcNvramMagic;
                rec.version = kRtcNvramVersion;
                rec.reference = snapRef;
                rec.offset = snapOff;
                rec.savedUtc = snapUtc;
                rec.crc32 = crc32Bytes(&rec, 24);
                uint8_t raw64[64]{};
                memcpy(raw64, &rec, sizeof(rec));
                const int wRc = opd2404_nvram_rtc_io(1, raw64);
                if (wRc == 0) {
                    savedSeq = targetSeq;
                    continue;
                }
                if (wRc == ENOTSUP || wRc == EINVAL) {
                    __atomic_store_n(&nvramUnsupported, 1u, __ATOMIC_RELEASE);
                    savedSeq = targetSeq;
                    thread_terminate(current_thread());
                    return;
                }
            }
            IOSleep(2000);
            continue;
        }
        assert_wait((event_t)&pendingSaveSeq, THREAD_UNINT);
        if (__atomic_load_n(&pendingSaveSeq, __ATOMIC_ACQUIRE) != savedSeq) {
            clear_wait(current_thread(), THREAD_AWAKENED);
            continue;
        }
        thread_block(THREAD_CONTINUE_NULL);
    }
}

void ensureSyncStarted()
{
    if (__atomic_load_n(&syncStarted, __ATOMIC_ACQUIRE) || !safeThreadContext()) return;
    uint32_t expected = 0;
    if (!__atomic_compare_exchange_n(&syncStarted, &expected, 1u, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return;
    thread_t th = THREAD_NULL;
    if (kernel_thread_start(rtcSyncThread, nullptr, &th) == KERN_SUCCESS)
        thread_deallocate(th);
    else
        __atomic_store_n(&syncStarted, 0u, __ATOMIC_RELEASE);
}

int readTime(uint64_t *seconds)
{
    loadChosenCalibrationOnce();
    ensureSyncStarted();
    if (!seconds || __atomic_test_and_set(&busy, __ATOMIC_ACQUIRE)) return BC_NOT_TRIED;
    uint32_t raw = 0;
    int rc = readCounter(&raw);
    if (!rc) {
        if (raw < reference) {
            reanchorForResetLocked(raw, floorUtc);
            if (!__atomic_load_n(&nvramUnsupported, __ATOMIC_ACQUIRE)) {
                __atomic_add_fetch(&pendingSaveSeq, 1u, __ATOMIC_RELEASE);
                thread_wakeup((event_t)&pendingSaveSeq);
            }
        }
        rc = bc_time(raw, offset, seconds);
    }
    if (!__atomic_fetch_add(&reads, 1, __ATOMIC_RELAXED)) {
        __atomic_store_n(&firstCounter, raw, __ATOMIC_RELAXED);
        __atomic_store_n(&firstTime, rc ? 0 : uint32_t(*seconds), __ATOMIC_RELAXED);
    }
    __atomic_store_n(&lastError, rc, __ATOMIC_RELAXED);
    __atomic_clear(&busy, __ATOMIC_RELEASE);
    return rc;
}

void setTime(uint64_t seconds)
{
    ensureSyncStarted();
    if (__atomic_test_and_set(&busy, __ATOMIC_ACQUIRE)) return;
    uint32_t raw = 0, corrected = 0;
    bool updated = false;
    if (seconds >= BC_EARLIEST && !readCounter(&raw) &&
        !bc_offset(seconds, raw, &corrected)) {
        reference = raw;
        offset = corrected;
        if (seconds <= UINT32_MAX) floorUtc = seconds;
        updated = true;
    }
    __atomic_clear(&busy, __ATOMIC_RELEASE);
    if (updated && !__atomic_load_n(&nvramUnsupported, __ATOMIC_ACQUIRE)) {
        __atomic_add_fetch(&pendingSaveSeq, 1u, __ATOMIC_RELEASE);
        thread_wakeup((event_t)&pendingSaveSeq);
    }
}

struct Registration {
    Registration() { armdt_platform_clock_register(readTime, setTime); }
} registration;
}

extern "C" int opd2404_read_monotonic_rtc(uint64_t sample[2])
{
    if (!acquireRtcForSample()) return EBUSY;
    uint32_t raw = 0;
    const int rc = readCounter(&raw);
    const uint64_t sampledAt = mach_absolute_time();
    __atomic_clear(&busy, __ATOMIC_RELEASE);
    if (rc) return EIO;
    // The PMIC register advances in whole seconds from its last PMIC reset.
    // The UTC correction belongs exclusively to the calendar clock, so any
    // running hardware counter (including after a PMIC hard reset to 0) is a
    // valid monotonic PMU RTC sample.
    sample[0] = uint64_t(raw) * 1000000;
    sample[1] = sampledAt;
    return 0;
}

extern "C" unsigned opd2404_board_clock_report(char *out, size_t room)
{
    int n = snprintf(out, room, "OPD2404 rtc: reads=%u error=%u first_counter=%u first_utc=%u dt=%u nvram=%u saved=%u/%u\n",
        __atomic_load_n(&reads, __ATOMIC_RELAXED), __atomic_load_n(&lastError, __ATOMIC_RELAXED),
        __atomic_load_n(&firstCounter, __ATOMIC_RELAXED), __atomic_load_n(&firstTime, __ATOMIC_RELAXED),
        __atomic_load_n(&dtLoaded, __ATOMIC_RELAXED), __atomic_load_n(&nvramLoaded, __ATOMIC_RELAXED),
        savedSeq, __atomic_load_n(&pendingSaveSeq, __ATOMIC_RELAXED));
    return n > 0 && size_t(n) < room ? unsigned(n) : 0;
}
