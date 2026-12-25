# SPDX-License-Identifier: BSD-2-Clause-Patent
"""发布材料门禁、跨平台归档和下载。"""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
import socket
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

from installer import prebuilt as p
from tests.synthetic_fixtures import wifi_kernel


class LocalHTTPServer(ThreadingHTTPServer):
    """优先使用回环 TCP。沙箱禁止连接时，仅在测试中用内存传送原始 HTTP 报文。"""

    def __enter__(self):
        original = socket.create_connection
        server = self

        class Endpoint:
            def __init__(self, incoming=None):
                self.incoming = incoming
                self.outgoing = io.BytesIO()

            def setsockopt(self, *args):
                pass

            def close(self):
                pass

            def sendall(self, data):
                self.outgoing.write(data)

            def makefile(self, *args):
                if self.incoming is not None:
                    return self.incoming
                self.outgoing.seek(0)
                peer = Endpoint(self.outgoing)
                server.finish_request(peer, server.server_address)
                peer.outgoing.seek(0)
                return peer.outgoing

        def connect(address, *args, **kwargs):
            try:
                return original(address, *args, **kwargs)
            except PermissionError:
                if address != server.server_address:
                    raise
                return Endpoint()

        self.transport = patch.object(socket, "create_connection", connect)
        self.transport.start()
        return self

    def __exit__(self, *args):
        self.transport.stop()
        super().__exit__(*args)


class PrebuiltTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stage = self.root / "stage"
        (self.stage / "bin").mkdir(parents=True)
        self.binary = self.stage / "bin/mach.native"
        self.binary.write_bytes(wifi_kernel())
        self.output = self.root / "release"
        self.archive = self.output / p.ARCHIVE_NAMES["kernel"]

    def pack(self):
        return p.pack_release({"kernel": self.stage}, self.output, version="0.3.0")

    def test_deterministic_round_trip(self):
        manifest = self.pack()
        original = {path.name: path.read_bytes() for path in self.output.iterdir()}
        os.utime(self.binary, (100000, 100000))
        self.pack()
        self.assertEqual(original, {path.name: path.read_bytes() for path in self.output.iterdir()})
        self.assertEqual(p.verify_release_dir(self.output), manifest)
        p.extract_archive(self.archive, self.root / "out", kind="kernel")
        self.assertEqual((self.root / "out/bin/mach.native").read_bytes(), wifi_kernel())
        self.assertEqual(manifest["archives"]["kernel"]["sha256"],
                         hashlib.sha256(self.archive.read_bytes()).hexdigest())

    def test_kernel_requires_each_linked_unit(self):
        for marker in p.WIFI_KERNEL_MARKERS:
            self.binary.write_bytes(wifi_kernel().replace(marker, b""))
            with self.subTest(marker=marker), self.assertRaises(p.ComplianceError):
                self.pack()


    def test_forbidden_names_and_payloads(self):
        names = ["../escape", "/absolute", "C:/path", r"..\x", "A/./B", "A/../B", "x:stream"]
        names += ["A/" + name.upper() + "x" for name in p.FORBIDDEN_SUBSTRINGS]
        names += ["A/image" + suffix.upper() for suffix in p.FORBIDDEN_SUFFIXES]
        for name in names:
            with self.subTest(name=name), self.assertRaises(p.ComplianceError):
                p.audit_member_name(name)
        for marker in p.FORBIDDEN_KERNEL_MARKERS:
            self.binary.write_bytes(bytes((1 << 20) - 3) + marker)
            with self.subTest(marker=marker), self.assertRaises(p.ComplianceError):
                p.audit_prebuilt_tree(self.stage)
            with self.assertRaises(p.ComplianceError):
                p.pack_archive({"native": self.binary}, self.archive, kind="kernel")

    def test_unsafe_tar_rejected_before_writes(self):
        for name, kind, link in [("../escape", tarfile.REGTYPE, ""), ("a", tarfile.FIFOTYPE, ""),
                                 ("a", tarfile.CHRTYPE, ""), ("a", tarfile.SYMTYPE, "../escape"),
                                 ("a", tarfile.LNKTYPE, "ok"), ("device.json", tarfile.REGTYPE, "")]:
            with self.subTest(name=name, kind=kind):
                raw = self.root / "bad.tar"
                with tarfile.open(raw, "w") as archive:
                    archive.addfile(tarfile.TarInfo("ok"))
                    item = tarfile.TarInfo(name)
                    item.type, item.linkname = kind, link
                    archive.addfile(item)
                packed = self.root / "bad.tar.zst"
                p._zstd(raw, packed)
                with self.assertRaises(p.ComplianceError):
                    p.extract_archive(packed, self.root / "dest")
                self.assertFalse((self.root / "dest").exists())

    def test_tampering(self):
        self.pack()
        sums = self.output / p.SUMS_NAME
        previous = sums.read_bytes()
        sums.write_bytes(b"0" * 64 + previous[64:])
        with self.assertRaises(ValueError):
            p.verify_release_dir(self.output)
        sums.write_bytes(previous)
        data = self.archive.read_bytes()
        self.archive.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        with self.assertRaises(ValueError):
            p.verify_release_dir(self.output)

    def test_download_resume_skip_and_mismatch(self):
        self.pack()
        root, requests = self.output, []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                name = self.path.split("/")[-1]
                if self.path != "/v0.3.0/" + name:
                    self.send_error(404)
                    return
                data = (root / name).read_bytes()
                header = self.headers.get("Range")
                requests.append((name, header))
                start = int(header[6:-1]) if header else 0
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(data)-1}/{len(data)}")
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                self.wfile.write(data[start:])

        with LocalHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                cache = self.root / "cache"
                cache.mkdir()
                dest = cache / self.archive.name
                opts = dict(version="v0.3.0", release_base=f"http://127.0.0.1:{server.server_port}")
                (cache / (dest.name + ".partial")).write_bytes(self.archive.read_bytes()[:7])
                (cache / (p.MANIFEST_NAME + ".partial")).write_bytes((root / p.MANIFEST_NAME).read_bytes()[:9])
                p.download_release(cache, **opts)
                self.assertIn((dest.name, "bytes=7-"), requests)
                self.assertIn((p.MANIFEST_NAME, "bytes=9-"), requests)
                p.verify_release_dir(cache)
                requests.clear()
                p.download_release(cache, **opts)
                self.assertFalse([n for n, _ in requests if n != p.SUMS_NAME])
                dest.unlink()
                self.archive.write_bytes(bytes(self.archive.stat().st_size))
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    p.download_release(cache, **opts)
                self.assertFalse(dest.exists())
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
