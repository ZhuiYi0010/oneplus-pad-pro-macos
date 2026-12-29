/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）触控屏与手写笔四向坐标旋转纯整数模块。
 * 无标准库依赖，C11 / C++17 通用，供内核触控驱动（-mgeneral-regs-only）与主机单元测试共用。
 *
 * 旋转角度沿用 CoreGraphics CGDisplayRotation() 顺时针语义（0 / 90 / 180 / 270）：
 *   - 0°   （顶部朝上，默认横屏）：(x, y)               -> 桌面尺寸 w x h
 *   - 90°  （左侧朝上，竖屏）：    (h - 1 - y, x)       -> 桌面尺寸 h x w
 *   - 180° （底部朝上，倒置横屏）：(w - 1 - x, h - 1 - y) -> 桌面尺寸 w x h
 *   - 270° （右侧朝上，竖屏）：    (y, w - 1 - x)       -> 桌面尺寸 h x w
 *
 * 新旋转角度仅在无触点或新一次按下时锁存生效（opd2404_touch_rot_latch），
 * 绝不在拖拽途中切换映射，防止指针跨屏跳变。
 */
#ifndef OPD2404_PAD_TOUCH_ROTATION_H
#define OPD2404_PAD_TOUCH_ROTATION_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define OPD2404_TOUCH_ROTATION_PROPERTY "opd2404-touch-rotation"
#define OPD2404_KERNEL_TOUCH_ROTATE_ARG "opd2404-kernel-touch-rotate"
#define OPD2404_TOUCH_ROT_MASK_90       1u
#define OPD2404_TOUCH_ROT_MASK_180      2u
#define OPD2404_TOUCH_ROT_MASK_270      4u
#define OPD2404_TOUCH_ROT_MASK_ALL      7u
#define OPD2404_PANEL_LOGICAL_W         30000
#define OPD2404_PANEL_LOGICAL_H         21200

/* 解析 opd2404-kernel-touch-rotate 启动参数为按角度位掩码：0=全交由 SkyLight，1=全角度，90/180/270=仅该角度。 */
static inline uint32_t opd2404_touch_rot_parse_kernel_flag(uint32_t flag) {
    if (flag == 0u) return 0u;
    if (flag == 1u) return OPD2404_TOUCH_ROT_MASK_ALL;
    if (flag == 90u) return OPD2404_TOUCH_ROT_MASK_90;
    if (flag == 180u) return OPD2404_TOUCH_ROT_MASK_180;
    if (flag == 270u) return OPD2404_TOUCH_ROT_MASK_270;
    return flag & OPD2404_TOUCH_ROT_MASK_ALL;
}

static inline int opd2404_touch_rot_mask_matches(uint32_t mask, uint32_t deg) {
    switch (deg) {
        case 90u:  return (mask & OPD2404_TOUCH_ROT_MASK_90) != 0u;
        case 180u: return (mask & OPD2404_TOUCH_ROT_MASK_180) != 0u;
        case 270u: return (mask & OPD2404_TOUCH_ROT_MASK_270) != 0u;
        default:   return 0;
    }
}

typedef struct {
    int32_t x;
    int32_t y;
    int32_t width;
    int32_t height;
} PadRotatedPoint;

typedef struct {
    volatile uint32_t requested;
    uint32_t active;
    uint32_t changes;
} PadTouchRotationState;

static inline int opd2404_touch_rot_valid(uint32_t degrees) {
    return degrees == 0u || degrees == 90u || degrees == 180u || degrees == 270u;
}

static inline int32_t opd2404_touch_rot_clamp(int32_t v, int32_t size) {
    if (size <= 1) return 0;
    if (v < 0) return 0;
    if (v >= size) return size - 1;
    return v;
}

static inline void opd2404_touch_rot_init(PadTouchRotationState *st) {
    if (!st) return;
    st->requested = 0u;
    st->active = 0u;
    st->changes = 0u;
}

static inline int opd2404_touch_rot_request(PadTouchRotationState *st, uint32_t degrees) {
    if (!st || !opd2404_touch_rot_valid(degrees)) return 0;
    __atomic_store_n(&st->requested, degrees, __ATOMIC_RELEASE);
    return 1;
}

/* 当 allow_switch != 0（无活跃触点或新按下首帧）时，将已请求的新角度锁存为当前有效角度。 */
static inline uint32_t opd2404_touch_rot_latch(PadTouchRotationState *st, int allow_switch) {
    if (!st) return 0u;
    if (allow_switch) {
        uint32_t req = __atomic_load_n(&st->requested, __ATOMIC_ACQUIRE);
        if (opd2404_touch_rot_valid(req) && req != st->active) {
            st->active = req;
            st->changes++;
        }
    }
    return st->active;
}

