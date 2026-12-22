"""Fast ROB RUN entity reader.

One kernel round trip per frame: the static chain (Game -> GameModel ->
BattleModel -> entities/camera) is cached and re-resolved only every
CHAIN_EVERY_S or when a read fails. Per frame we batch the camera, the
dictionary header, the entity array blob and every cached transform read into
a single robkmem6 scatter request, then update HP / dead / name on staggered
slow timers.

All positions are raw world coordinates; projection lives in the overlay.
"""

import struct
import threading
import time

import kmem_client as kc

# --- tunables ---------------------------------------------------------------
VFOV_DEG = 60.0
HP_EVERY_S = 0.15
DEAD_EVERY_S = 0.25
NAME_EVERY_S = 1.0
CHAIN_EVERY_S = 0.5
# One snapshot per game tick (~60 Hz) is plenty: the overlay interpolates and
# extrapolates at monitor refresh. Halving the kernel round-trip rate halves the
# time the unbacked, mapped kernel routine is executing between snapshots.
READER_SLEEP_S = 0.014


def cstr(mem, addr, n=64):
    if not addr:
        return ""
    try:
        x = mem.rd(addr, n)
    except Exception:
        return ""
    i = x.find(b"\x00")
    if i >= 0:
        x = x[:i]
    return x.decode("utf-8", "replace")


