import ctypes, ctypes.wintypes as wt, struct, sys, time, os, subprocess
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kmem_client as kc

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.CloseHandle.argtypes = [wt.HANDLE]

class MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("PartitionId", wt.WORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]

def find_pid(name="ROB RUN.exe"):
    out = subprocess.check_output(["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"]).decode("mbcs", "replace")
    for l in out.splitlines():
        if l.startswith('"' + name + '"'):
            return int(l.split('","')[1])
    return None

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
        self.h = k32.OpenProcess(0x0400 | 0x0010, False, self.pid)  # QUERY_INFORMATION | VM_READ (metadata only)
        self.mods = {}
        self._load_modules()
        self.ga = self.mods.get("gameassembly.dll", (0, 0, ""))[0]

    def _load_modules(self):
        peb = self.peb
        ldr = self.rq(peb + 0x18)
        head = ldr + 0x10
        cur = self.rq(head)
        for _ in range(500):
            if not cur or cur == head:
                break
            try:
                nxt = self.rq(cur)
                base = self.rq(cur + 0x30)
                size = struct.unpack("<I", self.rd(cur + 0x40, 4))[0]
                name = self.ustr(cur + 0x58)
                full = self.ustr(cur + 0x48)
                self.mods[name.lower()] = (base, size, full)
                cur = nxt
            except Exception:
                break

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
        out = []
        addr = 0
        mbi = MBI()
        readable = (0x02, 0x04, 0x08, 0x20, 0x40, 0x80)
        while True:
            r = k32.VirtualQueryEx(self.h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
            if not r:
                break
            base = mbi.BaseAddress or 0
            if (mbi.State == 0x1000 and (mbi.Protect & 0x100) == 0
                    and (mbi.Protect & 0xFF) in readable):
                if not private_only or mbi.Type == 0x20000:
                    out.append((base, mbi.RegionSize, mbi.Protect, mbi.Type))
            addr = base + mbi.RegionSize
            if addr <= base:
                break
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
