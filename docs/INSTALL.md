<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
# 安装、降级准备、多系统切换与恢复

本指南说明如何在一加平板 Pro（`OPD2404`，海外同板 `OPD2403` 实验性识别）上完成环境预检、原厂固件基线对齐与安全降级、双系统安装、保留数据无损升级、系统切换以及防变砖恢复。

> **风险提示**：解锁 Bootloader、跨大版本降级、手动选择清空模式安装以及一键恢复原厂 Android 都会清空个人数据；首次双系统安装默认启用**保留原有 Android 数据的 F2FS 无损缩容**，但在调整分区表与底层引导前仍请务必将重要数据备份到电脑或云端。

---

## 一、设备与环境要求

### 平板条件

| 项目 | 要求 |
| --- | --- |
| 机型 | 一加平板 Pro 国行版（`OPD2404` / 骁龙 8 Gen 3）已实机验证；海外同板 OnePlus Pad 2（`OPD2403`）已接入型号识别，尚未经维护者实机验证 |
| 内存 | **12 GB 或 16 GB**（8 GB 内存机型在原生 16 KiB 页与桌面图形常驻下余量不足，安装器会拒绝写入） |
| 存储 | **256 GB 或 512 GB** UFS 4.0（要求总可用空间不低于 200 GiB） |
| Bootloader | 已解锁（`fastboot getvar unlocked` 显示 `yes`） |
| 活动槽位 | 自动识别并跟随当前活动槽位（**A 槽或 B 槽均可**，且要求无未合并完成的系统 OTA 动态快照） |
| 原厂系统基线 | 推荐使用 **ColorOS 16（Android 16，GKI v4 引导镜像）**，兼容 ColorOS 15（Android 15） |
| 电量 | 未接充电器时电量不低于 **30%**；连接充电器时不低于 **15%** |

当前完整实机验证范围为 OPD2404 国行 16 GB + 512 GB。OPD2403 和其他容量组合仍需单独验证。共用 OPD2404 的 ADT 与 SMBIOS 平台标识，明确报告的项目号必须匹配板级支持表。当前面板曲线对应 CSOT NT36532，音频使用六路 AW882xx 拓扑，前后摄像头仅识别 0xd154 和 0xc658。其他批次的面板曲线、扬声器校准和摄像头模组尚未验证。不要用其他项目的触控固件或未经验证的校准值替换。

### 主机条件

