/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * CaihongStatus 360pt Bento 毛玻璃状态栏控制面板（纯 Objective-C AppKit，零 Swift / 零 QuartzCore）。
 * 对标 ErhaiStatus 视觉体验并深度融合一加平板 Pro（OPD2404）独有硬件控制、SUPERVOOC 闪充遥测、
 * 接收预览版更新 (Beta) 开关、GitHub OTA 实时进度条、全部硬件参数折叠抽屉及多系统切换。
 */
#ifndef OPD2404_CAIHONG_STATUS_POPOVER_H
#define OPD2404_CAIHONG_STATUS_POPOVER_H

#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#include <math.h>
#include <stdio.h>

#include "CaihongMetrics.h"
#include "CompanionPolicy.h"

static const CGFloat kCaihongPopoverWidth = 360.0;
static const CGFloat kCaihongOuterPad = 12.0;
static const CGFloat kCaihongCardGap = 8.0;
static const CGFloat kCaihongCardRadius = 12.0;

typedef struct {
    BOOL keepAwake;
    BOOL autoRotateUnlocked;
    BOOL oskFocusMode;
    BOOL oskVisible;
    BOOL bootStatusKnown;
    BOOL reverseMouse;
    BOOL reverseTrackpad;
    BOOL allowPrerelease;
    BOOL checkingUpdate;
    BOOL updatingOnline;
    int otaPercent;
    int otaRunState; /* 0=idle, 1=running, 2=done, 3=error, 4=cancelled */
    PadUpdateState updateState;
    BOOL expandDetails;
    double refreshIntervalSec;
    CaihongBarDisplayPrefs barPrefs;
} CaihongPanelControlState;

@protocol CaihongStatusPopoverDelegate <NSObject>
- (void)popoverRequestRefreshNow;
- (void)popoverRequestShowClassicMenuFromView:(NSView *)anchorView;
- (void)popoverToggleKeepAwake;
- (void)popoverToggleAutoRotate;
- (void)popoverToggleOsk;
- (void)popoverToggleOskFocusMode;
- (void)popoverToggleMacKeys;
- (void)popoverToggleReverseMouse;
- (void)popoverToggleReverseTrackpad;
- (void)popoverSetTorchPercent:(int)percent;
- (void)popoverSetNightShiftKelvin:(int)kelvin;
- (void)popoverSetChargeLimitPercent:(int)percent;
- (void)popoverSetPanelAutoMinHz:(int)hz;
- (void)popoverSetPanelHz:(int)hz;
- (void)popoverToggleBetaChannel;
- (void)popoverCheckUpdatesNow;
- (void)popoverOnlineUpgradeNow;
- (void)popoverShowUpdateWindow;
- (void)popoverExportDiagnostics;
- (void)popoverRestartToTarget:(NSString *)target;
- (void)popoverClearNextBootTarget;
- (void)popoverRequestShutdown;
- (void)popoverSetExpandDetails:(BOOL)expanded;
- (void)popoverUpdateBarPrefs:(CaihongBarDisplayPrefs)prefs refreshSec:(double)refreshSec;
@end

/* ============================================================================
 * 公共基础视图组件（全部基于 NSBezierPath 自绘，零 QuartzCore 依赖）
 * ============================================================================ */

@interface CaihongFlippedView : NSView
@end

@implementation CaihongFlippedView
- (BOOL)isFlipped { return YES; }
@end

static inline BOOL CaihongIsDarkAppearance(NSAppearance *appearance) {
    NSAppearance *a = appearance ?: [NSAppearance currentDrawingAppearance];
    NSAppearanceName best = [a bestMatchFromAppearancesWithNames:@[
        NSAppearanceNameAqua, NSAppearanceNameDarkAqua,
        NSAppearanceNameVibrantLight, NSAppearanceNameVibrantDark
    ]];
    return [best isEqualToString:NSAppearanceNameDarkAqua] ||
           [best isEqualToString:NSAppearanceNameVibrantDark];
}

static inline NSColor *CaihongCardFillColor(NSAppearance *appearance) {
    return CaihongIsDarkAppearance(appearance)
        ? [NSColor colorWithCalibratedWhite:1.0 alpha:0.075]
        : [NSColor colorWithCalibratedWhite:1.0 alpha:0.62];
}

static inline NSColor *CaihongCardBorderColor(NSAppearance *appearance) {
    return CaihongIsDarkAppearance(appearance)
        ? [NSColor colorWithCalibratedWhite:1.0 alpha:0.12]
        : [NSColor colorWithCalibratedWhite:0.0 alpha:0.08];
}

static inline NSColor *CaihongColorForTempLevel(PadTempLevel level) {
    switch (level) {
        case PAD_TEMP_LEVEL_CRITICAL: return [NSColor systemRedColor];
        case PAD_TEMP_LEVEL_HOT:      return [NSColor systemRedColor];
        case PAD_TEMP_LEVEL_WARM:     return [NSColor systemOrangeColor];
        case PAD_TEMP_LEVEL_NORMAL:
        default:                      return [NSColor systemGreenColor];
    }
}

static inline NSColor *CaihongColorForMemPressure(int level) {
    if (level == PAD_MEM_PRESSURE_CRITICAL) return [NSColor systemRedColor];
    if (level == PAD_MEM_PRESSURE_WARN) return [NSColor systemOrangeColor];
    return [NSColor systemGreenColor];
}

static inline NSImage *CaihongSymbol(NSString *name, CGFloat pt, NSFontWeight weight) {
    NSImage *img = [NSImage imageWithSystemSymbolName:name accessibilityDescription:nil];
    if (!img) return nil;
    NSImageSymbolConfiguration *cfg = [NSImageSymbolConfiguration configurationWithPointSize:pt weight:weight];
    return [img imageWithSymbolConfiguration:cfg] ?: img;
}

static inline NSTextField *CaihongMakeLabel(NSString *text, NSFont *font, NSColor *color, NSTextAlignment align) {
    NSTextField *lbl = [[NSTextField alloc] initWithFrame:NSZeroRect];
    lbl.stringValue = text ?: @"";
    lbl.font = font;
    lbl.textColor = color ?: [NSColor labelColor];
    lbl.alignment = align;
    lbl.bordered = NO;
    lbl.bezeled = NO;
    lbl.drawsBackground = NO;
    lbl.editable = NO;
    lbl.selectable = NO;
    lbl.lineBreakMode = NSLineBreakByTruncatingTail;
    return lbl;
}

/* Bento 卡片容器：12pt 圆角毛玻璃内层卡片 + 0.5pt 细描边 */
@interface CaihongBentoCardView : NSView
@property (nonatomic, strong) NSColor *customFillColor;
@end

@implementation CaihongBentoCardView
- (BOOL)isFlipped { return YES; }
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSRect bounds = NSInsetRect(self.bounds, 0.5, 0.5);
    NSBezierPath *path = [NSBezierPath bezierPathWithRoundedRect:bounds
                                                         xRadius:kCaihongCardRadius
                                                         yRadius:kCaihongCardRadius];
    NSColor *fill = self.customFillColor ?: CaihongCardFillColor(self.effectiveAppearance);
    [fill setFill];
    [path fill];

    [CaihongCardBorderColor(self.effectiveAppearance) setStroke];
    path.lineWidth = 0.5;
    [path stroke];
}
@end

/* 顶栏 34×34 平板圆角徽章 */
@interface CaihongSquircleIconView : NSView
@property (nonatomic, copy) NSString *symbolName;
@end

@implementation CaihongSquircleIconView
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSBezierPath *bg = [NSBezierPath bezierPathWithRoundedRect:self.bounds xRadius:9.0 yRadius:9.0];
    [[[NSColor controlAccentColor] colorWithAlphaComponent:0.16] setFill];
    [bg fill];

    NSImage *sym = CaihongSymbol(self.symbolName ?: @"ipad.landscape", 16.0, NSFontWeightSemibold);
    if (sym) {
        NSImage *tinted = [sym copy];
        tinted.template = NO;
        [tinted lockFocus];
        [[NSColor controlAccentColor] set];
        NSRectFillUsingOperation(NSMakeRect(0, 0, tinted.size.width, tinted.size.height), NSCompositingOperationSourceAtop);
        [tinted unlockFocus];
        CGFloat w = fmin(tinted.size.width, 22.0);
        CGFloat h = fmin(tinted.size.height, 22.0);
        [tinted drawInRect:NSMakeRect((self.bounds.size.width - w) * 0.5,
                                      (self.bounds.size.height - h) * 0.5,
                                      w, h)
                  fromRect:NSZeroRect
                 operation:NSCompositingOperationSourceOver
                  fraction:1.0];
    }
}
@end

/* 保留 AppKit 对翻转坐标、滚动裁剪、拖出取消和键盘操作的原生处理。
 * 首次点击直接交给按钮，跟踪结束前保持同一个控件和 target。 */
@interface CaihongControlButton : NSButton
@end

@implementation CaihongControlButton
- (instancetype)initWithFrame:(NSRect)frame {
    self = [super initWithFrame:frame];
    if (self) {
        [self setButtonType:NSButtonTypeMomentaryPushIn];
        [self sendActionOn:NSEventMaskLeftMouseUp];
    }
    return self;
}
- (BOOL)acceptsFirstMouse:(NSEvent *)event {
    (void)event;
    return self.enabled;
}
@end

static inline BOOL CaihongInteractionInProgress(void) {
    return [NSEvent pressedMouseButtons] != 0 || NSApp.modalWindow != nil ||
           [[NSRunLoop mainRunLoop].currentMode isEqualToString:NSEventTrackingRunLoopMode];
}

/* 顶栏圆形功能按钮（支持更新提示红点） */
@interface CaihongCircleIconButton : CaihongControlButton
@property (nonatomic, copy) NSString *symbolName;
@property (nonatomic, assign) BOOL showBadgeDot;
@property (nonatomic, assign) BOOL activeTint;
@end

@implementation CaihongCircleIconButton
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSRect b = NSInsetRect(self.bounds, 1.0, 1.0);
    NSBezierPath *circle = [NSBezierPath bezierPathWithOvalInRect:b];
    if (self.activeTint) {
        [[[NSColor controlAccentColor] colorWithAlphaComponent:0.20] setFill];
    } else if (self.isHighlighted) {
        [[[NSColor labelColor] colorWithAlphaComponent:0.14] setFill];
    } else {
        [[[NSColor labelColor] colorWithAlphaComponent:0.06] setFill];
    }
    [circle fill];

    NSImage *sym = CaihongSymbol(self.symbolName ?: @"ellipsis", 12.5, NSFontWeightMedium);
    if (sym) {
        NSColor *tint = self.activeTint ? [NSColor controlAccentColor] : [NSColor labelColor];
        NSImage *tinted = [sym copy];
        tinted.template = NO;
        [tinted lockFocus];
        [tint set];
        NSRectFillUsingOperation(NSMakeRect(0, 0, tinted.size.width, tinted.size.height), NSCompositingOperationSourceAtop);
        [tinted unlockFocus];
        CGFloat w = fmin(tinted.size.width, 15.0);
        CGFloat h = fmin(tinted.size.height, 15.0);
        [tinted drawInRect:NSMakeRect((self.bounds.size.width - w) * 0.5,
                                      (self.bounds.size.height - h) * 0.5,
                                      w, h)
                  fromRect:NSZeroRect
                 operation:NSCompositingOperationSourceOver
                  fraction:1.0];
    }

    if (self.showBadgeDot) {
        [[NSColor systemRedColor] setFill];
        NSBezierPath *dot = [NSBezierPath bezierPathWithOvalInRect:
            NSMakeRect(self.bounds.size.width - 7.5, self.bounds.size.height - 7.5, 6.0, 6.0)];
        [dot fill];
    }
}
@end

/* 胶囊徽章（支持 SUPERVOOC 闪充专属高亮、快充、普通与点击按钮模式） */
typedef NS_ENUM(NSInteger, CaihongPillStyle) {
    CaihongPillNeutral = 0,
    CaihongPillAccentSubtle = 1,
    CaihongPillAccentSolid = 2,
    CaihongPillSupervooc = 3,
    CaihongPillFastCharge = 4,
    CaihongPillWarning = 5
};

@interface CaihongPillButton : CaihongControlButton
@property (nonatomic, assign) CaihongPillStyle pillStyle;
@property (nonatomic, copy) NSString *pillText;
@end

