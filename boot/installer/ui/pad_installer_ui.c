/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）平板内存触控安装向导前端实现。
 * 零第三方库依赖：直接渲染至 /dev/fb0（或无头内存画布用于自动化截图校验），
 * 采集 /dev/input/event* 多点触控与物理音量/电源键事件，并通过 JSON-Lines 与后端联动。
 */
#define _POSIX_C_SOURCE 200809L
#include "pad_installer_ui.h"
#include "../../ui_assets.h"

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#if defined(__linux__)
#include <linux/fb.h>
#include <linux/input.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#endif

/* Dark slate palette (ARGB8888 / BGRA memory layout on little-endian) */
#define COL_BG         0xFF0A0C10U
#define COL_SURFACE    0xFF141821U
#define COL_SURFACE_HI 0xFF1D2433U
#define COL_BORDER     0xFF283040U
#define COL_BORDER_HI  0xFFE5ECF6U
#define COL_ACCENT     0xFF3B82F6U
#define COL_ACCENT_DIM 0xFF1D3A6BU
#define COL_SUCCESS    0xFF10B981U
#define COL_AMBER      0xFFF5B971U
#define COL_DANGER     0xFFEF4444U
#define COL_FG         0xFFF3F6FBU
#define COL_MUTED      0xFF8F99ABU
#define COL_KEY_BG     0xFF1C222EU
#define COL_KEY_ALT    0xFF263042U

struct pad_canvas {
    int       w;
    int       h;
    int       stride_px;
    uint32_t *pixels;
    int       fb_fd;
    void     *fb_map;
    size_t    fb_map_size;
    int       headless;
};

static struct pad_canvas    g_cv;
static struct pad_ui_state  g_st;
static unsigned wifi_security;
static const char *const security_ids[] = {"", "wpa2-psk", "wpa3-sae", "open"};
static const char *const k_timezones[] = {
    "Asia/Shanghai", "Asia/Tokyo", "UTC",
    "America/Los_Angeles", "America/New_York",
    "Europe/London", "Europe/Berlin"
};
static struct pad_ui_button g_btns[PAD_UI_MAX_BUTTONS];
static int                  g_btn_count;

static const char *L(const char *zh, const char *en);

static const char *friendly_wifi_status(const char *code)
{
    if (!code || !code[0] || strcmp(code, "idle") == 0) return "";
    if (strcmp(code, "scanning") == 0) return L("正在扫描附近 Wi-Fi 热点…", "Scanning nearby Wi-Fi networks…");
    if (strcmp(code, "connecting") == 0) return L("正在连接 Wi-Fi 并获取 IP 地址…", "Connecting to Wi-Fi and requesting DHCP…");
    if (strcmp(code, "scan_failed") == 0) return L("无线扫描失败，请点击刷新重试或改用电脑 USB", "Wi-Fi scan failed; tap Refresh or use PC USB");
    if (strcmp(code, "join_failed") == 0) return L("Wi-Fi 认证或获取地址失败，请核对密码与安全类型", "Wi-Fi join failed; check password and security mode");
    if (strcmp(code, "ssid_unavailable") == 0) return L("Wi-Fi 名称无效或长度超限（需 1~32 字节）", "Invalid SSID (must be 1-32 bytes)");
    if (strcmp(code, "proxy_failed") == 0) return L("HTTP 代理不可达或格式无效，请检查地址与端口", "HTTP proxy unreachable or invalid format");
    if (strcmp(code, "choose_security") == 0) return L("同名热点存在多种加密方式，请手动切换 WPA2 或 WPA3", "Multiple security modes found; select WPA2 or WPA3");
    return code;
}

/* ---------- Drawing Primitives ---------- */

static inline uint32_t blend_2bit(uint32_t fg, uint32_t bg, uint8_t a)
{
    if (a == 0U) return bg;
    if (a >= 3U) return fg;
    uint32_t fr = (fg >> 16) & 0xFFU, fg_c = (fg >> 8) & 0xFFU, fb = fg & 0xFFU;
    uint32_t br = (bg >> 16) & 0xFFU, bg_c = (bg >> 8) & 0xFFU, bb = bg & 0xFFU;
    uint32_t r  = (fr * a + br * (3U - a) + 1U) / 3U;
    uint32_t g  = (fg_c * a + bg_c * (3U - a) + 1U) / 3U;
    uint32_t b  = (fb * a + bb * (3U - a) + 1U) / 3U;
    return 0xFF000000U | (r << 16) | (g << 8) | b;
}

static inline int sx(int v) { return (int)((long long)v * g_cv.w / PAD_UI_BASE_W); }
static inline int sy(int v) { return (int)((long long)v * g_cv.h / PAD_UI_BASE_H); }

static void fill_rect_px(int x, int y, int w, int h, uint32_t col)
{
    if (w <= 0 || h <= 0) return;
    if (x < 0) { w += x; x = 0; }
    if (y < 0) { h += y; y = 0; }
    if (x + w > g_cv.w) w = g_cv.w - x;
    if (y + h > g_cv.h) h = g_cv.h - y;
    if (w <= 0 || h <= 0) return;
    for (int row = y; row < y + h; ++row) {
        uint32_t *dst = g_cv.pixels + (size_t)row * (size_t)g_cv.stride_px + (size_t)x;
        for (int col_i = 0; col_i < w; ++col_i) {
            dst[col_i] = col;
        }
    }
}

static void draw_round_box_px(int x, int y, int w, int h, uint32_t fill, uint32_t border, uint32_t bg, int with_bdr)
{
    const int r = (int)PAD_UI_CORNER_R;
    if (w < 2 * r + 4 || h < 2 * r + 4) {
        fill_rect_px(x, y, w, h, fill);
        return;
    }
    fill_rect_px(x + r, y, w - 2 * r, h, with_bdr ? border : fill);
    fill_rect_px(x, y + r, w, h - 2 * r, with_bdr ? border : fill);
    if (with_bdr) {
        fill_rect_px(x + r, y + 2, w - 2 * r, h - 4, fill);
        fill_rect_px(x + 2, y + r, w - 4, h - 2 * r, fill);
    }
    for (int q = 0; q < 4; ++q) {
        int cx = (q & 1) ? (x + w - r) : x;
        int cy = (q & 2) ? (y + h - r) : y;
        for (int dy = 0; dy < r; ++dy) {
            int my = (q & 2) ? (r - 1 - dy) : dy;
            int py = cy + dy;
            if (py < 0 || py >= g_cv.h) continue;
            uint32_t *row = g_cv.pixels + (size_t)py * (size_t)g_cv.stride_px;
            for (int dx = 0; dx < r; ++dx) {
                int px = cx + dx;
                if (px < 0 || px >= g_cv.w) continue;
                int mx = (q & 1) ? (r - 1 - dx) : dx;
                uint8_t a = g_pad_ui_corner[my][mx];
                int edge = with_bdr && a > 0 &&
                           (mx < 2 || my < 2 || g_pad_ui_corner[my - 2][mx] == 0 || g_pad_ui_corner[my][mx - 2] == 0);
                row[px] = blend_2bit(edge ? border : fill, bg, a);
            }
        }
    }
}

static void blit_rle_px(int x, int y, int w, int h, const ui_u8 *rle, uint32_t fg, uint32_t bg)
{
    int total = w * h;
    int idx = 0;
    while (idx < total) {
        uint8_t b = *rle++;
        int run = (int)(b >> 2) + 1;
        uint8_t a = b & 3U;
        uint32_t pix = blend_2bit(fg, bg, a);
        while (run-- > 0 && idx < total) {
            int px = x + (idx % w);
            int py = y + (idx / w);
            if (a > 0 && px >= 0 && px < g_cv.w && py >= 0 && py < g_cv.h) {
                g_cv.pixels[(size_t)py * (size_t)g_cv.stride_px + (size_t)px] = pix;
            }
            ++idx;
        }
    }
}

static void draw_text_px(int x, int y, int max_x, const char *utf8, int is_title, uint32_t fg, uint32_t bg)
{
    const struct pad_ui_glyph *tbl = is_title ? g_pad_ui_title_glyphs : g_pad_ui_body_glyphs;
    const ui_u8 *rle = is_title ? g_pad_ui_title_rle : g_pad_ui_body_rle;
    ui_u32 cnt = is_title ? PAD_UI_TITLE_COUNT : PAD_UI_BODY_COUNT;
    const char *p = utf8;
    while (p && *p) {
        ui_u32 cp = pad_ui_utf8_next(&p);
        if (cp == 0U) break;
        const struct pad_ui_glyph *g = pad_ui_find_glyph(tbl, cnt, (ui_u16)(cp <= 0xFFFFU ? cp : '?'));
        int gx = x + (int)g->dx;
        int gy = y + (int)g->dy;
        if (g->w > 0 && g->h > 0 && gx + (int)g->w <= max_x) {
            blit_rle_px(gx, gy, (int)g->w, (int)g->h, &rle[g->off], fg, bg);
        }
        x += (int)g->adv;
        if (x >= max_x) break;
    }
}

static void draw_text_centered_px(int x, int y, int w, int h, const char *utf8, int is_title, uint32_t fg, uint32_t bg)
{
    int tw = (int)pad_ui_text_width_utf8(utf8, is_title);
    int fh = is_title ? (int)PAD_UI_TITLE_FONT_H : (int)PAD_UI_BODY_FONT_H;
    int tx = x + ((tw < w) ? (w - tw) / 2 : 12);
    int ty = y + ((fh < h) ? (h - fh) / 2 : 4);
    draw_text_px(tx, ty, x + w - 8, utf8, is_title, fg, bg);
}

static void register_btn(const char *id, int bx, int by, int bw, int bh, int enabled)
{
    if (g_btn_count >= PAD_UI_MAX_BUTTONS) return;
    struct pad_ui_button *b = &g_btns[g_btn_count++];
    snprintf(b->id, sizeof(b->id), "%s", id);
    b->x = sx(bx);
    b->y = sy(by);
    b->w = sx(bw);
    b->h = sy(bh);
    b->enabled = enabled;
}

static const char *L(const char *zh, const char *en)
{
    return (g_st.lang == UI_LANG_ZH) ? zh : en;
}

static void draw_card_btn(const char *id, int bx, int by, int bw, int bh,
                          const char *title, const char *sub, int active, int enabled, uint32_t accent_bdr)
{
    int idx = g_btn_count;
    register_btn(id, bx, by, bw, bh, enabled);
    int focused = (idx == g_st.focus_idx);
    uint32_t fill = active ? COL_ACCENT_DIM : (focused ? COL_SURFACE_HI : COL_SURFACE);
    uint32_t bdr  = active ? accent_bdr : (focused ? COL_BORDER_HI : COL_BORDER);
    uint32_t fg   = enabled ? COL_FG : COL_MUTED;
    int px = sx(bx), py = sy(by), pw = sx(bw), ph = sy(bh);
    draw_round_box_px(px, py, pw, ph, fill, bdr, COL_BG, 1);
    if (sub && sub[0]) {
        draw_text_px(px + sx(36), py + sy(40), px + pw - sx(24), title, 1, fg, fill);
        draw_text_px(px + sx(36), py + sy(126), px + pw - sx(24), sub, 0, active ? COL_FG : COL_MUTED, fill);
    } else {
        draw_text_centered_px(px, py, pw, ph, title, 0, fg, fill);
    }
}

