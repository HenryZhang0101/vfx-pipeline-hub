"""Domain model representing a versioned media or asset item inside a Shot."""

import os
import re
from datetime import datetime
from typing import Any, Dict, Iterator, Optional, Tuple

from config import DEFAULT_START_FRAME
from core.timecode import format_shot_id, split_shot_id


def make_media_key(
    shot_id: str,
    category: str,
    identifier: str,
    version: str,
    variation: str = "",
) -> str:
    """Canonical, OS-independent key identifying a media/asset version (and optional variation) within a Project."""
    sid = (shot_id or "").strip()
    cat = (category or "media").strip().lower()
    ident = (identifier or "").strip()
    ver = (version or "v0001").strip().lower()
    var = (variation or "").strip().lower()
    if var:
        return f"{sid}|{cat}|{ident}|{ver}|{var}"
    return f"{sid}|{cat}|{ident}|{ver}"


def format_mtime(mtime: float) -> str:
    """Format a POSIX timestamp as 'YYYY-MM-DD HH:MM' (empty string if invalid/zero)."""
    if not mtime or mtime <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(mtime)).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


class MediaItem:
    """
    Represents a versioned media or 3D asset entry belonging to a Shot
    (<vfx_root>/<SEQ>/<SHOT>/<category>/<identifier>/<version>/).

    Mirrors the Shot domain model while providing lightweight dict-like access
    (get, __getitem__, __setitem__, __contains__) for backwards compatibility
    with existing callers.
    """

    def __init__(
        self,
        shot_id: str = "",
        seq: str = "",
        shot: str = "",
        category: str = "media",
        identifier: str = "plate",
        version: str = "v0001",
        version_dir: str = "",
        folder_path: str = "",
        first_file_path: str = "",
        display_file: str = "",
        nuke_pattern: str = "",
        ext: str = "",
        is_sequence: bool = False,
        is_playable: bool = False,
        start_frame: int = DEFAULT_START_FRAME,
        end_frame: int = DEFAULT_START_FRAME,
        frame_count: int = 1,
        variation: str = "",
        aov: str = "",
        thumb_path: str = "",
        has_thumb: Optional[bool] = None,
        mtime: float = 0.0,
        modified_at: str = "",
        file_size: int = 0,
        color: str = "",
        notes: str = "",
        original_name: str = "",
        source_version: str = "",
        client_version: str = "",
        delivery_name: str = "",
        ingest_method: str = "",
        resolution: str = "",
        fps: float = 0.0,
        codec: str = "",
        color_space: str = "",
        artist: str = "",
        custom_fields: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        if not shot_id and (seq or shot):
            shot_id = format_shot_id(seq, shot)
        self.shot_id = (shot_id or "").strip()
        if seq and not self.shot_id:
            self.seq = seq
        if shot and not self.shot_id:
            self.shot = shot

        self.category = (category or "media").strip().lower()
        self.identifier = (identifier or "").strip()
        self.version = (version or "v0001").strip()
        self.version_dir = os.path.normpath(version_dir) if version_dir else ""
        self.folder_path = os.path.normpath(folder_path) if folder_path else self.version_dir
        self.first_file_path = os.path.normpath(first_file_path) if first_file_path else ""
        self.display_file = display_file or ""
        self.nuke_pattern = nuke_pattern or ""
        self.ext = (ext or "").lower()
        self.is_sequence = bool(is_sequence)
        self.is_playable = bool(is_playable)
        self.start_frame = int(start_frame) if start_frame is not None else DEFAULT_START_FRAME
        self.end_frame = int(end_frame) if end_frame is not None else self.start_frame
        self.frame_count = max(1, int(frame_count)) if frame_count else 1
        var_val = (variation or aov or "").strip()
        self._variation = var_val
        self.thumb_path = thumb_path or ""
        if has_thumb is None:
            self.has_thumb = bool(self.thumb_path and os.path.isfile(self.thumb_path))
        else:
            self.has_thumb = bool(has_thumb)

        try:
            self.mtime = float(mtime) if mtime else 0.0
        except (TypeError, ValueError):
            self.mtime = 0.0
        self.modified_at = (modified_at or "").strip() or format_mtime(self.mtime)
        try:
            self.file_size = max(0, int(file_size)) if file_size else 0
        except (TypeError, ValueError):
            self.file_size = 0

        self.color = (color or "").strip()
        self.notes = (notes or "").strip()
        self.original_name = (original_name or "").strip()
        self.source_version = (source_version or "").strip()
        self.client_version = (client_version or "").strip()
        self.delivery_name = (delivery_name or "").strip()
        self.ingest_method = (ingest_method or "").strip()
        self.resolution = (resolution or "").strip()
        try:
            self.fps = float(fps) if fps else 0.0
        except (TypeError, ValueError):
            self.fps = 0.0
        self.codec = (codec or "").strip()
        self.color_space = (color_space or "").strip()
        self.artist = (artist or "").strip()
        self.custom_fields: Dict[str, Any] = dict(custom_fields) if isinstance(custom_fields, dict) else {}

    @property
    def seq(self) -> str:
        s, _ = split_shot_id(self.shot_id)
        return s

    @seq.setter
    def seq(self, val: str) -> None:
        _, sh = split_shot_id(self.shot_id)
        self.shot_id = format_shot_id(val, sh)

    @property
    def shot(self) -> str:
        _, sh = split_shot_id(self.shot_id)
        return sh

    @shot.setter
    def shot(self, val: str) -> None:
        s, _ = split_shot_id(self.shot_id)
        self.shot_id = format_shot_id(s, val)

    @property
    def variation(self) -> str:
        return self._variation

    @variation.setter
    def variation(self, val: str) -> None:
        self._variation = str(val or "").strip()

    @property
    def aov(self) -> str:
        """Backwards-compatible alias for `variation`."""
        return self._variation

    @aov.setter
    def aov(self, val: str) -> None:
        self._variation = str(val or "").strip()

    @property
    def is_primary(self) -> bool:
        """True when this item is the primary master stream at the version root (no variation)."""
        return not bool(self._variation)

    @property
    def media_key(self) -> str:
        return make_media_key(self.shot_id, self.category, self.identifier, self.version, self._variation)

    @property
    def group_key(self) -> Tuple[str, str, str, str]:
        """Grouping key for identifying the latest version per (shot, category, identifier, variation)."""
        return (self.shot_id.lower(), self.category.lower(), self.identifier.lower(), self._variation.lower())

    @property
    def version_num(self) -> int:
        m = re.search(r"(\d+)", self.version or "")
        return int(m.group(1)) if m else 0

    @property
    def label(self) -> str:
        if self._variation:
            return f"[{self.category}] {self.identifier}/{self._variation} / {self.version}"
        return f"[{self.category}] {self.identifier} / {self.version}"

    @property
    def range_display(self) -> str:
        if self.is_sequence:
            return f"{self.start_frame}–{self.end_frame} ({self.frame_count}f)"
        return "Single File"

    def matches_filter(
        self,
        category_filter: str = "all",
        identifier_filter: str = "all",
        color_filter: str = "all",
        search_text: str = "",
    ) -> bool:
        """Checks if this media item matches the MediaManagerPanel filters and search query."""
        cat = (category_filter or "all").strip().lower()
        if cat and cat != "all" and self.category.lower() != cat:
            return False

        ident = (identifier_filter or "all").strip().lower()
        if ident and ident != "all" and self.identifier.lower() != ident:
            return False

        col = (color_filter or "all").strip().lower()
        if col and col != "all":
            if col == "none":
                if self.color:
                    return False
            elif self.color.lower() != col:
                return False

        if search_text:
            q = search_text.lower().strip()
            haystack = (
                f"{self.shot_id} {self.category} {self.identifier} {self._variation} "
                f"{self.version} {self.display_file} {self.ext} {self.notes} "
                f"{self.original_name} {self.delivery_name} {self.client_version}"
            ).lower()
            if q not in haystack:
                return False

        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "shot": self.shot,
            "shot_id": self.shot_id,
            "category": self.category,
            "identifier": self.identifier,
            "version": self.version,
            "version_dir": self.version_dir,
            "folder_path": self.folder_path,
            "first_file_path": self.first_file_path,
            "display_file": self.display_file,
            "nuke_pattern": self.nuke_pattern,
            "ext": self.ext,
            "is_sequence": self.is_sequence,
            "is_playable": self.is_playable,
            "start_frame": self.start_frame,
            "end_frame": self.end_frame,
            "frame_count": self.frame_count,
            "variation": self._variation,
            "aov": self._variation,
            "label": self.label,
            "thumb_path": self.thumb_path,
            "has_thumb": self.has_thumb,
            "mtime": self.mtime,
            "modified_at": self.modified_at,
            "file_size": self.file_size,
            "color": self.color,
            "notes": self.notes,
            "original_name": self.original_name,
            "source_version": self.source_version,
            "client_version": self.client_version,
            "delivery_name": self.delivery_name,
            "ingest_method": self.ingest_method,
            "resolution": self.resolution,
            "fps": self.fps,
            "codec": self.codec,
            "color_space": self.color_space,
            "artist": self.artist,
            "custom_fields": dict(self.custom_fields),
            "media_key": self.media_key,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MediaItem":
        if isinstance(d, cls):
            return d
        return cls(**d)

    # Lightweight dict-compatibility protocol for legacy callers (e.g. thumbnails, controllers, Resolve UI)
    _DICT_KEYS = (
        "seq",
        "shot",
        "shot_id",
        "category",
        "identifier",
        "version",
        "version_dir",
        "folder_path",
        "first_file_path",
        "display_file",
        "nuke_pattern",
        "ext",
        "is_sequence",
        "is_playable",
        "start_frame",
        "end_frame",
        "frame_count",
        "variation",
        "aov",
        "label",
        "thumb_path",
        "has_thumb",
        "mtime",
        "modified_at",
        "file_size",
        "color",
        "notes",
        "original_name",
        "source_version",
        "client_version",
        "delivery_name",
        "ingest_method",
        "resolution",
        "fps",
        "codec",
        "color_space",
        "artist",
        "custom_fields",
        "media_key",
    )

    def __getitem__(self, key: str) -> Any:
        if key in self._DICT_KEYS:
            return getattr(self, key)
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self._DICT_KEYS and key not in ("label", "media_key"):
            setattr(self, key, value)
        else:
            raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._DICT_KEYS:
            return getattr(self, key)
        return default

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self._DICT_KEYS

    def keys(self):
        return self._DICT_KEYS

    def items(self):
        return self.to_dict().items()

    def __iter__(self) -> Iterator[str]:
        return iter(self._DICT_KEYS)

    def __repr__(self) -> str:
        return f"MediaItem({self.shot_id!r}, {self.category!r}, {self.identifier!r}, {self.version!r})"
