/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * 一加平板 Pro（OPD2404 / OPD2403）macOS 顶部状态栏一键切换系统工具。
 * 界面排版、矢量模板图标与双语文案由项目直接设计，后端通过特权 UNIX 域套接字与
 * boot-switch daemon 通信，执行单次切换并触发优雅重启。
 */
#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <IOKit/ps/IOPowerSources.h>
#import <IOKit/ps/IOPSKeys.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#define PAD_BOOTD_SOCK_PATH "/private/var/run/opd2404-boot.sock"
#define PAD_OSK_BIN_PATH    "/private/var/ngpu/bin/pad-osk"

static BOOL PadPrefersChinese(void) {
    NSArray<NSString *> *langs = [NSLocale preferredLanguages];
    if (langs.count > 0 && [langs[0] hasPrefix:@"zh"]) {
        return YES;
    }
    return NO;
}

static NSString *PadL(NSString *zh, NSString *en) {
    return PadPrefersChinese() ? zh : en;
}

static NSString *PadBootdRequest(NSString *command, NSString **errorOut) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        if (errorOut) *errorOut = PadL(@"无法创建系统通信连接。", @"Unable to open boot service socket.");
        return nil;
    }

    struct timeval tv = { .tv_sec = 2, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strlcpy(addr.sun_path, PAD_BOOTD_SOCK_PATH, sizeof(addr.sun_path));

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        if (errorOut) *errorOut = PadL(@"引导切换服务未就绪，请稍后重试。", @"Boot switch service is not ready.");
        return nil;
    }

    NSString *line = [command stringByAppendingString:@"\n"];
    NSData *payload = [line dataUsingEncoding:NSUTF8StringEncoding];
    ssize_t written = write(fd, payload.bytes, payload.length);
    if (written != (ssize_t)payload.length) {
        close(fd);
        if (errorOut) *errorOut = PadL(@"发送切换指令失败。", @"Failed to send switch command.");
        return nil;
    }

    char buf[512];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) {
        if (errorOut) *errorOut = PadL(@"引导服务未返回结果。", @"No response from boot service.");
        return nil;
    }
    buf[n] = '\0';
    NSString *reply = [[NSString stringWithUTF8String:buf]
        stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if ([reply hasPrefix:@"ERR"]) {
        if (errorOut) *errorOut = [reply substringFromIndex:MIN((NSUInteger)4, reply.length)];
        return nil;
    }
    return reply;
}

static NSString *PadBatterySummary(void) {
    CFTypeRef blob = IOPSCopyPowerSourcesInfo();
    if (!blob) {
        return nil;
    }
    CFArrayRef list = IOPSCopyPowerSourcesList(blob);
    NSString *summary = nil;
    if (list && CFArrayGetCount(list) > 0) {
        CFDictionaryRef desc = IOPSGetPowerSourceDescription(blob, CFArrayGetValueAtIndex(list, 0));
        if (desc) {
            NSNumber *cur = (__bridge NSNumber *)CFDictionaryGetValue(desc, CFSTR(kIOPSCurrentCapacityKey));
            NSNumber *max = (__bridge NSNumber *)CFDictionaryGetValue(desc, CFSTR(kIOPSMaxCapacityKey));
            NSNumber *charging = (__bridge NSNumber *)CFDictionaryGetValue(desc, CFSTR(kIOPSIsChargingKey));
            if (cur && max && max.integerValue > 0) {
                NSInteger pct = (cur.integerValue * 100) / max.integerValue;
                if (charging.boolValue) {
                    summary = [NSString stringWithFormat:PadL(@"电量 %ld%% · 充电中", @"Battery %ld%% · Charging"), (long)pct];
                } else {
                    summary = [NSString stringWithFormat:PadL(@"电量 %ld%%", @"Battery %ld%%"), (long)pct];
                }
            }
        }
    }
    if (list) CFRelease(list);
    CFRelease(blob);
    return summary;
}

