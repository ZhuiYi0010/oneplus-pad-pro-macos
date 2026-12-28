// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 IOKit audio service (ShengAudio ABI compatible) for macOS CoreAudio HAL plug-in.
#include <IOKit/IOService.h>
#include <IOKit/IOUserClient.h>
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOLib.h>
#include <kern/clock.h>
#include <sys/kauth.h>
#include "PadAudioAbi.h"

extern "C" IOBufferMemoryDescriptor *opd2404_audio_memory(uint32_t type);
extern "C" int opd2404_audio_request(uint32_t selector);
extern "C" void opd2404_audio_session_released(void);

extern "C" {
volatile int32_t opd2404_audio_service_stats[8];
volatile uint64_t opd2404_audio_clock_stats[4];
}

static volatile uint32_t gActiveAudioClient = 0;

// Updates CoreAudio's cached 24 MHz host clock constant in a caller-writable mapping
// to match SM8650's ARM generic timer frequency using locked writable memory descriptors.
static IOReturn setHostClock(task_t task, uint64_t address)
{
    constexpr uint64_t kApple24Mhz = 0x4176e36000000000ULL; // 24000000.0
    opd2404_audio_clock_stats[1] = address;
    opd2404_audio_clock_stats[2] = 0;
    opd2404_audio_clock_stats[3] = 0;
    opd2404_audio_clock_stats[0] = 1;
    if (!task || (address & 7u) || address < 0x180000000ULL || address >= 0x400000000ULL)
        return kIOReturnBadArgument;
    IOMemoryDescriptor *memory = IOMemoryDescriptor::withAddressRange(
        address, sizeof(uint64_t), kIODirectionInOut, task);
    if (!memory) return kIOReturnNoMemory;
    opd2404_audio_clock_stats[0] = 2;
    IOReturn r = memory->prepare(kIODirectionInOut);
    if (r != kIOReturnSuccess) {
        memory->release();
        return r;
    }
    uint64_t seen = 0;
    opd2404_audio_clock_stats[0] = 3;
    if (memory->readBytes(0, &seen, sizeof(seen)) != sizeof(seen)) {
        memory->complete(kIODirectionInOut);
        memory->release();
        return kIOReturnNotReadable;
    }
    opd2404_audio_clock_stats[3] = seen;
    opd2404_audio_clock_stats[0] = 4;
    mach_timebase_info_data_t tb{};
    clock_timebase_info(&tb);
    if (!tb.numer || !tb.denom) {
        memory->complete(kIODirectionInOut);
        memory->release();
        return kIOReturnInternalError;
    }
    const uint64_t hz = 1000000000ULL * tb.denom / tb.numer;
    if (!hz) {
        memory->complete(kIODirectionInOut);
        memory->release();
        return kIOReturnInternalError;
    }
    const unsigned top = 63 - static_cast<unsigned>(__builtin_clzll(hz));
    const uint64_t bits = (static_cast<uint64_t>(1023 + top) << 52) |
                          ((hz << (52 - top)) & ((1ULL << 52) - 1));
    r = kIOReturnUnsupported;
    if (seen == kApple24Mhz || seen == bits) {
        opd2404_audio_clock_stats[0] = 5;
        if (memory->writeBytes(0, &bits, sizeof(bits)) == sizeof(bits)) {
            __asm__ volatile("dsb sy" ::: "memory");
            opd2404_audio_clock_stats[0] = 0;
            r = kIOReturnSuccess;
        } else {
            r = kIOReturnNotWritable;
        }
    }
    memory->complete(kIODirectionInOut);
    memory->release();
    return r;
}

class ShengAudio : public IOService {
    OSDeclareDefaultStructors(ShengAudio)
public:
    bool startAudio() {
        setProperty("NativeSandboxGrantProcess",
                    "coreaudiod,com.apple.audio.DriverHelper,com.apple.audio.Core-Audio-Driver-Service.helper");
        setProperty("IOUserClientClass", "ShengAudioUserClient");
        registerService();
        return true;
    }
};
OSDefineMetaClassAndStructors(ShengAudio, IOService)

class ShengAudioUserClient : public IOUserClient {
    OSDeclareDefaultStructors(ShengAudioUserClient)
    task_t owner = nullptr;
    bool ownsSession = false;
    uint32_t activeStreams = 0;

    static bool callerAuthorized(void *security) {
        if (clientHasPrivilege(security, kIOClientPrivilegeAdministrator) == kIOReturnSuccess)
            return true;
        // macOS coreaudiod and audio driver helpers run under reserved _coreaudiod UID 202.
        constexpr uid_t kCoreAudioUid = 202u;
        return kauth_cred_getuid(kauth_cred_get()) == kCoreAudioUid;
    }

