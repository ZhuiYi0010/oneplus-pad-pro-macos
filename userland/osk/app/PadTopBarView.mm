// SPDX-License-Identifier: BSD-2-Clause-Patent
// 独立分层刷新的 6 上下文智能顶栏视图实现（100% 原生 SF Symbols，零 Emoji）。
#import "PadTopBarView.h"
#import "PadLiquidGlass.h"

#include <algorithm>
#include <cmath>

using namespace pad::osk;

namespace {
struct LaidOutTopItem {
    TopBarItem item;
    NSRect frame;
};
}  // namespace

@interface PadTopBarDirectTouchGR : NSGestureRecognizer
@property (nonatomic, copy, nullable) void (^onDown)(NSPoint pt);
@property (nonatomic, copy, nullable) void (^onUp)(NSPoint pt, BOOL cancelled);
@end

@implementation PadTopBarDirectTouchGR {
    NSPoint _lastTouchPoint;
    BOOL _hasLastTouchPoint;
}

- (instancetype)initWithTarget:(id)target action:(SEL)action {
    self = [super initWithTarget:target action:action];
    if (self) {
        self.allowedTouchTypes = NSTouchTypeMaskDirect;
        self.delaysPrimaryMouseButtonEvents = NO;
    }
    return self;
}

- (void)touchesBeganWithEvent:(NSEvent *)event {
    NSTouch *t = [event touchesMatchingPhase:NSTouchPhaseBegan inView:self.view].anyObject;
    if (!t) return;
    _lastTouchPoint = [t locationInView:self.view];
    _hasLastTouchPoint = YES;
    if (self.onDown) self.onDown(_lastTouchPoint);
    if (self.state == NSGestureRecognizerStatePossible) self.state = NSGestureRecognizerStateBegan;
}

- (void)touchesMovedWithEvent:(NSEvent *)event {
    NSTouch *t = [event touchesMatchingPhase:NSTouchPhaseMoved inView:self.view].anyObject;
    if (!t) return;
    _lastTouchPoint = [t locationInView:self.view];
    _hasLastTouchPoint = YES;
}

- (void)touchesEndedWithEvent:(NSEvent *)event {
    NSTouch *t = [event touchesMatchingPhase:NSTouchPhaseEnded inView:self.view].anyObject;
    if (t) {
        _lastTouchPoint = [t locationInView:self.view];
        _hasLastTouchPoint = YES;
        if (self.onUp) self.onUp(_lastTouchPoint, NO);
    } else if (_hasLastTouchPoint && [event touchesMatchingPhase:NSTouchPhaseTouching inView:self.view].count == 0) {
        if (self.onUp) self.onUp(_lastTouchPoint, NO);
    } else {
        if (self.onUp) self.onUp(NSZeroPoint, YES);
    }
    _hasLastTouchPoint = NO;
    self.state = NSGestureRecognizerStateEnded;
}

- (void)touchesCancelledWithEvent:(NSEvent *)event {
    (void)event;
    _hasLastTouchPoint = NO;
    if (self.onUp) self.onUp(NSZeroPoint, YES);
    self.state = NSGestureRecognizerStateCancelled;
}

@end

@implementation PadTopBarView {
    std::vector<std::string> _candidates;
    std::vector<LaidOutTopItem> _laidOut;
    BOOL _fnRowExpanded;
    NSInteger _pressedIndex;
    CFTimeInterval _lastDirectTouchTime;
}