static void draw_pill_btn(const char *id, int bx, int by, int bw, int bh,
                          const char *label, int primary, int enabled)
{
    int idx = g_btn_count;
    register_btn(id, bx, by, bw, bh, enabled);
    int focused = (idx == g_st.focus_idx);
    uint32_t fill = !enabled ? COL_SURFACE : (primary ? COL_ACCENT : (focused ? COL_SURFACE_HI : COL_KEY_ALT));
    uint32_t bdr  = focused ? COL_BORDER_HI : (primary ? COL_ACCENT : COL_BORDER);
    uint32_t fg   = enabled ? COL_FG : COL_MUTED;
    int px = sx(bx), py = sy(by), pw = sx(bw), ph = sy(bh);
    draw_round_box_px(px, py, pw, ph, fill, bdr, COL_BG, 1);
    draw_text_centered_px(px, py, pw, ph, label, 0, fg, fill);
}

static void draw_header(const char *subtitle)
{
    char info[160];
    fill_rect_px(0, 0, g_cv.w, g_cv.h, COL_BG);
    draw_text_px(sx(80), sy(48), sx(1500),
                 L("一加平板 Pro · 双系统安装向导", "OnePlus Pad Pro · Setup"), 1, COL_FG, COL_BG);
    if (subtitle && subtitle[0]) {
        draw_text_px(sx(80), sy(122), sx(1800), subtitle, 0, COL_MUTED, COL_BG);
    }
    snprintf(info, sizeof(info), "%s  %d GB / %d GB  %s %d%%%s",
             g_st.model[0] ? g_st.model : "OPD2404",
             g_st.ram_gb, g_st.disk_gb,
             L("电量", "Bat"), g_st.battery,
             g_st.charging ? L(" · 充电中", " · Charging") : "");
    int iw = (int)pad_ui_text_width_utf8(info, 0);
    draw_text_px(sx(2600) - iw, sy(66), sx(2640), info, 0, COL_MUTED, COL_BG);
    draw_pill_btn("btn_lang", 2680, 44, 240, 84, L("English", "中文"), 0, 1);
    fill_rect_px(0, sy(184), g_cv.w, 2, COL_BORDER);
}

/* ---------- Screen Renderers ---------- */

static void render_welcome(void)
{
    if (strcmp(g_st.layout, "install_pending") == 0) {
        draw_header(L("新装分区表写入未完成", "Interrupted partition update"));
        draw_card_btn("act_recover", 160, 320, 1280, 340,
                      L("恢复分区表", "Repair GPT"),
                      L("已核验本机原厂备份与新布局", "Stock backup and target layout verified"),
                      0, 1, COL_ACCENT);
        draw_pill_btn("btn_reboot_fb", 2240, 1880, 520, 108, L("重启至 Fastboot", "Reboot Fastboot"), 1, 1);
        return;
    }
    char sub[256];
    const char *slot_str = (g_st.slot[0] == 'b' || g_st.slot[0] == 'B')
        ? L("B 槽", "Slot B")
        : ((g_st.slot[0] == 'a' || g_st.slot[0] == 'A') ? L("A 槽", "Slot A") : L("未知槽位", "Unknown Slot"));
    snprintf(sub, sizeof(sub), "%s · %s · %s",
             g_st.unlocked ? L("Bootloader 已解锁", "Bootloader Unlocked")
                           : L("Bootloader 未解锁", "Bootloader Locked"),
             slot_str,
             strcmp(g_st.layout, "installed_v2") == 0 ? L("双系统布局", "Dual-Boot Layout")
                                                      : L("原厂布局", "Stock Layout"));
    draw_header(sub);

    draw_card_btn("act_install", 160, 320, 1280, 340,
                  L("安装 macOS 双系统", "Install macOS Dual-Boot"),
                  L("与原厂 Android 共存于内置闪存，默认保留原有 Android 数据",
                    "Coexists with stock Android; preserves Android data by default"),
                  0, strcmp(g_st.layout, "stock") == 0, COL_ACCENT);

    draw_card_btn("act_upgrade", 1560, 320, 1280, 340,
                  L("无损升级现有 macOS", "Upgrade Existing macOS"),
                  g_st.install_unverified
                      ? L("引导或清理状态未核实，请先导出备份并检查", "Check boot and erase status before upgrading")
                      : L("保留所有个人数据，自动将旧版启动槽备份至回退目录",
                    "Keeps user data and backs up previous boot slot for rollback"),
                  0, g_st.can_upgrade, COL_ACCENT);

    draw_card_btn("act_restore", 160, 740, 1280, 340,
                  L("恢复原厂 Android", "Restore Stock Android"),
                  L("还原安装前分区表与原厂引导镜像，回到出厂分区结构",
                    "Restores stock GPT and boot images from backup"),
                  0, g_st.can_restore, COL_AMBER);

    draw_card_btn("act_reinstall", 1560, 740, 1280, 340,
                  L("保留 Android 仅干净重装 macOS", "Clean Reinstall macOS (Keep Android)"),
                  L("保持原厂 Android 分区与数据不动，仅重新写入全新 macOS 系统与数据卷",
                    "Keeps Android partitions intact; reinstalls fresh macOS volumes only"),
                  0, g_st.can_reinstall, COL_ACCENT);

    draw_card_btn("act_reboot_fb", 160, 1160, 1280, 260,
                  L("重启并进入 Fastboot", "Reboot to Fastboot"),
                  L("退出内存安装环境并返回原厂引导加载程序",
                    "Exit RAM installer and return to Fastboot"),
                  0, 1, COL_BORDER_HI);

    int installed = (strcmp(g_st.layout, "installed_v2") == 0);
    draw_pill_btn(installed ? "btn_reboot_macos" : "act_reboot_android", 1120, 1880, 760, 104,
                  installed ? L("退出并重启回 macOS", "Exit & Reboot to macOS")
                            : L("退出并重启至原厂系统", "Exit & Reboot to Android"),
                  0, 1);
}

static void render_storage(void)
{
    char line[160];
    draw_header(L("步骤 1 / 3 · 存储分配与 Android 数据策略", "Step 1 / 3 · Storage & Android Data"));

    draw_card_btn("mode_keep", 160, 240, 860, 270,
                  L("保留 Android 数据并缩容", "Keep Android Data"),
                  g_st.f2fs_locked
                      ? L("检测到 FBE 加密：请回 Android 开机连电脑运行一键在线无损缩容，或改选清空",
                          "Android FBE encrypted: boot Android & connect PC for online shrink, or wipe")
                      : L("不删除 Android 应用与个人文件，从空闲空间划出 macOS 分区",
                          "Preserves Android apps and files; shrinks free F2FS space"),
                  g_st.keep_android && !g_st.f2fs_locked && !g_st.pure_macos, !g_st.f2fs_locked, COL_SUCCESS);

    const int erase_ready = !g_st.keep_android && !g_st.pure_macos && (!g_st.f2fs_locked || g_st.erase_selected);
    draw_card_btn("mode_erase", 1070, 240, 860, 270,
                  L("清空 Android 重新分盘", "Erase Android & Repartition"),
                  (g_st.f2fs_locked && !g_st.erase_selected)
                      ? L("请轻触此卡片确认清空 Android 用户数据后再继续",
                          "Tap this card to explicitly confirm wiping Android data")
                      : L("清空 Android 用户数据并自由分配双系统容量（原厂系统仍保留）",
                          "Wipes Android user data for a clean dual-boot layout"),
                  erase_ready, 1, COL_AMBER);

    draw_card_btn("mode_pure", 1980, 240, 860, 270,
                  L("纯 macOS 单系统空间最大化", "Pure macOS Max Space"),
                  L("清空 Android 数据并仅保留最小占位，将绝大部分内置闪存分配给 macOS",
                    "Maximizes macOS space (minimal Android placeholder for safe recovery)"),
                  g_st.pure_macos, 1, COL_ACCENT);

    /* Visual capacity bar */
    int bar_x = sx(160), bar_y = sy(600), bar_w = sx(2680), bar_h = sy(120);
    int total_g = g_st.android_gib + g_st.macos_gib;
    if (total_g <= 0) total_g = 1;
    int and_w = (int)((long long)bar_w * g_st.android_gib / total_g);
    draw_round_box_px(bar_x, bar_y, bar_w, bar_h, COL_SURFACE, COL_BORDER, COL_BG, 1);
    fill_rect_px(bar_x + 8, bar_y + 8, and_w - 12, bar_h - 16, COL_SUCCESS);
    fill_rect_px(bar_x + and_w + 4, bar_y + 8, bar_w - and_w - 12, bar_h - 16, COL_ACCENT);

    snprintf(line, sizeof(line),
             L("Android 空间：%d GB（已用约 %d GB）    ·    macOS 数据卷：%d GB",
               "Android: %d GB (used ~%d GB)    ·    macOS Data: %d GB"),
             g_st.android_gib, g_st.used_android_gib, g_st.macos_gib);
    draw_text_centered_px(bar_x, sy(760), bar_w, sy(70), line, 1, COL_FG, COL_BG);

    snprintf(line, sizeof(line),
             L("可调范围：Android %d GB ～ %d GB（支持 16 GB 粗调与 4 GB 细调）",
               "Adjustable range: Android %d GB to %d GB (16 GB / 4 GB step)"),
             g_st.min_android_gib, g_st.max_android_gib);
    draw_text_centered_px(bar_x, sy(860), bar_w, sy(60), line, 0, COL_MUTED, COL_BG);

    int can_dec = !g_st.pure_macos && g_st.android_gib > g_st.min_android_gib;
    int can_inc = !g_st.pure_macos && g_st.android_gib < g_st.max_android_gib;
    draw_pill_btn("cap_minus",  520, 1000, 440, 112, "Android -16 GB", 0, can_dec);
    draw_pill_btn("cap_minus4", 1000, 1000, 440, 112, "Android -4 GB", 0, can_dec);
    draw_pill_btn("cap_plus4",  1560, 1000, 440, 112, "Android +4 GB", 0, can_inc);
    draw_pill_btn("cap_plus",   2040, 1000, 440, 112, "Android +16 GB", 0, can_inc);

    draw_pill_btn("btn_back", 160, 1880, 360, 108, L("上一步", "Back"), 0, 1);
    draw_pill_btn("btn_next", 2400, 1880, 440, 108, L("下一步", "Next"), 1,
                  g_st.keep_android || g_st.pure_macos || !g_st.f2fs_locked || g_st.erase_selected);
}

static const char *const k_kb_rows[4][3] = {
    { "qwertyuiop", "asdfghjkl", "zxcvbnm.-:" },
    { "QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM_/@" },
    { "1234567890", "!@#$%^&*()", "+=[]{}?,/:" },
    { "`~'\"\\|;<>", "-_=+*&^%$", ".,?!@#()[]" }
};

