# SPDX-License-Identifier: BSD-2-Clause-Patent
"""上游用户态合入回归测试：OSK 进程存活对账、内置麦克风/扬声器数据源、CoreFP x18 安全 qsort。"""

from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CC = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
CFLAGS = ["-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]

OSK_POLICY_TEST = r"""
#undef NDEBUG
#include <assert.h>
#include "userland/osk/OskPolicy.h"

int main(void) {
    /* 1. enabled=true 但 Assistive Control 进程已退出：必须触发开启 */
    enum PadOskDualState last = PAD_OSK_DUAL_LEAVE;
    assert(opd2404_osk_dual_switches_state(&last, PAD_OSK_DUAL_ON, true, false) == true);
    assert(last == PAD_OSK_DUAL_ON);

    /* 2. 偏好与进程均已运行：不再重复触发 */
    assert(opd2404_osk_dual_switches_state(&last, PAD_OSK_DUAL_ON, true, true) == false);

    /* 3. enabled=false 但进程残留：再次要求开启仍需触发 */
    assert(opd2404_osk_dual_switches_state(&last, PAD_OSK_DUAL_ON, false, true) == true);

    /* 4. 状态切换到 OFF 时即使 enabled=false 只要 running=true 也必须触发关闭 */
    assert(opd2404_osk_dual_switches_state(&last, PAD_OSK_DUAL_OFF, false, true) == true);
    assert(last == PAD_OSK_DUAL_OFF);

    /* 5. OFF 状态保持不变时不再干扰用户手动开关 */
    assert(opd2404_osk_dual_switches_state(&last, PAD_OSK_DUAL_OFF, false, true) == false);
    assert(opd2404_osk_dual_switches_state(&last, PAD_OSK_DUAL_OFF, true, true) == false);

    /* 6. 从 ON 切到 OFF，enabled=true, running=false 仍需触发关闭以清偏好 */
    last = PAD_OSK_DUAL_ON;
    assert(opd2404_osk_dual_switches_state(&last, PAD_OSK_DUAL_OFF, true, false) == true);

    /* 7. NULL 指针保护 */
    assert(opd2404_osk_dual_switches_state(NULL, PAD_OSK_DUAL_ON, false, false) == false);
    assert(opd2404_osk_dual_switches(NULL, PAD_OSK_DUAL_ON, false) == false);

    /* 8. 穷举 3x3x2x2 真值表 */
    const enum PadOskDualState states[] = {PAD_OSK_DUAL_LEAVE, PAD_OSK_DUAL_ON, PAD_OSK_DUAL_OFF};
    for (int pi = 0; pi < 3; ++pi) {
        for (int wi = 0; wi < 3; ++wi) {
            for (int en = 0; en < 2; ++en) {
                for (int ru = 0; ru < 2; ++ru) {
                    enum PadOskDualState st = states[pi];
                    const bool want = states[wi];
                    const bool changed = (states[wi] != states[pi]);
                    const bool expected = (states[wi] == PAD_OSK_DUAL_ON)
                        ? !(en && ru)
                        : (states[wi] == PAD_OSK_DUAL_OFF && (en || ru) && changed);
                    (void)want;
                    assert(opd2404_osk_dual_switches_state(&st, states[wi], en != 0, ru != 0) == expected);
                    assert(st == states[wi]);
                }
            }
        }
    }

    /* 9. 原 3 参数封装兼容调用（等价于 running == enabled） */
    last = PAD_OSK_DUAL_LEAVE;
    assert(opd2404_osk_dual_switches(&last, PAD_OSK_DUAL_ON, false) == true);
    assert(opd2404_osk_dual_switches(&last, PAD_OSK_DUAL_ON, true) == false);
    assert(opd2404_osk_dual_switches(&last, PAD_OSK_DUAL_OFF, true) == true);
    assert(opd2404_osk_dual_switches(&last, PAD_OSK_DUAL_OFF, true) == false);
    return 0;
}
"""

COREFP_HARNESS_TEMPLATE = r"""
#undef NDEBUG
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define COREFP_X18_MAX_SLOTS 64u

typedef struct {
    uint64_t tid;
    uint64_t darwin_x18;
    uint64_t depth;
    uint64_t reserved;
} corefp_x18_slot_t;

static corefp_x18_slot_t g_corefp_x18_slots[COREFP_X18_MAX_SLOTS];

typedef struct { int locked; } fake_mutex_t;
#define PTHREAD_MUTEX_INITIALIZER {0}
static fake_mutex_t g_x18_slot_lock = PTHREAD_MUTEX_INITIALIZER;
static void pthread_mutex_lock(fake_mutex_t *m) { m->locked++; }
static void pthread_mutex_unlock(fake_mutex_t *m) { m->locked--; }

static uint64_t g_fake_tid = 0x1000ULL;
static uint64_t current_tid_key(void) { return g_fake_tid; }

__SLOT_FUNCS__

static uint64_t g_last_call2_x18 = 0;
static uint64_t corefp_x18_call2(void *fn, uint64_t a0, uint64_t a1) {
    uint64_t (*cmp)(uint64_t, uint64_t) = (uint64_t (*)(uint64_t, uint64_t))fn;
    g_last_call2_x18 = corefp_x18_slot_push(0ULL);
    uint64_t r = cmp(a0, a1);
    (void)corefp_x18_slot_pop();
    return r;
}

__QSORT_FUNCS__

/* 返回带高 32 位非零脏位的比较结果，验证 (int)(int32_t) 截断语义 */
static uint64_t dirty_cmp_int(uint64_t pa, uint64_t pb) {
    int a = *(const int *)(uintptr_t)pa;
    int b = *(const int *)(uintptr_t)pb;
    int32_t diff = (a > b) - (a < b);
    assert(g_last_call2_x18 == 0x1122334455667788ULL);
    return (0xdeadbeefULL << 32) | (uint32_t)diff;
}

static uint64_t cmp_u8_byte(uint64_t pa, uint64_t pb) {
    const uint8_t *a = (const uint8_t *)(uintptr_t)pa;
    const uint8_t *b = (const uint8_t *)(uintptr_t)pb;
    return (0x12345678ULL << 32) | (uint32_t)((*a > *b) - (*a < *b));
}

int main(void) {
    /* 1. 嵌套 push 必须保留最外层 darwin_x18 */
    uint64_t depth = 99;
    assert(corefp_x18_slot_peek(&depth) == 0 && depth == 0);
    assert(corefp_x18_slot_push(0x1122334455667788ULL) == 0x1122334455667788ULL);
    assert(corefp_x18_slot_peek(&depth) == 0x1122334455667788ULL && depth == 1);
    assert(corefp_x18_slot_push(0ULL) == 0x1122334455667788ULL);
    assert(corefp_x18_slot_peek(&depth) == 0x1122334455667788ULL && depth == 2);
    assert(corefp_x18_slot_pop() == 0x1122334455667788ULL);
    assert(corefp_x18_slot_peek(&depth) == 0x1122334455667788ULL && depth == 1);

    /* 2. 在嵌套槽位中调用 corefp_shim_qsort，验证高 32 位脏位截断及排序结果 */
    int arr[] = {42, -7, 19, 0, 19, 100, -100, 3, 2, 1};
    corefp_shim_qsort(arr, sizeof(arr) / sizeof(arr[0]), sizeof(arr[0]), (void *)(uintptr_t)dirty_cmp_int);
    for (size_t i = 1; i < sizeof(arr) / sizeof(arr[0]); ++i) {
        assert(arr[i - 1] <= arr[i]);
    }
    assert(corefp_x18_slot_peek(&depth) == 0x1122334455667788ULL && depth == 1);
    assert(corefp_x18_slot_pop() == 0x1122334455667788ULL);
    assert(corefp_x18_slot_peek(&depth) == 0 && depth == 0);

    /* 3. nmemb * size 溢出保护 */
    uint8_t dummy[16] = {9, 8, 7, 6};
    corefp_shim_qsort(dummy, (SIZE_MAX / 4u) + 1u, 4u, (void *)(uintptr_t)cmp_u8_byte);
    assert(dummy[0] == 9);

    /* 4. 超过 swap 栈缓冲 (64B) 的非对齐元素 (513B) 排序 */
    uint8_t big[3][513];
    memset(big[0], 3, sizeof(big[0]));
    memset(big[1], 1, sizeof(big[1]));
    memset(big[2], 2, sizeof(big[2]));
    corefp_shim_qsort(big, 3u, sizeof(big[0]), (void *)(uintptr_t)cmp_u8_byte);
    assert(big[0][0] == 1 && big[0][512] == 1);
    assert(big[1][0] == 2 && big[1][512] == 2);
    assert(big[2][0] == 3 && big[2][512] == 3);
    assert(g_x18_slot_lock.locked == 0);
    return 0;
}
"""


def extract_between(text: str, start_marker: str, end_marker: str) -> str:
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


class UpstreamSyncUserlandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _compile_and_run(self, name: str, code: str) -> None:
        src = self.root / f"{name}.c"
        exe = self.root / (f"{name}.exe" if os.name == "nt" else name)
        src.write_text(code, encoding="utf-8", newline="\n")
        subprocess.run([CC, *CFLAGS, "-I", str(ROOT), str(src), "-o", str(exe)], check=True)
        subprocess.run([str(exe)], check=True)

    @unittest.skipUnless(CC, "需要 C11 编译器")
    def test_osk_policy_dual_switches_state(self):
        self._compile_and_run("osk_policy_dual", OSK_POLICY_TEST)

    def test_osk_agent_reconciles_running_state(self):
        header = (ROOT / "userland/osk/OskPolicy.h").read_text(encoding="utf-8")
        agent = (ROOT / "userland/osk/pad-osk.m").read_text(encoding="utf-8")
        self.assertIn("opd2404_osk_dual_switches_state", header)
        self.assertIn("UaGet isEnabled, isRunning,", agent)
        self.assertIn('dlsym(handle, "_UniversalAccessAssistiveControlIsRunning")', agent)
        self.assertIn("gUa.isRunning ? (bool)gUa.isRunning() : enabled", agent)
        self.assertIn("opd2404_osk_dual_switches_state(&gSystemWanted, target.system, enabled, running)", agent)
        self.assertIn("gUa.setEnabled(target.system == PAD_OSK_DUAL_ON, false, true, true);", agent)
        self.assertNotIn("gUa.setEnabled(!enabled, false, true, true);", agent)
        self.assertIn("running=%d->%d", agent)

    def test_audio_hal_readonly_data_sources(self):
        src = (ROOT / "drivers/PadAudioHal/PadAudioPlugIn.c").read_text(encoding="utf-8")
        for token in (
            "kOutDataSource = 20",
            "kMicDataSource = 21",
            "kMaxObject     = 21",
            "kPadDataSourceInternalSpeaker = 0x6973706bu",
            "kPadDataSourceInternalMic     = 0x696d6963u",
            "kAudioSelectorControlClassID",
            "kAudioDataSourceControlClassID",
            "kAudioSelectorControlPropertyCurrentItem",
            "kAudioSelectorControlPropertyAvailableItems",
            "kAudioSelectorControlPropertyItemName",
            "kAudioDevicePropertyDataSource",
            "kAudioDevicePropertyDataSources",
            "kAudioDevicePropertyDataSourceNameForIDCFString",
            "kAudioHardwareIllegalOperationError",
            'CFSTR("OnePlus Pad Pro Microphone")',
            'CFSTR("OnePlus Pad Pro Speakers")',
            "CFRetain(name);",
        ):
            self.assertIn(token, src)
        # 确保数据源控制对象与设备数据源属性均未加入可写白名单
        settable = extract_between(src, "static OSStatus IsPropertySettable(", "static const Float32 kMinDb")
        for forbidden in ("kOutDataSource", "kMicDataSource", "DataSource"):
            self.assertNotIn(forbidden, settable)
        # 确保 objects() 按方向正确挂载只读数据源对象
        self.assertIn("list[n++] = kOutDataSource;", src)
        self.assertIn("list[n++] = kMicDataSource;", src)
        # 确保 GetPropertyDataSize 不读取未初始化的 scratch 作为 AudioValueTranslation
        get_size = extract_between(src, "static OSStatus GetPropertyDataSize(", "static UInt32 objects(")
        self.assertIn("kAudioDevicePropertyDataSourceNameForIDCFString", get_size)
        self.assertIn("sizeof(AudioValueTranslation)", get_size)
        self.assertIn("kAudioSelectorControlPropertyItemName", get_size)

    def test_corefp_helper_symbols_and_encoding(self):
        shim = (ROOT / "package/corefp-helper/bionic_shim.c").read_text(encoding="utf-8")
        asm = (ROOT / "package/corefp-helper/x18_trampoline.S").read_text(encoding="utf-8")
        hdr = (ROOT / "package/corefp-helper/x18_trampoline.h").read_text(encoding="utf-8")

        for rel in (
            "userland/osk/OskPolicy.h",
            "userland/osk/pad-osk.m",
            "drivers/PadAudioHal/PadAudioPlugIn.c",
            "package/corefp-helper/bionic_shim.c",
            "package/corefp-helper/x18_trampoline.S",
            "package/corefp-helper/x18_trampoline.h",
        ):
            raw = (ROOT / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{rel} 不应包含 BOM")
            self.assertNotIn(b"\r", raw, f"{rel} 不应包含 CRLF/CR")

        self.assertIn("uint64_t corefp_x18_slot_push(uint64_t darwin_x18);", hdr)
        self.assertIn("uint64_t corefp_x18_slot_pop(void);", hdr)
        self.assertIn("uint64_t corefp_x18_slot_peek(uint64_t *out_depth);", hdr)
        self.assertIn("COREFP_SHIM_TRAMP corefp_tramp_qsort,                     corefp_shim_qsort", asm)
        self.assertIn(
            "COREFP_SHIM_TRAMP corefp_tramp_test_peek_slot_x18,        corefp_shim_test_peek_slot_x18",
            asm,
        )
        self.assertEqual(len(re.findall(r"corefp_tramp_qsort", asm)), 1)
        self.assertIn("DECL_TRAMP(qsort);", shim)
        self.assertIn("DECL_TRAMP(test_peek_slot_x18);", shim)
        self.assertIn("SHIM_FN(qsort),", shim)
        self.assertIn('"unixnu_test_peek_slot_x18"', shim)
        self.assertIn("if (nmemb > SIZE_MAX / size) return;", shim)
        self.assertIn("(int)(int32_t)corefp_x18_call2(", shim)
        self.assertNotIn("qsort_r(", shim)

    @unittest.skipUnless(CC, "需要 C11 编译器")
    def test_corefp_slot_and_qsort_runtime(self):
        shim = (ROOT / "package/corefp-helper/bionic_shim.c").read_text(encoding="utf-8")
        slot_funcs = extract_between(
            shim,
            "uint64_t corefp_x18_slot_push(uint64_t darwin_x18) {",
            "// ---------------------------------------------------------------------------\n// Global Bionic runtime state",
        )
        qsort_funcs = extract_between(
            shim,
            "static void corefp_swap_bytes(",
            "void *corefp_shim___memcpy_chk(",
        )
        code = (
            COREFP_HARNESS_TEMPLATE
            .replace("__SLOT_FUNCS__", slot_funcs)
            .replace("__QSORT_FUNCS__", qsort_funcs)
        )
        self._compile_and_run("corefp_qsort_runtime", code)


if __name__ == "__main__":
    unittest.main()
