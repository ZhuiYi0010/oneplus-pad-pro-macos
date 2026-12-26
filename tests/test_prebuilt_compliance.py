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

    def test_private_github_release_fallback_and_cross_origin_auth_strip(self):
        self.pack()
        root = self.output
        seen_cdn_auth = []

        class CdnHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen_cdn_auth.append(self.headers.get("Authorization"))
                name = self.path.lstrip("/")
                data = (root / name).read_bytes()
                rng = self.headers.get("Range")
                start = int(rng[6:-1]) if rng else 0
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                self.wfile.write(data[start:])

        with LocalHTTPServer(("127.0.0.1", 0), CdnHandler) as cdn:
            cdn_thread = threading.Thread(target=cdn.serve_forever, daemon=True)
            cdn_thread.start()
            try:
                import io
                import json
                import urllib.error
                from unittest.mock import patch

                cdn_base = f"http://127.0.0.1:{cdn.server_port}"
                files = [p.SUMS_NAME, p.MANIFEST_NAME, self.archive.name]
                meta_payload = json.dumps({
                    "assets": [
                        {"name": fn, "url": f"https://api.github.com/repos/xin1104/oneplus-pad-pro-macos/releases/assets/{idx}"}
                        for idx, fn in enumerate(files, 1)
                    ]
                }).encode("utf-8")
                asset_to_name = {
                    f"https://api.github.com/repos/xin1104/oneplus-pad-pro-macos/releases/assets/{idx}": fn
                    for idx, fn in enumerate(files, 1)
                }

                real_opener = p._build_github_api_opener()

                class FakeApiOpener:
                    def open(self, req, timeout=60):
                        url = req.full_url if hasattr(req, "full_url") else req
                        if url.endswith("/releases/tags/v0.3.0"):
                            assert req.get_header("Authorization") == "Bearer secret-gh-token"
                            resp = io.BytesIO(meta_payload)
                            resp.status = 200
                            resp.headers = {}
                            return resp
                        if url in asset_to_name:
                            assert req.get_header("Authorization") == "Bearer secret-gh-token"
                            # 模拟 GitHub API 跨域 302 重定向到对象存储 CDN，验证 _StripCrossOriginAuthRedirect 剥离 Authorization
                            redirected = p._StripCrossOriginAuthRedirect().redirect_request(
                                req, None, 302, "Found", {}, f"{cdn_base}/{asset_to_name[url]}"
                            )
                            return real_opener.open(redirected, timeout=timeout)
                        raise AssertionError(f"unexpected url {url}")

                class Public404Opener:
                    def open(self, req, timeout=60):
                        url = req.full_url if hasattr(req, "full_url") else req
                        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

                import io
                import urllib.error
                from unittest.mock import patch

                cache = self.root / "gh-private-cache"
                cache.mkdir()
                (cache / (self.archive.name + ".partial")).write_bytes(self.archive.read_bytes()[:5])
                with (
                    patch("installer.apple_inputs.build_url_opener", return_value=Public404Opener()),
                    patch.object(p, "_resolve_github_token", return_value="secret-gh-token"),
                    patch.object(p, "_build_github_api_opener", return_value=FakeApiOpener()),
                ):
                    manifest = p.download_release(cache, version="0.3.0")
                self.assertEqual(manifest["version"], "0.3.0")
                p.verify_release_dir(cache)
                self.assertTrue(seen_cdn_auth)
                self.assertTrue(all(auth is None for auth in seen_cdn_auth))
            finally:
                cdn.shutdown()
                cdn_thread.join()


if __name__ == "__main__":
    unittest.main()