static void render_virtual_keyboard(void)
{
    const char *const *rows = k_kb_rows[(unsigned)g_st.kb_layer < 4U ? (unsigned)g_st.kb_layer : 0U];

    fill_rect_px(sx(80), sy(1180), sx(2840), sy(860), COL_SURFACE);
    draw_round_box_px(sx(80), sy(1180), sx(2840), sy(860), COL_SURFACE, COL_BORDER, COL_BG, 1);

    for (int r = 0; r < 3; ++r) {
        const char *keys = rows[r];
        int n = (int)strlen(keys);
        int kw = 240, kg = 22;
        int start_x = (PAD_UI_BASE_W - (n * kw + (n - 1) * kg)) / 2;
        int y = 1220 + r * 176;
        for (int i = 0; i < n; ++i) {
            char id[32], lbl[4];
            snprintf(id, sizeof(id), "kb_c_%d_%d", r, i);
            lbl[0] = keys[i];
            lbl[1] = '\0';
            draw_pill_btn(id, start_x + i * (kw + kg), y, kw, 148, lbl, 0, 1);
        }
    }
    draw_pill_btn("kb_shift", 160, 1756, 360, 148,
                  g_st.kb_layer == KB_LAYER_UPPER ? "abc" : "ABC", 0, 1);
    draw_pill_btn("kb_sym", 550, 1756, 320, 148,
                  g_st.kb_layer == KB_LAYER_SYM ? "#+\\" : (g_st.kb_layer == KB_LAYER_SYM2 ? "abc" : "123/#"),
                  0, 1);
    draw_pill_btn("kb_space", 900, 1756, 860, 148, L("空格", "Space"), 0, 1);
    draw_pill_btn("kb_bksp", 1790, 1756, 360, 148, L("退格", "Del"), 0, 1);
    draw_pill_btn("kb_clear", 2180, 1756, 280, 148, L("清空", "Clear"), 0, 1);
    draw_pill_btn("kb_done", 2490, 1756, 350, 148, L("完成", "Done"), 1, 1);
}

static void render_network(void)
{
    char label[256];
    draw_header(L("步骤 2 / 3 · 连接 Wi-Fi 与代理（或使用电脑 USB 推送）",
                  "Step 2 / 3 · Wi-Fi & Proxy (or PC USB Transfer)"));

    /* Left column: Wi-Fi list */
    draw_text_px(sx(160), sy(230), sx(1200), L("可用无线网络", "Available Wi-Fi"), 1, COL_FG, COL_BG);
    draw_pill_btn("btn_scan", 1120, 224, 300, 84,
                  g_st.wifi_scanning ? L("扫描中…", "Scanning…") : L("刷新", "Refresh"), 0, !g_st.wifi_scanning);

    for (int i = 0; i < g_st.wifi_count && i < 6; ++i) {
        char id[32];
        snprintf(id, sizeof(id), "wifi_%d", i);
        int selected = (strcmp(g_st.selected_ssid, g_st.wifi_list[i].ssid) == 0 &&
                        wifi_security == g_st.wifi_list[i].security);
        snprintf(label, sizeof(label), "%s  (%d%%)%s",
                 g_st.wifi_list[i].ssid, g_st.wifi_list[i].signal,
                 g_st.wifi_list[i].security == 2 ? " · WPA3" :
                 g_st.wifi_list[i].secure ? " · WPA2" : L(" · 开放", " · Open"));
        draw_card_btn(id, 160, 340 + i * 126, 1260, 110, label, NULL, selected, 1, COL_ACCENT);
    }
    if (g_st.wifi_total_pages > 1) {
        int page = g_st.wifi_page > 0 ? g_st.wifi_page : 1;
        draw_pill_btn("btn_wifi_prev", 160, 1110, 320, 88, L("上一页", "Prev"), 0, page > 1);
        snprintf(label, sizeof(label), L("第 %d / %d 页", "Page %d / %d"), page, g_st.wifi_total_pages);
        draw_text_centered_px(sx(500), sy(1110), sx(580), sy(88), label, 0, COL_MUTED, COL_BG);
        draw_pill_btn("btn_wifi_next", 1100, 1110, 320, 88, L("下一页", "Next"), 0, page < g_st.wifi_total_pages);
    }

    /* Right column: SSID, password & proxy fields + join / USB buttons */
    draw_text_px(sx(1560), sy(230), sx(2840), L("网络名称、凭据与可选代理", "SSID, Credentials & Optional Proxy"), 1, COL_FG, COL_BG);

    snprintf(label, sizeof(label), "%s：%s", L("Wi-Fi 名称", "SSID"),
             g_st.selected_ssid[0] ? g_st.selected_ssid : L("点选左侧或轻触手动输入", "Pick on left or tap to enter"));
    draw_card_btn("field_ssid", 1560, 340, 822, 132, label, NULL,
                  g_st.active_field == FIELD_SSID, 1, COL_ACCENT);
    const char *security_labels[] = {L("安全类型 · 自动", "Security · Auto"), "WPA2", "WPA3-SAE", L("开放", "Open")};
    draw_pill_btn("btn_security", 2400, 350, 440, 112, security_labels[wifi_security], 0, 1);

    snprintf(label, sizeof(label), "%s：%s", L("Wi-Fi 密码", "Password"),
             g_st.psk_buf[0] ? (g_st.show_psk ? g_st.psk_buf : "********")
                             : L("轻触输入（开放网络留空）", "Tap to enter (blank if open)"));
    draw_card_btn("field_psk", 1560, 500, 960, 132, label, NULL,
                  g_st.active_field == FIELD_PSK, 1, COL_ACCENT);
    draw_pill_btn("btn_toggle_psk", 2540, 510, 300, 112,
                  g_st.show_psk ? L("隐藏", "Hide") : L("显示", "Show"), 0, 1);

    snprintf(label, sizeof(label), "%s：%s", L("HTTP 代理", "HTTP Proxy"),
             g_st.proxy_buf[0] ? g_st.proxy_buf : L("可选，例如 192.168.1.10:7897", "Optional, e.g. 192.168.1.10:7897"));
    draw_card_btn("field_proxy", 1560, 660, 1280, 132, label, NULL,
                  g_st.active_field == FIELD_PROXY, 1, COL_ACCENT);

    draw_pill_btn("btn_join_wifi", 1560, 836, 620, 112,
                  L("连接 Wi-Fi 并继续", "Join Wi-Fi & Continue"), 1, g_st.selected_ssid[0] != '\0');
    draw_pill_btn("btn_usb_mode", 2220, 836, 620, 112,
                  L("等待电脑 USB 推送", "Use PC USB Push"), 0, 1);

    const char *status_msg = friendly_wifi_status(g_st.wifi_status);
    if (status_msg[0]) {
        draw_text_px(sx(1560), sy(988), sx(2840), status_msg, 0, COL_AMBER, COL_BG);
    }

    if (g_st.active_field != FIELD_NONE) {
        render_virtual_keyboard();
    } else {
        draw_pill_btn("btn_back", 160, 1880, 360, 108, L("上一步", "Back"), 0, 1);
    }
}

static void render_confirm(void)
{
    if (strcmp(g_st.action, "recover-gpt") == 0) {
        draw_header(L("确认继续写入新装分区表", "Confirm GPT repair"));
        draw_text_centered_px(sx(160), sy(540), sx(2680), sy(100),
            L("写入并核验分区表。本次不会清空数据或改写引导。",
              "Repair and verify GPT only. This step will not erase data or write boot images."), 1, COL_FG, COL_BG);
        draw_text_centered_px(sx(160), sy(760), sx(2680), sy(100),
            L("安装可能已改写数据。请先检查引导，暂不能启动 macOS。",
              "An earlier install may have changed data. Verify boot separately before starting macOS."), 0, COL_AMBER, COL_BG);
        draw_pill_btn("btn_back", 240, 1880, 380, 108, L("返回", "Back"), 0, 1);
        draw_pill_btn("btn_confirm", 2240, 1880, 520, 108, L("确认恢复 GPT", "Repair GPT"), 1, 1);
        return;
    }
    char line[512];
    int is_seed = (strcmp(g_st.action, "install") == 0 || strcmp(g_st.action, "reinstall") == 0);
    int pass_match = (strcmp(g_st.account_pass, g_st.account_pass_confirm) == 0);
    const char *eta_hint = is_seed
        ? L("预计耗时约 15~25 分钟（视网络与闪存写入速度）", "Estimated time: 15-25 min")
        : (strcmp(g_st.action, "upgrade") == 0
           ? L("预计耗时约 3~5 分钟", "Estimated time: 3-5 min")
           : L("预计耗时约 2~3 分钟", "Estimated time: 2-3 min"));
    draw_header(L("步骤 3 / 3 · 确认操作摘要", "Step 3 / 3 · Review & Confirm"));

    draw_round_box_px(sx(240), sy(220), sx(2520), sy(is_seed ? 460 : 960), COL_SURFACE, COL_BORDER, COL_BG, 1);
    snprintf(line, sizeof(line), "%s：%s  ·  %s", L("执行模式", "Action"),
             strcmp(g_st.action, "upgrade") == 0 ? L("无损升级 macOS", "Upgrade macOS")
             : (strcmp(g_st.action, "reinstall") == 0 ? L("仅干净重装 macOS（保留 Android）", "Clean Reinstall macOS (Keep Android)")
             : (strcmp(g_st.action, "restore") == 0 ? L("恢复原厂 Android", "Restore Android")
             : (g_st.pure_macos ? L("纯 macOS 单系统空间最大化", "Pure macOS Max Space")
                                : L("安装 macOS 双系统", "Install macOS Dual-Boot")))),
             eta_hint);
    draw_text_px(sx(320), sy(260), sx(2680), line, 1, COL_FG, COL_SURFACE);

    snprintf(line, sizeof(line), "%s：%s", L("Android 数据", "Android Data"),
             g_st.keep_android ? L("保留数据", "Keep data")
                               : L("清空用户数据重新分盘", "Erase user data"));
    draw_text_px(sx(320), sy(368), sx(2680), line, 0, g_st.keep_android ? COL_SUCCESS : COL_AMBER, COL_SURFACE);

    snprintf(line, sizeof(line), "%s：Android %d GB  ·  macOS %d GB",
             L("容量分配", "Storage"), g_st.android_gib, g_st.macos_gib);
    draw_text_px(sx(320), sy(464), sx(2680), line, 0, COL_FG, COL_SURFACE);

    snprintf(line, sizeof(line), "%s：%.63s%s%.79s", L("输入来源", "Source"),
             strcmp(g_st.network_mode, "usb") == 0 ? L("电脑 USB 推送", "PC USB Push") : g_st.selected_ssid,
             g_st.proxy_buf[0] ? "  ·  " : "", g_st.proxy_buf);
    draw_text_px(sx(320), sy(560), sx(2680), line, 0, COL_MUTED, COL_SURFACE);

    if (is_seed) {
        draw_round_box_px(sx(240), sy(710), sx(2520), sy(440), COL_SURFACE, COL_BORDER, COL_BG, 1);
        draw_text_px(sx(300), sy(736), sx(2700),
                     L("初始管理员账户与时区设置（默认开启屏幕软键盘与简体中文拼音）",
                       "Initial Admin Account & Time Zone (Auto OSK Enabled)"),
                     0, COL_FG, COL_SURFACE);

        snprintf(line, sizeof(line), "%s：%.35s", L("账户名", "User"),
                 g_st.account_user[0] ? g_st.account_user : "pad");
        draw_card_btn("field_user", 290, 816, 560, 136, line, L("轻触编辑", "Tap to edit"),
                      g_st.active_field == FIELD_USER, 1, COL_ACCENT);

        snprintf(line, sizeof(line), "%s：%s", L("密码", "Password"),
                 g_st.show_pass ? (g_st.account_pass[0] ? g_st.account_pass : "oneplus") : "********");
        draw_card_btn("field_pass", 880, 816, 620, 136, line, L("轻触编辑", "Tap to edit"),
                      g_st.active_field == FIELD_PASS, 1, COL_ACCENT);

        snprintf(line, sizeof(line), "%s：%s", L("确认密码", "Confirm"),
                 g_st.show_pass ? (g_st.account_pass_confirm[0] ? g_st.account_pass_confirm : "oneplus") : "********");
        draw_card_btn("field_pass_confirm", 1530, 816, 620, 136, line,
                      pass_match ? L("两次输入一致", "Passwords match") : L("两次密码不一致", "Mismatch!"),
                      g_st.active_field == FIELD_PASS_CONFIRM, 1, pass_match ? COL_ACCENT : COL_DANGER);

        draw_pill_btn("btn_toggle_pass", 2180, 826, 530, 116,
                      g_st.show_pass ? L("隐藏密码", "Hide Password") : L("显示密码", "Show Password"), 0, 1);

        snprintf(line, sizeof(line), "%s：%s", L("自动登录", "Auto Login"),
                 g_st.auto_login ? L("开启", "On") : L("关闭", "Off"));
        draw_card_btn("btn_autologin", 290, 984, 900, 132, line,
                      g_st.auto_login ? L("开机直入桌面", "Direct to desktop")
                                      : L("登录界面软键盘输入", "Login with OSK"),
                      g_st.auto_login, 1, COL_SUCCESS);

        snprintf(line, sizeof(line), "%s：%s", L("时区", "Time Zone"),
                 g_st.time_zone[0] ? g_st.time_zone : (g_st.lang == UI_LANG_EN ? "UTC" : "Asia/Shanghai"));
        draw_card_btn("btn_tz", 1230, 984, 1480, 132, line,
                      L("轻触切换独立时区（不随语言强制变更）", "Tap to switch timezone independently"),
                      0, 1, COL_ACCENT);
    }

    if (is_seed && g_st.active_field != FIELD_NONE) {
        render_virtual_keyboard();
    } else {
        int pass_empty = (is_seed && g_st.pass_edited && g_st.account_pass[0] == '\0');
        draw_text_px(sx(320), sy(is_seed ? 1210 : 1220), sx(2680),
                     pass_empty
                         ? L("管理员密码不能为空，请输入密码并确认后再开始写入",
                             "Admin password cannot be empty; enter and confirm a password")
                         : (!pass_match && is_seed
                             ? L("两次输入的管理员密码不一致，请核对后再确认开始写入",
                                 "Admin password and confirmation do not match")
                             : L("先另存个人数据和原厂备份。向导的临时记录重启后失效，请勿断电。",
                                 "Back up files and stock images separately. Temporary logs expire on reboot. Keep power connected.")),
                     0, ((pass_empty || !pass_match) && is_seed) ? COL_DANGER : COL_AMBER, COL_BG);

        draw_pill_btn("btn_back", 240, 1880, 380, 108, L("返回修改", "Back"), 0, 1);
        draw_pill_btn("btn_confirm", 1980, 1880, 780, 108,
                      g_st.confirm_armed
                          ? L("再次点击或长按确认写入", "Tap Again / Hold to Start")
                          : L("预备确认并开始执行", "Arm & Start Now"),
                      1, !is_seed || pass_match);
    }
}

