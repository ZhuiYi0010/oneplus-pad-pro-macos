// SPDX-License-Identifier: BSD-2-Clause-Patent
// Liquid Glass 非激活悬浮面板、原生 NSGlassEffectView 动态探测、按键放大气泡与无焦点变体/形态菜单实现。
#import "PadLiquidGlass.h"

#import <CoreGraphics/CoreGraphics.h>
#include <cmath>

using namespace pad::osk;

NSColor *PadColorFromRGBA(const RGBA &c) {
    return [NSColor colorWithSRGBRed:(CGFloat)c.r green:(CGFloat)c.g blue:(CGFloat)c.b alpha:(CGFloat)c.a];
}

CGColorRef PadCreateCGColorFromRGBA(const RGBA &c) {
    CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    const CGFloat comps[4] = {(CGFloat)c.r, (CGFloat)c.g, (CGFloat)c.b, (CGFloat)c.a};
    CGColorRef col = CGColorCreate(cs, comps);
    CGColorSpaceRelease(cs);
    return col;
}

NSImage *PadRenderSFSymbol(NSString *symbolName,
                           CGFloat pointSize,
                           NSFontWeight weight,
                           NSColor *tintColor) {
    if (!symbolName.length) return nil;
    NSImage *raw = [NSImage imageWithSystemSymbolName:symbolName accessibilityDescription:symbolName];
    if (!raw) return nil;
    NSImageSymbolConfiguration *sizeCfg =
        [NSImageSymbolConfiguration configurationWithPointSize:pointSize weight:weight];
    NSImageSymbolConfiguration *colorCfg =
        [NSImageSymbolConfiguration configurationWithHierarchicalColor:tintColor];
    NSImageSymbolConfiguration *merged = [sizeCfg configurationByApplyingConfiguration:colorCfg];
    return [raw imageWithSymbolConfiguration:merged] ?: raw;
}

#pragma mark - PadNonActivatingPanel

@implementation PadNonActivatingPanel

- (instancetype)initWithContentRect:(NSRect)contentRect
                          styleMask:(NSWindowStyleMask)style
                            backing:(NSBackingStoreType)backingStoreType
                              defer:(BOOL)flag {
    (void)style;
    const NSWindowStyleMask enforced = NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel;
    self = [super initWithContentRect:contentRect
                            styleMask:enforced
                              backing:backingStoreType
                                defer:flag];
    if (self) {
        self.level = (NSWindowLevel)CGWindowLevelForKey(kCGAssistiveTechHighWindowLevelKey);
        self.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces |
                                  NSWindowCollectionBehaviorFullScreenAuxiliary |
                                  NSWindowCollectionBehaviorStationary |
                                  NSWindowCollectionBehaviorIgnoresCycle;
        self.hidesOnDeactivate = NO;
        self.animationBehavior = NSWindowAnimationBehaviorNone;
        self.opaque = NO;
        self.backgroundColor = NSColor.clearColor;
        self.hasShadow = YES;
        self.movableByWindowBackground = NO;
    }
    return self;
}

- (BOOL)canBecomeKeyWindow {
    return NO;
}

- (BOOL)canBecomeMainWindow {
    return NO;
}

@end

#pragma mark - PadLiquidGlassBackdropView

@implementation PadLiquidGlassBackdropView {
    NSVisualEffectView *_effectView;
    NSView *_nativeGlassView;
    NSView *_contentContainer;
    NSView *_washView;
    BOOL _usingNativeGlassEffectView;
}

