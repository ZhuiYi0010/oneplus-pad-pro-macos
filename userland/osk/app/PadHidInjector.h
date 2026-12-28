// SPDX-License-Identifier: BSD-2-Clause-Patent
// 虚拟多点无冲 HID 键盘注入器、Unicode 文本分片注入、Carbon TIS 输入法切换与外接物理键盘监测。
#pragma once

#import <Foundation/Foundation.h>
#include <stdint.h>

NS_ASSUME_NONNULL_BEGIN

@interface PadInputSourceEntry : NSObject
@property (nonatomic, copy) NSString *sourceID;
@property (nonatomic, copy) NSString *localizedName;
@property (nonatomic, assign) BOOL selected;
@end

@interface PadHidInjector : NSObject

@property (nonatomic, copy, nullable) void (^onCapsLockChanged)(BOOL capsLockOn);
@property (nonatomic, copy, nullable) void (^onExternalKeyboardChanged)(BOOL connected);
@property (nonatomic, copy, nullable) void (^onTouchScreenEdge)(BOOL isDown);

@property (nonatomic, readonly) BOOL capsLockOn;
@property (nonatomic, readonly) BOOL hasExternalHardwareKeyboard;

- (BOOL)start;
- (void)stop;

// 0ms 非阻塞 HID 按键注入（运行于 QOS_CLASS_USER_INTERACTIVE 独立串行队列）
- (void)pulseKeyUsage:(uint8_t)usage modifiers:(uint8_t)mods;
- (void)pulseGlobeKey;
- (void)pulseCapsLockKey;
- (void)pulseConsumerUsage:(uint16_t)consumerUsage;
- (void)setHeldModifiers:(uint8_t)mods;
- (void)releaseAllKeys;

// 通过 CGEventKeyboardSetUnicodeString 分片注入短语、重音变体与 QuickType 候选
- (void)injectUnicodeText:(NSString *)text;
- (void)emitBackspaces:(NSUInteger)count;

// Carbon TIS 输入法状态与切换
- (NSString *)currentInputSourceName;
- (BOOL)isChineseInputSourceActive;
- (NSArray<PadInputSourceEntry *> *)selectableInputSources;
- (void)selectInputSourceByID:(NSString *)sourceID;
- (void)cycleInputSource;

@end

NS_ASSUME_NONNULL_END
