#!/usr/bin/env python3
"""验证合入的上游 Iris33 视频加固补丁（#213 / #323 / #272 / #271）及与 #23 的协同语义。"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.build_pad_iris_video import DEVICE, IRIS_PATCHES, stage_iris_sources
from tests.test_pad_video_size_change import IRIS

REPLACED = {
    "surfaceRoot": "return nullptr;",
    "openSurfaceClient": "return new IOUserClient;",
    "surfaceMethod": "return 0;",
    "processSurfaceClient": "return nullptr;",
    "lookupSurface": """
        static uint8_t fakePool[64 * 4096] __attribute__((aligned(4096)));
        view = {};
        view.id = id;
        view.base = uintptr_t(fakePool);
        view.size = 64 * 4096;
        view.format = 875704438; // '420v'
        view.planes = 2;
        view.plane[0].offset = 0;
        view.plane[0].bytesPerRow = 128;
        view.plane[1].offset = 128 * 96;
        view.plane[1].bytesPerRow = 128;
        return true;
    """,
}

HARNESS = r"""
#include <atomic>
#include <cassert>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <vector>
using std::chrono::steady_clock;
constexpr uint64_t Speed = 10;

typedef int IOReturn, kern_return_t, wait_result_t;
typedef uint32_t IOOptionBits, mach_port_t, mach_port_name_t;
typedef uint64_t AbsoluteTime;
typedef void *task_t, *ipc_space_t;
typedef std::thread *thread_t;
enum {
    kIOReturnSuccess = 0, kIOReturnError = -536870212, KERN_SUCCESS = 0,
    THREAD_TIMED_OUT = 1, THREAD_AWAKENED = 0, THREAD_UNINT = 0,
    kIODirectionInOut = 3, kIODirectionIn = 1, kIODirectionOut = 2,
    kIOMemoryPageable = 0x10000, kIOMemoryPersistent = 0x00010000,
    kIOMemoryIncoherentIOFlush = 1, kIOMemoryPhysicallyContiguous = 16,
    kIOMemoryKernelUserShared = 0, kMillisecondScale = 1000000,
    kIOMapAnywhere = 1, kIOMapPrefault = 0x10000000,
    kIOExternalMethodArgumentsCurrentVersion = 2
};
static task_t kernel_task;
static uint64_t mach_absolute_time() { return uint64_t(steady_clock::now().time_since_epoch().count()) * Speed; }
static void nanoseconds_to_absolutetime(uint64_t n, uint64_t *t) { *t = n; }
static void absolutetime_to_nanoseconds(uint64_t t, uint64_t *n) { *n = t; }
static void clock_interval_to_deadline(uint32_t n, uint32_t scale, uint64_t *t) { *t = mach_absolute_time() + uint64_t(n) * scale; }
static void IOSleep(unsigned ms) { std::this_thread::sleep_for(std::chrono::nanoseconds(uint64_t(ms) * 1000000 / Speed)); }

