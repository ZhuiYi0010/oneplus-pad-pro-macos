// SPDX-License-Identifier: BSD-2-Clause-Patent
// 多点直触键面视图：静态 CGImage 图集 + CALayer contentsRect 零重绘切片 + 68ms 高亮池 +
// 双指捏合形变检测 + 悬浮迷你底部三圆点 Grabber 拖拽 + 空格 2D 光标触控板态（100% 原生 SF Symbols，零 Emoji）。
#pragma once

#import <AppKit/AppKit.h>
#include <string>
#include <vector>

#include "../engine/PadKbdEngine.h"
#include "../engine/PadKbdGeometry.h"
#include "../engine/PadKbdLayout.h"

NS_ASSUME_NONNULL_BEGIN

@class PadMultiTouchView;

@protocol PadMultiTouchViewDelegate <NSObject>
- (void)multiTouchView:(PadMultiTouchView *)view didEmitEngineActions:(const std::vector<pad::osk::EngineAction> &)actions;
- (void)multiTouchView:(PadMultiTouchView *)view didUpdateTypedBuffer:(const std::string &)buffer;
- (void)multiTouchView:(PadMultiTouchView *)view didRequestCalloutText:(nullable NSString *)text isFlick:(BOOL)isFlick anchorInScreen:(NSRect)anchorRect;
- (void)multiTouchView:(PadMultiTouchView *)view didRequestModeMenuAtScreenRect:(NSRect)anchorRect;
- (void)multiTouchView:(PadMultiTouchView *)view didDragFloatingDelta:(NSPoint)deltaScreen ended:(BOOL)ended cancelled:(BOOL)cancelled;
- (void)multiTouchView:(PadMultiTouchView *)view didPinchScale:(CGFloat)scale ended:(BOOL)ended cancelled:(BOOL)cancelled;
- (void)multiTouchViewDidRequestGlobeCycle:(PadMultiTouchView *)view;
- (void)multiTouchViewDidRequestDismiss:(PadMultiTouchView *)view;
- (void)multiTouchViewDidCancelActiveModifiers:(PadMultiTouchView *)view;
@end

@interface PadMultiTouchView : NSView

@property (nonatomic, weak, nullable) id<PadMultiTouchViewDelegate> delegate;
@property (nonatomic, assign) BOOL isDarkAppearance;
@property (nonatomic, assign) BOOL isChineseActive;
@property (nonatomic, assign) BOOL capsLockOn;
@property (nonatomic, assign) pad::osk::PresentationMode presentationMode;
@property (nonatomic, assign) pad::osk::LandscapeStyle landscapeStyle;
@property (nonatomic, assign) pad::osk::InputContextKind contextKind;

- (const pad::osk::KeyStrokeEngine &)engine;
- (pad::osk::KeyStrokeEngine &)mutableEngine;
- (const std::vector<pad::osk::KeyCell> &)currentCells;

- (void)rebuildKeyplane;
- (void)resetAllTouches;
- (void)replaceTrailingWordInEngine:(NSString *)word;
- (void)clearEngineBuffer;

@end

NS_ASSUME_NONNULL_END
