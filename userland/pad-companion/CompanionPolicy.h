/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）状态栏控制面板核心纯 C 策略与遥测计算模块。
 * 无框架依赖，供 PadCompanion.m 包含及主机侧 C11/C++17 单元测试直接编译验证。
 */
#ifndef OPD2404_COMPANION_POLICY_H
#define OPD2404_COMPANION_POLICY_H

#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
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

typedef struct {
    bool has_cpu;
    int cpu_deci_c;       /* CPU 各簇中最高实时温度（十分之一摄氏度） */
    bool has_gpu;
    int gpu_deci_c;       /* GPU 实时温度（十分之一摄氏度） */
} PadThermalSummary;

typedef struct {
    bool present;
    bool attached;
    int soc_percent;      /* 0..100，未知为 -1 */
} PadPencilSummary;

static inline bool opd2404_parse_deci_temp_token(const char *s, int *out_deci) {
    if (!s || !out_deci || *s == '-' || *s == '\0') {
        /* 单独的 '-' 表示无效温度，但需放行负数温度如 -5.0 */
        if (!s || !out_deci || *s == '\0') return false;
        if (*s == '-' && (s[1] < '0' || s[1] > '9')) return false;
    }
    int sign = 1;
    if (*s == '-') {
        sign = -1;
        ++s;
    }
    if (*s < '0' || *s > '9') return false;
    long whole = 0;
    while (*s >= '0' && *s <= '9') {
        whole = whole * 10 + (*s - '0');
        if (whole > 200) return false;
        ++s;
    }
    long frac = 0;
    if (*s == '.') {
        ++s;
        if (*s < '0' || *s > '9') return false;
        frac = *s - '0';
        ++s;
    }
    if (*s != '/' && *s != ' ' && *s != '\n' && *s != '\0') return false;
    int deci = (int)(whole * 10 + frac) * sign;
    if (deci < -400 || deci > 1500) return false;
    *out_deci = deci;
    return true;
}

static inline bool opd2404_find_thermal_group_deci(const char *report, const char *key, int *out_deci) {
    if (!report || !key || !out_deci) return false;
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            return opd2404_parse_deci_temp_token(p + klen + 1, out_deci);
        }
        p += klen;
    }
    return false;
}

/* 解析 hw.opd2404_thermal_status 中 d0..d3/cpuss/gpu 实时温度 */
static inline bool opd2404_parse_thermal_summary(const char *report, PadThermalSummary *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    if (!report) return false;

    static const char *const cpu_keys[5] = { "d0", "d1", "d2", "d3", "cpuss" };
    for (int i = 0; i < 5; ++i) {
        int val = 0;
        if (opd2404_find_thermal_group_deci(report, cpu_keys[i], &val)) {
            if (!out->has_cpu || val > out->cpu_deci_c) {
                out->has_cpu = true;
                out->cpu_deci_c = val;
            }
        }
    }
    int gpu_val = 0;
    if (opd2404_find_thermal_group_deci(report, "gpu", &gpu_val)) {
        out->has_gpu = true;
        out->gpu_deci_c = gpu_val;
    }
    return out->has_cpu || out->has_gpu;
}

static inline bool opd2404_find_int_field(const char *report, const char *key, long *out_val) {
    if (!report || !key || !out_val) return false;
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            const char *v = p + klen + 1;
            int sign = 1;
            if (*v == '-') {
                sign = -1;
                ++v;
            }
            if (*v < '0' || *v > '9') return false;
            long val = 0;
            while (*v >= '0' && *v <= '9') {
                val = val * 10 + (*v - '0');
                if (val > 1000000L) return false;
                ++v;
            }
            if (*v != ' ' && *v != '\n' && *v != '\0' && *v != '\r') return false;
            *out_val = val * sign;
            return true;
        }
        p += klen;
    }
    return false;
}

/* 解析 hw.opd2404_pencil_status（如 present=1 ... pen=1 soc=85） */
static inline bool opd2404_parse_pencil_summary(const char *report, PadPencilSummary *out) {
    if (!out) return false;
    out->present = false;
    out->attached = false;
    out->soc_percent = -1;
    if (!report) return false;

    long pres = 0, pen = 0, soc = -1;
    if (!opd2404_find_int_field(report, "present", &pres) ||
        !opd2404_find_int_field(report, "pen", &pen) ||
        !opd2404_find_int_field(report, "soc", &soc)) {
        return false;
    }
    if ((pres != 0 && pres != 1) || (pen != 0 && pen != 1)) return false;

    out->present = (pres == 1);
    out->attached = (out->present && pen == 1);
    out->soc_percent = (soc >= 0 && soc <= 100) ? (int)soc : -1;
    return out->present;
}

static inline bool opd2404_parse_semver3(const char *s, int out[3]) {
    if (!s || !out) return false;
    if (*s == 'v' || *s == 'V') ++s;
    for (int i = 0; i < 3; ++i) {
        if (*s < '0' || *s > '9') return false;
        long val = 0;
        while (*s >= '0' && *s <= '9') {
            val = val * 10 + (*s - '0');
            if (val > 999999) return false;
            ++s;
        }
        out[i] = (int)val;
        if (i < 2) {
            if (*s != '.') return false;
            ++s;
        } else if (*s != '\0') {
            return false;
        }
    }
    return true;
}

/* 仅放行本项目官方 GitHub Releases 链接，防止异常响应跳转到非预期域名 */
static inline bool opd2404_is_safe_release_url(const char *url) {
    static const char prefix[] = "https://github.com/xin1104/oneplus-pad-pro-macos/releases";
    const size_t plen = sizeof(prefix) - 1;
    if (!url || strncmp(url, prefix, plen) != 0) return false;
    char next = url[plen];
    return next == '\0' || next == '/';
}

/* 比较语义化版本号：a < b 返回 -1，a == b 返回 0，a > b 返回 1；格式无效返回 -2 */
static inline int opd2404_compare_semver(const char *a, const char *b) {
    int va[3], vb[3];
    if (!opd2404_parse_semver3(a, va) || !opd2404_parse_semver3(b, vb)) return -2;
    for (int i = 0; i < 3; ++i) {
        if (va[i] < vb[i]) return -1;
        if (va[i] > vb[i]) return 1;
    }
    return 0;
}

#endif /* OPD2404_COMPANION_POLICY_H */
