#!/usr/bin/env python3
"""Cross-compile and sign the OPD2404 CoreAudio HAL AudioServerPlugIn bundle on Linux."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import subprocess
from pathlib import Path

if __package__:
    from . import build_pad_boot_switch as signing
else:
    import build_pad_boot_switch as signing

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".cache/pad-metal-linux"
SHENG = ROOT / "sources/UniXNU-sheng"
SRC = ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c"
OUT = ROOT / "out/power-caihong/audio-hal"
BUNDLE_REL = "Library/Audio/Plug-Ins/HAL/OPD2404Audio.driver"
IDENT = "org.unixnu.opd2404.audio"
BINARY = f"{BUNDLE_REL}/Contents/MacOS/OPD2404Audio"
PLIST = f"{BUNDLE_REL}/Contents/Info.plist"
SEAL = f"{BUNDLE_REL}/Contents/_CodeSignature/CodeResources"


def build_bundle(out, src, bundle, info, flags):
    """Build board-owned arm64e HAL and VideoToolbox plug-ins with the same SDK."""
    contents = out / bundle / "Contents"
    binary = contents / "MacOS" / info["CFBundleExecutable"]
    binary.parent.mkdir(parents=True, exist_ok=True)
    ident = info["CFBundleIdentifier"]
    llvm = WORK / "llvm-apt/sysroot/usr"
    sdk = WORK / "sdk-extract/Library/Developer/CommandLineTools/SDKs/MacOSX27.2.sdk"
    bindir = WORK / "bin"
    env = dict(
        os.environ,
        PATH=f"{bindir}:{os.environ['PATH']}",
        PAD_METAL_SDK=str(sdk),
        PAD_METAL_BIN=str(bindir),
        PAD_METAL_LLVM=str(llvm / "lib/llvm-24/bin"),
        LD_LIBRARY_PATH=f"{llvm}/lib/x86_64-linux-gnu:{llvm}/lib/llvm-24/lib",
    )

    subprocess.run(
        [
            str(bindir / "clang"),
            "-target", "arm64e-apple-macos27.0",
            "-isysroot", str(sdk),
            "-I", str(ROOT / "package"),
            *flags,
            "-O2", "-g0",
            "-Wall", "-Wextra", "-Werror",
            "-bundle",
            "-fvisibility=hidden",
            "-framework", "CoreFoundation",
            "-o", str(binary),
            str(src),
        ],
        env=env,
        check=True,
    )
    subprocess.run([llvm / "lib/llvm-24/bin/llvm-strip", "-x", binary], env=env, check=True)
    subprocess.run([bindir / "ldid-metal", "-S", "-Hsha256", f"-I{ident}", binary], env=env, check=True)
    plist = contents / "Info.plist"
    plist.write_bytes(plistlib.dumps(info))
    seal = signing.write_bundle_code_resources(contents)
    slots = {1: plist.read_bytes(), 3: seal.read_bytes()}
    signed = signing.resign_macho_adhoc(binary, ident, special_slots=slots, main_binary=False)
    meta = signing.verify_macho_cdhash(signed, ident, bundle=True, special_slots=slots, require_execseg=True)
    files = {f.relative_to(out).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
             for f in (binary, plist, seal)}
    report = dict(built=True, target="macos27", source=src.relative_to(ROOT).as_posix(),
                  bundle=bundle, files=files, **meta)
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{bundle} cdhash={meta['cdhash']} bytes={meta['bytes']}")


def main() -> None:
    info = plistlib.loads((SHENG / "hal/Info.plist").read_bytes())
    info["CFBundleExecutable"] = "OPD2404Audio"
    info["CFBundleIdentifier"] = IDENT
    info["CFBundleName"] = "OPD2404Audio"
    info["CFBundleSupportedPlatforms"] = ["MacOSX"]
    info.pop("MinimumOSVersion", None)
    info["LSMinimumSystemVersion"] = "27.0"
    build_bundle(OUT, SRC, BUNDLE_REL, info, ["-I", str(SHENG / "package"), "-framework", "IOKit"])


if __name__ == "__main__":
    main()
