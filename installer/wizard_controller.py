# SPDX-License-Identifier: BSD-2-Clause-Patent
"""平板触控安装控制器。前端只接收逐行 JSON，事务与 USB 共用磁盘保护。"""

import argparse
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from installer import baseline, f2fs_shrink, layout, macos_seed, tablet_setup
from installer.tablet_server import heartbeat

GIB = layout.GIB
HOST = Path("/run/installer-host")


WIFI_PAGE_SIZE = 6


def parse_scan(text, limit=8):
    """按信号取每个可显示 SSID 的最强接入点，保留名称中的空格；limit 默认为 8，向导扫描传 64 支持翻页浏览。"""
    found = {}
    for block in re.split(r"(?m)^BSS\s+", text)[1:]:
        name = re.search(r"(?m)^[ \t]*SSID: ?([^\r\n]*)", block)
        signal = re.search(r"(?m)^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm", block)
        if not name or not signal:
            continue
        raw = re.sub(rb"\\x([0-9a-fA-F]{2})", lambda m: bytes.fromhex(m[1].decode()), name[1].encode())
        try:
            ssid = raw.decode()
        except UnicodeDecodeError:
            continue
        if not 1 <= len(raw) <= 32 or not ssid.isprintable():
            continue
        strength = max(0, min(100, round(2 * (float(signal[1]) + 100))))
        secure = bool(re.search(r"(?m)^\s*(?:RSN:|WPA:|capability:.*\bPrivacy\b)", block))
        is_sae = bool(re.search(r"(?m)^\s*\*\s*Authentication suites:.*\bSAE\b", block))
        suites = re.findall(r"(?m)^\s*\*\s*Authentication suites:\s*(.+)$", block)
        if suites and not any(re.search(r"\b(?:PSK|SAE)\b", s) for s in suites):
            continue  # 不将企业认证、OWE 等不支持的网络显示为个人密码网络
        # A transition AP offers two choices. Do not borrow another BSSID's
        # security mode or signal merely because it advertises the same name.
        modes = ["wpa3-sae"] if is_sae else []
        if not is_sae or any(re.search(r"\bPSK\b", suite) for suite in suites):
            modes.append("wpa2-psk" if secure or suites else "open")
        for mode in modes:
            key = (ssid, mode)
            if key not in found or strength > found[key]["signal"]:
                found[key] = dict(ssid=ssid, signal=strength, secure=int(mode != "open"), security=mode)
    return sorted(found.values(), key=lambda item: -item["signal"])[:limit]


def check_proxy(value, dial=socket.create_connection):
    if not value:
        return ""
    url = value if "://" in value else "http://" + value
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or not parsed.hostname or not parsed.port or parsed.username is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("proxy_invalid")
    with dial((parsed.hostname, parsed.port), timeout=5):
        pass
    return url