- **Windows 免 Linux 装机（推荐）**：Windows 10 / 11 + Python 3.11+（电脑审查与解压完整发布包需要 `cryptography` 与 `zstandard`，可执行 `python -m pip install cryptography zstandard`；Python 3.14+ 或已安装 `zstd` 命令时仅需 `cryptography`）+ Google Platform-Tools（`adb.exe`、`fastboot.exe`，可加入系统 `PATH` 或直接解压到仓库 `.cache\platform-tools\`）。无需安装 Linux、WSL2 或第三方串口驱动（Windows 10 / 11 内置 `usbser.sys` 原生识别平板内存安装器 USB 串口）。
- **macOS / Linux 主机**：Python 3.11+ 与 `adb` / `fastboot`（仅从源码自行交叉编译内核或本地修改 FAT32 镜像时需要 Linux 与 `mtools`）。
- 一根稳定的 USB-C 数据线，直接连接主机原生 USB 口，避免经由不稳定扩展坞刷写。

---

## 二、原厂系统基线、解锁与安全降级路线

不同出厂批次或升级历史的一加平板 Pro 可能处于不同 ColorOS 版本和槽位。开始装机前，先连接电脑运行一次只读体检：

```sh
python3 scripts/pad_install.py inspect
```

### 1. 解锁 Bootloader

- **ColorOS 14.1 / 15 早期未受限版本**：在“设置 → 关于本机 → 版本信息”连续点击版本号开启开发者选项，打开“OEM 解锁”与“USB 调试”，连接电脑执行 `adb reboot bootloader`，进入 Fastboot 后运行 `fastboot flashing unlock`，在平板屏幕上用音量键选定解锁并按电源键确认。
- **ColorOS 16 及后续受限版本**：若直接 `fastboot flashing unlock` 被拒绝，需先通过一加官方“深度测试”应用提交解锁申请；审核通过后，在应用内点击进入 Fastboot，再执行 `fastboot flashing unlock`。

### 2. A/B 活动槽自动跟随与 OTA 快照安全检查

安装器已支持**自动识别并跟随平板当前的活动槽位（A 槽或 B 槽均可）**：

- 处于 **A 槽** 时，自动备份原厂 `init_boot_a`、`vendor_boot_a`、`boot_a` 并挂接 `boot_a`；处于 **B 槽** 时，自动备份 `init_boot_b`、`vendor_boot_b`、`boot_b` 并挂接 `boot_b`，并在备份清单中绑定原安装槽位。后续无损升级与一键恢复原厂 Android 均会核对并严格作用于原绑定槽位，防止跨槽混写；
- **严禁在装机前后执行 `fastboot --set-active=a/b` 强行切槽**：该命令不会同步切换动态分区与校验分区；
- **未合并 OTA 快照安全拦截**：如果平板刚完成一次 Android OTA 更新切到新槽位、后台动态分区快照尚未合并完成，安装器会直接只读拦截并提示先正常开机进入 Android 桌面等待合并完成再操作。

### 3. 高版本受限系统的三级安全降级路线（防 ARB 熔断）

高通骁龙 8 Gen 3 平台启用了硬件级防回滚机制（Anti-Rollback，ARB）。如果盲目用旧版 ColorOS 14.1 底包强刷已经升级到高安全补丁版本的平板，可能因底层回滚计数不匹配触发高通硬件锁死。请严格按以下优先级操作：

1. **首选：使用官方降级助手或机型专用降级全量包**
   - 无论 Bootloader 是否解锁，优先通过一加官方 ColorOS 升级/降级助手，或在开发者选项开启后使用官方发布的 `OPD2404` 专用降级全量包回退到 **ColorOS 16 稳定版**。官方降级包经过同代或递增防回滚签名，不会触发 ARB 熔断。
2. **次选（仅限已解锁 BL）：先运行防回滚预检，再通过 Fastboot / Fastbootd 平刷对齐**
   - 下载对应机型官方全量包并解包出镜像目录（或直接指定 `payload.bin`），先执行只读预检：
     ```sh
     python3 scripts/pad_install.py baseline-check --ota /path/to/coloros-package-or-payload.bin
     ```
   - 预检会解析包内引导头、安全补丁日期与 AVB 回滚索引，并与连机平板实时比对：
     - 返回 `READY` 时才允许继续按标准 `bootloader fastboot` 与 `fastbootd` 顺序刷入当前活动槽；
     - 返回 `BLOCKED_ARB_RISK` 时存在跨回滚索引降级风险，**必须停止线刷**，改回第 1 条官方降级包方案。
   - **单机校准分区保护红线**：任何手动或脚本线刷都**严禁擦写** `persist`、`modemst1`、`modemst2`、`fsg`、`fsc`、`oplusstanvbk`、`oplusreserve*`、`cdt`、`ddr`、`secdata`、`frp`、`devinfo` 等单机射频与传感器校准分区。
3. **底层引导保护铁律**
   - 本项目全程只读提取底层固件，**绝不修改 `xbl`、`abl`、`tz`、`hyp`、`aop`、`devcfg`、`uefi`**；
   - **严禁执行 `fastboot erase boot_a`**：原厂 ABL 在 `boot_a` 缺失 AVB 尾部时会拒绝 `fastboot boot` 临时引导。只要遵守以上两条，平板在任何状态下长按 **电源键 + 音量下键约 10 秒** 均可直接进入 `bootloader fastboot`。

### 4. 双系统装好后关闭 Android 自动更新

装好双系统后，请在 ColorOS 系统的软件更新设置中关闭“自动下载”和“夜间自动安装”。系统 OTA 会改写 A/B 动态分区并可能覆盖 `boot_a`，导致双系统引导失效。

---

## 三、Windows 免 Linux 一键引导（平板内存自动修补）

Windows 电脑无需安装 Linux 或配置 APFS 驱动，即可通过 [install-windows.bat](../install-windows.bat) 与 [scripts/win_install.ps1](../scripts/win_install.ps1) 完成首次安装、无损升级或恢复原厂 Android。

### 1. 工作原理与合规说明

1. **零 Apple 文件分发**：仓库与预编译发布包只包含开源的板级引导、未预链接原生 16 KiB 内核与开源驱动组件，通过 [scripts/pad_prebuilt.py](../scripts/pad_prebuilt.py) 强制拦截任何 Apple 文件、已链接内核集合或单机私有配置。
2. **按需拉取苹果官方原版系统**：安装器通过 HTTP Range 仅从苹果官方 CDN 拉取 `UniversalMac_27.3_26C62_Restore.ipsw` 中实际需要的成员并校验 `SHA-256`，无需手动下载完整 16 GB 压缩包（也支持通过 `-Ipsw` 指定本地已有 `.ipsw` 文件）。
3. **平板内存环境本机组装**：电脑经 `fastboot boot installer.img` 将精简 ARM64 Linux 内存安装器纯内存启动到平板（未确认写入前磁盘始终处于只读锁定状态），所有内核预链接、单机序列号/MAC 生成、原厂私有固件只读提取与 APFS 数据卷初始化均在平板端自动完成；大型系统镜像直接流式写入目标分区窗口，避免占用平板内存，兼顾全系内存容量。

### 2. 原厂 Android 数据保留策略和首写检查

从 0.6.14 开始，请配套使用同一版本的电脑脚本、安装镜像和发布包。USB 根组件清单、原厂备份导出和在线缩容工具的参数都已更新。升级电脑脚本后，需要重新构建或取得对应安装镜像。

- 首次安装默认保留 Android 数据。先把个人文件备份到其他设备。F2FS 检查、缩容和暂存卷格式化都会写入存储，断电或拔线可能需要手工恢复。清空模式会覆盖原 userdata 范围内的数据。
- 在已取得 Android Shell Root 权限的加密设备上，电脑可能在进入 Fastboot 和触控向导之前执行在线预缩容。此时要从电脑下载并校验发布归档，核对槽位、电量、OTA、FDT、固件、分区范围和挂载映射，并将原厂备份保存在电脑上。向导取消后不要假定文件系统已自动扩容，先核对实际容量。没有 Root 或有效预缩容凭证时，安装器会拒绝对未解开的加密卷执行离线缩容。
- 平板在开放写权限前校验内核配置、编译记录、固件、签名、启动模板和引导输入，首次安装时先生成并回读临时引导镜像。USB 模式先发送清单和所需的 AEA 文件头、密钥，平板联网模式先从归档取出相应信息。完整根镜像的传输、解密和摘要回读需要暂存空间，这些步骤仍可能在缩容或格式化后失败。
- 触控向导列出信号最强的 8 个可用网络，企业认证和 OWE 不在支持范围内。同名网络采用同一接入点的信号和安全类型。WPA2 密码须为 8 至 63 个可打印 ASCII 字符或 64 位十六进制密钥，WPA3-SAE 支持符合长度要求的 UTF-8 密码。
- macOS 首次导入网络仅使用一次安装配置。领取配置不代表已联网。若未自动接入，请在系统设置中重新选网。管理员可检查 `/private/var/db/opd2404-wifi-migration`，其中 `saved` 表示网络已保存，`preserved` 表示沿用已有设置，`manual-join-required` 表示尚未确认导入。该状态不含网络名称或密码。

### 3. 平板端屏幕触控安装向导与两种联网拉取模式

平板启动 `installer.img` 后，会在 3K 屏幕上直接呈现深色中英双语触控安装向导（支持手指直接触控，同时兼容音量键/电源键）：

- **欢迎与设备概览**：自动展示机型、内存/闪存、电量与当前分区状态，一键选择安装、无损升级、恢复原厂或进入 Fastboot；
- **存储与数据策略**：可切换“保留原有 Android 数据（无损缩容）”或“清空重分盘”，并直观调节 Android 与 macOS 各自容量；
- **网络与内置触控虚拟键盘**：支持扫描周边 Wi-Fi 列表（自动识别开放网络、WPA2 与 WPA3-SAE）、通过内置屏幕全键盘直接输入 Wi-Fi 密码和局域网 HTTP 代理地址，或一键切至“等待电脑 USB 推送”（当电脑端脚本通过 USB 连接时，向导会自动切换为电脑接管提示页）；首次装机期间已连接或命令行指定的 Wi-Fi 凭据会在首次进入 macOS 时一次性注册为系统钥匙串已知网络并立即安全擦除，进入桌面后即可直接自动连网并通过右上角原生 Wi-Fi 菜单自由切换或忘记网络；
- **无实体键盘裸机首启与初始账户配置**：确认页内置初始 macOS 管理员账户设置卡片（默认用户名 `pad`、密码 `oneplus`、默认开启自动登录），可直接用触控虚拟键盘修改账户名/密码或切换登录方式；安装器在初始化 Data 卷时自动跳过设置助理，预置简体中文界面、北京时间与简体中文拼音输入法，并在登录界面与桌面双会话默认启用系统原生屏幕软键盘；
- **电脑端代理缓存 + USB 推送（默认，推荐国内网络环境）**：
  Windows 脚本自动继承系统代理或 `-Proxy` 参数，在电脑端完成 GitHub 预编译包与苹果官方镜像成员的断点续传缓存和哈希校验，再通过 USB 串口流式推送至平板内存安装器执行组装与写入。
  ```powershell
  # 双击运行交互菜单（默认保留原厂 Android 数据），或命令行先只读预览再执行
  .\install-windows.bat
  pwsh -File scripts\win_install.ps1 -Action install -Proxy http://127.0.0.1:7897 -DryRun
  pwsh -File scripts\win_install.ps1 -Action install -Proxy http://127.0.0.1:7897

  # 如需自定义初始 macOS 管理员账户，或关闭自动登录改为登录界面软键盘输入密码
  pwsh -File scripts\win_install.ps1 -Action install -AccountUser pad -AccountPassword "你的密码" -Proxy http://127.0.0.1:7897

  # 如需显式清空 Android 数据并指定分配给 Android 的容量（单位 GiB）
  pwsh -File scripts\win_install.ps1 -Action install -EraseAndroidData -AndroidGib 128 -Proxy http://127.0.0.1:7897
  ```
- **平板端触控向导独立操作（`-LaunchWizard`）**：
  电脑仅在重启前按需完成原厂加密数据分区的在线无损预整理，并将 `installer.img` 引导至平板 3K 触控界面后立即退出，容量分配、Wi-Fi 连接、初始账户设置与最终确认全部在平板屏幕上自行完成。
  ```powershell
  pwsh -File scripts\win_install.ps1 -LaunchWizard -Proxy http://127.0.0.1:7897
  ```
- **平板端 Wi-Fi 独立拉取与修补（`-TabletWifi`）**：
  电脑仅将内存安装器引导到平板并交接 Wi-Fi（或直接在平板触控屏幕上输入 Wi-Fi 与局域网代理），后续下载预编译包、按需拉取苹果镜像与本机修补刷写全部由平板独立完成。
  ```powershell
  pwsh -File scripts\win_install.ps1 -Action install -TabletWifi -WifiSsid "你的WiFi" -TabletProxy http://<电脑局域网IP>:7897
  ```

### 4. Windows 端无损升级与一键恢复

```powershell
# 保留 macOS 与 Android 个人数据无损升级（自动将旧版启动槽备份至 EFI/PREV/）
pwsh -File scripts\win_install.ps1 -Action upgrade -Proxy http://127.0.0.1:7897

