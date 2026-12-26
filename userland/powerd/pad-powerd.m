/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）电源与低电量模式守护进程（pad-powerd）。
 * - 监听 macOS 低电量模式（NSProcessInfoPowerStateDidChangeNotification），
 *   自动联动板级 GPU 性能上限（hw.opd2404_gpu_max_level），不覆盖动态刷新率，
 *   并在退出低电量模式或进程终止时精准还原原始设定。
 * - 持续监控电池电量与净放电状态，在电量极低（<= 3%）连续确认且不在唤醒宽限期内时，
 *   先刷新文件系统缓存再触发系统睡眠（IOPMSleepSystem），保护 APFS 卷不因硬掉电损坏。
 */
#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
#import <IOKit/IOMessage.h>
#import <IOKit/ps/IOPowerSources.h>
#import <IOKit/ps/IOPSKeys.h>
#import <IOKit/pwr_mgt/IOPMLib.h>
#include <dispatch/dispatch.h>
#include <libkern/OSThermalNotification.h>
#include <notify.h>
#include <os/log.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/sysctl.h>
#include <time.h>
#include <unistd.h>

#include "PowerPolicy.h"

#define PAD_POWERD_ID "org.opd2404.powerd"

static os_log_t gLog;
static PadPowerGuard gGuard;
static PadLpmState gLpm;
static bool gDesiredLpm = false;
static bool gLpmRetryPending = false;
static io_connect_t gRootPowerPort = IO_OBJECT_NULL;
static IONotificationPortRef gPowerNotifyPort = NULL;
static io_object_t gPowerNotifier = IO_OBJECT_NULL;
static int gThermalNotifyToken = NOTIFY_TOKEN_INVALID;
static uint64_t gLastThermalPressure = OPD2404_THERMAL_PRESSURE_UNKNOWN;
static volatile sig_atomic_t gStopping = 0;

static uint64_t monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}

static bool read_sysctl_int(const char *name, int *out) {
    int val = 0;
    size_t len = sizeof(val);
    if (sysctlbyname(name, &val, &len, NULL, 0) == 0 && len == sizeof(val)) {
        if (out) *out = val;
        return true;
    }
    return false;
}

static bool write_sysctl_int(const char *name, int val) {
    return sysctlbyname(name, NULL, NULL, &val, sizeof(val)) == 0;
}

static void apply_lpm_state(bool enabled) {
    gDesiredLpm = enabled;
    int curGpu = 0;
    bool haveGpu = read_sysctl_int("hw.opd2404_gpu_max_level", &curGpu);

    /* 同步 CPU 大核/超大核低电量甜点频段上限（保留用户显式配置 0=关闭限频语义） */
    int curCpuCap = 0;
    bool haveCpuCap = read_sysctl_int("hw.opd2404_cpu_lpm_max_mhz", &curCpuCap);
    int targetCpuCap = opd2404_lpm_cpu_cap_mhz_ex(enabled, haveCpuCap, curCpuCap);
    bool cpuCapOk = true;
    if (enabled && targetCpuCap > 0 && (!haveCpuCap || curCpuCap != targetCpuCap)) {
        cpuCapOk = write_sysctl_int("hw.opd2404_cpu_lpm_max_mhz", targetCpuCap);
    }

    /* 写入统一低电量标志 hw.opd2404_lpm（驱动层联动 CPU 大核/超大核甜点限频与 L3/DDR 节能） */
    int lpmFlag = enabled ? 1 : 0;
    bool lpmFlagOk = write_sysctl_int("hw.opd2404_lpm", lpmFlag);
    if (lpmFlagOk) {
        os_log(gLog, "低电量联动：hw.opd2404_lpm=%d（CPU 大核甜点上限 %d MHz）",
               lpmFlag, enabled ? targetCpuCap : 0);
    }

    /* D07: CPU 上限与统一 LPM 标志全部写入成功后再变更 GPU 上限，防止部分失败导致 GPU 原值丢失 */
    if (!lpmFlagOk || !cpuCapOk) {
        gLpmRetryPending = true;
        return;
    }

    PadLpmPlan plan = opd2404_lpm_plan(&gLpm, enabled, haveGpu, curGpu);
    bool gpuWriteOk = true;
    if (plan.write_gpu) {
        gpuWriteOk = write_sysctl_int("hw.opd2404_gpu_max_level", plan.gpu_max_level);
        if (gpuWriteOk) {
            os_log(gLog, "低电量联动：设置 GPU 上限档位 -> %d（原值 %d）", plan.gpu_max_level, curGpu);
        }
    }
    bool allOk = gpuWriteOk && !plan.defer_commit;
    opd2404_lpm_commit(&gLpm, &plan, allOk);
    gLpmRetryPending = !allOk;
}

