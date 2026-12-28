/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef OPD2404_GITHUB_UPDATE_BACKEND_H
#define OPD2404_GITHUB_UPDATE_BACKEND_H

/*
 * Synchronous worker-thread APIs. PadGithubCheckLatest (Objective-C) needs no
 * privileges. PadGithubRunUpdate (C) belongs in the privileged helper. The
 * callback receives borrowed ASCII stage names, valid for the call only.
 */
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

typedef struct {
    char phase[32];
    char version[48];
    char file[96];
    char msg[192];
    long long done_bytes;
    long long total_bytes;
    long long resumed_bytes;
    long long bps;
    int retry;
    int max_retry;
    int exact_percent; /* -1 表示未指定 */
} PadGithubDetail;

typedef void (*PadGithubProgress)(void *context, int percent, const char *stage);
typedef void (*PadGithubDetailCallback)(void *context, const PadGithubDetail *detail);

typedef struct {
    const char *start;
    size_t length;
    bool numeric;
} PadGhPart;

static inline bool padGhPart(const char **cursor, PadGhPart *part, bool build)
{
    const char *p = *cursor;
    part->start = p;
    part->numeric = true;
    while ((*p >= '0' && *p <= '9') || (*p >= 'A' && *p <= 'Z') ||
           (*p >= 'a' && *p <= 'z') || *p == '-') {
        if (*p < '0' || *p > '9') part->numeric = false;
        ++p;
    }
    *cursor = p;
    part->length = (size_t)(p - part->start);
    return part->length && (build || !part->numeric || part->length == 1 || *part->start != '0');
}

static inline bool padGhVersion(const char *s, PadGhPart core[3], const char **pre)
{
    if (!s) return false;
    if (*s == 'v') ++s;
    for (int i = 0; i < 3; ++i) {
        if (i && *s++ != '.') return false;
        core[i].start = s;
        core[i].numeric = true;
        while (*s >= '0' && *s <= '9') ++s;
        core[i].length = (size_t)(s - core[i].start);
        if (!core[i].length || (core[i].length > 1 && *core[i].start == '0')) return false;
    }
    *pre = NULL;
    for (int build = 0; build <= 1; ++build) {
        if (*s != (build ? '+' : '-')) continue;
        if (!build) *pre = s + 1;
        do {
            PadGhPart part;
            ++s;
            if (!padGhPart(&s, &part, build != 0)) return false;
        } while (*s == '.');
    }
    return !*s;
}

static inline int padGhComparePart(PadGhPart a, PadGhPart b)
{
    if (a.numeric != b.numeric) return a.numeric ? -1 : 1;
    int length = (a.length > b.length) - (a.length < b.length);
    if (a.numeric && length) return length; /* No integer conversion or overflow. */
    int cmp = memcmp(a.start, b.start, a.length < b.length ? a.length : b.length);
    return cmp ? (cmp > 0 ? 1 : -1) : length;
}

/* SemVer 2.0, optional lower-case v. Invalid inputs never compare as equal. */
static inline bool PadGithubCompareVersions(const char *a, const char *b, int *order)
{
    PadGhPart left[3], right[3];
    const char *p, *q;
    if (!order || !padGhVersion(a, left, &p) || !padGhVersion(b, right, &q)) return false;
    for (int i = 0; i < 3; ++i) {
        *order = padGhComparePart(left[i], right[i]);
        if (*order) return true;
    }
    *order = (p == NULL) - (q == NULL);
    while (p && q) {
        PadGhPart x, y;
        if (!padGhPart(&p, &x, false) || !padGhPart(&q, &y, false)) return false;
        *order = padGhComparePart(x, y);
        if (*order) break;
        *order = (*p == '.') - (*q == '.');
        if (*p != '.' || *q != '.') break;
        ++p;
        ++q;
    }
    return true;
}

