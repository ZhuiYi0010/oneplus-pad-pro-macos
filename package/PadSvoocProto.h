// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "PadChargePolicy.h"

enum {
    kCode67W = 61, kSc8547A = 0x67, kScVbatOvp = (4650-3500)/25,
    kScIbusOcp = 0x20 | ((4200-1200)/300), kScWatchdog = 0x13,
    kScMaxLegMa = 4200, kScFrameTimeoutMs = 650
};
typedef struct { uint32_t vbus, ibus, vbat, dieDeciC; } PadPumpAdc;
typedef struct {
    bool wall, fresh, limitOk, dual, fault;
    int soc, tempDeciC;
    uint32_t cellMv;
    PadPumpAdc leg[2];
} PadSvoocInputs;
enum PadSvoocPhase { PadVoocIdle, PadVoocHello, PadVoocModelHi, PadVoocModelLo,
                     PadVoocAdjust, PadVoocRun, PadVoocGiveBack };
typedef struct {
    enum PadSvoocPhase phase;
    uint8_t model, code, adjustments;
    uint16_t reply;
    bool predata;
} PadSvoocState;

static inline uint16_t padScAdc12(uint8_t hi, uint8_t lo) {
    return (uint16_t)(((hi & 15u) << 8) | lo);
}
static inline PadPumpAdc padScAdc(uint16_t bus, uint16_t current, uint16_t cell, uint16_t die) {
    PadPumpAdc a = {bus*375u/100u, (current*1875u+999u)/1000u,
                    (cell*125u+99u)/100u, die*5u};
    return a;
}
static inline uint32_t padPumpPowerMw(const PadPumpAdc *a) {
    return (uint32_t)(((uint64_t)a[0].vbus*a[0].ibus + (uint64_t)a[1].vbus*a[1].ibus)/1000u);
}
static inline bool padVoocAdapter67(uint8_t id) {
    return (id >= 0x2c && id <= 0x2e) || id == 0x6c || id == 0x6d;
}
static inline uint8_t padVoocCeiling(const PadSvoocInputs *p) {
    if (!p || !p->fresh || !p->wall || !p->limitOk || !p->dual || p->fault ||
        p->soc < 0 || p->soc >= 100 || p->cellMv < 3404 ||
        p->cellMv >= opd2404_charge_float_mv(p->tempDeciC)) return 0;
    unsigned code = opd2404_charge_request_code(p->tempDeciC);
    for (unsigned i = 0; i < 2; ++i) {
        const PadPumpAdc *a = &p->leg[i];
        if (a->dieDeciC >= 950 || a->dieDeciC == 0 || a->vbus < 4000 || a->vbus > 11000 ||
            a->vbat >= opd2404_charge_float_mv(p->tempDeciC) || a->vbat < 3300 ||
            a->vbat > p->cellMv + 150 || a->vbat + 150 < p->cellMv) return 0;
        if (a->dieDeciC >= 850 && code > 30) code = 30;
        if (a->ibus > kScMaxLegMa) return 0; // no grace period on an overloaded leg
        if (a->ibus >= 3900 && code > 30) code = 30;
        if (a->vbat >= 4400 && code > 15) code = 15;
    }
    if (p->leg[0].vbus > p->leg[1].vbus + 250 || p->leg[1].vbus > p->leg[0].vbus + 250 ||
        p->leg[0].ibus+p->leg[1].ibus > 6100 || padPumpPowerMw(p->leg) > 67000) return 0;
    return (uint8_t)(code > kCode67W ? (unsigned)kCode67W : code);
}

// PHY transmits bit 0 first. TX[0] goes to 2d, TX[1] to 2c (SMBus word).
static inline uint16_t padVoocReply(unsigned payload) {
    unsigned wire = 1; // reversed SVOOC head 100
    for (unsigned i = 0; i < 7; ++i) wire |= ((payload >> (6-i)) & 1u) << (3+i);
    return (uint16_t)(((wire & 255u)<<8) | (wire >> 8));
}
static inline bool padVoocAbort(PadSvoocState *s) {
    s->phase = PadVoocGiveBack;
    s->code = 0;
    s->reply = padVoocReply(0);
    s->predata = false;
    return false;
}
static inline bool padVoocStep(PadSvoocState *s, const PadSvoocInputs *p, uint8_t rx, uint8_t flags) {
    if (!s) return false;
    uint8_t cap = padVoocCeiling(p);
    if (!cap || (flags & 0x58u) || !(flags & 2u) || s->phase == PadVoocGiveBack)
        return padVoocAbort(s);
    unsigned cmd;
    if ((rx>>5) == 4) cmd = (rx>>1) & 15;
    else if (((rx>>4) & 7) == 4) cmd = rx & 15;
    else return padVoocAbort(s);
    s->predata = false;
    if (s->phase == PadVoocModelHi) {
        s->model = (uint8_t)(cmd<<4);
        s->phase = PadVoocModelLo;
        s->reply = 0x2100;
    } else if (s->phase == PadVoocModelLo) {
        s->model = (uint8_t)((s->model | cmd) & 0x7f);
        if (!padVoocAdapter67(s->model)) return padVoocAbort(s);
        s->phase = PadVoocAdjust;
        s->reply = 0x2100;
    } else if (cmd == 4 && s->phase == PadVoocIdle) {
        s->phase = PadVoocHello;
        s->reply = 0xb901; // parallel-path impedance and allow bit
    } else if (cmd == 5 && s->phase == PadVoocHello) {
        s->phase = PadVoocModelHi;
        s->reply = 0x5100;
    } else if (cmd == 1 && s->phase >= PadVoocAdjust) {
        s->predata = true;
        s->reply = padVoocReply((p->cellMv - 3404u)/10u);
    } else if (cmd == 2 && s->phase == PadVoocAdjust) {
        int delta = (int)p->leg[0].vbus - (int)p->cellMv*2;
        if (++s->adjustments > 80) return padVoocAbort(s);
        if (delta < 100) s->reply = 0x2100;
        else if (delta > 200) s->reply = 0x1100;
        else {
            s->phase = PadVoocRun;
            s->reply = 0x3100;
        }
    } else if (cmd == 3 && s->phase == PadVoocRun) {
        unsigned ramp = s->code ? s->code + 3u : 10u;
        s->code = (uint8_t)(ramp < cap ? ramp : cap);
        s->reply = padVoocReply(s->code);
    } else return padVoocAbort(s);
    return true;
}
