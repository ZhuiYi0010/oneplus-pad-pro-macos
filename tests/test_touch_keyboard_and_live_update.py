# SPDX-License-Identifier: BSD-2-Clause-Patent
"""验证 WCN7850 board-2.bin 同源暂存、双层触控软键盘打包与 macOS 免回 Android 在线升级。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]

from installer import assemble, device_firmware, macos_online_update
from scripts import build_pad_companion, pad_install, stage_pad_dualmode


def _tlv(tag: int, body: bytes) -> bytes:
    pad = (-len(body)) % 4
    return struct.pack("<II", tag, len(body)) + body + bytes(pad)


def _make_fake_board2(bdf_payload: bytes, regdb_payload: bytes) -> bytes:
    board_name = device_firmware.WCN7850_FALLBACK_BDF_NAME.encode("ascii") + b"\x00"
    board_ie = _tlv(device_firmware.ATH12K_BD_SUB_NAME, board_name) + _tlv(
        device_firmware.ATH12K_BD_SUB_DATA, bdf_payload
    )
    regdb_ie = _tlv(device_firmware.ATH12K_BD_SUB_NAME, b"bus=pci\x00") + _tlv(
        device_firmware.ATH12K_BD_SUB_DATA, regdb_payload
    )
    return (
        device_firmware.ATH12K_BOARD_MAGIC
        + b"mmm"
        + _tlv(device_firmware.ATH12K_BD_IE_BOARD, board_ie)
        + _tlv(device_firmware.ATH12K_BD_IE_REGDB, regdb_ie)
    )


def _make_blob(seed: bytes, size: int = 256) -> bytes:
    # 构造非全零、非纯 ASCII 且字节熵 >= 4 的合法二进制固件桩
    out = bytearray()
    i = 0
    while len(out) < size:
        out.extend(hashlib.sha256(seed + i.to_bytes(4, "little")).digest())
        i += 1
    out[0] = 0x81  # 非 ELF、非 ASCII
    return bytes(out[:size])


def _make_minimal_adt(props: dict[str, bytes], bt_mac: bytes) -> bytes:
    def _prop(name: str, val: bytes) -> bytes:
        raw = name.encode("ascii").ljust(32, b"\0")
        pad = (-len(val)) % 4
        return struct.pack("<32sI", raw, len(val)) + val + bytes(pad)

    def _node(node_props: list[tuple[str, bytes]], children: list[bytes]) -> bytes:
        header = struct.pack("<II", len(node_props), len(children))
        return header + b"".join(_prop(k, v) for k, v in node_props) + b"".join(children)

    bt_node = _node([("name", b"bluetooth\0"), ("local-mac-address", bt_mac)], [])
    arm_io = _node([("name", b"arm-io\0")], [bt_node])
    chosen_props = [("name", b"chosen\0")] + sorted(props.items())
    chosen = _node(chosen_props, [])
    return _node([("name", b"device-tree\0"), ("serial-number", b"OPD123456789\0")], [chosen, arm_io])


class WifiBoard2AndFirmwareTests(unittest.TestCase):
    def test_wifi_firmware_patch_allows_board2_and_board_and_regdb(self):
        patch_text = (ROOT / "patches/wifi/WifiFirmware.patch").read_text(encoding="utf-8")
        self.assertIn('strcmp(name, "board-2.bin")', patch_text)
        self.assertIn('strcmp(name, "board.bin")', patch_text)
        self.assertIn('strcmp(name, "regdb.bin")', patch_text)

    def test_select_and_stage_with_upstream_board2_and_fallback_without_board2(self):
        up_amss = _make_blob(b"up-amss")
        up_m3 = _make_blob(b"up-m3")
        up_bdf = _make_blob(b"up-bdf")
        up_regdb = _make_blob(b"up-regdb")
        up_b2 = _make_fake_board2(up_bdf, up_regdb)

        stock = {
            "amss20.bin": _make_blob(b"stock-amss"),
            "phy_ucode20.elf": _make_blob(b"stock-m3"),
            "bdwlan.elf": _make_blob(b"stock-bdf"),
            "regdb.bin": _make_blob(b"stock-regdb"),
        }
        upstream = {"fw_amss": up_amss, "fw_m3": up_m3, "fw_b2": up_b2}

        sources = {}
        selected = device_firmware.select_wifi_firmware(stock.get, upstream.get, sources=sources)
        self.assertEqual(selected["amss.bin"], up_amss)
        self.assertEqual(selected["m3.bin"], up_m3)
        self.assertEqual(selected["board-2.bin"], up_b2)
        self.assertEqual(selected["board.bin"], up_bdf)
        self.assertEqual(selected["regdb.bin"], up_regdb)
        self.assertEqual(sources["board-2.bin"], "upstream/fw_b2")
        self.assertEqual(sources["board.bin"], "upstream/fw_b2#board")
        self.assertEqual(sources["regdb.bin"], "upstream/fw_b2#regdb")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fw_dir = root / "fw"
            ath_dir = fw_dir / "ath12k/WCN7850/hw2.0"
            ath_dir.mkdir(parents=True)
            for k, v in selected.items():
                (ath_dir / k).write_bytes(v)

            addon_dir = root / "addon"
            rep = device_firmware.copy_verified_addon(addon_dir, fw_dir, "b")
            self.assertIn("firmware/ath12k/WCN7850/hw2.0/board-2.bin", rep["files"])
            self.assertEqual(
                (addon_dir / "firmware/ath12k/WCN7850/hw2.0/board-2.bin").read_bytes(),
                up_b2,
            )

        # 纯离线无 fw_b2 时平滑回退 modem/kiwi 原厂文件且不产生 board-2.bin
        sources_offline = {}
        offline = device_firmware.select_wifi_firmware(stock.get, lambda _k: None, sources=sources_offline)
        self.assertNotIn("board-2.bin", offline)
        self.assertEqual(offline["board.bin"], stock["bdwlan.elf"])
        self.assertEqual(offline["regdb.bin"], stock["regdb.bin"])


class TouchKeyboardAndCompanionBundleTests(unittest.TestCase):
    def test_self_contained_pad_update_zipapp_and_osk_contracts(self):
        osk_policy = (ROOT / "userland/osk/OskPolicy.h").read_text(encoding="utf-8")
        self.assertIn("opd2404_osk_dual_target", osk_policy)
        self.assertIn("OPD2404_TOUCH_KEYBOARD_TOGGLE_NOTIFY", osk_policy)

        companion_src = (ROOT / "userland/pad-companion/PadCompanion.m").read_text(encoding="utf-8")
        self.assertIn("hw.opd2404_wifi_status", companion_src)
        self.assertIn("hw.opd2404_bluetooth_status", companion_src)
        self.assertIn("PAD_UPDATE_BIN_PATH", companion_src)
        self.assertIn("PAD_TOUCH_IME_PATH", companion_src)

        with tempfile.TemporaryDirectory() as tmp:
            out_bin = Path(tmp) / "bin/pad-update"
            payload = build_pad_companion.build_self_contained_pad_update(out_bin, root=ROOT)
            self.assertTrue(payload.startswith(b"#!/usr/bin/env python3\n"))
            self.assertTrue(zipfile.is_zipfile(out_bin))
            with zipfile.ZipFile(out_bin, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("__main__.py", names)
                self.assertIn("installer/macos_online_update.py", names)
                self.assertIn("board.toml", names)
            # 验证确定性可复现
            out_bin2 = Path(tmp) / "bin/pad-update-2"
            payload2 = build_pad_companion.build_self_contained_pad_update(out_bin2, root=ROOT)
            self.assertEqual(payload, payload2)


class OnlineUpdateAndPushMacosTests(unittest.TestCase):
    def test_inherit_adt_ngpuadd2_and_trustcache_helpers(self):
        ecid = bytes.fromhex("1122334455667788")
        old_bt = bytes.fromhex("02aabbccddeeff")
        old_adt = _make_minimal_adt(
            {
                "unique-chip-id": ecid,
                "dram-base": struct.pack("<Q", 0x80000000),
                "dram-size": struct.pack("<Q", 0x400000000),
                "darwinboot-memory-size": struct.pack("<Q", 0x380000000),
                "random-seed": bytes(256),
                "opd2404-nt36532-fw": b"NT36532FW",
                "opd2404-a750-gmu-fw": b"GMUFW",
            },
            old_bt,
        )
        tpl_adt = _make_minimal_adt(
            {
                "unique-chip-id": bytes(8),
                "dram-base": bytes(8),
                "dram-size": bytes(8),
                "darwinboot-memory-size": bytes(8),
                "random-seed": bytes(256),
                "new-template-prop": b"NEW\0",
            },
            bytes(6),
        )
        merged = macos_online_update.inherit_adt_from_previous(tpl_adt, old_adt)
        nodes = {}
        self.assertEqual(assemble._walk_adt(merged, 0, (), nodes)[0], len(merged))
        chosen = nodes[("chosen",)][3]
        self.assertEqual(merged[chosen["unique-chip-id"][0]:chosen["unique-chip-id"][0] + 8], ecid)
        self.assertEqual(
            merged[chosen["opd2404-nt36532-fw"][0]:chosen["opd2404-nt36532-fw"][0] + 9],
            b"NT36532FW",
        )
        self.assertIn("new-template-prop", chosen)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 构造最小合法 NGPUADD2 并验证解析
            addon_file = tmp_dir / "old.gpuaddon"
            rel = b"firmware/ath12k/WCN7850/hw2.0/amss.bin\0"
            body = _make_blob(b"amss-body", 128)
            comp = zlib.compress(body, 9)
            rec = (
                struct.pack("<IIQQ", len(rel), 0o644, len(body), len(comp))
                + rel + bytes((-len(rel)) % 8)
                + comp + bytes((-len(comp)) % 8)
            )
            total = 24 + len(rec)
            addon_file.write_bytes(struct.pack("<8sIIQ", b"NGPUADD2", 1, 0, total) + rec)
            parsed = macos_online_update.parse_ngpuadd2_entries(addon_file)
            self.assertEqual(parsed["firmware/ath12k/WCN7850/hw2.0/amss.bin"], (0o644, body))

            # 构造 4 模块 trustcache 并验证提取前 3 个 Apple 基础模块
            mods = []
            for idx in range(3):
                h = hashlib.sha256(f"apple-mod-{idx}".encode()).digest()[:20]
                mods.append(struct.pack("<I16sI", 2, bytes([idx + 1] * 16), 1) + h + b"\x02\0\0\0")
            tc_file = tmp_dir / "old.trustcache"
            owner_h = hashlib.sha256(b"owner-bin").hexdigest()[:40]
            assemble.merge_compacted_trustcache(mods, [owner_h], tc_file)
            extracted = macos_online_update.extract_base_trustcache_modules(tc_file)
            self.assertEqual(extracted, mods)

    def test_push_macos_dry_run_and_validation(self):
        rc = pad_install.main(["push-macos", "--host", "192.168.1.88", "--user", "pad", "--dry-run"])
        self.assertEqual(rc, 0)
        with self.assertRaises(ValueError):
            pad_install._validate_ssh_target("-oProxyCommand=bad", "pad", 22)
        with self.assertRaises(ValueError):
            pad_install._validate_ssh_target("192.168.1.88", "pad;rm", 22)
        with self.assertRaises(ValueError):
            pad_install._validate_ssh_target("192.168.1.88", "pad", 70000)


if __name__ == "__main__":
    unittest.main()
