# rob-run-esp

External ESP overlay for **ROB RUN** (Unity IL2CPP, Easy Anti-Cheat / EOS active).
Kernel-assisted memory reads, zero injection into the game process, zero handles
opened on the game process, pure-ctypes GDI overlay running at monitor refresh
rate, and a hardened overlay window / driver footprint.

![screenshot](docs/screenshot.jpg)

> **2026-12-21 hardening pass:** the previous build got the account blocked
> (`Security Violation`, 1824d). See [docs/ANTICHEAT.md](docs/ANTICHEAT.md) for
> the detection analysis and every countermeasure applied in this version.

## How it works

```
tools/kdmapper.exe --indPages  ──manually maps──►  kmem7.sys  (unsigned, no test-signing needed)
                                     │  MmAllocateIndependentPagesEx (not in SystemBigPoolInformation)
                                     │  per-section protections (RX/R/RW), no RWX page, no PE header
                                     │
                                     │ creates Global\{GUID}    (16 MiB section)
                                     │         Global\{GUID}e  (event)
                                     │ random GUID tag per build, DACL = SYSTEM +
                                     │ Administrators + current user only
                                     │
                                     │ system work item (ExQueueWorkItem, thread
                                     │ starts in ntoskrnl): waits on event, serves
                                     │ read / write / base / batch / region requests
                                     │ with MmCopyVirtualMemory / ZwQueryVirtualMemory
                                     ▼
python  kmem_client.py  ──►  krw.py (Game: base, modules, regions, scans)
                                 │        (no OpenProcess / ReadProcessMemory anywhere)
                                 │
                                 ├─ locate.py   finds the live Game object → entry.json
                                 │
                                 └─ reader.py   one scatter read per frame:
                                      │         camera + entity dictionary + transforms
                                      ▼
                                    esp_gdi.py   projects, smooths, extrapolates,
                                                 draws into a memory DC, BitBlts
                                                 only dirty rects to a color-keyed
                                                 layered window (owned, topmost,
                                                 excluded from screen capture)
```

- The game process is **never opened** (not even for `VirtualQueryEx`: region
  enumeration runs in the driver via `OP_REGION`/`KeStackAttachProcess`), never
  injected, never suspended. The driver copies memory out of the target process;
  everything else runs in a separate Python process (`pythonw`, no console).
- One kernel round trip per frame: the reader batches the camera, dictionary
  header, entity array and every cached transform into a single scatter request
  (typically 0.02–0.05 ms). HP / dead state / nicknames refresh on staggered timers.
- Positions are smoothed with a per-entity EMA velocity and a short prediction
  lead, so boxes glide at 120 Hz even though the game ticks at 40–60 Hz.
- The overlay is an **owned** popup (`WS_EX_LAYERED | WS_EX_TRANSPARENT |
  WS_EX_TOPMOST`, no `WS_EX_TOOLWINDOW`, no `WS_EX_NOACTIVATE`) with random
  class + title per run (hidden owner has a random class too) and is shown with
  `SW_SHOWNOACTIVATE`. `WS_EX_TOPMOST` is needed because Windows clamps a
  background process's normal z-order raises below the **foreground** window.
  The window is marked `WDA_EXCLUDEFROMCAPTURE`, so desktop / DXGI /
  Windows.Graphics.Capture screenshots do not contain the drawn boxes.
- The window surface is repainted from the back buffer on `WM_PAINT` and at
  least once per second (normal frames only blit dirty rects), so occlusion or
  z-order changes never leave stale black pixel blocks on screen.

## Detection surface & countermeasures