- (instancetype)initWithFrame:(NSRect)frameRect {
    self = [super initWithFrame:frameRect];
    if (self) {
        _isDarkAppearance = YES;
        _presentationMode = PresentationMode::Docked;
        _landscapeStyle = LandscapeStyle::Comfort;
        _contextKind = InputContextKind::Normal;
        _imeBadgeLabel = @"";
        _pressedIndex = -1;
        self.wantsLayer = YES;
        self.allowedTouchTypes = NSTouchTypeMaskDirect;

        PadTopBarDirectTouchGR *gr = [[PadTopBarDirectTouchGR alloc] initWithTarget:nil action:nil];
        __weak __typeof__(self) weakSelf = self;
        gr.onDown = ^(NSPoint pt) {
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong) return;
            strong->_lastDirectTouchTime = CACurrentMediaTime();
            [strong handlePressAt:pt];
        };
        gr.onUp = ^(NSPoint pt, BOOL cancelled) {
            __strong __typeof__(weakSelf) strong = weakSelf;
            if (!strong) return;
            strong->_lastDirectTouchTime = CACurrentMediaTime();
            [strong handleReleaseAt:pt cancelled:cancelled];
        };
        [self addGestureRecognizer:gr];
    }
    return self;
}

- (BOOL)isFlipped { return YES; }
- (BOOL)isOpaque { return NO; }
- (BOOL)acceptsFirstMouse:(NSEvent *)event { (void)event; return YES; }

- (void)setIsDarkAppearance:(BOOL)isDarkAppearance {
    if (_isDarkAppearance == isDarkAppearance) return;
    _isDarkAppearance = isDarkAppearance;
    self.needsDisplay = YES;
}

- (void)setPresentationMode:(PresentationMode)presentationMode {
    if (_presentationMode == presentationMode) return;
    _presentationMode = presentationMode;
    if (presentationMode == PresentationMode::Floating) _fnRowExpanded = NO;
    [self rebuildItems];
}

- (void)setLandscapeStyle:(LandscapeStyle)landscapeStyle {
    if (_landscapeStyle == landscapeStyle) return;
    _landscapeStyle = landscapeStyle;
    [self rebuildItems];
}

- (void)setContextKind:(InputContextKind)contextKind {
    if (_contextKind == contextKind) return;
    _contextKind = contextKind;
    if (contextKind != InputContextKind::Terminal) _fnRowExpanded = NO;
    if (contextKind == InputContextKind::Password) _candidates.clear();
    [self rebuildItems];
}

- (void)setImeBadgeLabel:(NSString *)imeBadgeLabel {
    NSString *val = imeBadgeLabel ?: @"";
    if ([_imeBadgeLabel isEqualToString:val]) return;
    _imeBadgeLabel = [val copy];
    if (_contextKind == InputContextKind::CJK) [self rebuildItems];
}

- (void)setQuickTypeCandidates:(const std::vector<std::string> &)candidates {
    std::vector<std::string> next = (_contextKind == InputContextKind::Password)
        ? std::vector<std::string>{}
        : candidates;
    if (_candidates == next) return;
    _candidates = std::move(next);
    [self rebuildItems];
}

- (void)setFrameSize:(NSSize)newSize {
    [super setFrameSize:newSize];
    [self rebuildItems];
}

- (void)rebuildItems {
    const std::string imeUtf8 = _imeBadgeLabel.UTF8String ?: "";
    const auto specs = LayoutBuilder::buildTopBarItems(
        _contextKind, _candidates, _presentationMode, _landscapeStyle, _fnRowExpanded, imeUtf8, true);

    _laidOut.clear();
    const CGFloat padX = (_presentationMode == PresentationMode::Floating) ? 7.0 : 10.0;
    const CGFloat gap = 4.0;
    const CGFloat h = MAX(28.0, self.bounds.size.height - 10.0);
    const CGFloat y = std::round((self.bounds.size.height - h) * 0.5);
    const CGFloat availW = MAX(0.0, self.bounds.size.width - padX * 2.0 - gap * MAX(0, (NSInteger)specs.size() - 1));

    double fixedSum = 0.0;
    double totalMin = 0.0;
    int flexCount = 0;
    for (const auto &sp : specs) {
        totalMin += sp.minWidth;
        if (sp.flexible) ++flexCount;
        else fixedSum += sp.minWidth;
    }
    const double scale = std::min(1.0, availW / std::max(1.0, totalMin));
    const double leftover = std::max(0.0, availW - fixedSum * scale);
    const double flexW = flexCount > 0 ? (leftover / flexCount) : 0.0;

    CGFloat x = padX;
    for (const auto &sp : specs) {
        const CGFloat w = (CGFloat)(sp.flexible ? flexW : (sp.minWidth * scale));
        if (sp.kind != TopBarActionKind::Spacer && w >= 12.0) {
            _laidOut.push_back({sp, NSMakeRect(std::round(x), y, std::round(w), h)});
        }
        x += w + gap;
    }
    self.needsDisplay = YES;
}

