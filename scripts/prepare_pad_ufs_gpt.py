#!/usr/bin/env python3
"""Prepare complete before/after GPT regions for the OPD2404 recovery flow."""

import argparse
import hashlib
import json
from pathlib import Path
import struct
import shlex
import sys
from types import SimpleNamespace
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
DUAL_SYS = ROOT / 'sources/UniXNU/scripts/dual_sys'
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(DUAL_SYS))
from gpt import GPT, require
from partition import ADB, identity, prepare, snapshot
from pad_device_identity import load_identity, resolve_serial, supported_models

RECOVERY_PROPERTIES = {
    'ro.bootmode': 'recovery',
    'init.svc.recovery': 'running',
}


def recovery_guard(strict_sha256=None, expected_slot=None):
    checks = [f'[ "$(getprop {name})" = {shlex.quote(value)} ]'
              for name, value in RECOVERY_PROPERTIES.items()]
    if expected_slot in ('a', 'b', '_a', '_b'):
        suffix = expected_slot if expected_slot.startswith('_') else f'_{expected_slot}'
        checks.append(f'[ "$(getprop ro.boot.slot_suffix)" = {shlex.quote(suffix)} ]')
    else:
        checks.append('case "$(getprop ro.boot.slot_suffix)" in _a|_b) true ;; *) false ;; esac')
    if strict_sha256:
        checks.append(f'[ "$(sha256sum /system/bin/recovery | cut -d " " -f 1)" = {shlex.quote(strict_sha256)} ]')
    return ' && '.join(checks)


def recovery_version(adb, strict_sha256=None, expected_slot=None):
    require(adb.run('get-state', capture_output=True, text=True).stdout.strip() == 'recovery',
            'selected tablet is not in ADB recovery')
    require(adb.shell(recovery_guard(strict_sha256, expected_slot=expected_slot) + ' && printf ready') == 'ready',
            'recovery environment check failed (valid A/B recovery required)')
    require(adb.shell('grep -w f2fs_ioc_resize_fs /proc/kallsyms'), 'recovery kernel does not expose the F2FS resize handler')
    return adb.shell('getprop ro.orangefox.release.version || getprop ro.twrp.version || echo recovery').strip() or 'recovery'


def board_recovery_script(strict_sha256=None, expected_slot=None):
    text = (DUAL_SYS / 'twrp.sh').read_text()
    guard = '[ -n "$(getprop ro.twrp.version)" ] || stop \'TWRP required\''
    require(text.count(guard) == 1, 'review the changed project recovery identity guard')
    return text.replace(guard, recovery_guard(strict_sha256, expected_slot=expected_slot) + " || stop 'decrypted OPD2404 recovery required'")


class PadRecoveryADB(ADB):
    def __init__(self, serial=None):
        self.executable = 'adb'
        self.serial = resolve_serial('adb', explicit=serial, autodetect=True)


class PadSplitPlan(GPT):
    def __init__(self, live, primary, backup, layout, expected_bytes=None, expected_userdata_index=None):
        super().__init__(live.primary, live.backup, live.sector, live.total)
        self.new_primary = primary
        self.new_backup = backup
        self.layout = layout
        self.expected_bytes = expected_bytes
        self.expected_userdata_index = expected_userdata_index

    def split(self, requested, userdata_index):
        if self.expected_bytes is not None:
            require(requested == self.expected_bytes, 'unexpected requested macOS size')
        if self.expected_userdata_index is not None:
            require(userdata_index == self.expected_userdata_index, 'unexpected userdata index')
        return self.new_primary, self.new_backup, self.layout


def continue_after_resize(folder):
    plan = json.loads((folder / 'plan.json').read_text())
    remote = plan['remote']
    prefix = '/tmp/unixnu-dual-'
    nonce = remote.removeprefix(prefix)
    require(remote.startswith(prefix) and len(nonce) == 32 and all(c in '0123456789abcdef' for c in nonce),
            'invalid recovery bundle path')
    adb = PadRecoveryADB()
    info = identity(adb, recovery_version)
    require(info == plan['identity'] and info['hardware_serial'] == adb.serial,
            'wrong recovery device or kernel')
    live = snapshot(adb, info)
    require(live.primary == (folder / 'gpt-primary.before').read_bytes() and
            live.backup == (folder / 'gpt-backup.before').read_bytes(), 'the original GPT is no longer present')
    path = folder / 'resume-gpt.sh'
    app = board_recovery_script()
    prelude, case, rest = app.partition('case "${1:-check}" in\n')
    offline = './f2fs-shrink offline '
    require(case and rest.count(offline) == 1, 'review changed upstream apply sequence')
    program = prelude + '''[ -d /tmp/unixnu-dual.lock ] && [ -d started ] || stop 'no resize operation to resume'
[ "$(cat stage)" = 'F2FS resize verified; GPT still original' ] || stop 'unexpected recovery stage'
[ "$(getprop sys.usb.state)" = adb ] || stop 'disable recovery MTP before resuming'
compare_gpt before
if awk '$2 == "/data" {found=1} END {exit !found}' /proc/mounts; then
    stop '/data was remounted after the completed resize'
fi
if awk -v dev="$MAPPED" '$1 == dev && $2 == "/sdcard" {found=1} END {exit !found}' /proc/mounts; then
    umount /sdcard || stop 'cannot unmount the recovery storage bind; GPT unchanged'
fi
''' + offline + rest.split(offline, 1)[1]
    path.write_text(program)
    adb.push(path, remote + '/resume-gpt.sh')
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    command = f'cd {shlex.quote(remote)} && printf "%s  resume-gpt.sh\\n" {checksum} | sha256sum -c -'
    adb.run('shell', command + f' && sh {shlex.quote(remote)}/resume-gpt.sh')
    current = snapshot(adb, info)
    require(current.primary == (folder / 'gpt-primary.after').read_bytes() and
            current.backup == (folder / 'gpt-backup.after').read_bytes(), 'unexpected GPT readback; keep recovery running')
    print('Both GPT copies match the reviewed partition table.')


