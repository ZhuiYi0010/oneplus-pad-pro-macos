/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）四向自动旋屏与触控坐标同步守护进程（pad-rotated）。
 * - 读取内核传感器状态（hw.opd2404_sensors_status）中的 ICM4x607 加速度计数据，结合滞回防抖与
 *   磁吸键盘保护套状态（PadPogoKeyboard）自动决策屏幕方向（0° / 90° / 180° / 270°）。
 * - 通过运行时动态加载 MonitorPanel.framework 并校验全部方法类型编码后调用 MPDisplay -setOrientation:，
 *   每次旋转后均通过公开 CGDisplayRotation() 回读实际生效角度，再无特权同步至 PadTouchDigitizer 的
 *   opd2404-touch-rotation 属性，确保画面、触控与手写笔坐标始终一致。
 * - 旧内核未导出 opd2404-touch-rotation 时，只允许归位到无需坐标变换的 0°。
 * - 响应 PadCompanion 写入的 org.opd2404.rotated / Locked 偏好与 org.opd2404.rotated.prefs 通知。
 */
#import <Foundation/Foundation.h>
#include <CoreGraphics/CoreGraphics.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOMessage.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <notify.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <os/log.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/sysctl.h>
#include <time.h>

#include "AutoRotatePolicy.h"
#include "../../package/PadTouchRotation.h"

#define PAD_COVER_CLASS           "PadPogoKeyboard"
#define PAD_COVER_ATTACH_KEY      "opd2404-keyboard-attached"
#define PAD_COVER_ATTACH_FALLBACK "pad-cover-attached"
#define PAD_TOUCH_CLASS           "PadTouchDigitizer"

typedef struct {
    bool ready;
    char reason[200];
    Class mgrClass;
    Class displayClass;
    SEL sharedMgr;
    SEL displayWithID;
    SEL canChange;
    SEL getOrient;
    SEL setOrient;
} MonitorPanelBackend;

static os_log_t gLog;
static MonitorPanelBackend gMp;
static PadRotateConfig gCfg;
static PadRotateState gState;
static bool gAllowUnrotatedTouch = false;
static bool gTouchSyncReady = false;
static int gLastSyncedTouchDeg = -1;
static PadAccelFreshness gAccelFresh;

static IONotificationPortRef gIoPort = NULL;
static io_iterator_t gCoverMatchIter = IO_OBJECT_NULL;
static io_iterator_t gCoverTermIter = IO_OBJECT_NULL;
static io_service_t gCoverSvc = IO_OBJECT_NULL;
static io_object_t gCoverInterest = IO_OBJECT_NULL;
static io_service_t gTouchSvc = IO_OBJECT_NULL;

static uint64_t monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}

static bool method_encoding_matches(Method m, const char *expected) {
    if (!m || !expected) return false;
    const char *raw = method_getTypeEncoding(m);
    if (!raw) return false;
    char stripped[64];
    size_t k = 0;
    for (const char *p = raw; *p && k + 1 < sizeof(stripped); ++p) {
        if (*p < '0' || *p > '9') stripped[k++] = *p;
    }
    stripped[k] = '\0';
    return strcmp(stripped, expected) == 0;
}

