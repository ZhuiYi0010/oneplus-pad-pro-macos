/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）四向自动旋屏与传感器解析纯 C 策略引擎。
 * 无框架依赖，C11 / C++17 通用，供 pad-rotated.m 与主机单元测试共用。
 */
#ifndef OPD2404_AUTO_ROTATE_POLICY_H
#define OPD2404_AUTO_ROTATE_POLICY_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

#define OPD2404_ROTATE_APP_ID        "org.opd2404.rotated"
#define OPD2404_ROTATE_LOCK_KEY      "Locked"
#define OPD2404_ROTATE_NOTIFY        "org.opd2404.rotated.prefs"

#define OPD2404_ROTATE_SETTLE_MS     600ULL
#define OPD2404_ROTATE_INTERVAL_MS   1000ULL
#define OPD2404_ROTATE_DETACH_MS     1500ULL
#define OPD2404_ACCEL_STALE_MS       3000ULL

/* 重力方向分类阈值（毫 m/s^2，1g ≈ 9810） */
#define OPD2404_ACCEL_FLAT_Z_MILLI   7600   /* |z| 超过此值且平面分量不足视为平放，保持现状 */
#define OPD2404_ACCEL_MIN_AXIS_MILLI 5600   /* 主轴绝对值下限，防止桌面微倾误触发 */
#define OPD2404_ACCEL_HYST_RATIO_NUM 14     /* 主轴需大于次轴的 1.4 倍（45° 对角死区防抖） */
#define OPD2404_ACCEL_HYST_RATIO_DEN 10

enum PadUpEdge {
    PAD_EDGE_NONE   = -1,
    PAD_EDGE_TOP    = 0,   /* 默认横屏（顶部朝上） */
    PAD_EDGE_LEFT   = 1,   /* 左侧朝上 */
    PAD_EDGE_BOTTOM = 2,   /* 倒置横屏（底部朝上） */
    PAD_EDGE_RIGHT  = 3,   /* 右侧朝上 */
};

typedef struct {
    bool valid;
    unsigned suid;
    unsigned events;
    int32_t x_milli;
    int32_t y_milli;
    int32_t z_milli;
    unsigned status;
} PadAccelReading;

typedef struct {
    bool valid;
    unsigned started;
    unsigned reports;
    unsigned errors;
    unsigned last_mlux;
} PadAlsReading;

typedef struct {
    uint16_t edge_degrees[4];   /* TOP, LEFT, BOTTOM, RIGHT 对应的 CGDisplayRotation 度数 */
    uint64_t settle_ms;
    uint64_t min_interval_ms;
    uint64_t detach_hold_ms;
} PadRotateConfig;

typedef struct {
    bool has_sample;
    unsigned last_events;
    uint64_t last_update_ms;
} PadAccelFreshness;

static inline void opd2404_accel_freshness_init(PadAccelFreshness *f) {
    if (!f) return;
    memset(f, 0, sizeof(*f));
}

/*
 * 加速度计事件新鲜度守卫：仅当事件计数递增或处于短时防抖窗口内（<= stale_ms）视为有效；
 * 当传感器停止上报超过 stale_ms 时返回 false，调用方维持当前屏幕方向不乱跳。
 */
static inline bool opd2404_accel_sample_is_fresh(PadAccelFreshness *f, unsigned events,
                                                 uint64_t now_ms, uint64_t stale_ms) {
    if (!f || events == 0u) return false;
    if (!f->has_sample || events != f->last_events) {
        f->has_sample = true;
        f->last_events = events;
        f->last_update_ms = now_ms;
        return true;
    }
    if (now_ms < f->last_update_ms) return false;
    return (now_ms - f->last_update_ms) <= stale_ms;
}

typedef struct {
    int current_degrees;        /* 当前已显示角度（0/90/180/270），未知为 -1 */
    int last_requested;         /* 最近一次请求切换的角度，未知为 -1 */
    int pending_edge;           /* 正在防抖确认的边缘 */
    uint64_t pending_since_ms;
    bool has_changed;
    uint64_t last_change_ms;
    bool cover_attached;
    bool detach_hold_active;
    uint64_t detach_until_ms;
    bool locked;
} PadRotateState;

static inline bool opd2404_rot_valid_deg(int deg) {
    return deg == 0 || deg == 90 || deg == 180 || deg == 270;
}