static inline bool PadGithubParseProgress(const char *line, int *percent, char stage[64])
{
    if (!line || !percent || !stage || strncmp(line, "PROGRESS ", 9)) return false;
    const char *p = line + 9;
    int value = 0;
    while (*p >= '0' && *p <= '9') {
        if (p - line >= 12) return false;
        value = value * 10 + (*p++ - '0');
    }
    if (value > 100 || p == line + 9 || *p++ != ' ') return false;
    size_t n = strspn(p, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-");
    if (!n || n >= 64 || (p[n] && strcmp(p + n, "\n") && strcmp(p + n, "\r\n"))) return false;
    memcpy(stage, p, n);
    stage[n] = 0;
    *percent = value;
    return true;
}

static inline void padGhUrlDecode(const char *src, size_t len, char *dst, size_t cap)
{
    size_t i = 0, o = 0;
    while (i < len && o + 1 < cap) {
        if (src[i] == '%' && i + 2 < len) {
            unsigned int hi = 0, lo = 0;
            char c1 = src[i + 1], c2 = src[i + 2];
            bool ok1 = (c1 >= '0' && c1 <= '9') ? (hi = (unsigned)(c1 - '0'), true)
                     : (c1 >= 'A' && c1 <= 'F') ? (hi = (unsigned)(c1 - 'A' + 10), true)
                     : (c1 >= 'a' && c1 <= 'f') ? (hi = (unsigned)(c1 - 'a' + 10), true) : false;
            bool ok2 = (c2 >= '0' && c2 <= '9') ? (lo = (unsigned)(c2 - '0'), true)
                     : (c2 >= 'A' && c2 <= 'F') ? (lo = (unsigned)(c2 - 'A' + 10), true)
                     : (c2 >= 'a' && c2 <= 'f') ? (lo = (unsigned)(c2 - 'a' + 10), true) : false;
            if (ok1 && ok2) {
                unsigned char ch = (unsigned char)((hi << 4) | lo);
                if (ch >= 32 && ch != 127) dst[o++] = (char)ch;
                else dst[o++] = ' ';
                i += 3;
                continue;
            }
        }
        unsigned char c = (unsigned char)src[i++];
        if (c >= 32 && c != 127) dst[o++] = (char)c;
    }
    dst[o] = 0;
}

static inline bool padGhParseLL(const char *s, size_t len, long long *out)
{
    if (!len || len > 18) return false;
    long long v = 0;
    for (size_t i = 0; i < len; ++i) {
        if (s[i] < '0' || s[i] > '9') return false;
        v = v * 10 + (s[i] - '0');
    }
    *out = v;
    return true;
}

static inline bool PadGithubParseDetail(const char *line, PadGithubDetail *out)
{
    if (!line || !out || strncmp(line, "PROGRESS_DETAIL ", 16)) return false;
    memset(out, 0, sizeof(*out));
    out->done_bytes = -1;
    out->total_bytes = -1;
    out->resumed_bytes = -1;
    out->bps = -1;
    out->retry = -1;
    out->max_retry = -1;
    out->exact_percent = -1;

    const char *p = line + 16;
    bool any = false;
    while (*p) {
        while (*p == ' ') ++p;
        if (*p == '\r' || *p == '\n' || !*p) break;
        const char *eq = strchr(p, '=');
        const char *end = p;
        while (*end && *end != ' ' && *end != '\r' && *end != '\n') ++end;
        if (eq && eq > p && eq < end) {
            size_t klen = (size_t)(eq - p);
            const char *val = eq + 1;
            size_t vlen = (size_t)(end - val);
            long long num = 0;
            if (klen == 5 && !strncmp(p, "phase", 5)) {
                padGhUrlDecode(val, vlen, out->phase, sizeof(out->phase));
                any = true;
            } else if (klen == 7 && !strncmp(p, "version", 7)) {
                padGhUrlDecode(val, vlen, out->version, sizeof(out->version));
                any = true;
            } else if (klen == 4 && !strncmp(p, "file", 4)) {
                padGhUrlDecode(val, vlen, out->file, sizeof(out->file));
                any = true;
            } else if (klen == 3 && !strncmp(p, "msg", 3)) {
                padGhUrlDecode(val, vlen, out->msg, sizeof(out->msg));
                any = true;
            } else if (klen == 4 && !strncmp(p, "done", 4) && padGhParseLL(val, vlen, &num)) {
                out->done_bytes = num;
                any = true;
            } else if (klen == 5 && !strncmp(p, "total", 5) && padGhParseLL(val, vlen, &num)) {
                out->total_bytes = num;
                any = true;
            } else if (klen == 7 && !strncmp(p, "resumed", 7) && padGhParseLL(val, vlen, &num)) {
                out->resumed_bytes = num;
                any = true;
            } else if (klen == 3 && !strncmp(p, "bps", 3) && padGhParseLL(val, vlen, &num)) {
                out->bps = num;
                any = true;
            } else if (klen == 5 && !strncmp(p, "retry", 5) && padGhParseLL(val, vlen, &num) && num <= 1000) {
                out->retry = (int)num;
                any = true;
            } else if (klen == 9 && !strncmp(p, "max_retry", 9) && padGhParseLL(val, vlen, &num) && num <= 1000) {
                out->max_retry = (int)num;
                any = true;
            } else if (klen == 5 && !strncmp(p, "exact", 5) && padGhParseLL(val, vlen, &num) && num <= 100) {
                out->exact_percent = (int)num;
                any = true;
            }
        }
        p = end;
    }
    return any;
}

#if defined(__APPLE__) || (defined(__linux__) && defined(_GNU_SOURCE))
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __APPLE__
#include <CommonCrypto/CommonDigest.h>
#include <removefile.h>
#else
#include <openssl/sha.h>
#endif

#define PAD_GH_CACHE "/private/var/db/opd2404-update"
#define PAD_GH_RUNTIME PAD_GH_CACHE "/pyruntime"
#define PAD_GH_FRAMEWORK "/Python.framework/Versions/Current"
#define PAD_GH_PYTHON PAD_GH_RUNTIME PAD_GH_FRAMEWORK "/bin/python3"
#define PAD_GH_UPDATE "/private/var/ngpu/bin/pad-update"
#define PAD_GH_CURL "/usr/bin/curl"
#define PAD_GH_PKG_PARTIAL PAD_GH_CACHE "/python-3.14.11-macos11.pkg.partial"
#define PAD_GH_PKG_EXPECTED_BYTES 49000000LL
/* https://www.python.org/downloads/release/python-31411/ (macOS universal2) */
#define PAD_GH_PKG "https://www.python.org/ftp/python/3.14.11/python-3.14.11-macos11.pkg"
#define PAD_GH_SHA256 "ce89b7aaf6567e80fb08ff2e99626c5779ebf40cba81bcae477060a4b7eefbf9"

typedef enum {
    PadGhOK = 0, PadGhInvalidArgument, PadGhCacheError, PadGhBusy,
    PadGhDownloadFailed, PadGhDigestMismatch, PadGhSignatureFailed,
    PadGhExtractionFailed, PadGhPythonFailed, PadGhUpdateFailed,
    PadGhCancelled
} PadGithubStatus;

typedef bool (*PadGithubCommitGate)(void *context, const char *stage);

typedef struct {
    PadGithubProgress progress;
    PadGithubDetailCallback detail;
    PadGithubCommitGate commit_gate; /* 可选原子门禁：与 daemon 共享互斥锁检查取消并锁定提交阶段 */
    void *context;
    int *cancel_flag; /* 原子 int 取消标志：仅持有子进程的工作线程发送终止信号 */
    pid_t *active_pid;
    const char *watch_file;
    long long watch_total_hint;
    long long watch_resumed;
    const char *watch_phase;
    const char *watch_label;
} PadGhRunOpts;

static inline long long padGhNowMs(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) return 0;
    return (long long)ts.tv_sec * 1000LL + ts.tv_nsec / 1000000LL;
}

static inline void padGhEmitDetail(const PadGhRunOpts *opts, const PadGithubDetail *d)
{
    if (opts && opts->detail && d) opts->detail(opts->context, d);
}

static inline bool padGhIsCommitStage(const char *stage)
{
    return stage && (!strcmp(stage, "backup") || !strcmp(stage, "switch") ||
                     !strcmp(stage, "verify_commit") || !strcmp(stage, "complete"));
}