static void init_monitor_panel_backend(void) {
    memset(&gMp, 0, sizeof(gMp));
    if (!dlopen("/System/Library/PrivateFrameworks/MonitorPanel.framework/MonitorPanel", RTLD_LAZY | RTLD_LOCAL)) {
        snprintf(gMp.reason, sizeof(gMp.reason), "无法加载 MonitorPanel 框架");
        return;
    }
    gMp.mgrClass = objc_getClass("MPDisplayMgr");
    gMp.displayClass = objc_getClass("MPDisplay");
    gMp.sharedMgr = sel_registerName("sharedMgr");
    gMp.displayWithID = sel_registerName("displayWithID:");
    gMp.canChange = sel_registerName("canChangeOrientation");
    gMp.getOrient = sel_registerName("orientation");
    gMp.setOrient = sel_registerName("setOrientation:");

    const char *missing = NULL;
    if (!gMp.mgrClass) missing = "MPDisplayMgr 类";
    else if (!gMp.displayClass) missing = "MPDisplay 类";
    else if (!method_encoding_matches(class_getClassMethod(gMp.mgrClass, gMp.sharedMgr), "@@:")) missing = "sharedMgr";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.mgrClass, gMp.displayWithID), "@@:i")) missing = "displayWithID:";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.displayClass, gMp.canChange), "B@:")) missing = "canChangeOrientation";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.displayClass, gMp.getOrient), "i@:")) missing = "orientation";
    else if (!method_encoding_matches(class_getInstanceMethod(gMp.displayClass, gMp.setOrient), "v@:i")) missing = "setOrientation:";

    if (missing) {
        snprintf(gMp.reason, sizeof(gMp.reason), "MonitorPanel 缺少或签名不匹配：%s", missing);
        return;
    }
    gMp.ready = true;
    snprintf(gMp.reason, sizeof(gMp.reason), "已就绪");
}

static CGDirectDisplayID builtin_panel_display(void) {
    CGDirectDisplayID ids[8];
    uint32_t count = 0;
    if (CGGetOnlineDisplayList(8, ids, &count) != kCGErrorSuccess) return kCGNullDirectDisplay;
    for (uint32_t i = 0; i < count; ++i) {
        if (CGDisplayIsBuiltin(ids[i])) return ids[i];
    }
    return kCGNullDirectDisplay;
}

static int read_display_degrees(CGDirectDisplayID d) {
    if (!d) return -1;
    int deg = (((int)(CGDisplayRotation(d) + 0.5)) % 360 + 360) % 360;
    return opd2404_rot_valid_deg(deg) ? deg : -1;
}

static bool session_is_on_console(void) {
    CFDictionaryRef dict = CGSessionCopyCurrentDictionary();
    if (!dict) {
        /* LoginWindow 阶段可能无会话字典，按当前控制台处理 */
        return true;
    }
    CFBooleanRef onConsole = (CFBooleanRef)CFDictionaryGetValue(dict, kCGSessionOnConsoleKey);
    bool active = (onConsole != NULL && CFGetTypeID(onConsole) == CFBooleanGetTypeID() &&
                   CFBooleanGetValue(onConsole));
    CFRelease(dict);
    return active;
}

static bool apply_display_rotation(CGDirectDisplayID d, int deg, char *errBuf, size_t errCap) {
    if (!gMp.ready) {
        snprintf(errBuf, errCap, "%s", gMp.reason);
        return false;
    }
    if (!d || !opd2404_rot_valid_deg(deg)) {
        snprintf(errBuf, errCap, "无效的显示器或目标角度 %d", deg);
        return false;
    }
    id mgr = ((id (*)(Class, SEL))objc_msgSend)(gMp.mgrClass, gMp.sharedMgr);
    id disp = mgr ? ((id (*)(id, SEL, int))objc_msgSend)(mgr, gMp.displayWithID, (int)d) : nil;
    if (!disp) {
        snprintf(errBuf, errCap, "未在 MonitorPanel 中找到内屏对象");
        return false;
    }
    BOOL can = ((BOOL (*)(id, SEL))objc_msgSend)(disp, gMp.canChange);
    if (!can) {
        snprintf(errBuf, errCap, "当前内屏不支持旋转（canChangeOrientation=NO）");
        return false;
    }
    ((void (*)(id, SEL, int))objc_msgSend)(disp, gMp.setOrient, deg);
    snprintf(errBuf, errCap, "已提交旋转请求");
    return true;
}

