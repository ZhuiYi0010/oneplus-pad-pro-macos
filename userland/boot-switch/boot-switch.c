/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* OPD2404 / OPD2403 单次启动目标及启动计数。 */
#if defined(__linux__)
#define _GNU_SOURCE
#elif defined(__APPLE__)
#define _DARWIN_C_SOURCE
#endif
#include <errno.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <unistd.h>
#include <sys/reboot.h>
#include "../../boot/stage0/handoff.h"
#include "../../boot/guard/boot_guard.h"

static const char *const targets[] = {
    [STAGE0_ID_NONE] = "none",
    [STAGE0_ID_ANDROID] = "android",
    [STAGE0_ID_MACOS] = "macos",
    [STAGE0_ID_LINUX] = NULL,
    [STAGE0_ID_MENU] = "menu",
    [STAGE0_ID_FASTBOOT] = "fastboot",
};

static unsigned target_id(const char *name)
{
    unsigned id;
    for (id = STAGE0_ID_NONE; id <= STAGE0_ID_FASTBOOT; ++id)
        if (targets[id] && !strcmp(targets[id], name)) break;
    return id;
}

#ifdef __APPLE__
#include <dirent.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdlib.h>
#include <time.h>
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/time.h>
#include <sys/ucred.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <sys/xattr.h>
#include "../pad-companion/PadGithubUpdateBackend.h"

static int next_target(unsigned id)
{
    return sysctlbyname("hw.opd2404_boot_next", NULL, NULL, (void *)targets[id], strlen(targets[id]));
}

static int guard(int clear)
{
    char text[80] = {0};
    size_t length = sizeof(text);
    if (clear) return sysctlbyname("hw.opd2404_boot_guard", NULL, NULL, "clear", 5);
    if (sysctlbyname("hw.opd2404_boot_guard", text, &length, NULL, 0)) return -1;
    puts(text);
    return 0;
}

/* A previous kernel can be running with the current Data volume after an
 * EFI/PREV rollback. Only an absent probe permits legacy confirmation. */
static int boot_health(const char **reason)
{
    char text[1536] = {0};
    size_t size = sizeof(text) - 1;
    *reason = "health-unavailable";
    if (sysctlbyname("hw.opd2404_boot_health", text, &size, NULL, 0)) {
        if (errno != ENOENT && errno != ENODEV) return 0;
        text[0] = 0;
        size = sizeof(text) - 1;
        if (sysctlbyname("hw.opd2404_ufs_reset", text, &size, NULL, 0)) {
            if (errno != ENOENT && errno != ENODEV) return 0;
        } else if (strstr(text, "cache_lost=1")) {
            *reason = "ufs-write-refused";
            return 0;
        }
        *reason = "legacy";
        return 1;
    }
    unsigned phase, frames, gpu, ready, poisoned, lost, data, latches;
    unsigned long long copies;
    if (sscanf(text, "phase=%u frames=%u gpu_ready=%u ufs_ready=%u ufs_p=%u "
               "ufs_l=%u data_stage=%u latches=%u copies=%llu",
               &phase, &frames, &gpu, &ready, &poisoned, &lost, &data, &latches, &copies) != 9) {
        *reason = "health-malformed";
        return 0;
    }
    if (ready != 1 || poisoned || lost || (data & 0x80u)) {
        *reason = lost ? "ufs-write-refused" : "storage-unready";
        return 0;
    }
    /* Blank fills also count as legacy frames. Either an actual direct
     * latch or a completed copy is required, even on a static login page. */
    if (!latches && !copies) {
        *reason = "waiting-for-scanout";
        return 0;
    }
    *reason = "ready";
    return 1;
}

static int status(void)
{
    char name[16] = {0};
    size_t length = sizeof(name);
    if (sysctlbyname("hw.opd2404_boot_next", name, &length, NULL, 0)) return -1;
    printf("next=%s\n", name);
    return guard(0);
}

#define BOOT_SOCKET "/private/var/run/opd2404-boot.sock"
#define COMPANION_AGENT "/Library/LaunchAgents/org.opd2404.companion.plist"
#define COMPANION_BINARY "/private/var/ngpu/bin/pad-companion"
#define LEGACY_COMPANION_APP "/Applications/PadCompanion.app"
#define OSK_AGENT "/Library/LaunchAgents/org.opd2404.osk.plist"

static int write_all(int fd, const char *bytes, size_t size)
{
    while (size) {
        ssize_t n = write(fd, bytes, size);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        bytes += n;
        size -= n;
    }
    return 0;
}

/* 只读取可信的板级 LaunchAgent，保留本次对比过的内容供原子替换。 */
#define AGENT_CAPACITY 16384
static int read_agent(const char *path, char *buf)
{
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return errno == ENOENT ? 0 : -1;
    struct stat st;
    int result = -1;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_uid != 0 || (st.st_mode & 0022) ||
        st.st_size <= 0 || st.st_size >= AGENT_CAPACITY) goto done;
    size_t used = 0;
    while (used < (size_t)st.st_size) {
        ssize_t n = read(fd, buf + used, (size_t)st.st_size - used);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) goto done;
        used += (size_t)n;
    }
    buf[used] = 0;
    result = (int)used;
done:
    close(fd);
    return result;
}

static int install_agent(const char *agent, const char *bytes, size_t size)
{
    struct stat dir_st;
    char tmp[] = "/Library/LaunchAgents/.opd2404.XXXXXX";
    int dirfd = -1;
    int result = -1;
    if (mkdir("/Library/LaunchAgents", 0755)) {
        if (errno != EEXIST) goto done;
    } else if (chmod("/Library/LaunchAgents", 0755)) {
        goto done;
    }
    if (lstat("/Library/LaunchAgents", &dir_st) || !S_ISDIR(dir_st.st_mode) ||
        dir_st.st_uid != 0 || (dir_st.st_mode & 0022))
        goto done;
    dirfd = open("/Library/LaunchAgents", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dirfd < 0 || fstat(dirfd, &dir_st) || !S_ISDIR(dir_st.st_mode) ||
        dir_st.st_uid != 0 || (dir_st.st_mode & 0022))
        goto done;
    int dest = mkstemp(tmp);
    if (dest < 0) goto done;
    int failed = write_all(dest, bytes, size) || fchown(dest, 0, 0) || fchmod(dest, 0644) || fsync(dest);
    if (!close(dest) && !failed) result = rename(tmp, agent);
    if (result) unlink(tmp);
done:
    if (dirfd >= 0) close(dirfd);
    return result;
}

