// SPDX-License-Identifier: BSD-2-Clause-Patent
// The same signed IRIS33 image supplies the decoder and encoder on OPD2404.
#include <sys/param.h>
#include <sys/systm.h>
#include <sys/proc.h>
#include <sys/vnode.h>
#include <sys/uio.h>
#include <sys/fcntl.h>
#include <sys/kauth.h>
#include <IOKit/IOLib.h>
#include <libkern/crypto/sha2.h>
#include "QcomMdt.h"
#include "PadIrisBoard.h"

static int read_image(void *ctx, uint64_t offset, void *dest, size_t size)
{
    const struct PadIrisFirmware *fw = (const struct PadIrisFirmware *)ctx;
    if (!fw || !fw->file || offset > fw->file_bytes || size > fw->file_bytes - offset) return EINVAL;
    memcpy(dest, fw->file + offset, size);
    return 0;
}

int opd2404_iris_read_firmware(struct PadIrisFirmware *fw)
{
    vnode_t root = vfs_rootvnode();
    if (!root) return EAGAIN;
    vnode_put(root);
    vnode_t vnode = NULLVP;
    vfs_context_t ctx = vfs_context_kernel();
    int error = vnode_open(PAD_IRIS_PATH, FREAD, 0, 0, &vnode, ctx);
    if (error) return error;
    struct vnode_attr attr;
    VATTR_INIT(&attr);
    VATTR_WANTED(&attr, va_data_size);
    error = vnode_getattr(vnode, &attr, ctx);
    if (!error && (vnode_vtype(vnode) != VREG || !VATTR_IS_SUPPORTED(&attr, va_data_size) ||
                   attr.va_data_size < 4096 || attr.va_data_size > PAD_IRIS_REGION_BYTES)) error = EFTYPE;
    if (!error) {
        fw->file_bytes = (uint64_t)attr.va_data_size;
        fw->file = IOMallocData((size_t)fw->file_bytes);
        if (!fw->file) {
            fw->file_bytes = 0;
            error = ENOMEM;
        }
    }
    if (!error) {
        int resid = (int)fw->file_bytes;
        error = vn_rdwr(UIO_READ, vnode, (caddr_t)fw->file, (int)fw->file_bytes, 0, UIO_SYSSPACE,
                        IO_NOAUTH, vfs_context_ucred(ctx), &resid, vfs_context_proc(ctx));
        if (!error && resid) error = EIO;
    }
    vnode_close(vnode, FREAD, ctx);
    if (error) return error;
    // 动态按实际文件大小解析 MDT 段布局，签名合法性交由高通 TrustZone PAS 硬件认证以兼容各底包版本。
    if (qcom_mdt_parse(&fw->image, fw->file_bytes, read_image, fw) || !fw->image.relocatable ||
        qcom_mdt_span(&fw->image) > PAD_IRIS_REGION_BYTES) return EINVAL;
    for (unsigned i = 0; i < fw->image.count; ++i) {
        if (!fw->image.segment[i].load) continue;
        const QcomMdtSegment *seg = &fw->image.segment[i];
        if (seg->file_size && (seg->file_offset > fw->file_bytes ||
            seg->file_size > fw->file_bytes - seg->file_offset)) return EFTYPE;
        if (qcom_mdt_place(&fw->image, i, PAD_IRIS_REGION_BASE, PAD_IRIS_REGION_BYTES, &fw->offsets[i])) return EINVAL;
        ++fw->loads;
    }
    fw->metadata_bytes = qcom_mdt_metadata_size(&fw->image);
    if (!fw->metadata_bytes || fw->metadata_bytes > fw->file_bytes) return EFTYPE;
    fw->metadata = IOMallocData(fw->metadata_bytes);
    if (!fw->metadata) return ENOMEM;
    return qcom_mdt_metadata(&fw->image, read_image, fw, fw->metadata, fw->metadata_bytes) ? EINVAL : 0;
}

void opd2404_iris_release_firmware(struct PadIrisFirmware *fw)
{
    if (fw->metadata) IOFreeData(fw->metadata, fw->metadata_bytes);
    if (fw->file && fw->file_bytes) IOFreeData(fw->file, (size_t)fw->file_bytes);
    bzero(fw, sizeof(*fw));
}
