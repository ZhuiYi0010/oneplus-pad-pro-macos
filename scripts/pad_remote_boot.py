#!/usr/bin/env python3
"""Install the OPD2404 desktop over ADB and start it with temporary USB Fastboot."""

import argparse
import hashlib
import ipaddress
import re
from pathlib import Path
import shlex
import subprocess
import sys
import uuid

from pad_device_identity import (
    ensure_evidence_dir,
    load_identity,
    resolve_serial,
    save_local_identity,
    supported_models,
    wifi_guid,
)
from install_pad_ufs import ROOT, read_json, require, root_command, verified_boot_image, verify_boot_gpt
from prepare_pad_ufs_gpt import PadRecoveryADB
from run_pad_firmware_probe import FASTBOOT_DISCOVERY_SECONDS, USB, USB_ROUTE, usb_state

BASE = '/data/adb/caihong-remote-boot'


def active_serial(explicit=None, transport='adb'):
    return resolve_serial(transport, explicit=explicit, autodetect=True)


def active_models():
    return supported_models()


def resolve_uefi_carrier(explicit=None):
    if explicit:
        path = Path(explicit).resolve()
        require(path.is_file(), f'UEFI carrier image not found: {path}')
        return path, None
    charger_ev = ROOT / 'evidence/charger-opd2404.json'
    if charger_ev.is_file():
        record = read_json(charger_ev).get('installed_desktop', {})
        if record.get('firmware'):
            path = ROOT / record['firmware']
            if path.is_file():
                return path, record.get('firmware_sha256')
    for candidate in (
        ROOT / '.cache/firmware/Mu-caihong.img',
        ROOT / 'out/firmware/Mu-caihong.img',
    ):
        if candidate.is_file():
            return candidate, None
    raise RuntimeError('UEFI carrier image not specified; pass --uefi <path-to-uefi.img>')


def maybe_verify_boot_gpt(adb, gpt_dir=None, serial=None):
    if gpt_dir:
        verify_boot_gpt(adb, Path(gpt_dir))
        return
    for candidate in (ROOT / 'out/ufs-370g/reviewed', ROOT / 'out/ufs-100g/split/reviewed'):
        if (candidate / 'gpt-layout.json').is_file():
            verify_boot_gpt(adb, candidate)
            return
    # Generic online fallback: verify unixnu-boot exists and is 1 GiB
    size = adb.shell(bound('blockdev --getsize64 /dev/block/by-name/unixnu-boot', serial=serial)).strip()
    require(size == str(1 << 30), f'unixnu-boot partition missing or unexpected size ({size})')


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def bound_usb_route(serial=None):
    ser = active_serial(serial, 'adb')
    adb = ['adb', '-s', ser]
    identity = subprocess.check_output(adb + ['shell', 'getprop ro.product.model; getprop ro.boot.serialno; '
                                              'getprop sys.boot_completed'], text=True, timeout=8)
    parts = identity.split()
    require(len(parts) == 3 and parts[0] in active_models() and parts[1] == ser and parts[2] == '1',
            'connected Android tablet does not match expected model/serial or has not finished booting')
    route = subprocess.check_output(adb + ['get-devpath'], text=True, timeout=8).strip().removeprefix('usb:')
    if USB.is_dir() and USB_ROUTE.fullmatch(route):
        require(usb_state(USB / route).get('serial') == ser,
                'the target tablet is unavailable on the expected USB data port')
    return route, ser


def temporary_usb_boot(expected=None, serial=None, uefi=None, gpt_dir=None):
    carrier, expected_fw_sha = resolve_uefi_carrier(uefi)
    if expected_fw_sha:
        require(sha(carrier) == expected_fw_sha, 'UEFI carrier differs from its board record')
    route, ser = bound_usb_route(serial)
    tablet = PadRecoveryADB(ser)
    maybe_verify_boot_gpt(tablet, gpt_dir=gpt_dir, serial=ser)
    if expected:
        with Path(__file__).with_suffix('.sh').open('rb') as helper:
            tablet.run('shell', '-T', bound(f'EXPECTED_SERIAL={shlex.quote(ser)} sh -s -- boot-ready {expected}', serial=ser), stdin=helper)
    adb = ['adb', '-s', ser]
    subprocess.run(adb + ['reboot', 'bootloader'], check=True, timeout=10)
    fastboot = ['fastboot', '-s', ser]
    for key, value in [('serialno', ser), ('product', 'pineapple'), ('unlocked', 'yes')]:
        reply = subprocess.check_output(fastboot + ['getvar', key], text=True, stderr=subprocess.STDOUT,
                                        timeout=FASTBOOT_DISCOVERY_SECONDS if key == 'serialno' else 10)
        require(re.search(rf'(?m)^(?:\(bootloader\)\s*)?{key}:\s*{re.escape(value)}\s*$', reply),
                f'Fastboot {key} differs from expected value ({value})')
    if USB.is_dir() and USB_ROUTE.fullmatch(route):
        require(usb_state(USB / route).get('serial') == ser, 'Fastboot USB route changed')
    result = subprocess.run(fastboot + ['boot', str(carrier)], timeout=60)
    if result.returncode and USB.is_dir() and USB_ROUTE.fullmatch(route) and usb_state(USB / route).get('serial') == ser:
        subprocess.run(fastboot + ['reboot'], check=True, timeout=10)
    result.check_returncode()


