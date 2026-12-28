"""Select OPD2404 GPU context and native CPU backing for existing client VMs."""


def instrument_bo_map(source):
    """只改编译副本，在具体返回点标记原因，保留上游错误码和一次性缓存策略重试。"""
    start = source.index("IOReturn NativeAdrenoUserClient::mapBo(")
    end = source.index("\n}", start)
    body = source[start:end]
    prologue = """
    using Stage = PadA750MapDiag::Stage;
    auto reject = [&](IOReturn rc, Stage stage) {
        opd2404_map_diag.failure(native_adreno_map_fail, this, request, uint32_t(rc), stage);
        return rc;
    };
    bool retry = false;"""
    body = body.replace("\n{", "\n{" + prologue, 1)
    for marker, code, stage in (
        ("if(!request || !reply)", "kIOReturnBadArgument", "Input"),
        ("if(!open_)", "kIOReturnNotReady", "Client"),
        ("(request->iova&4095))", "kIOReturnBadArgument", "Input"),
        ("if(!entry || entry->unreleasable)", "kIOReturnBadArgument", "Handle"),
        ("if(entry->mapped_state)", "kIOReturnBusy", "AlreadyMapped"),
        ("window_bytes_ &&", "kIOReturnBadArgument", "Window"),
        ("if(require_uncached)", "kIOReturnBadArgument", "CacheRequest"),
        ("if(!entry->memory.ownerUncached())", "kIOReturnUnsupported", "UncachedProbe"),
        ("if(entry->memory.imported() && (permissions&2u) && request->writeback)", "kIOReturnBadArgument", "Writeback"),
        ("if (wantPrivateNonCoh", "kIOReturnIOError", "PrivatePool"),
        ("if (!coherent && entry->memory.imported()", "kIOReturnBadArgument", "Coherence"),
        ("if(status)", "status", "Vm"),
    ):
        pos = body.index("return ", body.index(marker))
        old = f"return {code};"
        if not body.startswith(old, pos):
            raise SystemExit(f"请复核映射失败分支 {marker}")
        label = "retry ? Stage::VmFallback : Stage::Vm" if stage == "Vm" else "Stage::" + stage
        body = body[:pos] + f"return reject({code}, {label});" + body[pos + len(old):]
    if body.count("return reject(") != 12 or body.count("return ") != 14:
        raise SystemExit("请复核映射返回路径")
    return source[:start] + body + source[end:]


