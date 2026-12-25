#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Inspect a connected OnePlus Pad Pro (OPD2404 / OPD2403) and optionally save local bindings."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from installer import baseline, device_firmware, host
from installer.layout import CFG, MIN_SECTORS, SECTOR
sys.path.insert(0, str(ROOT / "scripts"))
from pad_device_identity import (
    ensure_evidence_dir,
    load_identity,
    resolve_serial,
    save_local_identity,
    supported_models,
)


def adb_shell(serial, command, timeout=15):
    result = subprocess.run(
        ["adb", "-s", serial, "shell", command],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def adb_root_bytes(serial, command, su="/debug_ramdisk/su", timeout=30):
    wrapped = host.root_command(su, command)
    result = subprocess.run(
        ["adb", "-s", serial, "exec-out", wrapped],
        capture_output=True,
        timeout=timeout,
    )
    return result.returncode, result.stdout, result.stderr.decode("utf-8", errors="replace").strip()


def read_board_userdata():
    board_path = ROOT / "board.toml"
    if not board_path.is_file():
        return None
    data = tomllib.loads(board_path.read_text(encoding="utf-8"))
    return data.get("userdata")


def parse_ram_gib(meminfo_text):
    m = re.search(r"MemTotal:\s+(\d+)\s+kB", meminfo_text)
    if not m:
        return None
    kib = int(m.group(1))
    gib = kib / (1024.0 * 1024.0)
    for tier in (8, 12, 16, 24):
        if abs(gib - tier) < 2.2:
            return tier
    return round(gib, 1)


def detect_panel_nodes(fdt_bytes):
    # Quick marker check inside FDT binary without external dtc dependency
    return {
        "nt36532_touch": b"novatek,nf_nt36532" in fdt_bytes,
        "ktz8866_backlight": b"ktz8866" in fdt_bytes,
        "wcn7850_wifi": b"wcn7850" in fdt_bytes or b"qcom,cnss" in fdt_bytes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", help="Explicit ADB USB serial (auto-detects single connected tablet if omitted)")
    parser.add_argument("--save", action="store_true", help="Save binding to device.local.json and capture live FDT when root is available")
    args = parser.parse_args()

    identity = load_identity()
    serial = resolve_serial("adb", explicit=args.serial, autodetect=True, identity=identity)
    allowed = supported_models(identity)

    props_cmd = (
        "for k in ro.product.model ro.product.vendor.model ro.product.device ro.boot.serialno "
        "ro.boot.prjname ro.boot.project_name ro.separate.soft "
        "ro.boot.slot_suffix ro.boot.slot ro.boot.flash.locked ro.boot.vbmeta.device_state ro.soc.model "
        "ro.build.display.id persist.adb.wifi.guid; do "
        "printf '%s=%s\\n' \"$k\" \"$(getprop $k)\"; done"
    )
    rc, out, err = adb_shell(serial, props_cmd)
    if rc != 0:
        raise SystemExit(f"ADB property query failed: {err}")
    props = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()

    hardware = baseline.android_hardware(props)
    model = hardware["model"] or ""
    device = props.get("ro.product.device", "")
    unlocked = baseline.flash_unlocked(props.items())
    slot = props.get("ro.boot.slot_suffix", "") or props.get("ro.boot.slot", "")

    _, meminfo, _ = adb_shell(serial, "head -n 3 /proc/meminfo")
    ram_gib = parse_ram_gib(meminfo)

    su_bin = host.detect_android_su(lambda c: adb_shell(serial, c)[1])
    has_root = su_bin is not None

    storage_info = {}
    fdt_info = None
    fdt_bytes = b""
    if has_root:
        rc_blk, blk_out, _ = adb_shell(
            serial,
            host.root_command(
                su_bin,
                'ud=$(basename "$(readlink -f /dev/block/by-name/userdata)"); '
                'cat /sys/class/block/sda/queue/logical_block_size; '
                'cat /sys/class/block/sda/size; '
                'cat /sys/class/block/$ud/start; '
                'cat /sys/class/block/$ud/size; '
                'printf "%s\\n" "$ud"',
            ),
        )
        if rc_blk == 0:
            lines = [x.strip() for x in blk_out.splitlines() if x.strip()]
            nums = [int(x) for x in lines[:4] if x.isdigit()]
            if len(nums) == 4 and nums[0] >= 512 and nums[0] % 512 == 0:
                lba_bytes, total_512, ud_start_512, ud_size_512 = nums
                factor = lba_bytes // 512
                first_lba = ud_start_512 // factor
                last_lba = (ud_start_512 + ud_size_512) // factor - 1
                storage_info = {
                    "lba_bytes": lba_bytes,
                    "total_bytes": total_512 * 512,
                    "total_gib": round((total_512 * 512) / (1024**3), 1),
                    "userdata_device": lines[4] if len(lines) >= 5 else "",
                    "userdata_first_lba": first_lba,
                    "userdata_last_lba": last_lba,
                }
        rc_fdt, fdt_bytes, _ = adb_root_bytes(serial, "cat /sys/firmware/fdt", su=su_bin)
        if rc_fdt == 0 and fdt_bytes.startswith(b"\xd0\x0d\xfe\xed"):
            fdt_root = dict(device_firmware._iter_fdt_nodes(fdt_bytes)).get("/", {})
            resolved_prj = device_firmware.resolve_project(
                "pad.project_id=" + str(hardware["project_id"] or ""), fdt_root
            )
            if resolved_prj:
                hardware["project_id"] = resolved_prj
            fdt_sha = hashlib.sha256(fdt_bytes).hexdigest()
            fdt_info = {
                "bytes": len(fdt_bytes),
                "sha256": fdt_sha,
                "markers": detect_panel_nodes(fdt_bytes),
            }
    if args.save and (model not in allowed or model not in CFG["supported_models"]
                      or (hardware["project_id"] and hardware["project_id"] not in CFG["supported_project_ids"])):
        raise SystemExit("Cannot bind a tablet without a supported model and matching project evidence")
    if args.save and fdt_info and fdt_bytes:
        diag_dir = ROOT / "out/root-diagnosis"
        diag_dir.mkdir(parents=True, exist_ok=True)
        fdt_path = diag_dir / "stock-fdt.bin"
        fdt_path.write_bytes(fdt_bytes)
        ev = ensure_evidence_dir() / "root-access.json"
        ev.write_text(
            json.dumps(
                {
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                    "device": model,
                    "adb_serial": serial,
                    "captures": {
                        "stock-fdt": {
                            "file": str(fdt_path.relative_to(ROOT)).replace("\\", "/"),
                            "bytes": len(fdt_bytes),
                            "sha256": fdt_info["sha256"],
                        }
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    board_ud = read_board_userdata()
    warnings = []
    if model not in allowed:
        warnings.append(f"Unexpected model '{model}' (expected one of {allowed})")
    if not unlocked:
        warnings.append("Bootloader appears locked (ro.boot.flash.locked != 0)")
    if slot and slot.strip().lower().removeprefix("_") not in ("a", "b"):
        warnings.append(f"Unexpected active slot '{slot}' (expected slot A or B)")
    if storage_info:
        if storage_info.get("lba_bytes") != 4096:
            warnings.append(f"Unexpected UFS logical block size {storage_info.get('lba_bytes')} (expected 4096)")
        elif storage_info["total_bytes"] < MIN_SECTORS * SECTOR:
            warnings.append(f"Total UFS storage {storage_info.get('total_gib')} GiB is below dual-boot minimum")
        elif board_ud and (
            storage_info["userdata_first_lba"] != board_ud.get("first_lba")
            or storage_info["userdata_last_lba"] != board_ud.get("last_lba")
        ):
            storage_info["note"] = (
                "Live userdata range differs from the 512 GB reference in board.toml; "
                "dynamic GPT planner adapts automatically"
            )
    if fdt_info and not fdt_info["markers"].get("nt36532_touch"):
        warnings.append("NT36532 touchscreen node was not detected in live FDT (check panel second-source)")

    summary = {
        "serial": serial,
        "model": model,
        "device": device,
        "soc": hardware["soc"],
        "project_id": hardware["project_id"],
        "build": props.get("ro.build.display.id", ""),
        "slot": slot,
        "bootloader_unlocked": unlocked,
        "ram_gib": ram_gib,
        "root_available": has_root,
        "storage": storage_info,
        "fdt": fdt_info,
        "warnings": warnings,
    }

    if args.save:
        saved = save_local_identity(
            {
                "label": model,
                "adb_serial": serial,
                "fastboot_serial": serial,
                "wifi_guid": props.get("persist.adb.wifi.guid") or None,
            }
        )
        summary["saved_local_config"] = str(saved.relative_to(ROOT)).replace("\\", "/")
        if has_root and model in allowed:
            from calibrate_pad_clock import calibrate
            try:
                clock = calibrate(serial, model, fdt_info["sha256"] if fdt_info else None)
                summary["clock_calibration"] = clock.relative_to(ROOT).as_posix()
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                warnings.append(f"RTC 校准失败 {exc}")

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