static inline void padGhProcessLine(const char *line, const PadGhRunOpts *opts, bool *in_commit_zone, bool *cancelled, int gate_fd)
{
    if (!opts) return;
    int percent = 0;
    char stage[64];
    PadGithubDetail detail;
    if (PadGithubParseProgress(line, &percent, stage)) {
        if (in_commit_zone && padGhIsCommitStage(stage)) {
            if (!*in_commit_zone) {
                bool allow = true;
                if (opts->commit_gate) allow = opts->commit_gate(opts->context, stage);
                else if (opts->cancel_flag && __atomic_load_n(opts->cancel_flag, __ATOMIC_ACQUIRE)) allow = false;
                if (!allow) {
                    if (gate_fd >= 0) { char ch = 'C'; (void)write(gate_fd, &ch, 1); }
                    if (cancelled) *cancelled = true;
                    return;
                }
                *in_commit_zone = true;
                if (gate_fd >= 0) { char ch = 'G'; (void)write(gate_fd, &ch, 1); }
            }
        }
        if (opts->progress) opts->progress(opts->context, percent, stage);
    } else if (PadGithubParseDetail(line, &detail)) {
        if (in_commit_zone && padGhIsCommitStage(detail.phase)) {
            if (!*in_commit_zone) {
                bool allow = true;
                if (opts->commit_gate) allow = opts->commit_gate(opts->context, detail.phase);
                else if (opts->cancel_flag && __atomic_load_n(opts->cancel_flag, __ATOMIC_ACQUIRE)) allow = false;
                if (!allow) {
                    if (gate_fd >= 0) { char ch = 'C'; (void)write(gate_fd, &ch, 1); }
                    if (cancelled) *cancelled = true;
                    return;
                }
                *in_commit_zone = true;
                if (gate_fd >= 0) { char ch = 'G'; (void)write(gate_fd, &ch, 1); }
            }
        }
        if (opts->detail) opts->detail(opts->context, &detail);
    }
}

/* Use an absolute executable, separate argv entries and an allowlisted env.
 * In particular, never inherit PYTHONPATH, DYLD_*, proxy or curl config from
 * the caller. The official framework links to /Library/Frameworks, including
 * libssl/libzstd. Redirect those lookups in the child alone. */
static inline int padGhRunEx(const char *const argv[], const char *runtime, char *output, size_t capacity,
                             const PadGhRunOpts *opts)
{
    char frameworks[PATH_MAX + 64], libraries[PATH_MAX + 96];
    const bool use_gate_pipe = (opts && opts->commit_gate != NULL && (!output || !capacity));
    const char *env[] = {"PATH=/bin:/usr/sbin:/sbin", "LC_ALL=C", "HOME=/var/empty",
                         "SSL_CERT_FILE=/etc/ssl/cert.pem", NULL, NULL, NULL, NULL};
    int ei = 4;
    if (runtime) {
        snprintf(frameworks, sizeof(frameworks), "DYLD_FRAMEWORK_PATH=%s", runtime);
        snprintf(libraries, sizeof(libraries), "DYLD_LIBRARY_PATH=%s" PAD_GH_FRAMEWORK "/lib", runtime);
        env[ei++] = frameworks;
        env[ei++] = libraries;
    }
    if (use_gate_pipe) env[ei++] = "OPD2404_OTA_HANDSHAKE=1";
    int fds[2];
    if (pipe(fds)) return -1;
    int gate_fds[2] = {-1, -1};
    if (use_gate_pipe && pipe(gate_fds)) {
        close(fds[0]);
        close(fds[1]);
        return -1;
    }
    pid_t pid;
    posix_spawn_file_actions_t actions;
    int rc = posix_spawn_file_actions_init(&actions);
    if (!rc) {
        rc = posix_spawn_file_actions_addclose(&actions, fds[0]);
        if (!rc) rc = posix_spawn_file_actions_adddup2(&actions, fds[1], STDOUT_FILENO);
        if (!rc && fds[1] != STDOUT_FILENO) rc = posix_spawn_file_actions_addclose(&actions, fds[1]);
        if (use_gate_pipe) {
            if (!rc) rc = posix_spawn_file_actions_addclose(&actions, gate_fds[1]);
            if (!rc) rc = posix_spawn_file_actions_adddup2(&actions, gate_fds[0], STDIN_FILENO);
            if (!rc && gate_fds[0] != STDIN_FILENO) rc = posix_spawn_file_actions_addclose(&actions, gate_fds[0]);
        } else {
            if (!rc) rc = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
        }
        posix_spawnattr_t attrs;
        if (!rc) rc = posix_spawnattr_init(&attrs);
        if (!rc) {
#ifdef __APPLE__
            rc = posix_spawnattr_setflags(&attrs, POSIX_SPAWN_CLOEXEC_DEFAULT);
            if (!rc && fds[0] != STDERR_FILENO && fds[1] != STDERR_FILENO && fcntl(STDERR_FILENO, F_GETFD) != -1)
                rc = posix_spawn_file_actions_addinherit_np(&actions, STDERR_FILENO);
#endif
            if (!rc) rc = posix_spawn(&pid, argv[0], &actions, &attrs, (char *const *)argv, (char *const *)env);
            posix_spawnattr_destroy(&attrs);
        }
        posix_spawn_file_actions_destroy(&actions);
    }
    close(fds[1]);
    if (use_gate_pipe) close(gate_fds[0]);
    if (rc) {
        close(fds[0]);
        if (use_gate_pipe) close(gate_fds[1]);
        return -1;
    }
    if (opts && opts->active_pid) __atomic_store_n(opts->active_pid, pid, __ATOMIC_RELEASE);

    bool ok = true;
    bool cancelled = false;
    bool in_commit_zone = false;
    bool term_sent = false;
    bool kill_sent = false;
    long long term_ms = 0;
    long long start_ms = padGhNowMs();
    long long last_poll_ms = 0;

    if (output && capacity) {
        FILE *stream = fdopen(fds[0], "r");
        if (stream) {
            size_t n = fread(output, 1, capacity - 1, stream);
            output[n] = 0;
            if (fgetc(stream) != EOF || memchr(output, 0, n)) ok = false;
            if (ferror(stream)) ok = false;
            fclose(stream);
        } else {
            ok = false;
            close(fds[0]);
        }
    } else {
        char linebuf[1024];
        size_t linelen = 0;
        bool dropping = false;
        int flags = fcntl(fds[0], F_GETFL, 0);
        if (flags >= 0) fcntl(fds[0], F_SETFL, flags | O_NONBLOCK);
        bool eof = false;
        while (!eof) {
            if (!in_commit_zone && opts && opts->cancel_flag && __atomic_load_n(opts->cancel_flag, __ATOMIC_ACQUIRE)) {
                cancelled = true;
                long long now = padGhNowMs();
                if (!term_sent) {
                    /* 协作式取消：仅发一次 SIGTERM，Python 在写启动分区临界区会延迟退出直至回读完成 */
                    kill(pid, SIGTERM);
                    term_sent = true;
                    term_ms = now;
                } else if (!kill_sent && now - term_ms > 15000) {
                    kill(pid, SIGKILL);
                    kill_sent = true;
                }
            }
            struct pollfd pfd = { .fd = fds[0], .events = POLLIN };
            int pr = poll(&pfd, 1, 250);
            if (pr > 0 && (pfd.revents & (POLLIN | POLLHUP | POLLERR))) {
                char chunk[1024];
                ssize_t n = read(fds[0], chunk, sizeof(chunk));
                if (n > 0) {
                    for (ssize_t i = 0; i < n; ++i) {
                        char c = chunk[i];
                        if (c == '\n') {
                            if (!dropping && linelen > 0) {
                                linebuf[linelen] = 0;
                                padGhProcessLine(linebuf, opts, &in_commit_zone, &cancelled, gate_fds[1]);
                            }
                            linelen = 0;
                            dropping = false;
                        } else if (!dropping) {
                            if (linelen + 1 < sizeof(linebuf)) linebuf[linelen++] = c;
                            else dropping = true;
                        }
                    }
                } else if (n == 0) {
                    if (!dropping && linelen > 0) {
                        linebuf[linelen] = 0;
                        padGhProcessLine(linebuf, opts, &in_commit_zone, &cancelled, gate_fds[1]);
                    }
                    eof = true;
                } else if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) {
                    ok = false;
                    eof = true;
                }
            } else if (pr < 0 && errno != EINTR) {
                ok = false;
                eof = true;
            }
            if (opts && opts->watch_file && opts->detail) {
                long long now = padGhNowMs();
                if (now - last_poll_ms >= 500) {
                    last_poll_ms = now;
                    struct stat wst;
                    if (!lstat(opts->watch_file, &wst) && S_ISREG(wst.st_mode)) {
                        PadGithubDetail d;
                        memset(&d, 0, sizeof(d));
                        snprintf(d.phase, sizeof(d.phase), "%s", opts->watch_phase ?: "python_download");
                        snprintf(d.file, sizeof(d.file), "%s", opts->watch_label ?: "python-3.14.11-macos11.pkg");
                        d.done_bytes = (long long)wst.st_size;
                        d.total_bytes = opts->watch_total_hint;
                        d.resumed_bytes = opts->watch_resumed;
                        long long elapsed = now - start_ms;
                        long long delta = d.done_bytes - d.resumed_bytes;
                        d.bps = (elapsed > 200 && delta > 0) ? (delta * 1000LL / elapsed) : 0;
                        d.retry = -1;
                        d.max_retry = -1;
                        d.exact_percent = (d.total_bytes > 0)
                            ? (int)(d.done_bytes * 4LL / d.total_bytes) : -1;
                        if (d.exact_percent > 4) d.exact_percent = 4;
                        padGhEmitDetail(opts, &d);
                    }
                }
            }
        }
        close(fds[0]);
    }
    if (use_gate_pipe) close(gate_fds[1]);
    int status;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            if (opts && opts->active_pid) __atomic_store_n(opts->active_pid, -1, __ATOMIC_RELEASE);
            return -1;
        }
    }
    if (opts && opts->active_pid) __atomic_store_n(opts->active_pid, -1, __ATOMIC_RELEASE);
    if (cancelled) return -2;
    return ok && WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

