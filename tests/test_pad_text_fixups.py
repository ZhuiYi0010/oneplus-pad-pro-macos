"""核对引导设备树中已审核的指令清单。"""
import copy
import unittest
from unittest.mock import patch

from installer import assemble, prebuilt
from tests.synthetic_fixtures import make_valid_adt_template


class TextFixups(unittest.TestCase):
    def test_26c62_cache_slices_and_adt_roundtrip(self):
        records = [
            f"dyld_shared_cache_arm64e.11,{0x1AFA1D7F4 - 0x1A8400000:x},73961d94,3b841894",
            f"dyld_shared_cache_arm64e.07,{0x19E8963D0 - 0x198400000:x},60010036,1f2003d5",
        ]
        self.assertEqual(assemble.BOARD["payload"]["text_fixups"], records)
        data, slots = make_valid_adt_template()
        prebuilt.audit_adt_template(data, slots)
        nodes = {}
        self.assertEqual(assemble._walk_adt(data, 0, (), nodes)[0], len(data))
        pos, size = nodes[("chosen",)][3]["text-fixups"]
        first, second = [row.encode("ascii") + b"\0" for row in records]
        self.assertEqual(data[pos:pos + size], first + second)
        for bad in (first, second, first * 2, second + first, first + second[:-1], first + second + b"\0"):
            tree = bytearray(data)
            assemble._set_adt_property(tree, ("chosen",), "text-fixups", bad)
            with self.assertRaisesRegex(prebuilt.ComplianceError, "清单"):
                prebuilt.audit_adt_runtime(tree)
        tree = bytearray(data)
        assemble._set_adt_property(tree, ("defaults",), "text-fixups", first + second)
        with self.assertRaisesRegex(prebuilt.ComplianceError, "/chosen"):
            prebuilt.audit_adt_runtime(tree)
        with patch.dict(assemble.BOARD["payload"], text_fixups=[]):
            missing, _ = make_valid_adt_template()
        with self.assertRaisesRegex(prebuilt.ComplianceError, "缺少"):
            prebuilt.audit_adt_runtime(missing)

    def test_chosen_only_and_version(self):
        data, slots = make_valid_adt_template()
        data = bytearray(data)
        assemble.audit_text_fixups(data)
        entry = "fixture,100,01020304,05060708"
        assemble._set_adt_property(data, ("chosen",), "text-fixups", entry.encode() + b"\0")
        with self.assertRaisesRegex(prebuilt.ComplianceError, "清单"):
            prebuilt.audit_adt_template(data, slots)
        with patch.dict(assemble.BOARD["payload"], text_fixups=[entry]):
            assemble.audit_text_fixups(data)
            for key in ("ipsw", "runtime"):
                board = copy.deepcopy(assemble.BOARD)
                (board if key == "ipsw" else board["payload"])[key]["build"] = "26C5035r"
                with self.assertRaisesRegex(ValueError, "26C62"):
                    assemble.audit_text_fixups(data, board)
            for bad in (b"", entry.encode(), entry.encode() + b"\0\0"):
                assemble._set_adt_property(data, ("chosen",), "text-fixups", bad)
                with self.assertRaises(ValueError):
                    assemble.audit_text_fixups(data)

    def test_release_args_and_kernel_capacity(self):
        for key in ("text-fixup", "text-fixup0", "text-fixup7", "text-fixup31", "text-fixups"):
            for args in ({key: "fixture"}, f"-v {key}=fixture"):
                with self.assertRaisesRegex(prebuilt.ComplianceError, "清单"):
                    prebuilt.audit_kernel_args(args)
        data, _ = make_valid_adt_template()
        rows = [f"fixture,{i*4:x},01020304,05060708" for i in range(33)]
        with patch.dict(assemble.BOARD["payload"], text_fixups=rows):
            with self.assertRaisesRegex(ValueError, "32"):
                assemble.audit_text_fixups(data)
        with patch.dict(assemble.BOARD["payload"], text_fixups=rows[:1]*2):
            with self.assertRaisesRegex(ValueError, "范围"):
                assemble.audit_text_fixups(data)
        with patch.dict(assemble.BOARD["payload"], text_fixups=[
                "fixture,100,0000000000000000,1111111111111111", "fixture,104,01020304,05060708"]):
            with self.assertRaisesRegex(ValueError, "范围"):
                assemble.audit_text_fixups(data)
        with patch.dict(assemble.BOARD["arch"], page_size=4096):
            with self.assertRaisesRegex(ValueError, "16 KiB"):
                assemble.audit_text_fixups(data)

    def test_invalid_instruction_ranges(self):
        data, _ = make_valid_adt_template()
        for record in ("100,00,01020304", "fff,01020304,05060708", "100,01020304,01020304",
                       "3ffc,0000000000000000,1111111111111111", "fffffffffffffffc,00000000,11111111"):
            with patch.dict(assemble.BOARD["payload"], text_fixups=["fixture," + record]):
                with self.assertRaisesRegex(ValueError, "格式|对齐"):
                    assemble.audit_text_fixups(data)
