/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）低电量模式硬件降频与极低电量自动休眠保护纯 C 策略引擎。
 * 无框架依赖，供 pad-powerd.m 包含及主机侧 C11/C++17 单元测试直接编译验证。
 */
#ifndef OPD2404_POWER_POLICY_H
#define OPD2404_POWER_POLICY_H

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define OPD2404_PWR_WARN_PCT            10
#define OPD2404_PWR_CRITICAL_PCT        3
#define OPD2404_PWR_CONFIRM_SAMPLES     3u
#define OPD2404_PWR_WEAK_CHARGE_MS      30000ULL
#define OPD2404_PWR_WAKE_GRACE_MS       90000ULL
#define OPD2404_PWR_SLEEP_COOLDOWN_MS   120000ULL

#define OPD2404_LPM_GPU_MAX_LEVEL       3
#define OPD2404_LPM_PANEL_HZ            60

enum PadPowerAction {
    PAD_PWR_ACTION_NONE  = 0,
    PAD_PWR_ACTION_WARN  = 1,
    PAD_PWR_ACTION_SLEEP = 2,
};

typedef struct {
    int percent;          /* 0..100, <0 表示样本无效 */
    bool battery_present;
    bool external_power;
    bool is_charging;
    int current_ma;       /* >0 充电, <0 放电, 0 未知 */
    uint64_t now_ms;      /* 单调时钟毫秒 */
} PadPowerSample;

typedef struct {
    bool initialized;
    bool warn_emitted;
    bool weak_drain_active;
    uint64_t weak_drain_since_ms;
    uint64_t last_wake_ms;
    uint64_t last_sleep_req_ms;
    bool has_sleep_req;
    unsigned critical_streak;
} PadPowerGuard;

typedef struct {
    bool active;
    bool gpu_overridden;
    int saved_gpu_max_level;
    int applied_gpu_max_level;
    bool panel_overridden;
    int saved_panel_hz;
    int applied_panel_hz;
} PadLpmState;

typedef struct {
    bool write_gpu;
    int gpu_max_level;
    bool write_panel;
    int panel_hz;
} PadLpmApply;

static inline void opd2404_power_guard_init(PadPowerGuard *g, uint64_t now_ms) {
    memset(g, 0, sizeof(*g));
    g->initialized = true;
    g->last_wake_ms = now_ms;
}

static inline void opd2404_power_guard_on_wake(PadPowerGuard *g, uint64_t now_ms) {
    if (!g) return;
    g->last_wake_ms = now_ms;
    g->critical_streak = 0;
}

/* 判定当前是否处于不可维持负载的净放电状态 */
static inline bool opd2404_power_is_draining(PadPowerGuard *g, const PadPowerSample *s) {
    if (!s->external_power) {
        g->weak_drain_active = false;
        return !s->is_charging;
    }
    /* 外接电源但电池仍净放电（电流 < -50 mA）：需连续持续满 30 秒才认定弱充无法支撑负载 */
    if (!s->is_charging && s->current_ma < -50) {
        if (!g->weak_drain_active) {
            g->weak_drain_active = true;
            g->weak_drain_since_ms = s->now_ms;
            return false;
        }
        return (s->now_ms >= g->weak_drain_since_ms) &&
               (s->now_ms - g->weak_drain_since_ms >= OPD2404_PWR_WEAK_CHARGE_MS);
    }
    g->weak_drain_active = false;
    return false;
}

