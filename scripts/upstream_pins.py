#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在构建主机上检查和更新外部源码锁，安装和升级运行时无需导入此模块。"""

import argparse
import ast
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCKFILE = ROOT / "pins/upstream-sources.lock.toml"
GIT_SHA = re.compile(r"[0-9a-f]{40}")


def load_upstream_lock(path: Path = DEFAULT_LOCKFILE) -> dict[str, dict]:
    """校验完整锁文件，避免仅检查所选来源而忽略其他无效条目。"""
    with Path(path).open("rb") as stream:
        data = tomllib.load(stream)
    version = data.get("schema_version")
    if type(version) is not int or version != 1:
        raise ValueError("上游锁文件 schema_version 必须为整数 1")
    sources = data.get("sources")
    if not isinstance(sources, dict) or not sources:
        raise ValueError("上游锁文件缺少有效的 sources 表")
    for name, pin in sources.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not isinstance(pin, dict):
            raise ValueError(f"无效的上游来源 {name!r}")
        repository, url = pin.get("repository"), pin.get("url")
        if not isinstance(repository, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
            raise ValueError(f"{name}.repository 必须为 owner/repo")
        if not isinstance(url, str) or not re.fullmatch(r"https://[^\s/]\S*", url):
            raise ValueError(f"{name}.url 必须为 HTTPS 地址")
        for field in ("commit", "tree"):
            if field == "tree" and field not in pin:
                continue
            value = pin.get(field)
            if not isinstance(value, str) or not GIT_SHA.fullmatch(value):
                raise ValueError(f"{name}.{field} 必须为 40 位小写十六进制 Git SHA")
        rel = pin.get("default_path")
        if (not isinstance(rel, str) or not rel.strip() or "\0" in rel
                or PureWindowsPath(rel).anchor):
            raise ValueError(f"{name}.default_path 必须为非空相对路径")
        for field in ("require_clean", "cargo_locked"):
            if field == "cargo_locked" and field not in pin:
                continue
            if not isinstance(pin.get(field), bool):
                raise ValueError(f"{name}.{field} 必须为布尔值")
    return sources


def inspect_git_checkout(checkout: Path) -> dict:
    """只读取指定检出，兼容独立仓库和使用 .git 文件的 worktree。"""
    checkout = Path(checkout)
    if not checkout.is_dir() or not (checkout / ".git").exists():
        raise ValueError(f"{checkout} 缺少独立的 .git，请先在该目录检出上游仓库")
    root = checkout.resolve()
    # 禁止 Git 向上查找父仓库或复用调用者的索引，检查时不刷新磁盘索引。
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(root.parent), GIT_OPTIONAL_LOCKS="0")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)

    def git(*args):
        cmd = ["git", "-c", f"safe.directory={root.as_posix()}", "-C", str(root), *args]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", env=env)
        if result.returncode:
            raise ValueError(f"无法读取 Git 检出 {root}，请检查仓库及 HEAD：{result.stderr.strip()}")
        return result.stdout

    commit = git("rev-parse", "--verify", "HEAD^{commit}").strip()
    tree = git("rev-parse", "--verify", "HEAD^{tree}").strip()
    if not GIT_SHA.fullmatch(commit) or not GIT_SHA.fullmatch(tree):
        raise ValueError(f"{checkout} 的 commit 或 tree 不是 40 位 Git SHA")
    lines = git("status", "--porcelain", "--untracked-files=normal").splitlines()
    return dict(path=str(checkout), commit=commit, tree=tree, dirty=bool(lines), status_lines=lines)


def verify_locked_checkout(name: str, checkout: Path | None = None, *,
                           lock_path: Path = DEFAULT_LOCKFILE, allow_unpinned: bool = False) -> dict:
    """比较锁定值与实际检出。实验构建始终记录观察值和锁定状态。"""
    lock_path = Path(lock_path).resolve()
    pin = load_upstream_lock(lock_path).get(name)
    if pin is None:
        raise ValueError(f"锁文件缺少 sources.{name}")
    if checkout is None:
        checkout = (lock_path.parents[1] / pin["default_path"]).resolve()
    actual = inspect_git_checkout(checkout)
    errors = [f"{key}={actual[key]}，预期 {pin[key]}" for key in ("commit", "tree")
              if key in pin and actual[key] != pin[key]]
    if pin["require_clean"] and actual["dirty"]:
        errors.append("工作树不干净 (dirty) " + ", ".join(actual["status_lines"][:5]))
    if errors and not allow_unpinned:
        raise ValueError(f"{name} 未通过源码锁校验，{'，'.join(errors)}。请保存本地更改并检出 "
                         f"{pin['commit']}，如需升级请核对干净检出后运行 "
                         f"python3 scripts/upstream_pins.py update {name} --checkout \"{checkout}\"")
    return dict(name=name, repository=pin["repository"], commit=actual["commit"], tree=actual["tree"],
                dirty=actual["dirty"], pinned=not errors, cargo_locked=pin.get("cargo_locked", False))