static int sync_agent(const char *source, const char *agent)
{
    char buf[AGENT_CAPACITY];
    int size = read_agent(source, buf);
    if (size < 0) return -1;
    /* NGPUADD2 也可以直接将 LaunchAgent 解包到 /Library。 */
    if (!size) return read_agent(agent, buf) > 0 ? 0 : -1;
    return install_agent(agent, buf, (size_t)size);
}

static uid_t console_owner(void)
{
    struct stat st;
    return stat("/dev/console", &st) ? (uid_t)-1 : st.st_uid;
}

/* launchctl print 成功只说明作业存在，launchd 可能仍缓存着旧的可执行文件路径。 */
static int launchctl(const char *cmd, const char *arg1, const char *arg2, int *legacy)
{
    int output[2];
    if (legacy && pipe(output)) return -1;
    /* run_daemon 已全局固定 SIGCHLD=SIG_DFL，此处禁止跨线程切换信号处置。 */
    pid_t pid = fork();
    if (pid < 0) {
        if (legacy) { close(output[0]); close(output[1]); }
        return -1;
    }
    if (!pid) {
        if (legacy) {
            close(output[0]);
            if (dup2(output[1], STDOUT_FILENO) < 0) _exit(127);
            if (output[1] != STDOUT_FILENO) close(output[1]);
        }
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            if (!legacy) dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            if (devnull > STDERR_FILENO) close(devnull);
        }
        if (arg2) execl("/bin/launchctl", "launchctl", cmd, arg1, arg2, (char *)NULL);
        else execl("/bin/launchctl", "launchctl", cmd, arg1, (char *)NULL);
        _exit(127);
    }
    int status = 0, failed = 0;
    if (legacy) {
        close(output[1]);
        FILE *stream = fdopen(output[0], "r");
        *legacy = 0;
        if (stream) {
            char line[1024];
            while (fgets(line, sizeof(line), stream))
                if (strstr(line, LEGACY_COMPANION_APP)) *legacy = 1;
            failed = ferror(stream);
            fclose(stream);
        } else {
            close(output[0]);
            failed = 1;
        }
    }
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) return -1;
    }
    return (!failed && WIFEXITED(status) && WEXITSTATUS(status) == 0) ? 0 : -1;
}

static int run_launchctl(const char *cmd, const char *arg1, const char *arg2)
{
    return launchctl(cmd, arg1, arg2, NULL);
}

static int bootstrap_agent(const char *domain, const char *agent)
{
    const char *base = strrchr(agent, '/');
    base = base ? base + 1 : agent;
    size_t len = strlen(base);
    if (len > 6 && !strcmp(base + len - 6, ".plist")) len -= 6;
    char target[128];
    snprintf(target, sizeof(target), "%s/%.*s", domain, (int)len, base);
    if (run_launchctl("print", target, NULL) == 0) return 0;
    (void)run_launchctl("bootstrap", domain, agent);
    return run_launchctl("print", target, NULL);
}

/* 仅由 remove_legacy_companion 从 /Applications 下的固定条目进入。
 * 每一级都以已打开的目录为锚点。链接只删除自身，也不跨越挂载点。 */
static int remove_legacy_entry(int parent, const char *name, dev_t volume, int top)
{
    struct stat entry, opened;
    if (fstatat(parent, name, &entry, AT_SYMLINK_NOFOLLOW))
        return errno == ENOENT ? 0 : -1;
    if (entry.st_dev != volume) return -1;
    if (!S_ISDIR(entry.st_mode)) {
        if (top && !S_ISLNK(entry.st_mode)) return 0;
        return unlinkat(parent, name, 0);
    }
    int fd = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    if (fstat(fd, &opened) || opened.st_dev != volume || opened.st_ino != entry.st_ino) {
        close(fd);
        return -1;
    }
    DIR *dir = fdopendir(fd);
    if (!dir) { close(fd); return -1; }
    int failed = 0;
    for (;;) {
        errno = 0;
        struct dirent *child = readdir(dir);
        if (!child) {
            if (errno) failed = 1;
            break;
        }
        if (!strcmp(child->d_name, ".") || !strcmp(child->d_name, "..")) continue;
        if (remove_legacy_entry(dirfd(dir), child->d_name, volume, 0)) failed = 1;
    }
    closedir(dir);
    if (failed || fstatat(parent, name, &entry, AT_SYMLINK_NOFOLLOW) ||
        entry.st_dev != volume || entry.st_ino != opened.st_ino) return -1;
    return unlinkat(parent, name, AT_REMOVEDIR);
}

