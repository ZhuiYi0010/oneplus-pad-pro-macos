/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#include "PadBootBridgeLib.h"
#include <Library/ArmSmcLib.h>
#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/DebugLib.h>
#include <Library/IoLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Library/UefiRuntimeServicesTableLib.h>
#include <Protocol/BlockIo.h>
#include <Protocol/PartitionInfo.h>
#include <Protocol/SimpleFileSystem.h>

/* 每个固件映像独立定位分区。介质改变或任一槽读失败时禁止回写。 */
typedef struct {
  EFI_BLOCK_IO_PROTOCOL *Block;
  UINT32 MediaId;
  EFI_STATUS Error;
} PAD_DISK;

STATIC PAD_DISK mDisk;

EFI_STATUS EFIAPI
PadBootBridgeInit (VOID)
{
  STATIC CONST UINT8 Type[] = BOOT_GUARD_PART_TYPE_GPT;
  EFI_HANDLE *Handles;
  EFI_PARTITION_INFO_PROTOCOL *Info;
  EFI_BLOCK_IO_PROTOCOL *Block;
  EFI_BLOCK_IO_MEDIA *Media;
  EFI_STATUS Status;
  UINTN Count, Index;

  if (mDisk.Block != NULL) {
    // 前一次写入失败不应屏蔽下一次读取，尤其是只读介质上的暂停计数。
    if (mDisk.Block->Media->MediaId != mDisk.MediaId) {
      return EFI_MEDIA_CHANGED;
    }
    mDisk.Error = EFI_SUCCESS;
    return EFI_SUCCESS;
  }
  Status = gBS->LocateHandleBuffer (ByProtocol, &gEfiPartitionInfoProtocolGuid,
                                   NULL, &Count, &Handles);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  Status = EFI_NOT_FOUND;
  for (Index = 0; Index < Count; ++Index) {
    if (EFI_ERROR (gBS->HandleProtocol (Handles[Index], &gEfiPartitionInfoProtocolGuid, (VOID **)&Info)) ||
        Info->Type != PARTITION_TYPE_GPT ||
        CompareMem (Info->Info.Gpt.PartitionName, L"macos_nvram", sizeof (L"macos_nvram")) != 0 ||
        CompareMem (&Info->Info.Gpt.PartitionTypeGUID, Type, sizeof (Type)) != 0) {
      continue;
    }
    if (mDisk.Block != NULL) {
      Status = EFI_COMPROMISED_DATA;
      break;
    }
    Status = gBS->HandleProtocol (Handles[Index], &gEfiBlockIoProtocolGuid, (VOID **)&Block);
    if (EFI_ERROR (Status)) {
      break;
    }
    Media = Block->Media;
    if (!Media->MediaPresent || !Media->LogicalPartition || Media->BlockSize == 0 ||
        BOOT_GUARD_SLOT_BYTES % Media->BlockSize != 0 ||
        Media->LastBlock < BOOT_GUARD_SLOTS * (BOOT_GUARD_SLOT_BYTES / Media->BlockSize) - 1 ||
        (Media->IoAlign > 1 && (Media->IoAlign & (Media->IoAlign - 1)) != 0)) {
      Status = EFI_UNSUPPORTED;
      break;
    }
    mDisk.Block = Block;
    mDisk.MediaId = Media->MediaId;
    mDisk.Error = EFI_SUCCESS;
  }
  FreePool (Handles);
  if (EFI_ERROR (Status)) {
    mDisk.Block = NULL;
  }
  return Status;
}

STATIC int
TransferSlot (PAD_DISK *Disk, unsigned Slot, UINT8 *Read, CONST UINT8 *Write)
{
  EFI_BLOCK_IO_PROTOCOL *Block = Disk->Block;
  EFI_LBA Lba;
  UINT8 *Page;
  EFI_STATUS Status;

  if (Slot >= BOOT_GUARD_SLOTS || Block == NULL || (Write && EFI_ERROR (Disk->Error))) {
    return -1;
  }
  if (!Block->Media->MediaPresent || Block->Media->MediaId != Disk->MediaId) {
    Disk->Error = EFI_MEDIA_CHANGED;
    return -1;
  }
  Lba = Slot * (BOOT_GUARD_SLOT_BYTES / Block->Media->BlockSize);
  Page = AllocateAlignedPages (1, MAX (EFI_PAGE_SIZE, Block->Media->IoAlign));
  if (Page == NULL) {
    Disk->Error = EFI_OUT_OF_RESOURCES;
    return -1;
  }
  if (Write != NULL) {
    ZeroMem (Page, BOOT_GUARD_SLOT_BYTES);
    CopyMem (Page, Write, BOOT_GUARD_RECORD_BYTES);
    Status = Block->WriteBlocks (Block, Disk->MediaId, Lba, BOOT_GUARD_SLOT_BYTES, Page);
    if (!EFI_ERROR (Status)) {
      Status = Block->FlushBlocks (Block);
    }
  } else {
    Status = Block->ReadBlocks (Block, Disk->MediaId, Lba, BOOT_GUARD_SLOT_BYTES, Page);
    if (!EFI_ERROR (Status)) {
      CopyMem (Read, Page, BOOT_GUARD_RECORD_BYTES);
    }
  }
  FreeAlignedPages (Page, 1);
  if (EFI_ERROR (Status)) {
    Disk->Error = Status;
    return -1;
  }
  return 0;
}