class Reader(threading.Thread):
    def __init__(self, mem, game):
        super().__init__(daemon=True)
        self.mem = mem
        self.pid = mem.pid
        self.game = game
        self.lock = threading.Lock()
        self.data = None
        self.last_good = 0.0
        self.vfov = VFOV_DEG
        self.width = 1920
        self.height = 1080
        self.stop = False
        self.error = None
        self.cache = {}
        self.class_name_cache = {}
        self.klass_cache = {}
        self.frames = 0
        self.last_snap_ents = 0
        self.chain = {"t": 0.0, "gm": 0, "battle": 0, "ents": 0, "cam_obj": 0, "dct": 0}
        self.arr = {"entries": 0, "cnt": 0}

    # --- batched read helpers ------------------------------------------------
    def _batch(self, pairs):
        """pairs: [(addr, size)] -> [bytes|None] with one kernel round trip."""
        out = [None] * len(pairs)
        idx = []
        reqs = []
        for i, (a, n) in enumerate(pairs):
            if a and n > 0:
                idx.append(i)
                reqs.append((a, n))
        if reqs:
            datas, stats = kc.read_many(self.pid, reqs)
            for i, d, s in zip(idx, datas, stats):
                if s == 0 and d is not None:
                    out[i] = d
        return out

    def _batch_q(self, addrs):
        res = self._batch([(a, 8) for a in addrs])
        return [struct.unpack_from("<Q", d)[0] if d and len(d) >= 8 else 0 for d in res]

    def _batch_i32(self, addrs):
        res = self._batch([(a, 4) for a in addrs])
        return [struct.unpack_from("<i", d)[0] if d and len(d) >= 4 else None for d in res]

    # --- static chain ---------------------------------------------------------
    def resolve_chain(self, now=None):
        now = time.perf_counter() if now is None else now
        ch = self.chain
        if ch["t"] and now - ch["t"] < CHAIN_EVERY_S:
            return True
        mem = self.mem
        try:
            gm = mem.rq0(self.game + 0xE0)
            battle = mem.rq0(gm + 0x10) if gm else 0
            ents = mem.rq0(battle + 0x90) if battle else 0
            cam = mem.rq0(battle + 0x358) if battle else 0
            dct = mem.rq0(ents + 0x50) if ents else 0
        except Exception:
            return False
        if not (gm and battle and ents and cam and dct):
            ch["t"] = 0.0
            return False
        if dct != ch["dct"]:
            self.arr["entries"] = 0
            self.arr["cnt"] = 0
        ch.update(gm=gm, battle=battle, ents=ents, cam_obj=cam, dct=dct, t=now)
        return True

    # --- metadata -------------------------------------------------------------
    def entity_type(self, val):
        mem = self.mem
        cls = self.klass_cache.get(val)
        if cls is None:
            try:
                k = mem.rq(val)
            except Exception:
                return ""
            cls = self.class_name_cache.get(k)
            if cls is None:
                try:
                    cls = cstr(mem, mem.rq(k + 0x10)) + "." + cstr(mem, mem.rq(k + 0x18))
                except Exception:
                    cls = ""
                self.class_name_cache[k] = cls
            self.klass_cache[val] = cls
        return cls

    def prepare(self, val):
        mem = self.mem
        typ = self.entity_type(val)
        if "PlayerEntityModel" in typ:
            player = True
            sm = mem.rq0(val + 0x20)
        elif "BattleCharacterEntityModel" in typ:
            player = False
            sm = mem.rq0(val + 0x28)
        else:
            return None
        if not sm:
            return None
        tr = mem.rq0(sm + 0x58)
        info = {
            "val": val, "player": player, "sm": sm, "tr": tr,
            "name": None, "name_due": 0.0,
            "hp": None, "hp_due": 0.0,
            "dead": False, "dead_due": 0.0,
        }
        self.cache[val] = info
        return info

    def refresh_hp(self, infos):
        now = time.perf_counter()
        for i in infos:
            i["hp_due"] = now + HP_EVERY_S
        sms = [i["sm"] for i in infos]
        privs = self._batch_q([sm + 0x10 for sm in sms])
        hms = self._batch_q([p + 0x1B0 for p in privs])
        # hm+0x10 = health primitive, hm+0x20 = max health. IntData keeps its
        # value inline at +0x18 (qword there is the number, not a pointer).
        head = self._batch([(hm + 0x10, 0x14) if hm else (0, 0) for hm in hms])
        hp_prim = []
        maxs = []
        for d in head:
            if d and len(d) >= 0x14:
                hp_prim.append(struct.unpack_from("<Q", d, 0)[0])
                maxs.append(struct.unpack_from("<i", d, 0x10)[0])
            else:
                hp_prim.append(0)
                maxs.append(0)
        vals = self._batch_i32([p + 0x18 for p in hp_prim])
        for i, info in enumerate(infos):
            hp = vals[i]
            if hp is not None and hms[i]:
                mx = maxs[i]
                if mx <= 0:
                    mx = 100
                info["hp"] = (max(0, min(hp, mx)), mx)
            elif info["player"]:
                info["hp"] = None

    def refresh_dead(self, infos):
        now = time.perf_counter()
        for i in infos:
            i["dead_due"] = now + DEAD_EVERY_S
        sms = [i["sm"] for i in infos]
        rbs = self._batch_q([sm + 0x1F0 for sm in sms])
        sts = self._batch_q([rb + 0x10 for rb in rbs])
        dms = self._batch_q([st + 0x10 for st in sts])
        dds = self._batch_q([dm + 0x10 for dm in dms])
        vals = self._batch_i32([dd + 0x18 for dd in dds])
        for i, info in enumerate(infos):
            v = vals[i]
            info["dead"] = bool((v or 0) & 0xFF)

    def refresh_names(self, infos):
        sms = [i["sm"] for i in infos]
        nms = self._batch_q([sm + 0x1C0 for sm in sms])
        nds = self._batch_q([nm + 0x10 for nm in nms])
        sos = self._batch_q([nd + 0x18 for nd in nds])
        head = self._batch([(so + 0x10, 4) if so else (0, 0) for so in sos])
        lens = []
        for d in head:
            ln = struct.unpack("<i", d)[0] if d and len(d) >= 4 else 0
            lens.append(ln if 0 < ln <= 64 else 0)
        kls = self._batch_q(sos)
        knp = self._batch_q([k + 0x10 for k in kls])
        kraw = self._batch([(p, 8) if p else (0, 0) for p in knp])
        # "String" is 6 chars + NUL; the 8-byte read may catch one byte of the
        # next field, so cut at the terminator instead of stripping the tail.
        isstr = [d is not None and d.split(b"\x00")[0] == b"String" for d in kraw]
        chars = self._batch([
            (so + 0x14, ln * 2) if (so and isstr[j] and ln) else (0, 0)
            for j, (so, ln) in enumerate(zip(sos, lens))
        ])
        now = time.perf_counter()
        for i, info in enumerate(infos):
            d = chars[i]
            if d is not None and lens[i] and len(d) == lens[i] * 2:
                info["name"] = d.decode("utf-16-le", "replace")
            else:
                info["name_due"] = now + NAME_EVERY_S

    # --- per-frame snapshot --------------------------------------------------
    def snapshot(self):
        mem = self.mem
        now = time.perf_counter()
        if not self.resolve_chain(now):
            return None
        ch = self.chain
        pairs = [(ch["cam_obj"] + 0x10, 0x58), (ch["dct"] + 0x18, 0x10)]
        blob_idx = -1
        arr = self.arr
        if arr["entries"] and arr["cnt"]:
            blob_idx = len(pairs)
            pairs.append((arr["entries"] + 0x20, arr["cnt"] * 0x18))
        tr_pairs = []
        for val, info in self.cache.items():
            if info["tr"]:
                tr_pairs.append((len(pairs), val))
                pairs.append((info["tr"] + 0x10, 12))
        res = self._batch(pairs)
        cam_raw = res[0]
        head = res[1]
        if cam_raw is None or head is None or len(cam_raw) < 0x58 or len(head) < 0x10:
            ch["t"] = 0.0
            return None
        entries, cnt = struct.unpack_from("<Qi", head, 0)
        if not entries or cnt <= 0 or cnt > 5000:
            return None
        blob = res[blob_idx] if blob_idx >= 0 else None
        if blob is None or len(blob) != cnt * 0x18 or entries != arr["entries"] or cnt != arr["cnt"]:
            arr["entries"] = entries
            arr["cnt"] = cnt
            try:
                blob = mem.rd(entries + 0x20, cnt * 0x18)
            except Exception:
                return None
        cp = struct.unpack_from("<3f", cam_raw, 0x00)
        fwd = struct.unpack_from("<3f", cam_raw, 0x2C)
        right = struct.unpack_from("<3f", cam_raw, 0x38)
        up = struct.unpack_from("<3f", cam_raw, 0x44)

        infos = []
        live = set()
        for i in range(cnt):
            b = i * 0x18
            val = struct.unpack_from("<Q", blob, b + 0x10)[0]
            if not val:
                continue
            info = self.cache.get(val)
            if info is None:
                info = self.prepare(val)
                if info is None:
                    continue
            live.add(val)
            infos.append((struct.unpack_from("<i", blob, b + 8)[0], info))
        for val in [v for v in self.cache if v not in live]:
            del self.cache[val]

        posmap = {}
        for pi, val in tr_pairs:
            d = res[pi]
            if d is not None and len(d) >= 12:
                posmap[val] = struct.unpack("<3f", d)
            else:
                info = self.cache.get(val)
                if info is not None:
                    info["tr"] = 0

        missing = [info for _, info in infos if info["val"] not in posmap]
        if missing:
            for info in missing:
                if not info["tr"]:
                    info["tr"] = mem.rq0(info["sm"] + 0x58)
            reqs = [(info["tr"] + 0x10, 12) for info in missing if info["tr"]]
            if reqs:
                got = self._batch(reqs)
                j = 0
                for info in missing:
                    if not info["tr"]:
                        continue
                    d = got[j]
                    j += 1
                    if d is not None and len(d) >= 12:
                        posmap[info["val"]] = struct.unpack("<3f", d)
                    else:
                        info["tr"] = 0

        due_hp = [info for _, info in infos if now >= info["hp_due"]]
        if due_hp:
            self.refresh_hp(due_hp)
        due_dead = [info for _, info in infos if now >= info["dead_due"]]
        if due_dead:
            self.refresh_dead(due_dead)
        due_name = [info for _, info in infos if (not info["name"]) and now >= info["name_due"]]
        if due_name:
            self.refresh_names(due_name)

        out = []
        for key, info in infos:
            pos = posmap.get(info["val"])
            if pos is None:
                continue
            out.append({
                "val": info["val"],
                "key": key,
                "player": info["player"],
                "name": info["name"] or "",
                "pos": pos,
                "hp": info["hp"],
                "dead": info["dead"],
            })
        return {"t": now, "cam": (cp, fwd, right, up), "ents": out}

    def run(self):
        while not self.stop:
            try:
                snap = self.snapshot()
                if snap is not None:
                    self.last_good = time.perf_counter()
                    self.last_snap_ents = len(snap["ents"])
                    with self.lock:
                        self.data = snap
                    self.frames += 1
                elif time.perf_counter() - self.last_good > 0.5:
                    with self.lock:
                        self.data = None
                self.error = None
            except Exception as ex:
                self.error = repr(ex)
                if time.perf_counter() - self.last_good > 0.5:
                    with self.lock:
                        self.data = None
            time.sleep(READER_SLEEP_S)

    def latest(self):
        with self.lock:
            return self.data
