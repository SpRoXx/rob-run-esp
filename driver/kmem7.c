// robkmem7: hardened event-driven kernel memory helper (detection-surface reduced).
//
// Detection surface notes:
//   - Object names are random per build (kmem_tag.h, GUID-ish tag) instead of
//     "robkmem6*".
//   - DACL grants SYSTEM + Administrators + current user only (no Everyone).
//   - Request loop runs from a system work item (ExQueueWorkItem) instead of
//     PsCreateSystemThread, so the executing thread starts in ntoskrnl.
//   - Single-instance guard is the section name collision itself; no separate
//     lock object.
//   - Shared section is 16 MiB.
//   - No DriverObject / registry / callbacks / device objects. The mapped image
//     never exposes a PE header (kdmapper skips it and uses --indPages so the
//     image is not listed in SystemBigPoolInformation either).
//   - The client never opens a handle to the target process: image base, PEB,
//     region enumeration (OP_REGION) and every read go through this driver.
//
// Map with:  kdmapper.exe --indPages kmem7.sys

#include "kmem_tag.h"

typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
typedef unsigned long long u64;
typedef long i32;
typedef long long i64;
typedef long NTSTATUS;
typedef void* PVOID;
typedef void* PEPROCESS;

typedef struct {
    u16 Length;
    u16 MaximumLength;
    u16* Buffer;
} UNICODE_STRING;

typedef struct {
    u32 Length;
    u32 Pad;
    PVOID RootDirectory;
    UNICODE_STRING* ObjectName;
    u32 Attributes;
    u32 Pad2;
    PVOID SecurityDescriptor;
    PVOID SecurityQualityOfService;
} OBJECT_ATTRIBUTES;

__declspec(dllimport) NTSTATUS ZwCreateSection(PVOID* SectionHandle, u32 DesiredAccess, OBJECT_ATTRIBUTES* ObjectAttributes,
                                               void* MaximumSize, u32 SectionPageProtection, u32 AllocationAttributes, PVOID FileHandle);
__declspec(dllimport) NTSTATUS ZwMapViewOfSection(PVOID SectionHandle, PVOID ProcessHandle, PVOID* BaseAddress,
                                                  u64 ZeroBits, u64 CommitSize, void* SectionOffset, u64* ViewSize,
                                                  u32 InheritDisposition, u32 AllocationType, u32 Win32Protect);
__declspec(dllimport) NTSTATUS ZwCreateEvent(PVOID* EventHandle, u32 DesiredAccess, OBJECT_ATTRIBUTES* ObjectAttributes,
                                             u32 EventType, u8 InitialState);
__declspec(dllimport) NTSTATUS ObReferenceObjectByHandle(PVOID Handle, u32 DesiredAccess, PVOID ObjectType,
                                                         u8 AccessMode, PVOID* Object, PVOID HandleInformation);
__declspec(dllimport) NTSTATUS KeWaitForSingleObject(PVOID Object, u32 WaitType, u32 WaitMode, u8 Alertable, i64* Timeout);
__declspec(dllimport) void KeClearEvent(PVOID Event);
__declspec(dllimport) NTSTATUS PsLookupProcessByProcessId(PVOID ProcessId, PEPROCESS* Process);
__declspec(dllimport) void ObDereferenceObject(PVOID Object);
__declspec(dllimport) NTSTATUS MmCopyVirtualMemory(PEPROCESS SourceProcess, PVOID SourceAddress,
                                                   PEPROCESS TargetProcess, PVOID TargetAddress,
                                                   u64 BufferSize, u32 PreviousMode, u64* ReturnSize);
__declspec(dllimport) PEPROCESS IoGetCurrentProcess(void);
__declspec(dllimport) PVOID PsGetProcessSectionBaseAddress(PEPROCESS Process);
__declspec(dllimport) PVOID PsGetProcessPeb(PEPROCESS Process);
__declspec(dllimport) void ExQueueWorkItem(PVOID WorkItem, u32 QueueType);
__declspec(dllimport) void KeStackAttachProcess(PEPROCESS Process, PVOID ApcState);
__declspec(dllimport) void KeUnstackDetachProcess(PVOID ApcState);
__declspec(dllimport) NTSTATUS ZwQueryVirtualMemory(PVOID ProcessHandle, PVOID BaseAddress, u32 MemoryInformationClass,
                                                   PVOID MemoryInformation, u64 MemoryInformationLength, u64* ReturnLength);

