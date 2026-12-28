// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

// SM8650 APSS DRV2. Never fill a hole before a later VCD with a BCM
// from that VCD. Independent ARC commands may occupy those holes.
enum { PadTcsSlots = 16, PadTcsHalf = 2, PadBcmMax = 32, PadArcCount = 5 };
enum PadArcId { PadXo, PadCx, PadMx, PadMmcx, PadEbi };
typedef struct { uint32_t addr, wake; uint8_t vcd; bool keep; } PadSleepVote;
typedef struct {
    PadSleepVote bcm[PadBcmMax], arc[PadArcCount];
    unsigned count;
} PadSleepCatalog;
typedef struct { uint32_t addr, data; } PadTcsCommand;
typedef struct { PadTcsCommand cmd[PadTcsSlots]; unsigned used; } PadSleepTcs;
typedef struct { PadSleepTcs sleep[PadTcsHalf], wake[PadTcsHalf]; } PadSleepPlan;

static inline uint16_t padDb16(const uint8_t *p) {
    return (uint16_t)(p[0] | ((uint16_t)p[1] << 8));
}
static inline uint32_t padDb32(const uint8_t *p) {
    return padDb16(p) | ((uint32_t)padDb16(p + 2) << 16);
}
static inline int padDbName(const uint8_t *id, const char names[][9], unsigned n) {
    for (unsigned i = 0; i < n; ++i)
        if (memcmp(id, names[i], 8) == 0) return (int)i;
    return -1;
}
static inline bool padSleepCatalog(const uint8_t *db, size_t len, PadSleepCatalog *out) {
    // Only HLOS interconnect resources. Do not withdraw a remote DRV's votes.
    static const char bcm[][9] = {
        "MC0","SH0","CN0","SN0","QP0","ACV","CE0","CO0","LP0","MM0","MM1",
        "QUP0","QUP1","QUP2","SH1","SN2","SN3","SN4"
    };
    static const char arc[][9] = {"xo.lvl","cx.lvl","mx.lvl","mmcx.lvl","ebi.lvl"};
    if (!out || !db || len < 144 || padDb32(db + 4) != 0x0c0330dbu) return false;
    memset(out, 0, sizeof(*out));
    for (unsigned s = 0; s < 8; ++s) {
        const uint8_t *h = db + 8 + 16*s;
        unsigned slave = padDb16(h), n = padDb16(h + 6);
        if (slave != 3 && slave != 5) continue;
        size_t head = 144u + padDb16(h + 2), data = 144u + padDb16(h + 4);
        if (head > len || data > len || n > (len - head)/24u) return false;
        for (unsigned i = 0; i < n; ++i) {
            const uint8_t *e = db + head + 24*i;
            int id = slave == 5 ? padDbName(e, bcm, sizeof(bcm)/sizeof(bcm[0])) : padDbName(e, arc, PadArcCount);
            if (id < 0) continue;
            uint32_t a = padDb32(e + 16);
            size_t at = data + padDb16(e + 22), bytes = padDb16(e + 20);
            if ((a >> 16) != slave || (a & 3) || at > len || bytes > len - at) return false;
            if (slave == 3) {
                if (out->arc[id].addr) return false;
                out->arc[id].addr = a;
                continue;
            }
            if (bytes != 8 || out->count >= PadBcmMax) return false;
            for (unsigned j = 0; j < out->count; ++j)
                if (out->bcm[j].addr == a) return false;
            PadSleepVote v = {a, 0, db[at + 6], id < 5};
            unsigned j = out->count++;
            while (j && out->bcm[j-1].vcd > v.vcd) {
                out->bcm[j] = out->bcm[j-1];
                --j;
            }
            out->bcm[j] = v;
        }
    }
    return out->count && out->arc[PadXo].addr && out->arc[PadCx].addr;
}

static inline bool padPackTcs(const PadSleepCatalog *c, bool wake, bool collapsed, PadSleepTcs *t) {
    unsigned bank = 0;
    for (unsigned i = 0; i < c->count;) {
        unsigned end = i, n = 0;
        if (i && c->bcm[i-1].vcd > c->bcm[i].vcd) return false;
        while (end < c->count && c->bcm[end].vcd == c->bcm[i].vcd) {
            if (!wake || c->bcm[end].keep) ++n;
            ++end;
        }
        if (n > PadTcsSlots) return false;
        if (t[bank].used + n > PadTcsSlots && ++bank >= PadTcsHalf) return false;
        for (; i < end; ++i) {
            const PadSleepVote *v = &c->bcm[i];
            if (wake && !v->keep) continue;
            if (!v->addr) return false;
            PadTcsCommand *cmd = &t[bank].cmd[t[bank].used++];
            cmd->addr = v->addr;
            // Zero bandwidth has VALID clear. Only the last command commits the VCD.
            cmd->data = wake ? ((v->wake & 0x0fffffffu) ? (v->wake & 0x0fffffffu) : 0x4001u) | (1u<<29) : 0;
            if (--n == 0) cmd->data |= 1u<<30;
        }
    }
    for (unsigned i = 0; i < PadArcCount; ++i) {
        if (!c->arc[i].addr || (i == PadMmcx && !collapsed)) continue;
        unsigned b = t[0].used == PadTcsSlots ? 1 : 0;
        if (t[b].used == PadTcsSlots) return false;
        PadTcsCommand *cmd = &t[b].cmd[t[b].used++];
        cmd->addr = c->arc[i].addr;
        cmd->data = wake ? (i == PadXo ? 3u : c->arc[i].wake) : 0;
    }
    return true;
}
static inline bool padSleepPlan(const PadSleepCatalog *c, bool collapsed, PadSleepPlan *plan) {
    if (!c || !plan || c->count > PadBcmMax) return false;
    memset(plan, 0, sizeof(*plan));
    return padPackTcs(c, false, collapsed, plan->sleep) && padPackTcs(c, true, collapsed, plan->wake);
}
