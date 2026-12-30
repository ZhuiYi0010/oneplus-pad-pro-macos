// SPDX-License-Identifier: BSD-2-Clause-Patent
// 焦点与 6 上下文感知监视器实现：所有 AXUIElement IPC 严格限制在后台串行 axQueue 并设 0.04s 超时。
#import "PadFocusMonitor.h"

#import <ApplicationServices/ApplicationServices.h>
#import <Carbon/Carbon.h>
#import <QuartzCore/QuartzCore.h>
#include <cmath>

#include "../OskPolicy.h"

using namespace pad::osk;

namespace {

constexpr float kAxMessagingTimeoutSec = 0.04f;
constexpr int64_t kBlankTapHideDebounceMs = 160;
constexpr CFTimeInterval kDoubleTapMaxGapSec = 0.38;
constexpr CGFloat kDoubleTapMaxDistPt = 36.0;

struct AxSnapshot {
    BOOL ok = NO;
    BOOL editable = NO;
    InputContextKind context = InputContextKind::Normal;
    CGRect topLeftFrame = CGRectZero;
    NSUInteger elementHash = 0;
};

static NSString *copyAxStringAttr(AXUIElementRef elem, CFStringRef attr) {
    CFTypeRef val = NULL;
    if (AXUIElementCopyAttributeValue(elem, attr, &val) != kAXErrorSuccess || !val) {
        return nil;
    }
    NSString *out = nil;
    if (CFGetTypeID(val) == CFStringGetTypeID()) {
        out = [(__bridge NSString *)val copy];
    }
    CFRelease(val);
    return out;
}

static BOOL copyAxBoolAttr(AXUIElementRef elem, CFStringRef attr) {
    CFTypeRef val = NULL;
    if (AXUIElementCopyAttributeValue(elem, attr, &val) != kAXErrorSuccess || !val) {
        return NO;
    }
    BOOL out = NO;
    if (CFGetTypeID(val) == CFBooleanGetTypeID()) {
        out = CFBooleanGetValue((CFBooleanRef)val) ? YES : NO;
    }
    CFRelease(val);
    return out;
}

static CGRect copyAxFrameTopLeft(AXUIElementRef elem) {
    CFTypeRef posRef = NULL;
    CFTypeRef sizeRef = NULL;
    CGPoint pt = CGPointZero;
    CGSize sz = CGSizeZero;
    BOOL hasPos = NO, hasSize = NO;

    if (AXUIElementCopyAttributeValue(elem, kAXPositionAttribute, &posRef) == kAXErrorSuccess && posRef) {
        if (CFGetTypeID(posRef) == AXValueGetTypeID()) {
            hasPos = AXValueGetValue((AXValueRef)posRef, (AXValueType)kAXValueCGPointType, &pt) ? YES : NO;
        }
        CFRelease(posRef);
    }
    if (AXUIElementCopyAttributeValue(elem, kAXSizeAttribute, &sizeRef) == kAXErrorSuccess && sizeRef) {
        if (CFGetTypeID(sizeRef) == AXValueGetTypeID()) {
            hasSize = AXValueGetValue((AXValueRef)sizeRef, (AXValueType)kAXValueCGSizeType, &sz) ? YES : NO;
        }
        CFRelease(sizeRef);
    }
    if (hasPos && hasSize && sz.width > 0 && sz.height > 0) {
        return CGRectMake(pt.x, pt.y, sz.width, sz.height);
    }
    return CGRectZero;
}

static BOOL isTerminalBundleID(NSString *bundleID) {
    if (!bundleID.length) return NO;
    NSString *lower = bundleID.lowercaseString;
    return [lower containsString:@"terminal"] ||
           [lower containsString:@"iterm"] ||
           [lower containsString:@"wezterm"] ||
           [lower containsString:@"alacritty"] ||
           [lower containsString:@"kitty"] ||
           [lower containsString:@"ghostty"] ||
           [lower containsString:@"warp"] ||
           [lower containsString:@"vscode"] ||
           [lower containsString:@"xcode"];
}

static InputContextKind classifyContext(NSString *role,
                                        NSString *subrole,
                                        NSString *title,
                                        NSString *desc,
                                        NSString *placeholder,
                                        NSString *bundleID,
                                        BOOL secureInput,
                                        BOOL chineseActive) {
    if (secureInput ||
        [role isEqualToString:@"AXSecureTextField"] ||
        [subrole isEqualToString:@"AXSecureTextField"]) {
        return InputContextKind::Password;
    }

    NSString *joined = [[NSString stringWithFormat:@"%@ %@ %@ %@",
                         subrole ?: @"", title ?: @"", desc ?: @"", placeholder ?: @""] lowercaseString];
    if ([joined containsString:@"password"] || [joined containsString:@"passcode"] ||
        [joined containsString:@"密码"] || [joined containsString:@"口令"]) {
        return InputContextKind::Password;
    }
    if ([joined containsString:@"url"] || [joined containsString:@"address"] ||
        [joined containsString:@"website"] || [joined containsString:@"http"] ||
        [joined containsString:@"网址"] || [joined containsString:@"地址栏"]) {
        return InputContextKind::URL;
    }
    if ([joined containsString:@"email"] || [joined containsString:@"e-mail"] ||
        [joined containsString:@"mail"] || [joined containsString:@"邮箱"] ||
        [joined containsString:@"收件人"]) {
        return InputContextKind::Email;
    }
    if (isTerminalBundleID(bundleID)) {
        return InputContextKind::Terminal;
    }
    if (chineseActive) {
        return InputContextKind::CJK;
    }
    return InputContextKind::Normal;
}

static NSRect convertTopLeftToAppKitScreen(CGRect topLeftRect) {
    if (CGRectIsEmpty(topLeftRect)) return NSZeroRect;
    NSScreen *primary = NSScreen.screens.firstObject ?: NSScreen.mainScreen;
    if (!primary) return NSZeroRect;
    const CGFloat screenH = primary.frame.size.height;
    return NSMakeRect(topLeftRect.origin.x,
                      screenH - topLeftRect.origin.y - topLeftRect.size.height,
                      topLeftRect.size.width,
                      topLeftRect.size.height);
}

}  // namespace

