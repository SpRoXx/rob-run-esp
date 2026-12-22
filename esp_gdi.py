"""ROB RUN ESP — GDI layered overlay, real-time build.

Renders into a memory DC with GDI and BitBlts only the dirty rectangles to a
color-keyed layered window, so the overlay is click-through, never steals
focus, and costs a fraction of a millisecond per frame. Positions are smoothed
and extrapolated between reader snapshots, which removes the low-tick stutter
an internal cheat hides.

Overlay detection surface:
  - owned popup (hidden owner window, random class for both) with a random
    class + title per run
  - extended style WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST (no
    TOOLWINDOW, no NOACTIVATE); shown with SW_SHOWNOACTIVATE
  - WDA_EXCLUDEFROMCAPTURE so desktop/screen captures do not contain the boxes
  - WM_PAINT triggers a full re-blit from the back buffer (no stale black
    blocks after occlusion)

Usage:
    python esp_gdi.py --fov 60 --fps 120
entry.json must match the running game process. If it is stale, run locate.py.
"""

import argparse
import ctypes
import json
import math
import secrets
import sys
import time
from ctypes import wintypes as wt

sys.stdout.reconfigure(errors="replace")

import reader as R
from krw import Game, find_pid

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
winmm = ctypes.WinDLL("winmm")

# --- Win32 prototypes -------------------------------------------------------
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wt.HWND
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.DWORD, ctypes.c_ubyte, wt.DWORD]
user32.SetLayeredWindowAttributes.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
user32.FillRect.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
user32.SetWindowDisplayAffinity.restype = wt.BOOL

gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.CreateSolidBrush.argtypes = [wt.DWORD]
gdi32.CreateSolidBrush.restype = wt.HBRUSH
gdi32.CreateFontW.argtypes = [
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD,
    wt.DWORD, wt.LPCWSTR,
]
gdi32.CreateFontW.restype = wt.HFONT
gdi32.SetTextColor.argtypes = [wt.HDC, wt.DWORD]
gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
gdi32.TextOutW.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, wt.LPCWSTR, ctypes.c_int]
gdi32.GetTextExtentPoint32W.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.SIZE)]
gdi32.GetTextExtentPoint32W.restype = wt.BOOL
gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
gdi32.BitBlt.restype = wt.BOOL

WM_DESTROY = 0x0002
WM_ERASEBKGND = 0x0014
WM_PAINT = 0x000F
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = wt.HWND(-1 & 0xFFFFFFFFFFFFFFFF)
HWND_TOP = 0
SRCCOPY = 0x00CC0020
WDA_EXCLUDEFROMCAPTURE = 0x00000011

KEY = 0x00010101  # COLORREF for RGB(1,1,1): the transparent color key


def rgb(hexstr):
    h = hexstr.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return r | (g << 8) | (b << 16)


TARGET_COLOR = rgb("#ff4b4b")
PLAYER_COLOR = rgb("#57ff6a")
DEAD_COLOR = rgb("#8c8c8c")
NAME_COLOR = rgb("#ffffff")
DIST_COLOR = rgb("#d8d8d8")
HP_BG_COLOR = rgb("#101010")
HP_COLOR = rgb("#4dff64")
HP_LOW_COLOR = rgb("#ff3030")

HEAD_HEIGHT = 1.85
PROJECTION_RANGE = 400.0


def project(pos, cam, tx, ty, width, height):
    cp, fwd, right, up = cam
    dx, dy, dz = pos[0] - cp[0], pos[1] - cp[1], pos[2] - cp[2]
    z = dx * fwd[0] + dy * fwd[1] + dz * fwd[2]
    if z <= 0.05:
        return None
    x = dx * right[0] + dy * right[1] + dz * right[2]
    y = dx * up[0] + dy * up[1] + dz * up[2]
    nx = x / (z * tx)
    ny = y / (z * ty)
    return (nx * 0.5 + 0.5) * width, (-ny * 0.5 + 0.5) * height, z