def json_line(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def probe_device():
    info = tablet_setup.device_info()
    disk = tablet_setup.LocalDisk()
    raw = disk.read_gpt()
    try:
        table, pending = tablet_setup.read_layout_for_restore(disk, info, raw)
    except ValueError:
        _, table, record = tablet_setup.read_interrupted_install(disk, info, raw)
        info.update(layout="install_pending", install_receipt=record,
                    android_gib=table.userdata.size_bytes // GIB,
                    macos_gib=table.by_name("unixnu-data").size_bytes // GIB)
        return info
    info["restore_gpt_pending"] = bool(pending)
    u_part = table.userdata
    info.update(layout=layout.detect_layout(table), last_usable_lba=table.last_usable_lba,
                userdata_first_lba=u_part.first_lba, userdata_index=u_part.index)
    if info["layout"] == "installed_v2":
        if not pending:
            try:
                tablet_setup.verify_tablet_install(disk, info, table)
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyError, TypeError) as exc:
                info["install_unverified"] = str(exc)
        info.update(android_gib=u_part.size_bytes // GIB,
                    macos_gib=table.by_name("unixnu-data").size_bytes // GIB)
    return info


class WizardController:
    def __init__(self, output, *, device_info=probe_device, probe=f2fs_shrink.probe_f2fs_volume,
                 bounds=f2fs_shrink.compute_safe_android_bounds, runner=subprocess.run,
                 connect=tablet_setup.connect_wifi, proxy_check=check_proxy, execute=tablet_setup.setup_wifi,
                 reboot=None, host_marker=HOST, beat=heartbeat, clock=time.monotonic):
        self.output = output
        self.device_info, self.probe, self.bounds = device_info, probe, bounds
        self.runner, self.connect, self.proxy_check = runner, connect, proxy_check
        self.execute, self.reboot = execute, reboot or tablet_setup.TabletRuntime().reboot
        self.host_marker, self.beat, self.clock = Path(host_marker), beat, clock
        self.screen = None
        self.host_connected = False
        self.networks = []
        self.wifi_page = 0
        self.pure_macos = False
        self.ssid = self.proxy = ""
        self._connected_psk = None
        self._connected_sec = None
        self.account_user = macos_seed.DEFAULT_USER
        self.account_password = macos_seed.DEFAULT_PASSWORD
        self.auto_login = True
        self.language = macos_seed.DEFAULT_LANGUAGE
        self.time_zone = macos_seed.DEFAULT_TIMEZONE
        self._tz_explicit = False
        self.lock = threading.RLock()

    def show(self, screen, **fields):
        with self.lock:
            if self.screen == "host_usb" and screen != "host_usb":
                return
            if screen == "error":
                undo = tablet_setup.undo_directory()
                try:
                    tablet_setup.boot_slot.check_hold()
                    lock = tablet_setup.disk_lock_status()
                except (tablet_setup.boot_slot.BootSlotDamagedError, OSError):
                    lock = "boot_hold"
                fields.update(disk_lock=lock,
                              undo_dir=str(undo or ""), rollback_pending=int(undo is not None))
            self.screen = screen
            try:
                self.output.write(json_line(dict(screen=screen, **fields)))
                self.output.flush()
            except BrokenPipeError:
                # 前端意外退出不能打断已经确认的写盘和回读。
                if screen != "progress":
                    raise

    def check_host(self):
        with self.lock:
            # 已经开始写盘时由 TabletRuntime 持有事务锁，先完成或回滚再交接。
            if not self.host_connected and self.screen != "progress" and self.host_marker.exists():
                self.ssid = ""
                self._connected_psk = self._connected_sec = None
                self.host_connected = True
                tablet_setup._stop_wifi()
                self.show("host_usb", status="connected")
            return self.screen == "host_usb"

    def _is_pure_macos_installed(self, info=None):
        data = self.info if info is None else info
        if not isinstance(data, dict) or data.get("layout") != "installed_v2":
            return False
        if data.get("pure_macos_layout"):
            return True
        agib = data.get("android_gib")
        return isinstance(agib, int) and 0 < agib <= layout.MIN_PURE_MACOS_ANDROID_GIB

    def welcome(self):
        tablet_setup.boot_slot.check_restart(tablet_setup.RUN, allow_install_pending=True)
        self.info = info = self.device_info()
        self.kind = info["layout"]
        installed = self.kind == "installed_v2"
        pure_blank_ok = bool(
            self._is_pure_macos_installed(info)
            and info.get("ota_unknown_reason") == "metadata_blank"
            and not info.get("ota_snapshot_pending")
        )
        ota_blocked_welcome = bool(
            info.get("ota_snapshot_pending")
            or (info.get("ota_snapshot_unknown") and not (installed and info.get("ota_unknown_reason") == "metadata_blank"))
        )
        ota_blocks_maint = bool(info.get("ota_snapshot_unknown") and not pure_blank_ok)
        self.show("welcome", model=info["model"], ram_gb=info["ram_gib"],
                  disk_gb=round(info["total_sectors"] * layout.SECTOR / 10**9),
                  battery=info.get("battery_percent") or 0, charging=int(info["charging"]),
                  unlocked=int(info["unlocked"]), layout=self.kind,
                  slot=info.get("current_slot") or "",
                  ota_snapshot=int(ota_blocked_welcome),
                  can_upgrade=int(installed and not ota_blocks_maint
                                  and not info.get("restore_gpt_pending") and not info.get("install_unverified")),
                  can_reinstall=int(installed and not ota_blocks_maint
                                    and not info.get("restore_gpt_pending") and not info.get("install_unverified")),
                  install_unverified=int(bool(info.get("install_unverified"))),
                  can_restore=int(installed),
                  default_reboot_target="macos" if installed else "android")

    def _ota_blocked(self, *, allow_blank_restore: bool = False):
        if self.info.get("ota_snapshot_pending"):
            self.show("error", code="ota_snapshot", detail=baseline.OTA_SNAPSHOT_MESSAGE)
            return True
        if self.info.get("ota_snapshot_unknown"):
            if allow_blank_restore and self.info.get("ota_unknown_reason") == "metadata_blank":
                return False
            self.show("error", code="ota_snapshot", detail=baseline.OTA_UNKNOWN_MESSAGE)
            return True
        return False

    def storage(self):
        if self._ota_blocked():
            return
        sectors = self.info["total_sectors"]
        end = self.info.get("last_usable_lba", sectors - 6) + 1
        u_first = self.info.get("userdata_first_lba", layout.START)
        start = u_first + (-u_first % layout.ALIGN)
        self.capacity = ((end - start) * layout.SECTOR - sum(t[2] for t in layout.TAIL[:-1])) // GIB
        self.erase_limits = (layout.CFG["min_android_gib"], self.capacity - layout.CFG["min_data_gib"])
        self.locked = self.erase_selected = self.pure_macos = False
        self.used = 0
        try:
            volume = self.probe(tablet_setup.LABELS / "userdata")
            try:
                safe = self.bounds(sectors, volume, userdata_first_lba=u_first, last_usable_lba=end - 1)
            except TypeError:
                safe = self.bounds(sectors, volume)
            self.used = math.ceil(safe.used_bytes / GIB)
            maximum = min(self.erase_limits[1], safe.max_android_bytes // GIB)
            if not getattr(volume, "pre_shrunk_encrypted", False):
                padding = (start - u_first) * layout.SECTOR
                maximum = min(maximum, (volume.total_bytes - padding) // GIB)
            self.keep_limits = (max(self.erase_limits[0], math.ceil(safe.min_android_bytes / GIB)), maximum)
            self.android = math.ceil(safe.default_android_bytes / GIB)
        except (f2fs_shrink.F2fsMetadataLockedError, f2fs_shrink.F2fsInsufficientSpaceError):
            self.locked = True
            self.android = layout.default_android_gib(sectors * layout.SECTOR)
        self.keep = not self.locked
        self.update_storage({})

    def update_storage(self, event):
        pure = event.get("pure_macos", int(self.pure_macos))
        if pure not in (0, 1):
            raise ValueError("invalid_storage")
        keep = event.get("keep_android", int(self.keep))
        size = event.get("android_gib", self.android)
        if keep not in (0, 1) or type(size) is not int:
            raise ValueError("invalid_storage")
        if pure:
            keep = 0
            self.pure_macos = True
            self.erase_selected = True
            self.keep = False
            self.android = layout.MIN_PURE_MACOS_ANDROID_GIB
            self.macos = self.capacity - self.android
            if self.macos < layout.CFG["min_data_gib"]:
                raise ValueError("insufficient_space")
            if event.get("event") == "next_storage":
                self.scan()
                return
            self.show("storage", keep_android=0, pure_macos=1, f2fs_locked=int(self.locked),
                      erase_selected=1, android_gib=self.android, macos_gib=self.macos,
                      min_android_gib=layout.MIN_PURE_MACOS_ANDROID_GIB,
                      max_android_gib=self.erase_limits[1], used_android_gib=self.used)
            return
        self.pure_macos = False
        if keep and self.locked:
            raise f2fs_shrink.F2fsMetadataLockedError("f2fs_locked")
        # 容量加减也会发送 set_storage。仅模式按钮原样回传当前容量。
        if keep:
            self.erase_selected = False
        elif event.get("event") == "set_storage" and size == self.android and "keep_android" in event:
            self.erase_selected = True
        low, high = self.keep_limits if keep else self.erase_limits
        if low > high:
            raise ValueError("insufficient_space")
        self.keep = bool(keep)
        self.android = min(high, max(low, size))
        self.macos = self.capacity - self.android
        if event.get("event") == "next_storage":
            if not keep and not self.erase_selected:
                if self.locked:
                    raise f2fs_shrink.F2fsMetadataLockedError("select_erase")
                raise ValueError("select_erase")
            self.scan()
            return
        self.show("storage", keep_android=int(self.keep), pure_macos=0, f2fs_locked=int(self.locked),
                  erase_selected=int(self.erase_selected),
                  android_gib=self.android, macos_gib=self.macos, min_android_gib=low,
                  max_android_gib=high, used_android_gib=self.used)

    def network(self, status="idle"):
        total_pages = max(1, (len(self.networks) + WIFI_PAGE_SIZE - 1) // WIFI_PAGE_SIZE)
        self.wifi_page = max(0, min(self.wifi_page, total_pages - 1))
        start = self.wifi_page * WIFI_PAGE_SIZE
        page_nets = self.networks[start:start + WIFI_PAGE_SIZE]
        self.show("network", wifi_scanning=int(status == "scanning"), wifi_status=status,
                  wifi_connected=self.ssid, proxy=self.proxy, networks=page_nets,
                  wifi_page=self.wifi_page + 1, wifi_total_pages=total_pages)

    def scan(self):
        self.wifi_page = 0
        self.network("scanning")
        try:
            self.runner(["ip", "link", "set", "wlan0", "up"], check=True, capture_output=True, timeout=10)
            result = self.runner(["iw", "dev", "wlan0", "scan"], check=True, capture_output=True,
                                 encoding="utf-8", errors="replace", timeout=30)
            self.networks = parse_scan(result.stdout, limit=64)
        except (OSError, subprocess.SubprocessError):
            self.network("scan_failed")
            return
        self.network()

    def join(self, event):
        ssid = str(event.get("ssid") or "")
        raw_ssid = ssid.encode("utf-8")
        if not (1 <= len(raw_ssid) <= 32) or not ssid.isprintable():
            self.network("ssid_unavailable")
            return
        psk = event.get("psk") or None
        sec = event.get("security")
        matching = [net for net in self.networks if net["ssid"] == ssid]
        if not sec:
            if not psk and any(net["secure"] for net in matching):
                self.network("join_failed")
                return
            modes = {net.get("security") for net in matching if bool(net["secure"]) == bool(psk)}
            if len(modes) > 1:
                self.network("choose_security")
                return
            sec = next(iter(modes), None)
        try:
            # wifi_config 启用 scan_ssid=1，原生支持连接隐藏网络或未列在扫描前几名的 SSID。
            tablet_setup.wifi_config(ssid, psk, security=sec)
            if self.action in ("install", "reinstall"):
                macos_seed.format_wifi_profile(ssid, psk, security=sec)
        except ValueError:
            self.network("join_failed")
            return
        self.network("connecting")
        try:
            if sec == "wpa3-sae":
                self.connect(ssid, psk, security=sec)
            else:
                self.connect(ssid, psk)
            with self.lock:
                if self.check_host():
                    tablet_setup._stop_wifi()
                    return
                self.ssid = ssid
                self._connected_psk = psk
                self._connected_sec = sec
        except (OSError, ValueError, subprocess.SubprocessError):
            self.ssid = ""
            self._connected_psk = None
            self._connected_sec = None
            self.network("join_failed")
            return
        try:
            self.proxy = self.proxy_check(event.get("proxy", "").strip())
        except (OSError, ValueError):
            self.network("proxy_failed")
            return
        self.review()

    def review(self):
        local = self.action in ("restore", "recover-gpt")
        self.show("confirm", action=self.action, keep_android=int(self.keep),
                  pure_macos=int(self.pure_macos),
                  android_gib=self.android, macos_gib=self.macos, network_mode="local" if local else "wifi",
                  ssid="" if local else self.ssid, selected_ssid="" if local else self.ssid,
                  proxy="" if local else self.proxy,
                  account_user=self.account_user, account_password_set=int(bool(self.account_password)),
                  auto_login=int(self.auto_login), time_zone=self.time_zone)

    def set_account(self, event):
        lang = event.get("language") or event.get("lang") or self.language
        # 独立时区选择：用户显式选择时区后切换语言不再覆盖；未显式设置时保持兼容默认。
        if event.get("time_zone"):
            self._tz_explicit = True
            tz = event["time_zone"]
        elif self._tz_explicit:
            tz = self.time_zone
        else:
            tz = "UTC" if lang == "en" else macos_seed.DEFAULT_TIMEZONE
        settings = macos_seed.normalize_settings({
            "user": event.get("account_user", self.account_user),
            "password": event.get("account_password", self.account_password),
            "auto_login": event.get("auto_login", self.auto_login),
            "language": lang,
            "time_zone": tz,
        })
        self.account_user = settings["user"]
        self.account_password = settings["password"]
        self.auto_login = settings["auto_login"]
        self.language = settings["language"]
        self.time_zone = settings["time_zone"]

    def progress(self, step, done=0, total=0, *, resumed=0):
        # 预编译包和 IPSW 各按清单内的字节数加权，保留最后一段给写入和回读。
        now = self.clock()
        if step != self.step:
            self.started, self.step = now, step
        elif total and done < total and now - self.last_frame < 0.25:
            return
        self.last_frame = now
        weights = (0, 12, 18, 80, 94, 100) if self.action != "restore" else (0, 0, 0, 0, 10, 100)
        percent = weights[step]
        if total:
            percent += (min(99, weights[step + 1]) - percent) * min(total, done) // total
        resumed_clamped = max(0, min(done, int(resumed or 0)))
        effective_done = max(0, done - resumed_clamped) if resumed_clamped > 0 else done
        rate = effective_done / max(0.001, now - self.started)
        self.show("progress", action=self.action, percent=percent, step_index=min(step, 4),
                  eta_s=math.ceil(max(0, total - done) / rate) if rate else 0,
                  rate_mbps=round(rate / 10**6),
                  done_bytes=done, total_bytes=total, resumed_bytes=resumed_clamped)

    def apply(self):
        allow_blank = bool(
            getattr(self, "kind", None) == "installed_v2"
            and (self.action == "restore"
                 or (self.action in ("upgrade", "reinstall") and self._is_pure_macos_installed()))
        )
        if self._ota_blocked(allow_blank_restore=allow_blank):
            return
        if self.action == "recover-gpt":
            if self.kind != "install_pending":
                raise ValueError("没有待修复的新装 GPT")
            with self.lock:
                if self.check_host():
                    return
                self.show("progress", action=self.action, percent=10, step_index=4)
            tablet_setup.recover_install_gpt(self.info["install_receipt"])
            self.show("done", action=self.action)
            return
        params = dict(action=self.action, confirmed=True, serial=self.info["serial"],
                      version=(tablet_setup.ROOT / "VERSION").read_text().strip(),
                      keep_android_data=self.keep, erase_userdata=not self.keep, proxy=self.proxy)
        if self.action != "restore":
            params.update(wifi_ssid=self.ssid, wifi_psk=self._connected_psk or "",
                          wifi_security=self._connected_sec or "")
        if self.action in ("install", "reinstall"):
            params.update(account_user=self.account_user,
                          account_password=self.account_password, auto_login=self.auto_login,
                          language=self.language, time_zone=self.time_zone)
        if self.action == "install":
            if self.pure_macos:
                params["pure_macos"] = True
            else:
                params["android_gib"] = self.android
        with self.lock:
            if self.check_host():
                return
            self.step = -1
            self.progress(0)
        stop = threading.Event()

        def watch():
            while not stop.wait(10):
                self.beat()

        worker = threading.Thread(target=watch, daemon=True)
        worker.start()
        try:
            self.execute(params, connected=True, progress=self.progress)
        finally:
            stop.set()
            worker.join()
        self._connected_psk = None
        self.progress(5)
        self.show("done", action=self.action)

    def handle(self, event):
        if self.check_host():
            return
        if self.screen == "error":
            if tablet_setup.undo_directory():
                return
            try:
                tablet_setup.boot_slot.check_restart(tablet_setup.RUN)
            except (RuntimeError, OSError):
                return
        self.beat()
        name = event.get("event")
        try:
            if name == "ready" and self.screen is None:
                self.welcome()
            elif name == "use_host_usb":
                self.ssid = ""
                self._connected_psk = self._connected_sec = None
                tablet_setup._stop_wifi()
                self.show("host_usb", status="waiting")
            elif name == "select_action" and self.screen == "welcome":
                action = event["action"]
                if self.kind == "install_pending":
                    if action != "recover-gpt":
                        raise ValueError("新装分区表写入中断，需先确认并修复 GPT")
                    self.action = action
                    self.android, self.macos = self.info["android_gib"], self.info["macos_gib"]
                    self.keep = self.info["install_receipt"]["keep_android_data"]
                    self.review()
                    return
                self.action = action
                if self.info.get("install_unverified") and self.action != "restore":
                    raise ValueError("新装未核实，禁止升级。" + self.info["install_unverified"])
                if self.info.get("restore_gpt_pending") and self.action != "restore":
                    raise ValueError("检测到未完成的原厂 GPT 恢复，只能核实后继续恢复")
                if self.kind == "installed_legacy":
                    raise ValueError(
                        "检测到旧版三分区双系统布局（缺少 macos_nvram 启动守卫分区），请连接电脑备份数据并先恢复原厂布局后再重新安装"
                    )
                if self.action == "install" and self.kind == "stock":
                    self.storage()
                elif self.kind == "installed_v2" and self.action in ("upgrade", "reinstall", "restore"):
                    allow_blank = (
                        self.action == "restore"
                        or (self.action in ("upgrade", "reinstall") and self._is_pure_macos_installed())
                    )
                    if self._ota_blocked(allow_blank_restore=allow_blank):
                        return
                    self.android, self.macos = self.info["android_gib"], self.info["macos_gib"]
                    self.pure_macos = False
                    self.keep = self.action in ("upgrade", "reinstall")
                    if self.keep:
                        self.scan()
                    else:
                        self.review()
                else:
                    raise ValueError("invalid_layout")
            elif name in ("set_storage", "next_storage") and self.screen == "storage":
                self.update_storage(event)
            elif name == "scan_wifi" and self.screen == "network":
                self.scan()
            elif name == "wifi_page" and self.screen == "network":
                delta = event.get("delta", 0)
                if type(delta) is int and delta in (-1, 1):
                    self.wifi_page += delta
                self.network()
            elif name == "join_wifi" and self.screen == "network":
                self.join(event)
            elif name in ("set_account", "confirm") and self.screen == "confirm":
                if self.action in ("install", "reinstall"):
                    self.set_account(event)
                if name == "set_account":
                    self.review()
                else:
                    self.apply()
            elif name == "back":
                if self.screen == "confirm" and self.action not in ("restore", "recover-gpt"):
                    self.network()
                elif self.screen == "network" and self.action == "install":
                    self.update_storage({})
                else:
                    self.welcome()
            elif name == "reboot" and event.get("target") in ("android", "macos", "fastboot"):
                tablet_setup.boot_slot.check_restart(tablet_setup.RUN)
                self.reboot(event["target"])
        except f2fs_shrink.F2fsMetadataLockedError as exc:
            self.show("error", code="f2fs_locked", detail=str(exc)[:240])
        except Exception as exc:
            msg = str(exc)
            if "BLOCKED_OTA_UNKNOWN" in msg:
                code = "ota_snapshot_unknown"
            elif "BLOCKED_OTA_SNAPSHOT" in msg:
                code = "ota_snapshot"
            else:
                code = "runtime_error"
            try:
                tablet_setup.boot_slot.check_restart(tablet_setup.RUN)
            except (RuntimeError, OSError) as hold:
                code = "recovery_hold"
                msg = str(hold) + "。" + msg
                if (tablet_setup.RUN / tablet_setup.boot_slot.UNDO_DIR).is_dir():
                    msg = "USB export-undo   /run/caihong/upgrade-undo   " + msg
            self.show("error", code=code, detail=msg[:480])
        self.check_host()

    def run(self, stream):
        stop = threading.Event()

        def monitor():
            while not stop.wait(0.25):
                if self.check_host() and self.host_connected:
                    break

        watcher = threading.Thread(target=monitor, daemon=True)
        watcher.start()
        try:
            for line in getattr(stream, "buffer", stream):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped.decode("utf-8") if isinstance(stripped, bytes) else stripped)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                self.handle(payload)
        finally:
            stop.set()
            watcher.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ui")
    args = parser.parse_args()
    if not args.ui:
        # 独立保留协议描述符，子进程继承的标准输出只用于日志。
        with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as channel:
            os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
            WizardController(channel).run(sys.stdin)
        return
    with subprocess.Popen([args.ui], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          encoding="utf-8", bufsize=1) as ui:
        try:
            WizardController(ui.stdin).run(ui.stdout)
        finally:
            if ui.poll() is None:
                ui.terminate()


if __name__ == "__main__":
    main()