@interface NSEvent (PadTouchKeyboardBackgroundTouch)
+ (id)addBackgroundTouchMonitorWithHandler:(void (^)(void))handler;
@end

@implementation PadFocusMonitor {
    dispatch_queue_t _axQueue;
    dispatch_source_t _secureTimer;
    dispatch_block_t _hideDebounceBlock;
    id _bgTouchMonitor;
    id _globalMouseDownMonitor;
    id _globalMouseUpMonitor;
    id _appActivateObserver;

    BOOL _started;
    BOOL _imkEditable;
    BOOL _axEditable;
    BOOL _secureActive;
    BOOL _manuallyDismissed;
    NSUInteger _lastElementHash;
    NSUInteger _suppressedElementHash;
    InputContextKind _currentContext;
    NSRect _lastFocusedFrameInScreen;

    // 已聚焦框双击重唤起检测与手动收起防反弹时间记录
    CFTimeInterval _lastTapSec;
    NSPoint _lastTapPt;
    CFTimeInterval _lastManualDismissSec;
    CFTimeInterval _lastImkActivateSec;
    CFTimeInterval _lastExternalTapUpSec;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        dispatch_queue_attr_t attr = dispatch_queue_attr_make_with_qos_class(
            DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0);
        _axQueue = dispatch_queue_create("org.opd2404.touchkeyboard.axfocus", attr);
        _currentContext = InputContextKind::Normal;
    }
    return self;
}

- (void)dealloc {
    [self stop];
}

- (BOOL)isSecureInputActive { return _secureActive; }
- (InputContextKind)currentContext { return _currentContext; }
- (NSRect)lastFocusedFrameInScreen { return _lastFocusedFrameInScreen; }

