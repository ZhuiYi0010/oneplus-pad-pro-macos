/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）macOS 顶部状态栏伴侣控制面板。
 * 视觉排版、矢量模板图标、硬件状态遥测、快捷开关与中英文双语文案均由项目亲自设计；
 * 后端通过特权 UNIX 域套接字与 boot-switch daemon 通信，通过标准 IOKit/AppKit 框架实现
 * 硬件遥测、保持唤醒防休眠、外设独立自然滚动反转、自动旋屏锁与屏幕软键盘联动。
 */
#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
#import <IOKit/ps/IOPowerSources.h>
#import <IOKit/ps/IOPSKeys.h>
#import <IOKit/pwr_mgt/IOPMLib.h>
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <ifaddrs.h>
#include <mach/mach.h>
#include <math.h>
#include <net/if.h>
#include <notify.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/sysctl.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#include "CompanionPolicy.h"
#include "PadGithubUpdateBackend.h"

#ifndef OPD2404_PROJECT_VERSION
#define OPD2404_PROJECT_VERSION "0.6.60"
#endif

static NSString *PadCurrentProjectVersion(void) {
    NSString *bundleVer = [[NSBundle mainBundle] objectForInfoDictionaryKey:@"CFBundleShortVersionString"];
    if ([bundleVer isKindOfClass:[NSString class]] && bundleVer.length > 0) {
        return bundleVer;
    }
    return @OPD2404_PROJECT_VERSION;
}

#define PAD_BOOTD_SOCK_PATH "/private/var/run/opd2404-boot.sock"
#define PAD_OSK_BIN_PATH    "/private/var/ngpu/bin/pad-osk"
#define PAD_TOUCH_IME_PATH  "/Library/Input Methods/PadTouchKeyboard.app"
#define PAD_UPDATE_BIN_PATH "/private/var/ngpu/bin/pad-update"
#define PAD_COMPANION_ID    "org.opd2404.companion"

/* 私有 CoreGraphics/IOKit 与 ApplicationServices AX 符号通过 dlsym 动态解析，保证仅依赖标准 AppKit/Foundation/IOKit */
typedef const void *(*PadCGEventCopyIOHIDEventFn)(CGEventRef event);
typedef uint64_t (*PadIOHIDEventGetSenderIDFn)(const void *hidEvent);
typedef double (*PadIOHIDEventGetFloatValueFn)(const void *hidEvent, uint32_t field);
typedef void (*PadIOHIDEventSetFloatValueFn)(const void *hidEvent, uint32_t field, double value);

typedef const void *PadAXUIElementRef;
typedef const void *PadAXValueRef;
typedef int32_t PadAXError;
enum {
    kPadAXErrorSuccess = 0,
    kPadAXValueCGPointType = 1,
    kPadAXValueCGSizeType = 2,
};

typedef Boolean (*PadAXIsProcessTrustedFn)(void);
typedef PadAXUIElementRef (*PadAXUIElementCreateApplicationFn)(pid_t pid);
typedef PadAXError (*PadAXUIElementSetMessagingTimeoutFn)(PadAXUIElementRef element, float timeoutInSeconds);
typedef PadAXError (*PadAXUIElementCopyAttributeValueFn)(PadAXUIElementRef element, CFStringRef attribute, CFTypeRef *value);
typedef PadAXError (*PadAXUIElementSetAttributeValueFn)(PadAXUIElementRef element, CFStringRef attribute, CFTypeRef value);
typedef PadAXError (*PadAXUIElementIsAttributeSettableFn)(PadAXUIElementRef element, CFStringRef attribute, Boolean *settable);
typedef Boolean (*PadAXValueGetValueFn)(PadAXValueRef value, uint32_t theType, void *valuePtr);
typedef PadAXValueRef (*PadAXValueCreateFn)(uint32_t theType, const void *valuePtr);

static PadCGEventCopyIOHIDEventFn           gCopyHidEvent = NULL;
static PadIOHIDEventGetSenderIDFn           gGetSenderID = NULL;
static PadIOHIDEventGetFloatValueFn         gGetHidFloat = NULL;
static PadIOHIDEventSetFloatValueFn         gSetHidFloat = NULL;
static PadAXIsProcessTrustedFn              gAxTrusted = NULL;
static PadAXUIElementCreateApplicationFn    gAxCreateApp = NULL;
static PadAXUIElementSetMessagingTimeoutFn  gAxSetTimeout = NULL;
static PadAXUIElementCopyAttributeValueFn   gAxCopyAttr = NULL;
static PadAXUIElementSetAttributeValueFn    gAxSetAttr = NULL;
static PadAXUIElementIsAttributeSettableFn  gAxIsSettable = NULL;
static PadAXValueGetValueFn                 gAxValueGet = NULL;
static PadAXValueCreateFn                   gAxValueCreate = NULL;

static void PadLoadDynamicSymbols(void) {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        void *cg = dlopen("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics", RTLD_LAZY | RTLD_LOCAL);
        if (cg) {
            gCopyHidEvent = (PadCGEventCopyIOHIDEventFn)dlsym(cg, "CGEventCopyIOHIDEvent");
        }
        void *io = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_LAZY | RTLD_LOCAL);
        if (io) {
            gGetSenderID = (PadIOHIDEventGetSenderIDFn)dlsym(io, "IOHIDEventGetSenderID");
            gGetHidFloat = (PadIOHIDEventGetFloatValueFn)dlsym(io, "IOHIDEventGetFloatValue");
            gSetHidFloat = (PadIOHIDEventSetFloatValueFn)dlsym(io, "IOHIDEventSetFloatValue");
        }
        void *as = dlopen("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
                          RTLD_LAZY | RTLD_LOCAL);
        if (as) {
            gAxTrusted = (PadAXIsProcessTrustedFn)dlsym(as, "AXIsProcessTrusted");
            gAxCreateApp = (PadAXUIElementCreateApplicationFn)dlsym(as, "AXUIElementCreateApplication");
            gAxSetTimeout = (PadAXUIElementSetMessagingTimeoutFn)dlsym(as, "AXUIElementSetMessagingTimeout");
            gAxCopyAttr = (PadAXUIElementCopyAttributeValueFn)dlsym(as, "AXUIElementCopyAttributeValue");
            gAxSetAttr = (PadAXUIElementSetAttributeValueFn)dlsym(as, "AXUIElementSetAttributeValue");
            gAxIsSettable = (PadAXUIElementIsAttributeSettableFn)dlsym(as, "AXUIElementIsAttributeSettable");
            gAxValueGet = (PadAXValueGetValueFn)dlsym(as, "AXValueGetValue");
            gAxValueCreate = (PadAXValueCreateFn)dlsym(as, "AXValueCreate");
        }
    });
}

static NSImage *PadSymbolImage(NSString *symbolName) {
    if (!symbolName.length) return nil;
    if (@available(macOS 11.0, *)) {
        NSImage *img = [NSImage imageWithSystemSymbolName:symbolName accessibilityDescription:nil];
        if (img) {
            img.template = YES;
            return img;
        }
    }
    return nil;
}

static BOOL PadPrefersChinese(void) {
    NSArray<NSString *> *langs = [NSLocale preferredLanguages];
    return (langs.count > 0 && [langs[0] hasPrefix:@"zh"]);
}

static NSString *PadL(NSString *zh, NSString *en) {
    return PadPrefersChinese() ? zh : en;
}

static NSString *PadLocalizedOtaStage(NSString *stage, int percent) {
    if ([stage isEqualToString:@"python_check"] || [stage isEqualToString:@"starting"]) {
        return PadL(@"正在准备本机更新环境…", @"Preparing update runtime…");
    }
    if ([stage isEqualToString:@"python_download"]) {
        return PadL(@"正在首次下载官方 Python 运行时…", @"Downloading official Python runtime…");
    }
    if ([stage isEqualToString:@"python_verify"] || [stage isEqualToString:@"python_extract"]) {
        return PadL(@"正在校验并部署官方运行时…", @"Verifying & unpacking runtime…");
    }
    if ([stage isEqualToString:@"download"] || [stage isEqualToString:@"downloading_release"]) {
        return [NSString stringWithFormat:PadL(@"正在从 GitHub 下载并校验更新 (%d%%)…", @"Downloading from GitHub (%d%%)…"), percent];
    }
    if ([stage isEqualToString:@"extract"] || [stage isEqualToString:@"prelink"] || [stage isEqualToString:@"prelinking_kernel"]) {
        return [NSString stringWithFormat:PadL(@"正在本机预链接新版内核 (%d%%)…", @"Prelinking updated kernel (%d%%)…"), percent];
    }
    if ([stage isEqualToString:@"commit"] || [stage isEqualToString:@"committing_esp"]) {
        return [NSString stringWithFormat:PadL(@"正在备份旧版并写入启动分区 (%d%%)…", @"Backing up & writing boot files (%d%%)…"), percent];
    }
    if (percent > 0) {
        return [NSString stringWithFormat:PadL(@"正在从 GitHub 更新系统 (%d%%)…", @"Updating from GitHub (%d%%)…"), percent];
    }
    return PadL(@"正在从 GitHub 更新系统…", @"Updating from GitHub…");
}

static BOOL PadReadSysctlInt(const char *name, int *outVal) {
    int val = 0;
    size_t len = sizeof(val);
    if (sysctlbyname(name, &val, &len, NULL, 0) == 0 && len == sizeof(val)) {
        if (outVal) *outVal = val;
        return YES;
    }
    return NO;
}

static NSString *PadLocalIpv4Address(void) {
    struct ifaddrs *ifaddr = NULL;
    if (getifaddrs(&ifaddr) != 0 || !ifaddr) return nil;
    NSString *preferred = nil;
    NSString *fallback = nil;
    for (struct ifaddrs *ifa = ifaddr; ifa != NULL; ifa = ifa->ifa_next) {
        if (!ifa->ifa_addr || ifa->ifa_addr->sa_family != AF_INET) continue;
        if (!(ifa->ifa_flags & IFF_UP) || (ifa->ifa_flags & IFF_LOOPBACK)) continue;
        char buf[INET_ADDRSTRLEN] = {0};
        const struct sockaddr_in *sin = (const struct sockaddr_in *)ifa->ifa_addr;
        if (!inet_ntop(AF_INET, &sin->sin_addr, buf, sizeof(buf))) continue;
        NSString *ip = [NSString stringWithUTF8String:buf];
        if (!ip || [ip hasPrefix:@"169.254."] || [ip hasPrefix:@"127."]) continue;
        if (ifa->ifa_name && strcmp(ifa->ifa_name, "en0") == 0) {
            preferred = ip;
            break;
        }
        if (!fallback) fallback = ip;
    }
    freeifaddrs(ifaddr);
    return preferred ?: fallback;
}

static NSString *PadReadSysctlString(const char *name, size_t maxBytes) {
    if (!name || maxBytes < 2) return nil;
    /* 直接按上限一次性分配并读取，避免两次 sysctl 之间动态重采样导致长度竞争 ENOMEM */
    char *buf = (char *)calloc(1, maxBytes + 1);
    if (!buf) return nil;
    size_t outLen = maxBytes;
    NSString *result = nil;
    if (sysctlbyname(name, buf, &outLen, NULL, 0) == 0 && outLen > 0) {
        if (outLen > maxBytes) outLen = maxBytes;
        buf[outLen] = '\0';
        result = [NSString stringWithUTF8String:buf];
    }
    free(buf);
    return result;
}

