# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compile the board's actual IOAV selection and 44-byte readback on a mock display."""
import ast
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DisplayModes(unittest.TestCase):
    @unittest.skipUnless(shutil.which("c++"), "C++ compiler required")
    def test_color_timing_and_lazy_initialization(self):
        color = (ROOT / "package/PadDpuColor.inc").read_text()
        query = (ROOT / "package/PadLegacyDigitalMode.inc").read_text()
        script = ast.parse((ROOT / "scripts/build_pad_display.py").read_text(encoding="utf-8"))
        setters = [node.elts[1].value for node in ast.walk(script)
                   if isinstance(node, ast.Tuple) and len(node.elts) == 2
                   and isinstance(node.elts[0], ast.Constant) and isinstance(node.elts[0].value, str)
                   and node.elts[0].value.startswith("if(colorID!=kDisplayColorID")]
        self.assertEqual(len(setters), 1)
        helpers = color[color.index("uint32_t padActiveColorID"):color.index("bool padPrepareColor()")]
        select = color[color.index("IOReturn padSelectColorId"):color.index("bool padRestoreColor")]
        source = r"""
#include <cassert>
#include <cstdint>
#include <cstring>
#define OPD2404_DIRECT_GOP 1
using task_t = int;
using IOReturn = int;
constexpr int kIOReturnBadArgument=1, kIOReturnUnsupported=2, kIOReturnNotReady=3, kIOReturnSuccess=0;
constexpr uint32_t kDisplayColorID=100, kDisplayTimingID=120;
constexpr bool padQdcmAvailable=CALIBRATED;
struct Display {
    bool primary=true, bootMapping=true, padDsiHost[2]={true,true};
    uint32_t padActivePanelHz=120, property=100;
    bool padLayoutLatched=true, padDpu=false, padQualified=false, padBlanked=false;
    struct Color {
        uint32_t colorId=100, igcMode=0, gamutMode=0, ditherMode=0, ditherHwMode=0;
        bool igcManual=false, gamutManual=false;
    } padColorDiag, *padColor=nullptr;
    bool padDisplayBusLive(){return false;}
    unsigned padResolveDitherMode(){return 0;}
    void padSetIgcInternal(unsigned,bool){}
    void padSetGamutInternal(unsigned,bool){}
    void padApplyDitherHw(unsigned){}
    void setProperty(const char *,unsigned v,int){property=v;}
    uint32_t padTimingId(uint32_t hz)const{return hz;}
    IOReturn padSelectTimingId(uint32_t id) {
        if (id!=60 && id!=120) return kIOReturnBadArgument;
        padActivePanelHz=id;
        return 0;
    }
""" + helpers + select + query.replace(" const override", " const") + """
    IOReturn set(uint32_t colorID, uint32_t timingID) {
""" + setters[0] + """
        return kIOReturnSuccess;
    }
    void check(unsigned id,unsigned hz) {
        uint32_t buf[11]={};
        assert(!getDigitalModeBlock(0,65,0,nullptr,0,reinterpret_cast<uint8_t*>(buf),44));
        assert(buf[1]==id && buf[2]==hz && property==id);
        assert(getDigitalModeBlock(0,65,0,nullptr,0,reinterpret_cast<uint8_t*>(buf),43));
    }
};
int main(){
    Display d;
    d.check(100,120);
    assert(!d.set(101,60));
    d.check(101,60);
    assert(d.set(100,999));
    d.check(101,60);
    assert(d.set(107,120));
    d.check(101,60);
    for (auto id : {102u,103u,104u,105u,106u}) {
        if (padQdcmAvailable) {
            assert(!d.set(id,120));
            d.check(id,120);
        } else {
            assert(d.set(id,120));
            d.check(101,60);
        }
    }
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "display"
            for available in ("true", "false"):
                subprocess.run(["c++", "-std=c++17", "-include", "initializer_list",
                                "-DCALIBRATED=" + available, "-x", "c++", "-", "-o", str(exe)],
                               input=source, text=True, check=True)
                subprocess.run([str(exe)], check=True)

    def test_24bpp_link_cannot_negotiate_hdr(self):
        ext = (ROOT / "package/PadExternalDisplay.cpp").read_text()
        self.assertRegex(ext, r"kExtColorIDMax\s*=\s*kExtColorID \+ 1;")
        self.assertIn("colorID > kExtColorIDMax", ext)
        self.assertNotIn("kExtColorID + 2u", ext)
        for mode in ("PQ", "HLG"):
            self.assertIn(f'"Supports{mode}EOTF", kOSBooleanFalse', ext)
