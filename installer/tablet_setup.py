# SPDX-License-Identifier: BSD-2-Clause-Patent
"""OPD2404 内存安装器的本地事务和 Wi-Fi 下载入口。"""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from installer import apple_inputs, assemble, executor, layout, prebuilt
from installer.state import atomic_write, file_sha256, work_lock

RUN = Path("/run/caihong")
DISK = Path("/dev/sda")
LABELS = Path("/dev/disk/by-partlabel")
INPUT = Path("/mnt/caihong-input")
ROOT = Path(__file__).resolve().parents[1]
MIB = 1 << 20
ACTIONS = ("install", "upgrade", "restore")


def _run(*args):
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True).stdout.strip()


def kernel_option(key, cmdline=None):
    text = Path("/proc/cmdline").read_text() if cmdline is None else cmdline
    return next((item.split("=", 1)[1] for item in text.split() if item.startswith(key + "=")), None)


def wifi_config(ssid, psk=None):
    if not ssid or len(ssid.encode()) > 32:
        raise ValueError("需要有效的 Wi-Fi 名称")
    if not psk:
        auth = "key_mgmt=NONE"
    elif re.fullmatch("[0-9a-fA-F]{64}", psk):
        auth = "psk=" + psk
    elif 8 <= len(psk.encode()) <= 63:
        auth = "psk=" + hashlib.pbkdf2_hmac("sha1", psk.encode(), ssid.encode(), 4096, 32).hex()
    else:
        raise ValueError("Wi-Fi 密码长度无效")
    return f"network={{\n ssid={ssid.encode().hex()}\n scan_ssid=1\n {auth}\n}}\n".encode()


def connect_wifi(ssid, psk=None, *, runner=subprocess.run, interface="wlan0", directory=RUN):
    """WCN7850 由基础系统加载。SSID 和密钥不经过 shell 或进程参数。"""
    content = wifi_config(ssid, psk)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        config = Path(tmp.name)
        tmp.write(content)
    try:
        for command in (["ip", "link", "set", interface, "up"],
                        ["wpa_supplicant", "-B", "-D", "nl80211", "-i", interface, "-c", str(config)],
                        ["udhcpc", "-q", "-n", "-t", "15", "-i", interface]):
            runner(command, check=True, timeout=90)
    finally:
        config.unlink(missing_ok=True)


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def device_info():
    args = dict(item.split("=", 1) for item in _read(RUN / "abl-cmdline").split() if "=" in item)
    serial = args.get("androidboot.serialno") or args.get("oplusboot.serialno")
    slot = args.get("androidboot.slot_suffix", args.get("androidboot.slot", "")).lstrip("_")
    project = args.get("oplusboot.prjname", args.get("androidboot.project_name"))
    model = args.get("androidboot.model", "")
    if not model:
        dt = _read(Path("/proc/device-tree/model")).strip("\0")
        if project in layout.CFG["supported_project_ids"] or "OnePlus Pad Pro" in dt:
            model = "OPD2404"
        elif "OPD2403" in dt:
            model = "OPD2403"
    battery = Path("/sys/class/power_supply/battery")
    capacity = _read(battery / "capacity")
    disk = Path("/sys/class/block/sda")
    ram = re.search(r"MemTotal:\s+(\d+)", _read(Path("/proc/meminfo")))
    locked = args.get("androidboot.flash.locked")
    return dict(serial=serial, model=model, current_slot=slot, soc="SM8650",
                unlocked=(locked == "0" if locked is not None else
                          args.get("androidboot.vbmeta.device_state") == "unlocked"),
                battery_percent=int(capacity) if capacity.isdecimal() else None,
                charging=_read(battery / "status") in ("Charging", "Full"),
                sector_size=int(_read(disk / "queue/logical_block_size") or 0),
                total_sectors=int(_read(disk / "size") or 0) * 512 // layout.SECTOR,
                ram_gib=next((n for n in (8, 12, 16, 24)
                              if ram and n - 2 < int(ram[1]) / MIB <= n), 0))


