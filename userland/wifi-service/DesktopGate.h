// SPDX-License-Identifier: BSD-2-Clause-Patent
// Desktop session stability state machine before handing off Wi-Fi menu OFF policy.
#pragma once

#include <stdint.h>

struct opd2404_wifi_desktop_gate {
    unsigned stable;
    uint32_t prior_uid;
};

static inline int opd2404_wifi_desktop_ready(
    struct opd2404_wifi_desktop_gate *gate,
    uint32_t uid, int desktop, int sc_published, int power_on)
{
    if (!gate) return 0;
    if (desktop && sc_published && power_on && uid >= 501u) {
        gate->stable = (uid == gate->prior_uid) ? (gate->stable + 1u) : 1u;
    } else {
        gate->stable = 0u;
    }
    gate->prior_uid = uid;
    return gate->stable >= 3u;
}