static NSString *PadBootdRequest(NSString *command, NSString **errorOut) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        if (errorOut) *errorOut = PadL(@"无法创建系统通信连接。", @"Unable to open boot service socket.");
        return nil;
    }

    struct timeval tv = { .tv_sec = 2, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strlcpy(addr.sun_path, PAD_BOOTD_SOCK_PATH, sizeof(addr.sun_path));

    while (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        if (errno == EINTR) continue;
        close(fd);
        if (errorOut) *errorOut = PadL(@"引导切换服务未就绪，请稍后重试。", @"Boot switch service is not ready.");
        return nil;
    }

    NSString *line = [command stringByAppendingString:@"\n"];
    NSData *payload = [line dataUsingEncoding:NSUTF8StringEncoding];
    const uint8_t *bytes = (const uint8_t *)payload.bytes;
    size_t totalWritten = 0;
    while (totalWritten < payload.length) {
        ssize_t written = write(fd, bytes + totalWritten, payload.length - totalWritten);
        if (written < 0) {
            if (errno == EINTR) continue;
            close(fd);
            if (errorOut) *errorOut = PadL(@"发送切换指令失败。", @"Failed to send switch command.");
            return nil;
        }
        if (written == 0) {
            close(fd);
            if (errorOut) *errorOut = PadL(@"发送切换指令失败。", @"Failed to send switch command.");
            return nil;
        }
        totalWritten += (size_t)written;
    }

    char buf[512];
    size_t totalRead = 0;
    while (totalRead < sizeof(buf) - 1) {
        ssize_t n = read(fd, buf + totalRead, sizeof(buf) - 1 - totalRead);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        totalRead += (size_t)n;
        if (memchr(buf, '\n', totalRead) != NULL) break;
    }
    close(fd);
    if (totalRead == 0) {
        if (errorOut) *errorOut = PadL(@"引导服务未返回结果。", @"No response from boot service.");
        return nil;
    }
    buf[totalRead] = '\0';
    NSString *reply = [[NSString stringWithUTF8String:buf]
        stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if ([reply hasPrefix:@"ERR"]) {
        if (errorOut) *errorOut = [reply substringFromIndex:MIN((NSUInteger)4, reply.length)];
        return nil;
    }
    return reply;
}

static PadBatteryMetrics PadReadBatteryMetrics(void) {
    PadBatteryMetrics m;
    memset(&m, 0, sizeof(m));
    m.percent = -1;
    m.temp_deci_c = INT32_MIN;

    /* 优先读取 IORegistry IOPMPowerSource 获取完整电压、电流与温度 */
    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPMPowerSource"));
    if (svc != IO_OBJECT_NULL) {
        CFMutableDictionaryRef props = NULL;
        if (IORegistryEntryCreateCFProperties(svc, &props, kCFAllocatorDefault, 0) == KERN_SUCCESS && props) {
            NSDictionary *dict = CFBridgingRelease(props);
            NSNumber *cur = [dict[@"CurrentCapacity"] isKindOfClass:[NSNumber class]] ? dict[@"CurrentCapacity"] : nil;
            NSNumber *max = [dict[@"MaxCapacity"] isKindOfClass:[NSNumber class]] ? dict[@"MaxCapacity"] : nil;
            if (cur && max && max.intValue > 0) {
                m.percent = opd2404_clamp_percent(cur.intValue, max.intValue);
            }
            NSNumber *ext = [dict[@"ExternalConnected"] isKindOfClass:[NSNumber class]] ? dict[@"ExternalConnected"] : nil;
            NSNumber *chg = [dict[@"IsCharging"] isKindOfClass:[NSNumber class]] ? dict[@"IsCharging"] : nil;
            NSNumber *full = [dict[@"FullyCharged"] isKindOfClass:[NSNumber class]] ? dict[@"FullyCharged"] : nil;
            NSNumber *volt = [dict[@"Voltage"] isKindOfClass:[NSNumber class]] ? dict[@"Voltage"] : nil;
            NSNumber *amp = [dict[@"InstantAmperage"] isKindOfClass:[NSNumber class]]
                                ? dict[@"InstantAmperage"]
                                : ([dict[@"Amperage"] isKindOfClass:[NSNumber class]] ? dict[@"Amperage"] : nil);
            NSNumber *temp = [dict[@"Temperature"] isKindOfClass:[NSNumber class]] ? dict[@"Temperature"] : nil;
            m.external_power = ext.boolValue;
            m.is_charging = chg.boolValue;
            m.fully_charged = full.boolValue;
            if (volt) m.voltage_mv = volt.intValue;
            if (amp) m.current_ma = amp.intValue;
            if (temp) m.temp_deci_c = opd2404_normalize_battery_temp_deci_c(temp.intValue);
        }
        IOObjectRelease(svc);
    }

    /* 缺失百分比时回退标准 IOPSCopyPowerSourcesInfo */
    if (m.percent < 0) {
        CFTypeRef blob = IOPSCopyPowerSourcesInfo();
        if (blob) {
            CFArrayRef list = IOPSCopyPowerSourcesList(blob);
            if (list && CFArrayGetCount(list) > 0) {
                CFDictionaryRef desc = IOPSGetPowerSourceDescription(blob, CFArrayGetValueAtIndex(list, 0));
                if (desc) {
                    NSNumber *cur = (__bridge NSNumber *)CFDictionaryGetValue(desc, CFSTR(kIOPSCurrentCapacityKey));
                    NSNumber *max = (__bridge NSNumber *)CFDictionaryGetValue(desc, CFSTR(kIOPSMaxCapacityKey));
                    NSNumber *chg = (__bridge NSNumber *)CFDictionaryGetValue(desc, CFSTR(kIOPSIsChargingKey));
                    if ([cur isKindOfClass:[NSNumber class]] && [max isKindOfClass:[NSNumber class]]) {
                        m.percent = opd2404_clamp_percent(cur.intValue, max.intValue);
                    }
                    if ([chg isKindOfClass:[NSNumber class]]) {
                        m.is_charging = chg.boolValue;
                    }
                }
            }
            if (list) CFRelease(list);
            CFRelease(blob);
        }
    }
    return m;
}

static PadCpuTicks PadReadCpuTicks(void) {
    PadCpuTicks ticks;
    memset(&ticks, 0, sizeof(ticks));
    host_cpu_load_info_data_t info;
    mach_msg_type_number_t count = HOST_CPU_LOAD_INFO_COUNT;
    mach_port_t host = mach_host_self();
    if (host_statistics(host, HOST_CPU_LOAD_INFO, (host_info_t)&info, &count) == KERN_SUCCESS) {
        ticks.user = info.cpu_ticks[CPU_STATE_USER];
        ticks.system = info.cpu_ticks[CPU_STATE_SYSTEM];
        ticks.idle = info.cpu_ticks[CPU_STATE_IDLE];
        ticks.nice = info.cpu_ticks[CPU_STATE_NICE];
        ticks.valid = true;
    }
    mach_port_deallocate(mach_task_self(), host);
    return ticks;
}

static NSString *PadMemorySummary(void) {
    uint64_t totalBytes = 0;
    size_t len = sizeof(totalBytes);
    if (sysctlbyname("hw.memsize", &totalBytes, &len, NULL, 0) != 0 || totalBytes == 0) {
        return nil;
    }
    vm_statistics64_data_t vm;
    mach_msg_type_number_t count = HOST_VM_INFO64_COUNT;
    vm_size_t pageSize = 16384;
    mach_port_t host = mach_host_self();
    host_page_size(host, &pageSize);
    kern_return_t kr = host_statistics64(host, HOST_VM_INFO64, (host_info64_t)&vm, &count);
    mach_port_deallocate(mach_task_self(), host);
    if (kr == KERN_SUCCESS) {
        uint64_t usedBytes = ((uint64_t)vm.active_count + (uint64_t)vm.wire_count +
                              (uint64_t)vm.compressor_page_count) * (uint64_t)pageSize;
        double usedGiB = (double)usedBytes / (1024.0 * 1024.0 * 1024.0);
        double totalGiB = (double)totalBytes / (1024.0 * 1024.0 * 1024.0);
        return [NSString stringWithFormat:PadL(@"内存 %.1f / %.1f GB", @"Memory %.1f / %.1f GB"),
                                           usedGiB, totalGiB];
    }
    double totalGiB = (double)totalBytes / (1024.0 * 1024.0 * 1024.0);
    return [NSString stringWithFormat:PadL(@"内存 %.1f GB", @"Memory %.1f GB"), totalGiB];
}

static NSString *PadThermalLabel(void) {
    switch ([NSProcessInfo processInfo].thermalState) {
        case NSProcessInfoThermalStateFair:
            return PadL(@"偏暖", @"Fair");
        case NSProcessInfoThermalStateSerious:
            return PadL(@"较热", @"Serious");
        case NSProcessInfoThermalStateCritical:
            return PadL(@"过热", @"Critical");
        case NSProcessInfoThermalStateNominal:
        default:
            return PadL(@"正常", @"Nominal");
    }
}

static NSString *PadBatterySummaryText(const PadBatteryMetrics *m) {
    if (!m || m->percent < 0) return nil;
    PadBatteryDerived d = opd2404_derive_battery(m);
    NSMutableArray<NSString *> *parts = [NSMutableArray array];

    if (m->fully_charged && m->external_power) {
        [parts addObject:[NSString stringWithFormat:PadL(@"电量 %d%% · 已充满", @"Battery %d%% · Full"), m->percent]];
    } else if (m->is_charging) {
        if (d.fast_charge) {
            [parts addObject:[NSString stringWithFormat:PadL(@"电量 %d%% · 快充中", @"Battery %d%% · Fast Charging"), m->percent]];
        } else {
            [parts addObject:[NSString stringWithFormat:PadL(@"电量 %d%% · 充电中", @"Battery %d%% · Charging"), m->percent]];
        }
    } else {
        [parts addObject:[NSString stringWithFormat:PadL(@"电量 %d%%", @"Battery %d%%"), m->percent]];
    }

    if (d.power_deci_w > 0) {
        NSString *sign = m->is_charging ? @"+" : @"-";
        [parts addObject:[NSString stringWithFormat:@"%@%.1f W", sign, d.power_deci_w / 10.0]];
    }
    if (d.valid_temp) {
        [parts addObject:[NSString stringWithFormat:@"%.1f°C", d.temp_deci_c / 10.0]];
    }
    return [parts componentsJoinedByString:@" · "];
}

static PadChargerDetail PadReadChargerDetail(void) {
    PadChargerDetail out;
    memset(&out, 0, sizeof(out));
    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPMPowerSource"));
    if (svc == IO_OBJECT_NULL) return out;
    CFMutableDictionaryRef props = NULL;
    if (IORegistryEntryCreateCFProperties(svc, &props, kCFAllocatorDefault, 0) == KERN_SUCCESS && props) {
        NSDictionary *dict = CFBridgingRelease(props);
        NSDictionary *cc = [dict[@"CaihongCharger"] isKindOfClass:[NSDictionary class]] ? dict[@"CaihongCharger"] : nil;
        if (cc) {
            NSNumber *mode = [cc[@"Mode"] isKindOfClass:[NSNumber class]] ? cc[@"Mode"] : nil;
            NSNumber *fastEn = [cc[@"FastChargeEnabled"] isKindOfClass:[NSNumber class]] ? cc[@"FastChargeEnabled"] : nil;
            NSNumber *thermSusp = [cc[@"ThermalSuspended"] isKindOfClass:[NSNumber class]] ? cc[@"ThermalSuspended"] : nil;
            NSNumber *usbMv = [cc[@"UsbVoltageMV"] isKindOfClass:[NSNumber class]] ? cc[@"UsbVoltageMV"] : nil;
            NSNumber *usbMa = [cc[@"UsbCurrentMA"] isKindOfClass:[NSNumber class]] ? cc[@"UsbCurrentMA"] : nil;
            if (mode) out.protocol = opd2404_charger_protocol_from_mode(mode.intValue);
            out.fast_charge_enabled = fastEn ? fastEn.boolValue : NO;
            out.thermal_suspended = thermSusp ? thermSusp.boolValue : NO;
            if (usbMv) out.usb_voltage_mv = usbMv.intValue;
            if (usbMa) out.usb_current_ma = usbMa.intValue;
            out.valid = (out.protocol != PAD_CHG_PROTO_NONE || out.usb_voltage_mv > 0 || out.thermal_suspended);
        }
        NSDictionary *ad = [dict[@"AdapterDetails"] isKindOfClass:[NSDictionary class]] ? dict[@"AdapterDetails"] : nil;
        if (ad) {
            NSNumber *watts = [ad[@"Watts"] isKindOfClass:[NSNumber class]] ? ad[@"Watts"] : nil;
            NSNumber *adMv = [ad[@"AdapterVoltage"] isKindOfClass:[NSNumber class]] ? ad[@"AdapterVoltage"] : nil;
            NSNumber *adMa = [ad[@"Current"] isKindOfClass:[NSNumber class]] ? ad[@"Current"] : nil;
            if (watts && watts.intValue > 0) out.adapter_watts = watts.intValue;
            if (out.usb_voltage_mv <= 0 && adMv && adMv.intValue > 0) out.usb_voltage_mv = adMv.intValue;
            if (out.usb_current_ma <= 0 && adMa && adMa.intValue > 0) out.usb_current_ma = adMa.intValue;
            if (out.adapter_watts > 0 || out.usb_voltage_mv > 0) out.valid = true;
        }
    }
    IOObjectRelease(svc);
    return out;
}

static NSString *PadChargerSummaryText(const PadBatteryMetrics *m, const PadChargerDetail *chg) {
    if (!m || !m->external_power || !chg || !chg->valid) return nil;
    NSMutableArray<NSString *> *parts = [NSMutableArray array];
    const char *protoLabel = opd2404_charger_protocol_label(chg->protocol, PadPrefersChinese());
    [parts addObject:[NSString stringWithUTF8String:protoLabel]];

    if (chg->usb_voltage_mv > 0 && chg->usb_current_ma > 0) {
        [parts addObject:[NSString stringWithFormat:@"%.1fV %.2fA",
                          chg->usb_voltage_mv / 1000.0, chg->usb_current_ma / 1000.0]];
    } else if (chg->adapter_watts > 0) {
        [parts addObject:[NSString stringWithFormat:@"%d W", chg->adapter_watts]];
    }

    if (chg->thermal_suspended) {
        [parts addObject:PadL(@"温控暂停充电", @"Thermal Hold")];
    } else if (opd2404_charger_is_bypass_or_hold(m, chg)) {
        [parts addObject:PadL(@"旁路直供", @"Bypass Power")];
    }
    return [NSString stringWithFormat:PadL(@"充电协议：%@", @"Charger: %@"),
                                      [parts componentsJoinedByString:@" · "]];
}

static NSString *PadCpuFreqSummaryText(void) {
    NSString *raw = PadReadSysctlString("hw.opd2404_cpufreq_status", 2048);
    PadCpuFreqSummary freq;
    if (!raw || !opd2404_parse_cpufreq_summary(raw.UTF8String, &freq)) {
        return nil;
    }
    NSMutableArray<NSString *> *parts = [NSMutableArray array];
    if (freq.min_mhz > 0 && freq.max_mhz > freq.min_mhz) {
        [parts addObject:[NSString stringWithFormat:PadL(@"CPU 频率 %.2f–%.2f GHz", @"CPU Freq %.2f–%.2f GHz"),
                          freq.min_mhz / 1000.0, freq.max_mhz / 1000.0]];
    } else if (freq.max_mhz > 0) {
        [parts addObject:[NSString stringWithFormat:PadL(@"CPU 频率 %.2f GHz", @"CPU Freq %.2f GHz"),
                          freq.max_mhz / 1000.0]];
    }
    if (freq.l3_mhz > 0) {
        [parts addObject:[NSString stringWithFormat:@"L3 %.2f GHz", freq.l3_mhz / 1000.0]];
    }
    if (freq.active_gaming > 0) {
        [parts addObject:PadL(@"性能调度", @"Performance")];
    } else if (freq.ui_boost > 0) {
        [parts addObject:PadL(@"界面加速", @"UI Boost")];
    }
    return parts.count > 0 ? [parts componentsJoinedByString:@" · "] : nil;
}

static BOOL PadOskFocusModeEnabled(void) {
    CFPreferencesAppSynchronize(CFSTR(OPD2404_OSK_PREFS_DOMAIN));
    id val = CFBridgingRelease(CFPreferencesCopyAppValue(CFSTR(OPD2404_OSK_PREFS_MODE_KEY),
                                                         CFSTR(OPD2404_OSK_PREFS_DOMAIN)));
    if ([val isKindOfClass:[NSString class]]) {
        return [(NSString *)val isEqualToString:@"focus"] || [(NSString *)val isEqualToString:@"on-demand"];
    }
    /* 已安装原生触控输入法时默认按需随输入框焦点自动升降 */
    return (access(PAD_TOUCH_IME_PATH, F_OK) == 0);
}

static void PadSetOskFocusModeEnabled(BOOL focusMode) {
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREFS_MODE_KEY),
                             focusMode ? CFSTR("focus") : CFSTR("always"),
                             CFSTR(OPD2404_OSK_PREFS_DOMAIN));
    CFPreferencesAppSynchronize(CFSTR(OPD2404_OSK_PREFS_DOMAIN));
    notify_post(OPD2404_OSK_NOTIFY_NAME);
}

static BOOL PadAutoRotateIsLocked(void) {
    CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_PREFS_DOMAIN));
    Boolean valid = false;
    Boolean locked = CFPreferencesGetAppBooleanValue(CFSTR(OPD2404_ROTATE_PREFS_KEY),
                                                     CFSTR(OPD2404_ROTATE_PREFS_DOMAIN), &valid);
    /* 与 pad-rotated 保持一致：未显式解锁前默认锁定横屏，避免脱离键盘时误转竖屏 */
    return !valid || locked;
}

static int PadAutoRotateLockedDegrees(void) {
    CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_PREFS_DOMAIN));
    Boolean valid = false;
    CFIndex deg = CFPreferencesGetAppIntegerValue(CFSTR(OPD2404_ROTATE_PREFS_DEGREES_KEY),
                                                  CFSTR(OPD2404_ROTATE_PREFS_DOMAIN), &valid);
    if (valid && opd2404_rotate_deg_is_valid((int)deg)) {
        return (int)deg;
    }
    return -1;
}

static int PadCurrentBuiltinRotationDegrees(void) {
    CGDirectDisplayID ids[16];
    uint32_t count = 0;
    CGDirectDisplayID target = kCGNullDirectDisplay;
    if (CGGetOnlineDisplayList(16, ids, &count) == kCGErrorSuccess) {
        for (uint32_t i = 0; i < count; ++i) {
            if (CGDisplayIsBuiltin(ids[i])) {
                target = ids[i];
                break;
            }
        }
    }
    if (target == kCGNullDirectDisplay) target = CGMainDisplayID();
    int deg = (((int)(CGDisplayRotation(target) + 0.5)) % 360 + 360) % 360;
    return opd2404_rotate_deg_is_valid(deg) ? deg : 0;
}

static void PadSetAutoRotateMode(BOOL locked, int lockedDegrees) {
    CFPreferencesSetAppValue(CFSTR(OPD2404_ROTATE_PREFS_KEY),
                             locked ? kCFBooleanTrue : kCFBooleanFalse,
                             CFSTR(OPD2404_ROTATE_PREFS_DOMAIN));
    if (locked && opd2404_rotate_deg_is_valid(lockedDegrees)) {
        CFNumberRef num = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &lockedDegrees);
        if (num) {
            CFPreferencesSetAppValue(CFSTR(OPD2404_ROTATE_PREFS_DEGREES_KEY), num,
                                     CFSTR(OPD2404_ROTATE_PREFS_DOMAIN));
            CFRelease(num);
        }
    } else {
        CFPreferencesSetAppValue(CFSTR(OPD2404_ROTATE_PREFS_DEGREES_KEY), NULL,
                                 CFSTR(OPD2404_ROTATE_PREFS_DOMAIN));
    }
    CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_PREFS_DOMAIN));
    notify_post(OPD2404_ROTATE_NOTIFY_NAME);
}

static void PadPostOskLayoutMode(NSString *modeKey) {
    if (!modeKey.length) return;
    uint64_t cmd = opd2404_osk_command_for_mode_key(modeKey.UTF8String);
    int token = -1;
    if (notify_register_check(OPD2404_OSK_MODE_NOTIFY_NAME, &token) == NOTIFY_STATUS_OK && token >= 0) {
        notify_set_state(token, cmd);
        notify_post(OPD2404_OSK_MODE_NOTIFY_NAME);
        notify_cancel(token);
    } else {
        notify_post(OPD2404_OSK_MODE_NOTIFY_NAME);
    }
}

/* 滚动事件发送者分类缓存（16 槽环形缓存，避免每次滚轮都遍历 IORegistry） */
typedef struct {
    uint64_t sender_id;
    bool is_trackpad;
    bool used;
} PadSenderCacheEntry;

typedef struct {
    BOOL reverseMouse;
    BOOL reverseTrackpad;
    PadSenderCacheEntry cache[16];
    unsigned nextSlot;
    CFMachPortRef tapPort;
} PadScrollTapContext;

static BOOL PadLookupSenderIsTrackpad(PadScrollTapContext *ctx, uint64_t senderId,
                                      BOOL continuous, BOOL hasPhase) {
    if (senderId != 0) {
        for (unsigned i = 0; i < 16; ++i) {
            if (ctx->cache[i].used && ctx->cache[i].sender_id == senderId) {
                return ctx->cache[i].is_trackpad;
            }
        }
    }
    char accelBuf[64] = {0};
    char classBuf[64] = {0};
    if (senderId != 0) {
        io_service_t entry = IOServiceGetMatchingService(kIOMainPortDefault, IORegistryEntryIDMatching(senderId));
        if (entry != IO_OBJECT_NULL) {
            id accel = CFBridgingRelease(IORegistryEntrySearchCFProperty(
                entry, kIOServicePlane, CFSTR("HIDScrollAccelerationType"), kCFAllocatorDefault,
                kIORegistryIterateRecursively | kIORegistryIterateParents));
            if ([accel isKindOfClass:[NSString class]]) {
                strlcpy(accelBuf, [(NSString *)accel UTF8String], sizeof(accelBuf));
            }
            io_name_t cls = {0};
            if (IOObjectGetClass(entry, cls) == KERN_SUCCESS) {
                strlcpy(classBuf, cls, sizeof(classBuf));
            }
            IOObjectRelease(entry);
        }
    }
    bool isTrackpad = opd2404_classify_trackpad(accelBuf[0] ? accelBuf : NULL,
                                                classBuf[0] ? classBuf : NULL,
                                                continuous, hasPhase);
    if (senderId != 0) {
        unsigned slot = ctx->nextSlot % 16;
        ctx->nextSlot = (slot + 1) % 16;
        ctx->cache[slot].sender_id = senderId;
        ctx->cache[slot].is_trackpad = isTrackpad;
        ctx->cache[slot].used = true;
    }
    return isTrackpad;
}

static CGEventRef PadScrollEventTapCallback(CGEventTapProxy proxy, CGEventType type,
                                            CGEventRef event, void *refcon) {
    (void)proxy;
    PadScrollTapContext *ctx = (PadScrollTapContext *)refcon;
    if (!ctx) return event;
    if (type == kCGEventTapDisabledByTimeout || type == kCGEventTapDisabledByUserInput) {
        if (ctx->tapPort) CGEventTapEnable(ctx->tapPort, true);
        return event;
    }
    if (type != kCGEventScrollWheel) return event;
    if (!ctx->reverseMouse && !ctx->reverseTrackpad) return event;

    uint64_t senderId = 0;
    const void *hid = NULL;
    if (gCopyHidEvent && gGetSenderID) {
        hid = gCopyHidEvent(event);
        if (hid) senderId = gGetSenderID(hid);
    }
    BOOL continuous = CGEventGetIntegerValueField(event, kCGScrollWheelEventIsContinuous) != 0;
    BOOL hasPhase = CGEventGetIntegerValueField(event, kCGScrollWheelEventScrollPhase) != 0 ||
                    CGEventGetIntegerValueField(event, kCGScrollWheelEventMomentumPhase) != 0;
    BOOL isTrackpad = PadLookupSenderIsTrackpad(ctx, senderId, continuous, hasPhase);

    if (opd2404_should_reverse_scroll(isTrackpad, ctx->reverseMouse, ctx->reverseTrackpad)) {
        int64_t d1 = CGEventGetIntegerValueField(event, kCGScrollWheelEventDeltaAxis1);
        int64_t d2 = CGEventGetIntegerValueField(event, kCGScrollWheelEventDeltaAxis2);
        double f1 = CGEventGetDoubleValueField(event, kCGScrollWheelEventFixedPtDeltaAxis1);
        double f2 = CGEventGetDoubleValueField(event, kCGScrollWheelEventFixedPtDeltaAxis2);
        int64_t p1 = CGEventGetIntegerValueField(event, kCGScrollWheelEventPointDeltaAxis1);
        int64_t p2 = CGEventGetIntegerValueField(event, kCGScrollWheelEventPointDeltaAxis2);

        CGEventSetIntegerValueField(event, kCGScrollWheelEventDeltaAxis1, -d1);
        CGEventSetIntegerValueField(event, kCGScrollWheelEventDeltaAxis2, -d2);
        CGEventSetDoubleValueField(event, kCGScrollWheelEventFixedPtDeltaAxis1, -f1);
        CGEventSetDoubleValueField(event, kCGScrollWheelEventFixedPtDeltaAxis2, -f2);
        CGEventSetIntegerValueField(event, kCGScrollWheelEventPointDeltaAxis1, -p1);
        CGEventSetIntegerValueField(event, kCGScrollWheelEventPointDeltaAxis2, -p2);

        if (hid && gGetHidFloat && gSetHidFloat) {
            const uint32_t kScrollX = (6u << 16) | 0u;
            const uint32_t kScrollY = (6u << 16) | 1u;
            gSetHidFloat(hid, kScrollX, -gGetHidFloat(hid, kScrollX));
            gSetHidFloat(hid, kScrollY, -gGetHidFloat(hid, kScrollY));
        }
    }
    if (hid) CFRelease(hid);
    return event;
}

