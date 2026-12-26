/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）硬件级夜览（Night Shift）暖色温 3x3 增益矩阵策略。
 * 纯 C11 / C++17 freestanding 头文件，无框架依赖，供 DPU DSPP PCC 管线与主机侧单元测试直接包含。
 */
#ifndef OPD2404_PAD_COLOR_POLICY_H
#define OPD2404_PAD_COLOR_POLICY_H

#include <stdbool.h>
#include <stdint.h>

#define OPD2404_NIGHT_SHIFT_OFF         0
#define OPD2404_NIGHT_SHIFT_MIN_KELVIN  2700
#define OPD2404_NIGHT_SHIFT_MAX_KELVIN  6500
#define OPD2404_NIGHT_SHIFT_Q12_ONE     4096u

typedef struct {
    bool active;
    int kelvin;
    uint32_t r_q12;      /* Q12 定点红通道增益（4096 = 1.0） */
    uint32_t g_q12;      /* Q12 定点绿通道增益 */
    uint32_t b_q12;      /* Q12 定点蓝通道增益 */
    uint32_t matrix[9];  /* 3x3 对角暖色温矩阵（Q12 定点，行优先） */
} PadNightShiftGain;

static inline bool opd2404_night_shift_valid_kelvin(int kelvin) {
    return kelvin == OPD2404_NIGHT_SHIFT_OFF ||
           (kelvin >= OPD2404_NIGHT_SHIFT_MIN_KELVIN &&
            kelvin <= OPD2404_NIGHT_SHIFT_MAX_KELVIN);
}

/*
 * 根据目标色温（2700K–6500K，0 表示关闭）计算硬件 DSPP PCC 3x3 对角暖色温增益矩阵：
 * - 6500K / 0（关闭）：单位矩阵 [1.0, 1.0, 1.0]（Q12 = 4096）
 * - 2700K（最暖）：R=1.000 (4096), G=0.740 (3031), B=0.420 (1720)
 * - 中间色温线性平滑插值，保证单调递增且无溢出。
 */
static inline PadNightShiftGain opd2404_night_shift_compute(int kelvin) {
    PadNightShiftGain out;
    out.active = false;
    out.kelvin = OPD2404_NIGHT_SHIFT_OFF;
    out.r_q12 = OPD2404_NIGHT_SHIFT_Q12_ONE;
    out.g_q12 = OPD2404_NIGHT_SHIFT_Q12_ONE;
    out.b_q12 = OPD2404_NIGHT_SHIFT_Q12_ONE;
    for (unsigned i = 0; i < 9u; ++i) out.matrix[i] = 0u;

    if (kelvin == OPD2404_NIGHT_SHIFT_OFF || kelvin >= OPD2404_NIGHT_SHIFT_MAX_KELVIN) {
        out.matrix[0] = out.r_q12;
        out.matrix[4] = out.g_q12;
        out.matrix[8] = out.b_q12;
        return out;
    }

    int clamped = kelvin;
    if (clamped < OPD2404_NIGHT_SHIFT_MIN_KELVIN) clamped = OPD2404_NIGHT_SHIFT_MIN_KELVIN;

    const uint32_t span = (uint32_t)(OPD2404_NIGHT_SHIFT_MAX_KELVIN - OPD2404_NIGHT_SHIFT_MIN_KELVIN);
    const uint32_t pos = (uint32_t)(clamped - OPD2404_NIGHT_SHIFT_MIN_KELVIN);

    /* 2700K 基准 Q12：R=4096 (1.0), G=3031 (~0.74), B=1720 (~0.42) */
    const uint32_t g_min = 3031u;
    const uint32_t b_min = 1720u;

    out.active = true;
    out.kelvin = clamped;
    out.r_q12 = OPD2404_NIGHT_SHIFT_Q12_ONE;
    out.g_q12 = g_min + ((OPD2404_NIGHT_SHIFT_Q12_ONE - g_min) * pos + span / 2u) / span;
    out.b_q12 = b_min + ((OPD2404_NIGHT_SHIFT_Q12_ONE - b_min) * pos + span / 2u) / span;
    out.matrix[0] = out.r_q12;
    out.matrix[4] = out.g_q12;
    out.matrix[8] = out.b_q12;
    return out;
}

#endif /* OPD2404_PAD_COLOR_POLICY_H */