static void render_progress(void)
{
    static const char *steps_zh[5] = {
        "1. 设备核验与原厂备份",
        "2. 调整分区与无损缩容",
        "3. 获取预编译与系统组件",
        "4. 本机合成内核与数据卷",
        "5. 写入双系统引导并校验"
    };
    static const char *steps_en[5] = {
        "1. Device check & stock backup",
        "2. Partitioning & lossless shrink",
        "3. Fetching prebuilt & OS components",
        "4. Assembling kernel & Data volume",
        "5. Writing dual-boot & verifying"
    };
    char status[160];
    draw_header(L("正在执行，请勿关闭电源", "In Progress — Do Not Power Off"));

    int bar_x = sx(240), bar_y = sy(340), bar_w = sx(2520), bar_h = sy(72);
    int pct = g_st.percent < 0 ? 0 : (g_st.percent > 100 ? 100 : g_st.percent);
    draw_round_box_px(bar_x, bar_y, bar_w, bar_h, COL_SURFACE, COL_BORDER, COL_BG, 1);
    if (pct > 0) {
        fill_rect_px(bar_x + 6, bar_y + 6, (bar_w - 12) * pct / 100, bar_h - 12, COL_ACCENT);
    }

    snprintf(status, sizeof(status), "%d%%   ·   %s %d MB/s   ·   %s %d s",
             pct, L("速率", "Rate"), g_st.rate_mbps, L("预计剩余", "ETA"), g_st.eta_s);
    draw_text_centered_px(bar_x, sy(450), bar_w, sy(64), status, 1, COL_FG, COL_BG);

    for (int i = 0; i < 5; ++i) {
        const char *txt = (g_st.lang == UI_LANG_ZH) ? steps_zh[i] : steps_en[i];
        uint32_t col = (i < g_st.step_index) ? COL_SUCCESS : ((i == g_st.step_index) ? COL_FG : COL_MUTED);
        draw_text_px(sx(320), sy(640 + i * 160), sx(2680), txt, 1, col, COL_BG);
    }
}

static void render_done(void)
{
    if (strcmp(g_st.action, "recover-gpt") == 0) {
        draw_header(L("分区表已恢复并核验", "GPT repair verified"));
        draw_text_centered_px(sx(160), sy(640), sx(2680), sy(100),
            L("仅修复了分区表。清理和引导状态尚未核实，请先备份和检查。",
              "Only GPT was repaired. Verify erase and boot status before continuing."), 1, COL_FG, COL_BG);
        draw_pill_btn("btn_back", 240, 1880, 520, 108, L("返回菜单", "Back to Home"), 0, 1);
        return;
    }
    if (strcmp(g_st.action, "restore") == 0) {
        draw_header(L("原厂 Android 恢复完成", "Stock Android restored"));
        draw_text_centered_px(sx(160), sy(640), sx(2680), sy(100),
            L("原厂引导和分区表已回读核实", "Stock boot and partition table verified"), 1, COL_FG, COL_BG);
        draw_pill_btn("act_reboot_android", 960, 1540, 1080, 120,
                      L("重启进入 Android", "Reboot to Android"), 1, 1);
        return;
    }
    draw_header(L("操作已完成", "Completed"));
    draw_round_box_px(sx(400), sy(480), sx(2200), sy(720), COL_SURFACE, COL_SUCCESS, COL_BG, 1);
    draw_text_centered_px(sx(400), sy(600), sx(2200), sy(100),
                          L("全部步骤已完成并通过校验", "All Steps Completed & Verified"), 1, COL_SUCCESS, COL_SURFACE);
    draw_text_centered_px(sx(400), sy(780), sx(2200), sy(80),
                          L("重启后默认进入 macOS；开机按住音量下键可随时直通原厂 Android",
                            "Reboots into macOS by default; hold Volume Down at power-on for Android"),
                          0, COL_FG, COL_SURFACE);
    draw_pill_btn("btn_reboot_macos", 1120, 1540, 760, 120, L("立即重启进入 macOS", "Reboot to macOS"), 1, 1);
}

static void render_error(void)
{
    draw_header(L("操作已中止", "Operation Stopped"));
    const int recovery_hold = !strcmp(g_st.error_code, "recovery_hold");
    draw_round_box_px(sx(240), sy(400), sx(2520), sy(880), COL_SURFACE, COL_DANGER, COL_BG, 1);
    draw_text_px(sx(320), sy(500), sx(2680),
                 recovery_hold
                     ? L("保护已生效，请勿重启或关机", "Recovery hold active. Do not restart or power off")
                     : strcmp(g_st.error_code, "f2fs_locked") == 0
                     ? L("Android 元数据加密已锁定，已中止写入以保护原有数据",
                         "Android metadata encryption is locked; write aborted to protect data")
                     : (strcmp(g_st.error_code, "ota_snapshot") == 0
                            ? L("检测到未合并完成的系统 OTA 动态快照，请先开机进入原厂桌面等待合并完成",
                                "Pending Android OTA snapshot merge detected; boot Android desktop to finish merging")
                            : L("执行已中止，请核对下方磁盘状态", "Operation stopped. Check storage status below.")),
                 1, COL_AMBER, COL_SURFACE);
    const int locked = !strcmp(g_st.disk_lock, "readonly");
    const int hold = !strcmp(g_st.disk_lock, "boot_hold");
    const char *status = hold ? L("引导盘事务已挂起，请保持供电并核对双表，切勿重启",
                                "Boot disk hold. Keep power connected and verify both GPTs.")
        : locked ? L("已回读确认内置闪存只读", "Internal storage verified read-only")
        : !strcmp(g_st.disk_lock, "writable")
            ? L("警告，内置闪存仍可写，请保持供电", "Warning, storage is writable. Keep power connected.")
            : L("未能确认内置闪存只读，请保持供电", "Read-only state unknown. Keep power connected.");
    draw_text_px(sx(320), sy(650), sx(2680), status, 1, locked ? COL_FG : COL_AMBER, COL_SURFACE);
    if (g_st.error_detail[0])
        draw_text_px(sx(320), sy(800), sx(2680), g_st.error_detail, 0, COL_FG, COL_SURFACE);
    if (g_st.rollback_pending) {
        draw_text_px(sx(320), sy(930), sx(2680),
                     L("回滚未完成，已暂停超时重启。请连接电脑运行 export-undo",
                       "Rollback incomplete. Auto-reboot paused. Connect USB and run export-undo."),
                     1, COL_AMBER, COL_SURFACE);
        draw_text_px(sx(320), sy(1080), sx(2680), g_st.undo_dir, 0, COL_FG, COL_SURFACE);
        return;
    }
    if (hold || recovery_hold) return;
    draw_pill_btn("btn_back", 240, 1880, 440, 108, L("返回主界面", "Back to Home"), 0, 1);
    draw_pill_btn("btn_reboot_fb", 2240, 1880, 520, 108, L("重启至 Fastboot", "Reboot Fastboot"), 1, 1);
}

static void render_host_usb(void)
{
    draw_header(L("电脑 USB 引导模式", "PC USB Guided Mode"));
    draw_round_box_px(sx(360), sy(520), sx(2280), sy(680), COL_SURFACE, COL_ACCENT, COL_BG, 1);
    draw_text_centered_px(sx(360), sy(680), sx(2280), sy(100),
                          L("已连接电脑，正在通过 USB 接收安装指令", "Connected to PC — Waiting for USB Commands"),
                          1, COL_FG, COL_SURFACE);
    draw_text_centered_px(sx(360), sy(860), sx(2280), sy(80),
                          g_st.host_status[0] ? g_st.host_status : L("请保持 USB 数据线连接稳定", "Keep USB cable connected"),
                          0, COL_MUTED, COL_SURFACE);
}

