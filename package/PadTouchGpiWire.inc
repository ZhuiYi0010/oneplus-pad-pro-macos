// SPDX-License-Identifier: BSD-2-Clause-Patent
// 通过 QUP1 串行引擎 4 的 GENI GPI DMA 通道以 12 MHz 驱动触控芯片。
// 任意初始化拒绝或传输异常均自动切回 GPIO 软件模拟引脚并重试当次传输。
// 启动参数配置 opd2404-touch-gpi=0 可从启动起禁用 GPI DMA 并始终使用 GPIO。
static struct {
    uint32_t mode;                      // 0 未尝试，1 运行中，2 初始化被拒，3 运行期回退
    uint32_t error, hz, failures, longest, starts, loadMs;
    PadGpi::Route route;
} padGpi;

extern "C" void opd2404_touch_step(unsigned, unsigned) __attribute__((weak_import));
// 仅在首次验证传输完成前记录阶段追踪，避免稳态运行时产生额外持久化写开销。
static bool padGpiSteps = true;
static void padGpiStep(unsigned step, unsigned value = 0) { if (padGpiSteps && opd2404_touch_step) opd2404_touch_step(step, value); }

struct PadGpiPort {
    void *channels = nullptr, *serial = nullptr;
    uint8_t *block = nullptr;

    uint32_t gpi(uint32_t reg) { return readRegister(channels, reg); }
    void setGpi(uint32_t reg, uint32_t value) { writeRegister(channels, reg, value); }
    uint32_t se(uint32_t reg) { return readRegister(serial, reg); }
    void setSe(uint32_t reg, uint32_t value) { writeRegister(serial, reg, value); }

    void step(unsigned number, uint32_t value) { padGpiStep(number, value); }

    void clean(size_t at, size_t bytes)
    {
        const uintptr_t first = reinterpret_cast<uintptr_t>(block) + at;
        __asm__ volatile("dsb sy" ::: "memory");
        for (uintptr_t line = first & ~uintptr_t(63); line < first + bytes; line += 64)
            __asm__ volatile("dc civac, %0" :: "r"(line) : "memory");
        __asm__ volatile("dsb sy" ::: "memory");
    }
    void publish(size_t at, size_t bytes) { clean(at, bytes); }
    void fetch(size_t at, size_t bytes) { clean(at, bytes); }

    uint64_t micros()
    {
        uint64_t ns;
        absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
        return ns / 1000;
    }
    void wait(unsigned us) { if (us >= 1000) IOSleep(us / 1000); else IODelay(us); }
};

// 强制常量初始化，避免内核链接期产生全局构造函数依赖。
[[clang::require_constant_initialization]] static PadGpiPort padGpiPort;
[[clang::require_constant_initialization]] static PadGpi::Spi<PadGpiPort> padGpiSpi(padGpiPort);
static PadGpi::Clock padGpiClock;
static uint64_t padGpiPhysical;
static void *padGpiVote;

static bool padGpiClocksOn()
{
    constexpr uint32_t clocks = (0xfu << 18) | (1u << 26);
    auto *vote = reinterpret_cast<volatile uint32_t *>(reinterpret_cast<uintptr_t>(padGpiVote) + 8);
    if ((*vote & clocks) == clocks) return true;
    if (padUpdateQupSerialVotes(vote, clocks, clocks) == UINT32_MAX) return false;
    IODelay(100);
    return (*vote & clocks) == clocks;
}

static bool padGpiStream()
{
    auto window = mapRegion(0x15000000, 0x100000, true);
    if (!window) return false;
    void *regs = base(window);
    PadPlatformGuard guard(PadPlatformResource::AppsSmmu);
    if (!guard) return false;
    return PadGpi::attachStreams([&](uint32_t at) { return readRegister(regs, at); },
        [&](uint32_t at, uint32_t value) { writeRegister(regs, at, value); }, padGpiStep, padGpi.route);
}

static bool padGpiPrepare()
{
    auto vote = mapRegion(0x152000, 0x1000, true);
    auto channels = mapRegion(0xa10000, 0x4000, true);
    auto serial = mapRegion(0xa90000, 0x4000, true);
    auto clock = mapRegion(0x118000, 0x1000);
    if (!vote || !channels || !serial || !clock) return false;
    padGpiVote = base(vote);
    padGpiPort.channels = base(channels);
    padGpiPort.serial = base(serial);
    padGpiStep(10, readRegister(padGpiVote, 8));
    if (!padGpiClocksOn()) return false;
    padGpiStep(11, readRegister(padGpiVote, 8));
    for (unsigned i = 0; readRegister(base(clock), 0x3bc) & (1u << 31); ++i) {
        if (i == 25) return false;
        IOSleep(1);
    }
    padGpiClock = PadGpi::pickClock([&](uint32_t reg) { return readRegister(base(clock), 0x3c8 + reg); }, 12000000);
    padGpi.hz = padGpiClock.hz;
    if (!padGpiClock.hz) return false;
    padGpiStep(12, padGpiClock.hz);
    OSSharedPtr<IOBufferMemoryDescriptor> memory(IOBufferMemoryDescriptor::inTaskWithPhysicalMask(kernel_task,
        IOOptionBits(kIODirectionInOut) | IOOptionBits(kIOMemoryPhysicallyContiguous), PadGpi::kBlock,
        0x0000000FFFFFC000ULL), OSNoRetain);
    if (!memory || memory->prepare(kIODirectionInOut) != kIOReturnSuccess) return false;
    IOByteCount contiguous = 0;
    padGpiPhysical = memory->getPhysicalSegment(0, &contiguous, kIOMemoryMapperNone);
    if (!padGpiPhysical || contiguous < PadGpi::kBlock) return false;
    padGpiPort.block = static_cast<uint8_t *>(memory->getBytesNoCopy());
    padGpiStep(13, uint32_t(padGpiPhysical >> 12));
    if (!padGpiStream()) return false;
    // 永久持有映射与物理内存，供 DMA 引擎全生命周期使用。
    vote.detach();
    channels.detach();
    serial.detach();
    memory.detach();
    return true;
}

