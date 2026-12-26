#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""为 OPD2404 / OPD2403 主线安装器 DTB 注入高通 ABL SoC 匹配属性与原厂 DTBO 无损吸收槽。"""

import argparse
from pathlib import Path
import struct

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SYMBOLS_FILE = ROOT / "pins/caihong-abl-dtbo-symbols.txt"
FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9
OVERLAY_SINK_PATH = b"/caihong-abl/overlay-sink\0"
OVERLAY_SINK_PHANDLE = 0x40000000
# 覆盖 SM8650 (pineapple 0x22d) 与 SM8650P (pineapplep 0x241) 的 v1.0 / v2.0 全部步进。
SM8650_MSM_IDS = (
    0x0000022D, 0x00020000,
    0x0000022D, 0x00010000,
    0x00000241, 0x00020000,
    0x00000241, 0x00010000,
)
SM8650_BOARD_ID = (0x00000000, 0x00000000)


def _align4(n: int) -> int:
    return (n + 3) & ~3


def _pad4(raw: bytes) -> bytes:
    return raw + bytes((-len(raw)) % 4)


def load_dtbo_symbols(path: Path = DEFAULT_SYMBOLS_FILE) -> list[str]:
    symbols = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if any(ch in text for ch in ("/", "\0", " ", "\t")):
            raise ValueError(f"无效的 DTBO 符号名称: {text!r}")
        symbols.add(text)
    if not symbols:
        raise ValueError(f"DTBO 符号清单为空: {path}")
    return sorted(symbols)


def _parse_fdt_tree(dtb: bytes):
    if len(dtb) < 40:
        raise ValueError("DTB 数据过短")
    (magic, totalsize, off_struct, off_strings, off_rsvmap,
     version, last_comp, boot_cpuid, size_strings, size_struct) = struct.unpack_from(">10I", dtb, 0)
    if (magic != FDT_MAGIC or version < 17 or totalsize > len(dtb)
            or off_struct + size_struct > totalsize or off_strings + size_strings > totalsize):
        raise ValueError("无效的 FDT v17 头部")
    rsv_bytes = dtb[off_rsvmap:off_struct]
    if len(rsv_bytes) < 16 or b"\0" * 16 not in rsv_bytes:
        rsv_bytes = bytes(16)
    else:
        end_rsv = rsv_bytes.index(b"\0" * 16) + 16
        rsv_bytes = rsv_bytes[:end_rsv]
    strings_raw = dtb[off_strings:off_strings + size_strings]

    def get_name(nameoff: int) -> str:
        end = strings_raw.index(b"\0", nameoff)
        return strings_raw[nameoff:end].decode("utf-8")

    class Node:
        __slots__ = ("name", "props", "children")

        def __init__(self, name: str):
            self.name = name
            self.props: dict[str, bytes] = {}
            self.children: list[Node] = []

    stack: list[Node] = []
    root: Node | None = None
    pos = off_struct
    limit = off_struct + size_struct
    saw_end = False
    while pos + 4 <= limit:
        tag, = struct.unpack_from(">I", dtb, pos)
        pos += 4
        if tag == FDT_BEGIN_NODE:
            stop = dtb.index(b"\0", pos, limit)
            name = dtb[pos:stop].decode("utf-8")
            pos = _align4(stop + 1)
            node = Node(name)
            if not stack:
                if root is not None or name != "":
                    raise ValueError("FDT 根节点结构异常")
                root = node
            else:
                stack[-1].children.append(node)
            stack.append(node)
        elif tag == FDT_END_NODE:
            if not stack:
                raise ValueError("FDT 节点结束标记失配")
            stack.pop()
        elif tag == FDT_PROP:
            if not stack or pos + 8 > limit:
                raise ValueError("FDT 属性头位置异常")
            plen, nameoff = struct.unpack_from(">II", dtb, pos)
            pos += 8
            if pos + plen > limit:
                raise ValueError("FDT 属性载荷越界")
            pname = get_name(nameoff)
            stack[-1].props[pname] = bytes(dtb[pos:pos + plen])
            pos = _align4(pos + plen)
        elif tag == FDT_NOP:
            continue
        elif tag == FDT_END:
            saw_end = True
            break
        else:
            raise ValueError(f"未知的 FDT 结构令牌: {tag}")
    if not saw_end or stack or root is None:
        raise ValueError("FDT 结构未完整闭合")
    return root, rsv_bytes, boot_cpuid