- (instancetype)initWithFrame:(NSRect)frameRect {
    self = [super initWithFrame:frameRect];
    if (self) {
        self.wantsLayer = YES;
        self.layer.cornerCurve = kCACornerCurveContinuous;
        self.layer.masksToBounds = YES;

        // 统一透明内容容器：所有子视图均置于此容器内，确保 NSGlassEffectView 正确托管 contentView
        _contentContainer = [[NSView alloc] initWithFrame:self.bounds];
        _contentContainer.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        _contentContainer.wantsLayer = YES;
        _contentContainer.layer.cornerCurve = kCACornerCurveContinuous;
        _contentContainer.layer.masksToBounds = YES;

        // 透射率补偿半透明洗色层 + 0.5 pt 连续高光内描边
        _washView = [[NSView alloc] initWithFrame:_contentContainer.bounds];
        _washView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        _washView.wantsLayer = YES;
        _washView.layer.cornerCurve = kCACornerCurveContinuous;
        _washView.layer.masksToBounds = YES;
        _washView.layer.borderWidth = 0.5;
        [_contentContainer addSubview:_washView];

        // 优先探测 macOS 27 原生 NSGlassEffectView，并将内容容器设为 contentView（不再叠加冲突的 NSVisualEffectView）
        Class glassCls = NSClassFromString(@"NSGlassEffectView");
        SEL setContentSel = NSSelectorFromString(@"setContentView:");
        if (glassCls && [glassCls isSubclassOfClass:[NSView class]]) {
            NSView *gv = [[glassCls alloc] initWithFrame:self.bounds];
            if (gv && [gv respondsToSelector:setContentSel]) {
                gv.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
                gv.wantsLayer = YES;
                gv.layer.cornerCurve = kCACornerCurveContinuous;
                gv.layer.masksToBounds = YES;
                SEL setStyleSel = NSSelectorFromString(@"setStyle:");
                if ([gv respondsToSelector:setStyleSel]) {
                    NSMethodSignature *sig = [gv methodSignatureForSelector:setStyleSel];
                    if (sig && sig.numberOfArguments == 3) {
                        NSInvocation *inv = [NSInvocation invocationWithMethodSignature:sig];
                        [inv setTarget:gv];
                        [inv setSelector:setStyleSel];
                        NSInteger style = 0; // NSGlassEffectViewStyleRegular
                        [inv setArgument:&style atIndex:2];
                        [inv invoke];
                    }
                }
                NSMethodSignature *contentSig = [gv methodSignatureForSelector:setContentSel];
                if (contentSig && contentSig.numberOfArguments == 3) {
                    NSInvocation *contentInv = [NSInvocation invocationWithMethodSignature:contentSig];
                    [contentInv setTarget:gv];
                    [contentInv setSelector:setContentSel];
                    NSView *container = _contentContainer;
                    [contentInv setArgument:&container atIndex:2];
                    [contentInv invoke];
                    _nativeGlassView = gv;
                    _usingNativeGlassEffectView = YES;
                    [self addSubview:gv];
                }
            }
        }

        // 回退基底层：原生 NSGlassEffectView 不可用时采用 HUD NSVisualEffectView（behindWindow + active）
        if (!_nativeGlassView) {
            _effectView = [[NSVisualEffectView alloc] initWithFrame:self.bounds];
            _effectView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
            _effectView.blendingMode = NSVisualEffectBlendingModeBehindWindow;
            _effectView.material = NSVisualEffectMaterialHUDWindow;
            _effectView.state = NSVisualEffectStateActive;
            _effectView.wantsLayer = YES;
            _effectView.layer.cornerCurve = kCACornerCurveContinuous;
            _effectView.layer.masksToBounds = YES;
            [self addSubview:_effectView];
            [_effectView addSubview:_contentContainer];
        }

        [self configureDark:YES floating:NO cornerRadius:Geometry::kDockedCornerRadius];
    }
    return self;
}

- (BOOL)usingNativeGlassEffectView {
    return _usingNativeGlassEffectView;
}

- (NSView *)contentContainer {
    return _contentContainer;
}

- (void)addContentSubview:(NSView *)subview {
    if (!subview) return;
    [_contentContainer addSubview:subview];
}

