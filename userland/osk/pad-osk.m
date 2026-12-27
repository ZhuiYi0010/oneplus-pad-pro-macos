// SPDX-License-Identifier: BSD-2-Clause-Patent
// 登录窗口与 Aqua 各自监听键盘及辅助功能设置，所有状态在主线程上更新。
#import <Foundation/Foundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOMessage.h>
#include <IOKit/hid/IOHIDKeys.h>
#include <IOKit/hid/IOHIDUsageTables.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <notify.h>
#include <os/log.h>
#include <stdio.h>
#include <unistd.h>
#include "OskPolicy.h"

_Static_assert(OPD2404_OSK_HID_PAGE_GENERIC_DESKTOP == kHIDPage_GenericDesktop &&
               OPD2404_OSK_HID_USAGE_GD_KEYBOARD == kHIDUsage_GD_Keyboard &&
               OPD2404_OSK_HID_PAGE_DIGITIZER == kHIDPage_Digitizer, "HID 键盘/数位板用法不匹配");

#define APP_ID "org.opd2404.osk"
#ifndef kIOHIDDeviceKey
#define kIOHIDDeviceKey "IOHIDDevice"
#endif
#define COVER_CLASS "PadPogoKeyboard"
#define COVER_ATTACH_KEY "opd2404-keyboard-attached"
#define UA_CHANGED CFSTR("UniversalAccessDomainAssistiveControlSettingsDidChangeNotification")
#define COUNT(a) (sizeof(a) / sizeof((a)[0]))

typedef Boolean (*UaGet)(void);
typedef void (*UaSet)(Boolean, Boolean, Boolean, Boolean);
typedef Boolean (*AxTrustedFn)(void);
typedef CFTypeRef (*AxCreateSystemWideFn)(void);
typedef int32_t (*AxCopyAttrFn)(CFTypeRef element, CFStringRef attribute, CFTypeRef *value);

static struct {
    UaGet isEnabled, switchControl, outsideLoginWindow;
    UaSet setEnabled;
} gUa;

static struct {
    AxTrustedFn isTrusted;
    AxCreateSystemWideFn createSystemWide;
    AxCopyAttrFn copyAttribute;
    CFTypeRef systemWide;
} gAx;

typedef struct {
    uint64_t regId;
    io_service_t service;
    io_object_t interest;
    bool attached;
} Cover;

static Cover gCovers[8];
static uint64_t gExternals[32];
static unsigned gExternalCount;
static PadOskPolicy gPolicy;
static IONotificationPortRef gPort;
static os_log_t gLog;
static bool gStderr, gRunning;
static enum PadOskMode gOskMode = PAD_OSK_MODE_ALWAYS;
static dispatch_source_t gFocusTimer;
static int gFocusNotifyToken = -1;
static bool gLastTextFocused;
static unsigned gBlurConfirmTicks;

static void note(const char *message) {
    os_log(gLog, "%{public}s", message);
    if (gStderr) fprintf(stderr, "pad-osk: %s\n", message);
}

static bool loadUa(void) {
    const char *libraries[] = {
        "/System/Library/PrivateFrameworks/UniversalAccess.framework/Frameworks/UniversalAccessCore.framework/UniversalAccessCore",
        "/System/Library/PrivateFrameworks/UniversalAccess.framework/UniversalAccess",
        "/usr/lib/libUniversalAccess.dylib",
    };
    for (size_t i = 0; i < COUNT(libraries); ++i) {
        void *handle = dlopen(libraries[i], RTLD_LAZY | RTLD_LOCAL);
        if (!handle) continue;
        gUa.isEnabled = (UaGet)dlsym(handle, "UAVirtualKeyboardIsEnabled");
        gUa.setEnabled = (UaSet)dlsym(handle, "UAVirtualKeyboardSetEnabled");
        if (gUa.isEnabled && gUa.setEnabled) {
            gUa.switchControl = (UaGet)dlsym(handle, "UASwitchControlIsEnabled");
            gUa.outsideLoginWindow = (UaGet)dlsym(handle, "UAIsRunningOutsideLoginWindowSession");
            return true;
        }
        dlclose(handle);
    }
    note("无法加载 UniversalAccessCore 键盘接口");
    return false;
}