static inline void opd2404_rotate_default_config(PadRotateConfig *cfg) {
    if (!cfg) return;
    /* OPD2404 实测 CGDisplayRotation：90° 时菜单栏位于物理右边缘（USB-C 侧），270° 位于物理左边缘 */
    cfg->edge_degrees[PAD_EDGE_TOP]    = 0u;
    cfg->edge_degrees[PAD_EDGE_RIGHT]  = 90u;
    cfg->edge_degrees[PAD_EDGE_BOTTOM] = 180u;
    cfg->edge_degrees[PAD_EDGE_LEFT]   = 270u;
    cfg->settle_ms = OPD2404_ROTATE_SETTLE_MS;
    cfg->min_interval_ms = OPD2404_ROTATE_INTERVAL_MS;
    cfg->detach_hold_ms = OPD2404_ROTATE_DETACH_MS;
}

static inline bool opd2404_rotate_parse_map(const char *spec, uint16_t out_deg[4]) {
    if (!spec || !out_deg) return false;
    int vals[4];
    const char *p = spec;
    for (int i = 0; i < 4; ++i) {
        if (*p < '0' || *p > '9') return false;
        char *end = NULL;
        long v = strtol(p, &end, 10);
        if (end == p || !opd2404_rot_valid_deg((int)v)) return false;
        vals[i] = (int)v;
        if (i < 3) {
            if (*end != ',') return false;
            p = end + 1;
        } else {
            if (*end != '\0') return false;
        }
    }
    for (int i = 0; i < 4; ++i) out_deg[i] = (uint16_t)vals[i];
    return true;
}

static inline void opd2404_rotate_init(PadRotateState *st) {
    if (!st) return;
    memset(st, 0, sizeof(*st));
    st->current_degrees = -1;
    st->last_requested = -1;
    st->pending_edge = PAD_EDGE_NONE;
}

static inline const char *opd2404_edge_name(int edge) {
    switch (edge) {
        case PAD_EDGE_TOP:    return "top";
        case PAD_EDGE_LEFT:   return "left";
        case PAD_EDGE_BOTTOM: return "bottom";
        case PAD_EDGE_RIGHT:  return "right";
        default:              return "none";
    }
}

static inline int32_t opd2404_abs_i32(int32_t v) {
    return v < 0 ? (v == INT32_MIN ? INT32_MAX : -v) : v;
}

/*
 * 解析 hw.opd2404_sensors_status 中如下格式的加速度计行：
 *   accel(icm4x607): suid=1 ev=42 m_s2_milli=(120,-9750,800) st=0
 */
static inline bool opd2404_is_docked_cover_transport(const char *transport,
                                                     bool has_attach_prop,
                                                     bool attach_prop) {
    if (has_attach_prop) return attach_prop;
    return transport != NULL && strcmp(transport, "Serial") == 0;
}

static inline void opd2404_rotate_notify_failed(PadRotateState *st, uint64_t now_ms) {
    if (!st) return;
    st->last_requested = st->current_degrees;
    st->has_changed = true;
    st->last_change_ms = now_ms;
}

static inline bool opd2404_parse_accel_status(const char *report, PadAccelReading *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    if (!report) return false;

    /* 若传感器服务离线（ssc 未就绪或 stage < 3），拒绝消费冻结的陈旧样本 */
    if (strstr(report, "ssc(0x190): found=0") != NULL) return false;
    const char *stage_p = strstr(report, "OPD2404 sensors: stage=");
    if (stage_p) {
        char *stage_end = NULL;
        long stg = strtol(stage_p + 23, &stage_end, 10);
        if (stage_end != stage_p + 23 && stg < 3) return false;
    }

    const char *p = strstr(report, "accel(");
    if (!p) return false;
    const char *suid_p = strstr(p, "suid=");
    const char *ev_p = strstr(p, "ev=");
    const char *vec_p = strstr(p, "m_s2_milli=(");
    if (!suid_p || !ev_p || !vec_p) return false;

    /* 避免跨行误匹配后续传感器 */
    const char *nl = strchr(p, '\n');
    if (nl && (suid_p > nl || ev_p > nl || vec_p > nl)) return false;

    char *end = NULL;
    unsigned long suid = strtoul(suid_p + 5, &end, 10);
    if (end == suid_p + 5) return false;
    unsigned long ev = strtoul(ev_p + 3, &end, 10);
    if (end == ev_p + 3) return false;

    const char *q = vec_p + 12;
    long x = strtol(q, &end, 10);
    if (end == q || *end != ',') return false;
    q = end + 1;
    long y = strtol(q, &end, 10);
    if (end == q || *end != ',') return false;
    q = end + 1;
    long z = strtol(q, &end, 10);
    if (end == q || *end != ')') return false;

    unsigned long st = 0;
    const char *st_p = strstr(end, "st=");
    if (st_p && (!nl || st_p < nl)) {
        st = strtoul(st_p + 3, NULL, 10);
    }

    out->suid = (unsigned)suid;
    out->events = (unsigned)ev;
    out->x_milli = (int32_t)x;
    out->y_milli = (int32_t)y;
    out->z_milli = (int32_t)z;
    out->status = (unsigned)st;
    out->valid = (out->suid != 0u && out->events > 0u);
    return out->valid;
}

