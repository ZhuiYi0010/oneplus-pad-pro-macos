/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）命令行后置闪光灯/手电筒控制工具（pad-torch）。
 * 通过内核导出的 hw.opd2404_torch sysctl 控制 PM8550 闪光灯亮度，支持定时自动熄灯与中断安全归零。
 */
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#ifdef __APPLE__
#include <sys/sysctl.h>
#endif
#include <time.h>
#include <unistd.h>

#include "TorchArgs.h"

#define PAD_TORCH_SYSCTL "hw.opd2404_torch"
#ifndef PAD_TORCH_OWNER_PATH
#define PAD_TORCH_OWNER_PATH "/private/var/run/opd2404-torch.owner"
#endif
#ifndef PAD_TORCH_LOCK_PATH
#define PAD_TORCH_LOCK_PATH "/private/var/run/opd2404-torch.lock"
#endif
#ifndef PAD_TORCH_SYSCTLBYNAME
#define PAD_TORCH_SYSCTLBYNAME sysctlbyname
#else
extern int PAD_TORCH_SYSCTLBYNAME(const char *name, void *oldp, size_t *oldlenp,
                                  void *newp, size_t newlen);
#endif

static volatile sig_atomic_t gStopRequested = 0;

static void handle_stop_signal(int sig) {
    (void)sig;
    gStopRequested = 1;
}

static void print_usage(FILE *out) {
    fprintf(out,
            "用法: pad-torch <子命令> [参数]\n"
            "\n"
            "子命令:\n"
            "  on [亮度百分比 [秒数]]  开启后置手电筒（默认亮度 50%%，可选 1-1800 秒后自动熄灯）\n"
            "  off                     关闭手电筒\n"
            "  toggle [亮度百分比]     切换开关状态（当前开启则关闭，关闭则以指定或默认 50%% 亮度开启）\n"
            "  status                  查看当前手电筒亮度百分比\n"
            "  -h, --help              显示此帮助信息\n"
            "\n"
            "说明: 写入亮度需要管理员权限（例如: sudo pad-torch on 60 30），读取状态普通用户即可执行。\n");
}

static int read_torch_pct(int *out_pct) {
    int val = 0;
    size_t len = sizeof(val);
    if (PAD_TORCH_SYSCTLBYNAME(PAD_TORCH_SYSCTL, &val, &len, NULL, 0) != 0) {
        return errno ? errno : EIO;
    }
    if (len != sizeof(val)) {
        return EIO;
    }
    if (out_pct) *out_pct = val;
    return 0;
}

static int write_torch_pct(int pct) {
    if (PAD_TORCH_SYSCTLBYNAME(PAD_TORCH_SYSCTL, NULL, NULL, &pct, sizeof(pct)) != 0) {
        return errno ? errno : EIO;
    }
    return 0;
}

static uint64_t make_owner_token(void) {
    struct timespec ts;
    uint64_t ns = 0;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0) {
        ns = (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
    }
    uint64_t tok = (ns << 16) ^ ((uint64_t)(unsigned int)getpid() & 0xffffULL);
    return tok ? tok : 1ULL;
}

static const char *torch_state_dir(void) {
    const char *env_dir = getenv("OPD2404_TORCH_STATE_DIR");
    if (env_dir && env_dir[0] == '/' && access(env_dir, W_OK) == 0) return env_dir;
    if (access("/private/var/run", W_OK) == 0) return "/private/var/run";
    const char *tmp = getenv("TMPDIR");
    if (tmp && tmp[0] == '/' && access(tmp, W_OK) == 0) return tmp;
    return "/tmp";
}

static bool write_owner_token(uint64_t token) {
    char owner_path[256];
    char tmp_path[288];
    const char *dir = torch_state_dir();
    snprintf(owner_path, sizeof(owner_path), "%s/opd2404-torch.owner", dir);
    snprintf(tmp_path, sizeof(tmp_path), "%s/opd2404-torch.owner.%u.tmp", dir, (unsigned int)getpid());
    int fd = open(tmp_path, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0644);
    if (fd < 0) return false;
    char buf[32];
    int n = snprintf(buf, sizeof(buf), "%llu\n", (unsigned long long)token);
    bool ok = (n > 0 && write(fd, buf, (size_t)n) == (ssize_t)n);
    if (close(fd) != 0) ok = false;
    if (!ok || rename(tmp_path, owner_path) != 0) {
        unlink(tmp_path);
        return false;
    }
    return true;
}