- (void)start {
    if (_started) return;
    _started = YES;
    _secureActive = NO;
    [self syncSecureEventInputForceReopen:NO];

    __weak __typeof__(self) weakSelf = self;
    _secureTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_timer(_secureTimer, dispatch_time(DISPATCH_TIME_NOW, 300 * NSEC_PER_MSEC),
                              300 * NSEC_PER_MSEC, 80 * NSEC_PER_MSEC);
    dispatch_source_set_event_handler(_secureTimer, ^{
        [weakSelf pollSecureEventInput];
    });
    dispatch_activate(_secureTimer);

    _appActivateObserver = [NSWorkspace.sharedWorkspace.notificationCenter
        addObserverForName:NSWorkspaceDidActivateApplicationNotification
                    object:nil
                     queue:NSOperationQueue.mainQueue
                usingBlock:^(NSNotification *note) {
                    (void)note;
                    [weakSelf probeFocusedElementAsyncForceReopen:NO];
                }];

    if ([NSEvent respondsToSelector:@selector(addBackgroundTouchMonitorWithHandler:)]) {
        _bgTouchMonitor = [NSEvent addBackgroundTouchMonitorWithHandler:^{
            dispatch_async(dispatch_get_main_queue(), ^{
                [weakSelf handleBackgroundDirectTouch];
            });
        }];
    }

    _globalMouseDownMonitor = [NSEvent addGlobalMonitorForEventsMatchingMask:NSEventMaskLeftMouseDown
                                                                     handler:^(NSEvent *ev) {
        const NSPoint loc = NSEvent.mouseLocation;
        const CFTimeInterval now = CACurrentMediaTime();
        const NSInteger clicks = ev.clickCount;
        dispatch_async(dispatch_get_main_queue(), ^{
            [weakSelf handleExternalPointerDownAt:loc now:now clickCount:clicks];
        });
    }];

    _globalMouseUpMonitor = [NSEvent addGlobalMonitorForEventsMatchingMask:NSEventMaskLeftMouseUp
                                                                   handler:^(NSEvent *ev) {
        (void)ev;
        const NSPoint loc = NSEvent.mouseLocation;
        dispatch_async(dispatch_get_main_queue(), ^{
            [weakSelf handleExternalPointerUpAt:loc];
        });
    }];
}

- (void)stop {
    if (!_started) return;
    _started = NO;
    [self cancelHideDebounce];
    if (_secureTimer) {
        dispatch_source_cancel(_secureTimer);
        _secureTimer = nil;
    }
    if (_appActivateObserver) {
        [NSWorkspace.sharedWorkspace.notificationCenter removeObserver:_appActivateObserver];
        _appActivateObserver = nil;
    }
    if (_bgTouchMonitor) {
        [NSEvent removeMonitor:_bgTouchMonitor];
        _bgTouchMonitor = nil;
    }
    if (_globalMouseDownMonitor) {
        [NSEvent removeMonitor:_globalMouseDownMonitor];
        _globalMouseDownMonitor = nil;
    }
    if (_globalMouseUpMonitor) {
        [NSEvent removeMonitor:_globalMouseUpMonitor];
        _globalMouseUpMonitor = nil;
    }
}

#pragma mark - IMK 零 TCC 回调

- (void)notifyIMKActivatedTakesText:(BOOL)takesText caretRect:(NSRect)caretRect {
    [self cancelHideDebounce];
    [self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self];
    _imkEditable = takesText;
    if (!NSEqualRects(caretRect, NSZeroRect)) {
        _lastFocusedFrameInScreen = caretRect;
    }
    if ([self syncSecureEventInputForceReopen:NO]) {
        [self probeFocusedElementAsyncForceReopen:NO];
        return;
    }
    if (takesText) {
        const CFTimeInterval now = CACurrentMediaTime();
        _lastImkActivateSec = now;
        // 手动点击收起键后的短窗口内忽略残余 IMK 回调，避免键盘刚收起立即反弹
        if ((now - _lastManualDismissSec) < 0.65) {
            [self probeFocusedElementAsyncForceReopen:NO];
            return;
        }
        _manuallyDismissed = NO;
        _suppressedElementHash = 0;
        const BOOL zh = [self.delegate focusMonitorIsChineseInputActive:self];
        if (_secureActive) {
            _currentContext = InputContextKind::Password;
        } else if (zh) {
            _currentContext = InputContextKind::CJK;
        }
        [self.delegate focusMonitor:self
                  didUpdateEditable:YES
                            context:_currentContext
                       focusedFrame:_lastFocusedFrameInScreen
                        forceReopen:NO];
    }
    [self probeFocusedElementAsyncForceReopen:NO];
}

