#!/usr/bin/env python3
"""Calibrate this tablet's PMK8550 seconds counter against its stock Android clock."""
import argparse
import collections
import hashlib
import json
from pathlib import Path
import subprocess
import time

from pad_device_identity import ensure_evidence_dir, load_identity, resolve_serial, supported_models

ROOT = Path(__file__).resolve().parents[1]


def calibrate(serial, model, fdt_sha256=None):
    adb = ["adb", "-s", serial, "shell"]
    samples = []
    for _ in range(16):
        start = time.time()
        output = subprocess.check_output(
            [*adb, "su -c 'date -u +%s; cat /sys/class/rtc/rtc0/since_epoch; date -u +%s'"],
            text=True, timeout=10)
        finish = time.time()
        before, counter, after = map(int, output.split())
        if before == after and start - 2 <= before <= finish + 2 and 0 < counter < before <= 0xffffffff:
            samples.append((before, counter))
        time.sleep(0.12)
    offsets = collections.Counter(utc - counter for utc, counter in samples)
    if not offsets or max(offsets.values()) < 6 or max(offsets) - min(offsets) > 1 or len({r for _, r in samples}) < 2:
        raise ValueError("RTC 样本不一致")
    offset = offsets.most_common(1)[0][0]
    utc, counter = next((utc, raw) for utc, raw in reversed(samples) if utc - raw == offset)
    report = dict(model=model, serial=serial, rtc="PMK8550 rtc@6100", epoch_offset=offset,
                  reference_counter=counter, reference_unix_time=utc, samples=len(samples),
                  matching_samples=offsets[offset])
    if fdt_sha256:
        report["stock_fdt_sha256"] = fdt_sha256
    path = ensure_evidence_dir() / "opd2404-clock-calibration.json"
    path.with_suffix(".tmp").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    path.with_suffix(".tmp").replace(path)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial")
    args = parser.parse_args()
    device = load_identity()
    serial = resolve_serial("adb", explicit=args.serial, identity=device)
    model = subprocess.check_output(["adb", "-s", serial, "shell", "getprop ro.product.model"],
                                    text=True, timeout=10).strip()
    if model not in supported_models(device):
        parser.error("设备型号不支持")
    fdt = ROOT / "out/root-diagnosis/stock-fdt.bin"
    try:
        calibrate(serial, model, hashlib.sha256(fdt.read_bytes()).hexdigest() if fdt.is_file() else None)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"RTC 校准失败 {exc}\n")


if __name__ == "__main__":
    main()
