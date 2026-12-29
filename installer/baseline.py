# SPDX-License-Identifier: BSD-2-Clause-Patent
"""只读检查 Android 镜像、OTA 清单和固件回退风险。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
import re
import struct

from .layout import CFG, GIB

PROTECTED_CALIBRATION_PARTITIONS = frozenset({
    "persist", "modemst1", "modemst2", "fsg", "fsc", "oplusstanvbk", "oplusreserve1",
    "oplusreserve2", "oplusreserve3", "oplusreserve5", "cdt", "ddr", "secdata", "frp", "devinfo",
})
BASELINE_MIN_ANDROID_API = 35
RECOMMENDED_ANDROID_MAJOR = 16
VALID_SLOTS = ("a", "b")
OTA_SNAPSHOT_MESSAGE = "检测到未合并完成的系统 OTA 动态分区快照，请先正常开机进入 Android 桌面等待后台合并完成后再执行安装。"
OTA_UNKNOWN_MESSAGE = "无法读取 metadata 分区以确认系统 OTA 快照状态，已保持只读以保护数据；请先正常开机进入 Android 桌面确认系统状态。"
COLOROS17_FASTBOOT_NOTICE = (
    "检测到 ColorOS 17（Android 17）系统：该版本原厂引导加载程序已关闭传统 Bootloader USB Fastboot 接口并在进入后自动重启回 Android，"
    "而用户态 fastbootd 不支持 fastboot boot 临时内存引导。受骁龙 8 Gen 3 硬件防回滚（ARB）保护限制，"
    "切勿单刷旧版 abl 分区；请先使用一加官方降级工具或机型匹配的 ColorOS 16 官方降级全量包回退至 ColorOS 16 后再执行安装。"
)
_MAX_MANIFEST = 64 << 20
_NAME = re.compile(r"[a-zA-Z0-9_.-]{1,64}")
_SLOT_ARG_RE = re.compile(r"\b(?:androidboot|oplusboot)\.(?:slot_suffix|slot)=([^\s\"']+)")
_SAFE_OTA_WORDS = frozenset({"", "none", "merged", "merge_completed", "merge-completed", "cancelled", "0", "false"})
_ACTIVE_OTA_RE = re.compile(
    r"(?<![a-z])(?:merging|unverified|initiated|snapshotted|cow|pending|"
    r"merge[-_ ](?:needs[-_ ]reboot|failed|in[-_ ]progress))(?![a-z])",
    re.I,
)
# AOSP android.snapshot.UpdateState (system/core/fs_mgr/libsnapshot/android/snapshot/snapshot.proto)
_PROTO_OTA_SAFE_STATES = frozenset({0, 5, 7})       # None=0, MergeCompleted=5, Cancelled=7
_PROTO_OTA_ACTIVE_STATES = frozenset({1, 2, 3, 4, 6})  # Initiated=1, Unverified=2, Merging=3, MergeNeedsReboot=4, MergeFailed=6


def ram_class(ram_bytes: int) -> int | float:
    """MemTotal may exclude reserved memory. Keep measured GiB outside known bins."""
    for low, high, tier in (
        (6 * GIB, 8 * GIB, 8),
        (10 * GIB, 12 * GIB, 12),
        (14 * GIB, 16 * GIB, 16),
        (20 * GIB, 25 * GIB, 24),
    ):
        if low < ram_bytes <= high:
            return tier
    return ram_bytes / GIB


def flash_unlocked(items) -> bool:
    # Do not collapse duplicate command-line keys before comparing all sources.
    expected = {"flash.locked": "0", "vbmeta.device_state": "unlocked"}
    flags = [value == expected[key.removeprefix(prefix)]
             for key, value in items
             for prefix in ("ro.boot.", "androidboot.", "oplusboot.")
             if key.startswith(prefix) and key.removeprefix(prefix) in expected]
    return bool(flags) and all(flags)


def normalize_slot(value):
    if isinstance(value, str):
        slot = value.strip().lower().removeprefix("_")
        if slot in VALID_SLOTS:
            return slot
    raise ValueError("无效的活动槽位")


def parse_active_slot_from_cmdline(text, *, strict=False, default="a"):
    """统一从启动参数提取 A/B 活动槽位，兼容 slot_suffix 与 slot，并在参数冲突时显式报错。"""
    found = set()
    invalid = []
    for raw in _SLOT_ARG_RE.findall(text or ""):
        try:
            found.add(normalize_slot(raw))
        except ValueError:
            invalid.append(raw)
    if len(found) > 1:
        raise ValueError("启动参数中的活动槽位互相冲突")
    if len(found) == 1:
        if strict and invalid:
            raise ValueError("启动参数包含无效的活动槽位值")
        return next(iter(found))
    if invalid:
        if strict or default is None:
            raise ValueError("启动参数中的活动槽位无效")
    if strict or default is None:
        raise ValueError("未识别到有效的活动槽位参数")
    return normalize_slot(default)


def _parse_proto_snapshot_status(raw: bytes) -> tuple[bool, bool] | None:
    """尝试按 AOSP SnapshotUpdateStatus Protobuf wire-format 完整解析状态字节。"""
    pos = 0
    end = len(raw)
    state_val: int | None = None
    sectors_allocated = 0
    saw_field = False
    try:
        while pos < end:
            key, pos = _varint(raw, pos)
            field_id, wire = divmod(key, 8)
            if not 0 < field_id < (1 << 29):
                return None
            saw_field = True
            if wire == 0:
                val, pos = _varint(raw, pos)
                if field_id == 1:
                    state_val = val
                elif field_id == 2:
                    sectors_allocated = val
            elif wire == 1:
                if pos + 8 > end:
                    return None
                pos += 8
            elif wire == 2:
                size, pos = _varint(raw, pos)
                if size > end - pos:
                    return None
                pos += size
            elif wire == 5:
                if pos + 4 > end:
                    return None
                pos += 4
            else:
                return None
    except ValueError:
        return None
    if not saw_field:
        return False, False
    if state_val in _PROTO_OTA_ACTIVE_STATES:
        return True, False
    if state_val in _PROTO_OTA_SAFE_STATES:
        if state_val == 0 and sectors_allocated > 0:
            return True, False
        return False, False
    if state_val is None and sectors_allocated > 0:
        return True, False
    return None


def parse_ota_state_bytes(raw: bytes | str | None) -> tuple[bool, bool]:
    """三态解析 /metadata/ota/state 或 merge_state，返回 (pending, unknown)。"""
    if raw is None:
        return False, False
    data = raw.encode("utf-8", errors="surrogateescape") if isinstance(raw, str) else bytes(raw)
    if len(data) > 4096:
        # 超出状态文件单次完整读取上限，按截断/未知状态阻断
        return False, True
    if not data:
        return False, False
    if b"\x00" not in data and not data.strip():
        return False, True
    # 先尝试无二进制控制字符的纯文本格式（兼容旧版文本状态与带尾随 NUL 的键值行；拒绝全零二进制伪装为空文本）
    trimmed = data.rstrip(b"\x00")
    if trimmed:
        try:
            text = trimmed.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None and not any(ord(ch) < 0x20 and ch not in "\r\n\t" for ch in text):
            cleaned = text.strip()
            if cleaned:
                lowered = cleaned.lower()
                for prefix in ("state=", "merge_state=", "status="):
                    if lowered.startswith(prefix):
                        lowered = lowered[len(prefix):].strip()
                        break
                if not lowered:
                    return False, True
                if lowered in _SAFE_OTA_WORDS:
                    return False, False
                if _ACTIVE_OTA_RE.search(cleaned):
                    return True, False
    # 再按 AOSP libsnapshot Protobuf SnapshotUpdateStatus wire-format 解析（非空全零字节无合法 tag，不会误判为空）
    if any(data):
        proto_res = _parse_proto_snapshot_status(data)
        if proto_res is not None:
            return proto_res
    # 非空但既不是已知安全/活跃文本，也不是合法非空 SnapshotUpdateStatus 消息（含全零字节）：按未知阻断
    return False, True


def inspect_ota_snapshot_state(*, mapper_entries=(), dm_statuses=(), ota_state_text="",
                               ota_state_bytes: bytes | None = None,
                               merge_state_bytes: bytes | None = None,
                               snapshot_files=(), merge_state_prop="") -> tuple[bool, bool]:
    """返回 (ota_snapshot_pending, ota_snapshot_unknown)。"""
    for entry in mapper_entries:
        name = str(entry).strip().lower()
        if name == "cow" or name.endswith("-cow") or "-cow-" in name:
            return True, False
    if any(re.search(r"\b(?:snapshot(?:-merge)?|snapuserd)\b", line, re.I) for line in dm_statuses):
        return True, False
    if merge_state_prop.strip().lower() not in _SAFE_OTA_WORDS:
        return True, False
    if any(Path(name).name and not Path(name).name.startswith(".") for name in snapshot_files):
        return True, False
    unknown = False
    for candidate in (ota_state_text, ota_state_bytes, merge_state_bytes):
        if not candidate:
            continue
        p_flag, u_flag = parse_ota_state_bytes(candidate)
        if p_flag:
            return True, False
        if u_flag:
            unknown = True
    return False, unknown


def detect_ota_snapshot_state(*, mapper_entries=(), dm_statuses=(), ota_state_text="",
                              ota_state_bytes: bytes | None = None,
                              merge_state_bytes: bytes | None = None,
                              snapshot_files=(), merge_state_prop="") -> bool:
    pending, unknown = inspect_ota_snapshot_state(
        mapper_entries=mapper_entries,
        dm_statuses=dm_statuses,
        ota_state_text=ota_state_text,
        ota_state_bytes=ota_state_bytes,
        merge_state_bytes=merge_state_bytes,
        snapshot_files=snapshot_files,
        merge_state_prop=merge_state_prop,
    )
    return pending or unknown


def inspect_android_ota_snapshot(props, mapper_listing="", *, active_cow_entries=None,
                                 ota_state_text="", ota_state_bytes: bytes | None = None,
                                 merge_state_bytes: bytes | None = None,
                                 snapshot_files=(), root_verified=False,
                                 metadata_unreadable=False) -> tuple[bool, bool]:
    # 两个属性可能同时存在，其中一个为 none 不能掩盖另一个的合并状态。
    if any(detect_ota_snapshot_state(merge_state_prop=props.get(key, ""))
           for key in ("ro.virtual_ab.merge_state", "sys.snapshot.merge_state")):
        return True, False
    if any(props.get(key) == "running" for key in ("init.svc.snapuserd", "init.svc.snapuserd_proxy")):
        return True, False
    if root_verified:
        pending, unknown = inspect_ota_snapshot_state(
            mapper_entries=active_cow_entries or (),
            ota_state_text=ota_state_text,
            ota_state_bytes=ota_state_bytes,
            merge_state_bytes=merge_state_bytes,
            snapshot_files=snapshot_files,
        )
        if pending:
            return True, False
        return False, bool(unknown or metadata_unreadable)
    return detect_ota_snapshot_state(mapper_entries=mapper_listing.splitlines()), False


def android_ota_snapshot_pending(props, mapper_listing="", *, active_cow_entries=None,
                                 ota_state_text="", ota_state_bytes: bytes | None = None,
                                 merge_state_bytes: bytes | None = None,
                                 snapshot_files=(), root_verified=False,
                                 metadata_unreadable=False):
    pending, unknown = inspect_android_ota_snapshot(
        props,
        mapper_listing,
        active_cow_entries=active_cow_entries,
        ota_state_text=ota_state_text,
        ota_state_bytes=ota_state_bytes,
        merge_state_bytes=merge_state_bytes,
        snapshot_files=snapshot_files,
        root_verified=root_verified,
        metadata_unreadable=metadata_unreadable,
    )
    return pending or unknown


@dataclass(frozen=True)
class PackageInspection:
    partitions: tuple[str, ...] = ()
    rollback_index: int | None = None
    security_patch: str | None = None
    os_version: str | None = None
    path: Path | None = None
    warnings: tuple[str, ...] = ()
    flags: int | None = None
    properties: dict = field(default_factory=dict)


@dataclass(frozen=True)
class BaselineResult:
    status: str
    message: str
    commands: tuple = ()

    @property
    def ready(self):
        return self.status == "READY"


def _properties(props):
    result = {}
    for field_name in ("security_patch", "os_version"):
        values = [v for k, v in props.items()
                  if k.startswith("com.android.build.") and k.endswith("." + field_name)]
        result[field_name] = props.get("com.android.build.boot." + field_name,
                                       values[0] if values else None)
    return result


def parse_vbmeta(data):
    if len(data) < 256 or data[:4] != b"AVB0":
        raise ValueError("AVB0 头无效")
    auth, aux = struct.unpack_from(">QQ", data, 12)
    offset, length, rollback, flags, location = struct.unpack_from(">QQQII", data, 96)
    if (256 + auth + aux > len(data) or offset + length > aux or offset % 8 or length % 8
            or length > _MAX_MANIFEST):
        raise ValueError("AVB 描述符越界")
    pos = 256 + auth + offset
    end = pos + length
    props = {}
    while pos < end:
        if end - pos < 16:
            raise ValueError("AVB 描述符截断")
        tag, size = struct.unpack_from(">QQ", data, pos)
        pos += 16
        if size % 8 or size > end - pos:
            raise ValueError("AVB 描述符长度错误")
        if tag == 0:
            if size < 18:
                raise ValueError("AVB 属性截断")
            k, v = struct.unpack_from(">QQ", data, pos)
            mid = pos + 16 + k
            stop = mid + 1 + v
            if not k or stop >= pos + size or data[mid] or data[stop]:
                raise ValueError("AVB 属性长度错误")
            key = data[pos+16:mid].decode()
            val = data[mid+1:stop].decode()
            # 一加原厂 avbtool 镜像可能写入键值完全一致的重复属性条目，仅在同键不同值或含非法字符时拒绝
            if (key in props and props[key] != val) or "\0" in key or "\0" in val:
                raise ValueError("AVB 属性无效或重复")
            props[key] = val
        pos += size
    return dict(rollback_index=rollback, rollback_index_location=location, flags=flags,
                properties=props, **_properties(props))


def _footer(data):
    if len(data) < 64 or data[-64:-60] != b"AVBf":
        return {}
    major, _, original, pos, length = struct.unpack_from(">IIQQQ", data, len(data)-60)
    if major != 1 or not 0 < original <= pos or pos + length > len(data)-64:
        raise ValueError("AVB 尾部越界")
    return parse_vbmeta(data[pos:pos+length])


def parse_boot_header(data):
    if len(data) < 48 or data[:8] != b"ANDROID!":
        raise ValueError("Android 启动头无效")
    version = struct.unpack_from("<I", data, 40)[0]
    if version > 4:
        raise ValueError("不支持的启动头版本")
    packed = struct.unpack_from("<I", data, 16 if version >= 3 else 44)[0]
    os_version = ".".join(str((packed >> shift) & 127) for shift in (25, 18, 11))
    month = packed & 15
    if month > 12:
        raise ValueError("启动头补丁月份无效")
    patch = f"{2000 + ((packed >> 4) & 127):04d}-{month:02d}" if month else None
    avb = _footer(data)
    return dict(header_version=version, os_version=avb.get("os_version") or
                (os_version if packed >> 11 else None), os_patch_level=patch,
                security_patch=avb.get("security_patch") or patch,
                rollback_index=avb.get("rollback_index"), flags=avb.get("flags"),
                properties=avb.get("properties", {}), avb_footer=bool(avb))


def _varint(data, pos):
    value = 0
    for shift in range(0, 64, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
    raise ValueError("OTA 变长整数无效")


def _fields(data):
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        field_id, wire = divmod(key, 8)
        if not 0 < field_id < 1 << 29:
            raise ValueError("OTA 字段编号无效")
        if wire == 0:
            _, pos = _varint(data, pos)
            continue
        if wire == 2:
            size, pos = _varint(data, pos)
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError("OTA 字段编码无效")
        if size > len(data)-pos:
            raise ValueError("OTA 字段截断")
        if wire == 2:
            yield field_id, data[pos:pos+size]
        pos += size


def inspect_payload_bin(path):
    path = Path(path)
    with path.open("rb") as source:
        header = source.read(24)
        if len(header) < 24 or header[:4] != b"CrAU":
            raise ValueError("OTA 文件头无效")
        version, size, signature = struct.unpack_from(">QQI", header, 4)
        if version != 2 or not 0 < size <= _MAX_MANIFEST:
            raise ValueError("OTA 版本或清单大小无效")
        if 24 + size + signature > path.stat().st_size:
            return PackageInspection(path=path, warnings=("OTA 清单或签名截断",))
        data = source.read(size)
    names = set()
    try:
        for field_id, body in _fields(memoryview(data)):
            if field_id != 13:
                continue
            name = None
            for key, value in _fields(body):
                if key == 1:
                    if name is not None or len(value) > 64:
                        raise ValueError("OTA 分区名无效")
                    name = bytes(value).decode("ascii")
            if not name or not _NAME.fullmatch(name) or name in names or len(names) >= 4096:
                raise ValueError("OTA 分区清单无效")
            names.add(name)
        if not names:
            raise ValueError("缺少分区清单")
    except ValueError:
        return PackageInspection(path=path, warnings=("OTA 清单压缩、截断或格式无效",))
    return PackageInspection(tuple(sorted(names)), path=path)


def inspect_stock_package(path):
    path = Path(path)
    if not path.is_dir():
        return inspect_payload_bin(path)
    files = {p.stem: p for p in path.glob("*.img") if p.is_file() and _NAME.fullmatch(p.stem)}
    if not files:
        return inspect_payload_bin(path / "payload.bin")
    parsed = {}
    for name in ("vbmeta", "boot", "init_boot", "vendor_boot", "vbmeta_system", "vbmeta_vendor"):
        if name not in files:
            continue
        if files[name].stat().st_size > 256 << 20:
            raise ValueError(f"{name} 镜像过大")
        data = files[name].read_bytes()
        if name.startswith("vbmeta"):
            parsed[name] = parse_vbmeta(data)
        elif name == "vendor_boot":
            if data[:8] != b"VNDRBOOT":
                raise ValueError("vendor_boot 头无效")
            parsed[name] = _footer(data)
        else:
            parsed[name] = parse_boot_header(data)
    # 回滚索引按分区独立计数，优先比较顶层 vbmeta。
    main = parsed.get("vbmeta", parsed.get("boot", {}))
    props = {}
    for meta in parsed.values():
        props.update(meta.get("properties", {}))

    def get_version(key):
        order = ("vbmeta_system", "vbmeta", "vbmeta_vendor", "boot", "init_boot", "vendor_boot")
        for part_name in order:
            meta = parsed.get(part_name)
            if meta and meta.get(key):
                return meta[key]
        return next((m[key] for m in parsed.values() if m.get(key)), None)

    return PackageInspection(tuple(sorted(files)), main.get("rollback_index"),
                             get_version("security_patch"), get_version("os_version"),
                             path, flags=main.get("flags"), properties=props)


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def android_version_fields(props, *, required=False):
    api = str(props.get("ro.build.version.sdk") or "").strip()
    release = str(props.get("ro.build.version.release") or "").strip()
    if required and not (api or release):
        raise ValueError("无法确认 Android 系统版本，已中止操作")
    if ((api and not re.fullmatch(r"[1-9][0-9]{0,2}", api))
            or (release and not re.fullmatch(r"[1-9][0-9]?(?:\.[0-9]+)*", release))):
        raise ValueError("Android 系统版本格式无效")
    api = int(api) if api else None
    major = int(release.split(".")[0]) if release else None
    if api and major and ((api in (34, 35, 36, 37) or major in (14, 15, 16, 17)) and api != major + 20):
        raise ValueError("Android API 与系统版本冲突")
    return dict(android_api=api, os_version=release or None)


def is_coloros17_or_newer(obj) -> bool:
    """兼容 info 字典/对象或原始 props 字典，判断是否为 ColorOS 17 / Android 17 及以上版本。"""
    if obj is None:
        return False
    raw_api = _get(obj, "android_api")
    if raw_api is None:
        raw_api = _get(obj, "ro.build.version.sdk")
    if raw_api is not None:
        api_text = str(raw_api).strip()
        if api_text.isdecimal() and int(api_text) >= 37:
            return True
    for key in ("os_version", "android_major", "ro.build.version.release"):
        val = _get(obj, key)
        if val is None:
            continue
        match = re.match(r"^([1-9][0-9]*)(?:\.[0-9]+)*$", str(val).strip())
        if match and int(match.group(1)) >= 17:
            return True
    for key in ("display_id", "ro.build.display.id"):
        val = _get(obj, key)
        if val and re.search(r"(?:^|_)(?:17|[2-9][0-9])\.\d+\.\d+", str(val).strip()):
            return True
    return False


def check_android_version(fields):
    version = android_version_fields({"ro.build.version.sdk": fields.get("android_api"),
                                      "ro.build.version.release": fields.get("os_version")})
    if ((version["android_api"] or BASELINE_MIN_ANDROID_API) < BASELINE_MIN_ANDROID_API
            or (_major(version) or 15) < 15):
        raise ValueError("需要 Android 15 或更高版本，请先升级原厂系统")


def _major(obj):
    value = _get(obj, "android_major") or _get(obj, "os_version")
    return int(str(value).split(".")[0]) if value else None


def _patch(value):
    return date.fromisoformat(value + "-01" if len(value) == 7 else value)


def supported_soc(value):
    return not value or bool(re.fullmatch(r"SM8650(?:-[A-Z]{2})?", str(value).strip().upper()))


_KNOWN_MARKETING_NAMES = frozenset({"oneplus pad pro", "oneplus pad 2", "ossi"})
_CAIHONG_HEX_PROJECTS = {
    "5d76": "23926",
    "5d77": "23927",
    "5da8": "23976",
    "5daa": "23978",
}


def normalize_project_id(value: str | None) -> str | None:
    """将同板原厂 4 位十六进制项目号别名（如 5D77 / 0x5d77）统一规范化为 5 位十进制项目号。"""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    key = cleaned.lower().removeprefix("0x")
    return _CAIHONG_HEX_PROJECTS.get(key, cleaned)


def android_hardware(props):
    """Reject conflicting identifiers before selecting a firmware or storage profile."""
    prod_model = (props.get("ro.product.model") or "").strip()
    vendor_model = (props.get("ro.product.vendor.model") or "").strip()
    if prod_model and vendor_model and prod_model != vendor_model:
        # 第三方精简/魔改或 GKI OSSI 系统层可能将 ro.product.model 设为营销名/ossi 而保留只读 vendor 硬件型号；
        # 仍严格拒绝不同硬件型号之间的冲突（如 OPD2404 vs OPD2403 或其他机型）。
        if not (vendor_model in CFG["supported_models"] and prod_model.casefold() in _KNOWN_MARKETING_NAMES):
            raise ValueError("Android 产品与厂商机型不一致")
    model = vendor_model or prod_model or None
    projects = {normalize_project_id(props[k]) for k in ("ro.boot.prjname", "ro.boot.project_name", "ro.separate.soft")
                if normalize_project_id(props.get(k))}
    if len(projects) > 1:
        raise ValueError("设备项目号相互冲突")
    soc = props.get("ro.soc.model")
    if not supported_soc(soc):
        raise ValueError("仅支持 SM8650 平板")
    return dict(model=model, soc=soc, project_id=next(iter(projects), None))


def evaluate_baseline_and_downgrade(device_state, package_info=None):
    def get(key, default=None):
        return _get(device_state, key, default)

    ram = get("ram_gib", ram_class(get("ram_bytes") or 0))
    storage = get("storage_gib", (get("storage_bytes") or
                                  (get("total_sectors") or 0) * 4096) / GIB)
    if (get("model") not in CFG["supported_models"] or (ram or 0) < CFG["min_ram_gib"]
            or not supported_soc(get("soc"))
            or (get("source_model") and get("model") != get("source_model"))
            or (get("project_id") and get("project_id") not in CFG["supported_project_ids"])
            or (storage or 0) < CFG["min_storage_gib"]):
        return BaselineResult(
            "BLOCKED_UNSUPPORTED_HW",
            f"需要 OPD2404/OPD2403、{CFG['min_ram_gib']} GiB 内存和 {CFG['min_storage_gib']} GiB 存储",
        )
    try:
        normalize_slot(get("current_slot"))
    except ValueError:
        return BaselineResult("BLOCKED_SLOT", "未识别到有效的活动槽位（需要 A 槽或 B 槽）")
    if get("ota_snapshot_unknown"):
        return BaselineResult("BLOCKED_OTA_UNKNOWN", OTA_UNKNOWN_MESSAGE)
    if get("ota_snapshot_pending"):
        return BaselineResult("BLOCKED_OTA_SNAPSHOT", OTA_SNAPSHOT_MESSAGE)
    if get("unlocked") is not True:
        return BaselineResult("BLOCKED_LOCKED", "请确认引导加载程序已解锁")
    api = get("android_api") or get("api_level")
    try:
        check_android_version(dict(android_api=api, os_version=get("android_major") or get("os_version")))
    except ValueError as exc:
        return BaselineResult("BLOCKED_BASELINE", str(exc))
    current = _major(device_state) or ({35: 15, 36: 16, 37: 17}.get(api))
    if package_info is not None:
        old, new = get("rollback_index"), _get(package_info, "rollback_index")
        patch, target = get("security_patch"), _get(package_info, "security_patch")
        major = _major(package_info)
        known = old is not None and new is not None
        if ((known and int(new) < int(old)) or (patch and target and _patch(target) < _patch(patch))
                or (major and current and major < current and not (known and int(new) == int(old)))):
            return BaselineResult("BLOCKED_ARB_RISK", "检测到回退风险。请使用 ColorOS 官方降级助手或机型匹配的官方降级包（OPD2404/OPD2403）。")
        if _get(package_info, "warnings") or not (known and patch and target and major and current):
            return BaselineResult("BLOCKED_INCOMPLETE", "请提供完整镜像并读取设备回滚索引、系统版本和补丁日期")
        if major < 15:
            return BaselineResult("BLOCKED_BASELINE", "固件包需要 Android 15 或更高版本")
    return BaselineResult("READY", f"建议使用 ColorOS {RECOMMENDED_ANDROID_MAJOR} 和 GKI v4")


def generate_safe_fastboot_plan(package_info, slot="a"):
    slot = normalize_slot(slot)
    if _get(package_info, "warnings") or _get(package_info, "status", "READY") != "READY":
        raise ValueError("固件或槽位未通过检查")
    names = set(_get(package_info, "partitions", ()))
    for name in names:
        if (not _NAME.fullmatch(name)
                or re.sub(r"_[ab]$", "", name.lower()) in PROTECTED_CALIBRATION_PARTITIONS):
            raise ValueError("包含受保护分区或无效分区")
    base = Path(_get(package_info, "path") or ".")
    if base.is_file():
        raise ValueError("请先提取 OTA 镜像")
    commands = []
    for mode, group in (
        ("bootloader", ("dtbo", "vendor_boot", "init_boot", "boot", "vbmeta_system", "vbmeta_vendor", "vbmeta")),
        ("fastboot", ("system", "system_ext", "vendor", "vendor_dlkm", "system_dlkm", "odm", "odm_dlkm", "product")),
    ):
        selected = [p for p in group if p in names or f"{p}_{slot}" in names]
        if selected and mode == "fastboot":
            commands.append(["fastboot", "reboot", "fastboot"])
        for p in selected:
            target = f"{p}_{slot}"
            source = p if p in names else target
            commands.append(["fastboot", "flash", target, str(base / (source + ".img"))])
    return commands