# 一键恢复原厂 Android 分区表与引导
pwsh -File scripts\win_install.ps1 -Action restore
```

---

## 四、高级手动安装（本地镜像 / Recovery 事务模式）

统一安装入口为 [scripts/pad_install.py](../scripts/pad_install.py)。若你已在 Linux 主机本地交叉编译出完整镜像，可继续使用预览优先的手动事务命令。所有写入命令默认仅执行**只读预览**，不会向平板写入任何字节；确认分区表与计划无误后，再附加 `--execute` 执行。

### 1. 两种分区方案与容量分配

安装器会保留 `userdata` 之前的全部原厂系统与校准分区逐字节不变，按分区名动态定位 `userdata`（国行标准原厂布局通常为第 14 号分区 `N=14`）并在其后以 8 MiB 对齐依次创建 4 个 macOS 分区：

| 序号（示例 `N=14`） | 分区名 | 用途 | 512 GB 默认分配 | 256 GB 默认分配 |
| :---: | --- | --- | --- | --- |
| `N` (14) | `userdata` | 原厂 Android 用户数据 | 128 GiB（可 `--android-gib` 自定义，最低 24 GiB） | 64 GiB（最低 24 GiB） |
| `N+1` (15) | `unixnu-boot` | 1 GiB FAT32 启动分区（内核、设备树、驱动与 `EFI/PREV/` 回退备份） | 1 GiB | 1 GiB |
| `N+2` (16) | `macos_nvram` | 8 MiB 启动守卫双槽计数与实时时钟校准分区 | 8 MiB | 8 MiB |
| `N+3` (17) | `unixnu-root` | macOS 27.3 系统卷容器 | 17 GiB | 17 GiB |
| `N+4` (18) | `unixnu-data` | macOS 可写 APFS 用户数据分区（最低 32 GiB） | 约 311 GiB | 约 135 GiB |

> 已有旧版三分区（无 `macos_nvram`）的平板仍可正常启动与识别，无需强制重分区。

### 2. 两种引导模式

- **`--boot-mode stage0`（默认，常驻双系统引导）**：在不破坏原厂 Android 内核的前提下，用 [tools/boot_hook.py](../tools/boot_hook.py) 将 `Stage 0` 预引导程序与板级 UEFI 挂接到当前活动槽的引导分区（`boot_a` 或 `boot_b`，完整继承原厂 `os_version` 与 `security_patch` AVB 尾部）。安装器会先通过 `fastboot boot` 临时试启动并确认 macOS 正常到达桌面后，最后一步才将挂接后的镜像写入活动槽引导分区并整分区校验 `SHA-256`。
- **`--boot-mode tethered`（零改写引导分区托管模式）**：完全不改动原厂 `boot_a` / `boot_b`；平板日常重启默认直接进入原厂 Android，需要进入 macOS 时通过电脑 USB 临时引导或单次恢复通道启动。

### 3. 执行安装命令

先进入当前活动槽位（A 槽或 B 槽）已解锁的 Root Recovery（支持 F2FS 在线缩容的 OrangeFox / TWRP），连接 USB 运行只读预览：

```sh
# 预览：清空 Android 数据模式（也可将 --erase-userdata 换为 --keep-android-data --f2fs-shrink <工具路径> 保留 Android 数据）
python3 scripts/pad_install.py install \
  --work out/install-my-pad \
  --erase-userdata \
  --boot-mode stage0 \
  --root-image <unixnu-root.img> \
  --data-image <unixnu-data.apfs> \
  --esp-image <boot.fat> \
  --stage0 <stage0.bin> \
  --uefi <Mu-caihong.img>
