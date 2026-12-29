<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
# Frequently Asked Questions & Troubleshooting (FAQ)

[简体中文](FAQ.md) | **English**

This guide answers common questions for **OnePlus Pad Pro (`OPD2404`)** and global **OnePlus Pad 2 (`OPD2403`)** during pre-flash checks, dual-boot installation, daily macOS usage, and stock Android recovery. For full step-by-step instructions, see the [English Installation Guide](INSTALL.en.md) ([简体中文](INSTALL.md)).

## Quick Navigation by Audience

- **Regular Users (Everyday Setup & Usage)**: [1. Compatibility & Pre-Flash](#1-compatibility--pre-flash) · [2. Partitioning & Installation](#2-partitioning--installation) · [3. First Boot & Daily macOS Usage](#3-first-boot--daily-macos-usage) · [4. Dual-Boot Switching, Upgrades & Restore](#4-dual-boot-switching-upgrades--restore)
- **Developers & Advanced Troubleshooting**: [Read-Only Inspection & ARB Baseline Check](INSTALL.en.md#2-stock-baseline-unlocking--safe-downgrade) · [Manual Recovery Transactions & `export-undo`](INSTALL.en.md#4-advanced-manual-installation-local-images--recovery-mode) · [USB Debugging & Logs](usb-and-device-debugging.md) · [Wireless Debugging](wireless-debugging.md)

---

## 1. Compatibility & Pre-Flash

### 1. Which models and RAM configurations are supported? Will serial numbers collide?
- End-to-end silicon verification is completed on **OnePlus Pad Pro China Edition (`OPD2404`, 16 GB + 512 GB, Snapdragon 8 Gen 3)**. Other 12 GB / 256 GB SKUs and global **OnePlus Pad 2 (`OPD2403`)** are checked automatically by hardware project ID and RAM capacity during preflight (8 GB SKUs are rejected due to 16 KiB page headroom).
- All personal serial numbers, MAC addresses, and private hardware identifiers are stripped from the repository. The installer derives a unique per-device ADT identity locally on your tablet so devices never collide.

### 2. Can I install from OxygenOS / ColorOS 15, 16, or a custom ROM?
- Preflight checks rely on the hardware project ID, unlocked bootloader status, and stock boot image compatibility rather than locking to one minor build string.
- If a custom ROM masks system properties, `inspect` falls back to `/sys/firmware/fdt` to read the real hardware project ID and detects Magisk / KernelSU / APatch `su` paths automatically.
- Always run a read-only check first (writes nothing):
  ```sh
  python3 scripts/pad_install.py inspect
  ```

### 3. What does "unmerged Android OTA snapshot" or A/B slot tracking mean?
- OnePlus Pad Pro / Pad 2 uses seamless A/B slots (`boot_a` / `boot_b`). The installer automatically tracks whichever slot is active instead of assuming Slot A.
- If Android recently installed an OTA update whose dynamic partition snapshots have not finished merging, modifying partitions risks breaking Android. Boot back into Android, wait for the merge to finish, and re-run `inspect`.

### 4. Windows `adb` or `fastboot` cannot detect the tablet
- Enable **USB Debugging** in Developer Options and accept the RSA authorization prompt.
- In Windows Device Manager, if an `Android` or `ADB Interface` device shows a warning icon in Fastboot mode, install the Microsoft-signed **Google Android USB Driver (WinUSB)** and select **Android Bootloader Interface** manually.
- Plug directly into a native host USB port with a reliable cable instead of an unpowered hub.

### 5. Why does my tablet fail to stay in Fastboot on ColorOS 17 (`OPD2404_17.0.0.x` / Android 17)?
- The ColorOS 17 stock bootloader (`abl`) disables traditional Bootloader USB Fastboot enumeration and automatically reboots back to Android after roughly 25 seconds. Userspace `fastbootd` does not support `fastboot boot installer.img`.
- Roll back to ColorOS 16 first using the official OnePlus downgrade tool or a model-matched official ColorOS 16 downgrade full package before installing.
- **Never flash an older `abl.img` by itself**, as that risks triggering Snapdragon 8 Gen 3 hardware Anti-Rollback (ARB) lockout.

---

## 2. Partitioning & Installation

### 1. How much free space is needed to keep existing Android data?
- Host-assisted installation uses **online lossless F2FS shrinking** to carve space from the end of `userdata` without formatting.
- If free space is insufficient for macOS volumes, the installer notifies you safely instead of forcing a broken partition layout. Always keep external backups of irreplaceable photos and files before repartitioning.

### 2. Touch Wizard (`fastboot boot installer.img`) vs. Host-Assisted Bootstrap (`install-windows.bat`) — which should I pick?
- **Touch Wizard (`fastboot boot installer.img`)**: Simplest path (no repo clone or Python needed), but because offline Fastboot cannot decrypt Android 15/16 FBE `userdata`, a fresh install erases Android data. On-device upgrades and stock restore work directly on the 3K touch screen.
- **Host-Assisted Bootstrap (`install-windows.bat` / `pad_install.py bootstrap`)**: Preserves existing Android data via online F2FS shrink (requires Magisk / KernelSU / APatch root in booted Android) and lets your computer cache & push downloads over USB.
- **Proxy**: Not required in general. Direct download from Apple's official CDN works out of the box; only set a proxy if your network has trouble reaching GitHub Releases (~140 MiB board archive).

### 3. Will a power loss or USB disconnect mid-flash brick the tablet?
- The installer uses a transactional state machine, dual GPT backups, and pre-commit verification. If interrupted mid-transaction, rebooting into `installer.img` detects the pending state and offers safe recovery rather than blindly overwriting partitions.
- Holding **Volume Down** during power-on triggers `Stage 0` direct passthrough to stock Android, and UEFI includes an `EFI/PREV/` automatic rollback slot.

---

## 3. First Boot & Daily macOS Usage

### 1. I have no physical keyboard. How do I log in and type?
- The built-in **`pad-osk`** daemon monitors LoginWindow, Lock Screen, and Aqua desktop:
  - Automatically shows the native macOS Accessibility Keyboard when no physical keyboard is connected;
  - Hides automatically when the magnetic keyboard, Bluetooth keyboard, or USB keyboard attaches, while accurately filtering stylus/digitizer HID interfaces so attaching a stylus never suppresses the on-screen keyboard;
  - Supports both the default always-on mode (with manual-hide memory) and an optional **Focus Auto-Show mode** (shows on text input focus, hides on blur; safely falls back to always-on at LoginWindow or without Accessibility permission).

### 2. How does Wi-Fi work across menus and sleep?
- WCN7850 is exposed as native `en0`, supporting 2.4 GHz / 5 GHz (Open / WPA2 / WPA3-SAE) directly from the macOS menu bar and Control Center.
- Wi-Fi credentials entered in the installer are handed off securely to the macOS Keychain on first desktop boot and wiped from plaintext; deep sleep cleanly powers down Wi-Fi and reconnects on wake.

### 3. What does the `PadCompanion` menu bar icon provide?
Click the tablet icon in the top-right menu bar:
- **Live Hardware Telemetry**: Battery %, real-time charge/discharge watts, fine-grained charging protocol & bypass/thermal-hold state (USB-C PD 9V / QC 9V / USB Wall, plus persisted "Last Charge" protocol & peak wattage after unplugging), battery temperature, CPU usage & live frequency/boost state, SoC & GPU temperatures, magnetic stylus battery, RAM usage, and panel refresh rate (optional live power/CPU readout in the menu bar).
- **Quick Controls**:
  - **Keep Awake**: Prevent display idle sleep;
  - **Auto-Rotate Screen**: Lock/unlock 4-way auto-rotation immediately;
  - **Rear Torch**: Graphical toggle and multi-level brightness submenu (25% / 50% / 75% / 100% / Off) backed by `pad-torch` with guided administrator authorization;
  - **On-Screen Keyboard**: Manual toggle + Focus Auto-Show mode toggle;
  - **Mac Keyboard Layout & Stylus Anti-Drop / Idle Refresh (30 Hz / 120 Hz)**: Toggle keyboard modifier layout and adaptive refresh floor (gracefully disabled with hint on older kernels);
  - **Battery Charge Limit (80% / 90% / 100%)**: Set charge-cap presets with live charge policy & peak wattage status;
  - **Night Shift (Hardware Warm Color)**: Switch between Off / 4800K / 3800K / 3000K presets backed by DSPP color matrix;
  - **Independent Reverse Mouse / Trackpad Scroll**: Control mouse and trackpad scroll direction separately (with step-by-step Accessibility permission instructions if not yet granted).
- **Diagnostics, Maintenance & Updates**: One-click **Export Hardware Diagnostics** (read-only telemetry including charge policy, Night Shift, and reboot-persistent crashlog summary `hw.opd2404_crashlog_status`, zero credentials; or run the sudo-free `pad-diag.sh --json` CLI), **Reinstall / Upgrade Maintenance** preflight submenu (installed version, remote version check, Releases link, local upgrade instructions, reboot to boot menu), and **Check for Updates** (automatically falls back from `/releases/latest` 404 to `/releases` when only pre-releases exist).
- **Dual-Boot Switching**: One-click reboot to Android, Boot Menu, or Fastboot.

### 4. How do auto-rotation (`pad-rotated`), rear torch (`pad-torch`), and Low Power Mode (`pad-powerd`) behave?
- **Auto-Rotation & Display Scaling**: Rotates smoothly across 0° / 90° / 180° / 270° with touch/stylus coordinate sync and 4-way 6-speaker stereo channel remapping. The 12.1-inch 3K panel advertises `Display P3` wide color gamut, 5 Retina HiDPI scaling modes (150% / 175% / 200% / 225% / 250%, default 200%), 30 Hz idle refresh drop, and 120 Hz stylus anti-drop mode. Attaching the official magnetic keyboard via Pogo pins locks landscape (0°); detaching to Bluetooth mode restores free rotation after a 1.5 s debounce. On older kernels lacking touch-rotation sync, it stays in safe read-only mode. Check with `/private/var/ngpu/bin/pad-rotated --probe`.
- **Rear Torch CLI**: Read status without sudo (`/private/var/ngpu/bin/pad-torch status`), or control with `sudo /private/var/ngpu/bin/pad-torch on 60 30` / `off`. Closing the lid or entering sleep shuts the torch off automatically.
- **Low Power Mode & Critical Guard**: Enabling macOS Low Power Mode caps Adreno 750 GPU performance tier cleanly while preserving dynamic refresh rate; at `<= 3%` sustained net discharge, `pad-powerd` flushes filesystem caches and triggers protective sleep to prevent APFS corruption.

---

## 4. Dual-Boot Switching, Upgrades & Restore

### 1. How do I switch between macOS and Android?
1. **From macOS**: Click `PadCompanion` in the menu bar → Restart to Android / Boot Menu / Fastboot.
2. **From rooted Android**: Run `sh pad-boot-switch.sh next macos`.
3. **Hardware keys on boot**: Hold **Volume Down** to boot stock Android directly via `Stage 0`; hold **Volume Up** to enter the 3K bilingual UEFI boot menu.

### 2. Do upgrades erase my macOS or Android data? Are pure-macOS or macOS-only reinstall options supported?
- **No**. Upgrading via the touch wizard's **Upgrade** option or `scripts/pad_install.py bootstrap --action upgrade` (`scripts\win_install.ps1 -Action upgrade`) updates only the bootloader, kernel, drivers, and companion services while preserving both macOS and Android user data.
- The installer also supports a **pure-macOS single-OS maximized layout** for fresh installs and a **clean macOS reinstall while preserving Android data** maintenance option on existing dual-boot devices.

### 3. How do I completely restore stock Android?
Run the one-click restore flow (preview first) or select **Restore Stock** in the touch wizard:
```sh
python3 scripts/pad_install.py bootstrap --action restore --dry-run
python3 scripts/pad_install.py bootstrap --action restore
```
