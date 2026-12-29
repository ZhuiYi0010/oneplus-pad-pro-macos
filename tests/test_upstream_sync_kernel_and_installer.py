# SPDX-License-Identifier: BSD-2-Clause-Patent
"""上游内核补丁、自动登录 PowerLog 自愈、备份更新检测与 ramoops 定位回归测试。"""

import json
from pathlib import Path
import plistlib
import struct
import tempfile
import unittest
from uuid import UUID

from installer import executor, layout, macos_seed as seed
from installer.state import sha256
from tools import boot_hook

ROOT = Path(__file__).resolve().parents[1]


def _make_fdt(reserved_children=(), *, include_nop=False):
    """构造最小合法的 FDT v17 设备树字节串。"""
    strings = bytearray()
    string_offsets = {}

    def intern(name: str) -> int:
        if name not in string_offsets:
            string_offsets[name] = len(strings)
            strings.extend(name.encode("utf-8") + b"\0")
        return string_offsets[name]

    def pad4(buf: bytearray) -> None:
        buf.extend(b"\0" * (-len(buf) % 4))

    def begin_node(buf: bytearray, name: str) -> None:
        buf.extend(struct.pack(">I", 1))
        buf.extend(name.encode("utf-8") + b"\0")
        pad4(buf)

    def end_node(buf: bytearray) -> None:
        buf.extend(struct.pack(">I", 2))

    def prop(buf: bytearray, name: str, value: bytes) -> None:
        buf.extend(struct.pack(">III", 3, len(value), intern(name)))
        buf.extend(value)
        pad4(buf)

    dt_struct = bytearray()
    begin_node(dt_struct, "")
    prop(dt_struct, "#address-cells", struct.pack(">I", 2))
    prop(dt_struct, "#size-cells", struct.pack(">I", 2))
    if reserved_children:
        begin_node(dt_struct, "reserved-memory")
        if include_nop:
            dt_struct.extend(struct.pack(">I", 4))
        for child_name, props in reserved_children:
            begin_node(dt_struct, child_name)
            for key, val in props.items():
                prop(dt_struct, key, val)
            end_node(dt_struct)
        end_node(dt_struct)
    end_node(dt_struct)
    dt_struct.extend(struct.pack(">I", 9))

    off_mem_rsvmap = 40
    mem_rsvmap = struct.pack(">QQ", 0, 0)
    off_dt_struct = off_mem_rsvmap + len(mem_rsvmap)
    off_dt_strings = off_dt_struct + len(dt_struct)
    totalsize = off_dt_strings + len(strings)
    header = struct.pack(
        ">10I",
        0xD00DFEED,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        off_mem_rsvmap,
        17,
        16,
        0,
        len(strings),
        len(dt_struct),
    )
    return header + mem_rsvmap + bytes(dt_struct) + bytes(strings)


def _rebuild_gpt_with_entry(raw_gpt, part_index, *, type_guid=None, guid=None, attributes=None, name=None):
    """基于合法 GPT 原像修改单个分区项并重新计算主备 CRC。"""
    primary, backup = bytearray(raw_gpt[0]), bytearray(raw_gpt[1])
    total = struct.unpack_from("<Q", primary, layout.SECTOR + 32)[0] + 1
    count, size = struct.unpack_from("<II", primary, layout.SECTOR + 80)
    entries = bytearray(primary[2 * layout.SECTOR:2 * layout.SECTOR + count * size])
    off = (part_index - 1) * size
    kind_b, ident_b, first, last, attrs, raw_name = layout._ENTRY.unpack_from(entries, off)
    if type_guid is not None:
        kind_b = UUID(type_guid).bytes_le
    if guid is not None:
        ident_b = UUID(guid).bytes_le
    if attributes is not None:
        attrs = attributes
    if name is not None:
        raw_name = name.encode("utf-16-le").ljust(72, b"\0")
    layout._ENTRY.pack_into(entries, off, kind_b, ident_b, first, last, attrs, raw_name)
    rebuilt_primary, rebuilt_backup = layout._rebuild(primary, backup, entries)
    return layout.parse_gpt(rebuilt_primary, rebuilt_backup, total)


