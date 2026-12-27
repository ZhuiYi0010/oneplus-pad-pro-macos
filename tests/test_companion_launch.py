# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在临时目录中运行 boot-switch 的 macOS 迁移逻辑，用本地进程模拟 launchctl。"""

import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import unittest

from scripts import build_pad_boot_switch as switch, build_pad_companion as companion


CC = shutil.which("cc") or shutil.which("clang")
PROGRAM = "/private/var/ngpu/bin/pad-companion"
OLD_PROGRAM = "/Applications/PadCompanion.app/Contents/MacOS/PadCompanion"
PLIST = companion.SRC.with_name(Path(companion.PLIST).name).read_bytes()
OLD_PLIST = PLIST.replace(PROGRAM.encode(), OLD_PROGRAM.encode())


def host_source():
    """只编译守护进程的 POSIX 部分，重定向绝对路径、控制台用户和 root 所有权。"""
    code = switch.SRC.read_text(encoding="utf-8")
    agent = code[code.index("#define COMPANION_AGENT"):code.index("static uid_t console_owner")]
    agent += code[code.index("static int launchctl("):code.index("static void clear_quarantine_tree")]
    agent += code[code.index("static int read_companion_source"):code.index("static int authorized")]
    agent = (agent.replace('"/Library/', '"Library/')
             .replace('"/private/var/ngpu" ', '"private/var/ngpu/" ')
             .replace('lstat(COMPANION_BINARY,', 'lstat("." COMPANION_BINARY,')
             .replace('open("/Applications",', 'open("Applications",')
             .replace('"/bin/launchctl"', '"./launchctl"')
             .replace('st_uid != 0', 'st_uid != geteuid()')
             .replace('fchown(dest, 0, 0)', 'fchown(dest, geteuid(), getegid())'))
    for line in agent.splitlines():
        if '"/' in line and not line.startswith(("#define COMPANION_BINARY ", "#define LEGACY_COMPANION_APP ")):
            if '"/dev/null"' not in line and '"/Contents/MacOS/' not in line:
                raise AssertionError(f"测试仍含未重定向的绝对路径 {line}")
    return r"""
#define _GNU_SOURCE
#define _DARWIN_C_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
static unsigned uid;
static uid_t console_owner(void) { return uid; }
static void repair_builtin_app_bundles(void) {}
""" + agent + r"""
int main(void) {
    signal(SIGCHLD, SIG_IGN);
    while (scanf("%u", &uid) == 1) {
        refresh_agent();
        puts("done");
        fflush(stdout);
    }
    return 0;
}
"""


LAUNCHCTL = r'''#!/usr/bin/env python3
import json, plistlib, sys
from pathlib import Path

cmd, target, *args = sys.argv[1:]
job = Path("job")
plist = Path("Library/LaunchAgents/org.opd2404.companion.plist")
with Path("trace").open("a") as f:
    print(json.dumps([cmd, target, args, plist.stat().st_ino if plist.exists() else None]), file=f)
if cmd == "print":
    if not job.exists():
        sys.exit(1)
    print("    program = " + job.read_text())
elif cmd == "bootout":
    if Path("busy").exists() or not job.exists():
        sys.exit(1)
    job.unlink()
elif cmd == "bootstrap":
    if job.exists() or args != [str(plist)]:
        sys.exit(1)
    job.write_text(plistlib.loads(plist.read_bytes())["ProgramArguments"][0])
else:
    sys.exit(1)
'''


