# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wave 5 UX 电池养护上限、崩溃黑匣子诊断摘要与四文档实装特性同步单测。"""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = next((shutil.which(name) for name in ("gcc", "clang", "cc") if shutil.which(name)), None)
CXX = next((shutil.which(name) for name in ("g++", "clang++", "c++") if shutil.which(name)), None)

WAVE5_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include "userland/pad-companion/CompanionPolicy.h"

int main(void) {
    /* 1. 电池养护上限钳制、三档归类与预设校验 */
    assert(opd2404_charge_limit_clamp_pct(0) == 100);
    assert(opd2404_charge_limit_clamp_pct(-5) == 100);
    assert(opd2404_charge_limit_clamp_pct(40) == 60);
    assert(opd2404_charge_limit_clamp_pct(80) == 80);
    assert(opd2404_charge_limit_clamp_pct(120) == 100);

    assert(opd2404_charge_limit_bucket_pct(70) == 80);
    assert(opd2404_charge_limit_bucket_pct(80) == 80);
    assert(opd2404_charge_limit_bucket_pct(90) == 90);
    assert(opd2404_charge_limit_bucket_pct(96) == 100);
    assert(opd2404_charge_limit_bucket_pct(100) == 100);

    assert(opd2404_charge_limit_is_valid_preset(80) == true);
    assert(opd2404_charge_limit_is_valid_preset(90) == true);
    assert(opd2404_charge_limit_is_valid_preset(100) == true);
    assert(opd2404_charge_limit_is_valid_preset(75) == false);

    assert(opd2404_sysctl_key_is_allowed_write(OPD2404_SYSCTL_CHARGE_LIMIT_PCT) == true);
    assert(opd2404_sysctl_key_is_allowed_write(OPD2404_SYSCTL_CRASHLOG_STATUS) == false);

    /* 2. 充电策略与峰值功率状态解析 */
    PadChargePolicySummary cp;
    assert(opd2404_parse_charge_policy_summary(
        "OPD2404 charge-policy: limit_pct=80 peak_mw=26400 holding=1\n", &cp));
    assert(cp.valid && cp.limit_pct == 80 && cp.peak_deci_w == 264 && cp.holding == true);

    assert(opd2404_parse_charge_policy_summary(
        "OPD2404 charge-policy: limit=90 peak_w=27 bypass=0\n", &cp));
    assert(cp.valid && cp.limit_pct == 90 && cp.peak_deci_w == 270 && cp.holding == false);

    /* 与 PadSc8547.cpp 导出字段 suspended=1 精确对齐 */
    assert(opd2404_parse_charge_policy_summary(
        "OPD2404 sc8547: limit=80 peak_mw=24500 suspended=1\n", &cp));
    assert(cp.valid && cp.limit_pct == 80 && cp.peak_deci_w == 245 && cp.holding == true);

    assert(!opd2404_parse_charge_policy_summary("pending\n", &cp));
    assert(!opd2404_parse_charge_policy_summary(NULL, &cp));
    return 0;
}
'''

STALE_ROTATE_HARNESS = r'''
#undef NDEBUG
#include <assert.h>
#include "userland/rotate/AutoRotatePolicy.h"

