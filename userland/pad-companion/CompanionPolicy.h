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

#define OPD2404_ROTATE_PREFS_DOMAIN      "org.opd2404.rotated"
#define OPD2404_ROTATE_PREFS_KEY         "Locked"
#define OPD2404_ROTATE_PREFS_DEGREES_KEY "LockedDegrees"
#define OPD2404_ROTATE_NOTIFY_NAME       "org.opd2404.rotated.prefs"
#define OPD2404_ROTATE_DID_CHANGE_NOTIFY "org.opd2404.rotated.didChange"

#define OPD2404_OSK_PREFS_DOMAIN         "org.opd2404.osk"
#define OPD2404_OSK_PREFS_MODE_KEY       "OskMode"
#define OPD2404_OSK_NOTIFY_NAME          "org.opd2404.osk.prefs"
#define OPD2404_OSK_MODE_NOTIFY_NAME     "org.opd2404.osk.mode"

/* 与 userland/osk/OskPolicy.h 中 PadOskPresentationCommand 数值严格保持一致 */
enum PadCompanionOskPresentationCommand {
    OPD2404_OSK_CMD_TOGGLE_PRESENTATION = 0,
    OPD2404_OSK_CMD_DOCKED = 1,
    OPD2404_OSK_CMD_FLOATING = 2,
    OPD2404_OSK_CMD_TOGGLE_LAYOUT_STYLE = 3,
    OPD2404_OSK_CMD_TOGGLE_VISIBILITY = 4
};

static inline uint64_t opd2404_osk_command_for_mode_key(const char *mode_key) {
    if (!mode_key || !*mode_key) return OPD2404_OSK_CMD_DOCKED;
    if (strcmp(mode_key, "floating") == 0) return OPD2404_OSK_CMD_FLOATING;
    if (strcmp(mode_key, "layout") == 0) return OPD2404_OSK_CMD_TOGGLE_LAYOUT_STYLE;
    if (strcmp(mode_key, "toggle") == 0) return OPD2404_OSK_CMD_TOGGLE_PRESENTATION;
    /* "docked" 与 "portrait" 均切回停靠自适应态（竖屏自动底部全宽、横屏底部停靠） */
    return OPD2404_OSK_CMD_DOCKED;
}

#define OPD2404_TORCH_BIN_PATH          "/private/var/ngpu/bin/pad-torch"
#define OPD2404_SYSCTL_POGO_MAC_KEYS    "hw.opd2404_pogo_mac_mods"
#define OPD2404_SYSCTL_PANEL_AUTO_MIN   "hw.opd2404_panel_auto_min_hz"
#define OPD2404_SYSCTL_TOUCH_ROTATION   "hw.opd2404_touch_rotation"
#define OPD2404_SYSCTL_CHARGE_LIMIT_PCT     "hw.opd2404_charge_limit_pct"
#define OPD2404_SYSCTL_CHARGE_POLICY_STATUS "hw.opd2404_charge_policy_status"
#define OPD2404_SYSCTL_CRASHLOG_STATUS      "hw.opd2404_crashlog_status"
#define OPD2404_SYSCTL_PEN_STATUS           "hw.opd2404_pen_status"
#define OPD2404_SYSCTL_NIGHT_SHIFT_K        "hw.opd2404_night_shift_kelvin"

#define OPD2404_COMPANION_PREF_KEEP_AWAKE      "KeepAwake"
#define OPD2404_COMPANION_PREF_REV_MOUSE       "ReverseMouseScroll"
#define OPD2404_COMPANION_PREF_REV_TRACKPAD    "ReverseTrackpadScroll"
#define OPD2404_COMPANION_PREF_SHOW_LIVE_TEXT  "ShowMenuBarTelemetry"
#define OPD2404_COMPANION_PREF_BETA_CHANNEL    "AllowPrereleaseUpdates"
#define OPD2404_COMPANION_PREF_FIT_WINDOWS     "AutoFitRotatedWindows"
#define OPD2404_COMPANION_PREF_OSK_LAYOUT      "OskPreferredLayout"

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