- (NSInteger)indexAtPoint:(NSPoint)pt {
    for (NSInteger i = 0; i < (NSInteger)_laidOut.size(); ++i) {
        if (NSPointInRect(pt, _laidOut[(size_t)i].frame)) return i;
    }
    return -1;
}

- (void)handlePressAt:(NSPoint)pt {
    _pressedIndex = [self indexAtPoint:pt];
    self.needsDisplay = YES;
}

- (void)handleReleaseAt:(NSPoint)pt cancelled:(BOOL)cancelled {
    const NSInteger target = cancelled ? -1 : [self indexAtPoint:pt];
    const NSInteger fire = (target >= 0 && target == _pressedIndex) ? target : -1;

    // 最小 68 ms 视觉按压驻留
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(68 * NSEC_PER_MSEC)),
                   dispatch_get_main_queue(), ^{
        self->_pressedIndex = -1;
        self.needsDisplay = YES;
    });

    if (fire < 0 || fire >= (NSInteger)_laidOut.size()) return;
    const TopBarItem item = _laidOut[(size_t)fire].item;
    switch (item.kind) {
        case TopBarActionKind::Combo:
            [self.delegate topBarView:self didTriggerComboMods:item.mods usage:item.usage];
            break;
        case TopBarActionKind::Literal:
            [self.delegate topBarView:self didInsertLiteralText:[NSString stringWithUTF8String:item.payload.c_str()] ?: @""];
            break;
        case TopBarActionKind::QuickTypeCandidate:
            [self.delegate topBarView:self didAcceptQuickTypeCandidate:[NSString stringWithUTF8String:item.payload.c_str()] ?: @""];
            break;
        case TopBarActionKind::ClearField:
            [self.delegate topBarViewDidRequestClearField:self];
            break;
        case TopBarActionKind::ToggleFnRow:
            _fnRowExpanded = !_fnRowExpanded;
            [self rebuildItems];
            break;
        case TopBarActionKind::TogglePresentation:
            [self.delegate topBarViewDidRequestTogglePresentation:self];
            break;
        case TopBarActionKind::ToggleLandscapeStyle:
            [self.delegate topBarViewDidRequestToggleLandscapeStyle:self];
            break;
        case TopBarActionKind::DismissKeyboard:
            [self.delegate topBarViewDidRequestDismiss:self];
            break;
        case TopBarActionKind::StatusBadge:
        case TopBarActionKind::Spacer:
            break;
    }
}

- (void)mouseDown:(NSEvent *)event {
    if ((CACurrentMediaTime() - _lastDirectTouchTime) < 0.12) return;
    [self handlePressAt:[self convertPoint:event.locationInWindow fromView:nil]];
}

- (void)mouseUp:(NSEvent *)event {
    if ((CACurrentMediaTime() - _lastDirectTouchTime) < 0.12) return;
    [self handleReleaseAt:[self convertPoint:event.locationInWindow fromView:nil] cancelled:NO];
}

