// SPDX-License-Identifier: BSD-2-Clause-Patent
// Root-only first-boot Wi-Fi provisioning profile parser (/private/var/db/opd2404-wifi/profile).
// Shared between pad-wifi-service and host unit tests; zero secrets are ever logged.
#pragma once

#include <stddef.h>
#include <stdint.h>

#define OPD2404_WIFI_PROFILE_MAGIC   0x314a574fu /* "OWJ1" */
#define OPD2404_WIFI_PROFILE_VERSION 1u
#define OPD2404_WIFI_PROFILE_DIR     "/private/var/db/opd2404-wifi"
#define OPD2404_WIFI_PROFILE_PATH    "/private/var/db/opd2404-wifi/profile"

enum {
    Opd2404WifiSecOpen    = 0,
    Opd2404WifiSecWpa2Psk = 1,
    Opd2404WifiSecSae     = 2,
};

enum {
    Opd2404WifiProfileHasBssid = 1u << 0,
};

struct opd2404_wifi_profile {
    uint32_t magic;
    uint32_t version;
    uint32_t flags;
    uint8_t security;
    uint8_t ssid_len;
    uint8_t psk_len;
    uint8_t reserved;
    uint8_t ssid[32];
    uint8_t bssid[6];
    uint8_t psk[64];
};

static inline void opd2404_wifi_profile_wipe(struct opd2404_wifi_profile *p)
{
    if (!p) return;
    volatile uint8_t *at = (volatile uint8_t *)p;
    for (size_t i = 0; i < sizeof(*p); ++i) at[i] = 0u;
}

static inline int opd2404_wifi_profile_hex(uint8_t c)
{
    if (c >= '0' && c <= '9') return (int)(c - '0');
    if (c >= 'a' && c <= 'f') return (int)(c - 'a') + 10;
    if (c >= 'A' && c <= 'F') return (int)(c - 'A') + 10;
    return -1;
}

static inline int opd2404_wifi_profile_mac(const uint8_t *s, uint32_t n, uint8_t out[6])
{
    if (n != 17u) return -1;
    for (uint32_t i = 0; i < 6u; ++i) {
        const int hi = opd2404_wifi_profile_hex(s[3u * i]);
        const int lo = opd2404_wifi_profile_hex(s[3u * i + 1u]);
        if (hi < 0 || lo < 0 || (i < 5u && s[3u * i + 2u] != ':')) return -1;
        out[i] = (uint8_t)((hi << 4) | lo);
    }
    return 0;
}

static inline int opd2404_wifi_profile_key_eq(const uint8_t *key, uint32_t n, const char *want)
{
    for (uint32_t i = 0; i < n; ++i) {
        if (!want[i] || key[i] != (uint8_t)want[i]) return 0;
    }
    return want[n] == '\0';
}

static inline const char *opd2404_wifi_profile_problem(
    const struct opd2404_wifi_profile *p, uint32_t size)
{
    if (!p || size != sizeof(*p)) return "invalid profile struct size";
    if (p->magic != OPD2404_WIFI_PROFILE_MAGIC || p->version != OPD2404_WIFI_PROFILE_VERSION) {
        return "invalid profile magic or version";
    }
    if (p->ssid_len < 1u || p->ssid_len > 32u) return "ssid length out of range 1..32";
    if (p->flags & ~Opd2404WifiProfileHasBssid) return "unsupported profile flags";
    if (p->flags & Opd2404WifiProfileHasBssid) {
        uint8_t acc = 0u;
        for (unsigned i = 0; i < 6u; ++i) acc |= p->bssid[i];
        if (acc == 0u || (p->bssid[0] & 1u)) return "invalid bssid (zero or multicast)";
    }

    if (p->security == Opd2404WifiSecOpen) {
        if (p->psk_len != 0u) return "open network cannot carry psk";
        return NULL;
    }
    if (p->security == Opd2404WifiSecSae) {
        if (p->psk_len < 8u || p->psk_len > 64u) return "wpa3-sae password must be 8..64 bytes";
        int all_hex = 1;
        for (uint32_t i = 0; i < p->psk_len; ++i) {
            if (p->psk[i] < 0x20u || p->psk[i] == 0x7fu) return "control byte in wpa3-sae password";
            all_hex &= (opd2404_wifi_profile_hex(p->psk[i]) >= 0);
        }
        if (p->psk_len == 64u && all_hex) return "raw 64-hex PMK not allowed for wpa3-sae";
        return NULL;
    }
    if (p->security == Opd2404WifiSecWpa2Psk) {
        if (p->psk_len == 64u) {
            for (uint32_t i = 0; i < 64u; ++i) {
                if (opd2404_wifi_profile_hex(p->psk[i]) < 0) return "64-byte wpa2-psk key must be hex";
            }
            return NULL;
        }
        if (p->psk_len < 8u || p->psk_len > 63u) return "wpa2-psk passphrase must be 8..63 chars";
        for (uint32_t i = 0; i < p->psk_len; ++i) {
            if (p->psk[i] < 0x20u || p->psk[i] > 0x7eu) return "non-ASCII byte in wpa2-psk passphrase";
        }
        return NULL;
    }
    return "unknown security type";
}

