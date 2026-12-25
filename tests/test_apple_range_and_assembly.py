# SPDX-License-Identifier: BSD-2-Clause-Patent
"""只使用合成的 ZIP64 成员和本地 HTTP 范围服务。"""

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import unittest
from unittest.mock import patch
import uuid
import zipfile

from installer import apple_inputs as apple
from installer import assemble as a
from installer.prebuilt import pack_release
from tests.synthetic_fixtures import zap_nodes, wifi_kernel
from tests.synthetic_fixtures import make_policy_anchor, make_root_policy
from tests.synthetic_fixtures import BOOT_TOML
from tests.synthetic_fixtures import (
    make_board_userland,
    make_valid_adt_template,
    make_valid_gmu_fw,
    make_valid_nt36532_fw,
    make_valid_sqe_fw,
    make_valid_zap_fw,
)
from tests.test_prebuilt_compliance import LocalHTTPServer


def im4p(payload):
    fields = b"\x16\x04IM4P\x16\x04test\x16\x00\x04" + bytes([len(payload)]) + payload
    return b"\x30" + bytes([len(fields)]) + fields


def module(i):
    return struct.pack("<I16sI", 2, bytes([i]) * 16, 1) + bytes([i]) * 20 + b"\x02\0\0\0"


def inputs():
    return {"KernelCache": im4p(b"\xcf\xfa\xed\xfe" + bytes(48)),
            **{name: im4p(module(i)) for i, name in enumerate(a.TRUST, 1)},
            **{name: bytes([i]) * (4096 * i) for i, name in enumerate(apple.ROOT_COMPONENTS.values(), 1)}}


def make_zip(path):
    files = inputs()
    files["OS"] = b"X" * ((9 << 20) + 4096)
    names = {k: "Firmware/" + k + (".dmg" if k in apple.ROOT_COMPONENTS.values() else ".im4p") for k in files}
    identity = dict(ApChipID=hex(24656), ApBoardID="0x04",
                    Info=dict(DeviceClass="k114cap", RestoreBehavior="Erase"),
                    Manifest={k: dict(Info=dict(Path=v)) for k, v in names.items()})
    manifest = dict(ProductVersion="27.3", ProductBuildVersion="26C62", SupportedProductTypes=["Mac17,11"],
                    BuildIdentities=[dict(identity, Info=dict(DeviceClass="k114cap", RestoreBehavior="Update")),
                                     identity])
    with patch.object(zipfile, "ZIP64_LIMIT", 1 << 20), zipfile.ZipFile(path, "w", allowZip64=True) as archive:
        with archive.open("padding", "w", force_zip64=True) as dummy:
            for _ in range(24):
                dummy.write(bytes(1 << 20))
        padding_end = archive.fp.tell()
        archive.writestr("BuildManifest.plist", plistlib.dumps(manifest))
        for key, value in files.items():
            with archive.open(names[key], "w", force_zip64=True) as out:
                out.write(value)
    return files, padding_end


@contextmanager
def serve(path, invalid=None):
    requests = []
    size = path.stat().st_size

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.end_headers()

        def do_GET(self):
            value = self.headers.get("Range")
            if not value:
                self.send_error(400)
                return
            start, end = map(int, value.removeprefix("bytes=").split("-"))
            requests.append((start, end))
            if len(requests) == 1:
                self.send_error(503)
                return
            self.send_response(200 if invalid == "status" else 206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size + (invalid == 'range')}")
            if invalid != "length":
                self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            if not invalid:
                with path.open("rb") as stream:
                    stream.seek(start)
                    self.wfile.write(stream.read(end - start + 1))

    with LocalHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/mock.ipsw", requests
        finally:
            server.shutdown()
            thread.join()


class AppleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else Path.cwd())
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def test_range_zip64_retry_pins_and_windows(self):
        path = self.base / "mock.ipsw"
        files, padding_end = make_zip(path)
        with serve(path) as (url, requests), apple.IpswFetcher(url, cache_dir=self.base) as fetcher:
            data = files["KernelCache"]
            pin = hashlib.sha256(data).hexdigest()
            cached = fetcher.extract_member("KernelCache", expected_sha256=pin)
            self.assertEqual(cached.read_bytes(), data)
            self.assertEqual(requests[0], requests[1])
            self.assertEqual(len(requests) + 1, fetcher.stats["requests"])
            self.assertLess(fetcher.stats["bytes_fetched"], path.stat().st_size // 100)
            self.assertTrue(all(start >= padding_end for start, _ in requests))
            count = len(requests)
            fetcher.extract_member("KernelCache", expected_sha256=pin)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                fetcher.extract_member("KernelCache", expected_sha256="0" * 64)
            self.assertEqual(len(requests), count)
            cached.write_bytes(bytes(len(data)))
            self.assertEqual(fetcher.extract_member("KernelCache").read_bytes(), data)
            target = self.base / "disk"
            target.write_bytes(b"prefix")
            digest = hashlib.sha256(files["OS"]).hexdigest()
            tracemalloc.start()
            try:
                fetcher.extract_to_file_or_window("OS", target, offset=6, expected_sha256=digest)
                self.assertLess(tracemalloc.get_traced_memory()[1], 64 << 20)
            finally:
                tracemalloc.stop()
            with target.open("rb") as stream:
                self.assertEqual(stream.read(6), b"prefix")
                self.assertEqual(hashlib.file_digest(stream, "sha256").hexdigest(), digest)
            self.assertLess(fetcher.stats["bytes_fetched"], len(files["OS"]) + (1 << 16))
            self.assertTrue(all(start >= padding_end for start, _ in requests))
        with apple.IpswFetcher(path, cache_dir=self.base) as local:
            before = apple.file_sha256(target)
            with self.assertRaises(ValueError):
                local.extract_to_file_or_window("App", target, expected_sha256="0" * 64)
            self.assertEqual(before, apple.file_sha256(target))
            self.assertFalse(list(self.base.glob("*.partial")))
            raw = apple.decode_kernelcache(data, self.base / "raw")
            self.assertEqual(raw.read_bytes(), apple.unwrap_im4p(data))

    def test_bad_range_responses(self):
        path = self.base / "remote"
        path.write_bytes(bytes(100))
        for reason in ("status", "range", "length"):
            with self.subTest(reason=reason), serve(path, reason) as (url, _), apple.RangeFile(url) as stream:
                with self.assertRaises(ValueError):
                    stream.read(1)

    def test_aea_subprocess_isolation(self):
        path = self.base / "input.aea"
        path.write_bytes(struct.pack("<4sII", b"AEA1", 1, 0))
        cli = apple.TOOLS / "apple_aea.py"
        result = subprocess.run([sys.executable, str(cli), "inspect", path], check=True, capture_output=True)
        self.assertIn(b'"profile": 1', result.stdout)
        with patch.object(apple.sys, "platform", "win32"), patch.object(apple.subprocess, "run") as run:
            apple.decrypt_aea_archive(path, self.base / "out", proxy="http://localhost:3128")
            self.assertEqual(run.call_args.args[0][:2], [sys.executable, str(cli)])
            self.assertEqual(run.call_args.kwargs["env"]["HTTPS_PROXY"], "http://localhost:3128")

    def test_trustcache_four_modules(self):
        modules = [module(i) for i in (1, 2, 3)]
        dest = self.base / "bundle"
        a.merge_compacted_trustcache([im4p(m) for m in modules], ["ab" * 20, "0a" * 20, "AB" * 20], dest)
        blob = dest.read_bytes()
        count, *starts = struct.unpack_from("<5I", blob)
        self.assertEqual(count, 4)
        self.assertEqual([blob[i:j] for i, j in zip(starts, starts[1:])], modules)
        last = blob[starts[-1]:]
        self.assertEqual(len(last), 72)
        self.assertEqual(last[24:44], bytes.fromhex("0a" * 20))
        self.assertEqual(last[48:68], bytes.fromhex("ab" * 20))
        for invalid in ("1234", "ZZ" * 20, b"bad"):
            with self.assertRaises(ValueError):
                a.merge_compacted_trustcache(modules, [invalid], dest)
        self.assertEqual(dest.read_bytes(), blob)

    def test_identity(self):
        one = a.derive_device_identity("mock-alpha")
        self.assertEqual(one, a.derive_device_identity("mock-alpha"))
        two = a.derive_device_identity("mock-beta")
        self.assertTrue(all(one[k] != two[k] for k in one))
        self.assertEqual(len(one["board_serial"]), 12)
        self.assertEqual(len(one["mlb"]), 17)
        self.assertEqual(len(bytes.fromhex(one["unique_chip_id"])), 8)
        self.assertNotEqual(bytes.fromhex(one["unique_chip_id"]), bytes(8))
        self.assertEqual(uuid.UUID(one["system_uuid"]).version, 5)
        self.assertNotEqual(one["wifi_mac"], one["bt_mac"])
        for key in ("wifi_mac", "bt_mac"):
            address = bytes.fromhex(one[key].replace(":", ""))
            self.assertEqual((len(address), address[0] & 3), (6, 2))

    def test_install_upgrade_and_ram_guard(self):
        stage, boot_stage, cache, work = (self.base / name for name in ("stage", "boot_stage", "cache", "work"))
        stage.mkdir()
        boot_stage.mkdir()
        cache.mkdir()
        (stage / "mach.native").write_bytes(wifi_kernel() + make_policy_anchor())
        adt_tpl, slots = make_valid_adt_template()
        (boot_stage / "kernel.macho.adt").write_bytes(adt_tpl)
        (boot_stage / "unixnu.toml").write_bytes(BOOT_TOML)
        (boot_stage / "root-policies.bin").write_bytes(make_root_policy())
        (boot_stage / "identity-offsets.json").write_text(json.dumps(slots), encoding="utf-8")
        release = self.base / "release"
        userland = self.base / "board-userland"
        make_board_userland(userland)
        pack_release({"boot": boot_stage, "kernel": stage, "userland": userland}, release)
        for key, data in inputs().items():
            (cache / key).write_bytes(data)

        def plan(**options):
            return a.plan_assembly(release, cache, work, serial="mock-alpha", **options)

        install = plan(dry_run=True)
        self.assertEqual([w.name for w in install.windows], ["OS", "SystemOS", "App"])
        self.assertTrue(all(w.offset % 4096 == 0 for w in install.windows))
        self.assertIn("seed_data_volume", install.steps)
        events = []
        a.run_assembly(install, progress_cb=events.append)
        self.assertEqual(tuple(e["step"] for e in events), install.steps)
        self.assertFalse(work.exists())
        for target in ("/tmp/root.img", "/run/root.img"):
            with self.assertRaisesRegex(ValueError, "内存预算"):
                plan(root_device=target)
        with patch.object(a.sys, "platform", "linux"), patch.object(
                Path, "read_text", return_value=f"1 0 0:1 / {self.base.anchor} rw - tmpfs none rw"):
            with self.assertRaisesRegex(ValueError, "tmpfs"):
                a._guard_target(work)
        pins = {w.name.lower() + "_image_sha256": apple.file_sha256(w.source) for w in install.windows}
        with patch.dict(a.BOARD["root"], pins):
            disk = self.base / "root.img"
            a._stage_windows(install, disk, cache)
            with disk.open("rb") as src:
                header = src.read(4096)
                self.assertEqual(header[:8], b"SHNGROOT")
                self.assertEqual(header[-32:], hashlib.sha256(header[:-32]).digest())
                for w in install.windows:
                    src.seek(w.offset)
                    self.assertEqual(src.read(w.size), w.source.read_bytes())
        for key in apple.ROOT_COMPONENTS.values():
            (cache / key).unlink()
        with self.assertRaises(ValueError):
            plan()
        upgrade = plan(mode="upgrade")
        self.assertTrue(upgrade.preserve_previous_efi)
        self.assertNotIn("seed_data_volume", upgrade.steps)
        self.assertNotIn("stage_root_windows", upgrade.steps)
        calls = []
        result = a.run_assembly(upgrade, runner=lambda step, _: calls.append(step))
        self.assertEqual(tuple(calls), upgrade.steps)
        self.assertEqual(calls, result.completed_steps)

    def test_efi_previous(self):
        previous = self.base / "old/EFI/UniXNU"
        (previous / "PREV").mkdir(parents=True)
        (previous / "unixnu.toml").write_bytes(b"old")
        source = self.base / "file"
        source.write_bytes(b"payload")
        current = a.build_boot_fat_tree(self.base / "stage", kernel_path=source, adt_path=source,
                                        addon_path=source, trustcache_path=source, vroot_path=source,
                                        unixnu_toml_text="new", previous_efi_dir=previous.parent)
        self.assertEqual(len(list((current / "Payloads").iterdir())), 5)
        old = current.parent / "PREV/UniXNU"
        self.assertEqual((old / "unixnu.toml").read_bytes(), b"old")
        self.assertFalse((old / "PREV").exists())
        self.assertTrue((previous / "PREV").is_dir())

    def test_publication_rollback(self):
        dest = self.base / "published"
        dest.write_bytes(b"old")
        new = self.base / "candidate"
        new.write_bytes(b"new")
        second = self.base / "second"
        second.write_bytes(b"old2")
        with self.assertRaises(FileNotFoundError):
            a._publish_files([(new, dest), (self.base / "missing", second)])
        self.assertEqual(dest.read_bytes(), b"old")
        self.assertEqual(second.read_bytes(), b"old2")

    def test_upgrade_local_runner(self):
        # 用合成数据代替设备输入，并验证升级优先继承旧 ESP 已安装的既有非零 unique-chip-id。
        dirs = {name: self.base / name for name in ("boot", "kernel", "userland")}
        for folder in dirs.values():
            folder.mkdir()
        boot, userland = dirs["boot"], dirs["userland"]
        adt_tpl, slots = make_valid_adt_template()
        (boot / "kernel.macho.adt").write_bytes(adt_tpl)
        (boot / "identity-offsets.json").write_text(json.dumps(slots))
        (boot / "unixnu.toml").write_bytes(BOOT_TOML)
        (boot / "root-policies.bin").write_bytes(make_root_policy())
        (dirs["kernel"] / "mach.native").write_bytes(wifi_kernel() + make_policy_anchor())
        (userland / "addon").mkdir()
        (userland / "addon/app").write_bytes(b"app")
        make_board_userland(userland)
        release, cache, vendor = [self.base / n for n in ("release", "cache", "vendor")]
        cache.mkdir()
        vendor.mkdir()
        (vendor / "boot_a.img").write_bytes(b"stock")
        pack_release(dirs, release)
        for name, data in inputs().items():
            if name in a.BOOT_INPUTS:
                (cache / name).write_bytes(data)
        work = self.base / "work"
        work.mkdir()
        (work / "boot.fat").write_bytes(b"old")
        plan = a.plan_assembly(release, cache, work, mode="upgrade", serial="mock-alpha", firmware_dir=vendor)
        policy = make_root_policy()
        legacy_ecid = bytes.fromhex("0102030405060708")
        old_installed_adt, _ = make_valid_adt_template(chip_id_bytes=legacy_ecid)

        def native(command, **kwargs):
            if command[0] == "mkfs.fat":
                Path(command[-1]).write_bytes(b"new")
            elif command[-1] == "::/":
                efi = Path(command[-2])
                old = efi / "PREV/UniXNU/Payloads"
                self.assertEqual((old / "kernel.macho.vroot").read_bytes(), policy)
                payload = efi / "UniXNU/Payloads"
                adt = (payload / "kernel.macho.adt").read_bytes()
                nodes = {}
                self.assertEqual(a._walk_adt(adt, 0, (), nodes)[0], len(adt))
                sn_off, sn_len = nodes[()][3]["serial-number"]
                self.assertEqual(adt[sn_off:sn_off + sn_len], plan.identity["board_serial"].encode() + b"\0")
                ecid_off, ecid_len = nodes[("chosen",)][3]["unique-chip-id"]
                self.assertEqual(adt[ecid_off:ecid_off + ecid_len], legacy_ecid)
                self.assertEqual((payload / "kernel.macho.gpuaddon").read_bytes()[:8], b"NGPUADD2")
                self.assertEqual((payload / "kernel.macho.vroot").read_bytes(), policy)
            else:
                previous = Path(command[-1]) / "UniXNU/Payloads"
                previous.mkdir(parents=True)
                (previous / "kernel.macho.vroot").write_bytes(policy)
                (previous / "kernel.macho.adt").write_bytes(old_installed_adt)

        def prelink(_, stage):
            (stage / "kernel.macho").write_bytes(make_policy_anchor())

        empty_fw = self.base / "empty-fw"
        empty_fw.mkdir()
        (empty_fw / ".staged-slot.json").write_text('{"slot": "a"}', encoding="utf-8")
        with (patch.object(a, "_prelink", prelink), patch.object(a, "subprocess") as commands,
              patch.dict(a.CFG, boot_gib=0), patch("tools.boot_hook.hook_boot_image", return_value=b"hook"),
              patch.dict("os.environ", {"CAIHONG_LINUX_FW_DIR": str(empty_fw),
                                        "CAIHONG_PARTLABELS_DIR": str(self.base / "no-labels"),
                                        "CAIHONG_LIVE_FDT_PATH": str(self.base / "no-fdt")})):
            commands.run.side_effect = native
            result = a.run_assembly(plan)
        self.assertEqual(result.outputs["boot"].read_bytes(), b"new")
        self.assertEqual(result.outputs["boot_a"].read_bytes(), b"hook")
        self.assertEqual(result.outputs["boot_image"], result.outputs["boot_a"])
        self.assertEqual(set(result.outputs), {"boot", "boot_a", "boot_image"})

    def test_stamp_structured_adt_injects_identity_and_local_firmware(self):
        adt, offsets = make_valid_adt_template()
        stage = self.base / "adt-stage"
        (stage / "boot").mkdir(parents=True)
        (stage / "boot/kernel.macho.adt").write_bytes(adt)
        (stage / "boot/identity-offsets.json").write_text(json.dumps(offsets))
        cache = self.base / "adt-cache"
        cache.mkdir()
        policy = make_root_policy()
        (cache / "root-policies.bin").write_bytes(policy)
        (stage / "kernel.macho").write_bytes(make_policy_anchor())

        touch_payload = make_valid_nt36532_fw(seed=3)
        gmu_payload = make_valid_gmu_fw()
        sqe_payload = make_valid_sqe_fw()
        zap_payload = make_valid_zap_fw()
        fw_dir = self.base / "fw-dir"
        (fw_dir / "novatek").mkdir(parents=True)
        (fw_dir / "qcom/sm8650/Oneplus/caihong").mkdir(parents=True)
        (fw_dir / "novatek/odm-nt36532.bin").write_bytes(touch_payload)
        (fw_dir / "qcom/gmu_gen70900.bin").write_bytes(gmu_payload)
        (fw_dir / "qcom/gen70900_sqe.fw").write_bytes(sqe_payload)
        (fw_dir / "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn").write_bytes(zap_payload)
        (fw_dir / ".staged-slot.json").write_text('{"slot": "b"}', encoding="utf-8")

        # 模拟一台 12 GB 本机 FDT（低段 0x80000000 + 2 GiB，高段 0x880000000 + 10 GiB）
        fdt_12g = self.base / "live_12g.fdt"
        mem_reg = struct.pack(">QQQQ", 0x80000000, 0x80000000, 0x880000000, 0x280000000)
        from tests.test_boot_v2_and_device_firmware import _make_fdt
        fdt_12g.write_bytes(_make_fdt([*zap_nodes(), ("memory@80000000", {"device_type": b"memory\0", "reg": mem_reg})]))

        plan = a.AssemblyPlan(
            prebuilt_dir=self.base, apple_cache_dir=cache, work_dir=self.base,
            mode="install", identity=a.derive_device_identity("mock-gamma"),
            manifest={}, inputs={}, steps=(), windows=(), firmware_dir=None,
            root_device=self.base / "root.img", data_device=self.base / "data.img",
            boot_device=self.base / "boot.img", dry_run=False, slot="b",
            require_device_inputs=True,
        )
        with patch.dict("os.environ", {"CAIHONG_LINUX_FW_DIR": str(fw_dir),
                                       "CAIHONG_PARTLABELS_DIR": str(self.base / "no-labels"),
                                       "CAIHONG_LIVE_FDT_PATH": str(fdt_12g)}):
            a._stamp(plan, stage)

        stamped = (stage / "board.adt").read_bytes()
        nodes = {}
        self.assertEqual(a._walk_adt(stamped, 0, (), nodes)[0], len(stamped))
        root_p = nodes[()][3]
        chosen_p = nodes[("chosen",)][3]
        bt_p = nodes[("arm-io", "bluetooth")][3]
        sn_off, sn_len = root_p["serial-number"]
        self.assertEqual(stamped[sn_off:sn_off + sn_len], plan.identity["board_serial"].encode() + b"\0")
        wifi_off, wifi_len = chosen_p["mac-address-wifi0"]
        self.assertEqual(stamped[wifi_off:wifi_off + wifi_len],
                         bytes.fromhex(plan.identity["wifi_mac"].replace(":", "")))
        bt_expected = bytes.fromhex(plan.identity["bt_mac"].replace(":", ""))
        self.assertEqual(stamped[chosen_p["mac-address-bluetooth0"][0]:chosen_p["mac-address-bluetooth0"][0] + 6], bt_expected)
        self.assertEqual(stamped[bt_p["local-mac-address"][0]:bt_p["local-mac-address"][0] + 6], bt_expected)
        ecid_off, ecid_len = chosen_p["unique-chip-id"]
        self.assertEqual(stamped[ecid_off:ecid_off + ecid_len],
                         bytes.fromhex(plan.identity["unique_chip_id"]))
        win_off, _ = chosen_p["darwinboot-memory-size"]
        self.assertEqual(struct.unpack_from("<Q", stamped, win_off)[0], 0x280000000)
        for prop, expected in (
            ("opd2404-nt36532-fw", touch_payload),
            ("opd2404-a750-gmu-fw", gmu_payload),
            ("opd2404-a750-sqe-fw", sqe_payload),
            ("opd2404-a750-zap-fw", zap_payload),
        ):
            off, length = chosen_p[prop]
            self.assertEqual(stamped[off:off + length], expected)

        # 验证跨 4 GiB 边界的单个连续 12 GiB 内存段（0x80000000 起 12 GiB -> 上窗口 4..14 GiB = 10 GiB）
        fdt_single_span = self.base / "live_span.fdt"
        fdt_single_span.write_bytes(_make_fdt([*zap_nodes(),
            ("memory@80000000", {"device_type": b"memory\0", "reg": struct.pack(">QQ", 0x80000000, 0x300000000)})
        ]))
        with patch.dict("os.environ", {"CAIHONG_LINUX_FW_DIR": str(fw_dir),
                                       "CAIHONG_PARTLABELS_DIR": str(self.base / "no-labels"),
                                       "CAIHONG_LIVE_FDT_PATH": str(fdt_single_span)}):
            a._stamp(plan, stage)
        span_adt = (stage / "board.adt").read_bytes()
        span_nodes = {}
        a._walk_adt(span_adt, 0, (), span_nodes)
        self.assertEqual(struct.unpack_from("<Q", span_adt, span_nodes[("chosen",)][3]["darwinboot-memory-size"][0])[0],
                         0x280000000)

        # 真机模式缺少 /sys/firmware/fdt 时拒绝静默保留模板内存属性
        with patch.dict("os.environ", {"CAIHONG_LINUX_FW_DIR": str(fw_dir),
                                       "CAIHONG_PARTLABELS_DIR": str(self.base / "no-labels"),
                                       "CAIHONG_LIVE_FDT_PATH": str(self.base / "missing.fdt")}), \
             self.assertRaisesRegex(ValueError, "物理内存布局"):
            a._stamp(plan, stage)

        # 升级模式（root_device=None）开启 require_device_inputs 时同样强制核验必需固件
        (fw_dir / "qcom/gen70900_sqe.fw").unlink()
        upgrade_plan = a.AssemblyPlan(
            prebuilt_dir=self.base, apple_cache_dir=cache, work_dir=self.base,
            mode="upgrade", identity=a.derive_device_identity("mock-gamma"),
            manifest={}, inputs={}, steps=(), windows=(), firmware_dir=None,
            root_device=None, data_device=None, boot_device=self.base / "boot.img",
            dry_run=False, slot="b", require_device_inputs=True,
        )
        with patch.dict("os.environ", {"CAIHONG_LINUX_FW_DIR": str(fw_dir),
                                       "CAIHONG_PARTLABELS_DIR": str(self.base / "no-labels"),
                                       "CAIHONG_LIVE_FDT_PATH": str(fdt_12g)}), \
             self.assertRaisesRegex(ValueError, "opd2404-a750-sqe-fw"):
            a._stamp(upgrade_plan, stage)


if __name__ == "__main__":
    unittest.main()
