from pathlib import Path
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap


ROBOT_STATES = (
    "standby",
    "walk",
    "fly",
    "laser_fly",
    "takeoff",
    "land",
    "gesture",
    "fight",
    "punch",
    "laser",
    "charge",
    "alert",
    "thrown",
    "return_flight",
)

ROBOT_PARTS = ("shadow", "wing_l", "wing_r", "body", "head")


class RobotSpriteSheet:
    def __init__(
        self,
        sheet_path: str = "assets/robot_sheet.png",
        parts_dir: str = "assets/robot_parts",
        frame_w: int = 64,
        frame_h: int = 64,
        cols: int = 4,
        scale_to: int = 180,
    ):
        self.frame_w = frame_w
        self.frame_h = frame_h
        self.cols = cols
        self.scale_to = scale_to
        self.animations: dict[str, list[QPixmap]] = {
            state: [] for state in ROBOT_STATES
        }
        self.parts: dict[str, QPixmap] = {}
        self.has_parts = self._load_parts(Path(parts_dir))
        self.loaded = self._load_sheet(Path(sheet_path))

    def _load_parts(self, folder: Path) -> bool:
        if not folder.exists():
            return False
        loaded_any = False
        for name in ROBOT_PARTS:
            p = folder / f"{name}.png"
            if p.exists():
                pm = QPixmap(str(p))
                if not pm.isNull():
                    self.parts[name] = pm.scaled(
                        self.scale_to,
                        self.scale_to,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    loaded_any = True
        return loaded_any and ("body" in self.parts or "head" in self.parts)

    def _load_sheet(self, path: Path) -> bool:
        if not path.exists():
            return False
        sheet = QPixmap(str(path))
        if sheet.isNull():
            return False

        for row_idx, state in enumerate(ROBOT_STATES):
            y = row_idx * self.frame_h
            if y + self.frame_h > sheet.height():
                break
            for col_idx in range(self.cols):
                x = col_idx * self.frame_w
                if x + self.frame_w > sheet.width():
                    break
                frame = sheet.copy(x, y, self.frame_w, self.frame_h)
                if not frame.isNull():
                    self.animations[state].append(
                        frame.scaled(
                            self.scale_to,
                            self.scale_to,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    )
        return any(self.animations.values())

    def get_frame(self, state: str, index: int) -> QPixmap | None:
        frames = self.animations.get(state)
        if not frames:
            frames = self.animations.get("standby") or next(
                (v for v in self.animations.values() if v), None
            )
        if not frames:
            return None
        return frames[index % len(frames)]


# Backward-compatible alias for imports expecting OwlSpriteSheet
OwlSpriteSheet = RobotSpriteSheet
