#!/bin/sh
# SPDX-License-Identifier: BSD-2-Clause-Patent
# 一加平板 Pro（OPD2404 / OPD2403）免 sudo 只读全链路硬件诊断脚本（POSIX sh 兼容）。
# 仅读取非特权内核 sysctl 与用户态偏好，不修改任何系统状态、不采集账户或 Wi-Fi 凭据。

set -eu

SYSCTL_BIN="${PAD_DIAG_SYSCTL_BIN:-sysctl}"
DEFAULTS_BIN="${PAD_DIAG_DEFAULTS_BIN:-defaults}"
JSON_MODE=0
CHECK_MODE=0

print_usage() {
    printf '%s\n' \
        "Usage: pad-diag.sh [--json|--check] [-h|--help]" \
        "" \
        "Read-only hardware diagnostics for OnePlus Pad Pro (OPD2404 / OPD2403)." \
        "  --json    Output full telemetry as a single-line JSON object" \
        "  --check   Print concise subsystem readiness summary" \
        "Requires no sudo and collects no credentials."
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --json)
            JSON_MODE=1
            ;;
        --check)
            CHECK_MODE=1
            ;;
        -h|--help)
            print_usage
            exit 0
            ;;
        *)
            printf 'pad-diag: unknown option: %s\n' "$1" >&2
            print_usage >&2
            exit 2
            ;;
    esac
    shift
done

if [ "$JSON_MODE" -eq 1 ] && [ "$CHECK_MODE" -eq 1 ]; then
    printf 'pad-diag: --json and --check are mutually exclusive\n' >&2
    exit 2
fi

read_sysctl() {
    key="$1"
    val=$("$SYSCTL_BIN" -n "$key" 2>/dev/null || true)
    # 折叠多行为单行空格分隔并去除首尾空白
    printf '%s' "$val" | tr '\r\n' '  ' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
}

read_default() {
    domain="$1"
    key="$2"
    val=$("$DEFAULTS_BIN" read "$domain" "$key" 2>/dev/null || true)
    printf '%s' "$val" | tr '\r\n' '  ' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
}

json_escape() {
    printf '%s' "$1" | sed \
        -e 's/\\/\\\\/g' \
        -e 's/"/\\"/g' \
        -e 's/	/\\t/g'
}

PEN_STATUS=$(read_sysctl "hw.opd2404_pen_status")
if [ -z "$PEN_STATUS" ]; then
    PEN_STATUS=$(read_sysctl "hw.opd2404_pencil_status")
fi
PANEL_HZ=$(read_sysctl "hw.opd2404_panel_hz")
PANEL_AUTO_MIN_HZ=$(read_sysctl "hw.opd2404_panel_auto_min_hz")
CHARGE_LIMIT_PCT=$(read_sysctl "hw.opd2404_charge_limit_pct")
CHARGE_POLICY=$(read_sysctl "hw.opd2404_charge_policy_status")
THERMAL_PRESSURE=$(read_sysctl "hw.opd2404_thermal_pressure")
THERMAL_STATUS=$(read_sysctl "hw.opd2404_thermal_status")
CPUFREQ_STATUS=$(read_sysctl "hw.opd2404_cpufreq_status")
TOUCH_ROTATION=$(read_sysctl "hw.opd2404_touch_rotation")
ROTATE_LOCKED=$(read_default "org.opd2404.rotated" "Locked")
OSK_MODE=$(read_default "org.opd2404.osk" "OskMode")
POGO_MAC_MODS=$(read_sysctl "hw.opd2404_pogo_mac_mods")
TORCH_PCT=$(read_sysctl "hw.opd2404_torch")
NIGHT_SHIFT_K=$(read_sysctl "hw.opd2404_night_shift_kelvin")
CRASHLOG_STATUS=$(read_sysctl "hw.opd2404_crashlog_status")

[ -n "$PEN_STATUS" ] || PEN_STATUS="unavailable"
[ -n "$PANEL_HZ" ] || PANEL_HZ="unavailable"
[ -n "$PANEL_AUTO_MIN_HZ" ] || PANEL_AUTO_MIN_HZ="unavailable"
[ -n "$CHARGE_LIMIT_PCT" ] || CHARGE_LIMIT_PCT="unavailable"
[ -n "$CHARGE_POLICY" ] || CHARGE_POLICY="unavailable"
[ -n "$THERMAL_PRESSURE" ] || THERMAL_PRESSURE="unavailable"
[ -n "$THERMAL_STATUS" ] || THERMAL_STATUS="unavailable"
[ -n "$CPUFREQ_STATUS" ] || CPUFREQ_STATUS="unavailable"
[ -n "$TOUCH_ROTATION" ] || TOUCH_ROTATION="unavailable"
[ -n "$ROTATE_LOCKED" ] || ROTATE_LOCKED="0"
[ -n "$OSK_MODE" ] || OSK_MODE="always"
[ -n "$POGO_MAC_MODS" ] || POGO_MAC_MODS="unavailable"
[ -n "$TORCH_PCT" ] || TORCH_PCT="unavailable"
[ -n "$NIGHT_SHIFT_K" ] || NIGHT_SHIFT_K="unavailable"
[ -n "$CRASHLOG_STATUS" ] || CRASHLOG_STATUS="unavailable"

