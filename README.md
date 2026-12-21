# rob-run-esp

External ESP overlay for **ROB RUN** (Unity IL2CPP, Easy Anti-Cheat active).
Kernel-assisted memory reads, zero injection into the game process, pure-ctypes
GDI overlay running at monitor refresh rate.

![screenshot](docs/screenshot.jpg)

## How it works

```
kdmapper.exe  ──manually maps──►  kmem6.sys  (unsigned, no test-signing needed)
                                     │
                                     │ creates Global\robkmem6 (64 MiB section)
                                     │         Global\robkmem6_evt (event)
                                     │         Global\robkmem6_mtx (mutex)
                                     │
                                     │ system thread: waits on event, serves
                                     │ read / write / base / batch requests
                                     │ with MmCopyVirtualMemory
                                     ▼
python  kmem_client.py  ──►  krw.py (Game: base, modules, regions, scans)
                                 │
                                 ├─ locate.py   finds the live Game object → entry.json
                                 │
                                 └─ reader.py   one scatter read per frame:
                                      │         camera + entity dictionary + transforms
                                      ▼
                                    esp_gdi.py   projects, smooths, extrapolates,
                                                 draws into a memory DC, BitBlts
                                                 only dirty rects to a color-keyed
                                                 layered click-through window
```

- The game process is **never opened for write, never injected, never suspended**.
  The driver copies memory out of the target process; everything else runs in a
  separate Python process.
- One kernel round trip per frame: the reader batches the camera, dictionary
  header, entity array and every cached transform into a single scatter request
  (typically 0.02–0.05 ms). HP / dead state / nicknames refresh on staggered timers.
- Positions are smoothed with a per-entity EMA velocity and a short prediction
  lead, so boxes glide at 120 Hz even though the game ticks at 40–60 Hz.
- The overlay is a `WS_EX_LAYERED | TRANSPARENT | TOPMOST | TOOLWINDOW | NOACTIVATE`
  popup with a `RGB(1,1,1)` color key. It is click-through, never takes focus, and
  only blits the bounding rectangles that actually changed.

## Repository layout

```
rob-run-esp/
├── driver/
│   ├── kmem6.c          kernel helper source (no CRT, no imports beyond ntoskrnl)
│   ├── ntoskrnl6.def    import lib definition for the NT APIs used
│   ├── chkstk.asm       stub __chkstk (the driver never touches large stack frames)
│   └── build.bat        builds kmem6.sys with MSVC Build Tools
├── kmem_client.py       shared-memory client for the driver
├── krw.py               Game wrapper: image base, modules, regions, scans
├── reader.py            batched entity/camera/health/name reader thread
├── esp_gdi.py           GDI overlay + smoothing + projection
├── locate.py            locates the Game object in a fresh game process
├── start_esp.bat        double-click launcher (--fov 60 --fps 120)
├── requirements.txt
└── docs/screenshot.jpg
```

## Requirements

- Windows 10/11 x64
- Python 3.10+ (tested on 3.14), `pip install -r requirements.txt`
- Visual Studio Build Tools (C++ x64 workload) — only to build the driver
- [kdmapper](https://github.com/TheCruZ/kdmapper) (not bundled) — only to map the driver
- ROB RUN installed through Steam

## Quick start

### 1. Build the driver

```bat
cd driver
build.bat
```

Outputs `driver\kmem6.sys`. `build.bat` locates Visual Studio through `vswhere.exe`
and falls back to the default Build Tools path.

### 2. Map the driver — **game must be closed**

EAC blocks kdmapper while the game is running (`0xc0000022`). Exit the game
first, then:

```bat
kdmapper.exe driver\kmem6.sys
```

The driver creates the named section/event/mutex from its system thread and keeps
them alive, so the Python side can attach, exit and re-attach freely. The mapping
persists until Windows reboots.

### 3. Start the game, then locate the Game object

```bat
python locate.py
```

Scans for the `UnityEntry` class, follows `UnityEntry+0x28 → Game → +0xE0 → GameModel
→ +0x10 → BattleModel`, verifies class names, writes `entry.json` for the current
PID. Re-run after every game restart (the `entry.json` PID check fails safe).

### 4. Start the overlay

```bat
start_esp.bat
```

or directly:

```bat
python esp_gdi.py --fov 60 --fps 120
```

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

64 MiB shared section (`Global\robkmem6`), event `Global\robkmem6_evt`, mutex
`Global\robkmem6_mtx`. Requests are serialized by the mutex.

| offset | size | field |
|---|---|---|
| `0x00` | 4 | `seq` (client increments, kernel echoes) |
| `0x04` | 4 | `done` (kernel sets when the request is finished) |
| `0x08` | 4 | `op` — 1 read, 2 write, 3 base, 4 batch |
| `0x0C` | 4 | `pid` |
| `0x10` | 8 | `addr` |
| `0x18` | 8 | `size` |
| `0x1C` | 4 | `count` (batch) |
| `0x20` | 4 | `status` (NTSTATUS) |
| `0x28` | 8 | output bytes / image base |
| `0x30` | 8 | PEB address |
| `0x40` | 4096×16 | batch input records: `u64 addr`, `u32 size`, `i32 status` |
| `0x10040` | — | batch output bytes, packed in request order |

Max 4096 batch records. `kmem_client.py` seeds `seq` from the shared header
inside the mutex, so multiple clients attaching mid-request cannot collide.

## Troubleshooting

| symptom | cause | fix |
|---|---|---|
| `get_base failed st=0` | driver not mapped, or another client raced `seq` | map `kmem6.sys`; re-run (client seeds `seq` inside the mutex) |
| `entry.json pid=… but live pid=…` | game was restarted | run `locate.py` again |
| `ROB RUN is not running` | process name is `ROB RUN.exe` | launch the game through Steam |
| boxes step instead of glide | `--fps` below monitor refresh | match `--fps` to the panel |
| boxes lag behind sprinters | prediction too low | try `--predict 0.04` |
| boxes jitter | smoothing too low | try `--smooth 0.7` |
| kdmapper `0xc0000022` | EAC is loaded | close the game, map, then relaunch |
| overlay eats game FPS | CPU contention (i5-9600K, 6 cores) | keep priority NORMAL, `--fps 120`, don't add spin loops |
| remote HP shows `0/0` or nothing | `PrivateData` is NULL for non-local entities | expected; remotes only expose name, position, alive/dead |

## Notes

- `DwmFlush` only ticks around 31 Hz on some setups and is unusable for pacing;
  the overlay uses `timeBeginPeriod(1)` + `QueryPerformanceCounter` (Python
  `perf_counter`) sleep/spin instead.
- The overlay holds a screen DC for its lifetime and double-buffers in a
  compatible memory DC. Full-screen clears happen only on the first frame and
  when the entity snapshot disappears.
- Target process is located by image name `ROB RUN.exe`. The driver checks the
  client PID against the requested PID through `PsLookupProcessByProcessId`.
- The mapped driver is not signed and not persistent; it lives in pool memory
  until reboot.

## Credits

- [kdmapper](https://github.com/TheCruZ/kdmapper) — manual driver mapping
- The Unity IL2CPP runtime layout referenced above (class name at `klass+0x10`,
  namespace at `klass+0x18`, `String` layout) is standard IL2CPP metadata.

## License

MIT — see [LICENSE](LICENSE).
