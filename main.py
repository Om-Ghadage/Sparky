import ctypes
import math
import random
import sys
import threading
import time
from pathlib import Path

from PyQt6.QtCore import (
    QEasingCurve,
    QElapsedTimer,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QCursor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygon,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

import scanner
from sprite_loader import OwlSpriteSheet

INITIAL_HUNT_DELAY_MS = 10_000
AUTO_HUNT_INTERVAL_MS = 2 * 60 * 1000
IGNORED_REPROMPT_DELAY_MS = 60_000

# Triple-click summon tuning
TRIPLE_CLICK_WINDOW_SEC = 0.50
TRIPLE_CLICK_RADIUS_PX = 40
POLL_SLEEP_SEC = 0.015  # 15 ms — ultra-low CPU, zero hook lag

# Motion tuning (pixels and seconds)
TICK_MS = 16
FEET_OFFSET = 250  # distance from window top to the floor line
WALK_STRIDE = 26.0
WALK_PERIOD = 0.85
WALK_DUTY = 0.6  # fraction of the cycle each foot stays planted
FLY_MAX_SPEED = 330.0
FLY_ACCEL = 620.0
GRAVITY = 900.0
THROW_MAX_SPEED = 1450.0
THROW_BOUNCE = 0.58
THROW_AIR_DRAG = 0.35
THROW_FLOOR_FRICTION = 0.82
RETURN_MARGIN_X = 70.0
RETURN_MARGIN_TOP = 60.0

FLIGHT_STATES = ("fly", "laser_fly")
AIR_STATES = ("fly", "laser_fly", "land", "thrown", "return_flight")
# Extra motion states reuse the closest existing sprite-sheet animation
SHEET_STATE = {
    "takeoff": "fly",
    "land": "fly",
    "punch": "fight",
    "thrown": "fly",
    "return_flight": "fly",
}


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class GlobalTripleClickListener(threading.Thread):
    """Lightweight Windows global triple-left-click detector (no extra dependencies)."""

    VK_LBUTTON = 0x01

    def __init__(self, on_triple_click):
        super().__init__(daemon=True)
        self._callback = on_triple_click
        self._stop_event = threading.Event()
        self._user32 = getattr(getattr(ctypes, "windll", None), "user32", None)

    def stop(self):
        self._stop_event.set()

    def _cursor_pos(self) -> tuple[int, int]:
        pt = _POINT()
        self._user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def run(self):
        if self._user32 is None:
            return

        was_down = False
        click_times: list[float] = []
        last_pos: tuple[int, int] | None = None

        while not self._stop_event.is_set():
            is_down = bool(self._user32.GetAsyncKeyState(self.VK_LBUTTON) & 0x8000)
            if is_down and not was_down:
                now = time.monotonic()
                pos = self._cursor_pos()

                # Reset sequence if moved too far or too slow
                if last_pos is not None:
                    if math.hypot(pos[0] - last_pos[0], pos[1] - last_pos[1]) > TRIPLE_CLICK_RADIUS_PX:
                        click_times.clear()

                click_times = [t for t in click_times if (now - t) <= TRIPLE_CLICK_WINDOW_SEC]
                click_times.append(now)
                last_pos = pos

                if len(click_times) >= 3:
                    click_times.clear()
                    self._callback(pos[0], pos[1])

            was_down = is_down
            self._stop_event.wait(POLL_SLEEP_SEC)


def format_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def merge_results(existing: dict | None, incoming: dict) -> dict:
    merged_temp: dict[str, int] = {}
    merged_dups: dict[str, tuple[int, str]] = {}
    merged_empty: dict[str, int] = {}

    for src in (existing or {}, incoming or {}):
        for path, size in src.get("temp", []):
            merged_temp[path] = size
        for path, size, orig in src.get("duplicates", []):
            merged_dups[path] = (size, orig)
        for path, size in src.get("empty", []):
            merged_empty[path] = size

    return {
        "temp": [(p, s) for p, s in merged_temp.items()],
        "duplicates": [(p, s, o) for p, (s, o) in merged_dups.items()],
        "empty": [(p, s) for p, s in merged_empty.items()],
    }


def count_results(results: dict | None) -> int:
    if not results:
        return 0
    return (
        len(results.get("temp", []))
        + len(results.get("duplicates", []))
        + len(results.get("empty", []))
    )


def remove_paths_from_results(results: dict | None, removed_paths: set[str]) -> dict | None:
    if not results or not removed_paths:
        return results

    remaining_temp = [(p, s) for p, s in results.get("temp", []) if p not in removed_paths]
    remaining_dups = [
        (p, s, o) for p, s, o in results.get("duplicates", []) if p not in removed_paths
    ]
    remaining_empty = [(p, s) for p, s in results.get("empty", []) if p not in removed_paths]
    if not remaining_temp and not remaining_dups and not remaining_empty:
        return None
    return {
        "temp": remaining_temp,
        "duplicates": remaining_dups,
        "empty": remaining_empty,
    }


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def smooth(u: float) -> float:
    u = clamp(u, 0.0, 1.0)
    return u * u * (3.0 - 2.0 * u)


# Body pose. lx/ly, rx/ry are foot offsets; la/ra arm angles (negative = forward);
# le/re arm extension; ls/rs shoulder shift.
REST_POSE = {
    "dx": 0.0, "dy": 0.0, "rot": 0.0, "sx": 1.0, "sy": 1.0, "head": 0.0,
    "lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0,
    "la": 14.0, "ra": -14.0, "le": 0.0, "re": 0.0, "ls": 0.0, "rs": 0.0,
}


def make_pose(**changes) -> dict:
    pose = dict(REST_POSE)
    pose.update(changes)
    return pose


def keyframe(frames: list, t: float) -> dict:
    """Smoothly interpolate between (time, pose) keyframes."""
    if t <= frames[0][0]:
        return dict(frames[0][1])
    for (t0, a), (t1, b) in zip(frames, frames[1:]):
        if t <= t1:
            u = smooth((t - t0) / (t1 - t0))
            return {k: a[k] + (b[k] - a[k]) * u for k in a}
    return dict(frames[-1][1])


# Fighting stance and attacks. "right" is the lead (front) side.
GUARD = make_pose(dy=5, rot=4, lx=-9, rx=10, la=-102, ra=-128, ls=8)

# name: (duration, impact time, keyframes, impact point relative to body)
ATTACKS = {
    "jab": (0.38, 0.14, [
        (0.00, GUARD),
        (0.07, dict(GUARD, dx=-3, ra=-118, re=-5)),
        (0.14, dict(GUARD, dx=10, rot=9, ra=-92, re=22, rs=6, rx=16)),
        (0.22, dict(GUARD, dx=9, rot=8, ra=-92, re=18, rs=5, rx=16)),
        (0.38, GUARD),
    ], (82, 2)),
    "cross": (0.52, 0.22, [
        (0.00, GUARD),
        (0.12, dict(GUARD, dx=-7, rot=-4, la=-70, le=-6, ls=0)),
        (0.22, dict(GUARD, dx=16, rot=15, la=-91, le=28, ls=24, ra=-120,
                    rs=-10, rx=18, ly=-4)),
        (0.32, dict(GUARD, dx=15, rot=14, la=-91, le=25, ls=23, ra=-120,
                    rs=-10, rx=18, ly=-4)),
        (0.52, GUARD),
    ], (78, 2)),
    "uppercut": (0.62, 0.30, [
        (0.00, GUARD),
        (0.18, dict(GUARD, dy=17, rot=14, ra=-15, re=4, lx=-16, rx=16)),
        (0.30, dict(GUARD, dy=-10, rot=-6, dx=10, ra=-150, re=18, rs=6, ly=-3)),
        (0.42, dict(GUARD, dy=-8, rot=-7, dx=9, ra=-160, re=16, rs=5)),
        (0.62, GUARD),
    ], (60, -36)),
    "kick": (0.72, 0.34, [
        (0.00, GUARD),
        (0.18, dict(GUARD, dy=-2, rot=-6, rx=12, ry=-24, la=-70, ra=-60)),
        (0.34, dict(GUARD, dx=4, rot=-18, rx=42, ry=-27, lx=-10, la=-45, ra=30)),
        (0.44, dict(GUARD, dx=3, rot=-16, rx=40, ry=-26, lx=-10, la=-45, ra=28)),
        (0.58, dict(GUARD, rot=-5, rx=14, ry=-18)),
        (0.72, GUARD),
    ], (72, 26)),
}
COMBOS = (
    ("jab", "jab", "cross"),
    ("jab", "cross", "uppercut"),
    ("jab", "cross", "kick"),
    ("kick", "cross", "uppercut"),
)

# Ground punch: crouch, leap, slam, hold, stand up
PUNCH_IMPACT = 0.86
PUNCH_DURATION = 2.3
PUNCH_FRAMES = [
    (0.00, make_pose()),
    (0.24, make_pose(dy=15, sy=0.93, sx=1.05, rot=8, lx=-10, rx=10, la=42, ra=28)),
    (0.52, make_pose(dy=-46, sy=1.05, sx=0.96, rot=-6, ly=-32, ry=-42,
                     lx=-8, rx=10, la=60, ra=-160, re=8)),
    (0.70, make_pose(dy=-52, rot=-12, ly=-38, ry=-46, lx=-12, rx=8,
                     la=72, ra=-195, re=10)),
    (PUNCH_IMPACT, make_pose(dy=19, sy=0.88, sx=1.10, rot=20, lx=-24, rx=20,
                             la=78, ra=-14, re=10, rs=8, head=6)),
    (1.55, make_pose(dy=17, sy=0.91, sx=1.07, rot=18, lx=-24, rx=20,
                     la=70, ra=-12, re=10, rs=8, head=5)),
    (1.90, make_pose(dy=6, rot=5, lx=-8, rx=8, la=25, ra=-25, head=-2)),
    (PUNCH_DURATION, make_pose()),
]


class SignalBridge(QObject):
    scan_complete = pyqtSignal(dict)
    summon_requested = pyqtSignal(int, int)


class PermissionDialog(QDialog):
    def __init__(self, results: dict, ignored_cycles: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("PurrClean — Bot's Catch")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.resize(620, 440)
        self._syncing_selection = False
        self.removed_paths: list[str] = []

        layout = QVBoxLayout(self)
        items = []

        for path, size in results.get("temp", []):
            items.append(("TEMP", path, size, ""))
        for path, size, orig in results.get("duplicates", []):
            items.append(("DUP", path, size, f" (same as {orig})"))
        for path, size in results.get("empty", []):
            items.append(("EMP", path, size, ""))

        total_bytes = sum(x[2] for x in items)
        nudge = (
            f" <i>(Ignored {ignored_cycles} time(s) — I kept scouting anyway.)</i>"
            if ignored_cycles > 0
            else ""
        )
        header = QLabel(
            f"<b>*rocket-docks with loot*</b> Found <b>{len(items)}</b> items "
            f"({format_size(total_bytes)}).{nudge}<br>"
            "Uncheck anything you want to keep, then click <b>Send to Recycle Bin</b>."
        )
        header.setWordWrap(True)
        layout.addWidget(header)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search file or folder name...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._filter_items)
        layout.addWidget(self.search_input)

        self.select_all_cb = QCheckBox("Select All")
        self.select_all_cb.setTristate(False)
        self.select_all_cb.clicked.connect(self._toggle_select_all)
        layout.addWidget(self.select_all_cb)

        self.list_widget = QListWidget()
        for kind, path, size, note in items:
            item = QListWidgetItem(f"[{kind}] {format_size(size)} — {path}{note}")
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.list_widget.addItem(item)
        self.list_widget.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.list_widget)

        btn_row = QHBoxLayout()
        keep_btn = QPushButton("Ignore / Keep Scouting")
        self.clean_btn = QPushButton("Send Selected to Recycle Bin")
        self.clean_btn.setStyleSheet(
            "background-color: #2ecc71; color: white; font-weight: bold; padding: 6px 12px;"
        )

        keep_btn.clicked.connect(self.reject)
        self.clean_btn.clicked.connect(self.clean_selected)
        btn_row.addStretch()
        btn_row.addWidget(keep_btn)
        btn_row.addWidget(self.clean_btn)
        layout.addLayout(btn_row)
        self._sync_selection_state()

    def _filter_items(self, query: str):
        needle = query.strip().lower()
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            path = str(item.data(Qt.ItemDataRole.UserRole) or "")
            haystack = f"{item.text()} {path}".lower()
            item.setHidden(bool(needle) and needle not in haystack)

    def _toggle_select_all(self):
        checked = self.select_all_cb.isChecked()
        target_state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._syncing_selection = True
        try:
            for i in range(self.list_widget.count()):
                item = self.list_widget.item(i)
                item.setCheckState(target_state)
        finally:
            self._syncing_selection = False
        self._sync_selection_state()

    def _on_item_changed(self, _item=None):
        if self._syncing_selection:
            return
        self._sync_selection_state()

    def _sync_selection_state(self):
        total = self.list_widget.count()
        checked = sum(
            1
            for i in range(total)
            if self.list_widget.item(i).checkState() == Qt.CheckState.Checked
        )

        self._syncing_selection = True
        try:
            self.select_all_cb.setTristate(False)
            self.select_all_cb.setChecked(total > 0 and checked == total)
        finally:
            self._syncing_selection = False

        has_selection = checked > 0
        self.clean_btn.setVisible(has_selection)
        self.clean_btn.setEnabled(has_selection)

    def clean_selected(self):
        selected = []
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                selected.append(item.data(Qt.ItemDataRole.UserRole))

        if not selected:
            return

        deleted, errors = scanner.move_to_trash(selected)
        error_set = set(errors or ())
        self.removed_paths = [p for p in selected if p not in error_set]
        msg = f"Moved {deleted} item(s) safely to the Recycle Bin."
        if errors:
            msg += f"\n\nCould not remove {len(errors)} item(s) (in use or locked)."
        QMessageBox.information(self, "PurrClean", msg)
        self.accept()


