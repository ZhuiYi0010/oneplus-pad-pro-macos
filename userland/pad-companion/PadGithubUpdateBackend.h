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

typedef void (*PadGithubProgress)(void *context, int percent, const char *stage);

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

#if defined(__APPLE__) || (defined(__linux__) && defined(_GNU_SOURCE))
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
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
/* https://www.python.org/downloads/release/python-31411/ (macOS universal2) */
#define PAD_GH_PKG "https://www.python.org/ftp/python/3.14.11/python-3.14.11-macos11.pkg"
#define PAD_GH_SHA256 "ce89b7aaf6567e80fb08ff2e99626c5779ebf40cba81bcae477060a4b7eefbf9"

typedef enum {
    PadGhOK = 0, PadGhInvalidArgument, PadGhCacheError, PadGhBusy,
    PadGhDownloadFailed, PadGhDigestMismatch, PadGhSignatureFailed,
    PadGhExtractionFailed, PadGhPythonFailed, PadGhUpdateFailed
} PadGithubStatus;

/* Use an absolute executable, separate argv entries and an allowlisted env.
 * In particular, never inherit PYTHONPATH, DYLD_*, proxy or curl config from
 * the caller. The official framework links to /Library/Frameworks, including
 * libssl/libzstd. Redirect those lookups in the child alone. */
