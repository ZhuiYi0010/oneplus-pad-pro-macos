// SPDX-License-Identifier: BSD-2-Clause-Patent
// 一加平板 Pro (OPD2404 / OPD2403) 桌面按需触控软键盘（InputMethodKit palette 输入法）。
// 与用户当前中英文输入法并存，通过 IMKInputController 感知任意应用输入框聚焦/失焦自动从底部滑出或收起，
// 通过 IOHIDUserDevice 发送真实 HID 按键；锁屏与物理键盘仲裁由 pad-osk 负责。
#import <AppKit/AppKit.h>
#import <Carbon/Carbon.h>
#import <InputMethodKit/InputMethodKit.h>
#import <IOKit/hid/IOHIDKeys.h>
#import <IOKit/hidsystem/IOHIDUserDevice.h>
#import <QuartzCore/QuartzCore.h>
#include <mach/mach_time.h>
#include <notify.h>
#include <unistd.h>
#include "TouchKeys.h"

#ifndef TOUCH_KEYBOARD_ID
#define TOUCH_KEYBOARD_ID "org.opd2404.inputmethod.touchkeyboard"
#endif
#ifndef TOUCH_KEYBOARD_PRODUCT
#define TOUCH_KEYBOARD_PRODUCT "PadTouchKeyboard"
#endif
#ifndef TOUCH_KEYBOARD_TOGGLE_NOTIFICATION
#define TOUCH_KEYBOARD_TOGGLE_NOTIFICATION "org.opd2404.touchkeyboard.toggle"
#endif
#ifndef TOUCH_KEYBOARD_INHIBIT_NOTIFICATION
#define TOUCH_KEYBOARD_INHIBIT_NOTIFICATION "org.opd2404.touchkeyboard.inhibit"
#endif

// 焦点在两个输入框间切换时的防抖延迟（秒）。
static const NSTimeInterval kNextField = 0.3;
// macOS IOHIDKeyboardFilter 会忽略短于 75 ms 的 Caps Lock 点击。
static const NSTimeInterval kCapsLockHold = 0.1;

@interface NSEvent (PadTouchKeyboard)
+ (id)addBackgroundTouchMonitorWithHandler:(void (^)(void))handler;
@end

static NSArray<NSString *> *legendsWith(UInt32 modifiers) {
    TISInputSourceRef source = TISCopyCurrentKeyboardLayoutInputSource();
    CFDataRef layout = source ? TISGetInputSourceProperty(source, kTISPropertyUnicodeKeyLayoutData) : NULL;
    NSMutableArray *legends = [NSMutableArray arrayWithCapacity:kTouchKeyCount];
    for (unsigned key = 0; key < kTouchKeyCount; ++key) {
        UniChar text[4];
        UniCharCount length = 0;
        UInt32 dead = 0;
        if (layout && kTouchKeys[key].mac != kTouchNoCode) {
            UCKeyTranslate((const UCKeyboardLayout *)CFDataGetBytePtr(layout),
                           kTouchKeys[key].mac, kUCKeyActionDown, modifiers >> 8,
                           LMGetKbdType(), kUCKeyTranslateNoDeadKeysMask,
                           &dead, 4, &length, text);
        }
        [legends addObject:kTouchKeys[key].name
                               ? @(kTouchKeys[key].name)
                               : [NSString stringWithCharacters:text length:length]];
    }
    if (source) CFRelease(source);
    return legends;
}

static NSString *symbolFallbackLabel(unsigned key) {
    switch (kTouchKeys[key].usage) {
        case kTouchGlobe: return @"🌐";
        case 0x50: return @"←";
        case kTouchUp: return @"↑";
        case 0x51: return @"↓";
        case kTouchRight: return @"→";
        case kTouchHide: return @"⌄";
        default: return @"";
    }
}

@interface KeyView : NSView
- (void)touches:(NSEvent *)event;
- (void)forgetFingers;
@end

@interface KeyTouches : NSGestureRecognizer
@end

@interface Keyboard : NSObject <CAAnimationDelegate>
- (void)press:(unsigned)key at:(NSTimeInterval)time;
- (void)lift:(unsigned)key at:(NSTimeInterval)time;
- (void)enter:(id)controller client:(id<IMKTextInput>)client;
- (void)leave:(id)controller;
- (BOOL)isOn:(unsigned)key;
- (NSString *)legend:(unsigned)key;
- (void)toggle;
@end

static Keyboard *keyboard;

@interface TouchKeyboardController : IMKInputController
@end

