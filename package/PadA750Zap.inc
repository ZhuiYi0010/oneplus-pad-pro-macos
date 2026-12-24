// SPDX-License-Identifier: BSD-2-Clause-Patent
#if defined(XNU_PAD_A750_GMU_FIRMWARE)
#include "AdrenoPM4.h"
#include "PadA750ZapSource.h"

extern "C" const uint8_t pad_a750_zap_image[];
extern "C" const uint64_t pad_a750_zap_image_size;

static PadA750GmuBuffer padA750ZapMetadata;
static char padA750ZapReport[310];
static unsigned padA750ZapReady;
static void padStartA750Bo();
#if defined(XNU_PAD_A750_CLIENT_VM)
static void padStartA750ClientVm();
#endif

#if defined(XNU_PAD_A750_GRAPHICS)
#include <kern/sched_prim.h>
#include <kern/thread.h>
extern "C" int get_preemption_level(void);
static uint32_t padGpuIrqReady, padGpuIdleEvent, padGpuIdleSleeps, padGpuIdleTimeouts;
static uint32_t padGpuIdleWaiters, padGpuIdleWakeGeneration;
#endif

static const NativeAdrenoRingClock padA750RingClock{nullptr, [](void *) {
    uint64_t ns;
    absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
    return ns / 1000;
}, [](void *) {
#if defined(XNU_PAD_A750_GRAPHICS)
    if (__atomic_load_n(&padGpuIrqReady, __ATOMIC_ACQUIRE) &&
        ml_get_interrupts_enabled() && !ml_at_interrupt_context() && get_preemption_level() == 0) {
        // The waiter may own the GPU submission lock. Register without it and
        // detect an interrupt between registration and joining the XNU waitq.
        const uint32_t generation = __atomic_load_n(&padGpuIdleWakeGeneration, __ATOMIC_ACQUIRE);
        __atomic_add_fetch(&padGpuIdleWaiters, 1u, __ATOMIC_ACQ_REL);
        if (assert_wait_timeout(event_t(&padGpuIdleEvent), THREAD_UNINT, 1000, NSEC_PER_USEC) == THREAD_WAITING) {
            if (__atomic_load_n(&padGpuIdleWakeGeneration, __ATOMIC_ACQUIRE) != generation) {
                clear_wait(current_thread(), THREAD_AWAKENED);
            } else {
                const auto result = thread_block(THREAD_CONTINUE_NULL);
                __atomic_add_fetch(&padGpuIdleSleeps, 1u, __ATOMIC_RELAXED);
                if (result == THREAD_TIMED_OUT) __atomic_add_fetch(&padGpuIdleTimeouts, 1u, __ATOMIC_RELAXED);
            }
        }
        __atomic_sub_fetch(&padGpuIdleWaiters, 1u, __ATOMIC_ACQ_REL);
        return 0;
    }
#endif
    IODelay(100);
    return 0;
}};

static PadA750ScmResult padA750GpuPasCall(uint32_t command, uint32_t arguments, uint64_t address, uint64_t bytes)
{
    constexpr uint64_t kPasService = 0x42000200; // Standard SMC64, SIP, PIL
    constexpr uint64_t kGpuPasId = 13; // Original KGSL GPU PAS
    return padA750ScmCall(kPasService | command, arguments, kGpuPasId, address, bytes);
}

struct PadA750ZapObservation {
    unsigned phase;
    PadA750ScmResult metadata, memory, authentication;
    uint32_t issued, completed;
};

