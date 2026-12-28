# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Keep the decoder service, plug-in registration and IRIS33 inventory in sync."""
import re
import unittest

from scripts import build_pad_video_service as service


class VideoService(unittest.TestCase):
    def setUp(self):
        self.factory = service.SRC.read_text(encoding="utf-8")
        codecs = {"H264": "avc1", "HEVC": "hvc1", "VP9": "vp09", "AV1": "av01"}
        cases = re.findall(r'case kCMVideoCodecType_(\w+):\s+return CFSTR\("paravirtualized:([\w.]+)"\)', self.factory)
        self.asked = {codecs[name]: ident for name, ident in cases}

    def test_names_match_kernel_inventory(self):
        host = (service.ROOT / "patches/iris33/caihong-av1-decode.patch").read_text(encoding="utf-8")
        offered = dict(re.findall(r'^[+ ] +\{"(\w{4})", "(com\.unixnu\.videodecoder[\w.]+)"', host, re.M))
        self.assertEqual(len(offered), 4)
        self.assertEqual(self.asked, offered)

    def test_profiles_and_factory_for_every_codec(self):
        entries = service.info_plist()["CMClassImplementations"]
        self.assertCountEqual([e["CMMatchingInfo"]["VTCodecType"][0] for e in entries], self.asked.keys())
        self.assertEqual(len({e["CMClassImplementationID"] for e in entries}), len(entries))
        for entry in entries:
            match = entry["CMMatchingInfo"]
            codec, = match["VTCodecType"]
            self.assertTrue(0 < match["VTRating"] < 400)
            self.assertIn(entry["CMFactoryFunction"] + "(", self.factory)
            caps = match["VTDecoderCapabilities"]
            profiles = caps["VTSupportedProfiles"]
            if codec == "hvc1":
                self.assertEqual(profiles, [1, 2])  # IRIS33 dcap reports Main and Main 10.
            self.assertEqual(caps["VTPerProfileSupport"],
                             {str(p): {"VTIsHardwareAccelerated": True} for p in profiles})


if __name__ == "__main__":
    unittest.main()