struct IOLock {
    std::mutex m;
    std::condition_variable c;
    std::atomic<std::thread::id> owner{};
};
static std::mutex gWorkerWakeMutex;
static std::set<const void *> gWorkerRunningAddrs;
static std::atomic<int> gWorkerWakeWithoutLock{0};
static IOLock *IOLockAlloc() { return new IOLock; }
static void IOLockFree(IOLock *l) { delete l; }
static void IOLockLock(IOLock *l) { l->m.lock(); l->owner.store(std::this_thread::get_id(), std::memory_order_relaxed); }
static void IOLockUnlock(IOLock *l) { l->owner.store(std::thread::id{}, std::memory_order_relaxed); l->m.unlock(); }
static void IOLockWakeup(IOLock *l, void *event, bool) {
    bool isWorkerRunning = false;
    {
        std::lock_guard g(gWorkerWakeMutex);
        isWorkerRunning = gWorkerRunningAddrs.count(event) != 0;
    }
    if (isWorkerRunning && l->owner.load(std::memory_order_relaxed) != std::this_thread::get_id())
        gWorkerWakeWithoutLock.fetch_add(1, std::memory_order_relaxed);
    l->c.notify_all();
}
static int IOLockSleep(IOLock *l, void *event, int) {
    if (event) {
        std::lock_guard g(gWorkerWakeMutex);
        gWorkerRunningAddrs.insert(event);
    }
    l->owner.store(std::thread::id{}, std::memory_order_relaxed);
    std::unique_lock<std::mutex> u(l->m, std::adopt_lock);
    l->c.wait(u);
    l->owner.store(std::this_thread::get_id(), std::memory_order_relaxed);
    u.release();
    return 0;
}
static int IOLockSleepDeadline(IOLock *l, void *, uint64_t t, int) {
    l->owner.store(std::thread::id{}, std::memory_order_relaxed);
    std::unique_lock<std::mutex> u(l->m, std::adopt_lock);
    const bool late = l->c.wait_until(u, steady_clock::time_point(steady_clock::duration(t / Speed))) == std::cv_status::timeout;
    l->owner.store(std::this_thread::get_id(), std::memory_order_relaxed);
    u.release();
    return late ? THREAD_TIMED_OUT : 0;
}
static void *IOMalloc(size_t n) { return malloc(n); }
static void *IOMallocZero(size_t n) { return calloc(1, n); }
static void IOFree(void *p, size_t) { free(p); }
#define IOMallocData IOMalloc
#define IOFreeData IOFree
static void IOLog(const char *, ...) {}
static int kernel_thread_start(void (*f)(void *, int), void *a, thread_t *t) { std::thread(f, a, 0).detach(); *t = nullptr; return 0; }
static void thread_deallocate(thread_t) {}
static thread_t current_thread() { return nullptr; }
static void thread_terminate(thread_t) {}
static task_t current_task() { return nullptr; }
static bool OSCompareAndSwapPtr(void *a, void *b, void *p) { return __sync_bool_compare_and_swap(static_cast<void **>(p), a, b); }

typedef void *thread_call_param_t;
typedef void (*thread_call_func_t)(thread_call_param_t, thread_call_param_t);
struct thread_call {
    thread_call_func_t func = nullptr;
    thread_call_param_t param0 = nullptr;
    std::mutex m;
    std::condition_variable cv;
    bool active = false;
    bool cancelled = false;
    uint64_t deadline = 0;
    std::thread worker;
};
typedef thread_call *thread_call_t;
static thread_call_t thread_call_allocate(thread_call_func_t func, thread_call_param_t param0) {
    auto *tc = new thread_call;
    tc->func = func;
    tc->param0 = param0;
    return tc;
}
static bool thread_call_enter_delayed(thread_call_t tc, uint64_t deadline) {
    if (!tc) return false;
    std::unique_lock<std::mutex> u(tc->m);
    const bool wasPending = tc->active;
    tc->deadline = deadline;
    tc->cancelled = false;
    if (!tc->active) {
        if (tc->worker.joinable()) tc->worker.join();
        tc->active = true;
        tc->worker = std::thread([tc] {
            for (;;) {
                std::unique_lock<std::mutex> l(tc->m);
                if (tc->cancelled) { tc->active = false; tc->cv.notify_all(); return; }
                const uint64_t now = mach_absolute_time();
                if (now >= tc->deadline) {
                    l.unlock();
                    tc->func(tc->param0, nullptr);
                    l.lock();
                    tc->active = false;
                    tc->cv.notify_all();
                    return;
                }
                tc->cv.wait_for(l, std::chrono::nanoseconds((tc->deadline - now) / Speed));
            }
        });
    } else {
        tc->cv.notify_all();
    }
    return wasPending;
}
static bool thread_call_cancel_wait(thread_call_t tc) {
    if (!tc) return false;
    std::thread toJoin;
    bool result = false;
    {
        std::unique_lock<std::mutex> u(tc->m);
        if (tc->active) {
            result = true;
            tc->cancelled = true;
            tc->cv.notify_all();
            tc->cv.wait(u, [tc] { return !tc->active; });
        }
        if (tc->worker.joinable()) toJoin = std::move(tc->worker);
    }
    if (toJoin.joinable()) toJoin.join();
    return result;
}
static bool thread_call_free(thread_call_t tc) {
    if (!tc) return false;
    thread_call_cancel_wait(tc);
    delete tc;
    return true;
}

template <class T> static bool PE_parse_boot_argn(const char *name, T *v, size_t) {
    if (strcmp(name, "vt-direct")) return false;
    *v = 0;
    return true;
}
static char *strnstr(const char *a, const char *b, size_t) { return const_cast<char *>(strstr(a, b)); }
#define OSSafeReleaseNULL(p) do { if (p) { (p)->release(); (p) = nullptr; } } while (0)