static void remove_legacy_companion(void)
{
    int apps = open("/Applications", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (apps < 0) return;
    struct stat st;
    if (!fstat(apps, &st))
        (void)remove_legacy_entry(apps, "PadCompanion.app", st.st_dev, 1);
    close(apps);
}

static void clear_quarantine_tree(const char *path, int depth)
{
    if (!path || depth > 8) return;
    (void)removexattr(path, "com.apple.quarantine", XATTR_NOFOLLOW);
    struct stat st;
    if (lstat(path, &st) != 0 || !S_ISDIR(st.st_mode)) return;
    DIR *dir = opendir(path);
    if (!dir) return;
    struct dirent *ent;
    char child[512];
    while ((ent = readdir(dir)) != NULL) {
        if (!strcmp(ent->d_name, ".") || !strcmp(ent->d_name, "..")) continue;
        int n = snprintf(child, sizeof(child), "%s/%s", path, ent->d_name);
        if (n > 0 && (size_t)n < sizeof(child))
            clear_quarantine_tree(child, depth + 1);
    }
    closedir(dir);
}

static void repair_builtin_app_bundles(void)
{
    static int repaired = 0;
    if (repaired) return;
    repaired = 1;
    clear_quarantine_tree("/Library/Input Methods/PadTouchKeyboard.app", 0);
    /* 确保远程登录 SSH 在开机时自动就绪，便于电脑端免回 Android 直接推送更新与查看实时日志 */
    (void)run_launchctl("enable", "system/com.openssh.sshd", NULL);
    if (run_launchctl("print", "system/com.openssh.sshd", NULL) != 0) {
        (void)run_launchctl("bootstrap", "system", "/System/Library/LaunchDaemons/ssh.plist");
    }
}

static int read_companion_source(char *desired, const char *installed, int current)
{
    int size = read_agent("/private/var/ngpu" COMPANION_AGENT, desired);
    if (size < 0) return -1;
    /* 内核可直接写入 /Library。旧 Data 卷上的镜像副本不能覆盖新版。 */
    if (!size || strstr(desired, LEGACY_COMPANION_APP)) {
        if (current <= 0) return -1;
        memcpy(desired, installed, (size_t)current + 1);
        size = current;
        /* 仅有旧版直写 plist 时，迁移其唯一变更的 ProgramArguments 字符串。 */
        static const char old[] = "<string>" LEGACY_COMPANION_APP "/Contents/MacOS/PadCompanion</string>";
        static const char replacement[] = "<string>" COMPANION_BINARY "</string>";
        char *arg = strstr(desired, old);
        if (arg) {
            char *tail = arg + sizeof(old) - 1;
            memmove(arg + sizeof(replacement) - 1, tail, strlen(tail) + 1);
            memcpy(arg, replacement, sizeof(replacement) - 1);
            size -= (int)(sizeof(old) - sizeof(replacement));
        }
    }
    if (strlen(desired) != (size_t)size || !strstr(desired, COMPANION_BINARY) ||
        strstr(desired, LEGACY_COMPANION_APP)) return -1;
    return size;
}

static void refresh_companion(const char *domain, uid_t uid)
{
    static uid_t owner;
    static char loaded[AGENT_CAPACITY];
    static int reload;
    char installed[AGENT_CAPACITY], desired[AGENT_CAPACITY];
    if (owner != uid) {
        owner = uid;
        loaded[0] = 0;
        reload = 0;
    }
    int current = read_agent(COMPANION_AGENT, installed);
    int size = read_companion_source(desired, installed, current);
    if (size <= 0) return;
    int changed = current != size || memcmp(installed, desired, (size_t)size);
    if (!uid) {
        if (changed) (void)install_agent(COMPANION_AGENT, desired, (size_t)size);
        return;
    }
    /* 对比上次实际加载的内容，捕获同一会话中直接覆盖 /Library 的更新。 */
    if (changed || (loaded[0] && strcmp(loaded, desired))) reload = 1;
    if (!reload && loaded[0]) return;
    char target[128];
    snprintf(target, sizeof(target), "%s/org.opd2404.companion", domain);
    int legacy = 0;
    int present = !reload && !launchctl("print", target, NULL, &legacy);
    if (reload || legacy) {
        reload = 1;
        if (run_launchctl("bootout", target, NULL) && !run_launchctl("print", target, NULL))
            return;
        if (install_agent(COMPANION_AGENT, desired, (size_t)size)) return;
        reload = 0;
        loaded[0] = 0;
        present = 0;
    }
    if (!present) {
        struct stat st;
        if (lstat(COMPANION_BINARY, &st) || !S_ISREG(st.st_mode) || !(st.st_mode & 0111)) return;
        (void)run_launchctl("bootstrap", domain, COMPANION_AGENT);
        if (launchctl("print", target, NULL, &legacy) || legacy) return;
    }
    memcpy(loaded, desired, (size_t)size + 1);
}

static void refresh_agent(void)
{
    static uid_t previous = (uid_t)-1;
    static int osk_done;
    static char osk_loaded[AGENT_CAPACITY];
    remove_legacy_companion();
    repair_builtin_app_bundles();
    uid_t uid = console_owner();
    // 登录窗口可能先后由多个系统账号持有，统一按同一会话处理。
    if (uid == (uid_t)-1 || uid < 500) uid = 0;
    if (uid != previous) {
        osk_done = 0;
        osk_loaded[0] = 0;
        previous = uid;
    }
    char domain[32] = "loginwindow";
    if (uid) snprintf(domain, sizeof(domain), "gui/%u", (unsigned)uid);
    refresh_companion(domain, uid);
    char osk_desired[AGENT_CAPACITY];
    int osk_size = read_agent("/private/var/ngpu" OSK_AGENT, osk_desired);
    if (osk_size > 0 && osk_loaded[0] &&
        (strlen(osk_loaded) != (size_t)osk_size || memcmp(osk_loaded, osk_desired, (size_t)osk_size))) {
        char osk_target[128];
        snprintf(osk_target, sizeof(osk_target), "%s/org.opd2404.osk", domain);
        (void)run_launchctl("bootout", osk_target, NULL);
        osk_done = 0;
        osk_loaded[0] = 0;
    }
    if (!osk_done && !sync_agent("/private/var/ngpu" OSK_AGENT, OSK_AGENT)) {
        osk_done = !bootstrap_agent(domain, OSK_AGENT);
        if (osk_done && osk_size > 0) memcpy(osk_loaded, osk_desired, (size_t)osk_size + 1);
    }
}

static int authorized(int fd)
{
    struct xucred cred = {0};
    socklen_t size = sizeof(cred);
    if (getsockopt(fd, SOL_LOCAL, LOCAL_PEERCRED, &cred, &size) ||
        size != sizeof(cred) || cred.cr_version != XUCRED_VERSION) return 0;
    return cred.cr_uid == 0 || (cred.cr_uid != (uid_t)-1 && cred.cr_uid == console_owner());
}

static void restart_helper(int power_off)
{
    /* 等待脚本的退出状态，只有调用失败时才走系统关机程序。 */
    signal(SIGCHLD, SIG_DFL);
    pid_t child = fork();
    if (!child) {
        execl("/usr/bin/osascript", "osascript", "-e",
              power_off ? "tell application \"System Events\" to shut down" :
                          "tell application \"System Events\" to restart", (char *)NULL);
        _exit(127);
    }
    int status;
    if (child > 0 && waitpid(child, &status, 0) == child &&
        WIFEXITED(status) && !WEXITSTATUS(status)) _exit(0);
    execl("/sbin/shutdown", "shutdown", power_off ? "-h" : "-r", "now", (char *)NULL);
    _exit(127);
}

static pthread_mutex_t g_ota_lock = PTHREAD_MUTEX_INITIALIZER;
static int g_ota_state = 0; /* 0=idle, 1=running, 2=done, 3=error, 4=cancelled */
static int g_ota_percent = 0;
static int g_ota_exact_percent = 0;
static int g_ota_code = 0;
static int g_ota_allow_pre = 0;
static long long g_ota_done = 0;
static long long g_ota_total = 0;
static long long g_ota_resumed = 0;
static long long g_ota_bps = 0;
static int g_ota_retry = 0;
static int g_ota_max_retry = 0;
static char g_ota_stage[64] = "idle";
static char g_ota_failed_stage[64] = {0};
static char g_ota_version[48] = {0};
static char g_ota_target_ver[48] = {0};
static char g_ota_file[96] = {0};
static char g_ota_msg[192] = {0};
static int g_ota_cancel_req = 0;
static pid_t g_ota_child_pid = -1;

static void json_escape(const char *src, char *dst, size_t cap)
{
    size_t o = 0;
    size_t i = 0;
    while (src && src[i] && o + 2 < cap) {
        unsigned char c = (unsigned char)src[i];
        if (c == '"' || c == '\\') {
            if (o + 3 >= cap) break;
            dst[o++] = '\\';
            dst[o++] = (char)c;
            ++i;
        } else if (c < 32 || c == 127) {
            dst[o++] = ' ';
            ++i;
        } else if (c < 0x80) {
            dst[o++] = (char)c;
            ++i;
        } else {
            /* 按完整 UTF-8 码点复制，拒绝截断或非法多字节序列以免破坏 JSON 解析 */
            size_t seq = (c & 0xE0) == 0xC0 ? 2 : (c & 0xF0) == 0xE0 ? 3 : (c & 0xF8) == 0xF0 ? 4 : 0;
            bool valid = seq >= 2;
            for (size_t k = 1; valid && k < seq; ++k) {
                if (!src[i + k] || ((unsigned char)src[i + k] & 0xC0) != 0x80) valid = false;
            }
            if (!valid) {
                ++i;
                continue;
            }
            if (o + seq + 1 >= cap) break;
            memcpy(dst + o, src + i, seq);
            o += seq;
            i += seq;
        }
    }
    dst[o] = 0;
}

static void ota_progress_cb(void *ctx, int percent, const char *stage)
{
    (void)ctx;
    pthread_mutex_lock(&g_ota_lock);
    if (percent >= 0 && percent <= 100) {
        if (percent > g_ota_percent) g_ota_percent = percent;
        if (percent > g_ota_exact_percent) g_ota_exact_percent = percent;
    }
    if (stage && *stage) {
        if (strcmp(g_ota_stage, stage) != 0) {
            strlcpy(g_ota_stage, stage, sizeof(g_ota_stage));
            if (strcmp(stage, "download") != 0 && strcmp(stage, "python_download") != 0 && strcmp(stage, "kernelcache") != 0) {
                g_ota_done = 0;
                g_ota_total = 0;
                g_ota_resumed = 0;
                g_ota_bps = 0;
                g_ota_retry = 0;
                g_ota_file[0] = 0;
            }
        }
    }
    pthread_mutex_unlock(&g_ota_lock);
}

static void ota_detail_cb(void *ctx, const PadGithubDetail *d)
{
    (void)ctx;
    if (!d) return;
    pthread_mutex_lock(&g_ota_lock);
    if (d->phase[0]) {
        if (strcmp(d->phase, "failed") != 0 && strcmp(d->phase, "cancelled") != 0 && strcmp(g_ota_stage, d->phase) != 0) {
            strlcpy(g_ota_stage, d->phase, sizeof(g_ota_stage));
            if (strcmp(d->phase, "download") != 0 && strcmp(d->phase, "python_download") != 0 && strcmp(d->phase, "kernelcache") != 0) {
                if (d->done_bytes < 0) g_ota_done = 0;
                if (d->total_bytes < 0) g_ota_total = 0;
                if (d->resumed_bytes < 0) g_ota_resumed = 0;
                g_ota_bps = 0;
                g_ota_retry = 0;
                if (!d->file[0]) g_ota_file[0] = 0;
            }
        } else if (strcmp(d->phase, "failed") == 0 || strcmp(d->phase, "cancelled") == 0) {
            if (!g_ota_failed_stage[0]) strlcpy(g_ota_failed_stage, g_ota_stage, sizeof(g_ota_failed_stage));
            strlcpy(g_ota_stage, d->phase, sizeof(g_ota_stage));
        }
    }
    if (d->version[0]) strlcpy(g_ota_target_ver, d->version, sizeof(g_ota_target_ver));
    if (d->file[0]) strlcpy(g_ota_file, d->file, sizeof(g_ota_file));
    if (d->msg[0]) strlcpy(g_ota_msg, d->msg, sizeof(g_ota_msg));
    if (d->done_bytes >= 0) g_ota_done = d->done_bytes;
    if (d->total_bytes >= 0) g_ota_total = d->total_bytes;
    if (d->resumed_bytes >= 0) g_ota_resumed = d->resumed_bytes;
    if (d->bps >= 0) g_ota_bps = d->bps;
    if (d->retry >= 0) g_ota_retry = d->retry;
    if (d->max_retry >= 0) g_ota_max_retry = d->max_retry;
    if (d->exact_percent >= 0 && d->exact_percent <= 100) {
        if (d->exact_percent > g_ota_exact_percent) g_ota_exact_percent = d->exact_percent;
        if (d->exact_percent > g_ota_percent) g_ota_percent = d->exact_percent;
    }
    pthread_mutex_unlock(&g_ota_lock);
}

static bool ota_commit_gate(void *ctx, const char *stage)
{
    (void)ctx;
    pthread_mutex_lock(&g_ota_lock);
    if (__atomic_load_n(&g_ota_cancel_req, __ATOMIC_ACQUIRE)) {
        pthread_mutex_unlock(&g_ota_lock);
        return false;
    }
    /* 与 ota-cancel 共享同一把互斥锁原子地进入提交阶段，彻底消除竞态。 */
    if (stage && *stage) {
        strlcpy(g_ota_stage, stage, sizeof(g_ota_stage));
        /* 阶段已在此处切换，后续进度回调不会再重置下载字段。 */
        g_ota_done = g_ota_total = g_ota_resumed = g_ota_bps = 0;
        g_ota_retry = g_ota_max_retry = 0;
        g_ota_file[0] = g_ota_msg[0] = 0;
    }
    pthread_mutex_unlock(&g_ota_lock);
    return true;
}

typedef struct {
    char ver[48];
    int allow_prerelease;
} OtaJobArg;

static void *ota_worker(void *arg)
{
    char ver[48] = {0};
    int allow_prerelease = 0;
    if (arg) {
        OtaJobArg *job = (OtaJobArg *)arg;
        strlcpy(ver, job->ver, sizeof(ver));
        allow_prerelease = job->allow_prerelease;
        free(job);
    }
    PadGhRunOpts opts;
    memset(&opts, 0, sizeof(opts));
    opts.progress = ota_progress_cb;
    opts.detail = ota_detail_cb;
    opts.commit_gate = ota_commit_gate;
    opts.cancel_flag = &g_ota_cancel_req;
    opts.active_pid = &g_ota_child_pid;
    PadGithubStatus st = PadGithubRunUpdateForChannelEx(
        ver[0] ? ver : NULL, allow_prerelease != 0, NULL, &opts);
    pthread_mutex_lock(&g_ota_lock);
    __atomic_store_n(&g_ota_child_pid, -1, __ATOMIC_RELEASE);
    g_ota_code = (int)st;
    if (st == PadGhOK) {
        g_ota_state = 2;
        g_ota_percent = 100;
        g_ota_exact_percent = 100;
        g_ota_retry = 0;
        g_ota_failed_stage[0] = 0;
        strlcpy(g_ota_stage, "done", sizeof(g_ota_stage));
        strlcpy(g_ota_msg, "新版本已写入并校验通过，重启后生效", sizeof(g_ota_msg));
    } else if (st == PadGhCancelled || __atomic_load_n(&g_ota_cancel_req, __ATOMIC_ACQUIRE)) {
        g_ota_state = 4;
        g_ota_code = (int)PadGhCancelled;
        g_ota_bps = 0;
        g_ota_retry = 0;
        if (!g_ota_failed_stage[0]) strlcpy(g_ota_failed_stage, g_ota_stage, sizeof(g_ota_failed_stage));
        if (strcmp(g_ota_failed_stage, "download") != 0 && strcmp(g_ota_failed_stage, "python_download") != 0 &&
            strcmp(g_ota_failed_stage, "kernelcache") != 0) {
            g_ota_done = 0; g_ota_total = 0; g_ota_resumed = 0;
        }
        strlcpy(g_ota_stage, "cancelled", sizeof(g_ota_stage));
        strlcpy(g_ota_msg, "已取消更新，已下载进度已保存", sizeof(g_ota_msg));
    } else {
        g_ota_state = 3;
        g_ota_bps = 0;
        g_ota_retry = 0;
        if (!g_ota_failed_stage[0]) strlcpy(g_ota_failed_stage, g_ota_stage, sizeof(g_ota_failed_stage));
        if (strcmp(g_ota_failed_stage, "download") != 0 && strcmp(g_ota_failed_stage, "python_download") != 0 &&
            strcmp(g_ota_failed_stage, "kernelcache") != 0) {
            g_ota_done = 0; g_ota_total = 0; g_ota_resumed = 0;
        }
        strlcpy(g_ota_stage, "failed", sizeof(g_ota_stage));
        if (!g_ota_msg[0] || !strncmp(g_ota_msg, "正在", 6) || !strncmp(g_ota_msg, "网络波动", 12)) {
            const char *fallback = "更新过程未能完成，请重试";
            if (st == PadGhDownloadFailed) fallback = "网络连接中断，已下载进度已保存，可重试续传";
            else if (st == PadGhDigestMismatch) fallback = "更新包完整性校验未通过，请重试";
            else if (st == PadGhSignatureFailed) fallback = "运行环境签名校验未通过";
            else if (st == PadGhCacheError) fallback = "更新缓存目录不可写";
            else if (st == PadGhBusy) fallback = "已有更新任务正在进行中";
            strlcpy(g_ota_msg, fallback, sizeof(g_ota_msg));
        }
    }
    pthread_mutex_unlock(&g_ota_lock);
    return NULL;
}

static int start_ota_job(const char *version, int allow_prerelease)
{
    PadGhPart core[3];
    const char *pre = NULL;
    if (version && (!*version || strlen(version) >= sizeof(g_ota_version) ||
                    !padGhVersion(version, core, &pre))) return -2;
    pthread_mutex_lock(&g_ota_lock);
    if (g_ota_state == 1) {
        pthread_mutex_unlock(&g_ota_lock);
        return -1;
    }
    g_ota_state = 1;
    g_ota_percent = 0;
    g_ota_exact_percent = 0;
    g_ota_code = 0;
    g_ota_allow_pre = (allow_prerelease || pre != NULL) ? 1 : 0;
    g_ota_done = 0;
    g_ota_total = 0;
    g_ota_resumed = 0;
    g_ota_bps = 0;
    g_ota_retry = 0;
    g_ota_max_retry = 0;
    __atomic_store_n(&g_ota_cancel_req, 0, __ATOMIC_RELEASE);
    __atomic_store_n(&g_ota_child_pid, -1, __ATOMIC_RELEASE);
    strlcpy(g_ota_stage, "starting", sizeof(g_ota_stage));
    g_ota_failed_stage[0] = 0;
    const char *norm_ver = (version && *version == 'v') ? version + 1 : (version ? version : "");
    strlcpy(g_ota_version, version ? version : (allow_prerelease ? "--prerelease" : ""), sizeof(g_ota_version));
    strlcpy(g_ota_target_ver, norm_ver, sizeof(g_ota_target_ver));
    g_ota_file[0] = 0;
    strlcpy(g_ota_msg, "正在准备更新环境", sizeof(g_ota_msg));
    pthread_mutex_unlock(&g_ota_lock);

    OtaJobArg *arg = (OtaJobArg *)calloc(1, sizeof(OtaJobArg));
    if (!arg) {
        pthread_mutex_lock(&g_ota_lock);
        g_ota_state = 3;
        g_ota_code = (int)PadGhCacheError;
        strlcpy(g_ota_failed_stage, "starting", sizeof(g_ota_failed_stage));
        strlcpy(g_ota_stage, "failed", sizeof(g_ota_stage));
        strlcpy(g_ota_msg, "更新缓存目录不可写", sizeof(g_ota_msg));
        pthread_mutex_unlock(&g_ota_lock);
        return -3;
    }
    if (version && *version) strlcpy(arg->ver, version, sizeof(arg->ver));
    arg->allow_prerelease = (allow_prerelease || pre != NULL) ? 1 : 0;
    pthread_t th;
    if (pthread_create(&th, NULL, ota_worker, arg) != 0) {
        free(arg);
        pthread_mutex_lock(&g_ota_lock);
        g_ota_state = 3;
        g_ota_code = (int)PadGhUpdateFailed;
        strlcpy(g_ota_failed_stage, "starting", sizeof(g_ota_failed_stage));
        strlcpy(g_ota_stage, "failed", sizeof(g_ota_stage));
        strlcpy(g_ota_msg, "更新过程未能完成，请重试", sizeof(g_ota_msg));
        pthread_mutex_unlock(&g_ota_lock);
        return -3;
    }
    pthread_detach(th);
    return 0;
}

static void serve_client(int fd)
{
    char line[96], reply[2048];
    size_t used = 0;
    int restart = 0, power_off = 0;
    const char *response = "ERR unauthorized\n";
    struct timeval timeout = { .tv_sec = 2 };
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout))) return;
    if (!authorized(fd)) goto send_reply;
    response = "ERR invalid command\n";
    uint64_t start = clock_gettime_nsec_np(CLOCK_MONOTONIC);
    for (;;) {
        if (used == sizeof(line) || clock_gettime_nsec_np(CLOCK_MONOTONIC) - start > 2000000000ULL)
            goto send_reply;
        ssize_t n = read(fd, line + used, sizeof(line) - used);
        if (n <= 0 || memchr(line + used, '\0', (size_t)n)) goto send_reply;
        used += (size_t)n;
        char *end = memchr(line, '\n', used);
        if (!end) continue;
        if (end != line + used - 1) goto send_reply;
        *end = 0;
        break;
    }
    if (!authorized(fd)) {
        response = "ERR unauthorized\n";
    } else if (!strcmp(line, "status")) {
        char name[16] = {0}, counters[80] = {0};
        size_t length = sizeof(name);
        response = "ERR status\n";
        if (sysctlbyname("hw.opd2404_boot_next", name, &length, NULL, 0)) goto send_reply;
        length = sizeof(counters);
        if (sysctlbyname("hw.opd2404_boot_guard", counters, &length, NULL, 0))
            strcpy(counters, "guard=unavailable");
        snprintf(reply, sizeof(reply), "OK next=%s %s\n", name, counters);
        response = reply;
    } else if (!strcmp(line, "ota-status")) {
        static const char *const kStates[] = {"idle", "running", "done", "error", "cancelled"};
        pthread_mutex_lock(&g_ota_lock);
        int st = (g_ota_state >= 0 && g_ota_state <= 4) ? g_ota_state : 3;
        snprintf(reply, sizeof(reply), "OK state=%s percent=%d stage=%s code=%d\n",
                 kStates[st], g_ota_percent, g_ota_stage, g_ota_code);
        pthread_mutex_unlock(&g_ota_lock);
        response = reply;
    } else if (!strcmp(line, "ota-detail")) {
        static const char *const kStates[] = {"idle", "running", "done", "error", "cancelled"};
        char esc_stage[128], esc_failed[128], esc_ver[96], esc_file[192], esc_msg[384];
        pthread_mutex_lock(&g_ota_lock);
        int st = (g_ota_state >= 0 && g_ota_state <= 4) ? g_ota_state : 3;
        json_escape(g_ota_stage, esc_stage, sizeof(esc_stage));
        json_escape(g_ota_failed_stage, esc_failed, sizeof(esc_failed));
        json_escape(g_ota_target_ver, esc_ver, sizeof(esc_ver));
        json_escape(g_ota_file, esc_file, sizeof(esc_file));
        json_escape(g_ota_msg, esc_msg, sizeof(esc_msg));
        int written = snprintf(reply, sizeof(reply),
                 "OK {\"state\":\"%s\",\"percent\":%d,\"exact_percent\":%d,\"stage\":\"%s\",\"failed_stage\":\"%s\",\"code\":%d,"
                 "\"version\":\"%s\",\"allow_prerelease\":%s,\"file\":\"%s\","
                 "\"done\":%lld,\"total\":%lld,\"resumed\":%lld,\"bps\":%lld,"
                 "\"retry\":%d,\"max_retry\":%d,\"msg\":\"%s\"}\n",
                 kStates[st], g_ota_percent, g_ota_exact_percent, esc_stage, esc_failed, g_ota_code,
                 esc_ver, g_ota_allow_pre ? "true" : "false", esc_file,
                 g_ota_done, g_ota_total, g_ota_resumed, g_ota_bps,
                 g_ota_retry, g_ota_max_retry, esc_msg);
        pthread_mutex_unlock(&g_ota_lock);
        if (written > 0 && (size_t)written < sizeof(reply)) response = reply;
        else response = "ERR ota-detail\n";
    } else if (!strcmp(line, "ota-cancel")) {
        pthread_mutex_lock(&g_ota_lock);
        if (g_ota_state == 1) {
            if (!strcmp(g_ota_stage, "backup") || !strcmp(g_ota_stage, "switch") ||
                !strcmp(g_ota_stage, "verify_commit") || !strcmp(g_ota_stage, "complete")) {
                pthread_mutex_unlock(&g_ota_lock);
                response = "ERR committing\n";
            } else {
                /* 仅设置原子取消标志；由持有子进程的工作线程协作发送 SIGTERM，杜绝跨线程误杀复用 PID。 */
                __atomic_store_n(&g_ota_cancel_req, 1, __ATOMIC_RELEASE);
                strlcpy(g_ota_msg, "正在安全暂停并保存已下载进度", sizeof(g_ota_msg));
                pthread_mutex_unlock(&g_ota_lock);
                response = "OK\n";
            }
        } else {
            pthread_mutex_unlock(&g_ota_lock);
            response = "OK idle\n";
        }
    } else if (!strcmp(line, "ota-start") || !strncmp(line, "ota-start ", 10)) {
        const char *arg = line[9] == ' ' ? line + 10 : NULL;
        int rc;
        if (arg && !strcmp(arg, "--prerelease")) {
            rc = start_ota_job(NULL, 1);
        } else {
            rc = start_ota_job(arg, 0);
        }
        if (rc == 0) response = "OK\n";
        else if (rc == -1) response = "ERR busy\n";
        else if (rc == -2) response = "ERR invalid version\n";
        else response = "ERR ota-start\n";
    } else {
        /* 安装任务运行期间不允许另行改变启动目标或电源状态。 */
        pthread_mutex_lock(&g_ota_lock);
        int busy = g_ota_state == 1;
        pthread_mutex_unlock(&g_ota_lock);
        if (busy) {
            response = "ERR updating\n";
            goto send_reply;
        }
        if (!strcmp(line, "shutdown")) {
            response = "OK\n";
            power_off = 1;
            goto send_reply;
        }
        int request = !strncmp(line, "restart ", 8);
        if (!request && strncmp(line, "set-next ", 9)) goto send_reply;
        unsigned id = target_id(line + (request ? 8 : 9));
        if (id > STAGE0_ID_FASTBOOT || (request && !id)) goto send_reply;
        response = "ERR set-next\n";
        if (next_target(id)) goto send_reply;
        response = "OK\n";
        restart = request;
    }
