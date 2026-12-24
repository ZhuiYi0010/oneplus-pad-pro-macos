# SPDX-License-Identifier: BSD-2-Clause-Patent
"""在平板内存中以只读方式从本机原厂分区提取 Linux 安装器与 macOS 运行时固件。"""

import argparse
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from installer import baseline

FDT_MAGIC = 0xD00DFEED
DTBO_MAGIC = 0xD7B7AB1E
LP_METADATA_GEOMETRY_MAGIC = 0x616C4467
LP_METADATA_GEOMETRY_SIZE = 4096
LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_TARGET_TYPE_LINEAR = 0
LP_PARTITION_STRUCT = struct.Struct("<36sIIII")
LP_EXTENT_STRUCT = struct.Struct("<QIQI")


def detect_active_slot(abl_cmdline_path="/run/caihong/abl-cmdline",
                       proc_cmdline_path="/proc/cmdline") -> str:
    """从 ABL 或内核启动参数识别当前活动槽位，缺失时回退到 A 槽。"""
    for candidate in (abl_cmdline_path, proc_cmdline_path):
        try:
            text = Path(candidate).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r"\b(?:androidboot|oplusboot)\.slot_suffix=([^\s]+)", text)
        if match:
            try:
                return baseline.normalize_slot(match.group(1))
            except ValueError:
                pass
    return "a"


def _iter_fdt_nodes(data: bytes):
    if len(data) < 40:
        raise ValueError("FDT 数据过短")
    magic, size, off_struct, off_strings, _, _, _, _, size_strings, size_struct = struct.unpack_from(
        ">10I", data, 0
    )
    if magic != FDT_MAGIC or size > len(data) or off_struct + size_struct > size or off_strings + size_strings > size:
        raise ValueError("FDT 头部无效")
    at, end = off_struct, off_struct + size_struct
    names_end = off_strings + size_strings
    stack = []
    props_stack = []
    while at + 4 <= end:
        token, = struct.unpack_from(">I", data, at)
        at += 4
        if token == 1:
            stop = data.index(b"\0", at, end)
            stack.append(data[at:stop].decode("utf-8", "replace"))
            props_stack.append({})
            at = (stop + 4) & ~3
        elif token == 2:
            if not stack:
                raise ValueError("FDT 节点层级错误")
            yield "/".join(stack) or "/", props_stack.pop()
            stack.pop()
        elif token == 3:
            length, nameoff = struct.unpack_from(">II", data, at)
            at += 8
            if at + length > end or nameoff >= size_strings or not stack:
                raise ValueError("FDT 属性越界")
            stop = data.index(b"\0", off_strings + nameoff, names_end)
            name = data[off_strings + nameoff:stop].decode("utf-8", "replace")
            props_stack[-1][name] = data[at:at + length]
            at = (at + length + 3) & ~3
        elif token == 4:
            continue
        elif token == 9:
            return
        else:
            raise ValueError("未知的 FDT 令牌")
    raise ValueError("FDT 缺少结束令牌")


def _extract_nt36532_from_fdt(fdt_bytes: bytes) -> bytes | None:
    fallback: bytes | None = None
    for node_path, props in _iter_fdt_nodes(fdt_bytes):
        status = props.get("status")
        if status is not None and status not in (b"ok\0", b"okay\0"):
            continue
        payload = props.get("firmware-data-0")
        if not payload or len(payload) < 65536:
            continue
        raw_compat = props.get("compatible")
        if raw_compat is not None:
            if b"novatek,nf_nt36532" in raw_compat.split(b"\0"):
                return payload
            continue
        leaf = node_path.rsplit("/", 1)[-1].lower()
        if fallback is None and leaf.startswith("nt36532"):
            fallback = payload
    return fallback


