#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在 Linux 交叉编译、签名并暂存 OPD2404 双层屏幕软键盘（pad-osk + PadTouchKeyboard.app）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess

if __package__:
    from . import build_pad_boot_switch as build
else:
    import build_pad_boot_switch as build

SRC = build.ROOT / "userland/osk/pad-osk.m"
TOUCH_APP_DIR = build.ROOT / "userland/osk/app"
TOUCH_SRCS = (
    TOUCH_APP_DIR / "PadHidInjector.mm",
    TOUCH_APP_DIR / "PadLiquidGlass.mm",
    TOUCH_APP_DIR / "PadTopBarView.mm",
    TOUCH_APP_DIR / "PadMultiTouchView.mm",
    TOUCH_APP_DIR / "PadFocusMonitor.mm",
    TOUCH_APP_DIR / "TouchKeyboardMain.mm",
)
IDENT = "org.opd2404.osk"
BINARY = "bin/pad-osk"
PLIST = "Library/LaunchAgents/org.opd2404.osk.plist"

TOUCH_IDENT = "org.opd2404.inputmethod.touchkeyboard"
TOUCH_NAME = "PadTouchKeyboard"
TOUCH_APP = f"Library/Input Methods/{TOUCH_NAME}.app"
TOUCH_BINARY = f"{TOUCH_APP}/Contents/MacOS/{TOUCH_NAME}"
TOUCH_INFO = f"{TOUCH_APP}/Contents/Info.plist"
TOUCH_CODE_RESOURCES = f"{TOUCH_APP}/Contents/_CodeSignature/CodeResources"
TOUCH_ZH_STRINGS = f"{TOUCH_APP}/Contents/Resources/zh-Hans.lproj/InfoPlist.strings"
TOUCH_EN_STRINGS = f"{TOUCH_APP}/Contents/Resources/en.lproj/InfoPlist.strings"

EXTRA_BINARIES = {TOUCH_BINARY: TOUCH_IDENT}
TOUCH_RESOURCES = (TOUCH_INFO, TOUCH_ZH_STRINGS, TOUCH_EN_STRINGS, TOUCH_CODE_RESOURCES)
TITLE = {"en": "On-Screen Keyboard", "zh-Hans": "屏幕键盘"}


