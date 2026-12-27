#!/usr/bin/env python3
"""Inject the bound OPD2404 hardware serial into the ADT root node.

AppleARMPlatform / macOS 27.3 reads root-node ``serial-number`` as a
NUL-terminated ASCII C-string and publishes it as IOPlatformSerialNumber.
We derive that string strictly from the local tablet's genuine hardware serial
(e.g. "OPD" + uppercase hardware serial), never fabricating an Apple factory serial.
"""
import json
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from pad_device_identity import resolve_serial


def bound_board_serial(device_path=None):
    if device_path is not None and Path(device_path).resolve() != (ROOT / "device.json").resolve():
        info = json.loads(Path(device_path).read_bytes())
        raw_val = info.get("adb_serial")
    else:
        raw_val = resolve_serial("adb", autodetect=False)
    if not raw_val:
        raise ValueError("No local tablet serial configured; run scripts/detect_pad_device.py --save or set OPD2404_SERIAL")
    raw = str(raw_val).strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{6,13}", raw):
        raise ValueError(f"Unexpected bound hardware serial {raw!r}")
    return f"OPD{raw}"


def encode_iodt_serial_number(serial):
    if not re.fullmatch(r"[0-9A-Z]{8,16}", serial):
        raise ValueError(f"Unexpected board serial format {serial!r}")
    return serial.encode("ascii") + b"\x00"


def _walk_adt(data, start, path=(), nodes=None):
    count, children = struct.unpack_from("<II", data, start)
    pos = start + 8
    properties = {}
    for _ in range(count):
        key, length = struct.unpack_from("<32sI", data, pos)
        length &= 0x7FFFFFFF
        pos += 36
        if pos + length > len(data):
            raise ValueError("Truncated board ADT")
        properties[key.rstrip(b"\0").decode()] = (pos, length)
        pos += (length + 3) & ~3
    props_end = pos
    name_prop = properties.get("name")
    name = bytes(data[name_prop[0]:name_prop[0] + name_prop[1]]).rstrip(b"\0").decode() if name_prop else ""
    cur_path = (*path, name) if path or name != "device-tree" else ()
    for _ in range(children):
        pos = _walk_adt(data, pos, cur_path, nodes)[0]
    if nodes is not None and len(cur_path) <= 2:
        nodes[cur_path] = (start, count, props_end, properties)
    return pos, count, props_end, properties


def encode_empty_syscfg_v2():
    """Return a minimal valid 24-byte Apple SysCfg v2 header with zero entries.

    libMobileGestalt's copyDiagnosticDataSysCfg() reads IODeviceTree:/chosen
    property ``syscfg-v2-data`` first; when absent on non-VMM hardware, it
    synchronously blocks the caller's thread for 5 seconds waiting for an
    ``AppleDiagnosticDataAccessReadOnly`` IOKit service that does not exist on
    OPD2404. Providing a valid empty header (magic ``'SCfg'`` = 0x53436667,
    size 24, version 0x00020000, entry_count 0) preserves identical empty
    SysCfg semantics without fabricating Apple factory records and eliminates
    the 5-second main-thread stall on every app and Settings extension launch.
    """
    return struct.pack("<6I", 0x53436667, 24, 24, 0x00020000, 0, 0)


def add_board_syscfg_v2(data):
    """Ensure /chosen publishes a valid empty syscfg-v2-data header."""
    if not isinstance(data, bytearray):
        raise TypeError("Expected mutable bytearray ADT")
    blob = encode_empty_syscfg_v2()
    nodes = {}
    end = _walk_adt(data, 0, (), nodes)[0]
    if end != len(data):
        raise ValueError("Unexpected ADT length before syscfg-v2-data insertion")
    chosen = nodes.get(("chosen",))
    if chosen is None:
        raise ValueError("Missing /chosen node in board ADT")
    start, count, props_end, properties = chosen
    if "syscfg-v2-data" in properties:
        off, length = properties["syscfg-v2-data"]
        if bytes(data[off:off + length]) != blob:
            raise ValueError("Existing ADT syscfg-v2-data differs from expected empty header")
        return blob
    packed = struct.pack("<32sI", b"syscfg-v2-data", len(blob)) + blob + bytes(-len(blob) % 4)
    struct.pack_into("<I", data, start, count + 1)
    data[props_end:props_end] = packed
    if _walk_adt(data, 0)[0] != len(data):
        raise ValueError("Corrupted ADT after syscfg-v2-data insertion")
    return blob