static bool loadAx(void) {
    void *handle = dlopen("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
                          RTLD_LAZY | RTLD_LOCAL);
    if (!handle) return false;
    gAx.isTrusted = (AxTrustedFn)dlsym(handle, "AXIsProcessTrusted");
    gAx.createSystemWide = (AxCreateSystemWideFn)dlsym(handle, "AXUIElementCreateSystemWide");
    gAx.copyAttribute = (AxCopyAttrFn)dlsym(handle, "AXUIElementCopyAttributeValue");
    if (gAx.createSystemWide && gAx.copyAttribute) {
        gAx.systemWide = gAx.createSystemWide();
    }
    return gAx.isTrusted && gAx.systemWide && gAx.copyAttribute;
}

static enum PadOskMode readModePref(void) {
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    id val = CFBridgingRelease(CFPreferencesCopyAppValue(CFSTR(OPD2404_OSK_PREF_MODE), CFSTR(APP_ID)));
    const char *str = [val isKindOfClass:[NSString class]] ? [(NSString *)val UTF8String] : NULL;
    return opd2404_osk_parse_mode(str);
}

static void writeModePref(enum PadOskMode mode) {
    CFPreferencesSetAppValue(CFSTR(OPD2404_OSK_PREF_MODE),
                             mode == PAD_OSK_MODE_FOCUS ? CFSTR("focus") : CFSTR("always"),
                             CFSTR(APP_ID));
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    notify_post(OPD2404_OSK_NOTIFY_PREFS);
}

static bool isInLoginWindow(void) {
    return gUa.outsideLoginWindow && !gUa.outsideLoginWindow();
}

static enum PadOskFocusQuery queryTextInputFocusState(bool *outCapable) {
    if (outCapable) *outCapable = false;
    if (!gAx.isTrusted || !gAx.systemWide || !gAx.copyAttribute || !gAx.isTrusted()) {
        return PAD_OSK_FOCUS_QUERY_FAILED;
    }
    if (outCapable) *outCapable = true;

    CFTypeRef focused = NULL;
    int32_t axErr = gAx.copyAttribute(gAx.systemWide, CFSTR("AXFocusedUIElement"), &focused);
    if (axErr != 0 || !focused) {
        /* kAXErrorNoValue (-25212) 表示明确无焦点；其余错误视为临时查询失败，保持现状 */
        return (axErr == -25212) ? PAD_OSK_FOCUS_NOT_TEXT : PAD_OSK_FOCUS_QUERY_FAILED;
    }
    CFTypeRef roleRef = NULL, subroleRef = NULL, editableRef = NULL;
    gAx.copyAttribute(focused, CFSTR("AXRole"), &roleRef);
    gAx.copyAttribute(focused, CFSTR("AXSubrole"), &subroleRef);
    gAx.copyAttribute(focused, CFSTR("AXEditable"), &editableRef);

    NSString *roleStr = roleRef ? CFBridgingRelease(roleRef) : nil;
    NSString *subroleStr = subroleRef ? CFBridgingRelease(subroleRef) : nil;
    NSNumber *editableNum = editableRef ? CFBridgingRelease(editableRef) : nil;
    CFRelease(focused);

    const char *role = [roleStr isKindOfClass:[NSString class]] ? roleStr.UTF8String : NULL;
    const char *subrole = [subroleStr isKindOfClass:[NSString class]] ? subroleStr.UTF8String : NULL;
    bool editable = [editableNum isKindOfClass:[NSNumber class]] && editableNum.boolValue;
    return opd2404_osk_is_text_input_role(role, subrole, editable)
        ? PAD_OSK_FOCUS_TEXT_INPUT : PAD_OSK_FOCUS_NOT_TEXT;
}

static unsigned coverCount(void) {
    unsigned count = 0;
    for (size_t i = 0; i < COUNT(gCovers); ++i) count += gCovers[i].attached;
    return count;
}

static bool manualHiddenPref(void) {
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
    Boolean valid = false;
    Boolean hidden = CFPreferencesGetAppBooleanValue(CFSTR("ManualHidden"), CFSTR(APP_ID), &valid);
    return valid && hidden;
}

static void setManualHiddenPref(bool hidden) {
    CFPreferencesSetAppValue(CFSTR("ManualHidden"), hidden ? kCFBooleanTrue : NULL, CFSTR(APP_ID));
    CFPreferencesAppSynchronize(CFSTR(APP_ID));
}

