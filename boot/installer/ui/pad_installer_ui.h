/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）平板内存触控安装向导前端头文件。
 * 视觉布局、双语文案与虚拟键盘均由项目亲自设计；与后端控制器通过行分隔 JSON 通信。
 */
#ifndef OPD2404_PAD_INSTALLER_UI_H
#define OPD2404_PAD_INSTALLER_UI_H

#include <stdint.h>

#define PAD_UI_BASE_W      3000
#define PAD_UI_BASE_H      2120
#define PAD_UI_MAX_BUTTONS 96
#define PAD_UI_MAX_WIFI    8
#define PAD_UI_STR_MAX     128

enum pad_ui_screen {
    SCREEN_WELCOME = 0,
    SCREEN_STORAGE = 1,
    SCREEN_NETWORK = 2,
    SCREEN_CONFIRM = 3,
    SCREEN_PROGRESS = 4,
    SCREEN_DONE = 5,
    SCREEN_ERROR = 6,
    SCREEN_HOST_USB = 7
};

enum pad_ui_lang {
    UI_LANG_ZH = 0,
    UI_LANG_EN = 1
};

enum pad_ui_kb_layer {
    KB_LAYER_LOWER = 0,
    KB_LAYER_UPPER = 1,
    KB_LAYER_SYM   = 2,
    KB_LAYER_SYM2  = 3
};

enum pad_ui_input_field {
    FIELD_NONE         = 0,
    FIELD_PSK          = 1,
    FIELD_PROXY        = 2,
    FIELD_USER         = 3,
    FIELD_PASS         = 4,
    FIELD_SSID         = 5,
    FIELD_PASS_CONFIRM = 6
};

struct pad_wifi_item {
    char ssid[64];
    int  signal;
    int  secure;
    unsigned security;
};

struct pad_ui_button {
    char id[32];
    int  x, y, w, h;
    int  enabled;
};

struct pad_ui_state {
    enum pad_ui_screen      screen;
    enum pad_ui_lang        lang;
    enum pad_ui_kb_layer    kb_layer;
    enum pad_ui_input_field active_field;
    int                     focus_idx;

    /* Device overview */
    char model[32];
    int  ram_gb;
    int  disk_gb;
    int  battery;
    int  charging;
    int  unlocked;
    char slot[8];
    int  ota_snapshot;
    char layout[32];
    int  can_upgrade;
    int  can_reinstall;
    int  install_unverified;
    int  can_restore;

    /* Action & storage */
    char action[32];
    int  keep_android;
    int  pure_macos;
    int  f2fs_locked;
    int  erase_selected;
    int  android_gib;
    int  macos_gib;
    int  min_android_gib;
    int  max_android_gib;
    int  used_android_gib;

    /* Network & virtual keyboard buffers */
    int                  wifi_scanning;
    char                 wifi_status[32];
    char                 wifi_connected[64];
    char                 selected_ssid[64];
    char                 psk_buf[80];
    char                 proxy_buf[80];
    int                  show_psk;
    int                  wifi_page;
    int                  wifi_total_pages;
    int                  wifi_count;
    struct pad_wifi_item wifi_list[PAD_UI_MAX_WIFI];

    /* Confirm & progress */
    char network_mode[16];
    char account_user[36];
    char account_pass[64];
    char account_pass_confirm[64];
    int  pass_edited;
    int  show_pass;
    char time_zone[48];
    int  tz_edited;
    int  confirm_armed;
    int  require_arm;
    int  auto_login;
    int  percent;
    int  step_index;
    int  eta_s;
    int  rate_mbps;

    /* Error & USB host takeover */
    char error_code[32];
    char error_detail[1536];
    char disk_lock[16];
    char undo_dir[128];
    int rollback_pending;
    int wifi_edited;
    char host_status[64];
};

#endif /* OPD2404_PAD_INSTALLER_UI_H */
