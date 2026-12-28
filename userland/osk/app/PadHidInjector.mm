// SPDX-License-Identifier: BSD-2-Clause-Patent
// 虚拟 NKRO + Consumer Control HID 设备注入器、Unicode 分片注入、Carbon TIS 输入法切换与非独占 IOHIDManager 监听。
#import "PadHidInjector.h"

#import <Carbon/Carbon.h>
#import <CoreGraphics/CoreGraphics.h>
#import <IOKit/hid/IOHIDKeys.h>
#import <IOKit/hid/IOHIDManager.h>
#import <IOKit/hid/IOHIDUsageTables.h>
#import <IOKit/hidsystem/IOHIDUserDevice.h>
#include <mach/mach_time.h>
#include <string.h>
#include <unistd.h>

#include "../OskPolicy.h"
#include "../TouchKeys.h"

#ifndef TOUCH_KEYBOARD_ID
#define TOUCH_KEYBOARD_ID "org.opd2404.inputmethod.touchkeyboard"
#endif
#ifndef TOUCH_KEYBOARD_PRODUCT
#define TOUCH_KEYBOARD_PRODUCT "PadTouchKeyboard"
#endif

namespace {

// 扩展 TouchKeys.h 描述符：
// - Report ID 1：NKRO 全键无冲键盘（8 位修饰键 + Apple Vendor Globe/Fn 键 + 0x00..0x57 位图 + Caps Lock LED Output）
// - Report ID 2：Consumer Control（16 位常用多媒体/听写功能码）
static const uint8_t kPadCompositeHidDescriptor[] = {
    // Report ID 1: Keyboard
    0x05, 0x01,                    // Usage Page (Generic Desktop)
    0x09, 0x06,                    // Usage (Keyboard)
    0xa1, 0x01,                    // Collection (Application)
    0x85, 0x01,                    //   Report ID (1)
    0x15, 0x00, 0x25, 0x01,        //   Logical Minimum (0), Maximum (1)
    0x75, 0x01,                    //   Report Size (1)
    0x05, 0x07,                    //   Usage Page (Keyboard/Keypad)
    0x19, 0xe0, 0x29, 0xe7,        //   Usage Minimum (Left Control), Maximum (Right GUI)
    0x95, 0x08, 0x81, 0x02,        //   Report Count (8), Input (Data, Variable, Absolute)
    0x06, 0xff, 0x00, 0x09, 0x03,  //   Usage Page (Apple Vendor Top Case), Usage (Keyboard Fn: Globe)
    0x95, 0x01, 0x81, 0x02,        //   Report Count (1), Input (Data, Variable, Absolute)
    0x95, 0x07, 0x81, 0x01,        //   Report Count (7), Input (Constant)
    0x05, 0x07,                    //   Usage Page (Keyboard/Keypad)
    0x19, 0x00, 0x29, 0x57,        //   Usage Minimum (0), Maximum (0x57)
    0x95, 0x58, 0x81, 0x02,        //   Report Count (88), Input (Data, Variable, Absolute)
    0x05, 0x08, 0x09, 0x02,        //   Usage Page (LEDs), Usage (Caps Lock)
    0x95, 0x01, 0x91, 0x02,        //   Report Count (1), Output (Data, Variable, Absolute)
    0x95, 0x07, 0x91, 0x01,        //   Report Count (7), Output (Constant)
    0xc0,                          // End Collection

    // Report ID 2: Consumer Control
    0x05, 0x0c,                    // Usage Page (Consumer)
    0x09, 0x01,                    // Usage (Consumer Control)
    0xa1, 0x01,                    // Collection (Application)
    0x85, 0x02,                    //   Report ID (2)
    0x15, 0x00, 0x26, 0xff, 0x03,  //   Logical Minimum (0), Maximum (0x03FF)
    0x19, 0x00, 0x2a, 0xff, 0x03,  //   Usage Minimum (0), Maximum (0x03FF)
    0x75, 0x10, 0x95, 0x01,        //   Report Size (16), Report Count (1)
    0x81, 0x00,                    //   Input (Data, Array, Absolute)
    0xc0,                          // End Collection
};

#pragma pack(push, 1)
struct PadKeyboardReport {
    uint8_t reportId;
    TouchReport body;
};

struct PadConsumerReport {
    uint8_t reportId;
    uint16_t usage;
};
#pragma pack(pop)

static_assert(sizeof(PadKeyboardReport) == 14, "Report 1 长度须严格为 14 字节");
static_assert(sizeof(PadConsumerReport) == 3, "Report 2 长度须严格为 3 字节");

static NSString *hidStringProp(IOHIDDeviceRef dev, CFStringRef key) {
    CFTypeRef ref = IOHIDDeviceGetProperty(dev, key);
    if (ref && CFGetTypeID(ref) == CFStringGetTypeID()) {
        return (__bridge NSString *)ref;
    }
    return nil;
}

static uint32_t hidUintProp(IOHIDDeviceRef dev, CFStringRef key) {
    CFTypeRef ref = IOHIDDeviceGetProperty(dev, key);
    if (ref && CFGetTypeID(ref) == CFNumberGetTypeID()) {
        uint32_t v = 0;
        CFNumberGetValue((CFNumberRef)ref, kCFNumberSInt32Type, &v);
        return v;
    }
    return 0;
}

static bool hidBoolProp(IOHIDDeviceRef dev, CFStringRef key) {
    CFTypeRef ref = IOHIDDeviceGetProperty(dev, key);
    if (!ref) return false;
    if (CFGetTypeID(ref) == CFBooleanGetTypeID()) {
        return CFBooleanGetValue((CFBooleanRef)ref);
    }
    if (CFGetTypeID(ref) == CFNumberGetTypeID()) {
        int v = 0;
        CFNumberGetValue((CFNumberRef)ref, kCFNumberIntType, &v);
        return v != 0;
    }
    return false;
}

static bool hidDeviceMatchesExternalKeyboard(IOHIDDeviceRef dev) {
    NSString *product = hidStringProp(dev, CFSTR(kIOHIDProductKey));
    NSString *serial = hidStringProp(dev, CFSTR(kIOHIDSerialNumberKey));
    NSString *uidStr = [NSString stringWithFormat:@"%u", (unsigned)getuid()];
    if ([product isEqualToString:@TOUCH_KEYBOARD_PRODUCT] && [serial isEqualToString:uidStr]) {
        return false;
    }

    NSString *transport = hidStringProp(dev, CFSTR(kIOHIDTransportKey));
    const bool builtIn = hidBoolProp(dev, CFSTR(kIOHIDBuiltInKey));
    const uint32_t vid = hidUintProp(dev, CFSTR(kIOHIDVendorIDKey));
    const uint32_t pid = hidUintProp(dev, CFSTR(kIOHIDProductIDKey));
    const uint32_t usagePage = hidUintProp(dev, CFSTR(kIOHIDPrimaryUsagePageKey));
    const uint32_t usage = hidUintProp(dev, CFSTR(kIOHIDPrimaryUsageKey));

    // 官方磁吸键盘（物理吸合时视为外接物理键盘）
    if (opd2404_osk_is_cover_keyboard(NULL, vid, pid, false, false)) {
        CFTypeRef attachRef = IOHIDDeviceGetProperty(dev, CFSTR("opd2404-keyboard-attached"));
        const bool hasAttach = (attachRef != NULL);
        const bool attached = hasAttach ? hidBoolProp(dev, CFSTR("opd2404-keyboard-attached")) : false;
        return opd2404_osk_cover_is_attached(transport.UTF8String, hasAttach, attached);
    }

    if (!opd2404_osk_is_external_keyboard_ex(NULL, product.UTF8String, builtIn, vid, pid,
                                             transport.UTF8String, usagePage, usage)) {
        return false;
    }

    CFTypeRef descRef = IOHIDDeviceGetProperty(dev, CFSTR(kIOHIDReportDescriptorKey));
    if (descRef && CFGetTypeID(descRef) == CFDataGetTypeID()) {
        const uint8_t *bytes = CFDataGetBytePtr((CFDataRef)descRef);
        const size_t len = (size_t)CFDataGetLength((CFDataRef)descRef);
        return opd2404_osk_types_letters(bytes, len);
    }
    return true;
}

}  // namespace

