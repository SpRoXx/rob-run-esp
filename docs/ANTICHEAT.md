# Ban analysis & anti-cheat hardening notes (2026-12-21)

> Two passes are documented below. Where "Round 1" and "Round 2" disagree
> (overlay z-order / `WS_EX_TOPMOST`, owner class, driver string encoding,
> read cadence), **Round 2 is the final state**.

## What happened

The account was blocked in the session that started at 15:03 (local) and was
kicked at `15:35:42`:

```
[2026-12-21 15:35:42.307] [109959]
[Network] RoomConnection.DisconnectedNetworkPeerPacket battle
Reason = 403
```

Ban screen (screenshot): `YOUR ACCOUNT HAS BEEN BLOCKED — Access to the game has
been suspended for: 1824d 23h — Reason: Security Violation.`

`403` is the game's "Security Violation" disconnect reason (`0x193` is compared
against the dropped request in `Game.Network.SecurityViolationCheckUpdater.Update`;
`BattleNetworkPacketType.SecurityViolation = 9`; `BanReasonDescriptions.Security`).
The game is a Unity IL2CPP title protected by **Easy Anti-Cheat (EOS)** —
`EasyAntiCheat_EOS.sys` (48,115,352 B build here) + the runtime module
`easyanticheat_x64.eac` (37 MB, downloaded per launch) — and the EOS AntiCheat
client reports integrity violations to the game/EOS backend, where the server
records the sanction. Nothing in the game's own log shows client-side kicks; the
verdict arrives from the EAC backend (record & correlate, then ban).

## EAC (EOS) surfaces relevant to an external ESP

From the public EAC EOS analysis material (driver callbacks, user-mode agent
workers, telemetry tag families `0x10xx`–`0x1Dxx`):

| EAC surface | What it checks | What the old build showed |
|---|---|---|
| `ObRegisterCallbacks` (process/thread handle strip + audit) | opener PID/hash logged on every handle create/duplicate; `ENUM_HANDLES` scans handle holders | `krw.Game.__init__` called `OpenProcess(0x0400|0x0010)` on `ROB RUN.exe` for `VirtualQueryEx` and PEB/module reads → python PID logged as a game-handle opener |
| `ENUM_THREADS`, `GET_MODULES`, `GET_VAD` | game-process VADs / modules / threads | untouched (no injection, memory only read from kernel) |
| `DRIVER_LIST` / `BigPoolTable` / `MmUnloadedDrivers` / `PiDDBCacheTable` / `g_KernelHashBucketList` | unbacked executable kernel memory; executable big-pool allocations without an owning module; BYOVD loader traces | kdmapper default mode allocates the image with `ExAllocatePoolWithTag('BwtE')` in the big pool and leaves an RWX `INIT` page; `iqvw64e` is on EAC's vulnerable-driver list, kdmapper clears its DBCache/unloaded/hash-bucket traces |
| `CALLBACK_DUMP` | callback pointers outside `PsLoadedModuleList` | old driver registers no callbacks (only a legacy work item) — safe |
| `window_scanner` (`0x13xx`) | `EnumWindows` over the game rect for `WS_EX_TOPMOST | WS_EX_TRANSPARENT | WS_EX_LAYERED`, ownerless overlays, rule-list class/title matches | old overlay was exactly the classic signature: full-screen, **ownerless**, `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE`, only class/title were random |
| `capture_worker` (`0x1Bxx`) | DXGI `OutputDuplication` / Windows.Graphics.Capture frame upload to server vision ML | the GDI overlay is composited by DWM, so every captured frame contained ESP boxes |
| Process / window / file rules (`pbrules.bin` `0x10/0x11/0x20/0x21/0x30..0x32`) | process name/hash, window class/title, driver hashes/signers | `python.exe esp_gdi.py` with a visible console; random class/title already fine |
| Pre-flight tool/driver blacklist | `iqvw64e/NalDrv`, `RTCore64`, `WinRing0`, `GDRV`, `AsIO`, `CPU-Z`, ... | `iqvw64e` is unloaded by kdmapper before the game starts; its traces are cleared |

Also found in the live system state before this pass:

- `\BaseNamedObjects` still contained `robkmem6`, `robkmem6_evt`, `robkmem5_evt`
  from earlier mappings (they persist until reboot), and the previously mapped
  `kmem7` image (`bbc07...`) was still resident alongside them. Every mapped copy
  is unbacked executable kernel memory.
- `rob-run-esp/kmem_client.py` created a named mutex `Global\<tag>m` in the
  namespace (the earlier working-copy client already had no mutex).
- `rob-run-esp/krw.py` had regressed to the `OpenProcess`/`VirtualQueryEx`
  version, while the earlier working copy already had the driver-backed `OP_REGION`.

## Countermeasures applied in this build

