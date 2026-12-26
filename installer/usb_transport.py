# SPDX-License-Identifier: BSD-2-Clause-Patent
"""内存安装器的有序请求流。串口始终按原始字节收发。"""

import ctypes
import io
import os
from pathlib import Path
import plistlib
import re
import shlex
import subprocess
import sys
import time

from .state import file_sha256

CHUNK = 4 << 20
SERIAL_FLOW_WINDOW = 256 << 10
SERVER = "/opt/caihong/installer/tablet_server.py"


def _write(stream, data):
    pending = memoryview(data)
    while pending:
        n = stream.write(pending)
        if not n:
            raise ConnectionError("USB 写入中断")
        pending = pending[n:]
    stream.flush()


class FramedTransport:
    def __init__(self, reader, writer=None):
        if writer is None and hasattr(reader, "makefile"):
            reader = reader.makefile("rwb")
        self.reader = reader
        self.writer = reader if writer is None else writer
        self.seq = 0
        self.on_stage = None
        self.on_progress = None
        self.on_busy = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        try:
            self.writer.close()
        finally:
            if self.reader is not self.writer:
                self.reader.close()

    def _line(self):
        raw = self.reader.readline(65537)
        if not raw.endswith(b"\n") or len(raw) > 65536:
            raise ConnectionError("安装器响应中断或过长")
        return raw.rstrip(b"\r\n").decode("utf-8")

    def command(self, cmd, payload=None, *, size=None, download=None):
        if not cmd or any(c in cmd for c in "\r\n\0") or len(cmd.encode()) > 64000:
            raise ValueError("命令格式无效")
        if isinstance(payload, (bytes, bytearray)):
            size = len(payload)
            payload = io.BytesIO(payload)
        if payload is not None and (size is None or size < 0):
            raise ValueError("缺少有效的上传长度")
        self.seq += 1
        tag = f"I{self.seq}"
        _write(self.writer, f"{tag} {cmd}\n".encode())
        if self._line() != "BEGIN " + tag:
            raise ConnectionError("安装器响应序号错误")
        lines = []
        progress_error = None
        while True:
            line = self._line()
            if line.startswith("END "):
                if not re.fullmatch(fr"END {tag} [0-9]+", line):
                    raise ConnectionError("安装器结束标记错误")
                if int(line.split()[-1]):
                    raise RuntimeError("\n".join(lines) or "平板执行失败")
                if payload is not None or download is not None:
                    raise ConnectionError("安装器未完成文件传输")
                if progress_error is not None:
                    raise RuntimeError("电脑进度记录失败，平板命令已执行，请核实实际阶段") from progress_error
                return "\n".join(lines)
            if line.startswith("DATA "):
                d_parts = line.split()
                flow_win = 0
                if len(d_parts) == 2 and d_parts[1].isdecimal():
                    declared_size = int(d_parts[1])
                elif len(d_parts) == 3 and d_parts[1].isdecimal() and d_parts[2].isdecimal():
                    declared_size = int(d_parts[1])
                    flow_win = int(d_parts[2])
                else:
                    declared_size = -1
                if download is None or declared_size != size or flow_win < 0:
                    self.close()
                    raise ConnectionError("备份下载长度与清单不一致")
                total_bytes = size
                done_bytes = 0
                win_rem = flow_win
                while size:
                    read_limit = min(CHUNK, size, win_rem) if flow_win > 0 else min(CHUNK, size)
                    data = self.reader.read(read_limit)
                    if not data or download.write(data) != len(data):
                        self.close()
                        raise EOFError("备份传输中断")
                    size -= len(data)
                    done_bytes += len(data)
                    if flow_win > 0:
                        win_rem -= len(data)
                        if win_rem == 0 and size > 0:
                            _write(self.writer, b"ACK\n")
                            win_rem = flow_win
                    if self.on_progress and progress_error is None:
                        try:
                            self.on_progress(done_bytes, total_bytes)
                        except Exception as exc:
                            progress_error = exc
                download = None
            elif line.startswith("STAGE "):
                if self.on_stage and progress_error is None:
                    try:
                        self.on_stage(line[6:])
                    except Exception as exc:
                        # Drain READY/DATA/END before reporting the local I/O failure.
                        progress_error = exc
            elif line == "READY" or line.startswith("READY "):
                if payload is None:
                    raise ConnectionError("意外的上传请求")
                r_parts = line.split()
                if len(r_parts) == 1:
                    flow_win = 0
                elif len(r_parts) == 2 and r_parts[1].isdecimal() and int(r_parts[1]) > 0:
                    flow_win = int(r_parts[1])
                else:
                    raise ConnectionError("无效的上传流控窗口")
                total_bytes = size
                done_bytes = 0
                win_rem = flow_win
                while size:
                    req_n = min(CHUNK, size, win_rem) if flow_win > 0 else min(CHUNK, size)
                    block = payload.read(req_n)
                    if not block:
                        self.close()
                        raise EOFError("上传文件提前结束")
                    _write(self.writer, block)
                    size -= len(block)
                    done_bytes += len(block)
                    if flow_win > 0:
                        win_rem -= len(block)
                        if win_rem == 0 and size > 0:
                            if self._line() != "ACK":
                                self.close()
                                raise ConnectionError("安装器上传流控确认异常")
                            win_rem = flow_win
                    if self.on_progress and progress_error is None:
                        try:
                            self.on_progress(done_bytes, total_bytes)
                        except Exception as exc:
                            progress_error = exc
                payload = None
            elif line == "BUSY":
                if self.on_busy and progress_error is None:
                    try:
                        self.on_busy()
                    except Exception as exc:
                        progress_error = exc
            else:
                lines.append(line)

    def _upload(self, source, target, offset, sha256):
        source = Path(source)
        digest = sha256 or file_sha256(source)
        size = source.stat().st_size
        cmd = ("recv-file " + shlex.quote(str(target)) if offset is None else
               f"recv-window {shlex.quote(str(target))} {offset}")
        with source.open("rb") as stream:
            result = self.command(f"{cmd} {size} {digest}", stream, size=size)
        if result != digest:
            raise RuntimeError("平板返回的 SHA-256 不一致")
        return result

    def send_file(self, source, target, sha256=None):
        return self._upload(source, target, None, sha256)

    def send_window(self, source, target, offset, sha256=None):
        return self._upload(source, target, offset, sha256)


