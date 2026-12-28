// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "PadA750Map.h"
#include <cassert>

int main() {
    struct Request {
        uint64_t handle, iova;
        uint32_t permissions, writeback, shareability, reserved;
    } req{7, 4096, 3, 0, 2, 0};
    PadA750MapDiag diag{};
    volatile uint32_t bins[7][2] = {};
    bins[5][0] = 10026;
    bins[5][1] = 143;
    bins[6][0] = 1;
    bins[6][1] = 7;
    auto fail = [&](uint32_t status, PadA750MapDiag::Stage where) {
        diag.failure(bins, &diag, &req, status, where);
    };
    // 注入指定返回值，只验证归因和分桶，不假定真实设备走过该分支。
    fail(0xe00002e7, diag.Vm);
    fail(0xe00002e7, diag.Vm);
    assert(diag.firstStage == diag.Vm && diag.underrunStage == diag.Vm && diag.repeats == 1);
    diag.success(true);
    fail(0xe00002e7, diag.Vm);
    req.reserved = 1;
    fail(0xe00002e7, diag.Vm);
    diag.failure(bins, &req, &req, 0xe00002e7, diag.Vm);
    assert(diag.repeats == 1 && bins[0][1] == 5 && diag.recovered == 1);
    fail(0xe00002c7, diag.UncachedProbe);
    fail(0xe00002c2, diag.Window);
    fail(0xe00002d5, diag.AlreadyMapped);
    fail(0xe00002d8, diag.Client);
    fail(0xe00002ca, diag.PrivatePool);
    assert(diag.overflow == 1 && diag.lastStage == diag.PrivatePool);
    assert(bins[5][0] == 10026 && bins[5][1] == 143 && bins[6][0] == 1 && bins[6][1] == 7);
    assert(bins[0][0] == 0xe00002e7 && diag.underrunStage == diag.Vm);
    fail(0xe00002e7, diag.VmFallback);
    assert(diag.underrunStage == diag.VmFallback && diag.firstStage == diag.Vm && bins[0][1] == 6);
}