// Shared block layout (0x1000000 bytes), must match kmem_client.py:
// 0x00 seq (u32)        client increments to request, never reused
// 0x04 done (u32)       kernel writes seq when finished
// 0x08 op (u32)         1=read, 2=write, 3=base, 4=batch read, 5=region query
// 0x0c pid (u32)
// 0x10 addr (u64)       single read/write address / region query address
// 0x18 size (u32)       single read/write size
// 0x1c count (u32)      batch record count
// 0x20 status (i32)
// 0x28 out (u64)        bytes returned / image base for OP_BASE
// 0x30 peb (u64)        PEB for OP_BASE
// 0x40 .. 0x1003F       batch input records (16 bytes each, up to 4096)
//                          +0x00 addr u64, +0x08 size u32, +0x0c status i32
// 0x40 ..                 single read/write payload / MEMORY_BASIC_INFORMATION
// 0x10040 ..              batch read output payload (contiguous successful records)

#define OP_READ   1
#define OP_WRITE  2
#define OP_BASE   3
#define OP_BATCH  4
#define OP_REGION 5

#define SHM_SIZE        0x1000000ull
#define HDR_SIZE        0x40u
#define BATCH_IN_OFF    0x40u
#define BATCH_IN_MAX    0x10000u
#define BATCH_OUT_OFF   0x10040u
#define MAX_SINGLE      (SHM_SIZE - HDR_SIZE)
#define MAX_BATCH_OUT   (SHM_SIZE - BATCH_OUT_OFF)
#define MAX_RECORDS     (BATCH_IN_MAX / 16u)
#define MAX_USER_ADDR   0x00007FFFFFFF0000ull
#define MIN_USER_ADDR   0x0000000000010000ull

#define SECTION_ALL_ACCESS 0x000F001Fu
#define EVENT_ALL_ACCESS   0x001F0003u

static char g_shmName[96];
static char g_evtName[96];
static u16 g_shmBuf[96];
static u16 g_evtBuf[96];