static NSImage *PadCreateMenuBarIcon(void) {
    NSSize size = NSMakeSize(18.0, 18.0);
    NSImage *image = [NSImage imageWithSize:size flipped:NO drawingHandler:^BOOL(NSRect dstRect) {
        (void)dstRect;
        [[NSColor labelColor] setStroke];
        [[NSColor labelColor] setFill];

        // 极简平板外框
        NSBezierPath *frame = [NSBezierPath bezierPathWithRoundedRect:NSMakeRect(1.5, 3.0, 15.0, 12.0)
                                                              xRadius:2.2
                                                              yRadius:2.2];
        frame.lineWidth = 1.4;
        [frame stroke];

        // 中央双向切换箭头
        NSBezierPath *arrows = [NSBezierPath bezierPath];
        arrows.lineWidth = 1.3;
        arrows.lineCapStyle = NSLineCapStyleRound;
        arrows.lineJoinStyle = NSLineJoinStyleRound;

        // 上箭头向右
        [arrows moveToPoint:NSMakePoint(5.2, 10.6)];
        [arrows lineToPoint:NSMakePoint(12.6, 10.6)];
        [arrows lineToPoint:NSMakePoint(10.6, 12.3)];

        // 下箭头向左
        [arrows moveToPoint:NSMakePoint(12.8, 7.4)];
        [arrows lineToPoint:NSMakePoint(5.4, 7.4)];
        [arrows lineToPoint:NSMakePoint(7.4, 5.7)];
        [arrows stroke];

        return YES;
    }];
    image.template = YES;
    return image;
}

@interface PadCompanionController : NSObject <NSApplicationDelegate, NSMenuDelegate>
@property (nonatomic, strong) NSStatusItem *statusItem;
@property (nonatomic, strong) NSMenu *menu;
@property (nonatomic, copy) NSString *currentNextTarget;
@end

@implementation PadCompanionController

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
    self.statusItem.button.image = PadCreateMenuBarIcon();
    self.statusItem.button.toolTip = PadL(@"一加平板 Pro 启动切换", @"OnePlus Pad Pro Boot Switch");

    self.menu = [[NSMenu alloc] initWithTitle:@""];
    self.menu.delegate = self;
    self.statusItem.menu = self.menu;
    [self rebuildMenu];
}

- (NSString *)displayNameForTarget:(NSString *)target {
    if ([target isEqualToString:@"android"]) return @"Android";
    if ([target isEqualToString:@"menu"]) return PadL(@"启动菜单", @"Boot Menu");
    if ([target isEqualToString:@"fastboot"]) return @"Fastboot";
    return @"macOS";
}

- (void)refreshBootStatus {
    NSString *err = nil;
    NSString *reply = PadBootdRequest(@"status", &err);
    self.currentNextTarget = @"none";
    if (!reply) {
        return;
    }
    for (NSString *token in [reply componentsSeparatedByCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]) {
        if ([token hasPrefix:@"next="]) {
            self.currentNextTarget = [token substringFromIndex:5];
            break;
        }
    }
}