- (void)notifyIMKDeactivated {
    _imkEditable = NO;
    [self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self];
    // 结合 IsSecureEventInputEnabled 防止密码框误收起，并统一通知键盘切换至密码保护态
    if ([self syncSecureEventInputForceReopen:YES]) {
        return;
    }
    [self scheduleBlankHideDebounce];
}

- (void)notifyManualDismiss {
    _manuallyDismissed = YES;
    _suppressedElementHash = _lastElementHash;
    _lastManualDismissSec = CACurrentMediaTime();
}

- (void)refreshContextAsync {
    [self probeFocusedElementAsyncForceReopen:NO];
}

#pragma mark - SecureEventInput 与空白点击防抖 / 双击重唤起

// 统一密码态切换入口：确保任意路径首次观测到 SecureEventInput 激活时都立即通知键盘清空候选与缓冲
- (BOOL)syncSecureEventInputForceReopen:(BOOL)forceReopen {
    const BOOL nowSecure = IsSecureEventInputEnabled() ? YES : NO;
    if (nowSecure) {
        const BOOL needNotify = (!_secureActive || _currentContext != InputContextKind::Password);
        _secureActive = YES;
        _currentContext = InputContextKind::Password;
        [self cancelHideDebounce];
        if (needNotify) {
            _manuallyDismissed = NO;
            [self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self];
            [self.delegate focusMonitor:self
                      didUpdateEditable:YES
                                context:InputContextKind::Password
                           focusedFrame:_lastFocusedFrameInScreen
                            forceReopen:forceReopen];
        }
        return YES;
    }
    if (_secureActive) {
        _secureActive = NO;
        [self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self];
        if (!_imkEditable && !_axEditable) {
            [self scheduleBlankHideDebounce];
        } else {
            [self probeFocusedElementAsyncForceReopen:NO];
        }
    }
    return NO;
}

- (void)pollSecureEventInput {
    [self syncSecureEventInputForceReopen:YES];
}

- (void)handleBackgroundDirectTouch {
    // 手动收起后的短窗口内跳过补发激活事件，防止触控余波把键盘重新顶出
    if (_manuallyDismissed && (CACurrentMediaTime() - _lastManualDismissSec) < 0.85) {
        return;
    }
    // 无 AX 权限且默认关闭合成鼠标时，后台触控事件可零 TCC 感知用户点击屏幕
    [self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self];
    __weak __typeof__(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(150 * NSEC_PER_MSEC)),
                   dispatch_get_main_queue(), ^{
        __strong __typeof__(weakSelf) strong = weakSelf;
        if (!strong || !strong->_started) return;
        [strong syncSecureEventInputForceReopen:NO];
        [strong probeFocusedElementAsyncForceReopen:NO];
    });
    // 复用实机已验证有效的零 TCC 唤起机制：向当前前台应用发送无害启动事件，促使其同步 TSM/IMK 上下文
    for (NSNumber *after in @[@0.25, @(NSEvent.doubleClickInterval + 0.1)]) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(after.doubleValue * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong || !strong->_started) return;
            NSRunningApplication *frontApp = NSWorkspace.sharedWorkspace.frontmostApplication;
            if (!frontApp) return;
            const pid_t front = frontApp.processIdentifier;
            NSAppleEventDescriptor *nothing = [NSAppleEventDescriptor
                appleEventWithEventClass:kASAppleScriptSuite
                                 eventID:kASLaunchEvent
                        targetDescriptor:[NSAppleEventDescriptor descriptorWithProcessIdentifier:front]
                                returnID:kAutoGenerateReturnID
                           transactionID:kAnyTransactionID];
            [nothing sendEventWithOptions:NSAppleEventSendNoReply | NSAppleEventSendNeverInteract
                                  timeout:0
                                    error:nil];
        });
    }
}