static NTSTATUS DoRequest(u8* shm) {
    u32 op = *(u32*)(shm + 0x08);
    u32 pid = *(u32*)(shm + 0x0c);
    u64 addr = *(u64*)(shm + 0x10);
    u32 size = *(u32*)(shm + 0x18);
    u32 count = *(u32*)(shm + 0x1c);
    u8* data = shm + HDR_SIZE;

    *(i32*)(shm + 0x20) = 0;
    *(u64*)(shm + 0x28) = 0;

    if (pid == 0 || pid == 4) return -1;

    PEPROCESS proc = 0;
    NTSTATUS lookup = PsLookupProcessByProcessId((PVOID)(u64)pid, &proc);
    if (lookup != 0 || !proc) return lookup ? lookup : -2;

    NTSTATUS result = 0;
    PEPROCESS current = IoGetCurrentProcess();

    if (op == OP_READ || op == OP_WRITE) {
        u64 end = addr + (u64)size;
        if (size == 0 || (u64)size > MAX_SINGLE || addr < MIN_USER_ADDR ||
            addr > MAX_USER_ADDR || end < addr || end > MAX_USER_ADDR) {
            result = -3;
        } else {
            u64 done = 0;
            // PreviousMode = 1 (UserMode): invalid addresses become a status,
            // not a bugcheck.
            if (op == OP_READ) {
                result = MmCopyVirtualMemory(proc, (PVOID)addr, current, data, size, 1, &done);
            } else {
                result = MmCopyVirtualMemory(current, data, proc, (PVOID)addr, size, 1, &done);
            }
            if (result == 0) *(u64*)(shm + 0x28) = done;
        }
    } else if (op == OP_BASE) {
        *(u64*)(shm + 0x28) = (u64)PsGetProcessSectionBaseAddress(proc);
        *(u64*)(shm + 0x30) = (u64)PsGetProcessPeb(proc);
    } else if (op == OP_BATCH) {
        if (count == 0 || count > MAX_RECORDS) {
            result = -4;
        } else {
            u8* out = shm + BATCH_OUT_OFF;
            u64 total = 0;
            for (u32 i = 0; i < count; i++) {
                u8* rec = shm + BATCH_IN_OFF + (u64)i * 16;
                u64 a = *(u64*)(rec + 0);
                u32 n = *(u32*)(rec + 8);
                i32 rst = 0;
                u64 end = a + (u64)n;
                if (n == 0 || a < MIN_USER_ADDR || a > MAX_USER_ADDR ||
                    end < a || end > MAX_USER_ADDR) {
                    rst = -3;
                } else if ((u64)n > MAX_BATCH_OUT - total) {
                    rst = -5;
                    if (result == 0) result = -5;
                } else {
                    u64 done = 0;
                    NTSTATUS st = MmCopyVirtualMemory(proc, (PVOID)a, current, out + total, n, 1, &done);
                    if (st == 0 && done == n) {
                        total += done;
                    } else {
                        rst = (i32)(st != 0 ? st : -6);
                    }
                }
                *(i32*)(rec + 12) = rst;
            }
            *(u64*)(shm + 0x28) = total;
        }
    } else if (op == OP_REGION) {
        // MEMORY_BASIC_INFORMATION (48 bytes on x64) written to data. The client
        // never opens the target process; region enumeration runs attached.
        // The query buffer is on the kernel stack: while attached to the target
        // the driver's shared view is not mapped in that address space.
        u8 apc[0x80];
        u8 mbi[48];
        u64 retlen = 0;
        for (u32 i = 0; i < 48; i++) mbi[i] = 0;
        KeStackAttachProcess(proc, apc);
        result = ZwQueryVirtualMemory((PVOID)(i64)-1, (PVOID)addr, 0, mbi, 48, &retlen);
        KeUnstackDetachProcess(apc);
        if (result == 0) {
            for (u32 i = 0; i < 48; i++) data[i] = mbi[i];
            *(u64*)(shm + 0x28) = retlen;
        }
    } else {
        result = -7;
    }

    ObDereferenceObject(proc);
    return result;
}

#define TAG_XOR 0x5A

static char g_tag[48];

static u32 AppendStr(char* dst, u32 pos, const char* src) {
    while (*src) dst[pos++] = *src++;
    return pos;
}

static u32 DecodeStr(char* dst, const unsigned char* src, u32 n) {
    for (u32 i = 0; i < n; i++) dst[i] = (char)(src[i] ^ TAG_XOR);
    dst[n] = 0;
    return n;
}

static void BuildNames(void) {
    // "\BaseNamedObjects\" XOR 0x5A; the tag comes XOR-encoded from kmem_tag.h.
    // Both are decoded at runtime so the mapped image carries no plaintext
    // object path/name string in its .rdata.
    static const unsigned char kPrefix[18] = {
        0x06, 0x18, 0x3B, 0x29, 0x3F, 0x14, 0x3B, 0x37, 0x3F,
        0x3E, 0x15, 0x38, 0x30, 0x3F, 0x39, 0x2E, 0x29, 0x06
    };
    char prefix[24];
    DecodeStr(prefix, kPrefix, 18);
    DecodeStr(g_tag, g_tag_enc, g_tag_len);

    u32 p = 0;
    p = AppendStr(g_shmName, p, prefix);
    p = AppendStr(g_shmName, p, g_tag);
    g_shmName[p] = 0;

    p = 0;
    p = AppendStr(g_evtName, p, prefix);
    p = AppendStr(g_evtName, p, g_tag);
    p = AppendStr(g_evtName, p, "e");
    g_evtName[p] = 0;
}

static void MakeName(const char* src, u16* nameBuf, UNICODE_STRING* out) {
    u32 n = 0;
    for (; src[n]; n++) nameBuf[n] = (u16)(u8)src[n];
    nameBuf[n] = 0;
    out->Length = (u16)(n * 2);
    out->MaximumLength = (u16)((n + 1) * 2);
    out->Buffer = nameBuf;
}

