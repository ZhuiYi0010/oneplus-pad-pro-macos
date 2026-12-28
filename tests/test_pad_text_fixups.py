"""核对引导设备树中已审核的指令清单。"""
import copy
import unittest
from unittest.mock import patch

from installer import assemble, prebuilt
from tests.synthetic_fixtures import make_valid_adt_template


class TextFixups(unittest.TestCase):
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
        for key in ("text-fixup0", "text-fixup7", "text-fixups"):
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