static void refresh_touch_service(void) {
    if (gTouchSvc != IO_OBJECT_NULL) {
        IOObjectRelease(gTouchSvc);
        gTouchSvc = IO_OBJECT_NULL;
    }
    gTouchSyncReady = false;
    gLastSyncedTouchDeg = -1;

    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(PAD_TOUCH_CLASS));
    if (svc == IO_OBJECT_NULL) return;
    CFTypeRef prop = IORegistryEntryCreateCFProperty(svc, CFSTR(OPD2404_TOUCH_ROTATION_PROPERTY),
                                                     kCFAllocatorDefault, 0);
    if (prop) {
        gTouchSyncReady = (CFGetTypeID(prop) == CFNumberGetTypeID());
        CFRelease(prop);
    }
    gTouchSvc = svc;
}

static bool push_touch_rotation_once(int deg) {
    if (gTouchSvc == IO_OBJECT_NULL || !gTouchSyncReady) return false;

    CFNumberRef num = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &deg);
    if (!num) return false;
    kern_return_t kr = IORegistryEntrySetCFProperty(gTouchSvc, CFSTR(OPD2404_TOUCH_ROTATION_PROPERTY), num);
    CFRelease(num);
    if (kr == KERN_SUCCESS) {
        gLastSyncedTouchDeg = deg;
        return true;
    }
    return false;
}

/* 只同步 CGDisplayRotation 的回读值。首次启动、服务迟到或写入失败后都需重新同步。 */
static bool sync_shown_rotation(int shown) {
    if (!opd2404_rot_valid_deg(shown)) return false;
    opd2404_rotate_note_shown(&gState, shown);
    if (!gTouchSyncReady) refresh_touch_service();
    if (!gTouchSyncReady) return shown == 0;
    if (gLastSyncedTouchDeg == shown || push_touch_rotation_once(shown)) return true;
    /* 驱动可能已重启，重新匹配后重试一次。 */
    refresh_touch_service();
    return push_touch_rotation_once(shown);
}

static bool read_sensors_status_text(char *buf, size_t cap) {
    if (!buf || cap < 2) return false;
    size_t len = cap - 1;
    if (sysctlbyname("hw.opd2404_sensors_status", buf, &len, NULL, 0) != 0) {
        buf[0] = '\0';
        return false;
    }
    if (len >= cap) len = cap - 1;
    buf[len] = '\0';
    return true;
}

static void load_boot_arg_map(void) {
    char args[2048];
    size_t len = sizeof(args) - 1;
    if (sysctlbyname("kern.bootargs", args, &len, NULL, 0) != 0) return;
    if (len >= sizeof(args)) len = sizeof(args) - 1;
    args[len] = '\0';

    const char *key = "opd2404-rotate-map=";
    size_t klen = strlen(key);
    const char *p = strstr(args, key);
    if (!p) return;
    if (p != args && p[-1] != ' ') return;
    p += klen;
    char spec[64];
    size_t i = 0;
    while (p[i] && p[i] != ' ' && i + 1 < sizeof(spec)) {
        spec[i] = p[i];
        ++i;
    }
    spec[i] = '\0';
    uint16_t mapped[4];
    if (opd2404_rotate_parse_map(spec, mapped)) {
        memcpy(gCfg.edge_degrees, mapped, sizeof(mapped));
    }
}

static bool read_lock_pref(bool initialize) {
    CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_APP_ID));
    Boolean valid = false;
    Boolean locked = CFPreferencesGetAppBooleanValue(CFSTR(OPD2404_ROTATE_LOCK_KEY),
                                                     CFSTR(OPD2404_ROTATE_APP_ID), &valid);
    if (valid) return locked;
    /* 伴侣应用直接读取同一键。首次启动写入默认值，让菜单首次点击即可解锁。 */
    if (initialize) {
        CFPreferencesSetAppValue(CFSTR(OPD2404_ROTATE_LOCK_KEY), kCFBooleanTrue,
                                 CFSTR(OPD2404_ROTATE_APP_ID));
        if (!CFPreferencesAppSynchronize(CFSTR(OPD2404_ROTATE_APP_ID))) {
            os_log_error(gLog, "无法保存默认方向锁定偏好");
        }
    }
    return true;
}

