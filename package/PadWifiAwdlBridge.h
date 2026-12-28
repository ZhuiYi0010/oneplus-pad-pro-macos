/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Clean C ABI bridge between PadWifiAwdl.cpp (macOS awdl0 IOCTL/ND6ALT/IOUC),
 * ShengEthernet.cpp (awdl0 virtual NIC), and ath12k_awdl.c (WCN7850 PCIe vdev 1).
 * Pure C types only so both kernel and host tests compile identically. */
#ifndef OPD2404_WIFI_AWDL_BRIDGE_H
#define OPD2404_WIFI_AWDL_BRIDGE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define OPD_AWDL_MAX_PEERS 16u
/* Reserved in ath12k_skb_cb.flags for private WMI frames owned by vdev 1. */
#define OPD_AWDL_PRIVATE_SKB (1u << 7)

/* IOCTL readback and on-air announcements use the same slot assignments.
 * Reserve slots 6, 7, 14 and 15 for the infrastructure station. The radio
 * checks each frequency against the live regulatory flags before TX. */
static inline void opd2404_awdl_social_slots(const char cc[2], uint8_t seq[16],
                                            uint8_t *primary, uint8_t *secondary)
{
    static const char lower_band[][3] = {
        "AT", "BE", "CH", "CZ", "DE", "DK", "ES", "EU", "FI", "FR", "GB", "GR",
        "HU", "IE", "IT", "JP", "KR", "NL", "NO", "PL", "PT", "RO", "SE"
    };
    uint8_t pri = 149, sec = 6;
    if (cc && ((cc[0] == 'U' && cc[1] == 'S') || (cc[0] == 'C' && cc[1] == 'A'))) {
        pri = 44;
        sec = 149;
    } else if (cc) {
        for (size_t i = 0; i < sizeof(lower_band) / sizeof(lower_band[0]); ++i) {
            if (cc[0] == lower_band[i][0] && cc[1] == lower_band[i][1]) {
                pri = 44;
                break;
            }
        }
    }
    if (primary) *primary = pri;
    if (secondary) *secondary = sec;
    if (seq) {
        for (unsigned i = 0; i < 16; ++i)
            seq[i] = (i & 7u) >= 6u ? 0 : (i == 8 ? sec : pri);
    }
}

struct opd_awdl_peer_info {
    uint8_t  mac[6];
    int8_t   rssi_dbm;
    uint8_t  version;
    uint16_t last_freq_mhz;
    uint16_t pad0;
    uint32_t age_ms;
};

struct opd_awdl_status {
    uint8_t  enabled;
    uint8_t  sync_enabled;
    uint8_t  is_master;
    uint8_t  dist_to_master;
    uint32_t oper_mode;
    uint32_t current_freq_mhz;
    uint32_t self_metric;
    uint32_t master_metric;
    uint32_t master_counter;
    uint8_t  master_mac[6];
    uint8_t  chanseq[16];
    uint8_t  pad0[2];
    uint32_t tx_psf;
    uint32_t tx_mif;
    uint32_t rx_psf;
    uint32_t rx_mif;
    uint32_t tx_data;
    uint32_t rx_data;
    uint32_t rx_dropped;
    uint32_t peer_count;
    struct opd_awdl_peer_info peers[OPD_AWDL_MAX_PEERS];
};

struct opd_awdl_action_meta {
    uint8_t  src_mac[6];
    uint8_t  bssid[6];
    int8_t   rssi_dbm;
    uint8_t  subtype;
    uint16_t freq_mhz;
    uint64_t rx_ts_us;
};

/* All vdev operations run on the wireless worker. WMI / DP callbacks only
 * copy received frames or timestamps into the worker's bounded mailbox. */
int  opd2404_ath12k_awdl_start(const uint8_t mac[6], uint32_t freq_mhz);
void opd2404_ath12k_awdl_stop(void);
int  opd2404_ath12k_awdl_peer(const uint8_t mac[6], int present);
int  opd2404_ath12k_awdl_tx(const uint8_t *raw, size_t len, uint32_t freq_mhz);
int  opd2404_ath12k_awdl_rx(const uint8_t *raw, size_t len, uint32_t freq_mhz, int rssi);
void opd2404_ath12k_awdl_tsf(uint64_t tsf_us);
bool opd2404_wifi_awdl_running(void);
bool opd2404_wifi_awdl_step(uint64_t now_ms);
void opd2404_wifi_awdl_wake(void);

/* PadWifiAwdl.cpp lifecycle entry points. */
void opd2404_wifi_awdl_start(const uint8_t primary_mac[6]);
void opd2404_wifi_awdl_sleep_quiesce(bool hardware);
void opd2404_wifi_awdl_radio_power(int on);
void opd2404_wifi_awdl_dump_stats(void);
void opd2404_wifi_awdl_on_mac_changed(const uint8_t mac[6]);

/* ShengEthernet.cpp awdl0 virtual NIC hooks. */
void  opd2404_ethernet_publish_ready(void);
bool  opd2404_ethernet_awdl_enabled(void);
bool  opd2404_ethernet_awdl_attach(int (*output)(void *mbuf),
                                   int (*request)(unsigned long, void *),
                                   int (*kernelRequest)(unsigned long, void *, void *, uint32_t));
void  opd2404_ethernet_awdl_link(bool up);
void *opd2404_ethernet_awdl_ifnet(void);
bool  opd2404_ethernet_awdl_mac(uint8_t out[6]);
void  opd2404_ethernet_awdl_set_mac(const uint8_t mac[6]);
void  opd2404_ethernet_awdl_post_event(uint32_t code, const void *payload, size_t length);

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_WIFI_AWDL_BRIDGE_H */
