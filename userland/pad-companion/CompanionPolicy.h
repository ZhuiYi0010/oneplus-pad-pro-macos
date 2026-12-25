/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）状态栏控制面板核心纯 C 策略与遥测计算模块。
 * 无框架依赖，供 PadCompanion.m 包含及主机侧 C11/C++17 单元测试直接编译验证。
 */
#ifndef OPD2404_COMPANION_POLICY_H
#define OPD2404_COMPANION_POLICY_H

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define OPD2404_ROTATE_PREFS_DOMAIN "org.opd2404.rotated"
#define OPD2404_ROTATE_PREFS_KEY    "Locked"
#define OPD2404_ROTATE_NOTIFY_NAME  "org.opd2404.rotated.prefs"

#define OPD2404_COMPANION_PREF_KEEP_AWAKE      "KeepAwake"
#define OPD2404_COMPANION_PREF_REV_MOUSE       "ReverseMouseScroll"
#define OPD2404_COMPANION_PREF_REV_TRACKPAD    "ReverseTrackpadScroll"
#define OPD2404_COMPANION_PREF_SHOW_LIVE_TEXT  "ShowMenuBarTelemetry"

typedef struct {
    int percent;          /* 0..100, <0 表示未知 */
    bool external_power;
    bool is_charging;
    bool fully_charged;
    int voltage_mv;       /* 毫伏，<=0 未知 */
    int current_ma;       /* 毫安，正为充、负为放，0 未知 */
    int temp_deci_c;      /* 十分之一摄氏度，INT32_MIN 未知 */
} PadBatteryMetrics;

typedef struct {
    int power_deci_w;     /* 十分之一瓦（绝对值），<0 未知 */
    bool fast_charge;     /* 充电功率 >= 18.0 W */
    bool valid_temp;
    int temp_deci_c;
} PadBatteryDerived;

typedef struct {
    uint64_t user;
    uint64_t system;
    uint64_t idle;
    uint64_t nice;
    bool valid;
} PadCpuTicks;

static inline int opd2404_clamp_percent(int cur, int max_val) {
    if (max_val <= 0 || cur < 0) return -1;
    int64_t pct = ((int64_t)cur * 100) / (int64_t)max_val;
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return (int)pct;
}

static inline PadBatteryDerived opd2404_derive_battery(const PadBatteryMetrics *m) {
    PadBatteryDerived out;
    out.power_deci_w = -1;
    out.fast_charge = false;
    out.valid_temp = false;
    out.temp_deci_c = 0;
    if (!m) return out;

    if (m->voltage_mv > 0 && m->current_ma != 0) {
        int64_t v = (int64_t)m->voltage_mv;
        int64_t a = (int64_t)(m->current_ma < 0 ? -(int64_t)m->current_ma : (int64_t)m->current_ma);
        /* P(0.1W) = round(V(mV) * |I(mA)| / 100000) */
        int64_t dw = (v * a + 50000) / 100000;
        if (dw > 0 && dw <= 2000) { /* 合理上限 200.0 W */
            out.power_deci_w = (int)dw;
            if (m->is_charging && dw >= 180) {
                out.fast_charge = true;
            }
        }
    }

    if (m->temp_deci_c > -400 && m->temp_deci_c < 1200) {
        out.valid_temp = true;
        out.temp_deci_c = m->temp_deci_c;
    }
    return out;
}

/* PadBattery.cpp 按 IOPMPowerSource 规范上报 deci-Kelvin: (centi_c + 27315) / 10 */
static inline int opd2404_normalize_battery_temp_deci_c(int raw_deci_k) {
    if (raw_deci_k < 2331 || raw_deci_k > 3932) return INT32_MIN;
    int centi_c = raw_deci_k * 10 - 27315;
    return (centi_c >= 0) ? ((centi_c + 5) / 10) : ((centi_c - 5) / 10);
}

/* 返回 0..100 的 CPU 占用百分比，样本无效或增量归零时返回 -1 */
static inline int opd2404_cpu_usage_percent(const PadCpuTicks *prev, const PadCpuTicks *curr) {
    if (!prev || !curr || !prev->valid || !curr->valid) return -1;
    if (curr->user < prev->user || curr->system < prev->system ||
        curr->idle < prev->idle || curr->nice < prev->nice) {
        return -1;
    }
    double du = (double)(curr->user - prev->user);
    double ds = (double)(curr->system - prev->system);
    double di = (double)(curr->idle - prev->idle);
    double dn = (double)(curr->nice - prev->nice);
    double total = du + ds + di + dn;
    if (total <= 0.0) return -1;
    double busy = du + ds + dn;
    int pct = (int)((busy * 100.0 / total) + 0.5);
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return pct;
}

/* 根据发送者设备特征判断是否应反转当前滚轮事件 */
static inline bool opd2404_should_reverse_scroll(bool is_trackpad, bool reverse_mouse, bool reverse_trackpad) {
    return is_trackpad ? reverse_trackpad : reverse_mouse;
}

/* 识别触控板来源：优先匹配 HIDScrollAccelerationType 或多点触控板驱动类名，回退连续手势阶段 */
static inline bool opd2404_classify_trackpad(const char *accel_type, const char *driver_class,
                                             bool continuous_scroll, bool has_phase) {
    if (accel_type && strcmp(accel_type, "HIDTrackpadScrollAcceleration") == 0) return true;
    if (driver_class &&
        (strcmp(driver_class, "AppleMultitouchTrackpadHIDEventDriver") == 0 ||
         strcmp(driver_class, "PadPogoTrackpadHid") == 0)) {
        return true;
    }
    if (accel_type && accel_type[0] != '\0') return false;
    return continuous_scroll && has_phase;
}

#endif /* OPD2404_COMPANION_POLICY_H */