static bool query_cover_attached_from_service(io_service_t svc) {
    if (svc == IO_OBJECT_NULL) return false;
    bool hasAttach = false;
    bool attachVal = false;
    CFTypeRef v = IORegistryEntryCreateCFProperty(svc, CFSTR(PAD_COVER_ATTACH_KEY), kCFAllocatorDefault, 0);
    if (!v) {
        v = IORegistryEntryCreateCFProperty(svc, CFSTR(PAD_COVER_ATTACH_FALLBACK), kCFAllocatorDefault, 0);
    }
    if (v) {
        if (CFGetTypeID(v) == CFBooleanGetTypeID()) {
            hasAttach = true;
            attachVal = CFBooleanGetValue((CFBooleanRef)v);
        } else if (CFGetTypeID(v) == CFNumberGetTypeID()) {
            long num = 0;
            if (CFNumberGetValue((CFNumberRef)v, kCFNumberLongType, &num)) {
                hasAttach = true;
                attachVal = (num != 0);
            }
        }
        CFRelease(v);
    }

    char transportBuf[32] = {0};
    const char *transport = NULL;
    CFTypeRef tv = IORegistryEntryCreateCFProperty(svc, CFSTR("Transport"), kCFAllocatorDefault, 0);
    if (tv) {
        if (CFGetTypeID(tv) == CFStringGetTypeID() &&
            CFStringGetCString((CFStringRef)tv, transportBuf, sizeof(transportBuf), kCFStringEncodingUTF8)) {
            transport = transportBuf;
        }
        CFRelease(tv);
    }
    return opd2404_is_docked_cover_transport(transport, hasAttach, attachVal);
}

static bool scan_any_docked_cover(void) {
    io_iterator_t iter = IO_OBJECT_NULL;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching(PAD_COVER_CLASS), &iter) != KERN_SUCCESS) {
        return false;
    }
    bool docked = false;
    io_service_t svc;
    while ((svc = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (!docked && query_cover_attached_from_service(svc)) {
            docked = true;
        }
        IOObjectRelease(svc);
    }
    IOObjectRelease(iter);
    return docked;
}

static void release_cover_watch(void) {
    if (gCoverInterest != IO_OBJECT_NULL) {
        IOObjectRelease(gCoverInterest);
        gCoverInterest = IO_OBJECT_NULL;
    }
    if (gCoverSvc != IO_OBJECT_NULL) {
        IOObjectRelease(gCoverSvc);
        gCoverSvc = IO_OBJECT_NULL;
    }
}

static void step_rotation_once(bool forceReadSensor) {
    uint64_t now = monotonic_ms();
    CGDirectDisplayID disp = builtin_panel_display();
    if (!disp || CGDisplayIsAsleep(disp) || !session_is_on_console()) {
        /* 唤醒或切回本会话时，其他会话可能已经改写触控服务。 */
        gLastSyncedTouchDeg = -1;
        return;
    }
    int shown = read_display_degrees(disp);
    if (shown < 0) return;
    bool synced = sync_shown_rotation(shown);

    int edge = PAD_EDGE_NONE;
    if (!gState.cover_attached && !gState.locked &&
        (gAllowUnrotatedTouch || (gTouchSyncReady && synced))) {
        char status[2048];
        if (read_sensors_status_text(status, sizeof(status))) {
            PadAccelReading accel;
            if (opd2404_parse_accel_status(status, &accel) &&
                opd2404_accel_sample_is_fresh(&gAccelFresh, accel.events, now, OPD2404_ACCEL_STALE_MS)) {
                (void)forceReadSensor;
                edge = opd2404_classify_gravity_edge(accel.x_milli, accel.y_milli, accel.z_milli);
            }
        }
    }

    int target = opd2404_rotate_step(&gState, &gCfg, edge, now);
    if (target < 0) return;
    if (target != 0 && !gAllowUnrotatedTouch && (!gTouchSyncReady || !synced)) {
        opd2404_rotate_notify_failed(&gState, now);
        return;
    }

    char errBuf[200];
    if (!apply_display_rotation(disp, target, errBuf, sizeof(errBuf))) {
        opd2404_rotate_notify_failed(&gState, monotonic_ms());
        os_log(gLog, "自动旋屏请求失败（目标 %d°）：%{public}s", target, errBuf);
        return;
    }

    int actual = read_display_degrees(disp);
    if (actual < 0) {
        opd2404_rotate_notify_failed(&gState, monotonic_ms());
        return;
    }
    if (!sync_shown_rotation(actual) && !gAllowUnrotatedTouch) {
        if (actual != shown) {
            os_log(gLog, "触控旋转同步失败，尝试回退内屏至 %d°", shown);
            (void)apply_display_rotation(disp, shown, errBuf, sizeof(errBuf));
            (void)sync_shown_rotation(read_display_degrees(disp));
        }
        opd2404_rotate_notify_failed(&gState, monotonic_ms());
        return;
    }
    if (actual != target) opd2404_rotate_notify_failed(&gState, monotonic_ms());
    os_log(gLog, "自动旋屏：目标 %d° -> 实际 %d°", target, actual);
}

