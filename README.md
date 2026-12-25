<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
<div align="center">

# 一加平板 Pro 运行原生 macOS

一加平板 Pro（`OPD2404` / 骁龙 8 Gen 3）裸机原生运行 macOS 27.3，采用原生 16 KiB 内存页与零 Vulkan Adreno 750 Metal 硬件加速，支持 144 Hz 内屏、USB-C 外接双屏显示、磁吸双模键盘与压感手写笔。

不是虚拟机、远程桌面或模拟器：macOS 的 XNU 内核直接运行在平板硬件之上。

![version](https://img.shields.io/badge/version-0.6.17-orange) ![macOS](https://img.shields.io/badge/macOS-27.3%20(26C62)-lightgrey) [![license](https://img.shields.io/badge/license-BSD--2--Clause--Patent-blue)](LICENSES/)

[亮点](#亮点) · [支持状态](#支持状态) · [实机性能参考](#实机性能参考) · [构建与部署](#构建与部署) · [工作原理](#工作原理) · [致谢](#致谢) · [许可](#许可)

</div>

> **预览版**：部分功能仍在完善中。涉及分区调整与底层引导操作存在数据丢失风险，操作前请务必全量备份平板数据，并阅读文末[免责声明](#免责声明)。

当前已完整实机验证的机型为 **一加平板 Pro 国行版（`OPD2404`，16 GB + 512 GB，骁龙 8 Gen 3 / `SM8650`）**；同型号其他内存与存储配置及海外版 **OnePlus Pad 2（`OPD2403`）** 尚未经维护者实机验证。

## 亮点

- **原生 16 KiB 内存页裸机运行**：XNU 内核以原生 16 KiB CPU 页直接驱动硬件，不经过虚拟化层；八颗 CPU 核心（6 性能 + 2 能效）全部启用，保留 Apple 原装 System / Preboot / Cryptex 卷零用户态修改。
- **零 Vulkan 原生图形加速**：基于上游 `NativeMetal V2` 构建纯原生 Adreno 750 图形管线（不经过 Vulkan 转译层），支持硬件压缩直扫、Apple Metal 性能浮层（`MTL_HUD_ENABLED=1`）与 3D 硬件渲染。
- **144 Hz 高刷内屏与 USB-C 外接双屏**：12.1 英寸 3K（`3000×2120`）内屏支持 30 / 48 / 50 / 60 / 90 / 120 / 144 Hz 七档原生刷新率切换与原生亮度调节；支持经 USB-C DisplayPort AltMode 输出外接显示器与外接音频。
- **完整键鼠笔外设生态**：支持多点触控屏、压感与倾斜主动手写笔及磁吸无线充电；官方磁吸键盘支持有线 Pogo 触点与无线蓝牙约 1 秒双模自动切换，触控板以原生五指多点触控板工作。
- **影音与系统生态齐备**：支持 6 扬声器外放与双麦克风立体声录音、全格式 4K 视频硬件解码与 H.264/HEVC 硬件编码、前后双系统摄像头（后摄支持自动对焦），可登录 Apple 账户使用 App Store、iCloud 与 Apple Music。
- **直连 UFS 4.0 双系统共存**：启用 UFS 4.0 多队列并发读写与内联加密加速，与原厂 Android 双系统共存于内置闪存；源码全部开源，可在本地完整构建。

## 支持状态

✅ 支持　🟡 部分支持　❌ 暂不支持

### 系统与性能

| 状态 | 功能 | 说明 |
| :---: | --- | --- |
| ✅ | 系统 | macOS 27.3（`26C62`），原生 16 KiB 页，开机直达桌面；支持运行 arm64 应用及 ad-hoc 签名应用 |
| ✅ | 处理器与内存 | 八核全开，支持 4 域 CPU / L3 / DDR 动态调频；16 GB 机型可用物理内存约 14.33 GiB |
| ✅ | 存储 | 直连 UFS 4.0（支持 MCQ 多队列与 ICE 硬件加密），APFS 数据在重启后持久化保留 |
| ✅ | Apple 账户与服务 | 可登录 Apple 账户，支持 App Store、基础 iCloud 同步、推送与 Apple Music；不支持依赖 Apple 安全芯片的高级数据保护 |
| 🟡 | 多系统切换与防变砖 | 支持与原厂 Android 双系统共存，已提供 `Stage 0` 音量下直通 Android、UEFI 3K 双语大卡片启动菜单（音量键/电源键/键盘选卡）、`EFI/PREV/` 双槽自动回退守卫及 macOS 顶部状态栏一键切换应用（`PadCompanion`） |
| 🟡 | 装机、升级与恢复 | 已提供平板端屏幕触控安装向导（含虚拟软键盘、容量调节、活动槽位识别与初始账户配置）、A/B 活动槽自动识别跟随与未合并 OTA 快照安全拦截、首次装机默认保留原厂 Android 数据的 F2FS 自动无损缩容、裸机免键盘自动初始化与简体中文拼音预置、Windows 原生免 Linux 一键引导（主机代理缓存 USB 推送与平板 Wi-Fi 独立拉取双模式）、ARM64 安装器根文件系统与发布打包脚本及原厂防回滚预检（预编译发布资产待配合实机联调上传） |
| ❌ | 系统 OTA、FileVault、x86 应用 | 暂不支持苹果系统在线更新、全盘加密与 Rosetta x86 转译 |

### 显示与输入

| 状态 | 功能 | 说明 |
| :---: | --- | --- |
| ✅ | 内屏与图形 | Adreno 750 零 Vulkan `NativeMetal V2` 硬件加速，3000×2120 支持 30~144 Hz 七档刷新率 |
| ✅ | 外接显示器 | 支持 USB-C DisplayPort AltMode 双屏画面输出、热插拔恢复、分辨率切换与 DP 外接音频 |
| ✅ | 亮度与合盖 | 原生控制中心与快捷键 11-bit 背光调节；支持霍尔磁吸皮套合盖熄屏与开盖唤醒 |
| ✅ | 触控屏与手写笔 | 多点触控与主动手写笔（压感、倾斜识别、侧键），支持手写笔磁吸无线充电 |
| ✅ | 官方键盘与触控板 | 支持有线 Pogo 触点与无线蓝牙双模约 1 秒自动切换、五指原生触控板手势及配件电量上报 |
| ✅ | 屏幕软键盘与顶栏切换 | 已提供事件驱动自动屏幕软键盘（`pad-osk`），覆盖登录界面、锁屏与桌面会话，无实体键盘时自动弹出、连接官方触点/蓝牙键盘或外置键鼠键盘时自动隐藏；支持 macOS 右上角状态栏（`PadCompanion`）一键切换系统与手动呼出/收起软键盘 |
| ❌ | 自动亮度与自动旋屏 | 底层传感器传输链路已就绪，尚缺传感器注册表服务对接，当前需手动调光并固定横屏 |

### 网络与外设

| 状态 | 功能 | 说明 |
| :---: | --- | --- |
| ✅ | Wi-Fi | WCN7850 原生 `en0` 支持 2.4 GHz / 5 GHz 联网（Open / WPA2 / WPA3-SAE）、macOS 顶栏菜单与控制中心图形化自由开关切网、装机 Wi-Fi 自动移交系统钥匙串，以及深度睡眠优雅下电与唤醒自动重连 |
| 🟡 | 蓝牙 | 原生蓝牙栈支持经典蓝牙、低功耗蓝牙配对与键盘双模；蓝牙耳机音频（A2DP / HFP）待实机收尾 |
| ✅ | USB-C 外设 | 支持 USB-C OTG / DRP 主机模式、5 V 对外供电及常规 USB 键鼠、存储与扩展坞枚举 |
| ✅ | 震动反馈 | 板载线性马达驱动已接入 |
| ❌ | AirDrop | 隔空投送暂未适配 |

### 电源

| 状态 | 功能 | 说明 |
| :---: | --- | --- |
| ✅ | 温控与休眠 | 44 路片上温控传感器接入系统；已支持处理器深度空闲节能与平台级深度睡眠（`s2idle`） |
| 🟡 | 电池与充电 | 支持电量上报、普通 9 V PD / QC 充电及满电/高负载高温充电旁路（壁插直供降低发热）；暂不支持 67 W SUPERVOOC / PPS 快充与充电上限保护 |
| ❌ | 低电量模式联动 | 系统设置中的“低电量模式”开关尚未联动至处理器与显卡降频策略 |

### 影音

| 状态 | 功能 | 说明 |
| :---: | --- | --- |
| ✅ | 扬声器与麦克风 | 6 扬声器 48 kHz 原生外放 + 内置双麦克风立体声录音 + DisplayPort 外接音频输出；USB-C 模拟耳机待物理实测 |
| ✅ | 视频硬解与硬编 | 支持 H.264、HEVC（含 4K 10-bit）、VP9、AV1 硬件解码，以及 H.264 / HEVC 硬件编码 |
| 🟡 | 相机与手电筒 | 前后双摄像头已接入系统 UVC 且后摄支持自动对焦，支持 4 通道后置闪光灯；自带 Photo Booth 因滤镜编译插件差异仍会闪退 |

## 实机性能参考

基于上游 `v505` 基线在一加平板 Pro（`OPD2404`，16 GB + 512 GB，macOS 27.3 `26C62`）上的实机验收表现（全程零 GPU 硬件故障、零 WindowServer 报错，完整细则见 [GPU 与性能验收标准](docs/gpu-acceptance-criteria.md)）：

| 实测项 | 实机参考结果 |
| --- | --- |
| 7-Zip 基准测试 | 单核约 `6,569 MIPS`，8 核约 `35,856 ~ 38,267 MIPS` |
| Geekbench 6.7.1 | Metal GPU `8/8`、CPU 单核与多核全项通过校验 |
| 本地大模型推理（`llama.cpp`） | Metal 推理与 CPU 多线程均零报错稳定运行 |
| 3D 游戏渲染（《赛博朋克 2077》基准） | 常温约 `38.3 FPS`、低温峰值 `41.7+ FPS`，支持原生 Metal HUD |

## 构建与部署

> **当前状态说明**：仓库已提供平板端屏幕触控安装向导、默认保留原有 Android 数据的 F2FS 无损缩容、无实体键盘裸机首启与自动屏幕软键盘（`pad-osk`）、Windows 免 Linux 一键引导脚本、零 Apple 合规预编译包打包/审计工具（`scripts/build_pad_release.py`、`tools/build_installer_rootfs.py`）以及 macOS 状态栏一键切系统工具。预编译 Release 资产发布前，仍需在 Linux 环境产出 `OPD2404` 固件/内核与 SM8650 内存安装核并完成实机联调。

完整安装、降级准备、多系统切换与调试说明请分别查阅：

- **安装、降级准备、多系统切换与恢复指南**：[docs/INSTALL.md](docs/INSTALL.md)
- **交叉编译工具链与签名工具**：[toolchain/README.md](toolchain/README.md)
- **USB 有线部署、日志采集与恢复**：[docs/usb-and-device-debugging.md](docs/usb-and-device-debugging.md)
- **无线调试与远程切换**：[docs/wireless-debugging.md](docs/wireless-debugging.md)
- **内屏显示与图形栈记录**：[docs/caihong-dpu.md](docs/caihong-dpu.md)

Windows 一键引导与主机端常用命令概览（所有写入操作均默认只读预览，确认无误后再执行）：

```powershell
# 方式一（Windows 免 Linux 推荐）：双击或命令行启动引导工具，自动读取系统代理
.\install-windows.bat

# 或命令行指定操作与代理（默认电脑端缓存后经 USB 推送到平板内存环境组装）
pwsh -File scripts\win_install.ps1 -Action install -Proxy http://127.0.0.1:7897 -DryRun

# 仅引导平板内存安装器，由平板连 Wi-Fi 独立拉取并修补
pwsh -File scripts\win_install.ps1 -Action install -TabletWifi -TabletProxy http://<局域网代理IP>:7897
```

```sh
# 跨平台统一命令行：连机只读体检与原厂防回滚（ARB）预检
python3 scripts/pad_install.py inspect
python3 scripts/pad_install.py baseline-check --ota <payload.bin-or-img-dir>

# 预编译包打包、合规审计与校验（严禁包含任何 Apple 文件或私有设备数据）
python3 scripts/build_pad_release.py --help
python3 scripts/pad_prebuilt.py verify <release-dir>
python3 tools/build_installer_rootfs.py --check-lock

# 跨平台一键引导、无损升级与一键恢复原厂 Android（详见 docs/INSTALL.md）
python3 scripts/pad_install.py bootstrap --action install --mode host-usb --dry-run
python3 scripts/pad_install.py bootstrap --action upgrade --mode host-usb
python3 scripts/pad_install.py bootstrap --action restore
```

## 工作原理

```text
一加平板 Pro（OPD2404 / 骁龙 8 Gen 3）
│  原厂引导程序 XBL → ABL（已解锁）
│
└─▶ fastboot boot 临时引导（不改写原厂 boot 分区）
     ├─▶ 重启默认回到原厂 Android
     └─▶ 板级 UEFI（Mu-Silicium caihongPkg）→ DarwinBoot
          └─▶ 读取 UFS unixnu-boot 载荷（内核集合、Apple 设备树、信任缓存、NativeMetal 驱动包）
               └─▶ XNU（原生 16 KiB 页 arm64e）+ Apple 保留内核扩展 + OPD2404 板级驱动
                    └─▶ 挂载直连 UFS APFS（unixnu-root + unixnu-data）→ macOS 27.3 桌面
```

### 仓库分层与目录说明

| 层级 | 路径 | 职责 |
| --- | --- | --- |
| 板级配置与记录 | `board.toml`、`feeds.toml`、`porting.toml`、`configs/`、`dts/` | 设备配置、上游源锁定、内核配置与板级设备树 |
| 引导固件 | `firmware/` | Project Mu / `caihongPkg` UEFI 平台源码与 DarwinBoot 补丁 |
| 内核驱动与补丁 | `package/`、`patches/`、`drivers/` | SM8650 / OPD2404 内核驱动、XNU 补丁序列及原生音频/图形组件 |
| 工具链与主机脚本 | `toolchain/`、`scripts/`、`tools/`、`tests/` | 隔离版 Linux arm64e 编译器、构建打包、部署与主机测试 |
| 文档与合规 | `docs/`、`LICENSES/`、`NOTICE`、`CONTRIBUTING.md`、`SECURITY.md` | 验收标准、调试手册、开源归属、贡献规范与安全说明 |

参与贡献请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md)；安全边界与漏洞报告请见 [SECURITY.md](SECURITY.md)。

## 致谢

本项目站在开源社区多位开发者的成果之上，特此致谢：

- [**breezeczz/UniXNU-caihong**](https://github.com/breezeczz/UniXNU-caihong)：提供一加平板 Pro（`OPD2404`）原生 16 KiB 页 macOS 27.3、Adreno 750 `NativeMetal V2`、DPU 10.0、USB-C 外接显示与全套核心硬件驱动底座；
- [**UniXNU**](https://github.com/UniXNU/UniXNU) 与 [**NativeMetal**](https://github.com/UniXNU/NativeMetal)：提供跨设备通用框架、XNU 补丁、DarwinBoot 与零 Vulkan Metal 编译器栈；
- [**yzddmr6/onepluspad-2pro-macos**](https://github.com/yzddmr6/onepluspad-2pro-macos)：提供成熟的工程文档范式、一加平板外设参考及多系统一键安装器设计参照；
- [**limingerf/UniXNU-tb710fu**](https://github.com/limingerf/UniXNU-tb710fu)、[**Axiang-dev/UniXNU-caihong**](https://github.com/Axiang-dev/UniXNU-caihong) 与 [**Project-Silicium/Mu-Silicium**](https://github.com/Project-Silicium/Mu-Silicium)。

完整第三方源码归属与版本记录见 [NOTICE](NOTICE)。

## 许可

本项目原创代码与板级整合采用 `BSD-2-Clause-Patent` 许可；XNU 相关内核补丁采用 `APSL-2.0`；源自 Linux 内核的部分高通视频驱动代码采用 `GPL-2.0-only`；部分图形与平台辅助代码采用 `MIT`。以各源码文件的 SPDX 标识为准，全部协议全文见 [LICENSES/](LICENSES/)，详细清单见 [NOTICE](NOTICE)。

本仓库仅分发源码与构建脚本，不包含也不分发任何 Apple 系统文件；包含 Apple 文件或混合链接后的最终镜像产物仅限用户在本地为自有设备构建使用，严禁二次分发。

## 免责声明

<details>
<summary>下载、构建、安装或使用本项目前，请仔细阅读以下条款（点击展开）</summary>

- 本项目属于开源技术探索与预览版本，按“现状”提供，不附带任何明示或默示担保，包括但不限于适销性、特定用途适用性及不侵权担保。
- 解锁 Bootloader、调整分区表与刷入第三方引导均存在风险，可能导致个人数据全部丢失、设备无法开机、失去官方保修或其他损失，操作前请自行做好完整备份并独立承担风险。
- 本项目与 Apple、Qualcomm 及 OnePlus 均无任何关联，亦未获得其官方认可或授权。macOS 是 Apple Inc. 的注册商标。用户自行从 Apple 获取并使用的系统文件须遵守 Apple 相关软件许可协议。

</details>
