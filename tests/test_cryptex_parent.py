# SPDX-License-Identifier: BSD-2-Clause-Patent
"""用补丁里的原始判断验证应用卷、父进程和策略重试。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

PATCH = Path(__file__).resolve().parents[1] / "patches/xnu/opd2404-verified-cryptex-lc.patch"


class CryptexParent(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "需要 C 编译器")
    def test_dual_constraints(self):
        text = PATCH.read_text(encoding="utf-8")
        self.assertIn("opd2404_verified_app_uuid = XNU_OWNER_APP_VOLUME_UUID", text)
        source = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+"))
        helpers = source[source.index("static bool\nopd2404_app_parent"):source.index("bool retried =")]
        retry = source[source.index("const bool parent_failed"):source.index("/* 双重约束")]
        harness = r"""
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <assert.h>
#include <sys/types.h>
#define XNU_TARGET_OS_OSX 1
#define PROC_NULL 0
#define NULLVP 0
#define NODEV ((dev_t)-1)
#define MNT_RDONLY 1
#define CS_LAUNCH_TYPE_NONE 0
#define CS_LAUNCH_TYPE_SYSTEM_SERVICE 1
#define strnstr(s,k,n) strstr(s,k)
#define kfree_data(p,n) ((void)0)
typedef int proc_t;
typedef int vnode_t;
typedef void *mount_t;
static struct { const char *f_mntonname, *f_fstypename; } volume =
    {"/System/Volumes/Preboot/Cryptexes/App", "apfs"};
static int verified=1, app=1, ro=1, platform=1, version=7, pid=1;
static const char *name="com.apple.xpc.launchd";
const char *const opd2404_verified_app_uuid="app";
#define vfs_statfs(mp) (&volume)
#define proc_ppid(p) pid
#define vnode_mount(vp) ((mount_t)&volume)
#define vfs_devvp(mp) 1
#define vnode_specrdev(vp) 2
#define vnode_put(vp) ((void)0)
#define vfs_flags(mp) ro
#define proc_find(p) (p)
#define proc_pidversion(p) version
#define proc_orig_ppidversion(p) 7
#define csproc_get_platform_binary(p) platform
#define csproc_get_identity(p) name
#define proc_rele(p) ((void)0)
int native_verified_block_root_authorized(dev_t dev) { return dev==2 && verified; }
int native_verified_block_manifest_sha384(dev_t dev, const char *uuid, uint8_t *dst) {
    return app && dev==2 && !strcmp(uuid,"app");
}
""" + helpers + r"""
static unsigned opd2404_lc_dual, opd2404_lc_rechecks, opd2404_lc_denied;
static int result;
#define hook(...) result
static int recheck(const char *desc, int prior, int launch, int xpc, int exec) {
    struct { int ip_caller_is_platform_binary, ip_caller_is_xpc_launcher; } img={1,xpc}, *imgp=&img;
    struct { int launch_type, is_exec; } lcd={launch,exec};
    int error=1, prior_error=prior, original_parent_id=pid, curp=2, vp=1;
    bool retried=false, retry_fatal=false;
    const char *fatal_failure_desc=desc;
    size_t fatal_failure_desc_len=strlen(desc);
""" + retry + r"""
    return error;
}
int main(void) {
    const char *dual="c[1] c[2]";
    assert(recheck(dual,0,0,1,0)==0);
    assert(recheck(dual,0,0,0,1)==0);
    assert(recheck("c[2]",0,0,0,1)==0);
    assert(recheck("c[2] c[3]",0,0,0,1)!=0);
    assert(recheck(dual,0,0,0,0)!=0);
    assert(recheck(dual,0,1,1,1)!=0);
    assert(recheck(dual,1,0,1,0)!=0);
    assert(recheck("c[1] c[2] c[3]",0,0,1,0)!=0);
    assert(recheck("c[1] c[2] c[4]",0,0,1,0)!=0);
    pid=42; assert(recheck(dual,0,0,1,0)!=0);
    name="com.apple.xpc.proxy"; assert(recheck(dual,0,0,1,0)==0);
    platform=0; assert(recheck(dual,0,0,1,0)!=0); platform=1;
    version=8; assert(recheck(dual,0,0,1,0)!=0); version=7;
    verified=0; assert(recheck(dual,0,0,1,0)!=0); verified=1;
    app=0; assert(recheck(dual,0,0,1,0)!=0); assert(recheck("c[2]",0,0,1,0)!=0); app=1;
    ro=0; assert(recheck(dual,0,0,1,0)!=0); ro=1;
    result=13; assert(recheck(dual,0,0,1,0)==13);
    assert(opd2404_lc_rechecks==5 && opd2404_lc_denied==1);
    volume.f_mntonname="/System/Cryptexes/OS";
    assert(recheck(dual,0,0,1,0)!=0);
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "parent"
            subprocess.run(["cc", "-std=c11", "-Werror", "-x", "c", "-", "-o", exe], text=True, input=harness, check=True)
            subprocess.run([exe], check=True)