```

核对预览打印的新旧分区范围无误后，追加 `--execute` 开始写入：

```sh
python3 scripts/pad_install.py install \
  --work out/install-my-pad \
  --erase-userdata \
  --boot-mode stage0 \
  --root-image <unixnu-root.img> \
  --data-image <unixnu-data.apfs> \
  --esp-image <boot.fat> \
  --stage0 <stage0.bin> \
  --uefi <Mu-caihong.img> \
  --execute
```

### 4. 中途断电或拔线后的处理

- 电脑直接运行的 Recovery 事务把状态保存到工作目录中的 `install-state.json`。保留原工作目录、镜像和备份，在同一台平板的同一活动槽位下检查日志与主备 GPT。仅在执行器核对磁盘、阶段和摘要一致后续跑。
- 电脑在线预缩容和 `host-usb` 分别创建 `<cache-dir>/recovery/<事务编号>/`，默认缓存根目录是 `.cache/pad-installer`。写盘前，电脑保存 `manifest.json`、两份 GPT、原厂活动槽引导三件套和 `transaction.json`。请妥善保管整个目录，不要上传到公共仓库。这些文件只用于恢复原厂布局和引导，个人数据需要另行备份。
- 平板内存安装器的 `/run/caihong/last-transaction.json` 重启即失效。USB 侧记录的是电脑收到的最后阶段，连接中断时平板可能已执行后续写入。单独启动的触控或联网向导交接后没有常驻的电脑日志。新的 ESP 写入、GPT 生效和备份回读完成之前，不应依赖盘内备份。
- 写盘开始后若未得到校验成功记录，先检查实际卷容量、主备 GPT 和引导分区。除下述受检查点保护的中间状态外，出现主备不一致、锁盘失败或未知 OTA 状态时停止写入，不要强制更换槽位或跳过保护。使用外部备份恢复时按第七节先做只读预览，将 `--backup` 指向含 `manifest.json` 的目录。恢复会清空用户数据。
- 平板恢复 v2 布局时先恢复原厂引导，保留 ESP 直到用户卷和 metadata 清理完成，最后切回原厂 GPT。若此时断电且两份 GPT 已回到原厂布局，核对外部日志和引导摘要，不要从双系统向导重复清空。旧三分区布局仍须使用电脑恢复路径。
- 平板端在清空完成后、切换分区表前，将恢复检查点写入原 ESP 的 `EFI/CAIHONG/backup/restore.json`，回读检查点和原厂备份。若仅备 GPT 已切换，重新选择恢复并确认后，安装器会核对设备、活动槽、原厂备份、引导分区摘要和全零 metadata。完全匹配时只完成 GPT 提交。缺少检查点、任一表损坏或不匹配时保持阻断。
- 新装时，平板把 `install.json` 和原厂备份一同写入 ESP 并回读。如果断电时原厂主 GPT 仍完整、备 GPT 已切换，重新启动配套内存安装器。触控向导从旧布局和备表定位只读窗口，核对本机、槽位、原厂备份、引导三件套、启动计数区和两份表。仅在全部吻合时显示“恢复分区表”。确认后只补齐分区表并回读，仍需检查数据卷和引导。此时不能直接假定 macOS 已安装完成。
- 0.6.17 的新装凭据包含计划写入的 boot 摘要。即使两份 GPT 已一致，向导也会核实启动卷、当前槽的启动镜像和两份引导盘 GPT。清空是否完成、引导是否挂接或槽位状态无法确认时，普通升级不可用。请先核对电脑日志和原厂备份。恢复原厂仍需另行确认清空范围。
- 改写引导前，升级会根据根策略校验全部既有根窗口和外置表的正文。读取约 17 GiB 大小的根分区可能需要几分钟，请保持供电和连接。手动 Recovery 的 `dd` 还需支持按字节跳过和限量读取。
- 升级先保存整卷 ESP、启动计数区和需要改写的活动槽 boot。标记槽位前记录引导盘双表的原值与目标摘要，普通写入故障按相反顺序回滚并回读。双表已经提交而最后写日志失败时，保留新版本和恢复材料。电脑端请保留原工作目录和相同的输入。核对设备与磁盘后重试原事务，安装器只接受能与已知记录匹配的内容。
- 0.6.17 起请配套重建 UEFI、内核、无线插件、首连服务、触控界面和安装镜像。发布工具检查 `opd2404-wifi-v3` 和 `opd2404-wifi-v3-service-r2` 标记、原生内核摘要、签名和启动任务，并核对安装镜像内实际运行的脚本与模块。请用同一提交构建这些组件，版本号相同也可能触发不匹配。
- 构建内核使用已适配的 ArmSmmu4K PR6 源码（`.cache/pad-metal-linux/opd2404-smmu4k-pr6`）。预链接采用锁定的 UniXNU `10eccf9` 原始配置和本机型的 `fileset-26C5035r-symbols.json`，不要改写或转义配置。
- 主机通过已核验的机型交接记录或引导参数识别 OPD2404 和 OPD2403。通用设备树模板无法证明实际机型。项目号、SM8650、CSOT NT36532 或 DDR/UBWC 参数存在冲突时应停下核对，禁止用其他机型的参数覆盖。
- 两个引导槽必须在同一 UFS LUN 上，且与 userdata 主盘分离。在线缩容前两次核实两槽的内核映射和主备 GPT。引导槽标记只接受相互匹配的双表，主机 Recovery 需要支持 `dd` 直接读写、完整输入块和同步落盘。平板在生成 ESP 摘要前把原始区域写入 `EFI/CAIHONG/backup/boot-lun-gpt`，提交后只读核对。主机备份在事务的 `backup/boot-lun-gpt` 下。
- 如果出现“引导盘事务挂起”，请保持供电、停止操作，导出日志和原始扇区备份。不要重启、切槽或删除挂起文件。平板保护文件为 `/run/installer-hold`，Recovery 会话使用 `/tmp/opd2404-boot-lun-hold`，主机备份目录另有 `installer-hold`。这些保护只能拦截本安装器发起的操作，不能阻止断电或外部强制重启。
- 通用内核默认只公布 8 位 SDR。`UNIXNU_PAD_QDCM_PROJECT=23926` 仅用于已确认同项目、同面板和本机工厂校色数据的专用开发构建，请勿随通用包分发。USB-C DP 当前固定 24 bpp，未开放外接 HDR。

#### 升级中断后导出内存备份

若屏幕或电脑提示升级回滚未完成，请保持供电、保留当前内存安装环境并接上 USB。保持挂起期间，安装器会阻止空闲超时和手动重启。不要断电或者长按电源键强制重启。将命令中的序列号替换为本机序列号，首次导出请指定空目录或新目录。

~~~sh
python3 scripts/pad_install.py export-undo --serial SERIAL out/upgrade-recovery
~~~

电脑逐一保存并回读核对 `previous-esp.fat`、`previous-guard.img`、`previous-boot.img` 和 `install-state.json`，另存 `undo-index.json` 清单。这些文件可能包含设备专属数据，请妥善保管。传输中断时，平板会保留 `/run/caihong/upgrade-undo`，可以用相同目录继续并复核已完成的文件，或换空目录重新导出。也可以通过 `--output` 指定目录，通过 `--port COM5` 指定安装器串口。完成四份文件的校验并收到电脑确认后，平板才会解除这项备份保护。导出不会修复分区。若仍提示引导盘挂起或磁盘只读状态未核实，请继续保持供电并检查日志。不要删除 `/run/installer-hold`、`/run/caihong/disk-writable` 或 Recovery 的 `/tmp/opd2404-partition-writing`。

在电脑直接执行 `update` 时若写入中途失去 USB，请保留原工作目录、镜像和日志，重新连接同一台设备的同一槽位，在 Recovery 中用原参数重试。工具会核实 GPT、备份、目标和中断分区的分段内容。确认属于原事务后先逆序回滚并停止。发现无法解释的字节时拒绝覆盖。

#### 0.6.17 的安装前检查

- 主机与平板核实项目号、触控主固件及可选探测固件、GMU、SQE、ZAP、WCN7850 和可选视频固件。项目号缺失时仅允许通用候选。镜像自带的 v2 设备树仅在型号和兼容列表摘要吻合时作为模板处理。ADB 或引导加载程序提供的相互冲突的型号仍会被拒绝。写入前需要能证明 Android 15 或更高版本的系统属性或原厂启动头。
- 发布工具使用仓内锁定的 XnuPrelink 脚本和符号表。使用 `--unixnu-root` 指向含配套 `profile.toml` 的 UniXNU 源码树，或在 `sources/UniXNU` 中准备该配置。预链接套件必须随内核包完整发布。安装镜像内的板级配置、界面、命令及链接和运行时脚本也必须匹配。
- 电脑 USB 传输模式在在线预缩容前使用所选 Apple 输入实际预链接并核对内核、根策略和插件大小。压缩的 KernelCache 在非 macOS 主机上需要可执行的 `lzfse`。平板下载模式此时还没有 Apple 输入，只能核实离线套件，实际预链接及最终插件校验在平板下载后完成。
- 新装只初始化创建的本地账户。发布工具移除旧插件的全账户修改任务。首连服务在本次启动原有的 600 秒时限内等待可读证据，不能覆盖用户操作。正式模板保留 `sleep-disabled=1`，vnode 数量由 XNU 决定。请勿将驱动代码存在视作实际睡醒已通过验收。
- 通用包只使用已有证据支持的 CSOT NT36532 面板参数。功放逐路核对芯片 ID，摄像头按 SC820CS 和 SC1320CS 的实测 ID 开放流，未识别的传感器不套用该配置。未知电池循环次数不发布固定值。

#### 核对备份和首写时点

- 保留加密 Android 数据时，电脑可能在重启到安装器之前在线缩小 F2FS。平板安装阶段还会在原 userdata 范围内写入暂存卷、根卷和 ESP。即使两份 GPT 仍为原厂布局，也不能据此判断旧数据卷完整或直接重启。事先另存个人文件。
- 触控向导和 Wi-Fi 交接仅在能从 Android 读取原厂分区时导出电脑备份。以打印的目录和其中的完整文件为准。无 Root、仅 fastboot 或未出现备份目录时，请预先另存原厂镜像。记录中标为 `android-backup` 或 `online-shrink` 的目录没有平板最终确定的目标表。
- 新装时 ESP 上的检查点包含目标 GPT、原厂备份和最终活动槽引导镜像的摘要。两份 GPT 一致后仍需核实最后写入的引导镜像。仅修复了 GPT 或最终引导不匹配时，普通升级停用。请先进行只读核对，必要时明确选择恢复原厂。不会根据旧记录自动清空 Android 数据。
- 电脑检查可读的固件和归档、启动参数上限、引导可还原性以及策略结构。完整发布包和实际组装时还会用目标内核中的公钥验证三份根策略的签名。该检查依赖 Python 的 `cryptography` 包，只验证策略与内核配套，仍应从可信来源获取发行包。主机缺少 LZFSE 解码器时，压缩内核的完整解码和核对留在平板端。设备预链接、最终插件组装、根卷内容回读及内核签名认证仍有各自的失败时点。重新生成安装镜像和配套发布包后再使用这些检查。

#### 从 USB 导出的记录核对主备表

当 `host-usb` 已成功导出备份，平板发生断电，且仅备份 GPT 切到了目标布局时，可在同机原槽的已解锁 root Recovery 中用新版本电脑工具核对。先运行只读预览。

```sh
python scripts/pad_install.py recover-gpt --serial <设备序列号> --backup <本次USB备份目录>
```

仅当原厂备份、序列号、槽位、磁盘 GUID、引导摘要、原主表与目标备份表全部吻合，且明确要求完成这次表切换时，才在同一命令末尾加上 `--execute`。恢复方向还要求能独立确认 metadata 全零且无活动 OTA。该操作只完成两份 GPT 的提交、刷新和回读。完成后仍需核实各卷及引导状态，它不会继续安装、擦除分区或恢复个人文件。两份表已一致、未知布局、只有在线缩容记录或检查失败时请停止，保留完整记录。

#### 检查首启 Wi-Fi 交接

仅全新安装时可以导入一次性网络配置。引导插件和 Data 上的安装标识必须一致，固件必须已记录第一次 macOS 交接。首启十分钟内，在用户进入桌面或操作 Wi-Fi 之前，服务可尝试保存和连接。若已切换网络、关机、忘记网络或跳过首次启动，之后需要手动加入。升级会替换引导侧标识，升级联网时的 WPA2 密码不受首启文件的 ASCII 限制。

同名网络可在列表中明确选择 WPA2 或 WPA3。首启服务对一次性配置只做有限重试。在 macOS 终端执行 `sudo /private/var/ngpu/bin/pad-wifi-service status` 查看最近一次本机迁移记录。`saved` 表示已保存，`preserved` 表示保留原有设置，`manual-join-required` 表示需要在系统中手动加入，`unknown` 表示没有可确认的结果。查询不会输出网络名称或密码，也不会重新导入配置。迁移结果不能证明当前联网成功。

#### 机型与板级边界

电脑传入的实际机型和 Android 基线用于交接核对。共用 ADT、SMBIOS 和兼容层属性不能证明具体机型、序列号或底包版本。电池计数表示系统逻辑电源。面板曲线、功放校准和相机传感器仍需按实物验证。充电模式仅探测明确活动槽的 modem 文件，平台 PIL 只返回加载结果，日志中的文件名不能证明固件的最终加载来源。

---

## 五、多系统切换与 UEFI 双语大卡片启动菜单

在 `Stage 0` 双系统模式下，日常切换系统完全通过 PMK8550 PMIC SDAM2 跨复位标志位传递一次性请求，**不擦写 `boot_a` 或 `recovery_a`**，零闪存损耗。

UEFI 启动菜单已集成 3K 高分屏暗色极简双语大卡片图形界面（支持 `macOS` 含回退槽提示、`Android`、`进入 Fastboot`、`关机` 与中英文实时切换），日常可通过**平板音量键切换、电源键确认，或直接用磁吸/USB 键盘操作**。

> **关于 UEFI 阶段触控的硬件说明**：一加平板 Pro 采用的联咏 `NT36532` 触控芯片属于无内置闪存架构，上电在 UEFI 引导阶段芯片内部不含固件，必须由系统经高通 SPI 总线灌入约 200 KB 触控固件后才能上报坐标；因此 UEFI 短暂选单阶段采用实体按键/键盘操作（已预留标准 EFI 触控接口），进入 Linux 平板内存安装向导及 macOS 桌面后则完整支持全屏多点触控。

### 1. 开机物理按键直选

| 开机操作 | 行为 |
| --- | --- |
| 直接开机（不按键） | 按默认流程进入 macOS |
| 按住 **音量下键** 开机 | `Stage 0` 绕过 UEFI 与 macOS，**直接启动原厂 Android 内核**（最高优先级硬件救生通道） |
| 按住 **音量上键** 开机 | 强制进入 UEFI 启动菜单 |
| 长按 **电源键 + 音量下键** 约 10 秒 | 进入原厂 `bootloader fastboot` |
| 关机插线充电 / 进 Recovery | `Stage 0` 自动识别充电与恢复模式并直通原厂 Android |

### 2. 在 macOS 内切换系统

- **无实体键盘自动屏幕软键盘**：系统后台常驻事件驱动代理（`pad-osk`），同时覆盖登录界面、锁屏密码框与 macOS 桌面。当平板未连接官方触点/蓝牙键盘且未接入外置 USB 或蓝牙键盘时，屏幕软键盘会自动弹出（即使在无键盘状态下误关也会自动弹回，避免无法输入密码）；一旦吸上官方磁吸键盘或连上外接物理键盘，软键盘会自动隐藏，也可随时通过右上角状态栏图标手动点击 **显示 / 隐藏屏幕软键盘**。
- **状态栏一键切换（推荐）**：登录 macOS 桌面后，屏幕右上角菜单栏会自动常驻 **一加平板 Pro 启动切换图标（`PadCompanion`）**。点击图标可查看当前电量与下次启动项，直接点击 **重启至 Android…**、**重启至启动菜单…** 或 **重启至 Fastboot…**，二次确认后由系统自动保存已打开的文档并优雅重启切换，无需打开终端或输入密码。
- **命令行方式**：

```sh
# 一次性重启进入原厂 Android（加 --no-reboot 仅写入标记不立即重启）
sudo boot-switch next android

