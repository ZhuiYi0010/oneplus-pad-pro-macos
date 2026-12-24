// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define OPD2404_OSK_HID_PAGE_GENERIC_DESKTOP 0x01u
#define OPD2404_OSK_HID_USAGE_GD_KEYBOARD 0x06u
#define OPD2404_COVER_VENDOR_ID 0x22d9u
#define OPD2404_COVER_PRODUCT_ID 0x3869u

enum PadOskAction { PAD_OSK_NONE = 0, PAD_OSK_SHOW = 1, PAD_OSK_HIDE = 2 };

typedef struct {
    bool initialized;
    unsigned coverCount;
    unsigned externalCount;
    bool lastHasKeyboard;
} PadOskPolicy;

typedef struct {
    enum PadOskAction action;
    bool hasKeyboard;
    const char *reason;
} PadOskDecision;

static inline void opd2404_osk_init(PadOskPolicy *p) {
    memset(p, 0, sizeof(*p));
}

static inline bool opd2404_osk_is_cover_keyboard(const char *ioClass, uint32_t vendorId,
                                                  uint32_t productId, bool hasAttachProp,
                                                  bool attachPropValue) {
    // 有线和蓝牙服务断开时均会终止，旧驱动无需发布附着属性。
    return ((ioClass && strcmp(ioClass, "PadPogoKeyboard") == 0) ||
            (vendorId == OPD2404_COVER_VENDOR_ID && productId == OPD2404_COVER_PRODUCT_ID)) &&
           (!hasAttachProp || attachPropValue);
}

static inline bool opd2404_osk_is_external_keyboard(const char *ioClass, bool builtIn,
                                                     uint32_t vendorId, uint32_t productId,
                                                     const char *transport, uint32_t primaryUsagePage,
                                                     uint32_t primaryUsage) {
    return !builtIn && !opd2404_osk_is_cover_keyboard(ioClass, vendorId, productId, false, false) &&
           primaryUsagePage == OPD2404_OSK_HID_PAGE_GENERIC_DESKTOP &&
           primaryUsage == OPD2404_OSK_HID_USAGE_GD_KEYBOARD &&
           (!transport || strcmp(transport, "Virtual") != 0);
}

static inline PadOskDecision opd2404_osk_evaluate(PadOskPolicy *p, unsigned coverCount,
                                                  unsigned externalCount, bool oskEnabled,
                                                  bool switchControlActive) {
    const bool hasKeyboard = coverCount || externalCount;
    const bool wasInit = p->initialized;
    const bool changed = !wasInit || p->lastHasKeyboard != hasKeyboard;
    PadOskDecision out = {PAD_OSK_NONE, hasKeyboard, "unchanged"};
    p->initialized = true;
    p->coverCount = coverCount;
    p->externalCount = externalCount;
    p->lastHasKeyboard = hasKeyboard;

    if (switchControlActive) {
        out.reason = "switch-control-active";
    } else if (!hasKeyboard && !oskEnabled) {
        out.action = PAD_OSK_SHOW;
        out.reason = !wasInit ? "startup-no-keyboard" : changed ? "keyboard-removed" : "closed-without-keyboard";
    } else if (changed && hasKeyboard && oskEnabled) {
        out.action = PAD_OSK_HIDE;
        out.reason = wasInit ? "keyboard-present" : "startup-keyboard-present";
    } else if (changed) {
        if (hasKeyboard) out.reason = wasInit ? "already-hidden" : "startup-already-hidden";
        else out.reason = wasInit ? "already-shown" : "startup-already-shown";
    }
    return out;
}