| Surface | Old build | This build |
|---|---|---|
| Game process handle (`OpenProcess(0x410)` for `VirtualQueryEx` + PEB modules) | EAC `ObRegisterCallbacks` logs opener PID, `ENUM_HANDLES` sees a `VM_READ|QUERY` handle from python | never opens the game: image base / PEB via driver `OP_BASE`, regions via `OP_REGION` (attached `ZwQueryVirtualMemory`) |
| kdmapper image allocation | `ExAllocatePoolWithTag(..., 'BwtE')` big-pool entry, RWX | `--indPages` (`MmAllocateIndependentPagesEx`, absent from `SystemBigPoolInformation`), `.text` RX, `.rdata`/`.pdata`/INIT R, `.data` RW — no RWX page |
| Driver image strings / imports | plaintext `\BaseNamedObjects\` + hex tag in `.rdata`, unused imports | `\BaseNamedObjects\` and the GUID tag are XOR-encoded (decoded in `BuildNames`), unused NT imports removed |
| kdmapper loader traces | iqvw64e service + `PiDDBCacheTable` / `MmUnloadedDrivers` / `g_KernelHashBucketList` | kdmapper clears all three (verified on this build) and removes the random temp service/file |
| Object names | `robkmem6*` / 16-hex tag | GUID-shaped random tag per build, DACL SYSTEM+Admins+user only |
| Namespace objects | section + event + client-named mutex | section + event only (no named mutex) |
| Overlay window | full-screen, ownerless, `LAYERED|TRANSPARENT|TOOLWINDOW|TOPMOST|NOACTIVATE`, `Static` owner style | owned (hidden random-class owner), random class/title, `LAYERED|TRANSPARENT|TOPMOST` only, shown `SW_SHOWNOACTIVATE`, `WM_PAINT` repaint (no stale black blocks) |
| Screenshots (EAC capture worker → server ML) | boxes visible in desktop capture | `WDA_EXCLUDEFROMCAPTURE`: invisible to DXGI OutputDuplication / WGC |
| Python console / command line | `python.exe esp_gdi.py` from the repo, visible console | `pythonw app.py` from `%LOCALAPPDATA%\Microsoft\Windows\Caches` (neutral path & name), no console |
| Kernel read cadence | reader loop ~125 Hz | ~60–70 Hz snapshots (overlay still 120 Hz) — half the time executing mapped kernel code |

Full write-up: [docs/ANTICHEAT.md](docs/ANTICHEAT.md).

## Repository layout

```
rob-run-esp/
├── driver/
│   ├── kmem7.c          kernel helper source (no CRT, no imports beyond ntoskrnl)
│   ├── ntoskrnl7.def    import lib definition for the NT APIs used
│   ├── chkstk.asm       stub __chkstk (the driver never touches large stack frames)
│   ├── patch_pe.py      post-link: makes the INIT import section read-only (no RWX)
│   ├── kmem_tag.h       generated per-build object tag + DACL (do not edit)
│   └── build.bat        rotates the tag, builds kmem7.sys with MSVC Build Tools
├── tools/
│   ├── kdmapper.exe     mapper build (TheCruZ/kdmapper, MIT — use --indPages)
│   └── kdmapper.LICENSE kdmapper license text
├── map.bat              maps driver/kmem7.sys with kdmapper --indPages (game must be closed)
├── gen_tag.py           generates the random GUID tag + restricted DACL for both sides
├── kmem_tag.py          generated tag read by kmem_client.py (do not edit)
├── kmem_client.py       shared-memory client for the driver (no named objects, no mutex)
├── krw.py               Game wrapper: image base, modules, regions (OP_REGION), scans
├── reader.py            batched entity/camera/health/name reader thread
├── esp_gdi.py           GDI overlay + smoothing + projection (hardened window)
├── locate.py            locates the Game object in a fresh game process
├── start_esp.bat        double-click launcher (pythonw, --fov 60 --fps 120)
├── requirements.txt
└── docs/
    ├── screenshot.jpg
    └── ANTICHEAT.md     ban analysis + detection surface + countermeasures
