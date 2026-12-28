# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compile the real header. Substitute only tool paths and a synthetic package pin."""

import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HEADER = ROOT / "userland/pad-companion/PadGithubUpdateBackend.h"
PIN = "ce89b7aaf6567e80fb08ff2e99626c5779ebf40cba81bcae477060a4b7eefbf9"
SIGNER = "Developer ID Installer: Python Software Foundation (BMM5U3QVKW)"
PACKAGE = b"offline universal2 fixture"


class BackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = HEADER.read_text(encoding="utf-8")
        self.cc = shutil.which("clang") or shutil.which("cc")

    def compile(self, source, *, flags=(), libs=(), objc=False):
        if not self.cc:
            self.skipTest("C compiler unavailable")
        binary = self.root / "check"
        subprocess.run([self.cc, "-x", "objective-c" if objc else "c", "-Wall", "-Wextra", "-Werror",
                        *flags, "-I", str(self.root), "-I", str(HEADER.parent), "-", "-o", str(binary), *libs],
                       input=source, text=True, check=True)
        return binary

    def test_pinned_package_and_no_ui_or_shell(self):
        self.assertIn(PIN, self.source)
        self.assertIn("https://www.python.org/ftp/python/3.14.11/python-3.14.11-macos11.pkg", self.source)
        self.assertIn(SIGNER, self.source)
        for forbidden in ("AppKit", "system(", "popen(", "/bin/sh", "/usr/sbin/installer", "--insecure"):
            self.assertNotIn(forbidden, self.source)

    def test_semver_and_progress_c11(self):
        binary = self.compile(r'''
#include "PadGithubUpdateBackend.h"
#include <assert.h>
int main(void) {
    const char *versions[] = {
        "0.6.9", "v0.6.60", "0.6.61", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta",
        "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0",
        "9999999999999999999999999999999.0.0", "10000000000000000000000000000000.0.0", NULL
    };
    int order;
    for (int i = 0; versions[i]; ++i) {
        for (int j = 0; versions[j]; ++j) {
            assert(PadGithubCompareVersions(versions[i], versions[j], &order));
            assert(order == ((i > j) - (i < j)));
        }
    }
    assert(PadGithubCompareVersions("v0.6.61-rc.10+build.03", "0.6.61-rc.10+other", &order) && !order);
    const char *bad[] = {"", "V1.0.0", "v1", "1.2", "01.0.0", "1.1.00", "1.2.3-",
        "1.2.3-01", "1.2.3-a..b", "1.2.3+", "v0.6.60 ", "1.2.3\n", "a.b.c", "1.2.3;id", NULL};
    for (int i = 0; bad[i]; ++i) assert(!PadGithubCompareVersions(bad[i], "0.6.61", &order));
    assert(!PadGithubCompareVersions(NULL, "1.2.3", &order));
    char stage[64];
    int percent;
    assert(PadGithubParseProgress("PROGRESS 0 start\r\n", &percent, stage) && percent == 0);
    assert(PadGithubParseProgress("PROGRESS 100 complete", &percent, stage) && percent == 100);
    assert(!strcmp(stage, "complete"));
    assert(!PadGithubParseProgress("PROGRESS -1 x", &percent, stage));
    assert(!PadGithubParseProgress("PROGRESS 101 x", &percent, stage));
    assert(!PadGithubParseProgress("PROGRESS 9 bad log", &percent, stage));
    assert(!PadGithubParseProgress("log PROGRESS 10 x", &percent, stage));
    assert(!PadGithubParseProgress("PROGRESS 12 ", &percent, stage));
    return 0;
}
''', flags=["-std=c11"])
        subprocess.run([binary], check=True)

    def test_arm64e_syntax_with_macos_sdk(self):
        if sys.platform != "darwin" and not os.environ.get("PAD_METAL_SDK"):
            self.skipTest("set PAD_METAL_SDK to enable macOS cross-compilation")
        clang = shutil.which("clang-24") or self.cc
        sdk = ["-isysroot", os.environ["PAD_METAL_SDK"]] if os.environ.get("PAD_METAL_SDK") else []
        for language, extra in (("c", []), ("objective-c", ["-fobjc-arc", "-fblocks"])):
            with self.subTest(language=language):
                subprocess.run([clang, "-target", "arm64e-apple-macos27.0", *sdk, "-x", language, *extra,
                                "-Wall", "-Wextra", "-Werror", "-fsyntax-only", "-I", str(HEADER.parent), "-"],
                               input='#include "PadGithubUpdateBackend.h"\n', text=True, check=True)

    def tool(self, name, body):
        script = self.root / name
        script.write_text("#!/bin/sh\nset -eu\ncd " + shlex.quote(str(self.root)) + '\necho "' + name +
                          ' $*" >> calls\n' + body, encoding="utf-8")
        script.chmod(0o755)
        return str(script)

    def test_foundation_json_and_http_policy(self):
        flags, libs = [], []
        if sys.platform == "darwin":
            flags += ["-fobjc-arc", "-fblocks"]
            libs += ["-framework", "Foundation"]
        else:
            # On Linux this runs the same NSJSONSerialization and curl code
            # through GNUstep. No network or SDK download is part of the test.
            prefix = Path(os.environ.get("PAD_GNUSTEP_ROOT", "/usr"))
            headers = prefix / "include/GNUstep"
            if not (headers / "Foundation/Foundation.h").is_file() or not shutil.which("clang"):
                self.skipTest("requires Foundation or GNUstep Base")
            objc_headers = subprocess.check_output(["gcc", "-print-file-name=include"], text=True).strip()
            flags += ["-D_GNU_SOURCE", "-fconstant-string-class=NSConstantString", "-isystem", objc_headers,
                      "-isystem", str(headers)]
            libs += ["-L" + str(prefix / "lib"), "-lgnustep-base", "-lobjc", "-lcrypto"]
        fake_curl = self.tool("curl", r'''
for arg do url="$arg"; done
case "$url" in
    */latest) cat latest ;;
    *releases\?per_page=10) cat list ;;
    *releases\?per_page=20) cat list_beta ;;
    *) exit 33 ;;
esac
''')
        (self.root / HEADER.name).write_text(self.source.replace("/usr/bin/curl", fake_curl))
        binary = self.compile(r'''
#include "PadGithubUpdateBackend.h"
#include <assert.h>
int main(int argc, const char **argv) {
    @autoreleasepool {
        assert(argc == 4 || argc == 6);
        BOOL allowPre = (argc == 6 && atoi(argv[4]) != 0);
        NSString *cur = (argc == 6) ? [NSString stringWithUTF8String:argv[5]] : @"v0.6.60";
        NSDictionary *r = allowPre
            ? PadGithubCheckLatestForChannel(cur, @"http://localhost:7890", YES)
            : PadGithubCheckLatest(cur, @"http://localhost:7890");
        NSString *normCur = [cur hasPrefix:@"v"] ? [cur substringFromIndex:1] : cur;
        assert([[r objectForKey:@"current_version"] isEqual:normCur]);
        assert([[r objectForKey:@"error_code"] isEqual:[NSString stringWithUTF8String:argv[1]]]);
        assert([[r objectForKey:@"latest_version"] isEqual:[NSString stringWithUTF8String:argv[2]]]);
        assert([[r objectForKey:@"has_update"] boolValue] == atoi(argv[3]));
        if (*argv[1]) assert([[r objectForKey:@"release_url"] length] == 0);
        else assert([[r objectForKey:@"release_url"] hasPrefix:@"https://github.com/xin1104/oneplus-pad-pro-macos/releases/tag/"]);
    }
    return 0;
}
''', flags=flags, libs=libs, objc=True)
        (self.root / "list").write_text('[{"draft":true,"tag_name":"v5.0.0"},'
                                        '{"draft":false,"prerelease":true,"tag_name":"v0.6.62"},'
                                        '{"draft":false,"prerelease":false,"tag_name":"v0.6.61-rc.2"},'
                                        '{"draft":false,"prerelease":false,"tag_name":"v0.6.61"}]\n200')
        (self.root / "list_beta").write_text('[{"draft":true,"tag_name":"v9.0.0-beta.1"},'
                                             '{"draft":false,"prerelease":true,"tag_name":"v0.6.63-beta.2"},'
                                             '{"draft":false,"prerelease":true,"tag_name":"v0.6.63-beta.10"},'
                                             '{"draft":false,"prerelease":false,"tag_name":"v0.6.60"}]\n200')
        for data, error, version, update in [
            ('{"tag_name":"v0.6.61","html_url":"file:///tmp"}\n200', "", "0.6.61", 1),
            ('{"tag_name":"0.6.60+build.2"}\n200', "", "0.6.60+build.2", 0),
            ('{"tag_name":"0.6.60-rc.1"}\n200', "no_release", "", 0),
            ('{"prerelease":true,"tag_name":"v0.6.61"}\n200', "no_release", "", 0),
            ('{}\n404', "", "0.6.61", 1),
            ('{}\n403', "http_403", "", 0),
            ('{"tag_name":"v01.2.3"}\n200', "no_release", "", 0),
            ('{"tag_name":"1.0.0\\u0000bad"}\n200', "no_release", "", 0),
            ('{"draft":true,"tag_name":"2.0.0"}\n200', "no_release", "", 0),
            ('[]\n200', "invalid_response", "", 0),
            ('garbage\n200', "invalid_response", "", 0),
        ]:
            with self.subTest(data=data):
                (self.root / "calls").write_text("")
                (self.root / "latest").write_text(data)
                subprocess.run([binary, error, version, str(update)], check=True, timeout=10, cwd=self.root)
                calls = (self.root / "calls").read_text()
                self.assertIn("https://api.github.com/repos/xin1104/oneplus-pad-pro-macos/releases/latest", calls)
                self.assertEqual("releases?per_page=10" in calls, data.endswith("404"))
        # 预览版渠道直接拉取 ?per_page=20 并按 SemVer 2.0 选最高版本（beta.10 > beta.2）
        (self.root / "calls").write_text("")
        subprocess.run([binary, "", "0.6.63-beta.10", "1", "1", "v0.6.63-beta.1"], check=True, timeout=10, cwd=self.root)
        beta_calls = (self.root / "calls").read_text()
        self.assertIn("releases?per_page=20", beta_calls)
        self.assertNotIn("/latest", beta_calls)
        # 正式版发布后（0.6.63 > 0.6.63-beta.10），预览版用户可平滑升至正式版
        (self.root / "list_beta").write_text('[{"draft":false,"prerelease":true,"tag_name":"v0.6.63-beta.10"},'
                                             '{"draft":false,"prerelease":false,"tag_name":"v0.6.63"}]\n200')
        subprocess.run([binary, "", "0.6.63", "1", "1", "0.6.63-beta.10"], check=True, timeout=10, cwd=self.root)

    @unittest.skipUnless(sys.platform.startswith("linux"), "isolated Linux tools simulate macOS")
    def test_runtime_verification_cleanup_reuse_and_stream(self):
        cache = self.root / "cache"
        source = self.source.replace("/private/var/db/opd2404-update", str(cache))
        source = source.replace(PIN, hashlib.sha256(PACKAGE).hexdigest())
        # Route every system candidate to a stub alias. Even a version probe
        # would leave a trace in the calls file.
        stub = self.tool("stub", "exit 99\n")
        source = source.replace('"/usr/bin/python3"', '"' + stub + '"')
        source = source.replace('"/Library/Frameworks" PAD_GH_FRAMEWORK "/bin/python3"', '"' + stub + '"')
        for path in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3",
                     "/Library/Developer/CommandLineTools/usr/bin/python3",
                     "/Applications/Xcode.app/Contents/Developer/usr/bin/python3"):
            source = source.replace('"' + path + '"', '"' + stub + '"')
        source = source.replace("/usr/bin/curl", self.tool("curl", r'''
while [ "$1" != "-o" ]; do shift; done
cp fixture.pkg "$2"
'''))
        source = source.replace("/usr/sbin/pkgutil", self.tool("pkgutil", "cat signer\n"))
        source = source.replace("/usr/bin/xar", self.tool("xar", r'''
test "$1" = "-xf" && test "$3" = "-C"
mkdir "$4/Python_Framework.pkg"
touch "$4/Python_Framework.pkg/Payload"
'''))
        source = source.replace("/usr/bin/tar", self.tool("tar", r'''
test "$1" = "-xf" && test "$3" = "-C" && test -f "$2"
mkdir -p "$4/Versions/3.14/bin"
ln -s 3.14 "$4/Versions/Current"
cp python "$4/Versions/3.14/bin/python3"
'''))
        self.tool("python", r'''
test -d "$DYLD_FRAMEWORK_PATH/Python.framework"
test "$DYLD_LIBRARY_PATH" = "$DYLD_FRAMEWORK_PATH/Python.framework/Versions/Current/lib"
test "$SSL_CERT_FILE" = /etc/ssl/cert.pem
if [ "$4" = "-c" ]; then
    test ! -f broken
    echo pad-python-ok
    exit 0
fi
test "$4" = "-u"
printf '%s\n' "$@" > argv
echo 'log PROGRESS 8 fake'
echo 'PROGRESS 999 invalid'
echo 'PROGRESS 36 esp'
for i in 1 2 3 4 5 6 7 8 9 10; do test ! -e received || break; sleep 0.05; done
test -e received
echo 'PROGRESS 100 complete'
''')
        (self.root / HEADER.name).write_text(source)
        binary = self.compile(r'''
#include "PadGithubUpdateBackend.h"
#include <assert.h>
static void event(void *ctx, int p, const char *s) {
    (void)ctx;
    printf("%d %s\n", p, s);
    if (p == 36 && !strcmp(s, "esp")) fclose(fopen("received", "w"));
}
int main(int argc, char **argv) {
    assert(argc == 2);
    PadGithubStatus result = !strcmp(argv[1], "beta")
        ? PadGithubRunUpdateForChannel(NULL, true, "http://127.0.0.1:7890", event, NULL)
        : PadGithubRunUpdate("v0.6.61-rc.1", "http://127.0.0.1:7890", event, NULL);
    if (!strcmp(argv[1], "digest")) return result != PadGhDigestMismatch;
    if (!strcmp(argv[1], "signature")) return result != PadGhSignatureFailed;
    if (!strcmp(argv[1], "broken")) return result != PadGhPythonFailed;
    assert(PadGithubRunUpdate("0.6;bad", NULL, NULL, NULL) == PadGhInvalidArgument);
    assert(PadGithubRunUpdate("0.6.61", "file:///tmp", NULL, NULL) == PadGhInvalidArgument);
    return result;
}
''', flags=["-D_GNU_SOURCE"], libs=["-lcrypto"])

        def run(expected):
            result = subprocess.run([binary, expected], cwd=self.root, capture_output=True, timeout=10, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(list(cache.glob(".python.*")))
            self.assertEqual((cache / "pyruntime").exists(), expected in ("ok", "beta"))
            return result.stdout.splitlines()

        fixture, signer, calls = (self.root / n for n in ("fixture.pkg", "signer", "calls"))
        fixture.write_bytes(b"invalid")
        run("digest")
        self.assertNotIn("pkgutil ", calls.read_text())
        fixture.write_bytes(PACKAGE)
        signer.write_text("unexpected developer")
        run("signature")
        self.assertNotIn("xar ", calls.read_text())
        signer.write_text(SIGNER)
        (self.root / "broken").touch()
        run("broken")
        (self.root / "broken").unlink()
        self.assertEqual(run("ok")[-2:], ["36 esp", "100 complete"])
        self.assertIn("--proxy http://127.0.0.1:7890", calls.read_text())
        self.assertNotIn("stub ", calls.read_text())
        self.assertEqual((self.root / "argv").read_text().splitlines()[4:],
                         ["/private/var/ngpu/bin/pad-update", "--yes", "--version", "v0.6.61-rc.1",
                          "--proxy", "http://127.0.0.1:7890"])
        calls.write_text("")
        self.assertEqual(run("ok"), ["0 python_check", "36 esp", "100 complete"])
        self.assertNotIn("curl ", calls.read_text())
        self.assertEqual(run("beta"), ["0 python_check", "36 esp", "100 complete"])
        self.assertEqual((self.root / "argv").read_text().splitlines()[4:],
                         ["/private/var/ngpu/bin/pad-update", "--yes", "--prerelease",
                          "--proxy", "http://127.0.0.1:7890"])