def encode_iodt_soc_name(soc_name):
    if not soc_name or not all(32 <= ord(ch) < 127 for ch in soc_name) or len(soc_name) > 63:
        raise ValueError(f"Unexpected board SoC name {soc_name!r}")
    return soc_name.encode("ascii") + b"\x00"


def add_board_soc_name(data, *, soc_name="Qualcomm Snapdragon 8 Gen 3"):
    """Ensure /product publishes the genuine OPD2404 SM8650 SoC name.

    XNU bsd/dev/arm64/sysctl.c:sysctl_load_brand_string() reads
    IODeviceTree:/product property ``product-soc-name`` into
    ``machdep.cpu.brand_string``, which AppleSystemInfo / About This Mac /
    SPHardwareDataType report as the hardware Chip name instead of "Unknown".
    """
    if not isinstance(data, bytearray):
        raise TypeError("Expected mutable bytearray ADT")
    blob = encode_iodt_soc_name(soc_name)
    nodes = {}
    end = _walk_adt(data, 0, (), nodes)[0]
    if end != len(data):
        raise ValueError("Unexpected ADT length before product-soc-name insertion")
    product = nodes.get(("product",))
    if product is None:
        raise ValueError("Missing /product node in board ADT")
    start, count, props_end, properties = product
    if "product-soc-name" in properties:
        off, length = properties["product-soc-name"]
        if bytes(data[off:off + length]) != blob:
            raise ValueError("Existing ADT product-soc-name differs from board SoC name")
        return soc_name
    packed = struct.pack("<32sI", b"product-soc-name", len(blob)) + blob + bytes(-len(blob) % 4)
    struct.pack_into("<I", data, start, count + 1)
    data[props_end:props_end] = packed
    if _walk_adt(data, 0)[0] != len(data):
        raise ValueError("Corrupted ADT after product-soc-name insertion")
    return soc_name


def add_board_serial_number(data, *, serial=None):
    """Ensure the ADT root node publishes the bound OPD2404 serial-number."""
    if not isinstance(data, bytearray):
        raise TypeError("Expected mutable bytearray ADT")
    serial = bound_board_serial() if serial is None else serial
    blob = encode_iodt_serial_number(serial)
    end, count, props_end, properties = _walk_adt(data, 0)
    if end != len(data):
        raise ValueError("Unexpected ADT length before serial-number insertion")
    if "serial-number" in properties:
        off, length = properties["serial-number"]
        if bytes(data[off:off + length]) != blob:
            raise ValueError("Existing ADT serial-number differs from bound board serial")
        return serial
    packed = struct.pack("<32sI", b"serial-number", len(blob)) + blob + bytes(-len(blob) % 4)
    struct.pack_into("<I", data, 0, count + 1)
    data[props_end:props_end] = packed
    if _walk_adt(data, 0)[0] != len(data):
        raise ValueError("Corrupted ADT after serial-number insertion")
    return serial


def _walk_adt_all(data, start, path=(), nodes=None):
    """Walk all ADT nodes regardless of depth, recording (start, count, props_end, props)."""
    count, children = struct.unpack_from("<II", data, start)
    pos = start + 8
    properties = {}
    for _ in range(count):
        key_raw, length = struct.unpack_from("<32sI", data, pos)
        length &= 0x7FFFFFFF
        prop_start = pos
        pos += 36
        if pos + length > len(data):
            raise ValueError("Truncated board ADT")
        padded = (length + 3) & ~3
        properties[key_raw.rstrip(b"\0").decode()] = (pos, length, prop_start, 36 + padded)
        pos += padded
    props_end = pos
    name_prop = properties.get("name")
    name = bytes(data[name_prop[0]:name_prop[0] + name_prop[1]]).rstrip(b"\0").decode() if name_prop else ""
    cur_path = (*path, name) if path or name != "device-tree" else ()
    if nodes is not None:
        nodes[cur_path] = (start, count, props_end, properties)
    for _ in range(children):
        pos = _walk_adt_all(data, pos, cur_path, nodes)
    return pos