static NSImage *PadCreateMenuBarIcon(void) {
    NSSize size = NSMakeSize(18.0, 18.0);
    NSImage *image = [NSImage imageWithSize:size flipped:NO drawingHandler:^BOOL(NSRect dstRect) {
        (void)dstRect;
        [[NSColor labelColor] setStroke];
        [[NSColor labelColor] setFill];

        // 极简平板外框
        NSBezierPath *frame = [NSBezierPath bezierPathWithRoundedRect:NSMakeRect(1.5, 3.0, 15.0, 12.0)
                                                              xRadius:2.2
                                                              yRadius:2.2];
        frame.lineWidth = 1.4;
        [frame stroke];

        // 中央双向切换箭头
        NSBezierPath *arrows = [NSBezierPath bezierPath];
        arrows.lineWidth = 1.3;
        arrows.lineCapStyle = NSLineCapStyleRound;
        arrows.lineJoinStyle = NSLineJoinStyleRound;

        [arrows moveToPoint:NSMakePoint(5.2, 10.6)];
        [arrows lineToPoint:NSMakePoint(12.6, 10.6)];
        [arrows lineToPoint:NSMakePoint(10.6, 12.3)];

        [arrows moveToPoint:NSMakePoint(12.8, 7.4)];
        [arrows lineToPoint:NSMakePoint(5.4, 7.4)];
        [arrows lineToPoint:NSMakePoint(7.4, 5.7)];
        [arrows stroke];

        return YES;
    }];
    image.template = YES;
    return image;
}

@interface PadCompanionController : NSObject <NSApplicationDelegate, NSMenuDelegate>
@property (nonatomic, strong) NSStatusItem *statusItem;
@property (nonatomic, strong) NSMenu *menu;
@property (nonatomic, copy) NSString *currentNextTarget;
@property (nonatomic, strong) NSTimer *liveTimer;
@property (nonatomic, assign) BOOL keepAwakeActive;
@property (nonatomic, assign) IOPMAssertionID keepAwakeAssertion;
@property (nonatomic, assign) BOOL showLiveTelemetry;
@property (nonatomic, assign) PadCpuTicks lastCpuTicks;
@property (nonatomic, assign) int lastCpuPercent;
@property (nonatomic, assign) CFRunLoopSourceRef scrollRunLoopSource;
@property (nonatomic, assign) BOOL checkingUpdate;
@property (nonatomic, assign) BOOL updatingOnline;
@property (nonatomic, assign) int otaPercent;
@property (nonatomic, copy) NSString *otaStage;
@property (nonatomic, strong) NSTimer *otaPollTimer;
@property (nonatomic, assign) PadUpdateState lastUpdateState;
@property (nonatomic, copy) NSString *lastCheckedTag;
@property (nonatomic, copy) NSString *lastCheckedUrl;
@property (nonatomic, assign) BOOL lastCheckedPrerelease;
@property (nonatomic, assign) BOOL allowPrereleaseUpdates;
@property (nonatomic, assign) BOOL autoFitRotatedWindows;
@property (nonatomic, copy) NSString *oskLayoutMode;
@property (nonatomic, strong) dispatch_queue_t axQueue;
@end

@implementation PadCompanionController {
    PadScrollTapContext _scrollCtx;
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    PadLoadDynamicSymbols();
    memset(&_scrollCtx, 0, sizeof(_scrollCtx));
    self.axQueue = dispatch_queue_create("org.opd2404.companion.ax", DISPATCH_QUEUE_SERIAL);
    self.lastCpuPercent = -1;
    self.lastCpuTicks = PadReadCpuTicks();

    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
    self.statusItem.button.image = PadCreateMenuBarIcon();
    self.statusItem.button.imagePosition = NSImageLeft;
    self.statusItem.button.toolTip = PadL(@"一加平板 Pro 控制与切换", @"OnePlus Pad Pro Control & Boot Switch");

    self.menu = [[NSMenu alloc] initWithTitle:@""];
    self.menu.delegate = self;
    self.statusItem.menu = self.menu;

    NSUserDefaults *defaults = [NSUserDefaults standardUserDefaults];
    if ([defaults boolForKey:@OPD2404_COMPANION_PREF_KEEP_AWAKE]) {
        [self setKeepAwakeEnabled:YES persist:NO];
    }
    self.showLiveTelemetry = [defaults boolForKey:@OPD2404_COMPANION_PREF_SHOW_LIVE_TEXT];
    self.allowPrereleaseUpdates = [defaults boolForKey:@OPD2404_COMPANION_PREF_BETA_CHANNEL];
    if ([defaults objectForKey:@OPD2404_COMPANION_PREF_FIT_WINDOWS] != nil) {
        self.autoFitRotatedWindows = [defaults boolForKey:@OPD2404_COMPANION_PREF_FIT_WINDOWS];
    } else {
        self.autoFitRotatedWindows = YES;
    }
    NSString *savedOskLayout = [defaults stringForKey:@OPD2404_COMPANION_PREF_OSK_LAYOUT];
    self.oskLayoutMode = savedOskLayout.length > 0 ? savedOskLayout : @"docked";
    _scrollCtx.reverseMouse = [defaults boolForKey:@OPD2404_COMPANION_PREF_REV_MOUSE];
    _scrollCtx.reverseTrackpad = [defaults boolForKey:@OPD2404_COMPANION_PREF_REV_TRACKPAD];
    if ((_scrollCtx.reverseMouse || _scrollCtx.reverseTrackpad) && ![self syncScrollTapWithPrompt:NO]) {
        _scrollCtx.reverseMouse = NO;
        _scrollCtx.reverseTrackpad = NO;
    }

    [[NSDistributedNotificationCenter defaultCenter]
        addObserver:self
           selector:@selector(handleDisplayRotatedNotification:)
               name:@OPD2404_ROTATE_DID_CHANGE_NOTIFY
             object:nil];

    [self updateLiveTimer];
    [self refreshStatusBarTitle];
    [self rebuildMenu];

    /* 开机静默检测一次 GitHub 最新版本，不弹窗打扰 */
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(8 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [weakSelf checkUpdatesSilently:YES];
    });
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    (void)notification;
    [[NSDistributedNotificationCenter defaultCenter] removeObserver:self];
    [self.liveTimer invalidate];
    self.liveTimer = nil;
    [self.otaPollTimer invalidate];
    self.otaPollTimer = nil;
    [self setKeepAwakeEnabled:NO persist:NO];
    [self teardownScrollTap];
}

- (void)setKeepAwakeEnabled:(BOOL)enabled persist:(BOOL)persist {
    if (enabled == self.keepAwakeActive) {
        if (persist) {
            [[NSUserDefaults standardUserDefaults] setBool:enabled forKey:@OPD2404_COMPANION_PREF_KEEP_AWAKE];
        }
        return;
    }
    if (enabled) {
        IOPMAssertionID aid = kIOPMNullAssertionID;
        IOReturn rc = IOPMAssertionCreateWithName(
            kIOPMAssertPreventUserIdleDisplaySleep,
            kIOPMAssertionLevelOn,
            CFSTR("PadCompanion Keep Awake"),
            &aid);
        if (rc == kIOReturnSuccess && aid != kIOPMNullAssertionID) {
            self.keepAwakeAssertion = aid;
            self.keepAwakeActive = YES;
        }
    } else {
        if (self.keepAwakeAssertion != kIOPMNullAssertionID) {
            if (IOPMAssertionRelease(self.keepAwakeAssertion) == kIOReturnSuccess) {
                self.keepAwakeAssertion = kIOPMNullAssertionID;
                self.keepAwakeActive = NO;
            }
        } else {
            self.keepAwakeActive = NO;
        }
    }
    if (persist) {
        [[NSUserDefaults standardUserDefaults] setBool:self.keepAwakeActive forKey:@OPD2404_COMPANION_PREF_KEEP_AWAKE];
    }
}

- (void)teardownScrollTap {
    if (self.scrollRunLoopSource) {
        CFRunLoopRemoveSource(CFRunLoopGetMain(), self.scrollRunLoopSource, kCFRunLoopCommonModes);
        CFRelease(self.scrollRunLoopSource);
        self.scrollRunLoopSource = NULL;
    }
    if (_scrollCtx.tapPort) {
        CGEventTapEnable(_scrollCtx.tapPort, false);
        CFMachPortInvalidate(_scrollCtx.tapPort);
        CFRelease(_scrollCtx.tapPort);
        _scrollCtx.tapPort = NULL;
    }
}

- (BOOL)syncScrollTapWithPrompt:(BOOL)promptUser {
    BOOL needTap = _scrollCtx.reverseMouse || _scrollCtx.reverseTrackpad;
    if (!needTap) {
        [self teardownScrollTap];
        return YES;
    }
    if (_scrollCtx.tapPort) {
        CGEventTapEnable(_scrollCtx.tapPort, true);
        return YES;
    }
    if (gAxTrusted && !gAxTrusted()) {
        if (promptUser) {
            [NSApp activateIgnoringOtherApps:YES];
            NSString *appPath = [NSProcessInfo processInfo].arguments.firstObject ?: @"/private/var/ngpu/bin/pad-companion";
            NSAlert *alert = [[NSAlert alloc] init];
            alert.alertStyle = NSAlertStyleInformational;
            alert.messageText = PadL(@"需要辅助功能权限以分别反转滚动方向",
                                     @"Accessibility Permission Required for Scroll Direction");
            alert.informativeText = [NSString stringWithFormat:
                PadL(@"独立控制外接鼠标与触控板滚轮方向需要辅助功能权限。\n\n操作步骤：\n1. 点击下方“打开系统设置”进入“隐私与安全性 > 辅助功能”；\n2. 勾选列表中的 PadCompanion（若未出现，点左下角“+”添加：%@）；\n3. 授权完成后，重新点击状态栏中的反转滚动开关即可生效。",
                     @"Controlling mouse and trackpad scroll directions independently requires Accessibility permission.\n\nSteps:\n1. Click Open Settings to go to Privacy & Security > Accessibility;\n2. Enable PadCompanion (if missing, click '+' and add: %@);\n3. Toggle Reverse Mouse/Trackpad Scroll again to activate."),
                appPath];
            [alert addButtonWithTitle:PadL(@"打开系统设置", @"Open Settings")];
            [alert addButtonWithTitle:PadL(@"稍后", @"Later")];
            if ([alert runModal] == NSAlertFirstButtonReturn) {
                NSURL *url = [NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"];
                if (url) [[NSWorkspace sharedWorkspace] openURL:url];
            }
        }
        return NO;
    }
    CFMachPortRef tap = CGEventTapCreate(
        kCGSessionEventTap,
        kCGHeadInsertEventTap,
        kCGEventTapOptionDefault,
        CGEventMaskBit(kCGEventScrollWheel),
        PadScrollEventTapCallback,
        &_scrollCtx);
    if (!tap) {
        return NO;
    }
    CFRunLoopSourceRef source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0);
    if (!source) {
        CFMachPortInvalidate(tap);
        CFRelease(tap);
        return NO;
    }
    _scrollCtx.tapPort = tap;
    self.scrollRunLoopSource = source;
    CFRunLoopAddSource(CFRunLoopGetMain(), source, kCFRunLoopCommonModes);
    CGEventTapEnable(tap, true);
    return YES;
}

- (void)updateLiveTimer {
    [self.liveTimer invalidate];
    self.liveTimer = nil;
    if (self.showLiveTelemetry) {
        __weak typeof(self) weakSelf = self;
        self.liveTimer = [NSTimer scheduledTimerWithTimeInterval:3.0
                                                         repeats:YES
                                                           block:^(NSTimer * _Nonnull timer) {
            (void)timer;
            [weakSelf refreshStatusBarTitle];
        }];
    }
}

- (void)sampleCpu {
    PadCpuTicks now = PadReadCpuTicks();
    int pct = opd2404_cpu_usage_percent(&_lastCpuTicks, &now);
    if (pct >= 0) {
        self.lastCpuPercent = pct;
    }
    if (now.valid) {
        self.lastCpuTicks = now;
    }
}

- (void)refreshStatusBarTitle {
    if (!self.showLiveTelemetry) {
        self.statusItem.button.title = @"";
        return;
    }
    [self sampleCpu];
    PadBatteryMetrics bat = PadReadBatteryMetrics();
    PadBatteryDerived d = opd2404_derive_battery(&bat);
    NSMutableArray<NSString *> *segs = [NSMutableArray array];
    if (d.power_deci_w > 0) {
        [segs addObject:[NSString stringWithFormat:@"%@%.1fW", bat.is_charging ? @"+" : @"-", d.power_deci_w / 10.0]];
    } else if (bat.percent >= 0) {
        [segs addObject:[NSString stringWithFormat:@"%d%%", bat.percent]];
    }
    if (self.lastCpuPercent >= 0) {
        [segs addObject:[NSString stringWithFormat:@"%d%%", self.lastCpuPercent]];
    }
    self.statusItem.button.title = segs.count > 0 ? [@" " stringByAppendingString:[segs componentsJoinedByString:@" · "]] : @"";
}

- (NSString *)displayNameForTarget:(NSString *)target {
    if ([target isEqualToString:@"android"]) return @"Android";
    if ([target isEqualToString:@"menu"]) return PadL(@"启动菜单", @"Boot Menu");
    if ([target isEqualToString:@"fastboot"]) return @"Fastboot";
    return @"macOS";
}

- (void)refreshBootStatus {
    NSString *err = nil;
    NSString *reply = PadBootdRequest(@"status", &err);
    self.currentNextTarget = @"none";
    if (!reply) {
        return;
    }
    for (NSString *token in [reply componentsSeparatedByCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]) {
        if ([token hasPrefix:@"next="]) {
            self.currentNextTarget = [token substringFromIndex:5];
            break;
        }
    }
}

- (NSMenuItem *)disabledInfoItem:(NSString *)title {
    NSMenuItem *item = [[NSMenuItem alloc] initWithTitle:title action:nil keyEquivalent:@""];
    item.enabled = NO;
    return item;
}

- (NSMenuItem *)toggleItem:(NSString *)title action:(SEL)action checked:(BOOL)checked {
    NSMenuItem *item = [[NSMenuItem alloc] initWithTitle:title action:action keyEquivalent:@""];
    item.target = self;
    item.state = checked ? NSControlStateValueOn : NSControlStateValueOff;
    return item;
}

- (NSMenuItem *)toggleItem:(NSString *)title symbol:(NSString *)symbol action:(SEL)action checked:(BOOL)checked {
    NSMenuItem *item = [self toggleItem:title action:action checked:checked];
    item.image = PadSymbolImage(symbol);
    return item;
}