static void sync_thermal_pressure(void) {
    if (gThermalNotifyToken == NOTIFY_TOKEN_INVALID) return;
    int rawLevel = -1;
    if (!read_sysctl_int("hw.opd2404_thermal_pressure", &rawLevel)) {
        char buf[1024] = {0};
        size_t len = sizeof(buf) - 1;
        if (sysctlbyname("hw.opd2404_thermal_status", buf, &len, NULL, 0) == 0) {
            const char *p = strstr(buf, "level=");
            if (p) rawLevel = atoi(p + 6);
        }
    }
    uint64_t next = opd2404_thermal_pressure_from_level(rawLevel);
    if (!opd2404_thermal_pressure_should_post(gLastThermalPressure, next)) {
        if (next == OPD2404_THERMAL_PRESSURE_UNKNOWN) gLastThermalPressure = next;
        return;
    }
    const char *key = kOSThermalNotificationPressureLevelName ? kOSThermalNotificationPressureLevelName
                                                              : OPD2404_THERMAL_NOTIFY_NAME;
    if (notify_set_state(gThermalNotifyToken, next) == NOTIFY_STATUS_OK &&
        notify_post(key) == NOTIFY_STATUS_OK) {
        gLastThermalPressure = next;
        os_log(gLog, "温控压力桥接：kernel level=%d -> %s=%llu",
               rawLevel, key, (unsigned long long)next);
    }
}

static PadPowerSample read_power_sample(void) {
    PadPowerSample s;
    memset(&s, 0, sizeof(s));
    s.percent = -1;
    s.now_ms = monotonic_ms();

    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPMPowerSource"));
    if (svc != IO_OBJECT_NULL) {
        CFMutableDictionaryRef props = NULL;
        if (IORegistryEntryCreateCFProperties(svc, &props, kCFAllocatorDefault, 0) == KERN_SUCCESS && props) {
            NSDictionary *dict = CFBridgingRelease(props);
            NSNumber *installed = [dict[@"BatteryInstalled"] isKindOfClass:[NSNumber class]] ? dict[@"BatteryInstalled"] : nil;
            NSNumber *cur = [dict[@"CurrentCapacity"] isKindOfClass:[NSNumber class]] ? dict[@"CurrentCapacity"] : nil;
            NSNumber *max = [dict[@"MaxCapacity"] isKindOfClass:[NSNumber class]] ? dict[@"MaxCapacity"] : nil;
            NSNumber *ext = [dict[@"ExternalConnected"] isKindOfClass:[NSNumber class]] ? dict[@"ExternalConnected"] : nil;
            NSNumber *chg = [dict[@"IsCharging"] isKindOfClass:[NSNumber class]] ? dict[@"IsCharging"] : nil;
            NSNumber *amp = [dict[@"InstantAmperage"] isKindOfClass:[NSNumber class]]
                                ? dict[@"InstantAmperage"]
                                : ([dict[@"Amperage"] isKindOfClass:[NSNumber class]] ? dict[@"Amperage"] : nil);
            s.battery_present = installed ? installed.boolValue : (cur != nil && max != nil);
            if (cur && max && max.intValue > 0) {
                int pct = (int)(((int64_t)cur.intValue * 100) / max.intValue);
                if (pct < 0) pct = 0;
                if (pct > 100) pct = 100;
                s.percent = pct;
            }
            s.external_power = ext.boolValue;
            s.is_charging = chg.boolValue;
            if (amp) s.current_ma = amp.intValue;
        }
        IOObjectRelease(svc);
    }
    return s;
}

static bool trigger_protective_sleep(int percent) {
    os_log_error(gLog, "电池电量极低（%d%%）且处于净放电状态，执行落盘并触发系统睡眠保护数据", percent);
    sync();
    bool ok = false;
    io_connect_t port = (gRootPowerPort != IO_OBJECT_NULL) ? gRootPowerPort : IOPMFindPowerManagement(MACH_PORT_NULL);
    if (port != IO_OBJECT_NULL) {
        IOReturn rc = IOPMSleepSystem(port);
        if (rc == kIOReturnSuccess) {
            ok = true;
        } else {
            os_log_error(gLog, "IOPMSleepSystem 返回错误 0x%x", rc);
        }
        if (port != gRootPowerPort) {
            IOServiceClose(port);
        }
    }
    return ok;
}

static void poll_battery_guard(void) {
    @autoreleasepool {
        PadPowerSample s = read_power_sample();
        enum PadPowerAction act = opd2404_power_step(&gGuard, &s);
        if (act == PAD_PWR_ACTION_WARN) {
            os_log(gLog, "电池电量偏低（%d%%），建议尽快连接充电器", s.percent);
        } else if (act == PAD_PWR_ACTION_SLEEP) {
            bool ok = trigger_protective_sleep(s.percent);
            opd2404_power_on_sleep_result(&gGuard, monotonic_ms(), ok);
        }
    }
}

static void power_source_callback(void *context) {
    (void)context;
    poll_battery_guard();
}

