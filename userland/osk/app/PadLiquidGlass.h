// SPDX-License-Identifier: BSD-2-Clause-Patent
// Liquid Glass 非激活悬浮面板、原生 NSGlassEffectView 探测材质视图、SF Symbols 渲染工具、
// 按键放大气泡面板、长按变体选择条与三形态切换菜单（100% 原生 SF Symbols，零 Emoji）。
#pragma once

#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#include <vector>

#include "../engine/PadKbdGeometry.h"
#include "../engine/PadKbdLayout.h"

NS_ASSUME_NONNULL_BEGIN

// 统一 SF Symbols 渲染助手（带缓存与层级着色，严禁使用 Emoji）
NSImage * _Nullable PadRenderSFSymbol(NSString *symbolName,
                                      CGFloat pointSize,
                                      NSFontWeight weight,
                                      NSColor *tintColor);

NSColor *PadColorFromRGBA(const pad::osk::RGBA &rgba);
CGColorRef PadCreateCGColorFromRGBA(const pad::osk::RGBA &rgba) CF_RETURNS_RETAINED;

// 严格非激活悬浮面板：绝不抢占目标应用焦点，支持登录/安全弹窗之上显示
@interface PadNonActivatingPanel : NSPanel
@end

// Liquid Glass 背景材质视图：优先探测 macOS 27 原生 NSGlassEffectView，并将内容统一嵌入其 contentView；
// 不可用时回退 HUD NSVisualEffectView + 透射率补偿洗色层 + 0.5pt 高光描边
@interface PadLiquidGlassBackdropView : NSView
@property (nonatomic, readonly) BOOL usingNativeGlassEffectView;
@property (nonatomic, readonly) NSView *contentContainer;
- (void)addContentSubview:(NSView *)subview;
- (void)configureDark:(BOOL)isDark
             floating:(BOOL)isFloating
         cornerRadius:(CGFloat)cornerRadius;
@end

// 预热透明点击穿透按键放大气泡面板（复用单个 GPU CALayer + CGImage 缓存）
@interface PadKeyCalloutPanel : NSObject
- (void)showText:(NSString *)text
         isFlick:(BOOL)isFlick
          isDark:(BOOL)isDark
  anchorInScreen:(NSRect)anchorRect;
- (void)hide;
@end

// 无焦点长按变体选择条面板
@interface PadVariantsPopoverPanel : NSObject
- (void)showVariants:(const std::vector<pad::osk::KeyVariant> &)variants
       selectedIndex:(NSInteger)selectedIndex
              isDark:(BOOL)isDark
      anchorInScreen:(NSRect)anchorRect;
- (void)updateSelectedIndex:(NSInteger)selectedIndex;
- (void)hide;
@end

// 长按收起键弹出的三形态切换菜单（横屏停靠 / 悬浮迷你 / 舒适·Pro 布局 / 收起）
@interface PadModeMenuPanel : NSObject
@property (nonatomic, copy, nullable) void (^onChoosePresentation)(pad::osk::PresentationMode mode);
@property (nonatomic, copy, nullable) void (^onToggleLandscapeStyle)(void);
@property (nonatomic, copy, nullable) void (^onDismissKeyboard)(void);
@property (nonatomic, readonly) BOOL isVisible;

- (void)showForMode:(pad::osk::PresentationMode)mode
     landscapeStyle:(pad::osk::LandscapeStyle)style
             isDark:(BOOL)isDark
     anchorInScreen:(NSRect)anchorRect;
- (void)hide;
@end

NS_ASSUME_NONNULL_END
