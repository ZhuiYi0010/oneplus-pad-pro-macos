// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

// 顺序固定，供 CaihongGpuMemory 的失败阶段字段使用。
struct PadA750MapDiag {
    enum Stage : uint32_t {
        Input = 1, Client, Handle, AlreadyMapped, Window, CacheRequest, UncachedProbe,
        Writeback, PrivatePool, Coherence, Vm, VmFallback
    };
    uint32_t firstStage, lastStage, lastStatus, underrunStage, repeats, overflow, retries, recovered;
    // 仅在 GPU 分发锁内比较相邻请求。地址和句柄不对外发布。
    const void *client;
    uint64_t handle, iova;
    uint32_t permissions, writeback, shareability, flags;

    void success(bool retry) {
        client = nullptr;
        if (retry) __atomic_fetch_add(&recovered, 1u, __ATOMIC_RELAXED);
    }

    template<class Request>
    void failure(volatile uint32_t (&bins)[7][2], const void *owner, const Request *req,
                 uint32_t status, Stage stage) {
        if (req && owner && owner == client && handle == req->handle && iova == req->iova &&
            permissions == req->permissions && writeback == req->writeback &&
            shareability == req->shareability && flags == req->reserved && lastStatus == status &&
            lastStage == stage)
            __atomic_fetch_add(&repeats, 1u, __ATOMIC_RELAXED);
        client = req ? owner : nullptr;
        if (req) {
            handle = req->handle;
            iova = req->iova;
            permissions = req->permissions;
            writeback = req->writeback;
            shareability = req->shareability;
            flags = req->reserved;
        }
        __atomic_store_n(&lastStage, uint32_t(stage), __ATOMIC_RELAXED);
        __atomic_store_n(&lastStatus, status, __ATOMIC_RELAXED);
        if (status == 0xe00002e7u)
            __atomic_store_n(&underrunStage, uint32_t(stage), __ATOMIC_RELAXED);

        // 第 5、6 行保存最后一次失败的 VM 和请求快照，不能借作溢出桶。
        for (unsigned i = 0; i < 5; ++i) {
            if (bins[i][0] && bins[i][0] != status) continue;
            if (!i && !bins[i][0]) __atomic_store_n(&firstStage, uint32_t(stage), __ATOMIC_RELAXED);
            __atomic_store_n(&bins[i][0], status, __ATOMIC_RELAXED);
            __atomic_fetch_add(&bins[i][1], 1u, __ATOMIC_RELAXED);
            return;
        }
        __atomic_fetch_add(&overflow, 1u, __ATOMIC_RELAXED);
    }
};

extern "C" PadA750MapDiag opd2404_map_diag;