static void render_all(void)
{
    for (int pass = 0; pass < 2; ++pass) {
        g_btn_count = 0;
        switch (g_st.screen) {
        case SCREEN_WELCOME:  render_welcome(); break;
        case SCREEN_STORAGE:  render_storage(); break;
        case SCREEN_NETWORK:  render_network(); break;
        case SCREEN_CONFIRM:  render_confirm(); break;
        case SCREEN_PROGRESS: render_progress(); break;
        case SCREEN_DONE:     render_done(); break;
        case SCREEN_ERROR:    render_error(); break;
        case SCREEN_HOST_USB: render_host_usb(); break;
        }
        if (g_btn_count <= 0) {
            g_st.focus_idx = 0;
            break;
        }
        if (g_st.focus_idx < 0 || g_st.focus_idx >= g_btn_count) {
            g_st.focus_idx = 0;
            continue;
        }
        break;
    }
    if (!g_cv.headless && g_cv.fb_map && g_cv.pixels != g_cv.fb_map) {
        size_t fb_bytes = (size_t)g_cv.h * (size_t)g_cv.stride_px * sizeof(uint32_t);
        memcpy(g_cv.fb_map, g_cv.pixels, fb_bytes);
#if defined(__linux__)
        if (g_cv.fb_fd >= 0) {
            /* 同步触发 DRM fbdev 延迟脏区刷新上屏 */
            ssize_t wr = pwrite(g_cv.fb_fd, g_cv.pixels, fb_bytes, 0);
            if (wr < 0) {
                errno = 0;
            }
        }
#endif
    }
}

/* ---------- Minimal JSON Helpers (zero external deps) ---------- */

static void emit_json(const char *fmt_json)
{
    fputs(fmt_json, stdout);
    fputc('\n', stdout);
    fflush(stdout);
}

static void json_escape(const char *src, char *dst, size_t cap)
{
    size_t o = 0;
    for (; src && *src && o + 2 < cap; ++src) {
        if (*src == '"' || *src == '\\') {
            dst[o++] = '\\';
        }
        if ((unsigned char)*src >= 0x20U) {
            dst[o++] = *src;
        }
    }
    dst[o] = '\0';
}

static const char *json_skip_ws(const char *p, const char *end)
{
    while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) ++p;
    return p;
}

static const char *json_find_value_in_obj(const char *obj, const char *end, const char *key)
{
    if (!obj || !key) return NULL;
    if (!end) end = obj + strlen(obj);
    size_t klen = strlen(key);
    const char *p = json_skip_ws(obj, end);
    if (p >= end || *p != '{') return NULL;
    int depth = 0;
    int in_str = 0;
    while (p < end) {
        char c = *p;
        if (in_str) {
            if (c == '\\' && p + 1 < end) { p += 2; continue; }
            if (c == '"') in_str = 0;
            ++p;
            continue;
        }
        if (c == '{' || c == '[') {
            ++depth;
            ++p;
            continue;
        }
        if (c == '}' || c == ']') {
            --depth;
            ++p;
            if (depth <= 0) break;
            continue;
        }
        if (c == '"') {
            if (depth == 1) {
                const char *ks = p + 1;
                const char *ke = ks;
                while (ke < end && *ke != '"') {
                    if (*ke == '\\' && ke + 1 < end) { ke += 2; continue; }
                    ++ke;
                }
                if (ke >= end) return NULL;
                const char *after = json_skip_ws(ke + 1, end);
                if (after < end && *after == ':') {
                    const char *val = json_skip_ws(after + 1, end);
                    if ((size_t)(ke - ks) == klen && memcmp(ks, key, klen) == 0) {
                        return val;
                    }
                    p = val;
                    continue;
                }
                p = ke + 1;
                continue;
            }
            in_str = 1;
            ++p;
            continue;
        }
        ++p;
    }
    return NULL;
}

static int json_get_str_in_obj(const char *obj, const char *end, const char *key, char *out, size_t cap)
{
    if (!end) end = obj + strlen(obj);
    const char *p = json_find_value_in_obj(obj, end, key);
    if (!p || p >= end || *p != '"') return 0;
    ++p;
    size_t o = 0;
    while (p < end && *p && *p != '"') {
        if (*p == '\\' && p + 1 < end && p[1]) ++p;
        if (o + 1 < cap) out[o++] = *p;
        ++p;
    }
    if (cap > 0) out[o] = '\0';
    return 1;
}

static int json_get_int_in_obj(const char *obj, const char *end, const char *key, int *out)
{
    if (!end) end = obj + strlen(obj);
    const char *p = json_find_value_in_obj(obj, end, key);
    if (!p || p >= end) return 0;
    if (end - p >= 4 && strncmp(p, "true", 4) == 0) { *out = 1; return 1; }
    if (end - p >= 5 && strncmp(p, "false", 5) == 0) { *out = 0; return 1; }
    if (*p != '-' && !isdigit((unsigned char)*p)) return 0;
    *out = atoi(p);
    return 1;
}

static int json_get_str(const char *line, const char *key, char *out, size_t cap)
{
    return json_get_str_in_obj(line, NULL, key, out, cap);
}

static int json_get_int(const char *line, const char *key, int *out)
{
    return json_get_int_in_obj(line, NULL, key, out);
}

static void parse_wifi_array(const char *line)
{
    const char *end = line + strlen(line);
    const char *p = json_find_value_in_obj(line, end, "networks");
    if (!p || p >= end || *p != '[') return;
    g_st.wifi_count = 0;
    ++p;
    while (p < end && g_st.wifi_count < PAD_UI_MAX_WIFI) {
        p = json_skip_ws(p, end);
        if (p >= end || *p == ']') break;
        if (*p == ',') { ++p; continue; }
        if (*p != '{') { ++p; continue; }
        const char *item_start = p;
        int depth = 0, in_str = 0;
        while (p < end) {
            char c = *p;
            if (in_str) {
                if (c == '\\' && p + 1 < end) { p += 2; continue; }
                if (c == '"') in_str = 0;
            } else {
                if (c == '"') in_str = 1;
                else if (c == '{') ++depth;
                else if (c == '}') {
                    --depth;
                    if (depth == 0) { ++p; break; }
                }
            }
            ++p;
        }
        const char *item_end = p;
        struct pad_wifi_item *item = &g_st.wifi_list[g_st.wifi_count];
        memset(item, 0, sizeof(*item));
        json_get_str_in_obj(item_start, item_end, "ssid", item->ssid, sizeof(item->ssid));
        json_get_int_in_obj(item_start, item_end, "signal", &item->signal);
        json_get_int_in_obj(item_start, item_end, "secure", &item->secure);
        char mode[16] = {0};
        json_get_str_in_obj(item_start, item_end, "security", mode, sizeof(mode));
        item->security = !strcmp(mode, "wpa3-sae") ? 2u : item->secure ? 1u : 3u;
        if (item->ssid[0]) {
            if (!g_st.wifi_edited && !g_st.selected_ssid[0]) {
                wifi_security = item->security;
                snprintf(g_st.selected_ssid, sizeof(g_st.selected_ssid), "%s", item->ssid);
            }
            ++g_st.wifi_count;
        }
    }
}

/* ---------- Button Dispatch ---------- */