static inline PadRotatedPoint opd2404_touch_rotate(uint32_t degrees, int32_t x, int32_t y,
                                                   int32_t w, int32_t h) {
    PadRotatedPoint out;
    x = opd2404_touch_rot_clamp(x, w);
    y = opd2404_touch_rot_clamp(y, h);
    switch (opd2404_touch_rot_valid(degrees) ? degrees : 0u) {
        case 90u:
            out.x = h - 1 - y;
            out.y = x;
            out.width = h;
            out.height = w;
            break;
        case 180u:
            out.x = w - 1 - x;
            out.y = h - 1 - y;
            out.width = w;
            out.height = h;
            break;
        case 270u:
            out.x = y;
            out.y = w - 1 - x;
            out.width = h;
            out.height = w;
            break;
        default:
            out.x = x;
            out.y = y;
            out.width = w;
            out.height = h;
            break;
    }
    return out;
}

static inline PadRotatedPoint opd2404_touch_unrotate(uint32_t degrees, int32_t dx, int32_t dy,
                                                     int32_t w, int32_t h) {
    PadRotatedPoint out;
    out.width = w;
    out.height = h;
    switch (opd2404_touch_rot_valid(degrees) ? degrees : 0u) {
        case 90u:
            out.x = opd2404_touch_rot_clamp(dy, w);
            out.y = h - 1 - opd2404_touch_rot_clamp(dx, h);
            break;
        case 180u:
            out.x = w - 1 - opd2404_touch_rot_clamp(dx, w);
            out.y = h - 1 - opd2404_touch_rot_clamp(dy, h);
            break;
        case 270u:
            out.x = w - 1 - opd2404_touch_rot_clamp(dy, w);
            out.y = opd2404_touch_rot_clamp(dx, h);
            break;
        default:
            out.x = opd2404_touch_rot_clamp(dx, w);
            out.y = opd2404_touch_rot_clamp(dy, h);
            break;
    }
    return out;
}

/*
 * 将面板逻辑坐标 (x in 0..w-1, y in 0..h-1) 按 degrees 旋转后线性映射到固定 HID 逻辑范围 (0..max_x, 0..max_y)。
 */
static inline void opd2404_touch_map_scaled(uint32_t degrees, int32_t x, int32_t y,
                                            int32_t w, int32_t h,
                                            uint32_t max_x, uint32_t max_y,
                                            uint32_t *out_x, uint32_t *out_y) {
    PadRotatedPoint p = opd2404_touch_rotate(degrees, x, y, w, h);
    uint64_t denom_x = (p.width > 1) ? (uint64_t)(p.width - 1) : 1ULL;
    uint64_t denom_y = (p.height > 1) ? (uint64_t)(p.height - 1) : 1ULL;
    uint32_t sx = (uint32_t)(((uint64_t)(uint32_t)p.x * (uint64_t)max_x + denom_x / 2ULL) / denom_x);
    uint32_t sy = (uint32_t)(((uint64_t)(uint32_t)p.y * (uint64_t)max_y + denom_y / 2ULL) / denom_y);
    if (sx > max_x) sx = max_x;
    if (sy > max_y) sy = max_y;
    if (out_x) *out_x = sx;
    if (out_y) *out_y = sy;
}

/* 将 0° 桌面坐标系下的手写笔倾斜角 (tilt_x, tilt_y) 按显示顺时针旋转角同步旋转。 */
static inline void opd2404_pen_rotate_tilt(uint32_t degrees, int tilt_x, int tilt_y,
                                           int *out_tx, int *out_ty) {
    int rx = tilt_x;
    int ry = tilt_y;
    switch (opd2404_touch_rot_valid(degrees) ? degrees : 0u) {
        case 90u:
            rx = -tilt_y;
            ry = tilt_x;
            break;
        case 180u:
            rx = -tilt_x;
            ry = -tilt_y;
            break;
        case 270u:
            rx = tilt_y;
            ry = -tilt_x;
            break;
        default:
            break;
    }
    if (rx < -60) rx = -60;
    if (rx > 60) rx = 60;
    if (ry < -60) ry = -60;
    if (ry > 60) ry = 60;
    if (out_tx) *out_tx = rx;
    if (out_ty) *out_ty = ry;
}

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_PAD_TOUCH_ROTATION_H */
