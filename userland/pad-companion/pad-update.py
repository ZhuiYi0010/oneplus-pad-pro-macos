#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""一加平板 Pro macOS 内置单文件在线升级入口（支持 zipapp 自包含运行与源码树直接运行）。"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import zipfile


def _run(root: Path) -> int:
    sys.path.insert(0, str(root))
    from installer.macos_online_update import main

    def progress(percent: int, stage: str) -> None:
        # stdout 行协议与本地化日志分离，供原生调用者逐行消费。
        print(f"PROGRESS {percent} {stage}", flush=True)

    return main(sys.argv[1:], progress_cb=progress)


def _bootstrap_and_run() -> int:
    here = Path(__file__).resolve()
    # 当作为单文件 zipapp (bin/pad-update) 运行时，先将内嵌的最小运行时解压到临时目录，
    # 确保 layout.py / assemble.py / prelink_pad_kernel.py 的相对路径与文件读取全部原生工作。
    archive = here.parent if here.name == "__main__.py" else here
    if archive.is_file() and zipfile.is_zipfile(archive):
        with tempfile.TemporaryDirectory(prefix="opd2404-pad-update-") as tmp:
            with zipfile.ZipFile(archive, "r") as zf:
                zf.extractall(tmp)
            return _run(Path(tmp))

    return _run(here.parents[2])


if __name__ == "__main__":
    raise SystemExit(_bootstrap_and_run())
