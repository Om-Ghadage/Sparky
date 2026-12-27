import hashlib
import os
import time
from collections import defaultdict
from pathlib import Path
from send2trash import send2trash

TEMP_EXTENSIONS = {".tmp", ".log", ".bak", ".old", ".cache", ".dmp"}
MIN_AGE_DAYS = 7

BLOCKED_NAMES = {
    "windows",
    "system32",
    "program files",
    "program files (x86)",
    "appdata",
    ".git",
    "node_modules",
    "__pycache__",
}


def get_safe_roots() -> list[Path]:
    home = Path.home()
    candidates = [
        home / "Downloads",
        home / "Desktop",
        home / "Documents",
    ]
    for env_var in ("OneDriveConsumer", "OneDriveCommercial", "OneDrive"):
        onedrive = os.environ.get(env_var)
        if onedrive:
            od_path = Path(onedrive)
            candidates.extend([
                od_path / "Downloads",
                od_path / "Desktop",
                od_path / "Documents",
            ])
    temp_dir = os.environ.get("TEMP")
    if temp_dir:
        candidates.append(Path(temp_dir))

    roots: list[Path] = []
    seen: set[str] = set()
    for r in candidates:
        if not r.exists():
            continue
        key = str(r.resolve()).lower()
        if key not in seen:
            seen.add(key)
            roots.append(r)
    return roots


def file_hash(path: Path, chunk_size: int = 65536) -> str | None:
    hasher = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(chunk_size):
                hasher.update(chunk)
        return hasher.hexdigest()
    except (OSError, PermissionError):
        return None


def get_folder_size(folder: Path) -> int:
    total = 0
    try:
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = [d for d in dirnames if d.lower() not in BLOCKED_NAMES]
            for name in filenames:
                try:
                    total += (Path(dirpath) / name).stat().st_size
                except (OSError, PermissionError):
                    continue
    except (OSError, PermissionError):
        pass
    return total


def scan_files(max_size_bytes: int | None = None, include_small_folders: bool = False) -> dict:
    """Returns {'temp': [(path, size), ...], 'duplicates': [(path, size, original_path), ...], 'small_folders': [(path, size), ...], 'empty': [(path, 0), ...]}.

    If max_size_bytes is set, any file/folder with size <= max_size_bytes is included in
    small/below-threshold checks (and duplicate scanning is no longer restricted to >= 1024 bytes).
    """
    now = time.time()
    min_age_seconds = MIN_AGE_DAYS * 86400

    temp_files: list[tuple[str, int]] = []
    small_files: list[tuple[str, int]] = []
    small_folders: list[tuple[str, int]] = []
    empty_items: list[tuple[str, int]] = []
    size_map: dict[int, list[Path]] = defaultdict(list)

    for root in get_safe_roots():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in BLOCKED_NAMES]
            current_dir = Path(dirpath)

            if current_dir != root:
                folder_size = get_folder_size(current_dir)
                if folder_size == 0:
                    empty_items.append((str(current_dir), 0))
                if include_small_folders and max_size_bytes is not None and folder_size <= max_size_bytes:
                    small_folders.append((str(current_dir), folder_size))

            for name in filenames:
                path = current_dir / name
                try:
                    stat = path.stat()
                except (OSError, PermissionError):
                    continue

                if stat.st_size == 0:
                    empty_items.append((str(path), 0))

                if (
                    path.suffix.lower() in TEMP_EXTENSIONS
                    and (now - stat.st_mtime) > min_age_seconds
                ):
                    temp_files.append((str(path), stat.st_size))
                    continue

                if max_size_bytes is not None and stat.st_size <= max_size_bytes:
                    small_files.append((str(path), stat.st_size))

                # Scan duplicates across all non-empty sizes (no 1024-byte floor)
                if stat.st_size > 0:
                    size_map[stat.st_size].append(path)

    duplicates: list[tuple[str, int, str]] = []
    for size, paths in size_map.items():
        if len(paths) < 2:
            continue
        seen_hashes: dict[str, Path] = {}
        for p in sorted(paths, key=lambda x: x.stat().st_mtime):
            h = file_hash(p)
            if not h:
                continue
            if h in seen_hashes:
                duplicates.append((str(p), size, str(seen_hashes[h])))
            else:
                seen_hashes[h] = p

    return {
        "temp": temp_files,
        "duplicates": duplicates,
        "small": small_files,
        "small_folders": small_folders,
        "empty": empty_items,
    }


def move_to_trash(paths: list[str]) -> tuple[int, list[str]]:
    deleted = 0
    errors: list[str] = []
    for p in paths:
        try:
            send2trash(p)
            deleted += 1
        except Exception as e:
            errors.append(f"{p}: {e}")
    return deleted, errors
