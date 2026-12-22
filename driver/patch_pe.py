"""Post-link patch for kmem7.sys: make the INIT import-table section read-only.

MSVC marks the driver's import section (INIT) as EXECUTE|READ|WRITE, so kdmapper
--indPages would map that page PAGE_EXECUTE_READWRITE (an RWX page in kernel
space). The section holds only import descriptors / IAT thunks (no code), so
clearing EXECUTE|WRITE makes kdmapper map it PAGE_READONLY.
"""
import struct, sys

p = sys.argv[1] if len(sys.argv) > 1 else "kmem7.sys"
d = bytearray(open(p, "rb").read())
e = struct.unpack_from("<I", d, 0x3C)[0]
nsec = struct.unpack_from("<H", d, e + 6)[0]
optsz = struct.unpack_from("<H", d, e + 20)[0]
so = e + 24 + optsz
n = 0
for i in range(nsec):
    o = so + i * 40
    name = bytes(d[o:o + 8]).rstrip(b"\0").decode("latin1")
    if name.upper().startswith("INIT"):
        ch = struct.unpack_from("<I", d, o + 36)[0]
        new = 0x42000040  # CNT_INITIALIZED_DATA | MEM_DISCARDABLE | MEM_READ
        struct.pack_into("<I", d, o + 36, new)
        print(f"patch_pe: {name} characteristics {ch:#x} -> {new:#x}")
        n += 1
if n == 0:
    print("patch_pe: no INIT section")
open(p, "wb").write(d)