- (void)handleExternalPointerDownAt:(NSPoint)loc now:(CFTimeInterval)now clickCount:(NSInteger)clickCount {
    if ([self.delegate focusMonitor:self pointIsInsideKeyboard:loc]) return;
    // 键盘区域外点击可能切换输入框或重定位光标/选区，立即失效历史 QuickType 词缓冲
    [self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self];

    const BOOL isDoubleTap = (clickCount >= 2) ||
                             ((now - _lastTapSec) <= kDoubleTapMaxGapSec &&
                              std::hypot(loc.x - _lastTapPt.x, loc.y - _lastTapPt.y) <= kDoubleTapMaxDistPt);
    _lastTapSec = now;
    _lastTapPt = loc;

    if (isDoubleTap) {
        // 已聚焦文本框双击重唤起：解除手动收起抑制
        _manuallyDismissed = NO;
        _suppressedElementHash = 0;
        [self probeFocusedElementAsyncForceReopen:YES];
    }
}

- (void)handleExternalPointerUpAt:(NSPoint)loc {
    if ([self.delegate focusMonitor:self pointIsInsideKeyboard:loc]) return;
    const CFTimeInterval tapSec = CACurrentMediaTime();
    _lastExternalTapUpSec = tapSec;
    if (!AXIsProcessTrusted() && [self.delegate focusMonitorCanAutoDismissOnExternalTap:self]) {
        __weak __typeof__(self) weakSelf = self;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(120 * NSEC_PER_MSEC)),
                       dispatch_get_main_queue(), ^{
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong || !strong->_started) return;
            if (strong->_lastExternalTapUpSec != tapSec) return;
            if (strong->_lastImkActivateSec >= tapSec) return;
            if ([strong syncSecureEventInputForceReopen:NO]) return;
            if (![strong.delegate focusMonitorCanAutoDismissOnExternalTap:strong]) return;
            strong->_imkEditable = NO;
            [strong scheduleBlankHideDebounce];
        });
    }
    [self probeFocusedElementAsyncForceReopen:NO];
}

- (void)cancelHideDebounce {
    if (_hideDebounceBlock) {
        dispatch_block_cancel(_hideDebounceBlock);
        _hideDebounceBlock = nil;
    }
}

- (void)scheduleBlankHideDebounce {
    [self cancelHideDebounce];
    __weak __typeof__(self) weakSelf = self;
    _hideDebounceBlock = dispatch_block_create(static_cast<dispatch_block_flags_t>(0), ^{
        __strong __typeof__(weakSelf) strong = weakSelf;
        if (!strong) return;
        if ([strong syncSecureEventInputForceReopen:YES]) {
            return;
        }
        if (!strong->_imkEditable && !strong->_axEditable) {
            [strong.delegate focusMonitor:strong
                        didUpdateEditable:NO
                                  context:strong->_currentContext
                             focusedFrame:NSZeroRect
                              forceReopen:NO];
        }
    });
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, kBlankTapHideDebounceMs * NSEC_PER_MSEC),
                   dispatch_get_main_queue(), _hideDebounceBlock);
}

#pragma mark - 后台串行 axQueue 焦点与 6 上下文分类（0.04s 超时，零主线程阻塞）