def extract_nt36532_from_dtbo(dtbo_bytes: bytes) -> bytes:
    """从单棵 FDT 或 Android DTBO 表中提取 NT36532 触控固件负载。"""
    if len(dtbo_bytes) < 40:
        raise ValueError("DTBO 数据过短")
    magic, = struct.unpack_from(">I", dtbo_bytes, 0)
    if magic == FDT_MAGIC:
        found = _extract_nt36532_from_fdt(dtbo_bytes)
        if found is not None:
            return found
        raise ValueError("FDT 中未找到有效的 NT36532 触控固件")
    if magic != DTBO_MAGIC:
        raise ValueError("输入既不是 FDT 也不是 Android DTBO 表")
    _, total, header_size, entry_size, count, entries_off, _, version = struct.unpack_from(">8I", dtbo_bytes, 0)
    if version != 0 or header_size < 32 or entry_size < 32 or total > len(dtbo_bytes):
        raise ValueError("Android DTBO 表头无效")
    if entries_off + count * entry_size > total:
        raise ValueError("Android DTBO 条目表越界")
    for idx in range(count):
        length, offset = struct.unpack_from(">II", dtbo_bytes, entries_off + idx * entry_size)
        if not length or offset + length > total:
            continue
        try:
            found = _extract_nt36532_from_fdt(dtbo_bytes[offset:offset + length])
        except ValueError:
            continue
        if found is not None:
            return found
    raise ValueError("DTBO 表中未找到有效的 NT36532 触控固件")


def parse_lp_linear_extents(super_path: Path, partition_name: str) -> list[tuple[int, int]]:
    """解析 Android super 动态分区的 LpMetadata，返回 512 字节扇区计的线性映射列表。"""
    super_path = Path(super_path)
    with super_path.open("rb") as stream:
        stream.seek(LP_METADATA_GEOMETRY_SIZE)
        geom = stream.read(64)
        if len(geom) < 64:
            raise ValueError("super 分区几何头截断")
        g_magic, g_size, _, metadata_max_size, metadata_slot_count = struct.unpack_from("<II32sII", geom, 0)
        if g_magic != LP_METADATA_GEOMETRY_MAGIC or g_size < 52 or metadata_max_size < 256 or metadata_slot_count < 1:
            raise ValueError("super 分区 LpMetadata 几何头无效")
        # 主元数据位于几何区（4096 偏移 + 4096 长度）之后。
        header_offset = LP_METADATA_GEOMETRY_SIZE * 2
        stream.seek(header_offset)
        raw_hdr = stream.read(128)
        if len(raw_hdr) < 128:
            raise ValueError("LpMetadata 主头截断")
        h_magic, _, _, header_size, _, tables_size, _ = struct.unpack_from("<IHHI32sI32s", raw_hdr, 0)
        if h_magic != LP_METADATA_HEADER_MAGIC or header_size < 128 or header_size + tables_size > metadata_max_size:
            raise ValueError("LpMetadata 主头无效")
        part_off, part_num, part_esz = struct.unpack_from("<III", raw_hdr, 80)
        ext_off, ext_num, ext_esz = struct.unpack_from("<III", raw_hdr, 92)
        if part_esz < LP_PARTITION_STRUCT.size or ext_esz < LP_EXTENT_STRUCT.size:
            raise ValueError("LpMetadata 表项长度无效")
        if part_off + part_num * part_esz > tables_size or ext_off + ext_num * ext_esz > tables_size:
            raise ValueError("LpMetadata 分区或区段表越界")
        stream.seek(header_offset + header_size)
        tables = stream.read(tables_size)
        if len(tables) != tables_size:
            raise ValueError("LpMetadata 表数据截断")

    target_part = None
    for idx in range(part_num):
        pos = part_off + idx * part_esz
        raw_name, _, first_ext, num_ext, _ = LP_PARTITION_STRUCT.unpack_from(tables, pos)
        name = raw_name.split(b"\0", 1)[0].decode("utf-8", "replace")
        if name == partition_name:
            target_part = (first_ext, num_ext)
            break
    if target_part is None:
        raise ValueError(f"super 分区中未找到逻辑分区 {partition_name}")
    first_ext, num_ext = target_part
    if first_ext + num_ext > ext_num or num_ext == 0:
        raise ValueError(f"逻辑分区 {partition_name} 的区段索引越界")
    extents = []
    for idx in range(first_ext, first_ext + num_ext):
        pos = ext_off + idx * ext_esz
        num_sectors, target_type, target_data, _ = LP_EXTENT_STRUCT.unpack_from(tables, pos)
        if target_type != LP_TARGET_TYPE_LINEAR or num_sectors == 0:
            raise ValueError(f"逻辑分区 {partition_name} 包含非线性的区段类型 {target_type}")
        extents.append((num_sectors, target_data))
    return extents