/*
 * 解析 hw.opd2404_sensors_status 中 ALS HID 诊断行：
 *   als_hid: started=1 reports=12 errors=0 feat_get=1 feat_set=1 last_mlux=125000
 */
static inline bool opd2404_parse_als_hid_status(const char *report, PadAlsReading *out) {
    if (!out) return false;
    memset(out, 0, sizeof(*out));
    if (!report) return false;

    const char *p = strstr(report, "als_hid:");
    if (!p) return false;
    const char *nl = strchr(p, '\n');

    const char *s_p = strstr(p, "started=");
    const char *r_p = strstr(p, "reports=");
    const char *e_p = strstr(p, "errors=");
    const char *m_p = strstr(p, "last_mlux=");
    if (!s_p || !r_p || !e_p || !m_p) return false;
    if (nl && (s_p > nl || r_p > nl || e_p > nl || m_p > nl)) return false;

    char *end = NULL;
    out->started = (unsigned)strtoul(s_p + 8, &end, 10);
    if (end == s_p + 8) return false;
    out->reports = (unsigned)strtoul(r_p + 8, &end, 10);
    if (end == r_p + 8) return false;
    out->errors = (unsigned)strtoul(e_p + 7, &end, 10);
    if (end == e_p + 7) return false;
    out->last_mlux = (unsigned)strtoul(m_p + 10, &end, 10);
    if (end == m_p + 10) return false;
    out->valid = true;
    return true;
}

/*
 * 由三轴毫 m/s^2 重力加速度分类哪条边朝上（返回 PAD_EDGE_*）。
 * 面板处于水平平放或 45° 对角过渡带时返回 PAD_EDGE_NONE，调用方应维持当前屏幕方向。
 */
static inline int opd2404_classify_gravity_edge(int32_t x_milli, int32_t y_milli, int32_t z_milli) {
    int32_t ax = opd2404_abs_i32(x_milli);
    int32_t ay = opd2404_abs_i32(y_milli);
    int32_t az = opd2404_abs_i32(z_milli);

    /* 过大的异常读数或接近水平放置时，保持当前方向不误转 */
    if (az >= OPD2404_ACCEL_FLAT_Z_MILLI && ax < OPD2404_ACCEL_MIN_AXIS_MILLI &&
        ay < OPD2404_ACCEL_MIN_AXIS_MILLI) {
        return PAD_EDGE_NONE;
    }

    /*
     * OPD2404 原生竖屏传感器坐标系（icm4x607 orient: -x, -y, +z）：
     * - 正向横屏立放（前摄 Top 边朝上，USB-C 在右，磁吸口在下）：x_milli ≈ -9810, y_milli ≈ 0
     * - 倒置横屏立放（磁吸 Bottom 边朝上）：x_milli ≈ +9810, y_milli ≈ 0
     * - 右侧朝上竖屏（USB-C Right 边朝上）：y_milli ≈ +9810, x_milli ≈ 0
     * - 左侧朝上竖屏（无接口 Left 边朝上）：y_milli ≈ -9810, x_milli ≈ 0
     */
    if (ax >= OPD2404_ACCEL_MIN_AXIS_MILLI &&
        (int64_t)ax * OPD2404_ACCEL_HYST_RATIO_DEN >= (int64_t)ay * OPD2404_ACCEL_HYST_RATIO_NUM &&
        (int64_t)ax * 10 >= (int64_t)az * 9) {
        return (x_milli <= 0) ? PAD_EDGE_TOP : PAD_EDGE_BOTTOM;
    }

    if (ay >= OPD2404_ACCEL_MIN_AXIS_MILLI &&
        (int64_t)ay * OPD2404_ACCEL_HYST_RATIO_DEN >= (int64_t)ax * OPD2404_ACCEL_HYST_RATIO_NUM &&
        (int64_t)ay * 10 >= (int64_t)az * 9) {
        return (y_milli >= 0) ? PAD_EDGE_RIGHT : PAD_EDGE_LEFT;
    }

    return PAD_EDGE_NONE;
}