@implementation TouchKeyboardController
- (void)activateServer:(id)sender {
    [keyboard enter:self client:sender];
}

- (void)deactivateServer:(id)sender {
    (void)sender;
    [keyboard leave:self];
}
@end

@implementation KeyTouches
- (void)touchesBeganWithEvent:(NSEvent *)event {
    [(KeyView *)self.view touches:event];
    if (self.state == NSGestureRecognizerStatePossible) self.state = NSGestureRecognizerStateBegan;
}

- (void)touchesEndedWithEvent:(NSEvent *)event {
    [(KeyView *)self.view touches:event];
    if (![event touchesMatchingPhase:NSTouchPhaseTouching inView:self.view].count) self.state = NSGestureRecognizerStateEnded;
}

- (void)touchesCancelledWithEvent:(NSEvent *)event {
    [self touchesEndedWithEvent:event];
}
@end

@implementation KeyView {
    NSMutableDictionary<id<NSCopying>, NSNumber *> *fingers;
    NSEvent *seen;
}

- (instancetype)initWithFrame:(NSRect)frame {
    self = [super initWithFrame:frame];
    fingers = [NSMutableDictionary new];
    self.wantsLayer = YES;
    KeyTouches *touches = [[KeyTouches alloc] initWithTarget:nil action:nil];
    touches.allowedTouchTypes = NSTouchTypeMaskDirect;
    [self addGestureRecognizer:touches];
    self.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    return self;
}

- (BOOL)isFlipped {
    return YES;
}

- (void)forgetFingers {
    [fingers removeAllObjects];
}

- (void)lift:(id<NSCopying>)finger at:(NSTimeInterval)time {
    NSNumber *key = fingers[finger];
    if (!key) return;
    [fingers removeObjectForKey:finger];
    [keyboard lift:key.unsignedIntValue at:time];
}

- (void)press:(id<NSCopying>)finger point:(NSPoint)p at:(NSTimeInterval)time {
    const NSSize size = self.bounds.size;
    const unsigned key = touch_hit((float)p.x, (float)p.y, (float)size.width, (float)size.height);
    [self lift:finger at:time];
    if (key == kTouchKeyCount) return;
    fingers[finger] = @(key);
    [keyboard press:key at:time];
}

- (void)touches:(NSEvent *)event {
    if (event == seen) return;
    seen = event;
    for (NSTouch *t in [event touchesMatchingPhase:NSTouchPhaseEnded | NSTouchPhaseCancelled inView:self])
        [self lift:(id<NSCopying>)t.identity at:event.timestamp];
    for (NSTouch *t in [event touchesMatchingPhase:NSTouchPhaseBegan inView:self])
        [self press:(id<NSCopying>)t.identity point:[t locationInView:self] at:event.timestamp];
}

- (BOOL)acceptsFirstMouse:(NSEvent *)event {
    (void)event;
    return YES;
}

- (void)mouseDown:(NSEvent *)event {
    [self press:@"mouse" point:[self convertPoint:event.locationInWindow fromView:nil] at:event.timestamp];
}

- (void)mouseUp:(NSEvent *)event {
    [self lift:@"mouse" at:event.timestamp];
}

