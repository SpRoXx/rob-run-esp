"""Driver-backed view of a target process: image base, modules, regions, scans.

No handle is ever opened on the target process. Image base, PEB, region
enumeration (OP_REGION) and every read go through the kmem7 shared-memory
driver, so the target sees no foreign process handle or query.
"""

import ctypes
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kmem_client as kc

MEM_COMMIT = 0x1000
MEM_PRIVATE = 0x20000
READABLE = (0x02, 0x04, 0x08, 0x20, 0x40, 0x80)


def find_pid(name="ROB RUN.exe"):
    """Find a process id by image name through a Toolhelp snapshot.

    Only a snapshot handle is opened; no handle to the target process.
    """
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    k32.Process32FirstW.restype = ctypes.c_int
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = ctypes.c_int
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]

    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snap in (None, ctypes.c_void_p(-1).value):
        return None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == name.lower():
                return int(entry.th32ProcessID)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        return None
    finally:
        k32.CloseHandle(snap)


class Game:
    def __init__(self, pid=None):
        self.pid = pid or find_pid()
        if not self.pid:
            raise RuntimeError("game not running")
        st, exe, peb = kc.get_base(self.pid)
        if st != 0 or not exe:
            raise RuntimeError(f"get_base failed st={st}")
        self.exe = exe
        self.peb = peb
        self.mods = {}
        self._load_modules()
        self.ga = self.mods.get("gameassembly.dll", (0, 0, ""))[0]

    def _load_modules(self):
        try:
            ldr = self.rq(self.peb + 0x18)
            head = ldr + 0x10
            cur = self.rq(head)
            for _ in range(500):
                if not cur or cur == head:
                    break
                nxt = self.rq(cur)
                base = self.rq(cur + 0x30)
                size = struct.unpack("<I", self.rd(cur + 0x40, 4))[0]
                name = self.ustr(cur + 0x58)
                full = self.ustr(cur + 0x48)
                self.mods[name.lower()] = (base, size, full)
                cur = nxt
        except Exception:
            pass

    def rd(self, addr, n):
        data, st = kc.read_mem(self.pid, addr, n)
        if data is None or len(data) != n:
            raise RuntimeError(f"read {addr:#x}+{n} failed st={st & 0xFFFFFFFF:#x} len={0 if data is None else len(data)}")
        return data

    def rq(self, addr):
        return struct.unpack("<Q", self.rd(addr, 8))[0]

    def rq0(self, addr):
        try:
            return self.rq(addr)
        except Exception:
            return 0

    def ri(self, addr):
        return struct.unpack("<i", self.rd(addr, 4))[0]

    def ustr(self, addr):
        length = struct.unpack("<H", self.rd(addr, 2))[0]
        if not length or length > 0x400:
            return ""
        buf = self.rq(addr + 8)
        if not buf:
            return ""
        return self.rd(buf, length).decode("utf-16-le", "replace")

    def cstr(self, addr, maxlen=256):
        data = self.rd(addr, maxlen)
        i = data.find(b"\x00")
        if i >= 0:
            data = data[:i]
        return data.decode("utf-8", "replace")

    def regions(self, private_only=False):
        """Walk the target's address space via the driver's OP_REGION.

        Returns [(base, size, protect, type), ...] for committed, readable,
        non-guard regions. private_only keeps MEM_PRIVATE only (scans).
        """
        out = []
        addr = 0x10000
        limit = 0x7FFFFFFF0000
        while addr < limit:
            info = kc.query_region(self.pid, addr)
            if info is None:
                break
            base, alloc_base, size, state, protect, mtype = info
            if size == 0:
                break
            if state == MEM_COMMIT and (protect & 0x100) == 0 and (protect & 0xFF) in READABLE:
                if not private_only or mtype == MEM_PRIVATE:
                    out.append((base, size, protect, mtype))
            nxt = base + size
            if nxt <= addr:
                break
            addr = nxt
        return out

    def read_many_chunks(self, reqs, split_min=0x1000):
        """Read (addr, size) pairs in batches; return list of bytes|None per pair.

        Failed ranges are split in halves down to split_min so one bad page does
        not lose the rest of a region. All successes for a range are joined.
        """
        out = [None] * len(reqs)
        parts = [None] * len(reqs)
        need = [0] * len(reqs)
        pending = []
        for i, (a, n) in enumerate(reqs):
            if n <= 0:
                out[i] = b""
            else:
                parts[i] = {}
                need[i] = n
                pending.append((i, 0, a, n))
        while pending:
            datas, stats = kc.read_many(self.pid, [(a, n) for _, _, a, n in pending])
            nxt = []
            for (i, off, a, n), d, s in zip(pending, datas, stats):
                if s == 0 and d is not None and len(d) == n:
                    parts[i][off] = d
                    need[i] -= n
                elif n > split_min:
                    left = (n // 2) & ~0x3F
                    if left <= 0 or left >= n:
                        left = n // 2
                    if left > 0:
                        nxt.append((i, off, a, left))
                    if n - left > 0:
                        nxt.append((i, off + left, a + left, n - left))
            pending = nxt
        for i, (a, n) in enumerate(reqs):
            if parts[i] is not None and need[i] == 0:
                out[i] = b"".join(parts[i][k] for k in sorted(parts[i]))
        return out

    def read_regions(self, regions, chunk=0x400000):
        reqs = []
        for base, size, prot, typ in regions:
            off = 0
            while off < size:
                n = min(size - off, chunk)
                reqs.append((base + off, n))
                off += n
        return reqs, self.read_many_chunks(reqs)

    def scan_regions(self, needle, regions=None, max_region=0x400000):
        """Return all addresses where needle (bytes) occurs in readable committed memory."""
        hits = []
        if regions is None:
            regions = self.regions()
        reqs, datas = self.read_regions(regions, max_region)
        for (addr, n), data in zip(reqs, datas):
            if not data:
                continue
            i = data.find(needle)
            while i >= 0:
                hits.append(addr + i)
                i = data.find(needle, i + 1)
        return hits

    def scan_ptrs(self, targets, regions=None, chunk=0x400000):
        """Scan regions for 8-byte values in targets. Returns list of (addr, value)."""
        import numpy as np
        hits = []
        if regions is None:
            regions = self.regions()
        target_arr = np.array(sorted(set(int(t) for t in targets if t)), dtype=np.uint64)
        if target_arr.size == 0:
            return hits
        reqs, datas = self.read_regions(regions, chunk)
        for (addr, n), data in zip(reqs, datas):
            if not data or len(data) < 8:
                continue
            a = np.frombuffer(data[:len(data) & ~7], dtype=np.uint64)
            mask = np.isin(a, target_arr)
            for i in np.nonzero(mask)[0]:
                hits.append((addr + int(i) * 8, int(a[i])))
        return hits


if __name__ == "__main__":
    g = Game()
    print("pid", g.pid, "exe", hex(g.exe), "ga", hex(g.ga), "modules", len(g.mods))