- (void)rebuildMenu {
    [self refreshBootStatus];
    [self.menu removeAllItems];

    NSMenuItem *header = [[NSMenuItem alloc] initWithTitle:PadL(@"一加平板 Pro", @"OnePlus Pad Pro")
                                                    action:nil
                                             keyEquivalent:@""];
    header.enabled = NO;
    [self.menu addItem:header];

    NSString *battery = PadBatterySummary();
    if (battery) {
        NSMenuItem *batItem = [[NSMenuItem alloc] initWithTitle:battery action:nil keyEquivalent:@""];
        batItem.enabled = NO;
        [self.menu addItem:batItem];
    }

    NSString *nextLabel = [NSString stringWithFormat:PadL(@"下次启动：%@", @"Next Boot: %@"),
                           [self displayNameForTarget:self.currentNextTarget]];
    NSMenuItem *nextItem = [[NSMenuItem alloc] initWithTitle:nextLabel action:nil keyEquivalent:@""];
    nextItem.enabled = NO;
    [self.menu addItem:nextItem];

    [self.menu addItem:[NSMenuItem separatorItem]];

    NSMenuItem *toggleOsk = [[NSMenuItem alloc] initWithTitle:PadL(@"显示 / 隐藏屏幕软键盘", @"Show / Hide On-Screen Keyboard")
                                                       action:@selector(actionToggleOsk:)
                                                keyEquivalent:@""];
    toggleOsk.target = self;
    [self.menu addItem:toggleOsk];

    [self.menu addItem:[NSMenuItem separatorItem]];

    NSMenuItem *toAndroid = [[NSMenuItem alloc] initWithTitle:PadL(@"重启至 Android…", @"Restart to Android…")
                                                       action:@selector(actionRestartAndroid:)
                                                keyEquivalent:@""];
    toAndroid.target = self;
    [self.menu addItem:toAndroid];

    NSMenuItem *toMenu = [[NSMenuItem alloc] initWithTitle:PadL(@"重启至启动菜单…", @"Restart to Boot Menu…")
                                                    action:@selector(actionRestartMenu:)
                                             keyEquivalent:@""];
    toMenu.target = self;
    [self.menu addItem:toMenu];

    NSMenuItem *toFastboot = [[NSMenuItem alloc] initWithTitle:PadL(@"重启至 Fastboot…", @"Restart to Fastboot…")
                                                        action:@selector(actionRestartFastboot:)
                                                 keyEquivalent:@""];
    toFastboot.target = self;
    [self.menu addItem:toFastboot];

    if (self.currentNextTarget && ![self.currentNextTarget isEqualToString:@"none"]) {
        [self.menu addItem:[NSMenuItem separatorItem]];
        NSMenuItem *clearItem = [[NSMenuItem alloc] initWithTitle:PadL(@"恢复默认启动 macOS", @"Keep Default macOS Boot")
                                                           action:@selector(actionClearNext:)
                                                    keyEquivalent:@""];
        clearItem.target = self;
        [self.menu addItem:clearItem];
    }

    [self.menu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *quitItem = [[NSMenuItem alloc] initWithTitle:PadL(@"退出状态栏工具", @"Quit Boot Switch")
                                                      action:@selector(terminate:)
                                               keyEquivalent:@"q"];
    quitItem.target = NSApp;
    [self.menu addItem:quitItem];
}

- (void)menuWillOpen:(NSMenu *)menu {
    (void)menu;
    [self rebuildMenu];
}

- (void)confirmAndRestartTo:(NSString *)target title:(NSString *)title {
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleInformational;
    alert.messageText = [NSString stringWithFormat:PadL(@"确定要重启并切换至 %@ 吗？", @"Restart into %@?"), title];
    alert.informativeText = PadL(@"请先保存当前文档，系统将自动关闭应用并重启。",
                                 @"Save open documents first. macOS will close running apps and restart.");
    [alert addButtonWithTitle:PadL(@"取消", @"Cancel")];
    [alert addButtonWithTitle:PadL(@"立即重启", @"Restart")];

    if ([alert runModal] != NSAlertSecondButtonReturn) {
        return;
    }

    NSString *err = nil;
    NSString *reply = PadBootdRequest([NSString stringWithFormat:@"restart %@", target], &err);
    if (!reply) {
        NSAlert *fail = [[NSAlert alloc] init];
        fail.alertStyle = NSAlertStyleWarning;
        fail.messageText = PadL(@"无法切换启动目标", @"Unable to Switch Boot Target");
        fail.informativeText = err ?: PadL(@"请确认后台引导服务正在运行。", @"Verify the boot switch service is active.");
        [fail runModal];
    }
}

- (void)actionToggleOsk:(id)sender {
    (void)sender;
    if (access(PAD_OSK_BIN_PATH, X_OK) == 0) {
        NSTask *task = [[NSTask alloc] init];
        task.executableURL = [NSURL fileURLWithPath:@PAD_OSK_BIN_PATH];
        task.arguments = @[@"--toggle"];
        NSError *err = nil;
        if ([task launchAndReturnError:&err]) {
            return;
        }
    }
    NSURL *url = [NSURL URLWithString:@"x-apple.systempreferences:com.apple.Accessibility-Settings.extension"];
    if (url) {
        [[NSWorkspace sharedWorkspace] openURL:url];
    }
}

- (void)actionRestartAndroid:(id)sender {
    (void)sender;
    [self confirmAndRestartTo:@"android" title:@"Android"];
}

- (void)actionRestartMenu:(id)sender {
    (void)sender;
    [self confirmAndRestartTo:@"menu" title:PadL(@"启动菜单", @"Boot Menu")];
}

- (void)actionRestartFastboot:(id)sender {
    (void)sender;
    [self confirmAndRestartTo:@"fastboot" title:@"Fastboot"];
}

- (void)actionClearNext:(id)sender {
    (void)sender;
    NSString *err = nil;
    if (!PadBootdRequest(@"set-next none", &err)) {
        NSAlert *fail = [[NSAlert alloc] init];
        fail.alertStyle = NSAlertStyleWarning;
        fail.messageText = PadL(@"未能恢复默认启动项", @"Unable to Reset Boot Target");
        fail.informativeText = err ?: @"";
        [fail runModal];
    }
    [self rebuildMenu];
}

@end

int main(int argc, const char *argv[]) {
    (void)argc;
    (void)argv;
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        PadCompanionController *controller = [[PadCompanionController alloc] init];
        app.delegate = controller;
        [app run];
    }
    return 0;
}