- (void)rebuildMenu {
    [self refreshBootStatus];
    [self sampleCpu];
    [self refreshStatusBarTitle];
    [self.menu removeAllItems];

    /* 一、设备与实时硬件遥测概览 */
    NSString *ver = PadCurrentProjectVersion();
    NSString *title = ver.length > 0
        ? [NSString stringWithFormat:PadL(@"一加平板 Pro  v%@", @"OnePlus Pad Pro  v%@"), ver]
        : PadL(@"一加平板 Pro", @"OnePlus Pad Pro");
    [self.menu addItem:[self disabledInfoItem:title]];

    PadBatteryMetrics bat = PadReadBatteryMetrics();
    NSString *batteryText = PadBatterySummaryText(&bat);
    if (batteryText) {
        [self.menu addItem:[self disabledInfoItem:batteryText]];
    }

    PadChargerDetail chg = PadReadChargerDetail();
    NSString *chargerText = PadChargerSummaryText(&bat, &chg);
    if (chargerText) {
        [self.menu addItem:[self disabledInfoItem:chargerText]];
    } else if (!bat.external_power) {
        NSString *policyRaw = PadReadSysctlString(OPD2404_SYSCTL_CHARGE_POLICY_STATUS, 1024);
        PadChargePolicySummary cpHist;
        if (policyRaw && opd2404_parse_charge_policy_summary(policyRaw.UTF8String, &cpHist) &&
            (cpHist.last_proto[0] != '\0' || cpHist.last_peak_deci_w > 0)) {
            NSMutableArray<NSString *> *histParts = [NSMutableArray array];
            if (cpHist.last_proto[0] != '\0') {
                [histParts addObject:[NSString stringWithUTF8String:cpHist.last_proto]];
            }
            if (cpHist.last_peak_deci_w > 0) {
                [histParts addObject:[NSString stringWithFormat:PadL(@"峰值 %.1f W", @"Peak %.1f W"),
                                      cpHist.last_peak_deci_w / 10.0]];
            }
            NSString *histText = [NSString stringWithFormat:PadL(@"上次充电：%@", @"Last Charge: %@"),
                                                            [histParts componentsJoinedByString:@" · "]];
            [self.menu addItem:[self disabledInfoItem:histText]];
        }
    }

    NSMutableArray<NSString *> *sysParts = [NSMutableArray array];
    if (self.lastCpuPercent >= 0) {
        [sysParts addObject:[NSString stringWithFormat:@"CPU %d%%", self.lastCpuPercent]];
    }
    NSString *mem = PadMemorySummary();
    if (mem) [sysParts addObject:mem];
    if (sysParts.count > 0) {
        [self.menu addItem:[self disabledInfoItem:[sysParts componentsJoinedByString:@" · "]]];
    }

    NSString *cpuFreqText = PadCpuFreqSummaryText();
    if (cpuFreqText) {
        [self.menu addItem:[self disabledInfoItem:cpuFreqText]];
    }

    NSMutableArray<NSString *> *stateParts = [NSMutableArray array];
    NSString *thermalRaw = PadReadSysctlString("hw.opd2404_thermal_status", 2048);
    PadThermalSummary therm;
    if (thermalRaw && opd2404_parse_thermal_summary(thermalRaw.UTF8String, &therm)) {
        if (therm.has_cpu) {
            [stateParts addObject:[NSString stringWithFormat:@"CPU %.1f°C", therm.cpu_deci_c / 10.0]];
        }
        if (therm.has_gpu) {
            [stateParts addObject:[NSString stringWithFormat:@"GPU %.1f°C", therm.gpu_deci_c / 10.0]];
        }
    } else {
        [stateParts addObject:[NSString stringWithFormat:PadL(@"温控 %@", @"Thermal %@"), PadThermalLabel()]];
    }
    int panelHz = 0;
    if (PadReadSysctlInt("hw.opd2404_panel_hz", &panelHz) && panelHz > 0) {
        [stateParts addObject:[NSString stringWithFormat:@"%d Hz", panelHz]];
    }
    if ([NSProcessInfo processInfo].lowPowerModeEnabled) {
        [stateParts addObject:PadL(@"低电量模式", @"Low Power")];
    }
    [self.menu addItem:[self disabledInfoItem:[stateParts componentsJoinedByString:@" · "]]];

    NSString *pencilRaw = PadReadSysctlString(OPD2404_SYSCTL_PEN_STATUS, 1024);
    if (!pencilRaw || pencilRaw.length == 0) {
        pencilRaw = PadReadSysctlString("hw.opd2404_pencil_status", 1024);
    }
    PadPencilSummary pen;
    if (pencilRaw && opd2404_parse_pencil_summary(pencilRaw.UTF8String, &pen) && pen.attached) {
        NSString *penText = (pen.soc_percent >= 0)
            ? [NSString stringWithFormat:PadL(@"手写笔磁吸充电中 · %d%%", @"Stylus Charging · %d%%"), pen.soc_percent]
            : PadL(@"手写笔已磁吸充电", @"Stylus Attached & Charging");
        [self.menu addItem:[self disabledInfoItem:penText]];
    }

    int torchPct = 0;
    BOOL torchAvailable = PadReadSysctlInt("hw.opd2404_torch", &torchPct);
    torchPct = opd2404_torch_clamp_percent(torchPct);

    NSString *nextLabel = [NSString stringWithFormat:PadL(@"下次启动：%@", @"Next Boot: %@"),
                           [self displayNameForTarget:self.currentNextTarget]];
    [self.menu addItem:[self disabledInfoItem:nextLabel]];

    NSString *lanIp = PadLocalIpv4Address();
    if (lanIp.length > 0) {
        NSString *ipLabel = [NSString stringWithFormat:PadL(@"本机 IP：%@", @"Local IP: %@"), lanIp];
        [self.menu addItem:[self disabledInfoItem:ipLabel]];
    }

    /* 二、常用平板快捷开关 */
    [self.menu addItem:[NSMenuItem separatorItem]];

    [self.menu addItem:[self toggleItem:PadL(@"保持唤醒（防自动休眠）", @"Keep Awake (Prevent Sleep)")
                                 symbol:@"cup.and.saucer"
                                 action:@selector(actionToggleKeepAwake:)
                                checked:self.keepAwakeActive]];

    /* 屏幕方向分组控制（100% 原生 SF Symbols，中英文双语对称） */
    [self.menu addItem:[NSMenuItem separatorItem]];
    BOOL rotLocked = PadAutoRotateIsLocked();
    int lockedDeg = PadAutoRotateLockedDegrees();
    int shownDeg = PadCurrentBuiltinRotationDegrees();
    int effectiveLockedDeg = (lockedDeg >= 0) ? lockedDeg : shownDeg;

    NSMenuItem *orientHeader = [self disabledInfoItem:
        [NSString stringWithFormat:PadL(@"屏幕方向（当前 %d°）", @"Screen Orientation (%d°)"), shownDeg]];
    orientHeader.image = PadSymbolImage(@"display");
    [self.menu addItem:orientHeader];

    [self.menu addItem:[self toggleItem:PadL(@"自动旋转（跟随重力）", @"Auto-Rotate (Follow Gravity)")
                                 symbol:@"arrow.triangle.2.circlepath"
                                 action:@selector(actionSetRotateAuto:)
                                checked:!rotLocked]];

    NSMenuItem *lock0 = [self toggleItem:PadL(@"锁定横屏 (0°)", @"Lock Landscape (0°)")
                                  symbol:@"rectangle"
                                  action:@selector(actionSetRotateLockedDegrees:)
                                 checked:(rotLocked && effectiveLockedDeg == 0)];
    lock0.representedObject = @(0);
    [self.menu addItem:lock0];

    NSMenuItem *lock90 = [self toggleItem:PadL(@"切换并锁定竖屏 (90° · 接口朝下)", @"Lock Portrait (90° · Port Down)")
                                   symbol:@"rectangle.portrait"
                                   action:@selector(actionSetRotateLockedDegrees:)
                                  checked:(rotLocked && effectiveLockedDeg == 90)];
    lock90.representedObject = @(90);
    [self.menu addItem:lock90];

    NSString *moreOrientTitle = PadL(@"更多方向与窗口适应", @"More Orientations & Window Fit");
    NSMenuItem *moreOrientRoot = [[NSMenuItem alloc] initWithTitle:moreOrientTitle action:nil keyEquivalent:@""];
    moreOrientRoot.image = PadSymbolImage(@"rotate.right");
    NSMenu *moreOrientSub = [[NSMenu alloc] initWithTitle:moreOrientTitle];

    NSMenuItem *lock180 = [self toggleItem:PadL(@"倒置横屏 (180°)", @"Inverted Landscape (180°)")
                                    symbol:@"rectangle"
                                    action:@selector(actionSetRotateLockedDegrees:)
                                   checked:(rotLocked && effectiveLockedDeg == 180)];
    lock180.representedObject = @(180);
    [moreOrientSub addItem:lock180];

    NSMenuItem *lock270 = [self toggleItem:PadL(@"反向竖屏 (270° · 接口朝上)", @"Reverse Portrait (270° · Port Up)")
                                    symbol:@"rectangle.portrait"
                                    action:@selector(actionSetRotateLockedDegrees:)
                                   checked:(rotLocked && effectiveLockedDeg == 270)];
    lock270.representedObject = @(270);
    [moreOrientSub addItem:lock270];

    [moreOrientSub addItem:[NSMenuItem separatorItem]];
    [moreOrientSub addItem:[self toggleItem:PadL(@"旋屏后自动收拢越界窗口", @"Auto-Fit Off-Screen Windows After Rotation")
                                     symbol:@"macwindow.on.rectangle"
                                     action:@selector(actionToggleAutoFitWindows:)
                                    checked:self.autoFitRotatedWindows]];

    NSMenuItem *fitNowItem = [[NSMenuItem alloc] initWithTitle:PadL(@"立即收拢越界窗口", @"Fit Off-Screen Windows Now")
                                                        action:@selector(actionFitWindowsNow:)
                                                 keyEquivalent:@""];
    fitNowItem.target = self;
    fitNowItem.image = PadSymbolImage(@"rectangle.compress.vertical");
    [moreOrientSub addItem:fitNowItem];

    moreOrientRoot.submenu = moreOrientSub;
    [self.menu addItem:moreOrientRoot];
    [self.menu addItem:[NSMenuItem separatorItem]];

    /* 后置手电筒图形开关与多档亮度子菜单 */
    NSString *torchTitle = torchPct > 0
        ? [NSString stringWithFormat:PadL(@"后置手电筒（%d%%）", @"Rear Torch (%d%%)"), torchPct]
        : (torchAvailable ? PadL(@"后置手电筒（已关闭）", @"Rear Torch (Off)")
                          : PadL(@"后置手电筒", @"Rear Torch"));
    NSMenuItem *torchRoot = [[NSMenuItem alloc] initWithTitle:torchTitle action:nil keyEquivalent:@""];
    NSMenu *torchSub = [[NSMenu alloc] initWithTitle:torchTitle];

    NSString *toggleTorchTitle = torchPct > 0
        ? PadL(@"关闭手电筒", @"Turn Off Torch")
        : PadL(@"开启手电筒（50%）", @"Turn On Torch (50%)");
    NSMenuItem *torchToggleItem = [[NSMenuItem alloc] initWithTitle:toggleTorchTitle
                                                             action:@selector(actionToggleTorch:)
                                                      keyEquivalent:@""];
    torchToggleItem.target = self;
    [torchSub addItem:torchToggleItem];
    [torchSub addItem:[NSMenuItem separatorItem]];

    int currentBucket = opd2404_torch_bucket_percent(torchPct);
    static const int kTorchLevels[5] = { 25, 50, 75, 100, 0 };
    for (int i = 0; i < 5; ++i) {
        int lvl = kTorchLevels[i];
        NSString *lvlTitle = nil;
        if (lvl == 25) lvlTitle = PadL(@"微亮（25%）", @"Low (25%)");
        else if (lvl == 50) lvlTitle = PadL(@"中亮（50%）", @"Medium (50%)");
        else if (lvl == 75) lvlTitle = PadL(@"较亮（75%）", @"High (75%)");
        else if (lvl == 100) lvlTitle = PadL(@"最亮（100%）", @"Max (100%)");
        else lvlTitle = PadL(@"关闭（0%）", @"Off (0%)");

        NSMenuItem *lvlItem = [[NSMenuItem alloc] initWithTitle:lvlTitle
                                                         action:@selector(actionSetTorchLevel:)
                                                  keyEquivalent:@""];
        lvlItem.target = self;
        lvlItem.representedObject = @(lvl);
        lvlItem.state = (torchAvailable && currentBucket == lvl) ? NSControlStateValueOn : NSControlStateValueOff;
        [torchSub addItem:lvlItem];
    }
    torchRoot.submenu = torchSub;
    [self.menu addItem:torchRoot];

    NSMenuItem *toggleOsk = [[NSMenuItem alloc] initWithTitle:PadL(@"显示 / 隐藏屏幕软键盘", @"Show / Hide On-Screen Keyboard")
                                                       action:@selector(actionToggleOsk:)
                                                keyEquivalent:@""];
    toggleOsk.target = self;
    toggleOsk.image = PadSymbolImage(@"keyboard");
    [self.menu addItem:toggleOsk];

    [self.menu addItem:[self toggleItem:PadL(@"软键盘按需升降（点输入框唤出）", @"Auto-Show Keyboard on Text Focus")
                                 symbol:@"text.cursor"
                                 action:@selector(actionToggleOskFocusMode:)
                                checked:PadOskFocusModeEnabled()]];

    NSString *oskModeTitle = PadL(@"软键盘快捷形态切换", @"On-Screen Keyboard Mode");
    NSMenuItem *oskModeRoot = [[NSMenuItem alloc] initWithTitle:oskModeTitle action:nil keyEquivalent:@""];
    oskModeRoot.image = PadSymbolImage(@"rectangle.3.group");
    NSMenu *oskModeSub = [[NSMenu alloc] initWithTitle:oskModeTitle];
    NSString *curOskLayout = self.oskLayoutMode ?: @"docked";

    NSMenuItem *oskDocked = [self toggleItem:PadL(@"停靠模式", @"Docked")
                                      symbol:@"dock.rectangle"
                                      action:@selector(actionSelectOskLayoutMode:)
                                     checked:[curOskLayout isEqualToString:@"docked"]];
    oskDocked.representedObject = @"docked";
    [oskModeSub addItem:oskDocked];

    NSMenuItem *oskFloating = [self toggleItem:PadL(@"悬浮迷你", @"Floating Mini")
                                        symbol:@"pip"
                                        action:@selector(actionSelectOskLayoutMode:)
                                       checked:[curOskLayout isEqualToString:@"floating"]];
    oskFloating.representedObject = @"floating";
    [oskModeSub addItem:oskFloating];

    NSMenuItem *oskPortrait = [self toggleItem:PadL(@"竖屏自适应", @"Portrait Adaptive")
                                        symbol:@"rectangle.portrait"
                                        action:@selector(actionSelectOskLayoutMode:)
                                       checked:[curOskLayout isEqualToString:@"portrait"]];
    oskPortrait.representedObject = @"portrait";
    [oskModeSub addItem:oskPortrait];

    oskModeRoot.submenu = oskModeSub;
    [self.menu addItem:oskModeRoot];

    int macKeysVal = 0;
    if (PadReadSysctlInt(OPD2404_SYSCTL_POGO_MAC_KEYS, &macKeysVal)) {
        [self.menu addItem:[self toggleItem:PadL(@"磁吸键盘 Mac 键位归位（Command/Option）", @"Mac Keyboard Modifier Layout (Cmd/Opt)")
                                     action:@selector(actionToggleMacKeys:)
                                    checked:(macKeysVal != 0)]];
    } else {
        [self.menu addItem:[self disabledInfoItem:PadL(@"磁吸键盘 Mac 键位归位（需新版键盘驱动）",
                                                       @"Mac Keyboard Layout (Driver Update Required)")]];
    }

    int autoMinHz = 0;
    if (PadReadSysctlInt(OPD2404_SYSCTL_PANEL_AUTO_MIN, &autoMinHz)) {
        BOOL idleDrop = opd2404_panel_idle_drop_is_enabled(autoMinHz);
        NSString *hzTitle = idleDrop
            ? [NSString stringWithFormat:PadL(@"屏幕空闲自适应降频（下限 %d Hz）", @"Adaptive Idle Refresh (Min %d Hz)"), autoMinHz]
            : [NSString stringWithFormat:PadL(@"提笔防断触模式（锁定 ≥%d Hz）", @"Stylus Anti-Drop Mode (≥%d Hz)"),
                                         autoMinHz > 0 ? autoMinHz : 120];
        [self.menu addItem:[self toggleItem:hzTitle
                                     action:@selector(actionToggleIdleDrop:)
                                    checked:!idleDrop]];
    } else {
        [self.menu addItem:[self disabledInfoItem:PadL(@"提笔防断触 / 空闲降频（当前内核不支持）",
                                                       @"Stylus Anti-Drop / Idle Refresh (Unsupported Kernel)")]];
    }

    int chargeLimitPct = 100;
    if (PadReadSysctlInt(OPD2404_SYSCTL_CHARGE_LIMIT_PCT, &chargeLimitPct)) {
        int clampedLimit = opd2404_charge_limit_clamp_pct(chargeLimitPct);
        int bucketLimit = opd2404_charge_limit_bucket_pct(clampedLimit);
        NSString *limitTitle = [NSString stringWithFormat:
            PadL(@"电池养护上限（%d%%）", @"Battery Charge Limit (%d%%)"), clampedLimit];
        NSMenuItem *limitRoot = [[NSMenuItem alloc] initWithTitle:limitTitle action:nil keyEquivalent:@""];
        NSMenu *limitSub = [[NSMenu alloc] initWithTitle:limitTitle];

        NSString *policyRaw = PadReadSysctlString(OPD2404_SYSCTL_CHARGE_POLICY_STATUS, 1024);
        PadChargePolicySummary cp;
        if (policyRaw && opd2404_parse_charge_policy_summary(policyRaw.UTF8String, &cp)) {
            NSMutableArray<NSString *> *cpParts = [NSMutableArray array];
            if (cp.peak_deci_w > 0) {
                [cpParts addObject:[NSString stringWithFormat:PadL(@"峰值 %.1f W", @"Peak %.1f W"), cp.peak_deci_w / 10.0]];
            }
            if (cp.holding) {
                [cpParts addObject:PadL(@"已达上限保护中", @"Cap Hold Active")];
            }
            if (cpParts.count > 0) {
                [limitSub addItem:[self disabledInfoItem:[NSString stringWithFormat:
                    PadL(@"充电策略：%@", @"Charge Policy: %@"), [cpParts componentsJoinedByString:@" · "]]]];
                [limitSub addItem:[NSMenuItem separatorItem]];
            }
        }

        static const int kLimitPresets[3] = { 80, 90, 100 };
        for (int i = 0; i < 3; ++i) {
            int p = kLimitPresets[i];
            NSString *pTitle = nil;
            if (p == 80) pTitle = PadL(@"80%（长效养护）", @"80% (Longevity)");
            else if (p == 90) pTitle = PadL(@"90%（均衡养护）", @"90% (Balanced)");
            else pTitle = PadL(@"100%（充满无限制）", @"100% (Full Charge)");

            NSMenuItem *pItem = [[NSMenuItem alloc] initWithTitle:pTitle
                                                           action:@selector(actionSetChargeLimit:)
                                                    keyEquivalent:@""];
            pItem.target = self;
            pItem.representedObject = @(p);
            pItem.state = (bucketLimit == p) ? NSControlStateValueOn : NSControlStateValueOff;
            [limitSub addItem:pItem];
        }
        limitRoot.submenu = limitSub;
        [self.menu addItem:limitRoot];
    } else {
        [self.menu addItem:[self disabledInfoItem:PadL(@"电池养护上限（需新版充电驱动）",
                                                       @"Battery Charge Limit (Driver Update Required)")]];
    }

    int nightShiftK = 0;
    if (PadReadSysctlInt(OPD2404_SYSCTL_NIGHT_SHIFT_K, &nightShiftK)) {
        int clampedK = opd2404_night_shift_clamp_kelvin(nightShiftK);
        int bucketK = opd2404_night_shift_bucket_kelvin(clampedK);
        NSString *nsTitle = (clampedK > 0)
            ? [NSString stringWithFormat:PadL(@"夜览护眼（%dK）", @"Night Shift (%dK)"), clampedK]
            : PadL(@"夜览护眼（已关闭）", @"Night Shift (Off)");
        NSMenuItem *nsRoot = [[NSMenuItem alloc] initWithTitle:nsTitle action:nil keyEquivalent:@""];
        NSMenu *nsSub = [[NSMenu alloc] initWithTitle:nsTitle];

        static const int kNightPresets[4] = { 0, 4800, 3800, 3000 };
        for (int i = 0; i < 4; ++i) {
            int k = kNightPresets[i];
            NSString *kTitle = nil;
            if (k == 0) kTitle = PadL(@"关闭（标准色温）", @"Off (Standard)");
            else if (k == 4800) kTitle = PadL(@"4800K（柔和暖色）", @"4800K (Mild Warm)");
            else if (k == 3800) kTitle = PadL(@"3800K（舒适护眼）", @"3800K (Comfortable)");
            else kTitle = PadL(@"3000K（深度暖色）", @"3000K (Deep Warm)");

            NSMenuItem *kItem = [[NSMenuItem alloc] initWithTitle:kTitle
                                                           action:@selector(actionSetNightShift:)
                                                    keyEquivalent:@""];
            kItem.target = self;
            kItem.representedObject = @(k);
            kItem.state = (bucketK == k) ? NSControlStateValueOn : NSControlStateValueOff;
            [nsSub addItem:kItem];
        }
        nsRoot.submenu = nsSub;
        [self.menu addItem:nsRoot];
    } else {
        [self.menu addItem:[self disabledInfoItem:PadL(@"夜览护眼（需新版显示驱动）",
                                                       @"Night Shift (Display Driver Update Required)")]];
    }

    [self.menu addItem:[self toggleItem:PadL(@"反转鼠标滚动方向", @"Reverse Mouse Scroll")
                                 action:@selector(actionToggleReverseMouse:)
                                checked:_scrollCtx.reverseMouse]];

    [self.menu addItem:[self toggleItem:PadL(@"反转触控板滚动方向", @"Reverse Trackpad Scroll")
                                 action:@selector(actionToggleReverseTrackpad:)
                                checked:_scrollCtx.reverseTrackpad]];

    [self.menu addItem:[self toggleItem:PadL(@"在状态栏显示实时功耗与 CPU", @"Show Live Power & CPU in Menu Bar")
                                 action:@selector(actionToggleLiveTelemetry:)
                                checked:self.showLiveTelemetry]];

    /* 三、双系统启动切换 */
    [self.menu addItem:[NSMenuItem separatorItem]];

    NSMenuItem *toAndroid = [[NSMenuItem alloc] initWithTitle:PadL(@"重启至 Android…", @"Restart to Android…")
                                                       action:@selector(actionRestartAndroid:)
                                                keyEquivalent:@""];
    toAndroid.target = self;
    [self.menu addItem:toAndroid];

    NSMenuItem *toMenu = [[NSMenuItem alloc] initWithTitle:PadL(@"重启至启动菜单…", @"Restart to Boot Menu…")
                                                    action:@selector(actionRestartMenu:)
                                             keyEquivalent:@""];
    toMenu.target = self;
    [self.menu addItem:toMenu];

    NSMenuItem *toFastboot = [[NSMenuItem alloc] initWithTitle:PadL(@"重启至 Fastboot…", @"Restart to Fastboot…")
                                                        action:@selector(actionRestartFastboot:)
                                                 keyEquivalent:@""];
    toFastboot.target = self;
    [self.menu addItem:toFastboot];

    if (self.currentNextTarget && ![self.currentNextTarget isEqualToString:@"none"]) {
        [self.menu addItem:[NSMenuItem separatorItem]];
        NSMenuItem *clearItem = [[NSMenuItem alloc] initWithTitle:PadL(@"恢复默认启动 macOS", @"Keep Default macOS Boot")
                                                           action:@selector(actionClearNext:)
                                                    keyEquivalent:@""];
        clearItem.target = self;
        [self.menu addItem:clearItem];
    }

    /* 四、诊断、维护引导与项目更新 */
    [self.menu addItem:[NSMenuItem separatorItem]];

    NSMenuItem *diagItem = [[NSMenuItem alloc] initWithTitle:PadL(@"导出硬件诊断报告…", @"Export Hardware Diagnostics…")
                                                      action:@selector(actionExportDiagnostics:)
                                               keyEquivalent:@""];
    diagItem.target = self;
    [self.menu addItem:diagItem];

    PadMaintenancePreflight pf = {
        .state = self.lastUpdateState,
        .has_remote_tag = (self.lastCheckedTag.length > 0),
        .remote_is_prerelease = self.lastCheckedPrerelease ? true : false,
        .can_reboot_to_menu = true
    };
    NSString *maintTitle = opd2404_maintenance_should_suggest_upgrade(&pf)
        ? [NSString stringWithFormat:PadL(@"重装 / 升级维护引导（有新版 %@）", @"Reinstall / Upgrade Guide (New %@)"),
                                     self.lastCheckedTag]
        : PadL(@"重装 / 升级维护引导", @"Reinstall / Upgrade Maintenance");
    NSMenuItem *maintRoot = [[NSMenuItem alloc] initWithTitle:maintTitle action:nil keyEquivalent:@""];
    NSMenu *maintSub = [[NSMenu alloc] initWithTitle:maintTitle];

    NSString *curVerLabel = [NSString stringWithFormat:
        PadL(@"当前已安装版本：v%@", @"Installed Version: v%@"),
        ver.length > 0 ? ver : @"unknown"];
    [maintSub addItem:[self disabledInfoItem:curVerLabel]];

    NSString *channelLabel = self.allowPrereleaseUpdates
        ? PadL(@"当前更新渠道：预览版（含 -beta.x Pre-release）",
               @"Update Channel: Pre-release (includes -beta.x)")
        : PadL(@"当前更新渠道：正式版（仅稳定版）",
               @"Update Channel: Stable Only");
    [maintSub addItem:[self disabledInfoItem:channelLabel]];

    NSString *remoteStatusLabel = nil;
    if (self.checkingUpdate) {
        remoteStatusLabel = PadL(@"版本预检：正在查询 GitHub Releases…", @"Update Preflight: Checking GitHub Releases…");
    } else if (self.lastUpdateState == PAD_UPDATE_STATE_AVAILABLE && self.lastCheckedTag.length > 0) {
        remoteStatusLabel = [NSString stringWithFormat:
            PadL(@"版本预检：发现新版本 %@（可保留数据无损升级）", @"Update Preflight: %@ available (data-preserving upgrade)"),
            self.lastCheckedTag];
    } else if (self.lastUpdateState == PAD_UPDATE_STATE_UP_TO_DATE && self.lastCheckedTag.length > 0) {
        remoteStatusLabel = [NSString stringWithFormat:
            PadL(@"版本预检：当前已是最新（远端 %@）", @"Update Preflight: Up to date (remote %@)"),
            self.lastCheckedTag];
    } else if (self.lastUpdateState == PAD_UPDATE_STATE_ERROR) {
        remoteStatusLabel = PadL(@"版本预检：上次查询失败（可点击下方重试）", @"Update Preflight: Last check failed (retry below)");
    } else {
        remoteStatusLabel = PadL(@"版本预检：尚未检测（点击下方检查更新）", @"Update Preflight: Not checked yet");
    }
    [maintSub addItem:[self disabledInfoItem:remoteStatusLabel]];
    [maintSub addItem:[NSMenuItem separatorItem]];

    NSMenuItem *maintOnline = [[NSMenuItem alloc] initWithTitle:self.updatingOnline
                                                                    ? PadLocalizedOtaStage(self.otaStage ?: @"", self.otaPercent)
                                                                    : (self.lastUpdateState == PAD_UPDATE_STATE_AVAILABLE && self.lastCheckedTag.length > 0
                                                                       ? [NSString stringWithFormat:PadL(@"立即从 GitHub 更新至 %@…", @"Update from GitHub to %@…"), self.lastCheckedTag]
                                                                       : PadL(@"从 GitHub 拉取并在线更新…", @"Update Directly from GitHub…"))
                                                         action:self.updatingOnline ? nil : @selector(actionOnlineUpgradeNow:)
                                                  keyEquivalent:@""];
    maintOnline.target = self;
    maintOnline.enabled = !self.updatingOnline && (access(PAD_UPDATE_BIN_PATH, X_OK) == 0);
    [maintSub addItem:maintOnline];

    NSMenuItem *maintCheck = [[NSMenuItem alloc] initWithTitle:self.checkingUpdate
                                                                   ? PadL(@"正在检查远端新版本…", @"Checking Remote Releases…")
                                                                   : PadL(@"立即检查远端新版本…", @"Check Remote Releases Now…")
                                                        action:self.checkingUpdate ? nil : @selector(actionCheckUpdates:)
                                                 keyEquivalent:@""];
    maintCheck.target = self;
    maintCheck.enabled = !self.checkingUpdate;
    [maintSub addItem:maintCheck];

    [maintSub addItem:[self toggleItem:PadL(@"接收预览版更新（Beta 渠道）", @"Receive Pre-release Updates (Beta)")
                                action:@selector(actionToggleBetaChannel:)
                               checked:self.allowPrereleaseUpdates]];

    NSMenuItem *maintReleases = [[NSMenuItem alloc] initWithTitle:PadL(@"打开项目 Releases 下载页面…", @"Open Project Releases Page…")
                                                           action:@selector(actionOpenReleasesPage:)
                                                    keyEquivalent:@""];
    maintReleases.target = self;
    [maintSub addItem:maintReleases];

    NSMenuItem *maintGuide = [[NSMenuItem alloc] initWithTitle:PadL(@"查看无损升级与重装维护说明…", @"View Upgrade & Maintenance Guide…")
                                                        action:@selector(actionShowMaintenanceGuide:)
                                                 keyEquivalent:@""];
    maintGuide.target = self;
    [maintSub addItem:maintGuide];

    [maintSub addItem:[NSMenuItem separatorItem]];
    NSMenuItem *maintRebootMenu = [[NSMenuItem alloc] initWithTitle:PadL(@"重启至启动菜单（进入维护/切系统）…", @"Restart to Boot Menu (Maintenance)…")
                                                             action:@selector(actionRestartMenu:)
                                                      keyEquivalent:@""];
    maintRebootMenu.target = self;
    [maintSub addItem:maintRebootMenu];

    maintRoot.submenu = maintSub;
    [self.menu addItem:maintRoot];

    NSMenuItem *updItem = [[NSMenuItem alloc] initWithTitle:self.checkingUpdate
                                                                ? PadL(@"正在检查更新…", @"Checking for Updates…")
                                                                : PadL(@"检查项目更新…", @"Check for Updates…")
                                                     action:self.checkingUpdate ? nil : @selector(actionCheckUpdates:)
                                              keyEquivalent:@""];
    updItem.target = self;
    updItem.enabled = !self.checkingUpdate;
    [self.menu addItem:updItem];

    [self.menu addItem:[self toggleItem:PadL(@"接收预览版更新（Beta 渠道）", @"Receive Pre-release Updates (Beta)")
                                 action:@selector(actionToggleBetaChannel:)
                                checked:self.allowPrereleaseUpdates]];

    [self.menu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *quitItem = [[NSMenuItem alloc] initWithTitle:PadL(@"退出状态栏工具", @"Quit PadCompanion")
                                                      action:@selector(terminate:)
                                               keyEquivalent:@"q"];
    quitItem.target = NSApp;
    [self.menu addItem:quitItem];
}

- (void)menuWillOpen:(NSMenu *)menu {
    (void)menu;
    [self rebuildMenu];
}

- (void)actionToggleKeepAwake:(id)sender {
    (void)sender;
    [self setKeepAwakeEnabled:!self.keepAwakeActive persist:YES];
    [self rebuildMenu];
}

- (void)actionToggleAutoRotate:(id)sender {
    (void)sender;
    BOOL currentlyLocked = PadAutoRotateIsLocked();
    PadSetAutoRotateMode(!currentlyLocked, currentlyLocked ? -1 : PadCurrentBuiltinRotationDegrees());
    [self rebuildMenu];
}

- (void)actionSetRotateAuto:(id)sender {
    (void)sender;
    PadSetAutoRotateMode(NO, -1);
    [self rebuildMenu];
}

- (void)actionSetRotateLockedDegrees:(id)sender {
    NSMenuItem *item = [sender isKindOfClass:[NSMenuItem class]] ? (NSMenuItem *)sender : nil;
    NSNumber *num = [item.representedObject isKindOfClass:[NSNumber class]] ? item.representedObject : nil;
    if (!num) return;
    int deg = num.intValue;
    if (!opd2404_rotate_deg_is_valid(deg)) return;
    PadSetAutoRotateMode(YES, deg);
    [self rebuildMenu];
}

- (void)promptAccessibilityForWindowFit {
    [NSApp activateIgnoringOtherApps:YES];
    NSString *appPath = [NSProcessInfo processInfo].arguments.firstObject ?: @"/private/var/ngpu/bin/pad-companion";
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleInformational;
    alert.messageText = PadL(@"旋屏后自动收拢越界窗口需要辅助功能权限",
                             @"Accessibility Permission Required for Window Auto-Fit");
    alert.informativeText = [NSString stringWithFormat:
        PadL(@"收拢超出屏幕边界的应用窗口需要辅助功能权限。\n\n操作步骤：\n1. 点击下方“打开系统设置”进入“隐私与安全性 > 辅助功能”；\n2. 勾选列表中的 PadCompanion（若未出现，点左下角“+”添加：%@）；\n3. 授权完成后，每次旋屏将自动整理越界窗口。",
             @"Fitting off-screen application windows after display rotation requires Accessibility permission.\n\nSteps:\n1. Click Open Settings to go to Privacy & Security > Accessibility;\n2. Enable PadCompanion (if missing, click '+' and add: %@);\n3. Off-screen windows will automatically fit on future rotations."),
        appPath];
    [alert addButtonWithTitle:PadL(@"打开系统设置", @"Open Settings")];
    [alert addButtonWithTitle:PadL(@"稍后", @"Later")];
    if ([alert runModal] == NSAlertFirstButtonReturn) {
        NSURL *url = [NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"];
        if (url) [[NSWorkspace sharedWorkspace] openURL:url];
    }
}

- (void)actionToggleAutoFitWindows:(id)sender {
    (void)sender;
    BOOL next = !self.autoFitRotatedWindows;
    self.autoFitRotatedWindows = next;
    [[NSUserDefaults standardUserDefaults] setBool:next forKey:@OPD2404_COMPANION_PREF_FIT_WINDOWS];
    if (next && (!gAxTrusted || !gAxTrusted())) {
        [self promptAccessibilityForWindowFit];
    }
    [self rebuildMenu];
}

- (void)actionFitWindowsNow:(id)sender {
    (void)sender;
    if (!gAxTrusted || !gAxTrusted()) {
        [self promptAccessibilityForWindowFit];
        return;
    }
    [self scheduleFitOffscreenWindowsAfterDelay:0.05];
}

- (void)actionSelectOskLayoutMode:(id)sender {
    NSMenuItem *item = [sender isKindOfClass:[NSMenuItem class]] ? (NSMenuItem *)sender : nil;
    NSString *modeKey = [item.representedObject isKindOfClass:[NSString class]] ? item.representedObject : nil;
    if (!modeKey.length) return;
    self.oskLayoutMode = modeKey;
    [[NSUserDefaults standardUserDefaults] setObject:modeKey forKey:@OPD2404_COMPANION_PREF_OSK_LAYOUT];
    PadPostOskLayoutMode(modeKey);
    [self rebuildMenu];
}

- (void)handleDisplayRotatedNotification:(NSNotification *)notification {
    (void)notification;
    if (!self.autoFitRotatedWindows) return;
    if (!gAxTrusted || !gAxTrusted()) return;
    [self scheduleFitOffscreenWindowsAfterDelay:0.35];
}

- (void)scheduleFitOffscreenWindowsAfterDelay:(NSTimeInterval)delaySec {
    if (!self.axQueue || !gAxTrusted || !gAxTrusted()) return;
    if (!gAxCreateApp || !gAxSetTimeout || !gAxCopyAttr || !gAxSetAttr ||
        !gAxIsSettable || !gAxValueGet || !gAxValueCreate) {
        return;
    }
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(delaySec * (double)NSEC_PER_SEC)),
                   dispatch_get_main_queue(), ^{
        __strong typeof(weakSelf) strongSelf = weakSelf;
        if (!strongSelf) return;

        /* 在主线程采集当前内屏可见区（换算为 AX 左上角坐标系）及常规前台应用 PID 列表 */
        NSArray<NSScreen *> *screens = [NSScreen screens];
        if (screens.count == 0) return;

        double primaryHeight = CGDisplayBounds(CGMainDisplayID()).size.height;
        if (primaryHeight <= 1.0) primaryHeight = screens[0].frame.size.height;

        NSScreen *builtinScreen = nil;
        NSMutableArray<NSValue *> *externalRects = [NSMutableArray array];
        for (NSScreen *scr in screens) {
            NSNumber *num = scr.deviceDescription[@"NSScreenNumber"];
            CGDirectDisplayID did = num ? (CGDirectDisplayID)num.unsignedIntValue : kCGNullDirectDisplay;
            if (did != kCGNullDirectDisplay && CGDisplayIsBuiltin(did)) {
                builtinScreen = scr;
            } else {
                NSRect f = scr.frame;
                NSRect axExt = NSMakeRect(f.origin.x, primaryHeight - (f.origin.y + f.size.height),
                                          f.size.width, f.size.height);
                [externalRects addObject:[NSValue valueWithRect:axExt]];
            }
        }
        if (!builtinScreen) builtinScreen = [NSScreen mainScreen] ?: screens[0];

        NSRect vis = builtinScreen.visibleFrame;
        PadRectD visAx = {
            .x = vis.origin.x,
            .y = primaryHeight - (vis.origin.y + vis.size.height),
            .width = vis.size.width,
            .height = vis.size.height,
        };
        if (visAx.width <= 100.0 || visAx.height <= 100.0) return;

        pid_t selfPid = getpid();
        NSMutableArray<NSNumber *> *pids = [NSMutableArray array];
        for (NSRunningApplication *app in [[NSWorkspace sharedWorkspace] runningApplications]) {
            if (app.terminated || app.hidden) continue;
            if (app.activationPolicy != NSApplicationActivationPolicyRegular) continue;
            if (app.processIdentifier <= 0 || app.processIdentifier == selfPid) continue;
            [pids addObject:@(app.processIdentifier)];
        }
        if (pids.count == 0) return;

        NSArray<NSValue *> *extSnapshot = [externalRects copy];
        NSArray<NSNumber *> *pidSnapshot = [pids copy];

        /* 所有 AX IPC 均在后台串行 axQueue 执行，并设置超时防止卡顿应用死锁主线程 */
        dispatch_async(strongSelf.axQueue, ^{
            @autoreleasepool {
                for (NSNumber *pidNum in pidSnapshot) {
                    PadAXUIElementRef appElem = gAxCreateApp((pid_t)pidNum.intValue);
                    if (!appElem) continue;
                    gAxSetTimeout(appElem, 0.35f);

                    CFTypeRef winsRef = NULL;
                    PadAXError rc = gAxCopyAttr(appElem, CFSTR("AXWindows"), &winsRef);
                    if (rc == kPadAXErrorSuccess && winsRef && CFGetTypeID(winsRef) == CFArrayGetTypeID()) {
                        CFArrayRef wins = (CFArrayRef)winsRef;
                        CFIndex count = CFArrayGetCount(wins);
                        for (CFIndex i = 0; i < count; ++i) {
                            PadAXUIElementRef win = (PadAXUIElementRef)CFArrayGetValueAtIndex(wins, i);
                            if (!win) continue;
                            gAxSetTimeout(win, 0.35f);

                            /* 仅调整标准窗口（跳过弹窗、面板与最小化窗口） */
                            CFTypeRef subroleRef = NULL;
                            BOOL isStandard = NO;
                            if (gAxCopyAttr(win, CFSTR("AXSubrole"), &subroleRef) == kPadAXErrorSuccess && subroleRef) {
                                if (CFGetTypeID(subroleRef) == CFStringGetTypeID() &&
                                    CFStringCompare((CFStringRef)subroleRef, CFSTR("AXStandardWindow"), 0) == kCFCompareEqualTo) {
                                    isStandard = YES;
                                }
                                CFRelease(subroleRef);
                            }
                            if (!isStandard) continue;

                            CFTypeRef minRef = NULL;
                            BOOL minimized = NO;
                            if (gAxCopyAttr(win, CFSTR("AXMinimized"), &minRef) == kPadAXErrorSuccess && minRef) {
                                if (CFGetTypeID(minRef) == CFBooleanGetTypeID()) {
                                    minimized = CFBooleanGetValue((CFBooleanRef)minRef) ? YES : NO;
                                }
                                CFRelease(minRef);
                            }
                            if (minimized) continue;

                            Boolean posSettable = false, sizeSettable = false;
                            if (gAxIsSettable(win, CFSTR("AXPosition"), &posSettable) != kPadAXErrorSuccess || !posSettable) continue;
                            if (gAxIsSettable(win, CFSTR("AXSize"), &sizeSettable) != kPadAXErrorSuccess || !sizeSettable) continue;

                            CFTypeRef posRef = NULL, sizeRef = NULL;
                            CGPoint pos = CGPointZero;
                            CGSize size = CGSizeZero;
                            BOOL gotPos = (gAxCopyAttr(win, CFSTR("AXPosition"), &posRef) == kPadAXErrorSuccess &&
                                           posRef && gAxValueGet(posRef, kPadAXValueCGPointType, &pos));
                            BOOL gotSize = (gAxCopyAttr(win, CFSTR("AXSize"), &sizeRef) == kPadAXErrorSuccess &&
                                            sizeRef && gAxValueGet(sizeRef, kPadAXValueCGSizeType, &size));
                            if (posRef) CFRelease(posRef);
                            if (sizeRef) CFRelease(sizeRef);
                            if (!gotPos || !gotSize || size.width <= 1.0 || size.height <= 1.0) continue;

                            /* 若窗口中心已落在外接显示器内，则保留在原显示器不误挪 */
                            NSPoint center = NSMakePoint(pos.x + size.width * 0.5, pos.y + size.height * 0.5);
                            BOOL onExternal = NO;
                            for (NSValue *v in extSnapshot) {
                                if (NSPointInRect(center, v.rectValue)) {
                                    onExternal = YES;
                                    break;
                                }
                            }
                            if (onExternal) continue;

                            PadRectD curRect = { pos.x, pos.y, size.width, size.height };
                            PadRectD fitted = { 0, 0, 0, 0 };
                            if (!opd2404_fit_window_rect(visAx, curRect, &fitted)) continue;

                            CGSize newSize = CGSizeMake(fitted.width, fitted.height);
                            CGPoint newPos = CGPointMake(fitted.x, fitted.y);

                            if (newSize.width < size.width - 1.0 || newSize.height < size.height - 1.0) {
                                PadAXValueRef szVal = gAxValueCreate(kPadAXValueCGSizeType, &newSize);
                                if (szVal) {
                                    gAxSetAttr(win, CFSTR("AXSize"), szVal);
                                    CFRelease(szVal);
                                }
                            }
                            PadAXValueRef posVal = gAxValueCreate(kPadAXValueCGPointType, &newPos);
                            if (posVal) {
                                gAxSetAttr(win, CFSTR("AXPosition"), posVal);
                                CFRelease(posVal);
                            }
                            if (fabs(newSize.width - size.width) > 1.0 || fabs(newSize.height - size.height) > 1.0) {
                                PadAXValueRef szVal2 = gAxValueCreate(kPadAXValueCGSizeType, &newSize);
                                if (szVal2) {
                                    gAxSetAttr(win, CFSTR("AXSize"), szVal2);
                                    CFRelease(szVal2);
                                }
                            }
                        }
                    }
                    if (winsRef) CFRelease(winsRef);
                    CFRelease(appElem);
                }
            }
        });
    });
}