static void reconcile(void) {
    if (!gRunning) return;
    const bool hadKeyboard = gPolicy.lastHasKeyboard;
    const bool wasInit = gPolicy.initialized;
    const bool loginWindow = isInLoginWindow();
    bool focusCapable = false;
    enum PadOskFocusQuery focusQuery = PAD_OSK_FOCUS_NOT_TEXT;
    if (gOskMode == PAD_OSK_MODE_FOCUS && !loginWindow) {
        focusQuery = queryTextInputFocusState(&focusCapable);
        if (focusQuery == PAD_OSK_FOCUS_TEXT_INPUT) {
            gBlurConfirmTicks = 0;
            gLastTextFocused = true;
        } else if (focusQuery == PAD_OSK_FOCUS_NOT_TEXT) {
            if (gLastTextFocused && gBlurConfirmTicks < 1) {
                /* 失焦单周期防抖，避免切换焦点瞬间误收起 */
                ++gBlurConfirmTicks;
                focusQuery = PAD_OSK_FOCUS_TEXT_INPUT;
            } else {
                if (gLastTextFocused) {
                    /* 确认离开输入框后清除上一次在输入框内的手动隐藏状态 */
                    setManualHiddenPref(false);
                }
                gLastTextFocused = false;
                gBlurConfirmTicks = 0;
            }
        }
    }

    const bool manualHidden = manualHiddenPref();
    PadOskDecision d = (gOskMode == PAD_OSK_MODE_FOCUS && !loginWindow)
        ? opd2404_osk_evaluate_focus(
              &gPolicy, coverCount(), gExternalCount, gUa.isEnabled(),
              gUa.switchControl && gUa.switchControl(),
              gOskMode, focusCapable, focusQuery, manualHidden, loginWindow)
        : opd2404_osk_evaluate_ex(
              &gPolicy, coverCount(), gExternalCount, gUa.isEnabled(),
              gUa.switchControl && gUa.switchControl(),
              gOskMode, focusCapable, false, loginWindow);
    if (wasInit && hadKeyboard != d.hasKeyboard) {
        setManualHiddenPref(false);
    }
    if (d.action == PAD_OSK_SHOW && strcmp(d.reason, "closed-without-keyboard") == 0 && manualHidden) {
        note("manual-hidden");
        return;
    }
    if (d.action != PAD_OSK_NONE) gUa.setEnabled(d.action == PAD_OSK_SHOW, false, true, true);
    note(d.reason);
}

static void syncFocusTimer(void) {
    if (gFocusTimer) {
        dispatch_source_cancel(gFocusTimer);
        gFocusTimer = nil;
    }
    if (gOskMode != PAD_OSK_MODE_FOCUS || isInLoginWindow()) return;
    gFocusTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    if (!gFocusTimer) return;
    dispatch_source_set_timer(gFocusTimer, dispatch_time(DISPATCH_TIME_NOW, 350 * NSEC_PER_MSEC),
                              350 * NSEC_PER_MSEC, 80 * NSEC_PER_MSEC);
    dispatch_source_set_event_handler(gFocusTimer, ^{
        reconcile();
    });
    dispatch_resume(gFocusTimer);
}

static NSNumber *number(io_service_t service, CFStringRef key) {
    id value = CFBridgingRelease(IORegistryEntryCreateCFProperty(service, key, NULL, 0));
    return [value isKindOfClass:[NSNumber class]] ? value : nil;
}

static void releaseCover(Cover *cover) {
    if (cover->interest) IOObjectRelease(cover->interest);
    IOObjectRelease(cover->service);
    *cover = (Cover){0};
}

static void coverChanged(void *context, io_service_t service, natural_t message, void *argument) {
    @autoreleasepool {
        Cover *cover = context;
        if (!cover->service || !IOObjectIsEqualTo(service, cover->service)) return;
        if (message == kIOMessageServiceIsTerminated) {
            releaseCover(cover);
        } else if (message == kIOMessageServicePropertyChange) {
            NSNumber *value = number(service, CFSTR(COVER_ATTACH_KEY));
            cover->attached = !value || value.boolValue;
        } else {
            return;
        }
        reconcile();
    }
}

