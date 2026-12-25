# SPDX-License-Identifier: BSD-2-Clause-Patent
"""macOS 原生 Wi-Fi 顶栏菜单协议栈、PCIe0 睡眠优雅下电唤醒重连与钥匙串同步主机测试。"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from installer import assemble, macos_seed, tablet_setup
from scripts import build_pad_wifi_service as wifi_svc
from scripts import pad_install, stage_pad_dualmode as stage

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CFLAGS = ["-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]


def _make_signed_package(spec, directory: Path) -> str:
    name = spec.IDENT.encode() + b"\0"
    code = bytearray(4096 + 128)
    hashes = 44 + len(name)
    cd = bytearray(hashes + 64)
    size = 20 + len(cd)
    struct.pack_into("<8I", code, 0, 0xFEEDFACF, 0x100000C, 0x81000002, 2, 1, 16, 0, 0)
    struct.pack_into("<4I", code, 32, 0x1D, 16, len(code), size)
    struct.pack_into(">9I4B", cd, 0, 0xFADE0C02, len(cd), 0x20001, 2, hashes, 44, 0, 2,
                     len(code), 32, 2, 0, 12)
    cd[44:hashes] = name
    cd[hashes:] = hashlib.sha256(code[:4096]).digest() + hashlib.sha256(code[4096:]).digest()
    blob = struct.pack(">5I", 0xFADE0CC0, size, 1, 0, 20)
    binary_bytes = bytes(code + blob + cd)
    cdhash = hashlib.sha256(cd).hexdigest()[:40]
    binary_sha = hashlib.sha256(binary_bytes).hexdigest()

    (directory / spec.BINARY).parent.mkdir(parents=True, exist_ok=True)
    (directory / spec.BINARY).write_bytes(binary_bytes)
    files = {spec.BINARY: binary_sha}
    for rel in spec.RESOURCES:
        src = spec.SRC.with_name(Path(rel).name)
        dest = directory / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        files[rel] = hashlib.sha256(dest.read_bytes()).hexdigest()
    report = dict(built=True, sha256=binary_sha, cdhash=cdhash, files=files)
    (directory / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return cdhash


HOST_C_HARNESS = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "package/PadWifiApple80211.h"
#include "package/PadWifiSleep.h"
#include "userland/wifi-service/DesktopGate.h"
#include "userland/wifi-service/WifiProfile.h"

struct mmio_op {
    int kind; /* 1=write, 2=sleep */
    int space;
    uint32_t offset;
    uint32_t value;
};

struct mock_hw {
    uint32_t cfg[16];
    uint32_t dbi[0x240];
    uint32_t parf[0x100];
    uint32_t gcc[0x1c000];
    uint32_t ref[0x80];
    uint32_t wlan_en[8];
    uint32_t perst[8];
    uint32_t bt_en_touches;
    struct mmio_op log[64];
    unsigned log_count;
};

static uint32_t mock_read32(void *raw, int space, uint32_t off)
{
    struct mock_hw *hw = (struct mock_hw *)raw;
    const uint32_t idx = off / 4u;
    switch (space) {
    case kOpdWifiMmioCfg:    return idx < 16 ? hw->cfg[idx] : 0xffffffffu;
    case kOpdWifiMmioDbi:    return idx < 0x240 ? hw->dbi[idx] : 0xffffffffu;
    case kOpdWifiMmioParf:   return idx < 0x100 ? hw->parf[idx] : 0xffffffffu;
    case kOpdWifiMmioGcc:    return idx < 0x1c000 ? hw->gcc[idx] : 0xffffffffu;
    case kOpdWifiMmioRef:    return idx < 0x80 ? hw->ref[idx] : 0xffffffffu;
    case kOpdWifiMmioWlanEn: return idx < 8 ? hw->wlan_en[idx] : 0xffffffffu;
    case kOpdWifiMmioPerst:  return idx < 8 ? hw->perst[idx] : 0xffffffffu;
    default: return 0xffffffffu;
    }
}

static void mock_write32(void *raw, int space, uint32_t off, uint32_t val)
{
    struct mock_hw *hw = (struct mock_hw *)raw;
    const uint32_t idx = off / 4u;
    assert(hw->log_count < 64);
    hw->log[hw->log_count++] = (struct mmio_op){ 1, space, off, val };
    switch (space) {
    case kOpdWifiMmioCfg:    assert(idx < 16); hw->cfg[idx] = val; break;
    case kOpdWifiMmioDbi:
        assert(idx < 0x240);
        hw->dbi[idx] = val;
        break;
    case kOpdWifiMmioParf:
        assert(idx < 0x100);
        hw->parf[idx] = val;
        if (off == OPD2404_WIFI_PARF_LTSSM_OFF && !(val & OPD2404_WIFI_PARF_LTSSM_EN)) {
            hw->dbi[OPD2404_WIFI_DBI_PORT_DEBUG0_OFF / 4u] = 0x00u;
        }
        break;
    case kOpdWifiMmioGcc:    assert(idx < 0x1c000); hw->gcc[idx] = val; break;
    case kOpdWifiMmioRef:    assert(idx < 0x80); hw->ref[idx] = val; break;
    case kOpdWifiMmioWlanEn: assert(idx < 8); hw->wlan_en[idx] = val; break;
    case kOpdWifiMmioPerst:  assert(idx < 8); hw->perst[idx] = val; break;
    default: assert(0 && "unexpected MMIO space");
    }
}

static void mock_sleep_ms(void *raw, uint32_t ms)
{
    struct mock_hw *hw = (struct mock_hw *)raw;
    assert(hw->log_count < 64);
    hw->log[hw->log_count++] = (struct mmio_op){ 2, -1, 0u, ms };
}

static int bit_is_set(const uint8_t *bm, unsigned bit)
{
    return (bm[bit / 8u] & (1u << (bit % 8u))) != 0;
}

static void test_apple80211_protocol(void)
{
    uint8_t caps[OPD2404_WIFI_CAPS_BYTES];
    assert(OPD2404_WIFI_CAPS_BYTES == 23u);
    opd2404_wifi_caps_fill(caps);
    const unsigned expected[] = { 1, 2, 3, 6, 9, 10, 13, 14, 17, 19, 22, 29, 46, 48, 75 };
    for (size_t i = 0; i < sizeof(expected) / sizeof(expected[0]); ++i) {
        assert(bit_is_set(caps, expected[i]));
    }
    /* Unsupported FT / legacy scan gate / GCMP / OWE bits must stay clear */
    assert(!bit_is_set(caps, 33));
    assert(!bit_is_set(caps, 73));
    assert(!bit_is_set(caps, 76));
    assert(!bit_is_set(caps, 96));

    struct opd2404_wifi_driver_availability avail;
    opd2404_wifi_fill_driver_available(&avail, true, 0u);
    assert(sizeof(avail) == 0xf8u);
    assert(avail.version == 1u && avail.flags == 0u && avail.available == 1u);
    opd2404_wifi_fill_driver_available(&avail, false, 7u);
    assert(avail.available == 0u && avail.reason == 7u);

    /* 4-byte IOUserClient scalar GET vs 8-byte {version, value} */
    uint8_t scalar[8];
    uint32_t out_len = 0, v32 = 0;
    opd2404_wifi_pack_scalar_get(4u, 866u, scalar, &out_len);
    assert(out_len == 4u);
    memcpy(&v32, scalar, 4u);
    assert(v32 == 866u);
    opd2404_wifi_pack_scalar_get(8u, 866u, scalar, &out_len);
    assert(out_len == 8u);
    uint32_t pair[2];
    memcpy(pair, scalar, 8u);
    assert(pair[0] == 1u && pair[1] == 866u);

    /* 27.3 8-byte SET COUNTRY_CODE (+4 offset) */
    char cc[3];
    const uint8_t wire_cn[8] = { 1, 0, 0, 0, 'C', 'N', 0, 0 };
    assert(opd2404_wifi_parse_country_set(wire_cn, 8u, cc) == 0);
    assert(strcmp(cc, "CN") == 0);
    const uint8_t bad_ver[8] = { 0, 0, 0, 0, 'U', 'S', 0, 0 };
    assert(opd2404_wifi_parse_country_set(bad_ver, 8u, cc) == EINVAL);
    const uint8_t bad_low[8] = { 1, 0, 0, 0, 'c', 'n', 0, 0 };
    assert(opd2404_wifi_parse_country_set(bad_low, 8u, cc) == EINVAL);

    /* SET ASSOCIATE: Open, WPA2-PSK, 32-byte PMK, SHA256-PSK, and 64-byte WPA3-SAE */
    uint32_t resolved = 0, plen = 0;
    char pass[65];
    assert(opd2404_wifi_validate_associate(1u, 0u, 5u, 0u, 0u, NULL, &resolved, pass, &plen) == 0);
    assert(resolved == 0u && plen == 0u);

    const uint8_t wpa2_pw[] = "onepluspadpro";
    assert(opd2404_wifi_validate_associate(1u, 0x08u, 6u, 13u, 10u, wpa2_pw, &resolved, pass, &plen) == 0);
    assert(resolved == 0x08u && plen == 13u && strcmp(pass, "onepluspadpro") == 0);

    uint8_t pmk32[32];
    for (unsigned i = 0; i < 32u; ++i) pmk32[i] = (uint8_t)(0xa0u + (i & 0x0fu));
    assert(opd2404_wifi_validate_associate(1u, 0x0400u, 6u, 32u, 6u, pmk32, &resolved, pass, &plen) == 0);
    assert(resolved == 0x0400u && plen == 64u && strncmp(pass, "a0a1a2a3", 8) == 0);

    uint8_t sae64[64];
    memset(sae64, 'S', sizeof(sae64));
    /* WPA2 rejects 64-byte cipher-10 passphrase, whereas WPA3-SAE (0x1000) accepts 8..64 bytes */
    assert(opd2404_wifi_validate_associate(1u, 0x08u, 6u, 64u, 10u, sae64, &resolved, pass, &plen) == EINVAL);
    assert(opd2404_wifi_validate_associate(1u, 0x1000u, 6u, 64u, 10u, sae64, &resolved, pass, &plen) == 0);
    assert(resolved == 0x1000u && plen == 64u && pass[63] == 'S' && pass[64] == '\0');

    /* Desktop power gate */
    assert(!opd2404_wifi_should_apply_power_set(true, false, false));
    assert(opd2404_wifi_should_apply_power_set(false, true, false));
    assert(opd2404_wifi_should_apply_power_set(true, false, true));

    /* CHANNELS_INFO 0x2720 SoA */
    static uint8_t chinfo[OPD2404_WIFI_CHANNELS_INFO_BYTES];
    const uint16_t freqs[] = { 2412, 5180, 5260, 5825 };
    assert(opd2404_wifi_fill_channels_info(chinfo, sizeof(chinfo), freqs, 4u) == 0x2720u);
    assert(chinfo[0] == 1u && chinfo[OPD2404_WIFI_CHINFO_COUNT_AT] == 4u);
    assert(chinfo[OPD2404_WIFI_CHINFO_CHAN_AT + 0] == 1u);
    assert(chinfo[OPD2404_WIFI_CHINFO_CHAN_AT + 1] == 36u);
    assert(chinfo[OPD2404_WIFI_CHINFO_CHAN_AT + 2] == 52u);
    assert(chinfo[OPD2404_WIFI_CHINFO_CHAN_AT + 3] == 165u);
    /* Channel 52 (5260 MHz) is DFS + passive; channel 36 is active + 40/80 MHz; channel 165 is 20 MHz only */
    assert(chinfo[OPD2404_WIFI_CHINFO_DFS_AT + 2] == 1u && chinfo[OPD2404_WIFI_CHINFO_PASSIVE_AT + 2] == 1u);
    assert(chinfo[OPD2404_WIFI_CHINFO_DFS_AT + 1] == 0u && chinfo[OPD2404_WIFI_CHINFO_BW80_AT + 1] == 1u);
    assert(chinfo[OPD2404_WIFI_CHINFO_BW80_AT + 3] == 0u);

    assert(opd2404_wifi_link_quality(false, -50) == -2);
    assert(opd2404_wifi_link_quality(true, -65) == 100);
    assert(opd2404_wifi_link_quality(true, -79) == 50);
    assert(opd2404_wifi_link_quality(true, -88) == 20);
    assert(opd2404_wifi_gi_ns(0u) == 800u && opd2404_wifi_gi_ns(1u) == 1600u && opd2404_wifi_gi_ns(2u) == 3200u);
}

static void test_pcie_suspend_and_session_wipe(void)
{
    static struct mock_hw hw;
    memset(&hw, 0, sizeof(hw));
    hw.cfg[0] = 0x110717cbu;
    hw.cfg[1] = 0x0006u;
    hw.dbi[1] = 0x0006u;
    hw.dbi[OPD2404_WIFI_DBI_PORT_DEBUG0_OFF / 4u] = 0x11u;
    hw.dbi[OPD2404_WIFI_DBI_MSI_EN_OFF / 4u] = 0xffffffffu;
    hw.parf[OPD2404_WIFI_PARF_LTSSM_OFF / 4u] = OPD2404_WIFI_PARF_LTSSM_EN;
    hw.gcc[OPD2404_WIFI_GCC_PCIE0_GDSC_OFF / 4u] = (1u << 31);
    hw.gcc[OPD2404_WIFI_GCC_PHY_GDSC_OFF / 4u] = (1u << 31);
    /* Pre-populate unrelated subsystem clock votes that MUST be preserved! */
    const uint32_t unrelated_vote8 = 0x5500u;
    const uint32_t unrelated_vote0 = (1u << 3) | (1u << 9) | (1u << 28);
    hw.gcc[OPD2404_WIFI_GCC_VOTE8_OFF / 4u] = unrelated_vote8 | OPD2404_WIFI_GCC_VOTE8_MASK;
    hw.gcc[OPD2404_WIFI_GCC_VOTE0_OFF / 4u] = unrelated_vote0 | OPD2404_WIFI_GCC_VOTE0_MASK;
    hw.ref[OPD2404_WIFI_TCSR_CLKREF_OFF / 4u] = 1u;
    hw.wlan_en[1] = OPD2404_WIFI_GPIO_OUT_HIGH;
    hw.perst[1] = OPD2404_WIFI_GPIO_OUT_HIGH;

    const struct opd2404_wifi_pci_hw_ops ops = { mock_read32, mock_write32, mock_sleep_ms };
    assert(opd2404_wifi_pci_suspend_sequence(&ops, &hw, true));

    /* Verify final hardware state */
    assert((hw.cfg[1] & 7u) == 0u);
    assert((hw.dbi[1] & 7u) == 0u);
    assert(hw.dbi[OPD2404_WIFI_DBI_MSI_EN_OFF / 4u] == 0u);
    assert(hw.dbi[OPD2404_WIFI_DBI_MSI_MASK_OFF / 4u] == 0xffffffffu);
    assert((hw.parf[OPD2404_WIFI_PARF_LTSSM_OFF / 4u] & OPD2404_WIFI_PARF_LTSSM_EN) == 0u);
    assert((hw.parf[OPD2404_WIFI_PARF_PHY_CTRL_OFF / 4u] & 1u) == 1u);
    assert((hw.perst[1] & OPD2404_WIFI_GPIO_OUT_HIGH) == 0u);
    assert((hw.wlan_en[1] & OPD2404_WIFI_GPIO_OUT_HIGH) == 0u);
    assert(hw.bt_en_touches == 0u);
    assert((hw.gcc[OPD2404_WIFI_GCC_PIPE_MUX_OFF / 4u] & 3u) == OPD2404_WIFI_PIPE_MUX_XO);
    assert(hw.gcc[OPD2404_WIFI_GCC_VOTE8_OFF / 4u] == unrelated_vote8);
    assert(hw.gcc[OPD2404_WIFI_GCC_VOTE0_OFF / 4u] == unrelated_vote0);
    assert((hw.ref[OPD2404_WIFI_TCSR_CLKREF_OFF / 4u] & 1u) == 0u);
    assert((hw.gcc[OPD2404_WIFI_GCC_PHY_GDSC_OFF / 4u] & 1u) == 1u);
    assert((hw.gcc[OPD2404_WIFI_GCC_PCIE0_GDSC_OFF / 4u] & 1u) == 1u);

    /* Verify strict ordering: LTSSM stop -> PERST# low -> >=2ms delay -> WLAN_EN low -> GDSC collapse */
    int idx_ltssm = -1, idx_perst = -1, idx_delay = -1, idx_wlan = -1, idx_gdsc = -1;
    for (unsigned i = 0; i < hw.log_count; ++i) {
        const struct mmio_op *op = &hw.log[i];
        if (op->kind == 1 && op->space == kOpdWifiMmioParf && op->offset == OPD2404_WIFI_PARF_LTSSM_OFF) idx_ltssm = (int)i;
        if (op->kind == 1 && op->space == kOpdWifiMmioPerst && op->offset == OPD2404_WIFI_GPIO_IO_OFF) idx_perst = (int)i;
        if (op->kind == 2 && op->value >= 2u && idx_perst >= 0 && idx_wlan < 0) idx_delay = (int)i;
        if (op->kind == 1 && op->space == kOpdWifiMmioWlanEn && op->offset == OPD2404_WIFI_GPIO_IO_OFF) idx_wlan = (int)i;
        if (op->kind == 1 && op->space == kOpdWifiMmioGcc && op->offset == OPD2404_WIFI_GCC_PCIE0_GDSC_OFF) idx_gdsc = (int)i;
    }
    assert(idx_ltssm >= 0 && idx_perst > idx_ltssm && idx_delay > idx_perst &&
           idx_wlan > idx_delay && idx_gdsc > idx_wlan);

    /* Verify saved session save & wipe */
    struct opd2404_wifi_saved_session sess;
    const uint8_t bssid[6] = { 0x02, 0x11, 0x22, 0x33, 0x44, 0x55 };
    opd2404_wifi_session_save(&sess, (const uint8_t *)"Pad5G", 5u, bssid, true, "secretpass123", 13u, 0x1000u);
    assert(sess.valid && sess.ssid_len == 5u && sess.pass_len == 13u && sess.auth_upper == 0x1000u);
    opd2404_wifi_session_wipe(&sess);
    const uint8_t *raw = (const uint8_t *)&sess;
    for (size_t i = 0; i < sizeof(sess); ++i) assert(raw[i] == 0u);
}

static void test_userland_gate_and_profile(void)
{
    struct opd2404_wifi_desktop_gate g = { 0u, 0u };
    for (int i = 0; i < 10; ++i) assert(!opd2404_wifi_desktop_ready(&g, 0u, 0, 1, 1));
    for (int i = 0; i < 10; ++i) assert(!opd2404_wifi_desktop_ready(&g, 501u, 1, 0, 1));
    for (int i = 0; i < 10; ++i) assert(!opd2404_wifi_desktop_ready(&g, 501u, 1, 1, 0));
    assert(!opd2404_wifi_desktop_ready(&g, 501u, 1, 1, 1));
    assert(!opd2404_wifi_desktop_ready(&g, 501u, 1, 1, 1));
    assert(opd2404_wifi_desktop_ready(&g, 501u, 1, 1, 1));
    assert(!opd2404_wifi_desktop_ready(&g, 502u, 1, 1, 1)); /* user switch resets counter */

    struct opd2404_wifi_profile p;
    const char *txt_sae = "ssid=OnePlus Pad 5G\nsecurity=wpa3-sae\npsk=key=with=equals!2026\nbssid=02:aa:bb:cc:dd:ee\n";
    assert(opd2404_wifi_profile_parse((const uint8_t *)txt_sae, (uint32_t)strlen(txt_sae), &p) == NULL);
    assert(p.security == Opd2404WifiSecSae && p.ssid_len == 14u && p.psk_len == 20u);
    assert((p.flags & Opd2404WifiProfileHasBssid) && p.bssid[5] == 0xeeu);

    const char *no_nl = "ssid=PartialWrite\nsecurity=open";
    assert(opd2404_wifi_profile_parse((const uint8_t *)no_nl, (uint32_t)strlen(no_nl), &p) != NULL);
    for (size_t i = 0; i < sizeof(p); ++i) assert(((const uint8_t *)&p)[i] == 0u);
}

int main(void)
{
    test_apple80211_protocol();
    test_pcie_suspend_and_session_wipe();
    test_userland_gate_and_profile();
    puts("native_wifi_menu_and_sleep_c: OK");
    return 0;
}
"""


