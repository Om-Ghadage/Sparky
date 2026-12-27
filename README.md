# Sparky — 360° Rocket Robot Desktop Cleaner

**Sparky** is a PyQt6 desktop companion and safe cleanup utility for Windows. Instead of burying maintenance tools inside a settings menu, it puts an animated robot mascot on your screen that periodically scouts safe user directories in the background, flags old temporary files, duplicate files, and empty files/folders, and lets you review and send selected items to the Recycle Bin.

---

## What Sparky Does

* **Animated Desktop Mascot (`DesktopRobot`):** Renders a frameless, always-on-top, transparent PyQt6 widget with walking, takeoff, 360° rocket flight, laser aiming/bolts, combat combos, ground-punch shockwaves, drag-and-throw physics, and automatic return-to-screen behavior.
* **Invisible Background Scouting:** Fades out before scanning so it does not clutter your desktop while inspecting files, then returns with a `!` notification badge when items are found.
* **Safe Junk, Duplicate & Empty Detection (`scanner.py`):**
  * **Temporary / Junk Files (`TEMP`):** Files matching `.tmp`, `.log`, `.bak`, `.old`, `.cache`, or `.dmp` that are older than 7 days.
  * **Duplicate Files (`DUP`):** Non-empty files with identical byte sizes and matching SHA-256 hashes (the oldest file by modification time is kept as the original; later copies are flagged).
  * **Empty Files & Folders (`EMP`):** 0-byte files and subdirectories whose recursive size is `0` bytes.
  * **Optional Size Thresholds (`small`, `small_folders`):** `scan_files()` supports `max_size_bytes` and `include_small_folders` for below-threshold checks (no hardcoded upper-size cap on duplicates).
* **Review Dialog (`PermissionDialog`):**
  * Displays every finding with a clear tag (`[TEMP]`, `[DUP]`, `[EMP]`), formatted size, and path (plus the original path for duplicates).
  * Includes live search filtering, **Select All** synchronization, and per-item checkboxes.
  * Sends only checked items to the Recycle Bin via `send2trash` (never permanent deletion from code).
* **System Tray & Quick Controls:** Tray menu for behaviors, manual scouting, opening **Bot's Catch**, pausing/resuming auto-hunt, or quitting—plus on-canvas `S` (scan) and `■` (stop permanently) buttons revealed when clicking the robot.

---

## What Makes Sparky Different?

Most PC cleanup utilities are bloated, aggressive, or buried inside complex dashboards filled with upsell popups. Sparky takes the opposite approach:

| Feature | Traditional PC Cleaners | Sparky |
|---|---|---|
| **User Experience** | Static tables, dashboard fatigue, annoying popups | Interactive desktop robot mascot that alerts you with a simple red **`!`** badge |
| **Deletion Safety** | Often permanently deletes files (`Shift+Delete` style) | **100% Recycle Bin only** (`send2trash`) — restore anything anytime |
| **Duplicate Detection** | Frequently compares filenames or rough sizes | Uses **SHA-256 content hashing** so renamed duplicates are still caught accurately |
| **Cloud Safety** | May ignore or misread redirected folders | Built-in **OneDrive path resolution** (`Desktop`, `Documents`, `Downloads`) |
| **Privacy & Bloat** | Background telemetry, ads, or account sign-ups | **100% offline, local-only, zero ads, and open source (MIT License)** |

---

## Problems Sparky Solves That Existing Tools Often Miss

1. **Fear of Accidental Deletion:** Many people avoid junk cleaners because they don't trust a script not to wipe an important project file. Sparky always shows a transparent **Bot's Catch** checklist with exact file tags and sends approved items strictly to the Windows Recycle Bin.
2. **Hidden Empty Clutter (`[EMP]`):** Standard cleaners mostly chase browser caches and skip empty 0-byte files and leftover empty folders that clutter `Downloads`, `Desktop`, and `Documents`. Sparky explicitly flags and filters these with the **`[EMP]`** tag.
3. **Renamed Duplicates (`[DUP]`):** Files downloaded twice often get renamed (`report (1).pdf`, `report-final.pdf`). Sparky hashes file contents using SHA-256 to catch exact duplicates regardless of filename—and shows which original file each duplicate matches.
4. **Silent Clutter Build-up:** Instead of forcing you to remember to open a heavy utility once a month, Sparky lives quietly on your desktop and gently flags clutter as it builds up.

---

## How Sparky Saves You Time & Cost

### Time Saved
- **No manual hunting:** Automatically scans `Downloads`, `Desktop`, `Documents` (including OneDrive paths), and `%TEMP%` in one click via **Scout Now** (`S` button) or automatic background checks.
- **Instant filtering:** Search, review, and bulk-select (`Select All`) inside the **Bot's Catch** window in seconds instead of digging through nested folders manually.
- **Zero setup for users:** Distributed as a standalone Windows `.exe`—just extract and run, no Python installation or complex configuration wizard required.

### Cost Saved
- **Free & open source:** No monthly subscriptions, no "Pro version required to actually delete files" paywalls, and no paid antivirus bundles.
- **Zero cloud or server bills:** Everything runs locally on your PC's CPU and disk—no external APIs or paid storage tiers.
- **Extends existing storage:** Reclaiming space wasted by forgotten `%TEMP%` files (older than 7 days), exact duplicates, and empty junk helps delay the need to buy extra SSD space or upgraded cloud storage.