def _make_stock_android_v4_boot(total_bytes=8192):
    """构造可通过 _stock() 校验的最小 Android v4 boot 镜像。"""
    kernel = bytearray(128)
    # nop; b +0x40 (primary_entry 位于偏移 0x44)
    struct.pack_into("<IIQQQ", kernel, 0, 0xD503201F, 0x14000010, 0, len(kernel), 0x8)
    kernel[56:60] = b"ARMd"
    hdr = bytearray(boot_hook.PAGE)
    struct.pack_into("<8s4I", hdr, 0, b"ANDROID!", len(kernel), 0, 0, boot_hook.V4_HEADER_BYTES)
    struct.pack_into("<I", hdr, 40, 4)
    raw = boot_hook.write_android_v4(hdr, bytes(kernel), b"")
    return raw.ljust(total_bytes, b"\0")


class _FakeTransport:
    def __init__(self, sizes):
        self._sizes = sizes

    def partition_size(self, name):
        return self._sizes[name]


class TestUpstreamSyncKernelAndInstaller(unittest.TestCase):
    def test_kqueue_discover_only_patch_is_only_look(self):
        patch_text = (ROOT / "patches/xnu/upstream-kqueue-wl-discover-only.patch").read_text(encoding="utf-8")
        diff_body = patch_text[patch_text.index("diff --git a/bsd/kern/kern_event.c"):]
        # 严禁保留会令进程永久假死的临时 owner 写入与自定义错误码。
        for forbidden in ("KQ_WL_OWNER_TENTATIVE", "EDISCOVERONLY", "NOTE_WL_UPDATES_MASK_V2", "kqwl_owner = new_owner"):
            self.assertNotIn(forbidden, patch_text)
        # 必须包含完整的“只看”实现。
        for required in (
            "#define NOTE_WL_DISCOVER_ONLY    0x00000200",
            "filt_wlonly_look(const struct kevent_qos_s *kev)",
            "(NOTE_WL_SYNC_WAKE | NOTE_WL_DISCOVER_ONLY)",
            "knote_set_error(kn, 0);\n+\t\treturn 0;",
            "return result;",
        ):
            self.assertIn(required, diff_body)
        # 验证旧版改动位置 filt_wlupdate/kqworkloop_dealloc/kqueue_threadreq_bind 不再出现在 diff 中。
        self.assertNotIn("filt_wlupdate(", diff_body)
        self.assertNotIn("kqworkloop_dealloc(", diff_body)
        self.assertNotIn("kqueue_threadreq_bind(", diff_body)

    def test_owner_volume_group_patch_clears_bindfs_root_va_name(self):
        patch_text = (ROOT / "patches/xnu/upstream-macos-owner-volume-group.patch").read_text(encoding="utf-8")
        marker = "diff --git a/bsd/miscfs/bindfs/bind_vnops.c b/bsd/miscfs/bindfs/bind_vnops.c"
        self.assertIn(marker, patch_text)
        section = patch_text[patch_text.index(marker):patch_text.index("diff --git a/bsd/vfs/vfs_attrlist.c")]
        self.assertIn("if (vnode_isvroot(args->a_vp))", section)
        va_name_pos = section.index("if (VATTR_IS_ACTIVE(args->a_vap, va_name))")
        va_fileid_pos = section.index("if (VATTR_IS_ACTIVE(args->a_vap, va_fileid))")
        self.assertLess(va_name_pos, va_fileid_pos)
        self.assertIn("\t\t\t\t\tVATTR_CLEAR_SUPPORTED(args->a_vap, va_name);", section)

    def test_macos_seed_powerlog_unlock_daemon(self):
        self.assertEqual(
            seed.POWERLOG_UNLOCK_PLIST,
            "Library/LaunchDaemons/org.opd2404.powerlog-after-unlock.plist",
        )
        entries_on = {
            path: (data, mode, uid, gid)
            for path, data, mode, uid, gid in seed.generate_seed_entries({"auto_login": True})
        }
        self.assertIn(seed.POWERLOG_UNLOCK_PLIST, entries_on)
        raw_plist, mode, uid, gid = entries_on[seed.POWERLOG_UNLOCK_PLIST]
        self.assertEqual((mode, uid, gid), (0o644, 0, 0))
        payload = plistlib.loads(raw_plist)
        self.assertEqual(payload["Label"], "org.opd2404.powerlog-after-unlock")
        self.assertIs(payload["RunAtLoad"], True)
        self.assertEqual(payload["ProgramArguments"][:2], ["/bin/sh", "-c"])
        script = payload["ProgramArguments"][2]
        for token in (
            '/usr/bin/who 2>/dev/null | /usr/bin/grep -q " console"',
            "/bin/sleep 2",
            "for attempt in 1 2 3; do",
            "/bin/sleep 3",
            "pid=$(/usr/bin/pgrep -x PerfPowerServices)",
            'CurrentPowerlog.PLSQL',
            '/bin/kill "$pid"',
            "/bin/sleep 5",
        ):
            self.assertIn(token, script)

        entries_off = {
            path for path, *_ in seed.generate_seed_entries({"auto_login": False})
        }
        self.assertNotIn(seed.POWERLOG_UNLOCK_PLIST, entries_off)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os_mount = root / "os"
            data_mount = root / "data"
            (os_mount / seed.TEMPLATE / seed.USER_TEMPLATE / "Non_localized").mkdir(parents=True)
            data_mount.mkdir()
            seed.seed_mounted_data(data_mount, os_mount, {"auto_login": True}, apply_ownership=False)
            plist_path = data_mount / seed.POWERLOG_UNLOCK_PLIST
            self.assertTrue(plist_path.is_file())
            self.assertEqual(plistlib.loads(plist_path.read_bytes())["Label"], "org.opd2404.powerlog-after-unlock")

            # auto_login=False 时应清理已存在的 kcpassword 与 powerlog 自愈守护任务。
            data_mount_off = root / "data-off"
            data_mount_off.mkdir()
            stale_plist = data_mount_off / seed.POWERLOG_UNLOCK_PLIST
            stale_plist.parent.mkdir(parents=True, exist_ok=True)
            stale_plist.write_bytes(raw_plist)
            stale_kc = data_mount_off / "private/etc/kcpassword"
            stale_kc.parent.mkdir(parents=True, exist_ok=True)
            stale_kc.write_bytes(b"stale")
            seed.seed_mounted_data(data_mount_off, os_mount, {"auto_login": False}, apply_ownership=False)
            self.assertFalse(stale_plist.exists())
            self.assertFalse(stale_kc.exists())

    def test_verify_backup_distinguishes_android_update_from_gpt_damage(self):
        stock_raw = layout.build_synthetic_gpt(layout="stock")
        stock = layout.parse_gpt(*stock_raw, 60_817_408)
        plan = layout.plan_layout(stock)
        installed_raw = (plan.new_primary, plan.new_backup)
        init_img = b"ANDROID!".ljust(4096, b"\0")
        vendor_img = b"VNDRBOOT".ljust(4096, b"\0")
        boot_img = _make_stock_android_v4_boot(8192)
        transport = _FakeTransport({"init_boot_a": len(init_img), "vendor_boot_a": len(vendor_img), "boot_a": len(boot_img)})
        info = {"serial": "TEST-SERIAL-0001", "current_slot": "a", "total_sectors": 60_817_408, "sector_size": 4096}

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            files = {
                "gpt-primary.bin": stock.primary,
                "gpt-backup.bin": stock.backup,
                "init_boot_a.img": init_img,
                "vendor_boot_a.img": vendor_img,
                "boot_a.img": boot_img,
            }
            hashes = {}
            for name, content in files.items():
                (folder / name).write_bytes(content)
                hashes[name] = sha256(content)
            (folder / "manifest.json").write_text(
                json.dumps({"serial": "TEST-SERIAL-0001", "disk_guid": stock.disk_guid, "slot": "a", "sha256": hashes}),
                encoding="utf-8",
            )

            # 基线：完全一致的 installed_v2 正常通过。
            table, _, slot = executor._verify_backup_with_slot(transport, folder, info, plan.gpt)
            self.assertEqual((table.disk_guid, slot), (stock.disk_guid, "a"))

            # A/B 活动槽属性标志变化 -> 提示 Android 系统更新且未写入。
            updated_attr = _rebuild_gpt_with_entry(installed_raw, 5, attributes=1 << 50)
            with self.assertRaisesRegex(ValueError, "备份创建后平板曾执行 Android 系统更新"):
                executor._verify_backup_with_slot(transport, folder, info, updated_attr)

            # A/B 类型 GUID 变化 -> 同样提示 Android 系统更新且未写入。
            updated_type = _rebuild_gpt_with_entry(
                installed_raw, 5, type_guid="00000000-0000-4000-8000-000000000001"
            )
            with self.assertRaisesRegex(ValueError, "备份创建后平板曾执行 Android 系统更新"):
                executor._verify_backup_with_slot(transport, folder, info, updated_type)

            # 受保护分区 GUID 变更 -> 仍报告原厂 GPT 不匹配。
            damaged_guid = _rebuild_gpt_with_entry(
                installed_raw, 13, guid="00000000-0000-4000-8000-000000000099"
            )
            with self.assertRaisesRegex(ValueError, "原厂 GPT 不匹配"):
                executor._verify_backup_with_slot(transport, folder, info, damaged_guid)

            # 受保护分区名称变更 -> 仍报告原厂 GPT 不匹配。
            damaged_name = _rebuild_gpt_with_entry(installed_raw, 13, name="tampered")
            with self.assertRaisesRegex(ValueError, "原厂 GPT 不匹配"):
                executor._verify_backup_with_slot(transport, folder, info, damaged_name)

    def test_place_ramoops_updates_only_base_address(self):
        old_base = 0xAFFF00000
        new_base = 0x1FF000000
        size = 0x200000
        other_reg = struct.pack(">QQ", 0x81000000, size)
        extra_prop = struct.pack(">I", 0x20000)

        def build(base_addr):
            return _make_fdt(
                [
                    ("other@81000000", {"reg": other_reg}),
                    ("ramoops@afff00000", {"reg": struct.pack(">QQ", base_addr, size), "record-size": extra_prop}),
                ],
                include_nop=True,
            )

        updated = boot_hook.place_ramoops(build(old_base), new_base)
        self.assertEqual(updated, build(new_base))
        self.assertEqual(boot_hook.place_ramoops(updated, new_base), updated)

        # 非法地址：未按 4 KiB 对齐、负数、布尔值。
        for bad_base in (new_base + 1, -4096, True):
            with self.assertRaises(ValueError):
                boot_hook.place_ramoops(build(old_base), bad_base)

        # 缺失 ramoops@* 节点。
        with self.assertRaisesRegex(ValueError, "ramoops"):
            boot_hook.place_ramoops(_make_fdt([("other@81000000", {"reg": other_reg})]), new_base)

        # reg 长度非 16 字节。
        bad_reg_dtb = _make_fdt([("ramoops@afff00000", {"reg": struct.pack(">II", 0x81000000, size)})])
        with self.assertRaisesRegex(ValueError, "16 字节"):
            boot_hook.place_ramoops(bad_reg_dtb, new_base)

        # 非 FDT 数据。
        with self.assertRaises(ValueError):
            boot_hook.place_ramoops(b"not-a-dtb", new_base)


if __name__ == "__main__":
    unittest.main()