- (void)actionToggleReverseMouse:(id)sender {
    (void)sender;
    BOOL next = !_scrollCtx.reverseMouse;
    _scrollCtx.reverseMouse = next;
    if (next && ![self syncScrollTapWithPrompt:YES]) {
        _scrollCtx.reverseMouse = NO;
    } else if (!next) {
        [self syncScrollTapWithPrompt:NO];
    }
    [[NSUserDefaults standardUserDefaults] setBool:_scrollCtx.reverseMouse
                                            forKey:@OPD2404_COMPANION_PREF_REV_MOUSE];
    [self rebuildMenu];
}

- (void)actionToggleReverseTrackpad:(id)sender {
    (void)sender;
    BOOL next = !_scrollCtx.reverseTrackpad;
    _scrollCtx.reverseTrackpad = next;
    if (next && ![self syncScrollTapWithPrompt:YES]) {
        _scrollCtx.reverseTrackpad = NO;
    } else if (!next) {
        [self syncScrollTapWithPrompt:NO];
    }
    [[NSUserDefaults standardUserDefaults] setBool:_scrollCtx.reverseTrackpad
                                            forKey:@OPD2404_COMPANION_PREF_REV_TRACKPAD];
    [self rebuildMenu];
}

- (void)actionToggleLiveTelemetry:(id)sender {
    (void)sender;
    self.showLiveTelemetry = !self.showLiveTelemetry;
    [[NSUserDefaults standardUserDefaults] setBool:self.showLiveTelemetry
                                            forKey:@OPD2404_COMPANION_PREF_SHOW_LIVE_TEXT];
    [self updateLiveTimer];
    [self refreshStatusBarTitle];
    [self rebuildMenu];
}

