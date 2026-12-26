# SPDX-License-Identifier: BSD-2-Clause-Patent
# Copyright (c) 2026, UniXNU contributors. All rights reserved.
"""免电脑维护镜像清单校验、桌面端新版本校验与单次重启进维护环境交接协议。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import secrets
from urllib.parse import urlparse
import zlib

from .layout import BOARD
from .prebuilt import verify_release_dir
from .state import atomic_write, file_sha256

MAINTENANCE_SCHEMA = "opd2404.maintenance.v1"
REQUEST_SCHEMA = "opd2404.maintenance.oneshot.v1"
MAINTENANCE_IMAGE_NAME = "installer.img"
MAINTENANCE_MANIFEST_NAME = "manifest.json"
MAINTENANCE_REQUEST_NAME = "oneshot.req"
VALID_MAINTENANCE_ACTIONS = ("upgrade", "reinstall", "restore", "maintenance")
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CRC32_RE = re.compile(r"^[0-9a-f]{8}$")


def parse_semver(version: str) -> tuple[int, int, int]:
    """解析主.次.补丁版本号，供桌面端升级防降级核验使用。"""
    if not isinstance(version, str):
        raise ValueError("版本号必须为字符串")
    match = _SEMVER_RE.fullmatch(version.strip())
    if not match:
        raise ValueError(f"版本号格式无效: {version!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def validate_https_url(url: str) -> str:
    """强制远程发布包下载地址仅允许 HTTPS，拒绝明文 HTTP 或其他协议。"""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("下载地址不能为空")
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"仅允许 HTTPS 下载地址: {url!r}")
    return url.strip()


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"{label} 禁止使用符号链接: {path.name}")


def _safe_child_filename(name: str, label: str) -> str:
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError(f"{label} 文件名非法: {name!r}")
    return name


def build_maintenance_manifest(
    image_path: str | Path,
    *,
    version: str,
    board: str | None = None,
    build_id: str | None = None,
) -> dict:
    """为启动分区 EFI/MAINT/installer.img 生成可校验清单。"""
    image = Path(image_path)
    _reject_symlink(image, "维护镜像")
    if not image.is_file():
        raise ValueError(f"缺少维护镜像文件: {image}")
    size = image.stat().st_size
    if size <= 0:
        raise ValueError("维护镜像不能为空文件")
    parse_semver(version)
    board_name = board or BOARD["board"]["name"]
    if not isinstance(board_name, str) or not board_name.strip():
        raise ValueError("板型标识无效")
    manifest = {
        "schema": MAINTENANCE_SCHEMA,
        "board": board_name.strip(),
        "version": version.strip(),
        "image_filename": MAINTENANCE_IMAGE_NAME,
        "image_size": size,
        "image_sha256": file_sha256(image),
    }
    if build_id is not None:
        if not isinstance(build_id, str) or not build_id.strip():
            raise ValueError("build_id 必须为非空字符串")
        manifest["build_id"] = build_id.strip()
    return manifest


def write_maintenance_manifest(maint_dir: str | Path, manifest: dict) -> Path:
    """将维护镜像清单原子写入 EFI/MAINT/manifest.json。"""
    directory = Path(maint_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / MAINTENANCE_MANIFEST_NAME
    _reject_symlink(target, "维护清单")
    payload = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    atomic_write(target, payload)
    return target


def verify_maintenance_dir(
    maint_dir: str | Path,
    *,
    expected_board: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """校验启动分区维护目录中的 manifest.json 与 installer.img 完整性。"""
    directory = Path(maint_dir)
    _reject_symlink(directory, "维护目录")
    if not directory.is_dir():
        raise ValueError(f"维护目录不存在: {directory}")
    manifest_path = directory / MAINTENANCE_MANIFEST_NAME
    _reject_symlink(manifest_path, "维护清单")
    if not manifest_path.is_file():
        raise ValueError("缺少维护镜像清单 manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"维护镜像清单无法解析: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != MAINTENANCE_SCHEMA:
        raise ValueError("维护镜像清单 schema 不匹配")
    board_name = expected_board or BOARD["board"]["name"]
    if manifest.get("board") != board_name:
        raise ValueError(f"维护镜像板型不匹配: {manifest.get('board')!r} != {board_name!r}")
    version = manifest.get("version")
    parse_semver(version)
    if expected_version is not None and version != expected_version:
        raise ValueError(f"维护镜像版本不匹配: {version!r} != {expected_version!r}")
    filename = _safe_child_filename(manifest.get("image_filename", ""), "维护镜像")
    if filename != MAINTENANCE_IMAGE_NAME:
        raise ValueError(f"维护镜像文件名必须为 {MAINTENANCE_IMAGE_NAME}")
    expected_size = manifest.get("image_size")
    expected_sha = manifest.get("image_sha256")
    if not isinstance(expected_size, int) or isinstance(expected_size, bool) or expected_size <= 0:
        raise ValueError("维护镜像声明大小无效")
    if not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha):
        raise ValueError("维护镜像 SHA-256 摘要格式无效")
    image_path = directory / filename
    _reject_symlink(image_path, "维护镜像")
    if not image_path.is_file():
        raise ValueError(f"缺少维护镜像 {filename}")
    actual_size = image_path.stat().st_size
    if actual_size != expected_size:
        raise ValueError(f"维护镜像大小不匹配: {actual_size} != {expected_size}")
    actual_sha = file_sha256(image_path)
    if actual_sha != expected_sha:
        raise ValueError("维护镜像 SHA-256 校验失败")
    return manifest


def verify_desktop_release_bundle(
    release_dir: str | Path,
    *,
    current_version: str | None = None,
    expected_version: str | None = None,
    allow_downgrade: bool = False,
) -> dict:
    """桌面端下载新版本预构建包后的离线校验（复用 prebuilt 摘要校验并检查版本与 HTTPS 来源）。"""
    directory = Path(release_dir)
    _reject_symlink(directory, "新版本发布包目录")
    manifest = verify_release_dir(directory)
    release_version = manifest.get("version")
    if not isinstance(release_version, str) or not release_version.strip():
        raise ValueError("发布包清单缺少有效 version 字段")
    parsed_new = parse_semver(release_version)
    if expected_version is not None and release_version.strip() != expected_version.strip():
        raise ValueError(f"发布包版本不匹配: {release_version!r} != {expected_version!r}")
    if current_version is not None and not allow_downgrade:
        parsed_cur = parse_semver(current_version)
        if parsed_new < parsed_cur:
            raise ValueError(f"拒绝静默降级发布包: {release_version} < {current_version}")
    source_url = manifest.get("download_url")
    if source_url is not None:
        validate_https_url(source_url)
    for kind, entry in (manifest.get("archives") or {}).items():
        if isinstance(entry, dict) and entry.get("url") is not None:
            validate_https_url(entry["url"])
    return manifest


def _request_crc32(body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return f"{zlib.crc32(canonical) & 0xFFFFFFFF:08x}"


def _validate_relative_release_path(rel_path: str | None) -> str | None:
    if rel_path is None:
        return None
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("release_relpath 必须为非空相对路径")
    cleaned = rel_path.strip().replace("\\", "/")
    if cleaned.startswith("/") or ":" in cleaned:
        raise ValueError(f"release_relpath 禁止绝对路径或盘符: {rel_path!r}")
    parts = [part for part in cleaned.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise ValueError(f"release_relpath 禁止路径穿越: {rel_path!r}")
    return "/".join(parts)


def arm_maintenance_reboot(
    maint_dir: str | Path,
    *,
    action: str = "upgrade",
    target_version: str | None = None,
    release_relpath: str | None = None,
    expected_board: str | None = None,
) -> dict:
    """在确认维护镜像完整后，原子写入带 CRC32 校验的单次重启进维护环境请求。"""
    if action not in VALID_MAINTENANCE_ACTIONS:
        raise ValueError(f"不支持的维护动作: {action!r}")
    if target_version is not None:
        parse_semver(target_version)
    safe_rel = _validate_relative_release_path(release_relpath)
    directory = Path(maint_dir)
    manifest = verify_maintenance_dir(directory, expected_board=expected_board)
    body = {
        "schema": REQUEST_SCHEMA,
        "board": manifest["board"],
        "action": action,
        "nonce": secrets.token_hex(16),
        "target_version": target_version.strip() if target_version is not None else manifest["version"],
        "release_relpath": safe_rel,
    }
    record = dict(body, crc32=_request_crc32(body))
    req_path = directory / MAINTENANCE_REQUEST_NAME
    _reject_symlink(req_path, "维护单次请求")
    atomic_write(req_path, (json.dumps(record, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii"))
    return record


def read_maintenance_request(maint_dir: str | Path) -> dict | None:
    """只读校验 EFI/MAINT/oneshot.req，不存在返回 None，损坏或字段非法抛出 ValueError。"""
    directory = Path(maint_dir)
    req_path = directory / MAINTENANCE_REQUEST_NAME
    _reject_symlink(req_path, "维护单次请求")
    if not req_path.exists():
        return None
    if not req_path.is_file():
        raise ValueError("维护单次请求不是常规文件")
    try:
        record = json.loads(req_path.read_text(encoding="ascii"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"维护单次请求无法解析: {exc}") from exc
    if not isinstance(record, dict) or record.get("schema") != REQUEST_SCHEMA:
        raise ValueError("维护单次请求 schema 无效")
    if record.get("action") not in VALID_MAINTENANCE_ACTIONS:
        raise ValueError("维护单次请求动作无效")
    checksum = record.get("crc32")
    if not isinstance(checksum, str) or not _CRC32_RE.fullmatch(checksum):
        raise ValueError("维护单次请求缺少有效 CRC32")
    body = {k: v for k, v in record.items() if k != "crc32"}
    if _request_crc32(body) != checksum:
        raise ValueError("维护单次请求 CRC32 校验失败")
    _validate_relative_release_path(record.get("release_relpath"))
    parse_semver(record.get("target_version", ""))
    return record


def consume_maintenance_request(maint_dir: str | Path) -> dict | None:
    """消费单次重启进维护环境请求：读取校验并立即删除，避免重启死循环。"""
    directory = Path(maint_dir)
    req_path = directory / MAINTENANCE_REQUEST_NAME
    _reject_symlink(req_path, "维护单次请求")
    if not req_path.exists():
        return None
    try:
        record = read_maintenance_request(directory)
    finally:
        # 无论请求合法还是损坏，消费路径都必须清除单次请求，防止重复触发。
        req_path.unlink(missing_ok=True)
    return record
