# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Windows 主机文件互斥和子进程句柄传递。"""

from contextlib import contextmanager
import errno
import msvcrt
import os
import subprocess
import time

LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8


def _lock(file, start, mode):
    fd = file.fileno()
    offset = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, start, os.SEEK_SET)
        msvcrt.locking(fd, mode, 1)
    except OSError as exc:
        if mode == msvcrt.LK_NBLCK and exc.errno in (errno.EACCES, errno.EDEADLK):
            raise BlockingIOError(errno.EAGAIN, "文件已锁定") from exc
        raise
    finally:
        os.lseek(fd, offset, os.SEEK_SET)


def flock(file, flags):
    if flags == LOCK_UN:
        return _lock(file, 0, msvcrt.LK_UNLCK)
    if flags not in (LOCK_EX, LOCK_EX | LOCK_NB):
        raise ValueError("不支持的文件锁类型")
    while True:
        try:
            _lock(file, 0, msvcrt.LK_NBLCK)
            try:
                # 父进程持有第一个字节。子进程持有第二个，父进程提前退出时仍互斥。
                _lock(file, 1, msvcrt.LK_NBLCK)
                _lock(file, 1, msvcrt.LK_UNLCK)
            except BaseException:
                _lock(file, 0, msvcrt.LK_UNLCK)
                raise
            return
        except BlockingIOError:
            if flags & LOCK_NB:
                raise
            time.sleep(0.025)


@contextmanager
def launch(argv, env, lock, key, log):
    fd = lock.fileno()
    handle = msvcrt.get_osfhandle(fd)
    startup = subprocess.STARTUPINFO()
    startup.lpAttributeList = {"handle_list": [handle]}
    env[key] = "handle:" + str(handle)
    os.set_inheritable(fd, True)
    try:
        process = subprocess.Popen(argv, env=env, startupinfo=startup, stdout=log,
                                   stderr=subprocess.STDOUT)
    finally:
        os.set_inheritable(fd, False)
    with process:
        yield process


def inherited_fd(value):
    return msvcrt.open_osfhandle(int(value.removeprefix("handle:")), os.O_RDWR)


def claim(file):
    _lock(file, 1, msvcrt.LK_NBLCK)
    try:
        _lock(file, 0, msvcrt.LK_NBLCK)
    except BlockingIOError:
        return
    _lock(file, 0, msvcrt.LK_UNLCK)
    raise RuntimeError("未找到持锁的父进程")
