#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""组装、审计 OPD2404 发布目录，只有显式指定 --publish 才调用 GitHub CLI。"""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from installer import prebuilt
from installer.assemble import PRELINK_FILES, derive_device_identity, validate_prelink_inputs
from installer.prebuilt import ComplianceError
from scripts import build_pad_companion, stage_pad_dualmode as stage
from tools.build_installer_img import RUNTIME, extract_ramdisk_file, inspect_installer_img

PROFILE = "profiles/os/macos-27.3-26C5035r/profile.toml"
KIT = "kits/XnuPrelink"
HOST_TOOLS = {"mkapfs", "apfsck", "lzfse"}


def _audit_name(name):
    prebuilt.audit_member_name(name)
    if any(p.casefold() in {"private", "firmware", ".git", "__pycache__", ".env"}
           for p in PurePosixPath(name).parts):
        raise ComplianceError(f"禁止发布 {name}")


def _copy(source, target):
    source = Path(source)
    _audit_name(source.name)
    if source.is_symlink() or not source.is_file():
        raise ComplianceError(f"需要普通文件 {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(source, target)


def _audit_adt(boot):
    data = (boot / "kernel.macho.adt").read_bytes()
    offsets = json.loads((boot / "identity-offsets.json").read_bytes())
    prebuilt.audit_adt_template(data, offsets)


def _stage_boot(boot, stage0, uefi, adt, identity_offsets, unixnu_toml, root_policies):
    for source, name in ((stage0, "stage0.bin"), (uefi, "uefi.bin"), (adt, "kernel.macho.adt"),
                         (identity_offsets, "identity-offsets.json"), (unixnu_toml, "unixnu.toml"),
                         (root_policies, "root-policies.bin")):
        _copy(source, boot / name)
    _audit_adt(boot)
    prebuilt.audit_boot_config((boot / "unixnu.toml").read_bytes().decode("utf-8"))
    for table in Path(root_policies).parent.glob("*.vroot"):
        _copy(table, boot / table.name)
    try:
        prebuilt.root_policy.load(boot / "root-policies.bin")
    except ValueError as exc:
        raise ComplianceError(str(exc)) from exc


def _stage_kernel(dest, kernel, startup_json, unixnu_root):
    kernel = Path(kernel)
    _audit_name(kernel.name)
    if not kernel.name.startswith("mach."):
        raise ValueError("需要未预链接的 mach.* 原生内核")
    _copy(kernel, dest / kernel.name)
    prebuilt.measure_kernel(dest)
    _copy(startup_json, dest / "startup.o.json")
    core = Path(unixnu_root) if unixnu_root else ROOT / "sources/UniXNU"
    if not (core / PROFILE).is_file():
        raise ValueError("内核包需要配套 OS 配置，请指定 --unixnu-root")
    for rel in PRELINK_FILES:
        _copy(ROOT / "tools/xnuprelink" / rel, dest / "prelink" / KIT / rel)
    _copy(core / PROFILE, dest / "prelink" / PROFILE)
    validate_prelink_inputs(dest.parent)


def _stage_userland(dest, addon, cdhashes, boot_switch, companion, osk, wifi_service=None,
                    powerd=None, torch=None, rotated=None, audio_hal=None, video_service=None):
    addon = Path(addon)
    prebuilt.audit_prebuilt_tree(addon, kind="userland")
    replaced = tuple(spec.BUNDLE_REL + "/" for spec, source in
                     ((stage.audio, audio_hal), (stage.video, video_service)) if source)
    for source in addon.rglob("*"):
        name = source.relative_to(addon).as_posix()
        _audit_name(name)
        if len(name.encode()) >= 160:
            raise ComplianceError(f"NGPUADD2 插件路径过长 {name}")
        if source.is_symlink() or source.is_junction():
            raise ComplianceError(f"插件含链接 {name}")
        # 复用旧插件时，登录项、可执行文件与显式传入的媒体插件均以本次校验的组件为准。
        if (stage.is_legacy_companion_path(name)
                or name in (build_pad_companion.PLIST, build_pad_companion.BINARY)
                or name.startswith(replaced)):
            continue
        if source.is_file():
            _copy(source, dest / "addon" / name)
    # 预置固定 coreos 目录标记，确保旧版在线升级器首次升级即可激活系统名称只读视图。
    coreos_marker_dest = dest / "addon" / stage.COREOS_MARKER
    coreos_marker_dest.parent.mkdir(parents=True, exist_ok=True)
    coreos_marker_dest.write_bytes(b"1\n")
    coreos_marker_dest.chmod(0o644)
    # Account setup is scoped to the new Data volume's seeded user.
    # Do not carry forward the legacy all-users launch daemon from an old addon.
    (dest / "addon" / prebuilt.LEGACY_ACCOUNT_JOB).unlink(missing_ok=True)
    # Reused addons can predate the current reconnect policy.
    job = dest / "addon" / prebuilt.WIFI_SUPPLICANT[-1]
    if job.is_file():
        daemon = plistlib.loads(job.read_bytes())
        daemon["ThrottleInterval"] = 1
        job.write_bytes(plistlib.dumps(daemon))
    _copy(cdhashes, dest / "cdhashes.json")
    hashes = json.loads((dest / "cdhashes.json").read_bytes())
    if not isinstance(hashes, list) or any(not isinstance(h, str) or not re.fullmatch(
            r"[0-9a-fA-F]{40}", h) for h in hashes):
        raise ValueError("cdhashes.json 需要包含 40 位十六进制摘要的列表")
    supplicant_hash = prebuilt.supplicant_cdhash(dest / "addon")
    if supplicant_hash not in {h.lower() for h in hashes}:
        hashes.append(supplicant_hash)
    media = {}
    stage.stage_media_into_addon(media, hashes, audio_hal, video_service)
    for name, (mode, data) in media.items():
        _audit_name(name)
        target = dest / "addon" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
    for label, package, validate in (
            ("boot-switch", boot_switch, stage.stage_boot_switch_into_addon),
            ("pad-companion", companion, stage.stage_companion_into_addon),
            ("pad-osk", osk, stage.stage_osk_into_addon),
            ("wifi-service", wifi_service, stage.stage_wifi_service_into_addon),
            ("pad-powerd", powerd, stage.stage_powerd_into_addon),
            ("pad-torch", torch, stage.stage_torch_into_addon),
            ("pad-rotated", rotated, stage.stage_rotated_into_addon)):
        if not package:
            continue
        folder = dest / label
        # 只复制签名流程实际验证过的内容，排除构建目录的中间文件。
        verified = {}
        report = validate(verified, hashes, package, required=True)
        folder.mkdir()
        summary = {key: report[key] for key in ("built", "files", "sha256", "cdhash")}
        if report.get("extra_binaries"):
            summary["extra_binaries"] = report["extra_binaries"]
        if report.get("extra_cdhashes"):
            summary["extra_cdhashes"] = report["extra_cdhashes"]
        (folder / "report.json").write_bytes(json.dumps(summary, sort_keys=True).encode())
        for name, (mode, data) in verified.items():
            _audit_name(name)
            if name.casefold() == "report.json" or len(name.encode()) >= 160:
                raise ComplianceError(f"签名插件路径无效 {name}")
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(mode)
        validate({}, [], folder, required=True)
    (dest / "cdhashes.json").write_text(json.dumps(hashes) + "\n", encoding="utf-8")
    prebuilt.require_board_userland(dest, require_audio_hal=bool(audio_hal),
                                    require_video_service=bool(video_service))


REQUIRED_USERLAND_PACKAGES = (
    ("boot-switch", stage.stage_boot_switch_into_addon),
    ("pad-companion", stage.stage_companion_into_addon),
    ("pad-osk", stage.stage_osk_into_addon),
    ("wifi-service", stage.stage_wifi_service_into_addon),
)

OPTIONAL_USERLAND_PACKAGES = (
    ("pad-powerd", stage.stage_powerd_into_addon),
    ("pad-torch", stage.stage_torch_into_addon),
    ("pad-rotated", stage.stage_rotated_into_addon),
)


def _audit_image(image, *, expected_version=None):
    try:
        info = inspect_installer_img(image, action="install")
    except ValueError as exc:
        raise ComplianceError(str(exc)) from exc
    files = set(info["files"])
    for name in info["files"]:
        _audit_name(name)
    for folder, modules in RUNTIME.items():
        for module in modules:
            rel = f"opt/caihong/{folder}/{module}.py"
            if rel not in files:
                raise ComplianceError(f"发布安装镜像缺少运行时模块 /{rel}")
    try:
        raw_ver = extract_ramdisk_file(image, "opt/caihong/VERSION").decode("utf-8").strip()
    except (ValueError, UnicodeDecodeError) as exc:
        raise ComplianceError(f"发布安装镜像缺少有效的 /opt/caihong/VERSION: {exc}") from exc
    if not raw_ver:
        raise ComplianceError("发布安装镜像内置 VERSION 为空")
    img_version = prebuilt._version(raw_ver)
    if raw_ver != img_version:
        raise ComplianceError("发布安装镜像内置 VERSION 必须使用规范版本号")
    if expected_version is not None and img_version != prebuilt._version(expected_version):
        raise ComplianceError(
            f"发布安装镜像内置版本 {img_version!r} 与发布版本 {prebuilt._version(expected_version)!r} 不一致"
        )


def _extract_macho_cdhash(path: Path) -> str:
    data = path.read_bytes()
    if len(data) < 32 or data[:4] != b"\xcf\xfa\xed\xfe":
        raise ComplianceError(f"发布用户态归档中的 {path.name} 不是有效的 ARM64 Mach-O")
    _, _, _, _, count = struct.unpack_from("<5I", data, 0)
    at = 32
    offset = length = 0
    for _ in range(count):
        if at + 8 > len(data):
            break
        cmd, sz = struct.unpack_from("<2I", data, at)
        if sz < 8 or at + sz > len(data):
            break
        if cmd == 0x1D and sz >= 16:
            offset, length = struct.unpack_from("<2I", data, at + 8)
            break
        at += sz
    if not offset or not length or offset + length > len(data):
        raise ComplianceError(f"发布用户态归档中的 {path.name} 缺少有效代码签名")
    packed = data[offset : offset + length]
    if len(packed) < 12:
        raise ComplianceError(f"发布用户态归档中的 {path.name} 代码签名头不完整")
    smagic, send, entries = struct.unpack_from(">3I", packed, 0)
    if smagic != 0xFADE0CC0 or send > len(packed) or 12 + 8 * entries > len(packed):
        raise ComplianceError(f"发布用户态归档中的 {path.name} 代码签名超级块损坏")
    for slot, pos in struct.iter_unpack(">2I", packed[12 : 12 + 8 * entries]):
        if slot == 0 and pos + 8 <= len(packed):
            clen = struct.unpack_from(">I", packed, pos + 4)[0]
            if clen >= 8 and pos + clen <= len(packed):
                return hashlib.sha256(packed[pos : pos + clen]).hexdigest()[:40]
    raise ComplianceError(f"发布用户态归档中的 {path.name} 缺少 CodeDirectory")


def _say(message):
    try:
        print(message)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(message.encode(enc, errors="replace").decode(enc, errors="replace"))


def _audit_userland_archive(archive_path, *, require_all_packages=False,
                            require_audio_hal=False, require_video_service=False,
                            kernel_path=None):
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        prebuilt.extract_archive(archive_path, dest, kind="userland")
        prebuilt.require_board_userland(dest, require_audio_hal=require_audio_hal,
                                        require_video_service=require_video_service)
        cdhashes_path = dest / "cdhashes.json"
        if not cdhashes_path.is_file():
            raise ComplianceError("发布用户态归档缺少 cdhashes.json")
        hashes = json.loads(cdhashes_path.read_bytes())
        if not isinstance(hashes, list) or any(
                not isinstance(h, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", h) for h in hashes):
            raise ComplianceError("发布用户态归档 cdhashes.json 格式无效")
        hash_set = {h.lower() for h in hashes}
        gpu_bundle = dest / "addon/GPUBundles/NativeAdrenoMetal.bundle"
        if require_all_packages and not gpu_bundle.is_dir():
            raise ComplianceError("发布用户态归档缺少 GPUBundles/NativeAdrenoMetal.bundle")
        if gpu_bundle.is_dir():
            gpu_bin = gpu_bundle / "Contents/MacOS/NativeAdrenoMetal"
            if not gpu_bin.is_file() or gpu_bin.is_symlink():
                raise ComplianceError("发布用户态归档缺少 NativeAdrenoMetal 主程序")
            gpu_cdhash = _extract_macho_cdhash(gpu_bin).lower()
            if gpu_cdhash not in hash_set:
                raise ComplianceError("发布用户态归档中 NativeAdrenoMetal 的 CDHash 未收录在 cdhashes.json 中")
            publish_marker = dest / "addon/GPUBundles/NativeAdrenoMetal.publish"
            if not publish_marker.is_file() or publish_marker.is_symlink() or publish_marker.stat().st_size == 0:
                raise ComplianceError("发布用户态归档缺少 GPUBundles/NativeAdrenoMetal.publish 激活标记")
            if (gpu_bundle / "Contents/MacOS/libvulkan_freedreno.dylib").exists():
                raise ComplianceError("发布用户态归档混入已淘汰的 libvulkan_freedreno.dylib")
        for label, validate in REQUIRED_USERLAND_PACKAGES:
            folder = dest / label
            if not folder.is_dir():
                if require_all_packages:
                    raise ComplianceError(f"发布用户态归档缺少必需的签名组件 {label}")
                continue
            verified = {}
            report = validate(verified, hashes, folder, required=True)
            all_hashes = [report["cdhash"], *(report.get("extra_cdhashes") or ())]
            if any(h.lower() not in hash_set for h in all_hashes):
                raise ComplianceError(f"发布用户态组件 {label} 的 CDHash 未收录在 cdhashes.json 中")
        for label, validate in OPTIONAL_USERLAND_PACKAGES:
            folder = dest / label
            if not folder.is_dir():
                continue
            verified = {}
            report = validate(verified, hashes, folder, required=True)
            if report["cdhash"].lower() not in hash_set:
                raise ComplianceError(f"发布用户态可选组件 {label} 的 CDHash 未收录在 cdhashes.json 中")
        if kernel_path is not None and (dest / "addon" / stage.video.BUNDLE_REL).is_dir():
            try:
                stage.video.require_iris_host(kernel_path)
            except ValueError as exc:
                raise ComplianceError(str(exc)) from exc


def verify_release(directory, *, require_audio_hal=False, require_video_service=False):
    directory = Path(directory)
    allowed = {prebuilt.SUMS_NAME, prebuilt.MANIFEST_NAME, prebuilt.INSTALLER_NAME,
               *prebuilt.ARCHIVE_NAMES.values()}
    for path in directory.iterdir():
        if path.name not in allowed or path.is_symlink() or not path.is_file():
            raise ComplianceError(f"发布目录存在未授权文件 {path.name}")
    manifest = prebuilt.verify_release_dir(directory, audit=True)
    if not {"boot", "kernel", "userland"} <= manifest["archives"].keys():
        raise ComplianceError("发布目录缺少引导、内核或用户态归档")
    with tempfile.TemporaryDirectory() as tmp:
        stage_root = Path(tmp)
        prebuilt.extract_archive(directory / manifest["archives"]["kernel"]["filename"],
                                 stage_root / "kernel", kind="kernel")
        _, _, kernel_mach = validate_prelink_inputs(stage_root)
        _audit_userland_archive(
            directory / manifest["archives"]["userland"]["filename"],
            require_all_packages=True,
            require_audio_hal=require_audio_hal, require_video_service=require_video_service,
            kernel_path=kernel_mach,
        )
    with prebuilt._audited(directory / manifest["archives"]["boot"]["filename"], "boot") as (_, members):
        names = {m.name for m in members if m.isfile()}
        if not {"kernel.macho.adt", "identity-offsets.json"} <= names:
            raise ComplianceError("发布目录启动包缺少 kernel.macho.adt 或 identity-offsets.json")
    has_installer = "installer" in manifest
    if has_installer:
        _audit_image(directory / prebuilt.INSTALLER_NAME, expected_version=manifest["version"])
    return manifest


def _publish(directory, version, manifest):
    tag = "v" + version
    names = [prebuilt.SUMS_NAME, prebuilt.MANIFEST_NAME]
    names.extend(entry["filename"] for entry in manifest["archives"].values())
    if "installer" in manifest:
        names.append(prebuilt.INSTALLER_NAME)
    assets = [str((directory / name).resolve()) for name in sorted(names)]
    gh = ["gh", "release"]
    is_prerelease = "-" in version.split("+", 1)[0]
    if subprocess.run([*gh, "view", tag], cwd=ROOT, stdout=subprocess.DEVNULL).returncode:
        cmd = [*gh, "create", tag, "--title", tag, "--generate-notes"]
        if is_prerelease:
            cmd.append("--prerelease")
        subprocess.run([*cmd, *assets], cwd=ROOT, check=True)
    else:
        subprocess.run([*gh, "upload", tag, *assets, "--clobber"], cwd=ROOT, check=True)


def build_release(*, uefi, adt, identity_offsets, unixnu_toml, root_policies, kernel, startup_json,
                  userland_addon, cdhashes, stage0=None, build_stage0=False, cross_prefix="aarch64-linux-gnu-",
                  unixnu_root=None, boot_switch=None, companion=None, osk=None, wifi_service=None,
                  powerd=None, torch=None, rotated=None, host_tools=None, installer_img=None, version=None,
                  output=None, publish=False, audio_hal=None, video_service=None):
    """返回已通过目录审计的 prebuilt-manifest；默认输出到 out/release/v<版本>。"""
    version = prebuilt._version(version)
    output = Path(output) if output else ROOT / "out/release" / ("v" + version)
    if bool(stage0) == bool(build_stage0):
        raise ValueError("请选择 --stage0 或 --build-stage0 之一")
    if installer_img:
        _audit_image(installer_img, expected_version=version)
    if output.exists() and any(output.iterdir()):
        verify_release(output)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        if build_stage0:
            stage0 = work / "compiled/stage0.bin"
            subprocess.run(["make", "-C", ROOT / "boot/stage0", "CROSS=" + cross_prefix,
                            "CC=" + cross_prefix + "gcc", "OBJCOPY=" + cross_prefix + "objcopy",
                            "OBJDUMP=" + cross_prefix + "objdump", "TARGET_FLAGS=",
                            "OUT=" + str(stage0.parent)], check=True)
        stages = {kind: work / kind for kind in ("boot", "kernel", "userland")}
        _stage_boot(stages["boot"], stage0, uefi, adt, identity_offsets, unixnu_toml, root_policies)
        _stage_kernel(stages["kernel"], kernel, startup_json, unixnu_root)
        _stage_userland(stages["userland"], userland_addon, cdhashes, boot_switch, companion, osk, wifi_service,
                        powerd=powerd, torch=torch, rotated=rotated, audio_hal=audio_hal,
                        video_service=video_service)
        addon = stages["userland"] / "addon"
        has_audio = (addon / stage.audio.BUNDLE_REL).is_dir()
        has_video = (addon / stage.video.BUNDLE_REL).is_dir()
        if has_video:
            stage.video.require_iris_host(stages["kernel"] / Path(kernel).name)
        if host_tools:
            dest = stages["host_tools"] = work / "host_tools"
            for tool in Path(host_tools).iterdir():
                _audit_name(tool.name)
                if tool.name not in HOST_TOOLS:
                    raise ComplianceError(f"未知的主机工具 {tool.name}")
                _copy(tool, dest / tool.name)
                (dest / tool.name).chmod(0o755)
        # 普通归档默认只扫描文件名含 kernel 或 mach. 的条目。发布时也防止改名夹带。
        for kind, folder in stages.items():
            if kind != "kernel":
                prebuilt.audit_prebuilt_tree(folder, kind="kernel")
        prebuilt.pack_release(stages, output, version=version, installer_img=installer_img)
    manifest = verify_release(output, require_audio_hal=has_audio, require_video_service=has_video)
    if publish:
        _publish(output, version, manifest)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", type=Path)
    parser.add_argument("--version")
    parser.add_argument("--cross-prefix", default="aarch64-linux-gnu-")
    parser.add_argument("--publish", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--stage0", type=Path)
    group.add_argument("--build-stage0", action="store_true")
    required = ("uefi", "adt", "identity-offsets", "unixnu-toml", "root-policies", "kernel",
                "startup-json", "userland-addon", "cdhashes")
    for name in (*required, "output", "unixnu-root", "boot-switch", "companion", "osk", "wifi-service",
                 "powerd", "torch", "rotated", "audio-hal", "video-service", "host-tools", "installer-img"):
        parser.add_argument("--" + name, type=Path)
    options = vars(parser.parse_args(argv))
    directory = options.pop("verify_only")
    if directory:
        if options["publish"]:
            parser.error("--verify-only 与 --publish 互斥")
        manifest = verify_release(directory)
    else:
        for name in required:
            if not options[name.replace("-", "_")]:
                parser.error("缺少 --" + name)
        manifest = build_release(**options)
    _say(f"发布审计通过 v{manifest['version']}，共 {len(manifest['archives'])} 个归档")


if __name__ == "__main__":
    main()
