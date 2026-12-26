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
#define OPD2404_PWR_MIN_SAMPLE_GAP_MS   10000ULL
#define OPD2404_PWR_WEAK_CHARGE_MS      30000ULL
#define OPD2404_PWR_WAKE_GRACE_MS       90000ULL
#define OPD2404_PWR_SLEEP_COOLDOWN_MS   120000ULL
#define OPD2404_PWR_SLEEP_RETRY_MS      15000ULL
#define OPD2404_PWR_SLEEP_MAX_RETRIES   3u

#define OPD2404_LPM_GPU_MAX_LEVEL       3
#define OPD2404_LPM_CPU_SWEETSPOT_MHZ   1800
#define OPD2404_LPM_CPU_MIN_CAP_MHZ     800
#define OPD2404_LPM_CPU_MAX_CAP_MHZ     3300

#define OPD2404_THERMAL_NOTIFY_NAME     "com.apple.system.thermalpressurelevel"
#define OPD2404_THERMAL_PRESSURE_UNKNOWN UINT64_MAX

enum PadThermalPressureLevel {
    PAD_THERMAL_PRESSURE_NOMINAL  = 0,
    PAD_THERMAL_PRESSURE_MODERATE = 1,
    PAD_THERMAL_PRESSURE_HEAVY    = 2,
    PAD_THERMAL_PRESSURE_TRAPPING = 3,
    PAD_THERMAL_PRESSURE_SLEEPING = 4,
};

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
    bool sleep_pending_commit;
    uint8_t sleep_fail_streak;
    unsigned critical_streak;
    bool has_last_crit_sample;
    uint64_t last_crit_sample_ms;
} PadPowerGuard;

typedef struct {
    bool active;
    bool gpu_overridden;
    int saved_gpu_max_level;
    int applied_gpu_max_level;
} PadLpmState;

typedef struct {
    bool target_active;
    bool defer_commit;
    bool write_gpu;
    int gpu_max_level;
    bool next_gpu_overridden;
    int next_saved_gpu_max_level;
    int next_applied_gpu_max_level;
} PadLpmPlan;

static inline void opd2404_power_guard_init(PadPowerGuard *g, uint64_t now_ms) {
    memset(g, 0, sizeof(*g));
    g->initialized = true;
    g->last_wake_ms = now_ms;
}

static inline void opd2404_power_guard_on_wake(PadPowerGuard *g, uint64_t now_ms) {
    if (!g) return;
    g->last_wake_ms = now_ms;
    g->critical_streak = 0;
    g->has_last_crit_sample = false;
    g->weak_drain_active = false;
    g->weak_drain_since_ms = 0;
    g->sleep_pending_commit = false;
    g->sleep_fail_streak = 0;
}

/* 回执系统休眠执行结果：成功进入 120s 冷却，失败采用受限短退避重试而非误入 120s 冷却 */
static inline void opd2404_power_on_sleep_result(PadPowerGuard *g, uint64_t now_ms, bool succeeded) {
    if (!g) return;
    g->sleep_pending_commit = false;
    g->has_sleep_req = true;
    g->last_sleep_req_ms = now_ms;
    if (succeeded) {
        g->sleep_fail_streak = 0;
        g->critical_streak = 0;
        g->has_last_crit_sample = false;
    } else {
        if (g->sleep_fail_streak < OPD2404_PWR_SLEEP_MAX_RETRIES) {
            g->sleep_fail_streak++;
        }
        g->critical_streak = OPD2404_PWR_CONFIRM_SAMPLES;
        g->has_last_crit_sample = true;
        g->last_crit_sample_ms = now_ms;
    }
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
        if (g) {
            g->critical_streak = 0;
            g->has_last_crit_sample = false;
            g->weak_drain_active = false;
        }
        return PAD_PWR_ACTION_NONE;
    }
    if (!g->initialized) {
        opd2404_power_guard_init(g, s->now_ms);
    }

    bool draining = opd2404_power_is_draining(g, s);
    if (!draining) {
        g->critical_streak = 0;
        g->has_last_crit_sample = false;
        g->sleep_pending_commit = false;
        g->sleep_fail_streak = 0;
        if (s->percent > OPD2404_PWR_WARN_PCT) {
            g->warn_emitted = false;
        }
        return PAD_PWR_ACTION_NONE;
    }

    if (s->percent <= OPD2404_PWR_CRITICAL_PCT) {
        /* 限制最小确认采样间隔，防止短时多次电源通知在 1 秒内连打 3 次绕过防抖 */
        bool allow_count = !g->has_last_crit_sample ||
                           (s->now_ms >= g->last_crit_sample_ms &&
                            s->now_ms - g->last_crit_sample_ms >= OPD2404_PWR_MIN_SAMPLE_GAP_MS);
        if (allow_count) {
            g->has_last_crit_sample = true;
            g->last_crit_sample_ms = s->now_ms;
            if (g->critical_streak < OPD2404_PWR_CONFIRM_SAMPLES) {
                g->critical_streak++;
            }
        }
        bool in_wake_grace = (s->now_ms >= g->last_wake_ms) &&
                             (s->now_ms - g->last_wake_ms < OPD2404_PWR_WAKE_GRACE_MS);
        uint64_t cooldown_ms = (g->sleep_fail_streak > 0 && g->sleep_fail_streak < OPD2404_PWR_SLEEP_MAX_RETRIES)
                                   ? OPD2404_PWR_SLEEP_RETRY_MS
                                   : OPD2404_PWR_SLEEP_COOLDOWN_MS;
        bool in_cooldown = g->has_sleep_req && (s->now_ms >= g->last_sleep_req_ms) &&
                           (s->now_ms - g->last_sleep_req_ms < cooldown_ms);
        if (g->critical_streak >= OPD2404_PWR_CONFIRM_SAMPLES && !in_wake_grace && !in_cooldown) {
            g->last_sleep_req_ms = s->now_ms;
            g->has_sleep_req = true;
            g->sleep_pending_commit = true;
            g->critical_streak = 0;
            g->has_last_crit_sample = false;
            return PAD_PWR_ACTION_SLEEP;
        }
        return PAD_PWR_ACTION_NONE;
    }

    g->critical_streak = 0;
    g->has_last_crit_sample = false;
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