- (void)configureDark:(BOOL)isDark floating:(BOOL)isFloating cornerRadius:(CGFloat)cornerRadius {
    const KbdPalette pal = KbdPalette::resolve(isDark, isFloating);
    const BOOL reduceTrans = NSWorkspace.sharedWorkspace.accessibilityDisplayShouldReduceTransparency;
    const RGBA wash = KbdPalette::computeBackdropWash(pal.backdropTint, reduceTrans);

    NSAppearance *app = [NSAppearance appearanceNamed:isDark ? NSAppearanceNameDarkAqua : NSAppearanceNameAqua];
    self.layer.cornerRadius = cornerRadius;
    _contentContainer.layer.cornerRadius = cornerRadius;

    if (_effectView) {
        _effectView.appearance = app;
        _effectView.layer.cornerRadius = cornerRadius;
    }

    if (_nativeGlassView) {
        _nativeGlassView.appearance = app;
        _nativeGlassView.layer.cornerRadius = cornerRadius;
        SEL setCornerSel = NSSelectorFromString(@"setCornerRadius:");
        if ([_nativeGlassView respondsToSelector:setCornerSel]) {
            NSMethodSignature *sig = [_nativeGlassView methodSignatureForSelector:setCornerSel];
            if (sig && sig.numberOfArguments == 3) {
                NSInvocation *inv = [NSInvocation invocationWithMethodSignature:sig];
                [inv setTarget:_nativeGlassView];
                [inv setSelector:setCornerSel];
                CGFloat r = cornerRadius;
                [inv setArgument:&r atIndex:2];
                [inv invoke];
            }
        }
        SEL setTintSel = NSSelectorFromString(@"setTintColor:");
        if ([_nativeGlassView respondsToSelector:setTintSel]) {
            NSMethodSignature *sig = [_nativeGlassView methodSignatureForSelector:setTintSel];
            if (sig && sig.numberOfArguments == 3) {
                NSInvocation *inv = [NSInvocation invocationWithMethodSignature:sig];
                [inv setTarget:_nativeGlassView];
                [inv setSelector:setTintSel];
                NSColor *tint = PadColorFromRGBA(RGBA{
                    pal.backdropTint.r, pal.backdropTint.g, pal.backdropTint.b,
                    reduceTrans ? 0.92 : (isDark ? 0.24 : 0.30)
                });
                [inv setArgument:&tint atIndex:2];
                [inv invoke];
            }
        }
    }

    _washView.layer.cornerRadius = cornerRadius;
    CGColorRef bg = PadCreateCGColorFromRGBA(wash);
    CGColorRef border = PadCreateCGColorFromRGBA(RGBA{1.0, 1.0, 1.0, isDark ? 0.14 : 0.42});
    _washView.layer.backgroundColor = bg;
    _washView.layer.borderColor = border;
    CGColorRelease(bg);
    CGColorRelease(border);
}

@end

#pragma mark - PadKeyCalloutPanel（点击穿透放大气泡）

@interface PadCalloutLayerView : NSView
- (void)renderText:(NSString *)text isFlick:(BOOL)isFlick isDark:(BOOL)isDark;
@end

@implementation PadCalloutLayerView {
    CALayer *_bubbleLayer;
    NSCache<NSString *, id> *_imageCache;
}

- (instancetype)initWithFrame:(NSRect)frameRect {
    self = [super initWithFrame:frameRect];
    if (self) {
        self.wantsLayer = YES;
        self.layer.backgroundColor = nil;
        _bubbleLayer = [CALayer layer];
        _bubbleLayer.contentsGravity = kCAGravityResize;
        _bubbleLayer.actions = @{
            @"position": [NSNull null],
            @"bounds": [NSNull null],
            @"contents": [NSNull null],
            @"hidden": [NSNull null],
        };
        [self.layer addSublayer:_bubbleLayer];
        _imageCache = [NSCache new];
        _imageCache.countLimit = 96;
    }
    return self;
}

- (void)layout {
    [super layout];
    _bubbleLayer.frame = self.bounds;
}

