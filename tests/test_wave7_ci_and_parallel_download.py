# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 7B 回归测试：跨平台 CI 门禁、多路 HTTP Range 并发下载器与显示下限解析。"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import tempfile
import threading
import unittest

from installer import prebuilt

ROOT = Path(__file__).resolve().parents[1]


def _start_range_server(payload: bytes, *, support_range: bool = True):
    stats = {"head": 0, "range_gets": 0, "full_gets": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_HEAD(self):
            with lock:
                stats["head"] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            if support_range:
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            rng = self.headers.get("Range")
            if support_range and rng:
                m = re.fullmatch(r"bytes=(\d+)-(\d+)", rng.strip())
                if not m:
                    self.send_response(416)
                    self.end_headers()
                    return
                start, end = int(m.group(1)), int(m.group(2))
                if start > end or end >= len(payload):
                    self.send_response(416)
                    self.end_headers()
                    return
                chunk = payload[start:end + 1]
                with lock:
                    stats["range_gets"] += 1
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            with lock:
                stats["full_gets"] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, stats


class Wave7CiAndParallelDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_parallel_range_download_success_and_progress(self):
        # 512 KiB 确定性测试载荷，分 4 块 128 KiB 并发拉取
        payload = bytes((i * 31) & 0xFF for i in range(512 << 10))
        digest = hashlib.sha256(payload).hexdigest()
        server, thread, stats = _start_range_server(payload, support_range=True)
        try:
            url = f"http://127.0.0.1:{server.server_port}/bundle.bin"
            dest = self.tmp / "bundle.bin"
            progress_events: list[tuple[str, int, int | None]] = []
            out = prebuilt.download_file_parallel(
                url,
                dest,
                digest=digest,
                size=len(payload),
                workers=4,
                chunk_bytes=128 << 10,
                min_parallel_bytes=256 << 10,
                progress_cb=lambda name, done, total: progress_events.append((name, done, total)),
            )
            self.assertEqual(out, dest)
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(stats["head"], 1)
            self.assertEqual(stats["range_gets"], 4)
            self.assertEqual(stats["full_gets"], 0)
            self.assertEqual(progress_events[-1], ("bundle.bin", len(payload), len(payload)))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_parallel_download_falls_back_to_single_stream_when_no_range(self):
        payload = b"SINGLE-STREAM-FALLBACK-" * 8192
        digest = hashlib.sha256(payload).hexdigest()
        server, thread, stats = _start_range_server(payload, support_range=False)
        try:
            url = f"http://127.0.0.1:{server.server_port}/fallback.bin"
            dest = self.tmp / "fallback.bin"
            out = prebuilt.download_file_parallel(
                url,
                dest,
                digest=digest,
                size=len(payload),
                workers=4,
                chunk_bytes=64 << 10,
                min_parallel_bytes=64 << 10,
            )
            self.assertEqual(out.read_bytes(), payload)
            self.assertEqual(stats["range_gets"], 0)
            self.assertEqual(stats["full_gets"], 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_parallel_download_rejects_sha256_mismatch_and_cleans_partial(self):
        payload = b"CORRUPT-CHECK-" * 16384
        wrong_digest = "0" * 64
        server, thread, _stats = _start_range_server(payload, support_range=True)
        try:
            url = f"http://127.0.0.1:{server.server_port}/bad.bin"
            dest = self.tmp / "bad.bin"
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                prebuilt.download_file_parallel(
                    url,
                    dest,
                    digest=wrong_digest,
                    size=len(payload),
                    workers=4,
                    chunk_bytes=64 << 10,
                    min_parallel_bytes=64 << 10,
                )
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name("bad.bin.partial").exists())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_ci_workflows_cover_pad_diag_windows_cp1252_and_release_tests(self):
        host_wf = (ROOT / ".github/workflows/host-tests.yml").read_text(encoding="utf-8")
        self.assertIn("sh -n userland/pad-companion/pad-diag.sh", host_wf)
        self.assertIn("windows-cp1252-smoke:", host_wf)
        self.assertIn("runs-on: windows-latest", host_wf)
        self.assertIn("PYTHONIOENCODING: cp1252:strict", host_wf)
        self.assertIn("tests.test_wave6_codex_r2_installer_closure", host_wf)

        rel_wf = (ROOT / ".github/workflows/build-release.yml").read_text(encoding="utf-8")
        self.assertIn("tests.test_release_and_rootfs_builder", rel_wf)
        self.assertIn("tests.test_wave1_installer_safety", rel_wf)
        self.assertIn("tests.test_wave6_codex_r2_installer_closure", rel_wf)

    def test_build_pad_display_preserves_120hz_min_hz_floor(self):
        src = (ROOT / "scripts/build_pad_display.py").read_text(encoding="utf-8")
        self.assertIn("rawMinHz>=120) ? 120u : (rawMinHz==60 ? 60u : 30u)", src)
        self.assertNotIn("opd2404_panel_auto_min_hz, __ATOMIC_RELAXED)==60 ? 60u : 30u", src)


if __name__ == "__main__":
    unittest.main()