def _format_dm_linear_table(super_dev: Path, extents: list[tuple[int, int]]) -> str:
    lines = []
    logical = 0
    for num_sectors, phys_start in extents:
        lines.append(f"{logical} {num_sectors} linear {super_dev} {phys_start}")
        logical += num_sectors
    return "\n".join(lines) + "\n"


@contextmanager
def mount_super_partition_ro(super_dev: Path, partition_name: str, *, runner=subprocess.run):
    """以只读方式通过 dmsetup 线性映射并挂载 super 中的 EROFS 逻辑分区，退出时彻底清理。"""
    extents = parse_lp_linear_extents(super_dev, partition_name)
    table = _format_dm_linear_table(super_dev, extents)
    dm_name = f"caihong_ro_{re.sub(r'[^A-Za-z0-9_]', '_', partition_name)}_{os.getpid()}"
    dm_node = Path("/dev/mapper") / dm_name
    mnt = Path(tempfile.mkdtemp(prefix=f"caihong-{partition_name}-"))
    created = False
    mounted = False
    try:
        runner(["dmsetup", "create", "--readonly", dm_name], input=table, text=True, check=True,
               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        created = True
        for fs_type in ("erofs", "ext4"):
            res = runner(["mount", "-t", fs_type, "-o", "ro", str(dm_node), str(mnt)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0:
                mounted = True
                break
        if not mounted:
            raise RuntimeError(f"无法以只读方式挂载 {partition_name}")
        yield mnt
    finally:
        if mounted:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["umount", str(mnt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if created:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["dmsetup", "remove", dm_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with suppress(OSError):
            mnt.rmdir()


@contextmanager
def mount_vfat_ro(device_path: Path, *, runner=subprocess.run):
    """以只读方式挂载 VFAT 分区，退出时自动卸载。"""
    mnt = Path(tempfile.mkdtemp(prefix="caihong-vfat-"))
    mounted = False
    try:
        runner(["mount", "-t", "vfat", "-o", "ro", str(device_path), str(mnt)],
               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        mounted = True
        yield mnt
    finally:
        if mounted:
            with suppress(OSError, subprocess.SubprocessError):
                runner(["umount", str(mnt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with suppress(OSError):
            mnt.rmdir()


def _copy_if_exists(src: Path, dst: Path, copied: list[str], root: Path) -> bool:
    if not src.is_file():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    copied.append(dst.relative_to(root).as_posix())
    return True


def _write_bytes(dst: Path, data: bytes, copied: list[str], root: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    copied.append(dst.relative_to(root).as_posix())


def extract_nt36532_from_fwup(data: bytes) -> bytes:
    """从 OnePlus FwUp 封装或裸二进制中提取 NT36532 触控固件负载。"""
    if len(data) < 65536:
        raise ValueError("NT36532 触控固件数据过短")
    if data[:4] == b"FwUp":
        if len(data) < 80:
            raise ValueError("FwUp 触控固件头部截断")
        payload_len, = struct.unpack_from("<I", data, 12)
        if payload_len < 65536 or 80 + payload_len > len(data):
            raise ValueError(f"FwUp 触控固件负载长度异常: {payload_len}")
        return data[80:80 + payload_len]
    return data


def _extract_from_vendor_tree(mnt: Path, dest: Path, copied: list[str]) -> None:
    fw = mnt / "firmware"
    for name in ("gen70900_sqe.fw", "gen70900_aqe.fw", "gmu_gen70900.bin"):
        _copy_if_exists(fw / name, dest / "qcom" / name, copied, dest)
    for name in ("gen70900_zap.mbn", "vpu33_4v.mbn"):
        _copy_if_exists(fw / name, dest / "qcom/sm8650/Oneplus/caihong" / name, copied, dest)
    tp_dir = fw / "tp"
    if tp_dir.is_dir():
        for item in sorted(tp_dir.rglob("FW_NT36532*")):
            if not item.is_file():
                continue
            try:
                payload = extract_nt36532_from_fwup(item.read_bytes())
            except (OSError, ValueError):
                continue
            _write_bytes(dest / "novatek/odm-nt36532.bin", payload, copied, dest)
            break
    for bt_dir in (fw, mnt / "bt_firmware", mnt / "bt_firmware/image"):
        if not bt_dir.is_dir():
            continue
        _copy_if_exists(bt_dir / "hmtbtfw20.tlv", dest / "qca/hmtbtfw20.tlv", copied, dest)
        for item in sorted(bt_dir.glob("hmtnv20*")):
            if item.is_file():
                _copy_if_exists(item, dest / "qca" / item.name, copied, dest)


def stage_linux_firmware(dest_dir="/run/fw", *, slot=None, labels_dir="/dev/disk/by-partlabel",
                         upstream_dir="/run/upstream-ath12k", runner=subprocess.run) -> dict:
    """在内存中组装主线 Linux 7.4 安装器所需的动态固件目录，不向磁盘写入任何字节。"""
    dest = Path(dest_dir)
    labels = Path(labels_dir)
    upstream = Path(upstream_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot()
    dest.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    warnings: list[str] = []

    # 1. 从 dtbo_<slot> 提取 NT36532 触控固件
    dtbo_dev = labels / f"dtbo_{slot}"
    if dtbo_dev.exists():
        try:
            touch_fw = extract_nt36532_from_dtbo(dtbo_dev.read_bytes())
            _write_bytes(dest / "novatek/DT-novatek-nt36532.bin", touch_fw, copied, dest)
        except (OSError, ValueError) as exc:
            warnings.append(f"dtbo_{slot}: {exc}")
    else:
        warnings.append(f"缺少分区 dtbo_{slot}")

    # 2. 只读挂载 super 中的 vendor_<slot> 与 odm_<slot> 提取 GPU/VPU/蓝牙固件
    super_dev = labels / "super"
    if super_dev.exists():
        for part_prefix in ("vendor", "odm"):
            part_name = f"{part_prefix}_{slot}"
            try:
                with mount_super_partition_ro(super_dev, part_name, runner=runner) as mnt:
                    _extract_from_vendor_tree(mnt, dest, copied)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                warnings.append(f"{part_name}: {exc}")
    else:
        warnings.append("缺少分区 super")

    # 3. 只读挂载 modem_<slot> 提取 WCN7850 板级配置、监管库、DSP 与备用无线固件
    modem_dev = labels / f"modem_{slot}"
    ath_root = dest / "ath12k/WCN7850/hw2.0"
    ath_board = ath_root / "caihong"
    if modem_dev.exists():
        try:
            with mount_vfat_ro(modem_dev, runner=runner) as mnt:
                image_dir = mnt / "image"
                kiwi = image_dir / "kiwi"
                _copy_if_exists(kiwi / "bdwlan.elf", ath_root / "board.bin", copied, dest)
                _copy_if_exists(kiwi / "regdb.bin", ath_root / "regdb.bin", copied, dest)
                _copy_if_exists(kiwi / "regdb.bin", ath_board / "regdb.bin", copied, dest)
                _copy_if_exists(kiwi / "amss20.bin", dest / ".stock/amss20.bin", copied, dest)
                _copy_if_exists(kiwi / "amss.bin", dest / ".stock/amss.bin", copied, dest)
                _copy_if_exists(kiwi / "phy_ucode.elf", dest / ".stock/phy_ucode.elf", copied, dest)
                if image_dir.is_dir():
                    for item in sorted(image_dir.glob("adsp.*")):
                        if item.is_file():
                            _copy_if_exists(item, dest / "qcom/sm8650/Oneplus/caihong" / item.name, copied, dest)
                    for item in sorted(image_dir.glob("cdsp.*")):
                        if item.is_file():
                            _copy_if_exists(item, dest / "qcom/sm8650/Oneplus/caihong" / item.name, copied, dest)
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"modem_{slot}: {exc}")
    else:
        warnings.append(f"缺少分区 modem_{slot}")

    # 3.5 只读挂载独立蓝牙固件分区 bluetooth_<slot> / bt_firmware_<slot>（若存在）
    for bt_label in (f"bluetooth_{slot}", f"bt_firmware_{slot}"):
        bt_dev = labels / bt_label
        if not bt_dev.exists():
            continue
        try:
            with mount_vfat_ro(bt_dev, runner=runner) as mnt:
                for bt_dir in (mnt, mnt / "image"):
                    if not bt_dir.is_dir():
                        continue
                    _copy_if_exists(bt_dir / "hmtbtfw20.tlv", dest / "qca/hmtbtfw20.tlv", copied, dest)
                    for item in sorted(bt_dir.glob("hmtnv20*")):
                        if item.is_file():
                            _copy_if_exists(item, dest / "qca" / item.name, copied, dest)
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"{bt_label}: {exc}")

    # 4. 合并主机端按需注入的 kernel.org 上游 WCN7850 固件（缺失时回退原厂 modem 固件）
    up_amss = upstream / "fw_amss"
    up_m3 = upstream / "fw_m3"
    up_b2 = upstream / "fw_b2"
    if up_amss.is_file():
        _copy_if_exists(up_amss, ath_root / "amss.bin", copied, dest)
        _copy_if_exists(up_amss, ath_board / "amss.bin", copied, dest)
    else:
        _copy_if_exists(dest / ".stock/amss.bin", ath_root / "amss.bin", copied, dest)
        _copy_if_exists(dest / ".stock/amss.bin", ath_board / "amss.bin", copied, dest)
    if up_m3.is_file():
        _copy_if_exists(up_m3, ath_root / "m3.bin", copied, dest)
        _copy_if_exists(up_m3, ath_board / "m3.bin", copied, dest)
    else:
        _copy_if_exists(dest / ".stock/phy_ucode.elf", ath_root / "m3.bin", copied, dest)
        _copy_if_exists(dest / ".stock/phy_ucode.elf", ath_board / "m3.bin", copied, dest)
    _copy_if_exists(up_b2, ath_root / "board-2.bin", copied, dest)

    return {"slot": slot, "files": sorted(set(copied)), "warnings": warnings}


def collect_macos_adt_firmware(*, slot=None, labels_dir="/dev/disk/by-partlabel",
                               linux_fw_dir="/run/fw", runner=subprocess.run) -> dict[str, bytes]:
    """收集需在平板本地注入 macOS board.adt /chosen 节点的本机原厂专有固件。"""
    fw = Path(linux_fw_dir)
    labels = Path(labels_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot()
    if (not (fw / "qcom/gmu_gen70900.bin").is_file()
            and ((labels / "super").exists() or (labels / f"dtbo_{slot}").exists())):
        stage_linux_firmware(fw, slot=slot, labels_dir=labels, runner=runner)

    def _read_first(*candidates: Path) -> bytes | None:
        for path in candidates:
            if path.is_file():
                data = path.read_bytes()
                if data:
                    return data
        return None

    result: dict[str, bytes] = {}
    probe_touch = _read_first(fw / "novatek/DT-novatek-nt36532.bin", fw / "novatek/odm-nt36532.bin")
    main_touch = _read_first(fw / "novatek/odm-nt36532.bin", fw / "novatek/DT-novatek-nt36532.bin")
    if probe_touch:
        result["opd2404-nt36532-probe-fw"] = probe_touch
    if main_touch:
        result["opd2404-nt36532-fw"] = main_touch

    for prop, path in (
        ("opd2404-a750-gmu-fw", fw / "qcom/gmu_gen70900.bin"),
        ("opd2404-a750-sqe-fw", fw / "qcom/gen70900_sqe.fw"),
        ("opd2404-a750-zap-fw", fw / "qcom/sm8650/Oneplus/caihong/gen70900_zap.mbn"),
        ("opd2404-bt-rampatch", fw / "qca/hmtbtfw20.tlv"),
    ):
        blob = _read_first(path)
        if blob:
            result[prop] = blob

    qca_dir = fw / "qca"
    nvm_candidates: list[Path] = [qca_dir / "hmtnv20.bin"]
    if qca_dir.is_dir():
        nvm_candidates.extend(sorted(p for p in qca_dir.glob("hmtnv20*") if p.name != "hmtnv20.bin"))
    bt_nvm = _read_first(*nvm_candidates)
    if bt_nvm:
        result["opd2404-bt-nvm"] = bt_nvm
    return result


def stage_macos_vendor_addon(addon_dir: Path, *, slot=None, labels_dir="/dev/disk/by-partlabel",
                             linux_fw_dir="/run/fw", runner=subprocess.run) -> dict:
    """为 macOS XNU NGPUADD2 补齐本机原厂专有固件目录（优先复用内存中的 /run/fw）。"""
    addon = Path(addon_dir)
    fw = Path(linux_fw_dir)
    slot = baseline.normalize_slot(slot) if slot else detect_active_slot()
    labels = Path(labels_dir)
    if not (fw / "ath12k/WCN7850/hw2.0/board.bin").is_file() and (labels / f"modem_{slot}").exists():
        stage_linux_firmware(fw, slot=slot, labels_dir=labels, runner=runner)

    copied: list[str] = []
    mapping = (
        (fw / "qcom/sm8650/Oneplus/caihong/vpu33_4v.mbn", "firmware/qcom/sm8650/caihong/vpu33_4v.mbn"),
        (fw / "ath12k/WCN7850/hw2.0/board.bin", "firmware/ath12k/WCN7850/hw2.0/board.bin"),
        (fw / "ath12k/WCN7850/hw2.0/regdb.bin", "firmware/ath12k/WCN7850/hw2.0/regdb.bin"),
        (fw / "ath12k/WCN7850/hw2.0/m3.bin", "firmware/ath12k/WCN7850/hw2.0/m3.bin"),
    )
    for src, rel in mapping:
        if src.is_file():
            addon.mkdir(parents=True, exist_ok=True)
            _copy_if_exists(src, addon / rel, copied, addon)

    for amss_candidate in (fw / "ath12k/WCN7850/hw2.0/caihong/amss.bin",
                           fw / ".stock/amss20.bin", fw / ".stock/amss.bin"):
        if amss_candidate.is_file():
            addon.mkdir(parents=True, exist_ok=True)
            _copy_if_exists(amss_candidate, addon / "firmware/ath12k/WCN7850/hw2.0/amss.bin", copied, addon)
            break

    if any(item.startswith("firmware/ath12k/") for item in copied):
        _write_bytes(addon / "firmware/ath12k/WCN7850/hw2.0/join.txt", b"\n\n", copied, addon)

    return {"slot": slot, "files": sorted(set(copied))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-linux", type=Path, help="向指定内存目录提取主线 Linux 固件")
    parser.add_argument("--stage-macos-addon", type=Path, help="向指定目录提取 macOS NGPUADD2 专有固件")
    parser.add_argument("--slot", help="显式指定活动槽位（a 或 b）")
    parser.add_argument("--labels-dir", type=Path, default=Path("/dev/disk/by-partlabel"))
    parser.add_argument("--upstream-dir", type=Path, default=Path("/run/upstream-ath12k"))
    parser.add_argument("--linux-fw-dir", type=Path, default=Path("/run/fw"))
    args = parser.parse_args(argv)
    if args.stage_linux:
        report = stage_linux_firmware(args.stage_linux, slot=args.slot,
                                      labels_dir=args.labels_dir, upstream_dir=args.upstream_dir)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if args.stage_macos_addon:
        report = stage_macos_vendor_addon(args.stage_macos_addon, slot=args.slot,
                                          labels_dir=args.labels_dir, linux_fw_dir=args.linux_fw_dir)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    parser.error("请指定 --stage-linux 或 --stage-macos-addon")
    return 2


if __name__ == "__main__":
    sys.exit(main())
