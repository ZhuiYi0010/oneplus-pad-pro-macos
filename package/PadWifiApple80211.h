// SPDX-License-Identifier: BSD-2-Clause-Patent
// macOS 27.3 (26C62) Apple80211 protocol helpers shared by WifiNet.cpp and host unit tests.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#ifndef EINVAL
#define EINVAL 22
#endif

// 27.3 IO80211 / airportd requires a 23-byte capability bitmap:
//   - bit 1:  TKIP group cipher gate in Apple80211Associate2 (mixed WPA2/WPA3 or WPA/WPA2 APs)
//   - bit 2:  AES
//   - bit 3:  AES-CCM
//   - bit 6:  power management
//   - bit 9:  short slot
//   - bit 10: short preamble
//   - bit 13: WPA fallback gate
//   - bit 14: WPA2 / RSN gate
//   - bit 17: WME / QoS
//   - bit 19/20: short GI 20/40 MHz
//   - bit 22: SCAN_REQ_MULTIPLE (named / hidden network scan)
//   - bit 29: dual-band 2.4 GHz + 5 GHz
//   - bit 32: AWDL when awdl0 is available (NAN bit 72 stays clear)
//   - bit 46: asynchronous SCAN_DONE event (10)
//   - bit 48/49: MFP and MFP_REQUIRED / PMF (802.11w management frame protection)
//   - bit 75/76: WPA3-SAE Personal and SAE_H2E
#define OPD2404_WIFI_CAPS_BYTES 23u

// Maximum duration (ms) for the boot-ON power guard before automatic unlock if the
// userland desktop handoff daemon has not armed explicit control yet.
#define OPD2404_WIFI_BOOT_GUARD_MS 45000ULL

static inline void opd2404_wifi_caps_fill(uint8_t caps[OPD2404_WIFI_CAPS_BYTES])
{
    static const uint8_t bits[] = {
        1, 2, 3, 6, 9, 10, 13, 14, 17, 19, 20, 22, 29, 46, 48, 49, 75, 76
    };
    memset(caps, 0, OPD2404_WIFI_CAPS_BYTES);
    for (size_t i = 0; i < sizeof(bits); ++i) {
        caps[bits[i] / 8u] |= (uint8_t)(1u << (bits[i] % 8u));
    }
}

static inline void opd2404_wifi_caps_fill_awdl(uint8_t caps[OPD2404_WIFI_CAPS_BYTES], bool awdl)
{
    opd2404_wifi_caps_fill(caps);
    if (awdl) caps[32u / 8u] |= 1u;
    caps[72u / 8u] &= (uint8_t)~1u;
}

enum {
    kOpdWifiVirtualIfCreate = 94,
    kOpdWifiVirtualIfDelete = 95,
    kOpdWifiGatewayAddress = 450,
    kOpdWifiStatusDevName = 23,
    kOpdWifiRsnIe = 46,
    kOpdWifiGuardInterval = 55,
    kOpdWifiMcs = 57,
    kOpdWifiLinkChangedEventData = 156,
    kOpdWifiChannelsInfo = 207,
    kOpdWifiNss = 353,
    kOpdWifiInfraEnumerated = 512,
};

enum {
    kOpdWifiEvCountryCodeChanged = 11,
    kOpdWifiEvDriverAvailable = 55,
};

// BSD kernel event 55 (DRIVER_AVAILABLE): 27.3 airportd _bsd_80211_event_callback reads
// u32 available at +8 (version=1 at +0, flags=0 at +4, reason at +16, subreason at +20)
// out of a 0xf8-byte payload. Without available=1, airportd keeps isDriverAvailable=0
// and blocks all boot and post-wake Auto-Join attempts.
struct opd2404_wifi_driver_availability {
    uint32_t version;
    uint32_t flags;
    uint32_t available;
    uint32_t unused0;
    uint32_t reason;
    uint32_t subreason;
    uint8_t reserved[0xf8 - 24];
};

