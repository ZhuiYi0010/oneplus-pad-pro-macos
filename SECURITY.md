<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
# 安全说明

这是使用自编内核和驱动的开发移植，不能提供原厂 Apple 设备的安全保证。请勿在此系统保存高度敏感的个人数据或关键业务凭据。

## 已知安全边界

- **引导与信任链**：设备 Bootloader 必须保持解锁状态。当前方案通过临时 `fastboot boot` 加载自编 UEFI 固件与 `DarwinBoot`，不建立 Apple iBoot 硬件签名信任链，也不启用 Apple CTRR 保护。
- **内核与签名校验**：系统运行从 Apple 开源 XNU 自编的原生 16 KiB 页 `arm64e` 内核，并包含板级开发态内核文本策略补丁。为允许本地构建并签名的 `NativeAdrenoMetal.bundle` 与项目运行时组件正常加载，启动配置将 `vm.cs_library_validation` 设为 `0`，同时由本地构建生成并注入信任缓存；支持 ad-hoc 签名的 arm64 程序。系统界面或部分配置显示 SIP 开启，不代表具备原厂 Mac 的完整密封启动与安全保护。
- **缺少 Apple 安全隔区（Secure Enclave）**：本硬件不存在 Apple SEP 芯片。`AppleCredentialManager`（以软件快速模拟模式运行）、`AppleKeyStore`、`NativeAES` 以及 FairPlay 辅助组件均在普通内核态或用户态以软件方式实现，缺乏硬件级密钥隔离、物理防提取和防重放保护。硬件绑定的通行密钥（Passkeys）及依赖安全芯片的 iCloud 高级数据保护不受支持；重装系统或更换本机设备标识后，相关钥匙串与蓝牙配对记录可能失效。
- **存储与加密**：FileVault 全盘加密不受支持。UFS 存储驱动对目标分区（`unixnu-boot`、`unixnu-root`、`unixnu-data`）的 GPT 类型 GUID、分区名称与扇区范围校验仅用于防止误写原厂 Android 或固件分区，不提供静态数据加密。
- **调试与恢复通道**：有线调试通道（ADB、Fastboot、UEFI USB Bulk 日志导出、高通 Sahara 内存转储）以及开发阶段启用的 SSH 连接会暴露内核日志与系统控制权限，仅应在完全可信的主机和受信任的局域网环境中使用。
- **数据脱敏规范**：本仓库严禁提交或留存任何个人设备的硬件序列号、无线/蓝牙 MAC 地址、原厂私有校准文件、私钥凭据，以及任何来自 Apple 恢复镜像的二进制成员。

## 报告问题

请通过本仓库 GitHub 页面的私密漏洞报告功能（`Security → Report a vulnerability`）提交本项目代码中的安全漏洞，不要在公开 Issue 中披露漏洞利用细节、个人凭据或设备私有标识。

报告请包含受影响的源码提交号、最小复现步骤与影响范围，并提前清除账户信息、设备序列号和密钥数据。修复就绪后再协商公开细节。