def native_vm_sources(adreno, compile_view):
    page_header = '#include "PadA750NativePage.h"\n'
    smmu_memory = adreno / "NativeAdrenoSmmuMemory.cpp"
    context = compile_view(adreno / "NativeAdrenoGpuContext.cpp", {
        "static NativeAdrenoGpuContext *board_gpu_context;":
            """static NativeAdrenoGpuContext *board_gpu_context;
extern "C" boolean_t PE_parse_boot_argn(const char *,void *,int);
static ArmSmmu4KIo board_gpu_raw_io;
static size_t board_gpu_mair0_offset;
static int boardGpuWrite32LlccMair(void *cookie,size_t offset,uint32_t value)
{
    /* SM8650 QSMMUv500: AttrIndx 0 = 0xF4 (Inner NC, Outer WB-RA-WA / ARM_LPAE_MAIR_ATTR_INC_OWBRWA)
     * so GPU UCHE/CCU traffic allocates in the 3 MiB GPU LLCC slice (SCID 9) without CPU inner-cache snoops. */
    if(offset==board_gpu_mair0_offset && value==0x0000FF44u)value=0x0000FFF4u;
    return board_gpu_raw_io.write32(cookie,offset,value);
}
static int boardGpuRead32LlccMair(void *cookie,size_t offset,uint32_t *out)
{
    const int rc=board_gpu_raw_io.read32(cookie,offset,out);
    if(!rc && offset==board_gpu_mair0_offset && out && *out==0x0000FFF4u)*out=0x0000FF44u;
    return rc;
}""",
        "    if(ArmSmmu4KBindMmio(&mmio,&io)!=ArmSmmu4KSuccess)return kIOReturnBadArgument;\n    board_gpu_context=new NativeAdrenoGpuContext;":
            """    if(ArmSmmu4KBindMmio(&mmio,&io)!=ArmSmmu4KSuccess)return kIOReturnBadArgument;
    unsigned disable_llcc_mair=0;
    PE_parse_boot_argn("opd2404-gpu-no-llcc-mair",&disable_llcc_mair,sizeof(disable_llcc_mair));
    uint32_t id1=0;
    if(!disable_llcc_mair && !io.read32(io.cookie,0x24,&id1)) {
        const unsigned shift=(id1>>31)?16u:12u;
        const size_t pages=size_t(1)<<(((id1>>28)&7u)+1u);
        const size_t stride=size_t(1)<<shift;
        const size_t mair0_off=(pages+bank)*stride+0x38u;
        if(mair0_off+4u<=bytes) {
            board_gpu_raw_io=io;
            board_gpu_mair0_offset=mair0_off;
            io.write32=boardGpuWrite32LlccMair;
            io.read32=boardGpuRead32LlccMair;
        }
    }
    board_gpu_context=new NativeAdrenoGpuContext;""",
        "input_bits_=NativeAdrenoSmmuInputBits(report->id2);":
            "input_bits_ = NativeAdrenoSmmuInputBits(report->id2);\n"
            "        if (input_bits_ > 39) input_bits_ = 39;",
        "if(!status)status=buffers_[i].declareSynchronized();":
            "if (!status) status = buffers_[i].declareSynchronized();\n"
            "        if (!status && i > 0) status = buffers_[i].makeWriteCombined();",
        "status=vm_.map(&buffers_[i],0,kIovas[i],i?3u:5u,0,2,&handles_[i]);":
            "status = vm_.map(&buffers_[i], 0, kIovas[i], i == 0 ? 5u : 3u, 0, 2, &handles_[i]);",
        "status=p->vm_.map(&buffers_[i],0,kIovas[i],i?3u:5u,0,2,&p->handles_[i]);":
            "status = p->vm_.map(&buffers_[i], 0, kIovas[i], i == 0 ? 5u : 3u, 0, 2, &p->handles_[i]);",
        "        report->image=p->readback;":
            "        report->image = p->readback;\n"
            "        if (!status) {\n"
            "            constexpr uint32_t kStockActlr = 0x32b;\n"
            "            const size_t offset = p->context_offset + 4;\n"
            "            uint32_t actual = 0;\n"
            "            ArmSmmu4KProgramResult invalidated{};\n"
            "            if (io->write32(io->cookie, offset, kStockActlr) || io->barrier(io->cookie) ||\n"
            "                io->read32(io->cookie, offset, &actual) || actual != kStockActlr ||\n"
            "                ArmSmmu4KInvalidateAllOwnedContext(io, bank, smmu_.configHandle(), 1000, &invalidated))\n"
            "                status = kIOReturnIOError;\n"
            "        }",
    }, "")
    vm_src = adreno / "NativeAdrenoVm.cpp"
    vm_text = vm_src.read_text()
    submit = "if (padPublishMapping(m.memory, m.kind, distrust_write_combined_)) return fail(ArmSmmu4KIoError);"
    acquire = "if (padAcquireMapping(m.memory)) return fail(ArmSmmu4KIoError);"
    acquire_orig = "if(m.memory->acquireDeviceWrites(0,m.memory->bytes(),NativeAdrenoPhaseComplete))return fail(ArmSmmu4KIoError);"
    acquire_count = vm_text.count(acquire_orig)
    if acquire_count not in (2, 3):
        raise SystemExit(f"Review acquireDeviceWrites count in NativeAdrenoVm.cpp: {acquire_count}")
    vm_edits = {
        "static unsigned kindOf(const NativeAdrenoMemory *memory,unsigned permissions)":
            """static IOReturn padPublishMapping(NativeAdrenoMemory *memory, unsigned kind, bool distrust)
{
    const bool readImport = kind == NativeAdrenoKindImportRead;
    // SMMU permissions rule out GPU writes through a read-only mapping.
    const IOReturn status = memory->publishForDevice(0, memory->bytes(), !readImport, distrust, NativeAdrenoPhaseSubmit);
    if (!status && readImport)
        __atomic_fetch_add(&opd2404_read_clean_bytes[memory->readOnly() ? 0 : 1], memory->bytes(), __ATOMIC_RELAXED);
    return status;
}
static IOReturn padAcquireMapping(NativeAdrenoMemory *memory)
{
    const IOReturn status = memory->acquireDeviceWrites(0, memory->bytes(), NativeAdrenoPhaseComplete);
    if (!status && memory->imported() && memory->spanCount() && memory->spans()[0].physical)
        opd2404_note_gpu_cleaned_import(memory->spans()[0].physical, memory->bytes());
    return status;
}
static unsigned kindOf(const NativeAdrenoMemory *memory,unsigned permissions)""",
        "static bool coherentMapping(unsigned writeback) {return writeback && native_adreno_io_coherent;}":
            """static bool coherentMapping(const NativeAdrenoMemory *memory, unsigned writeback, unsigned shareability, unsigned permissions)
{
    return native_adreno_io_coherent && writeback && shareability == 3 &&
           ((memory->system() && !memory->writeCombined()) ||
            padGpuSnoopsReadImport(memory, permissions) ||
            padGpuSnoopsRwHostImport(memory, permissions, writeback, shareability));
}""",
        "coherentMapping(writeback)": "coherentMapping(memory, writeback, shareability, permissions)",
        "coherentMapping(record->writeback)": "coherentMapping(record->memory, record->writeback, record->shareability, record->permissions)",
        "coherentMapping(m->writeback)": "coherentMapping(m->memory, m->writeback, m->shareability, m->permissions)",
        "coherentMapping(m.writeback)": ("coherentMapping(m.memory, m.writeback, m.shareability, m.permissions)", vm_text.count("coherentMapping(m.writeback)")),
        acquire_orig: (acquire, acquire_count),
        'extern "C" {volatile uint32_t native_adreno_smmu_observe_diag[12];}':
            'extern "C" volatile uint32_t opd2404_smmu_observe_diag[15];\n'
            '#define native_adreno_smmu_observe_diag opd2404_smmu_observe_diag',
    }
    submit_old = (
        "        if(!(m.work&WorkSubmit))continue;\n"
        "        if(m.memory->publishForDevice(0,m.memory->bytes(),true,distrust_write_combined_,NativeAdrenoPhaseSubmit))return fail(ArmSmmu4KIoError);"
    )
    submit_m50 = (
        "        if(!(m.work&WorkSubmit))continue;\n"
        "        m.last_cleaned_cpu_tag=0;m.cleaned_lo_page=0;m.cleaned_hi_page=0;\n"
        "        if(m.memory->publishForDevice(0,m.memory->bytes(),true,distrust_write_combined_,NativeAdrenoPhaseSubmit))return fail(ArmSmmu4KIoError);"
    )
    if submit_m50 in vm_text:
        vm_edits[submit_m50] = (
            "        if (!(m.work & WorkSubmit)) continue;\n"
            "        m.last_cleaned_cpu_tag = 0; m.cleaned_lo_page = 0; m.cleaned_hi_page = 0;\n"
            "        " + submit
        )
    else:
        vm_edits[submit_old] = "        if (!(m.work & WorkSubmit)) continue;\n        " + submit
    scoped_old = "        ++visited;\n        if(m.memory->publishForDevice(0,m.memory->bytes(),true,distrust_write_combined_,NativeAdrenoPhaseSubmit))return fail(ArmSmmu4KIoError);"
    if scoped_old in vm_text:
        vm_edits[scoped_old] = "        ++visited;\n        " + submit
    # The common stall decoder has no DRAM callback on this board. Limit
    # diagnostic reads to an existing wired, owned system BO in this VM.
    # Never use a physical alias of an imported client IOSurface.
    if "static bool dramWord(" in vm_text:
        vm_edits["    if(!native_adreno_dram_read32)return false;"] = """    if (!native_adreno_dram_read32) {
        if (!memory.system() || memory.imported() || !value || (offset & 3) ||
            offset>=memory.bytes() || memory.bytes()-offset<4) return false;
        uint64_t pa=0;
        size_t run=0;
        if (!physicalAt(memory,offset,&pa,&run) || run<4 || !kernelDram(pa)) return false;
        const uintptr_t alias=phystokv(pa);
        if (!alias || (alias&3)) return false;
        *value=*reinterpret_cast<const volatile uint32_t *>(alias);
        return true;
    }"""
        page_header += 'extern "C" uintptr_t phystokv(uint64_t);\n'
    vm = compile_view(vm_src, vm_edits, page_header)
    return [smmu_memory, context, adreno / "NativeAdrenoSmmuContext.cpp", vm]