- (void)confirmAndRestartTo:(NSString *)target title:(NSString *)title {
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleInformational;
    alert.messageText = [NSString stringWithFormat:PadL(@"确定要重启并切换至 %@ 吗？", @"Restart into %@?"), title];
    alert.informativeText = PadL(@"请先保存当前文档，系统将自动关闭应用并重启。",
                                 @"Save open documents first. macOS will close running apps and restart.");
    [alert addButtonWithTitle:PadL(@"取消", @"Cancel")];
    [alert addButtonWithTitle:PadL(@"立即重启", @"Restart")];

    if ([alert runModal] != NSAlertSecondButtonReturn) {
        return;
    }

    NSString *err = nil;
    NSString *reply = PadBootdRequest([NSString stringWithFormat:@"restart %@", target], &err);
    if (!reply) {
        NSAlert *fail = [[NSAlert alloc] init];
        fail.alertStyle = NSAlertStyleWarning;
        fail.messageText = PadL(@"无法切换启动目标", @"Unable to Switch Boot Target");
        fail.informativeText = err ?: PadL(@"请确认后台引导服务正在运行。", @"Verify the boot switch service is active.");
        [fail runModal];
    }
}

- (void)reportPrivilegedOutcome:(PadPrivExecOutcome)outcome
                   featureLabel:(NSString *)label
                       errText:(NSString *)errText
                      expected:(int)expected
                        actual:(int)actual {
    [self rebuildMenu];
    if (outcome == PAD_PRIV_OK) return;

    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleInformational;
    if (outcome == PAD_PRIV_CANCELLED) {
        alert.messageText = [NSString stringWithFormat:
            PadL(@"已取消“%@”授权", @"Authorization Cancelled for %@"), label];
        alert.informativeText = PadL(@"未修改任何硬件设置，当前状态保持不变。",
                                     @"No hardware setting was changed.");
    } else if (outcome == PAD_PRIV_VERIFY_READ_FAILED) {
        alert.messageText = [NSString stringWithFormat:
            PadL(@"无法回读确认“%@”状态", @"Unable to Verify %@ State"), label];
        alert.informativeText = PadL(@"授权命令已执行，但无法从内核回读该参数，请检查驱动是否已就绪。",
                                     @"The privileged command completed, but the kernel parameter could not be read back to confirm.");
    } else if (outcome == PAD_PRIV_VERIFY_MISMATCH) {
        alert.messageText = [NSString stringWithFormat:
            PadL(@"“%@”未生效", @"%@ Did Not Take Effect"), label];
        alert.informativeText = [NSString stringWithFormat:
            PadL(@"命令已执行，但回读内核状态仍为 %d（目标 %d），请检查驱动日志或稍后重试。",
                 @"Command completed, but kernel readback is still %d (expected %d). Check driver logs and retry."),
            actual, expected];
    } else {
        alert.messageText = [NSString stringWithFormat:
            PadL(@"执行“%@”失败", @"Failed to Apply %@"), label];
        alert.informativeText = (errText.length > 0)
            ? errText
            : PadL(@"管理员授权进程未能完成，请重试或在终端执行对应命令。",
                   @"The privileged helper did not complete. Retry or run the command in Terminal.");
    }
    [alert addButtonWithTitle:PadL(@"好", @"OK")];
    [alert runModal];
}

- (void)runAuthorizedShellCommand:(NSString *)shellCmd
                      verifySysctl:(const char *)verifyKey
                       expectedVal:(int)expectedVal
                      featureLabel:(NSString *)label {
    NSString *appleScript = [NSString stringWithFormat:
        @"do shell script \"%@\" with administrator privileges", shellCmd];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSTask *authTask = [[NSTask alloc] init];
        authTask.executableURL = [NSURL fileURLWithPath:@"/usr/bin/osascript"];
        authTask.arguments = @[@"-e", appleScript];
        NSPipe *errPipe = [NSPipe pipe];
        authTask.standardError = errPipe;

        NSError *authErr = nil;
        BOOL launched = [authTask launchAndReturnError:&authErr];
        int status = -1;
        NSString *errText = @"";
        if (launched) {
            [authTask waitUntilExit];
            status = authTask.terminationStatus;
            NSData *errData = [[errPipe fileHandleForReading] readDataToEndOfFile];
            if (errData.length > 0) {
                errText = [[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding] ?: @"";
            }
        } else {
            errText = authErr.localizedDescription ?: @"";
        }

        BOOL cancelled = ([errText rangeOfString:@"User canceled" options:NSCaseInsensitiveSearch].location != NSNotFound ||
                          [errText rangeOfString:@"(-128)"].location != NSNotFound);
        int actualVal = expectedVal;
        BOOL verifyRequested = (verifyKey != NULL);
        BOOL hasReadback = verifyRequested && PadReadSysctlInt(verifyKey, &actualVal);
        PadPrivExecOutcome outcome = opd2404_classify_priv_exec_ex(
            launched, status, cancelled, verifyRequested, hasReadback, expectedVal, actualVal);

        dispatch_async(dispatch_get_main_queue(), ^{
            [self reportPrivilegedOutcome:outcome
                             featureLabel:label
                                  errText:errText
                                 expected:expectedVal
                                   actual:actualVal];
        });
    });
}

- (void)applyTorchPercent:(int)targetPct {
    int clamped = opd2404_torch_clamp_percent(targetPct);
    if (access(OPD2404_TORCH_BIN_PATH, X_OK) != 0) {
        [NSApp activateIgnoringOtherApps:YES];
        NSAlert *alert = [[NSAlert alloc] init];
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = PadL(@"未检测到手电筒控制组件", @"Rear Torch Utility Not Installed");
        alert.informativeText = [NSString stringWithFormat:
            PadL(@"未找到可执行文件 %s，请确认已安装包含 pad-torch 的新版驱动包。",
                 @"Executable %s was not found. Ensure the latest driver bundle with pad-torch is installed."),
            OPD2404_TORCH_BIN_PATH];
        [alert addButtonWithTitle:PadL(@"好", @"OK")];
        [alert runModal];
        return;
    }

    NSArray<NSString *> *args = (clamped == 0)
        ? @[@"off"]
        : @[@"on", [NSString stringWithFormat:@"%d", clamped]];

    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSTask *task = [[NSTask alloc] init];
        task.executableURL = [NSURL fileURLWithPath:@OPD2404_TORCH_BIN_PATH];
        task.arguments = args;
        NSPipe *errPipe = [NSPipe pipe];
        task.standardError = errPipe;

        NSError *launchErr = nil;
        BOOL launched = [task launchAndReturnError:&launchErr];
        int status = -1;
        NSString *errText = @"";
        if (launched) {
            [task waitUntilExit];
            status = task.terminationStatus;
            NSData *errData = [[errPipe fileHandleForReading] readDataToEndOfFile];
            if (errData.length > 0) {
                errText = [[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding] ?: @"";
            }
        } else {
            errText = launchErr.localizedDescription ?: @"";
        }

        dispatch_async(dispatch_get_main_queue(), ^{
            if (launched && status == 0) {
                [self rebuildMenu];
                return;
            }

            BOOL permDenied = ([errText rangeOfString:@"权限不足"].location != NSNotFound ||
                               [errText rangeOfString:@"Operation not permitted" options:NSCaseInsensitiveSearch].location != NSNotFound ||
                               [errText rangeOfString:@"Permission denied" options:NSCaseInsensitiveSearch].location != NSNotFound ||
                               status == 1);
            [NSApp activateIgnoringOtherApps:YES];
            NSAlert *alert = [[NSAlert alloc] init];
            alert.alertStyle = NSAlertStyleInformational;
            if (permDenied) {
                NSString *cmdHint = (clamped == 0)
                    ? [NSString stringWithFormat:@"sudo %s off", OPD2404_TORCH_BIN_PATH]
                    : [NSString stringWithFormat:@"sudo %s on %d", OPD2404_TORCH_BIN_PATH, clamped];
                alert.messageText = PadL(@"调节后置手电筒需要管理员权限", @"Administrator Privileges Required for Torch");
                alert.informativeText = [NSString stringWithFormat:
                    PadL(@"内核闪光灯接口需要管理员授权。点击“授权并应用”立即执行，或在终端运行：\n%@",
                         @"Writing to the kernel torch interface requires administrator privileges. Click Authorize to apply now, or run:\n%@"),
                    cmdHint];
                [alert addButtonWithTitle:PadL(@"授权并应用", @"Authorize & Apply")];
                [alert addButtonWithTitle:PadL(@"取消", @"Cancel")];
                if ([alert runModal] == NSAlertFirstButtonReturn) {
                    NSString *shellCmd = (clamped == 0)
                        ? [NSString stringWithFormat:@"%s off", OPD2404_TORCH_BIN_PATH]
                        : [NSString stringWithFormat:@"%s on %d", OPD2404_TORCH_BIN_PATH, clamped];
                    [self runAuthorizedShellCommand:shellCmd
                                       verifySysctl:"hw.opd2404_torch"
                                        expectedVal:clamped
                                       featureLabel:PadL(@"后置手电筒", @"Rear Torch")];
                }
            } else {
                alert.messageText = PadL(@"无法调节后置手电筒", @"Unable to Control Rear Torch");
                alert.informativeText = errText.length > 0
                    ? errText
                    : PadL(@"请确认板级相机与闪光灯驱动已加载。", @"Verify the rear camera and flash driver is loaded.");
                [alert addButtonWithTitle:PadL(@"好", @"OK")];
                [alert runModal];
            }
        });
    });
}

- (void)actionToggleTorch:(id)sender {
    (void)sender;
    int currentPct = 0;
    PadReadSysctlInt("hw.opd2404_torch", &currentPct);
    int target = opd2404_torch_next_toggle_percent(currentPct, 50);
    [self applyTorchPercent:target];
}

