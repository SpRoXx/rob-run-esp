// robkmem6: event-driven kernel memory helper with kernel-owned named objects.
// Fixes robkmem5's lifetime bug: the kernel thread creates and keeps open the
// section and event names (with a World-full DACL), so any client process can
// attach or re-attach at any time without breaking the shared view.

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

// Absolute SECURITY_DESCRIPTOR (x64): 40 bytes, pointer fields.
typedef struct {
    u8 Revision;
    u8 Sbz1;
    u16 Control;
    u32 Pad0;
    PVOID Owner;
    PVOID Group;
    PVOID Sacl;
    PVOID Dacl;
} SD_ABS;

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
__declspec(dllimport) NTSTATUS PsCreateSystemThread(PVOID* ThreadHandle, u32 DesiredAccess, PVOID ObjectAttributes,
                                                    PVOID ProcessHandle, PVOID ClientId,
                                                    void (*StartRoutine)(PVOID), PVOID StartContext);
__declspec(dllimport) NTSTATUS KeDelayExecutionThread(u32 WaitMode, u8 Alertable, i64* Interval);
__declspec(dllimport) NTSTATUS PsLookupProcessByProcessId(PVOID ProcessId, PEPROCESS* Process);
__declspec(dllimport) void ObDereferenceObject(PVOID Object);
__declspec(dllimport) NTSTATUS MmCopyVirtualMemory(PEPROCESS SourceProcess, PVOID SourceAddress,
                                                   PEPROCESS TargetProcess, PVOID TargetAddress,
                                                   u64 BufferSize, u32 PreviousMode, u64* ReturnSize);
__declspec(dllimport) PEPROCESS IoGetCurrentProcess(void);
__declspec(dllimport) PVOID PsGetProcessSectionBaseAddress(PEPROCESS Process);
__declspec(dllimport) PVOID PsGetProcessPeb(PEPROCESS Process);
__declspec(dllimport) NTSTATUS ZwClose(PVOID Handle);

// Shared block layout (0x4000000 bytes), must match kmem_client.py:
// 0x00 seq (u32)        client increments to request, never reused
// 0x04 done (u32)       kernel writes seq when finished
// 0x08 op (u32)         1=read, 2=write, 3=base, 4=batch read
// 0x0c pid (u32)
// 0x10 addr (u64)       single read/write address
// 0x18 size (u32)       single read/write size
// 0x1c count (u32)      batch record count
// 0x20 status (i32)
// 0x28 out (u64)        bytes returned / image base for OP_BASE
// 0x30 peb (u64)        PEB for OP_BASE
// 0x40 .. 0x1003F       batch input records (16 bytes each, up to 4096)
//                          +0x00 addr u64, +0x08 size u32, +0x0c status i32
// 0x40 ..                 single read/write payload (up to 64MB - 0x40)
// 0x10040 ..              batch read output payload (contiguous successful records)

#define OP_READ   1
#define OP_WRITE  2
#define OP_BASE   3
#define OP_BATCH  4

#define SHM_SIZE        0x4000000ull
#define HDR_SIZE        0x40u
#define BATCH_IN_OFF    0x40u
#define BATCH_IN_MAX    0x10000u
#define BATCH_OUT_OFF   0x10040u
#define MAX_SINGLE      (SHM_SIZE - HDR_SIZE)
#define MAX_BATCH_OUT   (SHM_SIZE - BATCH_OUT_OFF)
#define MAX_RECORDS     (BATCH_IN_MAX / 16u)
#define MAX_USER_ADDR   0x00007FFFFFFF0000ull
#define MIN_USER_ADDR   0x0000000000010000ull

#define SHM_NAME  "\\BaseNamedObjects\\robkmem6"
#define LOCK_NAME "\\BaseNamedObjects\\robkmem6_inst_v1"
#define EVT_NAME  "\\BaseNamedObjects\\robkmem6_evt"