/* 解析 hw.opd2404_pen_status / hw.opd2404_pencil_status（如 present=1 ... pen=1 soc=85 或 attached=1 battery=85） */
static inline bool opd2404_parse_pencil_summary(const char *report, PadPencilSummary *out) {
    if (!out) return false;
    out->present = false;
    out->attached = false;
    out->soc_percent = -1;
    if (!report) return false;

    long pres = 0, pen = 0, soc = -1;
    bool hasPres = opd2404_find_int_field(report, "present", &pres);
    bool hasPen = opd2404_find_int_field(report, "pen", &pen) ||
                  opd2404_find_int_field(report, "attached", &pen) ||
                  opd2404_find_int_field(report, "docked", &pen);
    bool hasSoc = opd2404_find_int_field(report, "soc", &soc) ||
                  opd2404_find_int_field(report, "battery", &soc) ||
                  opd2404_find_int_field(report, "pct", &soc);
    if (!hasPres && hasPen) {
        pres = 1;
        hasPres = true;
    }
    if (!hasPres || !hasPen || !hasSoc) {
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

/* 解析支持可选预发布后缀（如 v0.6.26-beta.1）的语义化版本号 */
static inline bool opd2404_parse_release_tag(const char *s, int out[3], const char **out_pre) {
    if (!s || !out) return false;
    if (out_pre) *out_pre = NULL;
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
        }
    }
    if (*s == '\0') return true;
    if (*s != '-') return false;
    ++s;
    if (*s == '\0') return false;
    const char *pre = s;
    const char *seg_start = pre;
    for (const char *p = pre; ; ++p) {
        if (*p == '.' || *p == '\0') {
            if (p == seg_start) return false;
            if (*p == '\0') break;
            seg_start = p + 1;
            continue;
        }
        bool ok = (*p >= '0' && *p <= '9') || (*p >= 'a' && *p <= 'z') ||
                  (*p >= 'A' && *p <= 'Z') || *p == '-';
        if (!ok) return false;
    }
    if (out_pre) *out_pre = pre;
    return true;
}

static inline int opd2404_compare_prerelease_str(const char *pa, const char *pb) {
    while (*pa && *pb) {
        const char *ea = pa;
        bool na = true;
        while (*ea && *ea != '.') {
            if (*ea < '0' || *ea > '9') na = false;
            ++ea;
        }
        const char *eb = pb;
        bool nb = true;
        while (*eb && *eb != '.') {
            if (*eb < '0' || *eb > '9') nb = false;
            ++eb;
        }
        size_t la = (size_t)(ea - pa);
        size_t lb = (size_t)(eb - pb);
        if (na && nb) {
            const char *za = pa;
            while (za + 1 < ea && *za == '0') ++za;
            const char *zb = pb;
            while (zb + 1 < eb && *zb == '0') ++zb;
            size_t nla = (size_t)(ea - za);
            size_t nlb = (size_t)(eb - zb);
            if (nla != nlb) return nla < nlb ? -1 : 1;
            int cmp = memcmp(za, zb, nla);
            if (cmp != 0) return cmp < 0 ? -1 : 1;
        } else if (na != nb) {
            return na ? -1 : 1;
        } else {
            size_t minl = la < lb ? la : lb;
            int cmp = memcmp(pa, pb, minl);
            if (cmp != 0) return cmp < 0 ? -1 : 1;
            if (la != lb) return la < lb ? -1 : 1;
        }
        if (*ea == '\0' && *eb == '\0') return 0;
        if (*ea == '\0') return -1;
        if (*eb == '\0') return 1;
        pa = ea + 1;
        pb = eb + 1;
    }
    return 0;
}

