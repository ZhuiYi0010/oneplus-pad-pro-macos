/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * CaihongStatus 顶栏 Retina 离屏渲染器（基于 NSBitmapImageRep，零 QuartzCore 依赖）。
 * 适配深色/浅色菜单栏，支持签名去重与定宽槽位防抖，实时呈现整机功耗、温度、CPU、内存与网速。
 */
#ifndef OPD2404_CAIHONG_MENUBAR_RENDERER_H
#define OPD2404_CAIHONG_MENUBAR_RENDERER_H

#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#include <math.h>
#include <stdio.h>

#include "CaihongMetrics.h"
#include "CompanionPolicy.h"

static const CGFloat kCaihongMenuBarHeightPt = 22.0;

@interface CaihongMenuBarRenderer : NSObject
- (NSString *)signatureForSnapshot:(const CaihongTelemetrySnapshot *)snap
                             prefs:(CaihongBarDisplayPrefs)prefs
                         hasUpdate:(BOOL)hasUpdate;
- (NSImage *)renderIfNeededForSnapshot:(const CaihongTelemetrySnapshot *)snap
                                 prefs:(CaihongBarDisplayPrefs)prefs
                             hasUpdate:(BOOL)hasUpdate
                            appearance:(NSAppearance *)appearance
                                 scale:(CGFloat)scale
                              outWidth:(CGFloat *)outWidth
                           needsResize:(BOOL *)outNeedsResize;
- (void)invalidateCache;
@end

@implementation CaihongMenuBarRenderer {
    PadBarRenderState _renderState;
    NSString *_lastSignature;
    NSString *_lastAppearanceName;
    NSImage *_cachedImage;
    NSCache<NSString *, NSImage *> *_tintedSymbolCache;
}

- (instancetype)init {
    self = [super init];
    if (self) {
        memset(&_renderState, 0, sizeof(_renderState));
        _tintedSymbolCache = [[NSCache alloc] init];
        _tintedSymbolCache.countLimit = 64;
    }
    return self;
}

- (void)invalidateCache {
    memset(&_renderState, 0, sizeof(_renderState));
    _lastSignature = nil;
    _lastAppearanceName = nil;
    _cachedImage = nil;
    [_tintedSymbolCache removeAllObjects];
}

- (NSImage *)symbolNamed:(NSString *)name pointSize:(CGFloat)ptSize weight:(NSFontWeight)weight {
    NSImage *img = [NSImage imageWithSystemSymbolName:name accessibilityDescription:nil];
    if (!img) return nil;
    NSImageSymbolConfiguration *cfg = [NSImageSymbolConfiguration configurationWithPointSize:ptSize weight:weight];
    return [img imageWithSymbolConfiguration:cfg] ?: img;
}

- (void)drawTintedSymbol:(NSImage *)sym inRect:(NSRect)rect color:(NSColor *)color {
    if (!sym || rect.size.width <= 0.0 || rect.size.height <= 0.0) return;
    NSColor *resolved = [color colorUsingColorSpace:[NSColorSpace sRGBColorSpace]] ?: color;
    CGFloat r = 0.0, g = 0.0, b = 0.0, a = 1.0;
    BOOL canCache = NO;
    if (resolved.colorSpace == [NSColorSpace sRGBColorSpace]) {
        [resolved getRed:&r green:&g blue:&b alpha:&a];
        canCache = YES;
    }
    NSString *key = canCache
        ? [NSString stringWithFormat:@"%p|%.1fx%.1f|%.3f,%.3f,%.3f,%.3f|%@",
           (__bridge const void *)sym, sym.size.width, sym.size.height, r, g, b, a,
           [NSAppearance currentDrawingAppearance].name ?: @""]
        : nil;
    NSImage *tinted = key ? [_tintedSymbolCache objectForKey:key] : nil;
    if (!tinted) {
        NSSize symSize = sym.size;
        tinted = [NSImage imageWithSize:symSize flipped:NO drawingHandler:^BOOL(NSRect dstRect) {
            [sym drawInRect:dstRect fromRect:NSZeroRect operation:NSCompositingOperationSourceOver fraction:1.0];
            [resolved set];
            NSRectFillUsingOperation(dstRect, NSCompositingOperationSourceAtop);
            return YES;
        }];
        tinted.template = NO;
        if (key && tinted) {
            [_tintedSymbolCache setObject:tinted forKey:key];
        }
    }
    [tinted drawInRect:rect fromRect:NSZeroRect operation:NSCompositingOperationSourceOver fraction:1.0];
}

