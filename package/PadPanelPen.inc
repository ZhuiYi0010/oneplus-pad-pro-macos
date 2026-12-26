// SPDX-License-Identifier: BSD-2-Clause-Patent
// The integrated NT36532 digitizer has its own pen transducer beside the fingers.
#include "PadTouchRotation.h"
extern "C" int opd2404_touch_get_rotation(void) __attribute__((weak_import));
extern "C" void opd2404_panel_pen_activity(bool inRange) __attribute__((weak_import));

class PadPanelPen : public PadTouchPointer {
    OSDeclareDefaultStructors(PadPanelPen)
    uint8_t last[10] = {1};
public:
    OSString *newProductString() const override { return OSString::withCString("OPD2404 NT36532 pen"); }
    bool start(IOService *provider) override {
        char uuid[37]{};
        if (opd2404_builtin_display_uuid(uuid))
            setProperty("displayUUID", uuid);
        return setProperty("DisplayIntegrated", true) && PadTouchPointer::start(provider);
    }
    IOReturn newReportDescriptor(IOMemoryDescriptor **out) const override {
        if (!out) return kIOReturnBadArgument;
        static const uint8_t bytes[] = {
            0x05,0x0d, 0x09,0x02, 0xa1,0x01, 0x85,0x01, // Digitizers/Pen, report 1
            0x09,0x20, 0xa1,0x00,                       // Stylus physical collection
            0x09,0x42, 0x09,0x32, 0x09,0x44, 0x09,0x5a, // tip, in range, two barrel switches
            0x15,0x00, 0x25,0x01, 0x75,0x01, 0x95,0x04, 0x81,0x02,
            0x81,0x03,                                   // four padding bits
            0x05,0x01, 0x55,0x0e, 0x65,0x11,             // GenericDesktop, Exp -2 (0.1mm), cm
            0x09,0x30, 0x15,0x00, 0x26,0x2f,0x75,        // X logical 0..29999
            0x35,0x00, 0x46,0xc4,0x09,                   // X physical 0..2500 (250.0mm)
            0x75,0x10, 0x95,0x01, 0x81,0x02,
            0x09,0x31, 0x26,0xcf,0x52,                   // Y logical 0..21199
            0x46,0xea,0x06, 0x81,0x02,                   // Y physical 0..1770 (177.0mm)
            0x55,0x00, 0x65,0x00, 0x35,0x00, 0x45,0x00,  // reset unit & physical globals
            0x05,0x0d, 0x09,0x30, 0x26,0xff,0x3f, 0x81,0x02, // tip pressure 0..16383
            0x09,0x3d, 0x09,0x3e, 0x15,0xc4, 0x25,0x3c, // X/Y tilt -60..60 degrees
            0x35,0xc4, 0x45,0x3c, 0x65,0x14, 0x75,0x08, 0x95,0x02, 0x81,0x02,
            0xc0,0xc0
        };
        *out = IOBufferMemoryDescriptor::withBytes(bytes, sizeof(bytes), kIODirectionNone);
        return *out ? kIOReturnSuccess : kIOReturnNoMemory;
    }
    void publish(const uint8_t (&report)[10]) {
        if (!memcmp(report, last, sizeof(last))) return;
        if (send(report, sizeof(last)) == kIOReturnSuccess) {
            memcpy(last, report, sizeof(last));
            __atomic_add_fetch(&reports, 1u, __ATOMIC_RELAXED);
        } else __atomic_add_fetch(&errors, 1u, __ATOMIC_RELAXED);
    }
    void leaveRange() {
        if (!last[1]) return;
        const uint8_t lift[] = {1, 0, last[2], last[3], last[4], last[5], 0, 0, 0, 0};
        publish(lift);
    }
    unsigned reports = 0, errors = 0;
};
OSDefineMetaClassAndStructors(PadPanelPen, PadTouchPointer)

static PadPanelPen *panelPen;
static PadTouchRotationState panelPenRot = {0u, 0u, 0u};
static bool panelPenTipDown = false;

extern "C" void opd2404_pen_start(IOService *provider)
{
    auto *pen = new PadPanelPen;
    if (!pen) return;
    const bool attached = pen->init() && pen->attach(provider);
    if (attached && pen->start(provider)) {
        __atomic_store_n(&panelPen, pen, __ATOMIC_RELEASE);
    } else {
        if (attached) pen->detach(provider);
        pen->release();
    }
}

extern "C" void opd2404_pen_reset()
{
    panelPenTipDown = false;
    if (&opd2404_panel_pen_activity) opd2404_panel_pen_activity(false);
    if (panelPen) panelPen->leaveRange();
}

extern "C" void opd2404_pen_frame(const uint8_t *p)
{
    if (!panelPen || (p[0] != 1 && p[0] != 0xff)) return;
    uint8_t sum = 0;
    for (unsigned i = 0; i < 14; ++i) sum += p[i];
    if (sum) return;
    const unsigned pressure = (unsigned(p[5]) << 8) | p[6];
    if (p[0] == 0xff || (!pressure && !p[9] && !p[10])) {
        panelPenTipDown = false;
        if (&opd2404_panel_pen_activity) opd2404_panel_pen_activity(false);
        panelPen->leaveRange();
        return;
    }
    if (&opd2404_panel_pen_activity) opd2404_panel_pen_activity(true);
    const unsigned x = (unsigned(p[1]) << 8) | p[2], y = (unsigned(p[3]) << 8) | p[4];
    const int tiltX = int8_t(p[7]), tiltY = int8_t(p[8]);
    if (x >= 21200 || y >= 30000 || pressure >= 16384 ||
        tiltX < -60 || tiltX > 60 || tiltY < -60 || tiltY > 60) return;
    if (&opd2404_touch_get_rotation) {
        const int reqDeg = opd2404_touch_get_rotation();
        if (reqDeg >= 0) (void)opd2404_touch_rot_request(&panelPenRot, static_cast<uint32_t>(reqDeg));
    }
    /* 悬停（pressure == 0）或新落笔首帧允许锁存新角度；连续落笔书写途中保持原角度防跳变 */
    const uint32_t rot = opd2404_touch_rot_latch(&panelPenRot, panelPenTipDown ? 0 : 1);
    panelPenTipDown = (pressure != 0);
    uint32_t outX = y;
    uint32_t outY = 21199u - x;
    int outTiltX = tiltY;
    int outTiltY = -tiltX;
    if (rot != 0u) {
        opd2404_touch_map_scaled(rot, static_cast<int32_t>(outX), static_cast<int32_t>(outY),
                                 OPD2404_PANEL_LOGICAL_W, OPD2404_PANEL_LOGICAL_H,
                                 29999u, 21199u, &outX, &outY);
        opd2404_pen_rotate_tilt(rot, outTiltX, outTiltY, &outTiltX, &outTiltY);
    }
    const uint8_t flags = uint8_t(2 | (pressure != 0) | ((p[11] & 3) << 2));
    const uint8_t report[] = {1, flags, uint8_t(outX), uint8_t(outX >> 8),
        uint8_t(outY), uint8_t(outY >> 8), p[6], p[5], uint8_t(outTiltX), uint8_t(outTiltY)};
    panelPen->publish(report);
}

extern "C" void opd2404_pen_stats(unsigned *reports, unsigned *errors)
{
    auto *pen = __atomic_load_n(&panelPen, __ATOMIC_ACQUIRE);
    *reports = pen ? __atomic_load_n(&pen->reports, __ATOMIC_RELAXED) : 0;
    *errors = pen ? __atomic_load_n(&pen->errors, __ATOMIC_RELAXED) : 0;
}
