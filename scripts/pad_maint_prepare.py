#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Copyright (c) 2026, UniXNU contributors. All rights reserved.
"""免电脑维护自升级预检与单次重启交接 CLI 工具。"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from installer import maintenance


def _emit(stream, text: str) -> None:
    try:
        print(text, file=stream)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=stream)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="OPD2404 免电脑维护镜像清单校验、发布包防降级核验与单次重启交接工具",
        allow_abbrev=False,
    )
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify-manifest", type=Path, metavar="MAINT_DIR",
                      help="校验启动分区 EFI/MAINT 目录中的 manifest.json 与 installer.img 完整性")
    mode.add_argument("--verify-release", type=Path, metavar="RELEASE_DIR",
                      help="校验桌面端下载的新版本发布包摘要、版本与 HTTPS 来源")
    mode.add_argument("--arm-handoff", type=Path, metavar="MAINT_DIR",
                      help="核验维护镜像完整后写入带 CRC32 的单次重启进维护环境交接请求")
    mode.add_argument("--consume-handoff", type=Path, metavar="MAINT_DIR",
                      help="读取并消费单次重启进维护环境交接请求（消费即删除防循环）")

    p.add_argument("--expected-board", help="期望板型标识（默认读取 board.toml）")
    p.add_argument("--expected-version", help="期望语义化版本号")
    p.add_argument("--current-version", help="当前已安装版本号（用于 --verify-release 防降级）")
    p.add_argument("--allow-downgrade", action="store_true", help="显式允许校验低于当前版本的发布包")
    p.add_argument("--action", choices=maintenance.VALID_MAINTENANCE_ACTIONS, default="upgrade",
                   help="--arm-handoff 维护动作类型（默认 upgrade）")
    p.add_argument("--target-version", help="--arm-handoff 目标版本号")
    p.add_argument("--release-relpath", help="--arm-handoff 相对发布包路径（禁止绝对路径与路径穿越）")
    p.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出结果")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.verify_manifest is not None:
            manifest = maintenance.verify_maintenance_dir(
                args.verify_manifest,
                expected_board=args.expected_board,
                expected_version=args.expected_version,
            )
            if args.as_json:
                _emit(sys.stdout, json.dumps({"ok": True, "mode": "verify-manifest", "manifest": manifest}, ensure_ascii=True))
            else:
                _emit(sys.stdout, f"维护镜像校验通过: board={manifest['board']} version={manifest['version']} size={manifest['image_size']}")
            return 0

        if args.verify_release is not None:
            manifest = maintenance.verify_desktop_release_bundle(
                args.verify_release,
                current_version=args.current_version,
                expected_version=args.expected_version,
                allow_downgrade=args.allow_downgrade,
            )
            if args.as_json:
                _emit(sys.stdout, json.dumps({"ok": True, "mode": "verify-release", "manifest": manifest}, ensure_ascii=True))
            else:
                _emit(sys.stdout, f"发布包校验通过: version={manifest['version']}")
            return 0

        if args.arm_handoff is not None:
            record = maintenance.arm_maintenance_reboot(
                args.arm_handoff,
                action=args.action,
                target_version=args.target_version,
                release_relpath=args.release_relpath,
                expected_board=args.expected_board,
            )
            if args.as_json:
                _emit(sys.stdout, json.dumps({"ok": True, "mode": "arm-handoff", "request": record}, ensure_ascii=True))
            else:
                _emit(sys.stdout, f"已写入单次维护交接请求: action={record['action']} target={record['target_version']} crc32={record['crc32']}")
            return 0

        record = maintenance.consume_maintenance_request(args.consume_handoff)
        if args.as_json:
            _emit(sys.stdout, json.dumps({"ok": True, "mode": "consume-handoff", "request": record}, ensure_ascii=True))
        elif record is None:
            _emit(sys.stdout, "未发现待消费的维护交接请求")
        else:
            _emit(sys.stdout, f"已消费单次维护交接请求: action={record['action']} target={record['target_version']}")
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        if args.as_json:
            _emit(sys.stderr, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True))
        else:
            _emit(sys.stderr, f"错误: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