class DesktopRobot(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self.bot_size = 180
        self.canvas_size = 340
        self.resize(self.canvas_size, self.canvas_size)

        primary = QApplication.primaryScreen().availableGeometry()
        self.x_pos = float(primary.x() + primary.width() // 2 - self.canvas_size // 2)
        self.y_pos = self._ground_y(primary)
        self.move(int(self.x_pos), int(self.y_pos))

        base_dir = Path(__file__).resolve().parent
        self.sprites = OwlSpriteSheet(
            sheet_path=str(base_dir / "assets" / "robot_sheet.png"),
            parts_dir=str(base_dir / "assets" / "robot_parts"),
            frame_w=64,
            frame_h=64,
            cols=4,
            scale_to=self.bot_size,
        )

        # Behaviors: takeoff | fly | laser_fly | land | walk | gesture | fight |
        #            laser | punch | charge | standby | alert | thrown | return_flight
        self.state = "standby"
        self.state_time = 0.0
        self.state_duration = 1.0
        self.next_ground_state = "walk"
        self.next_flight_state = "fly"
        self.flight_target: tuple[float, float] | None = None
        self.vx = 0.0
        self.vy = 0.0
        self.rocket_angle_deg = 0.0
        self.thrust_level = 0.0
        self.laser_angle_deg = 0.0
        self.throw_bounces = 0

        # Motion & FX state
        self.pose = make_pose()
        self.walk_phase = 0.0
        self.walk_amp = 0.0
        self.face_visual = 1.0
        self.land_squash = 0.0
        self.combo: tuple = COMBOS[0]
        self.attack_index = 0
        self.attack_time = 0.0
        self.attack_hit = False
        self.slash_time = 0.0
        self.slash_point = (0.0, 0.0)
        self.punch_hit = False
        self.shake = 0.0
        self.throw_time = 0.0
        self.throw_hand = 1
        self.throw_fired = False
        self.beam_time = 0.0
        self.laser_bolts: list[dict] = []
        self.hit_sparks: list[dict] = []
        self.debris: list[dict] = []
        self.shockwaves: list[dict] = []

        self.look_yaw = 0.0
        self.look_pitch = 0.0
        self.scan_look_timer = 0.0
        self.scan_look_target = 0.0

        self.direction = 1
        self.time = 0.0
        self.frame = 0
        self.anim_phase = 0.0
        self.curiosity = 0.5

        self.is_scanning = False
        self.auto_hunt_enabled = True
        self.stopped_permanently = False
        self.last_results: dict | None = None
        self.ignored_cycles = 0
        self.status_bubble = False
        self.stop_button_visible = False
        self._dialog_open = False
        self._fade_callback = None

        # Drag-and-drop state
        self._dragging = False
        self._drag_offset = QPointF(0.0, 0.0)
        self._drag_last_pos = QPointF(0.0, 0.0)
        self._drag_moved = False

        self.fade_anim = QPropertyAnimation(self, b"windowOpacity")
        self.fade_anim.setDuration(300)
        self.fade_anim.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self.fade_anim.finished.connect(self._on_fade_finished)

        self.bridge = SignalBridge()
        self.bridge.scan_complete.connect(self.on_scan_complete)
        self.bridge.summon_requested.connect(self.summon_to)

        self.triple_click_listener = GlobalTripleClickListener(
            lambda x, y: self.bridge.summon_requested.emit(x, y)
        )
        self.triple_click_listener.start()

        self.clock = QElapsedTimer()
        self.clock.start()
        self.walk_timer = QTimer(self)
        self.walk_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.walk_timer.timeout.connect(self.step)
        self.walk_timer.start(TICK_MS)

        self.stop_btn_timer = QTimer(self)
        self.stop_btn_timer.setSingleShot(True)
        self.stop_btn_timer.timeout.connect(self._hide_stop_button)

        self.hunt_timer = QTimer(self)
        self.hunt_timer.setSingleShot(True)
        self.hunt_timer.timeout.connect(self.start_invisible_scan)
        self.hunt_timer.start(INITIAL_HUNT_DELAY_MS)

        self.reprompt_timer = QTimer(self)
        self.reprompt_timer.setSingleShot(True)
        self.reprompt_timer.timeout.connect(self._reprompt_if_ignored)

        self._setup_tray()
        self._set_robot_behavior("walk", 3.5)

    def summon_to(self, x: int, y: int):
        """Smoothly summon Sparky to the triple-clicked screen position."""
        if self.stopped_permanently or self.is_scanning or self._dialog_open:
            return

        if self._dragging:
            self._dragging = False
            self.releaseMouse()
            self.setCursor(Qt.CursorShape.PointingHandCursor)

        self.fade_anim.stop()
        self._fade_callback = None
        if not self.isVisible():
            self.show()
        self.setWindowOpacity(1.0)
        self.raise_()

        rect = self._active_screen_rect(x, y)
        ground = self._ground_y(rect)
        min_x = float(rect.left() - 30)
        max_x = float(max(min_x, rect.right() - self.canvas_size + 30))
        min_y = float(rect.top() - 30)

        target_x = clamp(float(x) - self.canvas_size * 0.5, min_x, max_x)
        target_y = clamp(float(y) - self.canvas_size * 0.56, min_y, ground)

        self.flight_target = (target_x, target_y)
        self.next_ground_state = "standby"
        self.direction = 1 if target_x >= self.x_pos else -1
        self.thrust_level = max(self.thrust_level, 0.85)
        self.clock.restart()

        if self._is_airborne() or abs(target_y - ground) > 10:
            self._enter("fly", 5.0)
        else:
            self.next_flight_state = "fly"
            self._enter("takeoff", 0.24)
        self.update()

    def _badge_rect(self) -> QRect:
        offset = (self.canvas_size - self.bot_size) * 0.5
        bx = int(offset + self.bot_size - 38)
        by = int(offset - 2)
        return QRect(bx, by, 34, 34)

    def _stop_button_rect(self) -> QRect:
        badge = self._badge_rect()
        return QRect(badge.left() - 38, badge.top(), 34, 34)

    def _scan_button_rect(self) -> QRect:
        stop_btn = self._stop_button_rect()
        return QRect(stop_btn.left() - 38, stop_btn.top(), 34, 34)

    def _reveal_stop_button(self):
        if self.stopped_permanently:
            return
        self.stop_button_visible = True
        self.stop_btn_timer.start(5000)
        self.update()

    def _hide_stop_button(self):
        self.stop_button_visible = False
        self.update()

    def stop_forever(self):
        if self.stopped_permanently:
            return
        self.stopped_permanently = True
        self.auto_hunt_enabled = False
        self.stop_button_visible = False
        self.status_bubble = False
        self._dragging = False
        self.triple_click_listener.stop()
        self.hunt_timer.stop()
        self.reprompt_timer.stop()
        self.stop_btn_timer.stop()
        self.walk_timer.stop()
        self.tray.hide()
        self.hide()
        QApplication.quit()

    def _schedule_next_hunt(self, delay_ms: int = AUTO_HUNT_INTERVAL_MS):
        if self.auto_hunt_enabled and not self.stopped_permanently:
            self.hunt_timer.start(delay_ms)

    def _active_screen_rect(self, x: int, y: int):
        screen = QApplication.screenAt(QPoint(x, y))
        if screen is not None:
            return screen.availableGeometry()
        screens = QApplication.screens()
        if not screens:
            return QApplication.primaryScreen().availableGeometry()
        union = screens[0].availableGeometry()
        for s in screens[1:]:
            union = union.united(s.availableGeometry())
        return union

    def _current_rect(self):
        half = self.canvas_size // 2
        return self._active_screen_rect(int(self.x_pos) + half, int(self.y_pos) + half)

    def _ground_y(self, rect) -> float:
        return float(rect.bottom() + 1 - FEET_OFFSET)

    def _is_airborne(self) -> bool:
        return self.y_pos < self._ground_y(self._current_rect()) - 3

    def _is_outside_screen(self, rect) -> bool:
        min_x = float(rect.left() - RETURN_MARGIN_X)
        max_x = float(rect.right() - self.canvas_size + RETURN_MARGIN_X)
        min_y = float(rect.top() - RETURN_MARGIN_TOP)
        max_y = self._ground_y(rect) + RETURN_MARGIN_TOP
        return (
            self.x_pos < min_x
            or self.x_pos > max_x
            or self.y_pos < min_y
            or self.y_pos > max_y
        )

    def _start_return_to_window(self, rect, landed_state: str = "standby"):
        ground = self._ground_y(rect)
        min_x = float(rect.left() - 30)
        max_x = float(max(min_x, rect.right() - self.canvas_size + 30))
        tx = clamp(self.x_pos, min_x, max_x)
        if abs(tx - self.x_pos) < 10:
            tx = float(rect.center().x() - self.canvas_size * 0.5)
        ty = clamp(self.y_pos, float(rect.top() + 20), ground - 80)
        self.flight_target = (tx, ty)
        self.next_ground_state = landed_state
        self.thrust_level = 1.0
        self._enter("return_flight", 6.0)

    def _start_rocket_flight_360(self, rect, with_laser: bool = False):
        if self.stopped_permanently:
            return
        ground = self._ground_y(rect)
        low_x = rect.left() - 30
        high_x = max(low_x, rect.right() - self.canvas_size + 30)
        high_y = max(rect.top() - 30, ground - 120)
        tx = random.uniform(low_x, high_x)
        for _ in range(6):  # prefer a long, sweeping path
            if abs(tx - self.x_pos) > 260:
                break
            tx = random.uniform(low_x, high_x)
        ty = random.uniform(max(rect.top() - 30, ground - 520), high_y)
        self.flight_target = (float(tx), float(ty))
        wanted = "laser_fly" if with_laser else "fly"
        if self._is_airborne():
            self._enter(wanted, 7.0)
        else:
            self.next_flight_state = wanted
            self._enter("takeoff", 0.34)

    def _enter(self, state: str, duration: float):
        self.state = state
        self.state_time = 0.0
        self.state_duration = duration
        if state == "fight":
            self.combo = random.choice(COMBOS)
            self.attack_index = 0
            self.attack_time = -0.25
            self.attack_hit = False
        elif state == "punch":
            self.punch_hit = False
        elif state in ("laser", "laser_fly"):
            self.throw_time = 0.0
            self.throw_fired = False
        elif state == "thrown":
            self.throw_bounces = 0

    def _setup_tray(self):
        icon_pixmap = QPixmap(32, 32)
        icon_pixmap.fill(Qt.GlobalColor.transparent)
        p = QPainter(icon_pixmap)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QBrush(QColor("#f8fafc")))
        p.setPen(QPen(QColor("#0f172a"), 2.2))
        p.drawEllipse(5, 3, 22, 18)
        p.setBrush(QBrush(QColor("#0f172a")))
        p.drawRoundedRect(8, 8, 16, 9, 4, 4)
        p.setBrush(QBrush(QColor("#22d3ee")))
        p.drawEllipse(11, 11, 4, 4)
        p.drawEllipse(17, 11, 4, 4)
        p.end()

        self.tray = QSystemTrayIcon(QIcon(icon_pixmap), self)
        self.tray.setToolTip("PurrClean — 360° Rocket Robot Cleaner")

        menu = QMenu()

        def add(label, handler):
            action = QAction(label, self)
            action.triggered.connect(lambda _=False: handler())
            menu.addAction(action)
            return action

        add("Walk", lambda: self._set_robot_behavior("walk", 6.0))
        add("360° Rocket Fly", lambda: self._start_rocket_flight_360(self._current_rect()))
        add("Laser + 360° Fly",
            lambda: self._start_rocket_flight_360(self._current_rect(), with_laser=True))
        add("Laser Throw (360°)", lambda: self._set_robot_behavior("laser", 4.5))
        add("Gesture Mode", lambda: self._set_robot_behavior("gesture", 3.5))
        add("Combat / Fight Combo", lambda: self._set_robot_behavior("fight", 4.5))
        add("Ground Punch", lambda: self._set_robot_behavior("punch", PUNCH_DURATION))
        add("Scout Now (Invisible)", self.start_invisible_scan)
        add("Show Catch", lambda: self.show_findings(clear_after_clean=True))
        self.toggle_hunt_action = add("Pause Auto-Hunt", self.toggle_auto_hunt)
        menu.addSeparator()
        add("Stop Permanently", self.stop_forever)
        add("Quit", self.quit_app)

        self.tray_menu = menu
        self.tray.setContextMenu(menu)
        self.tray.show()

    def _set_robot_behavior(self, state: str, duration: float = 4.0):
        if self.stopped_permanently:
            return
        self.flight_target = None
        if self._is_airborne():
            self.next_ground_state = state
            self._enter("land", 10.0)
        else:
            self._enter(state, duration)
        self.show()
        self.raise_()
        self.update()

    def toggle_auto_hunt(self):
        if self.stopped_permanently:
            return
        self.auto_hunt_enabled = not self.auto_hunt_enabled
        if self.auto_hunt_enabled:
            self.toggle_hunt_action.setText("Pause Auto-Hunt")
            self._schedule_next_hunt(AUTO_HUNT_INTERVAL_MS)
        else:
            self.toggle_hunt_action.setText("Resume Auto-Hunt")
            self.hunt_timer.stop()
            self.reprompt_timer.stop()

    def quit_app(self):
        self.triple_click_listener.stop()
        self.hunt_timer.stop()
        self.reprompt_timer.stop()
        self.stop_btn_timer.stop()
        self.walk_timer.stop()
        self.tray.hide()
        QApplication.quit()

    def _animate_opacity(self, start: float, end: float, callback=None):
        self._fade_callback = callback
        self.fade_anim.stop()
        self.fade_anim.setStartValue(start)
        self.fade_anim.setEndValue(end)
        self.fade_anim.start()

    def _on_fade_finished(self):
        cb = self._fade_callback
        self._fade_callback = None
        if cb:
            cb()

    def _ground_duration(self, state: str) -> float:
        if state == "punch":
            return PUNCH_DURATION
        ranges = {
            "walk": (3.5, 7.0), "laser": (2.8, 4.5), "fight": (3.0, 4.8),
            "gesture": (2.2, 3.5), "standby": (2.0, 4.0), "alert": (2.0, 3.0),
        }
        return random.uniform(*ranges[state])

    def _pick_next_robot_state(self, rect):
        if self.status_bubble:
            choice = random.choice(["fly", "laser_fly", "walk", "gesture", "alert"])
        else:
            choice = random.choices(
                ["walk", "fly", "laser_fly", "laser", "fight", "punch",
                 "gesture", "standby"],
                weights=[26, 14, 12, 11, 13, 12, 6, 6],
            )[0]

        if choice in FLIGHT_STATES:
            self._start_rocket_flight_360(rect, with_laser=(choice == "laser_fly"))
            return
        if choice == "walk" and random.random() < 0.5:
            self.direction *= -1
        self._enter(choice, self._ground_duration(choice))

    def _update_gaze_and_360_aim(self, dt: float):
        self.scan_look_timer -= dt
        if self.scan_look_timer <= 0:
            self.scan_look_timer = random.uniform(1.0, 2.8)
            self.scan_look_target = random.uniform(-1.0, 1.0)

        cursor = QCursor.pos()
        dx = cursor.x() - (self.x_pos + self.canvas_size * 0.5)
        dy = cursor.y() - (self.y_pos + self.canvas_size * 0.5)
        dist = math.hypot(dx, dy)

        if self._dragging:
            target_yaw = clamp(self.vx / 250.0, -1.0, 1.0)
            target_pitch = -0.35
        elif self.state in ("thrown", "return_flight"):
            target_yaw = clamp(self.vx / 220.0, -1.0, 1.0)
            target_pitch = clamp(self.vy / 220.0, -1.0, 1.0)
        elif self.state in ("standby", "charge"):
            target_yaw, target_pitch = 0.0, 0.25
        elif self.state in FLIGHT_STATES:
            target_yaw = clamp(self.vx / 200.0, -1.0, 1.0)
            target_pitch = clamp(self.vy / 200.0, -1.0, 1.0)
            if self.state == "laser_fly":
                if dist < 700:
                    aim = math.degrees(math.atan2(dy, dx))
                else:  # sweep the area ahead and below
                    base = 25.0 if self.direction > 0 else 155.0
                    aim = base + math.sin(self.time * 2.4) * 30.0
                self.laser_angle_deg = self._lerp_angle_deg(
                    self.laser_angle_deg, aim, 1.0 - math.exp(-9.0 * dt))
        elif self.state in ("walk", "fight", "punch", "takeoff", "land"):
            target_yaw = float(self.direction) * 0.85
            target_pitch = 0.6 if self.state == "punch" else 0.0
        elif self.state == "laser":
            if dist < 560:
                aim = math.degrees(math.atan2(dy, dx))
            else:
                aim = (self.time * 75.0) % 360.0
            self.laser_angle_deg = self._lerp_angle_deg(
                self.laser_angle_deg, aim, 1.0 - math.exp(-9.0 * dt))
            target_yaw = math.cos(math.radians(self.laser_angle_deg))
            target_pitch = math.sin(math.radians(self.laser_angle_deg)) * 0.6
            if abs(target_yaw) > 0.15:
                self.direction = 1 if target_yaw >= 0 else -1
        elif dist < 520:
            self.curiosity = min(1.0, self.curiosity + dt)
            target_yaw = clamp(dx / 200.0, -1.0, 1.0)
            target_pitch = clamp(dy / 200.0, -1.0, 1.0)
        else:
            self.curiosity = max(0.25, self.curiosity - dt * 0.5)
            target_yaw = self.scan_look_target
            target_pitch = math.sin(self.time * 1.25) * 0.25

        k = 1.0 - math.exp(-6.0 * dt)
        self.look_yaw += (target_yaw - self.look_yaw) * k
        self.look_pitch += (target_pitch - self.look_pitch) * k

    @staticmethod
    def _lerp_angle_deg(current: float, target: float, alpha: float) -> float:
        diff = (target - current + 180.0) % 360.0 - 180.0
        return (current + diff * alpha) % 360.0

    # ---------------------------------------------------------------- geometry

    def _anchor(self) -> tuple[float, float]:
        return self.canvas_size * 0.5, self.canvas_size * 0.56

    def _body_point(self, x: float, y: float) -> tuple[float, float]:
        """Convert a point in the robot's body space to screen coordinates."""
        cx, cy = self._anchor()
        x *= self.direction
        rad = math.radians(self.pose["rot"])
        rx = x * math.cos(rad) - y * math.sin(rad)
        ry = x * math.sin(rad) + y * math.cos(rad)
        return self.x_pos + cx + rx, self.y_pos + cy + ry

    def _hand_point(self, side: int) -> tuple[float, float]:
        p = self.pose
        angle = p["ra"] if side == 1 else p["la"]
        ext = p["re"] if side == 1 else p["le"]
        shift = p["rs"] if side == 1 else p["ls"]
        length = 25.0 + ext
        rad = math.radians(angle)
        x = side * 26 + shift + p["dx"] - math.sin(rad) * length
        y = 2 + p["dy"] + math.cos(rad) * length
        return self._body_point(x, y)

    def _aim_arm_angle(self) -> float:
        local = self.laser_angle_deg - self.pose["rot"]
        if self.direction < 0:
            local = 180.0 - local
        return (local - 90.0 + 180.0) % 360.0 - 180.0

    # ---------------------------------------------------------------------- FX

    def _spawn_laser_bolt(self, side: int):
        hx, hy = self._hand_point(side)
        rad = math.radians(self.laser_angle_deg)
        self.laser_bolts.append(
            {
                "x": hx + math.cos(rad) * 14.0,
                "y": hy + math.sin(rad) * 14.0,
                "vx": math.cos(rad) * 460.0 + self.vx * 0.5,
                "vy": math.sin(rad) * 460.0 + self.vy * 0.5,
                "angle": self.laser_angle_deg,
                "life": 0.26,
            }
        )

    def _spawn_hit_sparks(self, x: float, y: float, count: int = 9):
        for _ in range(count):
            ang = random.uniform(0.0, 2.0 * math.pi)
            spd = random.uniform(80.0, 240.0)
            self.hit_sparks.append(
                {
                    "x": x,
                    "y": y,
                    "vx": math.cos(ang) * spd,
                    "vy": math.sin(ang) * spd,
                    "life": random.uniform(0.18, 0.4),
                }
            )

    def _spawn_ground_impact(self):
        x, _ = self._hand_point(1)
        floor = self.y_pos + self._anchor()[1] + 50
        self.shake = 0.35
        for delay in (0.0, 0.09):
            self.shockwaves.append({"x": x, "y": floor, "age": -delay})
        colors = ("#94a3b8", "#475569", "#cbd5e1", "#22d3ee", "#fb923c")
        for _ in range(65):
            height = random.uniform(25.0, 165.0)
            life = random.uniform(1.4, 2.4)
            self.debris.append(
                {
                    "x": x + random.uniform(-34.0, 34.0),
                    "y": floor - 2,
                    "floor": floor + random.uniform(-3.0, 3.0),
                    "vx": random.uniform(-95.0, 95.0),
                    "vy": -math.sqrt(2.0 * GRAVITY * height),
                    "size": random.uniform(2.5, 7.5),
                    "spin": random.uniform(-420.0, 420.0),
                    "angle": random.uniform(0.0, 360.0),
                    "color": random.choice(colors),
                    "life": life,
                }
            )
        self._spawn_hit_sparks(x, floor - 4, 18)

    def _update_fx(self, dt: float):
        next_bolts = []
        for b in self.laser_bolts:
            b["x"] += b["vx"] * dt
            b["y"] += b["vy"] * dt
            b["life"] -= dt
            if b["life"] > 0:
                next_bolts.append(b)
            else:
                self._spawn_hit_sparks(b["x"], b["y"], 6)
        self.laser_bolts = next_bolts

        drag = math.exp(-5.0 * dt)
        next_sparks = []
        for s in self.hit_sparks:
            s["x"] += s["vx"] * dt
            s["y"] += s["vy"] * dt
            s["vx"] *= drag
            s["vy"] = s["vy"] * drag + 200.0 * dt
            s["life"] -= dt
            if s["life"] > 0:
                next_sparks.append(s)
        self.hit_sparks = next_sparks

        next_debris = []
        for d in self.debris:
            d["vy"] += GRAVITY * dt
            d["x"] += d["vx"] * dt
            d["y"] += d["vy"] * dt
            d["angle"] += d["spin"] * dt
            if d["y"] >= d["floor"]:
                d["y"] = d["floor"]
                d["vy"] = -d["vy"] * 0.32 if d["vy"] > 90 else 0.0
                d["vx"] *= 0.55
                d["spin"] *= 0.4
            d["life"] -= dt
            if d["life"] > 0:
                next_debris.append(d)
        self.debris = next_debris

        for w in self.shockwaves:
            w["age"] += dt
        self.shockwaves = [w for w in self.shockwaves if w["age"] < 0.5]

        self.shake = max(0.0, self.shake - dt)
        self.slash_time = max(0.0, self.slash_time - dt)
        self.beam_time = max(0.0, self.beam_time - dt)
        self.land_squash = max(0.0, self.land_squash - dt)

    # ---------------------------------------------------------------- behavior

    def _update_flight(self, dt: float, rect):
        if self.flight_target is None:
            self.next_ground_state = random.choice(["walk", "gesture", "standby", "punch"])
            self._enter("land", 10.0)
            return
        tx, ty = self.flight_target
        dx, dy = tx - self.x_pos, ty - self.y_pos
        dist = math.hypot(dx, dy)

        # Accelerate, cruise, then brake smoothly on approach
        speed_goal = min(FLY_MAX_SPEED, dist * 1.9)
        des_vx = dx / dist * speed_goal if dist > 0.1 else 0.0
        des_vy = dy / dist * speed_goal if dist > 0.1 else 0.0
        ax, ay = (des_vx - self.vx) * 4.0, (des_vy - self.vy) * 4.0
        acc = math.hypot(ax, ay)
        if acc > FLY_ACCEL:
            ax, ay = ax / acc * FLY_ACCEL, ay / acc * FLY_ACCEL
        self.vx += ax * dt
        self.vy += ay * dt
        self.x_pos += self.vx * dt
        self.y_pos += self.vy * dt

        if abs(self.vx) > 30:
            self.direction = 1 if self.vx > 0 else -1
        if self.state == "laser_fly":
            self.direction = 1 if math.cos(math.radians(self.laser_angle_deg)) >= 0 else -1

        thrust = 0.45 + math.hypot(ax, ay) / FLY_ACCEL * 0.4 - self.vy / FLY_MAX_SPEED * 0.4
        self.thrust_level += (clamp(thrust, 0.15, 1.0) - self.thrust_level) * min(1.0, 8 * dt)

        if (dist < 10 and math.hypot(self.vx, self.vy) < 50) or self.state_time > self.state_duration:
            self.flight_target = None

    def _update_thrown(self, dt: float, rect):
        ground = self._ground_y(rect)
        drag = math.exp(-THROW_AIR_DRAG * dt)
        self.vx *= drag
        self.vy = self.vy * drag + GRAVITY * dt
        self.x_pos += self.vx * dt
        self.y_pos += self.vy * dt
        self.thrust_level = max(0.0, self.thrust_level - 3.0 * dt)

        if abs(self.vx) > 25:
            self.direction = 1 if self.vx > 0 else -1

        if self.y_pos >= ground:
            self.y_pos = ground
            self.throw_bounces += 1
            self.land_squash = 0.28
            if abs(self.vy) > 150 and self.throw_bounces <= 2:
                self.vy = -self.vy * THROW_BOUNCE
                self.vx *= THROW_FLOOR_FRICTION
            else:
                self.vx = 0.0
                self.vy = 0.0
                if self._is_outside_screen(rect):
                    self._start_return_to_window(rect, landed_state="standby")
                else:
                    self._enter("standby", 2.5)
                return

        if self.state_time >= 1.2 and self._is_outside_screen(rect):
            self._start_return_to_window(rect, landed_state="standby")

    def _update_return_flight(self, dt: float, rect):
        ground = self._ground_y(rect)
        center_x = float(rect.center().x() - self.canvas_size * 0.5)
        target_y = clamp(ground - 170.0, float(rect.top() + 40), ground - 80.0)
        dx = center_x - self.x_pos
        dy = target_y - self.y_pos
        dist = math.hypot(dx, dy)

        speed_goal = min(FLY_MAX_SPEED * 1.25, max(160.0, dist * 2.4))
        des_vx = (dx / dist) * speed_goal if dist > 1.0 else 0.0
        des_vy = (dy / dist) * speed_goal if dist > 1.0 else 0.0
        ax = clamp((des_vx - self.vx) * 4.5, -FLY_ACCEL * 1.3, FLY_ACCEL * 1.3)
        ay = clamp((des_vy - self.vy) * 4.5, -FLY_ACCEL * 1.3, FLY_ACCEL * 1.3)
        self.vx += ax * dt
        self.vy += ay * dt
        self.x_pos += self.vx * dt
        self.y_pos += self.vy * dt
        self.thrust_level = min(1.0, self.thrust_level + 4.0 * dt)

        if abs(self.vx) > 25:
            self.direction = 1 if self.vx > 0 else -1

        if not self._is_outside_screen(rect) and (dist < 140 or self.state_time > 2.2):
            self.flight_target = None
            self.next_ground_state = self.next_ground_state or "standby"
            self._enter("land", 10.0)

    def _update_landing(self, dt: float, rect):
        ground = self._ground_y(rect)
        height = ground - self.y_pos
        goal_vy = min(380.0, math.sqrt(max(0.0, 2.0 * 330.0 * height)) + 45.0)
        self.vy += (goal_vy - self.vy) * min(1.0, 6.0 * dt)
        self.vx *= math.exp(-2.5 * dt)
        self.x_pos += self.vx * dt
        self.y_pos += self.vy * dt
        self.thrust_level += (0.6 - self.thrust_level) * min(1.0, 6.0 * dt)
        if self.y_pos >= ground:
            self.y_pos = ground
            self.land_squash = 0.34
            self.vx = self.vy = 0.0
            self.thrust_level = 0.0
            state = self.next_ground_state
            self._enter(state, self._ground_duration(state))

    def _update_throw(self, dt: float):
        self.throw_time += dt
        if not self.throw_fired and self.throw_time >= 0.20:
            self.throw_fired = True
            self.beam_time = 0.11
            self._spawn_laser_bolt(self.throw_hand)
        if self.throw_time >= 0.40:
            self.throw_time = 0.0
            self.throw_fired = False
            self.throw_hand *= -1

    def _update_fight(self, dt: float):
        self.attack_time += dt
        duration, impact, _, point = ATTACKS[self.combo[self.attack_index]]
        if not self.attack_hit and self.attack_time >= impact:
            self.attack_hit = True
            self.slash_time = 0.13
            self.slash_point = point
            self._spawn_hit_sparks(*self._body_point(*point))
        if self.attack_time >= duration:
            self.attack_time = 0.0
            self.attack_hit = False
            self.attack_index += 1
            if self.attack_index >= len(self.combo):
                self.attack_index = 0
                self.attack_time = -0.45  # reset guard between combos
                self.combo = random.choice(COMBOS)

    def _target_pose(self) -> dict:
        t = self.time
        state = self.state
        breathe = math.sin(t * 2.4)
        pose = make_pose(dy=breathe * 1.2, la=14 + breathe * 2, ra=-14 - breathe * 2)

        if self._dragging:
            swing = clamp(self.vx / 260.0, -1.0, 1.0)
            pose.update(
                dy=-4.0,
                rot=swing * 16.0,
                lx=-12 - swing * 6,
                ly=-18,
                rx=12 - swing * 6,
                ry=-24,
                la=-135,
                ra=-145,
            )
            return pose

        if state == "thrown":
            spin = clamp(self.vx / 420.0, -1.0, 1.0) * 32.0
            pose.update(
                rot=spin + math.sin(t * 16.0) * 10.0,
                lx=-14,
                ly=-16,
                rx=14,
                ry=-22,
                la=-145,
                ra=-155,
            )
            return pose

        if state == "return_flight":
            lean = clamp(self.vx / FLY_MAX_SPEED, -1.0, 1.0) * 48.0
            pose.update(
                rot=lean,
                lx=-10,
                ly=-10,
                rx=-4,
                ry=-14,
                la=20,
                ra=-120,
                re=6,
            )
            return pose

        if state == "walk":
            half = WALK_STRIDE * 0.5 * self.walk_amp
            feet = []
            for offset in (0.0, 0.5):
                u = (self.walk_phase + offset) % 1.0
                if u < WALK_DUTY:  # planted: slides back exactly as fast as we move
                    feet.append((half - 2 * half * (u / WALK_DUTY), 0.0))
                else:  # swinging forward
                    s = (u - WALK_DUTY) / (1.0 - WALK_DUTY)
                    feet.append((-half + 2 * half * smooth(s),
                                 -9.0 * math.sin(math.pi * s) * self.walk_amp))
            (lx, ly), (rx, ry) = feet
            swing = 1.0 / (WALK_STRIDE * 0.5)
            pose.update(
                lx=lx + 4, ly=ly, rx=rx - 4, ry=ry,
                dy=-2.6 * math.cos(4 * math.pi * (self.walk_phase - 0.3)) * self.walk_amp,
                rot=4.0 * self.walk_amp,
                la=8 - rx * swing * 28,
                ra=-8 - lx * swing * 28,
                head=math.cos(4 * math.pi * (self.walk_phase - 0.38)) * self.walk_amp,
            )
        elif state == "fight":
            _, _, frames, _ = ATTACKS[self.combo[self.attack_index]]
            pose = keyframe(frames, self.attack_time)
            pose["dy"] += abs(math.sin(t * 7.0)) * -2.0
        elif state == "punch":
            pose = keyframe(PUNCH_FRAMES, self.state_time)
        elif state == "laser":
            aim = self._aim_arm_angle()
            u = self.throw_time / 0.40
            if u < 0.5:  # wind up, then snap forward
                wind = math.sin(u / 0.5 * math.pi)
                angle, ext, lean = aim + 55 * wind, -6 * wind + 14 * smooth(u * 2), -6 * wind
            else:  # recoil and follow through
                r = smooth((u - 0.5) * 2)
                angle, ext, lean = aim + 12 * math.sin(r * math.pi), 14 * (1 - r), 6 * (1 - r)
            pose.update(dy=4, lx=-12, rx=12, rot=lean, dx=lean * 0.4)
            if self.throw_hand == 1:
                pose.update(ra=angle, re=ext, rs=4, la=aim * 0.4)
            else:
                pose.update(la=angle, le=ext, ls=14, ra=aim * 0.4)
        elif state == "gesture":
            pose.update(la=-55 + math.sin(t * 8.4) * 16 + 180, ra=-22,
                        rot=math.sin(t * 4.2) * 2.5)
        elif state == "alert":
            pose.update(dy=-abs(math.sin(t * 7.0)) * 7, la=55, ra=-55)
        elif state == "takeoff":
            u = smooth(self.state_time / self.state_duration)
            pose.update(dy=14 * u, sy=1 - 0.09 * u, sx=1 + 0.06 * u,
                        lx=-7, rx=7, la=14 + 30 * u, ra=-14 - 30 * u, rot=4 * u)
        elif state in FLIGHT_STATES:
            lean = clamp(self.vx / FLY_MAX_SPEED, -1.0, 1.0) * 52.0
            climb = clamp(-self.vy / FLY_MAX_SPEED, -1.0, 1.0)
            fast = clamp(math.hypot(self.vx, self.vy) / FLY_MAX_SPEED, 0.0, 1.0)
            flutter = math.sin(t * 9.0) * 2.0
            pose.update(
                dy=math.sin(t * 4.0) * 4.0 * (1 - fast),
                rot=lean + math.sin(t * 2.0) * 2.0,
                lx=-10 * fast, ly=-4 + flutter, rx=-3 * fast, ry=-8 - flutter,
                la=18 + 40 * fast,
                ra=-18 - 130 * fast * max(0.3, climb + 0.6),
                re=8 * fast,
            )
            if state == "laser_fly":
                aim = self._aim_arm_angle()
                kick = math.sin(min(1.0, self.throw_time / 0.40) * math.pi)
                if self.throw_hand == 1:
                    pose.update(ra=aim, re=12 * kick)
                else:
                    pose.update(la=aim, le=14 * kick, ls=14)
        elif state == "land":
            pose.update(ly=-7, ry=-2, lx=-4, rx=6, la=55, ra=-55,
                        rot=clamp(self.vx / FLY_MAX_SPEED, -1, 1) * 18)

        if self.land_squash > 0:  # knees absorb the touchdown
            k = math.sin(self.land_squash / 0.34 * math.pi)
            pose["dy"] += 15 * k
            pose["sy"] -= 0.11 * k
            pose["sx"] += 0.08 * k
            pose["lx"] -= 8 * k
            pose["rx"] += 8 * k
        return pose

    def _blend_pose(self, target: dict, dt: float):
        rate = 38.0 if self.state in ("fight", "punch", "walk") or self._dragging else 14.0
        k = 1.0 - math.exp(-rate * dt)
        for key, goal in target.items():
            if key in ("la", "ra"):
                diff = (goal - self.pose[key] + 180.0) % 360.0 - 180.0
                self.pose[key] += diff * k
            else:
                self.pose[key] += (goal - self.pose[key]) * k

    def step(self):
        dt = min(0.05, self.clock.restart() / 1000.0)
        if self.stopped_permanently or not self.isVisible() or self.is_scanning or dt <= 0:
            return
        self.time += dt
        self.state_time += dt
        self.frame = int(self.time * 25) % 720
        self.anim_phase += dt * (7.0 if self.state in ("fly", "laser_fly", "fight", "laser", "return_flight") else 3.0)
        self._update_gaze_and_360_aim(dt)
        self._update_fx(dt)

        rect = self._current_rect()
        ground = self._ground_y(rect)
        state = self.state

        if self._dragging:
            self.walk_amp = 0.0
            self.thrust_level = max(0.0, self.thrust_level - 4.0 * dt)
            self.face_visual += (self.direction - self.face_visual) * min(1.0, 16.0 * dt)
            self._blend_pose(self._target_pose(), dt)
            self.move(math.floor(self.x_pos), math.floor(self.y_pos))
            self.update()
            return

        if state != "walk":
            self.walk_amp = 0.0

        if state == "thrown":
            self._update_thrown(dt, rect)
        elif state == "return_flight":
            self._update_return_flight(dt, rect)
        elif state in FLIGHT_STATES:
            if state == "laser_fly":
                self._update_throw(dt)
            self._update_flight(dt, rect)
            if self._is_outside_screen(rect):
                self._start_return_to_window(rect, landed_state="standby")
        elif state == "land":
            self._update_landing(dt, rect)
        else:
            if self._is_outside_screen(rect):
                self._start_return_to_window(rect, landed_state="standby")
            elif self.y_pos < ground - 3:  # nothing stands on air
                self.next_ground_state = "standby" if state == "charge" else state
                self._enter("land", 10.0)
            else:
                self.y_pos = ground
                self.vx = self.vy = 0.0
                self.thrust_level = max(0.0, self.thrust_level - 3.0 * dt)

            if state == "walk":
                left = self.state_duration - self.state_time
                goal = clamp(left / 0.45, 0.0, 1.0)  # ease to a stop
                self.walk_amp += (goal - self.walk_amp) * min(1.0, 5.0 * dt)
                speed = WALK_STRIDE / (WALK_DUTY * WALK_PERIOD) * self.walk_amp
                self.walk_phase = (self.walk_phase + dt / WALK_PERIOD) % 1.0
                self.x_pos += speed * self.direction * dt
                if self.x_pos <= rect.left() - 50:
                    self.direction = 1
                elif self.x_pos >= rect.right() - self.canvas_size + 50:
                    self.direction = -1
            elif state == "laser":
                self._update_throw(dt)
            elif state == "fight":
                self._update_fight(dt)
            elif state == "punch" and not self.punch_hit and self.state_time >= PUNCH_IMPACT:
                self.punch_hit = True
                self.pose = keyframe(PUNCH_FRAMES, PUNCH_IMPACT)
                self._spawn_ground_impact()
            elif state == "takeoff" and self.state_time >= self.state_duration:
                self.vy = -240.0
                self.y_pos -= 5
                self.thrust_level = 1.0
                self._enter(self.next_flight_state, 7.0)

        self.face_visual += (self.direction - self.face_visual) * min(1.0, 16.0 * dt)
        self._blend_pose(self._target_pose(), dt)

        if (self.state not in AIR_STATES and self.state not in ("takeoff", "charge")
                and self.state_time >= self.state_duration):
            self._pick_next_robot_state(rect)

        self.move(math.floor(self.x_pos), math.floor(self.y_pos))
        self.update()

    def start_invisible_scan(self):
        if self.stopped_permanently:
            return
        if self.is_scanning:
            self._schedule_next_hunt(AUTO_HUNT_INTERVAL_MS)
            return
        self.is_scanning = True
        self.state = "charge"
        self.update()

        def launch_thread():
            results = scanner.scan_files()
            self.bridge.scan_complete.emit(results)

        def after_fade():
            self.hide()
            threading.Thread(target=launch_thread, daemon=True).start()

        self._animate_opacity(1.0, 0.0, callback=after_fade)

    def on_scan_complete(self, results: dict):
        if self.stopped_permanently:
            return
        self.is_scanning = False
        merged = merge_results(self.last_results, results)
        found_count = count_results(merged)

        self.setWindowOpacity(0.0)
        self.show()
        self.clock.restart()

        if found_count > 0:
            self.last_results = merged
            self.status_bubble = True
            self._set_robot_behavior("gesture", 3.5)
            self.tray.showMessage(
                "PurrClean",
                f"Brought back {found_count} junk/duplicate/empty item(s). Click '!' to review!",
                QSystemTrayIcon.MessageIcon.Information,
                3500,
            )
        else:
            self.status_bubble = False
            self._start_rocket_flight_360(self._current_rect())

        self._animate_opacity(0.0, 1.0)
        self.update()

        self._schedule_next_hunt(AUTO_HUNT_INTERVAL_MS)

    def _reprompt_if_ignored(self):
        if not self.stopped_permanently and not self._dialog_open and count_results(self.last_results) > 0:
            self.status_bubble = True
            self.update()

    def show_findings(self, clear_after_clean: bool = False):
        if self.stopped_permanently or self._dialog_open or count_results(self.last_results) == 0:
            return

        self.reprompt_timer.stop()
        self._dialog_open = True
        try:
            dlg = PermissionDialog(self.last_results, self.ignored_cycles, self)
            result = dlg.exec()
            if result == QDialog.DialogCode.Accepted and clear_after_clean:
                self.last_results = remove_paths_from_results(
                    self.last_results, set(dlg.removed_paths)
                )
                if count_results(self.last_results) == 0:
                    self.last_results = None
                    self.ignored_cycles = 0
                    self.status_bubble = False
                    self._start_rocket_flight_360(self._current_rect())
                else:
                    self.status_bubble = True
                    if self.auto_hunt_enabled:
                        self.reprompt_timer.start(IGNORED_REPROMPT_DELAY_MS)
            else:
                self.ignored_cycles += 1
                self.status_bubble = True
                if self.auto_hunt_enabled:
                    self.reprompt_timer.start(IGNORED_REPROMPT_DELAY_MS)
        finally:
            self._dialog_open = False
            self.update()

    def mousePressEvent(self, event):
        if self.stopped_permanently:
            return

        if event.button() == Qt.MouseButton.RightButton:
            self.quit_app()
            return

        if event.button() == Qt.MouseButton.LeftButton:
            click_pos = event.position().toPoint()

            if self.stop_button_visible and self._scan_button_rect().adjusted(-6, -6, 6, 6).contains(click_pos):
                self._hide_stop_button()
                self.start_invisible_scan()
                return

            if self.stop_button_visible and self._stop_button_rect().adjusted(-6, -6, 6, 6).contains(click_pos):
                self.stop_forever()
                return

            if (
                self.status_bubble
                and count_results(self.last_results) > 0
                and self._badge_rect().adjusted(-8, -8, 8, 8).contains(click_pos)
            ):
                self.show_findings(clear_after_clean=True)
                return

            # Start holding/dragging the robot anywhere on its body
            self._dragging = True
            self._drag_moved = False
            self._drag_offset = event.globalPosition() - QPointF(self.x_pos, self.y_pos)
            self._drag_last_pos = event.globalPosition()
            self.flight_target = None
            self.vx = 0.0
            self.vy = 0.0
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.grabMouse()
            event.accept()

    def mouseMoveEvent(self, event):
        if not self._dragging or self.stopped_permanently:
            return

        global_pos = event.globalPosition()
        delta = global_pos - self._drag_last_pos
        if delta.manhattanLength() > 3:
            self._drag_moved = True

        new_x = global_pos.x() - self._drag_offset.x()
        new_y = global_pos.y() - self._drag_offset.y()
        dt_sec = TICK_MS / 1000.0
        raw_vx = delta.x() / dt_sec
        raw_vy = delta.y() / dt_sec
        self.vx = self.vx * 0.45 + raw_vx * 0.55
        self.vy = self.vy * 0.45 + raw_vy * 0.55
        if abs(self.vx) > 20:
            self.direction = 1 if self.vx > 0 else -1

        self.x_pos = new_x
        self.y_pos = new_y
        self._drag_last_pos = global_pos
        self.move(math.floor(self.x_pos), math.floor(self.y_pos))
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self._dragging:
            return

        self._dragging = False
        self.releaseMouse()
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        if self.stopped_permanently:
            return

        # Reveal the temporary Stop button beside '!' when the user clicks the robot
        if not self._drag_moved:
            self._reveal_stop_button()

        rect = self._current_rect()
        ground = self._ground_y(rect)
        throw_speed = math.hypot(self.vx, self.vy)

        if throw_speed > 260.0:
            scale = min(1.0, THROW_MAX_SPEED / throw_speed)
            self.vx *= scale
            self.vy *= scale
            self._enter("thrown", 8.0)
            self.update()
            event.accept()
            return

        if self._is_outside_screen(rect):
            self._start_return_to_window(rect, landed_state="standby")
            self.update()
            event.accept()
            return

        self.x_pos = clamp(self.x_pos, float(rect.left() - 50), float(rect.right() - self.canvas_size + 50))
        self.y_pos = clamp(self.y_pos, float(rect.top() - 30), ground)
        self.move(math.floor(self.x_pos), math.floor(self.y_pos))

        if self.y_pos < ground - 6:
            self.next_ground_state = "standby"
            self._enter("land", 10.0)
        else:
            self.y_pos = ground
            self.vx = 0.0
            self.vy = 0.0
            self.land_squash = 0.22
            self._enter("standby", 2.5)
        self.update()
        event.accept()

    # ---------------------------------------------------------------- painting

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Sub-pixel smoothing and impact screen shake
        shake = self.shake / 0.35 * 5.0
        painter.save()
        painter.translate(
            self.x_pos - math.floor(self.x_pos) + math.sin(self.time * 95.0) * shake,
            self.y_pos - math.floor(self.y_pos) + math.cos(self.time * 73.0) * shake,
        )

        offset = (self.canvas_size - self.bot_size) * 0.5
        altitude = max(0.0, self._ground_y(self._current_rect()) - self.y_pos)
        lift = altitude - min(0.0, self.pose["dy"])
        if altitude < 140:
            scale = max(0.3, 1.0 - lift / 170.0)
            width = (self.bot_size - 88) * scale
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(0, 0, 0, int(45 * scale))))
            painter.drawEllipse(QRectF(
                self.canvas_size * 0.5 - width * 0.5, offset + self.bot_size - 16, width, 10))

        self._draw_shockwaves(painter)

        if self.sprites.has_parts:
            self._draw_layered_robot(painter)
        else:
            sprite_frame = (
                self.sprites.get_frame(SHEET_STATE.get(self.state, self.state), self.frame // 4)
                if self.sprites.loaded else None
            )
            if sprite_frame is not None:
                painter.save()
                self._apply_body_transform(painter)
                cx, cy = self._anchor()
                painter.drawPixmap(QPointF(offset - cx, offset - cy), sprite_frame)
                painter.restore()
            else:
                self._draw_chibi_robot(painter)

        self._draw_laser_bolts_and_sparks(painter)
        painter.restore()

        if self.stop_button_visible:
            scbtn = self._scan_button_rect()
            painter.setBrush(QBrush(QColor("#0f172a")))
            painter.setPen(QPen(QColor("#22d3ee"), 2.5))
            painter.drawEllipse(scbtn.x() + 4, scbtn.y() + 4, 26, 26)
            painter.setPen(QColor("#22d3ee"))
            painter.setFont(QFont("Arial", 10, QFont.Weight.Bold))
            painter.drawText(QRect(scbtn.x() + 4, scbtn.y() + 4, 26, 26), Qt.AlignmentFlag.AlignCenter, "S")

            sbtn = self._stop_button_rect()
            painter.setBrush(QBrush(QColor("#111827")))
            painter.setPen(QPen(QColor("#f87171"), 2.5))
            painter.drawEllipse(sbtn.x() + 4, sbtn.y() + 4, 26, 26)
            painter.setPen(QColor("#f87171"))
            painter.setFont(QFont("Arial", 10, QFont.Weight.Bold))
            painter.drawText(QRect(sbtn.x() + 4, sbtn.y() + 4, 26, 26), Qt.AlignmentFlag.AlignCenter, "■")

        if self.status_bubble:
            badge = self._badge_rect()
            painter.setBrush(QBrush(QColor("#ff4d4f")))
            painter.setPen(QPen(QColor("white"), 2.5))
            painter.drawEllipse(badge.x() + 4, badge.y() + 4, 26, 26)
            painter.setPen(QColor("white"))
            painter.setFont(QFont("Arial", 13, QFont.Weight.Bold))
            painter.drawText(badge.x() + 13, badge.y() + 22, "!")

    def _apply_body_transform(self, painter: QPainter, include_offset: bool = True):
        cx, cy = self._anchor()
        p = self.pose
        face = math.copysign(max(0.2, abs(self.face_visual)), self.face_visual)
        painter.translate(cx, cy)
        painter.rotate(p["rot"])
        painter.scale(face, 1.0)
        if include_offset:
            # Whole-sprite motion: squash and stretch around the feet
            painter.translate(p["dx"], p["dy"] + 50)
            painter.scale(p["sx"], p["sy"])
            painter.translate(0, -50)

    def _draw_layered_robot(self, painter: QPainter):
        parts = self.sprites.parts
        painter.save()
        self._apply_body_transform(painter)
        painter.translate(-self.bot_size * 0.5, -self.bot_size * 0.5)
        for key in ("shadow", "wing_l", "wing_r", "body", "head"):
            if key in parts:
                painter.drawPixmap(0, 0, parts[key])
        painter.restore()
        self._draw_hand_beam(painter)

    def _shell_grad(self) -> QLinearGradient:
        g = QLinearGradient(0, -40, 0, 45)
        g.setColorAt(0.0, QColor("#ffffff"))
        g.setColorAt(0.6, QColor("#e2e8f0"))
        g.setColorAt(1.0, QColor("#cbd5e1"))
        return g

    def _visor_glow(self) -> QColor:
        if self.state in ("laser", "laser_fly"):
            return QColor("#ef4444")
        if self.state in ("fight", "punch", "thrown"):
            return QColor("#f97316")
        if self.status_bubble or self.state == "alert":
            return QColor("#fbbf24")
        if self.state in ("charge", "return_flight"):
            return QColor("#38bdf8")
        if self.state == "standby":
            return QColor("#64748b")
        return QColor("#22d3ee")

    def _draw_rocket_plume(self, painter: QPainter, x: float, y: float, length: float = 24.0):
        flicker = 0.78 + 0.35 * math.sin(self.anim_phase * 2.6)
        flame_len = length * flicker
        xi, yi = int(round(x)), int(round(y))
        painter.save()
        painter.translate(xi, yi)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor("#0ea5e9")))
        painter.drawPolygon(QPolygon([QPoint(-8, 0), QPoint(8, 0), QPoint(0, int(flame_len))]))
        painter.setBrush(QBrush(QColor("#67e8f9")))
        painter.drawPolygon(
            QPolygon([QPoint(-4, 0), QPoint(4, 0), QPoint(0, int(flame_len * 0.68))])
        )
        painter.setBrush(QBrush(QColor("#ffffff")))
        painter.drawPolygon(
            QPolygon([QPoint(-2, 0), QPoint(2, 0), QPoint(0, int(flame_len * 0.38))])
        )
        painter.restore()

    def _draw_laser_beam(self, painter: QPainter, origin_x: int, origin_y: int, angle_deg: float):
        pulse = 0.65 + 0.35 * math.sin(self.anim_phase * 4.0)
        beam_len = 80.0
        painter.save()
        painter.translate(origin_x, origin_y)
        painter.rotate(angle_deg)

        for color, width in (
            (QColor(239, 68, 68, int(145 * pulse)), 11.0),
            (QColor("#f87171"), 5.0),
            (QColor("#ffffff"), 2.0),
        ):
            painter.setPen(
                QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            )
            painter.drawLine(0, 0, int(beam_len), 0)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor("#fecaca")))
        painter.drawEllipse(-6, -6, 12, 12)
        painter.restore()

    def _draw_hand_beam(self, painter: QPainter):
        if self.beam_time > 0 and self.state in ("laser", "laser_fly"):
            hx, hy = self._hand_point(self.throw_hand)
            self._draw_laser_beam(
                painter, int(round(hx - self.x_pos)), int(round(hy - self.y_pos)),
                self.laser_angle_deg,
            )

    def _draw_shockwaves(self, painter: QPainter):
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for w in self.shockwaves:
            if w["age"] < 0:
                continue
            u = w["age"] / 0.5
            radius = 12 + 130 * (1 - (1 - u) ** 2)
            painter.setPen(QPen(QColor(103, 232, 249, int(230 * (1 - u))), 1 + 4 * (1 - u)))
            painter.drawEllipse(
                QPointF(w["x"] - self.x_pos, w["y"] - self.y_pos), radius, radius * 0.18)

    def _draw_laser_bolts_and_sparks(self, painter: QPainter):
        for b in self.laser_bolts:
            painter.save()
            painter.translate(b["x"] - self.x_pos, b["y"] - self.y_pos)
            painter.rotate(b["angle"])
            painter.setPen(
                QPen(QColor("#ef4444"), 6.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            )
            painter.drawLine(-18, 0, 12, 0)
            painter.setPen(
                QPen(QColor("#ffffff"), 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            )
            painter.drawLine(-12, 0, 10, 0)
            painter.restore()

        painter.setPen(Qt.PenStyle.NoPen)
        for d in self.debris:
            color = QColor(d["color"])
            color.setAlpha(int(255 * clamp(d["life"] / 0.5, 0.0, 1.0)))
            painter.save()
            painter.translate(d["x"] - self.x_pos, d["y"] - self.y_pos)
            painter.rotate(d["angle"])
            painter.setBrush(QBrush(color))
            s = d["size"]
            painter.drawRoundedRect(QRectF(-s / 2, -s / 2, s, s * 0.8), 1.5, 1.5)
            painter.restore()

        for s in self.hit_sparks:
            alpha = int(clamp(s["life"] * 700, 30, 255))
            painter.setBrush(QBrush(QColor(251, 146, 60, alpha)))
            painter.drawEllipse(QPointF(s["x"] - self.x_pos, s["y"] - self.y_pos), 3, 3)

    def _draw_articulated_hand(
        self, painter: QPainter, x: float, y: float, pointing: bool = False, fist: bool = False
    ):
        ink = QPen(QColor("#0f172a"), 2.0)
        painter.save()
        painter.translate(int(round(x)), int(round(y)))
        painter.setPen(ink)
        painter.setBrush(QBrush(QColor("#1e293b")))
        if fist:
            painter.drawRoundedRect(-9, -8, 18, 16, 6, 6)
            painter.setBrush(QBrush(QColor("#f97316")))
            painter.drawEllipse(-3, -3, 6, 6)
        else:
            painter.drawRoundedRect(-7, -6, 14, 13, 5, 5)
            painter.setBrush(QBrush(QColor("#22d3ee")))
            painter.drawEllipse(-2, -2, 4, 4)
            if pointing:
                painter.setBrush(QBrush(QColor("#0f172a")))
                painter.drawRoundedRect(1, -15, 5, 11, 2, 2)
        painter.restore()

    def _draw_chibi_robot(self, painter: QPainter):
        ink = QPen(
            QColor("#1e293b"),
            2.4,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        shell = QBrush(self._shell_grad())
        joint = QBrush(QColor("#1e293b"))
        glow = self._visor_glow()
        p = self.pose

        is_flying = self.state in (*FLIGHT_STATES, "return_flight")
        thrusting = is_flying or self.state in ("land", "charge")
        is_fighting = self.state in ("fight", "punch")

        painter.save()
        self._apply_body_transform(painter, include_offset=False)

        # Dual rocket boosters (ride with the torso)
        for side in (-1, 1):
            bx = side * 22 + p["dx"]
            by = 24 + p["dy"]
            painter.save()
            painter.translate(bx, by)
            painter.setPen(ink)
            painter.setBrush(QBrush(QColor("#334155")))
            painter.drawRoundedRect(-7, -4, 14, 14, 4, 4)
            if thrusting:
                plume_len = 16.0 + 18.0 * max(0.35, self.thrust_level)
                self._draw_rocket_plume(painter, 0, 10, plume_len)
            painter.restore()

        # Legs & boots: placed by the gait, independent of torso bob
        for side in (-1, 1):
            foot_x = p["rx"] if side == 1 else p["lx"]
            foot_y = p["ry"] if side == 1 else p["ly"]
            if self.state in AIR_STATES:
                foot_y += p["dy"]
            painter.save()
            painter.translate(QPointF(side * 15 + foot_x, 28 + foot_y))
            painter.setPen(ink)
            painter.setBrush(joint)
            painter.drawRoundedRect(-6, -6, 12, 14, 4, 4)
            painter.setBrush(shell)
            painter.drawRoundedRect(-12, 6, 24, 16, 8, 8)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(glow))
            painter.drawRoundedRect(-7, 17, 14, 4, 2, 2)
            painter.restore()

        # Upper body follows the pose (squash/stretch around the hips)
        painter.translate(p["dx"], p["dy"] + 28)
        painter.scale(p["sx"], p["sy"])
        painter.translate(0, -28)

        # Torso
        painter.setPen(ink)
        painter.setBrush(shell)
        torso = QPainterPath()
        torso.moveTo(-24, -4)
        torso.quadTo(0, -14, 24, -4)
        torso.quadTo(28, 22, 0, 28)
        torso.quadTo(-28, 22, -24, -4)
        painter.drawPath(torso)
        painter.setBrush(QBrush(QColor("#0f172a")))
        painter.drawEllipse(-5, 14, 10, 10)
        painter.setBrush(QBrush(glow))
        painter.drawEllipse(-2, 16, 5, 5)

        # Arms
        for side, angle, ext, shift in (
            (-1, p["la"], p["le"], p["ls"]),
            (1, p["ra"], p["re"], p["rs"]),
        ):
            painter.save()
            painter.translate(QPointF(side * 26 + shift, 2))
            painter.rotate(angle)
            painter.setPen(ink)
            painter.setBrush(joint)
            painter.drawRoundedRect(QRectF(-6, -4, 12, max(16.0, 20 + ext)), 5, 5)
            painter.setBrush(shell)
            painter.drawRoundedRect(-8, 8, 16, 14, 6, 6)
            self._draw_articulated_hand(
                painter,
                0,
                25 + ext,
                pointing=(self.state == "gesture" and side == -1),
                fist=is_fighting,
            )
            painter.restore()

        # Combat slash arc at the point of impact
        if self.state == "fight" and self.slash_time > 0:
            sx, sy = self.slash_point
            painter.setPen(QPen(QColor("#fb923c"), 3.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawArc(QRectF(sx - 40, sy - 24, 44, 48), -65 * 16, 130 * 16)

        # Compensate for horizontal body mirroring so gaze always tracks the mouse in screen space
        eff_yaw = self.look_yaw * float(self.direction)

        # Head dome & glowing visor
        head_dx = eff_yaw * 9.0
        head_dy = self.look_pitch * 5.0 - 30.0 + p["head"]
        painter.save()
        painter.translate(QPointF(head_dx, head_dy))
        painter.rotate(eff_yaw * 16.0 - p["rot"] * 0.45)  # head stays level

        for side in (-1, 1):
            painter.setPen(ink)
            painter.setBrush(QBrush(QColor("#1e293b")))
            painter.drawEllipse(side * 33 - 6, -8, 12, 20)
            painter.setBrush(QBrush(glow))
            painter.drawEllipse(side * 33 - 3, -2, 5, 8)

        painter.setPen(ink)
        painter.setBrush(shell)
        painter.drawEllipse(-36, -34, 72, 62)

        visor_shift = int(round(eff_yaw * 5.5))
        painter.setPen(QPen(QColor("#0f172a"), 2.2))
        painter.setBrush(QBrush(QColor("#0f172a")))
        visor = QPainterPath()
        visor.moveTo(-27 + visor_shift, -14)
        visor.quadTo(visor_shift, -21, 27 + visor_shift, -14)
        visor.quadTo(30 + visor_shift, 8, visor_shift, 14)
        visor.quadTo(-30 + visor_shift, 8, -27 + visor_shift, -14)
        painter.drawPath(visor)

        ex_off = eff_yaw * 7.5
        ey_off = self.look_pitch * 4.5 - 1.0
        blinking = self.state == "standby" and (self.frame % 60 < 8)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(glow))
        for side in (-1, 1):
            ex = side * 12.0 + ex_off
            if blinking:
                painter.drawRect(int(ex - 6), int(ey_off), 12, 2)
            else:
                painter.drawEllipse(int(ex - 6.5), int(ey_off - 6.5), 13, 13)
                painter.setBrush(QBrush(QColor("#e0f2fe")))
                painter.drawEllipse(int(ex - 3.5), int(ey_off - 4.5), 5, 5)
                painter.setBrush(QBrush(glow))

        painter.restore()
        painter.restore()
        self._draw_hand_beam(painter)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    robot = DesktopRobot()
    robot.show()
    sys.exit(app.exec())