def checked_layout(info, table, action, data_gib=None):
    executor._preflight(info)
    if action not in ACTIONS:
        raise ValueError("未知操作")
    if data_gib is not None and (action != "install" or type(data_gib) is not int
                                 or data_gib < layout.CFG["min_data_gib"]):
        raise ValueError("首次安装的 Data 分区至少需要 32 GiB")
    kind = layout.detect_layout(table)
    if action == "install":
        if kind != "stock":
            raise ValueError("首次安装需要原厂布局")
        # 分区规划器接受整 GiB 总预算，预留启动、计数和根分区。
        extra = sum(item[2] for item in layout.TAIL[:-1])
        total = data_gib + (extra + layout.GIB - 1) // layout.GIB if data_gib else None
        return layout.plan_layout(table, macos_gib=total).gpt
    if kind != "installed_v2":
        raise ValueError("需要已安装的双系统布局")
    return table


class LocalDisk:
    """适配已有事务的块设备接口，只允许校验过的标签和 GPT 范围。"""
    def query(self):
        return device_info()

    def require_recovery(self):
        if not DISK.is_block_device() or not (RUN / "abl-cmdline").is_file():
            raise RuntimeError("需要平板内存安装环境")
        for entry in Path("/sys/class/block").glob("sd*"):
            if any((entry / "holders").iterdir()):
                raise RuntimeError(f"设备正在使用 {entry.name}")
            dev = _read(entry / "dev")
            if any(row.split()[2] == dev for row in Path("/proc/self/mountinfo").read_text().splitlines()):
                raise RuntimeError(f"设备已挂载 {entry.name}")

    def read_gpt(self):
        with DISK.open("rb") as stream:
            stream.seek(layout.SECTOR)
            first, last = layout.region_sizes(stream.read(layout.SECTOR))
            stream.seek(0)
            primary = stream.read(first * layout.SECTOR)
            stream.seek(-last * layout.SECTOR, os.SEEK_END)
            return primary, stream.read(last * layout.SECTOR)

    def write_gpt(self, primary, backup):
        with DISK.open("r+b") as stream:
            for offset, whence, data in ((-len(backup), os.SEEK_END, backup), (0, os.SEEK_SET, primary)):
                stream.seek(offset, whence)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())

    def refresh(self, table):
        _run("blockdev", "--rereadpt", DISK)
        for index, part in table.partitions.items():
            if index < layout.USER:
                continue
            node = Path(f"/dev/sda{index}")
            for _ in range(50):
                if node.is_block_device():
                    break
                time.sleep(0.1)
            base = Path("/sys/class/block") / node.name
            if (not node.is_block_device() or int(_read(base / "start")) * 512 != part.first_lba * layout.SECTOR
                    or int(_read(base / "size")) * 512 != part.size_bytes
                    or "PARTNAME=" + part.name not in _read(base / "uevent").splitlines()):
                raise ValueError("分区刷新失败")
            link = LABELS / part.name
            link.unlink(missing_ok=True)
            link.symlink_to(node)

    def node(self, name):
        if name not in (*executor.TRIPLET, "userdata", "metadata", "unixnu-boot", "macos_nvram"):
            raise ValueError("禁止访问该分区")
        node = (LABELS / name).resolve(strict=True)
        entry = Path("/sys/class/block") / node.name / "uevent"
        if (not node.is_block_device() or not re.fullmatch("sd[a-z][0-9]+", node.name)
                or "PARTNAME=" + name not in _read(entry).splitlines()):
            raise ValueError(f"分区标签不符 {name}")
        return node

    def partition_size(self, name):
        return int(_run("blockdev", "--getsize64", self.node(name)))

    def read_partition(self, name):
        if self.partition_size(name) > 256 * MIB:
            raise ValueError("启动分区容量异常")
        return self.node(name).read_bytes()

    def dump_esp(self, path):
        if self.partition_size("unixnu-boot") != layout.GIB:
            raise ValueError("启动分区容量异常")
        shutil.copyfile(self.node("unixnu-boot"), path)

    def write_partition(self, name, path):
        if name in ("metadata", "userdata"):
            raise ValueError("禁止写入用户分区")
        with path.open("rb") as source, self.node(name).open("r+b") as dest:
            shutil.copyfileobj(source, dest, 4 * MIB)
            dest.flush()
            os.fsync(dest.fileno())

    def digest(self, name, size):
        digest = hashlib.sha256()
        with self.node(name).open("rb") as source:
            while size:
                data = source.read(min(size, 4 * MIB))
                if not data:
                    raise ValueError("分区回读不完整")
                size -= len(data)
                digest.update(data)
        return digest.hexdigest()

    def erase(self, name):
        if name not in ("metadata", "userdata"):
            raise ValueError("禁止清除该分区")
        _run("blkdiscard", self.node(name))


