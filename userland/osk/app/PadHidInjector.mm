// SPDX-License-Identifier: BSD-2-Clause-Patent
// 虚拟多点无冲 HID 键盘注入器、Unicode 分片注入与 Carbon TIS 输入法切换。
// 外接物理键盘仲裁统一收敛至 pad-osk 权威守护进程，避免非特权进程创建 IOHIDManager 触发权限限制或误判锁定。
#import "PadHidInjector.h"

#import <Carbon/Carbon.h>
#import <CoreGraphics/CoreGraphics.h>
#import <IOKit/hid/IOHIDKeys.h>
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

@implementation PadInputSourceEntry
@end

@interface PadHidInjector () {
    IOHIDUserDeviceRef _device;
    dispatch_queue_t _hidQueue;
    uint8_t _heldModifiers;
    BOOL _capsLockOn;
}
@end

@implementation PadHidInjector

- (instancetype)init {
    self = [super init];
    if (self) {
        dispatch_queue_attr_t attr = dispatch_queue_attr_make_with_qos_class(
            DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0);
        _hidQueue = dispatch_queue_create("org.opd2404.touchkeyboard.hid", attr);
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
    return NO;
}

- (BOOL)start {
    if (_device) return YES;

    // 复用已在实机验证稳定工作的单集合 NKRO 描述符（无 Report ID，支持 Globe/Fn 与 Caps Lock LED Output）
    NSDictionary *properties = @{
        @kIOHIDReportDescriptorKey: [NSData dataWithBytes:kTouchDescriptor
                                                   length:sizeof(kTouchDescriptor)],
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
        (void)reportID;
        const BOOL lit = (length > 0 && (report[0] & 0x01u) != 0);
        dispatch_async(dispatch_get_main_queue(), ^{
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong || strong->_capsLockOn == lit) return;
            strong->_capsLockOn = lit;
            if (strong.onCapsLockChanged) strong.onCapsLockChanged(lit);
        });
        return kIOReturnSuccess;
    });
    IOHIDUserDeviceSetDispatchQueue(_device, _hidQueue);
    IOHIDUserDeviceActivate(_device);
    return YES;
}

- (void)stop {
    [self releaseAllKeys];
    if (_device) {
        IOHIDUserDeviceCancel(_device);
        CFRelease(_device);
        _device = NULL;
    }
}

#pragma mark - 0ms 非阻塞 HID 报告发送

- (void)sendKeyboardReportLocked:(TouchReport)rep {
    if (!_device) return;
    IOHIDUserDeviceHandleReportWithTimeStamp(
        _device, mach_absolute_time(), reinterpret_cast<const uint8_t *>(&rep), sizeof(rep));
}

- (void)pulseKeyUsage:(uint8_t)usage modifiers:(uint8_t)mods {
    if (!_device || usage == 0 || usage > 0x57) return;
    dispatch_async(_hidQueue, ^{
        TouchReport down{};
        down.modifiers = static_cast<uint8_t>(self->_heldModifiers | mods);
        down.keys[usage / 8] = static_cast<uint8_t>(1u << (usage % 8));
        [self sendKeyboardReportLocked:down];

        TouchReport up{};
        up.modifiers = self->_heldModifiers;
        [self sendKeyboardReportLocked:up];
    });
}

- (void)pulseGlobeKey {
    if (!_device) return;
    dispatch_async(_hidQueue, ^{
        TouchReport down{};
        down.modifiers = self->_heldModifiers;
        down.fn = 1;
        [self sendKeyboardReportLocked:down];

        TouchReport up{};
        up.modifiers = self->_heldModifiers;
        [self sendKeyboardReportLocked:up];
    });
}

- (void)pulseCapsLockKey {
    if (!_device) return;
    // macOS IOHIDKeyboardFilter 忽略短于 75 ms 的 Caps Lock 点击，保持 100 ms 脉宽
    dispatch_async(_hidQueue, ^{
        TouchReport down{};
        down.modifiers = self->_heldModifiers;
        down.keys[kTouchCapsLock / 8] = static_cast<uint8_t>(1u << (kTouchCapsLock % 8));
        [self sendKeyboardReportLocked:down];

        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(100 * NSEC_PER_MSEC)),
                       self->_hidQueue, ^{
            TouchReport up{};
            up.modifiers = self->_heldModifiers;
            [self sendKeyboardReportLocked:up];
        });
    });
}

- (void)pulseConsumerUsage:(uint16_t)consumerUsage {
    // 兼容接口保留：单集合标准键盘描述符不发布独立 Consumer Control 报告
    (void)consumerUsage;
}

- (void)setHeldModifiers:(uint8_t)mods {
    dispatch_async(_hidQueue, ^{
        if (self->_heldModifiers == mods) return;
        self->_heldModifiers = mods;
        TouchReport rep{};
        rep.modifiers = mods;
        [self sendKeyboardReportLocked:rep];
    });
}

- (void)releaseAllKeys {
    if (!_device) return;
    dispatch_async(_hidQueue, ^{
        self->_heldModifiers = 0;
        TouchReport rep{};
        [self sendKeyboardReportLocked:rep];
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
