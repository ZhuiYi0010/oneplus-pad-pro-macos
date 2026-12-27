/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef PAD_AUDIO_CLOCK_H
#define PAD_AUDIO_CLOCK_H
#include <stdint.h>

#define PAD_AUDIO_ZTS_PERIOD_FRAMES 4096u

/* Shared control page ABI. One entry per output. */
typedef struct {
    volatile uint32_t seq;
    volatile uint32_t active;
    volatile uint64_t seed;
    volatile uint64_t anchor_host;
    volatile uint64_t sample_time;
    volatile uint64_t host_time;
    volatile uint64_t wrap_count;
} PadAudioClockEntry;

/* One indivisible sample/host pair, also used for the last stamp delivered
 * to CoreAudio. Never publish a new host time for an old sample number. */
typedef struct __attribute__((aligned(16))) {
    uint64_t sample;
    uint64_t host;
} PadAudioClkSnapshot;

static inline PadAudioClkSnapshot padAudioDmaStamp(const PadAudioClockEntry *ce,
                                                   uint64_t sessionStart)
{
    const PadAudioClkSnapshot none = {0, 0};
    if (!ce) return none;
    for (unsigned tries = 0; tries < 8; ++tries) {
        const uint32_t seq = __atomic_load_n(&ce->seq, __ATOMIC_ACQUIRE);
        if (seq & 1u) continue;
        const uint32_t active = ce->active;
        const uint64_t anchor = ce->anchor_host;
        const uint64_t wraps = ce->wrap_count;
        const PadAudioClkSnapshot dma = {ce->sample_time, ce->host_time};
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if (seq != __atomic_load_n(&ce->seq, __ATOMIC_RELAXED)) continue;
        if (active && anchor >= sessionStart && dma.host > anchor && dma.sample &&
            dma.sample % PAD_AUDIO_ZTS_PERIOD_FRAMES == 0 &&
            wraps == dma.sample / PAD_AUDIO_ZTS_PERIOD_FRAMES) return dma;
        break;
    }
    return none;
}

/* Host time drives the next complete period even during startup, a lost
 * GLINK completion or a torn shared-page read. A fresh DMA stamp disciplines
 * its phase, within the same 2000 ppm bound as the kernel. A late attachment
 * has its own frame zero, offset from the running HAL timeline. */
static inline PadAudioClkSnapshot padAudioAdvance(PadAudioClkSnapshot last,
                                                  PadAudioClkSnapshot dma,
                                                  uint64_t offset, uint64_t now,
                                                  uint64_t period)
{
    if (!period || now <= last.host) return last;
    const uint64_t periods = (now - last.host) / period;
    if (!periods) return last;
    const uint64_t elapsed = periods * period;
    PadAudioClkSnapshot next = {last.sample + periods * PAD_AUDIO_ZTS_PERIOD_FRAMES,
                                last.host + elapsed};
    if (!dma.host || dma.host > now || now - dma.host >= 2 * period ||
        dma.sample > UINT64_MAX - offset) return next;
    const uint64_t frame = dma.sample + offset;
    const uint64_t distance = frame > next.sample ? frame - next.sample : next.sample - frame;
    if (distance > 2 * PAD_AUDIO_ZTS_PERIOD_FRAMES) return next;
    const uint64_t shift = distance * period / PAD_AUDIO_ZTS_PERIOD_FRAMES;
    if (frame > next.sample ? dma.host < shift : dma.host > UINT64_MAX - shift) return next;
    const uint64_t target = frame > next.sample ? dma.host - shift : dma.host + shift;
    const uint64_t limit = period / 500u;
    if (target < next.host)
        next.host -= next.host - target > limit ? limit : next.host - target;
    else {
        const uint64_t advance = target - next.host > limit ? limit : target - next.host;
        next.host += advance > now - next.host ? now - next.host : advance;
    }
    return next;
}

#endif