// GPIO 48..51 的复用功能 1 对应 QUP1 串行引擎 4，功能 0 为普通 GPIO 引脚。
static void padGpiPins(PadTouchWire &wire, bool engine)
{
    constexpr unsigned order[]{0, 2, 1, 3};
    if (!engine) padTouchPin(wire, 3, true), padTouchPin(wire, 2, false);
    for (unsigned n = 0; n < 4; ++n) {
        const unsigned pin = engine ? order[n] : order[3 - n];
        const uint32_t config = readRegister(wire.pins, pin * 4096);
        writeRegister(wire.pins, pin * 4096, (config & ~(15u << 2)) | (engine ? 1u << 2 : 0));
    }
    IODelay(10);
}

static bool padGpiBegin(PadTouchWire &wire)
{
    padGpi.error = uint32_t(padGpiSpi.start(padGpiPort.block, padGpiPhysical, 4));
    if (padGpi.error) return false;
    ++padGpi.starts;
    padGpiStep(30, padGpi.starts);
    padGpiPins(wire, true);
    padGpiStep(31);
    wire.gpi = true;
    return true;
}

static void padGpiEnd(PadTouchWire &wire, uint32_t mode)
{
    padGpiPins(wire, false);
    padGpiSpi.stop();
    wire.gpi = false;
    __atomic_store_n(&padGpi.mode, mode, __ATOMIC_RELEASE);
}

static bool padGpiTransfer(PadTouchWire &wire, const uint8_t *tx, uint8_t *rx, size_t bytes)
{
    const uint64_t began = padGpiPort.micros();
    padGpi.error = padGpiClocksOn() ? uint32_t(padGpiSpi.transfer(tx, rx, bytes, padGpiClock)) : 100u;
    if (padGpi.error) {
        ++padGpi.failures;
        padGpiEnd(wire, 3);
        return false;
    }
    if (bytes < 256) {
        const uint32_t spent = uint32_t(padGpiPort.micros() - began);
        if (spent > padGpi.longest) padGpi.longest = spent;
    }
    return true;
}

// known 为 GPIO 刚读出的 6 字节芯片身份；仅当 GPI DMA 读回完全一致时方正式接管总线。
static void padGpiEnable(PadTouchWire &wire, nvt_chip &chip, const uint8_t *known)
{
    unsigned wanted = 1;
    PE_parse_boot_argn("opd2404-touch-gpi", &wanted, sizeof(wanted));
    if (!wanted) return;
    __atomic_store_n(&padGpi.mode, 2u, __ATOMIC_RELEASE);
    if (known[3] != 0x32 || known[4] != 0x65 || known[5] != 0x03) { padGpi.error = 101; return; }
    if (!padGpiPrepare()) { padGpi.error = 102; return; }
    if (!padGpiBegin(wire)) return;
    uint8_t seen[6]{};
    const int rc = nvt_read(&chip, 0x1fb104, seen, sizeof(seen));
    padGpiStep(40, uint32_t(rc) << 16 | padGpi.error);
    padGpiSteps = false;
    if (!wire.gpi) return;                                  // 传输失败已自动切回 GPIO
    if (rc || memcmp(seen, known, sizeof(seen))) { padGpi.error = 103; padGpiEnd(wire, 2); return; }
    __atomic_store_n(&padGpi.mode, 1u, __ATOMIC_RELEASE);
}

// 深睡断电导致引擎上下文归零后，若引擎处于干净空闲态则重新启用 GPI DMA。
static void padGpiAgain(PadTouchWire &wire)
{
    if (wire.gpi || padGpi.mode != 3 || padGpi.failures > 3 || !padGpiClocksOn() || !padGpiSpi.idle()) return;
    if (padGpiBegin(wire)) __atomic_store_n(&padGpi.mode, 1u, __ATOMIC_RELEASE);
}

static int padGpiReport(char *text, size_t size)
{
    return snprintf(text, size, " gpi=%u gpi_error=%u gpi_hz=%u gpi_transfers=%u gpi_failures=%u gpi_starts=%u gpi_longest_us=%u "
        "gpi_bank=%u gpi_slots=%u,%u gpi_notices=%u fw_load_ms=%u", __atomic_load_n(&padGpi.mode, __ATOMIC_ACQUIRE), padGpi.error,
        padGpi.hz, padGpiSpi.transfers, padGpi.failures, padGpi.starts, padGpi.longest, padGpi.route.bank, padGpi.route.slot[0], padGpi.route.slot[1],
        padGpiSpi.notices, padGpi.loadMs);
}
