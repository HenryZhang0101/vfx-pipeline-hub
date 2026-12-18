"""Embeddable Multi-Media Batch Ingest widget for Project Manager, MediaIngestDialog, and Resolve UI."""

from concurrent.futures import ThreadPoolExecutor
import copy
from dataclasses import dataclass, field
import itertools
import os
import queue
import re
import shutil
import threading
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from qtpy.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from qtpy.QtGui import QColor, QFont, QKeySequence
from qtpy.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QShortcut,
    QSpinBox,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from config import (
    DEFAULT_HANDLES,
    DEFAULT_START_FRAME,
    get_default_artist_name,
    get_default_ingest_method,
    load_user_settings,
    open_path_in_os,
    set_default_ingest_method,
)
from core.models import Project
from core.storage import MEDIA_META_FILENAME, ProjectRepository
from core.thumbnails import (
    generate_media_thumbnail,
    generate_shot_thumbnail,
    get_shot_thumbnail_path,
)
from core.timecode import format_shot_id, split_shot_id
from tools.media_ingester import (
    MediaIngesterTool,
    format_file_size,
    normalize_version_str,
    sanitize_filename_stem,
    sanitize_path_token,
)
from ui.theme import DEFAULT_ACCENT_COLOR, UI_FONT_FAMILY, get_active_stylesheet
from ui.widgets.drop_overlay import (
    DropOverlayWidget,
    extract_local_drop_paths,
    has_local_drop_paths,
)
from ui.widgets.thumbnail_worker import clear_thumbnail_pixmap_cache


_HEADERS = (
    "",
    "Source",
    "Specs",
    "Seq",
    "Shot",
    "Cat",
    "Identifier",
    "Variation",
    "Version",
    "Output Name",
    "Method",
    "Status",
)

_COL_INCLUDE = 0
_COL_SOURCE = 1
_COL_SPECS = 2
_COL_SEQ = 3
_COL_SHOT = 4
_COL_CATEGORY = 5
_COL_IDENTIFIER = 6
_COL_VARIATION = 7
_COL_VERSION = 8
_COL_OUTPUT = 9
_COL_METHOD = 10
_COL_STATUS = 11

_EDITABLE_TEXT_COLS = frozenset({_COL_SEQ, _COL_SHOT, _COL_VERSION, _COL_OUTPUT})
_DROPDOWN_COLS = frozenset({_COL_CATEGORY, _COL_IDENTIFIER, _COL_VARIATION, _COL_METHOD})

_COLOR_TEXT = QColor("#E3E2E0")
_COLOR_MUTED = QColor("#9B9A97")
_COLOR_READY = QColor("#98c379")
_COLOR_DONE = QColor("#4DAB9A")
_COLOR_NEW_SHOT = QColor("#61afef")
_COLOR_WARN = QColor("#e5c07b")
_COLOR_ERROR = QColor("#e06c75")
_COLOR_CUSTOM_NAME = QColor("#7cc4fa")

_FONT_BOLD: Optional[QFont] = None
_FONT_ITALIC: Optional[QFont] = None


def _font_bold() -> QFont:
    global _FONT_BOLD
    if _FONT_BOLD is None:
        _FONT_BOLD = QFont(UI_FONT_FAMILY, 9, QFont.DemiBold)
    return _FONT_BOLD


def _font_italic() -> QFont:
    global _FONT_ITALIC
    if _FONT_ITALIC is None:
        _FONT_ITALIC = QFont(UI_FONT_FAMILY, 9)
        _FONT_ITALIC.setItalic(True)
    return _FONT_ITALIC


@dataclass
class IngestQueueRow:
    """Mutable model record representing one discovered media/asset source in the ingest table."""

    uid: int
    source_info: Dict[str, Any]
    source_key: Tuple[str, str]
    included: bool = True
    seq: str = ""
    shot: str = ""
    category: str = "media"
    identifier: str = "plate"
    variation: str = ""
    version: str = "v0001"
    version_detected: bool = False
    version_user_edited: bool = False
    method: str = "copy"
    hardlink_supported: bool = False
    custom_output_stem: str = ""
    probing: bool = True
    # Validation & live execution state
    is_new_shot: bool = False
    target_dir: str = ""
    output_display: str = ""
    state: str = "ready"  # ready|new_shot|exists|duplicate|same_source|needs_shot|ingesting|done|failed|cancelled
    status_text: str = "Ready"
    status_detail: str = ""
    progress_pct: int = 0
    _extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def shot_id(self) -> str:
        if not self.seq or not self.shot:
            return ""
        return format_shot_id(self.seq, self.shot)

    @property
    def ext(self) -> str:
        return str(self.source_info.get("ext") or "")

    @property
    def total_size(self) -> int:
        return int(self.source_info.get("total_size") or 0)


# =============================================================================
# BACKGROUND WORKERS (FIFO DISCOVERY, CONCURRENT PROBE, BATCH INGEST)
# =============================================================================