def check_lock_consistency(lock_path: Path = DEFAULT_LOCKFILE, repo_root: Path = ROOT) -> dict:
    """离线对账。读取 TOML 和 Python 字面量，不执行构建脚本或查询 Git。"""
    sources = load_upstream_lock(lock_path)
    root = Path(repo_root)

    def check(name, revisions, path):
        if name not in sources or revisions != [sources[name]["commit"]]:
            raise ValueError(f"{path} 的 {name} commit 缺失、重复或与上游锁文件不一致")

    feeds = root / "feeds.toml"
    if feeds.is_file():
        with feeds.open("rb") as stream:
            rows = tomllib.load(stream).get("source", [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("feeds.toml 的 source 表格式无效")
        for name, feed in (("sm8550_common", "sm8550"), ("sheng_ufs", "ShengUfs"),
                           ("sheng_hid_input", "ShengHidInput")):
            commits = [row.get("commit") for row in rows if row.get("name") == feed]
            if commits or name != "sheng_hid_input":
                check(name, commits, feeds)

    for rel, name, field in (
        ("scripts/prepare_pad_firmware.py", "uefi_caihong", "REVISION"),
        ("scripts/prepare_pad_touch_inputs.py", "sheng_novatek_touch", "commit"),
        ("toolchain/build.py", "llvm_pad", "REVISION"),
    ):
        path = root / rel
        if not path.is_file():
            continue
        try:
            module = ast.parse(path.read_bytes(), filename=str(path))
        except SyntaxError as exc:
            raise ValueError(f"无法解析 {path} 中的上游提交") from exc
        values = {}
        for node in ast.walk(module):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, ast.AnnAssign):
                target = node.target
            else:
                continue
            if isinstance(target, ast.Name):
                value = node.value.value if isinstance(node.value, ast.Constant) else None
                values.setdefault(target.id, []).append(value)
        check(name, values.get(field, []), path)
        if name == "sheng_novatek_touch":
            # 当前触摸脚本只声明 Novatek。若有独立 HID 声明，不能误用 Novatek 的提交。
            if "sheng_hid_input" not in sources:
                raise ValueError("锁文件缺少 sources.sheng_hid_input")
            for key, commits in values.items():
                if re.search(r"hid.*(commit|revision)|(commit|revision).*hid", key, re.I):
                    check("sheng_hid_input", commits, path)
    return sources


def update_lock_entry(name: str, checkout: Path, *, commit: str | None = None,
                      lock_path: Path = DEFAULT_LOCKFILE) -> dict:
    """只替换指定节的提交和树，保留其他条目与注释，复读校验后原子发布。"""
    path = Path(lock_path)
    sources = load_upstream_lock(path)
    if name not in sources:
        raise ValueError(f"锁文件缺少 sources.{name}")
    actual = inspect_git_checkout(checkout)
    if actual["dirty"]:
        raise ValueError(f"{name} 工作树不干净 (dirty)，请先保存所有更改再更新锁文件")
    if commit is not None and commit != actual["commit"]:
        raise ValueError(f"{name} 实际 commit {actual['commit']} 与指定的 {commit} 不一致")
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    in_section = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("["):
            in_section = bool(re.match(rf"^\s*\[sources\.{re.escape(name)}\]", line))
        if not in_section:
            continue
        match = re.match(r"""^(\s*(commit|tree)\s*=\s*)["'][0-9a-f]{40}["']""", line)
        if match:
            key = match[2]
            lines[i] = match[1] + json.dumps(actual[key]) + line[match.end():]
            if key == "commit" and "tree" not in sources[name]:
                lines[i] = lines[i].rstrip("\n") + f'\ntree = "{actual["tree"]}"\n'
    sources[name].update(commit=actual["commit"], tree=actual["tree"])
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_text("".join(lines), encoding="utf-8", newline="\n")
        if load_upstream_lock(staged) != sources:
            raise ValueError(f"无法安全更新 [sources.{name}]，请检查锁文件格式")
        staged.replace(path)
    return sources[name]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lockfile", type=Path, default=DEFAULT_LOCKFILE)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-lock")
    verify = commands.add_parser("verify")
    verify.add_argument("--only", help="仅校验逗号分隔的来源")
    verify.add_argument("--checkout", action="append", default=[], metavar="NAME=DIR")
    update = commands.add_parser("update")
    update.add_argument("name")
    update.add_argument("--checkout", type=Path, required=True)
    update.add_argument("--commit")
    for command in (check, verify, update):
        command.add_argument("--lockfile", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.command == "check-lock":
            sources = check_lock_consistency(args.lockfile)
            result = {"sources": len(sources), "ok": True}
        elif args.command == "update":
            result = update_lock_entry(args.name, args.checkout, commit=args.commit, lock_path=args.lockfile)
        else:
            sources = load_upstream_lock(args.lockfile)
            names = [key.strip() for key in args.only.split(",")] if args.only is not None else list(sources)
            paths = {}
            for spec in args.checkout:
                name, _, value = spec.partition("=")
                if name not in sources or not value or name in paths:
                    raise ValueError(f"--checkout 需要唯一的已知来源及目录，收到 {spec!r}")
                paths[name] = Path(value)
            result = {name: verify_locked_checkout(name, paths.get(name), lock_path=args.lockfile)
                      for name in names}
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