---

## Features

- **Animated Robot Mascot:** Sparky walks, flies with rocket boosters, tracks your cursor, reacts to drags/throws, and notifies you with a red **`!`** badge when junk is found.
- **Safe Scanning:** Scans your user directories (`Downloads`, `Desktop`, `Documents`, including OneDrive-redirected paths) and `%TEMP%`.
- **Smart Tagging:**
  - **`[TEMP]`** — Temporary files older than 7 days.
  - **`[DUP]`** — Duplicate files detected using SHA-256 content hashing (shows which original file it matches).
  - **`[EMP]`** — Empty (0-byte) files and empty folders.
- **Review Before Cleanup:** Opens a checklist dialog with search, **Select All**, and per-item checkboxes so you always stay in control.
- **Recycle Bin Only:** Uses `send2trash` so deleted items can be restored from the Windows Recycle Bin anytime.
- **100% Local & Private:** No internet connection, no telemetry, and no cloud uploads.

---

## How It Works

### 1. Safe Scan Roots & Exclusions

`scanner.get_safe_roots()` resolves and deduplicates existing folders from:

* `Path.home()` → `Downloads`, `Desktop`, `Documents`
* OneDrive environment variables (`OneDriveConsumer`, `OneDriveCommercial`, `OneDrive`) → `Downloads`, `Desktop`, `Documents` (when present)
* `%TEMP%`

During traversal (`os.walk`), `BLOCKED_NAMES` prunes sensitive or high-churn directories: `windows`, `system32`, `program files`, `program files (x86)`, `appdata`, `.git`, `node_modules`, `__pycache__`.

### 2. Scan Pipeline

1. **Trigger:** Fires after `INITIAL_HUNT_DELAY_MS` (10 s), every `AUTO_HUNT_INTERVAL_MS` (2 min), from the tray **Scout Now (Invisible)** action, or via the `S` button.
2. **Fade & Thread:** `DesktopRobot.start_invisible_scan()` animates opacity to `0.0`, hides the widget, and runs `scanner.scan_files()` on a daemon thread.
3. **Signal Bridge:** Results are emitted via `SignalBridge.scan_complete` back to the Qt main thread.
4. **Merge & Notify:** `merge_results()` deduplicates findings across runs into `self.last_results` (tracking `temp`, `duplicates`, and `empty`), sets `status_bubble = True`, and shows a tray notification.
5. **Review & Recycle Bin:** Clicking `!` (or **Show Catch**) opens `PermissionDialog`. After `move_to_trash()`, `remove_paths_from_results()` trims only the paths that succeeded (ignoring any locked/in-use errors).

### 3. Animation & Physics Loop

`QTimer` drives `DesktopRobot.step()` at `TICK_MS` (16 ms), updating:

* Gaze and 360° laser aim relative to the cursor
* Pose keyframe interpolation (`REST_POSE`, `ATTACKS`, `PUNCH_FRAMES`)
* Flight steering, gravity, bounce physics when thrown, and debris/shockwave FX

---

## Project Structure

```text
Sparky/
├── main.py              # PermissionDialog, DesktopRobot, tray UI, animation & scan glue
├── scanner.py           # Root discovery, hashing, temp/dup/empty scanning, send2trash wrapper
├── sprite_loader.py     # Optional OwlSpriteSheet / layered part loader (referenced by main.py)
└── README.md
```

---

## Installation & Running

### Prerequisites

* Python 3.10+ (uses `X | Y` type annotations)
* Windows (Recycle Bin integration via `send2trash`)

### Install Dependencies

```bash
pip install PyQt6 send2trash
```

### Run Sparky

```bash
python main.py
```

---

## Controls & Interactions

| Action | How to Trigger |
| --- | --- |
| Drag / Toss robot | Left-click and drag anywhere on the robot; release quickly to throw |
| Reveal `S` and `■` buttons | Click (without dragging) the robot (auto-hides after 5 s) |
| Scout now | Click `S` or choose **Scout Now (Invisible)** in the tray menu |
| Review & clean catch | Click the red `!` badge or choose **Show Catch** in the tray menu |
| Stop permanently | Click `■` or choose **Stop Permanently** in the tray menu |
| Quit app | Right-click the robot or choose **Quit** in the tray menu |

---

## Limitations & Safety Notes

* **Browser & App Caches:** Because `appdata` is in `BLOCKED_NAMES`, most browser caches and app-data leftovers are intentionally skipped. Only items inside the safe roots and `%TEMP%` are scanned.
* **Unpassed Threshold Args:** `start_invisible_scan()` currently calls `scanner.scan_files()` with default arguments, so `small` and `small_folders` are not populated unless you pass `max_size_bytes` and `include_small_folders=True`.
* **Always Review Before Cleaning:** Double-check `[DUP]` originals and `[EMP]` folders before clicking **Send Selected to Recycle Bin**, especially for folders used by scripts or tools.

## License

Sparky is released under the **MIT License**. See the [LICENSE](LICENSE) file for the full text.

Bundled third-party dependencies (such as PyQt6 and `send2trash`) are governed by their own respective licenses.
