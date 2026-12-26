/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）命令行手电筒（pad-torch）纯 C 参数解析与边界策略。
 * 无框架依赖，供 pad-torch.c 包含及主机侧 C11/C++17 单元测试直接编译验证。
 */
#ifndef OPD2404_TORCH_ARGS_H
#define OPD2404_TORCH_ARGS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define OPD2404_TORCH_DEFAULT_PCT     50
#define OPD2404_TORCH_MIN_ON_PCT      1
#define OPD2404_TORCH_MAX_PCT         100
#define OPD2404_TORCH_MIN_TIMEOUT_SEC 1
#define OPD2404_TORCH_MAX_TIMEOUT_SEC 1800

enum PadTorchCmd {
    PAD_TORCH_CMD_INVALID = 0,
    PAD_TORCH_CMD_HELP    = 1,
    PAD_TORCH_CMD_STATUS  = 2,
    PAD_TORCH_CMD_ON      = 3,
    PAD_TORCH_CMD_OFF     = 4,
    PAD_TORCH_CMD_TOGGLE  = 5,
};

typedef struct {
    enum PadTorchCmd cmd;
    int percent;          /* PAD_TORCH_CMD_ON / TOGGLE 目标亮度（1..100） */
    int timeout_sec;      /* PAD_TORCH_CMD_ON 自动熄灯秒数（0 表示常亮，1..1800 为倒计时） */
    const char *error;    /* 非 NULL 表示参数错误说明（简体中文） */
} PadTorchRequest;

static inline bool opd2404_torch_parse_uint(const char *s, int lo, int hi, int *out) {
    if (!s || !*s || !out || lo < 0 || hi < lo) return false;
    uint64_t val = 0;
    for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
        if (*p < '0' || *p > '9') return false;
        val = val * 10ULL + (uint64_t)(*p - '0');
        if (val > (uint64_t)hi) return false;
    }
    if (val < (uint64_t)lo) return false;
    *out = (int)val;
    return true;
}

/*
 * 解析 pad-torch 命令行参数（argc/argv 不含 argv[0] 或包含 argv[0]，由函数内部从 index 1 起解析）。
 */
static inline PadTorchRequest opd2404_torch_parse_args(int argc, const char *const *argv) {
    PadTorchRequest req;
    memset(&req, 0, sizeof(req));
    req.cmd = PAD_TORCH_CMD_INVALID;
    req.percent = OPD2404_TORCH_DEFAULT_PCT;
    req.timeout_sec = 0;

    if (argc <= 1 || !argv || !argv[1]) {
        req.cmd = PAD_TORCH_CMD_HELP;
        return req;
    }

    const char *sub = argv[1];
    if (strcmp(sub, "-h") == 0 || strcmp(sub, "--help") == 0 || strcmp(sub, "help") == 0) {
        req.cmd = PAD_TORCH_CMD_HELP;
        return req;
    }

    if (strcmp(sub, "status") == 0) {
        if (argc > 2) {
            req.error = "status 子命令不接受额外参数";
            return req;
        }
        req.cmd = PAD_TORCH_CMD_STATUS;
        return req;
    }

    if (strcmp(sub, "off") == 0) {
        if (argc > 2) {
            req.error = "off 子命令不接受额外参数";
            return req;
        }
        req.cmd = PAD_TORCH_CMD_OFF;
        req.percent = 0;
        return req;
    }

    if (strcmp(sub, "on") == 0) {
        if (argc > 4) {
            req.error = "on 子命令最多接受两个参数：亮度百分比（1-100）与自动熄灯秒数（1-1800）";
            return req;
        }
        int pct = OPD2404_TORCH_DEFAULT_PCT;
        int sec = 0;
        if (argc >= 3) {
            if (!opd2404_torch_parse_uint(argv[2], OPD2404_TORCH_MIN_ON_PCT, OPD2404_TORCH_MAX_PCT, &pct)) {
                req.error = "亮度百分比必须为 1 到 100 之间的整数";
                return req;
            }
        }
        if (argc == 4) {
            if (!opd2404_torch_parse_uint(argv[3], OPD2404_TORCH_MIN_TIMEOUT_SEC, OPD2404_TORCH_MAX_TIMEOUT_SEC, &sec)) {
                req.error = "自动熄灯时长必须为 1 到 1800 之间的整数秒";
                return req;
            }
        }
        req.cmd = PAD_TORCH_CMD_ON;
        req.percent = pct;
        req.timeout_sec = sec;
        return req;
    }

    if (strcmp(sub, "toggle") == 0) {
        if (argc > 3) {
            req.error = "toggle 子命令最多接受一个亮度百分比参数（1-100）";
            return req;
        }
        int pct = OPD2404_TORCH_DEFAULT_PCT;
        if (argc == 3) {
            if (!opd2404_torch_parse_uint(argv[2], OPD2404_TORCH_MIN_ON_PCT, OPD2404_TORCH_MAX_PCT, &pct)) {
                req.error = "亮度百分比必须为 1 到 100 之间的整数";
                return req;
            }
        }
        req.cmd = PAD_TORCH_CMD_TOGGLE;
        req.percent = pct;
        return req;
    }

    req.error = "不支持的子命令，请使用 on、off、toggle 或 status";
    return req;
}

static inline int opd2404_torch_toggle_target(int current_pct, int requested_pct) {
    if (current_pct > 0) return 0;
    if (requested_pct < OPD2404_TORCH_MIN_ON_PCT) return OPD2404_TORCH_DEFAULT_PCT;
    if (requested_pct > OPD2404_TORCH_MAX_PCT) return OPD2404_TORCH_MAX_PCT;
    return requested_pct;
}

/* 多定时任务归属校验：仅当当前记录的会话代次仍等于本任务代次时，才允许执行到期自动熄灯 */
static inline bool opd2404_torch_timer_owns_session(uint64_t my_token, uint64_t current_token) {
    return my_token != 0ULL && my_token == current_token;
}

#endif /* OPD2404_TORCH_ARGS_H */