#ifdef __cplusplus
static_assert(sizeof(opd2404_wifi_driver_availability) == 0xf8 &&
              offsetof(opd2404_wifi_driver_availability, available) == 8 &&
              offsetof(opd2404_wifi_driver_availability, reason) == 16,
              "27.3 DRIVER_AVAILABLE event payload layout");
#else
_Static_assert(sizeof(struct opd2404_wifi_driver_availability) == 0xf8 &&
               offsetof(struct opd2404_wifi_driver_availability, available) == 8 &&
               offsetof(struct opd2404_wifi_driver_availability, reason) == 16,
               "27.3 DRIVER_AVAILABLE event payload layout");
#endif

static inline void opd2404_wifi_fill_driver_available(
    struct opd2404_wifi_driver_availability *ev, bool available, uint32_t reason)
{
    memset(ev, 0, sizeof(*ev));
    ev->version = 1u;
    ev->flags = 0u;
    ev->available = available ? 1u : 0u;
    ev->reason = reason;
}

// XNU IFNET_LQM_THRESH_* values published by configd as LinkQuality and consumed by apsd/ControlCenter.
static inline int opd2404_wifi_link_quality(bool up, int32_t rssi_dbm)
{
    if (!up) return -2;
    if (rssi_dbm == 0 || rssi_dbm >= -75) return 100;
    return rssi_dbm >= -82 ? 50 : 20;
}

// Convert nl80211 rate_info HE GI code (0=0.8us, 1=1.6us, 2=3.2us) to nanoseconds.
static inline uint32_t opd2404_wifi_gi_ns(uint32_t gi_code)
{
    if (gi_code == 1u) return 1600u;
    if (gi_code == 2u) return 3200u;
    return 800u;
}

// 27.3 IO80211UserClient passes a 4-byte buffer for scalar GETs (RATE, MCS, NSS, GUARD_INTERVAL,
// STATE, ASSOCIATE_RESULT) expecting the raw uint32_t value rather than {version=1, value}.
static inline void opd2404_wifi_pack_scalar_get(
    uint32_t req_len, uint32_t value, uint8_t out[8], uint32_t *out_bytes)
{
    if (req_len == sizeof(uint32_t)) {
        memcpy(out, &value, sizeof(value));
        *out_bytes = sizeof(uint32_t);
        return;
    }
    const uint32_t words[2] = { 1u, value };
    memcpy(out, words, sizeof(words));
    *out_bytes = sizeof(words);
}

// SET COUNTRY_CODE (51) on macOS 27.3 sends an 8-byte record {u32 version=1, char alpha2[2], 0, 0}.
// Also accept legacy 2..3 byte raw uppercase alpha2 strings for compatibility.
static inline int opd2404_wifi_parse_country_set(
    const uint8_t *buf, uint32_t req_len, char out_cc[3])
{
    if (!buf || !out_cc) return EINVAL;
    out_cc[0] = out_cc[1] = out_cc[2] = 0;
    if (req_len == 8u) {
        if (buf[0] != 1u || buf[1] != 0u || buf[2] != 0u || buf[3] != 0u) return EINVAL;
        if (buf[4] < 'A' || buf[4] > 'Z' || buf[5] < 'A' || buf[5] > 'Z' || buf[6] != 0u) {
            return EINVAL;
        }
        out_cc[0] = (char)buf[4];
        out_cc[1] = (char)buf[5];
        out_cc[2] = 0;
        return 0;
    }
    if (req_len == 2u || req_len == 3u) {
        if (buf[0] < 'A' || buf[0] > 'Z' || buf[1] < 'A' || buf[1] > 'Z') return EINVAL;
        if (req_len == 3u && buf[2] != 0u) return EINVAL;
        out_cc[0] = (char)buf[0];
        out_cc[1] = (char)buf[1];
        out_cc[2] = 0;
        return 0;
    }
    return EINVAL;
}

