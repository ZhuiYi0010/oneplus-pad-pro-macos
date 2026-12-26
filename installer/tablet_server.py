# SPDX-License-Identifier: BSD-2-Clause-Patent
"""USB 安装服务。协议流与子进程日志分开，单会话串行执行事务。"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import subprocess
import sys
import tempfile
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from installer import boot_slot
from installer.usb_transport import CHUNK, SERIAL_FLOW_WINDOW, _write


def heartbeat():
    try:
        Path("/run/installer-active").write_text(f"{int(time.monotonic())}\n")
    except OSError:
        pass


@contextmanager
def _destination(path, offset, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    if offset is None:
        if path.exists() and not path.is_file():
            raise ValueError("整文件接收仅允许普通文件")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                yield out
                out.close()
                tmp.replace(path)
            finally:
                out.close()
                tmp.unlink(missing_ok=True)
    else:
        if offset < 0 or not (path.is_file() or path.is_block_device()):
            raise ValueError("窗口目标无效")
        with path.open("r+b") as out:
            if offset + size > out.seek(0, os.SEEK_END):
                raise ValueError("窗口超出目标容量")
            out.seek(offset)
            yield out


RECEIVE_IDLE_TIMEOUT = 300.0


class _TtyReader(io.RawIOBase):
    """在底层裸描述符按需执行 select 空闲超时，避免上层 BufferedReader 已预读缓冲时误阻塞。"""
    def __init__(self, fd, timeout=RECEIVE_IDLE_TIMEOUT):
        self.fd, self.timeout = fd, timeout
        os.set_blocking(fd, False)

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            if self.timeout and self.timeout > 0:
                if not select.select([self.fd], [], [], self.timeout)[0]:
                    raise TimeoutError("USB 接收数据空闲超时")
            else:
                select.select([self.fd], [], [])
            try:
                data = os.read(self.fd, min(len(buffer), 65536))
                buffer[:len(data)] = data
                return len(data)
            except BlockingIOError:
                continue


def _read_with_idle_timeout(reader, n, timeout=RECEIVE_IDLE_TIMEOUT):
    """在 POSIX 真实文件描述符上启用无进展空闲超时，使用 read1 避免凑满大块缓冲绕过超时。"""
    if isinstance(getattr(reader, "raw", None), _TtyReader):
        prev = reader.raw.timeout
        reader.raw.timeout = timeout
        try:
            return reader.read1(n)
        finally:
            reader.raw.timeout = prev
    if hasattr(reader, "peek") and hasattr(reader, "read1"):
        # 若 BufferedReader 内部缓冲区已有预读数据，直接非阻塞读出避免 select 误判超时
        buf_size = getattr(reader, "_read_buf_len", None)
        if buf_size is None:
            raw_obj = getattr(reader, "raw", None)
            if raw_obj is not None and os.name == "posix" and timeout and timeout > 0 and hasattr(reader, "fileno"):
                try:
                    fd = reader.fileno()
                except (OSError, ValueError, AttributeError):
                    fd = None
                if isinstance(fd, int) and fd >= 0:
                    ready, _, _ = select.select([fd], [], [], 0)
                    if not ready:
                        ready, _, _ = select.select([fd], [], [], timeout)
                        if not ready:
                            raise TimeoutError("USB 接收数据空闲超时")
                return reader.read1(n)
    if os.name == "posix" and timeout and timeout > 0 and hasattr(reader, "fileno"):
        try:
            fd = reader.fileno()
        except (OSError, ValueError, AttributeError):
            fd = None
        if isinstance(fd, int) and fd >= 0:
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                raise TimeoutError("USB 接收数据空闲超时")
        if hasattr(reader, "read1"):
            return reader.read1(n)
    return reader.read(n)


def _read_flow_ack(reader, timeout=RECEIVE_IDLE_TIMEOUT):
    """在串口窗口流控模式下等待主机端消费当前窗口后回传的 ACK 确认行。"""
    if isinstance(getattr(reader, "raw", None), _TtyReader):
        prev = reader.raw.timeout
        reader.raw.timeout = timeout
        try:
            raw = reader.readline(64)
        finally:
            reader.raw.timeout = prev
    else:
        if os.name == "posix" and timeout and timeout > 0 and hasattr(reader, "fileno"):
            try:
                fd = reader.fileno()
            except (OSError, ValueError, AttributeError):
                fd = None
            if isinstance(fd, int) and fd >= 0:
                ready, _, _ = select.select([fd], [], [], timeout)
                if not ready:
                    raise TimeoutError("等待主机串口流控确认超时")
        raw = reader.readline(64)
    if not raw or raw.rstrip(b"\r\n") != b"ACK":
        raise EOFError("串口流控确认中断")


def _send_data_stream(source, total_size: int, writer, reader, *,
                      flow_window: int = 0, hasher=None, idle_timeout: float = RECEIVE_IDLE_TIMEOUT) -> None:
    """按协商的窗口流控向主机分块发送二进制文件，防止主机 usbser.sys 接收环形缓冲溢出丢包。"""
    header = f"DATA {total_size} {flow_window}\n" if flow_window > 0 else f"DATA {total_size}\n"
    _write(writer, header.encode("ascii"))
    remaining = total_size
    win_rem = flow_window
    while remaining > 0:
        step = min(CHUNK, remaining, win_rem) if flow_window > 0 else min(CHUNK, remaining)
        block = source.read(step)
        if not block:
            raise EOFError("本地备份读取提前结束")
        _write(writer, block)
        if hasher is not None:
            hasher.update(block)
        remaining -= len(block)
        heartbeat()
        if flow_window > 0:
            win_rem -= len(block)
            if win_rem == 0 and remaining > 0:
                _read_flow_ack(reader, timeout=idle_timeout)
                win_rem = flow_window


def receive(reader, path, size, digest, *, offset=None, ready=None, ack=None,
            flow_window=0, idle_timeout=RECEIVE_IDLE_TIMEOUT):
    if size < 0 or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("文件大小或 SHA-256 格式无效")
    with _destination(path, offset, size) as out:
        if ready:
            if flow_window > 0:
                ready(flow_window)
            else:
                ready()
        hasher = hashlib.sha256()
        remaining = size
        win_rem = flow_window
        failure = None
        while remaining:
            step = min(CHUNK, remaining, win_rem) if flow_window > 0 else min(CHUNK, remaining)
            chunk = _read_with_idle_timeout(reader, step, timeout=idle_timeout)
            if not chunk:
                raise EOFError("接收文件中断")
            remaining -= len(chunk)
            # 写入失败也要读完当前帧，禁止把剩余二进制数据解释为命令。
            if not failure:
                try:
                    if out.write(chunk) != len(chunk):
                        raise OSError("文件写入不完整")
                    hasher.update(chunk)
                except OSError as exc:
                    failure = exc
            heartbeat()
            if flow_window > 0:
                win_rem -= len(chunk)
                if win_rem == 0 and remaining > 0:
                    if ack:
                        ack()
                    win_rem = flow_window
        if failure:
            raise failure
        if hasher.hexdigest() != digest:
            raise ValueError("SHA-256 校验失败")
        out.flush()
        os.fsync(out.fileno())
    return digest


class _TtyWriter:
    """Bound each USB frame, including a stalled host that never reads it."""
    def __init__(self, fd, timeout=60.0):
        self.fd, self.timeout = fd, timeout
        os.set_blocking(fd, False)

    def write(self, data):
        deadline = time.monotonic() + self.timeout
        pending = memoryview(data)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [self.fd], [], remaining)[1]:
                raise BrokenPipeError("USB 发送超时")
            try:
                n = os.write(self.fd, pending[:65536])
            except BlockingIOError:
                continue
            except OSError as exc:
                raise BrokenPipeError("USB 写入中断") from exc
            if not n:
                raise BrokenPipeError("USB 写入中断")
            pending = pending[n:]
        return len(data)

    def flush(self):
        pass  # Unbuffered descriptor.


def serve(reader=None, writer=None, *, root=None, runtime=None, allowed_commands=(), host_marker=None,
          flow_window: int = 0):
    """测试可注入独立目录。设备进程只向事务已开放的输入区写入。"""
    reader = reader if reader is not None else sys.stdin.buffer
    writer = writer if writer is not None else sys.stdout.buffer
    sandbox = Path(root).resolve() if root is not None else None

    # Only the protocol thread sends progress. A blocked tty must never park
    # the disk worker between the secondary and primary GPT writes.
    stages = deque(maxlen=128)
    sending = threading.Lock()
    receiving = threading.Event()

    def emit(line):
        with sending:
            _write(writer, (line + "\n").encode())

    def flush_stages():
        while stages:
            stage = stages.popleft()
            if isinstance(stage, threading.Event):
                stage.set()
            else:
                emit("STAGE " + stage)

    def drain_progress():
        # Called only AFTER both tables and the refreshed mapping are verified.
        # The writer owns USB. A stalled terminal cannot retain the disk lock.
        sent = threading.Event()
        stages.append(sent)
        return sent.wait(8)

    def ready(win: int = 0):
        receiving.set()
        emit(f"READY {win}" if win > 0 else "READY")

    def send_ack():
        emit("ACK")

    def target(name, offset, size, digest=None):
        if runtime is not None:
            if offset is not None:
                return runtime.upload_path(name, offset, size, digest=digest)
            return runtime.upload_path(name, offset, size)
        if sandbox is None:
            raise PermissionError("未开放接收目录")
        path = (sandbox / name).resolve()
        if not path.is_relative_to(sandbox) or path.is_block_device():
            raise PermissionError("接收路径越界")
        return path

    def dispatch(verb, rest):
        if verb == "ping" and not rest:
            return "pong"
        if verb == "info" and not rest:
            info = runtime.info() if runtime else {"model": "OPD2404", "soc": "SM8650"}
            return json.dumps(info, separators=(",", ":"))
        if runtime and verb in ("undo-index", "undo-file", "undo-confirm"):
            with runtime.undo_access() as (folder, index):
                if verb == "undo-file":
                    if rest not in index["files"]:
                        raise ValueError("文件不在升级前镜像清单中")
                    transferred = hashlib.sha256()
                    with (folder / rest).open("rb") as source, sending:
                        receiving.set()
                        _send_data_stream(
                            source,
                            index["files"][rest]["size"],
                            writer,
                            reader,
                            flow_window=flow_window,
                            hasher=transferred,
                        )
                    # Retain evidence across USB reconnects. Listing a digest
                    # alone must never be sufficient to release reboot holds.
                    sent = folder / (rest + ".sent")
                    try:
                        with sent.open("r+b" if sent.exists() else "xb") as receipt:
                            receipt.write(transferred.hexdigest().encode("ascii"))
                    except OSError:
                        # Do not cause the PC to discard an otherwise complete
                        # backup. Confirmation below will retain the hold.
                        return "sent-unconfirmed"
                    return "sent"
                for name, entry in index["files"].items():
                    digest = hashlib.sha256()
                    with (folder / name).open("rb") as stream:
                        while block := stream.read(CHUNK):
                            digest.update(block)
                            heartbeat()
                    entry["sha256"] = digest.hexdigest()
                if verb == "undo-index" and not rest:
                    return json.dumps(index, separators=(",", ":"))
                if verb != "undo-confirm" or json.loads(rest) != index:
                    raise ValueError("未确认全部升级前镜像已导出")
                for name, entry in index["files"].items():
                    sent = folder / (name + ".sent")
                    if not sent.is_file() or sent.read_text(encoding="ascii") != entry["sha256"]:
                        raise ValueError("平板未能确认全部文件已传输，请保留电脑端备份并换空目录重试")
                state = json.loads((folder / "install-state.json").read_bytes())
                sources = state["details"].get("rollback_sources", {})
                for name, part in (("previous-esp.fat", "unixnu-boot"), ("previous-guard.img", "macos_nvram"),
                                   ("previous-boot.img", "boot_" + index["slot"])):
                    if sources.get(part) != index["files"][name]["sha256"]:
                        raise ValueError(f"升级前记录与保留镜像不匹配 {name}")
                heartbeat()
                pending = folder / "pending"
                if pending.exists():
                    pending.replace(folder / "exported")
                else:
                    (folder / "exported").touch()
                try:
                    runtime.check_reboot()
                except (RuntimeError, OSError):
                    return "verified-hold"
                return "verified"
        if verb == "recovery-index" and runtime and not rest:
            index = runtime.recovery_index()
            runtime.stage_sink = stages.append
            runtime.progress_barrier = drain_progress
            return json.dumps(index, separators=(",", ":"))
        if verb == "recovery-file" and runtime:
            if (not runtime.session or runtime.writable or runtime.assembled
                    or rest not in runtime.recovery_index()["files"]):
                raise ValueError("备份文件不在本次只读事务中")
            path = runtime.backup / rest
            with path.open("rb") as source, sending:
                receiving.set()
                _send_data_stream(
                    source,
                    path.stat().st_size,
                    writer,
                    reader,
                    flow_window=flow_window,
                )
            return "sent"
        if verb in ("recv-file", "recv-window"):
            args = shlex.split(rest)
            if len(args) != (4 if verb == "recv-window" else 3):
                raise ValueError("接收参数无效")
            offset = int(args[1]) if verb == "recv-window" else None
            size = int(args[-2])
            path = target(args[0], offset, size, args[-1])
            return receive(reader, path, size, args[-1], offset=offset, ready=ready, ack=send_ack,
                           flow_window=flow_window)
        if verb == "accept-push" and runtime:
            tmp, dest, digest = shlex.split(rest)
            if not re.fullmatch(r"/run/caihong/push-[0-9a-f]{24}", tmp):
                raise ValueError("ADB 临时路径无效")
            source = Path(tmp)
            try:
                if source.is_symlink() or not source.is_file():
                    raise ValueError("ADB 临时文件无效")
                size = source.stat().st_size
                with source.open("rb") as stream:
                    return receive(stream, target(dest, None, size), size, digest)
            finally:
                source.unlink(missing_ok=True)
        if verb == "shell" and rest in allowed_commands:
            output = subprocess.check_output(shlex.split(rest), timeout=30)
            return json.dumps(output.decode(errors="replace"))
        if runtime and verb in ("unlock-disk", "lock-disk", "run-assemble", "run-apply", "wifi-setup"):
            params = json.loads(rest or "{}")
            if not isinstance(params, dict):
                raise ValueError("事务参数应为 JSON 对象")
            return json.dumps(runtime.execute(verb, params), separators=(",", ":"))
        raise ValueError("不支持该命令")

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            while raw := reader.readline(65537):
                if not raw.endswith(b"\n") or len(raw) > 65536:
                    break
                match = re.fullmatch(rb"(I[0-9]{1,18}) ([^\r\n]*)\r?\n", raw)
                if not match:
                    continue
                tag = match[1].decode()
                # 仅打开 ttyGS0 时主机可能尚未连接，收到首个有效帧再交接。
                if host_marker is not None:
                    host_marker.touch()
                    host_marker = None
                heartbeat()
                emit("BEGIN " + tag)
                rc = 1
                disconnected = False
                reboot = None
                verb = ""
                try:
                    verb, _, rest = match[2].decode().partition(" ")
                    if verb == "reboot" and runtime and rest in ("", "normal", "fastboot"):
                        runtime.close()
                        boot_slot.check_restart()
                        if hasattr(runtime, "check_reboot"):
                            runtime.check_reboot()
                        reboot = rest or "normal"
                    else:
                        receiving.clear()
                        job = pool.submit(dispatch, verb, rest)
                        next_busy = time.monotonic() + 10
                        while not job.done():
                            try:
                                job.result(timeout=0.25)
                            except TimeoutError:
                                if not job.done() and not receiving.is_set():
                                    flush_stages()
                                    if time.monotonic() >= next_busy:
                                        heartbeat()
                                        emit("BUSY")
                                        next_busy = time.monotonic() + 10
                            finally:
                                if job.done():
                                    flush_stages()
                        flush_stages()
                        emit(job.result())
                    rc = 0
                except EOFError as exc:
                    note = runtime.format_stage_note() if (runtime and hasattr(runtime, "format_stage_note")) else ""
                    if runtime and hasattr(runtime, "_persist_session_journal"):
                        runtime._persist_session_journal(failed_error=str(exc))
                    if runtime:
                        runtime.close()
                    emit("数据传输中断" + note)
                    return
                except (BrokenPipeError, ConnectionResetError):
                    disconnected = True
                    # The pool waits for disk work before close() touches the journal.
                    if runtime:
                        runtime.progress_lost = True
                    return
                except Exception as exc:
                    note = ""
                    if runtime and verb in ("recv-window", "recv-file", "accept-push"):
                        if hasattr(runtime, "format_stage_note"):
                            note = runtime.format_stage_note()
                        if hasattr(runtime, "_persist_session_journal"):
                            runtime._persist_session_journal(failed_error=str(exc))
                        runtime.close()
                    if isinstance(exc, subprocess.SubprocessError):
                        emit("平板工具执行失败" + note)
                    else:
                        msg = " ".join(str(exc).splitlines())
                        if note and note not in msg:
                            msg = msg + note
                        emit("错误 " + msg[:2048])
                finally:
                    heartbeat()
                    if not disconnected:
                        emit(f"END {tag} {rc}")
                if reboot:
                    runtime.reboot(reboot)
                    return
    finally:
        if runtime:
            runtime.close()


if __name__ == "__main__":
    from installer.tablet_setup import TabletRuntime

    # 子进程继承日志描述符，避免 mkfs 等工具把输出混入协议。
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as channel:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        tty_in = io.BufferedReader(_TtyReader(sys.stdin.fileno()), buffer_size=65536)
        serve(
            reader=tty_in,
            writer=_TtyWriter(channel.fileno()),
            runtime=TabletRuntime(),
            host_marker=Path("/run/installer-host"),
            flow_window=SERIAL_FLOW_WINDOW,
        )