@implementation CaihongPillButton
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSRect b = NSInsetRect(self.bounds, 0.5, 0.5);
    NSBezierPath *pill = [NSBezierPath bezierPathWithRoundedRect:b xRadius:b.size.height * 0.5 yRadius:b.size.height * 0.5];

    NSColor *bg = nil;
    NSColor *fg = nil;
    switch (self.pillStyle) {
        case CaihongPillAccentSolid:
            bg = [NSColor controlAccentColor];
            fg = [NSColor whiteColor];
            break;
        case CaihongPillSupervooc:
            bg = [NSColor systemTealColor];
            fg = [NSColor whiteColor];
            break;
        case CaihongPillFastCharge:
            bg = [[NSColor systemGreenColor] colorWithAlphaComponent:0.20];
            fg = [NSColor systemGreenColor];
            break;
        case CaihongPillWarning:
            bg = [[NSColor systemOrangeColor] colorWithAlphaComponent:0.20];
            fg = [NSColor systemOrangeColor];
            break;
        case CaihongPillAccentSubtle:
            bg = [[NSColor controlAccentColor] colorWithAlphaComponent:0.15];
            fg = [NSColor controlAccentColor];
            break;
        case CaihongPillNeutral:
        default:
            bg = [[NSColor labelColor] colorWithAlphaComponent:0.08];
            fg = [NSColor secondaryLabelColor];
            break;
    }
    if (self.isHighlighted) {
        bg = [bg blendedColorWithFraction:0.18 ofColor:[NSColor blackColor]] ?: bg;
    }
    [bg setFill];
    [pill fill];

    NSDictionary *attrs = @{
        NSFontAttributeName: [NSFont monospacedDigitSystemFontOfSize:10.5 weight:NSFontWeightSemibold],
        NSForegroundColorAttributeName: fg
    };
    NSString *t = self.pillText ?: @"";
    NSSize sz = [t sizeWithAttributes:attrs];
    [t drawAtPoint:NSMakePoint(floor((self.bounds.size.width - sz.width) * 0.5),
                               floor((self.bounds.size.height - sz.height) * 0.5))
        withAttributes:attrs];
}
@end

/* 28 点平滑面积折线图（支持双曲线叠加用于实时网速下行/上行） */
@interface CaihongSparklineView : NSView
@property (nonatomic, strong) NSColor *primaryColor;
@property (nonatomic, strong) NSColor *secondaryColor;
@property (nonatomic, assign) double maxFloor;
- (void)setPrimaryValues:(const double *)vals count:(unsigned)count;
- (void)setSecondaryValues:(const double *)vals count:(unsigned)count;
@end

@implementation CaihongSparklineView {
    double _pVals[OPD2404_SPARKLINE_CAP];
    unsigned _pCount;
    double _sVals[OPD2404_SPARKLINE_CAP];
    unsigned _sCount;
}

- (instancetype)initWithFrame:(NSRect)frameRect {
    self = [super initWithFrame:frameRect];
    if (self) {
        _primaryColor = [NSColor systemBlueColor];
        _secondaryColor = [NSColor systemGreenColor];
        _maxFloor = 100.0;
    }
    return self;
}

- (void)setPrimaryValues:(const double *)vals count:(unsigned)count {
    unsigned n = count > OPD2404_SPARKLINE_CAP ? OPD2404_SPARKLINE_CAP : count;
    if (vals && n > 0u) memcpy(_pVals, vals, n * sizeof(double));
    _pCount = n;
    [self setNeedsDisplay:YES];
}

- (void)setSecondaryValues:(const double *)vals count:(unsigned)count {
    unsigned n = count > OPD2404_SPARKLINE_CAP ? OPD2404_SPARKLINE_CAP : count;
    if (vals && n > 0u) memcpy(_sVals, vals, n * sizeof(double));
    _sCount = n;
    [self setNeedsDisplay:YES];
}

- (void)drawSeries:(const double *)vals count:(unsigned)count peak:(double)peak color:(NSColor *)color fillArea:(BOOL)fillArea {
    if (count < 2u || peak <= 0.0) return;
    CGFloat w = self.bounds.size.width;
    CGFloat h = self.bounds.size.height - 4.0;
    if (w <= 4.0 || h <= 4.0) return;

    NSBezierPath *line = [NSBezierPath bezierPath];
    line.lineWidth = 1.5;
    line.lineJoinStyle = NSLineJoinStyleRound;
    line.lineCapStyle = NSLineCapStyleRound;

    CGFloat stepX = w / (CGFloat)(OPD2404_SPARKLINE_CAP - 1u);
    CGFloat startX = w - stepX * (CGFloat)(count - 1u);
    NSPoint lastPt = NSZeroPoint;

    for (unsigned i = 0u; i < count; ++i) {
        double ratio = vals[i] / peak;
        if (ratio < 0.0) ratio = 0.0;
        if (ratio > 1.0) ratio = 1.0;
        NSPoint pt = NSMakePoint(startX + stepX * (CGFloat)i, 2.0 + (CGFloat)ratio * h);
        if (i == 0u) {
            [line moveToPoint:pt];
        } else {
            NSPoint mid = NSMakePoint((lastPt.x + pt.x) * 0.5, (lastPt.y + pt.y) * 0.5);
            [line curveToPoint:pt controlPoint1:NSMakePoint(mid.x, lastPt.y) controlPoint2:NSMakePoint(mid.x, pt.y)];
        }
        lastPt = pt;
    }

    if (fillArea) {
        NSBezierPath *area = [line copy];
        [area lineToPoint:NSMakePoint(lastPt.x, 1.0)];
        [area lineToPoint:NSMakePoint(startX, 1.0)];
        [area closePath];
        NSGradient *grad = [[NSGradient alloc]
            initWithStartingColor:[color colorWithAlphaComponent:0.26]
                      endingColor:[color colorWithAlphaComponent:0.02]];
        [grad drawInBezierPath:area angle:-90.0];
    }

    [color setStroke];
    [line stroke];

    [color setFill];
    NSBezierPath *dot = [NSBezierPath bezierPathWithOvalInRect:
        NSMakeRect(lastPt.x - 2.2, lastPt.y - 2.2, 4.4, 4.4)];
    [dot fill];
}

- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    /* 柔和底线网格 */
    [[[NSColor separatorColor] colorWithAlphaComponent:0.35] setStroke];
    NSBezierPath *base = [NSBezierPath bezierPath];
    base.lineWidth = 0.5;
    [base moveToPoint:NSMakePoint(0.0, 1.0)];
    [base lineToPoint:NSMakePoint(self.bounds.size.width, 1.0)];
    [base stroke];

    double peak = opd2404_sparkline_peak(_pVals, _pCount, _maxFloor);
    if (_sCount > 0u) {
        double sp = opd2404_sparkline_peak(_sVals, _sCount, _maxFloor);
        if (sp > peak) peak = sp;
    }
    if (_sCount >= 2u) {
        [self drawSeries:_sVals count:_sCount peak:peak color:self.secondaryColor fillArea:NO];
    }
    if (_pCount >= 2u) {
        [self drawSeries:_pVals count:_pCount peak:peak color:self.primaryColor fillArea:YES];
    }
}
@end

/* 双层胶囊进度条（用于内存实占+压缩、电池电量、OTA 实时升级进度） */
@interface CaihongCapsuleBarView : NSView
@property (nonatomic, assign) double primaryFraction;
@property (nonatomic, assign) double secondaryFraction;
@property (nonatomic, strong) NSColor *primaryColor;
@property (nonatomic, strong) NSColor *secondaryColor;
@end

@implementation CaihongCapsuleBarView
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSRect b = self.bounds;
    CGFloat r = b.size.height * 0.5;
    NSBezierPath *track = [NSBezierPath bezierPathWithRoundedRect:b xRadius:r yRadius:r];
    [[[NSColor labelColor] colorWithAlphaComponent:0.10] setFill];
    [track fill];

    double p = fmax(0.0, fmin(1.0, self.primaryFraction));
    double s = fmax(0.0, fmin(1.0 - p, self.secondaryFraction));
    double total = p + s;

    if (total > 0.005) {
        CGFloat totW = fmax(b.size.height, b.size.width * (CGFloat)total);
        NSBezierPath *secPath = [NSBezierPath bezierPathWithRoundedRect:NSMakeRect(0.0, 0.0, totW, b.size.height)
                                                                xRadius:r yRadius:r];
        [(self.secondaryColor ?: [self.primaryColor colorWithAlphaComponent:0.42]) setFill];
        [secPath fill];
    }
    if (p > 0.005) {
        CGFloat priW = fmax(b.size.height, b.size.width * (CGFloat)p);
        NSBezierPath *priPath = [NSBezierPath bezierPathWithRoundedRect:NSMakeRect(0.0, 0.0, priW, b.size.height)
                                                                xRadius:r yRadius:r];
        [(self.primaryColor ?: [NSColor controlAccentColor]) setFill];
        [priPath fill];
    }
}
@end

/* 控制中心圆形快捷磁贴（38pt 圆形图标 + 底部标签） */
@interface CaihongQuickTileButton : CaihongControlButton
@property (nonatomic, copy) NSString *symbolName;
@property (nonatomic, copy) NSString *tileTitle;
@property (nonatomic, assign) BOOL tileActive;
@property (nonatomic, strong) NSColor *activeColor;
@end

@implementation CaihongQuickTileButton
- (BOOL)isFlipped { return YES; }
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    CGFloat w = self.bounds.size.width;
    CGFloat circleD = 36.0;
    NSRect cRect = NSMakeRect(floor((w - circleD) * 0.5), 2.0, circleD, circleD);
    NSBezierPath *circle = [NSBezierPath bezierPathWithOvalInRect:cRect];

    NSColor *act = self.activeColor ?: [NSColor controlAccentColor];
    NSColor *bg = self.tileActive
        ? act
        : (CaihongIsDarkAppearance(self.effectiveAppearance)
           ? [NSColor colorWithCalibratedWhite:1.0 alpha:0.11]
           : [NSColor colorWithCalibratedWhite:0.0 alpha:0.065]);
    if (self.isHighlighted) {
        bg = [bg blendedColorWithFraction:0.15 ofColor:[NSColor blackColor]] ?: bg;
    }
    if (!self.isEnabled) {
        bg = [bg colorWithAlphaComponent:0.35];
    }
    [bg setFill];
    [circle fill];

    NSImage *sym = CaihongSymbol(self.symbolName ?: @"circle", 15.0, NSFontWeightMedium);
    if (sym) {
        NSColor *iconColor = self.tileActive ? [NSColor whiteColor] : [NSColor labelColor];
        if (!self.isEnabled) iconColor = [NSColor tertiaryLabelColor];
        NSImage *tinted = [sym copy];
        tinted.template = NO;
        [tinted lockFocus];
        [iconColor set];
        NSRectFillUsingOperation(NSMakeRect(0, 0, tinted.size.width, tinted.size.height), NSCompositingOperationSourceAtop);
        [tinted unlockFocus];
        CGFloat sw = fmin(tinted.size.width, 18.0);
        CGFloat sh = fmin(tinted.size.height, 18.0);
        [tinted drawInRect:NSMakeRect(NSMinX(cRect) + (circleD - sw) * 0.5,
                                      NSMinY(cRect) + (circleD - sh) * 0.5,
                                      sw, sh)
                  fromRect:NSZeroRect
                 operation:NSCompositingOperationSourceOver
                  fraction:1.0];
    }

    NSMutableParagraphStyle *ps = [[NSMutableParagraphStyle alloc] init];
    ps.alignment = NSTextAlignmentCenter;
    ps.lineBreakMode = NSLineBreakByTruncatingTail;
    NSDictionary *attrs = @{
        NSFontAttributeName: [NSFont systemFontOfSize:10.0 weight:self.tileActive ? NSFontWeightSemibold : NSFontWeightRegular],
        NSForegroundColorAttributeName: self.isEnabled ? [NSColor labelColor] : [NSColor tertiaryLabelColor],
        NSParagraphStyleAttributeName: ps
    };
    NSString *lbl = self.tileTitle ?: @"";
    [lbl drawInRect:NSMakeRect(0.0, 41.0, w, 14.0) withAttributes:attrs];
}
@end

/* 底部动作胶囊按钮（用于系统切换与维护操作） */
@interface CaihongActionButton : CaihongControlButton
@property (nonatomic, copy) NSString *buttonText;
@property (nonatomic, assign) BOOL destructiveStyle;
@property (nonatomic, assign) BOOL emphasizedStyle;
@end

@implementation CaihongActionButton
- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSRect b = NSInsetRect(self.bounds, 0.5, 0.5);
    NSBezierPath *path = [NSBezierPath bezierPathWithRoundedRect:b xRadius:8.0 yRadius:8.0];
    NSColor *bg = nil;
    NSColor *fg = nil;
    if (self.emphasizedStyle) {
        bg = [NSColor controlAccentColor];
        fg = [NSColor whiteColor];
    } else if (self.destructiveStyle) {
        bg = [[NSColor systemRedColor] colorWithAlphaComponent:0.14];
        fg = [NSColor systemRedColor];
    } else {
        bg = [[NSColor labelColor] colorWithAlphaComponent:0.08];
        fg = [NSColor labelColor];
    }
    if (!self.isEnabled) {
        bg = [bg colorWithAlphaComponent:0.45];
        fg = [NSColor tertiaryLabelColor];
    } else if (self.isHighlighted) {
        bg = [bg blendedColorWithFraction:0.18 ofColor:[NSColor blackColor]] ?: bg;
    }
    [bg setFill];
    [path fill];

    NSDictionary *attrs = @{
        NSFontAttributeName: [NSFont systemFontOfSize:11.0 weight:NSFontWeightMedium],
        NSForegroundColorAttributeName: fg
    };
    NSString *t = self.buttonText ?: @"";
    NSSize sz = [t sizeWithAttributes:attrs];
    [t drawAtPoint:NSMakePoint(floor((self.bounds.size.width - sz.width) * 0.5),
                               floor((self.bounds.size.height - sz.height) * 0.5))
        withAttributes:attrs];
}
@end

/* ============================================================================
 * CaihongStatusPopoverController：主 Bento 面板视图控制器
 * ============================================================================ */

