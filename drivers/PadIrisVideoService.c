// SPDX-License-Identifier: BSD-2-Clause-Patent
// OPD2404 VideoToolbox factory for clients decoding via VTDecoderXPCService.
// The in-process IRIS33 host already owns session setup and IOSurface I/O.
#include <CoreFoundation/CoreFoundation.h>
#include <CoreMedia/CMFormatDescription.h>
#include <VideoToolbox/VTErrors.h>

extern const CFStringRef kVTVideoDecoderSpecification_DecoderID __attribute__((weak_import));
extern OSStatus VTSelectAndCreateVideoDecoderInstance(CMVideoCodecType, CFAllocatorRef,
                                                       CFDictionaryRef, CFTypeRef *)
    __attribute__((weak_import));

static CFStringRef irisDecoder(CMVideoCodecType codec)
{
    switch (codec) {
    case kCMVideoCodecType_H264: return CFSTR("paravirtualized:com.unixnu.videodecoder.iris.avc");
    case kCMVideoCodecType_HEVC: return CFSTR("paravirtualized:com.unixnu.videodecoder.iris.hevc");
    case kCMVideoCodecType_VP9:  return CFSTR("paravirtualized:com.unixnu.videodecoder.iris.vp9");
    case kCMVideoCodecType_AV1:  return CFSTR("paravirtualized:com.unixnu.videodecoder.iris.av1");
    default: return NULL;
    }
}

__attribute__((visibility("default")))
OSStatus PadIrisCreateDecoder(CMVideoCodecType codec, CFAllocatorRef allocator, CFTypeRef *decoder)
{
    if (!decoder) return kVTParameterErr;
    *decoder = NULL;
    CFStringRef target = irisDecoder(codec);
    if (!target || !VTSelectAndCreateVideoDecoderInstance ||
        !&kVTVideoDecoderSpecification_DecoderID || !kVTVideoDecoderSpecification_DecoderID)
        return kVTCouldNotFindVideoDecoderErr;

    // An unqualified search can reselect this factory. Only the named
    // paravirtualized implementation may handle this request.
    const void *keys[] = {kVTVideoDecoderSpecification_DecoderID};
    const void *values[] = {target};
    CFDictionaryRef spec = CFDictionaryCreate(allocator, keys, values, 1,
                                               &kCFTypeDictionaryKeyCallBacks,
                                               &kCFTypeDictionaryValueCallBacks);
    if (!spec) return kVTAllocationFailedErr;
    OSStatus result = VTSelectAndCreateVideoDecoderInstance(codec, allocator, spec, decoder);
    CFRelease(spec);
    return result;
}
