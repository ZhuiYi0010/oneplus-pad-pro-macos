// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>

// WCD939x on QUP1 SE3 @ 0x00a8c000:0x0e. Only DNL and DPR belong to
// the charger. SBU polarity, AUX enables and the analog switches are peers.
typedef struct { uint8_t enable, select; } PadWcdRoute;
static inline PadWcdRoute routeDpdm(uint8_t r403, uint8_t r404, bool pump) {
    PadWcdRoute r = {(uint8_t)(r403 | 0x18u),
                     (uint8_t)((r404 & ~0x3cu) | (pump ? 0x28u : 0x14u))};
    return r;
}
// UCSI GET_CONNECTOR_STATUS, low 32 bits. Reject a data or alternate-mode
// partner before routing, even if enumeration has not yet finished.
static inline bool padWallSink(uint32_t status) {
    return ((status >> 19) & 15u) == 1u && (status >> 29) <= 1u;
}
static inline bool padWallPort(int adapter, int subtype, bool sink, bool data, bool dp, bool otg) {
    const bool dedicated = adapter == 2 || adapter == 9;
    const bool identified = subtype == 2 && (adapter == 5 || (adapter >= 6 && adapter <= 8));
    return ((dedicated && (subtype == 0 || subtype == 2)) || identified) &&
           sink && !data && !dp && !otg;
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
