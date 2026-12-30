// SPDX-License-Identifier: BSD-2-Clause-Patent
// 多点直触键面视图实现：6KRO 并发、双指捏合、单张 CGImage 图集 + CALayer contentsRect 切片、
// 68 ms 按压高亮池、悬浮迷你底部三圆点 Grabber 拖拽与空格 2D 触控板态（零 Emoji）。
#import "PadMultiTouchView.h"
#import "PadLiquidGlass.h"

#import <QuartzCore/QuartzCore.h>
#include <algorithm>
#include <cmath>
#include <unordered_map>

using namespace pad::osk;

namespace {
constexpr CFTimeInterval kMinHighlightDwellSec = 0.068;
constexpr CFTimeInterval kDismissLongPressSec = 0.42;
}  // namespace

@interface PadDirectTouchRecognizer : NSGestureRecognizer
@property (nonatomic, weak, nullable) PadMultiTouchView *keyView;
@end

@interface PadMultiTouchView ()
- (void)handleDirectTouches:(NSEvent *)event;
@end

@implementation PadDirectTouchRecognizer

- (instancetype)initWithTarget:(id)target action:(SEL)action {
    self = [super initWithTarget:target action:action];
    if (self) {
        self.allowedTouchTypes = NSTouchTypeMaskDirect;
        self.delaysPrimaryMouseButtonEvents = NO;
    }
    return self;
}

- (void)touchesBeganWithEvent:(NSEvent *)event {
    [self.keyView handleDirectTouches:event];
    if (self.state == NSGestureRecognizerStatePossible) self.state = NSGestureRecognizerStateBegan;
}

- (void)touchesMovedWithEvent:(NSEvent *)event {
    [self.keyView handleDirectTouches:event];
    if (self.state == NSGestureRecognizerStateBegan || self.state == NSGestureRecognizerStateChanged) {
        self.state = NSGestureRecognizerStateChanged;
    }
}

- (void)touchesEndedWithEvent:(NSEvent *)event {
    [self.keyView handleDirectTouches:event];
    if ([event touchesMatchingPhase:NSTouchPhaseTouching inView:self.view].count == 0) {
        self.state = NSGestureRecognizerStateEnded;
    }
}

- (void)touchesCancelledWithEvent:(NSEvent *)event {
    [self.keyView handleDirectTouches:event];
    self.state = NSGestureRecognizerStateCancelled;
}

@end

@implementation PadMultiTouchView {
    KeyStrokeEngine _engine;
    std::vector<KeyCell> _cells;
    FloatingSubRegions _floatingRegions;

    // 静态键面单张 CGImage 图集 + 每个键帽 CALayer contentsRect 零重绘切片
    CALayer *_keyplaneContainer;
    NSMutableArray<CALayer *> *_keySlicePool;
    NSMutableDictionary<NSString *, CALayer *> *_highlightPool;
    NSMutableDictionary<NSString *, NSNumber *> *_highlightDownTime;
    CALayer *_footerLayer;
    CALayer *_trackpadHudLayer;
    CGImageRef _staticAtlas;
    NSSize _atlasSize;
    CGFloat _atlasScale;

    // 多点手指身份映射
    NSMutableDictionary<id<NSCopying>, NSNumber *> *_touchIdMap;
    int _nextTouchId;
    NSEvent *_lastSeenTouchEvent;
    CFTimeInterval _lastDirectTouchTime;

    // 双指捏合/张开连续形变检测（绑定双指身份，防止 2->3->2 回落误触发）
    BOOL _pinching;
    CGFloat _pinchInitialDist;
    CGFloat _pinchLastScale;
    id<NSObject, NSCopying> _pinchFingerA;
    id<NSObject, NSCopying> _pinchFingerB;

    // 悬浮迷你底部三圆点 Grabber 拖拽与两侧按钮
    BOOL _draggingGrabber;
    id<NSObject, NSCopying> _grabberTouchIdentity;
    NSPoint _grabberLastScreenPt;

    // 长按收起键弹出三形态菜单
    dispatch_block_t _dismissMenuBlock;
    BOOL _dismissMenuFired;

    // 定时器驱动 220ms 空格触控板 / 440ms 长按变体 / 退格加速连删
    dispatch_source_t _tickTimer;
}

+ (NSDictionary<NSString *, id<CAAction>> *)noImplicitActions {
    static NSDictionary *dict = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        dict = @{
            @"position": [NSNull null],
            @"bounds": [NSNull null],
            @"frame": [NSNull null],
            @"contents": [NSNull null],
            @"contentsRect": [NSNull null],
            @"contentsScale": [NSNull null],
            @"backgroundColor": [NSNull null],
            @"cornerRadius": [NSNull null],
            @"hidden": [NSNull null],
            @"opacity": [NSNull null],
        };
    });
    return dict;
}

- (instancetype)initWithFrame:(NSRect)frameRect {
    self = [super initWithFrame:frameRect];
    if (self) {
        _isDarkAppearance = YES;
        _presentationMode = PresentationMode::Docked;
        _landscapeStyle = LandscapeStyle::Comfort;
        _contextKind = InputContextKind::Normal;
        _nextTouchId = 1;
        _touchIdMap = [NSMutableDictionary dictionary];
        _keySlicePool = [NSMutableArray array];
        _highlightPool = [NSMutableDictionary dictionary];
        _highlightDownTime = [NSMutableDictionary dictionary];

        self.wantsLayer = YES;
        self.allowedTouchTypes = NSTouchTypeMaskDirect;
        self.layer.actions = [PadMultiTouchView noImplicitActions];

        _keyplaneContainer = [CALayer layer];
        _keyplaneContainer.actions = [PadMultiTouchView noImplicitActions];
        _keyplaneContainer.geometryFlipped = YES;
        [self.layer addSublayer:_keyplaneContainer];

        _footerLayer = [CALayer layer];
        _footerLayer.actions = [PadMultiTouchView noImplicitActions];
        _footerLayer.contentsGravity = kCAGravityResize;
        _footerLayer.hidden = YES;
        [self.layer addSublayer:_footerLayer];

        _trackpadHudLayer = [CALayer layer];
        _trackpadHudLayer.actions = [PadMultiTouchView noImplicitActions];
        _trackpadHudLayer.contentsGravity = kCAGravityCenter;
        _trackpadHudLayer.hidden = YES;
        [self.layer addSublayer:_trackpadHudLayer];

        PadDirectTouchRecognizer *gr = [[PadDirectTouchRecognizer alloc] initWithTarget:nil action:nil];
        gr.keyView = self;
        [self addGestureRecognizer:gr];

        [self startTickTimer];
    }
    return self;
}

