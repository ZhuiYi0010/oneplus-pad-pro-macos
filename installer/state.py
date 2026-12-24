# SPDX-License-Identifier: BSD-2-Clause-Patent
"""安装事务日志与不可覆盖的备份清单。"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import tempfile


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def atomic_write(path, data, *, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def save_json(path, obj, *, exclusive=False):
    atomic_write(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode(),
                 exclusive=exclusive)


@contextmanager
def work_lock(work):
    """进程退出后由系统释放，避免并发重入同一事务。"""
    work.mkdir(parents=True, exist_ok=True)
    with (work / ".install.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@dataclass
class InstallState:
    operation: str
    serial: str
    disk_guid: str
    planned_gpt_sha256: str
    backup_manifest: str | None
    inputs: dict
    completed_steps: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)

    @classmethod
    def load(cls, work):
        path = Path(work) / "install-state.json"
        if not path.exists():
            return None
        state = cls(**json.loads(path.read_text(encoding="utf-8")))
        if state.operation not in {"install", "update", "restore-android"}:
            raise ValueError("安装日志操作无效")
        return state

    def save(self, work):
        save_json(Path(work) / "install-state.json", asdict(self))

    def step(self, work, name, action):
        if name in self.completed_steps:
            return
        action()
        self.completed_steps.append(name)
        self.save(work)