static IOReturn padStartA750PreemptInit()
{
#if defined(XNU_PAD_A750_CLIENT_VM) && defined(XNU_PAD_A750_GRAPHICS)
    if (!padA750PreemptWanted || !padA750CpRing.preemption())
        return kIOReturnSuccess;
    // Match stock OnePlus gen7_post_start() / Linux a6xx_preempt_start(): prime SQE's
    // NON_SECURE_SAVE_ADDR pseudo-register, KMD postamble address, and initial yield
    // on Ring 0 so the very first switch away from Ring 0 has a valid save target.
    uint32_t words[13 + 4 + 5]{};
    const uint64_t rec = padA750CpRing.recordIova();
    const uint64_t amble = padA750CpRing.fenceIova() + 64u;
    if (AdrenoPM4Type7(0x56, 12, &words[0]) != AdrenoPM4Success ||
        AdrenoPM4Type7(0x55, 3, &words[13]) != AdrenoPM4Success ||
        AdrenoPM4Type7(0x6b, 4, &words[17]) != AdrenoPM4Success)
        return kIOReturnBadArgument;
    // CP_SET_PSEUDO_REG (SMMU_INFO=0, NON_SECURE_SAVE=rec, NON_PRIV_SAVE=0, COUNTER=0)
    words[1] = 0u; words[2] = 0u; words[3] = 0u;
    words[4] = 1u; words[5] = static_cast<uint32_t>(rec); words[6] = static_cast<uint32_t>(rec >> 32);
    words[7] = 3u; words[8] = 0u; words[9] = 0u;
    words[10] = 4u; words[11] = 0u; words[12] = 0u;
    // CP_SET_AMBLE (KMD postamble at fence_iova + 64, 11 dwords, type 3)
    words[14] = static_cast<uint32_t>(amble);
    words[15] = static_cast<uint32_t>(amble >> 32);
    words[16] = 11u | (3u << 20);
    // CP_CONTEXT_SWITCH_YIELD (0, 0, 1, 0)
    words[18] = 0u; words[19] = 0u; words[20] = 1u; words[21] = 0u;
    if (padA750CpRing.submitUnfenced(words, sizeof(words) / sizeof(words[0])))
        return kIOReturnIOError;
    return padA750CpRing.idle(&padA750RingClock, 20000);
#else
    return kIOReturnSuccess;
#endif
}

static inline uint16_t padZapU16(const uint8_t *p)
{
    return static_cast<uint16_t>(p[0]) | (static_cast<uint16_t>(p[1]) << 8);
}

static inline uint32_t padZapU32(const uint8_t *p)
{
    return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
        (static_cast<uint32_t>(p[2]) << 16) | (static_cast<uint32_t>(p[3]) << 24);
}