- (void)drawRect:(NSRect)dirty {
    const float width = (float)self.bounds.size.width, height = (float)self.bounds.size.height;
    const CGFloat unit = height / kTouchRows;
    [NSColor.unemphasizedSelectedContentBackgroundColor setFill];
    NSRectFill(dirty);
    for (unsigned key = 0; key < kTouchKeyCount; ++key) {
        const TouchRect r = touch_rect(key, width, height);
        const NSRect cap = NSInsetRect(NSMakeRect(r.x, r.y, r.w, r.h), unit * 0.05, unit * 0.05);
        if (!NSIntersectsRect(cap, dirty)) continue;
        const BOOL on = [keyboard isOn:key];
        [on ? NSColor.controlAccentColor : NSColor.controlColor setFill];
        [[NSBezierPath bezierPathWithRoundedRect:cap xRadius:unit * 0.12 yRadius:unit * 0.12] fill];
        if (kTouchKeys[key].usage == kTouchSpace) continue;

        NSColor *ink = on ? NSColor.alternateSelectedControlTextColor : NSColor.controlTextColor;
        const CGFloat size = unit * (kTouchKeys[key].name ? 0.24 : 0.4);
        NSImage *symbolImage = nil;
        if (touch_is_symbol(key)) {
            NSImage *raw = [NSImage imageWithSystemSymbolName:[keyboard legend:key] accessibilityDescription:nil];
            if (raw) {
                NSImageSymbolConfiguration *look =
                    [[NSImageSymbolConfiguration configurationWithPointSize:size weight:NSFontWeightRegular]
                        configurationByApplyingConfiguration:
                            [NSImageSymbolConfiguration configurationWithHierarchicalColor:ink]];
                symbolImage = [raw imageWithSymbolConfiguration:look] ?: raw;
            }
        }
        if (symbolImage) {
            const NSSize extent = symbolImage.size;
            [symbolImage drawInRect:NSMakeRect(NSMidX(cap) - extent.width / 2, NSMidY(cap) - extent.height / 2,
                                               extent.width, extent.height)
                           fromRect:NSZeroRect
                          operation:NSCompositingOperationSourceOver
                           fraction:1
                     respectFlipped:YES
                              hints:nil];
        } else {
            NSString *label = touch_is_symbol(key) ? symbolFallbackLabel(key) : [keyboard legend:key];
            NSDictionary *look = @{NSFontAttributeName: [NSFont systemFontOfSize:size], NSForegroundColorAttributeName: ink};
            const NSSize extent = [label sizeWithAttributes:look];
            [label drawAtPoint:NSMakePoint(NSMidX(cap) - extent.width / 2, NSMidY(cap) - extent.height / 2)
                withAttributes:look];
        }
    }
}
@end

@implementation Keyboard {
    IMKServer *server;
    IOHIDUserDeviceRef device;
    id elsewhere;
    int toggleNotifyToken;
    int inhibitNotifyToken;
    dispatch_source_t secureTimer;
    TouchState state;
    NSTimeInterval since[kTouchKeyCount];
    BOOL capsLock;
    NSArray<NSString *> *legends;

    NSStatusItem *item;
    NSPanel *panel;
    KeyView *keys;
    BOOL shown, atTop;

    __weak id focus;
    BOOL takesText;
    BOOL secureInput;
    BOOL inhibited;
    NSRect caret;
    BOOL locked;
    enum { kNoChoice, kRaise, kLower } choice;
}