@unittest.skipUnless(os.name == "posix" and CC, "需要 POSIX 环境与 C 编译器")
class CompanionLaunchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.exe = Path(folder.name) / "refresh"
        subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2", "-x", "c", "-",
                        "-o", cls.exe], input=host_source().encode(), check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        launcher = self.root / "launchctl"
        launcher.write_text(LAUNCHCTL, encoding="utf-8")
        launcher.chmod(0o755)
        binary = self.root / PROGRAM.lstrip("/")
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o755)
        self.job = self.root / "job"
        self.disk = self.root / companion.PLIST
        self.mirror = self.root / "private/var/ngpu" / companion.PLIST
        for path in (self.disk, self.mirror):
            path.parent.mkdir(parents=True)
        self.proc = subprocess.Popen([self.exe], cwd=self.root, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.stop)

    def stop(self):
        self.proc.stdin.close()
        if self.proc.poll() is None:
            self.proc.terminate()
        self.proc.wait(timeout=5)
        self.proc.stdout.close()

    def refresh(self, uid=501):
        trace = self.root / "trace"
        trace.write_bytes(b"")
        print(uid, file=self.proc.stdin, flush=True)
        self.assertTrue(select.select([self.proc.stdout], [], [], 10)[0], "refresh_agent 超时")
        self.assertEqual(self.proc.stdout.readline(), "done\n")
        return [json.loads(line) for line in trace.read_text().splitlines()]

    def test_cleanup_never_traverses_links(self):
        apps = self.root / "Applications"
        app = apps / "PadCompanion.app"
        deep = app.joinpath(*(["subdir"] * 12))
        deep.mkdir(parents=True)
        (deep / "binary").write_bytes(b"old")
        keep = apps / "PadCompanion.app.backup"
        keep.mkdir()
        (keep / "data").write_bytes(b"safe")
        (app / "linked-dir").symlink_to(keep, target_is_directory=True)
        (app / "broken").symlink_to("missing")
        (app / "loop").symlink_to(app)
        self.assertEqual(self.refresh(0), [])
        self.assertFalse(app.exists())
        app.symlink_to(keep, target_is_directory=True)
        self.refresh()
        self.assertFalse(app.is_symlink())
        self.assertEqual((keep / "data").read_bytes(), b"safe")
        apps.rename(self.root / "other")
        apps.symlink_to(self.root / "other", target_is_directory=True)
        app.mkdir()
        self.refresh()
        self.assertTrue(app.is_dir())

    def test_bootout_precedes_atomic_replace_and_bootstrap(self):
        self.disk.write_bytes(OLD_PLIST)
        self.mirror.write_bytes(PLIST)
        self.job.write_text(OLD_PROGRAM)
        before = self.disk.stat().st_ino
        events = self.refresh()
        after = self.disk.stat().st_ino
        self.assertNotEqual(before, after)
        target = "gui/501/org.opd2404.companion"
        self.assertEqual(events, [["bootout", target, [], before],
                                  ["bootstrap", "gui/501", [companion.PLIST], after],
                                  ["print", target, [], after]])
        self.assertEqual(self.disk.read_bytes(), PLIST)
        self.assertEqual(self.disk.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.job.read_text(), PROGRAM)
        self.assertEqual(self.refresh(), [])
        self.assertEqual(self.disk.stat().st_ino, after)
        self.assertEqual(list(self.disk.parent.glob(".opd2404.*")), [])

    def test_direct_install_with_cached_legacy_job_and_session_change(self):
        self.disk.write_bytes(PLIST)
        self.job.write_text(OLD_PROGRAM)
        self.assertEqual(self.refresh(0), [])
        self.assertEqual([e[0] for e in self.refresh()], ["print", "bootout", "bootstrap", "print"])
        self.assertEqual(self.job.read_text(), PROGRAM)
        self.job.write_text(OLD_PROGRAM)
        events = self.refresh(502)
        self.assertEqual(events[1][:2], ["bootout", "gui/502/org.opd2404.companion"])
        self.assertEqual(self.job.read_text(), PROGRAM)

    def test_same_session_file_change_and_failed_bootout_retry(self):
        self.disk.write_bytes(PLIST)
        self.job.write_text(PROGRAM)
        self.assertEqual([e[0] for e in self.refresh()], ["print"])
        updated = PLIST.replace(b"<integer>10", b"<integer>15")
        self.disk.write_bytes(updated)
        before = self.disk.stat().st_ino
        (self.root / "busy").touch()
        self.assertEqual([e[0] for e in self.refresh()], ["bootout", "print"])
        self.assertEqual(self.disk.stat().st_ino, before)
        (self.root / "busy").unlink()
        self.assertEqual([e[0] for e in self.refresh()], ["bootout", "bootstrap", "print"])
        self.assertEqual(self.disk.read_bytes(), updated)
        self.assertEqual(self.refresh(), [])

    def test_legacy_direct_install_migrates_before_login(self):
        self.disk.write_bytes(OLD_PLIST)
        self.assertEqual(self.refresh(0), [])
        self.assertEqual(self.disk.read_bytes(), PLIST)
        self.assertEqual([e[0] for e in self.refresh()], ["print", "bootstrap", "print"])
        self.assertEqual(self.job.read_text(), PROGRAM)