/* 比较发布标签：兼容 vX.Y.Z 与 vX.Y.Z-<pre>；按 SemVer 2.0 分段比较，同三段号时正式版高于预发布版 */
static inline int opd2404_compare_release_tag(const char *a, const char *b) {
    int va[3], vb[3];
    const char *pa = NULL, *pb = NULL;
    if (!opd2404_parse_release_tag(a, va, &pa) || !opd2404_parse_release_tag(b, vb, &pb)) {
        return -2;
    }
    for (int i = 0; i < 3; ++i) {
        if (va[i] < vb[i]) return -1;
        if (va[i] > vb[i]) return 1;
    }
    if (!pa && !pb) return 0;
    if (!pa && pb) return 1;
    if (pa && !pb) return -1;
    return opd2404_compare_prerelease_str(pa, pb);
}

/* 当 GitHub /releases/latest 返回 404（例如仓库仅有 Pre-release 时）需要回退请求 /releases 列表 */
static inline bool opd2404_should_fallback_to_releases_list(int latest_http_status) {
    return latest_http_status == 404;
}

typedef struct {
    const char *tag_name;
    const char *html_url;
    bool draft;
    bool prerelease;
} PadReleaseCandidate;

/* 从 GitHub /releases 列表中挑选最新有效非草稿版本下标，无有效项返回 -1 */
static inline int opd2404_select_latest_release(const PadReleaseCandidate *items, size_t count) {
    if (!items || count == 0) return -1;
    int best = -1;
    for (size_t i = 0; i < count; ++i) {
        if (items[i].draft || !items[i].tag_name) continue;
        if (opd2404_compare_release_tag(items[i].tag_name, items[i].tag_name) != 0) continue;
        if (best < 0) {
            best = (int)i;
            continue;
        }
        int cmp = opd2404_compare_release_tag(items[i].tag_name, items[best].tag_name);
        if (cmp > 0) {
            best = (int)i;
        }
    }
    return best;
}

/* 按渠道挑选最新有效非草稿版本：关闭预览版渠道时严格排除 prerelease 及含预发布后缀的标签 */
static inline int opd2404_select_latest_release_for_channel(const PadReleaseCandidate *items,
                                                            size_t count,
                                                            bool allow_prerelease) {
    if (!items || count == 0) return -1;
    int best = -1;
    for (size_t i = 0; i < count; ++i) {
        if (items[i].draft || !items[i].tag_name) continue;
        int parsed[3];
        const char *pre = NULL;
        if (!opd2404_parse_release_tag(items[i].tag_name, parsed, &pre)) continue;
        if (!allow_prerelease && (items[i].prerelease || pre != NULL)) continue;
        if (best < 0) {
            best = (int)i;
            continue;
        }
        if (opd2404_compare_release_tag(items[i].tag_name, items[best].tag_name) > 0) {
            best = (int)i;
        }
    }
    return best;
}

/* 手电筒多档亮度钳制、档位归类（0/25/50/75/100）与一键开关目标值 */
static inline int opd2404_torch_clamp_percent(int pct) {
    if (pct < 0) return 0;
    if (pct > 100) return 100;
    return pct;
}

static inline int opd2404_torch_bucket_percent(int current_pct) {
    int p = opd2404_torch_clamp_percent(current_pct);
    if (p == 0) return 0;
    if (p <= 37) return 25;
    if (p <= 62) return 50;
    if (p <= 87) return 75;
    return 100;
}

static inline int opd2404_torch_next_toggle_percent(int current_pct, int default_on_pct) {
    if (current_pct > 0) return 0;
    if (default_on_pct <= 0) return 50;
    return opd2404_torch_clamp_percent(default_on_pct);
}

/* CPU 频率与调度状态解析（对应 hw.opd2404_cpufreq_status） */
typedef struct {
    bool valid;
    int mode;
    int active_gaming;
    int ui_boost;
    int min_mhz;
    int max_mhz;
    int domain_mhz[4];
    int l3_mhz;
} PadCpuFreqSummary;

static inline bool opd2404_parse_uint_prefix(const char *s, int *out_val, const char **out_end) {
    if (!s || !out_val || *s < '0' || *s > '9') return false;
    long val = 0;
    while (*s >= '0' && *s <= '9') {
        val = val * 10 + (*s - '0');
        if (val > 100000L) return false;
        ++s;
    }
    *out_val = (int)val;
    if (out_end) *out_end = s;
    return true;
}