static void trackCover(io_service_t service, uint64_t regId) {
    Cover *slot = NULL;
    for (size_t i = 0; i < COUNT(gCovers); ++i) {
        if (gCovers[i].regId == regId) return;
        if (!gCovers[i].service) slot = &gCovers[i];
    }
    if (!slot) {
        note("键盘保护套服务数量超限");
        return;
    }
    IOObjectRetain(service);
    slot->regId = regId;
    slot->service = service;
    // 槽位地址固定，旧连接的终止事件只释放自己的服务。HID 终止通知同时兜底。
    if (IOServiceAddInterestNotification(gPort, service, kIOGeneralInterest, coverChanged,
                                         slot, &slot->interest) != KERN_SUCCESS)
        note("无法监听保护套属性变化");
    NSNumber *value = number(service, CFSTR(COVER_ATTACH_KEY));
    slot->attached = opd2404_osk_is_cover_keyboard(COVER_CLASS, 0, 0, value != nil, value.boolValue);
}

static void matched(io_service_t service, uint64_t regId) {
    io_name_t cls = {0};
    IOObjectGetClass(service, cls);
    uint32_t vendor = number(service, CFSTR(kIOHIDVendorIDKey)).unsignedIntValue;
    uint32_t product = number(service, CFSTR(kIOHIDProductIDKey)).unsignedIntValue;
    if (opd2404_osk_is_cover_keyboard(cls, vendor, product, false, false)) {
        trackCover(service, regId);
        return;
    }
    id transport = CFBridgingRelease(IORegistryEntrySearchCFProperty(
        service, kIOServicePlane, CFSTR(kIOHIDTransportKey), NULL,
        kIORegistryIterateRecursively | kIORegistryIterateParents));
    const char *name = [transport isKindOfClass:[NSString class]] ? [transport UTF8String] : NULL;
    id productObj = CFBridgingRelease(IORegistryEntrySearchCFProperty(
        service, kIOServicePlane, CFSTR(kIOHIDProductKey), NULL,
        kIORegistryIterateRecursively | kIORegistryIterateParents));
    const char *productName = [productObj isKindOfClass:[NSString class]] ? [productObj UTF8String] : NULL;
    if (!opd2404_osk_is_external_keyboard_ex(cls, productName,
                                             number(service, CFSTR(kIOHIDBuiltInKey)).boolValue,
                                             vendor, product, name,
                                             number(service, CFSTR(kIOHIDPrimaryUsagePageKey)).unsignedIntValue,
                                             number(service, CFSTR(kIOHIDPrimaryUsageKey)).unsignedIntValue)) return;
    for (unsigned i = 0; i < gExternalCount; ++i)
        if (gExternals[i] == regId) return;
    if (gExternalCount < COUNT(gExternals)) gExternals[gExternalCount++] = regId;
    else note("外接键盘数量超限");
}

static void terminated(uint64_t regId) {
    for (size_t i = 0; i < COUNT(gCovers); ++i) {
        if (gCovers[i].regId == regId) {
            releaseCover(&gCovers[i]);
            return;
        }
    }
    for (unsigned i = 0; i < gExternalCount; ++i) {
        if (gExternals[i] == regId) {
            gExternals[i] = gExternals[--gExternalCount];
            return;
        }
    }
}

static void drain(void *removing, io_iterator_t iterator) {
    @autoreleasepool {
        unsigned covers = coverCount(), external = gExternalCount;
        for (io_service_t s; (s = IOIteratorNext(iterator));) {
            uint64_t regId = 0;
            if (IORegistryEntryGetRegistryEntryID(s, &regId) == KERN_SUCCESS && regId) {
                if (removing) terminated(regId);
                else matched(s, regId);
            }
            IOObjectRelease(s);
        }
        if (covers != coverCount() || external != gExternalCount) reconcile();
    }
}

static void uaChanged(CFNotificationCenterRef center, void *observer, CFNotificationName name,
                      const void *object, CFDictionaryRef userInfo) {
    @autoreleasepool {
        id pid = ((__bridge NSDictionary *)userInfo)[@"pid"];
        if ([pid respondsToSelector:@selector(intValue)] && [pid intValue] == getpid()) return;
        CFPreferencesAppSynchronize(CFSTR("com.apple.universalaccess"));
        reconcile();
    }
}