@contextmanager
def _loop(part):
    """只暴露目标 GPT 中的单一窗口，即使分区表尚未提交。"""
    dev = _run("losetup", "--find", "--show", "--offset", str(part.first_lba * layout.SECTOR),
               "--sizelimit", str(part.size_bytes), DISK)
    try:
        if int(_run("blockdev", "--getsize64", dev)) != part.size_bytes:
            raise ValueError("窗口容量错误")
        yield Path(dev)
    finally:
        _run("losetup", "-d", dev)


def _stage_partition(part, source, digest):
    if (part.name not in ("unixnu-boot", "macos_nvram") or source.stat().st_size != part.size_bytes
            or file_sha256(source) != digest):
        raise ValueError("暂存分区或镜像校验失败")
    with _loop(part) as device:
        with source.open("rb") as stream, device.open("r+b") as dest:
            shutil.copyfileobj(stream, dest, 4 * MIB)
            dest.flush()
            os.fsync(dest.fileno())
        if file_sha256(device) != digest:
            raise ValueError(f"{part.name} 回读校验失败")


def _commit_boot(disk, boot, digest, stock, stock_digest):
    if file_sha256(stock) != stock_digest:
        raise ValueError("原厂启动备份已改变")
    try:
        executor._write(disk, "boot_a", boot, digest)
    except Exception:
        executor._write(disk, "boot_a", stock, stock_digest)
        raise


def _seed(plan, target):
    from scripts import make_pad_data_linux as seed
    _run("mkapfs", "-L", "Data", "-u", str(uuid.uuid4()), target)
    with tempfile.TemporaryDirectory(dir=RUN) as tmp:
        mount = Path(tmp) / "data"
        mount.mkdir()
        with seed.mounted(plan.inputs["OS"], Path(tmp) / "os") as system:
            _run("mount", "-t", "apfs", "-o", "readwrite,cknodes", target, mount)
            try:
                seed.copy_tree(system / seed.project.TEMPLATE, mount)
                seed.apply_links(mount)
            finally:
                _run("umount", mount)
    _run("apfsck", target)


def fetch_apple(ipsw, directory, action, proxy=None, *, host=False):
    """主机缓存原始成员。平板联网时直接向磁盘文件流式解密。"""
    files = {}
    with apple_inputs.IpswFetcher(ipsw, cache_dir=directory, proxy=proxy) as fetcher:
        for component in assemble.BOOT_INPUTS:
            source = fetcher.extract_member(component)
            files[component] = source
        if action == "install":
            for name in apple_inputs.ROOT_COMPONENTS:
                digest = layout.BOARD["root"][name.lower() + "_image_sha256"]
                dest = name + ".raw.dmg"
                if not host:
                    files[dest] = fetcher.extract_to_file_or_window(
                        name, directory / dest, expected_sha256=digest)
                elif fetcher.member(name).lower().endswith(".aea"):
                    source = fetcher.extract_member(name)
                    key = directory / (name + ".pem")
                    subprocess.run([sys.executable, ROOT / "tools/apple_aea.py", "fetch-key",
                                    source, "-o", key], env=apple_inputs._proxy_env(proxy), check=True)
                    files[name + ".aea"] = source
                    files[key.name] = key
                else:
                    files[dest] = fetcher.extract_member(name, expected_sha256=digest)
    return files