@implementation PadInputSourceEntry
@end

@interface PadHidInjector () {
    IOHIDUserDeviceRef _device;
    IOHIDManagerRef _hidManager;
    dispatch_queue_t _hidQueue;
    uint8_t _heldModifiers;
    BOOL _capsLockOn;
    NSMutableSet<NSValue *> *_externalKeyboards;
}
- (void)handleHidDeviceMatched:(IOHIDDeviceRef)dev;
- (void)handleHidDeviceRemoved:(IOHIDDeviceRef)dev;
@end

static void padHidDeviceMatchedCb(void *ctx, IOReturn result, void *sender, IOHIDDeviceRef device) {
    (void)result;
    (void)sender;
    PadHidInjector *self = (__bridge PadHidInjector *)ctx;
    [self handleHidDeviceMatched:device];
}

static void padHidDeviceRemovedCb(void *ctx, IOReturn result, void *sender, IOHIDDeviceRef device) {
    (void)result;
    (void)sender;
    PadHidInjector *self = (__bridge PadHidInjector *)ctx;
    [self handleHidDeviceRemoved:device];
}

@implementation PadHidInjector

- (instancetype)init {
    self = [super init];
    if (self) {
        dispatch_queue_attr_t attr = dispatch_queue_attr_make_with_qos_class(
            DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0);
        _hidQueue = dispatch_queue_create("org.opd2404.touchkeyboard.hid", attr);
        _externalKeyboards = [NSMutableSet set];
    }
    return self;
}

