# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 9B 端到端测试：平板 Wi-Fi 装机接入多路 HTTP Range 并发下载、断点续传、SHA-256 校验与向导进度透传。"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from installer import prebuilt, tablet_setup, wizard_controller


def _start_release_server(files: dict[str, bytes], *, version: str = "0.6.56", support_range: bool = True):
    stats = {"head": 0, "range_gets": 0, "resume_gets": 0, "full_gets": 0}
    lock = threading.Lock()
    prefix = f"/v{version}/"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _lookup(self) -> bytes | None:
            if not self.path.startswith(prefix):
                return None
            return files.get(self.path.removeprefix(prefix))

        def do_HEAD(self):
            data = self._lookup()
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            with lock:
                stats["head"] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            if support_range:
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            data = self._lookup()
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            rng = self.headers.get("Range")
            if support_range and rng:
                m_closed = re.fullmatch(r"bytes=(\d+)-(\d+)", rng.strip())
                m_open = re.fullmatch(r"bytes=(\d+)-", rng.strip())
                if m_closed:
                    start, end = int(m_closed.group(1)), int(m_closed.group(2))
                    kind = "range_gets"
                elif m_open:
                    start, end = int(m_open.group(1)), len(data) - 1
                    kind = "resume_gets"
                else:
                    self.send_response(416)
                    self.end_headers()
                    return
                if start > end or end >= len(data):
                    self.send_response(416)
                    self.end_headers()
                    return
                chunk = data[start:end + 1]
                with lock:
                    stats[kind] += 1
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            with lock:
                stats["full_gets"] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, stats


def _make_release_files(version: str = "0.6.56") -> tuple[dict[str, bytes], dict]:
    boot = bytes((i * 17) & 0xFF for i in range(512 << 10))
    kernel = bytes((i * 29) & 0xFF for i in range(512 << 10))
    userland = bytes((i * 43) & 0xFF for i in range(256 << 10))
    boot_name = prebuilt.ARCHIVE_NAMES["boot"]
    kernel_name = prebuilt.ARCHIVE_NAMES["kernel"]
    userland_name = prebuilt.ARCHIVE_NAMES["userland"]
    archives = {
        "boot": {"filename": boot_name, "size": len(boot), "sha256": hashlib.sha256(boot).hexdigest()},
        "kernel": {"filename": kernel_name, "size": len(kernel), "sha256": hashlib.sha256(kernel).hexdigest()},
        "userland": {"filename": userland_name, "size": len(userland), "sha256": hashlib.sha256(userland).hexdigest()},
    }
    manifest = {"format": prebuilt.MANIFEST_FORMAT, "version": version, "archives": archives}
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    files = {
        prebuilt.MANIFEST_NAME: manifest_bytes,
        boot_name: boot,
        kernel_name: kernel,
        userland_name: userland,
    }
    sums_lines = [f"{hashlib.sha256(data).hexdigest()}  {name}" for name, data in sorted(files.items())]
    files[prebuilt.SUMS_NAME] = ("\n".join(sums_lines) + "\n").encode("ascii")
    return files, manifest


