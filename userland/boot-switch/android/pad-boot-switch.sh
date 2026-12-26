#!/system/bin/sh
# SPDX-License-Identifier: BSD-2-Clause-Patent
# 使用 /system/bin/sh 执行。
set -eu
PATH=/system/bin:/vendor/bin
export PATH

fail() {
    echo "boot-switch: $*" >&2
    exit 1
}

[ "$(id -u)" = 0 ] || fail "需要 root"
model=$(getprop ro.product.vendor.model)
[ -n "$model" ] || model=$(getprop ro.product.odm.model)
[ -n "$model" ] || model=$(getprop ro.product.model)
case "$model" in
    OPD2404|OPD2403) ;;
    *) fail "设备型号不支持" ;;
esac

case "$#:${1-}" in
    1:status) target=0 ;;
    2:next|3:next)
        case "$2" in
            android) target=1 ;;
            macos) target=2 ;;
            menu) target=4 ;;
            fastboot) target=5 ;;
            *) fail "启动目标无效" ;;
        esac
        [ "$#" = 2 ] || [ "$3" = --no-reboot ] || fail "参数无效"
        ;;
    *) fail "status | next android|macos|menu|fastboot [--no-reboot]" ;;
esac

read_bytes() {
    dd if="$1" bs=1 skip="$2" count="$3" 2>/dev/null | od -An -tu1
}

sdam=
for node in /sys/bus/nvmem/devices/spmi_sdam*; do
    case "$(readlink -f "$node/of_node" 2>/dev/null)" in
        */pmic@0/nvram@7100) ;;
        *) continue ;;
    esac
    [ "$(read_bytes "$node/nvmem" 68 1 | tr -d '[:space:]')" = 4 ] || continue
    [ -z "$sdam" ] || fail "SDAM2 节点重复"
    sdam=$node/nvmem
done
[ -n "$sdam" ] || fail "未找到 SDAM2"

read_pair() {
    set -- $(read_bytes "$sdam" 80 2)
    [ "$#" = 2 ] || fail "SDAM2 读取失败"
    echo "$1 $2"
}

if [ "$target" = 0 ]; then
    pair=$(read_pair)
    case "$pair" in
        "1 254") name=android ;;
        "2 253") name=macos ;;
        "4 251") name=menu ;;
        "5 250") name=fastboot ;;
        *) name=none ;;
    esac
    echo "next=$name"
    exit 0
fi

inverse=$((255 - target))
case "$target" in
    1) printf '\001\376' ;;
    2) printf '\002\375' ;;
    4) printf '\004\373' ;;
    5) printf '\005\372' ;;
esac | dd of="$sdam" bs=2 seek=40 count=1 conv=notrunc 2>/dev/null || fail "SDAM2 写入失败"
[ "$(read_pair)" = "$target $inverse" ] || fail "SDAM2 回读失败"
if [ "$#" = 2 ]; then
    setprop sys.powerctl reboot
fi