- (void)renderText:(NSString *)text isFlick:(BOOL)isFlick isDark:(BOOL)isDark {
    const CGFloat scale = MAX(1.0, self.window.backingScaleFactor ?: 2.0);
    const NSSize sz = self.bounds.size;
    if (sz.width < 4 || sz.height < 4) return;
    NSString *cacheKey = [NSString stringWithFormat:@"%@|%d|%d|%.0fx%.0f@%.0f",
                          text, isFlick ? 1 : 0, isDark ? 1 : 0, sz.width, sz.height, scale * 10.0];
    id cached = [_imageCache objectForKey:cacheKey];
    if (!cached) {
        const size_t pxW = (size_t)std::max(1.0, std::round(sz.width * scale));
        const size_t pxH = (size_t)std::max(1.0, std::round(sz.height * scale));
        CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
        CGContextRef ctx = CGBitmapContextCreate(
            NULL, pxW, pxH, 8, 0, cs,
            kCGImageAlphaPremultipliedFirst | kCGBitmapByteOrder32Little);
        CGColorSpaceRelease(cs);
        if (!ctx) return;

        CGContextScaleCTM(ctx, scale, scale);
        CGContextTranslateCTM(ctx, 0, sz.height);
        CGContextScaleCTM(ctx, 1.0, -1.0);
        CGContextSetAllowsAntialiasing(ctx, true);
        CGContextSetShouldAntialias(ctx, true);

        [NSGraphicsContext saveGraphicsState];
        [NSGraphicsContext setCurrentContext:[NSGraphicsContext graphicsContextWithCGContext:ctx flipped:YES]];

        const NSRect card = NSMakeRect(4, 4, sz.width - 8, sz.height - 8);
        NSBezierPath *path = [NSBezierPath bezierPathWithRoundedRect:card xRadius:12 yRadius:12];
        NSColor *fill = isFlick
            ? [NSColor colorWithSRGBRed:0.04 green:0.52 blue:1.0 alpha:0.96]
            : (isDark ? [NSColor colorWithSRGBRed:0.24 green:0.25 blue:0.28 alpha:0.97]
                      : [NSColor colorWithSRGBRed:0.99 green:0.99 blue:1.0 alpha:0.98]);
        [fill setFill];
        [path fill];

        NSColor *rim = isFlick
            ? [NSColor.whiteColor colorWithAlphaComponent:0.45]
            : (isDark ? [NSColor.whiteColor colorWithAlphaComponent:0.28]
                      : [NSColor.blackColor colorWithAlphaComponent:0.14]);
        [rim setStroke];
        path.lineWidth = 0.8;
        [path stroke];

        NSColor *fg = (isFlick || isDark) ? NSColor.whiteColor : [NSColor colorWithWhite:0.08 alpha:1.0];
        const CGFloat fontSize = text.length > 1 ? 20.0 : 28.0;
        NSDictionary *attrs = @{
            NSFontAttributeName: [NSFont systemFontOfSize:fontSize weight:isFlick ? NSFontWeightSemibold : NSFontWeightRegular],
            NSForegroundColorAttributeName: fg,
        };
        const NSSize tsz = [text sizeWithAttributes:attrs];
        [text drawAtPoint:NSMakePoint(std::round(NSMidX(card) - tsz.width * 0.5),
                                      std::round(NSMidY(card) - tsz.height * 0.5))
           withAttributes:attrs];

        [NSGraphicsContext restoreGraphicsState];
        CGImageRef cgImg = CGBitmapContextCreateImage(ctx);
        CGContextRelease(ctx);
        if (!cgImg) return;
        cached = CFBridgingRelease(cgImg);
        [_imageCache setObject:cached forKey:cacheKey];
    }

    _bubbleLayer.frame = self.bounds;
    _bubbleLayer.contentsScale = scale;
    _bubbleLayer.contents = cached;
}

@end