- (void)probeFocusedElementAsyncForceReopen:(BOOL)forceReopen {
    NSString *frontBundleID = NSWorkspace.sharedWorkspace.frontmostApplication.bundleIdentifier ?: @"";
    const BOOL zhActive = [self.delegate focusMonitorIsChineseInputActive:self];
    // 统一密码态入口（P2-04）：无论是否拥有 AX 权限，首次检测到 SecureEventInput 均立即同步通知键盘
    const BOOL secureNow = [self syncSecureEventInputForceReopen:forceReopen];

    if (!AXIsProcessTrusted()) {
        // 无辅助功能权限时降级依靠 IMK + SecureEventInput + 前台应用类型，绝不弹窗扰民
        const InputContextKind fallbackCtx = secureNow
            ? InputContextKind::Password
            : (isTerminalBundleID(frontBundleID) ? InputContextKind::Terminal
                                                 : (zhActive ? InputContextKind::CJK : InputContextKind::Normal));
        _currentContext = fallbackCtx;
        if (!secureNow && _imkEditable) {
            [self.delegate focusMonitor:self
                      didUpdateEditable:YES
                                context:fallbackCtx
                           focusedFrame:_lastFocusedFrameInScreen
                            forceReopen:forceReopen];
        } else if (!secureNow && !_imkEditable) {
            [self scheduleBlankHideDebounce];
        }
        return;
    }

    __weak __typeof__(self) weakSelf = self;
    dispatch_async(_axQueue, ^{
        AxSnapshot snap;
        AXUIElementRef sysWide = AXUIElementCreateSystemWide();
        if (sysWide) {
            AXUIElementSetMessagingTimeout(sysWide, kAxMessagingTimeoutSec);
            CFTypeRef focusedRef = NULL;
            const AXError err = AXUIElementCopyAttributeValue(sysWide, kAXFocusedUIElementAttribute, &focusedRef);
            if (err == kAXErrorSuccess && focusedRef && CFGetTypeID(focusedRef) == AXUIElementGetTypeID()) {
                AXUIElementRef elem = (AXUIElementRef)focusedRef;
                AXUIElementSetMessagingTimeout(elem, kAxMessagingTimeoutSec);

                NSString *role = copyAxStringAttr(elem, kAXRoleAttribute);
                NSString *subrole = copyAxStringAttr(elem, kAXSubroleAttribute);
                NSString *title = copyAxStringAttr(elem, kAXTitleAttribute);
                NSString *desc = copyAxStringAttr(elem, kAXDescriptionAttribute);
                NSString *placeholder = copyAxStringAttr(elem, CFSTR("AXPlaceholderValue"));
                const BOOL axEditableAttr = copyAxBoolAttr(elem, CFSTR("AXEditable"));

                snap.ok = YES;
                snap.editable = opd2404_osk_is_text_input_role(
                    role.UTF8String, subrole.UTF8String, axEditableAttr ? true : false) ? YES : NO;
                snap.context = classifyContext(role, subrole, title, desc, placeholder,
                                               frontBundleID, secureNow, zhActive);
                snap.topLeftFrame = copyAxFrameTopLeft(elem);
                snap.elementHash = (NSUInteger)CFHash(elem);
            }
            if (focusedRef) CFRelease(focusedRef);
            CFRelease(sysWide);
        }

        dispatch_async(dispatch_get_main_queue(), ^{
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong || !strong->_started) return;
            [strong applyAxSnapshot:snap forceReopen:forceReopen];
        });
    });
}

- (void)applyAxSnapshot:(const AxSnapshot &)snap forceReopen:(BOOL)forceReopen {
    if (!snap.ok) {
        // AX 查询临时超时保持现状，不误判为失焦
        return;
    }

    _axEditable = snap.editable;
    _currentContext = _secureActive ? InputContextKind::Password : snap.context;
    const NSRect appKitRect = convertTopLeftToAppKitScreen(snap.topLeftFrame);
    if (!NSEqualRects(appKitRect, NSZeroRect)) {
        _lastFocusedFrameInScreen = appKitRect;
    }

    const BOOL focusElementChanged = (snap.elementHash != 0 && snap.elementHash != _lastElementHash);
    if (focusElementChanged) {
        _lastElementHash = snap.elementHash;
        [self.delegate focusMonitorDidDetectCursorOrFocusInvalidation:self];
        if (snap.elementHash != _suppressedElementHash) {
            _manuallyDismissed = NO;
        }
    }

    const BOOL wantVisible = (_imkEditable || _axEditable || _secureActive);
    if (wantVisible) {
        [self cancelHideDebounce];
        if (!_manuallyDismissed || forceReopen) {
            [self.delegate focusMonitor:self
                      didUpdateEditable:YES
                                context:_currentContext
                           focusedFrame:_lastFocusedFrameInScreen
                            forceReopen:forceReopen];
        }
    } else {
        // 点击屏幕空白 160 ms 防抖收起
        [self scheduleBlankHideDebounce];
    }
}

@end