send_reply:
    if (!write_all(fd, response, strlen(response)) && (restart || power_off)) {
        pid_t mid = fork();
        if (mid == 0) {
            close(fd);
            if (fork() == 0) restart_helper(power_off);
            _exit(0);
        }
        if (mid > 0) {
            int st = 0;
            while (waitpid(mid, &st, 0) < 0 && errno == EINTR) {}
        }
    }
}

static int run_daemon(void)
{
    if (geteuid()) { errno = EPERM; return -1; }
    umask(0007);
    remove_legacy_companion();
    signal(SIGPIPE, SIG_IGN);
    signal(SIGCHLD, SIG_DFL);
    struct sockaddr_un addr = {.sun_family = AF_UNIX, .sun_len = sizeof(addr)};
    strlcpy(addr.sun_path, BOOT_SOCKET, sizeof(addr.sun_path));
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) ||
        (unlink(BOOT_SOCKET) && errno != ENOENT) ||
        bind(fd, (struct sockaddr *)&addr, sizeof(addr)) ||
        chmod(BOOT_SOCKET, 0666) || listen(fd, 8)) goto fail;
    struct pollfd listener = {.fd = fd, .events = POLLIN};
    for (;;) {
        refresh_agent();
        int ready = poll(&listener, 1, 3000);
        if (!ready || (ready < 0 && errno == EINTR)) continue;
        if (ready < 0 || !(listener.revents & POLLIN)) break;
        int client = accept(fd, NULL, NULL);
        if (client < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            break;
        }
        serve_client(client);
        close(client);
    }