- (void)actionSetTorchLevel:(id)sender {
    NSMenuItem *item = [sender isKindOfClass:[NSMenuItem class]] ? (NSMenuItem *)sender : nil;
    NSNumber *num = [item.representedObject isKindOfClass:[NSNumber class]] ? item.representedObject : nil;
    if (!num) return;
    [self applyTorchPercent:num.intValue];
}

- (void)writeKernelIntSysctl:(const char *)key value:(int)val featureLabel:(NSString *)label {
    if (!opd2404_sysctl_key_is_allowed_write(key)) return;
    if (sysctlbyname(key, NULL, NULL, &val, sizeof(val)) == 0) {
        [self rebuildMenu];
        return;
    }
    int err = errno;
    if (err == EPERM || err == EACCES) {
        [NSApp activateIgnoringOtherApps:YES];
        NSAlert *alert = [[NSAlert alloc] init];
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = [NSString stringWithFormat:
            PadL(@"切换“%@”需要管理员权限", @"Administrator Privileges Required for %@"), label];
        alert.informativeText = [NSString stringWithFormat:
            PadL(@"修改内核参数 %s=%d 需要管理员授权。点击“授权并应用”立即生效，或在终端执行：\nsudo sysctl -w %s=%d",
                 @"Updating kernel parameter %s=%d requires administrator privileges. Click Authorize to apply now, or run:\nsudo sysctl -w %s=%d"),
            key, val, key, val];
        [alert addButtonWithTitle:PadL(@"授权并应用", @"Authorize & Apply")];
        [alert addButtonWithTitle:PadL(@"取消", @"Cancel")];
        if ([alert runModal] == NSAlertFirstButtonReturn) {
            NSString *shellCmd = [NSString stringWithFormat:@"/usr/sbin/sysctl -w %s=%d", key, val];
            [self runAuthorizedShellCommand:shellCmd
                               verifySysctl:key
                                expectedVal:val
                               featureLabel:label];
        }
        return;
    }
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *fail = [[NSAlert alloc] init];
    fail.alertStyle = NSAlertStyleInformational;
    fail.messageText = [NSString stringWithFormat:PadL(@"无法切换“%@”", @"Unable to Toggle %@"), label];
    fail.informativeText = PadL(@"当前内核驱动未启用该控制接口，请更新至新版内核后重试。",
                                @"This control interface is not active in the running kernel.");
    [fail addButtonWithTitle:PadL(@"好", @"OK")];
    [fail runModal];
}

- (void)actionToggleMacKeys:(id)sender {
    (void)sender;
    int cur = 0;
    if (!PadReadSysctlInt(OPD2404_SYSCTL_POGO_MAC_KEYS, &cur)) return;
    int next = opd2404_pogo_mac_keys_toggle_target(cur);
    [self writeKernelIntSysctl:OPD2404_SYSCTL_POGO_MAC_KEYS
                         value:next
                  featureLabel:PadL(@"磁吸键盘 Mac 键位归位", @"Mac Keyboard Layout")];
}

- (void)actionToggleIdleDrop:(id)sender {
    (void)sender;
    int cur = 30;
    if (!PadReadSysctlInt(OPD2404_SYSCTL_PANEL_AUTO_MIN, &cur)) return;
    int next = opd2404_panel_idle_drop_toggle_target(cur);
    [self writeKernelIntSysctl:OPD2404_SYSCTL_PANEL_AUTO_MIN
                         value:next
                  featureLabel:PadL(@"提笔防断触 / 空闲降频", @"Stylus Anti-Drop / Idle Refresh")];
}

- (void)actionSetChargeLimit:(id)sender {
    NSMenuItem *item = [sender isKindOfClass:[NSMenuItem class]] ? (NSMenuItem *)sender : nil;
    NSNumber *num = [item.representedObject isKindOfClass:[NSNumber class]] ? item.representedObject : nil;
    if (!num) return;
    int pct = num.intValue;
    if (!opd2404_charge_limit_is_valid_preset(pct)) return;
    [self writeKernelIntSysctl:OPD2404_SYSCTL_CHARGE_LIMIT_PCT
                         value:pct
                  featureLabel:PadL(@"电池养护上限", @"Battery Charge Limit")];
}

- (void)actionSetNightShift:(id)sender {
    NSMenuItem *item = [sender isKindOfClass:[NSMenuItem class]] ? (NSMenuItem *)sender : nil;
    NSNumber *num = [item.representedObject isKindOfClass:[NSNumber class]] ? item.representedObject : nil;
    if (!num) return;
    int kelvin = num.intValue;
    if (!opd2404_night_shift_is_valid_preset(kelvin)) return;
    [self writeKernelIntSysctl:OPD2404_SYSCTL_NIGHT_SHIFT_K
                         value:kelvin
                  featureLabel:PadL(@"夜览护眼", @"Night Shift")];
}

- (void)actionToggleOskFocusMode:(id)sender {
    (void)sender;
    BOOL next = !PadOskFocusModeEnabled();
    BOOL hasTouchIme = (access(PAD_TOUCH_IME_PATH, F_OK) == 0);
    if (!hasTouchIme && next && gAxTrusted && !gAxTrusted()) {
        [NSApp activateIgnoringOtherApps:YES];
        NSAlert *alert = [[NSAlert alloc] init];
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = PadL(@"按需升降软键盘需要辅助功能权限",
                                 @"Accessibility Permission Needed for Focus Auto-Show");
        alert.informativeText = PadL(@"请在“系统设置 > 隐私与安全性 > 辅助功能”中允许 pad-osk 读取当前输入框焦点；未授权时将自动保持原有常驻模式以防无法输入。",
                                     @"Allow pad-osk in System Settings > Privacy & Security > Accessibility to detect focused text inputs. Without permission, it safely falls back to always-on mode.");
        [alert addButtonWithTitle:PadL(@"仍然启用", @"Enable Anyway")];
        [alert addButtonWithTitle:PadL(@"打开系统设置", @"Open Settings")];
        NSModalResponse resp = [alert runModal];
        if (resp == NSAlertSecondButtonReturn) {
            NSURL *url = [NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"];
            if (url) [[NSWorkspace sharedWorkspace] openURL:url];
        }
    }
    PadSetOskFocusModeEnabled(next);
    [self rebuildMenu];
}

- (void)actionToggleOsk:(id)sender {
    (void)sender;
    if (access(PAD_OSK_BIN_PATH, X_OK) == 0) {
        NSTask *task = [[NSTask alloc] init];
        task.executableURL = [NSURL fileURLWithPath:@PAD_OSK_BIN_PATH];
        task.arguments = @[@"--toggle"];
        NSError *err = nil;
        if ([task launchAndReturnError:&err]) {
            return;
        }
    }
    NSURL *url = [NSURL URLWithString:@"x-apple.systempreferences:com.apple.Accessibility-Settings.extension"];
    if (url) {
        [[NSWorkspace sharedWorkspace] openURL:url];
    }
}

- (void)actionRestartAndroid:(id)sender {
    (void)sender;
    [self confirmAndRestartTo:@"android" title:@"Android"];
}

- (void)actionRestartMenu:(id)sender {
    (void)sender;
    [self confirmAndRestartTo:@"menu" title:PadL(@"启动菜单", @"Boot Menu")];
}

- (void)actionRestartFastboot:(id)sender {
    (void)sender;
    [self confirmAndRestartTo:@"fastboot" title:@"Fastboot"];
}

- (void)actionExportDiagnostics:(id)sender {
    (void)sender;
    NSDateFormatter *fmt = [[NSDateFormatter alloc] init];
    fmt.locale = [NSLocale localeWithLocaleIdentifier:@"en_US_POSIX"];
    fmt.dateFormat = @"yyyyMMdd-HHmmss";
    NSString *stamp = [fmt stringFromDate:[NSDate date]];
    NSString *desktop = [NSSearchPathForDirectoriesInDomains(NSDesktopDirectory, NSUserDomainMask, YES) firstObject]
        ?: NSTemporaryDirectory();
    NSString *filePath = [desktop stringByAppendingPathComponent:
        [NSString stringWithFormat:@"OPD2404-Diag-%@.txt", stamp]];

    NSMutableString *out = [NSMutableString string];
    NSString *ver = PadCurrentProjectVersion();
    [out appendFormat:@"OnePlus Pad Pro (OPD2404) Hardware Diagnostics\nGenerated: %@\nPadCompanion Version: %@\nmacOS: %@\n\n",
                      stamp, ver, [NSProcessInfo processInfo].operatingSystemVersionString];

    PadBatteryMetrics bat = PadReadBatteryMetrics();
    NSString *batLine = PadBatterySummaryText(&bat);
    PadChargerDetail chg = PadReadChargerDetail();
    NSString *chgLine = PadChargerSummaryText(&bat, &chg);
    [out appendFormat:@"[Battery]\n%@\n", batLine ?: @"unavailable"];
    if (chgLine) {
        [out appendFormat:@"%@\n", chgLine];
    }
    [out appendString:@"\n"];

    int touchRotDeg = -1;
    BOOL hasTouchRot = PadReadSysctlInt(OPD2404_SYSCTL_TOUCH_ROTATION, &touchRotDeg);
    int panelHz = 0;
    BOOL hasPanelHz = PadReadSysctlInt("hw.opd2404_panel_hz", &panelHz);
    int autoMinHz = -1;
    BOOL hasAutoMinHz = PadReadSysctlInt(OPD2404_SYSCTL_PANEL_AUTO_MIN, &autoMinHz);
    int macKeysVal = -1;
    BOOL hasMacKeys = PadReadSysctlInt(OPD2404_SYSCTL_POGO_MAC_KEYS, &macKeysVal);
    int torchPct = 0;
    BOOL hasTorch = PadReadSysctlInt("hw.opd2404_torch", &torchPct);
    int chargeLimitPct = 0;
    BOOL hasChargeLimit = PadReadSysctlInt(OPD2404_SYSCTL_CHARGE_LIMIT_PCT, &chargeLimitPct);
    int nightShiftK = 0;
    BOOL hasNightShift = PadReadSysctlInt(OPD2404_SYSCTL_NIGHT_SHIFT_K, &nightShiftK);
    int wifiReady = 0;
    BOOL hasWifiReady = PadReadSysctlInt("machdep.opd2404_wifi_ready", &wifiReady);
    int airportdPid = 0;
    BOOL hasAirportdPid = PadReadSysctlInt("machdep.opd2404_wifi_airportd_pid", &airportdPid);

    const char *updStateStr = "unknown";
    if (self.lastUpdateState == PAD_UPDATE_STATE_UP_TO_DATE) updStateStr = "up_to_date";
    else if (self.lastUpdateState == PAD_UPDATE_STATE_AVAILABLE) updStateStr = "update_available";
    else if (self.lastUpdateState == PAD_UPDATE_STATE_ERROR) updStateStr = "error";

    [out appendString:@"[UX & Companion Summary]\n"];
    [out appendFormat:@"Thermal Pressure: %@\n", PadThermalLabel()];
    [out appendFormat:@"Low Power Mode: %@\n", [NSProcessInfo processInfo].lowPowerModeEnabled ? @"enabled" : @"disabled"];
    [out appendFormat:@"Auto-Rotate Lock: %@\n", PadAutoRotateIsLocked() ? @"locked" : @"unlocked"];
    [out appendFormat:@"Touch Rotation: %@\n", hasTouchRot ? [NSString stringWithFormat:@"%d deg", touchRotDeg] : @"unavailable"];
    [out appendFormat:@"Panel Refresh: %@ (auto_min_hz=%@)\n",
                      hasPanelHz ? [NSString stringWithFormat:@"%d Hz", panelHz] : @"unavailable",
                      hasAutoMinHz ? [NSString stringWithFormat:@"%d", autoMinHz] : @"unavailable"];
    [out appendFormat:@"OSK Mode: %@\n", PadOskFocusModeEnabled() ? @"focus" : @"always"];
    [out appendFormat:@"Pogo Mac Keys: %@\n", hasMacKeys ? (macKeysVal ? @"enabled" : @"disabled") : @"unavailable"];
    [out appendFormat:@"Charge Limit: %@\n", hasChargeLimit ? [NSString stringWithFormat:@"%d%%", chargeLimitPct] : @"unavailable"];
    [out appendFormat:@"Night Shift: %@\n",
                      hasNightShift ? (nightShiftK > 0 ? [NSString stringWithFormat:@"%dK", nightShiftK] : @"off") : @"unavailable"];
    [out appendFormat:@"Rear Torch: %@\n", hasTorch ? [NSString stringWithFormat:@"%d%%", torchPct] : @"unavailable"];
    [out appendFormat:@"Wi-Fi Ready: %@ (airportd_pid=%@)\n",
                      hasWifiReady ? (wifiReady ? @"yes" : @"no") : @"unavailable",
                      hasAirportdPid ? [NSString stringWithFormat:@"%d", airportdPid] : @"unavailable"];
    [out appendFormat:@"Update Preflight: state=%s channel=%s remote=%@ prerelease=%@\n\n",
                      updStateStr, self.allowPrereleaseUpdates ? "beta" : "stable",
                      self.lastCheckedTag ?: @"none", self.lastCheckedPrerelease ? @"yes" : @"no"];

    static const char *const kDiagKeys[] = {
        "hw.opd2404_wifi_status",
        "hw.opd2404_bluetooth_status",
        "hw.opd2404_cpufreq_status",
        "hw.opd2404_thermal_status",
        "hw.opd2404_sensors_status",
        OPD2404_SYSCTL_PEN_STATUS,
        "hw.opd2404_pencil_status",
        "hw.opd2404_charger_status",
        OPD2404_SYSCTL_CHARGE_POLICY_STATUS,
        OPD2404_SYSCTL_CRASHLOG_STATUS,
        "hw.opd2404_input_status",
        "hw.opd2404_sleep_status",
        "hw.opd2404_usb_status",
        "hw.opd2404_dp_status",
    };
    for (size_t i = 0; i < sizeof(kDiagKeys) / sizeof(kDiagKeys[0]); ++i) {
        NSString *val = PadReadSysctlString(kDiagKeys[i], 8192);
        [out appendFormat:@"[%s]\n%@\n\n", kDiagKeys[i], val ?: @"(unavailable)"];
    }

    if (hasTorch) {
        [out appendFormat:@"[hw.opd2404_torch]\n%d%%\n\n", torchPct];
    }

    NSError *writeErr = nil;
    NSData *bytes = [out dataUsingEncoding:NSUTF8StringEncoding];
    BOOL ok = (bytes != nil) && [bytes writeToFile:filePath options:NSDataWritingAtomic error:&writeErr];
    if (ok) {
        ok = [[NSFileManager defaultManager] setAttributes:@{ NSFilePosixPermissions: @(0600) }
                                              ofItemAtPath:filePath
                                                     error:&writeErr];
    }

    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    if (ok) {
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = PadL(@"已导出硬件诊断报告", @"Diagnostics Report Exported");
        alert.informativeText = [NSString stringWithFormat:
            PadL(@"已保存至：\n%@\n\n报告仅包含只读硬件遥测信息，不含账号或 Wi-Fi 密码。",
                 @"Saved to:\n%@\n\nContains read-only hardware telemetry only (no credentials)."),
            filePath];
        [alert addButtonWithTitle:PadL(@"在访达中显示", @"Reveal in Finder")];
        [alert addButtonWithTitle:PadL(@"关闭", @"Close")];
        if ([alert runModal] == NSAlertFirstButtonReturn) {
            [[NSWorkspace sharedWorkspace] activateFileViewerSelectingURLs:@[[NSURL fileURLWithPath:filePath]]];
        }
    } else {
        alert.alertStyle = NSAlertStyleWarning;
        alert.messageText = PadL(@"导出诊断报告失败", @"Failed to Export Diagnostics");
        alert.informativeText = writeErr.localizedDescription ?: @"";
        [alert runModal];
    }
}

- (void)actionOpenReleasesPage:(id)sender {
    (void)sender;
    NSString *fallback = @"https://github.com/xin1104/oneplus-pad-pro-macos/releases";
    NSString *chosen = (self.lastCheckedUrl && opd2404_is_safe_release_url(self.lastCheckedUrl.UTF8String))
        ? self.lastCheckedUrl : fallback;
    NSURL *target = [NSURL URLWithString:chosen];
    if (target) {
        [[NSWorkspace sharedWorkspace] openURL:target];
    }
}

- (void)pollOtaStatus {
    NSString *err = nil;
    NSString *reply = PadBootdRequest(@"ota-status", &err);
    if (!reply) return;

    NSString *state = @"idle";
    NSString *stage = @"";
    int percent = self.otaPercent;
    int code = 0;
    for (NSString *tok in [reply componentsSeparatedByCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]) {
        if ([tok hasPrefix:@"state="]) state = [tok substringFromIndex:6];
        else if ([tok hasPrefix:@"stage="]) stage = [tok substringFromIndex:6];
        else if ([tok hasPrefix:@"percent="]) percent = [[tok substringFromIndex:8] intValue];
        else if ([tok hasPrefix:@"code="]) code = [[tok substringFromIndex:5] intValue];
    }

    self.otaPercent = percent;
    self.otaStage = stage;
    if ([state isEqualToString:@"running"]) {
        [self rebuildMenu];
        return;
    }

    [self.otaPollTimer invalidate];
    self.otaPollTimer = nil;
    self.updatingOnline = NO;
    [self rebuildMenu];

    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *done = [[NSAlert alloc] init];
    if ([state isEqualToString:@"done"] && code == 0) {
        done.alertStyle = NSAlertStyleInformational;
        done.messageText = PadL(@"GitHub 在线更新已完成", @"GitHub Update Complete");
        done.informativeText = PadL(
            @"新版本内核与驱动已写入启动分区，旧版本已自动备份至 EFI/PREV 回退槽。重启平板后即可生效。",
            @"The updated kernel and drivers have been installed with EFI/PREV backup. Restart to apply.");
        [done addButtonWithTitle:PadL(@"立即重启", @"Restart Now")];
        [done addButtonWithTitle:PadL(@"稍后重启", @"Restart Later")];
        if ([done runModal] == NSAlertFirstButtonReturn) {
            NSString *reErr = nil;
            PadBootdRequest(@"restart macos", &reErr);
        }
    } else {
        done.alertStyle = NSAlertStyleWarning;
        done.messageText = PadL(@"GitHub 在线更新未能完成", @"GitHub Update Failed");
        done.informativeText = [NSString stringWithFormat:
            PadL(@"更新在阶段“%@”中止（错误码 %d）。旧系统与个人数据未受影响，请检查网络连通性后重试。",
                 @"Update stopped at stage '%@' (code %d). Your current system and data remain intact. Check network access and retry."),
            stage.length > 0 ? stage : @"unknown", code];
        [done addButtonWithTitle:PadL(@"好", @"OK")];
        [done runModal];
    }
}

- (void)runOnlineUpdateWithTag:(NSString *)tag {
    if (self.updatingOnline) return;
    if (access(PAD_UPDATE_BIN_PATH, X_OK) != 0) {
        [NSApp activateIgnoringOtherApps:YES];
        NSAlert *alert = [[NSAlert alloc] init];
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = PadL(@"未检测到在线升级组件", @"Online Updater Not Installed");
        alert.informativeText = PadL(@"当前系统未预装 macOS 内置在线升级工具，请前往项目 Releases 页面下载新版升级。",
                                     @"The built-in macOS online updater is not installed yet. Open the Releases page to upgrade.");
        [alert addButtonWithTitle:PadL(@"打开 Releases 页面", @"Open Releases Page")];
        [alert addButtonWithTitle:PadL(@"关闭", @"Close")];
        if ([alert runModal] == NSAlertFirstButtonReturn) {
            [self actionOpenReleasesPage:nil];
        }
        return;
    }

    NSString *cleanTag = nil;
    if (tag.length > 0 && tag.length <= 44) {
        PadGhPart core[3];
        const char *pre = NULL;
        if (padGhVersion(tag.UTF8String, core, &pre)) {
            cleanTag = tag;
        }
    }

    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *confirm = [[NSAlert alloc] init];
    confirm.alertStyle = NSAlertStyleInformational;
    confirm.messageText = cleanTag
        ? [NSString stringWithFormat:PadL(@"从 GitHub 直接更新至 %@？", @"Update from GitHub to %@?"), cleanTag]
        : (self.allowPrereleaseUpdates
           ? PadL(@"从 GitHub 预览版渠道拉取并在线更新系统？", @"Update from GitHub Pre-release Channel?")
           : PadL(@"从 GitHub 拉取并在线更新系统？", @"Update Directly from GitHub?"));
    confirm.informativeText = PadL(
        @"全程在平板 macOS 本机完成，无需退回 Android，也无需连接另一台电脑。系统会自动从 GitHub 下载并校验新版驱动与内核，完整保留所有个人数据，并将旧版引导备份至 EFI/PREV 回退槽。\n\n首次更新会自动准备官方签名运行环境，整个过程约需 1~3 分钟。",
        @"Runs directly on this tablet in macOS—no Android reboot or second computer needed. Downloads and verifies the latest GitHub Release, preserves all personal data, and backs up the current boot slot to EFI/PREV.\n\nTypically takes 1-3 minutes.");
    [confirm addButtonWithTitle:PadL(@"开始更新", @"Start Update")];
    [confirm addButtonWithTitle:PadL(@"取消", @"Cancel")];
    if ([confirm runModal] != NSAlertFirstButtonReturn) {
        return;
    }

    NSString *cmd = cleanTag
        ? [NSString stringWithFormat:@"ota-start %@", cleanTag]
        : (self.allowPrereleaseUpdates ? @"ota-start --prerelease" : @"ota-start");
    NSString *err = nil;
    NSString *reply = PadBootdRequest(cmd, &err);
    if (!reply) {
        [NSApp activateIgnoringOtherApps:YES];
        NSAlert *fail = [[NSAlert alloc] init];
        fail.alertStyle = NSAlertStyleWarning;
        fail.messageText = PadL(@"无法启动 GitHub 在线更新", @"Unable to Start GitHub Update");
        fail.informativeText = err ?: PadL(@"后台引导服务未就绪，请稍后重试。", @"Boot switch service is not ready.");
        [fail addButtonWithTitle:PadL(@"好", @"OK")];
        [fail runModal];
        return;
    }

    self.updatingOnline = YES;
    self.otaPercent = 0;
    self.otaStage = @"starting";
    [self rebuildMenu];

    [self.otaPollTimer invalidate];
    __weak typeof(self) weakSelf = self;
    self.otaPollTimer = [NSTimer scheduledTimerWithTimeInterval:1.0
                                                        repeats:YES
                                                          block:^(NSTimer * _Nonnull timer) {
        (void)timer;
        [weakSelf pollOtaStatus];
    }];
}

- (void)actionOnlineUpgradeNow:(id)sender {
    (void)sender;
    NSString *targetTag = (self.lastUpdateState == PAD_UPDATE_STATE_AVAILABLE && self.lastCheckedTag.length > 0)
        ? self.lastCheckedTag
        : nil;
    [self runOnlineUpdateWithTag:targetTag];
}

- (void)actionShowMaintenanceGuide:(id)sender {
    (void)sender;
    NSString *ver = PadCurrentProjectVersion();
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleInformational;
    alert.messageText = [NSString stringWithFormat:
        PadL(@"无损升级与重装维护指引（当前 v%@）", @"Upgrade & Maintenance Guide (Current v%@)"), ver];
    alert.informativeText = PadL(
        @"推荐在当前 macOS 内直接完成 GitHub 在线更新，完整保留 macOS 与 Android 个人数据：\n\n"
        @"1. 平板本机 GitHub 在线更新（推荐）：点击菜单栏“从 GitHub 拉取并在线更新…”，无需退回 Android、无需第二台电脑，自动备份旧版至 EFI/PREV。\n\n"
        @"2. Fastboot 触控 / USB 引导维护：进入 Fastboot 后通过 installer.img 或电脑端脚本无损升级或恢复原厂。\n\n"
        @"提示：升级前请确保电量充足，并保留重要文件备份。",
        @"Update directly from GitHub in macOS while preserving all macOS and Android data:\n\n"
        @"1. On-Device GitHub Update (Recommended): Click 'Update Directly from GitHub…' in the menu bar. No Android reboot or second computer required; automatically backs up to EFI/PREV.\n\n"
        @"2. Fastboot Touch Wizard / USB CLI: Boot installer.img in Fastboot to upgrade or restore stock.\n\n"
        @"Tip: Keep sufficient battery charge and maintain backups before upgrading.");
    [alert addButtonWithTitle:PadL(@"打开 Releases 页面", @"Open Releases Page")];
    [alert addButtonWithTitle:PadL(@"关闭", @"Close")];
    if ([alert runModal] == NSAlertFirstButtonReturn) {
        [self actionOpenReleasesPage:nil];
    }
}

- (void)presentUpdateResultWithTag:(NSString *)tag
                           htmlUrl:(NSString *)htmlUrl
                        prerelease:(BOOL)isPrerelease
                        currentVer:(NSString *)currentVer {
    self.checkingUpdate = NO;
    self.lastCheckedTag = tag;
    self.lastCheckedUrl = htmlUrl;
    self.lastCheckedPrerelease = isPrerelease;
    self.lastUpdateState = opd2404_classify_update_state(currentVer.UTF8String, tag ? tag.UTF8String : NULL);
    [self rebuildMenu];

    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];

    int cmp = -2;
    if (tag != nil) {
        cmp = opd2404_compare_semver(currentVer.UTF8String, tag.UTF8String);
        if (cmp == -2) {
            cmp = opd2404_compare_release_tag(currentVer.UTF8String, tag.UTF8String);
        }
    }

    NSString *tagLabel = isPrerelease
        ? [NSString stringWithFormat:PadL(@"%@（预览版）", @"%@ (Pre-release)"), tag ?: @""]
        : (tag ?: @"");

    if (cmp == -1) {
        BOOL canOnlineUpdate = (access(PAD_UPDATE_BIN_PATH, X_OK) == 0);
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = [NSString stringWithFormat:PadL(@"发现新版本 %@", @"Update Available: %@"), tagLabel];
        alert.informativeText = [NSString stringWithFormat:
            PadL(@"当前已安装 v%@，最新版本为 %@。无需退回 Android，可直接在线无损升级并保留所有个人数据。",
                 @"Installed: v%@, Latest: %@. You can upgrade directly in macOS without erasing data."),
            currentVer, tagLabel];
        if (canOnlineUpdate) {
            [alert addButtonWithTitle:PadL(@"立即在线升级", @"Upgrade Now")];
            [alert addButtonWithTitle:PadL(@"打开发布页面", @"Open Releases Page")];
            [alert addButtonWithTitle:PadL(@"稍后", @"Later")];
            NSModalResponse resp = [alert runModal];
            if (resp == NSAlertFirstButtonReturn) {
                [self runOnlineUpdateWithTag:tag];
            } else if (resp == NSAlertSecondButtonReturn) {
                [self actionOpenReleasesPage:nil];
            }
        } else {
            [alert addButtonWithTitle:PadL(@"打开发布页面", @"Open Releases Page")];
            [alert addButtonWithTitle:PadL(@"稍后", @"Later")];
            if ([alert runModal] == NSAlertFirstButtonReturn) {
                [self actionOpenReleasesPage:nil];
            }
        }
    } else if (cmp == 0 || cmp == 1) {
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = PadL(@"当前已是最新版本", @"Up to Date");
        alert.informativeText = [NSString stringWithFormat:
            PadL(@"当前版本 v%@（远端最新 %@）。", @"Current version v%@ (latest %@)."),
            currentVer, tagLabel];
        [alert addButtonWithTitle:PadL(@"好", @"OK")];
        [alert runModal];
    } else {
        alert.alertStyle = NSAlertStyleInformational;
        alert.messageText = PadL(@"未能解析远端版本号", @"Could Not Parse Remote Version");
        alert.informativeText = PadL(@"请直接前往项目页面查看发布说明。", @"Please visit the project page for release details.");
        [alert addButtonWithTitle:PadL(@"好", @"OK")];
        [alert runModal];
    }
}