- (void)dealloc {
    [self stop];
}

- (BOOL)capsLockOn {
    return _capsLockOn;
}

- (BOOL)hasExternalHardwareKeyboard {
    return _externalKeyboards.count > 0;
}

- (BOOL)start {
    if (_device) return YES;

    NSDictionary *properties = @{
        @kIOHIDReportDescriptorKey: [NSData dataWithBytes:kPadCompositeHidDescriptor
                                                   length:sizeof(kPadCompositeHidDescriptor)],
        @kIOHIDProductKey: @TOUCH_KEYBOARD_PRODUCT,
        @kIOHIDSerialNumberKey: @(getuid()).stringValue,
        @kIOHIDBuiltInKey: @YES,
        @"AppleVendorSupported": @YES,
    };
    _device = IOHIDUserDeviceCreateWithProperties(
        kCFAllocatorDefault, (__bridge CFDictionaryRef)properties, IOHIDUserDeviceOptionsCreateOnActivate);
    if (!_device) {
        NSLog(@"PadTouchKeyboard: 无法创建 IOHIDUserDevice 虚拟键盘");
        return NO;
    }

    __weak __typeof__(self) weakSelf = self;
    IOHIDUserDeviceRegisterSetReportBlock(_device, ^(IOHIDReportType type, uint32_t reportID,
                                                     const uint8_t *report, CFIndex length) {
        (void)type;
        if (length > 0 && (reportID == 1 || reportID == 0)) {
            const uint8_t ledByte = (length >= 2 && report[0] == 1) ? report[1] : report[0];
            const BOOL lit = (ledByte & 0x01u) != 0;
            dispatch_async(dispatch_get_main_queue(), ^{
                __strong __typeof__(weakSelf) strong = weakSelf;
                if (!strong || strong->_capsLockOn == lit) return;
                strong->_capsLockOn = lit;
                if (strong.onCapsLockChanged) strong.onCapsLockChanged(lit);
            });
        }
        return kIOReturnSuccess;
    });
    IOHIDUserDeviceSetDispatchQueue(_device, _hidQueue);
    IOHIDUserDeviceActivate(_device);

    [self startExternalKeyboardMonitor];
    return YES;
}