fail:
    close(fd);
    return -1;
}

#elif defined(__linux__)
#include <fcntl.h>
#include <glob.h>
#include <limits.h>
#include <linux/fs.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/ioctl.h>

static int open_sdam(int flags)
{
    const char suffix[] = "/pmic@0/nvram@7100";
    glob_t matches = {0};
    int found = -1, error = ENODEV;
    if (glob("/sys/bus/nvmem/devices/spmi_sdam*/of_node", 0, NULL, &matches) == 0) {
        for (size_t i = 0; i < matches.gl_pathc; ++i) {
            char path[PATH_MAX];
            char *link = matches.gl_pathv[i];
            if (!realpath(link, path)) continue;
            size_t n = strlen(path);
            if (n < sizeof(suffix) - 1 || strcmp(path + n - (sizeof(suffix) - 1), suffix)) continue;
            const char *slash = strrchr(link, '/');
            if (!slash) continue;
            char nvmem_path[PATH_MAX];
            int plen = snprintf(nvmem_path, sizeof(nvmem_path), "%.*s/nvmem", (int)(slash - link), link);
            if (plen <= 0 || (size_t)plen >= sizeof(nvmem_path)) continue;
            int fd = open(nvmem_path, flags | O_CLOEXEC);
            if (fd < 0) { error = errno; continue; }
            uint8_t header;
            if (pread(fd, &header, 1, 0x44) != 1 || header != 0x04) {
                close(fd);
                continue;
            }
            if (found >= 0) {
                close(fd);
                close(found);
                found = -1;
                error = EEXIST;
                break;
            }
            found = fd;
        }
    }
    globfree(&matches);
    if (found < 0) errno = error;
    return found;
}