1. **No handle on the game process — anywhere**
   - `driver/kmem7.c`: `OP_REGION` (5) — `KeStackAttachProcess` +
     `ZwQueryVirtualMemory(-1, addr, MemoryBasicInformation)` with the MBI on
     the kernel stack. `driver/ntoskrnl7.def` imports the three APIs.
   - `krw.py`: driver-backed `Game` (image base / PEB via `OP_BASE`, regions via
     `OP_REGION`, Toolhelp snapshot for `find_pid`) — **no `OpenProcess`,
     no `subprocess`/`tasklist`**.
   - `kmem_client.py`: only handles are the driver's section + event; no named
     mutex created by the client.
2. **Driver mapping footprint**
   - Map with `tools\kdmapper.exe --indPages driver\kmem7.sys`:
     `MmAllocateIndependentPagesEx` (not listed by
     `NtQuerySystemInformation(SystemBigPoolInformation)`), PE header skipped,
     per-section protections via `MmSetPageProtection`.
   - `driver/patch_pe.py` (run by `build.bat`): clears EXECUTE|WRITE from the
     linker's `INIT` import section (`0xca000040 → 0x42000040`) so kdmapper maps
     it `PAGE_READONLY`; the image then has **no RWX page** (verified in the
     kdmapper output: `.text EXECUTE_READ`, `.rdata READONLY`, `.data
     READWRITE`, `.pdata READONLY`, `INIT READONLY`).
   - kdmapper's own trace cleanup verified on this Windows 10 19045 box:
     `PiDDBCacheTable Cleaned`, `g_KernelHashBucketList Cleaned`,
     `MmUnloadedDrivers Cleaned`, random temp service/file removed, `\\.\Nal`
     gone after unload.
3. **Object namespace**
   - `gen_tag.py` now generates a GUID-shaped tag (`{8-4-4-4-12}`, upper hex) for
     `Global\{GUID}` + `Global\{GUID}e`; DACL = SYSTEM + Administrators + current
     user; no other named object exists.
4. **Overlay window (`esp_gdi.py`)**
   - Hidden owner window: the overlay is an **owned** popup (no longer
     "ownerless"), and because it is owned it stays out of the taskbar and
     alt-tab without `WS_EX_TOOLWINDOW`. Round 2 gives the owner a random class
     too (no `STATIC` tell).
   - Round 1 dropped `WS_EX_TOPMOST`/`WS_EX_NOACTIVATE` and tried to keep the
     window on top with `SetWindowPos(hwnd, HWND_TOP, ...)`; live testing showed
     Windows clamps background z-order raises below the **foreground** window, so
     **Round 2 restored `WS_EX_TOPMOST`**: final style is `WS_EX_LAYERED |
     WS_EX_TRANSPARENT | WS_EX_TOPMOST` (no `WS_EX_TOOLWINDOW`, no
     `WS_EX_NOACTIVATE`), shown with `SW_SHOWNOACTIVATE`. `HTTRANSPARENT` was
     measured to swallow clicks across threads on this build, so
     `WS_EX_TRANSPARENT` stays.
   - `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` — verified with a
     real DXGI Desktop Duplication capture (`dxcam`): the box pixel is red
     without the flag and shows the underlying content (no box) with the flag.
   - Random class + title per run kept.
5. **Process hygiene**
   - `start_esp.bat` runs `pythonw` (no console window, no `ConsoleWindowClass`)
     and logs to `esp.log`; only the hidden owner + overlay windows belong to
     the overlay process.
6. **Fresh kernel state**
   - Reboot before mapping so the kernel has no old manually-mapped images and
     no leftover `robkmem*` objects (the old session had 3+ mapped copies from
     earlier experiments and their namespace objects).

## Verification performed

- Driver builds cleanly (`build.bat` → `BUILD_OK`), tag rotated to a GUID.
- `kdmapper.exe --indPages driver\kmem7.sys` → all cleanup lines + `success`,
  image at an `0xFFFFE6...` independent-page allocation, protections as above.
- Client self-test against a live process: `get_base` 0.13 ms, `read_mem` MZ
  header OK, `read_many` OK, `query_region` OK, 292-region walk in 3.1 ms.
- `\BaseNamedObjects` contains exactly `{GUID}` (Section) and `{GUID}e` (Event).
- `locate.py` against the running game (EAC active, pid 14656): found
  `Game.Game` object at `0x163310b4d00`, saved `entry.json` — with zero handles
  on the game process (verified via `NtQuerySystemInformation(64)` handle
  enumeration: pythonw overlay pid holds 0 handles to the game EPROCESS).
- Overlay window (pid 20272): `exstyle = 0x08080020` (layered|transparent|
  noactivate), has owner, `GetWindowDisplayAffinity = 0x11`, full-screen, and
  appears in `EnumWindows` z-order directly above the game's `UnityWndClass`
  window (index 25/overlay, 26/owner, 27/game; the game's own exstyle is 0, i.e.
  not topmost).