static std::atomic<int> gLastMemOptions{0};
static std::atomic<int> gLastMapOptions{0};
static std::atomic<bool> gFailPrepare{false};
static std::atomic<int> gBadComplete{0};
static std::atomic<int> gMapCalls{0};

struct OSObject { virtual ~OSObject() {} void retain() {} void release() { delete this; } };
struct IOMemoryMap : OSObject {
    std::vector<uint8_t> data;
    IOMemoryMap() : data(64 * 4096, 0) {}
    uint64_t getAddress() { return uint64_t(data.data()); }
    uint64_t getVirtualAddress() { return uint64_t(data.data()); }
};
struct IOMemoryDescriptor : OSObject {
    bool prepared = false;
    int prepare(int = 0) {
        if (gFailPrepare.load()) return kIOReturnError;
        prepared = true;
        return 0;
    }
    int complete(int = 0) {
        if (!prepared) gBadComplete.fetch_add(1);
        prepared = false;
        return 0;
    }
    int performOperation(int, uint64_t, uint64_t) { return 0; }
    static IOMemoryDescriptor *withAddressRange(uint64_t, uint64_t, IOOptionBits opts, task_t) {
        gLastMemOptions.store(int(opts));
        return new IOMemoryDescriptor;
    }
    IOMemoryMap *map(int opts = 0) { gLastMapOptions.store(opts); gMapCalls.fetch_add(1); return new IOMemoryMap; }
    IOMemoryMap *createMappingInTask(task_t, uint64_t, IOOptionBits opts, uint64_t = 0, uint64_t = 0) {
        gLastMapOptions.store(int(opts));
        gMapCalls.fetch_add(1);
        return new IOMemoryMap;
    }
    uint64_t getLength() { return 64 * 4096; }
    uint64_t getPhysicalSegment(uint64_t, uint64_t *, int = 0) { return 0; }
    uint64_t readBytes(uint64_t, void *, uint64_t) { return 0; }
};
struct IOBufferMemoryDescriptor : IOMemoryDescriptor {
    std::vector<uint8_t> bytes;
    static IOBufferMemoryDescriptor *inTaskWithOptions(task_t, IOOptionBits, uint64_t n, uint64_t = 0) {
        auto *b = new IOBufferMemoryDescriptor; b->bytes.resize(n); return b;
    }
    static IOBufferMemoryDescriptor *inTaskWithPhysicalMask(task_t t, IOOptionBits o, uint64_t n, uint64_t) {
        return inTaskWithOptions(t, o, n);
    }
    void *getBytesNoCopy() { return bytes.data(); }
};
struct IOService : OSObject {};
struct IOUserClient : OSObject { int clientClose() { return 0; } };

#include "IrisMedia.h"
#include "VtHost.inc"