- (void)drawCompactPadGlyphInRect:(NSRect)rect color:(NSColor *)color hasUpdate:(BOOL)hasUpdate {
    [color setStroke];
    [color setFill];
    NSRect frameRect = NSMakeRect(rect.origin.x + 1.0, rect.origin.y + 2.5, rect.size.width - 2.0, rect.size.height - 5.0);
    NSBezierPath *frame = [NSBezierPath bezierPathWithRoundedRect:frameRect xRadius:2.2 yRadius:2.2];
    frame.lineWidth = 1.35;
    [frame stroke];

    NSBezierPath *arrows = [NSBezierPath bezierPath];
    arrows.lineWidth = 1.25;
    arrows.lineCapStyle = NSLineCapStyleRound;
    arrows.lineJoinStyle = NSLineJoinStyleRound;
    CGFloat midY = NSMidY(frameRect);
    CGFloat leftX = NSMinX(frameRect) + 3.2;
    CGFloat rightX = NSMaxX(frameRect) - 3.2;

    [arrows moveToPoint:NSMakePoint(leftX, midY + 1.6)];
    [arrows lineToPoint:NSMakePoint(rightX, midY + 1.6)];
    [arrows lineToPoint:NSMakePoint(rightX - 1.8, midY + 3.1)];

    [arrows moveToPoint:NSMakePoint(rightX, midY - 1.6)];
    [arrows lineToPoint:NSMakePoint(leftX, midY - 1.6)];
    [arrows lineToPoint:NSMakePoint(leftX + 1.8, midY - 3.1)];
    [arrows stroke];

    if (hasUpdate) {
        [[NSColor systemBlueColor] setFill];
        NSBezierPath *dot = [NSBezierPath bezierPathWithOvalInRect:
            NSMakeRect(NSMaxX(rect) - 4.2, NSMaxY(rect) - 5.2, 4.2, 4.2)];
        [dot fill];
    }
}

- (NSString *)powerTextForSnapshot:(const CaihongTelemetrySnapshot *)snap
                        outAccent:(BOOL *)outAccent
                       outSvooc:(BOOL *)outSvooc {
    if (outAccent) *outAccent = NO;
    if (outSvooc) *outSvooc = NO;
    if (!snap) return @"";

    char wBuf[24] = {0};
    if (snap->battery.external_power && snap->battery.is_charging) {
        int dw = (snap->power.input_deci_w > 0) ? snap->power.input_deci_w : snap->power.battery_deci_w;
        if (snap->power.supervooc_active && outSvooc) *outSvooc = YES;
        if (snap->power.fast_charging && outAccent) *outAccent = YES;
        if (dw > 0) {
            opd2404_format_watts_compact(dw, wBuf, sizeof(wBuf));
            return [NSString stringWithFormat:@"+%s", wBuf];
        }
        if (snap->battery.percent >= 0) {
            return [NSString stringWithFormat:@"%d%%", snap->battery.percent];
        }
        return @"CHG";
    }
    if (snap->power.load_deci_w > 0) {
        opd2404_format_watts_compact(snap->power.load_deci_w, wBuf, sizeof(wBuf));
        return [NSString stringWithUTF8String:wBuf];
    }
    if (snap->battery.percent >= 0) {
        return [NSString stringWithFormat:@"%d%%", snap->battery.percent];
    }
    return @"";
}