static inline bool opd2404_parse_cpufreq_summary(const char *report, PadCpuFreqSummary *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    for (int i = 0; i < 4; ++i) out->domain_mhz[i] = -1;
    out->l3_mhz = -1;
    if (!report) return false;

    long v = 0;
    if (opd2404_find_int_field(report, "mode", &v)) out->mode = (int)v;
    if (opd2404_find_int_field(report, "game", &v)) out->active_gaming = (int)v;
    if (opd2404_find_int_field(report, "ui", &v)) out->ui_boost = (int)v;

    int found_domains = 0;
    for (int d = 0; d < 4; ++d) {
        char tag[8] = { ' ', 'd', (char)('0' + d), '(', '\0' };
        const char *line = strstr(report, tag);
        if (!line) continue;
        const char *eol = strchr(line, '\n');
        const char *st = strstr(line, "state=");
        if (!st || (eol && st > eol)) continue;
        int mhz = 0;
        const char *end = NULL;
        if (opd2404_parse_uint_prefix(st + 6, &mhz, &end) && end && strncmp(end, "MHz", 3) == 0 && mhz > 0) {
            out->domain_mhz[d] = mhz;
            if (found_domains == 0 || mhz < out->min_mhz) out->min_mhz = mhz;
            if (found_domains == 0 || mhz > out->max_mhz) out->max_mhz = mhz;
            ++found_domains;
        }
    }

    const char *l3 = strstr(report, "L3:");
    if (l3) {
        const char *eol = strchr(l3, '\n');
        const char *at = strchr(l3, '@');
        if (at && (!eol || at < eol)) {
            int mhz = 0;
            const char *end = NULL;
            if (opd2404_parse_uint_prefix(at + 1, &mhz, &end) && end && strncmp(end, "MHz", 3) == 0 && mhz > 0) {
                out->l3_mhz = mhz;
            }
        }
    }

    out->valid = (found_domains > 0);
    return out->valid;
}

/* 充电协议与细粒度状态分类（对应 PadBattery.cpp CaihongCharger.Mode 与 AdapterDetails） */
typedef enum {
    PAD_CHG_PROTO_NONE = 0,
    PAD_CHG_PROTO_USB_HOST = 1,
    PAD_CHG_PROTO_USB_CDP = 2,
    PAD_CHG_PROTO_USB_DCP = 3,
    PAD_CHG_PROTO_USBC = 4,
    PAD_CHG_PROTO_PD_5V = 5,
    PAD_CHG_PROTO_PD_9V = 6,
    PAD_CHG_PROTO_QC_5V = 7,
    PAD_CHG_PROTO_QC_9V = 8
} PadChargerProtocol;

typedef struct {
    bool valid;
    PadChargerProtocol protocol;
    bool fast_charge_enabled;
    bool thermal_suspended;
    int usb_voltage_mv;
    int usb_current_ma;
    int adapter_watts;
} PadChargerDetail;

static inline PadChargerProtocol opd2404_charger_protocol_from_mode(int mode) {
    if (mode >= (int)PAD_CHG_PROTO_USB_HOST && mode <= (int)PAD_CHG_PROTO_QC_9V) {
        return (PadChargerProtocol)mode;
    }
    return PAD_CHG_PROTO_NONE;
}

static inline const char *opd2404_charger_protocol_label(PadChargerProtocol proto, bool chinese) {
    switch (proto) {
        case PAD_CHG_PROTO_PD_9V:
            return chinese ? "USB-C PD 9V 快充" : "USB-C PD 9V Fast";
        case PAD_CHG_PROTO_PD_5V:
            return chinese ? "USB-C PD" : "USB-C PD";
        case PAD_CHG_PROTO_QC_9V:
            return chinese ? "QC 9V 快充" : "QC 9V Fast";
        case PAD_CHG_PROTO_QC_5V:
            return chinese ? "QC 充电" : "Quick Charge";
        case PAD_CHG_PROTO_USBC:
            return chinese ? "USB-C 电源" : "USB-C Power";
        case PAD_CHG_PROTO_USB_DCP:
            return chinese ? "USB 墙充" : "USB Wall";
        case PAD_CHG_PROTO_USB_CDP:
            return chinese ? "USB CDP 接口" : "USB CDP";
        case PAD_CHG_PROTO_USB_HOST:
            return chinese ? "USB 主机供电" : "USB Host";
        case PAD_CHG_PROTO_NONE:
        default:
            return chinese ? "外接电源" : "External Power";
    }
}