#define SECTION_ALL_ACCESS 0x000F001Fu
#define EVENT_ALL_ACCESS   0x001F0003u
#define SDDL_FULL_MASK     0x0001F01FFu

static void SleepMs(u32 ms) {
    i64 interval = -(i64)ms * 10000;
    KeDelayExecutionThread(0, 0, &interval);
}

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
    } else {
        result = -7;
    }

    ObDereferenceObject(proc);
    return result;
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

// Self-relative SECURITY_DESCRIPTOR (48 bytes) with one DACL ACE granting
// Everyone (S-1-1-0) 0x1F01FF, so any process can open the named objects.
// Kernel create calls require self-relative format; verified to convert as
// D:(A;;FA;;;WD).
static const u8 g_worldFullSd[48] = {
    0x01, 0x00, 0x04, 0x80,             // Revision 1, SE_SELF_RELATIVE|SE_DACL_PRESENT
    0x00, 0x00, 0x00, 0x00,             // Owner offset
    0x00, 0x00, 0x00, 0x00,             // Group offset
    0x00, 0x00, 0x00, 0x00,             // Sacl offset
    0x14, 0x00, 0x00, 0x00,             // Dacl offset = 20
    0x02, 0x00, 0x1C, 0x00,             // ACL: revision 2, size 28
    0x01, 0x00, 0x00, 0x00,             // AceCount 1
    0x00, 0x00, 0x14, 0x00,             // ACE: allowed, flags 0, size 20
    0xFF, 0x01, 0x1F, 0x00,             // AccessMask 0x001F01FF
    0x01, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00 // S-1-1-0
};

static PVOID BuildWorldFullSD(void) {
    return (PVOID)g_worldFullSd;
}

static void ThreadMain(PVOID ctx) {
    (void)ctx;

    PVOID sd = BuildWorldFullSD();
    if (!sd) return;

    static u16 evtBuf[48];
    UNICODE_STRING evtName;
    MakeName(EVT_NAME, evtBuf, &evtName);
    OBJECT_ATTRIBUTES evtOa;
    InitOA(&evtOa, &evtName, sd);

    // 1 = NotificationEvent. Non-signaled initially.
    PVOID evHandle = 0;
    NTSTATUS est = ZwCreateEvent(&evHandle, EVENT_ALL_ACCESS, &evtOa, 1, 0);
    if (est != 0 || !evHandle) return;

    PVOID evObj = 0;
    est = ObReferenceObjectByHandle(evHandle, EVENT_ALL_ACCESS, 0, 0 /*KernelMode*/, &evObj, 0);
    if (est != 0 || !evObj) return;

    static u16 shmBuf[48];
    UNICODE_STRING shmName;
    MakeName(SHM_NAME, shmBuf, &shmName);
    OBJECT_ATTRIBUTES shmOa;
    InitOA(&shmOa, &shmName, sd);

    // Kernel keeps the section handle and the event handle open for its whole
    // lifetime, so both names survive any client process exiting or attaching.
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

NTSTATUS DriverEntry(PVOID driver, PVOID registry) {
    (void)driver;
    (void)registry;

    // Single-instance guard: a second copy fails on name collision and exits.
    static u16 lockBuf[48];
    UNICODE_STRING lockName;
    MakeName(LOCK_NAME, lockBuf, &lockName);
    OBJECT_ATTRIBUTES lockOa;
    InitOA(&lockOa, &lockName, 0);
    PVOID lockHandle = 0;
    i64 lockSize = 0x1000;
    NTSTATUS lockSt = ZwCreateSection(&lockHandle, SECTION_ALL_ACCESS, &lockOa, &lockSize,
                                      4 /*PAGE_READWRITE*/, 0x08000000 /*SEC_COMMIT*/, 0);
    if (lockSt != 0) return lockSt;

    PVOID thread = 0;
    NTSTATUS st = PsCreateSystemThread(&thread, 0x1FFFFF, 0, 0, 0, ThreadMain, 0);
    if (thread) ZwClose(thread);
    return st;
}