class Wave9ParallelWizardDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_parallel_download_and_resume_end_to_end_via_tablet_setup_and_wizard(self):
        version = "0.6.56"
        files, manifest = _make_release_files(version)
        server, thread, stats = _start_release_server(files, version=version, support_range=True)
        try:
            base_url = f"http://127.0.0.1:{server.server_port}"
            release_dir = self.tmp / "release-cache"
            release_dir.mkdir()
            # 预先写入 userland 的前半段 .partial，验证跨会话断点续传与并发分块并存
            userland_name = prebuilt.ARCHIVE_NAMES["userland"]
            resumed_seed = files[userland_name][:64 << 10]
            (release_dir / f"{userland_name}.partial").write_bytes(resumed_seed)

            clock_now = [100.0]

            def fake_clock():
                clock_now[0] += 0.5
                return clock_now[0]

            out = io.StringIO()
            ctrl = wizard_controller.WizardController(
                out,
                device_info=lambda: {"serial": "SER-W9", "model": "OPD2404", "ram_gib": 16,
                                     "total_sectors": 60_817_408, "battery_percent": 90,
                                     "charging": True, "unlocked": True, "layout": "stock",
                                     "current_slot": "a"},
                host_marker=self.tmp / "host",
                beat=Mock(),
                clock=fake_clock,
            )
            ctrl.action = "install"
            ctrl.step = -1
            ctrl.started = 0.0
            ctrl.last_frame = 0.0

            # 模拟 tablet_setup.run_wifi 调用 prebuilt.download_release(..., parallel_workers=4)
            original_download = prebuilt.download_release
            seen_workers: list[int] = []

            def wrapped_download(*args, **kwargs):
                seen_workers.append(kwargs.get("parallel_workers", 1))
                kwargs["parallel_chunk_bytes"] = 128 << 10
                kwargs["parallel_min_bytes"] = 256 << 10
                return original_download(*args, **kwargs)

            apple_dir = self.tmp / "apple"
            apple_dir.mkdir()

            class FakeRuntime:
                def __init__(self):
                    self.release = release_dir
                    self.cache = apple_dir
                    self.closed = False

                def execute(self, verb, _params):
                    return {"ok": True}

                def preflight_release_and_environment(self, **_kw):
                    return None

                def prepare_storage(self, **_kw):
                    return None

                def close(self):
                    self.closed = True

                def wrap_failure(self, exc):
                    return exc

            fake_rt = FakeRuntime()
            with (
                patch.object(tablet_setup, "kernel_option", return_value=None),
                patch.object(tablet_setup, "_wifi_ready", return_value=True),
                patch.object(tablet_setup, "connect_wifi"),
                patch.object(tablet_setup, "fetch_apple", return_value={}),
                patch.object(tablet_setup, "_stop_wifi"),
                patch.object(prebuilt, "download_release", side_effect=wrapped_download),
            ):
                tablet_setup.setup_wifi(
                    {
                        "action": "upgrade",
                        "version": version,
                        "serial": "SER-W9",
                        "confirmed": True,
                        "wifi_ssid": "LabWiFi",
                        "wifi_psk": "12345678",
                        "release_base": base_url,
                        "ipsw": "https://example.invalid/ipsw",
                    },
                    runtime=fake_rt,
                    progress=ctrl.progress,
                    connected=True,
                )

            # 验证 tablet_setup 默认传入 parallel_workers=4
            self.assertEqual(seen_workers, [4])
            # boot (512 KiB) + kernel (512 KiB) 走并发 206 Range（共 8 块），userland 走断点续传（1 次 open-range GET）
            self.assertGreaterEqual(stats["range_gets"], 8)
            self.assertEqual(stats["resume_gets"], 1)
            # 所有产物均通过 SHA-256 核验并落盘
            for name, expected in files.items():
                if name in (prebuilt.MANIFEST_NAME, prebuilt.SUMS_NAME):
                    continue
                self.assertEqual((release_dir / name).read_bytes(), expected)

            # 验证向导进度帧透传了 done_bytes / total_bytes / resumed_bytes / rate_mbps
            frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            dl_frames = [f for f in frames if f.get("screen") == "progress" and f.get("step_index") == 0]
            self.assertTrue(dl_frames)
            self.assertEqual(dl_frames[-1]["resumed_bytes"], len(resumed_seed))
            self.assertGreater(dl_frames[-1]["done_bytes"], 0)
            self.assertGreater(dl_frames[-1]["total_bytes"], 0)
            self.assertIn("rate_mbps", dl_frames[-1])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_r3_d03_pure_macos_metadata_blank_allows_upgrade_reinstall_only_for_pure_layout(self):
        from installer import layout
        stock = layout.parse_gpt(*layout.build_synthetic_gpt(), 60_817_408)
        pure_v2 = layout.plan_layout(stock, pure_macos=True).gpt
        dual_v2 = layout.plan_layout(stock, android_gib=64).gpt
        info = {
            "serial": "SER-D03", "model": "OPD2404", "soc": "SM8650", "ram_gib": 16,
            "total_sectors": stock.total_sectors, "battery_percent": 90, "charging": True,
            "unlocked": True, "current_slot": "a", "layout": "installed_v2",
            "ota_snapshot_pending": False, "ota_snapshot_unknown": True,
            "ota_unknown_reason": "metadata_blank",
        }
        # 纯 macOS 布局允许在 metadata_blank 下升级和重装
        self.assertEqual(tablet_setup.checked_layout(info, pure_v2, "upgrade"), pure_v2)
        self.assertEqual(tablet_setup.checked_layout(info, pure_v2, "reinstall"), pure_v2)
        # 普通双系统布局仍拒绝 metadata_blank 升级/重装
        with self.assertRaises(ValueError):
            tablet_setup.checked_layout(info, dual_v2, "upgrade")
        with self.assertRaises(ValueError):
            tablet_setup.checked_layout(info, dual_v2, "reinstall")

        # 触控向导 welcome 与 select_action 对纯 macOS 布局放行 upgrade / reinstall，对普通双系统仍阻断
        out_pure = io.StringIO()
        ctrl_pure = wizard_controller.WizardController(
            out_pure,
            device_info=lambda: dict(info, android_gib=layout.MIN_PURE_MACOS_ANDROID_GIB, macos_gib=195, pure_macos_layout=True),
            host_marker=self.tmp / "h1", beat=Mock(),
            runner=lambda *_a, **_kw: __import__("types").SimpleNamespace(stdout=""),
        )
        ctrl_pure.handle({"event": "ready"})
        w_pure = json.loads(out_pure.getvalue().splitlines()[-1])
        self.assertEqual((w_pure["can_upgrade"], w_pure["can_reinstall"]), (1, 1))
        ctrl_pure.handle({"event": "select_action", "action": "upgrade"})
        self.assertEqual(json.loads(out_pure.getvalue().splitlines()[-1])["screen"], "network")
        ctrl_pure.handle({"event": "back"})
        ctrl_pure.handle({"event": "select_action", "action": "reinstall"})
        self.assertEqual(json.loads(out_pure.getvalue().splitlines()[-1])["screen"], "network")

        out_dual = io.StringIO()
        ctrl_dual = wizard_controller.WizardController(
            out_dual,
            device_info=lambda: dict(info, android_gib=64, macos_gib=135),
            host_marker=self.tmp / "h2", beat=Mock(),
            runner=lambda *_a, **_kw: __import__("types").SimpleNamespace(stdout=""),
        )
        ctrl_dual.handle({"event": "ready"})
        w_dual = json.loads(out_dual.getvalue().splitlines()[-1])
        self.assertEqual((w_dual["can_upgrade"], w_dual["can_reinstall"]), (0, 0))
        with patch.object(tablet_setup, "disk_lock_status", return_value="readonly"):
            ctrl_dual.handle({"event": "select_action", "action": "upgrade"})
            self.assertEqual(json.loads(out_dual.getvalue().splitlines()[-1])["code"], "ota_snapshot")

        # 写前预检 _unlock：纯 macOS 布局允许 metadata_blank 升级/重装，普通双系统仍拒绝
        for action in ("upgrade", "reinstall"):
            rt_pure = tablet_setup.TabletRuntime()
            rt_pure.action = action
            rt_pure.slot = "a"
            rt_pure.before = pure_v2
            rt_pure.device = dict(info)
            rt_pure.initial_gpt = (pure_v2.primary, pure_v2.backup)
            rt_pure.writable = True
            rt_pure.metadata_erased = False
            rt_pure.disk = Mock()
            rt_pure.disk.read_gpt.return_value = rt_pure.initial_gpt
            with patch.object(rt_pure, "info", return_value=dict(info)):
                rt_pure._unlock()

            rt_dual = tablet_setup.TabletRuntime()
            rt_dual.action = action
            rt_dual.slot = "a"
            rt_dual.before = dual_v2
            rt_dual.device = dict(info)
            rt_dual.initial_gpt = (dual_v2.primary, dual_v2.backup)
            rt_dual.writable = True
            rt_dual.metadata_erased = False
            rt_dual.disk = Mock()
            rt_dual.disk.read_gpt.return_value = rt_dual.initial_gpt
            with patch.object(rt_dual, "info", return_value=dict(info)):
                with self.assertRaises(ValueError):
                    rt_dual._unlock()

    def test_r3_d04_install_pending_allows_wizard_probe_and_keeps_lock_on_failed_repair(self):
        from installer import boot_slot
        run_dir = self.tmp / "run-d04"
        run_dir.mkdir()
        boot_slot.set_install_pending("action=install slot=a", root=run_dir)
        out = io.StringIO()
        info = {
            "serial": "SER-D04", "model": "OPD2404", "ram_gib": 16,
            "total_sectors": 60_817_408, "battery_percent": 90, "charging": True,
            "unlocked": True, "layout": "install_pending", "current_slot": "a",
        }
        ctrl = wizard_controller.WizardController(
            out, device_info=lambda: info, host_marker=self.tmp / "h-d04", beat=Mock(),
        )
        with (
            patch.object(tablet_setup, "RUN", run_dir),
            patch.object(boot_slot, "HOLD_PATH", run_dir / "installer-hold"),
        ):
            ctrl.handle({"event": "ready"})
            welcome = json.loads(out.getvalue().splitlines()[-1])
            self.assertEqual(welcome["screen"], "welcome")
            self.assertEqual(welcome["layout"], "install_pending")

            # recover_install_gpt 失败时不得在 finally 误清 install-pending
            fake_disk = Mock()
            fake_disk.query.return_value = {"serial": "SER-D04", "current_slot": "a"}
            fake_disk.read_gpt.return_value = (b"p", b"b")
            record = {"serial": "SER-D04", "slot": "a"}
            with (
                patch.object(tablet_setup, "LocalDisk", return_value=fake_disk),
                patch.object(tablet_setup, "_run", side_effect=["1", "", "", "1"]),
                patch.object(tablet_setup, "read_interrupted_install", return_value=(Mock(), Mock(), record)),
                patch.object(tablet_setup.executor, "_preflight"),
                patch.object(tablet_setup.executor, "_apply", side_effect=RuntimeError("gpt write failed")),
            ):
                with self.assertRaisesRegex(RuntimeError, "gpt write failed"):
                    tablet_setup.recover_install_gpt(record)
            self.assertTrue(boot_slot.has_install_pending(root=run_dir))

    def test_r3_d05_tablet_server_uend_timeout_covers_20s_window(self):
        from installer import tablet_server
        seen_timeouts: list[float] = []
        payload = b"D05-END-WINDOW"
        digest = hashlib.sha256(payload).hexdigest()
        crc = __import__("zlib").crc32(payload) & 0xFFFFFFFF
        raw = f"U 0 R {len(payload)} {len(payload)} {crc:08x}\n".encode("ascii") + payload + b"UEND 1\n"
        reader = io.BytesIO(raw)
        orig_read_line = tablet_server._read_line_with_timeout

        def spy_read_line(r, *, max_len=256, timeout=tablet_server.RECEIVE_IDLE_TIMEOUT):
            seen_timeouts.append(timeout)
            return orig_read_line(r, max_len=max_len, timeout=timeout)

        with patch.object(tablet_server, "_read_line_with_timeout", side_effect=spy_read_line):
            dest = self.tmp / "d05.bin"
            tablet_server.receive(reader, dest, len(payload), digest, flow_window=4096, idle_timeout=60.0)
        self.assertEqual(dest.read_bytes(), payload)
        self.assertGreaterEqual(seen_timeouts[-1], 20.0)


if __name__ == "__main__":
    unittest.main()