static inline int padGhRun(const char *const argv[], const char *runtime, char *output, size_t capacity,
                           PadGithubProgress progress, void *context)
{
    PadGhRunOpts opts;
    memset(&opts, 0, sizeof(opts));
    opts.progress = progress;
    opts.context = context;
    return padGhRunEx(argv, runtime, output, capacity, &opts);
}

static inline bool padGhProxyValid(const char *proxy)
{
    if (!proxy || !*proxy) return true;
    size_t prefix = !strncmp(proxy, "http://", 7) ? 7 : !strncmp(proxy, "https://", 8) ? 8 : 0;
    if (!prefix || !proxy[prefix] || proxy[prefix] == '/') return false;
    for (const unsigned char *p = (const unsigned char *)proxy; *p; ++p)
        if (*p <= 32 || *p == 127) return false;
    return true;
}

static inline bool padGhDetectSystemProxy(char *buf, size_t cap)
{
    if (!buf || cap < 16) return false;
    buf[0] = 0;
#ifdef __APPLE__
    char output[4096];
    const char *args[] = {"/usr/sbin/scutil", "--proxy", NULL};
    if (padGhRun(args, NULL, output, sizeof(output), NULL, NULL)) return false;
    const char *prefixes[2] = {"HTTPS", "HTTP"};
    for (int i = 0; i < 2; ++i) {
        char enKey[32], hostKey[32], portKey[32];
        snprintf(enKey, sizeof(enKey), "%sEnable :", prefixes[i]);
        snprintf(hostKey, sizeof(hostKey), "%sProxy :", prefixes[i]);
        snprintf(portKey, sizeof(portKey), "%sPort :", prefixes[i]);
        const char *en = strstr(output, enKey);
        if (!en) continue;
        en += strlen(enKey);
        while (*en == ' ' || *en == '\t') ++en;
        if (*en != '1') continue;
        const char *hp = strstr(output, hostKey);
        const char *pp = strstr(output, portKey);
        if (!hp || !pp) continue;
        hp += strlen(hostKey);
        pp += strlen(portKey);
        while (*hp == ' ' || *hp == '\t') ++hp;
        while (*pp == ' ' || *pp == '\t') ++pp;
        char host[256] = {0};
        size_t hlen = 0;
        while (hp[hlen] && hp[hlen] != '\n' && hp[hlen] != '\r' && hp[hlen] != ' ' && hlen + 1 < sizeof(host)) {
            host[hlen] = hp[hlen];
            ++hlen;
        }
        host[hlen] = 0;
        int port = atoi(pp);
        if (!hlen || port < 1 || port > 65535) continue;
        int n = snprintf(buf, cap, strchr(host, ':') ? "http://[%s]:%d" : "http://%s:%d", host, port);
        if (n > 0 && (size_t)n < cap && padGhProxyValid(buf)) return true;
        buf[0] = 0;
    }
#else
    (void)buf; (void)cap;
#endif
    return false;
}