- (void)dealloc {
    if (_tickTimer) {
        dispatch_source_cancel(_tickTimer);
        _tickTimer = nil;
    }
    if (_staticAtlas) {
        CGImageRelease(_staticAtlas);
        _staticAtlas = NULL;
    }
}

- (BOOL)isFlipped { return YES; }
- (BOOL)isOpaque { return NO; }
- (BOOL)acceptsFirstMouse:(NSEvent *)event { (void)event; return YES; }

- (const KeyStrokeEngine &)engine { return _engine; }
- (KeyStrokeEngine &)mutableEngine { return _engine; }
- (const std::vector<KeyCell> &)currentCells { return _cells; }

- (void)startTickTimer {
    _tickTimer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_timer(_tickTimer, dispatch_time(DISPATCH_TIME_NOW, 20 * NSEC_PER_MSEC),
                              20 * NSEC_PER_MSEC, 5 * NSEC_PER_MSEC);
    __weak __typeof__(self) weakSelf = self;
    dispatch_source_set_event_handler(_tickTimer, ^{
        __strong __typeof__(weakSelf) strong = weakSelf;
        if (!strong || strong->_engine.activeTouchCount() == 0) return;
        const auto actions = strong->_engine.tick(CACurrentMediaTime());
        if (!actions.empty()) {
            [strong processEngineActions:actions];
        }
    });
    dispatch_activate(_tickTimer);
}

#pragma mark - 属性更新与图集切片重建

- (void)setIsDarkAppearance:(BOOL)isDarkAppearance {
    if (_isDarkAppearance == isDarkAppearance) return;
    _isDarkAppearance = isDarkAppearance;
    [self rebuildKeyplane];
}

- (void)setIsChineseActive:(BOOL)isChineseActive {
    if (_isChineseActive == isChineseActive) return;
    _isChineseActive = isChineseActive;
    [self rebuildKeyplane];
}

- (void)setCapsLockOn:(BOOL)capsLockOn {
    if (_capsLockOn == capsLockOn) return;
    _capsLockOn = capsLockOn;
    _engine.capsLockOn = capsLockOn;
    [self rebuildKeyplane];
}

- (void)setPresentationMode:(PresentationMode)presentationMode {
    if (_presentationMode == presentationMode) return;
    _presentationMode = presentationMode;
    [self rebuildKeyplane];
}

- (void)setLandscapeStyle:(LandscapeStyle)landscapeStyle {
    if (_landscapeStyle == landscapeStyle) return;
    _landscapeStyle = landscapeStyle;
    [self rebuildKeyplane];
}

- (void)setContextKind:(InputContextKind)contextKind {
    if (_contextKind == contextKind) return;
    _contextKind = contextKind;
    _engine.setContextKind(contextKind);
    [self rebuildKeyplane];
}

- (void)setFrameSize:(NSSize)newSize {
    [super setFrameSize:newSize];
    [self rebuildKeyplane];
}

- (void)replaceTrailingWordInEngine:(NSString *)word {
    if (!word.length) return;
    _engine.replaceTrailingWord(word.UTF8String);
    [self.delegate multiTouchView:self didUpdateTypedBuffer:_engine.typedBuffer()];
}

- (void)clearEngineBuffer {
    _engine.clearContextBuffer();
    [self.delegate multiTouchView:self didUpdateTypedBuffer:_engine.typedBuffer()];
}

- (void)resetAllTouches {
    [self cancelDismissLongPress];
    _engine.resetAllTouches();
    [_touchIdMap removeAllObjects];
    _pinching = NO;
    _draggingGrabber = NO;
    _grabberTouchIdentity = nil;
    [self clearAllHighlightsImmediately];
    [self updateTrackpadVisual:NO selection:NO];
    [self.delegate multiTouchView:self didRequestCalloutText:nil isFlick:NO anchorInScreen:NSZeroRect];
}

- (void)rebuildKeyplane {
    const NSSize sz = self.bounds.size;
    if (sz.width < 10.0 || sz.height < 10.0) return;

    const BOOL isFloating = (_presentationMode == PresentationMode::Floating);
    pad::osk::Rect keyplaneRect{0.0, 0.0, sz.width, sz.height};
    if (isFloating) {
        // 视图位于 topBar 下方，总高约 kFloatingKeyplaneH + kFloatingFooterH (278 pt)
        const double totalSub = Geometry::kFloatingKeyplaneH + Geometry::kFloatingFooterH;
        const double keysH = std::round(sz.height * (Geometry::kFloatingKeyplaneH / totalSub));
        keyplaneRect = {0.0, 0.0, sz.width, keysH};
        _floatingRegions = Geometry::floatingSubRegions({sz.width, sz.height + Geometry::kFloatingTopBarH});
        // 将 footer 与按钮转换到本视图局部坐标（减去 topBar 高度）
        const double topOff = _floatingRegions.topBar.height;
        _floatingRegions.keyplane = keyplaneRect;
        _floatingRegions.footer = {0.0, keysH, sz.width, std::max(0.0, sz.height - keysH)};
        _floatingRegions.globeButton.y = std::max(keysH + 6.0, _floatingRegions.globeButton.y - topOff);
        _floatingRegions.grabberPill.y = std::max(keysH + 10.0, _floatingRegions.grabberPill.y - topOff);
        _floatingRegions.dismissButton.y = std::max(keysH + 6.0, _floatingRegions.dismissButton.y - topOff);
    }

    const auto rows = LayoutBuilder::buildMainRows(
        _presentationMode, _landscapeStyle, _engine.currentLayer, _contextKind, _isChineseActive);
    _cells = LayoutBuilder::layoutKeyCells(rows, keyplaneRect, isFloating);

    _keyplaneContainer.frame = self.bounds;
    // 修复裂段/错位：图集 contentsRect 切片在形态切换后残留旧切片叠加（空格被切段）。
    // 改为键面直接 drawRect 绘制，彻底不用切片池；高亮层仍走 CALayer。
    for (CALayer *slice in _keySlicePool) slice.hidden = YES;
    [self setNeedsDisplay:YES];
    [self renderFloatingFooterIfNeeded];
    [self updateTrackpadVisual:_engine.isCursorTrackpadActive() selection:_engine.isTrackpadSelectionActive()];
}