# 查看当前一次性目标与启动守卫计数
boot-switch status
```

### 3. 在 Android（Root）或主机端切换系统

```sh
# 在平板 Android Root Shell 中切回 macOS
sh pad-boot-switch.sh next macos

# 或从电脑通过 USB 一键切换
python3 scripts/pad_install.py switch macos
```


## 六、保留数据无损升级

升级新版本内核、驱动或 `NativeMetal` 图形栈时，完全不触碰 `userdata`、`unixnu-root` 与 `unixnu-data` 中的个人文件：

```sh
# 1. 先只读预览
python3 scripts/pad_install.py update \
  --work out/install-my-pad \
  --esp-image <new-boot.fat>

# 2. 确认无误后执行（如需同步升级当前活动槽引导，追加 --update-boot --stage0 <stage0.bin> --uefi <Mu-caihong.img>）
python3 scripts/pad_install.py update \
  --work out/install-my-pad \
  --esp-image <new-boot.fat> \
  --execute
```

平板升级时保留本次读取的完整旧 ESP，写入前与盘上内容再次比对。写入或回读报错时，若 GPT 未变且设备仍可写，会尝试回滚并验证旧卷。这份临时副本只在当前内存环境有效，无法承受升级写入途中整机断电。电脑端独立备份仍须保留。

升级前安装器会自动将当前正常的启动载荷备份到 `unixnu-boot` 的 `EFI/PREV/` 目录，并清零 `macos_nvram` 尝试计数；若同步更新 `boot_a` 过程中回读校验失败，会自动回滚旧 `boot_a`。

---

## 七、三层防变砖机制与一键恢复原厂 Android

### 双槽自动回退策略

每次从 UEFI 移交启动 macOS 时，固件会在 `macos_nvram` 双副本守卫分区递增尝试计数；macOS 成功启动至桌面后，后台健康检查服务会自动将计数清零：

- 连续 **2 次** 未能正常抵达桌面时，UEFI 自动将加载路径切换至 `EFI/PREV/` 中的上一正常版本，并在菜单提示已启用回退槽；
- 若回退槽也连续 **2 次** 失败（累计 4 次，或无回退槽时累计 2 次），UEFI 自动暂停倒计时并停留在双语启动菜单，避免无限重启耗尽电量，可直接切换回 Android 或进入 Fastboot。

### 异常自救速查

| 遇到的问题 | 背后保护机制与恢复操作 |
| --- | --- |
| 新版 macOS 卡死或崩溃无法进入桌面 | 硬件看门狗自动复位；连续 2 次未能进入桌面清零 `macos_nvram` 计数时，自动回退 `EFI/PREV/` 上一版载荷，仍失败则暂停 macOS 自动启动避免死循环 |
| 无法进入 UEFI 或 macOS 启动异常 | 强制关机后 **按住音量下键开机**，由 `Stage 0` 直接跳回原厂 Android |
| 内核崩溃黑屏且无 ADB / Fastboot（高通 `900E`） | 连接电脑运行 `python3 scripts/pad_sahara_recover.py` 一键软复位 |
| 需要彻底回到安装前的纯净状态 | 长按 **电源键 + 音量下键** 进 `bootloader fastboot`，或进入原备份对应的当前活动槽位（A 或 B）的 Root Recovery 运行下方的恢复命令 |

### 一键恢复原厂 Android

默认预览和执行都会比对原厂 GPT、当前活动槽的三个引导分区及版本信息。已挂接的 boot 先在内存中还原再比较。引导内容、版本或分区起点不符时应停止操作，核对 OTA 历史和备份来源。手动恢复的 `--allow-mismatched-baseline` 会跳过三个引导分区与备份的内容及版本配套检查，仅适用于已独立确认兼容性的人工恢复。这个参数不会放宽 GPT、槽位、序列号和备份自身的校验。

请保留首次安装生成的 `--work/backup/` 目录（或从 `unixnu-boot` 的 `EFI/CAIHONG/backup/` 提取）。进入原安装槽位（A 槽或 B 槽）Root Recovery 后先预览再执行：

```sh
# 1. 只读预览（核对备份序列号、磁盘 GUID 与 SHA-256）
python3 scripts/pad_install.py restore-android \
  --work out/restore-run \
  --backup out/install-my-pad/backup