static void InitOA(OBJECT_ATTRIBUTES* oa, UNICODE_STRING* name, PVOID sd) {
    oa->Length = (u32)sizeof(OBJECT_ATTRIBUTES);
    oa->Pad = 0;
    oa->RootDirectory = 0;
    oa->ObjectName = name;
    oa->Attributes = 0x40; // OBJ_CASE_INSENSITIVE
    oa->Pad2 = 0;
    oa->SecurityDescriptor = sd;
    oa->SecurityQualityOfService = 0;
}

// System worker thread body. Runs at PASSIVE_LEVEL; blocks on the event between
// requests. The static work item is queued once and lives until reboot.
static void WorkerMain(PVOID ctx) {
    (void)ctx;

    PVOID sd = (PVOID)g_sd;
    BuildNames();

    UNICODE_STRING shmName;
    MakeName(g_shmName, g_shmBuf, &shmName);
    OBJECT_ATTRIBUTES shmOa;
    InitOA(&shmOa, &shmName, sd);

    // Single instance: second copy fails on the section name collision.
    PVOID secHandle = 0;
    u64 sectionSize = SHM_SIZE;
    NTSTATUS cst = ZwCreateSection(&secHandle, SECTION_ALL_ACCESS, &shmOa, &sectionSize,
                                   4 /*PAGE_READWRITE*/, 0x08000000 /*SEC_COMMIT*/, 0);
    if (cst != 0 || !secHandle) return;

    PVOID base = 0;
    u64 viewSize = 0;
    cst = ZwMapViewOfSection(secHandle, (PVOID)(i64)-1, &base, 0, 0, 0, &viewSize,
                             1 /*ViewShare*/, 0, 4 /*PAGE_READWRITE*/);
    if (cst != 0 || !base) return;
    u8* shm = (u8*)base;

    UNICODE_STRING evtName;
    MakeName(g_evtName, g_evtBuf, &evtName);
    OBJECT_ATTRIBUTES evtOa;
    InitOA(&evtOa, &evtName, sd);

    // 1 = NotificationEvent. Non-signaled initially.
    PVOID evHandle = 0;
    NTSTATUS est = ZwCreateEvent(&evHandle, EVENT_ALL_ACCESS, &evtOa, 1, 0);
    if (est != 0 || !evHandle) return;

    PVOID evObj = 0;
    est = ObReferenceObjectByHandle(evHandle, EVENT_ALL_ACCESS, 0, 0 /*KernelMode*/, &evObj, 0);
    if (est != 0 || !evObj) return;

    u32 last = 0;
    for (;;) {
        // Clear first, then sample seq: a SetEvent that lands before the clear
        // still leaves seq != last visible below, so no wake is ever lost.
        KeClearEvent(evObj);
        u32 seq = *(volatile u32*)(shm + 0x00);
        if (seq != last) {
            last = seq;
            NTSTATUS st = DoRequest(shm);
            *(i32*)(shm + 0x20) = st;
            *(volatile u32*)(shm + 0x04) = seq;
        } else {
            KeWaitForSingleObject(evObj, 0 /*WaitAll*/, 0 /*KernelMode*/, 0, 0);
        }
    }
}

// WORK_QUEUE_ITEM layout on x64: LIST_ENTRY (16) + WorkerRoutine (8) + Parameter (8).
static struct {
    void* Flink;
    void* Blink;
    void* Routine;
    void* Param;
} g_workItem;

NTSTATUS DriverEntry(PVOID driver, PVOID registry) {
    (void)driver;
    (void)registry;

    // Same initialization ExInitializeWorkItem performs: the legacy executive
    // work queue runs the routine on a system worker thread, so the executing
    // thread starts in ntoskrnl instead of a freshly created driver thread.
    g_workItem.Flink = 0;
    g_workItem.Blink = 0;
    g_workItem.Routine = (void*)WorkerMain;
    g_workItem.Param = 0;
    ExQueueWorkItem(&g_workItem, 1 /*DelayedWorkQueue*/);
    return 0;
}
