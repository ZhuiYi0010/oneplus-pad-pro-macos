// SPDX-License-Identifier: BSD-2-Clause-Patent
// 焦点与上下文感知监视器：IMK 零 TCC 唤起 + 后台串行 axQueue（0.04s 超时，绝不阻塞主线程）
// 精准识别 6 大输入框上下文、输入框屏幕矩形、SecureEventInput 密码保护、160 ms 空白防抖收起与双击重唤起。
#pragma once

#import <AppKit/AppKit.h>
#include "../engine/PadKbdGeometry.h"
#include "../engine/PadKbdLayout.h"

NS_ASSUME_NONNULL_BEGIN

@class PadFocusMonitor;

@protocol PadFocusMonitorDelegate <NSObject>
- (BOOL)focusMonitor:(PadFocusMonitor *)monitor pointIsInsideKeyboard:(NSPoint)screenPoint;
- (BOOL)focusMonitorIsChineseInputActive:(PadFocusMonitor *)monitor;
- (BOOL)focusMonitorIsKeyboardVisible:(PadFocusMonitor *)monitor;
- (BOOL)focusMonitorCanAutoDismissOnExternalTap:(PadFocusMonitor *)monitor;
- (void)focusMonitorDidDetectCursorOrFocusInvalidation:(PadFocusMonitor *)monitor;
- (void)focusMonitor:(PadFocusMonitor *)monitor
    didUpdateEditable:(BOOL)editable
              context:(pad::osk::InputContextKind)context
         focusedFrame:(NSRect)focusedFrameInScreen
          forceReopen:(BOOL)forceReopen;
@end

@interface PadFocusMonitor : NSObject

@property (nonatomic, weak, nullable) id<PadFocusMonitorDelegate> delegate;
@property (nonatomic, readonly) BOOL isSecureInputActive;
@property (nonatomic, readonly) pad::osk::InputContextKind currentContext;
@property (nonatomic, readonly) NSRect lastFocusedFrameInScreen;

- (void)start;
- (void)stop;

// 来自 IMKInputController（零 TCC 原生回调）
- (void)notifyIMKActivatedTakesText:(BOOL)takesText caretRect:(NSRect)caretRect;
- (void)notifyIMKDeactivated;
- (void)notifyManualDismiss;
- (void)refreshContextAsync;

@end

NS_ASSUME_NONNULL_END