INSTALLER_USB_VID_PIDS = (("1d6b", "0104"), ("18d1", "d001"))
_WIN_USB_DEVICE_RE = re.compile(r"VID_(?:1D6B&PID_0104|18D1&PID_D001)(?:&MI_\w+)?", re.I)


def discover_posix_ports(serial=None):
    if sys.platform == "darwin":
        tree = plistlib.loads(subprocess.check_output(["ioreg", "-a", "-p", "IOService"]))
        def walk(node, identity=None, vid=None, pid=None):
            identity = node.get("USB Serial Number", identity)
            vid = node.get("idVendor", vid)
            pid = node.get("idProduct", pid)
            name = node.get("IOCalloutDevice", "")
            if name.startswith("/dev/cu.usbmodem"):
                yield name, identity, vid, pid
            for child in node.get("IORegistryEntryChildren", []):
                yield from walk(child, identity, vid, pid)
        entries = [row for root in tree for row in walk(root)]
        exact = sorted({name for name, ident, _, _ in entries if not serial or ident == serial})
        if exact or not serial:
            return exact
        fallback = sorted({
            name for name, ident, vid, pid in entries
            if (ident == "caihong-installer"
                or (isinstance(vid, int) and isinstance(pid, int)
                    and (f"{vid:04x}", f"{pid:04x}") in INSTALLER_USB_VID_PIDS))
        })
        return fallback if len(fallback) == 1 else []
    exact = []
    fallback = []
    for port in Path("/dev").glob("ttyACM*"):
        device = (Path("/sys/class/tty") / port.name / "device").resolve()
        chain = (device, *device.parents)
        dev_serial = next(
            ((p / "serial").read_text().strip() for p in chain if (p / "serial").is_file()),
            "",
        )
        if not serial or dev_serial == serial:
            exact.append(str(port))
            continue
        vid_pid = next(
            (
                ((p / "idVendor").read_text().strip().lower(),
                 (p / "idProduct").read_text().strip().lower())
                for p in chain
                if (p / "idVendor").is_file() and (p / "idProduct").is_file()
            ),
            None,
        )
        if dev_serial == "caihong-installer" or vid_pid in INSTALLER_USB_VID_PIDS:
            fallback.append(str(port))
    if exact or not serial:
        return sorted(exact)
    fallback = sorted(fallback)
    return fallback if len(fallback) == 1 else []