static int access_target(unsigned id, int writing)
{
    int fd = open_sdam(writing ? O_RDWR : O_RDONLY);
    if (fd < 0) return -1;
    uint8_t pair[2] = {0}, check[2];
    if (id) stage0_pair_encode((uint8_t)id, pair);
    if ((writing && pwrite(fd, pair, 2, 0x50) != 2) || pread(fd, check, 2, 0x50) != 2 ||
        (writing && memcmp(check, pair, 2))) {
        close(fd);
        errno = EIO;
        return -1;
    }
    if (!writing) {
        unsigned target;
        stage0_sdam_decode_request(check, &target);
        printf("next=%s\n", targets[target] ? targets[target] : "none");
    }
    return close(fd);
}

static int next_target(unsigned id)
{
    return access_target(id, 1);
}

struct disk {
    int fd;
    int error;
};

static int read_slot(void *context, unsigned slot, uint8_t *record)
{
    struct disk *disk = context;
    if (pread(disk->fd, record, BOOT_GUARD_RECORD_BYTES, slot * BOOT_GUARD_SLOT_BYTES)
        == BOOT_GUARD_RECORD_BYTES) return 0;
    disk->error = EIO;
    return -1;
}

static int write_slot(void *context, unsigned slot, const uint8_t *record)
{
    struct disk *disk = context;
    uint8_t page[BOOT_GUARD_SLOT_BYTES] = {0};
    if (disk->error || slot >= BOOT_GUARD_SLOTS) return -1;
    memcpy(page, record, BOOT_GUARD_RECORD_BYTES);
    if (pwrite(disk->fd, page, sizeof(page), slot * sizeof(page)) != (ssize_t)sizeof(page)) return -1;
    return fsync(disk->fd);
}