- (void)startExternalKeyboardMonitor {
    if (_hidManager) return;
    _hidManager = IOHIDManagerCreate(kCFAllocatorDefault, kIOHIDOptionsTypeNone);
    if (!_hidManager) return;

    NSArray *matching = @[
        @{
            @kIOHIDDeviceUsagePageKey: @(kHIDPage_GenericDesktop),
            @kIOHIDDeviceUsageKey: @(kHIDUsage_GD_Keyboard),
        },
        @{
            @kIOHIDDeviceUsagePageKey: @(kHIDPage_Digitizer),
            @kIOHIDDeviceUsageKey: @(kHIDUsage_Dig_TouchScreen),
        },
    ];
    IOHIDManagerSetDeviceMatchingMultiple(_hidManager, (__bridge CFArrayRef)matching);
    IOHIDManagerRegisterDeviceMatchingCallback(_hidManager, padHidDeviceMatchedCb, (__bridge void *)self);
    IOHIDManagerRegisterDeviceRemovalCallback(_hidManager, padHidDeviceRemovedCb, (__bridge void *)self);
    IOHIDManagerScheduleWithRunLoop(_hidManager, CFRunLoopGetMain(), kCFRunLoopCommonModes);
    IOHIDManagerOpen(_hidManager, kIOHIDOptionsTypeNone);
}

- (void)stop {
    [self releaseAllKeys];
    if (_hidManager) {
        IOHIDManagerClose(_hidManager, kIOHIDOptionsTypeNone);
        IOHIDManagerUnscheduleFromRunLoop(_hidManager, CFRunLoopGetMain(), kCFRunLoopCommonModes);
        CFRelease(_hidManager);
        _hidManager = NULL;
    }
    if (_device) {
        IOHIDUserDeviceCancel(_device);
        CFRelease(_device);
        _device = NULL;
    }
}

- (void)handleHidDeviceMatched:(IOHIDDeviceRef)dev {
    if (!dev || !hidDeviceMatchesExternalKeyboard(dev)) return;
    const BOOL before = _externalKeyboards.count > 0;
    [_externalKeyboards addObject:[NSValue valueWithPointer:dev]];
    const BOOL after = _externalKeyboards.count > 0;
    if (before != after && self.onExternalKeyboardChanged) {
        self.onExternalKeyboardChanged(after);
    }
}

- (void)handleHidDeviceRemoved:(IOHIDDeviceRef)dev {
    if (!dev) return;
    NSValue *key = [NSValue valueWithPointer:dev];
    if (![_externalKeyboards containsObject:key]) return;
    const BOOL before = _externalKeyboards.count > 0;
    [_externalKeyboards removeObject:key];
    const BOOL after = _externalKeyboards.count > 0;
    if (before != after && self.onExternalKeyboardChanged) {
        self.onExternalKeyboardChanged(after);
    }
}

#pragma mark - 0ms 非阻塞 HID 报告发送

- (void)sendKeyboardReportLocked:(PadKeyboardReport)rep {
    if (!_device) return;
    IOHIDUserDeviceHandleReportWithTimeStamp(
        _device, mach_absolute_time(), reinterpret_cast<const uint8_t *>(&rep), sizeof(rep));
}

- (void)pulseKeyUsage:(uint8_t)usage modifiers:(uint8_t)mods {
    if (!_device || usage == 0 || usage > 0x57) return;
    dispatch_async(_hidQueue, ^{
        PadKeyboardReport down{};
        down.reportId = 1;
        down.body.modifiers = static_cast<uint8_t>(self->_heldModifiers | mods);
        down.body.keys[usage / 8] = static_cast<uint8_t>(1u << (usage % 8));
        [self sendKeyboardReportLocked:down];

        PadKeyboardReport up{};
        up.reportId = 1;
        up.body.modifiers = self->_heldModifiers;
        [self sendKeyboardReportLocked:up];
    });
}

- (void)pulseGlobeKey {
    if (!_device) return;
    dispatch_async(_hidQueue, ^{
        PadKeyboardReport down{};
        down.reportId = 1;
        down.body.modifiers = self->_heldModifiers;
        down.body.fn = 1;
        [self sendKeyboardReportLocked:down];

        PadKeyboardReport up{};
        up.reportId = 1;
        up.body.modifiers = self->_heldModifiers;
        [self sendKeyboardReportLocked:up];
    });
}