```

## Requirements

- Windows 10 22H2 / Windows 11 x64 (tested on Windows 10 19045)
- Python 3.10+ (tested on 3.14), `pip install -r requirements.txt`
- Visual Studio Build Tools (C++ x64 workload) — only to build the driver
- [kdmapper](https://github.com/TheCruZ/kdmapper) (a build is bundled in `tools/`)
- ROB RUN installed through Steam

## Quick start

### 0. Reboot first (important)

Old manually-mapped drivers and their named objects live until Windows reboots.
If you have mapped earlier builds in this Windows session, **reboot** before
mapping so the kernel contains only the current driver and no stale objects.

### 1. Build the driver (and rotate the object tag)

```bat
cd driver
build.bat
```

`build.bat` runs `gen_tag.py` (new GUID tag + DACL for your user), compiles
`driver\kmem7.sys`, then `patch_pe.py` clears EXECUTE|WRITE from the `INIT`
import section so kdmapper maps it PAGE_READONLY (no RWX page in kernel), and
writes the matching `kmem_tag.py` for the Python client.
**Rebuild the driver and keep the generated `kmem_tag.py` together** — a client
with a stale tag cannot open the driver's objects.

### 2. Map the driver — **game must be closed**

EAC blocks kdmapper while the game is running (`0xc0000022`). Exit the game
first, then either double-click `map.bat` or run:

```bat
tools\kdmapper.exe --indPages driver\kmem7.sys
```

Always use `--indPages`: the image is then allocated with
`MmAllocateIndependentPagesEx` (not tracked by `SystemBigPoolInformation`) and
each section gets its own protection. Expected output includes
`PiDDBCacheTable Cleaned`, `g_KernelHashBucketList Cleaned`,
`MmUnloadedDrivers Cleaned`, `INIT ... Prot: READONLY`, `success`.

The driver queues a work item on the system worker thread at entry, creates the
named section/event from there and keeps them alive, so the Python side can
attach, exit and re-attach freely. The mapping persists until Windows reboots.
Rotating the tag and mapping a second copy **does not remove the previous
mapping** — reboot to clear old objects before remapping if you are rotating.

### 3. Start the game, then locate the Game object

```bat
python locate.py
```

Scans for the `UnityEntry` class via the driver (no process handle, no
`OpenProcess`), follows `UnityEntry+0x28 → Game → +0xE0 → GameModel → +0x10 →
BattleModel`, verifies class names, writes `entry.json` for the current PID.
Re-run after every game restart (the `entry.json` PID check fails safe).

### 4. Start the overlay

```bat
start_esp.bat
```

Copies the runtime files into `%LOCALAPPDATA%\Microsoft\Windows\Caches`
(`esp_gdi.py` → `app.py`, plus `entry.json`) and starts
`pythonw app.py --fov 60 --fps 120` from there in the background (no console
window, neutral command line) and writes stats to `esp.log`. Or directly:

```bat
python esp_gdi.py --fov 60 --fps 120
```

Set `ESP_NO_AFFINITY=1` in the environment to skip
`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` (only for debugging with
screen-capture tools).

### Options

| flag | default | meaning |
|---|---|---|
| `--fov` | `60` | vertical FOV in degrees used for projection (game default is 60) |
| `--fps` | `120` | overlay tick rate; match the monitor refresh |
| `--predict` | `0.03` | extrapolation lead in seconds |
| `--smooth` | `0.55` | per-frame EMA factor toward the predicted position (0..1) |
| `--entry` | `entry.json` | path to the located entry file |
| `--quiet` | off | suppress the once-per-2s stats line |

Stats line format:

```
draw=119Hz reader=125Hz ents=17 snap_ms=0.02 draw_ms=1.34 blt_ms=0.66 blts=2 px=206k err=None
```

## Memory layout

Chain used by `locate.py` and `reader.py`:

| step | offset | notes |
|---|---|---|
| `UnityEntry` klass | — | found via the `"UnityEntry\0"` string and class name/namespace |
| `UnityEntry + 0x28` | → `Game` | class `Game.Game` |
| `Game + 0xE0` | → `GameModel` | |
| `GameModel + 0x10` | → `BattleModel` | |
| `BattleModel + 0x90` | → `BattleEntitiesModel` | |
| `BattleModel + 0x358` | → `BattleCameraModel` | |
| `BattleEntitiesModel + 0x50` | → `Dictionary` | |
| `Dictionary + 0x18` / `+0x20` | entries array / count | stride `0x18`, key int `+0x8`, value ptr `+0x10`, data at `entries+0x20` |

Per-entity (`PlayerEntityModel`):

| field | path |
|---|---|
| `ServerModel` | `+0x20` |
| `BattleCharacterEntityModel` | `ServerModel + 0x28` |
| `BattleCharacterModel` | `+0x10` |
| transform | `+0x58` → position at `+0x10/+0x14/+0x18` |
| nickname | `+0x1C0` → `+0x10` → `+0x18` → String (len `+0x10`, UTF-16 chars `+0x14`) |
| local player HP | `ServerModel + 0x10` → `+0x1B0` → `+0x10` IntData, value `+0x18`, max `+0x20` |
| alive/dead | `RigidBodyEnabled` at `+0x1F0` |

Camera: 0x58-byte read from `cam + 0x10` — position `+0x00`, forward `+0x2C`,
right `+0x38`, up `+0x44`.

Offsets are for the current Steam build. A game update shifts them; the locate
scan and the class-name checks are the anchor points for re-deriving them.

## Driver protocol

16 MiB shared section (`Global\{GUID}`), event `Global\{GUID}e`, named with the
per-build GUID tag from `kmem_tag.h` / `kmem_tag.py`. Requests are serialized by
the section protocol itself: `seq` is the request id, the kernel writes `done = seq`
when finished. No mutex object exists in the namespace.

| offset | size | field |
|---|---|---|
| `0x00` | 4 | `seq` (client increments, kernel echoes) |
| `0x04` | 4 | `done` (kernel sets when the request is finished) |
| `0x08` | 4 | `op` — 1 read, 2 write, 3 base, 4 batch, 5 region query |
| `0x0C` | 4 | `pid` |
| `0x10` | 8 | `addr` |
| `0x18` | 8 | `size` |
| `0x1C` | 4 | `count` (batch) |
| `0x20` | 4 | `status` (NTSTATUS) |
| `0x28` | 8 | output bytes / image base |
| `0x30` | 8 | PEB address |
| `0x40` | 4096×16 | batch input records: `u64 addr`, `u32 size`, `i32 status` |
| `0x10040` | — | batch output bytes, packed in request order |

`OP_REGION` writes a 48-byte `MEMORY_BASIC_INFORMATION` for `addr` into `0x40`;
the driver resolves it with `KeStackAttachProcess` + `ZwQueryVirtualMemory(-1,
addr, MemoryBasicInformation)` on the kernel stack, so the client never needs a
process handle for `VirtualQueryEx`.

Max 4096 batch records. `kmem_client.py` seeds `seq` from the shared header
under a process-local lock, so a later client process continues cleanly.
Addresses are validated in the kernel (`>= 0x10000`, `< 0x7FFFFFFF0000`, no
wrap); `MmCopyVirtualMemory` is called with `PreviousMode = UserMode` so a bad
address returns a status instead of bugchecking.

## Troubleshooting

| symptom | cause | fix |
|---|---|---|
| `get_base failed st=0` | driver not mapped, or client tag does not match the mapped driver | map the `kmem7.sys` built alongside the current `kmem_tag.py`; reboot and remap after rotating |
| old `robkmem6*` objects still in `\BaseNamedObjects` | an older mapping persists until reboot | reboot, then map the current `kmem7.sys` |
| `entry.json pid=… but live pid=…` | game was restarted | run `locate.py` again |
| `ROB RUN is not running` | process name is `ROB RUN.exe` | launch the game through Steam |
| boxes not visible | an old non-topmost overlay build fell behind the foreground game (Windows clamps background raises) | this build is `WS_EX_TOPMOST` again; make sure the game is not in *exclusive* fullscreen (use borderless) |
| black pixel blocks after alt-tab / occlusion | stale layered-window surface | fixed: `WM_PAINT` + 1 s full re-blit from the back buffer |
| boxes step instead of glide | `--fps` below monitor refresh | match `--fps` to the panel |
| boxes lag behind sprinters | prediction too low | try `--predict 0.04` |
| boxes jitter | smoothing too low | try `--smooth 0.7` |
| kdmapper `0xc0000022` | EAC is loaded | close the game, map, then relaunch |
| overlay eats game FPS | CPU contention | keep priority NORMAL, `--fps 120`, don't add spin loops |
| remote HP shows `0/0` or nothing | `PrivateData` is NULL for non-local entities | expected; remotes only expose name, position, alive/dead |

## Notes

- `DwmFlush` only ticks around 31 Hz on some setups and is unusable for pacing;
  the overlay uses `timeBeginPeriod(1)` + `QueryPerformanceCounter` (Python
  `perf_counter`) sleep/spin instead.
- The overlay holds a screen DC for its lifetime and double-buffers in a
  compatible memory DC. Full-screen clears happen only on the first frame and
  when the entity snapshot disappears.
- Target process is located by image name `ROB RUN.exe` (Toolhelp snapshot).
  The driver checks the client PID against the requested PID through
  `PsLookupProcessByProcessId`.
- The mapped driver is not signed and not persistent; it lives in independent
  pages until reboot. Rotating the tag and remapping does not unload the old
  image — reboot between tag rotations.
- Hardening summary (kmem7 + client): GUID object names per build (XOR-encoded
  in the driver image), DACL limited to SYSTEM + Administrators + current user,
  no mutex object in the namespace, request loop on a system worker item
  (`ExQueueWorkItem`) so the thread starts in `ntoskrnl`, 16 MiB section,
  bounded address validation, driver-side region query (no `OpenProcess`),
  mapped with `--indPages` (no big-pool entry, no RWX page, no PE header,
  unused imports trimmed), overlay owned + `WDA_EXCLUDEFROMCAPTURE` with random
  class/title for both windows, neutral `pythonw app.py` launch, ~60–70 Hz
  kernel read cadence.
- Hint: do not run two clients (e.g. `locate.py`) while the overlay is running;
  serialise requests with the overlay closed if you can, or expect a one-request
  race window.

## Credits

- [kdmapper](https://github.com/TheCruZ/kdmapper) — manual driver mapping
- The Unity IL2CPP runtime layout referenced above (class name at `klass+0x10`,
  namespace at `klass+0x18`, `String` layout) is standard IL2CPP metadata.

## License

MIT — see [LICENSE](LICENSE)
