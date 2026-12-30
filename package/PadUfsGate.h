// SPDX-License-Identifier: BSD-2-Clause-Patent
// Keeps every user of the UFS controller's registers out while PadUfsRecover.inc resets it. Included before RootCommands.h.
#pragma once
#include "PadUfsReset.h"
#include "PadUfsRetry.h"

// Everybody counts himself in at his own cache line (a command at its slot's), then looks whether the gate is closed. The reset closes the
// gate, then waits for the counters: one of the two always sees the other.
static constexpr unsigned kPadGateShared = kSlots, kPadGateIrq = kSlots + 1;
struct alignas (64) PadUfsGateUse { volatile uint32_t count; };
static PadUfsGateUse gPadGateUse[kSlots + 2];
static volatile bool gPadGateClosed = false, gPadGateIrqOff = false;
static thread_t gPadResetThread = nullptr;
static volatile uint32_t gPadLostMask = 0;   // slots whose command the controller forgot in a reset and whose sender still waits
static PadUfsReset::Unsaved gPadUnsaved;
static uint64_t gPadFlushMark[kSlots] = {};
static volatile uint8_t gSlotFua[kSlots] = {};

// 仅在首次锁存 cache_lost 时记录触发现场，便于定位冷启动残留 UNIT ATTENTION 或异常 SCSI 响应。
struct PadUfsCacheLossDiag {
  volatile uint32_t recorded;
  uint8_t opcode;
  uint8_t rsp0;
  uint8_t rsp6;
  uint8_t rsp7;
  uint8_t senseFmt;
  uint8_t senseKey;
  uint8_t asc;
  uint8_t ascq;
  uint8_t unsavedBefore;
};
static PadUfsCacheLossDiag gPadCacheLossDiag = {};
// 软复位（未拉设备复位引脚）期间记录独占探测槽号，供 IRQ 线程区分链路重建通知与真实芯片复位。
static volatile uint32_t gPadResetProbeSlot = 0xffffffffU;
static volatile bool gPadResetSawAttention = false;
static volatile bool gPadChipVolatileMarker = false;

extern "C" bool padUfsWriteRefused (uint8_t opcode);   // PadUfsMcq.inc
extern "C" bool padUfsFlushed (unsigned slot);
extern "C" bool padUfsIssueWait (unsigned slot);
extern "C" int padUfsRecover (unsigned slot);   // 0 give up, 1 look again, 2 send again, -1 a command of the reset itself

static bool padUfsResetOwner (void)
{
  return __atomic_load_n (&gPadGateClosed, __ATOMIC_RELAXED) && current_thread () == gPadResetThread;
}

// MCQ sees this at CQ drain (IRQ thread), legacy slots when their owner reads the response.
static void padUfsObserveResponse (uint8_t opcode, const uint8_t *rsp, bool fua = false, unsigned slotIdx = 0xffffffffU)
{
  if (PadUfsRetry::cacheGone (rsp, opcode)) {
    const uint32_t probeSlot = __atomic_load_n (&gPadResetProbeSlot, __ATOMIC_ACQUIRE);
    if (probeSlot != 0xffffffffU && slotIdx == probeSlot && opcode == 0x00U) {
      __atomic_store_n (&gPadResetSawAttention, true, __ATOMIC_RELEASE);
      return;
    }
    const bool hadUnsaved = gPadUnsaved.any ();
    gPadUnsaved.lose ();
    if (gPadUnsaved.lost && __atomic_exchange_n (&gPadCacheLossDiag.recorded, 1U, __ATOMIC_ACQ_REL) == 0U) {
      const uint32_t segment = uint32_t (rsp[10]) << 8 | rsp[11];
      const uint32_t length = uint32_t (rsp[32]) << 8 | rsp[33];
      uint8_t fmt = 0, sk = 0, asc = 0, ascq = 0;
      if (segment >= 2 && length <= segment - 2 && length >= 2) {
        const uint8_t *sense = rsp + 34;
        fmt = sense[0] & 0x7f;
        if (fmt == 0x70 && length >= 3) {
          sk = sense[2] & 15;
          if (length >= 13) asc = sense[12];
          if (length >= 14) ascq = sense[13];
        } else if (fmt == 0x72 && length >= 2) {
          sk = sense[1] & 15;
          if (length >= 3) asc = sense[2];
          if (length >= 4) ascq = sense[3];
        }
      }
      gPadCacheLossDiag.opcode = opcode;
      gPadCacheLossDiag.rsp0 = rsp[0];
      gPadCacheLossDiag.rsp6 = rsp[6];
      gPadCacheLossDiag.rsp7 = rsp[7];
      gPadCacheLossDiag.senseFmt = fmt;
      gPadCacheLossDiag.senseKey = sk;
      gPadCacheLossDiag.asc = asc;
      gPadCacheLossDiag.ascq = ascq;
      gPadCacheLossDiag.unsavedBefore = hadUnsaved ? 1U : 0U;
#ifdef KERNEL
      IOLog ("OPD2404 UFS cache_lost: op=%02x rsp=%02x/%02x/%02x fmt=%02x sk=%u asc=%02x/%02x unsaved=%u\n",
             opcode, rsp[0], rsp[6], rsp[7], fmt, sk, asc, ascq, hadUnsaved ? 1U : 0U);
#endif
    }
  } else if (!fua && opcode == 0x2aU && rsp[0] == 0x21 && !rsp[6] && !rsp[7]) gPadUnsaved.wrote ();
}
static bool padUfsGateEnter (unsigned index, const volatile bool *closed)
{
  __atomic_add_fetch (&gPadGateUse[index].count, 1, __ATOMIC_SEQ_CST);
  if (!__atomic_load_n (closed, __ATOMIC_SEQ_CST)) return true;
  __atomic_sub_fetch (&gPadGateUse[index].count, 1, __ATOMIC_SEQ_CST);
  return false;
}
static void padUfsGateLeave (unsigned index) { __atomic_sub_fetch (&gPadGateUse[index].count, 1, __ATOMIC_SEQ_CST); }

// For a look at the registers: not open during a reset, and does not wait.
struct PadUfsRegsGate {
  const unsigned index;
  const bool owner, held, open;
  explicit PadUfsRegsGate (unsigned i) : index (i), owner (padUfsResetOwner ()), held (!owner && padUfsGateEnter (i, &gPadGateClosed)), open (owner || held) {}
  ~PadUfsRegsGate () { if (held) padUfsGateLeave (index); }
};
struct PadUfsIrqGate {
  const bool open;
  PadUfsIrqGate () : open (padUfsGateEnter (kPadGateIrq, &gPadGateIrqOff)) {}
  ~PadUfsIrqGate () { if (open) padUfsGateLeave (kPadGateIrq); }
};
// For a command: waits for the end of a reset.
struct PadUfsIssueGate {
  const unsigned slot;
  const bool owner;
  bool open;
  explicit PadUfsIssueGate (unsigned s) : slot (s), owner (padUfsResetOwner ()), open (owner || padUfsGateEnter (s, &gPadGateClosed) || padUfsIssueWait (s)) {}
  // The controller reports an error: true when a reset has cured it.
  bool recover ()
  {
    if (owner || !open) return false;
    padUfsGateLeave (slot);
    const int result = padUfsRecover (slot);
    open = padUfsGateEnter (slot, &gPadGateClosed) || padUfsIssueWait (slot);
    return open && result > 0;
  }
  ~PadUfsIssueGate () { if (open && !owner) padUfsGateLeave (slot); }
};