def _prepare_roots(cache):
    for name in apple_inputs.ROOT_COMPONENTS:
        digest = layout.BOARD["root"][name.lower() + "_image_sha256"]
        archive = cache / (name + ".aea")
        output = cache / (name + ".raw.dmg")
        if archive.exists():
            key = cache / (name + ".pem")
            subprocess.run([sys.executable, ROOT / "tools/apple_aea.py", "decrypt", archive,
                            "--key-file", key, "--expected-sha256", digest, "-o", output], check=True)
            key.unlink()
            archive.unlink()
        if file_sha256(output) != digest:
            raise ValueError(f"{name} 明文摘要错误")


def _policies(stage, cache):
    # 使用与预构建内核信任锚配套的已签名头和外部哈希表。
    source = stage / "boot/root-policies.bin"
    if not source.exists():
        source = ROOT / "root-policies.bin"
    if not source.is_file():
        raise ValueError("缺少与内核配套的 root-policies.bin")
    with source.open("rb") as stream:
        header = stream.read(32)
    if header[:8] != b"VROOTB01" or int.from_bytes(header[24:32], "little") != source.stat().st_size:
        raise ValueError("根策略头无效")
    tables = [source.parent / (name + ".vroot") for name in apple_inputs.ROOT_COMPONENTS]
    if any(p.is_file() for p in tables) and not all(p.is_file() for p in tables):
        raise ValueError("根策略哈希表不完整")
    shutil.copyfile(source, cache / source.name)
    for name in apple_inputs.ROOT_COMPONENTS:
        table = source.parent / (name + ".vroot")
        if table.is_file():
            shutil.copyfile(table, cache / table.name)


