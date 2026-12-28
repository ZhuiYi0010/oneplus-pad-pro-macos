#!/usr/bin/env python3
"""Install the board-owned platform and original inputs in its isolated UEFI tree."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(os.environ.get("UNIXNU_DEVICE", Path(__file__).resolve().parents[1])).resolve()
REVISION = "fb4efb37b4ac289ce83ad94c7acb73defb87955c"
PATCHES = ROOT / "firmware/patches"
DARWIN_PATCHES = (
    "darwinboot-dxe-console.patch", "darwinboot-opd2404-window.patch",
    "darwinboot-opd2404-log.patch", "darwinboot-opd2404-handoff.patch",
    "darwinboot-opd2404-watchdog.patch", "darwinboot-opd2404-ram-aperture.patch",
    "darwinboot-opd2404-display-watchdog.patch", "darwinboot-opd2404-prev-slot.patch",
)
UNIXNU_PATCH = "unixnu-opd2404-boot-guard.patch"
MU_PATCH = "mu-entry-fdt.patch"
SHIM_PATCH = "bootshim-image-size.patch"
GIC_PATCH = "opd2404-gic-unhandled-interrupt.patch"
GIC_SOURCE = Path("ArmPkg/Drivers/ArmGicDxe/GicV3/ArmGicV3Dxe.c")


def list_firmware_patches():
    return [PATCHES / name for name in (*DARWIN_PATCHES, UNIXNU_PATCH, MU_PATCH, SHIM_PATCH, GIC_PATCH)]


def apply_gic_patch(basecore, *, verify_only=False):
    """仅规范化副本，完整匹配正向或已应用的补丁后才更新 Mu_Basecore。"""
    source = basecore / GIC_SOURCE
    original = source.read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        target = work / GIC_SOURCE
        target.parent.mkdir(parents=True)
        target.write_bytes(original.replace(b"\r\n", b"\n"))
        cmd = ["git", "-c", "core.autocrlf=false", "apply"]
        patch = str(PATCHES / GIC_PATCH)
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(work.parent))
        applied = subprocess.run([*cmd, "--reverse", "--check", patch], cwd=work,
                                 env=env, stderr=subprocess.DEVNULL)
        if applied.returncode != 0:
            subprocess.run([*cmd, patch], cwd=work, env=env, check=True)
        result = target.read_bytes()
        if not verify_only and result != original:
            source.write_bytes(result)


def apply_package(source, dest, patches):
    """在独立副本上严格匹配全部上下文，成功后才覆盖暂存目录。"""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        package = work / source.name
        shutil.copytree(source, package)
        # 只在副本中统一源码换行，保留上游工作树及二进制资源。
        for target in package.rglob("*"):
            if target.suffix in (".c", ".h", ".inf") and target.is_file():
                data = target.read_bytes()
                if b"\r\n" in data:
                    target.write_bytes(data.replace(b"\r\n", b"\n"))
        for name in patches:
            patch = PATCHES / name
            subprocess.run(["git", "-c", "core.autocrlf=false", "apply", str(patch)],
                           cwd=work, check=True, env=dict(os.environ, GIT_CEILING_DIRECTORIES=str(work.parent)))
        if dest is not None:
            shutil.copytree(package, dest / source.name, dirs_exist_ok=True)


def _say(message):
    try:
        print(message)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(message.encode(enc, errors="replace").decode(enc, errors="replace"))


def _git_env_for_root(root: Path) -> dict[str, str]:
    """在 WSL2 下读取 Windows 创建的 Git worktree .git 文件时，自动转换盘符路径为 /mnt/<drive>/...。"""
    env = os.environ.copy()
    if os.name != "posix" or env.get("GIT_DIR"):
        return env
    dot_git = root / ".git"
    if not dot_git.is_file():
        return env
    try:
        text = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return env
    if not text.startswith("gitdir:"):
        return env
    raw_dir = text.split(":", 1)[1].strip()
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", raw_dir)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/")
        wsl_git_dir = Path(f"/mnt/{drive}/{rest}")
        if wsl_git_dir.exists():
            env["GIT_DIR"] = str(wsl_git_dir)
            env["GIT_WORK_TREE"] = str(root)
    return env


def verify_patches():
    patches = list_firmware_patches()
    git_env = _git_env_for_root(ROOT)
    for patch in patches:
        data = patch.read_bytes()
        if b"\r" in data or not data.endswith(b"\n"):
            raise ValueError(f"{patch.name} 必须使用 LF 换行")
        # 让 git 解析各文件及区块长度，包括没有源码时的离线检查。
        stats = subprocess.check_output(["git", "apply", "--numstat", str(patch)], cwd=ROOT, env=git_env)
        if not stats.strip() or b"--- a/" not in data or b"+++ b/" not in data:
            raise ValueError(f"{patch.name} 缺少统一差异头")
    _say(f"已校验 {len(patches)} 个补丁的格式和 LF 换行")
    for source, series in package_series():
        if source.is_dir():
            apply_package(source, None, series)
            _say(f"{source.name} 已完整应用 {len(series)} 个补丁")
        else:
            _say(f"{source.name} 未检出，仅检查补丁格式")
    basecore = ROOT / "sources/uefi-caihong/Mu_Basecore"
    if (basecore / GIC_SOURCE).is_file():
        apply_gic_patch(basecore, verify_only=True)
        _say("Mu_Basecore GIC 补丁上下文已校验")
    else:
        _say("Mu_Basecore 未检出，仅检查补丁格式")


def package_series():
    tree = ROOT / "sources/UniXNU"
    return ((tree / "drivers/DarwinBoot/DarwinBootPkg", DARWIN_PATCHES),
            (tree / "package/UniXNUPkg", (UNIXNU_PATCH,)))


def stage_bridge_headers(pkg):
    include = pkg / "Include"
    for name in ("stage0/handoff.h", "guard/boot_guard.h", "picker_ui.h", "handoff_policy.h", "ui_assets.h"):
        target = include / "PadBoot" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "boot" / name, target)
    (include / "Library").mkdir(exist_ok=True)
    for name in ("PadBootBridgeLib.h", "PadUiPicker.h"):
        shutil.copy2(pkg / "Library/PadBootBridgeLib" / name, include / "Library")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-patches", action="store_true", help="仅在临时目录中验证固件补丁")
    if parser.parse_args().verify_patches:
        verify_patches()
        return
    path = os.environ.get("UNIXNU_UEFI")
    if not path:
        raise SystemExit("Pass the isolated caihong firmware checkout through UNIXNU_UEFI")
    uefi = Path(path).resolve()
    revision = subprocess.check_output(["git", "-C", uefi, "rev-parse", "HEAD"], text=True).strip()
    if revision != REVISION:
        raise SystemExit("Firmware source differs from the reviewed Mu-Silicium revision")
    if uefi != ROOT / "sources/uefi-caihong":
        raise SystemExit("Use this board's isolated sources/uefi-caihong checkout")
    owned = ROOT / "firmware"
    for directory in ("Platforms", "Resources"):
        shutil.copytree(owned / directory, uefi / directory, dirs_exist_ok=True)
    loader = uefi / "BoardDarwinBoot"
    stage_bridge_headers(uefi / "Platforms/OnePlus/caihongPkg")
    for source, series in package_series():
        apply_package(source, loader, series)
    shutil.copy2(owned / "Platforms/OnePlus/caihongPkg/Include/PadHandoffWatchdog.h",
                 loader / "DarwinBootPkg/Driver/PadHandoffWatchdog.h")
    sec = uefi / "Silicon/Silicium/SiliciumPkg/Sec/Sec.c"
    if "gSecEntryArg0" not in sec.read_text():
        # This Mu snapshot checks these files out with CRLF; the published
        # caihong integration patch uses LF. Normalize only its four inputs.
        for name in ("Sec/AArch64/ModuleEntryPoint.S", "Sec/Sec.c", "Sec/Sec.inf", "SiliciumPkg.dec"):
            target = uefi / "Silicon/Silicium/SiliciumPkg" / name
            data = target.read_bytes()
            if b"\r\n" in data:
                target.write_bytes(data.replace(b"\r\n", b"\n"))
        subprocess.run(["git", "apply", str(PATCHES / MU_PATCH)], cwd=uefi, check=True)
    shim = uefi / "BootShim/BootShim.S"
    if "FD_SIZE + (_Payload - _Head)" not in shim.read_text():
        subprocess.run(["git", "apply", str(PATCHES / SHIM_PATCH)], cwd=uefi, check=True)
    apply_gic_patch(uefi / "Mu_Basecore")
    subprocess.run([sys.executable, ROOT / "scripts/import_pad_firmware.py", "--uefi", uefi], check=True)
    subprocess.run([sys.executable, ROOT / "scripts/compose_pad_dtb.py"], check=True)
    print("caihong platform, stock firmware and shared initrd/FDT integration prepared.")


if __name__ == "__main__":
    main()