- (instancetype)init {
    self = [super init];
    toggleNotifyToken = -1;
    inhibitNotifyToken = -1;
    server = [[IMKServer alloc] initWithName:@TOUCH_KEYBOARD_ID "_Connection" bundleIdentifier:@TOUCH_KEYBOARD_ID];
    if (!server) {
        NSLog(@"PadTouchKeyboard: IMKServer 初始化失败");
        exit(1);
    }
    [self publish];
    panel = [[NSPanel alloc] initWithContentRect:NSZeroRect
                                       styleMask:NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel
                                         backing:NSBackingStoreBuffered
                                           defer:NO];
    panel.level = kCGAssistiveTechHighWindowLevel;
    panel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary |
                               NSWindowCollectionBehaviorStationary | NSWindowCollectionBehaviorIgnoresCycle;
    panel.hidesOnDeactivate = NO;
    panel.animationBehavior = NSWindowAnimationBehaviorNone;
    panel.opaque = NO;
    panel.backgroundColor = NSColor.clearColor;
    panel.contentView.wantsLayer = YES;
    keys = [[KeyView alloc] initWithFrame:panel.contentView.bounds];
    [panel.contentView addSubview:keys];

    NSString *name = [NSBundle.mainBundle objectForInfoDictionaryKey:@"CFBundleDisplayName"] ?: @"On-Screen Keyboard";
    item = [NSStatusBar.systemStatusBar statusItemWithLength:NSSquareStatusItemLength];
    item.button.image = [NSImage imageWithSystemSymbolName:@"keyboard" accessibilityDescription:name];
    if (!item.button.image) item.button.title = @"⌨";
    item.button.toolTip = name;
    item.button.target = self;
    item.button.action = @selector(toggle);

    [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(screenChanged)
                                               name:NSApplicationDidChangeScreenParametersNotification object:nil];
    NSNotificationCenter *workspace = NSWorkspace.sharedWorkspace.notificationCenter;
    [workspace addObserver:self selector:@selector(letGo) name:NSWorkspaceWillSleepNotification object:nil];
    [workspace addObserver:self selector:@selector(letGo) name:NSWorkspaceSessionDidResignActiveNotification object:nil];
    [workspace addObserver:self selector:@selector(syncLockState) name:NSWorkspaceScreensDidWakeNotification object:nil];
    [workspace addObserver:self selector:@selector(syncLockState) name:NSWorkspaceDidWakeNotification object:nil];
    [workspace addObserver:self selector:@selector(syncLockState) name:NSWorkspaceSessionDidBecomeActiveNotification object:nil];
    [self listen:(__bridge NSString *)kTISNotifySelectedKeyboardInputSourceChanged with:@selector(relabel)];
    [self listen:@"com.apple.screenIsLocked" with:@selector(lock)];
    [self listen:@"com.apple.screenIsUnlocked" with:@selector(unlock)];

    __weak typeof(self) weakSelf = self;
    notify_register_dispatch(TOUCH_KEYBOARD_TOGGLE_NOTIFICATION, &toggleNotifyToken, dispatch_get_main_queue(), ^(int token) {
        (void)token;
        [weakSelf toggle];
    });
    notify_register_dispatch(TOUCH_KEYBOARD_INHIBIT_NOTIFICATION, &inhibitNotifyToken, dispatch_get_main_queue(), ^(int token) {
        uint64_t val = 0;
        if (notify_get_state(token, &val) == NOTIFY_STATUS_OK) {
            [weakSelf applyInhibit:(val != 0)];
        }
    });
    {
        uint64_t val = 0;
        if (inhibitNotifyToken >= 0 && notify_get_state(inhibitNotifyToken, &val) == NOTIFY_STATUS_OK) {
            inhibited = (val != 0);
        }
    }
    secureTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    if (secureTimer) {
        dispatch_source_set_timer(secureTimer, dispatch_time(DISPATCH_TIME_NOW, 350 * NSEC_PER_MSEC),
                                  350 * NSEC_PER_MSEC, 100 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(secureTimer, ^{
            [weakSelf checkSecureInput];
        });
        dispatch_activate(secureTimer);
    }

    [self relabel];
    if ([NSEvent respondsToSelector:@selector(addBackgroundTouchMonitorWithHandler:)]) {
        elsewhere = [NSEvent addBackgroundTouchMonitorWithHandler:^{ [weakSelf touchedElsewhere]; }];
    }
    return self;
}

- (void)listen:(NSString *)name with:(SEL)selector {
    [NSDistributedNotificationCenter.defaultCenter addObserver:self selector:selector name:name object:nil
                                            suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
}

#pragma mark Keys

- (void)publish {
    NSDictionary *properties = @{
        @kIOHIDReportDescriptorKey: [NSData dataWithBytes:kTouchDescriptor length:sizeof(kTouchDescriptor)],
        @kIOHIDProductKey: @TOUCH_KEYBOARD_PRODUCT,
        @kIOHIDSerialNumberKey: @(getuid()).stringValue,
        @kIOHIDBuiltInKey: @YES,
        @"AppleVendorSupported": @YES,
    };
    device = IOHIDUserDeviceCreateWithProperties(NULL, (__bridge CFDictionaryRef)properties, IOHIDUserDeviceOptionsCreateOnActivate);
    if (!device) {
        NSLog(@"PadTouchKeyboard: the system refused the virtual HID keyboard");
        exit(1);
    }
    IOHIDUserDeviceRegisterSetReportBlock(device, ^(IOHIDReportType type, uint32_t identifier, const uint8_t *report, CFIndex length) {
        (void)type, (void)identifier;
        const BOOL lit = length > 0 && (report[0] & 1);
        dispatch_async(dispatch_get_main_queue(), ^{
            self->capsLock = lit;
            [self relabel];
        });
        return kIOReturnSuccess;
    });
    IOHIDUserDeviceSetDispatchQueue(device, dispatch_queue_create(TOUCH_KEYBOARD_ID, DISPATCH_QUEUE_SERIAL));
    IOHIDUserDeviceActivate(device);
}

- (void)send:(TouchReports)out {
    for (unsigned i = 0; i < out.count; ++i)
        IOHIDUserDeviceHandleReportWithTimeStamp(device, mach_absolute_time(),
                                                 (const uint8_t *)&out.report[i], sizeof(TouchReport));
}

- (void)press:(unsigned)key at:(NSTimeInterval)time {
    since[key] = time;
    if (kTouchKeys[key].usage == kTouchHide) return;
    const uint8_t before = state.now.modifiers;
    [self send:touch_down(&state, key)];
    [self redraw:key from:before];
}

- (void)lift:(unsigned)key at:(NSTimeInterval)time {
    const NSTimeInterval held = time - since[key];
    if (kTouchKeys[key].usage == kTouchHide) {
        choice = kLower;
        [self settleAfter:0];
        return;
    }
    const BOOL tapped = held < NSEvent.doubleClickInterval;
    if (kTouchKeys[key].usage == kTouchCapsLock && held < kCapsLockHold) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)((kCapsLockHold - held) * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{ [self up:key tapped:tapped]; });
    } else {
        [self up:key tapped:tapped];
    }
}

