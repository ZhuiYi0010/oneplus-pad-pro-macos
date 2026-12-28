#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build the OPD2404 VideoToolbox factory for sandboxed decoding on 26C62."""

from __future__ import annotations

if __package__:
    from .build_pad_audio_hal import ROOT, build_bundle
else:
    from build_pad_audio_hal import ROOT, build_bundle

SRC = ROOT / "drivers/PadIrisVideoService.c"
OUT = ROOT / "out/power-caihong/video-service"
IDENT = "org.unixnu.opd2404.iris"
NAME = "PadIrisVideoService"
BUNDLE_REL = f"video-plugins/{NAME}.bundle"
BINARY = f"{BUNDLE_REL}/Contents/MacOS/{NAME}"
PLIST = f"{BUNDLE_REL}/Contents/Info.plist"
SEAL = f"{BUNDLE_REL}/Contents/_CodeSignature/CodeResources"

# Only the profiles admitted by the IRIS33 host. The in-process entries have
# rating 400 and remain preferred when the client can open them directly.
PROFILES = {"avc1": [66, 77, 100], "hvc1": [1, 2], "vp09": [0, 2], "av01": [0]}


def require_iris_host(kernel):
    """A prebuilt mach.* must contain the host inventory and the Data binding."""
    image = kernel.read_bytes()
    if (b"/private/var/ngpu/video-plugins" not in image or
            any(b"com.unixnu.videodecoder.iris." + codec not in image
                for codec in (b"avc", b"hevc", b"vp9", b"av1"))):
        raise ValueError("VideoToolbox service requires an --iris33 kernel with the video plug-in binding")


def info_plist():
    entries = []
    for codec, profiles in PROFILES.items():
        entries.append(dict(
            CMClassID="com.apple.videotoolbox.videodecoder",
            CMClassImplementationID=f"{IDENT}.{codec}",
            CMClassImplementationName=f"OPD2404 IRIS33 {codec}",
            CMClassImplementationVersion=1,
            CMExecutableArchitectures=["arm64e"],
            CMFactoryFunction="PadIrisCreateDecoder",
            CMMatchingInfo=dict(
                VTCodecType=[codec], VTIsHardwareAccelerated=True, VTRating=300,
                VTDecoderCapabilities=dict(
                    VTSupportedProfiles=profiles,
                    VTPerProfileSupport={str(p): dict(VTIsHardwareAccelerated=True) for p in profiles},
                ),
            ),
        ))
    return dict(CFBundleExecutable=NAME, CFBundleIdentifier=IDENT, CFBundleName=NAME,
                CFBundlePackageType="BNDL", CFBundleSupportedPlatforms=["MacOSX"],
                CFBundleInfoDictionaryVersion="6.0", CFBundleVersion="1",
                LSMinimumSystemVersion="27.0", CMClassImplementations=entries)


if __name__ == "__main__":
    build_bundle(OUT, SRC, BUNDLE_REL, info_plist(), ["-framework", "VideoToolbox"])
