/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * OPD2404 / OPD2403 运行时内存分级与资源上限纯函数（零 IOKit / XNU 依赖）。
 * 根据物理可用内存容量（max_mem）动态适配 8 GB / 12 GB / 16 GB / 24 GB 机型：
 *  1) 钳制 XNU VM 内存压缩池页数上限，防止低内存机型因静态 boot-arg 超过物理内存导致主动 Swap 失效；
 *  2) 按容量档位选择 Adreno 750 2 MiB 连续显存池的开机常驻下限与峰值上限，同时锁定 16 GB 既有性能基线。
 */
#ifndef OPD2404_PAD_MEMORY_TIERS_H
#define OPD2404_PAD_MEMORY_TIERS_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 将静态配置的 VM 压缩池页数上限钳制在可用物理内存页数的 50% 以内。 */
static inline uint32_t opd2404_clamp_compressor_limit_pages(
    uint32_t configured_pages,
    uint64_t max_mem_bytes,
    uint32_t page_size)
{
    if (configured_pages == 0u || page_size == 0u || max_mem_bytes == 0u) {
        return configured_pages;
    }
    const uint64_t dynamic_max = (max_mem_bytes / (uint64_t)page_size) / 2ULL;
    if (dynamic_max > 0ULL && (uint64_t)configured_pages > dynamic_max) {
        return (uint32_t)dynamic_max;
    }
    return configured_pages;
}

/* 按物理内存容量（max_mem_bytes）选择 Adreno 750 显存池档位（每 slab = 2 MiB）。 */
static inline void opd2404_select_a750_slab_tiers(
    uint64_t max_mem_bytes,
    uint32_t *out_boot_slabs,
    uint32_t *out_max_slabs)
{
    uint32_t boot_slabs = 1408u; /* 16 GB 基线：2816 MiB 常驻 */
    uint32_t max_slabs = 1792u;  /* 16 GB 基线：3584 MiB 峰值 */

    if (max_mem_bytes > 0ULL && max_mem_bytes <= (8ULL << 30)) {
        /* 8 GB 机型（实测可用约 6.35 GiB）：512 MiB 常驻，1280 MiB 动态上限 */
        boot_slabs = 256u;
        max_slabs = 640u;
    } else if (max_mem_bytes > (8ULL << 30) && max_mem_bytes <= (12ULL << 30)) {
        /* 12 GB 机型（实测可用约 10.35 GiB）：1536 MiB 常驻，2560 MiB 动态上限 */
        boot_slabs = 768u;
        max_slabs = 1280u;
    } else if (max_mem_bytes > (18ULL << 30)) {
        /* 24 GB 扩容机（实测可用约 22.35 GiB）：3072 MiB 常驻，4096 MiB 动态上限 */
        boot_slabs = 1536u;
        max_slabs = 2048u;
    }

    if (out_boot_slabs != 0) {
        *out_boot_slabs = boot_slabs;
    }
    if (out_max_slabs != 0) {
        *out_max_slabs = max_slabs;
    }
}

#ifdef __cplusplus
}
#endif

#endif /* OPD2404_PAD_MEMORY_TIERS_H */