// 绘制单张高分静默键面 CGImage 图集，后续按键切片仅用 CALayer contentsRect 零重绘复用
- (void)renderStaticAtlasForSize:(NSSize)sz keyplaneRect:(pad::osk::Rect)keyplaneRect {
    (void)keyplaneRect;
    const CGFloat scale = MAX(1.0, self.window.backingScaleFactor ?: 2.0);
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
    CGContextSetShouldSmoothFonts(ctx, true);

    [NSGraphicsContext saveGraphicsState];
    [NSGraphicsContext setCurrentContext:[NSGraphicsContext graphicsContextWithCGContext:ctx flipped:YES]];

    const BOOL isFloating = (_presentationMode == PresentationMode::Floating);
    const KbdPalette pal = KbdPalette::resolve(_isDarkAppearance, isFloating);
    const uint8_t effMods = _engine.modifiers.effectiveMask();
    const BOOL shiftOn = (effMods & HidMod::kShift) != 0;
    const BOOL cmdOn = (effMods & HidMod::kCmd) != 0;

    for (const auto &cell : _cells) {
        [self drawCell:cell palette:pal isFloating:isFloating shiftOn:shiftOn cmdOn:cmdOn];
    }

    [NSGraphicsContext restoreGraphicsState];
    CGImageRef img = CGBitmapContextCreateImage(ctx);
    CGContextRelease(ctx);
    if (!img) return;

    if (_staticAtlas) CGImageRelease(_staticAtlas);
    _staticAtlas = img;
    _atlasSize = sz;
    _atlasScale = scale;
}

- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    const BOOL isFloating = (_presentationMode == PresentationMode::Floating);
    const KbdPalette pal = KbdPalette::resolve(_isDarkAppearance, isFloating);
    const uint8_t effMods = _engine.modifiers.effectiveMask();
    const BOOL shiftOn = (effMods & HidMod::kShift) != 0;
    const BOOL cmdOn = (effMods & HidMod::kCmd) != 0;
    for (const auto &cell : _cells) {
        [self drawCell:cell palette:pal isFloating:isFloating shiftOn:shiftOn cmdOn:cmdOn];
    }
}

- (void)drawCell:(const KeyCell &)cell
         palette:(const KbdPalette &)pal
      isFloating:(BOOL)isFloating
         shiftOn:(BOOL)shiftOn
           cmdOn:(BOOL)cmdOn {
    const NSRect r = NSMakeRect(cell.visualRect.x, cell.visualRect.y, cell.visualRect.width, cell.visualRect.height);
    const CGFloat radius = isFloating ? 7.0 : 10.0;
    const KeySpec &sp = cell.spec;

    BOOL activeMod = NO;
    BOOL lockedMod = NO;
    if (sp.isModifier()) {
        const auto st = _engine.modifiers.state(sp.modBit);
        activeMod = (st != ModifierState::Off) || ((_engine.modifiers.heldMask & sp.modBit) != 0);
        lockedMod = (st == ModifierState::Locked);
    } else if (sp.role == KeyRole::CapsLock) {
        activeMod = _capsLockOn;
        lockedMod = _capsLockOn;
    }

    RGBA bgRgba = pal.standardKeyBg;
    if (sp.style == KeyStyle::Accent || activeMod) {
        bgRgba = pal.accentKeyBg;
    } else if (sp.style == KeyStyle::Function) {
        bgRgba = pal.functionKeyBg;
    }
    NSColor *fill = PadColorFromRGBA(bgRgba);
    NSBezierPath *capPath = [NSBezierPath bezierPathWithRoundedRect:r xRadius:radius yRadius:radius];
    [fill setFill];
    [capPath fill];

    // 底部 0.5 pt 键帽微立体边缘
    NSColor *rim = _isDarkAppearance
        ? [NSColor.whiteColor colorWithAlphaComponent:0.12]
        : [NSColor.blackColor colorWithAlphaComponent:0.10];
    [rim setStroke];
    capPath.lineWidth = 0.5;
    [capPath stroke];

    NSColor *ink = (sp.style == KeyStyle::Accent || activeMod) ? PadColorFromRGBA(pal.accentFg) : PadColorFromRGBA(pal.primaryFg);
    NSColor *subInk = (sp.style == KeyStyle::Accent || activeMod)
        ? [NSColor.whiteColor colorWithAlphaComponent:0.84]
        : PadColorFromRGBA(pal.secondaryFg);

    // 空格键不绘制文字（保持干净极简，触控板激活时显示独立 HUD）
    if (sp.role == KeyRole::Space) return;

    // 优先渲染原生 SF Symbol
    if (!sp.sfSymbol.empty()) {
        NSString *symName = [NSString stringWithUTF8String:sp.sfSymbol.c_str()];
        if (sp.isShift() && lockedMod) symName = @"shift.fill";
        else if (sp.role == KeyRole::CapsLock && lockedMod) symName = @"capslock.fill";

        const CGFloat symPt = isFloating ? 14.0 : 18.0;
        NSImage *img = PadRenderSFSymbol(symName, symPt, NSFontWeightRegular, ink);
        if (img) {
            const NSSize isz = img.size;
            const BOOL showSubTitle = (!sp.label.empty() && !isFloating && sp.role == KeyRole::Enter);
            const CGFloat drawY = showSubTitle
                ? std::round(NSMidY(r) - isz.height * 0.5 - 6.0)
                : std::round(NSMidY(r) - isz.height * 0.5);
            [img drawInRect:NSMakeRect(std::round(NSMidX(r) - isz.width * 0.5), drawY, isz.width, isz.height)
                   fromRect:NSZeroRect
                  operation:NSCompositingOperationSourceOver
                   fraction:1.0
             respectFlipped:YES
                      hints:nil];
            if (showSubTitle) {
                NSString *sub = [NSString stringWithUTF8String:sp.label.c_str()] ?: @"";
                NSDictionary *sattrs = @{
                    NSFontAttributeName: [NSFont systemFontOfSize:11.0 weight:NSFontWeightMedium],
                    NSForegroundColorAttributeName: ink,
                };
                const NSSize ssz = [sub sizeWithAttributes:sattrs];
                [sub drawAtPoint:NSMakePoint(std::round(NSMidX(r) - ssz.width * 0.5),
                                             std::round(NSMaxY(r) - ssz.height - 4.0))
                  withAttributes:sattrs];
            }
            return;
        }
    }

    // Key Flicks 副标或 Cmd 快捷键功能副标
    std::string secondary = sp.flickLabel;
    BOOL isCmdHint = NO;
    if (cmdOn && sp.isLetter()) {
        const char *hint = ModifierTracker::cmdShortcutHint(sp.id, true);
        if (hint && *hint) {
            secondary = hint;
            isCmdHint = YES;
        }
    }
    if (!secondary.empty() && !isFloating) {
        NSString *secStr = [NSString stringWithUTF8String:secondary.c_str()] ?: @"";
        NSDictionary *secAttrs = @{
            NSFontAttributeName: [NSFont systemFontOfSize:isCmdHint ? 10.0 : 11.5 weight:NSFontWeightMedium],
            NSForegroundColorAttributeName: isCmdHint
                ? [NSColor colorWithSRGBRed:0.25 green:0.68 blue:1.0 alpha:1.0]
                : subInk,
        };
        const NSSize ssz = [secStr sizeWithAttributes:secAttrs];
        [secStr drawAtPoint:NSMakePoint(std::round(NSMidX(r) - ssz.width * 0.5),
                                        std::round(NSMinY(r) + 4.0))
             withAttributes:secAttrs];
    }

    // 主键帽字符
    const BOOL showUpper = shiftOn || (_capsLockOn && sp.isLetter());
    const std::string &glyph = (showUpper && !sp.shiftedLabel.empty()) ? sp.shiftedLabel : sp.label;
    NSString *title = [NSString stringWithUTF8String:glyph.c_str()] ?: @"";
    const CGFloat fontSize = (sp.role == KeyRole::LayerSwitch)
        ? (isFloating ? 13.0 : 15.0)
        : (isFloating ? 18.0 : (sp.isLetter() ? 22.0 : 19.0));
    NSDictionary *attrs = @{
        NSFontAttributeName: [NSFont systemFontOfSize:fontSize weight:NSFontWeightRegular],
        NSForegroundColorAttributeName: ink,
    };
    const NSSize tsz = [title sizeWithAttributes:attrs];
    const CGFloat yOff = (!secondary.empty() && !isFloating) ? 5.0 : 0.0;
    [title drawAtPoint:NSMakePoint(std::round(NSMidX(r) - tsz.width * 0.5),
                                   std::round(NSMidY(r) - tsz.height * 0.5 + yOff))
        withAttributes:attrs];
}