- (void)up:(unsigned)key tapped:(BOOL)tapped {
    const uint8_t before = state.now.modifiers;
    [self send:touch_up(&state, key, tapped)];
    [self redraw:key from:before];
}

- (void)letGo {
    [keys forgetFingers];
    [self send:touch_release(&state)];
    [self relabel];
}

- (void)redraw:(unsigned)key from:(uint8_t)modifiers {
    if (modifiers != state.now.modifiers) {
        [self relabel];
        return;
    }
    const TouchRect r = touch_rect(key, (float)keys.bounds.size.width, (float)keys.bounds.size.height);
    [keys setNeedsDisplayInRect:NSMakeRect(r.x, r.y, r.w, r.h)];
}

- (void)relabel {
    const uint8_t down = state.now.modifiers;
    legends = legendsWith((down & 0x22 ? shiftKey : 0) | (down & 0x44 ? optionKey : 0) | (capsLock ? alphaLock : 0));
    keys.needsDisplay = YES;
}

- (BOOL)isOn:(unsigned)key {
    return state.fingers[key] || (state.now.modifiers & touch_modifier(key)) ||
           (capsLock && kTouchKeys[key].usage == kTouchCapsLock);
}

- (NSString *)legend:(unsigned)key {
    return legends[key];
}

#pragma mark Coming and going

- (void)applyInhibit:(BOOL)flag {
    if (inhibited == flag) return;
    inhibited = flag;
    if (inhibited) {
        choice = kNoChoice;
    }
    [self settleAfter:0];
}

- (void)checkSecureInput {
    const BOOL now = IsSecureEventInputEnabled() ? YES : NO;
    if (now == secureInput) return;
    secureInput = now;
    if (now) {
        choice = kNoChoice;
        [self settleAfter:0];
    } else {
        [self settleAfter:kNextField];
    }
}

- (void)touchedElsewhere {
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 150 * NSEC_PER_MSEC),
                   dispatch_get_main_queue(), ^{ [self checkSecureInput]; });
    for (NSNumber *after in @[@0.25, @(NSEvent.doubleClickInterval + 0.1)]) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(after.doubleValue * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
            const pid_t front = NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier;
            NSAppleEventDescriptor *nothing = [NSAppleEventDescriptor
                appleEventWithEventClass:kASAppleScriptSuite eventID:kASLaunchEvent
                        targetDescriptor:[NSAppleEventDescriptor descriptorWithProcessIdentifier:front]
                                returnID:kAutoGenerateReturnID transactionID:kAnyTransactionID];
            [nothing sendEventWithOptions:NSAppleEventSendNoReply | NSAppleEventSendNeverInteract timeout:0 error:nil];
        });
    }
}

- (void)enter:(id)controller client:(id<IMKTextInput>)client {
    focus = controller;
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self->focus != controller) return;
        self->takesText = client.length != INT_MAX &&
                          ![client.validAttributesForMarkedText containsObject:@"__NSUsesFloatingInputWindow"];
        self->caret = NSZeroRect;
        [client attributesForCharacterIndex:0 lineHeightRectangle:&self->caret];
        self->choice = kNoChoice;
        [self settleAfter:0];
    });
}

- (void)leave:(id)controller {
    if (focus != controller) return;
    focus = nil;
    takesText = NO;
    caret = NSZeroRect;
    [self settleAfter:kNextField];
}

- (void)toggle {
    choice = shown ? kLower : kRaise;
    [self settleAfter:0];
}

- (void)lock {
    locked = YES;
    [self letGo];
    [self settleAfter:0];
}

- (void)unlock {
    locked = NO;
    [self settleAfter:0];
}

- (void)syncLockState {
    NSDictionary *session = CFBridgingRelease(CGSessionCopyCurrentDictionary());
    if (![session isKindOfClass:[NSDictionary class]]) return;
    const BOOL nowLocked = [session[@"CGSSessionScreenIsLocked"] boolValue];
    if (nowLocked == locked) return;
    locked = nowLocked;
    if (locked) [self letGo];
    [self settleAfter:0];
}

