#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""组装、审计 OPD2404 发布目录，只有显式指定 --publish 才调用 GitHub CLI。"""

import argparse
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from installer import prebuilt
from installer.assemble import derive_device_identity
from installer.prebuilt import ComplianceError
from scripts import stage_pad_dualmode as stage
from tools.build_installer_img import inspect_installer_img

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
    from installer.assemble import _encode_identity_field, _walk_adt

    data = (boot / "kernel.macho.adt").read_bytes()
    offsets = json.loads((boot / "identity-offsets.json").read_bytes())
    # 和安装时 _stamp 使用同一套全部 6 项字段及二进制宽度，额外拒绝重叠或偏离真实属性的槽位。
    fields = derive_device_identity("template")
    if not isinstance(offsets, dict) or offsets.keys() != fields.keys():
        raise ComplianceError("ADT 身份字段与板级定义不符")
    used = set()
    for name, sample in fields.items():
        width = len(_encode_identity_field(name, sample))
        if not isinstance(offsets[name], list) or not offsets[name]:
            raise ComplianceError(f"缺少 ADT 身份槽位 {name}")
        for start in offsets[name]:
            if type(start) is not int or start < 0 or start + width > len(data):
                raise ComplianceError(f"ADT 身份槽位越界 {name}")
            slot = range(start, start + width)
            if any(data[start:start + width]) or not used.isdisjoint(slot):
                raise ComplianceError(f"ADT 身份槽位未清零或重叠 {name}")
            used.update(slot)

    # 若模板是真实结构化 Apple Device Tree，进一步核验每个偏移精确命中对应属性且零专有固件残留。
    nodes = {}
    is_structured = False
    try:
        is_structured = _walk_adt(data, 0, (), nodes)[0] == len(data) and ("chosen",) in nodes
    except (ValueError, UnicodeDecodeError):
        is_structured = False
    if is_structured:
        chosen_props = nodes[("chosen",)][3]
        for forbidden in (
            "opd2404-nt36532-fw", "opd2404-nt36532-probe-fw", "opd2404-a750-gmu-fw",
            "opd2404-a750-sqe-fw", "opd2404-a750-zap-fw", "opd2404-bt-rampatch",
            "opd2404-bt-nvm", "opd2404-sensor-registry", "opd2404-rtc-calibration",
        ):
            if forbidden in chosen_props:
                raise ComplianceError(f"模板 ADT 禁止内嵌本机固件或单机校准属性 {forbidden}")

        expected_targets = {
            "board_serial": [((), ("serial-number",))],
            "mlb": [(("chosen",), ("mlb-serial-number", "mlb"))],
            "system_uuid": [(("chosen",), ("system-uuid", "system-id"))],
            "unique_chip_id": [(("chosen",), ("unique-chip-id",))],
            "wifi_mac": [(("chosen",), ("mac-address-wifi0",))],
            "bt_mac": [(("chosen",), ("mac-address-bluetooth0",))],
        }
        if ("arm-io", "bluetooth") in nodes:
            expected_targets["bt_mac"].append((("arm-io", "bluetooth"), ("local-mac-address",)))

        for field_name, required_locations in expected_targets.items():
            width = len(_encode_identity_field(field_name, fields[field_name]))
            actual_offsets = set(offsets[field_name])
            expected_offsets = set()
            for node_path, prop_candidates in required_locations:
                node_props = nodes.get(node_path, (0, 0, 0, {}))[3]
                matched_prop = next((p for p in prop_candidates if p in node_props), None)
                if matched_prop is None:
                    raise ComplianceError(f"模板 ADT 节点 {node_path or '/'} 缺少身份属性 {prop_candidates[0]}")
                p_off, p_len = node_props[matched_prop]
                if p_len < width or any(data[p_off:p_off + p_len]):
                    raise ComplianceError(f"模板 ADT 属性 {matched_prop} 未完整清零或宽度不足")
                expected_offsets.add(p_off)
            if actual_offsets != expected_offsets:
                raise ComplianceError(
                    f"identity-offsets.json 字段 {field_name} 与真实 ADT 属性偏移不一致"
                )


def _stage_boot(boot, stage0, uefi, adt, identity_offsets, unixnu_toml, root_policies):
    for source, name in ((stage0, "stage0.bin"), (uefi, "uefi.bin"), (adt, "kernel.macho.adt"),
                         (identity_offsets, "identity-offsets.json"), (unixnu_toml, "unixnu.toml"),
                         (root_policies, "root-policies.bin")):
        _copy(source, boot / name)
    _audit_adt(boot)
    for table in Path(root_policies).parent.glob("*.vroot"):
        _copy(table, boot / table.name)