if [ "$CHECK_MODE" -eq 1 ]; then
    READY_COUNT=0
    TOTAL_COUNT=8

    check_item() {
        label="$1"
        val="$2"
        if [ "$val" != "unavailable" ]; then
            READY_COUNT=$((READY_COUNT + 1))
            printf '[OK]  %-16s %s\n' "$label" "$val"
        else
            printf '[N/A] %-16s unavailable\n' "$label"
        fi
    }

    printf 'OnePlus Pad Pro (OPD2404 / OPD2403) Quick Health Check (read-only)\n'
    check_item "display_hz" "$PANEL_HZ"
    check_item "charge_policy" "$CHARGE_POLICY"
    check_item "thermal" "$THERMAL_STATUS"
    check_item "cpufreq" "$CPUFREQ_STATUS"
    check_item "touch_rotation" "$TOUCH_ROTATION"
    check_item "night_shift" "$NIGHT_SHIFT_K"
    check_item "pen_stylus" "$PEN_STATUS"
    check_item "crashlog" "$CRASHLOG_STATUS"
    printf 'Summary: ready=%d/%d osk_mode=%s rotate_locked=%s\n' \
        "$READY_COUNT" "$TOTAL_COUNT" "$OSK_MODE" "$ROTATE_LOCKED"
elif [ "$JSON_MODE" -eq 1 ]; then
    printf '{'
    printf '"read_only":true,'
    printf '"pen_status":"%s",' "$(json_escape "$PEN_STATUS")"
    printf '"panel_hz":"%s",' "$(json_escape "$PANEL_HZ")"
    printf '"panel_auto_min_hz":"%s",' "$(json_escape "$PANEL_AUTO_MIN_HZ")"
    printf '"charge_limit_pct":"%s",' "$(json_escape "$CHARGE_LIMIT_PCT")"
    printf '"charge_policy_status":"%s",' "$(json_escape "$CHARGE_POLICY")"
    printf '"thermal_pressure":"%s",' "$(json_escape "$THERMAL_PRESSURE")"
    printf '"thermal_status":"%s",' "$(json_escape "$THERMAL_STATUS")"
    printf '"cpufreq_status":"%s",' "$(json_escape "$CPUFREQ_STATUS")"
    printf '"touch_rotation_deg":"%s",' "$(json_escape "$TOUCH_ROTATION")"
    printf '"auto_rotate_locked":"%s",' "$(json_escape "$ROTATE_LOCKED")"
    printf '"osk_mode":"%s",' "$(json_escape "$OSK_MODE")"
    printf '"pogo_mac_mods":"%s",' "$(json_escape "$POGO_MAC_MODS")"
    printf '"torch_pct":"%s",' "$(json_escape "$TORCH_PCT")"
    printf '"night_shift_kelvin":"%s",' "$(json_escape "$NIGHT_SHIFT_K")"
    printf '"crashlog_status":"%s"' "$(json_escape "$CRASHLOG_STATUS")"
    printf '}\n'
else
    printf 'OnePlus Pad Pro (OPD2404 / OPD2403) Read-Only Hardware Diagnostics\n'
    printf '==================================================================\n'
    printf 'Pen / Stylus:        %s\n' "$PEN_STATUS"
    printf 'Panel Refresh:       %s Hz (auto_min_hz=%s)\n' "$PANEL_HZ" "$PANEL_AUTO_MIN_HZ"
    printf 'Charge Limit:        %s%%\n' "$CHARGE_LIMIT_PCT"
    printf 'Charge Policy:       %s\n' "$CHARGE_POLICY"
    printf 'Thermal Pressure:    %s\n' "$THERMAL_PRESSURE"
    printf 'Thermal Sensors:     %s\n' "$THERMAL_STATUS"
    printf 'CPU Frequency:       %s\n' "$CPUFREQ_STATUS"
    printf 'Touch Rotation:      %s deg (rotate_locked=%s)\n' "$TOUCH_ROTATION" "$ROTATE_LOCKED"
    printf 'OSK Mode:            %s\n' "$OSK_MODE"
    printf 'Pogo Mac Modifiers:  %s\n' "$POGO_MAC_MODS"
    printf 'Rear Torch:          %s%%\n' "$TORCH_PCT"
    printf 'Night Shift:         %s K\n' "$NIGHT_SHIFT_K"
    printf 'Crashlog Blackbox:   %s\n' "$CRASHLOG_STATUS"
fi
