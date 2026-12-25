// SPDX-License-Identifier: BSD-2-Clause-Patent
// Pure C helpers for the Wi-Fi menu bar power guard handoff and libproc PID scanning.
#pragma once

#include <stdbool.h>
#include <stdint.h>

// Number of 2-second samples before bounded fallback unlock:
//   - 10 samples (20 s) once a real console desktop user is logged in, OR
//   - 23 samples (46 s) total since boot daemon startup.
#define OPD2404_WIFI_GATE_DESKTOP_MAX_TICKS 10u
#define OPD2404_WIFI_GATE_TOTAL_MAX_TICKS   23u

struct opd2404_wifi_desktop_gate {
    uint32_t prior_uid;
    uint32_t stable;
};

static inline bool opd2404_wifi_desktop_ready(
    struct opd2404_wifi_desktop_gate *gate,
    uint32_t uid,
    bool desktop_user,
    bool sc_airport_published,
    bool raw_power_on)
{
    if (!gate) return false;
    if (!desktop_user || !sc_airport_published || !raw_power_on) {
        gate->stable = 0u;
        return false;
    }
    gate->stable = (gate->stable > 0u && uid == gate->prior_uid) ? (gate->stable + 1u) : 1u;
    gate->prior_uid = uid;
    return gate->stable >= 3u;
}

static inline bool opd2404_wifi_desktop_gate_timed_out(
    uint32_t desktop_ticks, uint32_t total_ticks)
{
    return desktop_ticks >= OPD2404_WIFI_GATE_DESKTOP_MAX_TICKS ||
           total_ticks >= OPD2404_WIFI_GATE_TOTAL_MAX_TICKS;
}

// XNU libsyscall proc_listallpids(buffer, buffersize_bytes) already divides the kernel
// byte count by sizeof(pid_t) and returns the number of PIDs written. Never divide again.
static inline int opd2404_wifi_clamp_pid_count(int proc_listallpids_ret, int capacity_pids)
{
    if (proc_listallpids_ret <= 0 || capacity_pids <= 0) return 0;
    return proc_listallpids_ret > capacity_pids ? capacity_pids : proc_listallpids_ret;
}