/* 识别满电/高温旁路供电或温控暂停充电状态 */
static inline bool opd2404_charger_is_bypass_or_hold(const PadBatteryMetrics *m,
                                                     const PadChargerDetail *chg) {
    if (!m || !m->external_power) return false;
    if (chg && chg->thermal_suspended) return true;
    return !m->is_charging && (m->fully_charged || m->percent >= 99);
}

/* 重装 / 升级维护引导预检状态 */
typedef enum {
    PAD_UPDATE_STATE_UNKNOWN = 0,
    PAD_UPDATE_STATE_UP_TO_DATE = 1,
    PAD_UPDATE_STATE_AVAILABLE = 2,
    PAD_UPDATE_STATE_ERROR = 3
} PadUpdateState;

typedef struct {
    PadUpdateState state;
    bool has_remote_tag;
    bool remote_is_prerelease;
    bool can_reboot_to_menu;
} PadMaintenancePreflight;

static inline PadUpdateState opd2404_classify_update_state(const char *current_ver, const char *remote_tag) {
    if (!current_ver || !remote_tag || !*remote_tag) return PAD_UPDATE_STATE_UNKNOWN;
    int cmp = opd2404_compare_semver(current_ver, remote_tag);
    if (cmp == -2) {
        cmp = opd2404_compare_release_tag(current_ver, remote_tag);
    }
    if (cmp == -1) return PAD_UPDATE_STATE_AVAILABLE;
    if (cmp == 0 || cmp == 1) return PAD_UPDATE_STATE_UP_TO_DATE;
    return PAD_UPDATE_STATE_ERROR;
}

static inline bool opd2404_maintenance_should_suggest_upgrade(const PadMaintenancePreflight *pf) {
    return pf && pf->state == PAD_UPDATE_STATE_AVAILABLE;
}

/* 键盘 Mac 键位归位与屏幕空闲降频 / 提笔防断触策略 */
static inline bool opd2404_panel_idle_drop_is_enabled(int auto_min_hz) {
    return auto_min_hz > 0 && auto_min_hz < 120;
}

static inline int opd2404_panel_idle_drop_toggle_target(int current_auto_min_hz) {
    return opd2404_panel_idle_drop_is_enabled(current_auto_min_hz) ? 120 : 30;
}

static inline int opd2404_pogo_mac_keys_toggle_target(int current_val) {
    return current_val ? 0 : 1;
}

static inline bool opd2404_sysctl_key_is_allowed_write(const char *key) {
    if (!key) return false;
    return strcmp(key, OPD2404_SYSCTL_POGO_MAC_KEYS) == 0 ||
           strcmp(key, OPD2404_SYSCTL_PANEL_AUTO_MIN) == 0 ||
           strcmp(key, OPD2404_SYSCTL_CHARGE_LIMIT_PCT) == 0 ||
           strcmp(key, OPD2404_SYSCTL_NIGHT_SHIFT_K) == 0;
}

/* 硬件级夜览暖色温（0=关闭，2700..6500K；UI 提供 0/4800/3800/3000 四档） */
static inline int opd2404_night_shift_clamp_kelvin(int kelvin) {
    if (kelvin <= 0) return 0;
    if (kelvin < 2700) return 2700;
    if (kelvin > 6500) return 6500;
    return kelvin;
}

static inline int opd2404_night_shift_bucket_kelvin(int kelvin) {
    int k = opd2404_night_shift_clamp_kelvin(kelvin);
    if (k == 0) return 0;
    if (k <= 3400) return 3000;
    if (k <= 4300) return 3800;
    return 4800;
}