STATIC int ReadSlot (void *Ctx, unsigned Slot, boot_guard_u8 *Record)
{
  return TransferSlot (Ctx, Slot, Record, NULL);
}

STATIC int WriteSlot (void *Ctx, unsigned Slot, const boot_guard_u8 *Record)
{
  return TransferSlot (Ctx, Slot, NULL, Record);
}

STATIC CONST struct boot_guard_io mGuard = {ReadSlot, WriteSlot, &mDisk};

BOOLEAN EFIAPI
PadBootBridgeConsumeHandoff (OUT struct stage0_record *Record)
{
  return (BOOLEAN)pad_consume_stage0_record ((volatile void *)(UINTN)PAD_STAGE0_MAILBOX_BASE, Record);
}

EFI_STATUS EFIAPI
PadBootBridgeReadGuard (OUT struct boot_guard *Guard)
{
  EFI_STATUS Status = PadBootBridgeInit ();
  boot_guard_zero (Guard);
  if (EFI_ERROR (Status)) {
    return Status;
  }
  boot_guard_read (&mGuard, Guard);
  return mDisk.Error;
}

EFI_STATUS EFIAPI
PadBootBridgeRecordDarwinAttempt (IN BOOLEAN UsedPrev)
{
  EFI_STATUS Status = PadBootBridgeInit ();
  if (EFI_ERROR (Status)) {
    return Status;
  }
  return pad_darwin_record_attempt (&mGuard, UsedPrev) == 0 ? EFI_SUCCESS : EFI_DEVICE_ERROR;
}

EFI_STATUS EFIAPI
PadBootBridgeRecordLinuxAttempt (VOID)
{
  EFI_STATUS Status = PadBootBridgeInit ();
  if (EFI_ERROR (Status)) {
    return Status;
  }
  return boot_guard_note_linux (&mGuard) ? EFI_SUCCESS : EFI_DEVICE_ERROR;
}

EFI_STATUS EFIAPI
PadBootBridgeClearLauncher (VOID)
{
  EFI_STATUS Status = PadBootBridgeInit ();
  if (EFI_ERROR (Status)) {
    return Status;
  }
  return boot_guard_clear_launcher (&mGuard) == 0 ? EFI_SUCCESS : EFI_DEVICE_ERROR;
}

VOID EFIAPI
PadBootBridgeWatchdogKick (VOID)
{
  ArmCallSmc3 (0x86000007, NULL, NULL, NULL);
}

BOOLEAN EFIAPI
PadBootBridgeHasPrevSlot (IN EFI_HANDLE Volume)
{
  EFI_SIMPLE_FILE_SYSTEM_PROTOCOL *Fs;
  EFI_FILE_PROTOCOL *Root, *File;
  EFI_STATUS Status;

  if (Volume == NULL ||
      EFI_ERROR (gBS->HandleProtocol (Volume, &gEfiSimpleFileSystemProtocolGuid, (VOID **)&Fs)) ||
      EFI_ERROR (Fs->OpenVolume (Fs, &Root))) {
    return FALSE;
  }
  Status = Root->Open (Root, &File, L"\\EFI\\PREV\\UniXNU\\Payloads\\kernel.macho", EFI_FILE_MODE_READ, 0);
  if (!EFI_ERROR (Status)) {
    File->Close (File);
  }
  Root->Close (Root);
  return (BOOLEAN)!EFI_ERROR (Status);
}

BOOLEAN EFIAPI
PadBootBridgeResolveKernelPath (
  IN EFI_HANDLE Volume, IN CONST CHAR16 *Primary, IN BOOLEAN Retry,
  OUT CHAR16 *Previous, IN UINTN Capacity
  )
{
  struct boot_guard Guard;
  if (!Retry) {
    PadBootBridgeReadGuard (&Guard);
    if (pad_darwin_select_slot (Guard.boot_bin, 1) == PAD_SLOT_PRIMARY) {
      return FALSE;
    }
  }
  return (BOOLEAN)(Capacity <= MAX_UINT32 &&
    pad_rewrite_prev_path16 ((CONST unsigned short *)Primary, (unsigned short *)Previous, (unsigned)Capacity) &&
    PadBootBridgeHasPrevSlot (Volume));
}