static IOReturn padLoadA750Zap(PadA750ZapObservation &seen)
{
    const uint8_t *zapImg = nullptr;
    size_t zapSize = 0;
    if (__atomic_load_n(&padA750SmmuGlobalFault, __ATOMIC_ACQUIRE) ||
        __atomic_load_n(&padA750GpuContextFault, __ATOMIC_ACQUIRE) ||
        !padA750ResolveChosenFirmware("opd2404-a750-zap-fw", pad_a750_zap_image, pad_a750_zap_image_size,
            zapImg, zapSize))
        return kIOReturnNotReady;

    // 动态解析小端 ELF32 ZAP MBN 段布局，签名验签直接交由高通 TrustZone PAS 完成以兼容各底包版本。
    static constexpr uint8_t kElf32Le[7] = {0x7f, 'E', 'L', 'F', 1, 1, 1};
    if (zapSize < 52 || memcmp(zapImg, kElf32Le, sizeof(kElf32Le)) != 0)
        return kIOReturnBadArgument;
    const uint32_t phoff = padZapU32(zapImg + 28);
    const uint16_t phentsize = padZapU16(zapImg + 42);
    const uint16_t phnum = padZapU16(zapImg + 44);
    if (phentsize != 32 || phnum < 2 || phnum > 16 ||
        phoff > zapSize || static_cast<size_t>(phentsize) * phnum > zapSize - phoff)
        return kIOReturnBadArgument;

    auto readPh = [&](unsigned idx, uint32_t ph[8]) {
        const uint8_t *base = zapImg + phoff + static_cast<size_t>(idx) * 32u;
        for (unsigned j = 0; j < 8; ++j)
            ph[j] = padZapU32(base + j * 4u);
    };
    uint32_t ph0[8]{};
    readPh(0, ph0);
    if (ph0[0] == 1 || ph0[1] != 0 || ph0[4] < phoff + static_cast<uint32_t>(phentsize) * phnum || ph0[4] > zapSize)
        return kIOReturnBadArgument;

    bool foundHash = false, foundLoad = false;
    uint32_t hashPh[8]{}, loadPh[8]{};
    for (unsigned idx = 1; idx < phnum; ++idx) {
        uint32_t ph[8]{};
        readPh(idx, ph);
        const bool isHash = ((ph[6] >> 24) & 7u) == 2u;
        if (isHash) {
            if (foundHash)
                return kIOReturnBadArgument;
            memcpy(hashPh, ph, sizeof(hashPh));
            foundHash = true;
        } else if (ph[0] == 1 && ph[5] != 0) {
            if (foundLoad)
                return kIOReturnBadArgument;
            memcpy(loadPh, ph, sizeof(loadPh));
            foundLoad = true;
        }
    }
    if (!foundHash || !foundLoad)
        return kIOReturnBadArgument;

    const uint64_t elfHeaderBytes = ph0[4];
    const uint64_t hashOffset = hashPh[1];
    const uint64_t hashBytes = hashPh[4];
    const uint64_t metadataBytes = elfHeaderBytes + hashBytes;
    const uint64_t loadOffset = loadPh[1];
    const uint64_t loadPaddr = loadPh[3];
    const uint64_t loadFileBytes = loadPh[4];
    const uint64_t loadMemBytes = loadPh[5];
    const uint64_t loadEndAligned = (loadPaddr + loadMemBytes + 4095ull) & ~4095ull;
    if (metadataBytes == 0 || metadataBytes > 16384u ||
        hashOffset > zapSize || hashBytes > zapSize - hashOffset ||
        loadOffset > zapSize || loadFileBytes > zapSize - loadOffset ||
        loadFileBytes > loadMemBytes || !(loadPh[6] & (1u << 27)) ||
        (loadPaddr & 4095ull) != 0 || loadEndAligned < loadPaddr)
        return kIOReturnBadArgument;
    const uint64_t relocatedBytes = loadEndAligned - loadPaddr;
    if (relocatedBytes > PAD_ZAP_PHYSICAL_BYTES)
        return kIOReturnBadArgument;

    seen.phase = 1;
    const IOReturn allocated = padAllocateA750GmuBuffer(padA750ZapMetadata, static_cast<size_t>(metadataBytes), true, false);
    if (allocated)
        return allocated;
    auto *metadata = static_cast<uint8_t *>(padA750ZapMetadata.cpu);
    memcpy(metadata, zapImg, static_cast<size_t>(elfHeaderBytes));
    memcpy(metadata + elfHeaderBytes, zapImg + hashOffset, static_cast<size_t>(hashBytes));
    CleanPoC_DcacheRegion_Force(reinterpret_cast<vm_offset_t>(metadata), padA750CpuCapacity(static_cast<size_t>(metadataBytes)));

    seen.phase = 2;
    seen.metadata = padA750GpuPasCall(1, 2 | (2u << 6), padA750ZapMetadata.physical, 0);
    if (seen.metadata.transport || seen.metadata.result)
        return kIOReturnIOError;
    seen.phase = 3;
    seen.memory = padA750GpuPasCall(2, 3, PAD_ZAP_PHYSICAL_BASE, relocatedBytes);
    if (seen.memory.transport || seen.memory.result)
        return kIOReturnIOError;

    seen.phase = 4;
    {
        // The other half of the containing 16 KiB CPU page belongs to IPA.
        // The returned view starts at the unaligned stock ZAP reservation.
        OSSharedPtr<IOMemoryDescriptor> memory(
            IOMemoryDescriptor::withPhysicalAddress(PAD_ZAP_PHYSICAL_BASE, PAD_ZAP_PHYSICAL_BYTES,
                kIODirectionInOut), OSNoRetain);
        OSSharedPtr<IOMemoryMap> mapping(memory ? memory->map(kIOMapWriteCombineCache) : nullptr, OSNoRetain);
        if (!mapping || mapping->getLength() != PAD_ZAP_PHYSICAL_BYTES ||
            (mapping->getVirtualAddress() & (kPadA750CpuPage - 1)) != (PAD_ZAP_PHYSICAL_BASE & (kPadA750CpuPage - 1)))
            return kIOReturnNoResources;
        const auto *source = zapImg + loadOffset;
        auto *region = reinterpret_cast<volatile uint8_t *>(mapping->getVirtualAddress());
        for (size_t offset = 0; offset < loadFileBytes; ++offset)
            region[offset] = source[offset];
        for (size_t offset = static_cast<size_t>(loadFileBytes); offset < loadMemBytes; ++offset)
            region[offset] = 0;
        __asm__ volatile("dsb sy" ::: "memory");
        for (size_t offset = 0; offset < loadFileBytes; ++offset) {
            if (region[offset] != source[offset])
                return kIOReturnIOError;
        }
    }
    seen.phase = 5;
    seen.authentication = padA750GpuPasCall(5, 1, 0, 0);
    if (seen.authentication.transport || seen.authentication.result)
        return kIOReturnIOError;

    seen.phase = 6;
    uint32_t mode[2]{}; // CP_SET_SECURE_MODE follows successful stock PAS authentication.
    uint32_t nop[2]{};
    if (AdrenoPM4Type7(0x66, 1, mode) != AdrenoPM4Success ||
        AdrenoPM4Type7(0x10, 1, nop) != AdrenoPM4Success ||
        padA750CpRing.submitUnfenced(mode, sizeof(mode) / sizeof(mode[0])) ||
        padA750CpRing.submit(nop, sizeof(nop) / sizeof(nop[0]), &seen.issued))
        return kIOReturnIOError;
    if (padA750CpRing.wait(seen.issued, &padA750RingClock, 20000, &seen.completed) != NativeAdrenoRingFenceComplete)
        return kIOReturnTimeout;
    if (const IOReturn preemptInit = padStartA750PreemptInit())
        return preemptInit;
    seen.phase = 7;
    return kIOReturnSuccess;
}

