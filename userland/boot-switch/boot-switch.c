/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* OPD2404 / OPD2403 单次启动目标及启动计数。 */
#if defined(__linux__)
#define _GNU_SOURCE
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

#ifdef __APPLE__
#include <sys/types.h>
#include <sys/sysctl.h>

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
            strcpy(strrchr(link, '/') + 1, "nvmem");
            int fd = open(link, flags | O_CLOEXEC);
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

static int next_target(unsigned id)
{
    int fd = open_sdam(id ? O_RDWR : O_RDONLY);
    if (fd < 0) return -1;
    uint8_t pair[2], check[2];
    stage0_pair_encode((uint8_t)id, pair);
    if ((id && pwrite(fd, pair, 2, 0x50) != 2) || pread(fd, check, 2, 0x50) != 2 ||
        (id && memcmp(check, pair, 2))) {
        close(fd);
        errno = EIO;
        return -1;
    }
    if (!id) {
        unsigned target;
        stage0_sdam_decode_request(check, &target);
        printf("next=%s\n", targets[target] ? targets[target] : "none");
    }
    return close(fd);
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
    if (next_target(STAGE0_ID_NONE)) return -1;
    return guard(0);
}
#else
#error "需要 macOS 或 Linux"
#endif

int main(int argc, char **argv)
{
    int rc;
    if (argc == 2 && !strcmp(argv[1], "status")) {
        rc = status();
        if (rc && (errno == ENOTSUP || errno == ENOENT)) {
            puts("guard=unavailable");
            return 0;
        }
    } else if (argc == 2 && !strcmp(argv[1], "clear-attempts")) {
        rc = guard(1);
    } else if ((argc == 3 || (argc == 4 && !strcmp(argv[3], "--no-reboot"))) &&
               !strcmp(argv[1], "next")) {
        unsigned id;
        for (id = STAGE0_ID_ANDROID; id <= STAGE0_ID_FASTBOOT; ++id)
            if (targets[id] && !strcmp(targets[id], argv[2])) break;
        if (id > STAGE0_ID_FASTBOOT) goto usage;
        rc = next_target(id);
        if (!rc && argc == 3) rc = reboot(RB_AUTOBOOT);
    } else {
usage:
        fputs("boot-switch status | clear-attempts | next android|macos|menu|fastboot [--no-reboot]\n", stderr);
        return 2;
    }
    if (rc) perror("boot-switch");
    return rc ? 1 : 0;
}