static void activate_button(const char *id)
{
    char buf[768], e1[128], e2[160], e3[384];

    if (strcmp(id, "btn_lang") == 0) {
        g_st.lang = (g_st.lang == UI_LANG_ZH) ? UI_LANG_EN : UI_LANG_ZH;
        render_all();
        return;
    }
    if (strcmp(id, "act_install") == 0) { emit_json("{\"event\":\"select_action\",\"action\":\"install\"}"); return; }
    if (strcmp(id, "act_recover") == 0) { emit_json("{\"event\":\"select_action\",\"action\":\"recover-gpt\"}"); return; }
    if (strcmp(id, "act_upgrade") == 0) { emit_json("{\"event\":\"select_action\",\"action\":\"upgrade\"}"); return; }
    if (strcmp(id, "act_reinstall") == 0) { emit_json("{\"event\":\"select_action\",\"action\":\"reinstall\"}"); return; }
    if (strcmp(id, "act_restore") == 0) { emit_json("{\"event\":\"select_action\",\"action\":\"restore\"}"); return; }
    if (strcmp(id, "act_reboot_fb") == 0 || strcmp(id, "btn_reboot_fb") == 0) {
        emit_json("{\"event\":\"reboot\",\"target\":\"fastboot\"}"); return;
    }
    if (strcmp(id, "act_reboot_android") == 0) {
        emit_json("{\"event\":\"reboot\",\"target\":\"android\"}"); return;
    }
    if (strcmp(id, "btn_reboot_macos") == 0) {
        emit_json("{\"event\":\"reboot\",\"target\":\"macos\"}"); return;
    }
    if (strcmp(id, "btn_back") == 0) {
        g_st.active_field = FIELD_NONE;
        emit_json("{\"event\":\"back\"}");
        return;
    }
    if (strcmp(id, "mode_keep") == 0) {
        g_st.keep_android = 1;
        g_st.pure_macos = 0;
        snprintf(buf, sizeof(buf), "{\"event\":\"set_storage\",\"keep_android\":1,\"pure_macos\":0,\"android_gib\":%d}", g_st.android_gib);
        emit_json(buf);
        render_all();
        return;
    }
    if (strcmp(id, "mode_erase") == 0) {
        g_st.keep_android = 0;
        g_st.pure_macos = 0;
        snprintf(buf, sizeof(buf), "{\"event\":\"set_storage\",\"keep_android\":0,\"pure_macos\":0,\"android_gib\":%d}", g_st.android_gib);
        emit_json(buf);
        render_all();
        return;
    }
    if (strcmp(id, "mode_pure") == 0) {
        g_st.keep_android = 0;
        g_st.pure_macos = 1;
        snprintf(buf, sizeof(buf), "{\"event\":\"set_storage\",\"keep_android\":0,\"pure_macos\":1,\"android_gib\":%d}", g_st.android_gib);
        emit_json(buf);
        render_all();
        return;
    }
    if (strcmp(id, "cap_minus") == 0 || strcmp(id, "cap_plus") == 0 ||
        strcmp(id, "cap_minus4") == 0 || strcmp(id, "cap_plus4") == 0) {
        int delta = (strcmp(id, "cap_plus") == 0) ? 16
                  : (strcmp(id, "cap_minus") == 0) ? -16
                  : (strcmp(id, "cap_plus4") == 0) ? 4 : -4;
        int next = g_st.android_gib + delta;
        if (next < g_st.min_android_gib) next = g_st.min_android_gib;
        if (next > g_st.max_android_gib) next = g_st.max_android_gib;
        int total = g_st.android_gib + g_st.macos_gib;
        g_st.android_gib = next;
        if (total > next) g_st.macos_gib = total - next;
        snprintf(buf, sizeof(buf), "{\"event\":\"set_storage\",\"keep_android\":%d,\"pure_macos\":0,\"android_gib\":%d}",
                 g_st.keep_android, g_st.android_gib);
        emit_json(buf);
        render_all();
        return;
    }
    if (strcmp(id, "btn_next") == 0) {
        snprintf(buf, sizeof(buf), "{\"event\":\"next_storage\",\"keep_android\":%d,\"pure_macos\":%d,\"android_gib\":%d}",
                 g_st.keep_android, g_st.pure_macos, g_st.android_gib);
        emit_json(buf);
        return;
    }
    if (strcmp(id, "btn_scan") == 0) { emit_json("{\"event\":\"scan_wifi\"}"); return; }
    if (strcmp(id, "btn_wifi_prev") == 0) { emit_json("{\"event\":\"wifi_page\",\"delta\":-1}"); return; }
    if (strcmp(id, "btn_wifi_next") == 0) { emit_json("{\"event\":\"wifi_page\",\"delta\":1}"); return; }
    if (strcmp(id, "btn_toggle_psk") == 0) { g_st.show_psk = !g_st.show_psk; render_all(); return; }
    if (strcmp(id, "btn_toggle_pass") == 0) { g_st.show_pass = !g_st.show_pass; render_all(); return; }
    if (strcmp(id, "btn_tz") == 0) {
        size_t n_tz = sizeof(k_timezones) / sizeof(k_timezones[0]);
        size_t cur = 0;
        for (size_t i = 0; i < n_tz; ++i) {
            if (strcmp(g_st.time_zone, k_timezones[i]) == 0) { cur = i; break; }
        }
        snprintf(g_st.time_zone, sizeof(g_st.time_zone), "%s", k_timezones[(cur + 1) % n_tz]);
        g_st.tz_edited = 1;
        g_st.confirm_armed = 0;
        json_escape(g_st.account_user[0] ? g_st.account_user : "pad", e1, sizeof(e1));
        json_escape(g_st.account_pass[0] ? g_st.account_pass : "oneplus", e2, sizeof(e2));
        json_escape(g_st.time_zone, e3, sizeof(e3));
        snprintf(buf, sizeof(buf),
                 "{\"event\":\"set_account\",\"account_user\":\"%.63s\",\"account_password\":\"%.127s\",\"auto_login\":%d,\"time_zone\":\"%.63s\"}",
                 e1, e2, g_st.auto_login, e3);
        emit_json(buf);
        render_all();
        return;
    }
    if (strcmp(id, "btn_security") == 0) {
        memset(g_st.psk_buf, 0, sizeof(g_st.psk_buf));
        g_st.wifi_edited = 1;
        wifi_security = (wifi_security + 1) % 4;
        render_all();
        return;
    }
    if (strncmp(id, "wifi_", 5) == 0) {
        int idx = atoi(id + 5);
        if (idx >= 0 && idx < g_st.wifi_count) {
            if (strcmp(g_st.selected_ssid, g_st.wifi_list[idx].ssid) != 0 ||
                wifi_security != g_st.wifi_list[idx].security)
                memset(g_st.psk_buf, 0, sizeof(g_st.psk_buf));
            g_st.wifi_edited = 1;
            wifi_security = g_st.wifi_list[idx].security;
            snprintf(g_st.selected_ssid, sizeof(g_st.selected_ssid), "%s", g_st.wifi_list[idx].ssid);
            render_all();
        }
        return;
    }
    if (strcmp(id, "field_ssid") == 0) { g_st.active_field = FIELD_SSID; render_all(); return; }
    if (strcmp(id, "field_psk") == 0) { g_st.active_field = FIELD_PSK; render_all(); return; }
    if (strcmp(id, "field_proxy") == 0) { g_st.active_field = FIELD_PROXY; render_all(); return; }
    if (strcmp(id, "field_user") == 0) { g_st.active_field = FIELD_USER; g_st.confirm_armed = 0; render_all(); return; }
    if (strcmp(id, "field_pass") == 0) { g_st.active_field = FIELD_PASS; g_st.confirm_armed = 0; render_all(); return; }
    if (strcmp(id, "field_pass_confirm") == 0) { g_st.active_field = FIELD_PASS_CONFIRM; g_st.confirm_armed = 0; render_all(); return; }
    if (strcmp(id, "btn_autologin") == 0) {
        g_st.auto_login = !g_st.auto_login;
        json_escape(g_st.account_user[0] ? g_st.account_user : "pad", e1, sizeof(e1));
        json_escape(g_st.account_pass[0] ? g_st.account_pass : "oneplus", e2, sizeof(e2));
        snprintf(buf, sizeof(buf),
                 "{\"event\":\"set_account\",\"account_user\":\"%.63s\",\"account_password\":\"%.127s\",\"auto_login\":%d}",
                 e1, e2, g_st.auto_login);
        emit_json(buf);
        render_all();
        return;
    }
    if (strcmp(id, "btn_join_wifi") == 0) {
        g_st.active_field = FIELD_NONE;
        json_escape(g_st.selected_ssid, e1, sizeof(e1));
        json_escape(g_st.psk_buf, e2, sizeof(e2));
        json_escape(g_st.proxy_buf, e3, sizeof(e3));
        snprintf(buf, sizeof(buf), "{\"event\":\"join_wifi\",\"ssid\":\"%s\",\"psk\":\"%s\",\"security\":\"%s\",\"proxy\":\"%s\"}",
                 e1, e2, security_ids[wifi_security], e3);
        emit_json(buf);
        return;
    }
    if (strcmp(id, "btn_usb_mode") == 0) {
        g_st.active_field = FIELD_NONE;
        emit_json("{\"event\":\"use_host_usb\"}");
        return;
    }
    if (strcmp(id, "btn_confirm") == 0) {
        const char *lang_code = (g_st.lang == UI_LANG_ZH) ? "zh-Hans" : "en";
        int is_seed = (strcmp(g_st.action, "install") == 0 || strcmp(g_st.action, "reinstall") == 0);
        if (is_seed && (strcmp(g_st.account_pass, g_st.account_pass_confirm) != 0 ||
                        (g_st.pass_edited && g_st.account_pass[0] == '\0'))) {
            render_all();
            return;
        }
        if (g_st.require_arm && !g_st.confirm_armed) {
            g_st.confirm_armed = 1;
            render_all();
            return;
        }
        g_st.confirm_armed = 0;
        g_st.active_field = FIELD_NONE;
        if (is_seed) {
            const char *disp_tz = g_st.time_zone[0]
                ? g_st.time_zone
                : (g_st.lang == UI_LANG_EN ? "UTC" : "Asia/Shanghai");
            json_escape(g_st.account_user[0] ? g_st.account_user : "pad", e1, sizeof(e1));
            json_escape(g_st.account_pass[0] ? g_st.account_pass : "oneplus", e2, sizeof(e2));
            if (g_st.tz_edited || g_st.lang == UI_LANG_EN) {
                json_escape(disp_tz, e3, sizeof(e3));
                snprintf(buf, sizeof(buf),
                         "{\"event\":\"confirm\",\"account_user\":\"%.63s\",\"account_password\":\"%.127s\",\"auto_login\":%d,\"language\":\"%s\",\"time_zone\":\"%.63s\"}",
                         e1, e2, g_st.auto_login, lang_code, e3);
            } else {
                snprintf(buf, sizeof(buf),
                         "{\"event\":\"confirm\",\"account_user\":\"%.63s\",\"account_password\":\"%.127s\",\"auto_login\":%d,\"language\":\"%s\"}",
                         e1, e2, g_st.auto_login, lang_code);
            }
            emit_json(buf);
        } else {
            snprintf(buf, sizeof(buf), "{\"event\":\"confirm\",\"language\":\"%s\"}", lang_code);
            emit_json(buf);
        }
        return;
    }

    /* Virtual keyboard handling */
    if (strncmp(id, "kb_", 3) == 0) {
        char *dst = g_st.psk_buf;
        size_t cap = sizeof(g_st.psk_buf);
        if (g_st.active_field == FIELD_SSID) {
            g_st.wifi_edited = 1;
            dst = g_st.selected_ssid; cap = 33U;
        } else if (g_st.active_field == FIELD_PROXY) {
            dst = g_st.proxy_buf; cap = sizeof(g_st.proxy_buf);
        } else if (g_st.active_field == FIELD_USER) {
            dst = g_st.account_user; cap = sizeof(g_st.account_user);
            if (cap > 32U) cap = 32U;
        } else if (g_st.active_field == FIELD_PASS) {
            g_st.pass_edited = 1;
            dst = g_st.account_pass; cap = sizeof(g_st.account_pass);
        } else if (g_st.active_field == FIELD_PASS_CONFIRM) {
            g_st.pass_edited = 1;
            dst = g_st.account_pass_confirm; cap = sizeof(g_st.account_pass_confirm);
        }
        size_t len = strlen(dst);
        if (strcmp(id, "kb_shift") == 0) {
            g_st.kb_layer = (g_st.kb_layer == KB_LAYER_UPPER) ? KB_LAYER_LOWER : KB_LAYER_UPPER;
        } else if (strcmp(id, "kb_sym") == 0) {
            g_st.kb_layer = (g_st.kb_layer == KB_LAYER_SYM) ? KB_LAYER_SYM2
                            : ((g_st.kb_layer == KB_LAYER_SYM2) ? KB_LAYER_LOWER : KB_LAYER_SYM);
        } else if (strcmp(id, "kb_space") == 0 && g_st.active_field != FIELD_USER && len + 1 < cap) {
            dst[len] = ' '; dst[len + 1] = '\0';
        } else if (strcmp(id, "kb_bksp") == 0 && len > 0) {
            /* 按 UTF-8 码点边界回退整个字符，防止删除多字节中文 SSID 后残留半截非法 UTF-8 字节 */
            size_t cut = len - 1;
            while (cut > 0 && (((unsigned char)dst[cut] & 0xC0U) == 0x80U)) {
                --cut;
            }
            dst[cut] = '\0';
        } else if (strcmp(id, "kb_clear") == 0) {
            dst[0] = '\0';
        } else if (strcmp(id, "kb_done") == 0) {
            int was_acct = (g_st.active_field == FIELD_USER || g_st.active_field == FIELD_PASS ||
                            g_st.active_field == FIELD_PASS_CONFIRM);
            g_st.active_field = FIELD_NONE;
            g_st.focus_idx = 0;
            if (was_acct && g_st.screen == SCREEN_CONFIRM &&
                strcmp(g_st.account_pass, g_st.account_pass_confirm) == 0) {
                json_escape(g_st.account_user[0] ? g_st.account_user : "pad", e1, sizeof(e1));
                json_escape(g_st.account_pass[0] ? g_st.account_pass : "oneplus", e2, sizeof(e2));
                if (g_st.tz_edited) {
                    json_escape(g_st.time_zone[0] ? g_st.time_zone : "Asia/Shanghai", e3, sizeof(e3));
                    snprintf(buf, sizeof(buf),
                             "{\"event\":\"set_account\",\"account_user\":\"%.63s\",\"account_password\":\"%.127s\",\"auto_login\":%d,\"time_zone\":\"%.63s\"}",
                             e1, e2, g_st.auto_login, e3);
                } else {
                    snprintf(buf, sizeof(buf),
                             "{\"event\":\"set_account\",\"account_user\":\"%.63s\",\"account_password\":\"%.127s\",\"auto_login\":%d}",
                             e1, e2, g_st.auto_login);
                }
                emit_json(buf);
            }
        } else if (strncmp(id, "kb_c_", 5) == 0 && len + 1 < cap) {
            const char *const *rows = k_kb_rows[(unsigned)g_st.kb_layer < 4U ? (unsigned)g_st.kb_layer : 0U];
            int r = 0, c = 0;
            if (sscanf(id + 5, "%d_%d", &r, &c) == 2 && r >= 0 && r < 3 && c >= 0 && c < (int)strlen(rows[r])) {
                char ch = rows[r][c];
                if (g_st.active_field == FIELD_USER && isupper((unsigned char)ch)) {
                    ch = (char)tolower((unsigned char)ch);
                }
                dst[len] = ch;
                dst[len + 1] = '\0';
            }
        }
        if (dst == g_st.selected_ssid && strlen(dst) != len)
            memset(g_st.psk_buf, 0, sizeof(g_st.psk_buf));
        render_all();
    }
}

static void handle_tap_px(int px, int py)
{
    for (int i = g_btn_count - 1; i >= 0; --i) {
        const struct pad_ui_button *b = &g_btns[i];
        if (b->enabled && px >= b->x && px < b->x + b->w && py >= b->y && py < b->y + b->h) {
            g_st.focus_idx = i;
            activate_button(b->id);
            return;
        }
    }
}

