# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 1A kernel, XNU patch, driver, and boot-switch hardening regression tests."""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _verify_unified_diff_hunks(patch_path: Path) -> None:
    lines = patch_path.read_text(encoding="utf-8").splitlines()
    i = 0
    hunks = 0
    while i < len(lines):
        m = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@", lines[i])
        if m:
            hunks += 1
            old_exp, new_exp = int(m.group(2)), int(m.group(4))
            old_c = new_c = 0
            j = i + 1
            while j < len(lines) and not lines[j].startswith(("@@ ", "diff --git ", "--- ", "+++ ")):
                c = lines[j][:1]
                if c == " ":
                    old_c += 1
                    new_c += 1
                elif c == "-":
                    old_c += 1
                elif c == "+":
                    new_c += 1
                j += 1
            assert old_c == old_exp and new_c == new_exp, (
                f"{patch_path.name} hunk at line {i + 1}: expected -{old_exp}/+{new_exp}, got -{old_c}/+{new_c}"
            )
            i = j
        else:
            i += 1
    assert hunks > 0, f"{patch_path.name} has no unified diff hunks"


class Wave1KernelGuardsTests(unittest.TestCase):
    def test_1_verified_cryptex_lc_exempts_only_missing_vc_error(self):
        path = ROOT / "patches/xnu/opd2404-verified-cryptex-lc.patch"
        _verify_unified_diff_hunks(path)
        src = path.read_text(encoding="utf-8")
        # Must check fatal_failure_desc for self-constraint missing Cryptex validation category
        self.assertIn("fatal_failure_desc != NULL && fatal_failure_desc_len > 0", src)
        self.assertIn('strnstr(fatal_failure_desc, "c[1]", fatal_failure_desc_len) != NULL', src)
        self.assertIn('strnstr(fatal_failure_desc, "e[2]", fatal_failure_desc_len) != NULL', src)
        # Must explicitly preserve parent / responsible / environment constraints
        self.assertIn('strnstr(fatal_failure_desc, "c[2]", fatal_failure_desc_len) == NULL', src)
        self.assertIn('strnstr(fatal_failure_desc, "c[3]", fatal_failure_desc_len) == NULL', src)
        self.assertIn('strnstr(fatal_failure_desc, "c[4]", fatal_failure_desc_len) == NULL', src)
        self.assertIn('"validation-category"', src)

    def test_2_audio_service_and_hal_privilege_singleton_and_bounds(self):
        svc = (ROOT / "package/PadAudioService.cpp").read_text(encoding="utf-8")
        # Caller privilege check (admin or _coreaudiod UID 202) and singleton session guard
        self.assertIn("clientHasPrivilege(security, kIOClientPrivilegeAdministrator)", svc)
        self.assertIn("kCoreAudioUid = 202u", svc)
        self.assertIn("gActiveAudioClient", svc)
        self.assertIn("__atomic_compare_exchange_n(&gActiveAudioClient", svc)
        # Writable memory descriptor locking + safe copy, no raw physical write bypass
        self.assertIn("kIODirectionInOut", svc)
        self.assertIn("memory->prepare(kIODirectionInOut)", svc)
        self.assertIn("memory->readBytes(0, &seen, sizeof(seen))", svc)
        self.assertIn("memory->writeBytes(0, &bits, sizeof(bits))", svc)
        self.assertNotIn("phystokv(", svc)
        self.assertNotIn("pmap_find_pa(", svc)
        # Null checks on externalMethod / clientMemoryForType
        self.assertIn("if (!args) return kIOReturnBadArgument;", svc)
        self.assertIn("if (!options || !memory) return kIOReturnBadArgument;", svc)

        hal = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        self.assertIn("if (!a || !out) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!a || !size) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!a || (size > 0 && !data)) return kAudioHardwareBadPropertySizeError;", hal)
        self.assertIn("if (gHost) gHost->PropertiesChanged(gHost, o, 2, changed);", hal)
        self.assertIn("if (!a || !outDataSize || (inDataSize > 0 && !outData)) return kAudioHardwareBadPropertySizeError;", hal)
        self.assertIn("if (!sampleTime || !hostTime || !seed) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!will || !inPlace) return kAudioHardwareBadObjectError;", hal)
        self.assertIn("if (!info || !main) return 0;", hal)
        self.assertIn("if (!gControl || offset == UINT64_MAX ||", hal)
        self.assertIn("memset(main, 0, (size_t)frames * inChannels() * sizeof(Float32));", hal)
        self.assertIn("if (!out) return E_POINTER;", hal)

    def test_3_keystore_privilege_kdf_lock_backoff_and_stack_wipes(self):
        ev = (ROOT / "package/keystore/NativeKeyStoreEvents.cpp").read_text(encoding="utf-8")
        probe = (ROOT / "package/keystore/PadKeyStoreProbe.cpp").read_text(encoding="utf-8")

        # Client privilege check on sensitive selectors
        self.assertIn("clientHasPrivilege(security, kIOClientPrivilegeAdministrator)", ev)
        self.assertGreaterEqual(ev.count("if (!clientPrivileged) { rc = kIOReturnNotPrivileged; break; }"), 10)

        # KDF serialization lock and backoff check prior to 16 MiB scratch allocation
        self.assertIn("struct KdfLockGuard", ev)
        self.assertIn("native_aks_kdf_lock", ev)
        self.assertIn("native_aks_kdf_lock", probe)
        self.assertGreaterEqual(ev.count("KdfLockGuard kdfGuard;"), 5)
        self.assertGreaterEqual(ev.count("blockedRemainingSec > 0u"), 5)

        # Stack temporary key buffers wiped before returning
        self.assertIn("unixnu::aks_crypto::wipeMemory(id, sizeof id);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(digest, sizeof digest);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(key, sizeof key);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(blob, sizeof blob);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(plain, sizeof plain);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(tag, sizeof tag);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(guuid, sizeof guuid);", ev)
        self.assertIn("unixnu::aks_crypto::wipeMemory(uuuid, sizeof uuuid);", ev)
        self.assertIn("volatile uint8_t *vp = loaded;", probe)

    def test_4_music_bridge_rejects_external_dyld_env_exemption(self):
        path = ROOT / "patches/xnu/opd2404-music-bridge-inject.patch"
        _verify_unified_diff_hunks(path)
        src = path.read_text(encoding="utf-8")
        self.assertIn('strncmp(cur, "DYLD_", 5) == 0', src)
        self.assertIn("has_external_dyld = true;", src)
        self.assertIn("opd2404_music_bridge_set_pid(cur_pid, false);", src)
        self.assertIn("opd2404_music_bridge_set_pid(cur_pid, true);", src)
        self.assertIn("opd2404_music_bridge_allowed(proc_pid(p))", src)

    def test_5_sysctl_suser_thermal_cap_camera_lock_and_dirent_bounds(self):
        ks = (ROOT / "package/KernelSupport.c").read_text(encoding="utf-8")
        for fn in (
            "pad_camera_frame",
            "pad_dpu_ubwc_scanout_sysctl",
            "pad_timed_present_sysctl",
            "pad_relbuf_notify_sysctl",
            "pad_set_boolean",
            "pad_gpu_level_bound",
        ):
            m = re.search(rf"static int\s+{fn}\b.*?\n\}}", ks, re.S)
            self.assertIsNotNone(m, f"missing {fn} in KernelSupport.c")
            self.assertIn("proc_suser(current_proc())", m.group(0), f"{fn} missing proc_suser check")
        self.assertIn("opd2404_camera_snapshot_copy", ks)

        dcvs = (ROOT / "package/PadA750Dcvs.inc").read_text(encoding="utf-8")
        m = re.search(r"if \(!cooling && observed\) \{.*?\}", dcvs, re.S)
        self.assertIsNotNone(m)
        block = m.group(0)
        idx_min = block.find("opd2404_gpu_min_level")
        idx_cap = block.find("if (target > activeCap) target = activeCap;")
        self.assertGreater(idx_min, 0)
        self.assertGreater(idx_cap, idx_min, "activeCap must clamp target after minLvl floor")

        cam = (ROOT / "package/PadCamera.cpp").read_text(encoding="utf-8")
        self.assertIn("IOLock  *snapLock = nullptr;", cam)
        self.assertIn("gCam.snapLock = IOLockAlloc();", cam)
        self.assertIn("opd2404_camera_snapshot_copy(", cam)
        self.assertGreaterEqual(cam.count("IOLockLock(gCam.snapLock)"), 3)

        reclaim = ROOT / "patches/xnu/opd2404-assets-staging-reclaim.patch"
        _verify_unified_diff_hunks(reclaim)
        rsrc = reclaim.read_text(encoding="utf-8")
        self.assertGreaterEqual(rsrc.count("de->d_reclen < hdr_len || de->d_reclen > used - at"), 2)
        self.assertGreaterEqual(rsrc.count("(size_t)de->d_namlen <= max_namlen"), 2)
        self.assertGreaterEqual(rsrc.count("if (plen <= 0 || plen >= MAXPATHLEN)"), 2)

    def test_6_boot_switch_hardening(self):
        bootd_plist = (ROOT / "userland/boot-switch/org.opd2404.bootd.plist").read_text(encoding="utf-8")
        healthy_plist = (ROOT / "userland/boot-switch/org.opd2404.boot-healthy.plist").read_text(encoding="utf-8")
        self.assertNotIn("/usr/local/bin", bootd_plist)
        self.assertNotIn("/usr/local/bin", healthy_plist)
        self.assertIn("/private/var/ngpu/bin/boot-switch", bootd_plist)
        self.assertIn("/private/var/ngpu/bin/boot-switch", healthy_plist)

        bs = (ROOT / "userland/boot-switch/boot-switch.c").read_text(encoding="utf-8")
        self.assertIn('lstat("/Library/LaunchAgents", &dir_st)', bs)
        self.assertIn('open("/Library/LaunchAgents", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)', bs)
        self.assertIn("dir_st.st_uid != 0 || (dir_st.st_mode & 0022)", bs)
        # bootstrap_agent must verify launchctl print after bootstrap before marking done
        self.assertIn('(void)run_launchctl("bootstrap", domain, agent);', bs)
        self.assertIn('return run_launchctl("print", target, NULL);', bs)
        self.assertIn("char nvmem_path[PATH_MAX];", bs)

        sh = (ROOT / "userland/boot-switch/android/pad-boot-switch.sh").read_text(encoding="utf-8")
        self.assertTrue(sh.startswith("#!/system/bin/sh\n"))
        self.assertIn("PATH=/system/bin:/vendor/bin", sh)
        self.assertIn("export PATH", sh)

    def test_7_backlight_min_visible_floor_and_als_no_color_channels(self):
        bl = (ROOT / "package/PadBacklightService.cpp").read_text(encoding="utf-8")
        self.assertIn("constexpr uint32_t kMinVisibleLevel = 2u;", bl)
        self.assertIn("{ 0x0000000u, kMinVisibleLevel, 2330u }", bl)
        self.assertIn("if (fixed <= 0) return kMinVisibleLevel;", bl)
        self.assertIn("if (!asleep && goal < kMinVisibleLevel)", bl)

        als = (ROOT / "package/PadAlsHid.inc").read_text(encoding="utf-8")
        self.assertIn('setProperty("ColorSupport", false)', als)
        self.assertIn('setProperty("NumberOfColorChannels", 0ULL, 32u)', als)


if __name__ == "__main__":
    unittest.main()
