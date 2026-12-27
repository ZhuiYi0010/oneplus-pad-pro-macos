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

static int sync_agent(const char *source, const char *agent)
{
    int src = open(source, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (src < 0) {
        struct stat existing;
        /* macOS 内核 NGPUADD2 已将 Library/LaunchAgents/ 直接写入 /Library/LaunchAgents/ */
        if (errno == ENOENT && !lstat(agent, &existing) && S_ISREG(existing.st_mode) &&
            existing.st_uid == 0 && !(existing.st_mode & 0022))
            return 0;
        return -1;
    }
    struct stat st, dir_st;
    char tmp[] = "/Library/LaunchAgents/.opd2404.XXXXXX";
    int dirfd = -1;
    int result = -1;
    if (fstat(src, &st) || !S_ISREG(st.st_mode) || st.st_uid != 0 || (st.st_mode & 0022))
        goto done;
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
    char buf[4096];
    ssize_t n;
    while ((n = read(src, buf, sizeof(buf))) > 0)
        if (write_all(dest, buf, (size_t)n)) { n = -1; break; }
    int failed = n < 0 || fchown(dest, 0, 0) || fchmod(dest, 0644) || fsync(dest);
    if (!close(dest) && !failed) result = rename(tmp, agent);
    if (result) unlink(tmp);
done:
    if (dirfd >= 0) close(dirfd);
    close(src);
    return result;
}

static uid_t console_owner(void)
{
    struct stat st;
    return stat("/dev/console", &st) ? (uid_t)-1 : st.st_uid;
}

static int run_launchctl(const char *cmd, const char *arg1, const char *arg2)
{
    void (*prev)(int) = signal(SIGCHLD, SIG_DFL);
    pid_t pid = fork();
    if (pid < 0) {
        signal(SIGCHLD, prev);
        return -1;
    }
    if (!pid) {
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            if (devnull > STDERR_FILENO) close(devnull);
        }
        if (arg2) execl("/bin/launchctl", "launchctl", cmd, arg1, arg2, (char *)NULL);
        else execl("/bin/launchctl", "launchctl", cmd, arg1, (char *)NULL);
        _exit(127);
    }
    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            signal(SIGCHLD, prev);
            return -1;
        }
    }
    signal(SIGCHLD, prev);
    return (WIFEXITED(status) && WEXITSTATUS(status) == 0) ? 0 : -1;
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
    struct stat lst, tst;
    if (lstat("/Applications/PadCompanion.app", &lst) == 0 && S_ISLNK(lst.st_mode)) {
        if (stat("/Applications/PadCompanion.app/Contents/MacOS/PadCompanion", &tst) != 0)
            (void)unlink("/Applications/PadCompanion.app");
    }
    clear_quarantine_tree("/Applications/PadCompanion.app", 0);
    clear_quarantine_tree("/Library/Input Methods/PadTouchKeyboard.app", 0);
    /* 确保远程登录 SSH 在开机时自动就绪，便于电脑端免回 Android 直接推送更新与查看实时日志 */
    (void)run_launchctl("enable", "system/com.openssh.sshd", NULL);
    if (run_launchctl("print", "system/com.openssh.sshd", NULL) != 0) {
        (void)run_launchctl("bootstrap", "system", "/System/Library/LaunchDaemons/ssh.plist");
    }
}

static void refresh_agent(void)
{
    static uid_t previous = (uid_t)-1;
    static int osk_done, companion_done;
    repair_builtin_app_bundles();
    uid_t uid = console_owner();
    // 登录窗口可能先后由多个系统账号持有，统一按同一会话处理。
    if (uid == (uid_t)-1 || uid < 500) uid = 0;
    if (uid != previous) {
        osk_done = companion_done = 0;
        previous = uid;
    }
    if (osk_done && companion_done) return;
    char domain[32] = "loginwindow";
    if (uid) snprintf(domain, sizeof(domain), "gui/%u", (unsigned)uid);
    if (!osk_done && !sync_agent("/private/var/ngpu" OSK_AGENT, OSK_AGENT))
        osk_done = !bootstrap_agent(domain, OSK_AGENT);
    if (!companion_done && !sync_agent("/private/var/ngpu" COMPANION_AGENT, COMPANION_AGENT)) {
        struct stat bin_st;
        if (!uid) {
            companion_done = 1;
        } else if (stat("/Applications/PadCompanion.app/Contents/MacOS/PadCompanion", &bin_st) == 0 &&
                   S_ISREG(bin_st.st_mode)) {
            companion_done = !bootstrap_agent(domain, COMPANION_AGENT);
        }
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

static void restart_helper(void)
{
    /* 等待脚本的退出状态，只有调用失败时才走系统关机程序。 */
    signal(SIGCHLD, SIG_DFL);
    pid_t child = fork();
    if (!child) {
        execl("/usr/bin/osascript", "osascript", "-e",
              "tell application \"System Events\" to restart", (char *)NULL);
        _exit(127);
    }
    int status;
    if (child > 0 && waitpid(child, &status, 0) == child &&
        WIFEXITED(status) && !WEXITSTATUS(status)) _exit(0);
    execl("/sbin/shutdown", "shutdown", "-r", "now", (char *)NULL);
    _exit(127);
}

static void serve_client(int fd)
{
    char line[64], reply[192];
    size_t used = 0;
    int restart = 0;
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
    } else {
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
    if (!write_all(fd, response, strlen(response)) && restart && fork() == 0) {
        close(fd);
        restart_helper();
    }
}

static int run_daemon(void)
{
    if (geteuid()) { errno = EPERM; return -1; }
    umask(0007);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGCHLD, SIG_IGN);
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
        fputs("boot-switch status | clear-attempts | set-next TARGET | next none --no-reboot | next android|macos|menu|fastboot [--no-reboot]\n", stderr);
        return 2;
    }
    if (rc) perror("boot-switch");
    return rc ? 1 : 0;
}