class _PosixPort(io.RawIOBase):
    def __init__(self, port, timeout):
        import termios
        import tty
        self.timeout = timeout
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            tty.setraw(self.fd, termios.TCSANOW)
            settings = termios.tcgetattr(self.fd)
            settings[4:6] = [termios.B115200] * 2
            settings[2] |= termios.CLOCAL | termios.CREAD
            settings[2] &= ~getattr(termios, "CRTSCTS", 0)
            termios.tcsetattr(self.fd, termios.TCSANOW, settings)
        except BaseException:
            self.close()
            raise

    def readable(self):
        return True

    def readinto(self, buffer):
        import select
        if not select.select([self.fd], [], [], self.timeout)[0]:
            raise TimeoutError("等待串口响应超时")
        data = os.read(self.fd, len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def write(self, data):
        import select
        if not select.select([], [self.fd], [], self.timeout)[1]:
            raise TimeoutError("串口写入超时")
        return os.write(self.fd, data)

    def close(self):
        if not self.closed and hasattr(self, "fd"):
            os.close(self.fd)
        super().close()


class PosixSerialTransport(FramedTransport):
    def __init__(self, port, timeout=120):
        raw = _PosixPort(port, timeout)
        super().__init__(io.BufferedReader(raw), raw)


def discover_windows_com_ports(serial=None):
    """同时匹配单接口实例和复合设备的子接口，排除注册表中已断开的端口。"""
    import winreg as reg

    def children(key):
        for index in range(reg.QueryInfoKey(key)[0]):
            yield reg.EnumKey(key, index)

    def value(key, name):
        try:
            return reg.QueryValueEx(key, name)[0]
        except OSError:
            return ""

    def _matches_serial(inst_name: str, target_serial: str) -> bool:
        low = inst_name.casefold()
        want = target_serial.casefold()
        return low == want or low.startswith(want + "&")

    exact_ports = set()
    all_installer_ports = set()
    try:
        with reg.OpenKey(reg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            live = {reg.EnumValue(key, i)[1].upper() for i in range(reg.QueryInfoKey(key)[1])}
    except FileNotFoundError:
        return []
    with reg.OpenKey(reg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB") as usb:
        devices = [name for name in children(usb) if _WIN_USB_DEVICE_RE.fullmatch(name)]
        containers = set()
        if serial:
            for device in devices:
                if "&MI_" not in device.upper():
                    try:
                        with reg.OpenKey(usb, device) as dev_key:
                            for inst in children(dev_key):
                                if _matches_serial(inst, serial):
                                    with reg.OpenKey(dev_key, inst) as parent:
                                        containers.add(value(parent, "ContainerID").casefold())
                    except FileNotFoundError:
                        pass
            containers.discard("")
        for device in devices:
            with reg.OpenKey(usb, device) as key:
                for name in children(key):
                    try:
                        with reg.OpenKey(key, name) as item:
                            if value(item, "Service").lower() != "usbser":
                                continue
                            with reg.OpenKey(item, "Device Parameters") as params:
                                port = value(params, "PortName").upper()
                            if port not in live or not re.fullmatch(r"COM[1-9]\d*", port):
                                continue
                            all_installer_ports.add(port)
                            if (not serial or _matches_serial(name, serial)
                                    or value(item, "ContainerID").casefold() in containers):
                                exact_ports.add(port)
                    except FileNotFoundError:
                        continue
    if exact_ports or not serial:
        return sorted(exact_ports)
    # 若因 Windows USB 集线器改写实例名或平板引导参数未带序列号导致注册表键名未直接命中，
    # 当主机上仅存在唯一一个在线安装器 usbser 串口时返回该端口，连接后由上层 info 命令核对真实序列号。
    if len(all_installer_ports) == 1:
        return sorted(all_installer_ports)
    return []


class _WindowsPort(io.RawIOBase):
    def __init__(self, port, timeout):
        from ctypes import wintypes as w
        if not re.fullmatch(r"COM[1-9]\d*", port, re.I):
            raise ValueError("串口名称无效")
        api = self.api = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        ptr = ctypes.c_void_p
        api.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ptr, w.DWORD, w.DWORD, w.HANDLE]
        api.CreateFileW.restype = w.HANDLE
        for fn in (api.GetCommState, api.SetCommState, api.SetCommTimeouts):
            fn.argtypes = [w.HANDLE, ptr]
        if hasattr(api, "SetupComm"):
            api.SetupComm.argtypes = [w.HANDLE, w.DWORD, w.DWORD]
            api.SetupComm.restype = w.BOOL
        for fn in (api.ReadFile, api.WriteFile):
            fn.argtypes = [w.HANDLE, ptr, w.DWORD, ctypes.POINTER(w.DWORD), ptr]
        api.CloseHandle.argtypes = [w.HANDLE]
        handle = api.CreateFileW("\\\\.\\" + port.upper(), 0xC0000000, 0, None, 3, 0, None)
        if handle == w.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = handle
        try:
            # 扩大 Windows usbser.sys 内核收发环形队列，防止 USB 高速突发批量包导致 RXOVER 丢字节
            if hasattr(api, "SetupComm"):
                for q_bytes in (16 << 20, 4 << 20, 1 << 20):
                    if api.SetupComm(handle, q_bytes, q_bytes):
                        break
            # DCB 前三项为长度、速率、控制位；后面依次为保留位和流控阈值。
            dcb = (ctypes.c_ubyte * 28)()
            fields = (w.DWORD * 3).from_buffer(dcb)
            fields[0] = ctypes.sizeof(dcb)
            self._check(api.GetCommState(handle, dcb))
            fields[1:] = (115200, 1 | 0x10 | 0x1000)  # 二进制、DTR、RTS
            dcb[18:21] = (8, 0, 0)
            self._check(api.SetCommState(handle, dcb))
            ms = max(1, int(timeout * 1000))
            times = (w.DWORD * 5)(0xffffffff, 0xffffffff, ms, 0, ms)
            self._check(api.SetCommTimeouts(handle, times))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _check(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def readable(self):
        return True

    def readinto(self, buffer):
        count = ctypes.c_ulong()
        buf = (ctypes.c_char * len(buffer)).from_buffer(buffer)
        self._check(self.api.ReadFile(self.handle, buf, len(buf), ctypes.byref(count), None))
        if not count.value:
            raise TimeoutError("等待串口响应超时")
        return count.value

    def write(self, data):
        view = memoryview(data)
        chunk_bytes = bytes(view[:SERIAL_FLOW_WINDOW])
        count = ctypes.c_ulong()
        self._check(self.api.WriteFile(self.handle, chunk_bytes, len(chunk_bytes), ctypes.byref(count), None))
        return count.value

    def close(self):
        if not self.closed and hasattr(self, "handle"):
            self.api.CloseHandle(self.handle)
        super().close()


class WindowsSerialTransport(FramedTransport):
    def __init__(self, port, timeout=120):
        raw = _WindowsPort(port, timeout)
        super().__init__(io.BufferedReader(raw, buffer_size=1 << 20), raw)


class AdbTransport(FramedTransport):
    """保持单个无终端的 shell 会话，使事务状态和串口路径一致。"""
    def __init__(self, serial, timeout=120):
        if not serial:
            raise ValueError("ADB 需要设备序列号")
        self.adb = ["adb", "-s", serial]
        self.timeout = timeout
        subprocess.run([*self.adb, "shell", "test", "-f", SERVER], check=True,
                       timeout=min(5, timeout), capture_output=True)
        self.process = subprocess.Popen([*self.adb, "shell", "-T", "python3", SERVER],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        super().__init__(self.process.stdout, self.process.stdin)

    def send_file(self, source, target, sha256=None):
        # push 只写入安装器的临时文件，最终路径和摘要仍由服务端检查。
        digest = sha256 or file_sha256(source)
        tmp = "/run/caihong/push-" + os.urandom(12).hex()
        subprocess.run([*self.adb, "push", str(source), tmp], timeout=self.timeout,
                       check=True, stdout=subprocess.DEVNULL)
        result = self.command(f"accept-push {tmp} {shlex.quote(str(target))} {digest}")
        if result != digest:
            raise RuntimeError("ADB 传输校验失败")
        return result

    def close(self):
        try:
            super().close()
        finally:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def open_tablet_transport(transport="auto", port=None, serial=None, timeout=120):
    if transport not in ("auto", "serial", "adb"):
        raise ValueError("未知 USB 传输方式")
    if transport == "adb" and not serial:
        raise ValueError("ADB 需要设备序列号")
    windows = os.name == "nt"
    discover = discover_windows_com_ports if windows else discover_posix_ports
    adapter = WindowsSerialTransport if windows else PosixSerialTransport
    deadline = time.monotonic() + timeout
    last = None
    while True:
        try:
            if transport != "adb":
                ports = [port] if port and not serial else discover(serial)
                if port:
                    ports = [p for p in ports if p.upper() == port.upper()] if windows else [
                        p for p in ports if os.path.realpath(p) == os.path.realpath(port)]
                if len(ports) > 1:
                    raise RuntimeError("发现多个安装器，请指定串口")
                if ports:
                    return adapter(ports[0], timeout)
            if transport == "adb" or (transport == "auto" and serial and not port):
                return AdbTransport(serial, timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            last = exc
        if time.monotonic() >= deadline:
            raise TimeoutError("等待平板安装器超时") from last
        time.sleep(0.5)
