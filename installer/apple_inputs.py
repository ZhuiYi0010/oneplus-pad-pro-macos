# SPDX-License-Identifier: BSD-2-Clause-Patent
# Copyright (c) 2026, UniXNU contributors. All rights reserved.
"""按需读取本地或远端 IPSW。基于 UniXNU/scripts/unixnu/ipsw.py 改编。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import timezone
import email.utils
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from . import _toml as tomllib
from .state import file_sha256, save_json

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
CHUNK = 8 << 20
PREFETCH_BUDGET = 32 << 20
PREFETCH_BLOCK_LARGE = 2 << 20
MAX_RAM_STAGING_MIB = 512
ROOT_COMPONENTS = {"OS": "OS", "SystemOS": "Cryptex1,SystemOS", "App": "Cryptex1,AppOS"}
_NET_UTC_LOCK = threading.Lock()
_NET_UTC_ANCHOR: tuple[float, float] | None = None


def record_http_date_header(date_value: str | None) -> None:
    """从可信 HTTPS/HTTP 响应头记录最新服务器 UTC 与单调时钟锚点。"""
    global _NET_UTC_ANCHOR
    if not date_value:
        return
    try:
        dt = email.utils.parsedate_to_datetime(date_value)
    except (TypeError, ValueError):
        return
    if dt is None:
        return
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    epoch = dt.timestamp()
    if epoch >= 1735689600:
        with _NET_UTC_LOCK:
            _NET_UTC_ANCHOR = (epoch, time.monotonic())


def latest_network_utc() -> int | None:
    """按最近一次网络响应 Date 头与单调时钟推算当前时刻的精确 UTC 秒数。"""
    with _NET_UTC_LOCK:
        anchor = _NET_UTC_ANCHOR
    if anchor is None:
        return None
    base_epoch, base_mono = anchor
    elapsed = max(0.0, time.monotonic() - base_mono)
    return int(base_epoch + elapsed)


def _guard_target(path):
    # 块设备节点通常位于 devtmpfs，数据实际写到设备。
    path = Path(path)
    resolved = path.resolve()
    if resolved.is_block_device():
        return
    for candidate in (path.absolute(), resolved):
        if len(candidate.parts) > 1 and candidate.parts[1].lower() in ("tmp", "run"):
            raise ValueError(f"禁止将根窗口暂存到 /tmp 或 /run，内存预算 {MAX_RAM_STAGING_MIB} MiB")
    if sys.platform.startswith("linux"):
        mounts = {}
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            before, after = line.split(" - ", 1)
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), before.split()[4]))
            if resolved.is_relative_to(mount):
                mounts[mount] = after.split()[0]
        if not mounts or mounts[max(mounts, key=lambda p: len(p.parts))] in ("tmpfs", "ramfs"):
            raise ValueError("禁止将根窗口写到 tmpfs 或 ramfs")


class _NoHttpsDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """强制拒绝 HTTPS 到 HTTP 的重定向降级以及非 HTTP(S) 协议跳转。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_scheme = urllib.parse.urlsplit(req.full_url).scheme.lower()
        new_scheme = urllib.parse.urlsplit(newurl).scheme.lower()
        if new_scheme not in ("http", "https"):
            raise ValueError(f"拒绝重定向至不支持的协议: {newurl}")
        if old_scheme == "https" and new_scheme != "https":
            raise ValueError(f"拒绝从 HTTPS 重定向降级到 {new_scheme.upper()}: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_url_opener(proxy=None):
    if proxy == "direct" or proxy == "":
        # 强制直连：空字典阻止 urllib 自动回退读取环境变量或系统代理
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoHttpsDowngradeRedirect())
    proxies = {"http": proxy, "https": proxy} if proxy else None
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoHttpsDowngradeRedirect())


class RangeFile(io.RawIOBase):
    """只预取当前成员的压缩数据，目录和局部头精确按需读取；直连场景复用 HTTP/1.1 Keep-Alive。"""

    def __init__(self, url, block=256 << 10, retries=6, *, proxy=None, stats=None, timeout=60):
        super().__init__()
        if not 0 < block <= CHUNK or retries < 1:
            raise ValueError("范围块大小或重试次数无效")
        self.url, self.block, self.retries = url, block, retries
        self.proxy = proxy
        self.position = 0
        self.progress = None
        self.opener = build_url_opener(proxy)
        self.stats = {} if stats is None else stats
        self.stats.setdefault("requests", 0)
        self.stats.setdefault("bytes_fetched", 0)
        self._lock = threading.Lock()
        self.timeout = timeout
        self._window = None
        parsed = urllib.parse.urlsplit(url)
        self._use_keepalive = not proxy and parsed.scheme in ("http", "https") and bool(parsed.hostname)
        self._ssl_ctx = ssl.create_default_context()
        self._local = threading.local()
        self._conns = []
        self.size = self._request()

    def _drop_conn(self):
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        self._local.conn_key = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def _get_conn(self, scheme, host, port):
        key = (scheme, host, port)
        conn = getattr(self._local, "conn", None)
        if conn is not None and getattr(self._local, "conn_key", None) == key:
            return conn, True
        self._drop_conn()
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self._ssl_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        self._local.conn = conn
        self._local.conn_key = key
        with self._lock:
            self._conns.append(conn)
        return conn, False

    def _request_keepalive(self, method, headers, start=None, end=None, expected=None):
        current_url = self.url
        for _ in range(6):
            parsed = urllib.parse.urlsplit(current_url)
            scheme = parsed.scheme
            host = parsed.hostname
            port = parsed.port or (443 if scheme == "https" else 80)
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            req_headers = {"Host": parsed.netloc, "Connection": "keep-alive", **headers}
            for _reconnect in range(2):
                conn, reused = self._get_conn(scheme, host, port)
                try:
                    conn.request(method, target, headers=req_headers)
                    response = conn.getresponse()
                    status = response.status
                    resp_headers = response.headers
                    if status in (301, 302, 303, 307, 308):
                        response.read()
                        if response.version < 11 or resp_headers.get("Connection", "").lower() == "close":
                            self._drop_conn()
                        break
                    if status >= 400:
                        response.read()
                        if response.version < 11 or resp_headers.get("Connection", "").lower() == "close":
                            self._drop_conn()
                        raise urllib.error.HTTPError(current_url, status, "", resp_headers, None)
                    # 先校验响应头再读取响应体，避免异常响应体阻塞或误抛 IncompleteRead。
                    length = resp_headers.get("Content-Length", "")
                    if not length.isdecimal() or resp_headers.get("Content-Encoding", "identity") != "identity":
                        self._drop_conn()
                        raise ValueError("IPSW 长度或编码无效")
                    if start is None:
                        if status != 200 or int(length) <= 0:
                            self._drop_conn()
                            raise ValueError("无效的 IPSW HEAD 响应")
                        body = b""
                    else:
                        if (status != 206 or resp_headers.get("Content-Range")
                                != f"bytes {start}-{end}/{self.size}" or int(length) != expected):
                            self._drop_conn()
                            raise ValueError("IPSW 必须返回精确的 HTTP 206、Content-Range 和 Content-Length")
                        body = response.read(expected)
                    if response.version < 11 or resp_headers.get("Connection", "").lower() == "close":
                        self._drop_conn()
                    record_http_date_header(resp_headers.get("Date"))
                    return status, resp_headers, body
                except (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                        http.client.BadStatusLine, ConnectionResetError, BrokenPipeError):
                    self._drop_conn()
                    if reused and _reconnect == 0:
                        continue
                    raise
                except urllib.error.HTTPError:
                    raise
                except BaseException:
                    self._drop_conn()
                    raise
            location = resp_headers.get("Location")
            if not location:
                raise urllib.error.HTTPError(current_url, status, "Redirect without Location", resp_headers, None)
            next_url = urllib.parse.urljoin(current_url, location)
            next_scheme = urllib.parse.urlsplit(next_url).scheme.lower()
            if next_scheme not in ("http", "https"):
                raise ValueError(f"拒绝重定向至不支持的协议: {next_url}")
            if scheme.lower() == "https" and next_scheme != "https":
                raise ValueError(f"拒绝从 HTTPS 重定向降级到 {next_scheme.upper()}: {next_url}")
            current_url = next_url
        raise OSError("IPSW 重定向次数过多")

    def close(self):
        with self._lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass
        super().close()

    def _request(self, start=None, end=None):
        headers = {"Accept-Encoding": "identity"}
        if start is not None:
            headers["Range"] = f"bytes={start}-{end}"
        method = "HEAD" if start is None else "GET"
        expected = None if start is None else end - start + 1
        for attempt in range(self.retries):
            with self._lock:
                self.stats["requests"] += 1
            try:
                if self._use_keepalive:
                    status, resp_headers, data = self._request_keepalive(method, headers, start, end, expected)
                else:
                    req = urllib.request.Request(self.url, headers=headers, method=method)
                    with self.opener.open(req, timeout=self.timeout) as response:
                        status = response.status
                        resp_headers = response.headers
                        length = resp_headers.get("Content-Length", "")
                        if not length.isdecimal() or resp_headers.get("Content-Encoding", "identity") != "identity":
                            raise ValueError("IPSW 长度或编码无效")
                        if start is None:
                            if status != 200 or int(length) <= 0:
                                raise ValueError("无效的 IPSW HEAD 响应")
                            data = b""
                        else:
                            if (status != 206 or resp_headers.get("Content-Range")
                                    != f"bytes {start}-{end}/{self.size}" or int(length) != expected):
                                raise ValueError("IPSW 必须返回精确的 HTTP 206、Content-Range 和 Content-Length")
                            data = response.read(expected)
                        record_http_date_header(resp_headers.get("Date"))
                if start is None:
                    return int(resp_headers.get("Content-Length", "0"))
                with self._lock:
                    self.stats["bytes_fetched"] += len(data)
                if len(data) != expected:
                    raise OSError("IPSW 范围响应截断")
                return data
            except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                    if exc.code not in (408, 425, 429) and not 500 <= exc.code < 600:
                        raise
                if attempt + 1 == self.retries:
                    raise
                time.sleep(min(8.0, 0.5 * (2 ** attempt)))

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        if self.closed or whence not in (0, 1, 2):
            raise ValueError("无效的定位请求")
        pos = (0, self.position, self.size)[whence] + offset
        if pos < 0:
            raise OSError("IPSW 偏移为负数")
        self.position = pos
        return pos

    @contextmanager
    def prefetch(self, start, length, workers=16):
        if (not 1 <= workers <= 64 or start < 0 or length < 0 or start + length > self.size
                or self._window is not None):
            raise ValueError("IPSW 预取范围无效")
        pblock = (min(PREFETCH_BLOCK_LARGE, max(self.block, PREFETCH_BUDGET // max(1, workers)))
                  if length >= (4 << 20) else self.block)
        workers = min(workers, max(1, PREFETCH_BUDGET // pblock))
        stop = start + length
        pending = {}
        with ThreadPoolExecutor(workers) as pool:
            def schedule(at):
                if at < stop:
                    pending[at] = pool.submit(self._request, at, min(at + pblock, stop) - 1)

            for i in range(workers):
                schedule(start + i * pblock)
            self._window = (start, stop, workers, pblock, pending, schedule)
            try:
                yield workers
            finally:
                self._window = None
                for future in pending.values():
                    future.cancel()

    def readinto(self, buffer):
        if self.closed:
            raise ValueError("IPSW 已关闭")
        view = memoryview(buffer).cast("B")
        want = min(len(view), self.size - self.position)
        done = 0
        while done < want:
            pos = self.position
            count = min(self.block, want - done)
            if self._window and self._window[0] <= pos < self._window[1]:
                start, stop, workers, pblock, pending, schedule = self._window
                inside = (pos - start) % pblock
                at = pos - inside
                count = min(pblock - inside, want - done, stop - pos)
                if at in pending:
                    data = pending[at].result()
                    view[done:done + count] = memoryview(data)[inside:inside + count]
                    if inside + count == len(data):
                        del pending[at]
                        schedule(at + workers * pblock)
                else:
                    view[done:done + count] = self._request(pos, pos + count - 1)
            else:
                view[done:done + count] = self._request(pos, pos + count - 1)
            done += count
            self.position += count
            if self.progress and self._window and self._window[0] <= pos < self._window[1]:
                self.progress(self.position - self._window[0])
        return done


@dataclass(frozen=True)
class BoardIpswConfig:
    product: str = "Mac17,11"
    version: str = "27.3"
    build: str = "26C62"
    device_class: str = "k114cap"
    chip_id: int = 24656
    board_id: int = 4
    url: str = ""
    sha256: dict = field(default_factory=dict)
    root: dict = field(default_factory=dict)
    prelink: dict = field(default_factory=dict)

    @classmethod
    def load(cls, board_toml=None):
        with Path(board_toml or ROOT / "board.toml").open("rb") as source:
            board = tomllib.load(source)
        ipsw = board.get("ipsw", {})
        fields = ("product", "version", "build", "device_class", "chip_id", "board_id", "url", "sha256")
        return cls(**{k: ipsw[k] for k in fields if k in ipsw}, root=board.get("root", {}),
                   prelink=board.get("kernel", {}).get("prelink", {}))


def _check_digest(actual, expected):
    if expected is not None and actual != expected.lower():
        raise ValueError(f"SHA-256 不匹配，实际为 {actual}")


@contextmanager
def _publish(path):
    """新文件与目标在同一文件系统上，失败时保留已有版本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".partial", delete=False) as tmp:
        partial = Path(tmp.name)
    try:
        yield partial
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def _copy(source, out, expected, size):
    if size < 0:
        raise ValueError("声明字节上限无效")
    digest = hashlib.sha256()
    remaining = size
    while remaining > 0:
        block = source.read(min(CHUNK, remaining))
        if not block:
            break
        if len(block) > remaining:
            block = block[:remaining]
        digest.update(block)
        out.write(block)
        remaining -= len(block)
        del block
    if remaining != 0:
        raise ValueError("IPSW 成员截断")
    if source.read(1):
        raise ValueError("IPSW 成员超出声明长度")
    _check_digest(digest.hexdigest(), expected)
    return digest.hexdigest()


class IpswFetcher:
    def __init__(self, spec=None, *, board_toml=None, cache_dir, proxy=None, jobs=16):
        self.config = BoardIpswConfig.load(board_toml)
        self.spec = str(spec or self.config.url)
        if not self.spec or not 1 <= jobs <= 64:
            raise ValueError("需要 IPSW 路径或网址，并发数范围为 1..64")
        self.remote = self.spec.startswith(("http://", "https://"))
        self.cache_dir = Path(cache_dir)
        self.jobs, self.proxy = jobs, proxy
        self.stats = {"requests": 0, "bytes_fetched": 0}
        self.stream = (RangeFile(self.spec, proxy=proxy, stats=self.stats) if self.remote
                       else Path(self.spec).expanduser().open("rb"))
        try:
            self.zip = zipfile.ZipFile(self.stream)
            if self.zip.getinfo("BuildManifest.plist").file_size > 128 << 20:
                raise ValueError("BuildManifest 过大")
            self.manifest = plistlib.loads(self.zip.read("BuildManifest.plist"))
            self.identity = self._identity()
        except BaseException:
            self.close()
            raise

    def close(self):
        if hasattr(self, "zip"):
            self.zip.close()
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _identity(self):
        c, manifest = self.config, self.manifest
        if (manifest.get("ProductVersion") != c.version or manifest.get("ProductBuildVersion") != c.build
                or c.product not in manifest.get("SupportedProductTypes", [])):
            raise ValueError("IPSW 产品、版本或构建号与板级配置不符")
        for entry in manifest["BuildIdentities"]:
            info = entry["Info"]
            if info.get("DeviceClass") != c.device_class or info.get("RestoreBehavior") != "Erase":
                continue
            chip, board = entry["ApChipID"], entry["ApBoardID"]
            if ((int(chip, 16) if isinstance(chip, str) else chip) == c.chip_id
                    and (int(board, 16) if isinstance(board, str) else board) == c.board_id):
                return entry
        raise ValueError("IPSW 缺少匹配的 Erase 身份")

    def member(self, component):
        try:
            return self.identity["Manifest"][ROOT_COMPONENTS.get(component, component)]["Info"]["Path"]
        except KeyError:
            raise ValueError(f"IPSW 缺少 {component}") from None

    @contextmanager
    def _source(self, info):
        with self.zip.open(info) as stream:
            window = (self.stream.prefetch(self.stream.tell(), info.compress_size, self.jobs)
                      if self.remote else nullcontext())
            with window:
                yield stream

    def extract_member(self, component, *, expected_sha256=None, progress_cb=None):
        name = self.member(component)
        info = self.zip.getinfo(name)
        filename = name.rsplit("/", 1)[-1]
        if not filename or filename.endswith((".", " ")) or "\\" in filename or ":" in filename:
            raise ValueError("IPSW 成员文件名无效")
        dest = self.cache_dir / filename
        if info.file_size > MAX_RAM_STAGING_MIB << 20:
            _guard_target(dest)
        record = dest.with_name(filename + ".json")
        pin = self.config.sha256.get(filename)
        if pin and expected_sha256 is not None:
            _check_digest(pin.lower(), expected_sha256)
        expected = pin or expected_sha256
        provenance = dict(component=component, member=name, size=info.file_size,
                          crc32=info.CRC, build=self.config.build)
        if dest.is_file() and not dest.is_symlink() and dest.stat().st_size == info.file_size:
            try:
                saved = json.loads(record.read_bytes())
            except (OSError, ValueError):
                saved = {}
            if all(saved.get(k) == v for k, v in provenance.items()):
                actual = file_sha256(dest)
                if actual == saved.get("sha256"):
                    _check_digest(actual, expected)
                    if progress_cb:
                        progress_cb(info.file_size, info.file_size)
                    return dest
        total = max(info.compress_size, 1)
        prev_progress = getattr(self.stream, "progress", None)
        if progress_cb and self.remote and hasattr(self.stream, "progress"):
            self.stream.progress = lambda done: progress_cb(min(done, total), total)
        try:
            for attempt in range(3):
                try:
                    with _publish(dest) as partial:
                        with self._source(info) as source, partial.open("wb") as out:
                            digest = _copy(source, out, expected, info.file_size)
                    save_json(record, dict(provenance, sha256=digest))
                    if progress_cb:
                        progress_cb(total, total)
                    return dest
                except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError, urllib.error.URLError) as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                        if exc.code not in (408, 425, 429) and not 500 <= exc.code < 600:
                            raise
                    elif isinstance(exc, OSError) and not isinstance(exc, (TimeoutError, ConnectionError, ssl.SSLError)):
                        import errno as _errno
                        if exc.errno in (_errno.ENOSPC, _errno.EDQUOT, _errno.EROFS, _errno.EACCES, _errno.EPERM, _errno.EISDIR, _errno.EIO, _errno.EFBIG, _errno.ENAMETOOLONG):
                            raise
                    if not self.remote or attempt == 2:
                        raise
                    time.sleep(1.0 * (2 ** attempt))
        finally:
            if progress_cb and self.remote and hasattr(self.stream, "progress"):
                self.stream.progress = prev_progress

    def extract_to_file_or_window(self, component, target_path, *, offset=0, expected_sha256=None,
                                  decrypt_aea=True, key_file=None):
        """独立文件原子替换，非零偏移或块设备按窗口就地写入。"""
        info = self.zip.getinfo(self.member(component))
        target = Path(target_path)
        if offset < 0 or (target.is_symlink() and not target.is_block_device()):
            raise ValueError("目标偏移或路径无效")
        encrypted = decrypt_aea and info.filename.lower().endswith(".aea")
        if info.file_size > MAX_RAM_STAGING_MIB << 20 or encrypted:
            _guard_target(target)
        pin = self.config.sha256.get(info.filename.rsplit("/", 1)[-1])
        if not encrypted and pin and expected_sha256:
            _check_digest(pin.lower(), expected_sha256)
        window = offset != 0 or target.is_block_device()
        target.parent.mkdir(parents=True, exist_ok=True)
        with nullcontext(target) if window else _publish(target) as path:
            with path.open("r+b" if path.exists() else "w+b") as out:
                out.seek(offset)
                with self._source(info) as source:
                    if encrypted:
                        _decrypt_stream(source, out, info.file_size, pin, expected_sha256, self.proxy, key_file)
                    else:
                        _copy(source, out, pin or expected_sha256, info.file_size)
                out.flush()
                os.fsync(out.fileno())
        return target


def _der(data, at, limit):
    if at + 2 > limit:
        raise ValueError("DER 头被截断")
    tag, size = data[at:at + 2]
    at += 2
    if size & 128:
        count = size & 127
        if not 1 <= count <= 8 or at + count > limit:
            raise ValueError("DER 长度无效")
        size = int.from_bytes(data[at:at + count], "big")
        at += count
    if at + size > limit:
        raise ValueError("DER 内容越界")
    return tag, at, at + size


def unwrap_im4p(data):
    tag, at, end = _der(data, 0, len(data))
    if tag != 0x30 or end != len(data):
        raise ValueError("IM4P 外层无效")
    for index in range(4):
        tag, start, at = _der(data, at, end)
        if (index == 0 and data[start:at] != b"IM4P") or (index == 3 and tag != 4):
            raise ValueError("IM4P 载荷无效")
    return data[start:at]


def decode_kernelcache(im4p_bytes, output_path, *, expected_sha256=None, lzfse_bin=None):
    payload = unwrap_im4p(im4p_bytes)
    dest = Path(output_path)
    macho, fat = b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"
    with _publish(dest) as partial, tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        packed, raw = Path(tmp) / "kernel.lzfse", Path(tmp) / "kernel.fat"
        if payload.startswith((macho, fat)):
            raw.write_bytes(payload)
        else:
            packed.write_bytes(payload)
            cmd = [lzfse_bin or "lzfse", "-decode"]
            if not lzfse_bin and sys.platform == "darwin":
                cmd = ["/usr/bin/compression_tool", "-decode", "-a", "lzfse"]
            subprocess.run([*cmd, "-i", packed, "-o", raw], check=True)
        del payload
        with raw.open("rb") as src, partial.open("wb") as out:
            size = raw.stat().st_size
            offset = 0
            if src.read(4) == fat:
                count = int.from_bytes(src.read(4), "big")
                if not 0 < count <= 128 or 8 + 20 * count > size:
                    raise ValueError("内核 FAT 头无效")
                slices = [struct.unpack(">5I", src.read(20)) for _ in range(count)]
                arm = [item for item in slices if item[0] == 0x0100000C]
                if len(arm) != 1 or arm[0][2] + arm[0][3] > size:
                    raise ValueError("内核 FAT 缺少唯一有效的 arm64 切片")
                _, _, offset, size, _ = arm[0]
            src.seek(offset)
            if size < 4 or src.read(4) != macho:
                raise ValueError("内核不是 64 位 Mach-O")
            src.seek(offset)
            while size:
                block = src.read(min(size, CHUNK))
                if not block:
                    raise ValueError("内核切片截断")
                out.write(block)
                size -= len(block)
        _check_digest(file_sha256(partial), expected_sha256)
    return dest


def _proxy_env(proxy):
    env = os.environ.copy()
    if proxy:
        for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            env[name] = proxy
    return env


def _decrypt_stream(source, out, size, pin, expected, proxy, key_file=None):
    # stdin 管道提供背压，明文从子进程直接写入已定位的磁盘描述符。
    args = ["decrypt", "-", "-o", "-", "--input-size", str(size)]
    if key_file is not None:
        args.extend(["--key-file", str(key_file)])
    if expected is not None:
        args.extend(["--expected-sha256", expected])
    with ThreadPoolExecutor(1) as pool:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as pipe, os.fdopen(write_fd, "wb") as writer:
            def consume():
                with pipe:
                    subprocess.run([sys.executable, str(TOOLS / "apple_aea.py"), *args],
                                   stdin=pipe, stdout=out, env=_proxy_env(proxy), check=True)
            job = pool.submit(consume)
            try:
                with writer:
                    _copy(source, writer, pin, size)
            finally:
                job.result()


def decrypt_aea_archive(aea_path, output_path, *, proxy=None):
    source, dest = Path(aea_path), Path(output_path)
    if source.stat().st_size > MAX_RAM_STAGING_MIB << 20:
        _guard_target(dest)
    env = _proxy_env(proxy)
    with _publish(dest) as partial:
        if sys.platform == "darwin" and Path("/usr/bin/aea").exists() and shutil.which("ipsw"):
            result = subprocess.run(["ipsw", "fw", "aea", "--key", str(source)], env=env,
                                    capture_output=True, text=True, check=True)
            keys = [s.strip() for s in result.stdout.splitlines() if s.strip().startswith("base64:")]
            if len(keys) != 1:
                raise ValueError("ipsw 没有返回唯一的 AEA 密钥")
            partial.unlink()
            result = subprocess.run(["/usr/bin/aea", "decrypt", "-i", str(source), "-o", str(partial),
                                     "-key-value", keys[0]], env=env, capture_output=True)
            if result.returncode:
                raise ValueError("系统 aea 解密失败")
        else:
            subprocess.run([sys.executable, str(TOOLS / "apple_aea.py"), "decrypt", str(source),
                            "-o", str(partial)], env=env, check=True)
    return dest
