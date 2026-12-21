import json, struct, sys, time
import kmem_client as kc
from krw import Game

g = Game()
pid = g.pid
print(f"pid={pid} ga={g.ga:#x} peb={g.peb:#x}", flush=True)
regs = g.regions(private_only=True)
regs_all = g.regions(private_only=False)
print(f"private regions={len(regs)} total={sum(r[1] for r in regs)/1e6:.0f}MB; all={len(regs_all)} {sum(r[1] for r in regs_all)/1e6:.0f}MB", flush=True)


def cstr(a, maxlen=96):
    if not a:
        return ""
    data = rq0_n(a, maxlen)
    if data is None:
        return ""
    i = data.find(b"\x00")
    if i >= 0:
        data = data[:i]
    return data.decode("utf-8", "replace")


def rq0_n(addr, n):
    try:
        data, st = kc.read_mem(pid, addr, n)
        return data if data is not None and len(data) == n else None
    except Exception:
        return None


def klass_name_of_obj(obj):
    try:
        k = g.rq(obj)
        nm = cstr(g.rq(k + 0x10))
        ns = cstr(g.rq(k + 0x18))
        return ns, nm, k
    except Exception:
        return "", "", 0


# Pass 1: "UnityEntry\0" string occurrences
needle = b"UnityEntry\x00"
t0 = time.time()
shits = g.scan_regions(needle, regs_all)
print(f"pass1 strings={len(shits)} in {time.time()-t0:.2f}s", flush=True)
for s in shits:
    print(f"  str@{s:#x}", flush=True)
with open("strhits.json", "w") as f:
    json.dump({"pid": pid, "ga": g.ga, "strings": shits}, f)

# Pass 2: which private-region pointers target those strings (class name / namespaces)
t0 = time.time()
p1 = g.scan_ptrs(shits, regs)
print(f"pass2 raw ptrs={len(p1)} in {time.time()-t0:.2f}s", flush=True)
klasses = []
for a, v in p1:
    # object layout candidate: klass+0x10 name, +0x18 namespace
    for k in (a - 0x10, a - 0x0):
        try:
            nm_ptr = g.rq0(k + 0x10)
            ns_ptr = g.rq0(k + 0x18)
            nm = cstr(nm_ptr)
            ns = cstr(ns_ptr)
            if nm == "UnityEntry" and ns == "Start":
                if k not in klasses:
                    klasses.append(k)
                    print(f"  REAL KLASS {k:#x} (ptr@{a:#x})", flush=True)
        except Exception:
            pass
klasses = sorted(set(klasses))
print(f"realklass count={len(klasses)} {[hex(k) for k in klasses]}", flush=True)

# Pass 3: objects whose klass field holds the UnityEntry klass
t0 = time.time()
o1 = g.scan_ptrs(klasses, regs)
print(f"pass3 klass refs={len(o1)} in {time.time()-t0:.2f}s", flush=True)

result = []
seen = set()
for a, v in o1:
    obj = a
    if obj in seen:
        continue
    seen.add(obj)
    try:
        entry_game = g.rq0(obj + 0x28)
        gm = g.rq0(entry_game + 0xE0) if entry_game else 0
        battle = g.rq0(gm + 0x10) if gm else 0
        ns1, nm1, k1 = klass_name_of_obj(entry_game) if entry_game else ("", "", 0)
        ns2, nm2, k2 = klass_name_of_obj(battle) if battle else ("", "", 0)
        ok = (nm1 == "Game" and ns1 == "Game")
        print(f"  cand={obj:#x} game={entry_game:#x} {ns1}.{nm1} gm={gm:#x} battle={battle:#x} {ns2}.{nm2} ok={ok}", flush=True)
        if ok:
            result.append({"obj": obj, "klass": v, "game": entry_game, "gm": gm, "battle": battle})
    except Exception:
        pass
print(f"valid entries={len(result)}", flush=True)
if result:
    with open("entry.json", "w") as f:
        json.dump({"pid": pid, "ga": g.ga, "entries": result}, f, indent=1)
    print("saved entry.json", flush=True)