static inline bool opd2404_night_shift_is_valid_preset(int kelvin) {
    return kelvin == 0 || kelvin == 3000 || kelvin == 3800 || kelvin == 4800;
}

/* 电池养护上限（60..100%，UI 提供 80/90/100 三档）与充电策略摘要解析 */
static inline int opd2404_charge_limit_clamp_pct(int pct) {
    if (pct <= 0) return 100;
    if (pct < 60) return 60;
    if (pct > 100) return 100;
    return pct;
}

static inline int opd2404_charge_limit_bucket_pct(int pct) {
    int c = opd2404_charge_limit_clamp_pct(pct);
    if (c <= 85) return 80;
    if (c <= 95) return 90;
    return 100;
}

static inline bool opd2404_charge_limit_is_valid_preset(int pct) {
    return pct == 80 || pct == 90 || pct == 100;
}

typedef struct {
    bool valid;
    int limit_pct;          /* 60..100，未知为 -1 */
    int peak_deci_w;        /* 十分之一瓦，未知为 -1 */
    bool holding;           /* 达到养护上限保持/旁路中 */
    char last_proto[32];    /* 拔线后保留的上次充电协议名（"none" 视为空） */
    int last_peak_deci_w;   /* 上次充电峰值功率（十分之一瓦），未知为 -1 */
} PadChargePolicySummary;

static inline bool opd2404_find_token_field(const char *report, const char *key,
                                            char *out_buf, size_t out_cap) {
    if (!report || !key || !out_buf || out_cap < 2) return false;
    out_buf[0] = '\0';
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            const char *v = p + klen + 1;
            size_t n = 0;
            while (v[n] && v[n] != ' ' && v[n] != '\n' && v[n] != '\r' && v[n] != '\t') {
                if (n + 1 >= out_cap) break;
                out_buf[n] = v[n];
                ++n;
            }
            out_buf[n] = '\0';
            return n > 0;
        }
        p += klen;
    }
    return false;
}

static inline bool opd2404_find_int_or_pct_field(const char *report, const char *key, long *out_val) {
    if (opd2404_find_int_field(report, key, out_val)) return true;
    if (!report || !key || !out_val) return false;
    size_t klen = strlen(key);
    const char *p = report;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == report || p[-1] == ' ' || p[-1] == '\n') && p[klen] == '=') {
            const char *v = p + klen + 1;
            if (*v < '0' || *v > '9') return false;
            long val = 0;
            while (*v >= '0' && *v <= '9') {
                val = val * 10 + (*v - '0');
                if (val > 1000000L) return false;
                ++v;
            }
            if (*v == '%' && (v[1] == ' ' || v[1] == '\n' || v[1] == '\0' || v[1] == '\r')) {
                *out_val = val;
                return true;
            }
            return false;
        }
        p += klen;
    }
    return false;
}

static inline bool opd2404_parse_charge_policy_summary(const char *report, PadChargePolicySummary *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    out->limit_pct = -1;
    out->peak_deci_w = -1;
    out->last_peak_deci_w = -1;
    if (!report || !*report) return false;

    long v = 0;
    if (opd2404_find_int_or_pct_field(report, "limit_pct", &v) ||
        opd2404_find_int_or_pct_field(report, "limit", &v)) {
        if (v >= 60 && v <= 100) {
            out->limit_pct = (int)v;
            out->valid = true;
        }
    }
    if (opd2404_find_int_field(report, "peak_mw", &v) && v > 0 && v <= 200000L) {
        out->peak_deci_w = (int)((v + 50L) / 100L);
        out->valid = true;
    } else if (opd2404_find_int_field(report, "peak_w", &v) && v > 0 && v <= 200L) {
        out->peak_deci_w = (int)(v * 10L);
        out->valid = true;
    }
    if ((opd2404_find_int_field(report, "holding", &v) && v != 0) ||
        (opd2404_find_int_field(report, "capped", &v) && v != 0) ||
        (opd2404_find_int_field(report, "bypass", &v) && v != 0) ||
        (opd2404_find_int_field(report, "suspended", &v) && v != 0)) {
        out->holding = true;
        out->valid = true;
    }

    char protoBuf[32] = {0};
    if (opd2404_find_token_field(report, "last_proto", protoBuf, sizeof(protoBuf)) &&
        strcmp(protoBuf, "none") != 0 && strcmp(protoBuf, "-") != 0 &&
        strcmp(protoBuf, "battery") != 0) {
        memcpy(out->last_proto, protoBuf, sizeof(out->last_proto));
        out->valid = true;
    }
    if (opd2404_find_int_field(report, "last_peak_mw", &v) && v > 0 && v <= 200000L) {
        out->last_peak_deci_w = (int)((v + 50L) / 100L);
        out->valid = true;
    }
    return out->valid;
}