// 为每个键帽分配池化 CALayer，以 contentsRect 从单张静态 CGImage 零重绘切片
- (void)syncKeySliceLayers {
    if (!_staticAtlas || _atlasSize.width <= 1.0 || _atlasSize.height <= 1.0) return;

    while (_keySlicePool.count < _cells.size()) {
        CALayer *slice = [CALayer layer];
        slice.actions = [PadMultiTouchView noImplicitActions];
        slice.contentsGravity = kCAGravityResize;
        [_keyplaneContainer addSublayer:slice];
        [_keySlicePool addObject:slice];
    }

    const CGFloat invW = 1.0 / _atlasSize.width;
    const CGFloat invH = 1.0 / _atlasSize.height;
    id atlasObj = (__bridge id)_staticAtlas;

    for (size_t i = 0; i < _keySlicePool.count; ++i) {
        CALayer *slice = _keySlicePool[i];
        if (i >= _cells.size()) {
            slice.hidden = YES;
            continue;
        }
        const pad::osk::Rect &vr = _cells[i].visualRect;
        slice.hidden = NO;
        slice.frame = CGRectMake(vr.x, vr.y, vr.width, vr.height);
        slice.contents = atlasObj;
        slice.contentsScale = _atlasScale;
        // flipped 坐标系下 contentsRect 映射单张静态图集切片
        slice.contentsRect = CGRectMake(vr.x * invW, vr.y * invH, vr.width * invW, vr.height * invH);
    }
}

// 渲染悬浮迷你态底部 78 pt 控制区（居中三圆点 Grabber + 两侧 Globe / 收起 SF Symbol）
- (void)renderFloatingFooterIfNeeded {
    if (_presentationMode != PresentationMode::Floating) {
        _footerLayer.hidden = YES;
        return;
    }
    const pad::osk::Rect &fr = _floatingRegions.footer;
    if (fr.width < 10.0 || fr.height < 10.0) {
        _footerLayer.hidden = YES;
        return;
    }

    const CGFloat scale = MAX(1.0, self.window.backingScaleFactor ?: 2.0);
    const size_t pxW = (size_t)std::max(1.0, std::round(fr.width * scale));
    const size_t pxH = (size_t)std::max(1.0, std::round(fr.height * scale));
    CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef ctx = CGBitmapContextCreate(
        NULL, pxW, pxH, 8, 0, cs,
        kCGImageAlphaPremultipliedFirst | kCGBitmapByteOrder32Little);
    CGColorSpaceRelease(cs);
    if (!ctx) return;

    CGContextScaleCTM(ctx, scale, scale);
    CGContextTranslateCTM(ctx, 0, fr.height);
    CGContextScaleCTM(ctx, 1.0, -1.0);
    CGContextSetAllowsAntialiasing(ctx, true);

    [NSGraphicsContext saveGraphicsState];
    [NSGraphicsContext setCurrentContext:[NSGraphicsContext graphicsContextWithCGContext:ctx flipped:YES]];

    const KbdPalette pal = KbdPalette::resolve(_isDarkAppearance, true);
    NSColor *fg = PadColorFromRGBA(pal.primaryFg);
    NSColor *btnBg = _isDarkAppearance
        ? [NSColor.whiteColor colorWithAlphaComponent:0.12]
        : [NSColor.blackColor colorWithAlphaComponent:0.06];

    auto drawBtn = [&](const pad::osk::Rect &btn, NSString *sym) {
        const NSRect local = NSMakeRect(btn.x, btn.y - fr.y, btn.width, btn.height);
        [btnBg setFill];
        [[NSBezierPath bezierPathWithRoundedRect:local xRadius:12.0 yRadius:12.0] fill];
        NSImage *img = PadRenderSFSymbol(sym, 16.0, NSFontWeightMedium, fg);
        if (img) {
            const NSSize isz = img.size;
            [img drawInRect:NSMakeRect(std::round(NSMidX(local) - isz.width * 0.5),
                                       std::round(NSMidY(local) - isz.height * 0.5),
                                       isz.width, isz.height)
                   fromRect:NSZeroRect
                  operation:NSCompositingOperationSourceOver
                   fraction:1.0
             respectFlipped:YES
                      hints:nil];
        }
    };

    drawBtn(_floatingRegions.globeButton, @"globe");
    drawBtn(_floatingRegions.dismissButton, @"keyboard.chevron.compact.down");

    // 居中三圆点 Grabber 拖拽胶囊
    const pad::osk::Rect &gp = _floatingRegions.grabberPill;
    const NSRect pillLocal = NSMakeRect(gp.x + 18.0, gp.y - fr.y + 6.0, gp.width - 36.0, gp.height - 12.0);
    [btnBg setFill];
    [[NSBezierPath bezierPathWithRoundedRect:pillLocal xRadius:pillLocal.size.height * 0.5
                                     yRadius:pillLocal.size.height * 0.5] fill];
    [PadColorFromRGBA(pal.grabberFill) setFill];
    const CGFloat dotOffsets[3] = {-12.0, 0.0, 12.0};
    for (int i = 0; i < 3; ++i) {
        const NSRect dot = NSMakeRect(NSMidX(pillLocal) + dotOffsets[i] - 3.5, NSMidY(pillLocal) - 3.5, 7.0, 7.0);
        [[NSBezierPath bezierPathWithOvalInRect:dot] fill];
    }

    [NSGraphicsContext restoreGraphicsState];
    CGImageRef cgImg = CGBitmapContextCreateImage(ctx);
    CGContextRelease(ctx);
    if (!cgImg) return;

    _footerLayer.hidden = NO;
    _footerLayer.frame = CGRectMake(fr.x, fr.y, fr.width, fr.height);
    _footerLayer.contentsScale = scale;
    _footerLayer.contents = CFBridgingRelease(cgImg);
}

