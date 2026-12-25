#!/bin/sh
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Runs under root on a OnePlus Pad Pro (OPD2404 / OPD2403).
set -eu
umask 077
base=/data/adb/caihong-remote-boot
fail() { echo "caihong: $*" >&2; exit 1; }
digest() { sum=$(sha256sum "$1") || return 1; printf '%s\n' "${sum%% *}"; }
verified() { [ "$(digest "$1")" = "$2" ] || fail "SHA-256 mismatch on $1"; }

model=$(getprop ro.product.vendor.model)
[ -n "$model" ] || model=$(getprop ro.product.odm.model)
[ -n "$model" ] || model=$(getprop ro.product.model)
case "$model" in OPD2404|OPD2403) ;; *) fail "unsupported tablet model: $model" ;; esac
if [ -n "${EXPECTED_SERIAL:-}" ]; then
    [ "$(getprop ro.serialno)" = "$EXPECTED_SERIAL" ] || fail 'tablet serial mismatch'
fi
slot=$(getprop ro.boot.slot_suffix)
case "$slot" in
    _a) backup=stock ;;
    _b) backup=stock_b ;;
    *) fail 'unlocked slot A or B required' ;;
esac
[ "$(getprop ro.boot.flash.locked)" = 0 ] || fail 'unlocked slot A or B required'

recovery=$(readlink -f "/dev/block/by-name/recovery$slot") || fail "missing recovery$slot partition"
misc=$(readlink -f /dev/block/by-name/misc) || fail 'missing misc partition'
boot=$(readlink -f /dev/block/by-name/unixnu-boot) || fail 'missing unixnu-boot partition'
boot_name=${boot##*/}

[ -b "$recovery" ] && [ "$(blockdev --getsize64 "$recovery")" = 104857600 ] || fail "unexpected recovery$slot geometry"
[ -b "$misc" ] && [ "$(blockdev --getsize64 "$misc")" = 1048576 ] || fail 'unexpected misc geometry'
mkdir -p "$base"
cd "$base"
exec 0>lock
flock -xn 0 || fail 'another update is running'
if [ -f armed ]; then
    recorded=_a
    if [ -f armed.slot ]; then recorded=$(cat armed.slot); fi
    [ "$recorded" = "$slot" ] || fail 'active slot differs from armed recovery slot'
fi

bcb_template() {
    dd if=/dev/zero of="$1" bs=2048 count=1 status=none
    printf %s "$2" | dd of="$1" conv=notrunc status=none
}
restore() {
    [ -f armed ] || return 0
    [ -f "$backup.sha256" ] || fail 'missing recovery backup record'
    stock=$(cat "$backup.sha256")
    verified "$backup.img" "$stock"
    if [ "$(digest "$recovery")" != "$stock" ]; then
        dd if="$backup.img" of="$recovery" bs=4M conv=notrunc,fsync status=none
        verified "$recovery" "$stock"
    fi
    dd if="$misc" of=bcb.current bs=2048 count=1 status=none
    if cmp -s bcb.current bcb.once; then
        dd if=bcb.empty of="$misc" bs=32 count=1 conv=notrunc,fsync status=none
        dd if="$misc" bs=2048 count=1 status=none | cmp - bcb.empty
    fi
    rm armed
    rm -f armed.slot
    fsync .
    echo "Stock recovery$slot restored and verified."
}
case "$1" in
    boot-ready)
        [ -b "$boot" ] && [ "$(blockdev --getsize64 "$boot")" = 1073741824 ] || fail 'wrong macOS Boot geometry'
        verified "$boot" "$2"
        exit 0 ;;
    reboot)
        [ -f armed ] && [ "$(cat armed)" = "$2" ] || fail 'launch receipt has changed'
        dd if="$misc" bs=2048 count=1 status=none | cmp - bcb.once
        echo 0 > /sys/kernel/dload/emmc_dload 2>/dev/null || true
        setprop sys.powerctl reboot,recovery
        exit 0 ;;
    restore) restore; exit 0 ;;
    launch|update) ;;
    *) fail 'unknown operation' ;;