static int guard(int clear)
{
    struct disk disk = {open("/dev/disk/by-partlabel/macos_nvram",
                             (clear ? O_RDWR | O_SYNC : O_RDONLY) | O_CLOEXEC), 0};
    if (disk.fd < 0) return -1;
    const struct boot_guard_io io = {read_slot, write_slot, &disk};
    uint64_t bytes = 0;
    if (flock(disk.fd, clear ? LOCK_EX : LOCK_SH) ||
        ioctl(disk.fd, BLKGETSIZE64, &bytes) || bytes != (8u << 20)) {
        disk.error = EIO;
    } else if (clear) {
        if (boot_guard_clear(&io)) disk.error = EIO;
    } else {
        struct boot_guard_state state;
        boot_guard_load(&io, &state);
        if (state.slot >= 0) disk.error = 0;
        if (!disk.error)
            printf("launcher=%u boot_bin=%u macos=%u linux=%u\n", (unsigned)state.g.launcher,
                   (unsigned)state.g.boot_bin, (unsigned)state.g.macos, (unsigned)state.g.linux_os);
    }
    if (close(disk.fd)) return -1;
    if (disk.error) { errno = disk.error; return -1; }
    return 0;
}

static int status(void)
{
    if (access_target(STAGE0_ID_NONE, 0)) return -1;
    return guard(0);
}
#else
#error "需要 macOS 或 Linux"
#endif