static uint64_t read_owner_token(void) {
    char owner_path[256];
    snprintf(owner_path, sizeof(owner_path), "%s/opd2404-torch.owner", torch_state_dir());
    int fd = open(owner_path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) return 0ULL;
    char buf[32];
    ssize_t n = read(fd, buf, sizeof(buf) - 1u);
    close(fd);
    if (n <= 0) return 0ULL;
    buf[n] = '\0';
    return strtoull(buf, NULL, 10);
}

static int acquire_torch_lock(void) {
    char lock_path[256];
    snprintf(lock_path, sizeof(lock_path), "%s/opd2404-torch.lock", torch_state_dir());
    int fd = open(lock_path, O_RDWR | O_CREAT | O_NOFOLLOW, 0644);
    if (fd < 0) return -1;
    while (flock(fd, LOCK_EX) != 0) {
        if (errno != EINTR) {
            close(fd);
            return -1;
        }
    }
    return fd;
}

static void release_torch_lock(int fd) {
    if (fd >= 0) {
        (void)flock(fd, LOCK_UN);
        close(fd);
    }
}

static void report_sysctl_error(const char *action, int err) {
    if (err == EPERM || err == EACCES) {
        fprintf(stderr, "错误: %s失败（权限不足），请使用 sudo 运行 pad-torch。\n", action);
    } else if (err == ENOENT || err == ENODEV) {
        fprintf(stderr, "错误: %s失败（未检测到手电筒内核接口 %s，请确认板级相机与闪光灯驱动已加载）。\n",
                action, PAD_TORCH_SYSCTL);
    } else {
        fprintf(stderr, "错误: %s失败（%s）。\n", action, strerror(err));
    }
}

static bool install_timer_signals(void) {
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) return false;
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = handle_stop_signal;
    sigemptyset(&sa.sa_mask);
    /* 不设置 SA_RESTART，保证收到终止信号时立即唤醒倒计时并安全熄灯 */
    sa.sa_flags = 0;
    if (sigaction(SIGINT, &sa, NULL) != 0) return false;
    if (sigaction(SIGTERM, &sa, NULL) != 0) return false;
    if (sigaction(SIGHUP, &sa, NULL) != 0) return false;
    return true;
}

static void wait_until_timeout_or_signal(int seconds) {
    struct timespec start;
    if (clock_gettime(CLOCK_MONOTONIC, &start) != 0) {
        int ticks = seconds * 5;
        while (!gStopRequested && ticks-- > 0) {
            struct timespec slice = { 0, 200000000L };
            if (nanosleep(&slice, NULL) != 0 && errno != EINTR) break;
        }
        return;
    }

    int64_t end_ns = (int64_t)start.tv_sec * 1000000000LL + (int64_t)start.tv_nsec
                     + (int64_t)seconds * 1000000000LL;
    while (!gStopRequested) {
        struct timespec now;
        if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) break;
        int64_t now_ns = (int64_t)now.tv_sec * 1000000000LL + (int64_t)now.tv_nsec;
        if (now_ns >= end_ns) break;
        int64_t rem_ns = end_ns - now_ns;
        /* 单次休眠封顶 200ms，消除信号检查与休眠之间的长阻塞竞态窗口 */
        if (rem_ns > 200000000LL) rem_ns = 200000000LL;
        struct timespec req;
        req.tv_sec = (time_t)(rem_ns / 1000000000LL);
        req.tv_nsec = (long)(rem_ns % 1000000000LL);
        if (nanosleep(&req, NULL) != 0 && errno != EINTR) break;
    }
}