    void releaseSession() {
        if (!ownsSession) return;
        ownsSession = false;
        const uint32_t owned = __atomic_exchange_n(&activeStreams, 0u, __ATOMIC_ACQ_REL);
        if (owned & ShengAudioOutputRunning) opd2404_audio_request(ShengAudioStopOutput);
        if (owned & ShengAudioInputRunning)  opd2404_audio_request(ShengAudioStopInput);
        if (owned & PadAudioDpRunning)       opd2404_audio_request(PadAudioStopDpOutput);
        if (owned & PadAudioHphRunning)      opd2404_audio_request(PadAudioStopHphOutput);
        opd2404_audio_session_released();
        __atomic_store_n(&gActiveAudioClient, 0u, __ATOMIC_RELEASE);
    }

public:
    bool initWithTask(task_t task, void *security, UInt32 type, OSDictionary *properties) override {
        if (!task || !callerAuthorized(security)) return false;
        if (!IOUserClient::initWithTask(task, security, type, properties)) return false;
        owner = task;
        return true;
    }
    bool start(IOService *provider) override {
        if (!OSDynamicCast(ShengAudio, provider) || !IOUserClient::start(provider)) return false;
        uint32_t expected = 0u;
        if (!__atomic_compare_exchange_n(&gActiveAudioClient, &expected, 1u, false,
                                         __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            IOUserClient::stop(provider);
            return false;
        }
        ownsSession = true;
        opd2404_audio_service_stats[1] = opd2404_audio_service_stats[1] + 1;
        return true;
    }
    void stop(IOService *provider) override {
        releaseSession();
        IOUserClient::stop(provider);
    }
    IOReturn clientClose() override {
        releaseSession();
        opd2404_audio_service_stats[2] = opd2404_audio_service_stats[2] + 1;
        terminate();
        return kIOReturnSuccess;
    }
    IOReturn clientMemoryForType(UInt32 type, IOOptionBits *options, IOMemoryDescriptor **memory) override {
        if (!options || !memory) return kIOReturnBadArgument;
        IOBufferMemoryDescriptor *m = opd2404_audio_memory(type);
        if (!m) return kIOReturnBadArgument;
        *options = 0;
        *memory = m;
        opd2404_audio_service_stats[5] = opd2404_audio_service_stats[5] + 1;
        return kIOReturnSuccess;
    }
    IOReturn externalMethod(uint32_t selector, IOExternalMethodArguments *args,
                            IOExternalMethodDispatch *, OSObject *, void *) override {
        if (!args) return kIOReturnBadArgument;
        if (selector == ShengAudioSetHostClock && args->scalarInputCount == 1 &&
            args->scalarInput && !args->structureInputSize)
            return setHostClock(owner, args->scalarInput[0]);
        if (selector > PadAudioStopHphOutput || args->scalarInputCount || args->structureInputSize)
            return kIOReturnBadArgument;
        opd2404_audio_service_stats[3] = opd2404_audio_service_stats[3] + 1;
        if (opd2404_audio_request(selector)) {
            opd2404_audio_service_stats[4] = opd2404_audio_service_stats[4] + 1;
            return kIOReturnNotReady;
        }
        switch (selector) {
        case ShengAudioStartOutput:  __atomic_or_fetch(&activeStreams, ShengAudioOutputRunning, __ATOMIC_ACQ_REL); break;
        case ShengAudioStopOutput:   __atomic_and_fetch(&activeStreams, ~ShengAudioOutputRunning, __ATOMIC_ACQ_REL); break;
        case ShengAudioStartInput:   __atomic_or_fetch(&activeStreams, ShengAudioInputRunning, __ATOMIC_ACQ_REL); break;
        case ShengAudioStopInput:    __atomic_and_fetch(&activeStreams, ~ShengAudioInputRunning, __ATOMIC_ACQ_REL); break;
        case PadAudioStartDpOutput:  __atomic_or_fetch(&activeStreams, PadAudioDpRunning, __ATOMIC_ACQ_REL); break;
        case PadAudioStopDpOutput:   __atomic_and_fetch(&activeStreams, ~PadAudioDpRunning, __ATOMIC_ACQ_REL); break;
        case PadAudioStartHphOutput: __atomic_or_fetch(&activeStreams, PadAudioHphRunning, __ATOMIC_ACQ_REL); break;
        case PadAudioStopHphOutput:  __atomic_and_fetch(&activeStreams, ~PadAudioHphRunning, __ATOMIC_ACQ_REL); break;
        default: break;
        }
        return kIOReturnSuccess;
    }
};
OSDefineMetaClassAndStructors(ShengAudioUserClient, IOUserClient)

extern "C" void opd2404_audio_service_start(void)
{
    ShengAudio *audio = OSTypeAlloc(ShengAudio);
    if (!audio || !audio->init() || !audio->attach(IOService::getPlatform())) {
        if (audio) audio->release();
        opd2404_audio_service_stats[0] = -1;
        return;
    }
    if (!audio->start(IOService::getPlatform()) || !audio->startAudio()) {
        opd2404_audio_service_stats[0] = -2;
        audio->detach(IOService::getPlatform());
        audio->release();
        return;
    }
    opd2404_audio_service_stats[0] = 1;
    audio->release();
}