- (NSString *)signatureForSnapshot:(const CaihongTelemetrySnapshot *)snap
                             prefs:(CaihongBarDisplayPrefs)prefs
                         hasUpdate:(BOOL)hasUpdate {
    if (!snap || !prefs.liveBarEnabled) {
        return hasUpdate ? @"icon:upd" : @"icon:std";
    }

    NSMutableString *sig = [NSMutableString stringWithCapacity:96];
    [sig appendFormat:@"u%d:", hasUpdate ? 1 : 0];
    if (prefs.showPower) {
        BOOL fast = NO, svooc = NO;
        NSString *pw = [self powerTextForSnapshot:snap outAccent:&fast outSvooc:&svooc];
        [sig appendFormat:@"P=%@,%d,%d,%d|", pw, snap->battery.is_charging ? 1 : 0, fast ? 1 : 0, svooc ? 1 : 0];
    }
    if (prefs.showTemp && snap->thermal.has_cpu) {
        [sig appendFormat:@"T=%d,%d|", snap->thermal.cpu_deci_c / 10, (int)snap->cpuTempLevel];
    }
    if (prefs.showCpu && snap->cpuTotalPct >= 0) {
        [sig appendFormat:@"C=%d|", snap->cpuTotalPct];
    }
    if (prefs.showMemory && snap->memory.valid) {
        [sig appendFormat:@"M=%d,%d|", snap->memory.used_percent, snap->memory.pressure_level];
    }
    if (prefs.showNetwork) {
        char rxBuf[24] = {0}, txBuf[24] = {0};
        opd2404_format_net_rate(snap->rxBytesPerSec, rxBuf, sizeof(rxBuf));
        opd2404_format_net_rate(snap->txBytesPerSec, txBuf, sizeof(txBuf));
        [sig appendFormat:@"N=%d:%s/%s|", prefs.netDualRow ? 2 : 1, rxBuf, txBuf];
    }
    return sig;
}

