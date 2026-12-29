// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>

// WCD939x on QUP1 SE3 @ 0x00a8c000:0x0e. Only DNL and DPR belong to
// the charger. SBU polarity, AUX enables and the analog switches are peers.
typedef struct { uint8_t enable, select; } PadWcdRoute;
static inline PadWcdRoute routeDpdm(uint8_t r403, uint8_t r404, bool pump) {
    PadWcdRoute r = {(uint8_t)((r403 & 0x60u) | 0x98u),
                     (uint8_t)((r404 & ~0x3cu) | (pump ? 0x28u : 0x14u))};
    return r;
}
// Qualcomm also sets the USB partner flag (bit 21) for wall chargers.
// Check enumeration separately, and exclude sources and Alt Mode here.
static inline bool padWallSink(uint32_t status) {
    return ((status >> 19) & 0xbu) == 1u && (status >> 29) <= 1u;
}
static inline bool padWallPort(int adapter, int subtype, bool sink, bool data, bool dp, bool otg) {
    if (!sink || data || dp || otg || adapter == 0 || adapter == 1 || adapter == 3 || adapter == 17)
        return false;
    return (adapter == 2 || adapter == 9 || adapter == 5 || (adapter >= 6 && adapter <= 8)) &&
           subtype >= 0 && subtype <= 4;
}
#ifdef __cplusplus
extern "C" {
#endif
// The one bus owner takes the DP service lock over page selection, RMW,
// readback and rollback. No second cached page or independent GENI instance.
bool opd2404_wcd_route_dpdm(bool pump);
bool opd2404_wcd_pump_owned(void);
bool opd2404_wcd_usb_host(void);
#ifdef __cplusplus
}
#endif