- (void)screenChanged {
    [self letGo];
    [self settleAfter:0];
}

- (void)settleAfter:(NSTimeInterval)delay {
    NSScreen *screen = nil;
    for (NSScreen *s in NSScreen.screens) {
        if (CGDisplayIsBuiltin([s.deviceDescription[@"NSScreenNumber"] unsignedIntValue])) screen = s;
    }
    if (!screen) screen = NSScreen.mainScreen;
    const BOOL wantText = (takesText || secureInput) && !inhibited;
    const BOOL raise = screen && !locked && (choice == kNoChoice ? wantText : (choice == kRaise));
    if (raise) {
        NSRect place = screen.frame;
        place.size.height = touch_height((float)place.size.width, (float)place.size.height);
        atTop = !NSEqualRects(caret, NSZeroRect) && NSIntersectsRect(NSInsetRect(caret, -1, -1), place);
        if (atTop) place.origin.y = NSMaxY(screen.visibleFrame) - place.size.height;
        [panel setFrame:place display:YES];
    }
    if (raise == shown) return;
    shown = raise;

    CALayer *layer = keys.layer;
    const CGFloat below = layer.superlayer.contentsAreFlipped ? panel.frame.size.height : -panel.frame.size.height;
    const CGFloat away = atTop ? -below : below;
    CABasicAnimation *slide = [CABasicAnimation animationWithKeyPath:@"transform.translation.y"];
    slide.fromValue = [layer animationForKey:@"slide"]
                          ? [layer.presentationLayer valueForKeyPath:slide.keyPath]
                          : @(shown ? away : 0);
    slide.toValue = @(shown ? 0 : away);
    slide.duration = NSAnimationContext.currentContext.duration;
    slide.timingFunction = [CAMediaTimingFunction functionWithName:kCAMediaTimingFunctionEaseInEaseOut];
    slide.beginTime = [layer convertTime:CACurrentMediaTime() fromLayer:nil] + delay;
    slide.fillMode = kCAFillModeBoth;
    slide.removedOnCompletion = shown;
    slide.delegate = self;
    [layer addAnimation:slide forKey:@"slide"];
    if (shown) [panel orderFrontRegardless];
}

- (void)animationDidStop:(CAAnimation *)slide finished:(BOOL)finished {
    (void)finished;
    if (slide.removedOnCompletion || shown) return;
    [panel orderOut:nil];
    [keys.layer removeAnimationForKey:@"slide"];
    [self letGo];
}
@end

static int printLayout(void) {
    CGDirectDisplayID displays[8];
    uint32_t count = 0;
    CGGetActiveDisplayList(8, displays, &count);
    for (uint32_t i = 0; i < count; ++i) {
        const CGRect r = CGDisplayBounds(displays[i]);
        if (!CGDisplayIsBuiltin(displays[i])) continue;
        printf("display %g %g %g %g rotation %g\n", r.origin.x, r.origin.y, r.size.width, r.size.height,
               CGDisplayRotation(displays[i]));
    }
    NSArray *plain = legendsWith(0), *shifted = legendsWith(shiftKey);
    for (NSDictionary *window in CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID))) {
        const pid_t owner = [window[(__bridge id)kCGWindowOwnerPID] intValue];
        if ([window[(__bridge id)kCGWindowLayer] intValue] != kCGAssistiveTechHighWindowLevel ||
            ![[NSRunningApplication runningApplicationWithProcessIdentifier:owner].bundleIdentifier isEqual:@TOUCH_KEYBOARD_ID])
            continue;
        CGRect at = CGRectZero;
        CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)window[(__bridge id)kCGWindowBounds], &at);
        printf("keyboard %g %g %g %g\n", at.origin.x, at.origin.y, at.size.width, at.size.height);
        for (unsigned key = 0; key < kTouchKeyCount; ++key) {
            const TouchRect r = touch_rect(key, (float)at.size.width, (float)at.size.height);
            printf("key %#x %.1f %.1f %s %s\n", kTouchKeys[key].usage, at.origin.x + r.x + r.w / 2,
                   at.origin.y + r.y + r.h / 2, [plain[key] UTF8String], [shifted[key] UTF8String]);
        }
        return 0;
    }
    puts("keyboard hidden");
    return 1;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc == 2 && !strcmp(argv[1], "--layout")) return printLayout();
        [NSApplication sharedApplication];
        keyboard = [Keyboard new];
        [NSApp run];
    }
}