# 2. 确认清空全部数据并恢复原厂分区表与引导
python3 scripts/pad_install.py restore-android \
  --work out/restore-run \
  --backup out/install-my-pad/backup \
  --erase-userdata \
  --execute
```

上述电脑端命令先按备份清单记录的原安装槽位刷回并校验对应的原厂 `init_boot`、`vendor_boot` 与 `boot` 分区，再还原安装前主备 GPT，最后擦除 `userdata` 与 `metadata`。完成后重启即可回到原厂 Android 开机向导（Bootloader 保持解锁状态）。

---

## 八、维护者预编译包与 `installer.img` 自动化构建

面向维护者或自行在 Linux 上构建发布资产的用户，仓库提供两套可复现打包工具（均执行零 Apple 合规检查）：

- **ARM64 内存安装器根文件系统构建**：使用 [pins/installer-rootfs.lock.toml](../pins/installer-rootfs.lock.toml) 与 [tools/build_installer_rootfs.py](../tools/build_installer_rootfs.py) 无 root 权限解包锁定版 Ubuntu 24.04 ARM64 软件包、交叉编译静态 ARM64 安装向导前端与切换工具，并在打包前执行纯 Python ELF 依赖完整性门禁；
- **一键发布目录打包与合规审计**：使用 [scripts/build_pad_release.py](../scripts/build_pad_release.py) 将 `Stage 0`、UEFI、未预链接原生 16 KiB 内核与预链接套件、用户态组件（含 `coverd`、`boot-switch`、`PadCompanion`、`pad-osk`、`pad-wifi-service`）及 `installer.img` 打包为标准 `out/release/v<VERSION>/` 目录并通过 `PREBUILT-SHA256SUMS` 与零 Apple 审计。