def bound(command, serial=None):
    ser = active_serial(serial, 'adb')
    models_expr = ' || '.join(f'[ "$(getprop ro.product.model)" = {shlex.quote(m)} ]' for m in active_models())
    return root_command(f'[ "$(getprop ro.serialno)" = {shlex.quote(ser)} ] && ({models_expr}); ' + command)


def connect(host, port, serial=None, guid=None):
    ser = active_serial(serial, 'adb')
    resolved_guid = wifi_guid(guid)
    ip = ipaddress.IPv4Address(host)
    if not port:
        require(bool(resolved_guid), 'wireless mDNS discovery requires --wifi-guid or saved wifi_guid in device.local.json (or pass --port explicitly)')
        service = resolved_guid + '._adb-tls-connect._tcp.local.'
        reply = subprocess.check_output(['dig', '@' + str(ip), '-p', '5353', service, 'SRV',
                                         '+short', '+noedns', '+norecurse', '+tries=2', '+time=2'], text=True)
        fields = reply.strip().split()
        require(len(fields) == 4 and fields[2].isdecimal(), 'wireless debugging service unavailable; check Android Wi-Fi or specify --port')
        port = int(fields[2])
    require(1 <= port <= 65535, 'invalid ADB port')
    adb = PadRecoveryADB(ser)
    endpoint = f'{ip}:{port}'
    adb.run('connect', endpoint, capture_output=True, timeout=15)
    adb.serial = endpoint
    identity = adb.shell('getprop ro.serialno; getprop ro.product.model').splitlines()
    require(len(identity) == 2 and identity[0] == ser and identity[1] in active_models(),
            'wireless endpoint is not the expected tablet')
    state = adb.shell(bound('getprop persist.adb.wifi.guid; getprop service.adb.tls.port; id -u', serial=ser)).splitlines()
    require(len(state) == 3 and state[2] == '0', 'expected rooted Android wireless debugging transport')
    if resolved_guid:
        require(state[0] == resolved_guid, 'wireless GUID mismatch')
    print(f'Connected to {ser} over Android wireless debugging ({endpoint}).', flush=True)
    return adb, ser


def upload(adb, name, source, serial=None):
    adb.run('shell', '-T', bound(f'umask 077; cat > {shlex.quote(name)}', serial=serial), stdin=source)


def setup_wireless(serial=None):
    _, ser = bound_usb_route(serial)
    adb = PadRecoveryADB(ser)
    adb.shell('settings put global adb_wifi_enabled 1')
    require(adb.shell('settings get global adb_wifi_enabled') == '1',
            'enable Wireless debugging in Android Developer options on the tablet')
    guid_val = adb.shell('getprop persist.adb.wifi.guid').strip()
    if guid_val:
        save_local_identity({'adb_serial': ser, 'fastboot_serial': ser, 'wifi_guid': guid_val})
    print(f'Android wireless debugging requested for {ser} (guid={guid_val or "unknown"}).')