def _write_touch_bundle_resources(out: Path) -> dict[str, str]:
    info = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": TITLE["en"],
        "CFBundleExecutable": TOUCH_NAME,
        "CFBundleIdentifier": TOUCH_IDENT,
        "CFBundleName": TITLE["en"],
        "CFBundlePackageType": "APPL",
        "LSMinimumSystemVersion": "14.0",
        "LSUIElement": True,
        "InputMethodType": "palette",
        "ComponentInvisibleInSystemUI": True,
        "InputMethodConnectionName": f"{TOUCH_IDENT}_Connection",
        "InputMethodServerControllerClass": "TouchKeyboardController",
        "tsInputMethodCharacterRepertoireKey": ["Latn"],
    }
    hashes = {}
    info_path = out / TOUCH_INFO
    info_path.parent.mkdir(parents=True, exist_ok=True)
    info_bytes = plistlib.dumps(info)
    info_path.write_bytes(info_bytes)
    hashes[TOUCH_INFO] = hashlib.sha256(info_bytes).hexdigest()

    for lang, rel in (("zh-Hans", TOUCH_ZH_STRINGS), ("en", TOUCH_EN_STRINGS)):
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        raw = plistlib.dumps({"CFBundleDisplayName": TITLE[lang], "CFBundleName": TITLE[lang]})
        dest.write_bytes(raw)
        hashes[rel] = hashlib.sha256(raw).hexdigest()
    return hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=build.ROOT / ".cache/pad-metal-linux")
    parser.add_argument("--output", type=Path, default=build.ROOT / "out/power-caihong/pad-osk")
    args = parser.parse_args()
    work, out = args.work.resolve(), args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)

    llvm = work / "llvm-apt/sysroot/usr"
    sdk = work / "sdk-extract/Library/Developer/CommandLineTools/SDKs/MacOSX27.2.sdk"
    tools = work / "bin"
    llvm_bin = llvm / "lib/llvm-24/bin"
    env = dict(
        os.environ,
        PATH=f"{tools}:{os.environ['PATH']}",
        PAD_METAL_SDK=str(sdk),
        PAD_METAL_BIN=str(tools),
        PAD_METAL_LLVM=str(llvm_bin),
        LD_LIBRARY_PATH=f"{llvm}/lib/x86_64-linux-gnu:{llvm}/lib/llvm-24/lib",
    )

    common_defs = (
        f'-DTOUCH_KEYBOARD_ID="{TOUCH_IDENT}"',
        f'-DTOUCH_KEYBOARD_PRODUCT="{TOUCH_NAME}"',
        f'-DTOUCH_KEYBOARD_APP="/{TOUCH_APP}"',
    )

    # 1. 编译并签名 pad-osk 仲裁代理
    osk_bin = out / BINARY
    osk_bin.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            tools / "clang", "-target", "arm64e-apple-macos27.0", "-isysroot", sdk,
            "-O2", "-Wall", "-Wextra", "-Werror", "-fobjc-arc", "-fblocks",
            "-I" + str(SRC.parent), "-Wno-unused-parameter", *common_defs,
            "-framework", "AppKit", "-framework", "Carbon", "-framework", "CoreGraphics",
            "-framework", "Foundation", "-framework", "CoreFoundation", "-framework", "IOKit",
            "-o", osk_bin, SRC,
        ],
        env=env,
        check=True,
    )
    subprocess.run([llvm_bin / "llvm-strip", "-x", osk_bin], env=env, check=True)
    ldid_bin = tools / "ldid-metal"
    real_signer = ldid_bin.is_file() and osk_bin.is_file() and b"__LINKEDIT" in osk_bin.read_bytes()[:4096]
    subprocess.run(
        [tools / "ldid-metal", f"-S{SRC.with_name('entitlements.plist')}", "-Hsha256", f"-I{IDENT}", osk_bin],
        env=env,
        check=True,
    )
    if real_signer:
        build.resign_macho_adhoc(
            osk_bin,
            IDENT,
            entitlements_plist=SRC.with_name("entitlements.plist"),
            main_binary=True,
        )
    osk_info = build.verify_macho_cdhash(osk_bin.read_bytes(), IDENT, require_execseg=real_signer)

    # 2. 先写出触控键盘资源与 CodeResources 密封清单，再编译并整包签名 PadTouchKeyboard.app
    files = {BINARY: osk_info["sha256"]}
    plist_dest = out / PLIST
    plist_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SRC.with_name(plist_dest.name), plist_dest)
    files[PLIST] = hashlib.sha256(plist_dest.read_bytes()).hexdigest()
    files.update(_write_touch_bundle_resources(out))
    touch_seal = build.write_bundle_code_resources(out / TOUCH_APP / "Contents")
    files[TOUCH_CODE_RESOURCES] = hashlib.sha256(touch_seal.read_bytes()).hexdigest()

    touch_bin = out / TOUCH_BINARY
    touch_bin.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            tools / "clang++", "-target", "arm64e-apple-macos27.0", "-isysroot", sdk,
            "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", "-fobjc-arc", "-fblocks",
            "-I" + str(SRC.parent), "-I" + str(SRC.parent / "engine"), "-I" + str(TOUCH_APP_DIR),
            "-Wno-unused-parameter", "-Wno-deprecated-declarations", *common_defs,
            "-framework", "AppKit", "-framework", "ApplicationServices",
            "-framework", "Carbon", "-framework", "CoreGraphics",
            "-framework", "Foundation", "-framework", "CoreFoundation", "-framework", "IOKit",
            "-framework", "InputMethodKit", "-framework", "QuartzCore",
            "-o", touch_bin, *TOUCH_SRCS,
        ],
        env=env,
        check=True,
    )
    subprocess.run([llvm_bin / "llvm-strip", "-x", touch_bin], env=env, check=True)
    subprocess.run(
        [
            tools / "ldid-metal",
            f"-S{SRC.with_name('touch-entitlements.plist')}",
            "-Hsha256",
            f"-I{TOUCH_IDENT}",
            f"-E1:{out / TOUCH_INFO}",
            f"-E3:{touch_seal}",
            touch_bin,
        ],
        env=env,
        check=True,
    )
    touch_slots = {1: (out / TOUCH_INFO).read_bytes(), 3: touch_seal.read_bytes()}
    if real_signer:
        build.resign_macho_adhoc(
            touch_bin,
            TOUCH_IDENT,
            entitlements_plist=SRC.with_name("touch-entitlements.plist"),
            special_slots=touch_slots,
            main_binary=True,
        )
    touch_info = build.verify_macho_cdhash(
        touch_bin.read_bytes(),
        TOUCH_IDENT,
        special_slots={**touch_slots, 2: build.EMPTY_REQUIREMENTS_BLOB} if real_signer else touch_slots,
        require_execseg=real_signer,
    )
    files[TOUCH_BINARY] = touch_info["sha256"]

    report = dict(
        built=True,
        target="macos27",
        source=SRC.relative_to(build.ROOT).as_posix(),
        **osk_info,
        extra_binaries={
            TOUCH_BINARY: {
                "ident": TOUCH_IDENT,
                "cdhash": touch_info["cdhash"],
                "sha256": touch_info["sha256"],
                "bytes": touch_info["bytes"],
            }
        },
        extra_cdhashes=[touch_info["cdhash"]],
        files=files,
    )
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"pad-osk 构建完成，CDHash {osk_info['cdhash']}；PadTouchKeyboard CDHash {touch_info['cdhash']}")


if __name__ == "__main__":
    main()