static void write_ppm(const char *path)
{
    FILE *fp = fopen(path, "wb");
    if (!fp) return;
    fprintf(fp, "P6\n%d %d\n255\n", g_cv.w, g_cv.h);
    unsigned char *row = (unsigned char *)malloc((size_t)g_cv.w * 3U);
    if (!row) { fclose(fp); return; }
    for (int y = 0; y < g_cv.h; ++y) {
        const uint32_t *src = g_cv.pixels + (size_t)y * (size_t)g_cv.stride_px;
        for (int x = 0; x < g_cv.w; ++x) {
            row[x * 3 + 0] = (unsigned char)((src[x] >> 16) & 0xFFU);
            row[x * 3 + 1] = (unsigned char)((src[x] >> 8) & 0xFFU);
            row[x * 3 + 2] = (unsigned char)(src[x] & 0xFFU);
        }
        fwrite(row, 1U, (size_t)g_cv.w * 3U, fp);
    }
    free(row);
    fclose(fp);
}

static int apply_stdin_line(const char *line)
{
    char tmp[256];
    int v;
    if (g_cv.headless) {
        if (strstr(line, "\"quit\"")) return 0;
        if (json_get_str(line, "shot", tmp, sizeof(tmp))) {
            write_ppm(tmp);
            return 1;
        }
        if (json_get_str(line, "tap_id", tmp, sizeof(tmp))) {
            for (int i = 0; i < g_btn_count; ++i) {
                if (strcmp(g_btns[i].id, tmp) == 0 && g_btns[i].enabled) {
                    g_st.focus_idx = i;
                    activate_button(g_btns[i].id);
                    break;
                }
            }
            return 1;
        }
        const char *tp = strstr(line, "\"tap\":[");
        if (tp) {
            int tx = 0, ty = 0;
            if (sscanf(tp + 7, "%d,%d", &tx, &ty) == 2) {
                handle_tap_px(tx, ty);
            }
            return 1;
        }
    }

    if (json_get_str(line, "screen", tmp, sizeof(tmp))) {
        g_st.focus_idx = 0;
        g_st.active_field = FIELD_NONE;
        g_st.confirm_armed = 0;
        if (strcmp(tmp, "welcome") == 0) g_st.screen = SCREEN_WELCOME;
        else if (strcmp(tmp, "storage") == 0) g_st.screen = SCREEN_STORAGE;
        else if (strcmp(tmp, "network") == 0) g_st.screen = SCREEN_NETWORK;
        else if (strcmp(tmp, "confirm") == 0) g_st.screen = SCREEN_CONFIRM;
        else if (strcmp(tmp, "progress") == 0) g_st.screen = SCREEN_PROGRESS;
        else if (strcmp(tmp, "done") == 0) g_st.screen = SCREEN_DONE;
        else if (strcmp(tmp, "error") == 0) g_st.screen = SCREEN_ERROR;
        else if (strcmp(tmp, "host_usb") == 0) g_st.screen = SCREEN_HOST_USB;
    }
    json_get_str(line, "model", g_st.model, sizeof(g_st.model));
    json_get_str(line, "slot", g_st.slot, sizeof(g_st.slot));
    json_get_str(line, "layout", g_st.layout, sizeof(g_st.layout));
    json_get_str(line, "action", g_st.action, sizeof(g_st.action));
    json_get_str(line, "wifi_status", g_st.wifi_status, sizeof(g_st.wifi_status));
    json_get_str(line, "wifi_connected", g_st.wifi_connected, sizeof(g_st.wifi_connected));
    json_get_str(line, "proxy", g_st.proxy_buf, sizeof(g_st.proxy_buf));
    json_get_str(line, "network_mode", g_st.network_mode, sizeof(g_st.network_mode));
    json_get_str(line, "code", g_st.error_code, sizeof(g_st.error_code));
    json_get_str(line, "detail", g_st.error_detail, sizeof(g_st.error_detail));
    json_get_str(line, "status", g_st.host_status, sizeof(g_st.host_status));
    if (g_st.screen == SCREEN_ERROR) {
        g_st.disk_lock[0] = g_st.undo_dir[0] = 0;
        g_st.rollback_pending = 0;
        json_get_str(line, "disk_lock", g_st.disk_lock, sizeof(g_st.disk_lock));
        json_get_str(line, "undo_dir", g_st.undo_dir, sizeof(g_st.undo_dir));
        if (json_get_int(line, "rollback_pending", &v)) g_st.rollback_pending = v;
    }
    if (g_st.screen == SCREEN_CONFIRM && json_get_str(line, "selected_ssid", tmp, sizeof(tmp)) && tmp[0]) {
        if (strcmp(g_st.selected_ssid, tmp)) memset(g_st.psk_buf, 0, sizeof(g_st.psk_buf));
        snprintf(g_st.selected_ssid, sizeof(g_st.selected_ssid), "%.63s", tmp);
    }
    if (json_get_str(line, "account_user", tmp, sizeof(tmp)) && tmp[0]) {
        snprintf(g_st.account_user, sizeof(g_st.account_user), "%.35s", tmp);
    }
    if (json_get_str(line, "time_zone", tmp, sizeof(tmp)) && tmp[0]) {
        snprintf(g_st.time_zone, sizeof(g_st.time_zone), "%.47s", tmp);
    }

    if (json_get_int(line, "ram_gb", &v)) g_st.ram_gb = v;
    if (json_get_int(line, "auto_login", &v)) g_st.auto_login = v;
    if (json_get_int(line, "disk_gb", &v)) g_st.disk_gb = v;
    if (json_get_int(line, "battery", &v)) g_st.battery = v;
    if (json_get_int(line, "charging", &v)) g_st.charging = v;
    if (json_get_int(line, "unlocked", &v)) g_st.unlocked = v;
    if (json_get_int(line, "ota_snapshot", &v)) g_st.ota_snapshot = v;
    if (json_get_int(line, "install_unverified", &v)) g_st.install_unverified = v;
    if (json_get_int(line, "can_upgrade", &v)) g_st.can_upgrade = v;
    if (json_get_int(line, "can_reinstall", &v)) g_st.can_reinstall = v;
    if (json_get_int(line, "can_restore", &v)) g_st.can_restore = v;
    if (json_get_int(line, "keep_android", &v)) g_st.keep_android = v;
    if (json_get_int(line, "pure_macos", &v)) g_st.pure_macos = v;
    if (json_get_int(line, "f2fs_locked", &v)) g_st.f2fs_locked = v;
    if (json_get_int(line, "erase_selected", &v)) g_st.erase_selected = v;
    if (json_get_int(line, "android_gib", &v)) g_st.android_gib = v;
    if (json_get_int(line, "macos_gib", &v)) g_st.macos_gib = v;
    if (json_get_int(line, "min_android_gib", &v)) g_st.min_android_gib = v;
    if (json_get_int(line, "max_android_gib", &v)) g_st.max_android_gib = v;
    if (json_get_int(line, "used_android_gib", &v)) g_st.used_android_gib = v;
    if (json_get_int(line, "wifi_scanning", &v)) g_st.wifi_scanning = v;
    if (json_get_int(line, "wifi_page", &v)) g_st.wifi_page = v;
    if (json_get_int(line, "wifi_total_pages", &v)) g_st.wifi_total_pages = v;
    if (json_get_int(line, "require_arm", &v)) g_st.require_arm = v;
    if (json_get_int(line, "percent", &v)) g_st.percent = v;
    if (json_get_int(line, "step_index", &v)) g_st.step_index = v;
    if (json_get_int(line, "eta_s", &v)) g_st.eta_s = v;
    if (json_get_int(line, "rate_mbps", &v)) g_st.rate_mbps = v;
    parse_wifi_array(line);

    render_all();
    return 1;
}