#pragma mark - 按压高亮层池（最小 68 ms 驻留）

- (void)highlightCell:(const KeyCell &)cell on:(BOOL)on {
    NSString *key = [NSString stringWithUTF8String:cell.spec.id.c_str()] ?: @"";
    if (!key.length) return;
    if (on) {
        CALayer *hl = _highlightPool[key];
        if (!hl) {
            hl = [CALayer layer];
            hl.actions = [PadMultiTouchView noImplicitActions];
            hl.cornerCurve = kCACornerCurveContinuous;
            [_keyplaneContainer addSublayer:hl];
            _highlightPool[key] = hl;
        }
        const BOOL isFloating = (_presentationMode == PresentationMode::Floating);
        const KbdPalette pal = KbdPalette::resolve(_isDarkAppearance, isFloating);
        CGColorRef bg = PadCreateCGColorFromRGBA(
            cell.spec.style == KeyStyle::Accent ? pal.accentKeyPressedBg : pal.standardKeyPressedBg);
        hl.backgroundColor = bg;
        CGColorRelease(bg);
        hl.cornerRadius = isFloating ? 7.0 : 10.0;
        hl.frame = CGRectMake(cell.visualRect.x, cell.visualRect.y, cell.visualRect.width, cell.visualRect.height);
        hl.hidden = NO;
        _highlightDownTime[key] = @(CACurrentMediaTime());
    } else {
        NSNumber *downObj = _highlightDownTime[key];
        const CFTimeInterval elapsed = downObj ? (CACurrentMediaTime() - downObj.doubleValue) : kMinHighlightDwellSec;
        const CFTimeInterval remain = MAX(0.0, kMinHighlightDwellSec - elapsed);
        if (remain <= 0.002) {
            _highlightPool[key].hidden = YES;
        } else {
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(remain * NSEC_PER_SEC)),
                           dispatch_get_main_queue(), ^{
                const auto pressed = self->_engine.pressedKeyIds();
                const std::string target = key.UTF8String ?: "";
                if (std::find(pressed.begin(), pressed.end(), target) == pressed.end()) {
                    self->_highlightPool[key].hidden = YES;
                }
            });
        }
    }
}

- (void)clearAllHighlightsImmediately {
    for (CALayer *hl in _highlightPool.allValues) {
        hl.hidden = YES;
    }
    [_highlightDownTime removeAllObjects];
}

- (void)updateTrackpadVisual:(BOOL)active selection:(BOOL)selection {
    _keyplaneContainer.opacity = active ? 0.16f : 1.0f;
    if (!active) {
        _trackpadHudLayer.hidden = YES;
        return;
    }
    const CGFloat scale = MAX(1.0, self.window.backingScaleFactor ?: 2.0);
    const NSSize sz = NSMakeSize(220.0, 56.0);
    const size_t pxW = (size_t)std::round(sz.width * scale);
    const size_t pxH = (size_t)std::round(sz.height * scale);
    CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef ctx = CGBitmapContextCreate(
        NULL, pxW, pxH, 8, 0, cs,
        kCGImageAlphaPremultipliedFirst | kCGBitmapByteOrder32Little);
    CGColorSpaceRelease(cs);
    if (!ctx) return;

    CGContextScaleCTM(ctx, scale, scale);
    CGContextTranslateCTM(ctx, 0, sz.height);
    CGContextScaleCTM(ctx, 1.0, -1.0);
    [NSGraphicsContext saveGraphicsState];
    [NSGraphicsContext setCurrentContext:[NSGraphicsContext graphicsContextWithCGContext:ctx flipped:YES]];

    NSColor *bg = _isDarkAppearance
        ? [NSColor colorWithWhite:0.18 alpha:0.90]
        : [NSColor colorWithWhite:0.96 alpha:0.92];
    [bg setFill];
    [[NSBezierPath bezierPathWithRoundedRect:NSMakeRect(4, 4, sz.width - 8, sz.height - 8)
                                     xRadius:16.0 yRadius:16.0] fill];

    NSColor *fg = selection
        ? [NSColor colorWithSRGBRed:0.04 green:0.52 blue:1.0 alpha:1.0]
        : (_isDarkAppearance ? NSColor.whiteColor : [NSColor colorWithWhite:0.12 alpha:1.0]);
    NSString *sym = selection ? @"selection.pin.in.out" : @"hand.draw";
    NSString *label = selection ? @"文本选区触控板" : @"2D 光标触控板";
    NSImage *img = PadRenderSFSymbol(sym, 16.0, NSFontWeightSemibold, fg);
    NSDictionary *attrs = @{
        NSFontAttributeName: [NSFont systemFontOfSize:14.0 weight:NSFontWeightSemibold],
        NSForegroundColorAttributeName: fg,
    };
    const NSSize tsz = [label sizeWithAttributes:attrs];
    const NSSize isz = img ? img.size : NSZeroSize;
    const CGFloat total = isz.width + 8.0 + tsz.width;
    CGFloat x = std::round((sz.width - total) * 0.5);
    if (img) {
        [img drawInRect:NSMakeRect(x, std::round((sz.height - isz.height) * 0.5), isz.width, isz.height)
               fromRect:NSZeroRect
              operation:NSCompositingOperationSourceOver
               fraction:1.0
         respectFlipped:YES
                  hints:nil];
        x += isz.width + 8.0;
    }
    [label drawAtPoint:NSMakePoint(x, std::round((sz.height - tsz.height) * 0.5)) withAttributes:attrs];

    [NSGraphicsContext restoreGraphicsState];
    CGImageRef cgImg = CGBitmapContextCreateImage(ctx);
    CGContextRelease(ctx);
    if (!cgImg) return;

    _trackpadHudLayer.hidden = NO;
    _trackpadHudLayer.frame = CGRectMake(
        std::round((self.bounds.size.width - sz.width) * 0.5),
        std::round((self.bounds.size.height - sz.height) * 0.5),
        sz.width, sz.height);
    _trackpadHudLayer.contentsScale = scale;
    _trackpadHudLayer.contents = CFBridgingRelease(cgImg);
}