def stage_recovery(output):
    folder = ROOT / 'out/ufs-100g/split/reviewed'
    reviewed = json.loads((folder / 'gpt-layout.json').read_text())
    regions = {}
    for name, digest in reviewed['partition_table_sha256'].items():
        data = (folder / name).read_bytes()
        require(hashlib.sha256(data).hexdigest() == digest, f'{name} has changed')
        regions[name] = data
    adb = PadRecoveryADB()
    info = identity(adb, recovery_version)
    require(info['hardware_serial'] == reviewed['serial'] == adb.serial
            and info['disk'] == reviewed['disk']
            and info['sector'] == reviewed['sector_bytes'] and info['total_bytes'] == reviewed['disk_bytes'],
            'wrong recovery device or UFS geometry')
    live = snapshot(adb, info)
    require(live.primary == regions['gpt-primary.before'] and live.backup == regions['gpt-backup.before'],
            'the live GPT no longer matches the reviewed plan')
    updated = GPT(regions['gpt-primary.after'], regions['gpt-backup.after'], live.sector, live.total)
    old_user = next(entry for entry in live.entries if entry['name'] == 'userdata')
    u_idx = old_user['index']
    require(info['raw'] == f"{reviewed['disk']}{u_idx}", 'userdata block node mismatch')
    user = next(entry for entry in updated.entries if entry['index'] == u_idx)
    partitions = [entry for entry in updated.entries if entry['index'] > u_idx]
    valid_names = (
        ['unixnu-boot', 'unixnu-root', 'unixnu-data'],
        ['unixnu-boot', 'macos_nvram', 'unixnu-root', 'unixnu-data'],
    )
    require([entry['name'] for entry in partitions] in valid_names,
            'reviewed GPT lacks valid UniXNU installation entries')
    unixnu_bytes = sum(entry['end'] - entry['start'] + 1 for entry in partitions) * live.sector
    size_gib = unixnu_bytes >> 30
    require(size_gib >= 49 and (unixnu_bytes & ((1 << 20) - 1)) == 0,
            'reviewed GPT macOS allocation size is invalid')
    start, end = user['start'], user['end']
    layout = dict(userdata_index=u_idx, userdata_start=start, userdata_end=end,
                  old_userdata_bytes=(old_user['end'] - old_user['start'] + 1) * live.sector,
                  new_userdata_bytes=(end - start + 1) * live.sector,
                  unixnu_start=partitions[0]['start'], unixnu_end=partitions[-1]['end'],
                  unixnu_bytes=unixnu_bytes,
                  tail_gap_bytes=(live.h['last'] - partitions[-1]['end']) * live.sector,
                  partitions=partitions)
    gpt = PadSplitPlan(live, regions['gpt-primary.after'], regions['gpt-backup.after'], layout,
                       expected_bytes=unixnu_bytes, expected_userdata_index=u_idx)
    args = SimpleNamespace(command='plan', size_gib=size_gib, output=output,
                           helper=ROOT / 'out/ufs-100g/recovery/f2fs-shrink')
    prepare(adb, args, info, gpt, recovery_script=board_recovery_script())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', help='target tablet USB serial')
    parser.add_argument('--plan', type=Path, default=ROOT / 'evidence/ufs-100g-plan.json',
                        help='path to UFS partition plan JSON')
    parser.add_argument('--strict-recovery-sha256', help='optional exact SHA-256 of /system/bin/recovery to enforce')
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--stage-recovery', type=Path, metavar='OUTPUT',
                          help='Stage the project workflow in recovery before applying it')
    recovery.add_argument('--continue-after-resize', type=Path, metavar='PLAN_DIRECTORY',
                          help='Complete an already verified resize stopped by the recovery /sdcard bind mount')
    args = parser.parse_args()
    if args.stage_recovery:
        stage_recovery(args.stage_recovery)
        return
    if args.continue_after_resize:
        continue_after_resize(args.continue_after_resize)
        return
    binding = load_identity()
    plan = json.loads(args.plan.read_text())
    expected_ser = resolve_serial('adb', explicit=args.serial, autodetect=False, identity=binding)
    if expected_ser:
        require(plan['serial'] == expected_ser, 'partition plan serial differs from configured tablet')
    require(plan['device'] in supported_models(binding), 'wrong tablet model in partition plan')
    require(plan['device_node'].startswith('/dev/block/') and plan['logical_block_bytes'] == 4096
            and plan['lun'] == 0, 'wrong UFS geometry')
    sector = plan['logical_block_bytes']
    require('total_sectors' in plan and int(plan['total_sectors']) > 0, 'partition plan missing total_sectors')
    total = int(plan['total_sectors'])
    folder = ROOT / 'out/ufs-100g/split'
    primary = (folder / 'gpt-primary-full.live').read_bytes()
    backup = (folder / 'gpt-backup.live').read_bytes()
    old = GPT(primary, backup, sector, total)
    expected = {}
    for entry in plan['gpt_host_artifacts']:
        path = ROOT / entry['file']
        data = path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == entry['sha256'], f'{path.name} changed')
        expected[path.name] = data
    require(primary[:3 * sector] == expected['original-gpt-primary.bin'], 'live primary GPT changed')
    require(backup[:sector] + backup[-sector:] == expected['original-gpt-secondary.bin'],
            'live backup GPT changed')
    new_primary = expected['planned-gpt-primary.bin'] + primary[3 * sector:]
    secondary = expected['planned-gpt-secondary.bin']
    new_backup = secondary[:sector] + backup[sector:-sector] + secondary[sector:]
    new = GPT(new_primary, new_backup, sector, total)
    require(primary[:sector] == new_primary[:sector] and old.h['guid'] == new.h['guid'],
            'planned GPT changes the disk identity')
    user = plan['android_userdata']
    old_userdata = next((item for item in old.entries if item['name'] == 'userdata'), None)
    require(old_userdata is not None, 'GPT lacks userdata partition')
    u_idx = old_userdata['index']
    wanted = {part['gpt_partition_number']: part for part in plan['partitions']}
    expected_slots = set(range(u_idx + 1, u_idx + 1 + len(plan['partitions'])))
    require(len(plan['partitions']) in (3, 4) and set(wanted) == expected_slots, 'unexpected installation slots')
    require(sum(part['gib'] for part in wanted.values()) >= 49, 'installation size too small')
    for index in range(1, old.h['count'] + 1):
        start = (index - 1) * 128
        before = old.table[start:start + 128]
        after = new.table[start:start + 128]
        if index == u_idx:
            first, last = struct.unpack_from('<QQ', before, 32)
            require((first, last) == (user['first_lba'], user['current_last_lba']), 'userdata geometry changed')
            require(after == before[:40] + struct.pack('<Q', user['planned_last_lba']) + before[48:],
                    'unexpected userdata entry change')
        elif index in wanted:
            part = wanted[index]
            first, last, flags = struct.unpack_from('<QQQ', after, 32)
            name = after[56:].decode('utf-16-le').split('\0', 1)[0]
            require(before == bytes(128) and name == part['name'] and flags == 0
                    and after[:16] == UUID(part['gpt_type_guid']).bytes_le
                    and after[16:32] == UUID(part['gpt_partition_guid']).bytes_le
                    and (first, last) == (part['first_lba'], part['last_lba'])
                    and (last - first + 1) * sector == part['gib'] << 30,
                    f'unexpected installation entry {index}')
        else:
            require(after == before, f'unexpected change to partition entry {index}')

    output = folder / 'reviewed'
    output.mkdir(exist_ok=False, mode=0o700)
    checksums = {}
    for name, data in (('gpt-primary.before', primary), ('gpt-backup.before', backup),
                       ('gpt-primary.after', new_primary), ('gpt-backup.after', new_backup)):
        (output / name).write_bytes(data)
        checksums[name] = hashlib.sha256(data).hexdigest()
    report = dict(serial=plan['serial'], disk=plan['device_node'], disk_bytes=total * sector,
                  sector_bytes=sector, primary_lba=0, primary_blocks=len(primary) // sector,
                  backup_lba=total - len(backup) // sector, backup_blocks=len(backup) // sector,
                  partition_table_sha256=checksums, resize_required=True, partition_write_performed=False)
    (output / 'gpt-layout.json').write_text(json.dumps(report, indent=2) + '\n')
    print(output / 'gpt-layout.json')


if __name__ == '__main__':
    main()