def _serialize_fdt_tree(root, rsv_bytes: bytes, boot_cpuid: int) -> bytes:
    strings = bytearray()
    str_offsets: dict[str, int] = {}

    def intern_str(name: str) -> int:
        off = str_offsets.get(name)
        if off is None:
            off = len(strings)
            strings.extend(name.encode("utf-8") + b"\0")
            str_offsets[name] = off
        return off

    struct_buf = bytearray()

    def emit(node) -> None:
        raw_name = node.name.encode("utf-8") + b"\0"
        struct_buf.extend(struct.pack(">I", FDT_BEGIN_NODE))
        struct_buf.extend(_pad4(raw_name))
        for pname, pval in node.props.items():
            noff = intern_str(pname)
            struct_buf.extend(struct.pack(">III", FDT_PROP, len(pval), noff))
            struct_buf.extend(_pad4(pval))
        for child in node.children:
            emit(child)
        struct_buf.extend(struct.pack(">I", FDT_END_NODE))

    emit(root)
    struct_buf.extend(struct.pack(">I", FDT_END))

    rsv_padded = rsv_bytes + bytes((-len(rsv_bytes)) % 8)
    off_rsvmap = 40
    off_struct = off_rsvmap + len(rsv_padded)
    off_strings = off_struct + len(struct_buf)
    totalsize = off_strings + len(strings)
    header = struct.pack(
        ">10I",
        FDT_MAGIC,
        totalsize,
        off_struct,
        off_strings,
        off_rsvmap,
        17,
        16,
        boot_cpuid,
        len(strings),
        len(struct_buf),
    )
    return header + rsv_padded + bytes(struct_buf) + bytes(strings)


def patch_installer_dtb(dtb_bytes: bytes, *, symbols=None, symbols_file: Path = DEFAULT_SYMBOLS_FILE) -> bytes:
    """向安装器 DTB 注入 ABL SoC 匹配标识与禁用态 DTBO 吸收槽，保持主线设备树纯净与确定性输出。"""
    sym_list = sorted(set(symbols)) if symbols is not None else load_dtbo_symbols(symbols_file)
    root, rsv_bytes, boot_cpuid = _parse_fdt_tree(dtb_bytes)

    orig_model = root.props.get("qcom,mainline-model") or root.props.get("model")
    orig_compat = root.props.get("qcom,mainline-compatible") or root.props.get("compatible")
    if orig_model:
        root.props["qcom,mainline-model"] = orig_model
    if orig_compat:
        root.props["qcom,mainline-compatible"] = orig_compat
    root.props["qcom,msm-id"] = struct.pack(f">{len(SM8650_MSM_IDS)}I", *SM8650_MSM_IDS)
    root.props["qcom,board-id"] = struct.pack(">2I", *SM8650_BOARD_ID)

    node_cls = type(root)
    sym_node = next((c for c in root.children if c.name == "__symbols__"), None)
    if sym_node is not None:
        root.children.remove(sym_node)
    else:
        sym_node = node_cls("__symbols__")

    abl_node = next((c for c in root.children if c.name == "caihong-abl"), None)
    if abl_node is None:
        abl_node = node_cls("caihong-abl")
        root.children.append(abl_node)
    abl_node.props["status"] = b"disabled\0"
    sink_node = next((c for c in abl_node.children if c.name == "overlay-sink"), None)
    if sink_node is None:
        sink_node = node_cls("overlay-sink")
        abl_node.children.append(sink_node)
    ph_bytes = struct.pack(">I", OVERLAY_SINK_PHANDLE)
    sink_node.props["phandle"] = ph_bytes
    sink_node.props["linux,phandle"] = ph_bytes

    for sym in sym_list:
        sym_node.props.setdefault(sym, OVERLAY_SINK_PATH)
    root.children.append(sym_node)

    return _serialize_fdt_tree(root, rsv_bytes, boot_cpuid)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dtb", type=Path, help="输入的主线编译 DTB 路径")
    parser.add_argument("-o", "--output", type=Path, required=True, help="输出的 ABL 兼容 DTB 路径")
    parser.add_argument("--symbols-file", type=Path, default=DEFAULT_SYMBOLS_FILE,
                        help="SM8650 原厂 DTBO 符号名称清单路径")
    args = parser.parse_args(argv)
    patched = patch_installer_dtb(args.input_dtb.read_bytes(), symbols_file=args.symbols_file)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(patched)
    print(f"已生成 ABL 兼容 DTB: {args.output} ({len(patched)} 字节)")


if __name__ == "__main__":
    main()