class NativeWifiMenuAndSleepTests(unittest.TestCase):
    @unittest.skipUnless(CC, "需要 C11 编译器")
    def test_c_protocol_pcie_sleep_and_profile_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "harness.c"
            exe = Path(tmp) / ("harness.exe" if os.name == "nt" else "harness")
            src.write_text(HOST_C_HARNESS, encoding="utf-8")
            subprocess.run([CC, *CFLAGS, "-I" + str(ROOT), str(src), "-o", str(exe)], check=True)
            out = subprocess.check_output([str(exe)], text=True)
            self.assertIn("native_wifi_menu_and_sleep_c: OK", out)

    def test_patches_and_ath12k_reentry_invariants(self):
        sheng_patch = (ROOT / "patches/wifi/ShengEthernet.patch").read_text(encoding="utf-8")
        wifi_patch = (ROOT / "patches/wifi/WifiNet.patch").read_text(encoding="utf-8")
        ath12k_py = (ROOT / "scripts/build_pad_ath12k.py").read_text(encoding="utf-8")

        for daemon in ("airportd", "ControlCenter", "configd", "sharingd", "wifivelocityd", "wifip2pd", "wifianalyticsd"):
            self.assertIn(daemon, sheng_patch)
        self.assertIn("sheng_ethernet_wifi_link_quality", sheng_patch)

        for marker in (
            "OPD2404_WIFI_CAPS_BYTES",
            "kOpdWifiEvDriverAvailable",
            "opd2404_wifi_parse_country_set",
            "opd2404_wifi_validate_associate",
            "opd2404_wifi_fill_channels_info",
            "opd2404_wifi_should_apply_power_set",
            "opd2404_wifi_net_will_sleep",
            "opd2404_wifi_net_did_wake",
            "opd2404_wifi_net_try_fast_reconnect",
            "if (!sl) { memset(psk, 0, sizeof psk); thread_terminate(current_thread()); return; }",
        ):
            self.assertIn(marker, wifi_patch)

        self.assertIn("nw_mhi_pre_load", ath12k_py)
        self.assertIn("static int done; if (done) return; done = 1;", ath12k_py)
        self.assertIn("_opd2404_wifi_phy_gi", ath12k_py)

    def test_macos_seed_wifi_profile_is_strictly_opt_in_and_mode_protected(self):
        # Default install: zero Wi-Fi profile files or directories seeded (zero hardcoding).
        default_entries = {path: (blob, mode, uid, gid) for path, blob, mode, uid, gid in macos_seed.generate_seed_entries({})}
        self.assertNotIn(macos_seed.WIFI_PROFILE, default_entries)

        # Opt-in WPA3-SAE & WPA2-PSK seeding.
        entries = {
            path: (blob, mode, uid, gid)
            for path, blob, mode, uid, gid in macos_seed.generate_seed_entries({
                "wifi_ssid": "PadStudio_5G",
                "wifi_psk": "MyStrongPassphrase2026!",
                "wifi_security": "wpa3-sae",
            })
        }
        self.assertIn(macos_seed.WIFI_PROFILE, entries)
        blob, mode, uid, gid = entries[macos_seed.WIFI_PROFILE]
        self.assertEqual((mode, uid, gid), (0o600, 0, 0))
        self.assertEqual(blob, b"ssid=PadStudio_5G\nsecurity=wpa3-sae\npsk=MyStrongPassphrase2026!\n")

        # Verify _make_parents marks private/var/db/opd2404-wifi 0o700 on POSIX.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / macos_seed.WIFI_PROFILE
            home = root / "Users/pad"
            macos_seed._make_parents(root, target, home, ownership=False)
            self.assertTrue((root / macos_seed.WIFI_PROFILE_DIR).is_dir())
            if os.name == "posix":
                dir_mode = (root / macos_seed.WIFI_PROFILE_DIR).stat().st_mode & 0o777
                self.assertEqual(dir_mode, 0o700)

        with self.assertRaises(ValueError):
            macos_seed.normalize_settings({"wifi_ssid": "", "wifi_psk": "orphan_password"})
        with self.assertRaises(ValueError):
            macos_seed.normalize_settings({"wifi_ssid": "BadOpen", "wifi_psk": "12345678", "wifi_security": "open"})

    def test_connect_wifi_ephemeral_seed_and_cli_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            calls = []
            tablet_setup.connect_wifi(
                "HomeMesh", "meshpassword",
                runner=lambda cmd, **kw: calls.append(cmd),
                directory=run_dir,
            )
            seed_file = run_dir / "wifi-seed.profile"
            self.assertTrue(seed_file.is_file())
            ssid, psk, sec = tablet_setup._parse_seeded_wifi_profile(seed_file.read_bytes())
            self.assertEqual((ssid, psk, sec), ("HomeMesh", "meshpassword", "wpa2-psk"))

        args = pad_install.parser().parse_args([
            "bootstrap", "--wifi-ssid", "LabWiFi", "--wifi-psk", "sae_password_123",
            "--wifi-security", "wpa3-sae", "--dry-run",
        ])
        self.assertEqual((args.wifi_ssid, args.wifi_psk, args.wifi_security),
                         ("LabWiFi", "sae_password_123", "wpa3-sae"))

    def test_wifi_service_signed_staging_and_trustcache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "userland/wifi-service"
            digest = _make_signed_package(wifi_svc, pkg)
            files, hashes = {}, []
            stage.stage_wifi_service_into_addon(files, hashes, pkg, required=True)
            self.assertEqual(hashes, [digest])
            self.assertEqual(files[wifi_svc.BINARY][0], 0o755)
            for plist_rel in wifi_svc.RESOURCES:
                self.assertEqual(files[plist_rel][0], 0o644)

            (root / "userland/cdhashes.json").write_bytes(b"[]")
            base = struct.pack("<I16sI", 2, bytes(16), 0)
            assemble._compose(Mock(inputs=dict.fromkeys(assemble.TRUST, base)), root)
            cache = (root / "trustcache").read_bytes()
            count, _, _, _, offset = struct.unpack_from("<5I", cache)
            self.assertEqual(count, 4)
            self.assertEqual(cache[offset + 24 : offset + 44].hex(), digest)

            addon = (root / "addon.bin").read_bytes()
            magic, entry_count, _, total_len = struct.unpack_from("<8sIIQ", addon)
            self.assertEqual((magic, entry_count, total_len), (b"NGPUADD2", 4, len(addon)))

            (pkg / wifi_svc.BINARY).write_bytes(b"corrupted")
            with self.assertRaises(ValueError):
                stage.stage_wifi_service_into_addon({}, [], pkg, required=True)


if __name__ == "__main__":
    unittest.main()
