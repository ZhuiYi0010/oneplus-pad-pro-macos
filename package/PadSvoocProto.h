// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "PadChargePolicy.h"

enum {
    kCode67W = 61, kSc8547A = 0x67, kScVbatOvp = (4650-3500)/25,
    kScIbusOcp = 0x20 | ((4200-1200)/300), kScWatchdog = 0x13,
    kScMaxLegMa = 4200, kScFrameTimeoutMs = 650, kScIdentifyMs = 4000, kScMaxBatteryUa = 13500000
};
typedef struct { uint32_t vbus, ibus, vbat, dieDeciC; } PadPumpAdc;
typedef struct {
    bool wall, fresh, limitOk, dual, fault;
    int soc, tempDeciC;
    uint32_t cellMv;
    PadPumpAdc leg[2];
    bool buckReady;
} PadSvoocInputs;
enum PadSvoocPhase { PadVoocIdle, PadVoocHello, PadVoocModelHi, PadVoocModelLo,
                     PadVoocAdjust, PadVoocRun, PadVoocGiveBack };
typedef struct {
    enum PadSvoocPhase phase;
    uint8_t model, code, adjustments;
    uint16_t reply, predata, challenge, echo;
    uint8_t curveRows, echoFrames;
    bool curveSent, checked, buckReady, allowed;
} PadSvoocState;

enum PadVoocFault {
    PadVoocOk, PadVoocPort, PadVoocTimeout, PadVoocGauge, PadVoocLimit,
    PadVoocIo, PadVoocProtection, PadVoocFrame, PadVoocBuck, PadVoocStop, PadVoocArm
};
static inline const char *padVoocFaultName(unsigned fault) {
    static const char *const names[] = {
        "ok", "port", "timeout", "gauge", "limit", "i2c", "protection", "frame", "buck", "stop", "arm"
    };
    return fault < sizeof(names) / sizeof(names[0]) ? names[fault] : "unknown";
}
static inline const char *padVoocPhaseName(unsigned phase) {
    static const char *const names[] = {"idle", "hello", "model-hi", "model-lo", "adjust", "run", "exit"};
    return phase < sizeof(names) / sizeof(names[0]) ? names[phase] : "unknown";
}
static inline bool padVoocIdentified(const PadSvoocState *s) {
    return s->checked && s->curveSent && s->phase == PadVoocAdjust && !s->echoFrames && !s->curveRows;
}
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

// 按线上传输顺序反转十位，低字节先写入 0x2c。
static inline uint16_t padVoocWire(unsigned bits, bool shifted) {
    unsigned raw = 1u | ((bits & 127u) << 3);
    unsigned wire = 0;
    for (unsigned i = 0; i < 10; ++i) wire = (wire << 1) | ((raw >> i) & 1u);
    if (shifted) wire >>= 1;
    return (uint16_t)(((wire & 255u) << 8) | (wire >> 8));
}
static inline unsigned padVoocBits(unsigned value) {
    unsigned bits = 0;
    for (unsigned i = 0; i < 7; ++i) bits = (bits << 1) | ((value >> i) & 1u);
    return bits;
}
// 通信检查分两帧发出，后四帧按高位在前核对回显。
static inline unsigned padVoocCheckBits(uint16_t value, unsigned part) {
    static const uint8_t order[2][7] = {{6,4,14,0,8,12,2}, {3,13,5,9,10,1,11}};
    unsigned bits = 0;
    for (unsigned i = 0; i < 7; ++i) bits |= ((value >> order[part][i]) & 1u) << i;
    return bits;
}
static inline bool padVoocAbort(PadSvoocState *s) {
    s->phase = PadVoocGiveBack;
    s->code = 0;
    s->allowed = false;
    s->reply = padVoocWire(0, false);
    s->predata = false;
    return false;
}
static inline bool padVoocStep(PadSvoocState *s, const PadSvoocInputs *p, uint8_t rx, uint8_t flags) {
    if (!s) return false;
    uint8_t cap = padVoocCeiling(p);
    if (!cap || (flags & 0x58u) || !(flags & 2u) || s->phase == PadVoocGiveBack)
        return padVoocAbort(s);
    bool shifted = false;
    if ((rx >> 5) != 4 && rx != 0xa8) {
        if (((rx >> 4) & 7) != 4) return padVoocAbort(s);
        shifted = true;
    }
    const unsigned cmd = (rx >> (shifted ? 0 : 1)) & 15u;
    unsigned bits = 0;
    s->predata = 0;
    if (s->echoFrames) {
        if (--s->echoFrames == 4) bits = padVoocCheckBits(s->challenge, 1);
        else {
            s->echo = (uint16_t)((s->echo << 4) | cmd);
            if (!s->echoFrames) {
                if ((s->echo & 0xfefeu) != ((s->challenge & 0x7f7fu) << 1)) return padVoocAbort(s);
                s->checked = true;
            }
            bits = 4;
        }
    } else if (s->curveRows) {
        // OPD2404 原机 svooc_batt_sys_curve，每行七位，末行先发。
        static const uint8_t curve[] = {10, 15, 44, 15, 104, 15};
        bits = curve[--s->curveRows];
        if (!s->curveRows) s->curveSent = true;
    } else if (s->phase == PadVoocModelHi) {
        s->model = (uint8_t)(cmd << 4);
        s->phase = PadVoocModelLo;
        bits = 4;
    } else if (s->phase == PadVoocModelLo) {
        s->model = (uint8_t)((s->model | cmd) & 0x7f);
        if (!padVoocAdapter67(s->model)) return padVoocAbort(s);
        s->phase = PadVoocAdjust;
        bits = 4;
    } else if (cmd == 4 && s->phase < PadVoocRun) {
        if (s->phase == PadVoocIdle) s->phase = PadVoocHello;
        s->allowed = padVoocIdentified(s) && s->buckReady;
        bits = s->allowed ? 7 : 6;
        if (s->allowed) s->predata = 0x2002;
    } else if (cmd == 5 && s->phase == PadVoocHello) {
        s->phase = PadVoocModelHi;
        bits = 10;
    } else if (cmd == 12 && s->phase != PadVoocIdle && !s->checked && !s->allowed) {
        s->echoFrames = 5;
        s->echo = 0;
        bits = padVoocCheckBits(s->challenge, 0);
    } else if (cmd == 13 && s->phase != PadVoocIdle && !s->allowed) {
        s->curveRows = 6;
        s->curveSent = false;
        bits = 12;
    } else if (cmd == 1 && s->phase != PadVoocIdle) {
        bits = padVoocBits((p->cellMv - 3404u)/10u);
        s->predata = padVoocWire(bits, shifted);
    } else if (cmd == 2 && s->phase == PadVoocAdjust && s->allowed && s->buckReady) {
        int delta = (int)p->leg[0].vbus - (int)p->leg[0].vbat*2;
        if (++s->adjustments > 80) return padVoocAbort(s);
        if (delta < 100) bits = 4;
        else if (delta > 200) bits = 2;
        else {
            s->phase = PadVoocRun;
            bits = 6;
        }
    } else if (cmd == 3 && s->phase == PadVoocRun && s->allowed && s->buckReady) {
        unsigned ramp = s->code ? s->code + 3u : 10u;
        s->code = (uint8_t)(ramp < cap ? ramp : cap);
        bits = padVoocBits(s->code);
    } else if (cmd != 10 || s->phase == PadVoocIdle) return padVoocAbort(s);
    s->reply = padVoocWire(bits, shifted);
    return true;
}