static inline const char *opd2404_wifi_profile_parse(
    const uint8_t *text, uint32_t length, struct opd2404_wifi_profile *p)
{
    if (!p) return "null output profile";
    opd2404_wifi_profile_wipe(p);
    if (!text || !length || text[length - 1u] != '\n') {
        return "profile is empty or missing trailing newline";
    }
    p->magic = OPD2404_WIFI_PROFILE_MAGIC;
    p->version = OPD2404_WIFI_PROFILE_VERSION;
    p->security = 0xffu;

    uint32_t at = 0u;
    int saw_psk = 0;
    while (at < length) {
        uint32_t end = at;
        while (end < length && text[end] != '\n') ++end;
        uint32_t n = end - at;
        if (n > 0u && text[at + n - 1u] == '\r') --n;
        if (n > 0u && text[at] != '#') {
            uint32_t eq = 0u;
            while (eq < n && text[at + eq] != '=') ++eq;
            if (eq == n) {
                opd2404_wifi_profile_wipe(p);
                return "malformed line without '='";
            }
            const uint8_t *key = text + at;
            const uint8_t *val = text + at + eq + 1u;
            const uint32_t vn = n - eq - 1u;
            if (opd2404_wifi_profile_key_eq(key, eq, "ssid")) {
                if (vn < 1u || vn > 32u) {
                    opd2404_wifi_profile_wipe(p);
                    return "ssid length out of range";
                }
                for (uint32_t i = 0; i < vn; ++i) p->ssid[i] = val[i];
                p->ssid_len = (uint8_t)vn;
            } else if (opd2404_wifi_profile_key_eq(key, eq, "security")) {
                if (opd2404_wifi_profile_key_eq(val, vn, "open")) p->security = Opd2404WifiSecOpen;
                else if (opd2404_wifi_profile_key_eq(val, vn, "wpa2-psk")) p->security = Opd2404WifiSecWpa2Psk;
                else if (opd2404_wifi_profile_key_eq(val, vn, "wpa3-sae")) p->security = Opd2404WifiSecSae;
                else {
                    opd2404_wifi_profile_wipe(p);
                    return "unsupported security value";
                }
            } else if (opd2404_wifi_profile_key_eq(key, eq, "psk")) {
                if (vn > 64u) {
                    opd2404_wifi_profile_wipe(p);
                    return "psk exceeds 64 bytes";
                }
                for (uint32_t i = 0; i < vn; ++i) p->psk[i] = val[i];
                p->psk_len = (uint8_t)vn;
                saw_psk = (vn > 0u);
            } else if (opd2404_wifi_profile_key_eq(key, eq, "bssid")) {
                if (opd2404_wifi_profile_mac(val, vn, p->bssid) != 0) {
                    opd2404_wifi_profile_wipe(p);
                    return "invalid bssid format";
                }
                p->flags |= Opd2404WifiProfileHasBssid;
            } else {
                opd2404_wifi_profile_wipe(p);
                return "unknown profile key";
            }
        }
        at = end + 1u;
    }

    if (p->security == 0xffu) {
        p->security = saw_psk ? Opd2404WifiSecWpa2Psk : Opd2404WifiSecOpen;
    }
    const char *err = opd2404_wifi_profile_problem(p, sizeof(*p));
    if (err) opd2404_wifi_profile_wipe(p);
    return err;
}
