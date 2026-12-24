#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Generate freestanding 2-bit anti-aliased RLE glyph and vector icon assets (`boot/ui_assets.h`).

Shared by the UEFI 3K graphical boot picker and the tablet RAM touch installer UI.
Uses Win32 GDI (Microsoft YaHei UI) on Windows with zero third-party packages.
"""

import ctypes
from ctypes import wintypes
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "boot/ui_assets.h"

# All Chinese and punctuation glyphs used across boot/picker_ui.h, PadUiPicker.c, and pad_installer_ui.c.
UI_TEXT_CORPUS = "".join([
    # Printable ASCII 0x20..0x7E
    "".join(chr(c) for c in range(0x20, 0x7F)),
    # Punctuation & symbols
    "·—…，。：；！？（）【】《》、“”‘’％＋－×÷℃",
    # UEFI picker & boot notices
    "启动选择上一正常版本进入关机音量键切换电源轻触确认将在秒后自动当前连续未已至失败暂停引导单次请求能清除停留菜单目标系统尚安装无法模式重启恢复默认",
    # Tablet touch installer wizard (welcome, storage, network, confirm, progress, done, error)
    "一加平板双系统安装向导欢迎使用设备概览型号内存闪存电量充电中已解锁未解锁原厂布局含守卫数据保留原有无损缩容推荐清空重新分盘空间分配调节容量至少可用剩余总计",
    "网络连接无线扫描刷新热点列表密码可选局域网代理地址输入退格空格大小写符号完成取消返回下一步继续上一步等待电脑推送接管正在",
    "确认操作摘要风险提示个人照片应用设置不会被删除彻底格式化所有文件开始升级旧版回退槽备份至",
    "环境与核验调整分区获取系统组件本机合成内核数据卷写入双系统引导下载速率预计剩余时间分钟进度百分比",
    "安装完成升级完成恢复完成立即重启进入桌面发生错误详情日志查看安全关机稍后重试",
    "元数据加密已锁定为保护原厂数据已拒绝写入请先在解锁环境中解密缩容或手动改选清空模式",
    "检测中连接成功连接失败信号强度开放网络加密网络",
    "初始管理员账户名密码自动登录开启关闭默认启用屏幕软键盘与简体中文拼音轻触编辑",
    "活动槽位动态快照合并等待未知桌面开机系统",
])


class MAT2(ctypes.Structure):
    _fields_ = [
        ("eM11", ctypes.c_uint32),
        ("eM12", ctypes.c_uint32),
        ("eM21", ctypes.c_uint32),
        ("eM22", ctypes.c_uint32),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class GLYPHMETRICS(ctypes.Structure):
    _fields_ = [
        ("gmBlackBoxX", ctypes.c_uint),
        ("gmBlackBoxY", ctypes.c_uint),
        ("gmptGlyphOrigin", POINT),
        ("gmCellIncX", ctypes.c_short),
        ("gmCellIncY", ctypes.c_short),
    ]


class TEXTMETRICW(ctypes.Structure):
    _fields_ = [
        ("tmHeight", ctypes.c_long),
        ("tmAscent", ctypes.c_long),
        ("tmDescent", ctypes.c_long),
        ("tmInternalLeading", ctypes.c_long),
        ("tmExternalLeading", ctypes.c_long),
        ("tmAveCharWidth", ctypes.c_long),
        ("tmMaxCharWidth", ctypes.c_long),
        ("tmWeight", ctypes.c_long),
        ("tmOverhang", ctypes.c_long),
        ("tmDigitizedAspectX", ctypes.c_long),
        ("tmDigitizedAspectY", ctypes.c_long),
        ("tmFirstChar", ctypes.c_wchar),
        ("tmLastChar", ctypes.c_wchar),
        ("tmDefaultChar", ctypes.c_wchar),
        ("tmBreakChar", ctypes.c_wchar),
        ("tmItalic", ctypes.c_byte),
        ("tmUnderlined", ctypes.c_byte),
        ("tmStruckOut", ctypes.c_byte),
        ("tmPitchAndFamily", ctypes.c_byte),
        ("tmCharSet", ctypes.c_byte),
    ]


def rle_encode_2bit(pixels):
    """Pack 2-bit alpha values (0..3) into RLE bytes: (count-1)<<2 | alpha, count in 1..64."""
    out = bytearray()
    n = len(pixels)
    i = 0
    while i < n:
        val = pixels[i] & 3
        run = 1
        while i + run < n and run < 64 and (pixels[i + run] & 3) == val:
            run += 1
        out.append(((run - 1) << 2) | val)
        i += run
    return bytes(out)


def rasterize_font_win32(codepoints, pixel_height, weight=400, face="Microsoft YaHei UI"):
    gdi32 = ctypes.windll.gdi32
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.GetTextMetricsW.argtypes = [wintypes.HDC, ctypes.POINTER(TEXTMETRICW)]
    gdi32.GetTextMetricsW.restype = wintypes.BOOL
    gdi32.GetGlyphOutlineW.argtypes = [
        wintypes.HDC, ctypes.c_uint, ctypes.c_uint,
        ctypes.POINTER(GLYPHMETRICS), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(MAT2),
    ]
    gdi32.GetGlyphOutlineW.restype = wintypes.DWORD
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]

    hdc = gdi32.CreateCompatibleDC(0)
    hfont = gdi32.CreateFontW(-pixel_height, 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 4, 0, face)
    old = gdi32.SelectObject(hdc, hfont)
    tm = TEXTMETRICW()
    gdi32.GetTextMetricsW(hdc, ctypes.byref(tm))
    ascent = tm.tmAscent
    line_height = tm.tmHeight
    mat = MAT2(0x00010000, 0, 0, 0x00010000)
    GGO_GRAY8_BITMAP = 6
    GDI_ERROR = 0xFFFFFFFF

    glyphs = []
    blob = bytearray()
    for cp in sorted(set(codepoints)):
        gm = GLYPHMETRICS()
        size = gdi32.GetGlyphOutlineW(hdc, cp, GGO_GRAY8_BITMAP, ctypes.byref(gm), 0, None, ctypes.byref(mat))
        if size == GDI_ERROR:
            glyphs.append((cp, 0, 0, 0, 0, pixel_height // 2, 0))
            continue
        if size == 0 or gm.gmBlackBoxX == 0 or gm.gmBlackBoxY == 0:
            glyphs.append((cp, 0, 0, 0, 0, max(1, gm.gmCellIncX), 0))
            continue
        buf = (ctypes.c_ubyte * size)()
        res = gdi32.GetGlyphOutlineW(hdc, cp, GGO_GRAY8_BITMAP, ctypes.byref(gm), size, buf, ctypes.byref(mat))
        if res == GDI_ERROR:
            glyphs.append((cp, 0, 0, 0, 0, max(1, gm.gmCellIncX), 0))
            continue
        w = gm.gmBlackBoxX
        h = gm.gmBlackBoxY
        stride = (w + 3) & ~3
        pixels = []
        for y in range(h):
            row = y * stride
            for x in range(w):
                # GGO_GRAY8_BITMAP returns 0..64 -> quantize cleanly to 0..3
                v = buf[row + x]
                a = 0 if v < 10 else (1 if v < 28 else (2 if v < 48 else 3))
                pixels.append(a)
        encoded = rle_encode_2bit(pixels)
        off = len(blob)
        blob.extend(encoded)
        dx = gm.gmptGlyphOrigin.x
        dy = ascent - gm.gmptGlyphOrigin.y
        adv = max(1, gm.gmCellIncX)
        glyphs.append((cp, w, h, dx, dy, adv, off))

    gdi32.SelectObject(hdc, old)
    gdi32.DeleteObject(hfont)
    gdi32.DeleteDC(hdc)
    return line_height, glyphs, bytes(blob)


def render_sdf_icon(size, fn):
    """Supersampled (3x3) 2-bit anti-aliased rasterizer for clean geometric icons."""
    pixels = []
    for y in range(size):
        for x in range(size):
            hits = 0
            for sy in (0.17, 0.50, 0.83):
                for sx in (0.17, 0.50, 0.83):
                    nx = (x + sx) / size
                    ny = (y + sy) / size
                    if fn(nx, ny):
                        hits += 1
            a = 0 if hits == 0 else (1 if hits <= 3 else (2 if hits <= 6 else 3))
            pixels.append(a)
    return rle_encode_2bit(pixels)


def icon_macos(x, y):
    # Minimalist Apple-inspired silhouette (rounded twin-lobe fruit + tilted leaf)
    leaf = ((x - 0.56) * 0.78 + (y - 0.17) * 0.62) ** 2 / 0.011 + (-(x - 0.56) * 0.62 + (y - 0.17) * 0.78) ** 2 / 0.0028 <= 1.0
    if leaf:
        return True
    # Main body lobes
    left = ((x - 0.39) / 0.25) ** 2 + ((y - 0.55) / 0.29) ** 2 <= 1.0
    right = ((x - 0.61) / 0.25) ** 2 + ((y - 0.55) / 0.29) ** 2 <= 1.0
    mid = 0.36 <= x <= 0.64 and 0.34 <= y <= 0.80
    body = left or right or mid
    # Top/bottom notches & right bite
    bite = (x - 0.84) ** 2 + (y - 0.51) ** 2 <= 0.14 ** 2
    top_notch = (x - 0.50) ** 2 + (y - 0.23) ** 2 <= 0.075 ** 2
    bot_notch = (x - 0.50) ** 2 + (y - 0.86) ** 2 <= 0.075 ** 2
    return body and not bite and not top_notch and not bot_notch


def icon_android(x, y):
    # Minimalist Android head silhouette (dome + two antennae + eye cutouts)
    dome = ((x - 0.50) / 0.34) ** 2 + ((y - 0.66) / 0.31) ** 2 <= 1.0 and y <= 0.68
    eye_l = (x - 0.37) ** 2 + (y - 0.53) ** 2 <= 0.036 ** 2
    eye_r = (x - 0.63) ** 2 + (y - 0.53) ** 2 <= 0.036 ** 2
    # Antennae segments
    def seg(x1, y1, x2, y2, r):
        dx, dy = x2 - x1, y2 - y1
        t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
        return (x - (x1 + t * dx)) ** 2 + (y - (y1 + t * dy)) ** 2 <= r * r
    ant_l = seg(0.34, 0.38, 0.25, 0.24, 0.025)
    ant_r = seg(0.66, 0.38, 0.75, 0.24, 0.025)
    base = 0.16 <= x <= 0.84 and 0.66 <= y <= 0.72
    return (dome or base or ant_l or ant_r) and not (eye_l or eye_r)


def icon_fastboot(x, y):
    # Crisp lightning bolt inside subtle terminal badge
    in_top = 0.20 <= y <= 0.54 and (0.58 - (y - 0.20) * 0.78) <= x <= (0.64 - (y - 0.20) * 0.42)
    in_mid = 0.46 <= y <= 0.55 and 0.32 <= x <= 0.68
    in_bot = 0.48 <= y <= 0.82 and (0.52 - (y - 0.48) * 0.42) <= x <= (0.68 - (y - 0.48) * 0.78)
    return in_top or in_mid or in_bot


def icon_power(x, y):
    # Standard IEC power symbol (open ring + top stem)
    dx, dy = x - 0.50, y - 0.54
    d = math.hypot(dx, dy)
    ring = 0.24 <= d <= 0.33 and not (y < 0.42 and abs(dx) < 0.11)
    stem = abs(dx) <= 0.045 and 0.18 <= y <= 0.50
    return ring or stem


def icon_lang(x, y):
    # Minimalist globe icon
    dx, dy = x - 0.50, y - 0.50
    d = math.hypot(dx, dy)
    outer = 0.29 <= d <= 0.35
    meridian = abs(dx) <= 0.028 and d <= 0.33
    ellipse = abs(math.hypot(dx / 0.16, dy / 0.32) - 1.0) <= 0.16 and d <= 0.34
    eq = abs(dy) <= 0.028 and d <= 0.33
    lat1 = abs(dy - 0.15) <= 0.024 and d <= 0.33
    lat2 = abs(dy + 0.15) <= 0.024 and d <= 0.33
    return outer or meridian or ellipse or eq or lat1 or lat2


def icon_wifi(x, y):
    # Clean 3-arc Wi-Fi icon
    dx, dy = x - 0.50, y - 0.74
    d = math.hypot(dx, dy)
    if d <= 0.075:
        return True
    angle = math.degrees(math.atan2(-dy, dx))
    if not (42.0 <= angle <= 138.0):
        return False
    return (0.17 <= d <= 0.24) or (0.31 <= d <= 0.38) or (0.45 <= d <= 0.52)


def icon_lock(x, y):
    # Padlock icon for encrypted Wi-Fi
    body = 0.24 <= x <= 0.76 and 0.46 <= y <= 0.82
    dx, dy = x - 0.50, y - 0.44
    d = math.hypot(dx, dy)
    shackle = y <= 0.47 and (0.14 <= d <= 0.21)
    return body or shackle


def icon_check(x, y):
    def seg(x1, y1, x2, y2, r):
        dx, dy = x2 - x1, y2 - y1
        t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)))
        return (x - (x1 + t * dx)) ** 2 + (y - (y1 + t * dy)) ** 2 <= r * r
    return seg(0.22, 0.53, 0.42, 0.73, 0.055) or seg(0.42, 0.73, 0.79, 0.30, 0.055)


def format_bytes(data, per_line=20):
    lines = []
    for i in range(0, len(data), per_line):
        chunk = ", ".join(f"{b}" for b in data[i : i + per_line])
        lines.append(f"    {chunk},")
    return "\n".join(lines)


def generate():
    cps = sorted(set(ord(ch) for ch in UI_TEXT_CORPUS))
    body_h, body_glyphs, body_rle = rasterize_font_win32(cps, pixel_height=34, weight=400)
    title_h, title_glyphs, title_rle = rasterize_font_win32(cps, pixel_height=52, weight=600)

    os_icons = [
        ("PAD_ICON_MACOS", render_sdf_icon(96, icon_macos)),
        ("PAD_ICON_ANDROID", render_sdf_icon(96, icon_android)),
    ]
    util_icons = [
        ("PAD_UICON_FASTBOOT", render_sdf_icon(40, icon_fastboot)),
        ("PAD_UICON_POWER", render_sdf_icon(40, icon_power)),
        ("PAD_UICON_LANG", render_sdf_icon(40, icon_lang)),
        ("PAD_UICON_WIFI", render_sdf_icon(40, icon_wifi)),
        ("PAD_UICON_LOCK", render_sdf_icon(40, icon_lock)),
        ("PAD_UICON_CHECK", render_sdf_icon(40, icon_check)),
    ]

    os_blob = bytearray()
    os_offs = []
    for _, enc in os_icons:
        os_offs.append(len(os_blob))
        os_blob.extend(enc)

    util_blob = bytearray()
    util_offs = []
    for _, enc in util_icons:
        util_offs.append(len(util_blob))
        util_blob.extend(enc)

    # Precomputed 2-bit rounded corner alpha mask (R = 20 px)
    corner_r = 20
    corner_rows = []
    for y in range(corner_r):
        row = []
        for x in range(corner_r):
            hits = 0
            for sy in (0.17, 0.50, 0.83):
                for sx in (0.17, 0.50, 0.83):
                    dx = corner_r - (x + sx)
                    dy = corner_r - (y + sy)
                    if dx * dx + dy * dy <= corner_r * corner_r:
                        hits += 1
            a = 0 if hits == 0 else (1 if hits <= 3 else (2 if hits <= 6 else 3))
            row.append(a)
        corner_rows.append("    {" + ", ".join(str(v) for v in row) + "},")

    out = []
    out.append("/* SPDX-License-Identifier: BSD-2-Clause-Patent */")
    out.append("/* Auto-generated by tools/gen_ui_assets.py — freestanding 2-bit RLE glyph & vector icon atlas. */")
    out.append("#ifndef OPD2404_UI_ASSETS_H")
    out.append("#define OPD2404_UI_ASSETS_H")
    out.append("")
    out.append("#ifdef __cplusplus")
    out.append('extern "C" {')
    out.append("#endif")
    out.append("")
    out.append("#ifdef __UINT32_TYPE__")
    out.append("typedef __UINT8_TYPE__  ui_u8;")
    out.append("typedef __INT8_TYPE__   ui_s8;")
    out.append("typedef __UINT16_TYPE__ ui_u16;")
    out.append("typedef __UINT32_TYPE__ ui_u32;")
    out.append("#else")
    out.append("typedef unsigned char  ui_u8;")
    out.append("typedef signed char    ui_s8;")
    out.append("typedef unsigned short ui_u16;")
    out.append("typedef unsigned int   ui_u32;")
    out.append("#endif")
    out.append("")
    out.append(f"#define PAD_UI_BODY_FONT_H   {body_h}U")
    out.append(f"#define PAD_UI_TITLE_FONT_H  {title_h}U")
    out.append("#define PAD_UI_OS_ICON_PX    96U")
    out.append("#define PAD_UI_UTIL_ICON_PX  40U")
    out.append(f"#define PAD_UI_CORNER_R      {corner_r}U")
    out.append(f"#define PAD_UI_BODY_COUNT    {len(body_glyphs)}U")
    out.append(f"#define PAD_UI_TITLE_COUNT   {len(title_glyphs)}U")
    out.append("")
    out.append("enum pad_ui_os_icon { PAD_ICON_MACOS = 0, PAD_ICON_ANDROID = 1 };")
    out.append("enum pad_ui_util_icon {")
    out.append("    PAD_UICON_FASTBOOT = 0, PAD_UICON_POWER = 1, PAD_UICON_LANG = 2,")
    out.append("    PAD_UICON_WIFI = 3, PAD_UICON_LOCK = 4, PAD_UICON_CHECK = 5")
    out.append("};")
    out.append("")
    out.append("struct pad_ui_glyph {")
    out.append("    ui_u16 cp;")
    out.append("    ui_u8  w, h;")
    out.append("    ui_s8  dx, dy;")
    out.append("    ui_u8  adv;")
    out.append("    ui_u32 off;")
    out.append("};")
    out.append("")
    out.append(f"static const ui_u8 g_pad_ui_corner[PAD_UI_CORNER_R][PAD_UI_CORNER_R] = {{")
    out.extend(corner_rows)
    out.append("};")
    out.append("")
    out.append("static const ui_u32 g_pad_ui_os_icon_off[2] = { " + ", ".join(str(o) for o in os_offs) + " };")
    out.append(f"static const ui_u8 g_pad_ui_os_icon_rle[{len(os_blob)}] = {{")
    out.append(format_bytes(os_blob))
    out.append("};")
    out.append("")
    out.append("static const ui_u32 g_pad_ui_util_icon_off[6] = { " + ", ".join(str(o) for o in util_offs) + " };")
    out.append(f"static const ui_u8 g_pad_ui_util_icon_rle[{len(util_blob)}] = {{")
    out.append(format_bytes(util_blob))
    out.append("};")
    out.append("")

    def emit_font(prefix, glyphs, rle):
        out.append(f"static const struct pad_ui_glyph g_pad_ui_{prefix}_glyphs[{len(glyphs)}] = {{")
        for cp, w, h, dx, dy, adv, off in glyphs:
            dx_c = max(-128, min(127, dx))
            dy_c = max(-128, min(127, dy))
            adv_c = max(1, min(255, adv))
            out.append(f"    {{{cp}U,{w}U,{h}U,{dx_c},{dy_c},{adv_c}U,{off}U}},")
        out.append("};")
        out.append(f"static const ui_u8 g_pad_ui_{prefix}_rle[{len(rle)}] = {{")
        out.append(format_bytes(rle))
        out.append("};")
        out.append("")

    emit_font("body", body_glyphs, body_rle)
    emit_font("title", title_glyphs, title_rle)

    out.append("static inline const struct pad_ui_glyph *pad_ui_find_glyph(")
    out.append("    const struct pad_ui_glyph *table, ui_u32 count, ui_u16 cp)")
    out.append("{")
    out.append("    ui_u32 lo = 0U, hi = count;")
    out.append("    while (lo < hi) {")
    out.append("        ui_u32 mid = lo + (hi - lo) / 2U;")
    out.append("        if (table[mid].cp == cp) return &table[mid];")
    out.append("        if (table[mid].cp < cp) lo = mid + 1U; else hi = mid;")
    out.append("    }")
    out.append("    return &table[0];")
    out.append("}")
    out.append("")
    out.append("static inline ui_u32 pad_ui_utf8_next(const char **ptr)")
    out.append("{")
    out.append("    const unsigned char *s = (const unsigned char *)(*ptr);")
    out.append("    if (!s || !*s) return 0U;")
    out.append("    if (s[0] < 0x80U) { *ptr += 1; return s[0]; }")
    out.append("    if ((s[0] & 0xE0U) == 0xC0U && s[1]) {")
    out.append("        *ptr += 2; return ((ui_u32)(s[0] & 0x1FU) << 6) | (ui_u32)(s[1] & 0x3FU);")
    out.append("    }")
    out.append("    if ((s[0] & 0xF0U) == 0xE0U && s[1] && s[2]) {")
    out.append("        *ptr += 3;")
    out.append("        return ((ui_u32)(s[0] & 0x0FU) << 12) | ((ui_u32)(s[1] & 0x3FU) << 6) | (ui_u32)(s[2] & 0x3FU);")
    out.append("    }")
    out.append("    *ptr += 1;")
    out.append("    return (ui_u32)'?';")
    out.append("}")
    out.append("")
    out.append("static inline ui_u32 pad_ui_text_width_utf8(const char *s, int is_title)")
    out.append("{")
    out.append("    const struct pad_ui_glyph *tbl = is_title ? g_pad_ui_title_glyphs : g_pad_ui_body_glyphs;")
    out.append("    ui_u32 cnt = is_title ? PAD_UI_TITLE_COUNT : PAD_UI_BODY_COUNT;")
    out.append("    ui_u32 w = 0U;")
    out.append("    while (s && *s) {")
    out.append("        ui_u32 cp = pad_ui_utf8_next(&s);")
    out.append("        if (cp == 0U) break;")
    out.append("        w += pad_ui_find_glyph(tbl, cnt, (ui_u16)(cp <= 0xFFFFU ? cp : '?'))->adv;")
    out.append("    }")
    out.append("    return w;")
    out.append("}")
    out.append("")
    out.append("#ifdef __cplusplus")
    out.append("}")
    out.append("#endif")
    out.append("")
    out.append("#endif /* OPD2404_UI_ASSETS_H */")
    out.append("")

    OUTPUT.write_text("\n".join(out), encoding="utf-8", newline="\n")
    print(f"Generated {OUTPUT} ({OUTPUT.stat().st_size} bytes, {len(cps)} glyphs x2 sizes)")


if __name__ == "__main__":
    if sys.platform != "win32":
        raise SystemExit("tools/gen_ui_assets.py requires Windows GDI to regenerate boot/ui_assets.h")
    generate()