@implementation PadKeyCalloutPanel {
    PadNonActivatingPanel *_panel;
    PadCalloutLayerView *_view;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        const NSRect initRect = NSMakeRect(0, 0, 66, 72);
        _panel = [[PadNonActivatingPanel alloc] initWithContentRect:initRect
                                                          styleMask:0
                                                            backing:NSBackingStoreBuffered
                                                              defer:NO];
        _panel.level = (NSWindowLevel)(CGWindowLevelForKey(kCGAssistiveTechHighWindowLevelKey) + 2);
        _panel.ignoresMouseEvents = YES;
        _panel.hasShadow = YES;
        _view = [[PadCalloutLayerView alloc] initWithFrame:initRect];
        _panel.contentView = _view;
    }
    return self;
}

- (void)showText:(NSString *)text
         isFlick:(BOOL)isFlick
          isDark:(BOOL)isDark
  anchorInScreen:(NSRect)anchorRect {
    if (!text.length) return;
    const CGFloat w = MAX(60.0, anchorRect.size.width + 14.0);
    const CGFloat h = 68.0;
    const NSRect frame = NSMakeRect(std::round(NSMidX(anchorRect) - w * 0.5),
                                    std::round(NSMaxY(anchorRect) + 4.0),
                                    w, h);
    [_panel setFrame:frame display:NO];
    _view.frame = NSMakeRect(0, 0, w, h);
    [_view renderText:text isFlick:isFlick isDark:isDark];
    [_panel orderFrontRegardless];
}

- (void)hide {
    [_panel orderOut:nil];
}

@end

#pragma mark - PadVariantsPopoverPanel（无焦点长按变体选择条）

@interface PadVariantsStripView : NSView
- (void)setVariants:(const std::vector<KeyVariant> &)variants
      selectedIndex:(NSInteger)selectedIndex
             isDark:(BOOL)isDark;
- (void)setSelectedIndex:(NSInteger)selectedIndex;
@end

@implementation PadVariantsStripView {
    std::vector<KeyVariant> _variants;
    NSInteger _selectedIndex;
    BOOL _isDark;
}

- (BOOL)isFlipped { return YES; }
- (BOOL)isOpaque { return NO; }

- (void)setVariants:(const std::vector<KeyVariant> &)variants
      selectedIndex:(NSInteger)selectedIndex
             isDark:(BOOL)isDark {
    _variants = variants;
    _selectedIndex = selectedIndex;
    _isDark = isDark;
    self.needsDisplay = YES;
}

- (void)setSelectedIndex:(NSInteger)selectedIndex {
    if (_selectedIndex == selectedIndex) return;
    _selectedIndex = selectedIndex;
    self.needsDisplay = YES;
}

- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    const NSRect card = NSInsetRect(self.bounds, 4, 4);
    NSBezierPath *bg = [NSBezierPath bezierPathWithRoundedRect:card xRadius:14 yRadius:14];
    NSColor *fill = _isDark
        ? [NSColor colorWithSRGBRed:0.15 green:0.16 blue:0.18 alpha:0.95]
        : [NSColor colorWithSRGBRed:0.97 green:0.97 blue:0.98 alpha:0.97];
    [fill setFill];
    [bg fill];

    NSColor *stroke = _isDark
        ? [NSColor.whiteColor colorWithAlphaComponent:0.24]
        : [NSColor.blackColor colorWithAlphaComponent:0.14];
    [stroke setStroke];
    bg.lineWidth = 0.8;
    [bg stroke];

    const CGFloat cellW = 36.0;
    const CGFloat cellH = card.size.height - 10.0;
    const CGFloat startX = card.origin.x + 6.0;
    const CGFloat cellY = card.origin.y + 5.0;
    NSFont *font = [NSFont systemFontOfSize:19.0 weight:NSFontWeightMedium];

    for (NSInteger i = 0; i < (NSInteger)_variants.size(); ++i) {
        const NSRect r = NSMakeRect(startX + i * cellW, cellY, cellW - 2.0, cellH);
        const BOOL sel = (i == _selectedIndex);
        if (sel) {
            [[NSColor colorWithSRGBRed:0.04 green:0.52 blue:1.0 alpha:0.96] setFill];
            [[NSBezierPath bezierPathWithRoundedRect:r xRadius:9 yRadius:9] fill];
        }
        NSString *label = [NSString stringWithUTF8String:_variants[(size_t)i].display.c_str()] ?: @"";
        NSColor *fg = sel ? NSColor.whiteColor : (_isDark ? NSColor.whiteColor : [NSColor colorWithWhite:0.10 alpha:1.0]);
        NSDictionary *attrs = @{NSFontAttributeName: font, NSForegroundColorAttributeName: fg};
        const NSSize sz = [label sizeWithAttributes:attrs];
        [label drawAtPoint:NSMakePoint(std::round(NSMidX(r) - sz.width * 0.5),
                                       std::round(NSMidY(r) - sz.height * 0.5))
            withAttributes:attrs];
    }
}

