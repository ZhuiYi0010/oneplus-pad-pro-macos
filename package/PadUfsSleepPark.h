// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>
#include <stdbool.h>

// Single boot-core owner after the platform has quiesced secondary CPUs.
// Only an OK or a verified non-snooping identity route can release the disk.
enum PadRouteState { PadRouteCoherent, PadRouteMaintain, PadRouteUnsafe };

// S2CR TYPE and CBNDX are translation state. Losing these cannot be
// compensated with cache maintenance. Any other drift retires the fast path
// for this boot, even after a successful rewrite of the saved word.
static inline enum PadRouteState padParkRoute(bool stream, bool identity,
                                             uint32_t saved, uint32_t prior, uint32_t after) {
    if (!stream || !identity || (saved & 0x30000u) || ((saved ^ after) & 0x300ffu))
        return PadRouteUnsafe;
    return saved == prior && saved == after ? PadRouteCoherent : PadRouteMaintain;
}

enum PadParkStep {
    PadHold, PadDrain, PadSync10, PadEnter, PadGate, PadUngate, PadRoute,
    PadKeys, PadExit, PadNop, PadRestart, PadThaw, PadQuarantine
};
typedef bool (*PadParkAction)(void *, enum PadParkStep);
typedef struct { bool held, asleep, gated, failed; } PadParkState;

static inline bool padParkThaw(PadParkState *s, PadParkAction run, void *ctx, bool ok) {
    if (!ok || !run(ctx, PadThaw)) {
        s->failed = true;
        run(ctx, PadQuarantine);
        return false;
    }
    s->held = false;
    return true;
}
static inline bool padUfsUnpark(PadParkState *s, PadParkAction run, void *ctx) {
    if (!s || !run || s->failed) return false;
    if (!s->held) return true;
    if (s->gated && !run(ctx, PadUngate)) return padParkThaw(s,run,ctx,false);
    s->gated = false;
    if (!run(ctx, PadRoute) || !run(ctx, PadKeys)) return padParkThaw(s,run,ctx,false);
    bool live = (!s->asleep || run(ctx, PadExit)) && run(ctx, PadNop);
    if (!live) live = run(ctx, PadRestart) && run(ctx, PadNop);
    if (live) s->asleep = false;
    return padParkThaw(s,run,ctx,live);
}
static inline bool padUfsPark(PadParkState *s, PadParkAction run, void *ctx) {
    if (!s || !run || s->failed || s->held || !run(ctx, PadHold)) return false;
    s->held = true;
    if (!run(ctx, PadDrain) || !run(ctx, PadSync10)) {
        padParkThaw(s,run,ctx,true);
        return false;
    }
    // A failed UIC may already have changed the link state. Recover and
    // re-probe it even if completion or the last CBCR write was lost.
    s->asleep = true;
    if (!run(ctx, PadEnter)) { padUfsUnpark(s,run,ctx); return false; }
    s->gated = true;
    if (!run(ctx, PadGate)) { padUfsUnpark(s,run,ctx); return false; }
    return true;
}