static void cover_interest_cb(void *refCon, io_service_t service, natural_t messageType, void *messageArgument) {
    (void)refCon;
    (void)service;
    (void)messageArgument;
    if (messageType == kIOMessageServiceIsTerminated) {
        release_cover_watch();
        opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
        step_rotation_once(true);
    } else if (messageType == kIOMessageServicePropertyChange) {
        opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
        step_rotation_once(true);
    }
}

static void drain_cover_matched(void *refCon, io_iterator_t iter) {
    (void)refCon;
    io_service_t svc;
    while ((svc = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (query_cover_attached_from_service(svc)) {
            release_cover_watch();
            gCoverSvc = svc;
            (void)IOServiceAddInterestNotification(gIoPort, gCoverSvc, kIOGeneralInterest,
                                                   cover_interest_cb, NULL, &gCoverInterest);
        } else {
            IOObjectRelease(svc);
        }
    }
    opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
    step_rotation_once(true);
}

static void drain_cover_terminated(void *refCon, io_iterator_t iter) {
    (void)refCon;
    io_service_t svc;
    bool any = false;
    while ((svc = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        any = true;
        if (gCoverSvc != IO_OBJECT_NULL && IOObjectIsEqualTo(svc, gCoverSvc)) {
            release_cover_watch();
        }
        IOObjectRelease(svc);
    }
    if (any) {
        opd2404_rotate_set_cover(&gState, scan_any_docked_cover(), &gCfg, monotonic_ms());
        step_rotation_once(true);
    }
}

static void install_signal_source(int sig, dispatch_source_t *outSrc) {
    void (*prev)(int) = signal(sig, SIG_IGN);
    dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)sig, 0,
                                                   dispatch_get_main_queue());
    if (src) {
        dispatch_source_set_event_handler(src, ^{
            CFRunLoopStop(CFRunLoopGetMain());
        });
        dispatch_resume(src);
    } else {
        signal(sig, prev);
    }
    if (outSrc) *outSrc = src;
}