- (void)pulseCapsLockKey {
    if (!_device) return;
    // macOS IOHIDKeyboardFilter 忽略短于 75 ms 的 Caps Lock 点击，保持 100 ms 脉宽
    dispatch_async(_hidQueue, ^{
        PadKeyboardReport down{};
        down.reportId = 1;
        down.body.modifiers = self->_heldModifiers;
        down.body.keys[kTouchCapsLock / 8] = static_cast<uint8_t>(1u << (kTouchCapsLock % 8));
        [self sendKeyboardReportLocked:down];

        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(100 * NSEC_PER_MSEC)),
                       self->_hidQueue, ^{
            PadKeyboardReport up{};
            up.reportId = 1;
            up.body.modifiers = self->_heldModifiers;
            [self sendKeyboardReportLocked:up];
        });
    });
}

- (void)pulseConsumerUsage:(uint16_t)consumerUsage {
    if (!_device || consumerUsage == 0) return;
    dispatch_async(_hidQueue, ^{
        PadConsumerReport down{2, consumerUsage};
        IOHIDUserDeviceHandleReportWithTimeStamp(
            self->_device, mach_absolute_time(), reinterpret_cast<const uint8_t *>(&down), sizeof(down));
        PadConsumerReport up{2, 0};
        IOHIDUserDeviceHandleReportWithTimeStamp(
            self->_device, mach_absolute_time(), reinterpret_cast<const uint8_t *>(&up), sizeof(up));
    });
}

- (void)setHeldModifiers:(uint8_t)mods {
    dispatch_async(_hidQueue, ^{
        if (self->_heldModifiers == mods) return;
        self->_heldModifiers = mods;
        PadKeyboardReport rep{};
        rep.reportId = 1;
        rep.body.modifiers = mods;
        [self sendKeyboardReportLocked:rep];
    });
}

- (void)releaseAllKeys {
    if (!_device) return;
    dispatch_async(_hidQueue, ^{
        self->_heldModifiers = 0;
        PadKeyboardReport rep{};
        rep.reportId = 1;
        [self sendKeyboardReportLocked:rep];
        PadConsumerReport crep{2, 0};
        IOHIDUserDeviceHandleReportWithTimeStamp(
            self->_device, mach_absolute_time(), reinterpret_cast<const uint8_t *>(&crep), sizeof(crep));
    });
}

#pragma mark - Unicode 分片注入（短语 / 重音变体 / QuickType）

- (void)injectUnicodeText:(NSString *)text {
    if (text.length == 0) return;
    NSString *copyText = [text copy];
    dispatch_async(_hidQueue, ^{
        const NSUInteger total = copyText.length;
        const NSUInteger kChunk = 16;
        UniChar buf[kChunk];
        for (NSUInteger off = 0; off < total; off += kChunk) {
            const NSUInteger len = MIN(kChunk, total - off);
            [copyText getCharacters:buf range:NSMakeRange(off, len)];
            CGEventRef down = CGEventCreateKeyboardEvent(NULL, 0, true);
            CGEventRef up = CGEventCreateKeyboardEvent(NULL, 0, false);
            if (down && up) {
                CGEventKeyboardSetUnicodeString(down, (UniCharCount)len, buf);
                CGEventKeyboardSetUnicodeString(up, (UniCharCount)len, buf);
                CGEventPost(kCGHIDEventTap, down);
                CGEventPost(kCGHIDEventTap, up);
            }
            if (down) CFRelease(down);
            if (up) CFRelease(up);
        }
    });
}

- (void)emitBackspaces:(NSUInteger)count {
    for (NSUInteger i = 0; i < count; ++i) {
        [self pulseKeyUsage:0x2A modifiers:0];
    }
}

#pragma mark - Carbon TIS 输入法状态与切换