class _MediaDiscoveryWorker(QThread):
    """
    Persistent FIFO-queued background worker that runs MediaIngesterTool.discover_media_sources().
    Rapid back-to-back drag-and-drop batches are queued cleanly so earlier drops are never lost.
    """

    scan_started = Signal(int)  # queued_count
    scan_progress = Signal(int, str)  # found_count, current_folder
    batch_discovered = Signal(list, str)  # discovered_items, fallback_shot_id
    scan_idle = Signal()

    def __init__(self, ingester: MediaIngesterTool, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.ingester = ingester
        self._queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._cancel_batch_event = threading.Event()
        self._active = False
        self._lock = threading.Lock()

    def enqueue_scan(
        self,
        paths: Sequence[str],
        recursive: bool,
        existing_shot_ids: Sequence[str],
        existing_sequences: Sequence[str],
        default_shot_id: str,
        vfx_root: str,
        preferred_method: str,
    ) -> None:
        if self._stop_event.is_set() or not paths:
            return
        job = {
            "paths": list(paths),
            "recursive": bool(recursive),
            "existing_shot_ids": list(existing_shot_ids),
            "existing_sequences": list(existing_sequences),
            "default_shot_id": str(default_shot_id or ""),
            "vfx_root": str(vfx_root or ""),
            "preferred_method": str(preferred_method or ""),
        }
        self._queue.put(job)
        self.scan_started.emit(self._queue.qsize())

    def cancel_pending(self) -> None:
        """Cancels current scan and drains queued scans (e.g. on Clear All)."""
        self._cancel_batch_event.set()
        while True:
            try:
                item = self._queue.get_nowait()
                if item is None:
                    self._queue.put(None)
                    break
            except queue.Empty:
                break

    def request_stop(self) -> None:
        self._stop_event.set()
        self._cancel_batch_event.set()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put(None)

    def run(self) -> None:
        while not self._stop_event.is_set():
            job = self._queue.get()
            if job is None or self._stop_event.is_set():
                break

            self._cancel_batch_event.clear()
            with self._lock:
                self._active = True

            def _cancel_check() -> bool:
                return self._stop_event.is_set() or self._cancel_batch_event.is_set()

            def _on_progress(count: int, cur_dir: str) -> None:
                if not _cancel_check():
                    self.scan_progress.emit(count, cur_dir)

            try:
                items = self.ingester.discover_media_sources(
                    input_paths=job["paths"],
                    recursive=job["recursive"],
                    probe_metadata=False,
                    existing_shot_ids=job["existing_shot_ids"],
                    existing_sequences=job["existing_sequences"],
                    default_shot_id=job["default_shot_id"],
                    vfx_root=job["vfx_root"],
                    preferred_method=job["preferred_method"],
                    cancel_check=_cancel_check,
                    progress_callback=_on_progress,
                )
            except Exception as e:
                print(f"Warning during media discovery: {e}")
                items = []

            with self._lock:
                self._active = False

            if not _cancel_check():
                self.batch_discovered.emit(items, job["default_shot_id"])

            if self._queue.empty() and not self._stop_event.is_set():
                self.scan_idle.emit()


class _MetadataProbeWorker(QThread):
    """Background worker probing newly queued media items concurrently via ffprobe / PNG headers."""

    row_probed = Signal(int, dict)  # row_uid, probed_meta

    def __init__(self, ingester: MediaIngesterTool, max_workers: int = 4, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.ingester = ingester
        self._max_workers = max(1, int(max_workers))
        self._queue: "queue.Queue[Optional[Tuple[int, Dict[str, Any]]]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._gen_lock = threading.Lock()
        self._generation = 0

    def enqueue_items(self, items: Sequence[Tuple[int, Dict[str, Any]]]) -> None:
        if self._stop_event.is_set():
            return
        with self._gen_lock:
            gen = self._generation
        for uid, src_info in items:
            self._queue.put((gen, uid, copy.deepcopy(src_info)))

    def clear_pending(self) -> None:
        with self._gen_lock:
            self._generation += 1
        while True:
            try:
                item = self._queue.get_nowait()
                if item is None:
                    self._queue.put(None)
                    break
            except queue.Empty:
                break

    def request_stop(self) -> None:
        self._stop_event.set()
        self.clear_pending()
        self._queue.put(None)

    def _is_stale(self, gen: int) -> bool:
        with self._gen_lock:
            return self._stop_event.is_set() or gen != self._generation

    def run(self) -> None:
        sem = threading.Semaphore(self._max_workers)
        with ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="ingest_probe") as pool:
            while not self._stop_event.is_set():
                payload = self._queue.get()
                if payload is None or self._stop_event.is_set():
                    break
                gen, uid, src_info = payload
                if self._is_stale(gen):
                    continue
                sem.acquire()
                if self._is_stale(gen):
                    sem.release()
                    continue

                def _run_probe(g=gen, row_uid=uid, info=src_info):
                    try:
                        if self._is_stale(g):
                            return
                        meta = self.ingester.probe_source_item(info)
                        if not self._is_stale(g):
                            self.row_probed.emit(row_uid, meta)
                    except Exception:
                        if not self._is_stale(g):
                            self.row_probed.emit(row_uid, {})
                    finally:
                        sem.release()

                pool.submit(_run_probe)


class _BatchMediaIngestWorker(QThread):
    """Sequential background worker executing queued ingests + generating thumbnails without UI freeze."""

    item_started = Signal(int, int, int)  # row_uid, idx, total
    item_progress = Signal(int, int, str)  # row_uid, permille, label
    item_finished = Signal(int, bool, str, str, str, list, dict)  # uid, ok, msg, norm_id, target_dir, thumbs, job
    batch_finished = Signal(int, int, list, bool)  # success_count, fail_count, ingested_shot_ids, cancelled

    def __init__(
        self,
        ingester: MediaIngesterTool,
        project: Project,
        repo: ProjectRepository,
        jobs: List[Dict[str, Any]],
        renumber: bool,
        target_start_frame: int,
        artist: str = "",
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self.ingester = ingester
        self.project = project
        self.repo = repo
        self.jobs = [copy.deepcopy(j) for j in jobs]
        self.renumber = bool(renumber)
        self.target_start_frame = int(target_start_frame)
        self.artist = (artist or get_default_artist_name()).strip()
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        total = len(self.jobs)
        success_count = 0
        fail_count = 0
        ingested_shot_ids: List[str] = []

        for idx, job in enumerate(self.jobs):
            if self._cancel_event.is_set():
                break

            uid = int(job["uid"])
            seq = job["seq"]
            shot = job["shot"]
            norm_id = job["norm_id"]
            category = job["category"]
            identifier = job["identifier"]
            variation = job.get("variation", "")
            version = job["version"]
            mode = job["mode"]
            custom_base_name = job.get("custom_base_name", "")
            clean_overwrite = bool(job.get("clean_overwrite", False))
            source_info = job["source_info"]

            self.item_started.emit(uid, idx, total)

            # Ensure resolution/fps/frame_count are probed even if user clicked Start before background probe finished
            if category == "media" and not source_info.get("resolution"):
                try:
                    probed_now = self.ingester.probe_source_item(source_info)
                    if probed_now:
                        source_info.update(probed_now)
                        job["source_info"] = source_info
                except Exception:
                    pass

            def _on_prog(done: int, tot: int, label: str, _uid: int = uid) -> None:
                permille = int((done * 1000) // max(1, tot)) if tot > 0 else 0
                self.item_progress.emit(_uid, min(1000, max(0, permille)), label)

            ok, msg, target_dir = self.ingester.ingest_to_shot(
                vfx_root=self.project.vfx_root,
                seq=seq,
                shot=shot,
                source_info=source_info,
                category=category,
                identifier=identifier,
                version=version,
                mode=mode,
                renumber_to_start_frame=self.renumber,
                target_start_frame=self.target_start_frame,
                progress_callback=_on_prog,
                cancel_check=self._cancel_event.is_set,
                variation=variation,
                custom_base_name=custom_base_name,
                clean_target_on_overwrite=clean_overwrite,
                write_metadata=True,
                artist=self.artist,
            )

            thumb_paths: List[str] = []
            if ok and not self._cancel_event.is_set():
                self.item_progress.emit(uid, 995, "Generating thumbnails...")
                try:
                    inspected = self.repo.inspect_media_folder(target_dir)
                    if inspected and inspected.get("is_playable"):
                        v_dir = os.path.dirname(target_dir) if variation else target_dir
                        media_rec = {
                            "shot_id": norm_id,
                            "category": category,
                            "identifier": identifier,
                            "version": version,
                            "variation": variation,
                            "version_dir": os.path.normpath(v_dir),
                            "folder_path": os.path.normpath(target_dir),
                            **inspected,
                        }
                        media_thumb = generate_media_thumbnail(self.project, media_rec, force=True)
                        if media_thumb:
                            thumb_paths.append(media_thumb)
                        # Only auto-set missing shot thumbnail from primary media (not mattes/QCs)
                        if not variation:
                            sh_obj = self.project.get_shot(norm_id)
                            if sh_obj:
                                shot_png = get_shot_thumbnail_path(self.project, norm_id)
                                if not shot_png or not os.path.isfile(shot_png):
                                    gen_shot_png = generate_shot_thumbnail(
                                        self.project, self.repo, sh_obj, force=True, media_dict=media_rec
                                    )
                                    if gen_shot_png:
                                        thumb_paths.append(gen_shot_png)
                except Exception as e:
                    print(f"Warning generating thumbnail after ingest: {e}")

            if ok:
                success_count += 1
                if norm_id and norm_id not in ingested_shot_ids:
                    ingested_shot_ids.append(norm_id)
            elif not self._cancel_event.is_set():
                fail_count += 1

            self.item_finished.emit(uid, ok, msg, norm_id, target_dir, thumb_paths, job)
            if self._cancel_event.is_set():
                break

        self.batch_finished.emit(success_count, fail_count, ingested_shot_ids, self._cancel_event.is_set())


# =============================================================================
# TABLE MODEL & INLINE DELEGATE
# =============================================================================


class IngestQueueTableModel(QAbstractTableModel):
    """Virtualized editable table model for multi-media batch ingestion."""

    row_edited = Signal(int)

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._rows: List[IngestQueueRow] = []
        self._row_by_uid: Dict[int, int] = {}
        self._naming_mode: str = "pipeline"

    def set_naming_mode(self, mode: str) -> None:
        self._naming_mode = str(mode or "pipeline")

    def rows(self) -> List[IngestQueueRow]:
        return self._rows

    def row_at(self, row_idx: int) -> Optional[IngestQueueRow]:
        if 0 <= row_idx < len(self._rows):
            return self._rows[row_idx]
        return None

    def index_of_uid(self, uid: int) -> int:
        return self._row_by_uid.get(uid, -1)

    def _rebuild_uid_map(self) -> None:
        self._row_by_uid = {r.uid: i for i, r in enumerate(self._rows)}

    def append_rows(self, new_rows: List[IngestQueueRow]) -> None:
        if not new_rows:
            return
        start = len(self._rows)
        end = start + len(new_rows) - 1
        self.beginInsertRows(QModelIndex(), start, end)
        self._rows.extend(new_rows)
        self._rebuild_uid_map()
        self.endInsertRows()

    def remove_row_indices(self, indices: Sequence[int]) -> None:
        to_remove = sorted({i for i in indices if 0 <= i < len(self._rows)}, reverse=True)
        if not to_remove:
            return
        self.beginResetModel()
        for i in to_remove:
            self._rows.pop(i)
        self._rebuild_uid_map()
        self.endResetModel()

    def clear_all(self) -> None:
        if not self._rows:
            return
        self.beginResetModel()
        self._rows.clear()
        self._row_by_uid.clear()
        self.endResetModel()

    def notify_rows_changed(self, row_indices: Optional[Sequence[int]] = None, cols: Optional[Sequence[int]] = None) -> None:
        if not self._rows:
            return
        if row_indices is None:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._rows) - 1, len(_HEADERS) - 1))
            return
        for r in row_indices:
            if not (0 <= r < len(self._rows)):
                continue
            if cols:
                for c in cols:
                    idx = self.index(r, c)
                    self.dataChanged.emit(idx, idx)
            else:
                self.dataChanged.emit(self.index(r, 0), self.index(r, len(_HEADERS) - 1))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(_HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < len(_HEADERS):
            return _HEADERS[section]
        if role == Qt.ToolTipRole and orientation == Qt.Horizontal:
            tips = {
                _COL_INCLUDE: "Include row in ingestion batch",
                _COL_SOURCE: "Detected source sequence or file (double-click to preview)",
                _COL_SPECS: "Resolution, FPS, frame count, and size",
                _COL_SEQ: "Target Sequence folder (editable)",
                _COL_SHOT: "Target Shot code (editable)",
                _COL_CATEGORY: "Media or 3D Assets category",
                _COL_IDENTIFIER: "Pipeline identifier (plate, comp, cam, etc.)",
                _COL_VARIATION: "Optional nested variation subfolder (matte, qc, slated, etc.)",
                _COL_VERSION: "Target version folder (e.g. v0001)",
                _COL_OUTPUT: "Target output filename — edit to manually rename, clear to reset to auto",
                _COL_METHOD: "Hardlink (zero extra disk space on same drive) or Copy",
                _COL_STATUS: "Validation and live ingestion status",
            }
            return tips.get(section)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlags:
        if not index.isValid():
            return Qt.NoItemFlags
        col = index.column()
        base = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if col == _COL_INCLUDE:
            return base | Qt.ItemIsUserCheckable
        if col in _EDITABLE_TEXT_COLS or col in _DROPDOWN_COLS:
            return base | Qt.ItemIsEditable
        return base

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        r = index.row()
        if not (0 <= r < len(self._rows)):
            return None
        row = self._rows[r]
        col = index.column()

        if role == Qt.UserRole:
            return row

        if col == _COL_INCLUDE:
            if role == Qt.CheckStateRole:
                return Qt.Checked if row.included else Qt.Unchecked
            return None

        if col == _COL_SOURCE:
            info = row.source_info
            disp = str(info.get("display_name") or "")
            if role == Qt.DisplayRole:
                if info.get("is_sequence"):
                    fc = int(info.get("frame_count") or 1)
                    miss = int(info.get("missing_frames") or 0)
                    sf = int(info.get("start_frame") or 0)
                    ef = int(info.get("end_frame") or 0)
                    if miss > 0:
                        return f"{disp}  ({sf}–{ef} · ⚠ {miss} missing)"
                    return f"{disp}  ({sf}–{ef} · {fc}f)"
                return disp
            if role == Qt.ToolTipRole:
                lines = [f"Source: {info.get('source_dir', '')}", f"File: {disp}"]
                if info.get("is_sequence"):
                    lines.append(
                        f"Range: {info.get('start_frame')}–{info.get('end_frame')} "
                        f"({info.get('frame_count')} frames, {info.get('missing_frames', 0)} missing)"
                    )
                lines.append(f"Size: {format_file_size(row.total_size)}")
                lines.append("Double-click to preview in DJV / default player")
                return "\n".join(lines)
            if role == Qt.ForegroundRole:
                if int(info.get("missing_frames") or 0) > 0:
                    return _COLOR_WARN
                return _COLOR_TEXT if row.included else _COLOR_MUTED
            return None

        if col == _COL_SPECS:
            info = row.source_info
            if role == Qt.DisplayRole:
                if row.probing:
                    return f"Probing… · {format_file_size(row.total_size)}"
                parts: List[str] = []
                if info.get("resolution"):
                    parts.append(str(info["resolution"]))
                fps = float(info.get("fps") or 0.0)
                if fps > 0:
                    parts.append(f"{fps:g}fps")
                if not info.get("is_sequence") and int(info.get("probed_frames") or 0) > 1:
                    parts.append(f"{int(info['probed_frames'])}f")
                if row.category == "assets" and not parts:
                    parts.append(f"3D {row.ext.lstrip('.').upper()}")
                parts.append(format_file_size(row.total_size))
                return " · ".join(p for p in parts if p)
            if role == Qt.ForegroundRole:
                return _COLOR_MUTED
            return None

        if col == _COL_SEQ:
            if role in (Qt.DisplayRole, Qt.EditRole):
                return row.seq
            if role == Qt.FontRole:
                return _font_bold()
            if role == Qt.ForegroundRole:
                return _COLOR_ERROR if not row.seq else (_COLOR_TEXT if row.included else _COLOR_MUTED)
            return None

        if col == _COL_SHOT:
            if role in (Qt.DisplayRole, Qt.EditRole):
                return row.shot
            if role == Qt.FontRole:
                return _font_bold()
            if role == Qt.ForegroundRole:
                return _COLOR_ERROR if not row.shot else (_COLOR_TEXT if row.included else _COLOR_MUTED)
            return None

        if col == _COL_CATEGORY:
            if role == Qt.DisplayRole:
                return "Assets" if row.category == "assets" else "Media"
            if role == Qt.EditRole:
                return row.category
            if role == Qt.ForegroundRole:
                return _COLOR_TEXT if row.included else _COLOR_MUTED
            return None

        if col == _COL_IDENTIFIER:
            if role in (Qt.DisplayRole, Qt.EditRole):
                return row.identifier
            if role == Qt.ForegroundRole:
                if not row.included:
                    return _COLOR_MUTED
                return _COLOR_WARN if row.identifier.lower() == "plate" else _COLOR_NEW_SHOT
            return None

        if col == _COL_VARIATION:
            if role == Qt.DisplayRole:
                return row.variation or "—"
            if role == Qt.EditRole:
                return row.variation
            if role == Qt.ForegroundRole:
                if not row.variation:
                    return _COLOR_MUTED
                return _COLOR_CUSTOM_NAME if row.included else _COLOR_MUTED
            return None

        if col == _COL_VERSION:
            if role in (Qt.DisplayRole, Qt.EditRole):
                return row.version
            if role == Qt.ForegroundRole:
                if row.state in ("exists", "duplicate"):
                    return _COLOR_WARN
                return _COLOR_READY if row.included else _COLOR_MUTED
            return None

        if col == _COL_OUTPUT:
            if role == Qt.DisplayRole:
                return row.output_display
            if role == Qt.EditRole:
                if row.custom_output_stem:
                    return row.custom_output_stem
                return MediaIngesterTool.build_output_stem(
                    seq=row.seq,
                    shot=row.shot,
                    identifier=row.identifier,
                    version=row.version,
                    variation=row.variation,
                    source_info=row.source_info,
                    naming_mode=self._naming_mode,
                )
            if role == Qt.FontRole and row.custom_output_stem:
                return _font_italic()
            if role == Qt.ForegroundRole:
                if not row.included:
                    return _COLOR_MUTED
                return _COLOR_CUSTOM_NAME if row.custom_output_stem else _COLOR_TEXT
            if role == Qt.ToolTipRole:
                if row.custom_output_stem:
                    return (
                        f"Custom renamed output: {row.output_display}\n"
                        "Clear cell or right-click → Reset Output Name to Auto."
                    )
                return f"Auto-named output: {row.output_display}\nDouble-click to rename manually."
            return None

        if col == _COL_METHOD:
            if role == Qt.DisplayRole:
                label = "Hardlink" if row.method == "hardlink" else "Copy"
                if row.method == "hardlink" and not row.hardlink_supported:
                    return "Hardlink (→Copy)"
                return label
            if role == Qt.EditRole:
                return row.method
            if role == Qt.ForegroundRole:
                if not row.included:
                    return _COLOR_MUTED
                if row.method == "hardlink" and not row.hardlink_supported:
                    return _COLOR_WARN
                return _COLOR_DONE if row.method == "hardlink" else _COLOR_TEXT
            if role == Qt.ToolTipRole:
                if row.method == "hardlink" and not row.hardlink_supported:
                    return "Source is on a different drive/volume from project root — will fall back to Copy."
                if row.method == "hardlink":
                    return "Instant zero-space hardlink on same drive/volume."
                return "Copies files to target shot folder."
            return None

        if col == _COL_STATUS:
            if role == Qt.DisplayRole:
                return row.status_text
            if role == Qt.ForegroundRole:
                if not row.included and row.state not in ("done", "failed", "ingesting"):
                    return _COLOR_MUTED
                color_map = {
                    "ready": _COLOR_READY,
                    "new_shot": _COLOR_NEW_SHOT,
                    "exists": _COLOR_WARN,
                    "duplicate": _COLOR_WARN,
                    "same_source": _COLOR_WARN,
                    "needs_shot": _COLOR_ERROR,
                    "ingesting": _COLOR_CUSTOM_NAME,
                    "done": _COLOR_DONE,
                    "failed": _COLOR_ERROR,
                    "cancelled": _COLOR_MUTED,
                }
                return color_map.get(row.state, _COLOR_MUTED)
            if role == Qt.ToolTipRole:
                lines: List[str] = []
                if row.target_dir:
                    lines.append(f"Target: {os.path.join(row.target_dir, row.output_display)}")
                if row.status_detail:
                    lines.append(row.status_detail)
                return "\n".join(lines) if lines else row.status_text
            return None

        return None

    def setData(self, index: QModelIndex, value: Any, role: int = Qt.EditRole) -> bool:
        if not index.isValid():
            return False
        r = index.row()
        if not (0 <= r < len(self._rows)):
            return False
        row = self._rows[r]
        col = index.column()

        if col == _COL_INCLUDE and role == Qt.CheckStateRole:
            checked = value == Qt.Checked or bool(value)
            if row.included == checked:
                return False
            row.included = checked
            self.dataChanged.emit(self.index(r, 0), self.index(r, len(_HEADERS) - 1))
            self.row_edited.emit(r)
            return True

        if role != Qt.EditRole:
            return False

        raw_str = str(value or "").strip()

        if col == _COL_SEQ:
            cleaned = sanitize_path_token(raw_str)
            if cleaned == row.seq:
                return False
            row.seq = cleaned
        elif col == _COL_SHOT:
            cleaned = sanitize_path_token(raw_str)
            if cleaned:
                cleaned = format_shot_id("", cleaned)
            if cleaned == row.shot:
                return False
            row.shot = cleaned
        elif col == _COL_CATEGORY:
            cat = "assets" if raw_str.lower() == "assets" else "media"
            if cat == row.category:
                return False
            row.category = cat
        elif col == _COL_IDENTIFIER:
            cleaned = sanitize_path_token(raw_str) or "plate"
            if cleaned == row.identifier:
                return False
            row.identifier = cleaned
        elif col == _COL_VARIATION:
            cleaned = "" if raw_str in ("", "—", "-") else sanitize_path_token(raw_str)
            if cleaned == row.variation:
                return False
            row.variation = cleaned
        elif col == _COL_VERSION:
            norm_v = normalize_version_str(raw_str, default="v0001")
            if norm_v == row.version:
                return False
            row.version = norm_v
            row.version_user_edited = True
        elif col == _COL_OUTPUT:
            if not raw_str:
                if not row.custom_output_stem:
                    return False
                row.custom_output_stem = ""
            else:
                cleaned_stem = sanitize_filename_stem(raw_str, ext=row.ext)
                if not cleaned_stem:
                    row.custom_output_stem = ""
                elif cleaned_stem == row.custom_output_stem:
                    return False
                else:
                    row.custom_output_stem = cleaned_stem
        elif col == _COL_METHOD:
            meth = "hardlink" if raw_str.lower().startswith("hardlink") else "copy"
            if meth == row.method:
                return False
            row.method = meth
        else:
            return False

        # Re-activate failed/done row status when user manually modifies routing
        if row.state in ("done", "failed", "cancelled"):
            row.state = "ready"
            row.included = True

        self.dataChanged.emit(self.index(r, 0), self.index(r, len(_HEADERS) - 1))
        self.row_edited.emit(r)
        return True


class _IngestCellDelegate(QStyledItemDelegate):
    """Inline editors for Category, Identifier, Variation, Method dropdowns and Sequence completer."""

    def __init__(self, seq_provider, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._seq_provider = seq_provider

    def createEditor(self, parent: QWidget, option, index: QModelIndex):
        col = index.column()
        row: Optional[IngestQueueRow] = index.data(Qt.UserRole)

        if col == _COL_CATEGORY:
            combo = QComboBox(parent)
            combo.addItem("Media", "media")
            combo.addItem("Assets", "assets")
            combo.activated.connect(lambda _i, c=combo: self._commit_and_close(c))
            QTimer.singleShot(0, combo.showPopup)
            return combo

        if col == _COL_IDENTIFIER:
            combo = QComboBox(parent)
            combo.setEditable(True)
            cat = row.category if row else "media"
            for ident in MediaIngesterTool.COMMON_IDENTIFIERS.get(cat, ["plate"]):
                combo.addItem(ident)
            combo.activated.connect(lambda _i, c=combo: self._commit_and_close(c))
            return combo

        if col == _COL_VARIATION:
            combo = QComboBox(parent)
            combo.setEditable(True)
            for v in MediaIngesterTool.COMMON_VARIATIONS:
                combo.addItem(v)
            combo.activated.connect(lambda _i, c=combo: self._commit_and_close(c))
            return combo

        if col == _COL_METHOD:
            combo = QComboBox(parent)
            combo.addItem("Hardlink", "hardlink")
            combo.addItem("Copy", "copy")
            combo.activated.connect(lambda _i, c=combo: self._commit_and_close(c))
            QTimer.singleShot(0, combo.showPopup)
            return combo

        editor = QLineEdit(parent)
        if col == _COL_SEQ and callable(self._seq_provider):
            seqs = self._seq_provider()
            if seqs:
                comp = QCompleter(seqs, editor)
                comp.setCaseSensitivity(Qt.CaseInsensitive)
                editor.setCompleter(comp)
        return editor

    def _commit_and_close(self, editor: QWidget) -> None:
        self.commitData.emit(editor)
        self.closeEditor.emit(editor)

    def setEditorData(self, editor: QWidget, index: QModelIndex) -> None:
        val = str(index.data(Qt.EditRole) or "")
        col = index.column()
        if isinstance(editor, QComboBox):
            if col in (_COL_CATEGORY, _COL_METHOD):
                idx = editor.findData(val)
                editor.setCurrentIndex(idx if idx >= 0 else 0)
            else:
                editor.setCurrentText(val)
        elif isinstance(editor, QLineEdit):
            editor.setText(val)
            editor.selectAll()

    def setModelData(self, editor: QWidget, model, index: QModelIndex) -> None:
        col = index.column()
        if isinstance(editor, QComboBox):
            if col in (_COL_CATEGORY, _COL_METHOD):
                model.setData(index, editor.currentData(), Qt.EditRole)
            else:
                model.setData(index, editor.currentText().strip(), Qt.EditRole)
        elif isinstance(editor, QLineEdit):
            model.setData(index, editor.text().strip(), Qt.EditRole)


class _AutoNumberDialog(QDialog):
    """Compact dialog for assigning sequential Seq + Shot numbers (e.g. R01_0010, R01_0020...) to selected rows."""

    def __init__(
        self,
        parent: QWidget,
        row_count: int,
        existing_sequences: List[str],
        default_seq: str = "R01",
        default_start: int = 10,
        default_step: int = 10,
    ):
        super().__init__(parent)
        self.setWindowTitle("Auto-Number Shots")
        self.setStyleSheet(get_active_stylesheet())
        self.setMinimumWidth(340)
        self._row_count = max(1, int(row_count))

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        form = QFormLayout()
        self.seq_combo = QComboBox()
        self.seq_combo.setEditable(True)
        for sq in existing_sequences:
            self.seq_combo.addItem(sq)
        self.seq_combo.setCurrentText(default_seq or "R01")
        self.seq_combo.currentTextChanged.connect(self._update_preview)
        form.addRow("Sequence:", self.seq_combo)

        self.start_spin = QSpinBox()
        self.start_spin.setRange(1, 99999)
        self.start_spin.setValue(max(1, int(default_start)))
        self.start_spin.valueChanged.connect(self._update_preview)
        form.addRow("Start Shot:", self.start_spin)

        self.step_spin = QSpinBox()
        self.step_spin.setRange(1, 1000)
        self.step_spin.setValue(max(1, int(default_step)))
        self.step_spin.valueChanged.connect(self._update_preview)
        form.addRow("Increment:", self.step_spin)

        self.pad_spin = QSpinBox()
        self.pad_spin.setRange(2, 6)
        self.pad_spin.setValue(4)
        self.pad_spin.valueChanged.connect(self._update_preview)
        form.addRow("Zero Padding:", self.pad_spin)

        layout.addLayout(form)

        self.preview_lbl = QLabel("")
        self.preview_lbl.setWordWrap(True)
        self.preview_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        layout.addWidget(self.preview_lbl)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = QPushButton("Apply")
        ok_btn.setObjectName("primary_btn")
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        self._update_preview()

    def _update_preview(self) -> None:
        seq = sanitize_path_token(self.seq_combo.currentText()) or "R01"
        start = self.start_spin.value()
        step = self.step_spin.value()
        pad = self.pad_spin.value()
        samples = [f"{seq}_{start + i * step:0{pad}d}" for i in range(min(3, self._row_count))]
        suffix = ", …" if self._row_count > 3 else ""
        self.preview_lbl.setText(f"Assigning {self._row_count} row(s): {', '.join(samples)}{suffix}")

    @property
    def sequence_name(self) -> str:
        return sanitize_path_token(self.seq_combo.currentText()) or "R01"

    @property
    def start_num(self) -> int:
        return self.start_spin.value()

    @property
    def step_num(self) -> int:
        return self.step_spin.value()

    @property
    def padding(self) -> int:
        return self.pad_spin.value()


# =============================================================================
# MAIN BATCH MEDIA INGEST WIDGET
# =============================================================================


class MediaIngestWidget(QWidget):
    """
    Modular Multi-Media / Plate / 3D Asset Batch Ingest workspace.
    Supports continuous drag-and-drop, recursive folder discovery, auto-detection of
    Seq / Shot / Category / Identifier / Variation / Version, full inline editing & custom renaming,
    Hardlink vs Copy management, DJV quick preview, and non-blocking async ingestion.
    """

    ingest_started = Signal()
    ingest_completed = Signal(str, str)  # Backwards-compatible (last_shot_id, last_target_dir)
    batch_ingest_completed = Signal(list)  # List[str] of all ingested shot_ids
    ingest_finished = Signal(bool, str, str, str)  # (ok, last_shot_id, last_target_dir, message)
    queue_summary_changed = Signal(int, int, bool)  # (ready_checked_count, total_count, is_scanning)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.project: Optional[Project] = None
        self.repo: Optional[ProjectRepository] = None
        self.ingester: Optional[MediaIngesterTool] = None
        self.tool_registry = None
        self.shot_ids: List[str] = []
        self._default_shot_id: str = ""
        self._new_shot_mode: bool = False
        self.ingested_shot_id: str = ""
        self._uid_counter = itertools.count(1)
        self._is_scanning: bool = False
        self._preferred_method: str = get_default_ingest_method()
        self._discovery_worker: Optional[_MediaDiscoveryWorker] = None
        self._probe_worker: Optional[_MetadataProbeWorker] = None
        self._ingest_worker: Optional[_BatchMediaIngestWorker] = None
        self._pending_batch_meta: Dict[str, Any] = {}

        self._build_ui()
        self._drop_overlay = DropOverlayWidget(self)

    # ------------------------------------------------------------------
    # UI CONSTRUCTION
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # 1. Drop Banner & Source Toolbar
        self.drop_bar = QFrame(self)
        self.drop_bar.setObjectName("card_frame")
        drop_row = QHBoxLayout(self.drop_bar)
        drop_row.setContentsMargins(10, 7, 10, 7)
        drop_row.setSpacing(8)

        self.drop_hint_lbl = QLabel("Drop media files, image sequences, 3D caches, or folders here")
        self.drop_hint_lbl.setStyleSheet("color: #9B9A97; font-size: 12px;")
        drop_row.addWidget(self.drop_hint_lbl, 1)

        self.recursive_chk = QCheckBox("Scan subfolders")
        self.recursive_chk.setChecked(True)
        self.recursive_chk.setToolTip("Recursively scan nested subfolders (os.walk) when dropping or browsing folders")
        drop_row.addWidget(self.recursive_chk)

        self.btn_add_files = QPushButton("+ Files...")
        self.btn_add_files.clicked.connect(self._on_browse_files)
        drop_row.addWidget(self.btn_add_files)

        self.btn_add_folder = QPushButton("+ Folder...")
        self.btn_add_folder.clicked.connect(self._on_browse_folder)
        drop_row.addWidget(self.btn_add_folder)

        self.btn_remove = QPushButton("Remove")
        self.btn_remove.setToolTip("Remove selected rows from queue (Delete)")
        self.btn_remove.clicked.connect(self._on_remove_selected)
        drop_row.addWidget(self.btn_remove)

        self.btn_clear_done = QPushButton("Clear Done")
        self.btn_clear_done.setToolTip("Remove completed rows from queue")
        self.btn_clear_done.clicked.connect(self._on_clear_done)
        drop_row.addWidget(self.btn_clear_done)

        self.btn_clear_all = QPushButton("Clear")
        self.btn_clear_all.clicked.connect(self._on_clear_all)
        drop_row.addWidget(self.btn_clear_all)

        layout.addWidget(self.drop_bar)

        # 2. Batch Actions Bar (applies to Selected rows, or all Checked rows if none selected)
        self.batch_bar = QFrame(self)
        self.batch_bar.setObjectName("card_frame")
        b_layout = QHBoxLayout(self.batch_bar)
        b_layout.setContentsMargins(10, 6, 10, 6)
        b_layout.setSpacing(6)

        batch_lbl = QLabel("Batch:")
        batch_lbl.setStyleSheet("color: #9B9A97; font-weight: 600;")
        b_layout.addWidget(batch_lbl)

        self.batch_seq_edit = QLineEdit()
        self.batch_seq_edit.setPlaceholderText("Seq (e.g. R01)")
        self.batch_seq_edit.setMinimumWidth(84)
        b_layout.addWidget(self.batch_seq_edit)

        self.btn_apply_seq = QPushButton("Set Seq")
        self.btn_apply_seq.setToolTip("Set Sequence on selected rows (or all checked rows), keeping each row's Shot number")
        self.btn_apply_seq.clicked.connect(self._on_batch_apply_seq)
        b_layout.addWidget(self.btn_apply_seq)

        self.batch_shot_combo = QComboBox()
        self.batch_shot_combo.setEditable(True)
        self.batch_shot_combo.setMinimumWidth(115)
        self.batch_shot_combo.setToolTip("Assign selected rows to an existing Shot ID")
        b_layout.addWidget(self.batch_shot_combo)

        self.btn_apply_shot = QPushButton("Set Shot")
        self.btn_apply_shot.clicked.connect(self._on_batch_apply_shot)
        b_layout.addWidget(self.btn_apply_shot)

        self.btn_autonum = QPushButton("Auto-Number...")
        self.btn_autonum.setToolTip("Assign sequential Seq + Shot codes (0010, 0020, 0030...) to selected rows")
        self.btn_autonum.clicked.connect(self._on_auto_number_shots)
        b_layout.addWidget(self.btn_autonum)

        self.batch_ident_combo = QComboBox()
        self.batch_ident_combo.setEditable(True)
        self.batch_ident_combo.setMinimumWidth(92)
        for ident in MediaIngesterTool.COMMON_IDENTIFIERS["media"]:
            self.batch_ident_combo.addItem(ident)
        b_layout.addWidget(self.batch_ident_combo)

        self.btn_apply_ident = QPushButton("Set Ident")
        self.btn_apply_ident.clicked.connect(self._on_batch_apply_ident)
        b_layout.addWidget(self.btn_apply_ident)

        self.batch_method_combo = QComboBox()
        self.batch_method_combo.addItem("Hardlink", "hardlink")
        self.batch_method_combo.addItem("Copy", "copy")
        if self._preferred_method == "copy":
            self.batch_method_combo.setCurrentIndex(1)
        b_layout.addWidget(self.batch_method_combo)

        self.btn_apply_method = QPushButton("Set Method")
        self.btn_apply_method.setToolTip("Apply Hardlink/Copy to selected rows (or all checked) and remember as default")
        self.btn_apply_method.clicked.connect(self._on_batch_apply_method)
        b_layout.addWidget(self.btn_apply_method)

        b_layout.addStretch(1)

        naming_lbl = QLabel("Naming:")
        naming_lbl.setStyleSheet("color: #9B9A97;")
        b_layout.addWidget(naming_lbl)

        self.naming_combo = QComboBox()
        for key, label in MediaIngesterTool.NAMING_MODES:
            self.naming_combo.addItem(label, key)
        self.naming_combo.currentIndexChanged.connect(self._on_naming_mode_changed)
        b_layout.addWidget(self.naming_combo)

        self.btn_auto_next_ver = QPushButton("Auto-Next Versions")
        self.btn_auto_next_ver.setObjectName("accent_btn")
        self.btn_auto_next_ver.setToolTip("Resolve version collisions (⚠ Exists / ⚠ Duplicate) to the next free version")
        self.btn_auto_next_ver.clicked.connect(self._on_auto_next_versions)
        b_layout.addWidget(self.btn_auto_next_ver)

        layout.addWidget(self.batch_bar)

        # 3. Editable Batch Media Table
        self._model = IngestQueueTableModel(self)
        self._model.row_edited.connect(self._on_model_row_edited)

        self.table = QTableView(self)
        self.table.setModel(self._model)
        self.table.setAcceptDrops(False)  # Bubble external drops to MediaIngestWidget / MediaIngestDialog
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked
            | QAbstractItemView.EditKeyPressed
            | QAbstractItemView.AnyKeyPressed
        )
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.table.clicked.connect(self._on_table_clicked)
        self.table.doubleClicked.connect(self._on_table_double_clicked)

        self._delegate = _IngestCellDelegate(seq_provider=self._known_sequences, parent=self.table)
        self.table.setItemDelegate(self._delegate)
        self.table.selectionModel().selectionChanged.connect(self._update_selected_target_preview)

        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(_COL_INCLUDE, QHeaderView.Fixed)
        self.table.setColumnWidth(_COL_INCLUDE, 32)
        hdr.setSectionResizeMode(_COL_SOURCE, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_SOURCE, 210)
        hdr.setSectionResizeMode(_COL_SPECS, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_SPECS, 130)
        hdr.setSectionResizeMode(_COL_SEQ, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_SEQ, 68)
        hdr.setSectionResizeMode(_COL_SHOT, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_SHOT, 68)
        hdr.setSectionResizeMode(_COL_CATEGORY, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_CATEGORY, 66)
        hdr.setSectionResizeMode(_COL_IDENTIFIER, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_IDENTIFIER, 90)
        hdr.setSectionResizeMode(_COL_VARIATION, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_VARIATION, 82)
        hdr.setSectionResizeMode(_COL_VERSION, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_VERSION, 66)
        hdr.setSectionResizeMode(_COL_OUTPUT, QHeaderView.Stretch)
        hdr.setSectionResizeMode(_COL_METHOD, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_METHOD, 96)
        hdr.setSectionResizeMode(_COL_STATUS, QHeaderView.Interactive)
        self.table.setColumnWidth(_COL_STATUS, 126)

        self._del_shortcut = QShortcut(QKeySequence(Qt.Key_Delete), self.table)
        self._del_shortcut.setContext(Qt.WidgetShortcut)
        self._del_shortcut.activated.connect(self._on_remove_selected)

        self._space_shortcut = QShortcut(QKeySequence(Qt.Key_Space), self.table)
        self._space_shortcut.setContext(Qt.WidgetShortcut)
        self._space_shortcut.activated.connect(self._on_toggle_selected_checked)

        layout.addWidget(self.table, 1)

        # 4. Target Path Preview Bar (for selected row)
        self.target_preview_lbl = QLabel("Target: —")
        self.target_preview_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.target_preview_lbl.setStyleSheet(
            "color: #9B9A97; font-family: Consolas, Menlo, monospace; font-size: 11px; padding: 2px 4px;"
        )
        layout.addWidget(self.target_preview_lbl)

        # 5. Ingest Options & Summary Row
        opt_row = QHBoxLayout()
        opt_row.setSpacing(12)

        self.renumber_chk = QCheckBox("Renumber sequences starting at:")
        self.renumber_chk.setChecked(True)
        opt_row.addWidget(self.renumber_chk)

        self.start_frame_spin = QSpinBox()
        self.start_frame_spin.setRange(0, 999999)
        self.start_frame_spin.setValue(DEFAULT_START_FRAME)
        self.start_frame_spin.setMinimumWidth(78)
        self.renumber_chk.toggled.connect(self.start_frame_spin.setEnabled)
        opt_row.addWidget(self.start_frame_spin)

        self.update_specs_chk = QCheckBox("Update shot specs (new shots & plates)")
        self.update_specs_chk.setChecked(True)
        self.update_specs_chk.setToolTip(
            "Automatically populate frame range, resolution, and FPS on newly created shots or when ingesting a primary 'plate'.\n"
            "Protects existing shots from being overwritten by cleanplates, mattes, references, or 3D assets."
        )
        opt_row.addWidget(self.update_specs_chk)

        opt_row.addStretch(1)

        self.summary_lbl = QLabel("No media queued.")
        self.summary_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        opt_row.addWidget(self.summary_lbl)

        layout.addLayout(opt_row)

        # 6. Live Progress Status & Bar
        self.status_lbl = QLabel("")
        self.status_lbl.setVisible(False)
        self.status_lbl.setStyleSheet("color: #E3E2E0; font-size: 11px;")
        layout.addWidget(self.status_lbl)

        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setMaximum(1000)
        layout.addWidget(self.progress_bar)

    # ------------------------------------------------------------------
    # PROJECT CONTEXT & WORKER INITIALIZATION
    # ------------------------------------------------------------------

    def set_project(
        self,
        project: Project,
        repo: ProjectRepository,
        ingester_tool: MediaIngesterTool,
        shot_ids: List[str],
        default_shot_id: str = "",
        new_shot_mode: bool = False,
        tool_registry=None,
    ) -> None:
        self.project = project
        self.repo = repo
        self.ingester = ingester_tool
        self.tool_registry = tool_registry
        self._default_shot_id = "" if new_shot_mode else (default_shot_id or "")
        self._new_shot_mode = bool(new_shot_mode)
        self._preferred_method = get_default_ingest_method()

        if self.project and self.project.default_start_frame is not None:
            self.start_frame_spin.setValue(int(self.project.default_start_frame))

        self._refresh_known_shots(shot_ids, default_shot_id=default_shot_id)
        self._ensure_background_workers()
        self._update_summary()

    def _refresh_known_shots(self, shot_ids: Optional[List[str]] = None, default_shot_id: str = "") -> None:
        if shot_ids is not None:
            self.shot_ids = list(shot_ids)
        elif self.project:
            self.shot_ids = [s.shot_id for s in self.project.all_shots()]
        else:
            self.shot_ids = []

        cur_shot = default_shot_id or self.batch_shot_combo.currentText()
        self.batch_shot_combo.blockSignals(True)
        self.batch_shot_combo.clear()
        for sid in self.shot_ids:
            self.batch_shot_combo.addItem(sid)
        if cur_shot:
            self.batch_shot_combo.setCurrentText(cur_shot)
        self.batch_shot_combo.blockSignals(False)

        seqs = self._known_sequences()
        if seqs and not self.batch_seq_edit.text().strip():
            self.batch_seq_edit.setPlaceholderText(f"Seq (e.g. {seqs[0]})")

    def _known_sequences(self) -> List[str]:
        seqs: Set[str] = set()
        if self.project:
            for k in self.project.sequences.keys():
                if k:
                    seqs.add(k)
            for s in self.project.all_shots():
                if s.seq:
                    seqs.add(s.seq)
        for sid in self.shot_ids:
            sq, _ = split_shot_id(sid)
            if sq:
                seqs.add(sq)
        return sorted(seqs)

    def _ensure_background_workers(self) -> None:
        if not self.ingester:
            return
        if self._discovery_worker is None:
            self._discovery_worker = _MediaDiscoveryWorker(self.ingester, self)
            self._discovery_worker.scan_started.connect(self._on_scan_started)
            self._discovery_worker.scan_progress.connect(self._on_scan_progress)
            self._discovery_worker.batch_discovered.connect(self._on_batch_discovered)
            self._discovery_worker.scan_idle.connect(self._on_scan_idle)
            self._discovery_worker.start()
        if self._probe_worker is None:
            self._probe_worker = _MetadataProbeWorker(self.ingester, max_workers=4, parent=self)
            self._probe_worker.row_probed.connect(self._on_row_probed)
            self._probe_worker.start()

    def shutdown_workers(self) -> None:
        """Cleanly stop persistent discovery and metadata probe threads before widget destruction."""
        if self._discovery_worker is not None:
            self._discovery_worker.request_stop()
            if self._discovery_worker.isRunning():
                self._discovery_worker.wait(2000)
            self._discovery_worker = None
        if self._probe_worker is not None:
            self._probe_worker.request_stop()
            if self._probe_worker.isRunning():
                self._probe_worker.wait(2000)
            self._probe_worker = None

    # ------------------------------------------------------------------
    # CONTINUOUS DRAG-AND-DROP & SOURCE ADDITION
    # ------------------------------------------------------------------

    def set_source_path(self, path: str) -> None:
        """Backwards-compatible single-path entry point."""
        if path:
            self.add_source_paths([path])

    def add_source_paths(self, paths: Sequence[str], fallback_shot_id: str = "") -> None:
        """Queue one or more file/folder paths for recursive discovery and append to the table."""
        if self.is_ingesting():
            self.status_lbl.setVisible(True)
            self.status_lbl.setText("Wait for current ingestion to finish before adding more media.")
            return
        if not self.ingester:
            return
        clean_paths = [os.path.normpath(str(p)) for p in (paths or []) if p and os.path.exists(str(p))]
        if not clean_paths:
            return
        self._ensure_background_workers()
        fb_sid = (fallback_shot_id or "").strip() or self._default_shot_id
        vfx_root = self.project.vfx_root if self.project else ""
        self._discovery_worker.enqueue_scan(
            paths=clean_paths,
            recursive=self.recursive_chk.isChecked(),
            existing_shot_ids=self.shot_ids,
            existing_sequences=self._known_sequences(),
            default_shot_id=fb_sid,
            vfx_root=vfx_root,
            preferred_method=self._preferred_method,
        )

    def dragEnterEvent(self, event) -> None:
        if not self.is_ingesting() and has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
            self._drop_overlay.show_overlay(
                "Drop to Add Media to Queue",
                "Files, image sequences, 3D caches, or folders will be appended to the list",
            )
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if not self.is_ingesting() and has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._drop_overlay.hide_overlay()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        self._drop_overlay.hide_overlay()
        if self.is_ingesting():
            event.ignore()
            return
        paths = extract_local_drop_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.add_source_paths(paths)
        else:
            event.ignore()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._drop_overlay.isVisible():
            self._drop_overlay.setGeometry(self.rect())

    def _on_browse_files(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(self, "Add Source Media or 3D Asset Files")
        if chosen:
            self.add_source_paths(chosen)

    def _on_browse_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Add Source Media Folder")
        if chosen:
            self.add_source_paths([chosen])

    # ------------------------------------------------------------------
    # DISCOVERY & METADATA PROBE HANDLERS
    # ------------------------------------------------------------------

    def _on_scan_started(self, _depth: int) -> None:
        self._is_scanning = True
        self.status_lbl.setVisible(True)
        self.status_lbl.setText("Scanning dropped media...")
        self._update_summary()

    def _on_scan_progress(self, count: int, cur_dir: str) -> None:
        folder_label = os.path.basename(cur_dir) if cur_dir else ""
        if folder_label:
            self.status_lbl.setText(f"Scanning '{folder_label}'… ({count} item(s) found)")
        else:
            self.status_lbl.setText(f"Scanning… ({count} item(s) found)")

    def _on_scan_idle(self) -> None:
        self._is_scanning = False
        self._update_summary()

    def _next_available_version_for_batch(
        self,
        seq: str,
        shot: str,
        category: str,
        identifier: str,
        variation: str,
        reserved_keys: Set[Tuple[str, str, str, str, str]],
    ) -> str:
        """Compute next unused v#### on disk AND not already reserved by earlier rows in the batch."""
        norm_sid = format_shot_id(seq, shot) if (seq and shot) else ""
        start_v = 1
        if self.project and self.repo and norm_sid:
            disk_next = self.repo.get_next_media_version(
                self.project, norm_sid, category, identifier, variation=variation
            )
            m = re.search(r"(\d+)", disk_next)
            if m:
                start_v = max(1, int(m.group(1)))

        v_num = start_v
        while True:
            cand = f"v{v_num:04d}"
            key = (norm_sid.lower(), category.lower(), identifier.lower(), variation.lower(), cand.lower())
            if key not in reserved_keys:
                reserved_keys.add(key)
                return cand
            v_num += 1

    def _on_batch_discovered(self, items: List[Dict[str, Any]], _fallback_sid: str) -> None:
        existing_source_keys = {r.source_key for r in self._model.rows()}
        reserved_targets: Set[Tuple[str, str, str, str, str]] = set()
        for existing in self._model.rows():
            if existing.shot_id and existing.state != "done":
                reserved_targets.add((
                    existing.shot_id.lower(),
                    existing.category.lower(),
                    existing.identifier.lower(),
                    existing.variation.lower(),
                    existing.version.lower(),
                ))

        new_rows: List[IngestQueueRow] = []
        probe_batch: List[Tuple[int, Dict[str, Any]]] = []
        skipped_dups = 0

        for item in items or []:
            skey = tuple(item.get("source_key") or (os.path.normcase(str((item.get("files") or [""])[0])), ""))
            if skey in existing_source_keys:
                skipped_dups += 1
                continue
            existing_source_keys.add(skey)

            det = item.get("detected") or {}
            seq = str(det.get("seq") or "")
            shot = str(det.get("shot") or "")
            cat = str(det.get("category") or "media")
            ident = str(det.get("identifier") or "plate")
            var = str(det.get("variation") or "")
            ver_detected = bool(det.get("version_detected", False))
            ver = str(det.get("version") or "")

            if ver_detected and ver:
                ver = normalize_version_str(ver)
                if seq and shot:
                    reserved_targets.add((
                        format_shot_id(seq, shot).lower(),
                        cat.lower(),
                        ident.lower(),
                        var.lower(),
                        ver.lower(),
                    ))
            else:
                ver = self._next_available_version_for_batch(seq, shot, cat, ident, var, reserved_targets)

            uid = next(self._uid_counter)
            needs_probe = cat != "assets"
            row = IngestQueueRow(
                uid=uid,
                source_info=item,
                source_key=skey,
                included=True,
                seq=seq,
                shot=shot,
                category=cat,
                identifier=ident,
                variation=var,
                version=ver,
                version_detected=ver_detected,
                method=str(item.get("recommended_method") or "copy"),
                hardlink_supported=bool(item.get("hardlink_supported", False)),
                probing=needs_probe,
            )
            new_rows.append(row)
            if needs_probe:
                probe_batch.append((uid, item))

        if new_rows:
            self._model.append_rows(new_rows)
            self._revalidate_all_rows()
            if self._probe_worker and probe_batch:
                self._probe_worker.enqueue_items(probe_batch)

        self.status_lbl.setVisible(True)
        if new_rows and skipped_dups:
            self.status_lbl.setText(f"Added {len(new_rows)} item(s) ({skipped_dups} duplicate(s) already in queue).")
        elif new_rows:
            self.status_lbl.setText(f"Added {len(new_rows)} item(s) to ingest queue.")
        elif skipped_dups:
            self.status_lbl.setText(f"Skipped {skipped_dups} item(s) already in queue.")
        else:
            self.status_lbl.setText("No supported media or 3D asset files found in dropped path(s).")

        if self._model.rowCount() > 0 and not self.table.selectionModel().selectedRows():
            self.table.selectRow(0)
        self._update_selected_target_preview()
        self._update_summary()

    def _on_row_probed(self, row_uid: int, meta: Dict[str, Any]) -> None:
        r_idx = self._model.index_of_uid(row_uid)
        if r_idx < 0:
            return
        row = self._model.row_at(r_idx)
        if row is None:
            return
        row.probing = False
        if meta:
            row.source_info.update(meta)
        self._model.notify_rows_changed([r_idx], cols=[_COL_SPECS, _COL_SOURCE])

    # ------------------------------------------------------------------
    # LIVE VALIDATION, COLLISION DETECTION & SUMMARY
    # ------------------------------------------------------------------

    @staticmethod
    def _dir_has_existing_media_files(folder_path: str) -> bool:
        if not folder_path or not os.path.isdir(folder_path):
            return False
        try:
            with os.scandir(folder_path) as it:
                for entry in it:
                    if entry.name.lower() == MEDIA_META_FILENAME.lower():
                        continue
                    try:
                        if entry.is_file():
                            return True
                    except OSError:
                        continue
        except OSError:
            return False
        return False

    def _current_naming_mode(self) -> str:
        return str(self.naming_combo.currentData() or "pipeline")

    def _revalidate_all_rows(self) -> None:
        vfx_root = self.project.vfx_root if self.project else ""
        naming_mode = self._current_naming_mode()
        existing_shot_set = {sid.lower() for sid in self.shot_ids}
        if self.project:
            for sh in self.project.all_shots():
                existing_shot_set.add(sh.shot_id.lower())

        # Count intra-batch target collisions among active (checked & not-done) rows
        target_counts: Dict[Tuple[str, str], int] = {}
        rows = self._model.rows()

        for row in rows:
            row.output_display = MediaIngesterTool.build_output_display_name(
                seq=row.seq,
                shot=row.shot,
                identifier=row.identifier,
                version=row.version,
                variation=row.variation,
                source_info=row.source_info,
                naming_mode=naming_mode,
                custom_base_name=row.custom_output_stem,
            )
            if row.seq and row.shot and vfx_root:
                row.target_dir = MediaIngesterTool.build_target_dir(
                    vfx_root=vfx_root,
                    seq=row.seq,
                    shot=row.shot,
                    category=row.category,
                    identifier=row.identifier,
                    version=row.version,
                    variation=row.variation,
                )
            else:
                row.target_dir = ""

            if row.included and row.state not in ("done", "ingesting") and row.target_dir:
                tk = (os.path.normcase(row.target_dir), row.output_display.lower())
                target_counts[tk] = target_counts.get(tk, 0) + 1
                # Also collide if two sequences/files target the exact same version/variation folder
                dir_key = (os.path.normcase(row.target_dir), "__DIR__")
                target_counts[dir_key] = target_counts.get(dir_key, 0) + 1

        for row in rows:
            if row.state in ("done", "ingesting", "failed", "cancelled"):
                continue

            if not row.seq or not row.shot:
                row.is_new_shot = False
                row.state = "needs_shot"
                row.status_text = "✖ Needs Seq/Shot"
                row.status_detail = "Enter Sequence and Shot (or use Set Shot / Auto-Number)."
                continue

            norm_sid = row.shot_id
            row.is_new_shot = norm_sid.lower() not in existing_shot_set

            src_dir = str(row.source_info.get("source_dir") or "")
            same_dir = bool(
                row.target_dir
                and src_dir
                and os.path.normcase(os.path.abspath(src_dir)) == os.path.normcase(os.path.abspath(row.target_dir))
            )
            if same_dir:
                row.state = "same_source"
                row.status_text = "⚠ Same as Source"
                row.status_detail = "Source files are already inside this exact target folder."
                continue

            dir_key = (os.path.normcase(row.target_dir), "__DIR__")
            if row.included and row.target_dir and target_counts.get(dir_key, 0) > 1:
                row.state = "duplicate"
                row.status_text = "⚠ Duplicate Target"
                row.status_detail = (
                    "Another queued row targets this exact folder. "
                    "Click 'Auto-Next Versions' or change Identifier/Variation/Version."
                )
                continue

            if row.target_dir and self._dir_has_existing_media_files(row.target_dir):
                row.state = "exists"
                row.status_text = "⚠ Exists"
                row.status_detail = "Target version folder already contains media on disk (overwrite or click Auto-Next Versions)."
                continue

            if row.is_new_shot:
                row.state = "new_shot"
                row.status_text = "Ready · New Shot"
                row.status_detail = f"Will automatically create shot {norm_sid}."
            else:
                row.state = "ready"
                row.status_text = "Ready"
                row.status_detail = ""

        self._model.notify_rows_changed()
        self._update_selected_target_preview()
        self._update_summary()

    def _compute_copy_bytes_and_free_space(self) -> Tuple[int, int, int]:
        """Returns (copy_bytes, hardlink_count, free_disk_bytes)."""
        copy_bytes = 0
        hl_count = 0
        for row in self._model.rows():
            if not row.included or row.state == "done":
                continue
            if row.method == "hardlink" and row.hardlink_supported:
                hl_count += 1
            else:
                copy_bytes += row.total_size
        free_bytes = -1
        if self.project and self.project.vfx_root:
            check_dir = self.project.vfx_root
            while check_dir and not os.path.exists(check_dir):
                parent = os.path.dirname(check_dir)
                if parent == check_dir:
                    break
                check_dir = parent
            if check_dir and os.path.exists(check_dir):
                try:
                    free_bytes = shutil.disk_usage(check_dir).free
                except OSError:
                    free_bytes = -1
        return copy_bytes, hl_count, free_bytes

    def _update_summary(self) -> None:
        rows = self._model.rows()
        total = len(rows)
        active_checked = [r for r in rows if r.included and r.state != "done"]
        done_count = sum(1 for r in rows if r.state == "done")
        new_shots = {r.shot_id for r in active_checked if r.is_new_shot and r.shot_id}
        warn_count = sum(1 for r in active_checked if r.state in ("exists", "duplicate", "same_source"))
        err_count = sum(1 for r in active_checked if r.state == "needs_shot")

        if total == 0:
            self.summary_lbl.setText("No media queued.")
            self.summary_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
            self.queue_summary_changed.emit(0, 0, self._is_scanning)
            return

        copy_bytes, hl_count, free_bytes = self._compute_copy_bytes_and_free_space()
        parts = [f"{len(active_checked)} queued"]
        if done_count:
            parts.append(f"{done_count} done")
        if new_shots:
            parts.append(f"{len(new_shots)} new shot(s)")
        if hl_count and copy_bytes == 0:
            parts.append(f"0 B copy ({hl_count} hardlink)")
        else:
            sz_txt = f"{format_file_size(copy_bytes)} to copy"
            if free_bytes >= 0:
                sz_txt += f" ({format_file_size(free_bytes)} free)"
            parts.append(sz_txt)
        if err_count:
            parts.append(f"✖ {err_count} missing shot")
        elif warn_count:
            parts.append(f"⚠ {warn_count} warning(s)")

        low_space = free_bytes >= 0 and copy_bytes > free_bytes
        if low_space:
            parts.append("⚠ LOW DISK SPACE")
            self.summary_lbl.setStyleSheet("color: #e06c75; font-weight: 600; font-size: 11px;")
        elif err_count:
            self.summary_lbl.setStyleSheet("color: #e06c75; font-size: 11px;")
        elif warn_count:
            self.summary_lbl.setStyleSheet("color: #e5c07b; font-size: 11px;")
        else:
            self.summary_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")

        self.summary_lbl.setText("  ·  ".join(parts))
        self.queue_summary_changed.emit(len(active_checked), total, self._is_scanning)

    def _update_selected_target_preview(self, *_args) -> None:
        sel = self._selected_row_indices()
        if not sel:
            self.target_preview_lbl.setText("Target: —")
            return
        row = self._model.row_at(sel[0])
        if not row or not row.target_dir:
            self.target_preview_lbl.setText("Target: (enter Sequence & Shot to resolve destination)")
            return
        full_preview = os.path.join(row.target_dir, row.output_display)
        self.target_preview_lbl.setText(f"Target: {full_preview}")

    # ------------------------------------------------------------------
    # INLINE & BATCH TABLE INTERACTIONS
    # ------------------------------------------------------------------

    def _selected_row_indices(self) -> List[int]:
        sel_model = self.table.selectionModel()
        if sel_model is None:
            return []
        rows = sorted({idx.row() for idx in sel_model.selectedRows()})
        if not rows:
            cur = self.table.currentIndex()
            if cur.isValid():
                rows = [cur.row()]
        return rows

    def _batch_target_indices(self) -> List[int]:
        """Returns selected row indices, or all active checked rows when nothing is selected."""
        sel = self._selected_row_indices()
        if sel:
            return sel
        return [i for i, r in enumerate(self._model.rows()) if r.included and r.state != "done"]

    def _on_model_row_edited(self, _row_idx: int) -> None:
        self._revalidate_all_rows()

    def _on_naming_mode_changed(self) -> None:
        self._model.set_naming_mode(self._current_naming_mode())
        self._revalidate_all_rows()

    def _on_table_clicked(self, index: QModelIndex) -> None:
        if not index.isValid() or self.is_ingesting():
            return
        if index.column() in _DROPDOWN_COLS:
            self.table.edit(index)

    def _on_table_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        if index.column() == _COL_SOURCE:
            row = self._model.row_at(index.row())
            if row:
                self._preview_row_source(row)

    def _preview_row_source(self, row: IngestQueueRow) -> None:
        files = row.source_info.get("files") or []
        if not files or not os.path.exists(files[0]):
            return
        djv = self.tool_registry.djv if self.tool_registry else None
        if djv and row.category == "media":
            fps = float(row.source_info.get("fps") or (self.project.fps if self.project else 24.0))
            ocio_cfg = self.project.effective_ocio_config if self.project else None
            ok, _msg = djv.play_media_list([files[0]], speed=fps, ocio_config=ocio_cfg)
            if ok:
                return
        open_path_in_os(files[0])

    def _on_batch_apply_seq(self) -> None:
        seq = sanitize_path_token(self.batch_seq_edit.text())
        if not seq:
            return
        targets = self._batch_target_indices()
        for idx in targets:
            row = self._model.row_at(idx)
            if row and row.state != "done":
                row.seq = seq
        self._revalidate_all_rows()

    def _on_batch_apply_shot(self) -> None:
        raw_sid = self.batch_shot_combo.currentText().strip()
        seq, shot = split_shot_id(raw_sid)
        seq = sanitize_path_token(seq)
        shot = sanitize_path_token(shot)
        if not seq or not shot:
            return
        shot = format_shot_id("", shot)
        targets = self._batch_target_indices()
        for idx in targets:
            row = self._model.row_at(idx)
            if row and row.state != "done":
                row.seq = seq
                row.shot = shot
        self._revalidate_all_rows()

    def _on_auto_number_shots(self) -> None:
        targets = [i for i in self._batch_target_indices() if (r := self._model.row_at(i)) and r.state != "done"]
        if not targets:
            return
        seqs = self._known_sequences()
        default_seq = sanitize_path_token(self.batch_seq_edit.text()) or (seqs[0] if seqs else "R01")
        # Suggest next free shot number in that sequence
        max_num = 0
        for sid in self.shot_ids:
            sq, sh = split_shot_id(sid)
            if sq.lower() == default_seq.lower():
                m = re.match(r"^(\d+)", sh)
                if m:
                    max_num = max(max_num, int(m.group(1)))
        default_start = max_num + 10 if max_num > 0 else 10

        dlg = _AutoNumberDialog(
            self,
            row_count=len(targets),
            existing_sequences=seqs or [default_seq],
            default_seq=default_seq,
            default_start=default_start,
            default_step=10,
        )
        if dlg.exec_() != QDialog.Accepted:
            return

        seq = dlg.sequence_name
        start = dlg.start_num
        step = dlg.step_num
        pad = dlg.padding
        for offset, idx in enumerate(targets):
            row = self._model.row_at(idx)
            if row:
                row.seq = seq
                row.shot = f"{start + offset * step:0{pad}d}"
        self._revalidate_all_rows()

    def _on_batch_apply_ident(self) -> None:
        ident = sanitize_path_token(self.batch_ident_combo.currentText())
        if not ident:
            return
        targets = self._batch_target_indices()
        for idx in targets:
            row = self._model.row_at(idx)
            if row and row.state != "done":
                row.identifier = ident
        self._revalidate_all_rows()

    def _on_batch_apply_method(self) -> None:
        method = str(self.batch_method_combo.currentData() or "copy")
        self._preferred_method = method
        set_default_ingest_method(method)
        targets = self._batch_target_indices()
        for idx in targets:
            row = self._model.row_at(idx)
            if row and row.state != "done":
                row.method = method
        self._revalidate_all_rows()

    def _on_auto_next_versions(self, row_indices: Optional[Sequence[int]] = None) -> None:
        """Resolve all existing/duplicate version collisions (or specified rows) to next free v####."""
        rows = self._model.rows()
        if row_indices is None:
            target_set = {
                i for i, r in enumerate(rows)
                if r.included and r.state in ("exists", "duplicate")
            }
            if not target_set:
                target_set = {i for i in self._batch_target_indices() if rows[i].state != "done"}
        else:
            target_set = set(row_indices)

        if not target_set:
            return

        reserved: Set[Tuple[str, str, str, str, str]] = set()
        for i, r in enumerate(rows):
            if i not in target_set and r.included and r.shot_id and r.state != "done":
                reserved.add((
                    r.shot_id.lower(),
                    r.category.lower(),
                    r.identifier.lower(),
                    r.variation.lower(),
                    r.version.lower(),
                ))

        for i in sorted(target_set):
            r = rows[i]
            if not r.seq or not r.shot or r.state == "done":
                continue
            r.version = self._next_available_version_for_batch(
                r.seq, r.shot, r.category, r.identifier, r.variation, reserved
            )
            r.version_user_edited = True

        self._revalidate_all_rows()

    def _on_remove_selected(self) -> None:
        if self.is_ingesting():
            return
        sel = self._selected_row_indices()
        if not sel:
            return
        self._model.remove_row_indices(sel)
        self._revalidate_all_rows()

    def _on_clear_done(self) -> None:
        if self.is_ingesting():
            return
        done_idxs = [i for i, r in enumerate(self._model.rows()) if r.state == "done"]
        if done_idxs:
            self._model.remove_row_indices(done_idxs)
            self._revalidate_all_rows()

    def _on_clear_all(self) -> None:
        if self.is_ingesting():
            return
        if self._discovery_worker:
            self._discovery_worker.cancel_pending()
        if self._probe_worker:
            self._probe_worker.clear_pending()
        self._model.clear_all()
        self.status_lbl.setVisible(False)
        self.progress_bar.setVisible(False)
        self._update_selected_target_preview()
        self._update_summary()

    def _on_toggle_selected_checked(self) -> None:
        if self.is_ingesting():
            return
        sel = self._selected_row_indices()
        if not sel:
            return
        rows = [self._model.row_at(i) for i in sel]
        rows = [r for r in rows if r is not None]
        if not rows:
            return
        new_state = not all(r.included for r in rows)
        for r in rows:
            r.included = new_state
        self._revalidate_all_rows()

    def _on_reset_output_names(self, indices: Sequence[int]) -> None:
        for i in indices:
            row = self._model.row_at(i)
            if row:
                row.custom_output_stem = ""
        self._revalidate_all_rows()

    def _on_table_context_menu(self, pos) -> None:
        if self.is_ingesting():
            return
        sel = self._selected_row_indices()
        if not sel:
            return
        rows = [self._model.row_at(i) for i in sel]
        rows = [r for r in rows if r is not None]
        if not rows:
            return

        menu = QMenu(self)
        menu.setStyleSheet(get_active_stylesheet())

        act_chk = menu.addAction(f"Check Selected ({len(rows)})")
        act_chk.triggered.connect(lambda: self._set_rows_included(sel, True))
        act_unchk = menu.addAction(f"Uncheck Selected ({len(rows)})")
        act_unchk.triggered.connect(lambda: self._set_rows_included(sel, False))
        menu.addSeparator()

        if self.shot_ids:
            shot_menu = menu.addMenu("Assign to Existing Shot")
            shot_menu.setStyleSheet(get_active_stylesheet())
            for sid in self.shot_ids[:40]:
                act_s = shot_menu.addAction(sid)
                act_s.triggered.connect(lambda _=False, s=sid, idxs=list(sel): self._assign_rows_to_shot(idxs, s))

        act_autonum = menu.addAction("Auto-Number Shots...")
        act_autonum.triggered.connect(self._on_auto_number_shots)

        meth_menu = menu.addMenu("Set Ingest Method")
        meth_menu.setStyleSheet(get_active_stylesheet())
        act_hl = meth_menu.addAction("Hardlink")
        act_hl.triggered.connect(lambda: self._set_rows_method(sel, "hardlink"))
        act_cp = meth_menu.addAction("Copy")
        act_cp.triggered.connect(lambda: self._set_rows_method(sel, "copy"))

        act_next_v = menu.addAction("Resolve to Next Free Version")
        act_next_v.triggered.connect(lambda: self._on_auto_next_versions(sel))

        if any(r.custom_output_stem for r in rows):
            act_reset_name = menu.addAction("Reset Output Name(s) to Auto")
            act_reset_name.triggered.connect(lambda: self._on_reset_output_names(sel))

        menu.addSeparator()
        if len(rows) == 1:
            act_play = menu.addAction("Play Source in DJV / Player")
            act_play.triggered.connect(lambda: self._preview_row_source(rows[0]))
            act_open = menu.addAction("Open Source Folder")
            act_open.triggered.connect(lambda: open_path_in_os(str(rows[0].source_info.get("source_dir") or "")))
            menu.addSeparator()

        act_rm = menu.addAction(f"Remove Selected ({len(rows)})")
        act_rm.triggered.connect(self._on_remove_selected)

        menu.exec_(self.table.viewport().mapToGlobal(pos))

    def _set_rows_included(self, indices: Sequence[int], included: bool) -> None:
        for i in indices:
            row = self._model.row_at(i)
            if row:
                row.included = included
        self._revalidate_all_rows()

    def _assign_rows_to_shot(self, indices: Sequence[int], shot_id: str) -> None:
        seq, shot = split_shot_id(shot_id)
        seq = sanitize_path_token(seq)
        shot = format_shot_id("", sanitize_path_token(shot))
        if not seq or not shot:
            return
        for i in indices:
            row = self._model.row_at(i)
            if row and row.state != "done":
                row.seq = seq
                row.shot = shot
        self._revalidate_all_rows()

    def _set_rows_method(self, indices: Sequence[int], method: str) -> None:
        self._preferred_method = method
        set_default_ingest_method(method)
        idx_c = self.batch_method_combo.findData(method)
        if idx_c >= 0:
            self.batch_method_combo.setCurrentIndex(idx_c)
        for i in indices:
            row = self._model.row_at(i)
            if row and row.state != "done":
                row.method = method
        self._revalidate_all_rows()

    # ------------------------------------------------------------------
    # BATCH INGESTION EXECUTION & COMPLETION
    # ------------------------------------------------------------------

    def is_ingesting(self) -> bool:
        return bool(self._ingest_worker and self._ingest_worker.isRunning())

    def cancel_ingest(self) -> None:
        if self._ingest_worker and self._ingest_worker.isRunning():
            self._ingest_worker.request_cancel()
            self.status_lbl.setText("Cancelling ingestion…")

    def _set_busy(self, busy: bool) -> None:
        self.drop_bar.setEnabled(not busy)
        self.batch_bar.setEnabled(not busy)
        self.renumber_chk.setEnabled(not busy)
        self.start_frame_spin.setEnabled((not busy) and self.renumber_chk.isChecked())
        self.update_specs_chk.setEnabled(not busy)
        self.table.setEditTriggers(
            QAbstractItemView.NoEditTriggers
            if busy
            else (
                QAbstractItemView.DoubleClicked
                | QAbstractItemView.EditKeyPressed
                | QAbstractItemView.AnyKeyPressed
            )
        )

    def start_ingest(self) -> bool:
        """Validate queued rows, handle collision prompts, and start non-blocking batch ingestion."""
        if self.is_ingesting():
            return False
        if not self.project or not self.repo or not self.ingester:
            return False

        self._revalidate_all_rows()
        active_rows = [r for r in self._model.rows() if r.included and r.state != "done"]
        if not active_rows:
            QMessageBox.information(
                self,
                "Nothing to Ingest",
                "Drop files or folders into the list and check at least one pending item to ingest.",
            )
            return False

        missing_shot = [r for r in active_rows if r.state == "needs_shot"]
        if missing_shot:
            QMessageBox.warning(
                self,
                "Missing Sequence / Shot",
                f"{len(missing_shot)} checked item(s) are missing a Sequence or Shot.\n\n"
                "Edit their Seq/Shot cells, use Set Shot / Auto-Number, or uncheck them before starting.",
            )
            return False

        dups = [r for r in active_rows if r.state == "duplicate"]
        if dups:
            QMessageBox.warning(
                self,
                "Duplicate Targets",
                f"{len(dups)} checked item(s) target the exact same destination folder.\n\n"
                "Click 'Auto-Next Versions' or adjust their Identifier / Variation / Version first.",
            )
            return False

        same_src = [r for r in active_rows if r.state == "same_source"]
        if same_src:
            reply = QMessageBox.question(
                self,
                "Source Already at Destination",
                f"{len(same_src)} checked item(s) already live inside their target folder and will be skipped safely.\n\n"
                "Continue with ingestion?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if reply != QMessageBox.Yes:
                return False

        # Handle existing-version collisions explicitly
        clean_overwrite = False
        existing_collisions = [r for r in active_rows if r.state == "exists"]
        if existing_collisions:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Existing Version(s) Detected")
            box.setText(
                f"{len(existing_collisions)} checked item(s) target version folder(s) that already contain media on disk."
            )
            box.setInformativeText(
                "Would you like to auto-increment those items to the next free version, "
                "or overwrite the existing files in those target folders (child variation folders are preserved)?"
            )
            btn_inc = box.addButton("Auto-Increment Versions", QMessageBox.AcceptRole)
            btn_ovr = box.addButton("Overwrite Existing", QMessageBox.DestructiveRole)
            btn_can = box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(btn_inc)
            box.exec_()
            clicked = box.clickedButton()
            if clicked == btn_can or clicked is None:
                return False
            if clicked == btn_inc:
                self._on_auto_next_versions()
                active_rows = [r for r in self._model.rows() if r.included and r.state != "done"]
            elif clicked == btn_ovr:
                clean_overwrite = True

        # Pre-flight disk space check for copy bytes
        copy_bytes, _hl_count, free_bytes = self._compute_copy_bytes_and_free_space()
        if free_bytes >= 0 and copy_bytes > free_bytes:
            reply = QMessageBox.warning(
                self,
                "Insufficient Disk Space",
                f"Queued Copy items require {format_file_size(copy_bytes)}, "
                f"but only {format_file_size(free_bytes)} is free on the target drive.\n\n"
                "Continue anyway?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return False

        renum = self.renumber_chk.isChecked()
        target_sf = int(self.start_frame_spin.value())
        naming_mode = self._current_naming_mode()
        update_specs = self.update_specs_chk.isChecked()
        artist = str(load_user_settings().get("artist_name") or get_default_artist_name()).strip()

        # Pre-create any genuinely new shots on the main thread WITHOUT clobbering existing shots' handles/specs!
        jobs: List[Dict[str, Any]] = []
        created_new_shots: Set[str] = set()
        for row in active_rows:
            norm_id = row.shot_id
            existed_before = self.project.get_shot(norm_id) is not None
            if row.source_info.get("is_sequence"):
                s_frame = target_sf if renum else int(row.source_info.get("start_frame", target_sf))
            else:
                s_frame = target_sf

            if not existed_before:
                self.repo.ensure_shot(
                    self.project,
                    norm_id,
                    start_frame=s_frame,
                    handles=int(self.project.default_handles if self.project else DEFAULT_HANDLES),
                    preserve_existing=True,
                    save_project=False,
                )
                created_new_shots.add(norm_id)

            mode_key = MediaIngesterTool.resolve_mode_key(row.method, naming_mode=naming_mode)
            jobs.append({
                "uid": row.uid,
                "seq": row.seq,
                "shot": row.shot,
                "norm_id": norm_id,
                "category": row.category,
                "identifier": row.identifier,
                "variation": row.variation,
                "version": row.version,
                "mode": mode_key,
                "custom_base_name": row.custom_output_stem,
                "clean_overwrite": clean_overwrite and row.state == "exists",
                "source_info": copy.deepcopy(row.source_info),
                "was_new_shot": norm_id in created_new_shots,
                "s_frame": s_frame,
            })

        self._pending_batch_meta = {
            "update_specs": update_specs,
            "total": len(jobs),
            "last_shot_id": "",
            "last_target_dir": "",
            "errors": [],
        }

        self._set_busy(True)
        self.status_lbl.setVisible(True)
        self.status_lbl.setText(f"Starting batch ingestion ({len(jobs)} item(s))…")
        self.progress_bar.setVisible(True)
        self.progress_bar.setMaximum(1000)
        self.progress_bar.setValue(0)

        worker = _BatchMediaIngestWorker(
            ingester=self.ingester,
            project=self.project,
            repo=self.repo,
            jobs=jobs,
            renumber=renum,
            target_start_frame=target_sf,
            artist=artist,
            parent=self,
        )
        worker.item_started.connect(self._on_worker_item_started)
        worker.item_progress.connect(self._on_worker_item_progress)
        worker.item_finished.connect(self._on_worker_item_finished)
        worker.batch_finished.connect(self._on_worker_batch_finished)
        self._ingest_worker = worker
        self.ingest_started.emit()
        worker.start()
        return True

    def run_ingest(self) -> bool:
        """Backwards-compatible alias that starts non-blocking ingestion."""
        return self.start_ingest()

    def _on_worker_item_started(self, row_uid: int, idx: int, total: int) -> None:
        self._pending_batch_meta["cur_idx"] = idx
        self._pending_batch_meta["total"] = total
        r_idx = self._model.index_of_uid(row_uid)
        if r_idx >= 0:
            row = self._model.row_at(r_idx)
            if row:
                row.state = "ingesting"
                row.status_text = "Ingesting 0%"
                self._model.notify_rows_changed([r_idx], cols=[_COL_STATUS])
        self.status_lbl.setText(f"[{idx + 1}/{total}] Ingesting…")

    def _on_worker_item_progress(self, row_uid: int, permille: int, label: str) -> None:
        total = max(1, int(self._pending_batch_meta.get("total", 1)))
        cur_idx = int(self._pending_batch_meta.get("cur_idx", 0))
        overall = min(1000, int(((cur_idx * 1000) + permille) // total))
        self.progress_bar.setValue(overall)
        if label:
            self.status_lbl.setText(f"[{cur_idx + 1}/{total}] {label}")
        r_idx = self._model.index_of_uid(row_uid)
        if r_idx >= 0:
            row = self._model.row_at(r_idx)
            if row and row.state == "ingesting":
                pct = permille // 10
                if pct != row.progress_pct:
                    row.progress_pct = pct
                    row.status_text = f"Ingesting {pct}%"
                    self._model.notify_rows_changed([r_idx], cols=[_COL_STATUS])

    def _on_worker_item_finished(
        self,
        row_uid: int,
        ok: bool,
        msg: str,
        norm_id: str,
        target_dir: str,
        thumb_paths: List[str],
        job: Dict[str, Any],
    ) -> None:
        r_idx = self._model.index_of_uid(row_uid)
        row = self._model.row_at(r_idx) if r_idx >= 0 else None

        if ok and self.project:
            self._pending_batch_meta["last_shot_id"] = norm_id
            self._pending_batch_meta["last_target_dir"] = target_dir
            sh_obj = self.project.get_shot(norm_id)
            src_info = job.get("source_info") or {}
            is_primary_plate = (
                job.get("category") == "media"
                and (job.get("identifier") or "").lower() == "plate"
                and not (job.get("variation") or "")
            )
            should_update_specs = bool(self._pending_batch_meta.get("update_specs")) and sh_obj is not None and (
                bool(job.get("was_new_shot"))
                or is_primary_plate
                or (not sh_obj.resolution and job.get("category") == "media" and not job.get("variation"))
            )
            if should_update_specs and sh_obj is not None:
                s_frame = int(job.get("s_frame", self.start_frame_spin.value()))
                f_count = int(src_info.get("frame_count", 1))
                probed_fps = float(src_info.get("fps") or 0.0)
                eff_fps = probed_fps if probed_fps > 0 else self.project.fps
                if job.get("was_new_shot") or is_primary_plate:
                    sh_obj.start_frame = s_frame
                if f_count > 1:
                    sh_obj.duration = f"{f_count} ({f_count / max(1.0, eff_fps):.2f}s)"
                if src_info.get("resolution"):
                    sh_obj.set_field("resolution", src_info["resolution"])
                if probed_fps > 0:
                    sh_obj.fps = probed_fps
                if not sh_obj.name or sh_obj.name == f"{norm_id}_plate":
                    sh_obj.name = os.path.splitext(src_info.get("display_name", ""))[0] or f"{norm_id}_plate"

            for tp in thumb_paths:
                clear_thumbnail_pixmap_cache(tp)

            if row:
                row.state = "done"
                row.included = False
                row.status_text = "✔ Done"
                row.status_detail = msg
                self._model.notify_rows_changed([r_idx])
        else:
            if row:
                was_cancel = "cancelled" in (msg or "").lower()
                row.state = "cancelled" if was_cancel else "failed"
                row.status_text = "Cancelled" if was_cancel else "✖ Failed"
                row.status_detail = msg
                self._model.notify_rows_changed([r_idx])
            if msg and "cancelled" not in msg.lower():
                self._pending_batch_meta.setdefault("errors", []).append(f"{norm_id}: {msg}")

    def _on_worker_batch_finished(
        self,
        success_count: int,
        fail_count: int,
        ingested_shot_ids: List[str],
        was_cancelled: bool,
    ) -> None:
        self._ingest_worker = None
        self._set_busy(False)
        self.progress_bar.setValue(1000 if (success_count > 0 and not was_cancelled) else self.progress_bar.value())

        last_sid = str(self._pending_batch_meta.get("last_shot_id") or "")
        last_dir = str(self._pending_batch_meta.get("last_target_dir") or "")

        if success_count > 0 and self.project and self.repo:
            self.repo.save(self.project)
            self.ingested_shot_id = last_sid
            self._refresh_known_shots()
            self.batch_ingest_completed.emit(list(ingested_shot_ids))
            self.ingest_completed.emit(last_sid, last_dir)

        self._revalidate_all_rows()

        if was_cancelled:
            summary_msg = f"Ingestion cancelled ({success_count} completed before cancel)."
            self.status_lbl.setText(summary_msg)
            self.ingest_finished.emit(False, last_sid, last_dir, summary_msg)
            return

        if fail_count == 0 and success_count > 0:
            summary_msg = (
                f"✔ Ingested {success_count} item(s) across {len(ingested_shot_ids)} shot(s). "
                "Drop more media anytime or click Close."
            )
            self.status_lbl.setText(summary_msg)
            self.ingest_finished.emit(True, last_sid, last_dir, summary_msg)
            return

        errors = self._pending_batch_meta.get("errors") or []
        summary_msg = f"Completed {success_count} item(s), {fail_count} failed."
        self.status_lbl.setText(summary_msg)
        if errors:
            QMessageBox.warning(
                self,
                "Ingestion Completed with Errors",
                summary_msg + "\n\n" + "\n".join(errors[:10]),
            )
        self.ingest_finished.emit(fail_count == 0 and success_count > 0, last_sid, last_dir, summary_msg)
