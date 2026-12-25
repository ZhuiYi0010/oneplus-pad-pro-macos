// SPDX-License-Identifier: BSD-2-Clause-Patent
#define _DEFAULT_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define F2FS_IOCTL_MAGIC 0xf5
#define F2FS_IOC_RESIZE_FS _IOW(F2FS_IOCTL_MAGIC, 16, uint64_t)

static int fail(const char *operation, int error)
{
    fprintf(stderr, "%s失败，errno=%d (%s)\n", operation, error, strerror(error));
    return 1;
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "用法：pad-f2fs-online-shrink <mounted_dir_or_file> <target_4k_blocks> <expected_dm_node>\n");
        return fail("参数校验", EINVAL);
    }
    char *end;
    errno = 0;
    unsigned long long value = strtoull(argv[2], &end, 10);
    if (errno || argv[2][0] < '0' || argv[2][0] > '9' || *end || !value || value > UINT64_MAX)
        return fail("目标块数校验", errno ? errno : EINVAL);
    uint64_t blocks = (uint64_t)value;
    struct stat st, device;
    if (stat(argv[3], &device) < 0 || !S_ISBLK(device.st_mode))
        return fail("核对目标块设备", ENODEV);
    if (stat(argv[1], &st) < 0)
        return fail("读取目标属性", errno);

    if (st.st_dev != device.st_rdev)
        return fail("挂载点与已核实的设备不符", EXDEV);
    int fd;
    if (S_ISDIR(st.st_mode)) {
        // 保持普通文件的描述符，确保调用 F2FS 的文件操作接口。
        int dir = open(argv[1], O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (dir < 0)
            return fail("打开挂载目录", errno);
        if (fstat(dir, &st) < 0 || st.st_dev != device.st_rdev) {
            close(dir);
            return fail("打开的挂载目录与已核实的设备不符", EXDEV);
        }
        char name[64];
        snprintf(name, sizeof(name), ".pad_f2fs_resize_anchor.%ld", (long)getpid());
        fd = openat(dir, name, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (fd < 0)
            return fail("创建临时锚点", errno);
        if (unlinkat(dir, name, 0) < 0)
            return fail("移除临时锚点", errno);
        if (close(dir) < 0)
            return fail("关闭挂载目录", errno);
    } else if (S_ISREG(st.st_mode)) {
        fd = open(argv[1], O_RDWR | O_CLOEXEC);
        if (fd < 0)
            return fail("打开目标文件", errno);
    } else {
        return fail("目标文件类型校验", EINVAL);
    }

    if (fstat(fd, &st) < 0 || st.st_dev != device.st_rdev) {
        close(fd);
        return fail("缩容目标在打开时发生变化", EXDEV);
    }
    for (int retry = 0; ioctl(fd, F2FS_IOC_RESIZE_FS, &blocks) < 0; ++retry) {
        if ((errno != EAGAIN && errno != EBUSY) || retry >= 6)
            return fail("F2FS 在线缩容", errno);
        struct timespec delay = { .tv_nsec = 500000000L };
        while (nanosleep(&delay, &delay) < 0)
            if (errno != EINTR)
                return fail("等待重试", errno);
    }
    if (fsync(fd) < 0)
        return fail("同步目标文件", errno);
    sync();
    if (close(fd) < 0)
        return fail("关闭目标文件", errno);
    printf("{\"ok\":true,\"requested_blocks\":%" PRIu64 "}\n", blocks);
    return 0;
}