static inline bool padGhPythonUsable(const char *path, const char *runtime)
{
    char resolved[PATH_MAX], output[64];
    struct stat file, stub;
    if (!realpath(path, resolved) || !strcmp(resolved, "/usr/bin/python3") ||
        access(path, X_OK) || stat(resolved, &file) || !S_ISREG(file.st_mode)) return false;
    if (!stat("/usr/bin/python3", &stub) && file.st_dev == stub.st_dev && file.st_ino == stub.st_ino)
        return false;
    /* A privileged helper must not run a user-writable interpreter. */
    if (runtime) {
        /* The signed framework ships root:wheel 0775 files. Its private
         * 0700 parent, not the package's mode bits, isolates the tree. */
        struct stat parent;
        size_t n = strlen(runtime);
        if (strncmp(resolved, runtime, n) || resolved[n] != '/' || lstat(runtime, &parent) ||
            !S_ISDIR(parent.st_mode) || parent.st_uid != geteuid() || (parent.st_mode & 0077) ||
            file.st_uid != geteuid()) return false;
    } else if (!geteuid()) {
        for (;;) {
            if (stat(resolved, &file) || file.st_uid || (file.st_mode & 0002) ||
                (file.st_gid && (file.st_mode & 0020))) return false;
            char *slash = strrchr(resolved, '/');
            if (!slash || slash == resolved) break;
            *slash = 0;
        }
    }
    const char *args[] = {path, "-I", "-S", "-B", "-c",
        "import sys, ssl, tomllib, zlib, hashlib, ctypes, zipfile\n"
        "if sys.version_info >= (3, 14): from compression import zstd\n"
        "if sys.version_info >= (3, 11) and ssl.create_default_context().get_ca_certs(): print('pad-python-ok')",
        NULL};
    return !padGhRun(args, runtime, output, sizeof(output), NULL, NULL) && !strcmp(output, "pad-python-ok\n");
}