@interface CaihongStatusPopoverController : NSViewController
@property (nonatomic, weak) id<CaihongStatusPopoverDelegate> delegate;
- (void)updateWithSnapshot:(const CaihongTelemetrySnapshot *)snap
              controlState:(CaihongPanelControlState)ctrl
            currentVersion:(NSString *)currentVersion
                checkedTag:(NSString *)checkedTag
                  otaStage:(NSString *)otaStage
             nextBootLabel:(NSString *)nextBootLabel
         hasPendingBootReq:(BOOL)hasPendingBoot;
- (void)setCustomizeMode:(BOOL)customize;
@property (nonatomic, assign) BOOL transitioning;
- (CGFloat)preferredPopoverHeightForScreen:(NSScreen *)screen;
@end

@implementation CaihongStatusPopoverController {
    NSVisualEffectView *_effectView;
    NSScrollView *_scrollView;
    CaihongFlippedView *_contentView;

    /* 状态缓存 */
    CaihongTelemetrySnapshot _snap;
    CaihongPanelControlState _ctrl;
    NSString *_currentVersion;
    NSString *_checkedTag;
    NSString *_otaStage;
    NSString *_nextBootLabel;
    BOOL _hasPendingBoot;
    BOOL _customizeMode;
    BOOL _layoutPending;
    BOOL _customizeRendered;
    CGFloat _lastContentHeight;

    /* 复用的本地化辅助 */
    BOOL _zh;

    /* 自定义设置模式控件引用 */
    NSButton *_chkLiveBar;
    NSButton *_chkBarPower;
    NSButton *_chkBarTemp;
    NSButton *_chkBarCpu;
    NSButton *_chkBarMem;
    NSButton *_chkBarNet;
    NSButton *_chkBarNetDual;
    NSButton *_chkExpandDefault;
    NSSegmentedControl *_segRefresh;
}

- (NSString *)L:(NSString *)zh en:(NSString *)en {
    return _zh ? zh : en;
}

- (void)loadView {
    NSArray<NSString *> *langs = [NSLocale preferredLanguages];
    _zh = (langs.count > 0 && [langs[0] hasPrefix:@"zh"]);
    _lastContentHeight = 560.0;

    _effectView = [[NSVisualEffectView alloc] initWithFrame:NSMakeRect(0.0, 0.0, kCaihongPopoverWidth, 560.0)];
    _effectView.material = NSVisualEffectMaterialPopover;
    _effectView.blendingMode = NSVisualEffectBlendingModeBehindWindow;
    _effectView.state = NSVisualEffectStateActive;
    _effectView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;

    _scrollView = [[NSScrollView alloc] initWithFrame:_effectView.bounds];
    _scrollView.drawsBackground = NO;
    _scrollView.hasVerticalScroller = YES;
    _scrollView.autohidesScrollers = YES;
    _scrollView.borderType = NSNoBorder;
    _scrollView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;

    _contentView = [[CaihongFlippedView alloc] initWithFrame:NSMakeRect(0.0, 0.0, kCaihongPopoverWidth, 560.0)];
    _scrollView.documentView = _contentView;
    [_effectView addSubview:_scrollView];

    self.view = _effectView;
}

- (void)setCustomizeMode:(BOOL)customize {
    _customizeMode = customize;
    _customizeRendered = NO;
}

- (CGFloat)preferredPopoverHeightForScreen:(NSScreen *)screen {
    CGFloat visH = screen ? screen.visibleFrame.size.height : 800.0;
    CGFloat maxH = (CGFloat)opd2404_popover_max_height((double)visH);
    return fmin(fmax(_lastContentHeight, 320.0), maxH);
}

- (void)updateWithSnapshot:(const CaihongTelemetrySnapshot *)snap
              controlState:(CaihongPanelControlState)ctrl
            currentVersion:(NSString *)currentVersion
                checkedTag:(NSString *)checkedTag
                  otaStage:(NSString *)otaStage
             nextBootLabel:(NSString *)nextBootLabel
         hasPendingBootReq:(BOOL)hasPendingBoot {
    if (snap) _snap = *snap;
    _ctrl = ctrl;
    _currentVersion = [currentVersion copy] ?: @"";
    _checkedTag = [checkedTag copy];
    _otaStage = [otaStage copy];
    _nextBootLabel = [nextBootLabel copy] ?: @"macOS";
    _hasPendingBoot = hasPendingBoot;
    /* 首次打开前强制加载文档视图，避免第一帧为空。设置页由原控件保留编辑状态。 */
    if (!self.isViewLoaded) (void)self.view;
    if (!_customizeMode || !_customizeRendered) [self refreshLayoutWhenIdle];
}

- (void)refreshLayoutWhenIdle {
    if (_layoutPending) return;
    if (self.transitioning || (_contentView.window.isVisible && CaihongInteractionInProgress())) {
        _layoutPending = YES;
        __weak typeof(self) weakSelf = self;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 100 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{
            __strong typeof(weakSelf) owner = weakSelf;
            if (!owner) return;
            owner->_layoutPending = NO;
            if (owner->_contentView.window.isVisible) [owner refreshLayoutWhenIdle];
        });
        return;
    }
    [self rebuildLayout];
}

/* 添加折叠详情键值对行到卡片中 */
- (CGFloat)addDetailRows:(NSArray<NSArray<NSString *> *> *)rows toCard:(NSView *)card startY:(CGFloat)y width:(CGFloat)w {
    if (rows.count == 0) return y;
    NSBox *sep = [[NSBox alloc] initWithFrame:NSMakeRect(10.0, y + 3.0, w - 20.0, 1.0)];
    sep.boxType = NSBoxSeparator;
    [card addSubview:sep];
    y += 9.0;

    NSFont *kFont = [NSFont systemFontOfSize:10.5 weight:NSFontWeightRegular];
    NSFont *vFont = [NSFont monospacedDigitSystemFontOfSize:10.5 weight:NSFontWeightMedium];
    for (NSArray<NSString *> *pair in rows) {
        if (pair.count < 2) continue;
        NSString *k = pair[0];
        NSString *v = pair[1];
        if (v.length == 0) continue;
        NSTextField *kl = CaihongMakeLabel(k, kFont, [NSColor secondaryLabelColor], NSTextAlignmentLeft);
        kl.frame = NSMakeRect(10.0, y, (w - 20.0) * 0.42, 15.0);
        [card addSubview:kl];

        NSTextField *vl = CaihongMakeLabel(v, vFont, [NSColor labelColor], NSTextAlignmentRight);
        vl.frame = NSMakeRect(10.0 + (w - 20.0) * 0.42, y, (w - 20.0) * 0.58, 15.0);
        [card addSubview:vl];
        y += 17.0;
    }
    return y + 4.0;
}