struct Device {
    std::deque<std::pair<V4l2Buffer, std::vector<uint8_t>>> in;
    std::deque<V4l2Buffer> room;
    std::deque<int64_t> held;
    std::deque<std::pair<int64_t, bool>> ready;
    bool started = false, told = false;
};
static std::recursive_mutex deviceLock;
static std::map<uint32_t, Device> devices;
static std::atomic<uint32_t> opened{0}, open_now{0};
static std::atomic<int> decCmdStartCount{0};
static std::atomic<int> decCmdStopCount{0};
static std::atomic<bool> holdBackFrames{false};
static std::atomic<bool> emitDelay{false};
static std::atomic<int> inDeviceFrames{0};
static unsigned closeMs = 20;
static void (*sink)(void *, const uint8_t *, uint32_t);
static void tell(uint32_t kind, uint32_t id, const void *body, uint32_t n) {
    std::vector<uint8_t> e(8 + n);
    memcpy(e.data(), &kind, 4); memcpy(e.data() + 4, &id, 4); memcpy(e.data() + 8, body, n);
    std::thread([e] {
        std::this_thread::sleep_for(std::chrono::microseconds(100));
        sink(nullptr, e.data(), uint32_t(e.size()));
    }).detach();
}
static void tellBuffer(uint32_t id, const V4l2Buffer &b) { tell(1, id, &b, sizeof b); }
static void pump(uint32_t id, Device &d) {
    while (!d.in.empty()) {
        auto [b, bytes] = d.in.front();
        d.in.pop_front();
        const uint8_t *nal = bytes.data() + bytes.size() - 6;
        if (!d.told) {
            d.told = true;
            const uint32_t change[14] = {EventSourceChange};
            tell(2, id, change, sizeof change);
        }
        if (nal[1] == 0x88) d.started = true;
        if (d.started && !emitDelay.load()) {
            if (holdBackFrames.load()) d.held.push_back(b.sec);
            else d.ready.push_back({b.sec, false});
        }
        tellBuffer(id, b);
    }
    while (!d.ready.empty() && !d.room.empty()) {
        V4l2Buffer b = d.room.front();
        d.room.pop_front();
        b.sec = d.ready.front().first;
        b.flags = d.ready.front().second ? uint32_t(BufFlagLast) : 0;
        b.plane.bytesused = d.ready.front().second ? 0 : 64;
        d.ready.pop_front();
        tellBuffer(id, b);
    }
}
unsigned iris_media_devices(void) { return 1; }
bool iris_media_is_up(unsigned) { return true; }
const char *iris_media_card(unsigned) { return "simulated decoder"; }
void iris_media_set_sink(unsigned, void (*f)(void *, const uint8_t *, uint32_t), void *) { sink = f; }
int iris_media_open(unsigned, uint32_t *id) {
    std::lock_guard g(deviceLock);
    *id = ++opened;
    ++open_now;
    devices[*id];
    return 0;
}
int iris_media_close(unsigned, uint32_t id) {
    IOSleep(closeMs);
    std::lock_guard g(deviceLock);
    devices.erase(id);
    --open_now;
    return 0;
}
int iris_media_qbuf(unsigned, uint32_t id, void *p, IOMemoryDescriptor *m) {
    std::lock_guard g(deviceLock);
    V4l2Buffer b; memcpy(&b, p, sizeof b);
    Device &d = devices[id];
    if (b.type == TypeOutputMplane) {
        if (!m) return 0;
        const uint8_t *at = static_cast<uint8_t *>(static_cast<IOBufferMemoryDescriptor *>(m)->getBytesNoCopy());
        d.in.push_back({b, {at, at + b.plane.bytesused}});
        inDeviceFrames.fetch_add(1);
    } else {
        d.room.push_back(b);
    }
    pump(id, d);
    return 0;
}
int iris_media_ioctl(unsigned, uint32_t id, uint32_t code, void *p, uint32_t, uint32_t) {
    std::lock_guard g(deviceLock);
    Device &d = devices[id];
    uint32_t w[2];
    switch (code) {
    case IocQuerybuf: {
        V4l2Buffer b; memcpy(&b, p, sizeof b);
        b.plane.length = b.type == TypeOutputMplane ? (1u << 20) : 64 * 4096;
        memcpy(p, &b, sizeof b);
        return 0;
    }
    case IocGFmt: {
        V4l2Format f; memcpy(&f, p, sizeof f);
        f.width = 128; f.height = 96; f.pixelformat = cc("21VN");
        f.num_planes = 1; f.planes[0] = {64 * 4096, 128, {}};
        memcpy(p, &f, sizeof f);
        return 0;
    }
    case IocDecoderCmd:
        memcpy(w, p, 4);
        if (w[0] == DecCmdStop) {
            decCmdStopCount.fetch_add(1);
            while (!d.held.empty()) { d.ready.push_back({d.held.front(), false}); d.held.pop_front(); }
            d.ready.push_back({0, true});
            pump(id, d);
        } else if (w[0] == DecCmdStart) {
            decCmdStartCount.fetch_add(1);
        }
        return 0;
    case IocGCtrl:
        memcpy(w, p, 8); w[1] = 4; memcpy(p, w, 8); return 0;
    case IocStreamoff:
        memcpy(w, p, 4); if (w[0] == TypeCaptureMplane) d.room.clear(); return 0;
    case IocEnumFramesizes:
    case IocGSelection:
        return 22;
    default:
        return 0;
    }
}

