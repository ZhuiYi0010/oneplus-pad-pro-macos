// SPDX-License-Identifier: BSD-2-Clause-Patent
// 独立刷新的 6 上下文智能顶栏视图（QuickType 候选 / 密码框安全精简 / URL / 邮箱 / 终端 F1-F12 / 中文状态 + 形态切换）。
#pragma once

#import <AppKit/AppKit.h>
#include <string>
#include <vector>

#include "../engine/PadKbdGeometry.h"
#include "../engine/PadKbdLayout.h"

NS_ASSUME_NONNULL_BEGIN

@class PadTopBarView;

@protocol PadTopBarViewDelegate <NSObject>
- (void)topBarView:(PadTopBarView *)bar didTriggerComboMods:(uint8_t)mods usage:(uint8_t)usage;
- (void)topBarView:(PadTopBarView *)bar didInsertLiteralText:(NSString *)text;
- (void)topBarView:(PadTopBarView *)bar didAcceptQuickTypeCandidate:(NSString *)word;
- (void)topBarViewDidRequestClearField:(PadTopBarView *)bar;
- (void)topBarViewDidRequestTogglePresentation:(PadTopBarView *)bar;
- (void)topBarViewDidRequestToggleLandscapeStyle:(PadTopBarView *)bar;
- (void)topBarViewDidRequestDismiss:(PadTopBarView *)bar;
@end

@interface PadTopBarView : NSView

@property (nonatomic, weak, nullable) id<PadTopBarViewDelegate> delegate;
@property (nonatomic, assign) BOOL isDarkAppearance;
@property (nonatomic, assign) pad::osk::PresentationMode presentationMode;
@property (nonatomic, assign) pad::osk::LandscapeStyle landscapeStyle;
@property (nonatomic, assign) pad::osk::InputContextKind contextKind;
@property (nonatomic, copy) NSString *imeBadgeLabel;

- (void)setQuickTypeCandidates:(const std::vector<std::string> &)candidates;
- (void)rebuildItems;

@end

NS_ASSUME_NONNULL_END