class TabletRuntime:
    def __init__(self):
        self.disk = LocalDisk()
        self.session = None
        self.writable = False
        self.assembled = False

    def info(self):
        info = self.disk.query()
        info["setup_status"] = _read(RUN / "setup-status")
        return info

    def close(self):
        if self.session is not None:
            try:
                self.windows.close()
            finally:
                try:
                    if self.writable:
                        os.sync()
                        _run("blockdev", "--setro", DISK)
                        self.writable = False
                finally:
                    self.session.close()
                    self.session = None
                    self.assembled = False

    def reboot(self, mode):
        with work_lock(RUN):
            os.sync()
            if mode == "fastboot":
                _run("reboot-bootloader")
            else:
                _run("reboot", "-f")

    def _begin(self, params):
        if self.session is not None or params.get("confirmed") is not True:
            raise ValueError("需要明确确认安装事务")
        action = params["action"]
        if action in ("install", "restore") and params.get("erase_userdata") is not True:
            raise ValueError("需要确认清空数据")
        self.session = ExitStack()
        self.windows = ExitStack()
        self.session.enter_context(work_lock(RUN))
        self.work = Path(self.session.enter_context(tempfile.TemporaryDirectory(dir=RUN)))
        self.backup = self.work / "backup"
        self.backup.mkdir()
        self.action = action
        self.params = params.copy()
        self.disk.require_recovery()
        self.device = self.info()
        if params.get("serial") != self.device["serial"]:
            raise ValueError("平板序列号不匹配")
        self.before = executor._parse(self.device, self.disk.read_gpt())
        self.after = checked_layout(self.device, self.before, action, params.get("data_gib"))
        if _run("blockdev", "--getro", DISK) != "1":
            raise ValueError("安装前磁盘必须只读")
        if action == "install":
            executor._backup(self.disk, self.backup, self.device, self.before, None)
            executor._verify_backup(self.disk, self.backup, self.device, self.before)
            self.disk.node("metadata")
        else:
            self.disk.dump_esp(self.work / "boot.fat")
            for name in (*executor.GPT_FILES, *executor.BOOT_FILES, "manifest.json"):
                _run("mcopy", "-i", self.work / "boot.fat", "::/EFI/CAIHONG/backup/" + name, self.backup)
            executor._verify_backup(self.disk, self.backup, self.device, self.before)
        self.release = self.work / "release"
        self.cache = self.work / "apple"
        self.release.mkdir(parents=True)
        self.cache.mkdir()

    def _unlock(self):
        current = self.info()
        executor._preflight(current)
        if current["serial"] != self.device["serial"]:
            raise ValueError("平板序列号已改变")
        if self.disk.read_gpt() != executor._raw(self.before):
            raise ValueError("磁盘布局已改变")
        if not self.writable:
            _run("blockdev", "--setrw", DISK)
            self.writable = True

    def prepare_storage(self):
        """收到第一份大镜像前验证发布包，避免因缺少安装依赖提前清空数据。"""
        if self.action != "install" or self.cache.parent == INPUT:
            return
        manifest = prebuilt.verify_release_dir(self.release)
        if (manifest["version"] != self.params["version"]
                or not {"boot", "kernel", "userland"} <= manifest["archives"].keys()):
            raise ValueError("发布包不完整或版本不符")
        for tool in ("mkfs.ext4", "losetup", "mount", "umount", "mkapfs", "apfsck", "mkfs.fat",
                     "mcopy", "mmd", "mdir", "blkdiscard"):
            if not shutil.which(tool):
                raise ValueError(f"基础系统缺少 {tool}")
        core = ROOT / "sources/UniXNU"
        for item in ("scripts/make-macos-data-seed.py", "kits/XnuPrelink/fileset_segmented.py"):
            if not (core / item).is_file():
                raise ValueError(f"基础系统缺少 {item}")
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            stage = Path(tmp)
            prebuilt.extract_archive(self.release / manifest["archives"]["boot"]["filename"],
                                     stage / "boot", kind="boot")
            for name in ("stage0.bin", "uefi.bin", "unixnu.toml", "kernel.macho.adt", "identity-offsets.json"):
                if not (stage / "boot" / name).is_file():
                    raise ValueError(f"启动包缺少 {name}")
            _policies(stage, self.cache)
        self.disk.require_recovery()
        self._unlock()
        # 清空模式下用未来 Android 数据区做临时文件系统。始终与根和 Data 分开。
        scratch = self.windows.enter_context(_loop(self.after.partitions[14]))
        _run("mkfs.ext4", "-F", "-q", "-m", "0", scratch)
        INPUT.mkdir(parents=True, exist_ok=True)
        _run("mount", "-t", "ext4", "-o", "nodev,nosuid", scratch, INPUT)
        self.windows.callback(_run, "umount", INPUT)
        apple_inputs._guard_target(INPUT)
        self.cache = shutil.copytree(self.cache, INPUT / "apple")

    def upload_path(self, name, offset, size):
        if not self.session or self.assembled or self.action == "restore":
            raise ValueError("当前事务未开放上传")
        release = (prebuilt.MANIFEST_NAME, prebuilt.SUMS_NAME, prebuilt.INSTALLER_NAME,
                   *prebuilt.ARCHIVE_NAMES.values())
        if name in ("release/" + n for n in release) and offset is None and not self.writable:
            return self.work / name
        if name in ("apple/" + n for n in assemble.BOOT_INPUTS) and offset is None:
            return self.cache / Path(name).name
        if self.action == "install" and name.startswith("apple/"):
            for component in apple_inputs.ROOT_COMPONENTS:
                if name == f"apple/{component}.pem" and offset is None:
                    return self.cache / Path(name).name
                if name in (f"apple/{component}.raw.dmg", f"apple/{component}.aea"):
                    if offset is None or offset < 0 or size <= 0 or offset + size > layout.CFG["root_gib"] << 30:
                        raise ValueError("根窗口范围无效")
                    self.prepare_storage()
                    path = self.cache / Path(name).name
                    apple_inputs._guard_target(path)
                    with path.open("a+b") as stream:
                        if stream.tell() < offset + size:
                            stream.truncate(offset + size)
                    return path
        raise ValueError("上传目标不在本次安装计划内")

    def _assemble(self):
        if self.action == "restore":
            raise ValueError("恢复无需组装")
        install = self.action == "install"
        devices = {}
        if install:
            if not self.writable or self.cache.parent != INPUT:
                raise ValueError("尚未接收根镜像")
            _prepare_roots(self.cache)
            devices["root_device"] = self.windows.enter_context(_loop(self.after.partitions[17]))
            devices["data_device"] = self.windows.enter_context(_loop(self.after.partitions[18]))
        plan = assemble.plan_assembly(self.release, self.cache, self.work, mode=self.action,
                                      serial=self.device["serial"], firmware_dir=self.backup, **devices)
        if plan.manifest["version"] != self.params["version"]:
            raise ValueError("发布版本不匹配")
        with ExitStack() as stack:
            local = assemble._LocalRunner(plan, stack)

            def step(name, current):
                if name == "seed_data_volume":
                    _seed(current, current.data_device)
                else:
                    local(name, current)

            assemble.run_assembly(plan, runner=step)
            local.publish()
        boot = self.work / "boot_a.img"
        if executor._stock(boot.read_bytes()) != (self.backup / "boot_a.img").read_bytes():
            raise ValueError("启动镜像与原厂备份不符")
        esp = self.work / "boot.fat"
        for directory in ("::/EFI/CAIHONG", "::/EFI/CAIHONG/backup"):
            if subprocess.run(["mdir", "-i", esp, directory], capture_output=True).returncode:
                _run("mmd", "-i", esp, directory)
        for item in self.backup.iterdir():
            _run("mcopy", "-o", "-i", esp, item, "::/EFI/CAIHONG/backup/")
        self.hashes = {p.name: file_sha256(p) for p in (boot, esp)}
        self.assembled = True

    def _apply(self):
        if self.action != "restore" and not self.assembled:
            raise ValueError("请先完成组装")
        self.windows.close()
        self.disk.require_recovery()
        self._unlock()
        opts = dict(execute=True, work=self.work / "transaction", backup=self.backup, erase_userdata=True)
        if self.action == "restore":
            executor.cmd_restore_android(self.disk, opts)
            return
        esp = self.work / "boot.fat"
        boot = self.work / "boot_a.img"
        if any(file_sha256(p) != self.hashes[p.name] for p in (esp, boot)):
            raise ValueError("待提交的启动镜像发生变化")
        if self.action == "upgrade":
            executor.cmd_update(self.disk, dict(opts, esp_image=esp, boot_image=boot))
            return
        tx = executor._Transaction(self.disk, opts, "install", opts["work"])
        tx.start(self.after, self.backup, self.hashes)
        _, original = executor._verify_backup(self.disk, self.backup, self.device, self.before)
        guard = self.work / "guard.img"
        atomic_write(guard, bytes(self.after.partitions[16].size_bytes))
        # 先把含完整原厂备份的启动卷落到目标范围，再发布指向该范围的 GPT。
        tx.step("write_boot_esp", lambda: _stage_partition(self.after.partitions[15], esp,
                                                          self.hashes[esp.name]))
        tx.step("init_nvram", lambda: _stage_partition(self.after.partitions[16], guard,
                                                       file_sha256(guard)))
        tx.partition(self.after)
        for name in ("userdata", "metadata"):
            tx.step("erase_" + name, lambda: self.disk.erase(name))
        executor._preflight(self.info())
        if self.disk.read_gpt() != executor._raw(self.after):
            raise ValueError("提交启动镜像前 GPT 发生变化")
        tx.step("commit_boot_a", lambda: _commit_boot(self.disk, boot, self.hashes[boot.name],
                                                     self.backup / "boot_a.img", original["boot_a.img"]))
        tx.finish()

    def execute(self, verb, params):
        try:
            if verb == "lock-disk":
                self.close()
            elif verb == "unlock-disk":
                self._begin(params)
            elif verb == "wifi-setup" and not self.session:
                if (params.get("action") not in ACTIONS or params.get("confirmed") is not True
                        or params.get("serial") != self.info()["serial"]):
                    raise ValueError("未确认本机安装请求")
                wifi_config(params.get("wifi_ssid"), params.get("wifi_psk"))
                if _read(RUN / "setup-status") == "running":
                    raise RuntimeError("平板正在安装")
                # 内核参数启动的协调器等待 USB 交接。其余情况启动独立进程。
                if (RUN / "waiting").exists():
                    atomic_write(RUN / "setup.json", json.dumps(params).encode())
                    return {"started": True}
                with (RUN / "setup.log").open("ab") as log:
                    child = subprocess.Popen([sys.executable, __file__, "--stdin"], stdin=subprocess.PIPE,
                                             stdout=log, stderr=log, start_new_session=True)
                    child.stdin.write(json.dumps(params).encode())
                    child.stdin.close()
                return {"started": True}
            elif not self.session or params != self.params:
                raise ValueError("事务参数不匹配")
            elif verb == "run-assemble" and not self.assembled:
                self._assemble()
            elif verb == "run-apply":
                self._apply()
                self.close()
            else:
                raise ValueError("事务步骤无效")
            return {"ok": True}
        except BaseException:
            self.close()
            raise