int main(int argc, char **argv)
{
    int rc;
#ifdef __APPLE__
    if (argc == 2 && !strcmp(argv[1], "boot-health")) {
        const char *reason;
        int healthy = boot_health(&reason);
        puts(reason);
        return healthy ? 0 : 1;
    }
    if (argc == 2 && !strcmp(argv[1], "daemon")) {
        if (run_daemon()) perror("boot-switch daemon");
        return 1;
    }
#endif
    if (argc == 2 && !strcmp(argv[1], "status")) {
        rc = status();
        if (rc && (errno == ENOTSUP || errno == ENOENT)) {
            puts("guard=unavailable");
            return 0;
        }
    } else if (argc == 2 && !strcmp(argv[1], "clear-attempts")) {
        rc = guard(1);
    } else if (argc == 3 && !strcmp(argv[1], "set-next")) {
        unsigned id = target_id(argv[2]);
        if (id > STAGE0_ID_FASTBOOT) goto usage;
        rc = next_target(id);
    } else if ((argc == 3 || (argc == 4 && !strcmp(argv[3], "--no-reboot"))) &&
               !strcmp(argv[1], "next")) {
        unsigned id = target_id(argv[2]);
        if (id > STAGE0_ID_FASTBOOT || (!id && argc != 4)) goto usage;
        rc = next_target(id);
        if (!rc && argc == 3) rc = reboot(RB_AUTOBOOT);
    } else {
usage:
#ifdef __APPLE__
        fputs("boot-switch boot-health\n", stderr);
#endif
        fputs("boot-switch status | clear-attempts | set-next TARGET | next none --no-reboot | next android|macos|menu|fastboot [--no-reboot]\n", stderr);
        return 2;
    }
    if (rc) perror("boot-switch");
    return rc ? 1 : 0;
}