struct GuestState {
    std::mutex m;
    std::condition_variable cv;
    std::map<uint64_t, int32_t> replies;
    std::deque<std::vector<uint8_t>> mail;
    std::vector<std::pair<int64_t, uint64_t>> droppedDemts;
    std::vector<Header> heldDemts;
    std::atomic<bool> holdDemtReply{false};
    std::atomic<bool> alive{true};
    std::atomic<uint64_t> nextReq{100};
    void *host = nullptr;
};
static bool fromHost(void *ctx, const uint8_t *m, uint32_t n) {
    auto *gs = static_cast<GuestState *>(ctx);
    std::lock_guard u(gs->m);
    gs->mail.emplace_back(m, m + n);
    gs->cv.notify_all();
    return true;
}
static void replyDemt(GuestState *gs, const Header &h) {
    uint8_t out[128];
    Writer w(out, sizeof out);
    w.header(h.type, FlagGuestReply, h.uuid, h.request);
    w.s32(cc(",err"), 0);
    if (h.type == cc("Dbuf")) w.uuid(cc(",uui"), h.uuid);
    const uint32_t surface = 7;
    vt_host_message(gs->host, out, w.size(), &surface, h.type == cc("Dbuf"));
}
static void mailman(GuestState *gs) {
    for (;;) {
        std::vector<uint8_t> msg;
        {
            std::unique_lock u(gs->m);
            gs->cv.wait(u, [&] { return !gs->mail.empty() || !gs->alive; });
            if (gs->mail.empty() && !gs->alive) break;
            msg = gs->mail.front();
            gs->mail.pop_front();
        }
        Header h;
        assert(header(msg.data(), uint32_t(msg.size()), h));
        if (h.flags & FlagReply) {
            int32_t e = 0;
            paramS32(msg.data(), uint32_t(msg.size()), cc(",err"), e);
            std::lock_guard u(gs->m);
            gs->replies[h.request] = e;
            gs->cv.notify_all();
            continue;
        }
        if (h.type == cc("Demt")) {
            int64_t frm = -1;
            int32_t inf = 0;
            paramS64(msg.data(), uint32_t(msg.size()), cc(",frm"), frm);
            paramS32(msg.data(), uint32_t(msg.size()), cc(",inf"), inf);
            std::lock_guard u(gs->m);
            if (inf & 2) gs->droppedDemts.push_back({frm, h.request});
            if (gs->holdDemtReply.load()) {
                gs->heldDemts.push_back(h);
                gs->cv.notify_all();
                continue;
            }
            gs->cv.notify_all();
        }
        if (h.flags & FlagHostRequest) replyDemt(gs, h);
    }
}
static void atom(std::vector<uint8_t> &v, uint32_t type, const std::vector<uint8_t> &b) {
    uint8_t h[8]; put32(h, uint32_t(b.size()) + 8); put32(h + 4, type);
    v.insert(v.end(), h, h + 8); v.insert(v.end(), b.begin(), b.end());
}
static void para(std::vector<uint8_t> &v, uint32_t key, uint32_t kind, const std::vector<uint8_t> &b) {
    std::vector<uint8_t> x(8); put32(x.data(), key); put32(x.data() + 4, kind);
    x.insert(x.end(), b.begin(), b.end()); atom(v, cc("para"), x);
}
static std::vector<uint8_t> be(uint64_t v, unsigned n) {
    std::vector<uint8_t> b(n);
    for (unsigned i = 0; i < n; ++i) b[i] = uint8_t(v >> (8 * (n - 1 - i)));
    return b;
}
static uint64_t post(GuestState *gs, const uint8_t uuid[16], uint32_t type, const std::vector<uint8_t> &body) {
    std::vector<uint8_t> m(HeaderBytes);
    uint8_t head[HeaderBytes];
    uint64_t req = gs->nextReq++;
    Writer w(head, sizeof head);
    w.header(type, FlagRequest, uuid, req);
    memcpy(m.data(), head, HeaderBytes);
    m.insert(m.end(), body.begin(), body.end());
    vt_host_message(gs->host, m.data(), uint32_t(m.size()), nullptr, 0);
    return req;
}
static bool waitReply(GuestState *gs, uint64_t req, unsigned ms) {
    std::unique_lock u(gs->m);
    return gs->cv.wait_for(u, std::chrono::nanoseconds(uint64_t(ms) * 1000000 / Speed), [&] { return gs->replies.count(req) != 0; });
}
static void openDec(GuestState *gs, const uint8_t uuid[16]) {
    std::vector<uint8_t> m;
    para(m, cc(",cod"), cc("=s32"), be(cc("avc1"), 4));
    assert(waitReply(gs, post(gs, uuid, cc("+dec"), m), 2000));
    const std::vector<uint8_t> sps = {0x67, 66, 0, 30, 0xf4, 0x0a, 0x0c, 0x80}, pps = {0x68, 0xce, 0x38, 0x80};
    std::vector<uint8_t> avcc = {1, 66, 0, 30, 0xff, 0xe1, 0, 8};
    avcc.insert(avcc.end(), sps.begin(), sps.end());
    avcc.insert(avcc.end(), {1, 0, 4});
    avcc.insert(avcc.end(), pps.begin(), pps.end());
    std::vector<uint8_t> d(86);
    put32(&d[4], cc("avc1")); d[33] = 128; d[35] = 96;
    atom(d, cc("avcC"), avcc); put32(&d[0], uint32_t(d.size()));
    m.clear(); para(m, cc(",fds"), cc("=dat"), d);
    assert(waitReply(gs, post(gs, uuid, cc("dsta"), m), 2000));
}
static std::vector<uint8_t> makeFrameBody(int64_t frame, char kind) {
    std::vector<uint8_t> nal = be(6, 4), sbuf, m;
    nal.insert(nal.end(), {uint8_t(kind == 'K' ? 0x65 : 0x41), uint8_t(kind == 'P' ? 0x98 : 0x88), 0x55, 0x55, 0x55, 0x55});
    atom(sbuf, cc("sdat"), nal);
    std::vector<uint8_t> s; atom(s, cc("sbuf"), sbuf);
    para(m, cc(",frm"), cc("=s64"), be(uint64_t(frame), 8));
    para(m, cc(",sbf"), cc("=dat"), s);
    para(m, cc(",dfl"), cc("=s32"), be(0, 4));
    return m;
}
static bool sendFrame(GuestState *gs, const uint8_t uuid[16], int64_t frame, char kind) {
    return waitReply(gs, post(gs, uuid, cc("dfrm"), makeFrameBody(frame, kind)), 5000);
}