// Validate SET ASSOCIATE (20) authentication selectors and credential formats for Open,
// WPA/WPA2-PSK (passphrase 8..63 or 32-byte binary PMK), WPA2-SHA256-PSK, and WPA3-SAE (8..64).
static inline int opd2404_wifi_validate_associate(
    uint32_t auth_lower, uint32_t auth_upper, uint32_t ssid_len,
    uint32_t key_len, uint32_t key_cipher, const uint8_t *key,
    uint32_t *out_auth_upper, char out_pass[65], uint32_t *out_pass_len)
{
    if (!out_auth_upper || !out_pass || !out_pass_len) return EINVAL;
    memset(out_pass, 0, 65);
    *out_auth_upper = 0u;
    *out_pass_len = 0u;

    if (ssid_len < 1u || ssid_len > 32u || key_len > 64u) return EINVAL;
    if (auth_lower != 0u && auth_lower != 1u) return EINVAL;

    if (key_len == 0u) {
        // Open network (reject enterprise 802.1X selectors because EAPOL MSK offload is not enabled).
        if (auth_upper != 0u) return EINVAL;
        return 0;
    }
    if (!key) return EINVAL;

    const bool is_sae = (auth_upper & (0x0040u | 0x1000u)) != 0u;
    const uint32_t psk_mask = 0x02u | 0x08u | 0x10u | 0x0400u;
    if (is_sae) {
        // The installer and supplicant reserve exactly 64 hex bytes for a PSK.
        if (key_cipher != 10u || key_len < 8u || key_len > 64u) return EINVAL;
        bool hex_pmk = key_len == 64u;
        for (uint32_t i = 0; i < key_len; ++i) {
            const uint8_t c = key[i];
            if (c < 0x20 || c == 0x7f) return EINVAL;
            if (!((c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F') ||
                  (c >= '0' && c <= '9'))) hex_pmk = false;
        }
        if (hex_pmk) return EINVAL;
        memcpy(out_pass, key, key_len);
        *out_pass_len = key_len;
        *out_auth_upper = 0x0040u;
        return 0;
    }

    if (auth_upper != 0u && (auth_upper & psk_mask) == 0u) return EINVAL;
    if (key_cipher == 6u && key_len == 32u) {
        static const char hex[] = "0123456789abcdef";
        for (uint32_t i = 0; i < 32u; ++i) {
            out_pass[2u * i] = hex[key[i] >> 4];
            out_pass[2u * i + 1u] = hex[key[i] & 0x0fu];
        }
        *out_pass_len = 64u;
    } else if (key_cipher == 10u && key_len >= 8u && key_len <= 63u) {
        for (uint32_t i = 0; i < key_len; ++i)
            if (key[i] < 0x20 || key[i] == 0x7f) return EINVAL;
        memcpy(out_pass, key, key_len);
        *out_pass_len = key_len;
    } else {
        return EINVAL;
    }

    if (auth_upper & 0x0400u) *out_auth_upper = 0x0400u;
    else if (auth_upper & 0x08u) *out_auth_upper = 0x08u;
    else if (auth_upper & 0x10u) *out_auth_upper = 0x10u;
    else if (auth_upper & 0x02u) *out_auth_upper = 0x02u;
    else *out_auth_upper = 0x08u;
    return 0;
}

// Return the complete IE, including the tag and length. A truncated scan
// record cannot supply an RSN IE, even when its declared length looks valid.
static inline const uint8_t *opd2404_wifi_find_rsn_ie(
    const uint8_t *ies, size_t bytes, uint32_t *length)
{
    if (!length) return NULL;
    *length = 0;
    while (ies && bytes >= 2u) {
        const size_t size = 2u + ies[1];
        if (size > bytes) return NULL;
        if (ies[0] == 48u && ies[1] >= 2u) {
            *length = (uint32_t)size;
            return ies;
        }
        ies += size;
        bytes -= size;
    }
    return NULL;
}

// Bounded boot-ON guard: before desktop session + AirPort SCDynamicStore state are stable
// (explicit_gate == false), ignore unrequested early SET POWER=0 calls during the first
// OPD2404_WIFI_BOOT_GUARD_MS (45 s). After the guard window expires, automatically unlock
// explicit power control so the user's menu bar toggle can never stay permanently locked.
static inline bool opd2404_wifi_should_apply_power_set_timed(
    bool current_power, bool requested_power, bool explicit_gate,
    uint64_t elapsed_since_ready_ms, bool *out_timed_unlock)
{
    (void)current_power;
    if (out_timed_unlock) *out_timed_unlock = false;
    if (requested_power || explicit_gate) return true;
    if (elapsed_since_ready_ms >= OPD2404_WIFI_BOOT_GUARD_MS) {
        if (out_timed_unlock) *out_timed_unlock = true;
        return true;
    }
    return false;
}

static inline bool opd2404_wifi_should_apply_power_set(
    bool current_power, bool requested_power, bool explicit_gate)
{
    return opd2404_wifi_should_apply_power_set_timed(
        current_power, requested_power, explicit_gate, 0ULL, NULL);
}

// Redundant SET POWER=1 guard: when the radio is already logically and physically powered on,
// confirm idempotently instead of calling nw_wifi_power(true) which resets active connections.
static inline bool opd2404_wifi_is_redundant_power_on(
    bool current_power, bool requested_power, uint32_t station_state, uint32_t off_state)
{
    return requested_power && current_power && station_state != off_state;
}

// GET CHANNELS_INFO (207) and GET SUPPORTED_CHANNELS / HW_SUPPORTED_CHANNELS unified channel table.
#define OPD2404_WIFI_CHANNELS_INFO_BYTES 0x2720u
#define OPD2404_WIFI_CHINFO_COUNT_AT     0x000cu
#define OPD2404_WIFI_CHINFO_SPEC_AT      0x000eu
#define OPD2404_WIFI_CHINFO_CHAN_AT      0x032eu
#define OPD2404_WIFI_CHINFO_INDOOR_AT    0x04beu
#define OPD2404_WIFI_CHINFO_DFS_AT       0x064eu
#define OPD2404_WIFI_CHINFO_PASSIVE_AT   0x07deu
#define OPD2404_WIFI_CHINFO_BW40_AT      0x096eu
#define OPD2404_WIFI_CHINFO_BW80_AT      0x0afeu
#define OPD2404_WIFI_CHINFO_BW160_AT     0x0c8eu
#define OPD2404_WIFI_CHINFO_BITMAP_AT    0x12d0u
#define OPD2404_WIFI_CHINFO_MAX          400u

struct opd2404_wifi_chan_record {
    uint32_t version;
    uint32_t channel;
    uint32_t flags;
};

// Same byte as opd2404_wifi_supported_freqs in build_pad_ath12k.py.
// Bits 0/1 are 40/80 MHz. Bits 2/3/4 carry RADAR/NO_IR/INDOOR_ONLY. Bit 5 permits 160 MHz.
static inline bool opd2404_wifi_passive(uint8_t flags)
{
    return (flags & (4u | 8u)) != 0;
}

static inline uint32_t opd2404_wifi_freq_to_channel(uint16_t mhz)
{
    if (mhz == 2484u) return 14u;
    if (mhz >= 2412u && mhz <= 2472u && (mhz - 2407u) % 5u == 0) return (uint32_t)(mhz - 2407u) / 5u;
    if (mhz > 5000u && mhz <= 5895u && mhz % 5u == 0) return (uint32_t)(mhz - 5000u) / 5u;
    return 0u;
}

// Width masks are collected with the channel list from the live wiphy.
// Bit 0 permits 40 MHz and bit 1 permits 80 MHz.
static inline uint32_t opd2404_wifi_fill_supported_channels(
    struct opd2404_wifi_chan_record *list, uint32_t max_entries,
    const uint16_t *freqs, uint32_t freq_count, const uint8_t *widths)
{
    if (!list || !freqs || max_entries == 0u) return 0u;
    uint32_t n = 0u;
    for (uint32_t i = 0u; i < freq_count && n < max_entries; ++i) {
        const uint16_t mhz = freqs[i];
        const uint32_t ch = opd2404_wifi_freq_to_channel(mhz);
        if (ch == 0u) continue;
        const bool is_5g = mhz >= 4900u;
        const uint32_t band_flag = (is_5g ? 0x10u : 0x8u) |
            (widths && !opd2404_wifi_passive(widths[i]) ? 0x80u : 0u) |
            (widths && (widths[i] & 4u) ? 0x100u : 0u); // APPLE80211_C_FLAG_DFS

        list[n].version = 1u;
        list[n].channel = ch;
        list[n].flags = 0x2u | band_flag;
        ++n;

        if (widths && (widths[i] & 1u) && n < max_entries) {
            list[n].version = 1u;
            list[n].channel = ch;
            list[n].flags = 0x4u | band_flag;   // 40 MHz
            ++n;
        }
        if (widths && (widths[i] & 2u) && n < max_entries) {
            list[n].version = 1u;
            list[n].channel = ch;
            list[n].flags = 0x400u | band_flag; // 80 MHz
            ++n;
        }
        if (widths && (widths[i] & 32u) && n < max_entries) {
            list[n].version = 1u;
            list[n].channel = ch;
            list[n].flags = 0x800u | band_flag; // 160 MHz
            ++n;
        }
    }
    return n;
}

static inline uint32_t opd2404_wifi_fill_channels_info(
    uint8_t *out, uint32_t capacity, const uint16_t *freqs, uint32_t freq_count, const uint8_t *widths)
{
    if (!out || (!freqs && freq_count) || capacity < OPD2404_WIFI_CHANNELS_INFO_BYTES) return 0u;
    memset(out, 0, OPD2404_WIFI_CHANNELS_INFO_BYTES);
    out[0] = 1u; // version = 1

    const uint16_t count = (uint16_t)(freq_count <= OPD2404_WIFI_CHINFO_MAX ? freq_count : OPD2404_WIFI_CHINFO_MAX);
    out[OPD2404_WIFI_CHINFO_COUNT_AT] = (uint8_t)(count & 0xffu);
    out[OPD2404_WIFI_CHINFO_COUNT_AT + 1u] = (uint8_t)(count >> 8);

    for (uint16_t i = 0; i < count; ++i) {
        const uint16_t mhz = freqs[i];
        const uint32_t ch = opd2404_wifi_freq_to_channel(mhz);
        const bool is_5g = mhz >= 4900u;
        const uint8_t allowed = widths ? widths[i] : 8u;
        const bool passive = opd2404_wifi_passive(allowed);
        const uint16_t spec = (uint16_t)((is_5g ? 0xd000u : 0x1000u) | (ch & 0xffu));
        out[OPD2404_WIFI_CHINFO_SPEC_AT + (uint32_t)i * 2u] = (uint8_t)(spec & 0xffu);
        out[OPD2404_WIFI_CHINFO_SPEC_AT + (uint32_t)i * 2u + 1u] = (uint8_t)(spec >> 8);
        out[OPD2404_WIFI_CHINFO_CHAN_AT + i] = (uint8_t)ch;
        out[OPD2404_WIFI_CHINFO_INDOOR_AT + i] = (allowed & 16u) != 0;
        out[OPD2404_WIFI_CHINFO_DFS_AT + i] = (allowed & 4u) != 0;
        out[OPD2404_WIFI_CHINFO_PASSIVE_AT + i] = passive ? 1u : 0u;
        out[OPD2404_WIFI_CHINFO_BW40_AT + i] = (allowed & 1u) != 0;
        out[OPD2404_WIFI_CHINFO_BW80_AT + i] = (allowed & 2u) != 0;
        out[OPD2404_WIFI_CHINFO_BW160_AT + i] = (allowed & 32u) != 0;
        uint32_t bitmap = 0x2u | (is_5g ? 0x10u : 0x8u);
        if (!passive) bitmap |= 0x80u;
        if (allowed & 4u) bitmap |= 0x100u;
        for (unsigned b = 0; b < 4u; ++b) {
            out[OPD2404_WIFI_CHINFO_BITMAP_AT + (uint32_t)i * 4u + b] = (uint8_t)(bitmap >> (8u * b));
        }
    }
    return OPD2404_WIFI_CHANNELS_INFO_BYTES;
}
