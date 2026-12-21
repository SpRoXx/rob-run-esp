"""Client for the robkmem6 kernel helper (shared section + named event).

The driver owns the named section and event (created with a World-full DACL),
so any client process can attach, exit, and re-attach without breaking the
kernel-side mapping. Protocol is event-driven over a 64 MiB shared block and
supports single read/write, image base lookup and batched scatter reads.
"""

import ctypes
import ctypes.wintypes as wt
import struct
import sys
import threading
import time

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileMappingW.restype = wt.HANDLE
k32.CreateFileMappingW.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR]
k32.MapViewOfFile.restype = ctypes.c_void_p
k32.MapViewOfFile.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t]
k32.OpenFileMappingW.restype = wt.HANDLE
k32.OpenFileMappingW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
k32.OpenEventW.restype = wt.HANDLE
k32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
k32.CreateMutexW.restype = wt.HANDLE
k32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
k32.WaitForSingleObject.restype = wt.DWORD
k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
k32.ReleaseMutex.restype = wt.BOOL
k32.ReleaseMutex.argtypes = [wt.HANDLE]
k32.SetEvent.restype = wt.BOOL
k32.SetEvent.argtypes = [wt.HANDLE]
k32.CloseHandle.restype = wt.BOOL
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.Sleep.argtypes = [wt.DWORD]
k32.GetLastError.restype = wt.DWORD

try:
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass

SIZE = 0x4000000
HDR = 0x40
BATCH_IN = 0x40
BATCH_OUT = 0x10040
BATCH_REC = 16
MAX_SINGLE = SIZE - HDR
MAX_RECORDS = 4096
MAX_BATCH_OUT = SIZE - BATCH_OUT
BATCH_BUDGET = 0x3E00000
SHM_NAME = "Global\\robkmem6"
EVENT_NAME = "Global\\robkmem6_evt"
MUTEX_NAME = "Global\\robkmem6_mtx"
EVENT_MODIFY_STATE = 0x0002
SYNCHRONIZE = 0x00100000
FILE_MAP_ALL_ACCESS = 0x000F001F

_hmap = None
_map = None
_buf = None
_ubuf = None
_alloc = None
_evt = None
_mtx = None
_init_lock = threading.Lock()


def _open_event():
    global _evt
    if _evt is not None:
        return _evt
    h = 0
    for _ in range(100):
        h = k32.OpenEventW(EVENT_MODIFY_STATE | SYNCHRONIZE, False, EVENT_NAME)
        if h:
            break
        time.sleep(0.01)
    if not h:
        raise RuntimeError(f"OpenEventW({EVENT_NAME}) failed err={ctypes.get_last_error()} (driver not loaded?)")
    _evt = h
    return h


def _attach():
    global _hmap, _map, _buf, _ubuf, _alloc, _mtx
    if _buf is not None:
        return
    with _init_lock:
        if _buf is not None:
            return
        _open_event()
        hm = 0
        for _ in range(100):
            hm = k32.OpenFileMappingW(FILE_MAP_ALL_ACCESS, False, SHM_NAME)
            if hm:
                break
            time.sleep(0.01)
        if not hm:
            err = ctypes.get_last_error()
            raise RuntimeError(f"OpenFileMappingW({SHM_NAME}) failed err={err} (driver not loaded?)")
        p = k32.MapViewOfFile(hm, FILE_MAP_ALL_ACCESS, 0, 0, SIZE)
        if not p:
            err = ctypes.get_last_error()
            k32.CloseHandle(hm)
            raise RuntimeError(f"MapViewOfFile failed err={err}")
        _hmap = hm
        _map = p
        # Keep the ctypes array and its memoryview alive for the process lifetime.
        _alloc = (ctypes.c_ubyte * SIZE).from_address(p)
        _buf = _alloc
        _ubuf = memoryview(_buf).cast("B")
        # Continue the monotonic sequence from whatever the driver last saw.
        _state["seq"] = _u32(0)
        _mtx = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not _mtx:
            raise RuntimeError(f"CreateMutexW failed err={ctypes.get_last_error()}")


def _u32(off):
    return struct.unpack_from("<I", _buf, off)[0]


def _get64(off):
    return struct.unpack_from("<Q", _buf, off)[0]


def _set32(off, v):
    struct.pack_into("<I", _buf, off, v)


def _set64(off, v):
    struct.pack_into("<Q", _buf, off, v)


_state = {"seq": 0}
_latency = {"last": 0.0, "max": 0.0}
_cmd_lock = threading.Lock()


class _Exclusive:
    """Thread lock + cross-process named mutex around one request."""

    def __enter__(self):
        _cmd_lock.acquire()
        if _mtx:
            r = k32.WaitForSingleObject(_mtx, 0xFFFFFFFF)
            if r not in (0, 0x80):  # 0 = acquired, 0x80 = WAIT_ABANDONED
                _cmd_lock.release()
                raise RuntimeError(f"WaitForSingleObject(mutex) failed r={r}")
        return self

    def __exit__(self, *exc):
        if _mtx:
            k32.ReleaseMutex(_mtx)
        _cmd_lock.release()
        return False


def _lock():
    return _Exclusive()


def _next_seq():
    """Next request sequence, derived from the shared header under the lock.

    Seeding from local state alone can collide with another client that
    attached mid-request: the kernel then sees seq == last and never answers.
    Reading the header inside the mutex guarantees a strictly newer value.
    """
    seq = (_u32(0) + 1) & 0xFFFFFFFF
    if seq == 0:
        seq = 1
    _state["seq"] = seq
    return seq


def _signal():
    if not k32.SetEvent(_evt):
        raise RuntimeError(f"SetEvent failed err={ctypes.get_last_error()}")


