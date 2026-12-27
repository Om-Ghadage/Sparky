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