static void system_power_callback(void *refCon, io_service_t service, natural_t messageType, void *messageArgument) {
    (void)refCon;
    (void)service;
    switch (messageType) {
        case kIOMessageCanSystemSleep:
        case kIOMessageSystemWillSleep:
            if (gRootPowerPort != IO_OBJECT_NULL) {
                IOAllowPowerChange(gRootPowerPort, (long)messageArgument);
            }
            break;
        case kIOMessageSystemHasPoweredOn:
            opd2404_power_guard_on_wake(&gGuard, monotonic_ms());
            os_log(gLog, "系统唤醒：重置极低电量休眠保护宽限期");
            break;
        default:
            break;
    }
}

static void install_signal_source(int sig, dispatch_source_t *outSource) {
    void (*prev)(int) = signal(sig, SIG_IGN);
    dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)sig, 0,
                                                   dispatch_get_main_queue());
    if (src) {
        dispatch_source_set_event_handler(src, ^{
            gStopping = 1;
            CFRunLoopStop(CFRunLoopGetMain());
        });
        dispatch_resume(src);
    } else {
        /* 创建信号源失败时恢复原有信号处理方式，避免进程无法响应终止信号 */
        signal(sig, prev);
    }
    if (outSource) *outSource = src;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        bool once = false;
        for (int i = 1; i < argc; ++i) {
            if (strcmp(argv[i], "--once") == 0) once = true;
            else {
                fprintf(stderr, "用法: pad-powerd [--once]\n");
                return 2;
            }
        }

        gLog = os_log_create(PAD_POWERD_ID, "daemon");
        opd2404_power_guard_init(&gGuard, monotonic_ms());
        opd2404_lpm_init(&gLpm);

        const char *thermalKey = kOSThermalNotificationPressureLevelName
                                     ? kOSThermalNotificationPressureLevelName
                                     : OPD2404_THERMAL_NOTIFY_NAME;
        (void)notify_register_check(thermalKey, &gThermalNotifyToken);

        apply_lpm_state([NSProcessInfo processInfo].lowPowerModeEnabled);
        poll_battery_guard();
        sync_thermal_pressure();
        if (once) {
            apply_lpm_state(false);
            if (gThermalNotifyToken != NOTIFY_TOKEN_INVALID) {
                notify_cancel(gThermalNotifyToken);
                gThermalNotifyToken = NOTIFY_TOKEN_INVALID;
            }
            return 0;
        }

        dispatch_source_t sigTermSrc = nil, sigIntSrc = nil;
        install_signal_source(SIGTERM, &sigTermSrc);
        install_signal_source(SIGINT, &sigIntSrc);

        id lpmObs = [[NSNotificationCenter defaultCenter]
            addObserverForName:NSProcessInfoPowerStateDidChangeNotification
                        object:nil
                         queue:[NSOperationQueue mainQueue]
                    usingBlock:^(NSNotification * _Nonnull note) {
            (void)note;
            apply_lpm_state([NSProcessInfo processInfo].lowPowerModeEnabled);
        }];

        gRootPowerPort = IORegisterForSystemPower(NULL, &gPowerNotifyPort, system_power_callback, &gPowerNotifier);
        if (gRootPowerPort != IO_OBJECT_NULL && gPowerNotifyPort != NULL) {
            CFRunLoopAddSource(CFRunLoopGetMain(),
                               IONotificationPortGetRunLoopSource(gPowerNotifyPort),
                               kCFRunLoopCommonModes);
        }

        CFRunLoopSourceRef psSource = IOPSNotificationCreateRunLoopSource(power_source_callback, NULL);
        if (psSource) {
            CFRunLoopAddSource(CFRunLoopGetMain(), psSource, kCFRunLoopCommonModes);
        }

        NSTimer *timer = [NSTimer scheduledTimerWithTimeInterval:15.0
                                                         repeats:YES
                                                           block:^(NSTimer * _Nonnull t) {
            (void)t;
            if (gLpmRetryPending || opd2404_lpm_needs_retry(&gLpm, gDesiredLpm)) {
                apply_lpm_state(gDesiredLpm);
            }
            poll_battery_guard();
            sync_thermal_pressure();
        }];

        CFRunLoopRun();

        [timer invalidate];
        if (gThermalNotifyToken != NOTIFY_TOKEN_INVALID) {
            notify_cancel(gThermalNotifyToken);
            gThermalNotifyToken = NOTIFY_TOKEN_INVALID;
        }
        if (sigTermSrc) dispatch_source_cancel(sigTermSrc);
        if (sigIntSrc) dispatch_source_cancel(sigIntSrc);
        if (psSource) {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), psSource, kCFRunLoopCommonModes);
            CFRelease(psSource);
        }
        if (gPowerNotifyPort) {
            CFRunLoopRemoveSource(CFRunLoopGetMain(),
                                  IONotificationPortGetRunLoopSource(gPowerNotifyPort),
                                  kCFRunLoopCommonModes);
            IODeregisterForSystemPower(&gPowerNotifier);
            IOServiceClose(gRootPowerPort);
            IONotificationPortDestroy(gPowerNotifyPort);
            gPowerNotifyPort = NULL;
            gRootPowerPort = IO_OBJECT_NULL;
        }
        [[NSNotificationCenter defaultCenter] removeObserver:lpmObs];
        apply_lpm_state(false);
    }
    return 0;
}