def _wait(seq, timeout=5.0):
    perf = time.perf_counter
    deadline = perf() + timeout
    spin_end = perf() + 0.002
    while True:
        if _u32(4) == seq:
            _latency["last"] = perf()
            return True
        now = perf()
        if now >= deadline:
            return False
        if now >= spin_end:
            time.sleep(0.0005)


def cmd(op, pid, addr=0, size=0, data=None, timeout=5.0):
    _attach()
    with _lock():
        seq = _next_seq()
        _set32(0x08, op)
        _set32(0x0C, pid)
        _set64(0x10, addr)
        _set32(0x18, size)
        _set32(0x1C, 0)
        _set32(0x20, 0)
        _set64(0x28, 0)
        _set64(0x30, 0)
        if data is not None:
            _ubuf[HDR:HDR + len(data)] = data
        t0 = time.perf_counter()
        _set32(0x00, seq)
        _signal()
        ok = _wait(seq, timeout)
        if not ok:
            return None, 0
        status = struct.unpack_from("<i", _buf, 0x20)[0]
        out = _get64(0x28)
        _latency["last"] = (time.perf_counter() - t0) * 1000.0
        return status, out


def read_mem(pid, addr, size):
    _attach()
    parts = []
    left = size
    cur = addr
    while left > 0:
        n = min(left, MAX_SINGLE)
        with _lock():
            seq = _next_seq()
            _set32(0x08, 1)
            _set32(0x0C, pid)
            _set64(0x10, cur)
            _set32(0x18, n)
            _set32(0x1C, 0)
            _set32(0x20, 0)
            _set64(0x28, 0)
            _set64(0x30, 0)
            _set32(0x00, seq)
            _signal()
            if not _wait(seq):
                return None, None
            st = struct.unpack_from("<i", _buf, 0x20)[0]
            got = _get64(0x28)
            if st != 0:
                return None, st
            data = _ubuf[HDR:HDR + got].tobytes()
        parts.append(data)
        if got == 0:
            break
        cur += got
        left -= got
    return (b"" if not parts else b"".join(parts)), 0


def read_many(pid, ranges):
    """Read many (addr, size) ranges with few round trips.

    Returns (data_list, status_list); data_list entries are bytes or None.
    Ranges are packed greedily up to the shared output budget.
    """
    _attach()
    n_total = len(ranges)
    datas = [None] * n_total
    stats = [0] * n_total

    groups = []
    cur = []
    cur_bytes = 0
    for idx, (addr, size) in enumerate(ranges):
        if size <= 0:
            stats[idx] = -3
            continue
        if size > BATCH_BUDGET:
            # Oversize individual range: fall back to plain read below.
            d, st = read_mem(pid, addr, size)
            datas[idx] = d
            stats[idx] = 0 if st == 0 else (st or -1)
            continue
        if cur and (len(cur) >= MAX_RECORDS or cur_bytes + size > BATCH_BUDGET):
            groups.append(cur)
            cur = []
            cur_bytes = 0
        cur.append((idx, addr, size))
        cur_bytes += size
    if cur:
        groups.append(cur)

    for group in groups:
        with _lock():
            seq = _next_seq()
            for j, (idx, addr, size) in enumerate(group):
                struct.pack_into("<QII", _buf, BATCH_IN + j * BATCH_REC, addr, size, 0)
            _set32(0x08, 4)
            _set32(0x0C, pid)
            _set64(0x10, 0)
            _set32(0x18, 0)
            _set32(0x1C, len(group))
            _set32(0x20, 0)
            _set64(0x28, 0)
            _set64(0x30, 0)
            _set32(0x00, seq)
            _signal()
            if not _wait(seq, timeout=10.0):
                for idx, _, _ in group:
                    stats[idx] = -100
                continue
            agg = struct.unpack_from("<i", _buf, 0x20)[0]
            if agg not in (0, -5):
                for idx, _, _ in group:
                    stats[idx] = agg
                continue
            cursor = BATCH_OUT
            for j, (idx, addr, size) in enumerate(group):
                rst = struct.unpack_from("<i", _buf, BATCH_IN + j * BATCH_REC + 12)[0]
                if rst == 0:
                    datas[idx] = _ubuf[cursor:cursor + size].tobytes()
                    cursor += size
                    stats[idx] = 0
                else:
                    stats[idx] = rst
    return datas, stats


def write_mem(pid, addr, data):
    st, out = cmd(2, pid, addr, len(data), data)
    return st, out


def get_base(pid):
    _attach()
    with _lock():
        seq = _next_seq()
        _set32(0x08, 3)
        _set32(0x0C, pid)
        _set64(0x10, 0)
        _set32(0x18, 0)
        _set32(0x1C, 0)
        _set32(0x20, 0)
        _set64(0x28, 0)
        _set64(0x30, 0)
        _set32(0x00, seq)
        _signal()
        if not _wait(seq):
            return None, 0, 0
        st = struct.unpack_from("<i", _buf, 0x20)[0]
        base = _get64(0x28)
        peb = _get64(0x30)
        return st, base, peb


def latency_ms():
    return _latency["last"]


if __name__ == "__main__":
    pid = int(sys.argv[1])
    t0 = time.perf_counter()
    st, baseaddr, peb = get_base(pid)
    print(f"get_base pid={pid} status={st} imagebase={baseaddr:#x} peb={peb:#x} after {time.perf_counter()-t0:.3f}s")
    for i in range(5):
        t0 = time.perf_counter()
        data, st = read_mem(pid, baseaddr, 64)
        print(f"read_mem status={st} head={data[:32].hex() if data else None} {(time.perf_counter()-t0)*1000:.3f} ms")
