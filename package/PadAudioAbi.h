/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* OPD2404 extensions to ShengAudioAbi.h for DisplayPort external audio output.
 * Lives in the unused 1024..2047 byte window of the 4 KiB control page so existing
 * ShengAudioControl (0..112), ShengAudioDiag (2048..), and ShengAudioTrace (2560..)
 * remain 100% binary-compatible.
 */
#ifndef PAD_AUDIO_ABI_H
#define PAD_AUDIO_ABI_H
#include "ShengAudioAbi.h"
#include "PadAudioClock.h"

/* Extra memory type & scalar selectors extending ShengAudioAbi.h */
enum {
    PadAudioMemoryDpOutput   = 3,
    PadAudioMemoryHphOutput  = 4,
    PadAudioMemorySpeakerQ28 = 5, /* 65536 frames x 2ch x int32_t Q28 (+18 dB multi-client mix headroom) */
};
enum {
    PadAudioStartDpOutput  = 5,
    PadAudioStopDpOutput   = 6,
    PadAudioStartHphOutput = 7,
    PadAudioStopHphOutput  = 8,
};

/* OPD2404 uses dual-mic stereo capture (AMIC1 + AMIC3 -> ADC1 + ADC2 -> DEC1 + DEC0) */
#define PAD_AUDIO_IN_CHANNELS 2u

/* Extra state bits in ShengAudioControl::state */
enum {
    PadAudioDpReady      = 1u << 4,
    PadAudioDpAvailable  = 1u << 5,
    PadAudioDpRunning    = 1u << 6,
    PadAudioHphReady     = 1u << 7,
    PadAudioHphAvailable = 1u << 8,
    PadAudioHphRunning   = 1u << 9,
};

#define PAD_AUDIO_DP_OFFSET  1024u
#define PAD_AUDIO_HPH_OFFSET 1280u
#define PAD_AUDIO_CLK_OFFSET 1536u
#define PAD_AUDIO_DSP_OFFSET 1728u

/* Perceptual volume floor shared by CoreAudio HAL & kernel DSP (-72..0 dB Apple 17-node curve) */
#define PAD_AUDIO_MIN_DB (-72.0f)

/* CoreAudio HAL clock & disjoint read-lag geometry (native 24 MHz timebase-hz=24000000):
 * - Keep 65536-frame (1.37 s) shared ring buffer for collision-free headroom.
 * - Use 4096-frame (85.3 ms) ZeroTimeStampPeriod at a nominal 500 ticks/frame.
 *   All clients share one Mach timeline. Fresh ADSP observations correct its
 *   phase within 2000 ppm without changing the seed at late attachment.
 * - Latch kernel reads 1440 frames (30.0 ms) behind anchor so steady-state reads run
 *   at [H - 1440 .. H - 960), strictly disjoint from CoreAudio writes at [H + 192 .. H + 1216+). */
#define PAD_AUDIO_SAFETY_OFFSET_FRAMES 192u
#define PAD_AUDIO_OUT_READ_LAG_INIT    1440u
#define PAD_AUDIO_OUT_READ_LAG_STEADY  1440u
#define PAD_AUDIO_OUT_LATENCY_FRAMES   (PAD_AUDIO_OUT_READ_LAG_STEADY + 4u * SHENG_AUDIO_PERIOD_FRAMES)

enum {
    PadAudioClkSpeaker = 0,
    PadAudioClkDp      = 1,
    PadAudioClkHph     = 2,
    PadAudioClkMic     = 3,
    PadAudioClkCount   = 4,
};

typedef struct {
    volatile uint64_t dp_out_frames;
    volatile uint64_t dp_out_written;
    volatile uint64_t dp_out_written_host;
    volatile uint32_t dp_volume_milli;
    volatile uint32_t dp_writes;
    volatile uint32_t dp_mix_peak;
    volatile uint32_t dp_out_late;
    volatile uint32_t dp_name_seq;
    char dp_name[32];
} PadAudioDpState;

typedef struct {
    volatile uint64_t hph_out_frames;
    volatile uint64_t hph_out_written;
    volatile uint64_t hph_out_written_host;
    volatile uint32_t hph_volume_milli;
    volatile uint32_t hph_writes;
    volatile uint32_t hph_mix_peak;
    volatile uint32_t hph_out_late;
    volatile uint32_t hph_name_seq;
    char hph_name[32];
} PadAudioHphState;

/* Shared real-time DSP runtime control & telemetry @ 1728..1776 (unused control-page window) */
typedef struct {
    volatile uint32_t q28_active;     /* 1 once HAL maps PadAudioMemorySpeakerQ28 & writes Q28 stereo */
    volatile uint32_t volume_milli;   /* 0..1000 speaker master scalar (volume applied inside DSP) */
    volatile int32_t  balance_milli;  /* -1000 (full L) .. 0 (center) .. +1000 (full R) */
    volatile uint32_t mute;           /* 0 or 1 speaker mute */
    volatile uint32_t in_gain_milli;  /* 0..1000 mic input scalar (500 = 0 dB, 1000 = +12 dB) */
    volatile uint32_t in_mute;        /* 0 or 1 mic mute */
    volatile uint32_t dsp_preset;     /* kernel -> HAL readback */
    volatile uint32_t dsp_peak_woo;   /* kernel -> HAL readback (0..32767) */
    volatile uint32_t dsp_peak_twt;   /* kernel -> HAL readback (0..32767) */
    volatile uint32_t dsp_cpu_us;     /* kernel -> HAL readback */
    volatile uint32_t reserved[2];
} PadAudioDspControl; /* 48 bytes @ 1728..1776 */

#endif