def _stage_kernel(dest, kernel, startup_json, unixnu_root):
    kernel = Path(kernel)
    _audit_name(kernel.name)
    if not kernel.name.startswith("mach."):
        raise ValueError("需要未预链接的 mach.* 原生内核")
    _copy(kernel, dest / kernel.name)
    _copy(startup_json, dest / "startup.o.json")
    if unixnu_root:
        core = Path(unixnu_root)
        tools = list((core / KIT).glob("*.py"))
        if not tools:
            raise ValueError("缺少 XnuPrelink Python 工具")
        for tool in tools:
            _copy(tool, dest / "prelink" / KIT / tool.name)
        _copy(core / PROFILE, dest / "prelink" / PROFILE)


def _stage_userland(dest, addon, cdhashes, boot_switch, companion, osk):
    addon = Path(addon)
    prebuilt.audit_prebuilt_tree(addon, kind="userland")
    for source in addon.rglob("*"):
        name = source.relative_to(addon).as_posix()
        _audit_name(name)
        if len(name.encode()) >= 160:
            raise ComplianceError(f"NGPUADD2 插件路径过长 {name}")
        if source.is_symlink() or source.is_junction():
            raise ComplianceError(f"插件含链接 {name}")
        if source.is_file():
            _copy(source, dest / "addon" / name)
    _copy(cdhashes, dest / "cdhashes.json")
    hashes = json.loads((dest / "cdhashes.json").read_bytes())
    if not isinstance(hashes, list) or any(not isinstance(h, str) or not re.fullmatch(
            r"[0-9a-fA-F]{40}", h) for h in hashes):
        raise ValueError("cdhashes.json 需要包含 40 位十六进制摘要的列表")
    for label, package, validate in (
            ("boot-switch", boot_switch, stage.stage_boot_switch_into_addon),
            ("pad-companion", companion, stage.stage_companion_into_addon),
            ("pad-osk", osk, stage.stage_osk_into_addon)):
        if not package:
            continue
        folder = dest / label
        # 只复制签名流程实际验证过的内容，排除构建目录的中间文件。
        verified = {}
        report = validate(verified, hashes, package, required=True)
        folder.mkdir()
        summary = {key: report[key] for key in ("built", "files", "sha256", "cdhash")}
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


def _audit_image(image):
    info = inspect_installer_img(image)
    for name in info["files"]:
        _audit_name(name)


def verify_release(directory):
    directory = Path(directory)
    allowed = {prebuilt.SUMS_NAME, prebuilt.MANIFEST_NAME, prebuilt.INSTALLER_NAME,
               *prebuilt.ARCHIVE_NAMES.values()}
    for path in directory.iterdir():
        if path.name not in allowed or path.is_symlink() or not path.is_file():
            raise ComplianceError(f"发布目录存在未授权文件 {path.name}")
    manifest = prebuilt.verify_release_dir(directory, audit=True)
    if not {"boot", "kernel", "userland"} <= manifest["archives"].keys():
        raise ComplianceError("发布目录缺少引导、内核或用户态归档")
    if "installer" in manifest:
        _audit_image(directory / prebuilt.INSTALLER_NAME)
    return manifest


def _publish(directory, version, manifest):
    tag = "v" + version
    names = [prebuilt.SUMS_NAME, prebuilt.MANIFEST_NAME]
    names.extend(entry["filename"] for entry in manifest["archives"].values())
    if "installer" in manifest:
        names.append(prebuilt.INSTALLER_NAME)
    assets = [str((directory / name).resolve()) for name in sorted(names)]
    gh = ["gh", "release"]
    if subprocess.run([*gh, "view", tag], cwd=ROOT, stdout=subprocess.DEVNULL).returncode:
        subprocess.run([*gh, "create", tag, "--title", tag, "--generate-notes", *assets],
                       cwd=ROOT, check=True)
    else:
        subprocess.run([*gh, "upload", tag, *assets, "--clobber"], cwd=ROOT, check=True)


def build_release(*, uefi, adt, identity_offsets, unixnu_toml, root_policies, kernel, startup_json,
                  userland_addon, cdhashes, stage0=None, build_stage0=False, cross_prefix="aarch64-linux-gnu-",
                  unixnu_root=None, boot_switch=None, companion=None, osk=None, host_tools=None,
                  installer_img=None, version=None, output=None, publish=False):
    """返回已通过目录审计的 prebuilt-manifest；默认输出到 out/release/v<版本>。"""
    version = prebuilt._version(version)
    output = Path(output) if output else ROOT / "out/release" / ("v" + version)
    if bool(stage0) == bool(build_stage0):
        raise ValueError("请选择 --stage0 或 --build-stage0 之一")
    if installer_img:
        _audit_image(installer_img)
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
        _stage_userland(stages["userland"], userland_addon, cdhashes, boot_switch, companion, osk)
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
    manifest = verify_release(output)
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
    for name in (*required, "output", "unixnu-root", "boot-switch", "companion", "osk",
                 "host-tools", "installer-img"):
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
    print(f"发布审计通过 v{manifest['version']}，共 {len(manifest['archives'])} 个归档")


if __name__ == "__main__":
    main()