#pragma mark - 坐标转换与长按收起菜单

- (NSRect)screenRectForLocalRect:(const pad::osk::Rect &)r {
    if (!self.window) return NSZeroRect;
    const NSRect inWin = [self convertRect:NSMakeRect(r.x, r.y, r.width, r.height) toView:nil];
    return [self.window convertRectToScreen:inWin];
}

- (NSPoint)screenPointForLocalPoint:(NSPoint)pt {
    if (!self.window) return NSEvent.mouseLocation;
    return [self.window convertPointToScreen:[self convertPoint:pt toView:nil]];
}

- (void)scheduleDismissLongPressAtRect:(const pad::osk::Rect &)anchor {
    [self cancelDismissLongPress];
    _dismissMenuFired = NO;
    const NSRect screenAnchor = [self screenRectForLocalRect:anchor];
    __weak __typeof__(self) weakSelf = self;
    _dismissMenuBlock = dispatch_block_create(static_cast<dispatch_block_flags_t>(0), ^{
        __strong __typeof__(weakSelf) strong = weakSelf;
        if (!strong) return;
        strong->_dismissMenuFired = YES;
        [strong.delegate multiTouchView:strong didRequestModeMenuAtScreenRect:screenAnchor];
    });
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(kDismissLongPressSec * NSEC_PER_SEC)),
                   dispatch_get_main_queue(), _dismissMenuBlock);
}

- (void)cancelDismissLongPress {
    if (_dismissMenuBlock) {
        dispatch_block_cancel(_dismissMenuBlock);
        _dismissMenuBlock = nil;
    }
}

#pragma mark - 多点并发直触、双指捏合与 Grabber 拖拽

- (int)touchIdForIdentity:(id<NSCopying>)ident create:(BOOL)create {
    NSNumber *existing = _touchIdMap[ident];
    if (existing) return existing.intValue;
    if (!create) return -1;
    const int tid = _nextTouchId++;
    _touchIdMap[ident] = @(tid);
    return tid;
}