static inline bool padGhVerifyPackage(const char *path)
{
    int fd = open(path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) return false;
    struct stat info;
    if (fstat(fd, &info) || !S_ISREG(info.st_mode) || info.st_size <= 0 || info.st_size > 80000000) {
        close(fd);
        return false;
    }
    size_t size = (size_t)info.st_size;
    void *data = mmap(NULL, size, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (data == MAP_FAILED) return false;
    unsigned char digest[32];
#ifdef __APPLE__
    bool valid = CC_SHA256(data, (CC_LONG)size, digest) != NULL;
#else
    bool valid = SHA256(data, size, digest) != NULL;
#endif
    munmap(data, size);
    if (!valid) return false;
    char hex[65];
    for (size_t i = 0; i < sizeof(digest); ++i)
        snprintf(hex + 2 * i, 3, "%02x", digest[i]);
    return !strcmp(hex, PAD_GH_SHA256);
}

static inline PadGithubStatus padGhInstallPython(const char *tmp, const char *proxy,
                                                 const PadGhRunOpts *opts)
{
    char pkg[PATH_MAX], payload[PATH_MAX], runtime[PATH_MAX], framework[PATH_MAX], python[PATH_MAX];
    char old[PATH_MAX], output[8192];
    /* 持久化在 PAD_GH_CACHE 目录下以支持断网后跨次续传；校验/验签失败时立即清理。 */
    snprintf(pkg, sizeof(pkg), "%s", PAD_GH_PKG_PARTIAL);
    snprintf(payload, sizeof(payload), "%s/Python_Framework.pkg/Payload", tmp);
    snprintf(runtime, sizeof(runtime), "%s/pyruntime", tmp);
    snprintf(framework, sizeof(framework), "%s/pyruntime/Python.framework", tmp);
    snprintf(python, sizeof(python), "%s/pyruntime" PAD_GH_FRAMEWORK "/bin/python3", tmp);
    snprintf(old, sizeof(old), "%s/old", tmp);
    if (mkdir(runtime, 0700) || mkdir(framework, 0755)) return PadGhCacheError;

    struct stat pst;
    bool have_valid_pkg = false;
    long long resumed = 0;
    if (!lstat(pkg, &pst)) {
        if (!S_ISREG(pst.st_mode) || pst.st_uid != geteuid()) {
            unlink(pkg);
        } else if (pst.st_size > 0 && padGhVerifyPackage(pkg)) {
            have_valid_pkg = true;
        } else {
            resumed = (long long)pst.st_size;
        }
    }

    if (opts && opts->progress) opts->progress(opts->context, 0, "python_download");
    if (!have_valid_pkg) {
        const char *download[] = {PAD_GH_CURL, "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
            "-C", "-", "--connect-timeout", "20", "--retry", "4", "--retry-delay", "2",
            "--speed-limit", "1024", "--speed-time", "30", "--max-filesize", "80000000",
            "--proxy", proxy ? proxy : "", "-o", pkg, PAD_GH_PKG, NULL};
        PadGhRunOpts dl_opts = opts ? *opts : (PadGhRunOpts){0};
        dl_opts.commit_gate = NULL;
        dl_opts.watch_file = pkg;
        dl_opts.watch_total_hint = PAD_GH_PKG_EXPECTED_BYTES;
        dl_opts.watch_resumed = resumed;
        dl_opts.watch_phase = "python_download";
        dl_opts.watch_label = "python-3.14.11-macos11.pkg";
        int rc = -1;
        const int max_attempts = 4;
        bool reset_used = false;
        for (int attempt = 0; attempt < max_attempts; ++attempt) {
            if (!lstat(pkg, &pst) && S_ISREG(pst.st_mode)) dl_opts.watch_resumed = (long long)pst.st_size;
            rc = padGhRunEx(download, NULL, NULL, 0, &dl_opts);
            if (rc == -2) return PadGhCancelled;
            if (rc == 0) break;
            /* 处理 Range 不支持/偏移无效 (curl 33/36) 或已达上限但摘要损坏的情况：先验包，坏则清理并限定一次全量重下 */
            if (!lstat(pkg, &pst) && S_ISREG(pst.st_mode) && pst.st_size > 0) {
                if (padGhVerifyPackage(pkg)) {
                    rc = 0;
                    break;
                }
                if ((rc == 33 || rc == 36 || pst.st_size >= PAD_GH_PKG_EXPECTED_BYTES || attempt == 1) && !reset_used) {
                    reset_used = true;
                    unlink(pkg);
                    dl_opts.watch_resumed = 0;
                }
            }
            if (attempt + 1 < max_attempts) {
                if (opts && opts->detail) {
                    PadGithubDetail d;
                    memset(&d, 0, sizeof(d));
                    snprintf(d.phase, sizeof(d.phase), "%s", "python_download");
                    snprintf(d.file, sizeof(d.file), "%s", "python-3.14.11-macos11.pkg");
                    d.done_bytes = (!lstat(pkg, &pst) && S_ISREG(pst.st_mode)) ? (long long)pst.st_size : 0;
                    d.total_bytes = PAD_GH_PKG_EXPECTED_BYTES;
                    d.resumed_bytes = d.done_bytes;
                    d.retry = attempt + 1;
                    d.max_retry = max_attempts - 1;
                    d.exact_percent = -1;
                    snprintf(d.msg, sizeof(d.msg), "网络波动，正在第 %d/%d 次续传运行环境", attempt + 1, max_attempts - 1);
                    padGhEmitDetail(opts, &d);
                }
                sleep((unsigned)(attempt + 1));
            }
        }
        if (rc != 0) return PadGhDownloadFailed;
    }

    if (opts && opts->progress) opts->progress(opts->context, 0, "python_verify");
    if (!padGhVerifyPackage(pkg)) {
        unlink(pkg);
        if (!have_valid_pkg) {
            /* curl 返回 0 但摘要不匹配时限定一次全量重下，避免偶发代理脏缓存直接阻断更新。 */
            const char *retry_dl[] = {PAD_GH_CURL, "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
                "--connect-timeout", "20", "--retry", "2", "--retry-delay", "2",
                "--max-filesize", "80000000", "--proxy", proxy ? proxy : "", "-o", pkg, PAD_GH_PKG, NULL};
            PadGhRunOpts redl_opts = opts ? *opts : (PadGhRunOpts){0};
            redl_opts.commit_gate = NULL;
            redl_opts.watch_file = pkg;
            redl_opts.watch_total_hint = PAD_GH_PKG_EXPECTED_BYTES;
            redl_opts.watch_resumed = 0;
            redl_opts.watch_phase = "python_download";
            redl_opts.watch_label = "python-3.14.11-macos11.pkg";
            int r2 = padGhRunEx(retry_dl, NULL, NULL, 0, &redl_opts);
            if (r2 == -2) return PadGhCancelled;
            if (r2 == 0 && padGhVerifyPackage(pkg)) {
                /* 重下校验通过，继续验签流程 */
            } else {
                unlink(pkg);
                return PadGhDigestMismatch;
            }
        } else {
            return PadGhDigestMismatch;
        }
    }
    const char *signature[] = {"/usr/sbin/pkgutil", "--check-signature", pkg, NULL};
    if (padGhRun(signature, NULL, output, sizeof(output), NULL, NULL) ||
        !strstr(output, "Developer ID Installer: Python Software Foundation (BMM5U3QVKW)")) {
        unlink(pkg);
        return PadGhSignatureFailed;
    }
    if (opts && opts->progress) opts->progress(opts->context, 0, "python_extract");
    /* The pinned CPIO starts at ./Versions, relative to Python.framework.
     * Extract only the framework; no package scripts or system install. */
    const char *xar[] = {"/usr/bin/xar", "-xf", pkg, "-C", tmp, "Python_Framework.pkg", NULL};
    const char *tar[] = {"/usr/bin/tar", "-xf", payload, "-C", framework, NULL};
    if (padGhRun(xar, NULL, NULL, 0, NULL, NULL) || padGhRun(tar, NULL, NULL, 0, NULL, NULL))
        return PadGhExtractionFailed;
    if (!padGhPythonUsable(python, runtime)) return PadGhPythonFailed;
    bool replaced = !rename(PAD_GH_RUNTIME, old);
    if (!replaced && errno != ENOENT) return PadGhCacheError;
    if (rename(runtime, PAD_GH_RUNTIME)) {
        if (replaced) rename(old, PAD_GH_RUNTIME);
        return PadGhCacheError;
    }
    unlink(pkg);
    return PadGhOK;
}

static inline PadGithubStatus PadGithubEnsurePythonEx(const char *proxy, const char **path,
                                                      const PadGhRunOpts *opts)
{
    if (!path || !padGhProxyValid(proxy)) return PadGhInvalidArgument;
    *path = NULL;
    if (opts && opts->progress) opts->progress(opts->context, 0, "python_check");
    struct stat dir;
    if ((mkdir(PAD_GH_CACHE, 0700) && errno != EEXIST) || lstat(PAD_GH_CACHE, &dir) ||
        !S_ISDIR(dir.st_mode) || dir.st_uid != geteuid() || (dir.st_mode & 0022)) return PadGhCacheError;
    int lock = open(PAD_GH_CACHE "/.runtime.lock", O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (lock < 0) return PadGhCacheError;
    if (flock(lock, LOCK_EX | LOCK_NB)) {
        close(lock);
        return PadGhBusy;
    }
    const char *candidates[] = {
        PAD_GH_PYTHON, "/Library/Frameworks" PAD_GH_FRAMEWORK "/bin/python3",
        "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
        "/Library/Developer/CommandLineTools/usr/bin/python3",
        "/Applications/Xcode.app/Contents/Developer/usr/bin/python3", NULL
    };
    for (int i = 0; candidates[i]; ++i) {
        if (padGhPythonUsable(candidates[i], i ? NULL : PAD_GH_RUNTIME)) {
            *path = candidates[i];
            close(lock);
            return PadGhOK;
        }
    }
    char tmp[] = PAD_GH_CACHE "/.python.XXXXXX";
    PadGithubStatus result = PadGhCacheError;
    if (mkdtemp(tmp)) {
        result = padGhInstallPython(tmp, proxy, opts);
#ifdef __APPLE__
        removefile(tmp, NULL, REMOVEFILE_RECURSIVE);
#else
        const char *cleanup[] = {"/bin/rm", "-rf", tmp, NULL};
        padGhRun(cleanup, NULL, NULL, 0, NULL, NULL);
#endif
        if (result == PadGhOK) *path = PAD_GH_PYTHON;
    }
    close(lock);
    return result;
}

/* The returned path has static storage. Never invoke the CLT launcher, even
 * for a --version probe. The updater imports tomllib and hashlib.file_digest. */
static inline PadGithubStatus PadGithubEnsurePython(const char *proxy, const char **path,
                                                    PadGithubProgress progress, void *context)
{
    PadGhRunOpts opts;
    memset(&opts, 0, sizeof(opts));
    opts.progress = progress;
    opts.context = context;
    return PadGithubEnsurePythonEx(proxy, path, &opts);
}

static inline PadGithubStatus PadGithubRunUpdateForChannelEx(const char *version, bool allow_prerelease,
                                                             const char *proxy, const PadGhRunOpts *opts)
{
    PadGhPart core[3];
    const char *pre;
    if (version && *version && !padGhVersion(version, core, &pre))
        return PadGhInvalidArgument;
    const char *explicit_proxy = (proxy && *proxy) ? proxy : NULL;
    char detected_proxy[320] = {0};
    const char *bootstrap_proxy = explicit_proxy;
    if (!bootstrap_proxy && padGhDetectSystemProxy(detected_proxy, sizeof(detected_proxy))) {
        bootstrap_proxy = detected_proxy;
    }
    const char *python;
    PadGithubStatus status = PadGithubEnsurePythonEx(bootstrap_proxy, &python, opts);
    if (status == PadGhDownloadFailed && bootstrap_proxy && !explicit_proxy) {
        status = PadGithubEnsurePythonEx(NULL, &python, opts);
    }
    if (status != PadGhOK) return status;
    const char *args[14] = {python, "-I", "-S", "-B", "-u", PAD_GH_UPDATE, "--yes"};
    int i = 7;
    if (version && *version) {
        args[i++] = "--version";
        args[i++] = version;
    } else if (allow_prerelease) {
        args[i++] = "--prerelease";
    }
    /* 仅透传调用者显式指定的代理；Python 端会自行探测系统代理并在失败时强制直连回退。 */
    if (explicit_proxy) {
        args[i++] = "--proxy";
        args[i++] = explicit_proxy;
    }
    const char *runtime = !strcmp(python, PAD_GH_PYTHON) ? PAD_GH_RUNTIME : NULL;
    int rc = padGhRunEx(args, runtime, NULL, 0, opts);
    if (rc == -2) return PadGhCancelled;
    return rc ? PadGhUpdateFailed : PadGhOK;
}

static inline PadGithubStatus PadGithubRunUpdateForChannel(const char *version, bool allow_prerelease,
                                                           const char *proxy, PadGithubProgress progress,
                                                           void *context)
{
    PadGhRunOpts opts;
    memset(&opts, 0, sizeof(opts));
    opts.progress = progress;
    opts.context = context;
    return PadGithubRunUpdateForChannelEx(version, allow_prerelease, proxy, &opts);
}

static inline PadGithubStatus PadGithubRunUpdate(const char *version, const char *proxy,
                                                PadGithubProgress progress, void *context)
{
    return PadGithubRunUpdateForChannel(version, false, proxy, progress, context);
}
#ifdef __OBJC__
#import <Foundation/Foundation.h>
#ifdef __APPLE__
#include <dispatch/dispatch.h>
#endif

#define PAD_GH_API "https://api.github.com/repos/xin1104/oneplus-pad-pro-macos/releases"
#define PAD_GH_TAG "https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/"
#define PAD_GH_MAX_JSON (1024 * 1024)

static inline bool padGhString(NSString *value)
{
    return [value isKindOfClass:[NSString class]] && value.UTF8String &&
           strlen(value.UTF8String) == [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
}

static inline NSDictionary *padGhResultEx(NSString *current, NSString *tag, BOOL isPrerelease, NSString *error)
{
    int order = 0;
    if (!error) {
        if (!padGhString(current) || !padGhString(tag) ||
            !PadGithubCompareVersions(current.UTF8String, tag.UTF8String, &order))
            error = @"invalid_version";
    }
    if (error) {
        tag = @"";
        isPrerelease = NO;
    }
    if (![current isKindOfClass:[NSString class]]) current = @"";
    /* Never hand an arbitrary URL from the response to a UI opener. */
    NSString *url = error ? @"" : [@PAD_GH_TAG stringByAppendingString:tag];
    return @{@"has_update": @(!error && order < 0),
             @"current_version": [current hasPrefix:@"v"] ? [current substringFromIndex:1] : (current ?: @""),
             @"latest_version": [tag hasPrefix:@"v"] ? [tag substringFromIndex:1] : tag,
             @"is_prerelease": @(!error && isPrerelease),
             @"release_url": url, @"error_code": error ?: @""};
}

static inline NSDictionary *padGhResult(NSString *current, NSString *tag, NSString *error)
{
    return padGhResultEx(current, tag, NO, error);
}

static inline NSDictionary *PadGithubParseReleaseForChannel(NSString *current, NSData *json,
                                                            BOOL list, BOOL allowPrerelease)
{
    id value = json.length && json.length <= PAD_GH_MAX_JSON
        ? [NSJSONSerialization JSONObjectWithData:json options:0 error:NULL] : nil;
    if (![value isKindOfClass:(list ? [NSArray class] : [NSDictionary class])])
        return padGhResult(current, nil, @"invalid_response");
    NSArray *items = list ? value : @[value];
    NSString *bestTag = nil;
    BOOL bestPre = NO;
    for (id item in items) {
        if (![item isKindOfClass:[NSDictionary class]]) continue;
        id draft = [item objectForKey:@"draft"];
        if (draft && (![draft isKindOfClass:[NSNumber class]] || [draft boolValue])) continue;
        id prerelease = [item objectForKey:@"prerelease"];
        if (prerelease && ![prerelease isKindOfClass:[NSNumber class]]) continue;
        BOOL preFlag = prerelease ? [prerelease boolValue] : NO;
        if (!allowPrerelease && preFlag) continue;
        NSString *tag = [item objectForKey:@"tag_name"];
        PadGhPart core[3];
        const char *pre = NULL;
        if (!padGhString(tag) || !padGhVersion(tag.UTF8String, core, &pre)) continue;
        if (!allowPrerelease && pre != NULL) continue;
        BOOL itemPre = preFlag || (pre != NULL);
        if (!allowPrerelease) {
            return padGhResultEx(current, tag, NO, nil);
        }
        int order = 0;
        if (!bestTag || (PadGithubCompareVersions(bestTag.UTF8String, tag.UTF8String, &order) && order < 0)) {
            bestTag = tag;
            bestPre = itemPre;
        }
    }
    if (bestTag) return padGhResultEx(current, bestTag, bestPre, nil);
    return padGhResult(current, nil, @"no_release");
}

static inline NSDictionary *PadGithubParseRelease(NSString *current, NSData *json, BOOL list)
{
    return PadGithubParseReleaseForChannel(current, json, list, NO);
}

static inline NSData *padGhFetch(NSString *url, NSString *proxy, NSInteger *status)
{
    *status = 0;
#ifdef __APPLE__
    if (!proxy.length) {
        NSMutableURLRequest *request = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:url]
            cachePolicy:NSURLRequestReloadIgnoringLocalCacheData timeoutInterval:15];
        [request setValue:@"application/vnd.github+json" forHTTPHeaderField:@"Accept"];
        [request setValue:@"oneplus-pad-pro-macos" forHTTPHeaderField:@"User-Agent"];
        dispatch_semaphore_t finished = dispatch_semaphore_create(0);
        __block NSData *body = nil;
        __block NSInteger code = 0;
        NSURLSessionDataTask *task = [[NSURLSession sharedSession] dataTaskWithRequest:request
            completionHandler:^(NSData *data, NSURLResponse *response, NSError *error) {
                if (!error && [response isKindOfClass:[NSHTTPURLResponse class]] &&
                    [response.URL.scheme isEqualToString:@"https"] && [response.URL.host isEqualToString:@"api.github.com"]) {
                    body = data;
                    code = [(NSHTTPURLResponse *)response statusCode];
                }
                dispatch_semaphore_signal(finished);
            }];
        [task resume];
        if (dispatch_semaphore_wait(finished, dispatch_time(DISPATCH_TIME_NOW, 20 * NSEC_PER_SEC))) {
            [task cancel];
        } else if (code) {
            *status = code;
            return body;
        }
    }
#endif
    /* Keep HTTP errors distinct from transport errors, including GitHub 404. */
    const char *args[] = {PAD_GH_CURL, "-q", "-sS", "--proto", "=https", "--max-time", "20",
        "--max-filesize", "1048576", "--proxy", proxy.UTF8String ?: "",
        "-H", "Accept: application/vnd.github+json", "-A", "oneplus-pad-pro-macos",
        "-w", "\n%{http_code}", url.UTF8String, NULL};
    NSMutableData *data = [NSMutableData dataWithLength:PAD_GH_MAX_JSON + 5];
    char *bytes = (char *)data.mutableBytes;
    if (padGhRun(args, NULL, bytes, data.length, NULL, NULL)) return nil;
    size_t n = strlen(bytes);
    if (n < 4 || bytes[n - 4] != '\n' || strspn(bytes + n - 3, "0123456789") != 3) return nil;
    *status = atoi(bytes + n - 3);
    [data setLength:n - 4];
    return data;
}

/* Use off the main queue. Both versions are normalized without a leading v.
 * An empty error_code means success, even when has_update is false. */
static inline NSDictionary *PadGithubCheckLatestForChannel(NSString *current, NSString *proxy,
                                                           BOOL allowPrerelease)
{
    PadGhPart core[3];
    const char *pre;
    if (!padGhString(current) || !padGhVersion(current.UTF8String, core, &pre))
        return padGhResult(current, nil, @"invalid_version");
    if (proxy && (!padGhString(proxy) || !padGhProxyValid(proxy.UTF8String)))
        return padGhResult(current, nil, @"invalid_proxy");
    NSInteger status = 0;
    BOOL list = allowPrerelease;
    NSData *json = nil;
    for (int attempt = 0; attempt < 3; ++attempt) {
        if (allowPrerelease) {
            json = padGhFetch(@PAD_GH_API "?per_page=20", proxy, &status);
        } else {
            json = padGhFetch(@PAD_GH_API "/latest", proxy, &status);
            list = status == 404;
            if (list) json = padGhFetch(@PAD_GH_API "?per_page=10", proxy, &status);
        }
        if (status != 0 && status != 408 && status != 425 && status != 429 && !(status >= 500 && status < 600)) break;
        if (attempt < 2) usleep(attempt == 0 ? 500000 : 1200000);
    }
    if (!status) return padGhResult(current, nil, @"network");
    if (status != 200)
        return padGhResult(current, nil, [NSString stringWithFormat:@"http_%ld", (long)status]);
    return PadGithubParseReleaseForChannel(current, json, list, allowPrerelease);
}

static inline NSDictionary *PadGithubCheckLatest(NSString *current, NSString *proxy)
{
    return PadGithubCheckLatestForChannel(current, proxy, NO);
}
#endif /* __OBJC__ */
#endif /* macOS or Linux host harness */

#endif /* OPD2404_GITHUB_UPDATE_BACKEND_H */