def run_update(adb, boot_build, launch=False, serial=None, gpt_dir=None):
    maybe_verify_boot_gpt(adb, gpt_dir=gpt_dir, serial=serial)
    payload, expected, _ = verified_boot_image(None, boot_build)
    stage_name = 'upload-' + uuid.uuid4().hex
    stage = BASE + '/' + stage_name
    helper = Path(__file__).with_suffix('.sh')
    launcher_img = ROOT / 'out/remote-boot/launcher-v2.img'
    launcher_sha = ''
    if launch:
        require(launcher_img.is_file() and launcher_img.stat().st_size == 104857600,
                f'missing 100 MiB recovery launcher image: {launcher_img}')
        launcher_sha = sha(launcher_img)
    adb.shell(bound(f'umask 077; mkdir -p {BASE}; mkdir {stage}', serial=serial))
    try:
        with helper.open('rb') as src:
            upload(adb, stage + '/launcher.sh', src, serial=serial)
        with helper.open('rb') as src:
            upload(adb, BASE + '/launcher.sh', src, serial=serial)
        print('Uploading the macOS Boot image over ADB.', flush=True)
        with subprocess.Popen(['gzip', '-1c', str(payload)], stdout=subprocess.PIPE) as gz:
            try:
                upload(adb, stage + '/boot.gz', gz.stdout, serial=serial)
            finally:
                gz.stdout.close()
            require(gz.wait() == 0, 'compressing the Boot image failed')
        if launch:
            with subprocess.Popen(['gzip', '-1c', str(launcher_img)], stdout=subprocess.PIPE) as gz:
                try:
                    adb.run('shell', '-T', bound(f'umask 077; gzip -dc > {shlex.quote(stage + "/launcher.img")}', serial=serial), stdin=gz.stdout)
                finally:
                    gz.stdout.close()
                require(gz.wait() == 0, 'compressing the recovery launcher failed')
        adb.shell(bound(f'cd {stage}; echo "{sha(helper)}  launcher.sh" | sha256sum -c -', serial=serial))
        verb = 'launch' if launch else 'update'
        extra = f' {launcher_sha}' if launch else ''
        ser_env = f'EXPECTED_SERIAL={shlex.quote(serial)} ' if serial else ''
        adb.run('shell', bound(f'{ser_env}sh {stage}/launcher.sh {verb} {stage} {expected}{extra}', serial=serial))
    finally:
        failure = sys.exc_info()[0] is not None
        try:
            adb.run('shell', bound(f'rm -rf {stage}', serial=serial), timeout=10)
        except (subprocess.SubprocessError, OSError):
            if not failure:
                raise
    return expected, stage_name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', help='target tablet USB serial (default: device.local.json or single connected tablet)')
    parser.add_argument('--uefi', type=Path, help='path to UEFI carrier boot image for temporary fastboot boot')
    parser.add_argument('--gpt-dir', type=Path, help='optional reviewed GPT snapshot directory for strict verification')
    parser.add_argument('--wifi-guid', help='Android wireless debugging mDNS GUID (default: device.local.json)')
    parser.add_argument('--host', help='paired Android wireless debugging IPv4 for upload or restore')
    parser.add_argument('--port', type=int, help='wireless debugging port (default: discover on the bound host)')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--boot-build', type=Path, help='install the archived build and start it over USB')
    mode.add_argument('--setup-wireless', action='store_true', help='enable Android wireless debugging for the current boot over bound USB')
    mode.add_argument('--usb-resident', '--resident', action='store_true',
                      help='start the installed desktop with temporary Fastboot boot over bound USB')
    mode.add_argument('--restore', action='store_true', help='restore stock recovery from a previously armed legacy launch')
    parser.add_argument('--update-only', action='store_true', help='install and verify --boot-build, then stay in Android')
    args = parser.parse_args()
    if args.update_only and not args.boot_build:
        parser.error('--update-only requires --boot-build')
    if args.port is not None and not args.host:
        parser.error('--port requires --host')
    if args.usb_resident:
        temporary_usb_boot(serial=args.serial, uefi=args.uefi, gpt_dir=args.gpt_dir)
        return
    if args.setup_wireless:
        setup_wireless(serial=args.serial)
        return
    if args.host:
        adb, ser = connect(args.host, args.port, serial=args.serial, guid=args.wifi_guid)
    else:
        _, ser = bound_usb_route(args.serial)
        adb = PadRecoveryADB(ser)
    if args.restore:
        with Path(__file__).with_suffix('.sh').open('rb') as helper:
            adb.run('shell', '-T', bound(f'EXPECTED_SERIAL={shlex.quote(ser)} sh -s -- restore', serial=ser), stdin=helper)
        return
    require(adb.shell('getprop sys.boot_completed') == '1', 'wait for Android to finish booting')
    wireless_launch = bool(args.host and not args.update_only)
    expected, stage_name = run_update(adb, args.boot_build, launch=wireless_launch, serial=ser, gpt_dir=args.gpt_dir)
    if wireless_launch:
        print('Requesting macOS from Android over Wi-Fi.', flush=True)
        adb.run('shell', bound(f'EXPECTED_SERIAL={shlex.quote(ser)} sh {BASE}/launcher.sh reboot {stage_name}', serial=ser))
    elif not args.update_only:
        temporary_usb_boot(expected, serial=ser, uefi=args.uefi, gpt_dir=args.gpt_dir)


if __name__ == '__main__':
    main()