static int run_probe(void) {
    CGDirectDisplayID disp = builtin_panel_display();
    int shown = read_display_degrees(disp);
    refresh_touch_service();

    bool coverAttached = scan_any_docked_cover();

    char status[2048];
    bool hasStatus = read_sensors_status_text(status, sizeof(status));
    PadAccelReading accel;
    PadAlsReading als;
    bool hasAccel = hasStatus && opd2404_parse_accel_status(status, &accel);
    bool hasAls = hasStatus && opd2404_parse_als_hid_status(status, &als);
    int edge = hasAccel ? opd2404_classify_gravity_edge(accel.x_milli, accel.y_milli, accel.z_milli) : PAD_EDGE_NONE;

    printf("一加平板 Pro 自动旋屏与传感器自检：\n");
    printf("  内屏显示：ID=0x%x，当前角度=%d°，MonitorPanel=%s\n",
           disp, shown, gMp.reason);
    printf("  触控坐标同步：%s\n",
           gTouchSyncReady ? "已支持（内核已导出 opd2404-touch-rotation）"
                           : "未就绪（旧内核或驱动未启动，仅允许归位横屏）");
    printf("  旋转锁定偏好：%s\n", read_lock_pref(false) ? "已锁定" : "未锁定（允许自动旋转）");
    printf("  磁吸键盘状态：%s\n", coverAttached ? "已吸合（强制横屏 0°）" : "未吸合");
    if (hasAccel) {
        printf("  加速度计：事件=%u，重力=(%d, %d, %d) mm/s^2，判定朝上边=%s\n",
               accel.events, accel.x_milli, accel.y_milli, accel.z_milli, opd2404_edge_name(edge));
    } else {
        printf("  加速度计：暂未读取到有效样本\n");
    }
    if (hasAls) {
        printf("  自动亮度 ALS HID：started=%u，reports=%u，errors=%u，last_mlux=%u\n",
               als.started, als.reports, als.errors, als.last_mlux);
    } else {
        printf("  自动亮度 ALS HID：暂未读取到状态\n");
    }
    return 0;
}

static int run_set_degrees(int deg) {
    if (!opd2404_rot_valid_deg(deg)) {
        fprintf(stderr, "错误：角度仅支持 0、90、180 或 270。\n");
        return 2;
    }
    refresh_touch_service();
    if (deg != 0 && !gTouchSyncReady && !gAllowUnrotatedTouch) {
        fprintf(stderr, "错误：当前内核未导出触控旋转同步接口，为防止触控错位已拒绝旋转（如确需强制测试请附加 --allow-unrotated-touch）。\n");
        return 1;
    }
    CGDirectDisplayID disp = builtin_panel_display();
    int prevDeg = read_display_degrees(disp);
    if (prevDeg < 0) prevDeg = 0;
    char errBuf[200];
    if (!apply_display_rotation(disp, deg, errBuf, sizeof(errBuf))) {
        fprintf(stderr, "错误：设置屏幕旋转失败（%s）。\n", errBuf);
        return 1;
    }
    int actual = read_display_degrees(disp);
    /* --set 没有常驻轮询，给 WindowServer 留出异步切换时间。 */
    for (int i = 0; i < 30 && actual != deg; ++i) {
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.1, false);
        actual = read_display_degrees(disp);
    }
    if (actual >= 0 && !sync_shown_rotation(actual) && !gAllowUnrotatedTouch) {
        if (actual != prevDeg) {
            char revertErr[200];
            (void)apply_display_rotation(disp, prevDeg, revertErr, sizeof(revertErr));
            (void)sync_shown_rotation(read_display_degrees(disp));
        }
        fprintf(stderr, "错误：触控坐标旋转同步失败，已回退内屏方向以防坐标错位。\n");
        return 1;
    }
    printf("屏幕当前旋转角度：%d°\n", actual);
    return (actual == deg) ? 0 : 1;
}

static void print_usage(FILE *out) {
    fprintf(out,
            "用法: pad-rotated [--probe] [--set <0|90|180|270>] [--allow-unrotated-touch]\n"
            "\n"
            "选项:\n"
            "  --probe                 只读输出显示器、加速度计、ALS 自动亮度与触控同步状态\n"
            "  --set <0|90|180|270>    手动将内屏旋转到指定角度并同步触控坐标\n"
            "  --allow-unrotated-touch 允许在未检测到触控旋转属性时仍执行屏幕旋转（仅调试用）\n"
            "  -h, --help              显示此帮助信息\n");
}