def strip_occluded_display(data):
    """移除继承自 MacBook Pro 刘海屏的残留属性 partially-occluded-display，恢复平板全宽状态栏区域。"""
    if not isinstance(data, bytearray):
        raise TypeError("Expected mutable bytearray ADT")
    removed = 0
    while True:
        nodes = {}
        end = _walk_adt_all(data, 0, (), nodes)
        if end != len(data):
            raise ValueError("Unexpected ADT length during partially-occluded-display scan")
        target = None
        for node_start, count, _props_end, props in nodes.values():
            if "partially-occluded-display" in props:
                _, _, prop_start, prop_span = props["partially-occluded-display"]
                target = (node_start, count, prop_start, prop_span)
                break
        if target is None:
            break
        node_start, count, prop_start, prop_span = target
        struct.pack_into("<I", data, node_start, count - 1)
        del data[prop_start:prop_start + prop_span]
        removed += 1
    if _walk_adt(data, 0)[0] != len(data):
        raise ValueError("Corrupted ADT after removing partially-occluded-display")
    return removed


def _upsert_node_prop(data, node_path, prop_name, blob):
    nodes = {}
    end = _walk_adt_all(data, 0, (), nodes)
    if end != len(data):
        raise ValueError(f"Unexpected ADT length before {prop_name} insertion")
    node = nodes.get(node_path)
    if node is None:
        raise ValueError(f"Missing {'/' + '/'.join(node_path)} node in board ADT")
    start, count, props_end, props = node
    packed = struct.pack("<32sI", prop_name.encode("ascii"), len(blob)) + blob + bytes(-len(blob) % 4)
    if prop_name in props:
        off, length, prop_start, prop_span = props[prop_name]
        if bytes(data[off:off + length]) == blob:
            return
        data[prop_start:prop_start + prop_span] = packed
    else:
        struct.pack_into("<I", data, start, count + 1)
        data[props_end:props_end] = packed
    if _walk_adt(data, 0)[0] != len(data):
        raise ValueError(f"Corrupted ADT after {prop_name} insertion")


def add_board_project_version(data, *, version=None):
    """向设备树 /chosen 注入当前项目版本号（读取仓库根目录 VERSION）。"""
    if not isinstance(data, bytearray):
        raise TypeError("Expected mutable bytearray ADT")
    ver = (ROOT / "VERSION").read_text(encoding="utf-8").strip() if version is None else str(version).strip()
    ver = ver.removeprefix("v")
    if not ver or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,62}", ver):
        raise ValueError(f"Unexpected project version {ver!r}")
    blob = ver.encode("ascii") + b"\x00"
    _upsert_node_prop(data, ("chosen",), "opd2404-project-version", blob)
    return ver


SM8650_CPU_CLUSTERS = (2, 3, 2, 1)  # 2x A520 (E) + 3x A720 + 2x A720 + 1x X4 (P)


def add_board_cpu_topology(data, *, clusters=SM8650_CPU_CLUSTERS):
    """向设备树补齐 SM8650 CPU 簇核心拓扑属性（2 效能核 + 6 性能核，2+3+2+1 四簇布局）。"""
    if not isinstance(data, bytearray):
        raise TypeError("Expected mutable bytearray ADT")
    cluster_tuple = tuple(int(c) for c in clusters)
    if not cluster_tuple or any(c <= 0 for c in cluster_tuple):
        raise ValueError("Invalid CPU cluster counts")
    eff_cores = cluster_tuple[0]
    perf_cores = sum(cluster_tuple[1:])
    cluster_blob = struct.pack(f"<{len(cluster_tuple)}I", *cluster_tuple)
    topo_str = "+".join(str(c) for c in cluster_tuple).encode("ascii") + b"\x00"
    _upsert_node_prop(data, ("chosen",), "opd2404-cpu-cluster-counts", cluster_blob)
    _upsert_node_prop(data, ("chosen",), "opd2404-cpu-eff-cores", struct.pack("<I", eff_cores))
    _upsert_node_prop(data, ("chosen",), "opd2404-cpu-perf-cores", struct.pack("<I", perf_cores))
    _upsert_node_prop(data, ("chosen",), "opd2404-cpu-cluster-topology", topo_str)
    nodes = {}
    _walk_adt_all(data, 0, (), nodes)
    if ("cpus",) in nodes:
        _upsert_node_prop(data, ("cpus",), "cluster-core-counts", cluster_blob)
    return {
        "clusters": cluster_tuple,
        "eff_cores": eff_cores,
        "perf_cores": perf_cores,
        "total_cores": sum(cluster_tuple),
    }


def apply_board_adt_enhancements(data, *, version=None):
    """统一执行平板 ADT 增强：清除刘海遮挡残留、注入项目版本、补齐 CPU 簇拓扑。"""
    removed = strip_occluded_display(data)
    ver = add_board_project_version(data, version=version)
    topo = add_board_cpu_topology(data)
    return {"removed_occluded": removed, "project_version": ver, "cpu_topology": topo}