static inline int padGhRun(const char *const argv[], const char *runtime, char *output, size_t capacity,
                           PadGithubProgress progress, void *context)
{
    char frameworks[PATH_MAX + 64], libraries[PATH_MAX + 96];
    /* The Python downloader's private-repo fallback probes git on PATH.
     * Keep /usr/bin/git (another CLT launcher) out of the Python child. */
    const char *env[] = {"PATH=/bin:/usr/sbin:/sbin", "LC_ALL=C", "HOME=/var/empty",
                         "SSL_CERT_FILE=/etc/ssl/cert.pem", NULL, NULL, NULL};
    if (runtime) {
        snprintf(frameworks, sizeof(frameworks), "DYLD_FRAMEWORK_PATH=%s", runtime);
        snprintf(libraries, sizeof(libraries), "DYLD_LIBRARY_PATH=%s" PAD_GH_FRAMEWORK "/lib", runtime);
        env[4] = frameworks;
        env[5] = libraries;
    }
    int fds[2];
    if (pipe(fds)) return -1;
    pid_t pid;
    posix_spawn_file_actions_t actions;
    int rc = posix_spawn_file_actions_init(&actions);
    if (!rc) {
        rc = posix_spawn_file_actions_addclose(&actions, fds[0]);
        if (!rc) rc = posix_spawn_file_actions_adddup2(&actions, fds[1], STDOUT_FILENO);
        if (!rc && fds[1] != STDOUT_FILENO) rc = posix_spawn_file_actions_addclose(&actions, fds[1]);
        if (!rc) rc = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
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
    if (rc) {
        close(fds[0]);
        return -1;
    }
    FILE *stream = fdopen(fds[0], "r");
    bool ok = stream != NULL;
    if (stream) {
        if (output && capacity) {
            size_t n = fread(output, 1, capacity - 1, stream);
            output[n] = 0;
            if (fgetc(stream) != EOF || memchr(output, 0, n)) ok = false;
        } else {
            char line[512], stage[64];
            while (fgets(line, sizeof(line), stream)) {
                int percent;
                if (!strchr(line, '\n') && !feof(stream)) {
                    int c;
                    do { c = fgetc(stream); } while (c != '\n' && c != EOF);
                    continue;
                }
                if (progress && PadGithubParseProgress(line, &percent, stage))
                    progress(context, percent, stage);
            }
        }
        if (ferror(stream)) ok = false;
        fclose(stream);
    } else {
        close(fds[0]);
    }
    int status;
    while (waitpid(pid, &status, 0) < 0) if (errno != EINTR) return -1;
    return ok && WIFEXITED(status) ? WEXITSTATUS(status) : -1;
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
                                                 PadGithubProgress progress, void *context)
{
    char pkg[PATH_MAX], payload[PATH_MAX], runtime[PATH_MAX], framework[PATH_MAX], python[PATH_MAX];
    char old[PATH_MAX], output[8192];
    snprintf(pkg, sizeof(pkg), "%s/python.pkg", tmp);
    snprintf(payload, sizeof(payload), "%s/Python_Framework.pkg/Payload", tmp);
    snprintf(runtime, sizeof(runtime), "%s/pyruntime", tmp);
    snprintf(framework, sizeof(framework), "%s/pyruntime/Python.framework", tmp);
    snprintf(python, sizeof(python), "%s/pyruntime" PAD_GH_FRAMEWORK "/bin/python3", tmp);
    snprintf(old, sizeof(old), "%s/old", tmp);
    if (mkdir(runtime, 0700) || mkdir(framework, 0755)) return PadGhCacheError;
    if (progress) progress(context, 0, "python_download");
    const char *download[] = {PAD_GH_CURL, "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
        "--connect-timeout", "20", "--max-time", "600", "--retry", "2", "--max-filesize", "80000000",
        "--proxy", proxy ? proxy : "", "-o", pkg, PAD_GH_PKG, NULL};
    if (padGhRun(download, NULL, NULL, 0, NULL, NULL)) return PadGhDownloadFailed;
    if (progress) progress(context, 0, "python_verify");
    if (!padGhVerifyPackage(pkg)) return PadGhDigestMismatch;
    const char *signature[] = {"/usr/sbin/pkgutil", "--check-signature", pkg, NULL};
    if (padGhRun(signature, NULL, output, sizeof(output), NULL, NULL) ||
        !strstr(output, "Developer ID Installer: Python Software Foundation (BMM5U3QVKW)"))
        return PadGhSignatureFailed;
    if (progress) progress(context, 0, "python_extract");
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
    return PadGhOK;
}

/* The returned path has static storage. Never invoke the CLT launcher, even
 * for a --version probe. The updater imports tomllib and hashlib.file_digest. */
static inline PadGithubStatus PadGithubEnsurePython(const char *proxy, const char **path,
                                                    PadGithubProgress progress, void *context)
{
    if (!path || !padGhProxyValid(proxy)) return PadGhInvalidArgument;
    *path = NULL;
    if (progress) progress(context, 0, "python_check");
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
        result = padGhInstallPython(tmp, proxy, progress, context);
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

static inline PadGithubStatus PadGithubRunUpdateForChannel(const char *version, bool allow_prerelease,
                                                           const char *proxy, PadGithubProgress progress,
                                                           void *context)
{
    PadGhPart core[3];
    const char *pre;
    if (version && *version && !padGhVersion(version, core, &pre))
        return PadGhInvalidArgument;
    const char *python;
    PadGithubStatus status = PadGithubEnsurePython(proxy, &python, progress, context);
    if (status != PadGhOK) return status;
    const char *args[14] = {python, "-I", "-S", "-B", "-u", PAD_GH_UPDATE, "--yes"};
    int i = 7;
    if (version && *version) {
        args[i++] = "--version";
        args[i++] = version;
    } else if (allow_prerelease) {
        args[i++] = "--prerelease";
    }
    if (proxy && *proxy) {
        args[i++] = "--proxy";
        args[i++] = proxy;
    }
    const char *runtime = !strcmp(python, PAD_GH_PYTHON) ? PAD_GH_RUNTIME : NULL;
    return padGhRun(args, runtime, NULL, 0, progress, context) ? PadGhUpdateFailed : PadGhOK;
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
    NSInteger status;
    BOOL list = allowPrerelease;
    NSData *json = nil;
    if (allowPrerelease) {
        json = padGhFetch(@PAD_GH_API "?per_page=20", proxy, &status);
    } else {
        json = padGhFetch(@PAD_GH_API "/latest", proxy, &status);
        list = status == 404;
        if (list) json = padGhFetch(@PAD_GH_API "?per_page=10", proxy, &status);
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