- (void)handleDirectTouches:(NSEvent *)event {
    if (event == _lastSeenTouchEvent) return;
    _lastSeenTouchEvent = event;
    _lastDirectTouchTime = CACurrentMediaTime();

    NSSet<NSTouch *> *active = [event touchesMatchingPhase:NSTouchPhaseTouching inView:self];
    const CFTimeInterval now = CACurrentMediaTime();

    // 1. 双指捏合/张开检测（非空格触控板、非拖拽 Grabber 时）
    if (!_engine.isCursorTrackpadActive() && !_draggingGrabber && active.count == 2) {
        NSArray<NSTouch *> *pair = active.allObjects;
        id<NSObject, NSCopying> id0 = (id<NSObject, NSCopying>)pair[0].identity;
        id<NSObject, NSCopying> id1 = (id<NSObject, NSCopying>)pair[1].identity;
        const BOOL samePair = (_pinchFingerA != nil && _pinchFingerB != nil) &&
                              (([id0 isEqual:_pinchFingerA] && [id1 isEqual:_pinchFingerB]) ||
                               ([id0 isEqual:_pinchFingerB] && [id1 isEqual:_pinchFingerA]));
        const NSPoint p0 = [pair[0] locationInView:self];
        const NSPoint p1 = [pair[1] locationInView:self];
        const CGFloat dist = std::hypot(p1.x - p0.x, p1.y - p0.y);
        if (!_pinching) {
            // 双指身份集合变化（如 2->3->2 抬指回落）时重新建立初始指距基准，防止误触发捏合清空按键（P2-01）
            if (!samePair || (_pinchInitialDist < 44.0 && dist >= 44.0)) {
                _pinchFingerA = id0;
                _pinchFingerB = id1;
                _pinchInitialDist = (dist >= 44.0) ? dist : 0.0;
                _pinchLastScale = 1.0;
            }
        } else if (!samePair) {
            const CGFloat finalScale = _pinchLastScale;
            _pinching = NO;
            _pinchFingerA = id0;
            _pinchFingerB = id1;
            _pinchInitialDist = (dist >= 44.0) ? dist : 0.0;
            _pinchLastScale = 1.0;
            [self.delegate multiTouchView:self didPinchScale:finalScale ended:YES cancelled:NO];
            return;
        }
        if (_pinchInitialDist >= 44.0) {
            const CGFloat scale = dist / _pinchInitialDist;
            if (!_pinching && (scale <= 0.74 || scale >= 1.30)) {
                _pinching = YES;
                _engine.resetAllTouches();
                [self clearAllHighlightsImmediately];
                [self.delegate multiTouchView:self didRequestCalloutText:nil isFlick:NO anchorInScreen:NSZeroRect];
                // 同步释放 HID 注入器持有的全部修饰键，防止捏合接管后残留 Cmd/Ctrl/Shift/Option（P2-02）
                [self.delegate multiTouchViewDidCancelActiveModifiers:self];
            }
            if (_pinching) {
                _pinchLastScale = scale;
                [self.delegate multiTouchView:self didPinchScale:scale ended:NO cancelled:NO];
                return;
            }
        }
    } else if (_pinching && active.count != 2) {
        const CGFloat finalScale = _pinchLastScale;
        _pinching = NO;
        _pinchInitialDist = 0.0;
        _pinchFingerA = nil;
        _pinchFingerB = nil;
        [self.delegate multiTouchView:self didPinchScale:finalScale ended:YES cancelled:NO];
        return;
    } else if (active.count != 2) {
        // 少于两指或三指及以上并发连按时清除双指基准（P2-01）
        _pinchInitialDist = 0.0;
        _pinchFingerA = nil;
        _pinchFingerB = nil;
    }

    // 2. 逐指处理 Began / Moved / Ended / Cancelled
    for (NSTouch *t in [event touchesMatchingPhase:NSTouchPhaseBegan inView:self]) {
        const NSPoint pt = [t locationInView:self];
        id<NSObject, NSCopying> ident = (id<NSObject, NSCopying>)t.identity;
        if ([self handleFloatingFooterTouchDown:ident point:pt]) continue;

        const int tid = [self touchIdForIdentity:ident create:YES];
        [self dispatchTouchDown:tid point:pt now:now];
    }

    for (NSTouch *t in [event touchesMatchingPhase:NSTouchPhaseMoved inView:self]) {
        const NSPoint pt = [t locationInView:self];
        id<NSObject, NSCopying> ident = (id<NSObject, NSCopying>)t.identity;
        if (_draggingGrabber && [ident isEqual:_grabberTouchIdentity]) {
            const NSPoint curScreen = [self screenPointForLocalPoint:pt];
            const NSPoint delta = NSMakePoint(curScreen.x - _grabberLastScreenPt.x,
                                              curScreen.y - _grabberLastScreenPt.y);
            _grabberLastScreenPt = curScreen;
            [self.delegate multiTouchView:self didDragFloatingDelta:delta ended:NO cancelled:NO];
            continue;
        }
        // 漏 .began 补帧：未注册 identity 自动补走 touchDown
        const BOOL hadId = (_touchIdMap[ident] != nil);
        const int tid = [self touchIdForIdentity:ident create:YES];
        if (!hadId) {
            [self dispatchTouchDown:tid point:pt now:now];
        } else {
            [self dispatchTouchMove:tid point:pt now:now];
        }
    }

    for (NSTouch *t in [event touchesMatchingPhase:NSTouchPhaseEnded | NSTouchPhaseCancelled inView:self]) {
        const NSPoint pt = [t locationInView:self];
        const BOOL cancelled = (t.phase == NSTouchPhaseCancelled);
        id<NSObject, NSCopying> ident = (id<NSObject, NSCopying>)t.identity;
        if (_draggingGrabber && [ident isEqual:_grabberTouchIdentity]) {
            _draggingGrabber = NO;
            _grabberTouchIdentity = nil;
            [self.delegate multiTouchView:self didDragFloatingDelta:NSZeroPoint ended:YES cancelled:cancelled];
            continue;
        }
        if ([self handleFloatingFooterTouchUp:ident point:pt cancelled:cancelled]) continue;

        const int tid = [self touchIdForIdentity:ident create:NO];
        [_touchIdMap removeObjectForKey:ident];
        if (tid < 0) continue;
        if (cancelled) {
            [self dispatchTouchCancel:tid];
        } else {
            [self dispatchTouchUp:tid point:pt now:now];
        }
    }
}

- (BOOL)handleFloatingFooterTouchDown:(id<NSObject, NSCopying>)ident point:(NSPoint)pt {
    if (_presentationMode != PresentationMode::Floating) return NO;
    const pad::osk::Point p{pt.x, pt.y};
    if (!_floatingRegions.footer.contains(p)) return NO;

    if (_floatingRegions.grabberPill.expandedBy(18.0, 12.0).contains(p)) {
        _draggingGrabber = YES;
        _grabberTouchIdentity = ident;
        _grabberLastScreenPt = [self screenPointForLocalPoint:pt];
        return YES;
    }
    if (_floatingRegions.dismissButton.contains(p)) {
        [self scheduleDismissLongPressAtRect:_floatingRegions.dismissButton];
        return YES;
    }
    return _floatingRegions.globeButton.contains(p);
}

- (BOOL)handleFloatingFooterTouchUp:(id<NSObject, NSCopying>)ident point:(NSPoint)pt cancelled:(BOOL)cancelled {
    (void)ident;
    if (_presentationMode != PresentationMode::Floating) return NO;
    const pad::osk::Point p{pt.x, pt.y};
    if (!_floatingRegions.footer.contains(p)) return NO;

    [self cancelDismissLongPress];
    if (cancelled) return YES;

    if (_floatingRegions.globeButton.contains(p)) {
        [self.delegate multiTouchViewDidRequestGlobeCycle:self];
        return YES;
    }
    if (_floatingRegions.dismissButton.contains(p)) {
        if (!_dismissMenuFired) {
            [self.delegate multiTouchViewDidRequestDismiss:self];
        }
        _dismissMenuFired = NO;
        return YES;
    }
    return YES;
}

#pragma mark - 鼠标调试回退

- (void)mouseDown:(NSEvent *)event {
    if ((CACurrentMediaTime() - _lastDirectTouchTime) < 0.12) return;
    const NSPoint pt = [self convertPoint:event.locationInWindow fromView:nil];
    if ([self handleFloatingFooterTouchDown:@"mouse" point:pt]) return;
    [self dispatchTouchDown:999 point:pt now:CACurrentMediaTime()];
}