static int init_display(int headless, int req_w, int req_h)
{
    memset(&g_cv, 0, sizeof(g_cv));
    g_cv.fb_fd = -1;
    g_cv.headless = headless;

#if defined(__linux__)
    if (!headless) {
        int fd = open("/dev/fb0", O_RDWR | O_CLOEXEC);
        if (fd >= 0) {
            struct fb_var_screeninfo vinfo;
            struct fb_fix_screeninfo finfo;
            (void)ioctl(fd, FBIOBLANK, FB_BLANK_UNBLANK);
            if (ioctl(fd, FBIOGET_VSCREENINFO, &vinfo) == 0 &&
                ioctl(fd, FBIOGET_FSCREENINFO, &finfo) == 0 &&
                vinfo.bits_per_pixel == 32 && vinfo.xres >= 800 && vinfo.yres >= 600) {
                size_t map_sz = (size_t)finfo.line_length * (size_t)vinfo.yres;
                void *map = mmap(NULL, map_sz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
                if (map != MAP_FAILED) {
                    (void)ioctl(fd, FBIOPAN_DISPLAY, &vinfo);
                    g_cv.fb_fd = fd;
                    g_cv.fb_map = map;
                    g_cv.fb_map_size = map_sz;
                    g_cv.w = (int)vinfo.xres;
                    g_cv.h = (int)vinfo.yres;
                    g_cv.stride_px = (int)(finfo.line_length / 4U);
                    g_cv.pixels = (uint32_t *)calloc((size_t)g_cv.h * (size_t)g_cv.stride_px, sizeof(uint32_t));
                    return g_cv.pixels != NULL ? 0 : -1;
                }
            }
            close(fd);
        }
    }
#endif
    g_cv.w = req_w > 0 ? req_w : PAD_UI_BASE_W;
    g_cv.h = req_h > 0 ? req_h : PAD_UI_BASE_H;
    g_cv.stride_px = g_cv.w;
    g_cv.pixels = (uint32_t *)calloc((size_t)g_cv.w * (size_t)g_cv.h, sizeof(uint32_t));
    return g_cv.pixels != NULL ? 0 : -1;
}

#if defined(__linux__)
enum { MAX_EV_DEVS = 16, MAX_MT_SLOTS = 10 };

struct ev_dev {
    int fd;
    int idx;
    int min_x, max_x, min_y, max_y;
    int cur_slot;
    int primary_slot;
    int active_mask;
    int multi_cancel;
    int last_x, last_y, down_x, down_y, touch_down;
    long long down_ms;
};

static int point_hits_button(int x, int y, const char *id)
{
    for (int i = 0; i < g_btn_count; ++i) {
        if (!g_btns[i].enabled) continue;
        if (strcmp(g_btns[i].id, id) == 0 &&
            x >= g_btns[i].x && x < g_btns[i].x + g_btns[i].w &&
            y >= g_btns[i].y && y < g_btns[i].y + g_btns[i].h) {
            return 1;
        }
    }
    return 0;
}

static long long mono_ms(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (long long)ts.tv_sec * 1000LL + (long long)(ts.tv_nsec / 1000000L);
}

static void scan_input_devices(struct ev_dev *devs, int *ev_cnt)
{
    for (int i = 0; i < 32 && *ev_cnt < MAX_EV_DEVS; ++i) {
        int already = 0;
        for (int k = 0; k < *ev_cnt; ++k) {
            if (devs[k].idx == i) { already = 1; break; }
        }
        if (already) continue;
        char path[32];
        snprintf(path, sizeof(path), "/dev/input/event%d", i);
        int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;
        struct input_absinfo ax = {0}, ay = {0};
        struct ev_dev d;
        memset(&d, 0, sizeof(d));
        d.fd = fd;
        d.idx = i;
        d.primary_slot = -1;
        d.last_x = d.last_y = -1;
        if (ioctl(fd, EVIOCGABS(ABS_MT_POSITION_X), &ax) == 0 && ax.maximum > ax.minimum &&
            ioctl(fd, EVIOCGABS(ABS_MT_POSITION_Y), &ay) == 0 && ay.maximum > ay.minimum) {
            d.min_x = ax.minimum; d.max_x = ax.maximum;
            d.min_y = ay.minimum; d.max_y = ay.maximum;
            devs[(*ev_cnt)++] = d;
        } else if (ioctl(fd, EVIOCGABS(ABS_X), &ax) == 0 && ax.maximum > ax.minimum &&
                   ioctl(fd, EVIOCGABS(ABS_Y), &ay) == 0 && ay.maximum > ay.minimum) {
            d.min_x = ax.minimum; d.max_x = ax.maximum;
            d.min_y = ay.minimum; d.max_y = ay.maximum;
            devs[(*ev_cnt)++] = d;
        } else {
            unsigned long keybits[(KEY_MAX + 1) / (8 * sizeof(long)) + 1] = {0};
            const int bpw = (int)(8 * sizeof(long));
            if (ioctl(fd, EVIOCGBIT(EV_KEY, sizeof(keybits)), keybits) >= 0 &&
                (((keybits[KEY_VOLUMEUP / bpw] >> (KEY_VOLUMEUP % bpw)) & 1UL) ||
                 ((keybits[KEY_VOLUMEDOWN / bpw] >> (KEY_VOLUMEDOWN % bpw)) & 1UL) ||
                 ((keybits[KEY_POWER / bpw] >> (KEY_POWER % bpw)) & 1UL))) {
                devs[(*ev_cnt)++] = d;
            } else {
                close(fd);
            }
        }
    }
}

static void reset_touch_state(struct ev_dev *d)
{
    d->active_mask = 0;
    d->primary_slot = -1;
    d->multi_cancel = 0;
    d->touch_down = 0;
    d->down_x = -1;
    d->down_y = -1;
}
#endif

int main(int argc, char **argv)
{
    int headless = 0;
    int req_w = PAD_UI_BASE_W;
    int req_h = PAD_UI_BASE_H;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--headless") == 0) {
            headless = 1;
            if (i + 2 < argc && isdigit((unsigned char)argv[i + 1][0]) && isdigit((unsigned char)argv[i + 2][0])) {
                req_w = atoi(argv[++i]);
                req_h = atoi(argv[++i]);
            }
        }
    }

    memset(&g_st, 0, sizeof(g_st));
    g_st.lang = UI_LANG_ZH;
    g_st.keep_android = 1;
    g_st.auto_login = 1;
    snprintf(g_st.slot, sizeof(g_st.slot), "a");
    snprintf(g_st.model, sizeof(g_st.model), "OPD2404");
    snprintf(g_st.account_user, sizeof(g_st.account_user), "pad");
    snprintf(g_st.account_pass, sizeof(g_st.account_pass), "oneplus");
    snprintf(g_st.account_pass_confirm, sizeof(g_st.account_pass_confirm), "oneplus");
    snprintf(g_st.time_zone, sizeof(g_st.time_zone), "Asia/Shanghai");
    g_st.require_arm = headless ? 0 : 1;
    g_st.wifi_page = 1;
    g_st.wifi_total_pages = 1;

    if (init_display(headless, req_w, req_h) != 0) {
        fprintf(stderr, "pad-installer-ui: display init failed\n");
        return 1;
    }

    render_all();
    emit_json("{\"event\":\"ready\"}");

    if (headless) {
        static char line[65536];
        while (fgets(line, sizeof(line), stdin) != NULL) {
            size_t len = strlen(line);
            if (len == sizeof(line) - 1 && line[len - 1] != '\n') {
                int ch;
                while ((ch = fgetc(stdin)) != EOF && ch != '\n') {}
                continue;
            }
            if (!apply_stdin_line(line)) break;
        }
    } else {
#if defined(__linux__)
        struct ev_dev devs[MAX_EV_DEVS];
        int ev_cnt = 0;
        int idle_ticks = 0;
        scan_input_devices(devs, &ev_cnt);

        struct pollfd pfds[MAX_EV_DEVS + 1];
        static char inbuf[65536];
        size_t inlen = 0;
        int drop_line = 0;
        fcntl(STDIN_FILENO, F_SETFL, O_NONBLOCK);

        for (;;) {
            memset(pfds, 0, sizeof(pfds));
            pfds[0].fd = STDIN_FILENO;
            pfds[0].events = POLLIN;
            for (int i = 0; i < ev_cnt; ++i) {
                pfds[i + 1].fd = devs[i].fd;
                pfds[i + 1].events = POLLIN;
            }
            int pr = poll(pfds, (nfds_t)(ev_cnt + 1), 250);
            if (pr < 0) {
                if (errno == EINTR) continue;
                break;
            }
            if (pr == 0) {
                /* 仅在空闲超时节拍增量扫描晚就绪设备，避免高频触摸重扫与 pfds 越界读取 */
                if (++idle_ticks >= 4) {
                    idle_ticks = 0;
                    scan_input_devices(devs, &ev_cnt);
                }
                continue;
            }
            idle_ticks = 0;
            if (pfds[0].revents & POLLIN) {
                size_t avail = sizeof(inbuf) - 1 - inlen;
                if (avail == 0) {
                    drop_line = 1;
                    inlen = 0;
                    avail = sizeof(inbuf) - 1;
                }
                ssize_t n = read(STDIN_FILENO, inbuf + inlen, avail);
                if (n < 0) {
                    if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) continue;
                    break;
                }
                if (n == 0) break;
                inlen += (size_t)n;
                inbuf[inlen] = '\0';
                char *nl;
                while ((nl = strchr(inbuf, '\n')) != NULL) {
                    *nl = '\0';
                    if (!drop_line) {
                        if (!apply_stdin_line(inbuf)) goto done;
                    } else {
                        drop_line = 0;
                    }
                    size_t rem = inlen - (size_t)(nl - inbuf + 1);
                    memmove(inbuf, nl + 1, rem);
                    inlen = rem;
                    inbuf[inlen] = '\0';
                }
                if (inlen == sizeof(inbuf) - 1) {
                    drop_line = 1;
                    inlen = 0;
                    inbuf[0] = '\0';
                }
            }
            if (pfds[0].revents & (POLLHUP | POLLERR)) break;

            for (int i = 0; i < ev_cnt; ++i) {
                if (!(pfds[i + 1].revents & POLLIN)) continue;
                struct ev_dev *d = &devs[i];
                struct input_event ev;
                while (read(d->fd, &ev, sizeof(ev)) == (ssize_t)sizeof(ev)) {
                    if (ev.type == EV_SYN && ev.code == SYN_DROPPED) {
                        reset_touch_state(d);
                    } else if (ev.type == EV_ABS && d->max_x > d->min_x) {
                        if (ev.code == ABS_MT_SLOT) {
                            d->cur_slot = (ev.value >= 0 && ev.value < MAX_MT_SLOTS) ? ev.value : 0;
                        } else if (ev.code == ABS_MT_POSITION_X || ev.code == ABS_X) {
                            if (ev.code == ABS_X || d->primary_slot < 0 || d->cur_slot == d->primary_slot) {
                                d->last_x = (int)((long long)(ev.value - d->min_x) * g_cv.w / (d->max_x - d->min_x));
                                if (d->touch_down && d->down_x < 0) d->down_x = d->last_x;
                            }
                        } else if (ev.code == ABS_MT_POSITION_Y || ev.code == ABS_Y) {
                            if (ev.code == ABS_Y || d->primary_slot < 0 || d->cur_slot == d->primary_slot) {
                                d->last_y = (int)((long long)(ev.value - d->min_y) * g_cv.h / (d->max_y - d->min_y));
                                if (d->touch_down && d->down_y < 0) d->down_y = d->last_y;
                            }
                        } else if (ev.code == ABS_MT_TRACKING_ID) {
                            int bit = (d->cur_slot >= 0 && d->cur_slot < MAX_MT_SLOTS) ? (1 << d->cur_slot) : 1;
                            if (ev.value >= 0) {
                                if (d->active_mask == 0) {
                                    d->primary_slot = d->cur_slot;
                                    d->multi_cancel = 0;
                                    d->touch_down = 1;
                                    d->down_x = -1;
                                    d->down_y = -1;
                                    d->down_ms = mono_ms();
                                } else if (d->cur_slot != d->primary_slot) {
                                    d->multi_cancel = 1;
                                }
                                d->active_mask |= bit;
                            } else {
                                d->active_mask &= ~bit;
                                if (d->active_mask == 0) {
                                    int fire = d->touch_down && !d->multi_cancel && d->last_x >= 0 && d->last_y >= 0;
                                    int start_x = d->down_x >= 0 ? d->down_x : d->last_x;
                                    int start_y = d->down_y >= 0 ? d->down_y : d->last_y;
                                    long long held = mono_ms() - d->down_ms;
                                    reset_touch_state(d);
                                    if (fire) {
                                        if (held >= 1200LL && g_st.screen == SCREEN_CONFIRM &&
                                            point_hits_button(start_x, start_y, "btn_confirm") &&
                                            point_hits_button(d->last_x, d->last_y, "btn_confirm")) {
                                            g_st.confirm_armed = 1;
                                        }
                                        handle_tap_px(d->last_x, d->last_y);
                                    }
                                }
                            }
                        }
                    } else if (ev.type == EV_KEY && ev.value == 0) {
                        if (ev.code == BTN_TOUCH) {
                            int fire = d->active_mask == 0 && d->touch_down && !d->multi_cancel &&
                                       d->last_x >= 0 && d->last_y >= 0;
                            /* 全部触点抬起时强制复位多点状态，防止偶发丢包后触控锁死 */
                            reset_touch_state(d);
                            if (fire) handle_tap_px(d->last_x, d->last_y);
                        } else if (ev.code == KEY_VOLUMEUP && g_btn_count > 0) {
                            g_st.focus_idx = (g_st.focus_idx + g_btn_count - 1) % g_btn_count;
                            render_all();
                        } else if (ev.code == KEY_VOLUMEDOWN && g_btn_count > 0) {
                            g_st.focus_idx = (g_st.focus_idx + 1) % g_btn_count;
                            render_all();
                        } else if (ev.code == KEY_POWER && g_btn_count > 0 &&
                                   g_st.focus_idx >= 0 && g_st.focus_idx < g_btn_count &&
                                   g_btns[g_st.focus_idx].enabled) {
                            activate_button(g_btns[g_st.focus_idx].id);
                        }
                    } else if (ev.type == EV_KEY && ev.code == BTN_TOUCH && ev.value == 1) {
                        if (d->active_mask == 0) {
                            d->multi_cancel = 0;
                            d->touch_down = 1;
                        }
                    }
                }
            }
        }
done:
        for (int i = 0; i < ev_cnt; ++i) close(devs[i].fd);
#endif
    }

    free(g_cv.pixels);
#if defined(__linux__)
    if (g_cv.fb_map) munmap(g_cv.fb_map, g_cv.fb_map_size);
    if (g_cv.fb_fd >= 0) close(g_cv.fb_fd);
#endif
    return 0;
}