@end

@implementation PadVariantsPopoverPanel {
    PadNonActivatingPanel *_panel;
    PadVariantsStripView *_view;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        _panel = [[PadNonActivatingPanel alloc] initWithContentRect:NSMakeRect(0, 0, 120, 56)
                                                          styleMask:0
                                                            backing:NSBackingStoreBuffered
                                                              defer:NO];
        _panel.level = (NSWindowLevel)(CGWindowLevelForKey(kCGAssistiveTechHighWindowLevelKey) + 3);
        _panel.ignoresMouseEvents = YES;
        _view = [[PadVariantsStripView alloc] initWithFrame:NSMakeRect(0, 0, 120, 56)];
        _panel.contentView = _view;
    }
    return self;
}

- (void)showVariants:(const std::vector<KeyVariant> &)variants
       selectedIndex:(NSInteger)selectedIndex
              isDark:(BOOL)isDark
      anchorInScreen:(NSRect)anchorRect {
    if (variants.empty()) return;
    const CGFloat w = (CGFloat)variants.size() * 36.0 + 20.0;
    const CGFloat h = 58.0;
    NSScreen *scr = NSScreen.mainScreen ?: NSScreen.screens.firstObject;
    CGFloat x = std::round(NSMidX(anchorRect) - w * 0.5);
    if (scr) {
        x = std::clamp(x, NSMinX(scr.frame) + 8.0, NSMaxX(scr.frame) - w - 8.0);
    }
    const CGFloat y = std::round(NSMaxY(anchorRect) + 6.0);
    [_panel setFrame:NSMakeRect(x, y, w, h) display:NO];
    _view.frame = NSMakeRect(0, 0, w, h);
    [_view setVariants:variants selectedIndex:selectedIndex isDark:isDark];
    [_panel orderFrontRegardless];
}

- (void)updateSelectedIndex:(NSInteger)selectedIndex {
    [_view setSelectedIndex:selectedIndex];
}

- (void)hide {
    [_panel orderOut:nil];
}

@end

#pragma mark - PadModeMenuPanel（长按收起键三形态切换菜单）

@interface PadModeMenuView : NSView
@property (nonatomic, assign) PresentationMode currentMode;
@property (nonatomic, assign) LandscapeStyle landscapeStyle;
@property (nonatomic, assign) BOOL isDark;
@property (nonatomic, copy, nullable) void (^onRowSelected)(NSInteger rowIndex);
@end

@implementation PadModeMenuView {
    NSInteger _hoverRow;
}

- (instancetype)initWithFrame:(NSRect)frameRect {
    self = [super initWithFrame:frameRect];
    if (self) {
        _hoverRow = -1;
        self.allowedTouchTypes = NSTouchTypeMaskDirect;
    }
    return self;
}

- (BOOL)isFlipped { return YES; }
- (BOOL)isOpaque { return NO; }
- (BOOL)acceptsFirstMouse:(NSEvent *)event { (void)event; return YES; }