- (void)rebuildLayout {
    NSPoint savedOrigin = _scrollView ? _scrollView.contentView.bounds.origin : NSZeroPoint;
    NSArray<NSView *> *oldSubs = [_contentView.subviews copy];
    for (NSView *v in oldSubs) [v removeFromSuperview];

    const CGFloat fullW = kCaihongPopoverWidth - kCaihongOuterPad * 2.0; /* 336 pt */
    const CGFloat halfW = (fullW - kCaihongCardGap) * 0.5;               /* 164 pt */
    CGFloat y = kCaihongOuterPad;

    /* --------------------------------------------------------------------
     * 1. 固定顶栏标题区（一加平板 Pro / 版本胶囊 / 刷新 / 自定义 / 更多 ⋯）
     * -------------------------------------------------------------------- */
    NSView *header = [[CaihongFlippedView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 38.0)];
    CaihongSquircleIconView *badge = [[CaihongSquircleIconView alloc] initWithFrame:NSMakeRect(0.0, 2.0, 34.0, 34.0)];
    badge.symbolName = @"ipad.landscape";
    [header addSubview:badge];

    NSString *titleStr = [self L:@"一加平板 Pro" en:@"OnePlus Pad Pro"];
    NSTextField *titleLbl = CaihongMakeLabel(titleStr, [NSFont systemFontOfSize:13.5 weight:NSFontWeightSemibold],
                                             [NSColor labelColor], NSTextAlignmentLeft);
    [titleLbl sizeToFit];
    titleLbl.frame = NSMakeRect(42.0, 2.0, fmin(titleLbl.frame.size.width + 2.0, 120.0), 17.0);
    [header addSubview:titleLbl];

    BOOL hasUpdate = (_ctrl.updateState == PAD_UPDATE_STATE_AVAILABLE && _checkedTag.length > 0);
    CaihongPillButton *verPill = [[CaihongPillButton alloc] initWithFrame:NSZeroRect];
    verPill.bordered = NO;
    verPill.pillStyle = hasUpdate ? CaihongPillAccentSolid : CaihongPillNeutral;
    verPill.pillText = hasUpdate
        ? [NSString stringWithFormat:@"↑ %@", _checkedTag]
        : [NSString stringWithFormat:@"v%@", _currentVersion.length > 0 ? _currentVersion : @"0.6.65"];
    verPill.target = self;
    verPill.action = hasUpdate ? @selector(onOnlineUpgrade:) : @selector(onCheckUpdates:);
    CGFloat pillW = fmax(52.0, verPill.pillText.length * 6.5 + 14.0);
    verPill.frame = NSMakeRect(NSMaxX(titleLbl.frame) + 6.0, 2.5, fmin(pillW, 92.0), 16.0);
    [header addSubview:verPill];

    NSOperatingSystemVersion osv = [NSProcessInfo processInfo].operatingSystemVersion;
    NSString *subStr = [NSString stringWithFormat:@"macOS %ld.%ld · SM8650",
                        (long)osv.majorVersion, (long)osv.minorVersion];
    NSTextField *subLbl = CaihongMakeLabel(subStr, [NSFont systemFontOfSize:10.5 weight:NSFontWeightRegular],
                                           [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    subLbl.frame = NSMakeRect(42.0, 20.0, 196.0, 15.0);
    [header addSubview:subLbl];

    CaihongCircleIconButton *moreBtn = [[CaihongCircleIconButton alloc] initWithFrame:NSMakeRect(fullW - 28.0, 5.0, 28.0, 28.0)];
    moreBtn.bordered = NO;
    moreBtn.symbolName = @"ellipsis.circle";
    moreBtn.showBadgeDot = hasUpdate;
    moreBtn.toolTip = [self L:@"展开完整传统菜单" en:@"Open Classic Menu"];
    moreBtn.target = self;
    moreBtn.action = @selector(onShowClassicMenu:);
    [header addSubview:moreBtn];

    CaihongCircleIconButton *custBtn = [[CaihongCircleIconButton alloc] initWithFrame:NSMakeRect(fullW - 60.0, 5.0, 28.0, 28.0)];
    custBtn.bordered = NO;
    custBtn.symbolName = @"slider.horizontal.3";
    custBtn.activeTint = _customizeMode;
    custBtn.toolTip = [self L:@"自定义状态栏显示" en:@"Customize Menu Bar"];
    custBtn.target = self;
    custBtn.action = @selector(onToggleCustomize:);
    [header addSubview:custBtn];

    CaihongCircleIconButton *refBtn = [[CaihongCircleIconButton alloc] initWithFrame:NSMakeRect(fullW - 92.0, 5.0, 28.0, 28.0)];
    refBtn.bordered = NO;
    refBtn.symbolName = @"arrow.clockwise";
    refBtn.toolTip = [self L:@"立即刷新硬件遥测" en:@"Refresh Telemetry Now"];
    refBtn.target = self;
    refBtn.action = @selector(onRefreshNow:);
    [header addSubview:refBtn];

    [_contentView addSubview:header];
    y += 44.0;

    if (_customizeMode) {
        _customizeRendered = YES;
        y = [self buildCustomizeSectionAtY:y width:fullW];
        _lastContentHeight = y + kCaihongOuterPad;
        _contentView.frame = NSMakeRect(0.0, 0.0, kCaihongPopoverWidth, _lastContentHeight);
        return;
    }

    /* --------------------------------------------------------------------
     * 2. 第一排双列 Bento 指标卡片：处理器与温控 + 内存压力
     * -------------------------------------------------------------------- */
    CaihongBentoCardView *cpuCard = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, halfW, 92.0)];
    NSTextField *cpuTitle = CaihongMakeLabel([self L:@"处理器与温控" en:@"CPU & Thermal"],
                                             [NSFont systemFontOfSize:11.0 weight:NSFontWeightSemibold],
                                             [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    cpuTitle.frame = NSMakeRect(10.0, 8.0, 92.0, 15.0);
    [cpuCard addSubview:cpuTitle];

    NSString *cpuPctStr = (_snap.cpuTotalPct >= 0) ? [NSString stringWithFormat:@"%d%%", _snap.cpuTotalPct] : @"--%";
    NSTextField *cpuBig = CaihongMakeLabel(cpuPctStr,
                                           [NSFont monospacedDigitSystemFontOfSize:17.0 weight:NSFontWeightBold],
                                           [NSColor labelColor], NSTextAlignmentRight);
    cpuBig.frame = NSMakeRect(halfW - 64.0, 5.0, 54.0, 20.0);
    [cpuCard addSubview:cpuBig];

    CaihongSparklineView *cpuSpark = [[CaihongSparklineView alloc] initWithFrame:NSMakeRect(10.0, 30.0, halfW - 20.0, 34.0)];
    cpuSpark.primaryColor = [NSColor systemBlueColor];
    cpuSpark.maxFloor = 100.0;
    [cpuSpark setPrimaryValues:_snap.cpuHistory count:_snap.cpuHistoryCount];
    [cpuCard addSubview:cpuSpark];

    NSString *freqShort = @"SM8650";
    if (_snap.cpuFreq.valid && _snap.cpuFreq.max_mhz > 0) {
        if (_snap.cpuFreq.min_mhz > 0 && _snap.cpuFreq.min_mhz < _snap.cpuFreq.max_mhz) {
            freqShort = [NSString stringWithFormat:@"%.2f·%.2fG",
                         _snap.cpuFreq.min_mhz / 1000.0, _snap.cpuFreq.max_mhz / 1000.0];
        } else {
            freqShort = [NSString stringWithFormat:@"%.2f GHz", _snap.cpuFreq.max_mhz / 1000.0];
        }
    }
    NSTextField *cpuFootL = CaihongMakeLabel(freqShort,
                                             [NSFont monospacedDigitSystemFontOfSize:10.0 weight:NSFontWeightRegular],
                                             [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    cpuFootL.frame = NSMakeRect(10.0, 70.0, 92.0, 14.0);
    [cpuCard addSubview:cpuFootL];

    char tBuf[24] = {0};
    NSString *cpuTempStr = _snap.thermal.has_cpu
        ? [NSString stringWithUTF8String:opd2404_format_temp_deci_c(_snap.thermal.cpu_deci_c, tBuf, sizeof(tBuf))]
        : @"--°C";
    NSColor *cpuTempColor = _snap.thermal.has_cpu
        ? CaihongColorForTempLevel(_snap.cpuTempLevel)
        : [NSColor secondaryLabelColor];
    NSTextField *cpuFootR = CaihongMakeLabel(cpuTempStr,
                                             [NSFont monospacedDigitSystemFontOfSize:10.5 weight:NSFontWeightSemibold],
                                             cpuTempColor, NSTextAlignmentRight);
    cpuFootR.frame = NSMakeRect(halfW - 60.0, 70.0, 50.0, 14.0);
    [cpuCard addSubview:cpuFootR];

    CGFloat cpuH = 90.0;
    if (_ctrl.expandDetails) {
        NSMutableArray<NSArray<NSString *> *> *rows = [NSMutableArray array];
        if (_snap.cpuUserPct >= 0 && _snap.cpuSysPct >= 0) {
            [rows addObject:@[[self L:@"用户 / 系统" en:@"User / Sys"],
                              [NSString stringWithFormat:@"%d%% / %d%%", _snap.cpuUserPct, _snap.cpuSysPct]]];
        }
        if (_snap.cpuFreq.valid) {
            if (_snap.cpuFreq.domain_mhz[0] > 0)
                [rows addObject:@[[self L:@"2E 能效核" en:@"2E Eff"], [NSString stringWithFormat:@"%d MHz", _snap.cpuFreq.domain_mhz[0]]]];
            if (_snap.cpuFreq.domain_mhz[3] > 0)
                [rows addObject:@[[self L:@"1X 超大核" en:@"1X Prime"], [NSString stringWithFormat:@"%d MHz", _snap.cpuFreq.domain_mhz[3]]]];
            if (_snap.cpuFreq.l3_mhz > 0)
                [rows addObject:@[@"L3", [NSString stringWithFormat:@"%d MHz", _snap.cpuFreq.l3_mhz]]];
        }
        if (_snap.thermal.has_gpu) {
            opd2404_format_temp_deci_c(_snap.thermal.gpu_deci_c, tBuf, sizeof(tBuf));
            [rows addObject:@[[self L:@"GPU 温度" en:@"GPU Temp"], [NSString stringWithUTF8String:tBuf]]];
        }
        if (_snap.hasLoadAvg) {
            [rows addObject:@[[self L:@"负载" en:@"Load"],
                              [NSString stringWithFormat:@"%.1f %.1f %.1f",
                               _snap.loadAvg[0], _snap.loadAvg[1], _snap.loadAvg[2]]]];
        }
        cpuH = [self addDetailRows:rows toCard:cpuCard startY:88.0 width:halfW];
    }

    /* 内存压力卡片 */
    CaihongBentoCardView *memCard = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad + halfW + kCaihongCardGap, y, halfW, 92.0)];
    NSTextField *memTitle = CaihongMakeLabel([self L:@"内存压力" en:@"Memory"],
                                             [NSFont systemFontOfSize:11.0 weight:NSFontWeightSemibold],
                                             [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    memTitle.frame = NSMakeRect(10.0, 8.0, 82.0, 15.0);
    [memCard addSubview:memTitle];

    NSColor *memColor = _snap.memory.valid ? CaihongColorForMemPressure(_snap.memory.pressure_level) : [NSColor secondaryLabelColor];
    NSString *memPctStr = _snap.memory.valid ? [NSString stringWithFormat:@"%d%%", _snap.memory.used_percent] : @"--%";
    NSTextField *memBig = CaihongMakeLabel(memPctStr,
                                           [NSFont monospacedDigitSystemFontOfSize:17.0 weight:NSFontWeightBold],
                                           memColor, NSTextAlignmentRight);
    memBig.frame = NSMakeRect(halfW - 64.0, 5.0, 54.0, 20.0);
    [memCard addSubview:memBig];

    CaihongCapsuleBarView *memBar = [[CaihongCapsuleBarView alloc] initWithFrame:NSMakeRect(10.0, 40.0, halfW - 20.0, 10.0)];
    memBar.primaryColor = memColor;
    memBar.secondaryColor = [memColor colorWithAlphaComponent:0.38];
    if (_snap.memory.valid && _snap.memory.total_bytes > 0u) {
        double activeWired = (double)(_snap.memory.app_bytes + _snap.memory.wired_bytes) / (double)_snap.memory.total_bytes;
        double comp = (double)_snap.memory.compressed_bytes / (double)_snap.memory.total_bytes;
        memBar.primaryFraction = activeWired;
        memBar.secondaryFraction = comp;
    }
    [memCard addSubview:memBar];

    char usedGb[24] = {0}, totGb[24] = {0};
    NSString *memFootLStr = _snap.memory.valid
        ? [NSString stringWithFormat:@"%s / %s",
           opd2404_format_memory_gb(_snap.memory.used_bytes, usedGb, sizeof(usedGb)),
           opd2404_format_memory_gb(_snap.memory.total_bytes, totGb, sizeof(totGb))]
        : @"-- / -- GB";
    NSTextField *memFootL = CaihongMakeLabel(memFootLStr,
                                             [NSFont monospacedDigitSystemFontOfSize:10.0 weight:NSFontWeightRegular],
                                             [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    memFootL.frame = NSMakeRect(10.0, 70.0, 102.0, 14.0);
    [memCard addSubview:memFootL];

    NSString *pressStr = _snap.memory.valid ? [self L:@"正常" en:@"Normal"] : @"--";
    if (_snap.memory.pressure_level == PAD_MEM_PRESSURE_WARN) pressStr = [self L:@"偏高" en:@"Warn"];
    else if (_snap.memory.pressure_level == PAD_MEM_PRESSURE_CRITICAL) pressStr = [self L:@"吃紧" en:@"High"];
    NSTextField *memFootR = CaihongMakeLabel([@"● " stringByAppendingString:pressStr],
                                             [NSFont systemFontOfSize:10.0 weight:NSFontWeightSemibold],
                                             memColor, NSTextAlignmentRight);
    memFootR.frame = NSMakeRect(halfW - 58.0, 70.0, 48.0, 14.0);
    [memCard addSubview:memFootR];

    CGFloat memH = 90.0;
    if (_ctrl.expandDetails && _snap.memory.valid) {
        char b1[24] = {0}, b2[24] = {0}, b3[24] = {0}, b4[24] = {0};
        NSArray *rows = @[
            @[[self L:@"应用" en:@"App"], [NSString stringWithUTF8String:opd2404_format_memory_gb(_snap.memory.app_bytes, b1, sizeof(b1))]],
            @[[self L:@"常驻内存" en:@"Wired"], [NSString stringWithUTF8String:opd2404_format_memory_gb(_snap.memory.wired_bytes, b2, sizeof(b2))]],
            @[[self L:@"压缩" en:@"Compressed"], [NSString stringWithUTF8String:opd2404_format_memory_gb(_snap.memory.compressed_bytes, b3, sizeof(b3))]],
            @[[self L:@"交换" en:@"Swap"], _snap.memory.has_swap_usage ? [NSString stringWithUTF8String:opd2404_format_bytes_short(_snap.memory.swap_used_bytes, b4, sizeof(b4))] : @"--"],
        ];
        memH = [self addDetailRows:rows toCard:memCard startY:88.0 width:halfW];
    }

    CGFloat row1H = fmax(cpuH, memH);
    cpuCard.frame = NSMakeRect(kCaihongOuterPad, y, halfW, row1H);
    memCard.frame = NSMakeRect(kCaihongOuterPad + halfW + kCaihongCardGap, y, halfW, row1H);
    [_contentView addSubview:cpuCard];
    [_contentView addSubview:memCard];
    y += row1H + kCaihongCardGap;

    /* --------------------------------------------------------------------
     * 3. 第二排实时网络速率卡片（getifaddrs 差分 + 双曲线波形）
     * -------------------------------------------------------------------- */
    CaihongBentoCardView *netCard = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 76.0)];
    NSString *netTitleStr = [self L:@"网络 · 离线" en:@"Network · Offline"];
    if (_snap.netKind == CaihongNetLinkWifi) netTitleStr = [self L:@"Wi-Fi 实时速率" en:@"Wi-Fi Network"];
    else if (_snap.netKind == CaihongNetLinkUsb) netTitleStr = [self L:@"USB 网络速率" en:@"USB Network"];
    else if (_snap.netKind == CaihongNetLinkEthernet) netTitleStr = [self L:@"有线网络速率" en:@"Ethernet"];

    NSTextField *netTitle = CaihongMakeLabel(netTitleStr, [NSFont systemFontOfSize:11.0 weight:NSFontWeightSemibold],
                                             [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    netTitle.frame = NSMakeRect(10.0, 8.0, 150.0, 15.0);
    [netCard addSubview:netTitle];

    char sRx[24] = {0}, sTx[24] = {0};
    NSString *sessStr = [NSString stringWithFormat:@"↓ %s  ↑ %s",
                         opd2404_format_bytes_short(_snap.sessionRxBytes, sRx, sizeof(sRx)),
                         opd2404_format_bytes_short(_snap.sessionTxBytes, sTx, sizeof(sTx))];
    NSTextField *netSess = CaihongMakeLabel(sessStr, [NSFont monospacedDigitSystemFontOfSize:10.0 weight:NSFontWeightRegular],
                                            [NSColor secondaryLabelColor], NSTextAlignmentRight);
    netSess.frame = NSMakeRect(fullW - 172.0, 8.0, 162.0, 14.0);
    [netCard addSubview:netSess];

    char rxBuf[24] = {0}, txBuf[24] = {0};
    opd2404_format_net_rate(_snap.rxBytesPerSec, rxBuf, sizeof(rxBuf));
    opd2404_format_net_rate(_snap.txBytesPerSec, txBuf, sizeof(txBuf));

    NSTextField *rxLbl = CaihongMakeLabel([NSString stringWithFormat:@"↓ %s", rxBuf],
                                          [NSFont monospacedDigitSystemFontOfSize:13.0 weight:NSFontWeightBold],
                                          [NSColor systemTealColor], NSTextAlignmentLeft);
    rxLbl.frame = NSMakeRect(10.0, 30.0, 118.0, 18.0);
    [netCard addSubview:rxLbl];

    NSTextField *txLbl = CaihongMakeLabel([NSString stringWithFormat:@"↑ %s", txBuf],
                                          [NSFont monospacedDigitSystemFontOfSize:12.0 weight:NSFontWeightSemibold],
                                          [NSColor systemGreenColor], NSTextAlignmentLeft);
    txLbl.frame = NSMakeRect(10.0, 50.0, 118.0, 16.0);
    [netCard addSubview:txLbl];

    CaihongSparklineView *netSpark = [[CaihongSparklineView alloc] initWithFrame:NSMakeRect(fullW - 122.0, 29.0, 112.0, 36.0)];
    netSpark.primaryColor = [NSColor systemTealColor];
    netSpark.secondaryColor = [NSColor systemGreenColor];
    netSpark.maxFloor = 64.0 * 1024.0;
    [netSpark setPrimaryValues:_snap.rxHistory count:_snap.rxHistoryCount];
    [netSpark setSecondaryValues:_snap.txHistory count:_snap.txHistoryCount];
    [netCard addSubview:netSpark];

    CGFloat netH = 74.0;
    if (_ctrl.expandDetails) {
        NSMutableArray *rows = [NSMutableArray array];
        if (_snap.primaryIfName[0] != '\0') {
            [rows addObject:@[[self L:@"活动接口" en:@"Interface"], [NSString stringWithUTF8String:_snap.primaryIfName]]];
        }
        if (_snap.primaryIpv4[0] != '\0') {
            [rows addObject:@[[self L:@"本机 IPv4" en:@"Local IPv4"], [NSString stringWithUTF8String:_snap.primaryIpv4]]];
        }
        if (_snap.wifiLink.channel > 0) {
            int mhz = _snap.wifiLink.frequency_mhz;
            NSString *band = mhz < 2500 ? @"2.4 GHz" : (mhz < 5955 ? @"5 GHz" : @"6 GHz");
            [rows addObject:@[[self L:@"Wi-Fi 频段 / 信道" en:@"Wi-Fi Band / Channel"],
                              [NSString stringWithFormat:@"%@ · Ch %d", band, _snap.wifiLink.channel]]];
            int rate = _snap.wifiLink.tx_deci_mbps;
            NSString *rssi = _snap.wifiLink.rssi_dbm < 0
                ? [NSString stringWithFormat:@"%d dBm", _snap.wifiLink.rssi_dbm] : @"--";
            NSString *tx = rate > 0 ? [NSString stringWithFormat:@"%.1f Mbps", rate / 10.0] : @"--";
            [rows addObject:@[[self L:@"信号 / 发送速率" en:@"RSSI / TX Rate"],
                              [NSString stringWithFormat:@"%@ · %@", rssi, tx]]];
        }
        [rows addObject:@[[self L:@"收 / 发 / 错包" en:@"Pkts Rx/Tx/Err"],
                          [NSString stringWithFormat:@"%llu / %llu / %llu",
                           (unsigned long long)_snap.totalRxPackets,
                           (unsigned long long)_snap.totalTxPackets,
                           (unsigned long long)_snap.totalNetErrors]]];
        netH = [self addDetailRows:rows toCard:netCard startY:72.0 width:fullW];
    }
    netCard.frame = NSMakeRect(kCaihongOuterPad, y, fullW, netH);
    [_contentView addSubview:netCard];
    y += netH + kCaihongCardGap;

    /* --------------------------------------------------------------------
     * 4. 第三排整机功耗与充电卡片（含 SUPERVOOC / VOOC 闪充高亮徽章）
     * -------------------------------------------------------------------- */
    CaihongBentoCardView *pwrCard = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 82.0)];
    NSString *batTitleStr = [self L:@"电源与功耗" en:@"Power & Battery"];
    if (_snap.battery.percent >= 0) {
        if (_snap.power.bypass_active) {
            batTitleStr = [NSString stringWithFormat:[self L:@"旁路直供 · %d%%" en:@"Bypass Power · %d%%"], _snap.battery.percent];
        } else if (_snap.battery.fully_charged && _snap.battery.external_power) {
            batTitleStr = [NSString stringWithFormat:[self L:@"已充满 · %d%%" en:@"Fully Charged · %d%%"], _snap.battery.percent];
        } else if (_snap.battery.is_charging) {
            batTitleStr = [NSString stringWithFormat:
                (_snap.power.supervooc_active ? [self L:@"闪充中 · %d%%" en:@"Flash Charging · %d%%"]
                                              : (_snap.power.fast_charging
                                                 ? [self L:@"快充中 · %d%%" en:@"Fast Charging · %d%%"]
                                                 : [self L:@"充电中 · %d%%" en:@"Charging · %d%%"])),
                _snap.battery.percent];
        } else {
            batTitleStr = [NSString stringWithFormat:[self L:@"电池供电 · %d%%" en:@"Battery · %d%%"], _snap.battery.percent];
        }
    }
    NSTextField *pwrTitle = CaihongMakeLabel(batTitleStr, [NSFont systemFontOfSize:11.5 weight:NSFontWeightSemibold],
                                             [NSColor labelColor], NSTextAlignmentLeft);
    pwrTitle.frame = NSMakeRect(10.0, 9.0, 140.0, 16.0);
    [pwrCard addSubview:pwrTitle];

    /* 功率与协议胶囊徽章 */
    char wBuf[24] = {0};
    NSString *badgeText = @"";
    CaihongPillStyle badgeStyle = CaihongPillNeutral;
    if (_snap.battery.external_power) {
        const char *protoName = opd2404_charger_protocol_label(_snap.charger.protocol, _zh ? true : false);
        int showDw = (_snap.power.input_deci_w > 0) ? _snap.power.input_deci_w : _snap.power.battery_deci_w;
        if (showDw > 0) {
            opd2404_format_watts_compact(showDw, wBuf, sizeof(wBuf));
            badgeText = [NSString stringWithFormat:@"⚡ %s · %s", protoName, wBuf];
        } else {
            badgeText = [NSString stringWithFormat:@"⚡ %s", protoName];
        }
        if (_snap.power.supervooc_active) badgeStyle = CaihongPillSupervooc;
        else if (_snap.power.fast_charging) badgeStyle = CaihongPillFastCharge;
        else badgeStyle = CaihongPillAccentSubtle;
    } else if (_snap.power.load_deci_w > 0) {
        opd2404_format_watts_compact(_snap.power.load_deci_w, wBuf, sizeof(wBuf));
        badgeText = [NSString stringWithFormat:[self L:@"整机功耗 %s" en:@"Load %s"], wBuf];
        badgeStyle = CaihongPillNeutral;
    } else {
        badgeText = [self L:@"待采样" en:@"Sampling"];
    }
    CaihongPillButton *pwrPill = [[CaihongPillButton alloc] initWithFrame:NSZeroRect];
    pwrPill.bordered = NO;
    pwrPill.enabled = NO;
    pwrPill.pillStyle = badgeStyle;
    pwrPill.pillText = badgeText;
    CGFloat pPillW = fmin(fmax(82.0, badgeText.length * 7.2 + 16.0), 188.0);
    pwrPill.frame = NSMakeRect(fullW - 10.0 - pPillW, 7.5, pPillW, 19.0);
    [pwrCard addSubview:pwrPill];

    CaihongCapsuleBarView *batBar = [[CaihongCapsuleBarView alloc] initWithFrame:NSMakeRect(10.0, 35.0, fullW - 20.0, 9.0)];
    batBar.primaryFraction = (_snap.battery.percent >= 0) ? ((double)_snap.battery.percent / 100.0) : 0.0;
    if (_snap.power.supervooc_active) batBar.primaryColor = [NSColor systemTealColor];
    else if (_snap.battery.is_charging) batBar.primaryColor = [NSColor systemGreenColor];
    else if (_snap.battery.percent >= 0 && _snap.battery.percent <= 20) batBar.primaryColor = [NSColor systemRedColor];
    else batBar.primaryColor = [NSColor systemBlueColor];
    [pwrCard addSubview:batBar];

    /* 电源卡底行左：充放电详情 / 手写笔吸附 / 上次充电记录 */
    NSMutableArray<NSString *> *pwrSubParts = [NSMutableArray array];
    if (_snap.battery.external_power) {
        if (_snap.chargerEx.pump_vbus_mv > 0 && _snap.chargerEx.pump_ibus_ma > 0) {
            [pwrSubParts addObject:[NSString stringWithFormat:@"%.1fV %.2fA",
                                    _snap.chargerEx.pump_vbus_mv / 1000.0,
                                    _snap.chargerEx.pump_ibus_ma / 1000.0]];
        } else if (_snap.charger.usb_voltage_mv > 0 && _snap.charger.usb_current_ma > 0) {
            [pwrSubParts addObject:[NSString stringWithFormat:@"%.1fV %.2fA",
                                    _snap.charger.usb_voltage_mv / 1000.0,
                                    _snap.charger.usb_current_ma / 1000.0]];
        }
        if (_snap.power.rated_watts > 0) {
            [pwrSubParts addObject:[NSString stringWithFormat:[self L:@"额定 %dW" en:@"Rated %dW"], _snap.power.rated_watts]];
        }
        if (_snap.chargePolicy.valid && _snap.chargePolicy.holding && _snap.chargePolicy.limit_pct > 0) {
            [pwrSubParts addObject:[NSString stringWithFormat:[self L:@"已达 %d%% 养护上限" en:@"%d%% Cap Hold"],
                                    _snap.chargePolicy.limit_pct]];
        }
    } else if (_snap.chargePolicy.valid &&
               (_snap.chargePolicy.last_proto[0] != '\0' || _snap.chargePolicy.last_peak_deci_w > 0)) {
        NSString *lp = _snap.chargePolicy.last_proto[0] != '\0'
            ? [NSString stringWithUTF8String:_snap.chargePolicy.last_proto] : @"";
        if (_snap.chargePolicy.last_peak_deci_w > 0) {
            [pwrSubParts addObject:[NSString stringWithFormat:[self L:@"上次 %@ %.1fW" en:@"Last %@ %.1fW"],
                                    lp, _snap.chargePolicy.last_peak_deci_w / 10.0]];
        } else if (lp.length > 0) {
            [pwrSubParts addObject:[NSString stringWithFormat:[self L:@"上次 %@" en:@"Last %@"], lp]];
        }
    }
    if (_snap.pencil.attached) {
        [pwrSubParts addObject:(_snap.pencil.soc_percent >= 0)
            ? [NSString stringWithFormat:[self L:@"✎ 手写笔 %d%%" en:@"✎ Stylus %d%%"], _snap.pencil.soc_percent]
            : [self L:@"✎ 手写笔磁吸充电" en:@"✎ Stylus Charging"]];
    }
    NSString *pwrFootLText = pwrSubParts.count > 0
        ? [pwrSubParts componentsJoinedByString:@" · "]
        : (_snap.batteryHealthPct > 0
           ? [NSString stringWithFormat:[self L:@"电池健康 %d%%" en:@"Health %d%%"], _snap.batteryHealthPct]
           : [self L:@"实时电源监控" en:@"Live Power Telemetry"]);
    NSTextField *pwrFootL = CaihongMakeLabel(pwrFootLText, [NSFont monospacedDigitSystemFontOfSize:10.0 weight:NSFontWeightRegular],
                                             [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    pwrFootL.frame = NSMakeRect(10.0, 54.0, 214.0, 15.0);
    [pwrCard addSubview:pwrFootL];

    NSString *batTempStr = (_snap.battery.temp_deci_c > -400 && _snap.battery.temp_deci_c < 1200)
        ? [NSString stringWithFormat:[self L:@"● 电池 %s" en:@"● Bat %s"],
           opd2404_format_temp_deci_c(_snap.battery.temp_deci_c, tBuf, sizeof(tBuf))]
        : [self L:@"● 温控正常" en:@"● Thermal OK"];
    NSTextField *pwrFootR = CaihongMakeLabel(batTempStr, [NSFont monospacedDigitSystemFontOfSize:10.0 weight:NSFontWeightSemibold],
                                             CaihongColorForTempLevel(_snap.battTempLevel), NSTextAlignmentRight);
    pwrFootR.frame = NSMakeRect(fullW - 112.0, 54.0, 102.0, 15.0);
    [pwrCard addSubview:pwrFootR];

    CGFloat pwrH = 76.0;
    if (_ctrl.expandDetails) {
        NSMutableArray *rows = [NSMutableArray array];
        if (_snap.battery.voltage_mv > 0) {
            [rows addObject:@[[self L:@"电芯电压 / 电流" en:@"Cell V / I"],
                              [NSString stringWithFormat:@"%.2f V · %@",
                               _snap.battery.voltage_mv / 1000.0, _snap.hasBatteryCurrent
                                ? [NSString stringWithFormat:@"%d mA", _snap.battery.current_ma] : @"--"]]];
        }
        if (_snap.chargerEx.pump_vbus_mv > 0 || _snap.chargerEx.pump_ibus_ma > 0) {
            [rows addObject:@[[self L:@"电荷泵输入" en:@"Charge Pump"],
                              [NSString stringWithFormat:@"%.2f V · %.2f A",
                               _snap.chargerEx.pump_vbus_mv / 1000.0, _snap.chargerEx.pump_ibus_ma / 1000.0]]];
        }
        if (_snap.power.rated_watts > 0) {
            [rows addObject:@[[self L:@"适配器额定功率" en:@"Adapter Rated"],
                              [NSString stringWithFormat:@"%d W", _snap.power.rated_watts]]];
        }
        if (_snap.batteryHealthPct > 0) {
            [rows addObject:@[[self L:@"电池健康度" en:@"Battery Health"],
                              [NSString stringWithFormat:@"%d%%", _snap.batteryHealthPct]]];
        }
        if (_snap.batteryCycleCount >= 0) {
            [rows addObject:@[[self L:@"循环次数" en:@"Cycle Count"],
                              [NSString stringWithFormat:@"%d", _snap.batteryCycleCount]]];
        }
        if (_snap.hasChargeLimit) {
            [rows addObject:@[[self L:@"养护充电上限" en:@"Charge Limit"],
                              [NSString stringWithFormat:@"%d%%", _snap.chargeLimitPct]]];
        }
        pwrH = [self addDetailRows:rows toCard:pwrCard startY:74.0 width:fullW];
    }
    pwrCard.frame = NSMakeRect(kCaihongOuterPad, y, fullW, pwrH);
    [_contentView addSubview:pwrCard];
    y += pwrH + kCaihongCardGap;

    /* --------------------------------------------------------------------
     * 5. 可折叠展开的「全部硬件参数」抽屉按钮与硬件总览卡片
     * -------------------------------------------------------------------- */
    if (_ctrl.expandDetails) {
        y = [self buildHardwareSummaryCardAtY:y width:fullW];
    }

    CaihongActionButton *expandBtn = [[CaihongActionButton alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 26.0)];
    expandBtn.bordered = NO;
    expandBtn.buttonText = _ctrl.expandDetails
        ? [self L:@"⌃ 收起全部硬件参数" en:@"⌃ Hide Full Hardware Specs"]
        : [self L:@"⌄ 展开全部硬件参数" en:@"⌄ Show Full Hardware Specs"];
    expandBtn.target = self;
    expandBtn.action = @selector(onToggleExpandDetails:);
    [_contentView addSubview:expandBtn];
    y += 26.0 + kCaihongCardGap;

    /* --------------------------------------------------------------------
     * 6. 快捷控制中心磁贴与多档分段控制条
     * -------------------------------------------------------------------- */
    y = [self buildQuickControlsCardAtY:y width:fullW];

    /* --------------------------------------------------------------------
     * 7. 系统更新与维护卡片（保留 Beta 预览版渠道开关与 GitHub OTA 实时进度条）
     * -------------------------------------------------------------------- */
    y = [self buildUpdateCardAtY:y width:fullW];

    /* --------------------------------------------------------------------
     * 8. 系统切换卡片（Android / UEFI 启动菜单 / Fastboot / 关机）
     * -------------------------------------------------------------------- */
    y = [self buildBootSwitchCardAtY:y width:fullW];

    _lastContentHeight = y + kCaihongOuterPad;
    _contentView.frame = NSMakeRect(0.0, 0.0, kCaihongPopoverWidth, _lastContentHeight);
    if (_scrollView) {
        CGFloat viewH = _scrollView.contentView.bounds.size.height;
        CGFloat maxScrollY = fmax(0.0, _lastContentHeight - viewH);
        CGFloat clampedY = fmin(fmax(0.0, savedOrigin.y), maxScrollY);
        [_scrollView.contentView scrollToPoint:NSMakePoint(0.0, clampedY)];
        [_scrollView reflectScrolledClipView:_scrollView.contentView];
    }
}

- (CGFloat)buildHardwareSummaryCardAtY:(CGFloat)y width:(CGFloat)fullW {
    CaihongBentoCardView *hwCard = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 120.0)];
    NSTextField *hdr = CaihongMakeLabel([self L:@"全部硬件与系统参数" en:@"Hardware & System Specs"],
                                        [NSFont systemFontOfSize:11.0 weight:NSFontWeightSemibold],
                                        [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    hdr.frame = NSMakeRect(10.0, 8.0, fullW - 20.0, 15.0);
    [hwCard addSubview:hdr];

    NSMutableArray *rows = [NSMutableArray array];
    [rows addObject:@[@"SoC", @"Snapdragon 8 Gen 3 (SM8650)"]];
    NSString *modelStr = (_snap.hwModel[0] != '\0')
        ? [NSString stringWithFormat:@"OPD2404 (%s)", _snap.hwModel]
        : @"OnePlus Pad Pro (OPD2404)";
    [rows addObject:@[[self L:@"设备型号" en:@"Model"], modelStr]];

    char tBuf[24] = {0};
    NSMutableArray *gpuParts = [NSMutableArray arrayWithObject:@"Adreno 750"];
    if (_snap.thermal.has_gpu) {
        [gpuParts addObject:[NSString stringWithUTF8String:opd2404_format_temp_deci_c(_snap.thermal.gpu_deci_c, tBuf, sizeof(tBuf))]];
    }
    if (_snap.hasGpuMaxLevel) {
        [gpuParts addObject:[NSString stringWithFormat:@"L%d", _snap.gpuMaxLevel]];
    }
    [rows addObject:@[@"GPU", [gpuParts componentsJoinedByString:@" · "]]];

    if (_snap.memory.valid) {
        char mBuf[24] = {0};
        [rows addObject:@[[self L:@"物理内存" en:@"Memory"],
                          [NSString stringWithUTF8String:opd2404_format_memory_gb(_snap.memory.total_bytes, mBuf, sizeof(mBuf))]]];
    }

    NSMutableArray *dispParts = [NSMutableArray array];
    if (_snap.screenWidthPx > 0 && _snap.screenHeightPx > 0) {
        [dispParts addObject:[NSString stringWithFormat:@"%d×%d", _snap.screenWidthPx, _snap.screenHeightPx]];
    }
    if (_snap.panelHz > 0) {
        [dispParts addObject:[NSString stringWithFormat:@"%d Hz", _snap.panelHz]];
    }
    if (_snap.brightnessPct >= 0) {
        [dispParts addObject:[NSString stringWithFormat:[self L:@"亮度 %d%%" en:@"Bri %d%%"], _snap.brightnessPct]];
    }
    if (_snap.hasNightShift && _snap.nightShiftKelvin > 0) {
        [dispParts addObject:[NSString stringWithFormat:@"%dK", _snap.nightShiftKelvin]];
    }
    [rows addObject:@[[self L:@"屏幕" en:@"Display"], [dispParts componentsJoinedByString:@" · "]]];

    if (_snap.wifiSummary[0] != '\0') {
        [rows addObject:@[@"Wi-Fi", [NSString stringWithUTF8String:_snap.wifiSummary]]];
    }
    if (_snap.btSummary[0] != '\0') {
        [rows addObject:@[[self L:@"蓝牙" en:@"Bluetooth"], [NSString stringWithUTF8String:_snap.btSummary]]];
    }
    if (_snap.pencil.present) {
        NSString *pStr = _snap.pencil.attached
            ? (_snap.pencil.soc_percent >= 0
               ? [NSString stringWithFormat:[self L:@"已磁吸 · %d%%" en:@"Attached · %d%%"], _snap.pencil.soc_percent]
               : [self L:@"已磁吸充电" en:@"Attached"])
            : [self L:@"未吸附" en:@"Detached"];
        [rows addObject:@[[self L:@"手写笔" en:@"Stylus"], pStr]];
    }
    if (_snap.diskTotalBytes > 0u) {
        double usedG = (double)_snap.diskUsedBytes / 1e9;
        double totG = (double)_snap.diskTotalBytes / 1e9;
        [rows addObject:@[[self L:@"存储空间" en:@"Storage"],
                          [NSString stringWithFormat:@"%.1f / %.0f GB", usedG, totG]]];
    }
    if (_snap.uptimeSec > 0u) {
        uint64_t hrs = _snap.uptimeSec / 3600u;
        uint64_t mins = (_snap.uptimeSec % 3600u) / 60u;
        NSString *up = (hrs >= 24u)
            ? [NSString stringWithFormat:[self L:@"%llu 天 %llu 小时" en:@"%llud %lluh"],
               (unsigned long long)(hrs / 24u), (unsigned long long)(hrs % 24u)]
            : [NSString stringWithFormat:[self L:@"%llu 小时 %llu 分钟" en:@"%lluh %llum"],
               (unsigned long long)hrs, (unsigned long long)mins];
        [rows addObject:@[[self L:@"运行时长" en:@"Uptime"], up]];
    }
    if (_snap.kernelRelease[0] != '\0') {
        [rows addObject:@[[self L:@"内核版本" en:@"Kernel"],
                          [NSString stringWithFormat:@"XNU %s", _snap.kernelRelease]]];
    }

    CGFloat h = [self addDetailRows:rows toCard:hwCard startY:24.0 width:fullW];
    hwCard.frame = NSMakeRect(kCaihongOuterPad, y, fullW, h);
    [_contentView addSubview:hwCard];
    return y + h + kCaihongCardGap;
}

- (CGFloat)buildQuickControlsCardAtY:(CGFloat)y width:(CGFloat)fullW {
    CaihongBentoCardView *card = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 200.0)];
    NSTextField *hdr = CaihongMakeLabel([self L:@"快捷控制中心" en:@"Control Center"],
                                        [NSFont systemFontOfSize:11.0 weight:NSFontWeightSemibold],
                                        [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    hdr.frame = NSMakeRect(10.0, 8.0, fullW - 20.0, 15.0);
    [card addSubview:hdr];

    CGFloat cy = 28.0;
    const CGFloat tileW = (fullW - 20.0) / 4.0;
    const CGFloat tileH = 56.0;

    /* 2 行 × 4 列控制中心圆形磁贴 */
    NSArray<NSDictionary *> *tiles = @[
        @{ @"title": [self L:@"自动旋转" en:@"Rotate"],
           @"sym": @"rotate.right",
           @"on": @(_ctrl.autoRotateUnlocked),
           @"en": @(YES),
           @"sel": @"onTileAutoRotate:" },
        @{ @"title": [self L:@"保持唤醒" en:@"Awake"],
           @"sym": @"cup.and.saucer.fill",
           @"on": @(_ctrl.keepAwake),
           @"en": @(YES),
           @"sel": @"onTileKeepAwake:" },
        @{ @"title": [self L:@"手电筒" en:@"Torch"],
           @"sym": @"flashlight.on.fill",
           @"on": @(_snap.torchPct > 0),
           @"en": @(_snap.hasTorch),
           @"sel": @"onTileTorch:" },
        @{ @"title": [self L:@"夜览护眼" en:@"Night"],
           @"sym": @"sun.max.fill",
           @"on": @(_snap.hasNightShift && _snap.nightShiftKelvin > 0),
           @"en": @(_snap.hasNightShift),
           @"sel": @"onTileNightShift:" },
        @{ @"title": [self L:@"电池养护" en:@"Cap"],
           @"sym": @"leaf.fill",
           @"on": @(_snap.hasChargeLimit && _snap.chargeLimitPct < 100),
           @"en": @(_snap.hasChargeLimit),
           @"sel": @"onTileChargeLimit:" },
        @{ @"title": [self L:@"软键盘" en:@"OSK"],
           @"sym": @"keyboard",
           @"on": @(_ctrl.oskVisible),
           @"en": @(YES),
           @"sel": @"onTileOsk:" },
        @{ @"title": [self L:@"鼠标反向" en:@"Mouse"],
           @"sym": @"computermouse",
           @"on": @(_ctrl.reverseMouse),
           @"en": @(YES),
           @"sel": @"onTileReverseMouse:" },
        @{ @"title": [self L:@"触控反向" en:@"Trackpad"],
           @"sym": @"rectangle.and.hand.point.up.left",
           @"on": @(_ctrl.reverseTrackpad),
           @"en": @(YES),
           @"sel": @"onTileReverseTrackpad:" },
    ];

    for (NSUInteger i = 0; i < tiles.count; ++i) {
        NSDictionary *t = tiles[i];
        NSUInteger row = i / 4;
        NSUInteger col = i % 4;
        CaihongQuickTileButton *btn = [[CaihongQuickTileButton alloc]
            initWithFrame:NSMakeRect(10.0 + col * tileW, cy + row * (tileH + 4.0), tileW, tileH)];
        btn.bordered = NO;
        btn.symbolName = t[@"sym"];
        btn.tileTitle = t[@"title"];
        btn.tileActive = [t[@"on"] boolValue];
        btn.enabled = [t[@"en"] boolValue];
        btn.target = self;
        btn.action = NSSelectorFromString(t[@"sel"]);
        [card addSubview:btn];
    }
    cy += 2.0 * (tileH + 4.0) + 4.0;

    /* 固定刷新率写 panel_hz，写 0 恢复自适应。空闲下限只接受三档。 */
    if (_snap.panelHz > 0) {
        NSInteger selected = -1;
        if (_snap.panelAutoMode > 0) selected = 0;
        else if (_snap.panelAutoMode == 0) {
            selected = _snap.panelHz == 30 ? 1 : (_snap.panelHz == 60 ? 2 :
                       (_snap.panelHz == 120 ? 3 : (_snap.panelHz == 144 ? 4 : -1)));
        }
        cy = [self addSegmentRowTitle:[self L:@"刷新率 Hz" en:@"Refresh Hz"]
                               labels:@[[self L:@"自动" en:@"Auto"], @"30", @"60", @"120", @"144"]
                             selected:selected action:@selector(onSegPanelHzChanged:)
                               toCard:card atY:cy width:fullW];
    }
    if (_snap.hasPanelAutoMinHz && _snap.panelAutoMode != 0) {
        cy = [self addSegmentRowTitle:[self L:@"空闲下限" en:@"Idle Min"]
                               labels:@[@"30 Hz", @"60 Hz", @"120 Hz"]
                             selected:(_snap.panelAutoMinHz == 30 ? 0 : (_snap.panelAutoMinHz == 60 ? 1 : 2))
                               action:@selector(onSegPanelMinChanged:)
                               toCard:card atY:cy width:fullW];
    }

    /* 手电筒多档亮度分段条 */
    if (_snap.hasTorch) {
        int b = opd2404_torch_bucket_percent(_snap.torchPct);
        NSInteger sel = (b == 0) ? 0 : (b == 25 ? 1 : (b == 50 ? 2 : (b == 75 ? 3 : 4)));
        cy = [self addSegmentRowTitle:[self L:@"手电筒亮度" en:@"Torch"]
                               labels:@[[self L:@"关" en:@"Off"], @"25%", @"50%", @"75%", @"100%"]
                             selected:sel
                               action:@selector(onSegTorchChanged:)
                               toCard:card atY:cy width:fullW];
    }

    /* 夜览暖色温分段条 */
    if (_snap.hasNightShift) {
        int k = opd2404_night_shift_bucket_kelvin(_snap.nightShiftKelvin);
        NSInteger sel = (k == 0) ? 0 : (k == 4800 ? 1 : (k == 3800 ? 2 : 3));
        cy = [self addSegmentRowTitle:[self L:@"夜览色温" en:@"Night Shift"]
                               labels:@[[self L:@"关" en:@"Off"], @"4800K", @"3800K", @"3000K"]
                             selected:sel
                               action:@selector(onSegNightShiftChanged:)
                               toCard:card atY:cy width:fullW];
    }

    /* 电池养护上限分段条 */
    if (_snap.hasChargeLimit) {
        int lim = opd2404_charge_limit_bucket_pct(_snap.chargeLimitPct);
        NSInteger sel = (lim == 80) ? 0 : (lim == 90 ? 1 : 2);
        cy = [self addSegmentRowTitle:[self L:@"电池养护" en:@"Charge Cap"]
                               labels:@[@"80%", @"90%", @"100%"]
                             selected:sel
                               action:@selector(onSegChargeLimitChanged:)
                               toCard:card atY:cy width:fullW];
    }

    /* 磁吸键盘 Mac 键位与软键盘焦点联动开关行 */
    if (_snap.hasPogoMacKeys) {
        NSButton *macChk = [NSButton checkboxWithTitle:[self L:@"磁吸键盘 Mac 键位归位 (Cmd/Opt)" en:@"Mac Keyboard Layout (Cmd/Opt)"]
                                                target:self action:@selector(onToggleMacKeys:)];
        macChk.state = (_snap.pogoMacKeys != 0) ? NSControlStateValueOn : NSControlStateValueOff;
        macChk.font = [NSFont systemFontOfSize:11.0];
        macChk.frame = NSMakeRect(10.0, cy + 2.0, fullW - 20.0, 18.0);
        [card addSubview:macChk];
        cy += 22.0;
    }

    NSButton *oskFocusChk = [NSButton checkboxWithTitle:[self L:@"软键盘随输入框焦点自动升降" en:@"Auto-show keyboard on text focus"]
                                                 target:self action:@selector(onToggleOskFocus:)];
    oskFocusChk.state = _ctrl.oskFocusMode ? NSControlStateValueOn : NSControlStateValueOff;
    oskFocusChk.font = [NSFont systemFontOfSize:11.0];
    oskFocusChk.frame = NSMakeRect(10.0, cy + 2.0, fullW - 20.0, 18.0);
    [card addSubview:oskFocusChk];
    cy += 26.0;

    card.frame = NSMakeRect(kCaihongOuterPad, y, fullW, cy + 4.0);
    [_contentView addSubview:card];
    return y + cy + 4.0 + kCaihongCardGap;
}

- (CGFloat)addSegmentRowTitle:(NSString *)title
                       labels:(NSArray<NSString *> *)labels
                     selected:(NSInteger)selected
                       action:(SEL)action
                       toCard:(NSView *)card
                          atY:(CGFloat)y
                        width:(CGFloat)fullW {
    NSTextField *lbl = CaihongMakeLabel(title, [NSFont systemFontOfSize:10.5 weight:NSFontWeightMedium],
                                        [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    lbl.frame = NSMakeRect(10.0, y + 4.0, 74.0, 15.0);
    [card addSubview:lbl];

    NSSegmentedControl *seg = [NSSegmentedControl segmentedControlWithLabels:labels
                                                                trackingMode:NSSegmentSwitchTrackingSelectOne
                                                                      target:self
                                                                      action:action];
    seg.controlSize = NSControlSizeSmall;
    seg.font = [NSFont monospacedDigitSystemFontOfSize:10.0 weight:NSFontWeightMedium];
    seg.selectedSegment = (selected >= 0 && (NSUInteger)selected < labels.count) ? selected : -1;
    seg.frame = NSMakeRect(86.0, y, fullW - 96.0, 22.0);
    [card addSubview:seg];
    return y + 27.0;
}

- (CGFloat)buildUpdateCardAtY:(CGFloat)y width:(CGFloat)fullW {
    CaihongBentoCardView *card = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 88.0)];
    CGFloat cy = 9.0;

    NSString *statusTitle = [self L:@"系统更新与维护" en:@"Updates & Maintenance"];
    if (_ctrl.updatingOnline || _ctrl.otaRunState == 1) {
        statusTitle = [self L:@"正在从 GitHub 在线更新…" en:@"Updating from GitHub…"];
    } else if (_ctrl.otaRunState == 2) {
        statusTitle = [self L:@"更新已完成，待重启生效" en:@"Update Ready to Restart"];
    } else if (_ctrl.otaRunState == 3 || _ctrl.otaRunState == 4) {
        statusTitle = [self L:@"更新已暂停（可断点续传）" en:@"Update Paused (Resumable)"];
    } else if (_ctrl.checkingUpdate) {
        statusTitle = [self L:@"正在检查 GitHub Releases…" en:@"Checking GitHub Releases…"];
    } else if (_ctrl.updateState == PAD_UPDATE_STATE_AVAILABLE && _checkedTag.length > 0) {
        statusTitle = [NSString stringWithFormat:[self L:@"发现新版本 %@" en:@"Update Available: %@"], _checkedTag];
    } else if (_ctrl.updateState == PAD_UPDATE_STATE_UP_TO_DATE && _checkedTag.length > 0) {
        statusTitle = [NSString stringWithFormat:[self L:@"已是最新（%@）" en:@"Up to Date (%@)"], _checkedTag];
    }

    NSTextField *hdr = CaihongMakeLabel(statusTitle, [NSFont systemFontOfSize:11.0 weight:NSFontWeightSemibold],
                                        [NSColor labelColor], NSTextAlignmentLeft);
    hdr.frame = NSMakeRect(10.0, cy, fullW - 140.0, 16.0);
    [card addSubview:hdr];

    /* 接收预览版更新 (Beta) 开关 */
    NSButton *betaChk = [NSButton checkboxWithTitle:[self L:@"预览版 (Beta)" en:@"Beta Channel"]
                                             target:self action:@selector(onToggleBetaChannel:)];
    betaChk.state = _ctrl.allowPrerelease ? NSControlStateValueOn : NSControlStateValueOff;
    betaChk.font = [NSFont systemFontOfSize:10.5 weight:NSFontWeightMedium];
    betaChk.frame = NSMakeRect(fullW - 122.0, cy - 1.0, 114.0, 18.0);
    [card addSubview:betaChk];
    cy += 22.0;

    /* GitHub OTA 实时下载/安装进度条（运行中、暂停可续传与完成待重启均显示） */
    if (_ctrl.updatingOnline || _ctrl.otaRunState >= 1) {
        CaihongCapsuleBarView *otaBar = [[CaihongCapsuleBarView alloc] initWithFrame:NSMakeRect(10.0, cy, fullW - 20.0, 8.0)];
        otaBar.primaryFraction = (_ctrl.otaRunState == 2) ? 1.0 : fmax(0.04, fmin(1.0, (double)_ctrl.otaPercent / 100.0));
        otaBar.primaryColor = (_ctrl.otaRunState == 2)
            ? [NSColor systemGreenColor]
            : ((_ctrl.otaRunState == 3 || _ctrl.otaRunState == 4)
               ? [NSColor systemOrangeColor] : [NSColor controlAccentColor]);
        [card addSubview:otaBar];
        cy += 12.0;

        NSString *stageTxt = (_otaStage.length > 0)
            ? _otaStage
            : [NSString stringWithFormat:[self L:@"正在更新 (%d%%)…" en:@"Updating (%d%%)…"], _ctrl.otaPercent];
        NSTextField *stageLbl = CaihongMakeLabel(stageTxt, [NSFont systemFontOfSize:10.5 weight:NSFontWeightRegular],
                                                 [NSColor secondaryLabelColor], NSTextAlignmentLeft);
        stageLbl.frame = NSMakeRect(10.0, cy, fullW - 20.0, 15.0);
        [card addSubview:stageLbl];
        cy += 20.0;
    }

    CGFloat btnW = (fullW - 20.0 - 8.0) * 0.5;
    BOOL canUpgrade = (_ctrl.updateState == PAD_UPDATE_STATE_AVAILABLE && _checkedTag.length > 0);
    BOOL hasBoardState = (_ctrl.updatingOnline || _ctrl.otaRunState >= 1);
    CaihongActionButton *updBtn = [[CaihongActionButton alloc] initWithFrame:NSMakeRect(10.0, cy, btnW, 26.0)];
    updBtn.bordered = NO;
    updBtn.emphasizedStyle = (hasBoardState || canUpgrade);
    updBtn.enabled = hasBoardState || !_ctrl.checkingUpdate;
    if (_ctrl.updatingOnline || _ctrl.otaRunState == 1) {
        updBtn.buttonText = [self L:@"打开更新看板" en:@"Open Progress"];
        updBtn.action = @selector(onShowUpdateWindow:);
    } else if (_ctrl.otaRunState == 2) {
        updBtn.buttonText = [self L:@"查看结果 / 重启" en:@"View & Restart"];
        updBtn.action = @selector(onShowUpdateWindow:);
    } else if (_ctrl.otaRunState == 3 || _ctrl.otaRunState == 4) {
        updBtn.buttonText = [self L:@"查看 / 继续重试" en:@"Resume Update"];
        updBtn.action = @selector(onShowUpdateWindow:);
    } else if (canUpgrade) {
        updBtn.buttonText = [self L:@"立即在线升级" en:@"Upgrade Now"];
        updBtn.action = @selector(onOnlineUpgrade:);
    } else {
        updBtn.buttonText = [self L:@"检查 GitHub 更新" en:@"Check Updates"];
        updBtn.action = @selector(onCheckUpdates:);
    }
    updBtn.target = self;
    [card addSubview:updBtn];

    CaihongActionButton *diagBtn = [[CaihongActionButton alloc] initWithFrame:NSMakeRect(10.0 + btnW + 8.0, cy, btnW, 26.0)];
    diagBtn.bordered = NO;
    diagBtn.buttonText = [self L:@"导出诊断报告" en:@"Export Diagnostics"];
    diagBtn.target = self;
    diagBtn.action = @selector(onExportDiagnostics:);
    [card addSubview:diagBtn];
    cy += 34.0;
    if (!hasBoardState) {
        CaihongActionButton *dashboard = [[CaihongActionButton alloc] initWithFrame:NSMakeRect(10.0, cy, fullW - 20.0, 26.0)];
        dashboard.bordered = NO;
        dashboard.buttonText = [self L:@"打开更新看板" en:@"Open Update Dashboard"];
        dashboard.target = self;
        dashboard.action = @selector(onShowUpdateWindow:);
        [card addSubview:dashboard];
        cy += 34.0;
    }

    card.frame = NSMakeRect(kCaihongOuterPad, y, fullW, cy);
    [_contentView addSubview:card];
    return y + cy + kCaihongCardGap;
}

- (CGFloat)buildBootSwitchCardAtY:(CGFloat)y width:(CGFloat)fullW {
    CaihongBentoCardView *card = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 80.0)];
    CGFloat cy = 9.0;

    NSTextField *hdr = CaihongMakeLabel([self L:@"系统切换与电源" en:@"Boot Switch & Power"],
                                        [NSFont systemFontOfSize:11.0 weight:NSFontWeightSemibold],
                                        [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    hdr.frame = NSMakeRect(10.0, cy, fullW - 20.0, 15.0);
    [card addSubview:hdr];
    cy += 20.0;

    if (!_ctrl.bootStatusKnown) {
        NSTextField *unknown = CaihongMakeLabel([self L:@"暂时无法读取下次启动目标" en:@"Next boot target unavailable"],
            [NSFont systemFontOfSize:10.5], [NSColor secondaryLabelColor], NSTextAlignmentLeft);
        unknown.frame = NSMakeRect(10.0, cy, fullW - 20.0, 16.0);
        [card addSubview:unknown];
        cy += 20.0;
    } else if (_hasPendingBoot) {
        NSTextField *pendLbl = CaihongMakeLabel(
            [NSString stringWithFormat:[self L:@"下次启动：%@" en:@"Next Boot: %@"], _nextBootLabel ?: @"macOS"],
            [NSFont systemFontOfSize:10.5 weight:NSFontWeightSemibold],
            [NSColor controlAccentColor], NSTextAlignmentLeft);
        pendLbl.frame = NSMakeRect(10.0, cy + 3.0, fullW - 118.0, 16.0);
        [card addSubview:pendLbl];

        CaihongActionButton *cancelBtn = [[CaihongActionButton alloc] initWithFrame:NSMakeRect(fullW - 104.0, cy, 94.0, 22.0)];
        cancelBtn.bordered = NO;
        cancelBtn.buttonText = [self L:@"恢复默认" en:@"Reset Default"];
        cancelBtn.target = self;
        cancelBtn.action = @selector(onClearNextBoot:);
        [card addSubview:cancelBtn];
        cy += 28.0;
    }

    const CGFloat gap = 6.0;
    const CGFloat btnW = (fullW - 20.0 - gap * 3.0) / 4.0;
    NSArray<NSDictionary *> *btns = @[
        @{ @"t": @"Android", @"sel": @"onBootAndroid:", @"d": @(NO) },
        @{ @"t": [self L:@"UEFI 菜单" en:@"Boot Menu"], @"sel": @"onBootMenu:", @"d": @(NO) },
        @{ @"t": @"Fastboot", @"sel": @"onBootFastboot:", @"d": @(NO) },
        @{ @"t": [self L:@"关机" en:@"Shut Down"], @"sel": @"onShutdown:", @"d": @(YES) },
    ];
    for (NSUInteger i = 0; i < btns.count; ++i) {
        CaihongActionButton *b = [[CaihongActionButton alloc]
            initWithFrame:NSMakeRect(10.0 + i * (btnW + gap), cy, btnW, 27.0)];
        b.bordered = NO;
        b.buttonText = btns[i][@"t"];
        b.destructiveStyle = [btns[i][@"d"] boolValue];
        b.target = self;
        b.action = NSSelectorFromString(btns[i][@"sel"]);
        [card addSubview:b];
    }
    cy += 36.0;

    card.frame = NSMakeRect(kCaihongOuterPad, y, fullW, cy);
    [_contentView addSubview:card];
    return y + cy + kCaihongCardGap;
}

- (CGFloat)buildCustomizeSectionAtY:(CGFloat)y width:(CGFloat)fullW {
    CaihongBentoCardView *card = [[CaihongBentoCardView alloc] initWithFrame:NSMakeRect(kCaihongOuterPad, y, fullW, 240.0)];
    CGFloat cy = 10.0;

    NSTextField *hdr = CaihongMakeLabel([self L:@"自定义状态栏微件与刷新策略" en:@"Customize Menu Bar & Refresh"],
                                        [NSFont systemFontOfSize:11.5 weight:NSFontWeightSemibold],
                                        [NSColor labelColor], NSTextAlignmentLeft);
    hdr.frame = NSMakeRect(10.0, cy, fullW - 20.0, 16.0);
    [card addSubview:hdr];
    cy += 24.0;

    _chkLiveBar = [NSButton checkboxWithTitle:[self L:@"在顶栏显示实时指标微件" en:@"Show live telemetry in menu bar"]
                                       target:self action:@selector(onCustomizeChanged:)];
    _chkLiveBar.state = _ctrl.barPrefs.liveBarEnabled ? NSControlStateValueOn : NSControlStateValueOff;
    _chkLiveBar.frame = NSMakeRect(10.0, cy, fullW - 20.0, 18.0);
    [card addSubview:_chkLiveBar];
    cy += 22.0;

    _chkBarPower = [NSButton checkboxWithTitle:[self L:@"显示整机功耗 / 快充功率" en:@"Show Power / Charging Watts"]
                                        target:self action:@selector(onCustomizeChanged:)];
    _chkBarPower.state = _ctrl.barPrefs.showPower ? NSControlStateValueOn : NSControlStateValueOff;
    _chkBarPower.frame = NSMakeRect(22.0, cy, fullW - 32.0, 18.0);
    [card addSubview:_chkBarPower];
    cy += 21.0;

    _chkBarTemp = [NSButton checkboxWithTitle:[self L:@"显示芯片实时温度" en:@"Show CPU Temperature"]
                                       target:self action:@selector(onCustomizeChanged:)];
    _chkBarTemp.state = _ctrl.barPrefs.showTemp ? NSControlStateValueOn : NSControlStateValueOff;
    _chkBarTemp.frame = NSMakeRect(22.0, cy, fullW - 32.0, 18.0);
    [card addSubview:_chkBarTemp];
    cy += 21.0;

    _chkBarCpu = [NSButton checkboxWithTitle:[self L:@"显示 CPU 占用率" en:@"Show CPU Usage"]
                                      target:self action:@selector(onCustomizeChanged:)];
    _chkBarCpu.state = _ctrl.barPrefs.showCpu ? NSControlStateValueOn : NSControlStateValueOff;
    _chkBarCpu.frame = NSMakeRect(22.0, cy, fullW - 32.0, 18.0);
    [card addSubview:_chkBarCpu];
    cy += 21.0;

    _chkBarMem = [NSButton checkboxWithTitle:[self L:@"显示内存占用率" en:@"Show Memory Usage"]
                                      target:self action:@selector(onCustomizeChanged:)];
    _chkBarMem.state = _ctrl.barPrefs.showMemory ? NSControlStateValueOn : NSControlStateValueOff;
    _chkBarMem.frame = NSMakeRect(22.0, cy, fullW - 32.0, 18.0);
    [card addSubview:_chkBarMem];
    cy += 21.0;

    _chkBarNet = [NSButton checkboxWithTitle:[self L:@"显示实时网络速率" en:@"Show Live Network Speed"]
                                      target:self action:@selector(onCustomizeChanged:)];
    _chkBarNet.state = _ctrl.barPrefs.showNetwork ? NSControlStateValueOn : NSControlStateValueOff;
    _chkBarNet.frame = NSMakeRect(22.0, cy, fullW - 32.0, 18.0);
    [card addSubview:_chkBarNet];
    cy += 21.0;

    _chkBarNetDual = [NSButton checkboxWithTitle:[self L:@"网速使用上下行双排紧凑视图" en:@"Use dual-row compact network speed"]
                                          target:self action:@selector(onCustomizeChanged:)];
    _chkBarNetDual.state = _ctrl.barPrefs.netDualRow ? NSControlStateValueOn : NSControlStateValueOff;
    _chkBarNetDual.frame = NSMakeRect(22.0, cy, fullW - 32.0, 18.0);
    [card addSubview:_chkBarNetDual];
    cy += 24.0;

    _chkExpandDefault = [NSButton checkboxWithTitle:[self L:@"默认展开全部硬件参数抽屉" en:@"Expand full hardware specs by default"]
                                             target:self action:@selector(onCustomizeChanged:)];
    _chkExpandDefault.state = _ctrl.expandDetails ? NSControlStateValueOn : NSControlStateValueOff;
    _chkExpandDefault.frame = NSMakeRect(10.0, cy, fullW - 20.0, 18.0);
    [card addSubview:_chkExpandDefault];
    cy += 26.0;

    NSTextField *refLbl = CaihongMakeLabel([self L:@"后台刷新间隔" en:@"Bar Refresh"],
                                           [NSFont systemFontOfSize:10.5 weight:NSFontWeightMedium],
                                           [NSColor secondaryLabelColor], NSTextAlignmentLeft);
    refLbl.frame = NSMakeRect(10.0, cy + 4.0, 84.0, 15.0);
    [card addSubview:refLbl];

    _segRefresh = [NSSegmentedControl segmentedControlWithLabels:@[@"1s", @"2s", @"3s", @"5s"]
                                                    trackingMode:NSSegmentSwitchTrackingSelectOne
                                                          target:self
                                                          action:@selector(onCustomizeChanged:)];
    _segRefresh.controlSize = NSControlSizeSmall;
    NSInteger rSel = (_ctrl.refreshIntervalSec <= 1.2) ? 0
        : (_ctrl.refreshIntervalSec <= 2.5 ? 1 : (_ctrl.refreshIntervalSec <= 4.0 ? 2 : 3));
    _segRefresh.selectedSegment = rSel;
    _segRefresh.frame = NSMakeRect(96.0, cy, fullW - 106.0, 22.0);
    [card addSubview:_segRefresh];
    cy += 34.0;

    CaihongActionButton *doneBtn = [[CaihongActionButton alloc] initWithFrame:NSMakeRect(10.0, cy, fullW - 20.0, 27.0)];
    doneBtn.bordered = NO;
    doneBtn.emphasizedStyle = YES;
    doneBtn.buttonText = [self L:@"完成并返回面板" en:@"Done"];
    doneBtn.target = self;
    doneBtn.action = @selector(onToggleCustomize:);
    [card addSubview:doneBtn];
    cy += 36.0;

    card.frame = NSMakeRect(kCaihongOuterPad, y, fullW, cy);
    [_contentView addSubview:card];
    return y + cy + kCaihongCardGap;
}

/* ============================================================================
 * 交互事件转发至 PadCompanionController
 * ============================================================================ */

- (void)onRefreshNow:(id)sender { (void)sender; [self.delegate popoverRequestRefreshNow]; }
- (void)onShowClassicMenu:(NSView *)sender { [self.delegate popoverRequestShowClassicMenuFromView:sender]; }
- (void)onToggleCustomize:(id)sender { (void)sender; [self setCustomizeMode:!_customizeMode]; [self.delegate popoverRequestRefreshNow]; }
- (void)onToggleExpandDetails:(id)sender { (void)sender; [self.delegate popoverSetExpandDetails:!_ctrl.expandDetails]; }
- (void)onTileAutoRotate:(id)sender { (void)sender; [self.delegate popoverToggleAutoRotate]; }
- (void)onTileKeepAwake:(id)sender { (void)sender; [self.delegate popoverToggleKeepAwake]; }
- (void)onTileOsk:(id)sender { (void)sender; [self.delegate popoverToggleOsk]; }
- (void)onTileReverseMouse:(id)sender { (void)sender; [self.delegate popoverToggleReverseMouse]; }
- (void)onTileReverseTrackpad:(id)sender { (void)sender; [self.delegate popoverToggleReverseTrackpad]; }
- (void)onToggleMacKeys:(id)sender { (void)sender; [self.delegate popoverToggleMacKeys]; }
- (void)onToggleOskFocus:(id)sender { (void)sender; [self.delegate popoverToggleOskFocusMode]; }
- (void)onToggleBetaChannel:(id)sender { (void)sender; [self.delegate popoverToggleBetaChannel]; }
- (void)onCheckUpdates:(id)sender { (void)sender; [self.delegate popoverCheckUpdatesNow]; }
- (void)onOnlineUpgrade:(id)sender { (void)sender; [self.delegate popoverOnlineUpgradeNow]; }
- (void)onShowUpdateWindow:(id)sender { (void)sender; [self.delegate popoverShowUpdateWindow]; }
- (void)onExportDiagnostics:(id)sender { (void)sender; [self.delegate popoverExportDiagnostics]; }
- (void)onBootAndroid:(id)sender { (void)sender; [self.delegate popoverRestartToTarget:@"android"]; }
- (void)onBootMenu:(id)sender { (void)sender; [self.delegate popoverRestartToTarget:@"menu"]; }
- (void)onBootFastboot:(id)sender { (void)sender; [self.delegate popoverRestartToTarget:@"fastboot"]; }
- (void)onClearNextBoot:(id)sender { (void)sender; [self.delegate popoverClearNextBootTarget]; }
- (void)onShutdown:(id)sender { (void)sender; [self.delegate popoverRequestShutdown]; }

- (void)onTileTorch:(id)sender {
    (void)sender;
    int next = opd2404_torch_next_toggle_percent(_snap.torchPct, 50);
    [self.delegate popoverSetTorchPercent:next];
}

- (void)onTileNightShift:(id)sender {
    (void)sender;
    int next = (_snap.nightShiftKelvin > 0) ? 0 : 3800;
    [self.delegate popoverSetNightShiftKelvin:next];
}

- (void)onTileChargeLimit:(id)sender {
    (void)sender;
    int next = (_snap.chargeLimitPct < 100) ? 100 : 80;
    [self.delegate popoverSetChargeLimitPercent:next];
}

- (void)onSegPanelHzChanged:(NSSegmentedControl *)sender {
    static const int kPresets[] = { 0, 30, 60, 120, 144 };
    NSInteger idx = sender.selectedSegment;
    if (idx >= 0 && idx < 5) [self.delegate popoverSetPanelHz:kPresets[idx]];
}

- (void)onSegPanelMinChanged:(NSSegmentedControl *)sender {
    static const int kPresets[] = { 30, 60, 120 };
    NSInteger idx = sender.selectedSegment;
    if (idx >= 0 && idx < 3) [self.delegate popoverSetPanelAutoMinHz:kPresets[idx]];
}

- (void)onSegTorchChanged:(NSSegmentedControl *)sender {
    static const int kPresets[5] = { 0, 25, 50, 75, 100 };
    NSInteger idx = sender.selectedSegment;
    if (idx >= 0 && idx < 5) [self.delegate popoverSetTorchPercent:kPresets[idx]];
}

- (void)onSegNightShiftChanged:(NSSegmentedControl *)sender {
    static const int kPresets[4] = { 0, 4800, 3800, 3000 };
    NSInteger idx = sender.selectedSegment;
    if (idx >= 0 && idx < 4) [self.delegate popoverSetNightShiftKelvin:kPresets[idx]];
}

- (void)onSegChargeLimitChanged:(NSSegmentedControl *)sender {
    static const int kPresets[3] = { 80, 90, 100 };
    NSInteger idx = sender.selectedSegment;
    if (idx >= 0 && idx < 3) [self.delegate popoverSetChargeLimitPercent:kPresets[idx]];
}

- (void)onCustomizeChanged:(id)sender {
    (void)sender;
    CaihongBarDisplayPrefs prefs = _ctrl.barPrefs;
    prefs.liveBarEnabled = (_chkLiveBar.state == NSControlStateValueOn);
    prefs.showPower = (_chkBarPower.state == NSControlStateValueOn);
    prefs.showTemp = (_chkBarTemp.state == NSControlStateValueOn);
    prefs.showCpu = (_chkBarCpu.state == NSControlStateValueOn);
    prefs.showMemory = (_chkBarMem.state == NSControlStateValueOn);
    prefs.showNetwork = (_chkBarNet.state == NSControlStateValueOn);
    prefs.netDualRow = (_chkBarNetDual.state == NSControlStateValueOn);

    static const double kRefSecs[4] = { 1.0, 2.0, 3.0, 5.0 };
    NSInteger rIdx = _segRefresh.selectedSegment;
    double sec = (rIdx >= 0 && rIdx < 4) ? kRefSecs[rIdx] : 2.0;

    BOOL expanded = _chkExpandDefault.state == NSControlStateValueOn;
    if (expanded != _ctrl.expandDetails) [self.delegate popoverSetExpandDetails:expanded];
    [self.delegate popoverUpdateBarPrefs:prefs refreshSec:sec];
}

@end

#endif /* OPD2404_CAIHONG_STATUS_POPOVER_H */
