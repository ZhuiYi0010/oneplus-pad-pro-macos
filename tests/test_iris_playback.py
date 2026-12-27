# SPDX-License-Identifier: BSD-2-Clause-Patent
"""IRIS33 access units, IOSurface mapping, decoder discovery and Data staging."""
import hashlib
import json
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import (
    build_pad_audio_hal as audio, build_pad_boot_switch as signing,
    build_pad_companion as companion, build_pad_osk as osk, build_pad_wifi_service as wifi,
    build_pad_release as release, build_pad_video_service as video, stage_pad_dualmode as stage,
)
from tests.synthetic_fixtures import make_gpu_bundle, make_supplicant
from tests.test_live_v0660_desktop_fixes import _make_minimal_arm64_macho
from tests.test_osk_and_bare_tablet_seed import signed_package
from tests.test_wave1_kernel_guards import _verify_unified_diff_hunks

ROOT = Path(__file__).resolve().parents[1]
CXX = shutil.which("c++") or shutil.which("clang++")
VT_PATCH = ROOT / "patches/iris33/caihong-av1-decode.patch"


@unittest.skipUnless(CXX, "C++ compiler required")
class IrisInputTests(unittest.TestCase):
    def run_cpp(self, code):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "iris"
            subprocess.run([CXX, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-O2",
                            "-I", ROOT / "package", "-x", "c++", "-", "-o", exe],
                           input=code, text=True, check=True)
            subprocess.run([exe], check=True, timeout=5)

    def test_complete_frames_replay_and_truncated_samples(self):
        self.run_cpp(r"""
            #include "PadIrisAccessUnit.h"
            #include <cassert>
            #include <cstring>
            int main() {
                pad_iris::AccessUnit unit;
                uint8_t out[32] = {};
                const uint8_t config[] = {0,0,0,1,0x67};
                uint8_t avc[] = {1,0x06,2,0x65,0xaa};
                const uint8_t annex[] = {0,0,0,1,0x67,0,0,0,1,0x06,0,0,0,1,0x65,0xaa};
                assert(!unit.plan(avc,5,5,15,false,false,false,1));
                assert(unit.plan(avc,5,5,16,false,false,false,1));
                assert(unit.bytes == 16 && unit.prefix == 5);
                assert(unit.write(out,avc,5,config) && !memcmp(out,annex,16));
                avc[2] = 9;
                assert(!unit.write(out,avc,5,config));
                assert(!unit.plan(avc,5,5,32,false,false,false,1));
                assert(unit.plan(annex+5,11,5,16,false,false,false,4,true));
                assert(unit.write(out,annex+5,11,config) && !memcmp(out,annex,16));
                // A valid first VCL followed by a truncated NAL must never reach the queue.
                const uint8_t tail[] = {0,0,0,2,0x65,0xaa,0,0,0,8,0x61};
                assert(unit.plan(tail,6,0,32,false,false,false,4));
                assert(!unit.plan(tail,7,0,32,false,false,false,4));
                assert(!unit.plan(tail,11,0,32,false,false,false,4));
                assert(!unit.plan(tail,6,0,32,false,false,false,0));
                assert(!unit.plan(tail,6,UINT32_MAX,UINT32_MAX,false,false,false,4));
                assert(!unit.plan(config,5,0,32,false,false,false,4));
                const uint8_t hevc[] = {0,3,0x26,3,0x42};
                assert(unit.plan(hevc,5,0,7,false,false,true,2));
                assert(unit.tid == 2 && unit.bytes == 7 && unit.write(out,hevc,5,nullptr));
                assert(out[3] == 1 && out[4] == 0x26 && out[6] == 0x42);
                const uint8_t vp9[] = {0x82,0x49,0x83,0x42};
                assert(unit.plan(vp9,4,0,4,false,true,false,0));
                assert(unit.write(out,vp9,4,nullptr) && !memcmp(out,vp9,4));
                return 0;
            }
        """)

    def test_av1_delimiter_precedes_configuration_and_is_not_duplicated(self):
        self.run_cpp(r"""
            #include "PadIrisAccessUnit.h"
            #include <cassert>
            #include <cstring>
            int main() {
                pad_iris::AccessUnit unit;
                pad_iris::Av1Sample scan;
                const uint8_t full[] = {0x12,0,0x0a,1,0x18,0x32,1,0};
                const uint8_t td[] = {0x12,0,0x32,1,0};
                const uint8_t bad[] = {0x32,1,0,0x0a,0x80};
                uint8_t out[8] = {};
                assert(pad_iris::scanAv1(full,8,scan) && scan.key && scan.sequence);
                assert(!pad_iris::scanAv1(bad,5,scan));
                assert(!unit.plan(full,7,3,8,true,false,false,0));
                assert(!unit.plan(full,5,0,8,true,false,false,0));
                assert(!unit.plan(td,5,3,7,true,false,false,0));
                assert(unit.plan(td,5,3,8,true,false,false,0));
                assert(unit.prefix == 5 && unit.bytes == 8);
                assert(unit.write(out,td,5,full+2) && !memcmp(out,full,8));
                assert(unit.plan(full,8,3,8,true,false,false,0));
                assert(unit.prefix == 2 && unit.write(out,full,8,nullptr) && !memcmp(out,full,8));
                assert(unit.plan(full+5,3,3,8,true,false,false,0,true));
                assert(unit.write(out,full+5,3,full+2) && !memcmp(out,full,8));
                return 0;
            }
        """)

    def test_iosurface_changed_or_empty_segments_do_not_reach_mmu(self):
        src = (ROOT / "package/PadIrisVideoProbe.cpp").read_text(encoding="utf-8")
        self.run_cpp(r"""
            #include <cassert>
            #include <cerrno>
            #include <cstdint>
            #include <cstddef>
            using IOByteCount = uint64_t;
            using addr64_t = uint64_t;
            constexpr int kIOMemoryMapperNone = 0;
            struct qcom_iris_segment { uint64_t pa, bytes; };
            struct Mmu { struct { struct { unsigned output_bits = 36; } config; } arena; };
            struct { Mmu mmu; } v;
            #define IONewData(T,n) new T[n]
            #define IODeleteData(p,T,n) delete[] p
            struct IOMemoryDescriptor {
                uint64_t lengths[4];
                unsigned n = 0;
                uint64_t getPhysicalSegment(uint64_t at, uint64_t *length, int) {
                    assert(n < 4);
                    *length = lengths[n++];
                    return 0x4000 + at;
                }
            };
            int calls = 0;
            int qcom_iris_mmu_map(Mmu *, qcom_iris_segment *p, size_t n, uint32_t, uint32_t *) {
                assert(n == 2 && p[0].bytes == 16384 && p[1].bytes == 4096);
                ++calls;
                return 0;
            }
        """ + src[src.index("int mapPrepared("):src.index("bool startPlatform()")] + r"""
            int main() {
                IOMemoryDescriptor valid{{16384,17,16384,17}}, stalled{{8192,0}},
                    split{{8192,4096}}, merged{{4096,4096,8192}}, gap{{3000}};
                assert(mapPrepared(&valid,0,16401,4096,nullptr) == 0);
                assert(mapPrepared(&stalled,0,8192,4096,nullptr) == -EFAULT);
                assert(mapPrepared(&split,0,8192,4096,nullptr) == -EFAULT);
                assert(mapPrepared(&merged,0,8192,4096,nullptr) == -EFAULT);
                assert(mapPrepared(&gap,0,8192,4096,nullptr) == -EFAULT);
                assert(calls == 1);
                return 0;
            }
        """)


class VideoServiceTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "C compiler required")
    def test_xpc_factory_selects_only_the_named_host_decoder(self):
        src = video.SRC.read_text(encoding="utf-8")
        code = r"""
            #include <assert.h>
            #include <string.h>
            typedef int CMVideoCodecType, OSStatus;
            typedef const char *CFStringRef;
            typedef const void *CFAllocatorRef, *CFDictionaryRef, *CFTypeRef;
            enum { kCMVideoCodecType_H264, kCMVideoCodecType_HEVC, kCMVideoCodecType_VP9,
                   kCMVideoCodecType_AV1, kVTParameterErr, kVTAllocationFailedErr,
                   kVTCouldNotFindVideoDecoderErr };
            #define CFSTR(s) (s)
            static int kCFTypeDictionaryKeyCallBacks, kCFTypeDictionaryValueCallBacks;
            static CFStringRef key = "DecoderID", *symbol = &key;
            #define kVTVideoDecoderSpecification_DecoderID (*symbol)
            static int calls, releases;
            static CFDictionaryRef CFDictionaryCreate(CFAllocatorRef a, const void **keys,
                    const void **values, int n, int *k, int *v) {
                assert(!a && k && v && n == 1 && keys[0] == key);
                return values[0];
            }
            static void CFRelease(CFTypeRef obj) { assert(obj); ++releases; }
            static OSStatus (*VTSelectAndCreateVideoDecoderInstance)(
                CMVideoCodecType, CFAllocatorRef, CFDictionaryRef, CFTypeRef *);
            static OSStatus selectDecoder(int codec, CFAllocatorRef a, CFDictionaryRef d, CFTypeRef *out) {
                const char *names[] = {"avc", "hevc", "vp9", "av1"};
                const char prefix[] = "paravirtualized:com.unixnu.videodecoder.iris.";
                assert(!a && d && !strncmp(d,prefix,sizeof(prefix)-1));
                assert(!strcmp((const char *)d + sizeof(prefix)-1,names[codec]));
                ++calls;
                if (codec == kCMVideoCodecType_AV1) return -12906;
                *out = names[codec];
                return 0;
            }
        """ + src[src.index("static CFStringRef irisDecoder("):] + r"""
            int main(void) {
                CFTypeRef decoder = key;
                assert(PadIrisCreateDecoder(0,NULL,&decoder) == kVTCouldNotFindVideoDecoderErr && !decoder);
                VTSelectAndCreateVideoDecoderInstance = selectDecoder;
                assert(PadIrisCreateDecoder(99,NULL,&decoder) == kVTCouldNotFindVideoDecoderErr);
                assert(PadIrisCreateDecoder(0,NULL,NULL) == kVTParameterErr && !calls);
                for (int i=0; i<3; ++i) assert(!PadIrisCreateDecoder(i,NULL,&decoder) && decoder);
                assert(PadIrisCreateDecoder(3,NULL,&decoder) == -12906 && !decoder);
                assert(calls == 4 && releases == 4);
                return 0;
            }
        """
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "factory"
            subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-x", "c", "-", "-o", exe],
                           input=code, text=True, check=True)
            subprocess.run([exe], check=True, timeout=5)

    def test_service_inventory_matches_iris_host_and_addon(self):
        host = VT_PATCH.read_text(encoding="utf-8")
        factory = video.SRC.read_text(encoding="utf-8")
        binding = ROOT / "patches/xnu/opd2404-iris-video-service.patch"
        for path in (VT_PATCH, binding):
            _verify_unified_diff_hunks(path)
        self.assertIn(binding.name, (binding.parent / "series").read_text().splitlines())
        self.assertIn('/private/var/ngpu/video-plugins', binding.read_text())
        self.assertIn('/System/Library/Video/Plug-Ins', binding.read_text())
        self.assertEqual(host.count("pad_iris::AccessUnit unit;"), 2)
        entries = video.info_plist()["CMClassImplementations"]
        codecs = {"avc1": "avc", "hvc1": "hevc", "vp09": "vp9", "av01": "av1"}
        self.assertEqual({e["CMMatchingInfo"]["VTCodecType"][0] for e in entries}, set(codecs))
        for entry in entries:
            match = entry["CMMatchingInfo"]
            codec, = match["VTCodecType"]
            target = "com.unixnu.videodecoder.iris." + codecs[codec]
            self.assertIn(f'"{codec}", "{target}"', host)
            self.assertIn(f'"paravirtualized:{target}"', factory)
            self.assertIn(entry["CMFactoryFunction"] + "(", factory)
            self.assertLess(match["VTRating"], 400)
        with tempfile.TemporaryDirectory() as tmp:
            kernel = Path(tmp) / "mach.release"
            for partial in (host.encode(), binding.read_bytes()):
                kernel.write_bytes(partial)
                with self.assertRaisesRegex(ValueError, "iris33"):
                    video.require_iris_host(kernel)
            kernel.write_bytes(host.encode() + binding.read_bytes())
            video.require_iris_host(kernel)

    def test_release_signs_stages_and_checks_media_bundles(self):
        # Substitute only the SDK tools. Exercise real signing, report validation,
        # file modes, and the release path using a minimal arm64e MH_BUNDLE.
        def tool(cmd, **kwargs):
            if Path(cmd[0]).name == "ldid-metal":
                raw = bytearray(_make_minimal_arm64_macho())
                struct.pack_into("<I", raw, 12, 8)
                Path(cmd[-1]).write_bytes(raw)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            addon, hashes, dest = root / "base", root / "hashes.json", root / "release"
            packages = [root / spec.IDENT for spec in (signing, companion, osk, wifi)]
            trusted = [make_supplicant(addon), make_gpu_bundle(addon)]
            for spec, path in zip((signing, companion, osk, wifi), packages):
                trusted.append(signed_package(spec, path))
            hashes.write_text(json.dumps(trusted))
            hal, service = root / "audio", root / "video"
            with patch.object(subprocess, "run", tool), patch("builtins.print"):
                audio.build_bundle(hal, audio.SRC, audio.BUNDLE_REL, dict(
                    CFBundleExecutable="OPD2404Audio", CFBundleIdentifier=audio.IDENT), [])
                audio.build_bundle(service, video.SRC, video.BUNDLE_REL, video.info_plist(), [])
            release._stage_userland(dest, addon, hashes, *packages, audio_hal=hal, video_service=service)
            trusted = json.loads((dest / "cdhashes.json").read_bytes())
            files, actual = {}, []
            stage.stage_media_into_addon(files, actual, hal, service)
            self.assertEqual(len(actual), 2)
            for spec, folder in ((video, service), (audio, hal)):
                report = json.loads((folder / "report.json").read_bytes())
                self.assertIn(report["cdhash"], trusted)
                self.assertIn(report["cdhash"], actual)
                for name in (spec.BINARY, spec.PLIST, spec.SEAL):
                    self.assertEqual(files[name][0], 0o755 if name == spec.BINARY else 0o644)
                    self.assertEqual(files[name][1], (dest / "addon" / name).read_bytes())
                with self.assertRaises(ValueError):
                    signing.verify_macho_cdhash(files[spec.BINARY][1], spec.IDENT)
            info = video.info_plist()
            info["CMClassImplementations"] = []
            altered = plistlib.dumps(info)
            (service / video.PLIST).write_bytes(altered)
            report = json.loads((service / "report.json").read_bytes())
            report["files"][video.PLIST] = hashlib.sha256(altered).hexdigest()
            (service / "report.json").write_text(json.dumps(report))
            files, actual = {}, []
            with self.assertRaises(ValueError):
                stage.stage_media_into_addon(files, actual, video_service=service)
            self.assertEqual((files, actual), ({}, []))