static bool watchKeyboards(void) {
    static io_iterator_t added, removed;
    gPort = IONotificationPortCreate(kIOMainPortDefault);
    if (!gPort) return false;
    IONotificationPortSetDispatchQueue(gPort, dispatch_get_main_queue());
    // 先订阅终止事件再读取快照，覆盖枚举中途拔出的情况。PadPogoKeyboard 继承 IOHIDDevice。
    if (IOServiceAddMatchingNotification(gPort, kIOTerminatedNotification, IOServiceMatching(kIOHIDDeviceKey),
                                         drain, &removed, &removed) != KERN_SUCCESS) return false;
    drain(&removed, removed);
    if (IOServiceAddMatchingNotification(gPort, kIOFirstMatchNotification, IOServiceMatching(kIOHIDDeviceKey),
                                         drain, NULL, &added) != KERN_SUCCESS) return false;
    drain(NULL, added);
    return true;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        bool probe = false, once = false, toggle = false;
        const char *setModeArg = NULL;
        for (int i = 1; i < argc; ++i) {
            if (!strcmp(argv[i], "--stderr")) gStderr = true;
            else if (!strcmp(argv[i], "--probe")) probe = true;
            else if (!strcmp(argv[i], "--once")) once = true;
            else if (!strcmp(argv[i], "--toggle")) toggle = true;
            else if (!strcmp(argv[i], "--mode") && i + 1 < argc) setModeArg = argv[++i];
            else return 2;
        }
        if (probe + once + toggle + (setModeArg != NULL) > 1) return 2;
        gLog = os_log_create(APP_ID, "agent");
        if (setModeArg) {
            if (strcmp(setModeArg, "always") != 0 && strcmp(setModeArg, "focus") != 0 &&
                strcmp(setModeArg, "on-demand") != 0) {
                return 2;
            }
            writeModePref(opd2404_osk_parse_mode(setModeArg));
            return 0;
        }
        bool ready = loadUa();
        loadAx();
        gOskMode = readModePref();
        if (!ready && !probe) return 1;
        if (toggle) {
            bool cur = gUa.isEnabled();
            setManualHiddenPref(cur);
            gUa.setEnabled(!cur, false, true, true);
            return 0;
        }
        opd2404_osk_init(&gPolicy);
        if (!watchKeyboards()) {
            note("无法订阅 HID 设备通知");
            return 1;
        }
        if (probe) {
            const char *session = !gUa.outsideLoginWindow ? "unknown" :
                                   gUa.outsideLoginWindow() ? "aqua" : "loginwindow";
            const char *modeStr = (gOskMode == PAD_OSK_MODE_FOCUS) ? "focus" : "always";
            bool axCapable = false;
            enum PadOskFocusQuery fq = queryTextInputFocusState(&axCapable);
            bool textFocused = (fq == PAD_OSK_FOCUS_TEXT_INPUT);
            printf("{\"session\":\"%s\",\"ua_ready\":%s,\"mode\":\"%s\",\"ax_trusted\":%s,"
                   "\"text_focused\":%s,\"cover_count\":%u,\"external_count\":%u,"
                   "\"osk_enabled\":%s,\"has_keyboard\":%s}\n", session, ready ? "true" : "false",
                   modeStr, axCapable ? "true" : "false", textFocused ? "true" : "false",
                   coverCount(), gExternalCount, ready && gUa.isEnabled() ? "true" : "false",
                   coverCount() || gExternalCount ? "true" : "false");
            return ready ? 0 : 1;
        }
        if (!once) {
            CFNotificationCenterAddObserver(CFNotificationCenterGetDistributedCenter(), &gPolicy,
                                            uaChanged, UA_CHANGED, NULL,
                                            CFNotificationSuspensionBehaviorDeliverImmediately);
            notify_register_dispatch(OPD2404_OSK_NOTIFY_PREFS, &gFocusNotifyToken, dispatch_get_main_queue(), ^(int token) {
                (void)token;
                gOskMode = readModePref();
                gLastTextFocused = false;
                gBlurConfirmTicks = 0;
                syncFocusTimer();
                reconcile();
            });
            syncFocusTimer();
        }
        setManualHiddenPref(false);
        gRunning = true;
        reconcile();
        if (!once) CFRunLoopRun();
    }
    return 0;
}