class Overlay:
    def __init__(self, reader, fps=120.0, predict=0.03, smooth=0.55):
        self.reader = reader
        self.fps = max(10.0, min(360.0, fps))
        self.predict = predict
        self.smooth = smooth
        self.width = user32.GetSystemMetrics(0)
        self.height = user32.GetSystemMetrics(1)
        self.tracks = {}
        self.prev_boxes = {}
        self.frame = 0
        self.alive = True
        self.quit = False
        self.last_stats = time.perf_counter()
        self.last_frames = 0
        self.last_reader_frames = 0
        self.draw_ms = 0.0
        self.blt_ms = 0.0
        self.snap_ms = 0.0
        self.vfov = reader.vfov
        self.quiet = False
        self.need_full_clear = True
        self.full_blit = False
        self.last_full = 0.0
        self.blt_count = 0
        self.dirty_pixels = 0

        self.hinst = kernel32.GetModuleHandleW(None)
        self.wndproc = WNDPROC(self._proc)
        # Random window class + title per run; nothing game- or cheat-named.
        self.cls_name = "W" + secrets.token_hex(6)
        self.wnd_title = secrets.token_hex(4)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self.wndproc
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = self.hinst
        wc.hIcon = None
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = self.cls_name
        wc.hIconSm = None
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise RuntimeError(f"RegisterClassExW failed err={err}")

        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOPMOST = 0x00000008
        WS_POPUP = 0x80000000
        WS_VISIBLE = 0x10000000

        # Hidden owner: the overlay is an *owned* popup (not an ownerless
        # top-level window) and, being owned, stays out of the taskbar / alt-tab
        # without needing WS_EX_TOOLWINDOW. It also gets its own random class
        # (no "Static" tell).
        #
        # WS_EX_TOPMOST is required for reliability: Windows clamps a background
        # process's normal z-order changes below the *foreground* window, so a
        # non-topmost overlay falls behind the game as soon as the game is
        # activated. Extended style is therefore LAYERED | TRANSPARENT | TOPMOST
        # (no TOOLWINDOW, no NOACTIVATE); shown with SW_SHOWNOACTIVATE.
        self.owner_cls = "C" + secrets.token_hex(6)
        owc = WNDCLASSEXW()
        owc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        owc.style = 0
        owc.lpfnWndProc = self.wndproc
        owc.hinst = self.hinst
        owc.lpszClassName = self.owner_cls
        user32.RegisterClassExW(ctypes.byref(owc))
        self.owner = user32.CreateWindowExW(
            0, self.owner_cls, "", WS_POPUP, 0, 0, 0, 0, None, None, self.hinst, None,
        )
        self.hwnd = user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST,
            self.cls_name, self.wnd_title, WS_POPUP | WS_VISIBLE,
            0, 0, self.width, self.height, self.owner, None, self.hinst, None,
        )
        if not self.hwnd:
            raise RuntimeError(f"CreateWindowExW failed err={ctypes.get_last_error()}")
        if not user32.SetLayeredWindowAttributes(self.hwnd, KEY, 0, 1):
            raise RuntimeError(f"SetLayeredWindowAttributes failed err={ctypes.get_last_error()}")
        # Keep the ESP boxes out of desktop captures (DXGI OutputDuplication /
        # Windows.Graphics.Capture): EAC's capture worker uploads frames for
        # server-side vision analysis, and this hides the overlay from them.
        import os as _os
        self.capture_excluded = False if _os.environ.get("ESP_NO_AFFINITY") else bool(
            user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE))
        user32.ShowWindow(self.hwnd, 4)  # SW_SHOWNOACTIVATE
        user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, self.width, self.height,
                            SWP_NOACTIVATE | SWP_SHOWWINDOW)

        hdc = user32.GetDC(self.hwnd)
        self.memdc = gdi32.CreateCompatibleDC(hdc)
        self.bmp = gdi32.CreateCompatibleBitmap(hdc, self.width, self.height)
        gdi32.SelectObject(self.memdc, self.bmp)
        self.screen_dc = hdc  # held for the lifetime of the overlay
        self.full = wt.RECT(0, 0, self.width, self.height)
        self.key_brush = gdi32.CreateSolidBrush(KEY)
        self.brush_cache = {}
        self.name_font = gdi32.CreateFontW(
            -12, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 4, 0, "Segoe UI",
        )
        self.dist_font = gdi32.CreateFontW(
            -11, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, "Consolas",
        )
        self.text_w = {}
        gdi32.SetBkMode(self.memdc, 1)  # TRANSPARENT

    def brush(self, colorref):
        b = self.brush_cache.get(colorref)
        if b is None:
            b = gdi32.CreateSolidBrush(colorref)
            self.brush_cache[colorref] = b
        return b

    def fill(self, x1, y1, x2, y2, colorref):
        if x2 <= x1 or y2 <= y1:
            return
        r = wt.RECT(int(x1), int(y1), int(x2), int(y2))
        user32.FillRect(self.memdc, ctypes.byref(r), self.brush(colorref))

    def text_width(self, font_id, text):
        key = (font_id, text)
        w = self.text_w.get(key)
        if w is None:
            sz = wt.SIZE()
            gdi32.GetTextExtentPoint32W(self.memdc, text, len(text), ctypes.byref(sz))
            w = sz.cx
            if len(self.text_w) > 4096:
                self.text_w.clear()
            self.text_w[key] = w
        return w

    def text(self, text, cx, y, colorref, font_id, font):
        if not text:
            return
        gdi32.SelectObject(self.memdc, font)
        w = self.text_width(font_id, text)
        x = int(cx - w * 0.5)
        gdi32.SetTextColor(self.memdc, 0x000000)
        gdi32.TextOutW(self.memdc, x + 1, int(y) + 1, text, len(text))
        gdi32.SetTextColor(self.memdc, colorref)
        gdi32.TextOutW(self.memdc, x, int(y), text, len(text))

    def _proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_PAINT:
            # The layered window's surface is invalidated on occlusion /
            # activation / DWM surface reset. The back buffer always holds the
            # complete frame, so ask the loop for one full re-blit (otherwise
            # exposed areas stay black blocks of pixels).
            self.full_blit = True
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        if msg == WM_DESTROY:
            self.quit = True
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # --- per-frame smoothing ---------------------------------------------------
    def track(self, ent, snap_t):
        val = ent["val"]
        pos = ent["pos"]
        st = self.tracks.get(val)
        if st is None:
            st = {
                "pos": pos, "t": snap_t, "seen_t": snap_t,
                "vel": (0.0, 0.0, 0.0), "disp": pos, "seen": self.frame,
            }
            self.tracks[val] = st
            return st
        if pos != st["pos"]:
            dt = snap_t - st["t"]
            if 0.002 < dt < 0.5:
                vx = (pos[0] - st["pos"][0]) / dt
                vy = (pos[1] - st["pos"][1]) / dt
                vz = (pos[2] - st["pos"][2]) / dt
                sp = math.sqrt(vx * vx + vy * vy + vz * vz)
                if sp > 40.0:
                    s = 40.0 / sp
                    vx, vy, vz = vx * s, vy * s, vz * s
                a = 0.45
                st["vel"] = (
                    st["vel"][0] * (1 - a) + vx * a,
                    st["vel"][1] * (1 - a) + vy * a,
                    st["vel"][2] * (1 - a) + vz * a,
                )
                dx, dy, dz = pos[0] - st["disp"][0], pos[1] - st["disp"][1], pos[2] - st["disp"][2]
                if dx * dx + dy * dy + dz * dz > 144.0:
                    st["disp"] = pos
                    st["vel"] = (0.0, 0.0, 0.0)
            st["pos"] = pos
            st["t"] = snap_t
        st["seen_t"] = snap_t
        st["seen"] = self.frame
        return st

    def display_pos(self, st, pos, now):
        dt = now - st["seen_t"]
        if dt > 0.25:
            st["disp"] = pos
            st["vel"] = (0.0, 0.0, 0.0)
            return pos
        lead = min(dt + self.predict, 0.12)
        px = pos[0] + st["vel"][0] * lead
        py = pos[1] + st["vel"][1] * lead
        pz = pos[2] + st["vel"][2] * lead
        dx, dy, dz = px - pos[0], py - pos[1], pz - pos[2]
        d = math.sqrt(dx * dx + dy * dy + dz * dz)
        if d > 2.0:
            s = 2.0 / d
            px, py, pz = pos[0] + dx * s, pos[1] + dy * s, pos[2] + dz * s
        s = self.smooth
        st["disp"] = (
            st["disp"][0] + (px - st["disp"][0]) * s,
            st["disp"][1] + (py - st["disp"][1]) * s,
            st["disp"][2] + (pz - st["disp"][2]) * s,
        )
        return st["disp"]

    # --- drawing ---------------------------------------------------------------
    def draw(self, snap, now):
        """Draw into memdc and return the list of dirty screen rects to blit."""
        self.frame += 1
        w, h = self.width, self.height
        dirty = []
        new_boxes = {}

        if not snap:
            if self.prev_boxes:
                for box, _sig in self.prev_boxes.values():
                    dirty.append(box)
                self.prev_boxes.clear()
            if self.need_full_clear:
                user32.FillRect(self.memdc, ctypes.byref(self.full), self.key_brush)
                self.need_full_clear = False
                dirty = [(0, 0, w, h)]
            for val in list(self.tracks):
                del self.tracks[val]
            return dirty

        cam = snap["cam"]
        snap_t = snap["t"]
        vfov = self.reader.vfov
        ty = math.tan(math.radians(vfov) * 0.5)
        tx = ty * (w / h)

        # Pass 1: geometry + new bounding boxes.
        items = []
        live = set()
        for ent in snap["ents"]:
            val = ent["val"]
            live.add(val)
            st = self.track(ent, snap_t)
            disp = self.display_pos(st, ent["pos"], now)
            feet = project(disp, cam, tx, ty, w, h)
            if not feet:
                continue
            head = project((disp[0], disp[1] + HEAD_HEIGHT, disp[2]), cam, tx, ty, w, h)
            if not head:
                continue
            fx, fy, dist = feet
            hx, hy, _ = head
            if dist > PROJECTION_RANGE:
                continue
            box_h = fy - hy
            if abs(box_h) < 12.0:
                box_h = max(16.0, min(900.0, 1400.0 / max(dist, 1.0)))
                hy = fy - box_h
            box_h = max(16.0, min(900.0, box_h))
            cx = (fx + hx) * 0.5
            box_w = box_h * 0.42
            x1, x2 = cx - box_w * 0.5, cx + box_w * 0.5
            y1, y2 = fy - box_h, fy
            if x2 < 0 or x1 > w or y2 < 0 or y1 > h:
                continue

            name = ent["name"] or ("YOU" if ent["player"] else f"#{ent['key']}")
            hp = ent["hp"]
            if hp is not None:
                cur, mx = hp
                ratio = 0.0 if mx <= 0 else max(0.0, min(1.0, cur / mx))
                label = f"{cur}/{mx}"
            else:
                ratio = 0.0
                label = ""
            dist_text = (label + "  " if label else "") + f"{dist:.0f}m"

            # exact text extents for a tight dirty rect
            gdi32.SelectObject(self.memdc, self.name_font)
            nw = self.text_width(1, name)
            gdi32.SelectObject(self.memdc, self.dist_font)
            dw = self.text_width(2, dist_text)
            left = min(x1, cx - nw * 0.5, cx - dw * 0.5) - 3
            right = max(x2, cx + nw * 0.5, cx + dw * 0.5) + 4
            top = y1 - 18
            bottom = y2 + (9 if hp is not None else 3) + 17
            lx = max(0, int(math.floor(left)))
            ty0 = max(0, int(math.floor(top)))
            rx = min(w, int(math.ceil(right)))
            by = min(h, int(math.ceil(bottom)))
            if rx <= lx or by <= ty0:
                continue
            if ent["player"]:
                color = PLAYER_COLOR
            elif ent["dead"]:
                color = DEAD_COLOR
            else:
                color = TARGET_COLOR
            sig = (color, name, dist_text, int(ratio * 200), hp is not None)
            new_boxes[val] = ((lx, ty0, rx, by), sig)
            items.append((val, ent, cx, x1, x2, y1, y2, dist, name, hp, ratio, label, dist_text, color))

        # Pass 2: dirty rects = union(previous box, new box) per entity, plus
        # boxes of entities that vanished.
        old = self.prev_boxes
        for val, (nb, sig) in new_boxes.items():
            prev = old.get(val)
            if prev is None:
                dirty.append(nb)
            else:
                ob, osig = prev
                if ob == nb and osig == sig:
                    continue
                dirty.append((min(ob[0], nb[0]), min(ob[1], nb[1]),
                              max(ob[2], nb[2]), max(ob[3], nb[3])))
        for val, (ob, _osig) in old.items():
            if val not in new_boxes:
                dirty.append(ob)
        self.prev_boxes = new_boxes

        if self.need_full_clear:
            # first frame: the back buffer holds garbage, paint it all key color
            user32.FillRect(self.memdc, ctypes.byref(self.full), self.key_brush)
            self.need_full_clear = False
            dirty = [(0, 0, w, h)]
        elif dirty:
            for (lx, ty0, rx, by) in dirty:
                r = wt.RECT(lx, ty0, rx, by)
                user32.FillRect(self.memdc, ctypes.byref(r), self.key_brush)

        # Pass 3: draw entities into memdc.
        for (val, ent, cx, x1, x2, y1, y2, dist, name, hp, ratio, label, dist_text, color) in items:
            self.fill(x1, y1, x2, y1 + 1, color)
            self.fill(x1, y2 - 1, x2, y2, color)
            self.fill(x1, y1, x1 + 1, y2, color)
            self.fill(x2 - 1, y1, x2, y2, color)

            self.text(name, cx, y1 - 15, NAME_COLOR, 1, self.name_font)

            bar_y = y2 + 3
            if hp is not None:
                self.fill(x1, bar_y, x2, bar_y + 4, HP_BG_COLOR)
                if ratio > 0:
                    fill = HP_LOW_COLOR if ratio < 0.35 else HP_COLOR
                    self.fill(x1, bar_y, x1 + (x2 - x1) * ratio, bar_y + 4, fill)
                bar_y += 6
            self.text(dist_text, cx, bar_y, DIST_COLOR, 2, self.dist_font)

        for val in [v for v in self.tracks if v not in live]:
            del self.tracks[val]
        return dirty

    def blit(self, dirty):
        if not dirty:
            return
        hdc = self.screen_dc
        n = 0
        px = 0
        for (lx, ty0, rx, by) in dirty:
            bw, bh = rx - lx, by - ty0
            if bw <= 0 or bh <= 0:
                continue
            gdi32.BitBlt(hdc, lx, ty0, bw, bh, self.memdc, lx, ty0, SRCCOPY)
            n += 1
            px += bw * bh
        self.blt_count = n
        self.dirty_pixels = px

    def run(self):
        target = 1.0 / self.fps
        next_t = time.perf_counter()
        msg = wt.MSG()
        last_top = 0.0
        while self.alive and not self.quit:
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == 0x0012:  # WM_QUIT
                    self.alive = False
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if not self.alive:
                break
            now = time.perf_counter()
            snap = self.reader.latest()
            t_snap = time.perf_counter()
            dirty = self.draw(snap, t_snap)
            t_draw = time.perf_counter()
            self.blit(dirty)
            t_blt = time.perf_counter()
            self.draw_ms += ((t_draw - t_snap) * 1000.0 - self.draw_ms) * 0.05
            self.blt_ms += ((t_blt - t_draw) * 1000.0 - self.blt_ms) * 0.05
            self.snap_ms += ((t_snap - now) * 1000.0 - self.snap_ms) * 0.05
            # Re-blit the whole window whenever Windows invalidated the surface
            # (WM_PAINT: occlusion / activation / DWM surface reset) and at
            # least once a second. Normal frames only blit dirty rects.
            if self.full_blit or now - self.last_full > 1.0:
                self.blit([(0, 0, self.width, self.height)])
                self.full_blit = False
                self.last_full = now

            if not self.quiet and now - self.last_stats >= 2.0:
                d_fps = self.frame / (now - self.last_stats)
                r_fps = (self.reader.frames - self.last_reader_frames) / (now - self.last_stats)
                print(
                    f"draw={d_fps:5.0f}Hz reader={r_fps:5.0f}Hz ents={self.reader.last_snap_ents} "
                    f"snap_ms={self.snap_ms:4.2f} draw_ms={self.draw_ms:5.2f} blt_ms={self.blt_ms:5.2f} "
                    f"blts={self.blt_count} px={self.dirty_pixels // 1000}k err={self.reader.error}",
                    flush=True,
                )
                self.last_stats = now
                self.last_reader_frames = self.reader.frames
                self.frame = 0

            next_t += target
            now = time.perf_counter()
            if next_t > now:
                left = next_t - now
                if left > 0.001:
                    time.sleep(left - 0.0005)
                # short spin only for the last half millisecond
                while time.perf_counter() < next_t:
                    pass
            else:
                next_t = now


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fov", type=float, default=60.0)
    ap.add_argument("--fps", type=float, default=120.0)
    ap.add_argument("--predict", type=float, default=0.03)
    ap.add_argument("--smooth", type=float, default=0.55)
    ap.add_argument("--entry", default="entry.json")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass
    winmm.timeBeginPeriod(1)
    try:
        kernel32.GetCurrentProcess.restype = wt.HANDLE
        kernel32.SetPriorityClass.argtypes = [wt.HANDLE, wt.DWORD]
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00000020)  # NORMAL: don't steal game CPU
    except Exception:
        pass

    pid = find_pid()
    if not pid:
        print("ROB RUN is not running")
        return 1
    doc = json.load(open(args.entry))
    if doc.get("pid") != pid:
        print(f"entry.json pid={doc.get('pid')} but live pid={pid}; run locate.py first")
        return 1
    game = doc["entries"][0]["game"]
    mem = Game(pid)
    r = R.Reader(mem, game)
    r.vfov = args.fov
    print(f"pid={pid} game={game:#x} fov={args.fov} fps={args.fps} predict={args.predict} smooth={args.smooth}")
    r.start()
    ov = Overlay(r, fps=args.fps, predict=args.predict, smooth=args.smooth)
    ov.quiet = args.quiet
    print(f"overlay hwnd={ov.hwnd:#x} class={ov.cls_name} capture_excluded={ov.capture_excluded}")
    ov.run()
    r.stop = True
    return 0


if __name__ == "__main__":
    sys.exit(main())
