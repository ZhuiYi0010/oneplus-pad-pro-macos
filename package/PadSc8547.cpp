// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 Dual SC8547A Charge-Pump / VOOCPHY I2C Controller (Master SE2 @ 0x988000, Slave SE0 @ 0x980000).
// Matches stock oplus_chg_v2.ko sc8547_voocphy_hw_setting(SETTING_REASON_PDQC) and
// sc8547_slave_hw_setting(SETTING_REASON_PDQC) so PM8550B 9V PD/QC negotiation never trips SC8547A OVP
// or conflicts with VOOCPHY D+/D- lines.
#include <IOKit/IOLib.h>
#include <IOKit/IODeviceMemory.h>
#include <libkern/c++/OSSharedPtr.h>
#include <libkern/libkern.h>
#include <stdint.h>
#include "GeniI2c.h"
#include "PadQupSerialVote.h"
#include "PadChargePolicy.h"
#include "PadBattery.h"
#include "PadSvoocProto.h"
#include "PadWcdUsbss.h"
#include <IOKit/IOService.h>
#include <IOKit/pwr_mgt/RootDomain.h>
#include <kern/thread.h>
#include <kern/sched_prim.h>
#include <kern/sched.h>
#include <mach/mach_time.h>

extern "C" {
void opd2404_cpuidle_latency_hold(uint32_t);
void opd2404_cpuidle_latency_release();
bool opd2404_usb_active(void) __attribute__((weak_import));
bool opd2404_usb_device_enumerated(void) __attribute__((weak_import));
bool opd2404_dp_is_active(void) __attribute__((weak_import));
bool qcom_ucsi_power_source(void) __attribute__((weak_import));
bool qcom_ucsi_connection(uint32_t *, uint32_t *) __attribute__((weak_import));
}

extern "C" int opd2404_charge_limit_pct __attribute__((weak_import));