- (void)mouseDragged:(NSEvent *)event {
    if ((CACurrentMediaTime() - _lastDirectTouchTime) < 0.12) return;
    const NSPoint pt = [self convertPoint:event.locationInWindow fromView:nil];
    if (_draggingGrabber) {
        const NSPoint curScreen = [self screenPointForLocalPoint:pt];
        const NSPoint delta = NSMakePoint(curScreen.x - _grabberLastScreenPt.x,
                                          curScreen.y - _grabberLastScreenPt.y);
        _grabberLastScreenPt = curScreen;
        [self.delegate multiTouchView:self didDragFloatingDelta:delta ended:NO cancelled:NO];
        return;
    }
    [self dispatchTouchMove:999 point:pt now:CACurrentMediaTime()];
}

- (void)mouseUp:(NSEvent *)event {
    if ((CACurrentMediaTime() - _lastDirectTouchTime) < 0.12) return;
    const NSPoint pt = [self convertPoint:event.locationInWindow fromView:nil];
    if (_draggingGrabber) {
        _draggingGrabber = NO;
        _grabberTouchIdentity = nil;
        [self.delegate multiTouchView:self didDragFloatingDelta:NSZeroPoint ended:YES cancelled:NO];
        return;
    }
    if ([self handleFloatingFooterTouchUp:@"mouse" point:pt cancelled:NO]) return;
    [self dispatchTouchUp:999 point:pt now:CACurrentMediaTime()];
}

#pragma mark - 驱动纯 C++17 核心引擎

- (void)dispatchTouchDown:(int)tid point:(NSPoint)pt now:(CFTimeInterval)now {
    const pad::osk::Point p{pt.x, pt.y};
    const KeyCell *hit = KeyStrokeEngine::hitTest(p, _cells);
    if (hit) {
        [self highlightCell:*hit on:YES];
        if (hit->spec.role == KeyRole::Dismiss) {
            [self scheduleDismissLongPressAtRect:hit->visualRect];
        } else if (hit->spec.role == KeyRole::Character && _presentationMode != PresentationMode::Floating) {
            const uint8_t effMods = _engine.modifiers.effectiveMask();
            const BOOL upper = ((effMods & HidMod::kShift) != 0) || (_capsLockOn && hit->spec.isLetter());
            const std::string &lbl = (upper && !hit->spec.shiftedLabel.empty()) ? hit->spec.shiftedLabel : hit->spec.label;
            NSString *txt = [NSString stringWithUTF8String:lbl.c_str()] ?: @"";
            [self.delegate multiTouchView:self
                    didRequestCalloutText:txt
                                  isFlick:NO
                           anchorInScreen:[self screenRectForLocalRect:hit->visualRect]];
        }
    }
    const auto actions = _engine.touchDown(tid, p, now, _cells);
    if (_engine.isCursorTrackpadActive()) {
        [self updateTrackpadVisual:YES selection:_engine.isTrackpadSelectionActive()];
    }
    [self processEngineActions:actions];
}

- (void)dispatchTouchMove:(int)tid point:(NSPoint)pt now:(CFTimeInterval)now {
    const pad::osk::Point p{pt.x, pt.y};
    const auto actions = _engine.touchMove(tid, p, now, _cells);
    [self processEngineActions:actions];
}

- (void)dispatchTouchUp:(int)tid point:(NSPoint)pt now:(CFTimeInterval)now {
    [self cancelDismissLongPress];
    const pad::osk::Point p{pt.x, pt.y};
    const KeyCell *hit = KeyStrokeEngine::hitTest(p, _cells);
    const auto beforePressed = _engine.pressedKeyIds();
    [self.delegate multiTouchView:self didRequestCalloutText:nil isFlick:NO anchorInScreen:NSZeroRect];

    const BOOL suppressDismiss = _dismissMenuFired;
    _dismissMenuFired = NO;
    auto actions = _engine.touchUp(tid, p, now, _cells);
    const auto afterPressed = _engine.pressedKeyIds();
    auto stillPressed = [&](const std::string &keyId) {
        return std::find(afterPressed.begin(), afterPressed.end(), keyId) != afterPressed.end();
    };
    if (hit && !stillPressed(hit->spec.id)) {
        [self highlightCell:*hit on:NO];
    }
    // 仅对本次抬指后已不在按压集合中的键帽取消高亮，保护 6KRO 并发按住键的高亮状态
    for (const auto &c : _cells) {
        if (std::find(beforePressed.begin(), beforePressed.end(), c.spec.id) != beforePressed.end() &&
            !stillPressed(c.spec.id)) {
            [self highlightCell:c on:NO];
        }
    }
    if (suppressDismiss) {
        actions.erase(std::remove_if(actions.begin(), actions.end(), [](const EngineAction &a) {
            return a.kind == EngineActionKind::RequestDismiss;
        }), actions.end());
    }
    if (_engine.isCursorTrackpadActive()) {
        [self updateTrackpadVisual:YES selection:_engine.isTrackpadSelectionActive()];
    }
    [self processEngineActions:actions];
}

- (void)dispatchTouchCancel:(int)tid {
    [self cancelDismissLongPress];
    [self clearAllHighlightsImmediately];
    [self.delegate multiTouchView:self didRequestCalloutText:nil isFlick:NO anchorInScreen:NSZeroRect];
    const auto actions = _engine.touchCancel(tid);
    [self processEngineActions:actions];
}

- (void)processEngineActions:(const std::vector<EngineAction> &)actions {
    if (actions.empty()) return;
    BOOL needRebuild = NO;
    for (const auto &a : actions) {
        switch (a.kind) {
            case EngineActionKind::SwitchLayer:
            case EngineActionKind::ModifiersChanged:
            case EngineActionKind::ToggleCapsLock:
                needRebuild = YES;
                break;
            case EngineActionKind::CursorTrackpadBegan:
                [self.delegate multiTouchView:self didRequestCalloutText:nil isFlick:NO anchorInScreen:NSZeroRect];
                [self updateTrackpadVisual:YES selection:_engine.isTrackpadSelectionActive()];
                break;
            case EngineActionKind::CursorTrackpadEnded:
                [self updateTrackpadVisual:NO selection:NO];
                break;
            case EngineActionKind::ShowVariants:
            case EngineActionKind::UpdateVariantIndex:
                [self.delegate multiTouchView:self didRequestCalloutText:nil isFlick:NO anchorInScreen:NSZeroRect];
                break;
            default:
                break;
        }
    }
    if (needRebuild) {
        [self rebuildKeyplane];
    }
    [self.delegate multiTouchView:self didEmitEngineActions:actions];
    [self.delegate multiTouchView:self didUpdateTypedBuffer:_engine.typedBuffer()];
}

@end