static void padStartA750Zap()
{
    PadA750ZapObservation seen{};
    const auto status = padLoadA750Zap(seen);
    snprintf(padA750ZapReport, sizeof(padA750ZapReport),
        "OPD2404 A750 ZAP: result=%08x phase=%u meta=%lld:%llx memory=%lld:%llx auth=%lld:%llx "
        "fence=%u:%u fsr=%08x\n",
        static_cast<unsigned>(status), seen.phase,
        static_cast<long long>(seen.metadata.transport), static_cast<unsigned long long>(seen.metadata.result),
        static_cast<long long>(seen.memory.transport), static_cast<unsigned long long>(seen.memory.result),
        static_cast<long long>(seen.authentication.transport), static_cast<unsigned long long>(seen.authentication.result),
        seen.issued, seen.completed, __atomic_load_n(&padA750GpuContextFault, __ATOMIC_ACQUIRE));
    __atomic_store_n(&padA750ZapReady, 1, __ATOMIC_RELEASE);
    unsigned commissionBo = 0;
    if (!status && PE_parse_boot_argn("opd2404-a750-bo", &commissionBo, sizeof(commissionBo)) && commissionBo == 1)
        padStartA750Bo();
#if defined(XNU_PAD_A750_CLIENT_VM)
    unsigned clientVm = 0;
    if (!status && PE_parse_boot_argn("opd2404-a750-client-vm", &clientVm, sizeof(clientVm)) && clientVm == 1)
        padStartA750ClientVm();
#endif
}
#endif