namespace {

// SM8650 (OPD2404) stock FDT + gcc-pineapple.c constants for QUP I2C Hub SE2 (Master) and SE0 (Slave)
constexpr uint64_t kGcc = 0x00100000ULL;
constexpr uint64_t kTlmm = 0x0f100000ULL;
constexpr uint64_t kSe[2] = { 0x00988000ULL, 0x00980000ULL }; // [0]=Master (SE2), [1]=Slave (SE0)
constexpr uint64_t kSeSize = 0x4000ULL;
constexpr uint8_t kSc8547Addr = 0x6fu;

// GCC_QUPV3_I2C_S_AHB (BIT 7), CORE (BIT 8), S0 (BIT 10, 0x17004/0x17008), S2 (BIT 12, 0x1703c/0x17040)
constexpr uint32_t kGccVoteOff = 0x52008u;
constexpr uint32_t kGccVoteBits = (1u << 7) | (1u << 8) | (1u << 10) | (1u << 12);
constexpr uint32_t kGccRcg[2] = { 0x17040u, 0x17008u };
constexpr uint32_t kGccHalts[4] = { 0x23000u, 0x23004u, 0x1703cu, 0x17004u };

// GENI I2C Hub 400 kHz timing from stock i2c-msm-geni.ko (verified on OPD2404 PadAudio.cpp)
constexpr uint32_t kHubClkCfg = (2u << 4) | 1u;                      // 0x21
constexpr uint32_t kHubSclCounters = (7u << 20) | (10u << 10) | 24u; // 0x00702818

struct Region {
    OSSharedPtr<IOMemoryMap> keep;
    uintptr_t va = 0;
};

struct Sc8547State {
    IOLock *lock = nullptr;
    Region gcc17, gcc23, gccVote;
    Region pins[4];
    Region se[2];
    GeniI2c bus[2];
    bool initialized = false;
    bool ready = false;
    bool workerStarted = false, session = false, pumps = false, latency = false;
    bool giveBack = false, stopFailed = false, routeRequested = false;
    IOPMDriverAssertionID assertion = 0;
    PadSvoocState phy{};
    PadSvoocInputs input{};
    uint64_t derateUntil = 0, gaugeUntil = 0, rxUntil = 0, adcAt = 0, feedAt = 0;
    uint32_t frames = 0, cutoffs = 0, generation = 0;
    bool present[2] = {};
    uint8_t devId[2] = {};
    uint8_t reg04[2] = {};
    uint8_t reg07[2] = {};
    uint8_t reg2b[2] = {};
    uint32_t pdqcCalls = 0;
    uint32_t i2cFail = 0;
    int stage = 0;
    PadChargeLimitState limitState = { false, OPD2404_CHARGE_LIMIT_DEFAULT_PCT };
    PadChargePolicyDecision lastPolicy = {};
    uint8_t activeProtocol = PAD_CHARGE_PROTO_NONE;
    uint8_t lastSessionProtocol = PAD_CHARGE_PROTO_NONE;
    uint32_t activePowerMw = 0;
    uint32_t activeSessionPeakMw = 0;
    uint32_t peakPowerMw = 0;
    uint32_t lastSessionPeakMw = 0;
    int lastSocPct = -1;
    int lastTempDeciC = 250;
};

Sc8547State gSc;

bool mapRegion(uint64_t phys, uint64_t length, Region &region)
{
    IODeviceMemory *memory = IODeviceMemory::withRange(phys, length);
    if (!memory) return false;
    region.keep = OSSharedPtr<IOMemoryMap>(memory->map(kIOMapAnywhere | kIOMapInhibitCache), OSNoRetain);
    memory->release();
    region.va = region.keep ? static_cast<uintptr_t>(region.keep->getVirtualAddress()) : 0;
    return region.va != 0;
}

inline uint32_t rd32(uintptr_t base, uint32_t reg) { return *reinterpret_cast<volatile uint32_t *>(base + reg); }
inline void wr32(uintptr_t base, uint32_t reg, uint32_t value)
{
    *reinterpret_cast<volatile uint32_t *>(base + reg) = value;
    __asm__ volatile("dsb sy" ::: "memory");
}

uint32_t ioRd(void *ctx, uint32_t reg) { return rd32(reinterpret_cast<uintptr_t>(ctx), reg); }
void ioWr(void *ctx, uint32_t reg, uint32_t value)
{
    if (reg == GENI_SE_IRQ_EN) value &= ~GENI_SE_M_IRQ_EN;
    wr32(reinterpret_cast<uintptr_t>(ctx), reg, value);
}

int geniPoll(GeniI2c &g)
{
    for (unsigned attempt = 0; attempt < 2; ++attempt) {
        for (unsigned i = 0; i < (gSc.latency ? 150u : 4000u); ++i) {
            const int r = geni_i2c_poll(&g);
            if (r == GeniDone) return 0;
            if (r == GeniFailed) { ++gSc.i2cFail; return -1; }
            IODelay(10);
        }
        if (geni_i2c_timeout(&g) == GeniDone) return 0;
    }
    ++gSc.i2cFail;
    return -2;
}

bool scReadReg(unsigned idx, uint8_t reg, uint8_t &val)
{
    if (idx >= 2 || !gSc.se[idx].va) return false;
    if (geni_i2c_start_read(&gSc.bus[idx], reg) != 0) { ++gSc.i2cFail; return false; }
    if (geniPoll(gSc.bus[idx]) != 0) return false;
    val = gSc.bus[idx].data;
    return true;
}

bool scWriteReg(unsigned idx, uint8_t reg, uint8_t val)
{
    if (idx >= 2 || !gSc.se[idx].va) return false;
    if (geni_i2c_start_write(&gSc.bus[idx], reg, val) != 0) { ++gSc.i2cFail; return false; }
    return geniPoll(gSc.bus[idx]) == 0;
}

bool setupPins()
{
    // Master SE2: gpio68 (SDA), gpio69 (SCL); Slave SE0: gpio64 (SDA), gpio65 (SCL).
    // Stock FDT: function i2chub0_se{0,2} = mux 1, 2 mA drive (0<<6), internal pull-up (3).
    const unsigned i2cPins[4] = { 68, 69, 64, 65 };
    for (unsigned i = 0; i < 4; ++i) {
        if (!mapRegion(kTlmm + static_cast<uint64_t>(i2cPins[i]) * 0x1000ULL, 0x1000, gSc.pins[i]))
            return false;
        wr32(gSc.pins[i].va, 0, (1u << 2) | 3u);
    }
    return true;
}

bool setupClocks()
{
    if (!mapRegion(kGcc + 0x17000ULL, 0x1000, gSc.gcc17) ||
        !mapRegion(kGcc + 0x23000ULL, 0x1000, gSc.gcc23) ||
        !mapRegion(kGcc + 0x52000ULL, 0x1000, gSc.gccVote))
        return false;

    for (uint32_t rcg : kGccRcg) {
        const uint32_t off = rcg & 0xfffu;
        wr32(gSc.gcc17.va, off + 4u, 0u); // 19.2 MHz BI_TCXO
        wr32(gSc.gcc17.va, off, rd32(gSc.gcc17.va, off) | 1u);
        for (unsigned i = 0; i < 1000 && (rd32(gSc.gcc17.va, off) & 1u); ++i) IODelay(5);
    }

    auto *voteReg = reinterpret_cast<volatile uint32_t *>(gSc.gccVote.va + (kGccVoteOff & 0xfffu));
    if (padUpdateQupSerialVotes(voteReg, kGccVoteBits, kGccVoteBits) == UINT32_MAX) return false;

    bool ok = false;
    for (unsigned i = 0; i < 2000 && !ok; ++i) {
        ok = true;
        for (uint32_t reg : kGccHalts) {
            const uintptr_t page = ((reg >> 12) == 0x23u) ? gSc.gcc23.va : gSc.gcc17.va;
            const uint32_t v = rd32(page, reg & 0xfffu);
            if ((v & (1u << 31)) && !(v & 2u)) ok = false;
        }
        if (!ok) IODelay(10);
    }
    return ok;
}

bool setupBus(unsigned b)
{
    if (!mapRegion(kSe[b], kSeSize, gSc.se[b])) return false;
    const uintptr_t se = gSc.se[b].va;
    const uint32_t proto = (rd32(se, GENI_FW_REVISION) >> 8) & 0xffu;
    if (proto != GENI_PROTO_I2C) return false;

    wr32(se, 0x28u, rd32(se, 0x28u) | 0x7fu);   // GENI_CGC_CTRL
    wr32(se, 0xe30u, rd32(se, 0xe30u) | 0xfu);  // SE_DMA_GENERAL_CFG
    wr32(se, 0x24u, 0x7fu);                     // GENI_OUTPUT_CTRL
    wr32(se, 0x20u, 1u);                        // GENI_FORCE_DEFAULT_REG
    wr32(se, 0xe18u, 0u);                       // SE_GSI_EVENT_EN
    wr32(se, GENI_SE_IRQ_EN, rd32(se, GENI_SE_IRQ_EN) & ~GENI_SE_M_IRQ_EN);
    wr32(se, GENI_CLK_CFG, kHubClkCfg);
    wr32(se, GENI_SCL_COUNTERS, kHubSclCounters);

    const GeniIo io = { ioRd, ioWr, reinterpret_cast<void *>(se) };
    uint32_t cfg = 0;
    return geni_i2c_prepare(&gSc.bus[b], &io, kSc8547Addr, &cfg) == 0;
}

void refreshRegsLocked(unsigned idx)
{
    if (!gSc.present[idx]) return;
    scReadReg(idx, 0x04u, gSc.reg04[idx]);
    scReadReg(idx, 0x07u, gSc.reg07[idx]);
    scReadReg(idx, 0x2bu, gSc.reg2b[idx]);
}

bool applyPdqcLocked()
{
    bool any = false;
    bool safe = true;
    // Master SC8547A (oplus_chg_v2.ko sc8547_voocphy_hw_setting case 5 = SETTING_REASON_PDQC)
    // ovp_reg from OPD2404 stock FDT = 0x36 (12V VAC/VBUS OVP), VOOCPHY off (0x2b = 0x00).
    if (gSc.present[0]) {
        bool ok = scWriteReg(0, 0x00u, 0x2eu) &&
                  scWriteReg(0, 0x04u, 0x36u) &&
                  scWriteReg(0, 0x02u, 0x01u) &&
                  scWriteReg(0, 0x07u, 0x04u) &&
                  scWriteReg(0, 0x09u, 0x10u) &&
                  scWriteReg(0, 0x11u, 0x00u) &&
                  scWriteReg(0, 0x2bu, 0x00u);
        refreshRegsLocked(0);
        safe = safe && ok;
        any = true;
    }
    // Slave SC8547A (oplus_chg_v2.ko sc8547_slave_hw_setting case 5 = SETTING_REASON_PDQC)
    if (gSc.present[1]) {
        bool ok = scWriteReg(1, 0x02u, 0x01u) &&
                  scWriteReg(1, 0x04u, 0x36u) &&
                  scWriteReg(1, 0x07u, 0x05u) &&
                  scWriteReg(1, 0x09u, 0x00u) &&
                  scWriteReg(1, 0x11u, 0x00u) &&
                  scWriteReg(1, 0x2bu, 0x00u);
        refreshRegsLocked(1);
        safe = safe && ok;
        any = true;
    }
    ++gSc.pdqcCalls;
    return any && safe;
}

bool verified(unsigned i, uint8_t reg, uint8_t val);

void initLocked()
{
    if (gSc.initialized) return;
    gSc.initialized = true;
    gSc.stage = 1;
    if (!setupPins()) { gSc.stage = -1; return; }
    gSc.stage = 2;
    if (!setupClocks()) { gSc.stage = -2; return; }
    gSc.stage = 3;

    unsigned found = 0;
    for (unsigned i = 0; i < 2; ++i) {
        if (!setupBus(i)) continue;
        uint8_t id = 0;
        // REG31/32 are predata. Only REG36 identifies SC8547A.
        if (scReadReg(i, 0x36u, id) && id == kSc8547A) {
            gSc.present[i] = true;
            gSc.devId[i] = id;
            refreshRegsLocked(i);
            ++found;
        }
    }
    if (!found) { gSc.stage = -3; return; }
    gSc.ready = true;
    gSc.stage = 4;
    // Boot GiveBack: disable inherited CPs independently before changing any limit.
    for (unsigned i = 0; i < 2; ++i) {
        if (!gSc.present[i]) continue;
        if ((gSc.reg07[i] | gSc.reg2b[i]) & 0x80) gSc.giveBack = true;
        const bool off = verified(i, 7, i ? 5 : 4);
        if (!verified(i, 0x2b, 0) || !off) gSc.stopFailed = true;
    }
    if (!gSc.stopFailed && !applyPdqcLocked()) gSc.stopFailed = true;
    if (gSc.stopFailed) gSc.ready = false;
}


bool portClear()
{
    uint32_t status = 0, generation = 0;
    return &qcom_ucsi_connection && qcom_ucsi_connection(&generation,&status) &&
        padWallSink(status) && generation == gSc.generation &&
        &opd2404_usb_active && !opd2404_usb_active() &&
        &opd2404_usb_device_enumerated && !opd2404_usb_device_enumerated() &&
        &opd2404_dp_is_active && !opd2404_dp_is_active() &&
        &qcom_ucsi_power_source && !qcom_ucsi_power_source();
}

bool verified(unsigned i, uint8_t reg, uint8_t val)
{
    uint8_t rd = 0;
    return scWriteReg(i, reg, val) && scReadReg(i, reg, rd) && rd == val;
}

bool sampleLeg(unsigned i, PadPumpAdc &adc)
{
    auto readPair = [&](uint8_t reg, uint16_t &value) {
        uint8_t hi, lo, check;
        if (!scReadReg(i, reg, hi) || !scReadReg(i, reg+1, lo) ||
            !scReadReg(i, reg, check) || hi != check || (hi & 0xf0)) return false;
        value = padScAdc12(hi,lo);
        return true;
    };
    uint16_t bus, current, cell, die;
    uint8_t status, flags, ctrl, wd;
    if (!scReadReg(i,0x0e,status) || !scReadReg(i,0x0f,flags) || ((status | flags) & 0xf8) ||
        !scReadReg(i,7,ctrl) || ((ctrl & 0x80) != 0) != gSc.pumps ||
        !scReadReg(i,9,wd) || wd != kScWatchdog ||
        !readPair(0x13,current) || !readPair(0x15,bus) || !readPair(0x1b,cell) ||
        !readPair(0x1f,die) || die > 511) return false;
    adc = padScAdc(bus,current,cell,die);
    return true;
}

void giveBackLocked()
{
    // Never let an I2C failure on one leg skip the other leg. Stop feeding
    // both watchdogs first, even when PHY or port restoration fails.
    gSc.session = false;
    gSc.giveBack = true;
    ++gSc.cutoffs;
    padVoocAbort(&gSc.phy);
    bool off = true;
    for (unsigned i = 0; i < 2; ++i) {
        if (!gSc.present[i]) continue;
        if (!verified(i,7,i ? 5 : 4)) off = false;
    }
    gSc.pumps = false;
    if (gSc.present[0]) {
        (void)scWriteReg(0,0x2c,0);
        (void)scWriteReg(0,0x2d,1);
        if (!verified(0,0x2b,0)) off = false;
        (void)scWriteReg(0,0x21,0xc0);
    }
    if (gSc.routeRequested && !opd2404_wcd_route_dpdm(false)) off = false;
    else gSc.routeRequested = false;
    if (off) off = applyPdqcLocked();
    gSc.stopFailed = !off;
    if (gSc.latency) opd2404_cpuidle_latency_release();
    gSc.latency = false;
    if (gSc.assertion) {
        if (auto *root = IOService::getPMRootDomain()) root->releasePMAssertion(gSc.assertion);
        gSc.assertion = 0;
    }
}

bool beginLocked()
{
    uint32_t status = 0;
    if (!&qcom_ucsi_connection || !qcom_ucsi_connection(&gSc.generation,&status) ||
        !padWallSink(status) || !portClear() || !gSc.workerStarted || !gSc.ready ||
        !gSc.present[0] || !gSc.present[1] || gSc.stopFailed) return false;
    auto *root = IOService::getPMRootDomain();
    if (!root) return false;
    gSc.assertion = root->createPMAssertion(kIOPMDriverAssertionCPUBit,
        kIOPMDriverAssertionLevelOn, root, "OPD2404 SUPERVOOC");
    if (!gSc.assertion) return false;
    opd2404_cpuidle_latency_hold(44);
    gSc.latency = true;
    gSc.phy = {};
    gSc.derateUntil = 0;
    for (unsigned i = 0; i < 2; ++i) {
        if (!verified(i,7,i ? 5 : 4) || !verified(i,0,kScVbatOvp) ||
            !verified(i,2,1) || !verified(i,4,0x50) || !verified(i,5,kScIbusOcp) ||
            !verified(i,9,kScWatchdog) || !verified(i,0x12,0) || !verified(i,0x11,0x80)) return false;
    }
    // Prime both ADCs before handing D+/D- to the PHY. The first reply
    // must not wait on two complete I2C telemetry scans.
    IOSleep(10);
    if (!sampleLeg(0,gSc.input.leg[0]) || !sampleLeg(1,gSc.input.leg[1]) ||
        !padVoocCeiling(&gSc.input) || !portClear()) return false;
    gSc.routeRequested = true;
    if (!opd2404_wcd_route_dpdm(true) || !portClear() ||
        !scWriteReg(0,0x21,0x21) || !scWriteReg(0,0x33,0xd1) ||
        !scWriteReg(0,0x31,0) || !scWriteReg(0,0x32,0) ||
        !scWriteReg(0,0x2c,0) || !scWriteReg(0,0x2d,0) ||
        !scWriteReg(0,0x30,0x05) || !scWriteReg(0,0x2b,0x81)) return false;
    gSc.session = true;
    clock_interval_to_deadline(kScFrameTimeoutMs,kMillisecondScale,&gSc.rxUntil);
    clock_interval_to_deadline(20,kMillisecondScale,&gSc.adcAt);
    clock_interval_to_deadline(200,kMillisecondScale,&gSc.feedAt);
    return true;
}

bool serviceLocked()
{
    const uint64_t now = mach_absolute_time();
    if (!portClear() || !opd2404_wcd_pump_owned() || now >= gSc.rxUntil ||
        now >= gSc.gaugeUntil || !gSc.input.wall) return false;
    if (&opd2404_charge_limit_pct &&
        gSc.input.soc >= __atomic_load_n(&opd2404_charge_limit_pct,__ATOMIC_ACQUIRE)) return false;
    uint8_t flags;
    if (!scReadReg(0,0x2f,flags) || (flags & 0x58)) return false;
    // Re-sample both legs for the voltage qualification that can turn
    // the pumps on. Current requests otherwise use the last bounded sample.
    if (now >= gSc.adcAt || ((flags & 2) && gSc.phy.phase == PadVoocAdjust)) {
        if (!sampleLeg(0,gSc.input.leg[0]) || !sampleLeg(1,gSc.input.leg[1])) return false;
        const auto &a = gSc.input;
        const uint8_t cap = padVoocCeiling(&a);
        if (!cap) return false;
        // A lower thermal code must reach the adapter promptly, even when
        // it continues sending voltage queries but stops requesting current.
        if (gSc.phy.code > cap) {
            if (!gSc.derateUntil) clock_interval_to_deadline(100,kMillisecondScale,&gSc.derateUntil);
            if (now >= gSc.derateUntil) return false;
        } else gSc.derateUntil = 0;
        if (gSc.pumps) {
            for (auto &leg : a.leg)
                if (leg.vbus < 2*leg.vbat || leg.vbus > 2*leg.vbat + 800) return false;
            gSc.activePowerMw = padPumpPowerMw(a.leg);
            if (gSc.activeSessionPeakMw < gSc.activePowerMw) gSc.activeSessionPeakMw = gSc.activePowerMw;
            gSc.peakPowerMw = gSc.activeSessionPeakMw;
        }
        clock_interval_to_deadline(40,kMillisecondScale,&gSc.adcAt);
        if (now >= gSc.feedAt) {
            if (!verified(0,9,kScWatchdog) || !verified(1,9,kScWatchdog)) return false;
            clock_interval_to_deadline(200,kMillisecondScale,&gSc.feedAt);
        }
    }
    if (gSc.derateUntil && now >= gSc.derateUntil && gSc.phy.code > padVoocCeiling(&gSc.input))
        return false;
    if (!(flags & 2)) return true;
    uint8_t rx;
    if (!scReadReg(0,0x2e,rx) || !padVoocStep(&gSc.phy,&gSc.input,rx,flags)) return false;
    if (!portClear() || !opd2404_wcd_pump_owned()) return false;
    if (gSc.phy.phase == PadVoocRun && !gSc.pumps) {
        for (auto &leg : gSc.input.leg)
            if (leg.vbus < 2*leg.vbat + 50 || leg.vbus > 2*leg.vbat + 350) return false;
        if (!portClear() || !opd2404_wcd_pump_owned() ||
            !verified(0,7,0x84) || !verified(1,7,0x85)) return false;
        gSc.pumps = true;
    }
    const auto tx = gSc.phy.reply;
    if (!scWriteReg(0,0x2c,uint8_t(tx)) || !scWriteReg(0,0x2d,uint8_t(tx>>8))) return false;
    if (gSc.phy.predata && (!scWriteReg(0,0x31,uint8_t(tx)) || !scWriteReg(0,0x32,uint8_t(tx>>8))))
        return false;
    ++gSc.frames;
    clock_interval_to_deadline(kScFrameTimeoutMs,kMillisecondScale,&gSc.rxUntil);
    return true;
}

void phyWorker(void *, wait_result_t)
{
    thread_set_thread_name(current_thread(), "opd2404-voocphy");
    for (;;) {
        IOLockLock(gSc.lock);
        while (!gSc.session) IOLockSleep(gSc.lock,&gSc.session,THREAD_UNINT);
        if (!serviceLocked()) giveBackLocked();
        if (gSc.session) {
            uint64_t deadline;
            clock_interval_to_deadline(2,kMillisecondScale,&deadline);
            IOLockSleepDeadline(gSc.lock,&gSc.session,deadline,THREAD_UNINT);
        }
        IOLockUnlock(gSc.lock);
    }
}
} // namespace