/*
 * 纯计算低电量模式 GPU 限频计划（绝不提前修改内部状态，仅在 sysctl 写入成功后调用 opd2404_lpm_commit）。
 * 注意：当前内核 hw.opd2404_panel_hz 写入非 0 值会关闭自适应刷新率且无法只读还原自动标志，
 * 因此用户态仅无损联动确定可还原的 hw.opd2404_gpu_max_level。
 */
static inline PadLpmPlan opd2404_lpm_plan(const PadLpmState *st, bool enable,
                                          bool have_gpu, int cur_gpu_max) {
    PadLpmPlan plan;
    memset(&plan, 0, sizeof(plan));
    if (!st) return plan;
    plan.target_active = enable;

    if (enable) {
        if (st->active) {
            plan.next_gpu_overridden = st->gpu_overridden;
            plan.next_saved_gpu_max_level = st->saved_gpu_max_level;
            plan.next_applied_gpu_max_level = st->applied_gpu_max_level;
            return plan;
        }
        if (!have_gpu) {
            /* 读取 GPU 上限失败时暂缓提交，等待后续通知或重试时再完整探测并限频 */
            plan.defer_commit = true;
            return plan;
        }
        if (cur_gpu_max == 0 || cur_gpu_max > OPD2404_LPM_GPU_MAX_LEVEL) {
            plan.write_gpu = true;
            plan.gpu_max_level = OPD2404_LPM_GPU_MAX_LEVEL;
            plan.next_gpu_overridden = true;
            plan.next_saved_gpu_max_level = cur_gpu_max;
            plan.next_applied_gpu_max_level = OPD2404_LPM_GPU_MAX_LEVEL;
        }
        return plan;
    }

    if (!st->active) return plan;
    if (st->gpu_overridden && !have_gpu) {
        /* 退出低电量模式时若临时读取失败，保留原始覆盖状态避免丢失还原机会 */
        plan.defer_commit = true;
        return plan;
    }
    /* 仅当当前值仍等于 LPM 施加值时才还原，防止覆盖用户在 LPM 期间手动调整的档位 */
    if (st->gpu_overridden && have_gpu && cur_gpu_max == st->applied_gpu_max_level) {
        plan.write_gpu = true;
        plan.gpu_max_level = st->saved_gpu_max_level;
    }
    return plan;
}

static inline void opd2404_lpm_commit(PadLpmState *st, const PadLpmPlan *plan, bool write_ok) {
    if (!st || !plan) return;
    if (plan->defer_commit || (plan->write_gpu && !write_ok)) {
        /* sysctl 读取或写入失败时不提交状态，保留原始保存值以便下次通知或退出时安全重试 */
        return;
    }
    st->active = plan->target_active;
    st->gpu_overridden = plan->next_gpu_overridden;
    st->saved_gpu_max_level = plan->next_saved_gpu_max_level;
    st->applied_gpu_max_level = plan->next_applied_gpu_max_level;
}

static inline bool opd2404_lpm_needs_retry(const PadLpmState *st, bool desired_active) {
    return st && (st->active != desired_active);
}

/* 计算低电量模式大核/超大核甜点频率上限（MHz）；关闭 LPM 返回 0（不限制）。 */
static inline int opd2404_lpm_cpu_cap_mhz(bool lpm_enabled, int configured_mhz) {
    if (!lpm_enabled) return 0;
    int cap = (configured_mhz > 0) ? configured_mhz : OPD2404_LPM_CPU_SWEETSPOT_MHZ;
    if (cap < OPD2404_LPM_CPU_MIN_CAP_MHZ) cap = OPD2404_LPM_CPU_MIN_CAP_MHZ;
    if (cap > OPD2404_LPM_CPU_MAX_CAP_MHZ) cap = OPD2404_LPM_CPU_MAX_CAP_MHZ;
    return cap;
}

/* 保留用户显式设置 0（关闭限频）语义的扩展版本 */
static inline int opd2404_lpm_cpu_cap_mhz_ex(bool lpm_enabled, bool have_cfg, int configured_mhz) {
    if (!lpm_enabled) return 0;
    if (have_cfg && configured_mhz == 0) return 0;
    return opd2404_lpm_cpu_cap_mhz(lpm_enabled, configured_mhz);
}

/* 将内核 mTPL 温控压力等级（0..4）映射为 macOS OSThermalPressureLevel。 */
static inline uint64_t opd2404_thermal_pressure_from_level(int raw_level) {
    if (raw_level < 0) return OPD2404_THERMAL_PRESSURE_UNKNOWN;
    if (raw_level == 0) return PAD_THERMAL_PRESSURE_NOMINAL;
    if (raw_level == 1) return PAD_THERMAL_PRESSURE_MODERATE;
    if (raw_level == 2) return PAD_THERMAL_PRESSURE_HEAVY;
    if (raw_level == 3) return PAD_THERMAL_PRESSURE_TRAPPING;
    return PAD_THERMAL_PRESSURE_SLEEPING;
}

static inline bool opd2404_thermal_pressure_should_post(uint64_t last, uint64_t next) {
    return next != OPD2404_THERMAL_PRESSURE_UNKNOWN && next != last;
}

#endif /* OPD2404_POWER_POLICY_H */