esac
[ "$(getprop sys.boot_completed)" = 1 ] || fail 'Android must be fully booted'
for key in ro.virtual_ab.merge_state sys.snapshot.merge_state; do
    case "$(getprop "$key")" in
        ''|none|merged|cancelled|0|false) ;;
        *) fail 'OTA snapshot in use' ;;
    esac
done
for entry in /dev/block/mapper/*; do
    case "${entry##*/}" in cow|*-cow|*-cow-*) fail 'OTA snapshot in use' ;; esac
done
[ ! -s /metadata/ota/state ] && [ -z "$(ls -A /metadata/ota/snapshots)" ] || fail 'OTA snapshot in use'
[ ! -f armed ] || fail 'a launch is already armed; restore it first'
stage=$2
case "$stage" in "$base"/upload-*) ;; *) fail 'invalid upload path' ;; esac
[ "$(dirname "$stage")" = "$base" ] || fail 'invalid upload directory'
expected=$3
launcher=${4:-}
[ -b "$boot" ] && [ "$(blockdev --getsize64 "$boot")" = 1073741824 ] &&
    [ -z "$(ls "/sys/class/block/$boot_name/holders")" ] || fail 'wrong macOS Boot geometry'
dev=$(cat "/sys/class/block/$boot_name/dev")
[ -z "$(awk -v dev="$dev" '$3 == dev { print }' /proc/self/mountinfo)" ] || fail 'macOS Boot is mounted'
[ "$(cat /sys/class/power_supply/battery/capacity)" -ge 10 ] || fail 'charge the tablet before flashing'
if [ -f "$stage/boot.gz" ]; then
    gzip -dc "$stage/boot.gz" > "$stage/boot.fat"
    [ "$(stat -c %s "$stage/boot.fat")" = 1073741824 ] || fail 'wrong macOS Boot image size'
    verified "$stage/boot.fat" "$expected"
    touch payload-incomplete
    sync
    dd if="$stage/boot.fat" of="$boot" bs=4M conv=notrunc,fsync status=none
    verified "$boot" "$expected"
    rm payload-incomplete
    fsync .
    echo "macOS Boot SHA-256 verified: $expected"
else
    [ ! -f payload-incomplete ] || fail 'reinstall a complete macOS Boot build'
    [ "$1" = launch ] && [ "$expected" = resident ] || fail 'missing Boot upload'
fi
[ "$1" != update ] || exit 0
verified "$stage/launcher.img" "$launcher"
[ "$(stat -c %s "$stage/launcher.img")" = 104857600 ] || fail 'wrong launcher size'
if [ ! -e "$backup.img" ] || [ ! -e "$backup.sha256" ]; then
    dd if="$recovery" of=stock.new bs=4M conv=fsync status=none
    stock=$(digest stock.new)
    printf '%s\n' "$stock" > stock.sha256.new
    mv stock.new "$backup.img"
    mv stock.sha256.new "$backup.sha256"
fi
stock=$(cat "$backup.sha256")
verified "$backup.img" "$stock"
verified "$recovery" "$stock"
bcb_template bcb.empty ''
bcb_template bcb.old bootonce-bootloader
bcb_template bcb.once caihong-once
dd if="$misc" of=bcb.current bs=2048 count=1 status=none
cmp -s bcb.current bcb.empty || cmp -s bcb.current bcb.old || fail 'pending Android bootloader request'
echo "$slot" > armed.slot
echo "${stage##*/}" > armed
sync
dd if="$stage/launcher.img" of="$recovery" bs=4M conv=notrunc,fsync status=none
verified "$recovery" "$launcher"
dd if=bcb.once of="$misc" bs=32 count=1 conv=notrunc,fsync status=none
dd if="$misc" bs=2048 count=1 status=none | cmp - bcb.once
rm -rf "$stage"
sync
echo "recovery$slot SHA-256 verified: $launcher"
echo 'One-time recovery boot armed.'