- (NSString *)currentInputSourceName {
    TISInputSourceRef src = TISCopyCurrentKeyboardInputSource();
    if (!src) return @"ABC";
    CFStringRef nameRef = (CFStringRef)TISGetInputSourceProperty(src, kTISPropertyLocalizedName);
    NSString *name = nameRef ? [(__bridge NSString *)nameRef copy] : @"ABC";
    CFRelease(src);
    return name;
}

- (BOOL)isChineseInputSourceActive {
    TISInputSourceRef src = TISCopyCurrentKeyboardInputSource();
    if (!src) return NO;
    BOOL isZh = NO;
    CFStringRef idRef = (CFStringRef)TISGetInputSourceProperty(src, kTISPropertyInputSourceID);
    NSString *sid = idRef ? (__bridge NSString *)idRef : @"";
    if ([sid containsString:@"SCIM"] || [sid containsString:@"TCIM"] ||
        [sid containsString:@"Pinyin"] || [sid containsString:@"Rime"] ||
        [sid containsString:@"Squirrel"] || [sid containsString:@"Wubi"]) {
        isZh = YES;
    } else {
        CFArrayRef langs = (CFArrayRef)TISGetInputSourceProperty(src, kTISPropertyInputSourceLanguages);
        if (langs && CFArrayGetCount(langs) > 0) {
            NSString *first = (__bridge NSString *)CFArrayGetValueAtIndex(langs, 0);
            if ([first hasPrefix:@"zh"]) isZh = YES;
        }
    }
    CFRelease(src);
    return isZh;
}

- (NSArray<PadInputSourceEntry *> *)selectableInputSources {
    NSDictionary *filter = @{
        (__bridge id)kTISPropertyInputSourceCategory: (__bridge id)kTISCategoryKeyboardInputSource,
        (__bridge id)kTISPropertyInputSourceIsSelectCapable: @YES,
        (__bridge id)kTISPropertyInputSourceIsEnabled: @YES,
    };
    NSArray *raw = CFBridgingRelease(TISCreateInputSourceList((__bridge CFDictionaryRef)filter, false));
    TISInputSourceRef cur = TISCopyCurrentKeyboardInputSource();
    NSString *curID = cur ? (__bridge NSString *)TISGetInputSourceProperty(cur, kTISPropertyInputSourceID) : nil;

    NSMutableArray<PadInputSourceEntry *> *out = [NSMutableArray array];
    for (id obj in raw) {
        TISInputSourceRef s = (__bridge TISInputSourceRef)obj;
        NSString *sid = (__bridge NSString *)TISGetInputSourceProperty(s, kTISPropertyInputSourceID);
        NSString *name = (__bridge NSString *)TISGetInputSourceProperty(s, kTISPropertyLocalizedName);
        if (!sid.length || [sid isEqualToString:@TOUCH_KEYBOARD_ID]) continue;
        PadInputSourceEntry *entry = [PadInputSourceEntry new];
        entry.sourceID = sid;
        entry.localizedName = name.length ? name : sid;
        entry.selected = (curID && [sid isEqualToString:curID]);
        [out addObject:entry];
    }
    if (cur) CFRelease(cur);
    return out;
}

- (void)selectInputSourceByID:(NSString *)sourceID {
    if (!sourceID.length) return;
    NSDictionary *filter = @{(__bridge id)kTISPropertyInputSourceID: sourceID};
    NSArray *list = CFBridgingRelease(TISCreateInputSourceList((__bridge CFDictionaryRef)filter, false));
    if (list.count > 0) {
        TISSelectInputSource((__bridge TISInputSourceRef)list.firstObject);
    }
}

- (void)cycleInputSource {
    NSArray<PadInputSourceEntry *> *list = [self selectableInputSources];
    if (list.count < 2) {
        [self pulseGlobeKey];
        return;
    }
    NSUInteger curIdx = 0;
    for (NSUInteger i = 0; i < list.count; ++i) {
        if (list[i].selected) {
            curIdx = i;
            break;
        }
    }
    PadInputSourceEntry *next = list[(curIdx + 1) % list.count];
    [self selectInputSourceByID:next.sourceID];
}

@end
