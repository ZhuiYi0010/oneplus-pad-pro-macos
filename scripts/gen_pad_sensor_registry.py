#!/usr/bin/env python3
"""Generate neutral package/PadSensorsRegistryData.h from OPD2404 sensor topology + ODM configs.

内置静态传感器表仅保留型号级公共硬件拓扑（I2C/SPI 总线、中断引脚、量程、方向矩阵等），
自动将所有逐机出厂校准与运行时漂移持久化条目重置为中性零偏置/单位矩阵；
每台平板的真实出厂校准由安装器只读提取自本机 persist 分区并通过 /chosen/opd2404-sensor-registry 动态注入。
"""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REG_DIR = ROOT / "out/sensors-opd2404/extracted/mnt/vendor/persist/sensors/registry/registry"
DEFAULT_ODM_DIR = ROOT / "out/sensors-opd2404/odm-config"
DEFAULT_META_DIR = ROOT / "out/sensors-opd2404/persist-meta"
DEFAULT_OUT_H = ROOT / "package/PadSensorsRegistryData.h"

IDENTITY_CORR_KEYS = {"0_0", "1_1", "2_2"}
MATRIX_ALL_KEYS = {f"{r}_{c}" for r in range(3) for c in range(3)}


def is_per_device_calibration_entry(name: str) -> bool:
    """判断是否为包含单机出厂校准或运行时温漂/磁偏置状态的传感器注册表项。"""
    return (
        ".fac_cal" in name
        or name.startswith("sns_gyro_cal_persist_")
        or name.startswith("sns_gyro_cal_table_")
        or name == "sns_mag_fusion.bias"
    )


def sanitize_registry_entry(name: str, raw: bytes) -> bytes:
    """将单机校准/运行时漂移注册表项净化为中性零偏置与单位校正矩阵，保留型号级公共配置不变。"""
    if not is_per_device_calibration_entry(name):
        return raw
    text = raw.decode("utf-8")
    trailing_newline = text.endswith("\n")
    obj = json.loads(text)
    if not isinstance(obj, dict):
        return raw

    for group_name, group in obj.items():
        if not isinstance(group, dict):
            continue
        field_keys = {k for k, v in group.items() if isinstance(v, dict)}
        is_corr_mat = group_name.endswith(".corr_mat") or MATRIX_ALL_KEYS.issubset(field_keys)
        is_scale = group_name.endswith(".scale")

        for key, item in group.items():
            if not isinstance(item, dict):
                continue
            item["ver"] = "0"
            ftype = item.get("type")
            if ftype == "grp":
                item["data"] = ""
                continue
            if group_name == "alsps_platform.als.fac_cal":
                if key == "scale":
                    item["data"] = "1000"
                elif key == "row_coe":
                    item["data"] = "100"
                else:
                    item["data"] = "0"
            elif group_name == "alsps_platform.cct.fac_cal":
                if key in {"R_cali", "G_cali", "B_cali", "C_cali", "W_cali", "ch6"}:
                    item["data"] = "1000"
                else:
                    item["data"] = "0"
            elif is_corr_mat:
                item["data"] = "1" if key in IDENTITY_CORR_KEYS else "0"
            elif is_scale:
                item["data"] = "1"
            else:
                item["data"] = "0"

    encoded = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if trailing_newline:
        encoded += "\n"
    return encoded.encode("utf-8")


def _emit_header(out_h: Path, reg_items: list[tuple[str, bytes, int]], extra_items: list[tuple[str, bytes, int]]) -> None:
    blob = bytearray()
    reg_entries = []
    for name, data, mt in reg_items:
        clean = sanitize_registry_entry(name, data)
        off = len(blob)
        blob.extend(clean)
        reg_entries.append((name, off, len(clean), mt))

    extra_entries = []
    for name, data, mt in extra_items:
        clean = sanitize_registry_entry(name, data)
        off = len(blob)
        blob.extend(clean)
        extra_entries.append((name, off, len(clean), mt))

    lines = [
        "// SPDX-License-Identifier: BSD-2-Clause-Patent",
        "// Auto-generated OPD2404 model-level sensor topology + /odm/etc/sensor/config (per-device calibration neutralized; live persist calibration loaded via /chosen/opd2404-sensor-registry)",
        f"// Registry files: {len(reg_entries)}, extra files: {len(extra_entries)}, total bytes: {len(blob)}",
        "#pragma once",
        "#include <stdint.h>",
        "",
        "struct PadSensorRegEntry {",
        "    const char *name;",
        "    uint32_t offset;",
        "    uint32_t size;",
        "    int64_t mtime;",
        "};",
        "",
        f"static uint8_t kPadSensorRegBlob[{len(blob)}] __attribute__((section(\"__DATA,__data\"))) = {{",
    ]
    for i in range(0, len(blob), 16):
        chunk = ", ".join(f"0x{b:02x}" for b in blob[i:i + 16])
        lines.append(f"    {chunk},")
    lines.append("};")
    lines.append("")
    lines.append(f"static PadSensorRegEntry kPadSensorRegEntries[{len(reg_entries)}] __attribute__((section(\"__DATA,__data\"))) = {{")
    for name, off, sz, mt in reg_entries:
        esc = name.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'    {{ "{esc}", {off}u, {sz}u, {mt}LL }},')
    lines.append("};")
    lines.append(f"static constexpr uint32_t kPadSensorRegCount = {len(reg_entries)}u;")
    lines.append("")
    lines.append(f"static PadSensorRegEntry kPadSensorExtraEntries[{len(extra_entries)}] __attribute__((section(\"__DATA,__data\"))) = {{")
    for name, off, sz, mt in extra_entries:
        esc = name.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'    {{ "{esc}", {off}u, {sz}u, {mt}LL }},')
    lines.append("};")
    lines.append(f"static constexpr uint32_t kPadSensorExtraCount = {len(extra_entries)}u;")
    lines.append("")
    out_h.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {out_h} ({len(reg_entries)} reg + {len(extra_entries)} extra files, {len(blob)} payload bytes)")