int main(int argc, char **argv) {
    @autoreleasepool {
        bool probe = false;
        int setDeg = -1;
        for (int i = 1; i < argc; ++i) {
            if (strcmp(argv[i], "--probe") == 0) {
                probe = true;
            } else if (strcmp(argv[i], "--allow-unrotated-touch") == 0) {
                gAllowUnrotatedTouch = true;
            } else if (strcmp(argv[i], "--set") == 0 && i + 1 < argc) {
                char *end = NULL;
                long v = strtol(argv[++i], &end, 10);
                if (end == argv[i] || *end != '\0' || !opd2404_rot_valid_deg((int)v)) {
                    fprintf(stderr, "错误：--set 参数必须为 0、90、180 或 270。\n");
                    return 2;
                }
                setDeg = (int)v;
            } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
                print_usage(stdout);
                return 0;
            } else {
                fprintf(stderr, "错误：未知参数 %s。\n\n", argv[i]);
                print_usage(stderr);
                return 2;
            }
        }

        gLog = os_log_create(OPD2404_ROTATE_APP_ID, "agent");
        opd2404_rotate_default_config(&gCfg);
        load_boot_arg_map();
        opd2404_rotate_init(&gState);
        opd2404_accel_freshness_init(&gAccelFresh);
        init_monitor_panel_backend();

        if (probe) return run_probe();
        if (setDeg >= 0) return run_set_degrees(setDeg);

        opd2404_rotate_set_locked(&gState, read_lock_pref(true));

        gIoPort = IONotificationPortCreate(kIOMainPortDefault);
        if (gIoPort) {
            CFRunLoopAddSource(CFRunLoopGetMain(), IONotificationPortGetRunLoopSource(gIoPort),
                               kCFRunLoopCommonModes);
            if (IOServiceAddMatchingNotification(gIoPort, kIOFirstMatchNotification,
                                                 IOServiceMatching(PAD_COVER_CLASS),
                                                 drain_cover_matched, NULL, &gCoverMatchIter) == KERN_SUCCESS) {
                drain_cover_matched(NULL, gCoverMatchIter);
            }
            if (IOServiceAddMatchingNotification(gIoPort, kIOTerminatedNotification,
                                                 IOServiceMatching(PAD_COVER_CLASS),
                                                 drain_cover_terminated, NULL, &gCoverTermIter) == KERN_SUCCESS) {
                drain_cover_terminated(NULL, gCoverTermIter);
            }
        }

        int prefsToken = NOTIFY_TOKEN_INVALID;
        (void)notify_register_dispatch(OPD2404_ROTATE_NOTIFY, &prefsToken, dispatch_get_main_queue(), ^(int token) {
            (void)token;
            opd2404_rotate_set_locked(&gState, read_lock_pref(true));
            step_rotation_once(true);
        });

        dispatch_source_t sigTerm = nil, sigInt = nil;
        install_signal_source(SIGTERM, &sigTerm);
        install_signal_source(SIGINT, &sigInt);

        NSTimer *pollTimer = [NSTimer scheduledTimerWithTimeInterval:0.25
                                                             repeats:YES
                                                               block:^(NSTimer * _Nonnull t) {
            (void)t;
            step_rotation_once(false);
        }];

        step_rotation_once(true);
        CFRunLoopRun();

        [pollTimer invalidate];
        if (sigTerm) dispatch_source_cancel(sigTerm);
        if (sigInt) dispatch_source_cancel(sigInt);
        if (prefsToken != NOTIFY_TOKEN_INVALID) notify_cancel(prefsToken);
        release_cover_watch();
        if (gCoverMatchIter != IO_OBJECT_NULL) IOObjectRelease(gCoverMatchIter);
        if (gCoverTermIter != IO_OBJECT_NULL) IOObjectRelease(gCoverTermIter);
        if (gTouchSvc != IO_OBJECT_NULL) IOObjectRelease(gTouchSvc);
        if (gIoPort) {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), IONotificationPortGetRunLoopSource(gIoPort),
                                  kCFRunLoopCommonModes);
            IONotificationPortDestroy(gIoPort);
            gIoPort = NULL;
        }
    }
    return 0;
}