/* 管理员授权子进程执行结果分类（Codex-R2-34 / Codex-R3-D09：核验启动、退出码与配置回读） */
typedef enum {
    PAD_PRIV_OK = 0,
    PAD_PRIV_CANCELLED = 1,
    PAD_PRIV_LAUNCH_FAILED = 2,
    PAD_PRIV_EXEC_FAILED = 3,
    PAD_PRIV_VERIFY_MISMATCH = 4,
    PAD_PRIV_VERIFY_READ_FAILED = 5
} PadPrivExecOutcome;

static inline PadPrivExecOutcome opd2404_classify_priv_exec_ex(
    bool launched, int exit_status, bool user_cancelled,
    bool verify_requested, bool has_readback, int expected_val, int actual_val) {
    if (!launched) return PAD_PRIV_LAUNCH_FAILED;
    if (exit_status != 0) {
        return user_cancelled ? PAD_PRIV_CANCELLED : PAD_PRIV_EXEC_FAILED;
    }
    if (verify_requested) {
        if (!has_readback) return PAD_PRIV_VERIFY_READ_FAILED;
        if (actual_val != expected_val) return PAD_PRIV_VERIFY_MISMATCH;
    }
    return PAD_PRIV_OK;
}

static inline PadPrivExecOutcome opd2404_classify_priv_exec(
    bool launched, int exit_status, bool user_cancelled,
    bool has_readback, int expected_val, int actual_val) {
    return opd2404_classify_priv_exec_ex(
        launched, exit_status, user_cancelled,
        has_readback, has_readback, expected_val, actual_val);
}

/* 屏幕方向角度校验与旋屏后越界窗口几何收拢计算（AX 左上角坐标系） */
typedef struct {
    double x;
    double y;
    double width;
    double height;
} PadRectD;

static inline bool opd2404_rotate_deg_is_valid(int deg) {
    return deg == 0 || deg == 90 || deg == 180 || deg == 270;
}

static inline bool opd2404_fit_window_rect(PadRectD vis, PadRectD win, PadRectD *out) {
    if (!out || vis.width <= 1.0 || vis.height <= 1.0 || win.width <= 1.0 || win.height <= 1.0) {
        return false;
    }
    double nw = win.width > vis.width ? vis.width : win.width;
    double nh = win.height > vis.height ? vis.height : win.height;
    double nx = win.x;
    double ny = win.y;
    if (nx + nw > vis.x + vis.width) nx = vis.x + vis.width - nw;
    if (nx < vis.x) nx = vis.x;
    if (ny + nh > vis.y + vis.height) ny = vis.y + vis.height - nh;
    if (ny < vis.y) ny = vis.y;

    double dx = nx - win.x; if (dx < 0.0) dx = -dx;
    double dy = ny - win.y; if (dy < 0.0) dy = -dy;
    double dw = nw - win.width; if (dw < 0.0) dw = -dw;
    double dh = nh - win.height; if (dh < 0.0) dh = -dh;
    if (dx <= 1.0 && dy <= 1.0 && dw <= 1.0 && dh <= 1.0) {
        return false;
    }
    out->x = nx;
    out->y = ny;
    out->width = nw;
    out->height = nh;
    return true;
}

#endif /* OPD2404_COMPANION_POLICY_H */