def setup_wifi(params, *, runtime=None, runner=subprocess.run):
    runtime = runtime or TabletRuntime()
    proxy = params.get("proxy") or kernel_option("pad.http_proxy")
    action = params["action"]
    if action != "restore":
        connect_wifi(params.get("wifi_ssid"), params.get("wifi_psk"), runner=runner)
    try:
        runtime.execute("unlock-disk", params)
        if action != "restore":
            prebuilt.download_release(runtime.release, version=params["version"],
                                      release_base=params.get("release_base", prebuilt.DEFAULT_RELEASE_BASE),
                                      proxy=proxy)
            runtime.prepare_storage()
            fetch_apple(params.get("ipsw"), runtime.cache, action, proxy)
            runtime.execute("run-assemble", params)
        runtime.execute("run-apply", params)
    finally:
        runtime.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdin", action="store_true")
    parser.add_argument("--proxy")
    parser.add_argument("--wifi-ssid")
    parser.add_argument("--wifi-psk")
    parser.add_argument("--config", type=Path, default=RUN / "setup.json")
    args = parser.parse_args()
    if args.stdin:
        params = json.load(sys.stdin)
    elif args.config.is_file():
        params = json.loads(args.config.read_bytes())
    elif args.wifi_ssid or kernel_option("pad.wifi_ssid"):
        params = dict(action=kernel_option("pad.action") or "install",
                      confirmed=kernel_option("pad.apply") == "1",
                      erase_userdata=kernel_option("pad.erase_userdata") == "1",
                      wifi_ssid=kernel_option("pad.wifi_ssid"))
    else:
        marker = RUN / "waiting"
        marker.touch()
        try:
            while not args.config.is_file():
                time.sleep(0.25)
            params = json.loads(args.config.read_bytes())
            args.config.unlink()
        finally:
            marker.unlink(missing_ok=True)
    for key in ("proxy", "wifi_ssid", "wifi_psk"):
        if getattr(args, key):
            params[key] = getattr(args, key)
    params.setdefault("version", (ROOT / "VERSION").read_text().strip())
    params.setdefault("serial", device_info()["serial"])
    from installer.tablet_server import heartbeat
    done = threading.Event()

    def watch():
        while not done.wait(10):
            heartbeat()

    threading.Thread(target=watch, daemon=True).start()
    atomic_write(RUN / "setup-status", b"running\n")
    try:
        setup_wifi(params)
        atomic_write(RUN / "setup-status", b"complete\n")
    except Exception:
        atomic_write(RUN / "setup-status", b"failed\n")
        raise
    finally:
        done.set()


if __name__ == "__main__":
    main()