struct pad_menu_decision EFIAPI
PadBootBridgeEvaluateMenu (
  IN CONST CHAR8 *CONST *Ids, IN UINTN Count, IN UINTN DefaultIndex, IN INTN Timeout,
  IN CONST struct stage0_record *Handoff OPTIONAL, IN EFI_HANDLE MacVolume
  )
{
  struct boot_guard Guard;
  EFI_STATUS Status = PadBootBridgeReadGuard (&Guard);
  if (EFI_ERROR (Status)) {
    DEBUG ((DEBUG_WARN, "macos_nvram: %r\n", Status));
  }
  return pad_apply_handoff_policy (Ids, (unsigned)Count, (unsigned)DefaultIndex, (int)Timeout,
                                   Handoff, &Guard, PadBootBridgeHasPrevSlot (MacVolume));
}

/* 对应 board.toml 的 SM8650 SPMI v7 窗口，只允许 EE 0 拥有的 PMK8550 SDAM2。 */
#define SPMI_CORE  0x0C400000U
#define SPMI_CNFG  0x0C42D000U
#define SPMI_OBSV  0x0C440000U
#define SPMI_CHNL  0x0C500000U
#define SDAM_PPID  0x071U

STATIC EFI_STATUS
FindSdam (OUT UINTN *Apid)
{
  UINTN Index;
  UINT32 Count = MmioRead32 (SPMI_CORE + 4) & 0x7FF;
  if ((MmioRead32 (SPMI_CORE) >> 28) != 7 || Count > 1024) {
    return EFI_UNSUPPORTED;
  }
  for (Index = 0; Index < Count; ++Index) {
    if (((MmioRead32 (SPMI_CORE + 0x2000 + Index * 4) >> 8) & 0xFFF) == SDAM_PPID &&
        (MmioRead32 (SPMI_CNFG + Index * 4) & 7) == 0) {
      *Apid = Index;
      return EFI_SUCCESS;
    }
  }
  return EFI_NOT_FOUND;
}

STATIC EFI_STATUS
SpmiCommand (UINTN Channel, UINT32 Command)
{
  UINTN Left;
  UINT32 Status;
  MmioWrite32 (Channel, Command);
  for (Left = 1000; Left != 0; --Left) {
    Status = MmioRead32 (Channel + 8);
    if (Status & 1) {
      return (Status & 0x0E) ? EFI_DEVICE_ERROR : EFI_SUCCESS;
    }
    gBS->Stall (1);
  }
  return EFI_TIMEOUT;
}

STATIC EFI_STATUS
WriteSdam (UINTN Apid, UINT8 Offset, UINT8 Value)
{
  UINTN Write = SPMI_CHNL + Apid * 0x1000;
  UINTN Read = SPMI_OBSV + Apid * 0x20;
  UINT32 Address = (UINT32)Offset << 4;
  EFI_STATUS Status;

  MmioWrite32 (Write + 0x10, Value);
  Status = SpmiCommand (Write, Address);
  if (!EFI_ERROR (Status)) {
    Status = SpmiCommand (Read, (1U << 27) | Address);
  }
  if (EFI_ERROR (Status)) {
    return Status;
  }
  return (UINT8)MmioRead32 (Read + 0x18) == Value ? EFI_SUCCESS : EFI_DEVICE_ERROR;
}

STATIC EFI_STATUS
ResetIfWritten (EFI_STATUS Status)
{
  if (EFI_ERROR (Status)) {
    return Status;
  }
  gRT->ResetSystem (EfiResetCold, EFI_SUCCESS, 0, NULL);
  return EFI_DEVICE_ERROR;
}

EFI_STATUS EFIAPI
PadBootBridgeRequestAndroidAndReset (VOID)
{
  UINTN Apid;
  stage0_u8 pair[STAGE0_SDAM_BYTES];
  EFI_STATUS Status = FindSdam (&Apid);
  stage0_pair_encode (STAGE0_ID_ANDROID, pair);
  /* 先写反码，再提交目标，与 Stage 0 的断电语义一致。 */
  if (!EFI_ERROR (Status)) {
    Status = WriteSdam (Apid, 0x51, pair[1]);
  }
  if (!EFI_ERROR (Status)) {
    Status = WriteSdam (Apid, 0x50, pair[0]);
  }
  return ResetIfWritten (Status);
}

EFI_STATUS EFIAPI
PadBootBridgeRequestFastbootAndReset (VOID)
{
  UINTN Apid;
  EFI_STATUS Status = FindSdam (&Apid);
  if (!EFI_ERROR (Status)) {
    Status = WriteSdam (Apid, 0x48, 0x02U << 1);
  }
  return ResetIfWritten (Status);
}
