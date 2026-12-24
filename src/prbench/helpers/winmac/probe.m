// SPDX-License-Identifier: GPL-3.0-or-later
// Verify execution AND completion. A signaled event alone can hide ignored work.
#import <Metal/Metal.h>
#import <os/log.h>
static int probe(uint64_t *data) {
    @autoreleasepool {
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        id<MTL4CommandQueue> queue = [device newMTL4CommandQueue];
        id<MTL4CommandAllocator> allocator = [device newCommandAllocator];
        id<MTL4CommandBuffer> buffer = [device newCommandBuffer];
        id<MTLSharedEvent> event = [device newSharedEvent];
        id<MTLBuffer> src = [device newBufferWithBytes:data length:8 options:MTLResourceStorageModeShared];
        id<MTLBuffer> dst = [device newBufferWithLength:8 options:MTLResourceStorageModeShared];
        id<MTLResidencySet> set = [device newResidencySetWithDescriptor:[MTLResidencySetDescriptor new] error:nil];
        if (!queue || !allocator || !buffer || !event || !src || !dst || !set) return 1;
        *(uint64_t *)dst.contents = 0;
        [set addAllocation:src];
        [set addAllocation:dst];
        [set commit];
        [buffer beginCommandBufferWithAllocator:allocator];
        [buffer useResidencySet:set];
        id<MTL4ComputeCommandEncoder> encoder = [buffer computeCommandEncoder];
        if (!encoder) return 2;
        [encoder copyFromBuffer:src sourceOffset:0 toBuffer:dst destinationOffset:0 size:8];
        [encoder endEncoding];
        [buffer endCommandBuffer];
        [queue commit:&buffer count:1];
        [queue signalEvent:event value:1];
        if (![event waitUntilSignaledValue:1 timeoutMS:5000]) return 3;
        data[1] = *(volatile uint64_t *)dst.contents;
        if (data[0] != data[1]) return 4;
        os_log(OS_LOG_DEFAULT, "prbench-metal4-ok-%{public}llx", (unsigned long long)data[1]);
        return 0;
    }
}
__attribute__((visibility("default"))) const void *__wine_unix_call_funcs[] = {probe};