- (void)drawRect:(NSRect)dirtyRect {
    (void)dirtyRect;
    const BOOL isFloating = (_presentationMode == PresentationMode::Floating);
    const KbdPalette pal = KbdPalette::resolve(_isDarkAppearance, isFloating);
    NSColor *primaryFg = PadColorFromRGBA(pal.primaryFg);
    NSColor *secondaryFg = PadColorFromRGBA(pal.secondaryFg);
    NSColor *accentBg = PadColorFromRGBA(pal.accentKeyBg);

    // 底部分隔微线
    NSColor *divColor = _isDarkAppearance
        ? [NSColor.whiteColor colorWithAlphaComponent:0.10]
        : [NSColor.blackColor colorWithAlphaComponent:0.08];
    [divColor setFill];
    NSRectFill(NSMakeRect(12, self.bounds.size.height - 0.5, MAX(0.0, self.bounds.size.width - 24), 0.5));

    NSFont *font = [NSFont systemFontOfSize:isFloating ? 13.5 : 14.5 weight:NSFontWeightMedium];

    for (NSInteger i = 0; i < (NSInteger)_laidOut.size(); ++i) {
        const auto &entry = _laidOut[(size_t)i];
        const TopBarItem &item = entry.item;
        const NSRect r = entry.frame;
        const BOOL pressed = (i == _pressedIndex);
        const BOOL isBadge = (item.kind == TopBarActionKind::StatusBadge);

        NSColor *pillFill = nil;
        if (pressed && !isBadge) {
            pillFill = _isDarkAppearance
                ? [NSColor.whiteColor colorWithAlphaComponent:0.26]
                : [NSColor.blackColor colorWithAlphaComponent:0.14];
        } else if (item.emphasized && item.kind != TopBarActionKind::QuickTypeCandidate) {
            pillFill = [accentBg colorWithAlphaComponent:_isDarkAppearance ? 0.30 : 0.18];
        } else if (item.kind == TopBarActionKind::QuickTypeCandidate) {
            pillFill = _isDarkAppearance
                ? [NSColor.whiteColor colorWithAlphaComponent:item.emphasized ? 0.14 : 0.08]
                : [NSColor.blackColor colorWithAlphaComponent:item.emphasized ? 0.08 : 0.04];
        } else if (!isBadge) {
            pillFill = _isDarkAppearance
                ? [NSColor.whiteColor colorWithAlphaComponent:0.10]
                : [NSColor.blackColor colorWithAlphaComponent:0.05];
        }

        if (pillFill) {
            [pillFill setFill];
            [[NSBezierPath bezierPathWithRoundedRect:r xRadius:10.0 yRadius:10.0] fill];
        }

        NSColor *ink = isBadge ? secondaryFg : primaryFg;
        NSString *title = [NSString stringWithUTF8String:item.title.c_str()] ?: @"";
        NSString *sym = [NSString stringWithUTF8String:item.sfSymbol.c_str()] ?: @"";
        NSImage *img = sym.length ? PadRenderSFSymbol(sym, isFloating ? 13.5 : 14.5, NSFontWeightMedium, ink) : nil;

        NSDictionary *attrs = @{NSFontAttributeName: font, NSForegroundColorAttributeName: ink};
        const NSSize tsz = title.length ? [title sizeWithAttributes:attrs] : NSZeroSize;
        const NSSize isz = img ? img.size : NSZeroSize;
        const CGFloat spacing = (img && title.length) ? 4.0 : 0.0;
        const CGFloat totalW = isz.width + spacing + tsz.width;
        CGFloat cx = std::round(NSMidX(r) - totalW * 0.5);

        if (img) {
            [img drawInRect:NSMakeRect(cx, std::round(NSMidY(r) - isz.height * 0.5), isz.width, isz.height)
                   fromRect:NSZeroRect
                  operation:NSCompositingOperationSourceOver
                   fraction:1.0
             respectFlipped:YES
                      hints:nil];
            cx += isz.width + spacing;
        }
        if (title.length) {
            [title drawAtPoint:NSMakePoint(cx, std::round(NSMidY(r) - tsz.height * 0.5))
                withAttributes:attrs];
        }
    }
}

@end
