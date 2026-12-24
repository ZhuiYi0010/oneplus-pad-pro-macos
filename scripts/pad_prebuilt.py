#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""审计、打包、校验或下载板级预构建发布。"""

import argparse
from pathlib import Path
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import prebuilt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    audit = commands.add_parser("audit", help="审计目录或归档")
    audit.add_argument("path", type=Path)
    audit.add_argument("--kind", choices=prebuilt.ARCHIVE_NAMES)
    pack = commands.add_parser("pack", help="从暂存目录打包")
    for kind in prebuilt.ARCHIVE_NAMES:
        pack.add_argument("--" + kind.replace("_", "-"), type=Path)
    pack.add_argument("--installer-img", type=Path)
    pack.add_argument("--output-dir", type=Path, required=True)
    pack.add_argument("--version")
    verify = commands.add_parser("verify", help="校验发布目录")
    verify.add_argument("release_dir", type=Path)
    download = commands.add_parser("download", help="下载并校验发布文件")
    download.add_argument("--cache-dir", type=Path, required=True)
    download.add_argument("--release-base", default=prebuilt.DEFAULT_RELEASE_BASE)
    download.add_argument("--proxy")
    download.add_argument("--version")
    download.add_argument("--asset", action="append", dest="assets")
    args = parser.parse_args(argv)
    try:
        if args.action == "audit":
            check = prebuilt.audit_prebuilt_tree if args.path.is_dir() else prebuilt.audit_prebuilt_archive
            check(args.path, kind=args.kind)
        elif args.action == "pack":
            stages = {k: getattr(args, k) for k in prebuilt.ARCHIVE_NAMES if getattr(args, k)}
            prebuilt.pack_release(stages, args.output_dir, version=args.version, installer_img=args.installer_img)
        elif args.action == "verify":
            prebuilt.verify_release_dir(args.release_dir)
        else:
            prebuilt.download_release(args.cache_dir, version=args.version, release_base=args.release_base,
                                      assets=args.assets, proxy=args.proxy)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as error:
        parser.error(str(error))
    print("完成")


if __name__ == "__main__":
    main()