- (NSImage *)renderIfNeededForSnapshot:(const CaihongTelemetrySnapshot *)snap
                                 prefs:(CaihongBarDisplayPrefs)prefs
                             hasUpdate:(BOOL)hasUpdate
                            appearance:(NSAppearance *)appearance
                                 scale:(CGFloat)scale
                              outWidth:(CGFloat *)outWidth
                           needsResize:(BOOL *)outNeedsResize {
    if (scale < 1.0) scale = 2.0;
    NSAppearance *effectiveApp = appearance ?: [NSAppearance currentDrawingAppearance];
    NSString *appName = effectiveApp.name ?: @"default";
    NSString *sig = [self signatureForSnapshot:snap prefs:prefs hasUpdate:hasUpdate];

    BOOL sigEq = (_lastSignature != nil && [_lastSignature isEqualToString:sig]);
    BOOL appEq = (_lastAppearanceName != nil && [_lastAppearanceName isEqualToString:appName]);

    if (!opd2404_bar_should_render(&_renderState, sigEq ? true : false, appEq ? true : false, (double)scale) &&
        _cachedImage != nil) {
        if (outWidth) *outWidth = (CGFloat)_renderState.width;
        if (outNeedsResize) *outNeedsResize = NO;
        return _cachedImage;
    }

    /* 收集要绘制的精简段 */
    NSMutableArray<NSDictionary *> *segments = [NSMutableArray array];
    NSFont *mainFont = [NSFont monospacedDigitSystemFontOfSize:11.5 weight:NSFontWeightMedium];
    NSFont *dualFont = [NSFont monospacedDigitSystemFontOfSize:9.0 weight:NSFontWeightMedium];

    if (snap && prefs.liveBarEnabled) {
        if (prefs.showPower) {
            BOOL fast = NO, svooc = NO;
            NSString *pw = [self powerTextForSnapshot:snap outAccent:&fast outSvooc:&svooc];
            if (pw.length > 0) {
                NSString *sym = snap->battery.is_charging
                    ? (fast ? @"bolt.fill" : @"bolt")
                    : @"gauge.with.dots.needle.33percent";
                [segments addObject:@{
                    @"kind": @"single",
                    @"symbol": sym,
                    @"text": pw,
                    @"minW": @(38.0),
                    @"tint": svooc ? @"svooc" : (fast ? @"fast" : @"normal")
                }];
            }
        }
        if (prefs.showTemp && snap->thermal.has_cpu) {
            NSString *tStr = [NSString stringWithFormat:@"%d°", (snap->thermal.cpu_deci_c + 5) / 10];
            NSString *tint = (snap->cpuTempLevel >= PAD_TEMP_LEVEL_HOT) ? @"hot"
                : (snap->cpuTempLevel == PAD_TEMP_LEVEL_WARM ? @"warm" : @"normal");
            [segments addObject:@{
                @"kind": @"single",
                @"symbol": @"thermometer.medium",
                @"text": tStr,
                @"minW": @(24.0),
                @"tint": tint
            }];
        }
        if (prefs.showCpu && snap->cpuTotalPct >= 0) {
            [segments addObject:@{
                @"kind": @"single",
                @"symbol": @"cpu",
                @"text": [NSString stringWithFormat:@"%d%%", snap->cpuTotalPct],
                @"minW": @(26.0),
                @"tint": @"normal"
            }];
        }
        if (prefs.showMemory && snap->memory.valid) {
            NSString *tint = (snap->memory.pressure_level == PAD_MEM_PRESSURE_CRITICAL) ? @"hot"
                : (snap->memory.pressure_level == PAD_MEM_PRESSURE_WARN ? @"warm" : @"normal");
            [segments addObject:@{
                @"kind": @"single",
                @"symbol": @"square.stack.3d.up",
                @"text": [NSString stringWithFormat:@"%d%%", snap->memory.used_percent],
                @"minW": @(26.0),
                @"tint": tint
            }];
        }
        if (prefs.showNetwork) {
            char rxBuf[24] = {0}, txBuf[24] = {0};
            opd2404_format_net_rate(snap->rxBytesPerSec, rxBuf, sizeof(rxBuf));
            opd2404_format_net_rate(snap->txBytesPerSec, txBuf, sizeof(txBuf));
            NSString *rxStr = [NSString stringWithUTF8String:rxBuf];
            NSString *txStr = [NSString stringWithUTF8String:txBuf];
            if (prefs.netDualRow) {
                [segments addObject:@{
                    @"kind": @"netDual",
                    @"top": [@"↓ " stringByAppendingString:rxStr],
                    @"bottom": [@"↑ " stringByAppendingString:txStr],
                    @"minW": @(56.0)
                }];
            } else {
                [segments addObject:@{
                    @"kind": @"single",
                    @"symbol": @"arrow.down",
                    @"text": rxStr,
                    @"minW": @(52.0),
                    @"tint": @"normal"
                }];
            }
        }
    }

    /* 计算精确宽度 */
    const CGFloat padX = 5.0;
    const CGFloat gap = 7.0;
    const CGFloat glyphW = 18.0;
    CGFloat totalW = padX * 2.0 + glyphW;

    NSMutableArray<NSNumber *> *segWidths = [NSMutableArray arrayWithCapacity:segments.count];
    for (NSDictionary *seg in segments) {
        CGFloat w = 0.0;
        if ([seg[@"kind"] isEqualToString:@"netDual"]) {
            NSSize s1 = [(NSString *)seg[@"top"] sizeWithAttributes:@{ NSFontAttributeName: dualFont }];
            NSSize s2 = [(NSString *)seg[@"bottom"] sizeWithAttributes:@{ NSFontAttributeName: dualFont }];
            w = fmax(fmax(ceil(s1.width), ceil(s2.width)), [seg[@"minW"] doubleValue]);
        } else {
            NSSize ts = [(NSString *)seg[@"text"] sizeWithAttributes:@{ NSFontAttributeName: mainFont }];
            CGFloat textW = fmax(ceil(ts.width), [seg[@"minW"] doubleValue]);
            w = 13.0 + 3.0 + textW;
        }
        [segWidths addObject:@(w)];
        totalW += gap + w;
    }

    totalW = ceil(totalW);
    NSInteger pixW = (NSInteger)ceil(totalW * scale);
    NSInteger pixH = (NSInteger)ceil(kCaihongMenuBarHeightPt * scale);
    if (pixW < 2) pixW = 2;
    if (pixH < 2) pixH = 2;

    NSBitmapImageRep *rep = [[NSBitmapImageRep alloc]
        initWithBitmapDataPlanes:NULL
                      pixelsWide:pixW
                      pixelsHigh:pixH
                   bitsPerSample:8
                 samplesPerPixel:4
                        hasAlpha:YES
                        isPlanar:NO
                  colorSpaceName:NSCalibratedRGBColorSpace
                    bitmapFormat:0
                     bytesPerRow:0
                    bitsPerPixel:0];
    rep.size = NSMakeSize(totalW, kCaihongMenuBarHeightPt);

    [NSGraphicsContext saveGraphicsState];
    NSGraphicsContext *ctx = [NSGraphicsContext graphicsContextWithBitmapImageRep:rep];
    [NSGraphicsContext setCurrentContext:ctx];
    ctx.imageInterpolation = NSImageInterpolationHigh;

    [effectiveApp performAsCurrentDrawingAppearance:^{
        [[NSColor clearColor] set];
        NSRectFill(NSMakeRect(0.0, 0.0, totalW, kCaihongMenuBarHeightPt));

        NSColor *fgColor = [NSColor labelColor];
        NSColor *subColor = [NSColor secondaryLabelColor];
        NSColor *svoocColor = [NSColor systemTealColor];
        NSColor *fastColor = [NSColor systemGreenColor];
        NSColor *warmColor = [NSColor systemOrangeColor];
        NSColor *hotColor = [NSColor systemRedColor];

        CGFloat x = padX;
        [self drawCompactPadGlyphInRect:NSMakeRect(x, 2.0, glyphW, 18.0) color:fgColor hasUpdate:hasUpdate];
        x += glyphW;

        for (NSUInteger i = 0; i < segments.count; ++i) {
            NSDictionary *seg = segments[i];
            CGFloat segW = [segWidths[i] doubleValue];
            x += gap;

            if ([seg[@"kind"] isEqualToString:@"netDual"]) {
                NSDictionary *attrsTop = @{
                    NSFontAttributeName: dualFont,
                    NSForegroundColorAttributeName: fgColor
                };
                NSDictionary *attrsBot = @{
                    NSFontAttributeName: dualFont,
                    NSForegroundColorAttributeName: subColor
                };
                [(NSString *)seg[@"top"] drawAtPoint:NSMakePoint(x, 10.5) withAttributes:attrsTop];
                [(NSString *)seg[@"bottom"] drawAtPoint:NSMakePoint(x, 0.5) withAttributes:attrsBot];
            } else {
                NSString *tintKey = seg[@"tint"] ?: @"normal";
                NSColor *symColor = fgColor;
                NSColor *txtColor = fgColor;
                if ([tintKey isEqualToString:@"svooc"]) {
                    symColor = svoocColor;
                    txtColor = svoocColor;
                } else if ([tintKey isEqualToString:@"fast"]) {
                    symColor = fastColor;
                } else if ([tintKey isEqualToString:@"warm"]) {
                    symColor = warmColor;
                } else if ([tintKey isEqualToString:@"hot"]) {
                    symColor = hotColor;
                    txtColor = hotColor;
                }

                NSImage *sym = [self symbolNamed:seg[@"symbol"] pointSize:11.0 weight:NSFontWeightSemibold];
                if (sym) {
                    NSSize ss = sym.size;
                    CGFloat sw = fmin(ss.width, 13.0);
                    CGFloat sh = fmin(ss.height, 13.0);
                    NSRect sRect = NSMakeRect(x + (13.0 - sw) * 0.5,
                                              (kCaihongMenuBarHeightPt - sh) * 0.5,
                                              sw, sh);
                    [self drawTintedSymbol:sym inRect:sRect color:symColor];
                }
                NSDictionary *attrs = @{
                    NSFontAttributeName: mainFont,
                    NSForegroundColorAttributeName: txtColor
                };
                NSString *txt = seg[@"text"];
                NSSize ts = [txt sizeWithAttributes:attrs];
                CGFloat ty = floor((kCaihongMenuBarHeightPt - ts.height) * 0.5 + 0.5);
                [txt drawAtPoint:NSMakePoint(x + 16.0, ty) withAttributes:attrs];
            }
            x += segW;
        }
    }];

    [NSGraphicsContext restoreGraphicsState];

    NSImage *image = [[NSImage alloc] initWithSize:NSMakeSize(totalW, kCaihongMenuBarHeightPt)];
    [image addRepresentation:rep];
    image.template = NO;

    BOOL resized = opd2404_bar_commit_needs_resize(&_renderState, (double)totalW, (double)scale) ? YES : NO;
    _lastSignature = [sig copy];
    _lastAppearanceName = [appName copy];
    _cachedImage = image;

    if (outWidth) *outWidth = totalW;
    if (outNeedsResize) *outNeedsResize = resized;
    return image;
}

@end

#endif /* OPD2404_CAIHONG_MENUBAR_RENDERER_H */