- (NSInteger)rowAtPoint:(NSPoint)pt {
    const CGFloat y = pt.y - 8.0;
    if (y < 0) return -1;
    const NSInteger idx = (NSInteger)(y / 40.0);
    return (idx >= 0 && idx < 4) ? idx : -1;
}

- (void)mouseDown:(NSEvent *)event {
    const NSPoint pt = [self convertPoint:event.locationInWindow fromView:nil];
    _hoverRow = [self rowAtPoint:pt];
    self.needsDisplay = YES;
}

- (void)mouseUp:(NSEvent *)event {
    const NSPoint pt = [self convertPoint:event.locationInWindow fromView:nil];
    const NSInteger idx = [self rowAtPoint:pt];
    _hoverRow = -1;
    self.needsDisplay = YES;
    if (idx >= 0 && self.onRowSelected) self.onRowSelected(idx);
}

- (void)touchesBeganWithEvent:(NSEvent *)event {
    NSTouch *t = [event touchesMatchingPhase:NSTouchPhaseBegan inView:self].anyObject;
    if (!t) return;
    _hoverRow = [self rowAtPoint:[t locationInView:self]];
    self.needsDisplay = YES;
}

- (void)touchesEndedWithEvent:(NSEvent *)event {
    NSTouch *t = [event touchesMatchingPhase:NSTouchPhaseEnded inView:self].anyObject;
    const NSInteger idx = t ? [self rowAtPoint:[t locationInView:self]] : _hoverRow;
    _hoverRow = -1;
    self.needsDisplay = YES;
    if (idx >= 0 && self.onRowSelected) self.onRowSelected(idx);
}

- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    NSArray<NSDictionary *> *rows = @[
        @{
            @"sym": @"rectangle.bottomhalf.inset.filled",
            @"title": @"停靠底部全宽 / Docked",
            @"sel": @(_currentMode != PresentationMode::Floating),
        },
        @{
            @"sym": @"macwindow.on.rectangle",
            @"title": @"悬浮迷你键盘 / Floating",
            @"sel": @(_currentMode == PresentationMode::Floating),
        },
        @{
            @"sym": _landscapeStyle == LandscapeStyle::Pro ? @"keyboard.badge.ellipsis" : @"rectangle.grid.2x2",
            @"title": _landscapeStyle == LandscapeStyle::Pro ? @"切换舒适横屏 / Comfort" : @"切换 Pro 完整键盘 / Pro",
            @"sel": @NO,
        },
        @{
            @"sym": @"keyboard.chevron.compact.down",
            @"title": @"收起键盘 / Hide",
            @"sel": @NO,
        },
    ];

    NSColor *fg = _isDark ? NSColor.whiteColor : [NSColor colorWithWhite:0.10 alpha:1.0];
    NSColor *accent = [NSColor colorWithSRGBRed:0.04 green:0.52 blue:1.0 alpha:1.0];
    NSFont *font = [NSFont systemFontOfSize:13.5 weight:NSFontWeightMedium];

    for (NSInteger i = 0; i < (NSInteger)rows.count; ++i) {
        const NSRect r = NSMakeRect(8, 8 + i * 40, self.bounds.size.width - 16, 36);
        if (i == _hoverRow) {
            NSColor *hi = _isDark ? [NSColor.whiteColor colorWithAlphaComponent:0.16]
                                  : [NSColor.blackColor colorWithAlphaComponent:0.08];
            [hi setFill];
            [[NSBezierPath bezierPathWithRoundedRect:r xRadius:10 yRadius:10] fill];
        }
        const BOOL selected = [rows[(NSUInteger)i][@"sel"] boolValue];
        if (selected) {
            NSImage *chk = PadRenderSFSymbol(@"checkmark", 12, NSFontWeightSemibold, accent);
            if (chk) {
                [chk drawInRect:NSMakeRect(r.origin.x + 8, NSMidY(r) - 7, 14, 14)
                       fromRect:NSZeroRect
                      operation:NSCompositingOperationSourceOver
                       fraction:1.0
                 respectFlipped:YES
                          hints:nil];
            }
        }
        NSImage *icon = PadRenderSFSymbol(rows[(NSUInteger)i][@"sym"], 14, NSFontWeightRegular,
                                          selected ? accent : fg);
        if (icon) {
            const NSSize isz = icon.size;
            [icon drawInRect:NSMakeRect(r.origin.x + 28, std::round(NSMidY(r) - isz.height * 0.5), isz.width, isz.height)
                    fromRect:NSZeroRect
                   operation:NSCompositingOperationSourceOver
                    fraction:1.0
              respectFlipped:YES
                       hints:nil];
        }
        NSString *title = rows[(NSUInteger)i][@"title"];
        NSDictionary *attrs = @{NSFontAttributeName: font, NSForegroundColorAttributeName: fg};
        const NSSize tsz = [title sizeWithAttributes:attrs];
        [title drawAtPoint:NSMakePoint(r.origin.x + 54, std::round(NSMidY(r) - tsz.height * 0.5))
            withAttributes:attrs];
    }
}