static inline void opd2404_rotate_set_cover(PadRotateState *st, bool attached,
                                            const PadRotateConfig *cfg, uint64_t now_ms) {
    if (!st || !cfg) return;
    if (st->cover_attached && !attached) {
        st->detach_hold_active = (cfg->detach_hold_ms > 0ULL);
        st->detach_until_ms = now_ms + cfg->detach_hold_ms;
        st->pending_edge = PAD_EDGE_NONE;
    } else if (attached) {
        st->detach_hold_active = false;
        st->pending_edge = PAD_EDGE_NONE;
        /* 物理吸合磁吸键盘瞬间立即归位横屏，不受此前重力旋转冷却限制 */
        if (!st->cover_attached) st->has_changed = false;
    }
    st->cover_attached = attached;
}

static inline void opd2404_rotate_set_locked(PadRotateState *st, bool locked) {
    if (!st) return;
    st->locked = locked;
    if (locked) {
        st->pending_edge = PAD_EDGE_NONE;
    }
}

static inline void opd2404_rotate_note_shown(PadRotateState *st, int shown_deg) {
    if (!st || !opd2404_rot_valid_deg(shown_deg)) return;
    st->current_degrees = shown_deg;
}

/*
 * 单步旋屏决策：返回应切换的目标角度（0/90/180/270），或返回 -1 表示维持现状。
 */
static inline int opd2404_rotate_step(PadRotateState *st, const PadRotateConfig *cfg,
                                      int edge, uint64_t now_ms) {
    if (!st || !cfg) return -1;

    /* 1. 磁吸键盘已连接时强制归位至 0° 横屏（不受自动旋转锁限制，便于直接打字） */
    if (st->cover_attached) {
        int dock_deg = (int)cfg->edge_degrees[PAD_EDGE_TOP];
        if (st->current_degrees != dock_deg && st->last_requested != dock_deg) {
            if (st->has_changed && now_ms >= st->last_change_ms &&
                (now_ms - st->last_change_ms) < cfg->min_interval_ms) {
                return -1;
            }
            st->last_requested = dock_deg;
            st->has_changed = true;
            st->last_change_ms = now_ms;
            return dock_deg;
        }
        return -1;
    }

    /* 2. 拆下磁吸键盘后的短时防抖窗口，防止拔下瞬间的晃动触发误旋转 */
    if (st->detach_hold_active) {
        if (now_ms < st->detach_until_ms) {
            return -1;
        }
        st->detach_hold_active = false;
    }

    /* 3. 用户在状态栏锁定了自动旋屏 */
    if (st->locked) {
        return -1;
    }

    /* 4. 平放或对角死区保持当前方向 */
    if (edge < PAD_EDGE_TOP || edge > PAD_EDGE_RIGHT) {
        st->pending_edge = PAD_EDGE_NONE;
        return -1;
    }

    int target_deg = (int)cfg->edge_degrees[edge];
    if (target_deg == st->current_degrees) {
        st->pending_edge = PAD_EDGE_NONE;
        st->last_requested = target_deg;
        return -1;
    }

    /* 5. 连续稳定驻留防抖（默认 600 ms） */
    if (st->pending_edge != edge) {
        st->pending_edge = edge;
        st->pending_since_ms = now_ms;
        return -1;
    }
    if (now_ms < st->pending_since_ms || (now_ms - st->pending_since_ms) < cfg->settle_ms) {
        return -1;
    }

    /* 6. 两次旋转最小冷却间隔（默认 1000 ms） */
    if (st->has_changed && now_ms >= st->last_change_ms &&
        (now_ms - st->last_change_ms) < cfg->min_interval_ms) {
        return -1;
    }

    st->last_requested = target_deg;
    st->has_changed = true;
    st->last_change_ms = now_ms;
    st->pending_edge = PAD_EDGE_NONE;
    return target_deg;
}

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_AUTO_ROTATE_POLICY_H */
