#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""一加平板 Pro macOS 内置单文件在线升级入口（支持 zipapp 自包含运行与源码树直接运行）。"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import zipfile


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _encode_detail_token(val: object, limit_bytes: int = 120) -> str:
    text = str(val).replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
    text = _truncate_utf8_bytes(text, limit_bytes)
    # 百分号转义空白与 % / =；避免把单个多字节编码截断在半个 %XX 转义上
    out = []
    used = 0
    for ch in text:
        if ch == "%":
            enc = "%25"
        elif ch == " ":
            enc = "%20"
        elif ch == "=":
            enc = "%3D"
        else:
            enc = ch
        eb = len(enc.encode("utf-8"))
        if used + eb > limit_bytes:
            break
        out.append(enc)
        used += eb
    return "".join(out)


def _run(root: Path) -> int:
    sys.path.insert(0, str(root))
    from installer.macos_online_update import main

    def progress(percent: int, stage: str) -> None:
        # stdout 行协议与本地化日志分离，供原生调用者逐行消费。
        print(f"PROGRESS {percent} {stage}", flush=True)

    def detail(**fields) -> None:
        parts = []
        used_bytes = len(b"PROGRESS_DETAIL")
        for key in ("phase", "version", "file", "done", "total", "resumed", "bps", "retry", "max_retry", "exact", "msg"):
            if key not in fields or fields[key] is None:
                continue
            val = fields[key]
            if isinstance(val, bool):
                continue
            if isinstance(val, int):
                tok = f"{key}={val}"
            else:
                encoded = _encode_detail_token(val, limit_bytes=160 if key == "msg" else 88)
                if not encoded:
                    continue
                tok = f"{key}={encoded}"
            tb = 1 + len(tok.encode("utf-8"))
            if used_bytes + tb > 460:
                continue
            parts.append(tok)
            used_bytes += tb
        if parts:
            print("PROGRESS_DETAIL " + " ".join(parts), flush=True)

    return main(sys.argv[1:], progress_cb=progress, detail_cb=detail)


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