- 120 Hz draw loop runs (`draw=119Hz … blts=1`), no errors.

## Operating checklist for use

1. Reboot (clears old mappings/objects).
2. `tools\kdmapper.exe --indPages driver\kmem7.sys` (or `map.bat`) — game closed.
3. Launch ROB RUN through Steam.
4. `python locate.py` (once per game launch).
5. `start_esp.bat` (pythonw; check `esp.log`).

Do not remap while the game is running (EAC blocks kdmapper with `0xc0000022`),
and do not build/rotate the tag without remapping and rebooting.

## Honest residual risk

EAC is a server-correlated system: flags feed a trust score/backend rather than
kicking instantly, so "100% undetected" cannot be guaranteed by construction.
What remains observable in principle after this pass:

- the manually-mapped driver is still *unbacked* code in kernel space (no
  module-list entry); a kernel page-table scan for executable pages outside
  `PsLoadedModuleList` could find it, though it is absent from big-pool
  listings and has no callbacks/threads/driver objects of its own;
- `WDA_EXCLUDEFROMCAPTURE` is a window attribute; a scanner that explicitly
  calls `GetWindowDisplayAffinity` can see it (no public EAC check is known to
  do so);
- the overlay is still a layered, click-through window that overlaps the game
  (it just no longer has the `TOPMOST|TRANSPARENT|LAYERED` triple, an ownerless
  root, or a `TOOLWINDOW` style);
- server-side statistical/cross-session correlation of gameplay effects (ESP
  gives no input signature, so this is the weakest channel).

## Round 2 (live testing follow-up)

Measured facts from the live session after round 1:

- **`WS_EX_TOPMOST` is required for reliability.** Windows clamps a
  background (non-foreground) process's normal z-order changes below the
  **foreground** window. With `TOPMOST` dropped, the overlay sat above the game
  only until the game was activated, then fell behind it (`EnumWindows` order:
  game index 23 < overlay 24) and `SetWindowPos(hwnd, HWND_TOP)` could not bring
  it back. Fixed: extended style is `WS_EX_LAYERED | WS_EX_TRANSPARENT |
  WS_EX_TOPMOST` again (still no `WS_EX_TOOLWINDOW`, no `WS_EX_NOACTIVATE`,
  shown `SW_SHOWNOACTIVATE`; owned popup with hidden random-class owner).
- **Stale-surface black blocks.** The layered window's redirection surface is
  invalidated on occlusion / activation / z-order change; the loop only blitted
  dirty rects and `WM_PAINT` went to `DefWindowProc`, so exposed areas stayed
  black blocks. Fixed: `WM_PAINT` sets `full_blit`; the loop blits the whole back
  buffer (which always holds the complete frame) on demand and at least once per
  second. Verified with a real DXGI capture (capture-exclusion off for the test):
  boxes present, only 83 pure-black pixels in the whole 1920x1080 frame.
- **Child-window attempt rejected.** `SetParent(overlay, game_hwnd)` hides the
  window from `EnumWindows`, but the child is not rendered over Unity's
  flip-model window (DXGI capture showed the game, no box) and
  `SetWindowDisplayAffinity` fails on child windows (error 87). Overlay stays
  top-level.
- **Reader cadence** `READER_SLEEP_S` 0.006 → 0.014 s: ~60–70 Hz snapshots
  (overlay still 120 Hz) → about half the time the mapped kernel routine is
  executing per second.
- **Driver image**: the GUID tag and the `\BaseNamedObjects\` prefix are now
  XOR-0x5A encoded (`gen_tag.py` → `g_tag_enc[]`, decoded in `BuildNames`), so
  the mapped image has no plaintext object name/path in `.rdata`; unused NT
  imports (`PsCreateSystemThread`, `KeDelayExecutionThread`, `ZwClose`) removed.
  Rebuilt and mapped with `--indPages` (tag `{B17C8B6E-1DE9-1D5B-493F-1BA8CBD76532}`).
- **Launcher hygiene**: `start_esp.bat` copies the runtime to
  `%LOCALAPPDATA%\Microsoft\Windows\Caches` (`esp_gdi.py` → `app.py`) and starts
  `pythonw app.py --fov 60 --fps 120` — neutral working directory and command
  line, no console. `pythonw.exe` is Authenticode-valid (Python Software
  Foundation), so the overlay's owning process has a signed pedigree.
- **Ops note**: force-killing the game can leave the EAC kernel service in
  `RUNNING` state; kdmapper then fails with `0xc0000022` even with no game
  process. Run `sc stop EasyAntiCheat_EOS` (service `EasyAntiCheat_EOSSys`)
  before mapping.
- After the round-2 rebuild the kernel still contained the earlier mapping
  (previous tag) alongside the new one until the next reboot: reboot + `map.bat`
  gives the clean single-mapping state.