int main(void) {
    PadAccelFreshness f;
    opd2404_accel_freshness_init(&f);
    assert(opd2404_accel_sample_is_fresh(&f, 0, 1000, OPD2404_ACCEL_STALE_MS) == false);
    assert(opd2404_accel_sample_is_fresh(&f, 10, 1000, OPD2404_ACCEL_STALE_MS) == true);
    /* 短时窗口内（<= 3000ms）仍允许完成 600ms 稳定防抖 */
    assert(opd2404_accel_sample_is_fresh(&f, 10, 2000, OPD2404_ACCEL_STALE_MS) == true);
    /* 超过 3000ms 未见新事件 -> 判定陈旧，维持当前方向不乱跳 */
    assert(opd2404_accel_sample_is_fresh(&f, 10, 4500, OPD2404_ACCEL_STALE_MS) == false);
    /* 传感器恢复上报新事件后立刻恢复新鲜 */
    assert(opd2404_accel_sample_is_fresh(&f, 11, 5000, OPD2404_ACCEL_STALE_MS) == true);
    return 0;
}
'''


class Wave5UxChargeAndCrashlogTests(unittest.TestCase):
    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_wave5_policy_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "wave5.c"
            exe = Path(tmp) / "wave5"
            src.write_text(WAVE5_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CXX, "PATH 中没有 C++ 编译器")
    def test_wave5_policy_cpp17(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "wave5.cpp"
            exe = Path(tmp) / "wave5_cpp"
            src.write_text(WAVE5_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)

    def test_companion_charge_limit_and_crashlog_contracts(self):
        hdr = (ROOT / "userland/pad-companion/CompanionPolicy.h").read_text(encoding="utf-8")
        src = "\n".join(
            (ROOT / "userland/pad-companion" / name).read_text(encoding="utf-8")
            for name in ("PadCompanion.m", "CaihongStatusPopover.h", "CaihongMetrics.h")
        )
        for sym in (
            "hw.opd2404_charge_limit_pct",
            "hw.opd2404_charge_policy_status",
            "hw.opd2404_crashlog_status",
        ):
            self.assertIn(sym, hdr)
        for token in (
            "OPD2404_SYSCTL_CHARGE_LIMIT_PCT",
            "OPD2404_SYSCTL_CHARGE_POLICY_STATUS",
            "OPD2404_SYSCTL_CRASHLOG_STATUS",
            "popoverSetChargeLimitPercent:",
            "onSegChargeLimitChanged:",
            "opd2404_charge_limit_bucket_pct",
            "opd2404_charge_limit_is_valid_preset",
            "opd2404_parse_charge_policy_summary",
            "crashlogHasPanic",
            "Crash Blackbox:",
            "检测到上次异常重启崩溃记录",
            "电池养护上限",
            "Charge Limit:",
        ):
            self.assertIn(token, src)

    def test_four_docs_wave5_feature_alignment(self):
        readme_zh = (ROOT / "README.md").read_text(encoding="utf-8")
        readme_en = (ROOT / "README.en.md").read_text(encoding="utf-8")
        faq_zh = (ROOT / "docs/FAQ.md").read_text(encoding="utf-8")
        faq_en = (ROOT / "docs/FAQ.en.md").read_text(encoding="utf-8")

        for doc in (readme_zh, faq_zh):
            for phrase in ("Retina HiDPI", "30 Hz", "120 Hz", "电池养护上限", "纯 macOS 单系统", "仅干净重装 macOS"):
                self.assertIn(phrase, doc)
        for doc in (readme_en, faq_en):
            for phrase in ("Retina HiDPI", "30 Hz", "120 Hz", "charge-limit" if doc is readme_en else "Charge Limit", "pure-macOS", "clean macOS reinstall"):
                self.assertIn(phrase, doc)

        self.assertIn("四向旋屏动态声道重映射", readme_zh)
        self.assertIn("rotation-aware stereo channel remapping", readme_en)
        self.assertIn("hw.opd2404_crashlog_status", faq_zh)
        self.assertIn("hw.opd2404_crashlog_status", faq_en)

    @unittest.skipUnless(CC, "PATH 中没有 C 编译器")
    def test_stale_accel_sensor_guard_c11(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "stale_rot.c"
            exe = Path(tmp) / "stale_rot"
            src.write_text(STALE_ROTATE_HARNESS, encoding="utf-8")
            subprocess.run(
                [CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{ROOT}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)
        rot_src = (ROOT / "userland/rotate/pad-rotated.m").read_text(encoding="utf-8")
        self.assertIn("opd2404_accel_sample_is_fresh", rot_src)
        self.assertIn("OPD2404_ACCEL_STALE_MS", rot_src)


if __name__ == "__main__":
    unittest.main()