extern "C" bool opd2404_sc8547_init(void)
{
    if (!gSc.lock) {
        IOLock *l = IOLockAlloc();
        if (!l) return false;
        IOLock *expected = nullptr;
        if (!__atomic_compare_exchange_n(&gSc.lock, &expected, l, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            IOLockFree(l);
        }
    }
    IOLockLock(gSc.lock);
    initLocked();
    const bool ok = gSc.ready;
    if (ok && !gSc.workerStarted && gSc.present[0] && gSc.present[1]) {
        thread_t worker = THREAD_NULL;
        if (kernel_thread_start_priority(phyWorker, nullptr, MAXPRI_KERNEL, &worker) == KERN_SUCCESS) {
            gSc.workerStarted = true;
            thread_deallocate(worker);
        }
    }
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" bool opd2404_sc8547_set_pdqc_config(void)
{
    if (!gSc.lock && !opd2404_sc8547_init()) return false;
    IOLockLock(gSc.lock);
    if (!gSc.initialized) initLocked();
    const bool ok = gSc.ready && !gSc.session && !gSc.stopFailed && applyPdqcLocked();
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" bool opd2404_sc8547_eval_policy(int socPct, int tempDeciC, uint8_t protocol,
                                           uint32_t vbusMv, uint32_t ibusMa)
{
    const int limitPct = (&opd2404_charge_limit_pct != nullptr)
        ? __atomic_load_n(&opd2404_charge_limit_pct, __ATOMIC_ACQUIRE)
        : OPD2404_CHARGE_LIMIT_DEFAULT_PCT;
    IOLock *l = __atomic_load_n(&gSc.lock, __ATOMIC_ACQUIRE);
    if (l) IOLockLock(l);
    const bool dualCpReady = gSc.ready && gSc.present[0] && gSc.present[1];
    gSc.lastSocPct = socPct;
    gSc.lastTempDeciC = tempDeciC;
    gSc.activeProtocol = protocol;
    gSc.lastPolicy = opd2404_charge_policy_evaluate(
        &gSc.limitState, socPct, limitPct, tempDeciC, protocol, vbusMv, dualCpReady);
    const uint32_t curPowerMw = static_cast<uint32_t>((static_cast<uint64_t>(vbusMv) * ibusMa) / 1000ULL);
    gSc.activePowerMw = curPowerMw;
    if (curPowerMw > gSc.activeSessionPeakMw) {
        gSc.activeSessionPeakMw = curPowerMw;
    }
    gSc.peakPowerMw = gSc.activeSessionPeakMw;
    const bool allowCharging = gSc.lastPolicy.allow_charging;
    if (l) IOLockUnlock(l);
    return allowCharging;
}

extern "C" void opd2404_sc8547_on_unplug(int socPct, int tempDeciC)
{
    IOLock *l = __atomic_load_n(&gSc.lock, __ATOMIC_ACQUIRE);
    if (l) IOLockLock(l);
    if (gSc.activeProtocol != PAD_CHARGE_PROTO_NONE || gSc.activeSessionPeakMw > 0u) {
        gSc.lastSessionProtocol = gSc.activeProtocol;
        gSc.lastSessionPeakMw = gSc.activeSessionPeakMw;
    }
    gSc.activeProtocol = PAD_CHARGE_PROTO_NONE;
    gSc.activePowerMw = 0u;
    gSc.activeSessionPeakMw = 0u;
    gSc.peakPowerMw = 0u;
    gSc.lastSocPct = socPct;
    gSc.lastTempDeciC = tempDeciC;
    gSc.lastPolicy.allow_charging = false;
    gSc.lastPolicy.allow_charge_pump = false;
    gSc.lastPolicy.max_current_ma = 0u;
    gSc.lastPolicy.max_power_mw = 0u;
    if (l) IOLockUnlock(l);
}

extern "C" unsigned opd2404_sc8547_policy_report(char *out, size_t room)
{
    if (!out || !room) return 0;
    const int limitPct = (&opd2404_charge_limit_pct != nullptr)
        ? __atomic_load_n(&opd2404_charge_limit_pct, __ATOMIC_ACQUIRE)
        : OPD2404_CHARGE_LIMIT_DEFAULT_PCT;
    IOLock *l = __atomic_load_n(&gSc.lock, __ATOMIC_ACQUIRE);
    if (l) IOLockLock(l);
    const int n = snprintf(out, room,
        "charge_policy: limit=%d%% suspended=%u allow_chg=%u allow_cp=%u tier=%u "
        "proto=%s max_ma=%u max_mw=%u cur_mw=%u peak_mw=%u last_proto=%s last_peak_mw=%u soc=%d temp_dc=%d\n",
        opd2404_charge_limit_clamp(limitPct),
        gSc.lastPolicy.suspended_by_limit ? 1u : 0u,
        gSc.lastPolicy.allow_charging ? 1u : 0u,
        gSc.lastPolicy.allow_charge_pump ? 1u : 0u,
        static_cast<unsigned>(gSc.lastPolicy.thermal_tier),
        opd2404_charge_protocol_name(gSc.activeProtocol),
        gSc.lastPolicy.max_current_ma,
        gSc.lastPolicy.max_power_mw,
        gSc.activePowerMw,
        gSc.peakPowerMw,
        opd2404_charge_protocol_name(gSc.lastSessionProtocol),
        gSc.lastSessionPeakMw,
        gSc.lastSocPct,
        gSc.lastTempDeciC);
    if (l) IOLockUnlock(l);
    return n > 0 && static_cast<size_t>(n) < room ? static_cast<unsigned>(n) : 0;
}

extern "C" unsigned opd2404_sc8547_report(char *out, size_t room)
{
    if (!out || !room) return 0;
    if (!gSc.lock) {
        const int n = snprintf(out, room, "sc8547=uninit");
        return n > 0 && static_cast<size_t>(n) < room ? static_cast<unsigned>(n) : 0;
    }
    IOLockLock(gSc.lock);
    const int n = snprintf(out, room,
        "sc8547: st=%d m=%u(id=0x%02x,r04=0x%02x,r07=0x%02x,r2b=0x%02x) "
        "s=%u(id=0x%02x,r04=0x%02x,r07=0x%02x,r2b=0x%02x) pdqc=%u fail=%u "
        "phy=%u code=%u pumps=%u frames=%u cutoffs=%u off_err=%u",
        gSc.stage,
        gSc.present[0] ? 1u : 0u, gSc.devId[0], gSc.reg04[0], gSc.reg07[0], gSc.reg2b[0],
        gSc.present[1] ? 1u : 0u, gSc.devId[1], gSc.reg04[1], gSc.reg07[1], gSc.reg2b[1],
        gSc.pdqcCalls, gSc.i2cFail, unsigned(gSc.phy.phase), unsigned(gSc.phy.code),
        gSc.pumps ? 1u : 0u, gSc.frames, gSc.cutoffs, gSc.stopFailed ? 1u : 0u);
    IOLockUnlock(gSc.lock);
    return n > 0 && static_cast<size_t>(n) < room ? static_cast<unsigned>(n) : 0;
}

// Serialized with the PHY worker. The GLINK owner alone issues and verifies
// USB ICL commands. No calls into GLINK from the pump lock.
extern "C" bool opd2404_svooc_update(const PadSvoocInputs *in, PadChargerState *out)
{
    if (!gSc.lock) return false;
    IOLockLock(gSc.lock);
    if (!in || !in->wall || !in->fresh || !in->limitOk) {
        if (gSc.session || gSc.stopFailed) giveBackLocked();
    } else if (!gSc.giveBack) {
        PadPumpAdc cached[2] = {gSc.input.leg[0],gSc.input.leg[1]};
        gSc.input = *in;
        gSc.input.leg[0] = cached[0];
        gSc.input.leg[1] = cached[1];
        clock_interval_to_deadline(900,kMillisecondScale,&gSc.gaugeUntil);
        if (!gSc.session && !beginLocked()) giveBackLocked();
        IOLockWakeup(gSc.lock,&gSc.session,false);
    }
    if (out && gSc.pumps && gSc.session) {
        const auto &a = gSc.input.leg;
        out->mode = PadModeSupervooc;
        out->pumpVbusMv = (a[0].vbus + a[1].vbus)/2;
        out->pumpIbusMa = a[0].ibus + a[1].ibus;
        out->pumpPowerMw = padPumpPowerMw(a);
        out->adapterRatedWatts = 67;
    }
    bool active = gSc.session;
    IOLockUnlock(gSc.lock);
    return active;
}

extern "C" bool opd2404_svooc_available()
{
    if (!gSc.lock) return false;
    IOLockLock(gSc.lock);
    const bool ok = gSc.ready && gSc.workerStarted && !gSc.stopFailed &&
                    !gSc.session && !gSc.giveBack && gSc.present[0] && gSc.present[1];
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" bool opd2404_svooc_stopped(bool detached)
{
    if (!gSc.lock) return true;
    IOLockLock(gSc.lock);
    const bool ok = !gSc.session && !gSc.stopFailed;
    if (detached && ok) gSc.giveBack = false;
    IOLockUnlock(gSc.lock);
    return ok;
}

extern "C" void opd2404_svooc_irq()
{
    // PMIC port notification. The worker also checks PHY RX_DONE every
    // 2 ms during negotiation, so a missing notification cannot strand it.
    if (!gSc.lock) return;
    IOLockLock(gSc.lock);
    if (gSc.session) IOLockWakeup(gSc.lock,&gSc.session,false);
    IOLockUnlock(gSc.lock);
}