static inline enum PadPowerAction opd2404_power_step(PadPowerGuard *g, const PadPowerSample *s) {
    if (!g || !s || !s->battery_present || s->percent < 0 || s->percent > 100) {
        if (g) g->critical_streak = 0;
        return PAD_PWR_ACTION_NONE;
    }
    if (!g->initialized) {
        opd2404_power_guard_init(g, s->now_ms);
    }

    bool draining = opd2404_power_is_draining(g, s);
    if (!draining) {
        g->critical_streak = 0;
        if (s->percent > OPD2404_PWR_WARN_PCT) {
            g->warn_emitted = false;
        }
        return PAD_PWR_ACTION_NONE;
    }

    if (s->percent <= OPD2404_PWR_CRITICAL_PCT) {
        if (g->critical_streak < OPD2404_PWR_CONFIRM_SAMPLES) {
            g->critical_streak++;
        }
        bool in_wake_grace = (s->now_ms >= g->last_wake_ms) &&
                             (s->now_ms - g->last_wake_ms < OPD2404_PWR_WAKE_GRACE_MS);
        bool in_cooldown = g->has_sleep_req && (s->now_ms >= g->last_sleep_req_ms) &&
                           (s->now_ms - g->last_sleep_req_ms < OPD2404_PWR_SLEEP_COOLDOWN_MS);
        if (g->critical_streak >= OPD2404_PWR_CONFIRM_SAMPLES && !in_wake_grace && !in_cooldown) {
            g->last_sleep_req_ms = s->now_ms;
            g->has_sleep_req = true;
            g->critical_streak = 0;
            return PAD_PWR_ACTION_SLEEP;
        }
        return PAD_PWR_ACTION_NONE;
    }

    g->critical_streak = 0;
    if (s->percent <= OPD2404_PWR_WARN_PCT) {
        if (!g->warn_emitted) {
            g->warn_emitted = true;
            return PAD_PWR_ACTION_WARN;
        }
    } else {
        g->warn_emitted = false;
    }
    return PAD_PWR_ACTION_NONE;
}

static inline void opd2404_lpm_init(PadLpmState *st) {
    memset(st, 0, sizeof(*st));
}

/* 计算进入/退出低电量模式时的 sysctl 写入计划，尊重用户原有更保守档位及 LPM 期间手动改动 */
static inline PadLpmApply opd2404_lpm_plan(PadLpmState *st, bool enable,
                                           bool have_gpu, int cur_gpu_max,
                                           bool have_panel, int cur_panel_hz) {
    PadLpmApply act;
    memset(&act, 0, sizeof(act));
    if (!st) return act;

    if (enable) {
        if (st->active) return act;
        st->active = true;
        st->gpu_overridden = false;
        st->panel_overridden = false;

        if (have_gpu && (cur_gpu_max == 0 || cur_gpu_max > OPD2404_LPM_GPU_MAX_LEVEL)) {
            st->gpu_overridden = true;
            st->saved_gpu_max_level = cur_gpu_max;
            st->applied_gpu_max_level = OPD2404_LPM_GPU_MAX_LEVEL;
            act.write_gpu = true;
            act.gpu_max_level = OPD2404_LPM_GPU_MAX_LEVEL;
        }
        if (have_panel && (cur_panel_hz == 0 || cur_panel_hz > OPD2404_LPM_PANEL_HZ)) {
            st->panel_overridden = true;
            st->saved_panel_hz = cur_panel_hz;
            st->applied_panel_hz = OPD2404_LPM_PANEL_HZ;
            act.write_panel = true;
            act.panel_hz = OPD2404_LPM_PANEL_HZ;
        }
        return act;
    }

    if (!st->active) return act;
    st->active = false;
    /* 仅当当前值仍等于 LPM 施加值时才还原，防止覆盖用户在 LPM 期间手动调整的档位 */
    if (st->gpu_overridden && have_gpu && cur_gpu_max == st->applied_gpu_max_level) {
        act.write_gpu = true;
        act.gpu_max_level = st->saved_gpu_max_level;
    }
    if (st->panel_overridden && have_panel && cur_panel_hz == st->applied_panel_hz) {
        act.write_panel = true;
        act.panel_hz = st->saved_panel_hz;
    }
    st->gpu_overridden = false;
    st->panel_overridden = false;
    return act;
}

#endif /* OPD2404_POWER_POLICY_H */