@end

@implementation PadModeMenuPanel {
    PadNonActivatingPanel *_panel;
    PadLiquidGlassBackdropView *_backdrop;
    PadModeMenuView *_menuView;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        const NSRect rect = NSMakeRect(0, 0, 248, 176);
        _panel = [[PadNonActivatingPanel alloc] initWithContentRect:rect
                                                          styleMask:0
                                                            backing:NSBackingStoreBuffered
                                                              defer:NO];
        _panel.level = (NSWindowLevel)(CGWindowLevelForKey(kCGAssistiveTechHighWindowLevelKey) + 3);
        _backdrop = [[PadLiquidGlassBackdropView alloc] initWithFrame:rect];
        _backdrop.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        _menuView = [[PadModeMenuView alloc] initWithFrame:rect];
        _menuView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        [_backdrop addContentSubview:_menuView];
        _panel.contentView = _backdrop;

        __weak __typeof__(self) weakSelf = self;
        _menuView.onRowSelected = ^(NSInteger rowIndex) {
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong) return;
            [strong hide];
            if (rowIndex == 0 && strong.onChoosePresentation) {
                strong.onChoosePresentation(PresentationMode::Docked);
            } else if (rowIndex == 1 && strong.onChoosePresentation) {
                strong.onChoosePresentation(PresentationMode::Floating);
            } else if (rowIndex == 2 && strong.onToggleLandscapeStyle) {
                strong.onToggleLandscapeStyle();
            } else if (rowIndex == 3 && strong.onDismissKeyboard) {
                strong.onDismissKeyboard();
            }
        };
    }
    return self;
}

- (BOOL)isVisible {
    return _panel.isVisible;
}

- (void)showForMode:(PresentationMode)mode
     landscapeStyle:(LandscapeStyle)style
             isDark:(BOOL)isDark
     anchorInScreen:(NSRect)anchorRect {
    const CGFloat w = 248.0;
    const CGFloat h = 176.0;
    NSScreen *scr = NSScreen.mainScreen ?: NSScreen.screens.firstObject;
    CGFloat x = std::round(NSMaxX(anchorRect) - w);
    CGFloat y = std::round(NSMaxY(anchorRect) + 8.0);
    if (scr) {
        x = std::clamp(x, NSMinX(scr.frame) + 10.0, NSMaxX(scr.frame) - w - 10.0);
        y = std::clamp(y, NSMinY(scr.frame) + 10.0, NSMaxY(scr.frame) - h - 10.0);
    }
    [_backdrop configureDark:isDark floating:YES cornerRadius:18.0];
    _menuView.currentMode = mode;
    _menuView.landscapeStyle = style;
    _menuView.isDark = isDark;
    _menuView.needsDisplay = YES;
    [_panel setFrame:NSMakeRect(x, y, w, h) display:YES];
    [_panel orderFrontRegardless];
}

- (void)hide {
    [_panel orderOut:nil];
}

@end
