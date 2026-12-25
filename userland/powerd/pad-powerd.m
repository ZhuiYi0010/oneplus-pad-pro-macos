/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）电源与低电量模式守护进程（pad-powerd）。
 * - 监听 macOS 低电量模式（NSProcessInfoPowerStateDidChangeNotification），
 *   自动联动板级 GPU 性能上限（hw.opd2404_gpu_max_level）与面板刷新率（hw.opd2404_panel_hz），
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
static io_connect_t gRootPowerPort = IO_OBJECT_NULL;
static IONotificationPortRef gPowerNotifyPort = NULL;
static io_object_t gPowerNotifier = IO_OBJECT_NULL;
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
    int curGpu = 0, curPanel = 0;
    bool haveGpu = read_sysctl_int("hw.opd2404_gpu_max_level", &curGpu);
    bool havePanel = read_sysctl_int("hw.opd2404_panel_hz", &curPanel);

    /* 若未来内核导出统一 hw.opd2404_lpm，也顺带同步写入 */
    int lpmFlag = enabled ? 1 : 0;
    (void)write_sysctl_int("hw.opd2404_lpm", lpmFlag);

    PadLpmApply act = opd2404_lpm_plan(&gLpm, enabled, haveGpu, curGpu, havePanel, curPanel);
    if (act.write_gpu) {
        if (write_sysctl_int("hw.opd2404_gpu_max_level", act.gpu_max_level)) {
            os_log(gLog, "低电量联动：设置 GPU 上限档位 -> %d（原值 %d）", act.gpu_max_level, curGpu);
        }
    }
    if (act.write_panel) {
        if (write_sysctl_int("hw.opd2404_panel_hz", act.panel_hz)) {
            os_log(gLog, "低电量联动：设置屏幕刷新率 -> %d Hz（原值 %d）", act.panel_hz, curPanel);
        }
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

static void trigger_protective_sleep(int percent) {
    os_log_error(gLog, "电池电量极低（%d%%）且处于净放电状态，执行落盘并触发系统睡眠保护数据", percent);
    sync();
    io_connect_t port = (gRootPowerPort != IO_OBJECT_NULL) ? gRootPowerPort : IOPMFindPowerManagement(MACH_PORT_NULL);
    if (port != IO_OBJECT_NULL) {
        IOReturn rc = IOPMSleepSystem(port);
        if (rc != kIOReturnSuccess) {
            os_log_error(gLog, "IOPMSleepSystem 返回错误 0x%x", rc);
        }
        if (port != gRootPowerPort) {
            IOServiceClose(port);
        }
    }
}

static void poll_battery_guard(void) {
    @autoreleasepool {
        PadPowerSample s = read_power_sample();
        enum PadPowerAction act = opd2404_power_step(&gGuard, &s);
        if (act == PAD_PWR_ACTION_WARN) {
            os_log(gLog, "电池电量偏低（%d%%），建议尽快连接充电器", s.percent);
        } else if (act == PAD_PWR_ACTION_SLEEP) {
            trigger_protective_sleep(s.percent);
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
    signal(sig, SIG_IGN);
    dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)sig, 0,
                                                   dispatch_get_main_queue());
    if (src) {
        dispatch_source_set_event_handler(src, ^{
            gStopping = 1;
            CFRunLoopStop(CFRunLoopGetMain());
        });
        dispatch_resume(src);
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

        apply_lpm_state([NSProcessInfo processInfo].lowPowerModeEnabled);
        poll_battery_guard();
        if (once) {
            apply_lpm_state(false);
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
            poll_battery_guard();
        }];

        CFRunLoopRun();

        [timer invalidate];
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