int main(int argc, char **argv) {
    PadTorchRequest req = opd2404_torch_parse_args(argc, (const char *const *)argv);
    if (req.cmd == PAD_TORCH_CMD_HELP) {
        print_usage(stdout);
        return 0;
    }
    if (req.cmd == PAD_TORCH_CMD_INVALID) {
        fprintf(stderr, "错误: %s。\n\n", req.error ? req.error : "参数无效");
        print_usage(stderr);
        return 2;
    }

    if (req.cmd == PAD_TORCH_CMD_STATUS) {
        int cur = 0;
        int err = read_torch_pct(&cur);
        if (err != 0) {
            report_sysctl_error("读取手电筒状态", err);
            return 1;
        }
        if (cur > 0) {
            printf("手电筒已开启（亮度 %d%%）\n", cur);
        } else {
            printf("手电筒已关闭（0%%）\n");
        }
        return 0;
    }

    if (req.cmd == PAD_TORCH_CMD_OFF) {
        int lk = acquire_torch_lock();
        if (lk < 0) {
            fprintf(stderr, "错误: 无法获取手电筒互斥锁，已中止关闭操作。\n");
            return 1;
        }
        int err = write_torch_pct(0);
        if (err == 0) (void)write_owner_token(make_owner_token());
        release_torch_lock(lk);
        if (err != 0) {
            report_sysctl_error("关闭手电筒", err);
            return 1;
        }
        printf("已关闭手电筒\n");
        return 0;
    }

    if (req.cmd == PAD_TORCH_CMD_TOGGLE) {
        int lk = acquire_torch_lock();
        if (lk < 0) {
            fprintf(stderr, "错误: 无法获取手电筒互斥锁，已中止切换操作。\n");
            return 1;
        }
        int cur = 0;
        int err = read_torch_pct(&cur);
        if (err != 0) {
            release_torch_lock(lk);
            report_sysctl_error("读取当前手电筒状态", err);
            return 1;
        }
        int target = opd2404_torch_toggle_target(cur, req.percent);
        err = write_torch_pct(target);
        if (err == 0) (void)write_owner_token(make_owner_token());
        release_torch_lock(lk);
        if (err != 0) {
            report_sysctl_error(target > 0 ? "开启手电筒" : "关闭手电筒", err);
            return 1;
        }
        if (target > 0) {
            printf("已开启手电筒（亮度 %d%%）\n", target);
        } else {
            printf("已关闭手电筒\n");
        }
        return 0;
    }

    /* PAD_TORCH_CMD_ON */
    if (req.timeout_sec > 0 && !install_timer_signals()) {
        fprintf(stderr, "错误: 注册定时熄灯信号处理失败，已中止点亮手电筒。\n");
        return 1;
    }
    int lk = acquire_torch_lock();
    if (lk < 0) {
        fprintf(stderr, "错误: 无法获取手电筒互斥锁，已中止开启操作。\n");
        return 1;
    }
    int err = write_torch_pct(req.percent);
    if (err != 0) {
        release_torch_lock(lk);
        report_sysctl_error("开启手电筒", err);
        return 1;
    }
    uint64_t my_token = make_owner_token();
    bool has_owner_track = write_owner_token(my_token);
    release_torch_lock(lk);

    if (req.timeout_sec <= 0) {
        printf("已开启手电筒（亮度 %d%%）\n", req.percent);
        return 0;
    }

    printf("已开启手电筒（亮度 %d%%），将在 %d 秒后自动熄灯（按 Ctrl+C 可提前关闭）...\n",
           req.percent, req.timeout_sec);
    fflush(stdout);
    wait_until_timeout_or_signal(req.timeout_sec);

    /* 在同一文件互斥锁事务内复查会话归属并执行关闭；若锁获取失败或归属不可确认则保守退出不误关新会话 */
    lk = acquire_torch_lock();
    if (lk < 0 || !has_owner_track) {
        release_torch_lock(lk);
        printf("无法确认手电筒会话归属，旧定时任务已保守退出\n");
        return lk < 0 ? 1 : 0;
    }
    uint64_t cur_token = read_owner_token();
    if (!opd2404_torch_timer_owns_session(my_token, cur_token)) {
        release_torch_lock(lk);
        printf("检测到新的手电筒控制会话已接管，旧定时任务已自动退出\n");
        return 0;
    }

    int off_err = write_torch_pct(0);
    if (off_err == 0) (void)write_owner_token(make_owner_token());
    release_torch_lock(lk);
    if (off_err != 0) {
        report_sysctl_error("自动关闭手电筒", off_err);
        return 1;
    }
    if (gStopRequested) {
        printf("收到中断信号，已安全关闭手电筒\n");
    } else {
        printf("定时到达，已自动关闭手电筒\n");
    }
    return 0;
}