- (void)presentUpdateUnavailableAlert {
    self.checkingUpdate = NO;
    self.lastUpdateState = PAD_UPDATE_STATE_ERROR;
    [self rebuildMenu];
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleInformational;
    alert.messageText = PadL(@"暂时无法获取最新版本信息", @"Unable to Check for Updates");
    alert.informativeText = PadL(@"请检查网络连接或稍后访问项目 Releases 页面手动查看。",
                                 @"Check your network connection or open the project Releases page manually.");
    [alert addButtonWithTitle:PadL(@"好", @"OK")];
    [alert runModal];
}

- (void)fetchReleasesListFallbackWithCurrentVer:(NSString *)currentVer {
    NSURL *listURL = [NSURL URLWithString:@"https://api.github.com/repos/xin1104/oneplus-pad-pro-macos/releases?per_page=10"];
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:listURL
                                                       cachePolicy:NSURLRequestReloadIgnoringLocalCacheData
                                                   timeoutInterval:8.0];
    [req setValue:@"application/vnd.github+json" forHTTPHeaderField:@"Accept"];
    [req setValue:@"OPD2404-PadCompanion" forHTTPHeaderField:@"User-Agent"];

    __weak typeof(self) weakSelf = self;
    NSURLSessionDataTask *task = [[NSURLSession sharedSession]
        dataTaskWithRequest:req
          completionHandler:^(NSData * _Nullable data, NSURLResponse * _Nullable response, NSError * _Nullable error) {
        dispatch_async(dispatch_get_main_queue(), ^{
            __strong typeof(weakSelf) strongSelf = weakSelf;
            if (!strongSelf) return;

            NSHTTPURLResponse *http = [response isKindOfClass:[NSHTTPURLResponse class]] ? (NSHTTPURLResponse *)response : nil;
            if (error || !data || !http || http.statusCode != 200) {
                [strongSelf presentUpdateUnavailableAlert];
                return;
            }

            id obj = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
            NSArray *arr = [obj isKindOfClass:[NSArray class]] ? (NSArray *)obj : nil;
            if (!arr || arr.count == 0) {
                [strongSelf presentUpdateResultWithTag:nil htmlUrl:nil prerelease:NO currentVer:currentVer];
                return;
            }

            NSUInteger count = MIN(arr.count, (NSUInteger)32);
            PadReleaseCandidate candidates[32];
            memset(candidates, 0, sizeof(candidates));
            NSUInteger validCount = 0;
            NSMutableArray<NSDictionary *> *kept = [NSMutableArray arrayWithCapacity:count];

            for (NSUInteger i = 0; i < count; ++i) {
                NSDictionary *entry = [arr[i] isKindOfClass:[NSDictionary class]] ? arr[i] : nil;
                if (!entry) continue;
                NSString *tag = [entry[@"tag_name"] isKindOfClass:[NSString class]] ? entry[@"tag_name"] : nil;
                NSString *url = [entry[@"html_url"] isKindOfClass:[NSString class]] ? entry[@"html_url"] : nil;
                BOOL draft = [entry[@"draft"] respondsToSelector:@selector(boolValue)] ? [entry[@"draft"] boolValue] : NO;
                BOOL pre = [entry[@"prerelease"] respondsToSelector:@selector(boolValue)] ? [entry[@"prerelease"] boolValue] : NO;
                candidates[validCount].tag_name = tag ? tag.UTF8String : NULL;
                candidates[validCount].html_url = url ? url.UTF8String : NULL;
                candidates[validCount].draft = draft;
                candidates[validCount].prerelease = pre;
                [kept addObject:entry];
                ++validCount;
            }

            int bestIdx = opd2404_select_latest_release(candidates, validCount);
            if (bestIdx < 0 || (NSUInteger)bestIdx >= kept.count) {
                [strongSelf presentUpdateResultWithTag:nil htmlUrl:nil prerelease:NO currentVer:currentVer];
                return;
            }
            NSDictionary *best = kept[(NSUInteger)bestIdx];
            NSString *tag = [best[@"tag_name"] isKindOfClass:[NSString class]] ? best[@"tag_name"] : nil;
            NSString *htmlUrl = [best[@"html_url"] isKindOfClass:[NSString class]] ? best[@"html_url"] : nil;
            BOOL pre = [best[@"prerelease"] respondsToSelector:@selector(boolValue)] ? [best[@"prerelease"] boolValue] : NO;
            [strongSelf presentUpdateResultWithTag:tag htmlUrl:htmlUrl prerelease:pre currentVer:currentVer];
        });
    }];
    [task resume];
}

- (void)checkUpdatesSilently:(BOOL)silent {
    if (self.checkingUpdate) return;
    self.checkingUpdate = YES;
    if (!silent) [self rebuildMenu];

    NSString *currentVer = PadCurrentProjectVersion();
    BOOL allowPre = self.allowPrereleaseUpdates;
    __weak typeof(self) weakSelf = self;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSDictionary *res = PadGithubCheckLatestForChannel(currentVer, nil, allowPre);
        dispatch_async(dispatch_get_main_queue(), ^{
            __strong typeof(weakSelf) strongSelf = weakSelf;
            if (!strongSelf) return;
            NSString *errCode = [res[@"error_code"] isKindOfClass:[NSString class]] ? res[@"error_code"] : @"";
            if (errCode.length > 0) {
                strongSelf.checkingUpdate = NO;
                if (!silent) {
                    [strongSelf presentUpdateUnavailableAlert];
                } else {
                    [strongSelf rebuildMenu];
                }
                return;
            }
            NSString *latest = [res[@"latest_version"] isKindOfClass:[NSString class]] ? res[@"latest_version"] : @"";
            NSString *tag = latest.length > 0 ? [@"v" stringByAppendingString:latest] : nil;
            NSString *url = [res[@"release_url"] isKindOfClass:[NSString class]] ? res[@"release_url"] : nil;
            BOOL pre = [res[@"is_prerelease"] respondsToSelector:@selector(boolValue)]
                ? [res[@"is_prerelease"] boolValue]
                : [latest containsString:@"-"];
            if (silent) {
                strongSelf.checkingUpdate = NO;
                strongSelf.lastCheckedTag = tag;
                strongSelf.lastCheckedUrl = url;
                strongSelf.lastCheckedPrerelease = pre;
                strongSelf.lastUpdateState = [res[@"has_update"] boolValue]
                    ? PAD_UPDATE_STATE_AVAILABLE : PAD_UPDATE_STATE_UP_TO_DATE;
                [strongSelf rebuildMenu];
            } else {
                [strongSelf presentUpdateResultWithTag:tag htmlUrl:url prerelease:pre currentVer:currentVer];
            }
        });
    });
}

- (void)actionCheckUpdates:(id)sender {
    (void)sender;
    [self checkUpdatesSilently:NO];
}

- (void)actionToggleBetaChannel:(id)sender {
    (void)sender;
    self.allowPrereleaseUpdates = !self.allowPrereleaseUpdates;
    [[NSUserDefaults standardUserDefaults] setBool:self.allowPrereleaseUpdates
                                            forKey:@OPD2404_COMPANION_PREF_BETA_CHANNEL];
    self.lastCheckedTag = nil;
    self.lastCheckedUrl = nil;
    self.lastCheckedPrerelease = NO;
    self.lastUpdateState = PAD_UPDATE_STATE_UNKNOWN;
    [self rebuildMenu];
    if (!self.checkingUpdate) {
        [self checkUpdatesSilently:YES];
    }
}

- (void)actionClearNext:(id)sender {
    (void)sender;
    NSString *err = nil;
    if (!PadBootdRequest(@"set-next none", &err)) {
        NSAlert *fail = [[NSAlert alloc] init];
        fail.alertStyle = NSAlertStyleWarning;
        fail.messageText = PadL(@"未能恢复默认启动项", @"Unable to Reset Boot Target");
        fail.informativeText = err ?: @"";
        [fail runModal];
    }
    [self rebuildMenu];
}

@end

int main(int argc, const char *argv[]) {
    (void)argc;
    (void)argv;
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        PadCompanionController *controller = [[PadCompanionController alloc] init];
        app.delegate = controller;
        [app run];
    }
    return 0;
}