#define CHECK(x) do { if (!(x)) { printf("FAIL line %d: %s\n", __LINE__, #x); fflush(stdout); _Exit(1); } } while (0)

int main(int argc, char **argv) {
    const std::string mode = argc > 1 ? argv[1] : "";
    const uint8_t uuid[16] = {9, 8, 7, 1};

    if (mode == "copy_and_prepare") {
        Client c{};
        c.lock = IOLockAlloc();
        c.send = [](void *, const uint8_t *, uint32_t) { return true; };
        Session s{};
        s.client = &c;
        s.lock = IOLockAlloc();
        s.width = s.captureWidth = 128;
        s.height = s.captureHeight = 96;
        s.captureStride = 128;
        s.encStride = 128;
        s.encScanline = 96;
        s.output[0].length = 64 * 4096;
        std::vector<uint8_t> buf(64 * 4096, 0);
        s.output[0].bytes = buf.data();
        s.frames[0] = {};
        s.frames[0].view.format = cc("420v");
        s.frames[0].view.planes = 2;
        s.frames[0].view.size = 64 * 4096;
        s.frames[0].view.plane[0] = {0, 128, 128, 96};
        s.frames[0].view.plane[1] = {128 * 96, 128, 64, 48};
        s.frameHead = 1;
        s.frameTail = 0;

        Mapped from{};
        from.bytes = buf.data();
        SurfaceView to = s.frames[0].view;
        gLastMemOptions = 0;
        gLastMapOptions = 0;
        copyFrame(&s, from, to);
        CHECK(gLastMemOptions.load() == int(kCopyMemory));
        CHECK(gLastMapOptions.load() == int(kCopyMapping));

        gFailPrepare = true;
        gBadComplete = 0;
        gMapCalls = 0;
        gLastMemOptions = 0;
        IOLockLock(s.lock);
        CHECK(feedFrame(&s));
        IOLockUnlock(s.lock);
        CHECK(gLastMemOptions.load() == int(kCopyMemory));
        CHECK(gBadComplete.load() == 0);
        CHECK(gMapCalls.load() == 0);

        gFailPrepare = false;
        IOLockFree(s.lock);
        IOLockFree(c.lock);
        puts("ok");
        return 0;
    }

    if (mode == "drain_anew") {
        // Hold frames until DecCmdStop so dfin performs a real drain (setting s->drained = true).
        holdBackFrames = true;
        GuestState gs;
        gs.host = vt_host_client_open(&gs, fromHost, nullptr, 1);
        std::thread mt(mailman, &gs);
        openDec(&gs, uuid);

        // First frame (K) held by decoder -> dfin drains it -> endDrain sets s->drained = true
        post(&gs, uuid, cc("dfrm"), makeFrameBody(0, 'K'));
        for (int i = 0; i < 100 && inDeviceFrames.load() < 1; ++i) IOSleep(10);
        CHECK(inDeviceFrames.load() == 1);
        CHECK(waitReply(&gs, post(&gs, uuid, cc("dfin"), {}), 2000));
        CHECK(decCmdStopCount.load() >= 1);
        const uint32_t openedAfterFirst = opened.load();
        const int startBeforeP = decCmdStartCount.load();

        // A non-sync frame (P) right after drain MUST stay in the same session and issue DecCmdStart (goOn)
        post(&gs, uuid, cc("dfrm"), makeFrameBody(1, 'P'));
        for (int i = 0; i < 100 && inDeviceFrames.load() < 2; ++i) IOSleep(10);
        CHECK(inDeviceFrames.load() == 2);
        CHECK(opened.load() == openedAfterFirst);
        CHECK(decCmdStartCount.load() == startBeforeP + 1);
        CHECK(waitReply(&gs, post(&gs, uuid, cc("dfin"), {}), 2000));

        // Now a sync sample (K) right after drain MUST begin anew (new session, NO DecCmdStart on old session)
        const int startBeforeK = decCmdStartCount.load();
        post(&gs, uuid, cc("dfrm"), makeFrameBody(10, 'K'));
        for (int i = 0; i < 100 && opened.load() == openedAfterFirst; ++i) IOSleep(10);
        CHECK(opened.load() == openedAfterFirst + 1);
        CHECK(decCmdStartCount.load() == startBeforeK);
        CHECK(waitReply(&gs, post(&gs, uuid, cc("dfin"), {}), 2000));

        CHECK(waitReply(&gs, post(&gs, uuid, cc("dinv"), {}), 2000));
        CHECK(gWorkerWakeWithoutLock.load() == 0);
        gs.alive = false; gs.cv.notify_all(); mt.join();
        vt_host_client_close(gs.host);
        puts("ok");
        return 0;
    }

    if (mode == "dinv_wait_demt") {
        // Post a frame that stays inside the decoder, hold Demt replies, then send dinv.
        // dinv must emit dropped Demt(42) and wait until the guest answers it.
        emitDelay = true;
        GuestState gs;
        gs.host = vt_host_client_open(&gs, fromHost, nullptr, 1);
        std::thread mt(mailman, &gs);
        openDec(&gs, uuid);

        gs.holdDemtReply = true;
        post(&gs, uuid, cc("dfrm"), makeFrameBody(42, 'K'));
        for (int i = 0; i < 100 && inDeviceFrames.load() < 1; ++i) IOSleep(10);
        CHECK(inDeviceFrames.load() == 1);

        const uint64_t dinvReq = post(&gs, uuid, cc("dinv"), {});
        {
            std::unique_lock u(gs.m);
            CHECK(gs.cv.wait_for(u, std::chrono::seconds(2), [&] { return !gs.droppedDemts.empty() && !gs.heldDemts.empty(); }));
            CHECK(gs.droppedDemts[0].first == 42);
        }
        IOSleep(150);
        {
            std::lock_guard u(gs.m);
            CHECK(gs.replies.count(dinvReq) == 0);
        }
        std::vector<Header> held;
        {
            std::lock_guard u(gs.m);
            held.swap(gs.heldDemts);
            gs.holdDemtReply = false;
        }
        for (const auto &h : held) replyDemt(&gs, h);
        CHECK(waitReply(&gs, dinvReq, 1000));
        CHECK(gWorkerWakeWithoutLock.load() == 0);
        gs.alive = false; gs.cv.notify_all(); mt.join();
        vt_host_client_close(gs.host);
        puts("ok");
        return 0;
    }

    if (mode == "dinv_timeout") {
        // If guest never answers dropped Demt, closeLimitOver fires after CloseMs and answers dinv.
        emitDelay = true;
        GuestState gs;
        gs.host = vt_host_client_open(&gs, fromHost, nullptr, 1);
        std::thread mt(mailman, &gs);
        openDec(&gs, uuid);

        gs.holdDemtReply = true;
        post(&gs, uuid, cc("dfrm"), makeFrameBody(99, 'K'));
        for (int i = 0; i < 100 && inDeviceFrames.load() < 1; ++i) IOSleep(10);
        CHECK(inDeviceFrames.load() == 1);

        const uint64_t dinvReq = post(&gs, uuid, cc("dinv"), {});
        IOSleep(200);
        {
            std::lock_guard u(gs.m);
            CHECK(gs.replies.count(dinvReq) == 0);
        }
        CHECK(waitReply(&gs, dinvReq, 3500));
        CHECK(gWorkerWakeWithoutLock.load() == 0);
        gs.alive = false; gs.cv.notify_all(); mt.join();
        vt_host_client_close(gs.host);
        puts("ok");
        return 0;
    }

    return 2;
}
"""


class UpstreamVtHardeningPatch(unittest.TestCase):
    def test_patch_stack_format_and_order(self):
        self.assertIn("opd2404-upstream-vt-hardening.patch", IRIS_PATCHES)
        aerial_idx = IRIS_PATCHES.index("opd2404-aerial-fast-handoff.patch")
        self.assertEqual(IRIS_PATCHES[aerial_idx + 1], "opd2404-upstream-vt-hardening.patch")
        for name in IRIS_PATCHES:
            path = DEVICE / "patches/iris33" / name
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {name}")
            self.assertNotIn(b"\r", raw, f"CR found in {name}")
            text = raw.decode("utf-8")
            self.assertTrue(text.startswith("--- a/") or "\n--- a/" in text, f"missing --- a/ header in {name}")
            self.assertTrue(text.startswith("+++ b/") or "\n+++ b/" in text, f"missing +++ b/ header in {name}")


@unittest.skipUnless(IRIS.is_dir(), "needs the pinned sources of the video driver")
class UpstreamVtHardeningBehavior(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.stage = cls.root / "stage"
        stage_iris_sources(IRIS, cls.stage, IRIS_PATCHES)
        text = re.sub(r"(?m)^#include <(IOKit|libkern|kern|pexpert)/.*\n", "", (cls.stage / "kernel/VtHost.cpp").read_text())
        for function, body in REPLACED.items():
            found = list(re.finditer(r"(?m)^(?!//)[\w_():*& ]*\b" + function + r"\([^;{]*\)\s*\{", text))
            assert len(found) == 1, function
            text = text[:found[0].end()] + " " + body + text[text.index("\n}\n", found[0].end()):]
        (cls.stage / "kernel/VtHost.inc").write_text(text)
        harness = cls.root / "harness.cpp"
        harness.write_text(HARNESS)
        cls.program = cls.root / "vt_hardening_test"
        subprocess.run(
            [
                "c++", "-std=gnu++20", "-w", "-g", "-O1", "-pthread", "-fsanitize=address,undefined",
                f"-I{cls.stage / 'kernel'}", f"-I{cls.stage / 'include'}",
                f"-I{DEVICE / 'package'}", f"-I{DEVICE / 'package/iris33'}",
                harness, "-o", cls.program,
            ],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def run_mode(self, mode):
        res = subprocess.run(
            [self.program, mode],
            text=True, capture_output=True, timeout=30,
            env={"ASAN_OPTIONS": "detect_leaks=0"},
        )
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "ok"), f"{mode}: {res.stdout}\n{res.stderr[-2000:]}")

    def test_vt_paravirt_clears_reused_surfaces(self):
        pv = (self.stage / "kernel/VtParavirt.cpp").read_text(encoding="utf-8")
        self.assertIn("memset(r.surfaces, 0, sizeof r.surfaces);", pv)
        self.assertIn("__atomic_fetch_add(&vt_paravirt_messages, 1, __ATOMIC_RELAXED)", pv)
        self.assertLess(
            pv.index("memset(r.surfaces, 0, sizeof r.surfaces);"),
            pv.index("for (unsigned i = 0; i < idCount; ++i) r.surfaces[i] = ids[i];"),
        )

    def test_worker_exits_wakeup_before_unlock(self):
        vh = (self.stage / "kernel/VtHost.cpp").read_text(encoding="utf-8")
        matches = list(re.finditer(
            r"s->workerRunning = false;\s+IOLockWakeup\(s->lock, &s->workerRunning, false\);[^\n]*\n\s+IOLockUnlock\(s->lock\);",
            vh,
        ))
        self.assertEqual(len(matches), 2)

    def test_copy_mapping_and_prepare_failure_no_complete(self):
        self.run_mode("copy_and_prepare")

    def test_drain_then_sync_sample_starts_new_session(self):
        self.run_mode("drain_anew")

    def test_dinv_drops_inflight_and_waits_for_demt_reply(self):
        self.run_mode("dinv_wait_demt")

    def test_dinv_times_out_when_demt_unanswered(self):
        self.run_mode("dinv_timeout")


if __name__ == "__main__":
    unittest.main()