def sanitize_existing_header(header_path: Path) -> int:
    text = header_path.read_text(encoding="utf-8")
    raw_blob = bytes(int(x, 16) for x in re.findall(r"0x([0-9a-fA-F]{2})", text))
    reg_sec = text.split("kPadSensorRegEntries[", 1)[1].split("static constexpr uint32_t kPadSensorRegCount", 1)[0]
    ext_sec = text.split("kPadSensorExtraEntries[", 1)[1].split("static constexpr uint32_t kPadSensorExtraCount", 1)[0]
    entry_re = re.compile(r'\{\s*"([^"]+)",\s*(\d+)u,\s*(\d+)u,\s*(\d+)LL\s*\}')
    reg_items = [
        (name, raw_blob[int(off):int(off) + int(sz)], int(mt))
        for name, off, sz, mt in entry_re.findall(reg_sec)
    ]
    extra_items = [
        (name, raw_blob[int(off):int(off) + int(sz)], int(mt))
        for name, off, sz, mt in entry_re.findall(ext_sec)
    ]
    if not reg_items:
        raise ValueError(f"未能从 {header_path} 解析出任何传感器注册表项")
    _emit_header(header_path, reg_items, extra_items)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reg-dir", type=Path, default=DEFAULT_REG_DIR)
    parser.add_argument("--odm-dir", type=Path, default=DEFAULT_ODM_DIR)
    parser.add_argument("--meta-dir", type=Path, default=DEFAULT_META_DIR)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT_H)
    parser.add_argument("--sanitize-header", action="store_true", help="直接原地净化现有 PadSensorsRegistryData.h 中的逐机校准数据")
    args = parser.parse_args()
    if args.sanitize_header:
        return sanitize_existing_header(args.output)

    reg_dir, odm_dir, meta_dir, out_h = args.reg_dir, args.odm_dir, args.meta_dir, args.output
    if not reg_dir.is_dir() or not odm_dir.is_dir() or not meta_dir.is_dir():
        print(f"Missing sensor input dir(s): {reg_dir} / {odm_dir} / {meta_dir}", file=sys.stderr)
        return 1

    reg_files = sorted(p for p in reg_dir.iterdir() if p.is_file())
    reg_items = [(p.name, p.read_bytes(), 1785921179) for p in reg_files]

    extra_items = []
    for p in sorted(odm_dir.iterdir()):
        if p.is_file():
            extra_items.append((p.name, p.read_bytes(), 1785926330))

    ver_path = meta_dir / "sns_reg_version"
    if ver_path.is_file():
        extra_items.append(("sns_reg_version", ver_path.read_bytes(), 1785921179))
    csv_path = meta_dir / "parsed_file_list.csv"
    if csv_path.is_file():
        extra_items.append(("parsed_file_list.csv", csv_path.read_bytes(), 1785926330))

    sns_cfg_path = reg_dir / "sns_reg_config"
    if sns_cfg_path.is_file():
        cfg = json.loads(sns_cfg_path.read_text(encoding="utf-8", errors="ignore")).get("sns_reg_config", {})
        vendor_jsons = [k for k, v in cfg.items() if isinstance(v, dict) and v.get("data") == "1785921179" and k.endswith(".json")]
        extra_items.append(("json.lst", ("\n".join(vendor_jsons) + "\n").encode("utf-8"), 1785921179))

    extra_items.sort(key=lambda x: x[0])
    _emit_header(out_h, reg_items, extra_items)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
