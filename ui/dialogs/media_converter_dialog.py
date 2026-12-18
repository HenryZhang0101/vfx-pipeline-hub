"""Complete Media Converter dialog: Slate, OCIO/LUT Color Space Transform, Codecs, Resolution & Nested Variations."""

import copy
import os
import re
import tempfile
import threading
from typing import Any, Dict, List, Optional, Sequence

from qtpy.QtCore import Qt, QThread, Signal
from qtpy.QtGui import QColor, QFont, QPixmap
from qtpy.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import (
    DEFAULT_EXPORT_FOLDER,
    delete_converter_preset,
    get_converter_presets,
    open_path_in_os,
    save_converter_preset,
)
from core.color import (
    COLOR_TRANSFORM_MODES,
    FFMPEG_COLOR_PRESETS,
    ColorTransformSpec,
    inspect_ocio_config,
)
from tools.media_ingester import normalize_version_str, sanitize_filename_stem, sanitize_path_token
from tools.slate_delivery_tool import (
    CODEC_PROFILES,
    COMMON_CONVERTER_VARIATIONS,
    EXR_COMPRESSIONS,
    SCALE_FIT_MODES,
    ConversionSpec,
    ResolutionSpec,
    build_builtin_converter_presets,
    get_codec_profile,
    resolve_output_resolution,
)
from ui.theme import get_active_stylesheet
from ui.widgets.drop_overlay import (
    DropOverlayWidget,
    extract_local_drop_paths,
    has_local_drop_paths,
)


def _format_slate_version(ver_str: str) -> str:
    digits = re.sub(r"[^0-9]", "", str(ver_str or ""))
    if digits:
        return f"V{int(digits):03d}"
    return (ver_str or "V001").upper()


class _BatchMediaConvertWorker(QThread):
    """Background worker running Media Converter jobs sequentially into nested Media Variation folders."""

    clip_started = Signal(int, str)  # row_idx, stem
    clip_progress = Signal(int, int, int, str)  # row_idx, done_frames, total_frames, status_text
    clip_finished = Signal(int, bool, str, str)  # row_idx, ok, msg, target_dir
    batch_finished = Signal(int, int, list, list, list, bool)  # ok_n, total, errors, dirs, shot_ids, cancelled

    def __init__(
        self,
        slate_tool,
        project,
        repo,
        clips: List[Dict[str, Any]],
        spec: ConversionSpec,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.slate_tool = slate_tool
        self.project = project
        self.repo = repo
        self.clips = [copy.deepcopy(c) for c in clips]
        self.spec = ConversionSpec.from_dict(spec.to_dict())
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        success_count = 0
        errors: List[str] = []
        exported_dirs: List[str] = []
        affected_shots: List[str] = []
        total = len(self.clips)

        for idx, clip in enumerate(self.clips):
            if self._cancel_event.is_set():
                break

            target_dir = self.slate_tool.resolve_variation_output_dir(
                self.project, clip, self.spec.variation
            )
            stem = (clip.get("output_name") or "").strip() or (
                f"{clip.get('shot_id', 'SHOT')}_{clip.get('identifier', 'comp')}_{self.spec.variation}_{clip.get('client_version') or clip.get('stem_version') or 'v0001'}"
            )
            stem = sanitize_filename_stem(stem) or "output_clip"
            self.clip_started.emit(idx, stem)

            def _on_prog(done_f: int, total_f: int, status_text: str, _idx: int = idx) -> None:
                self.clip_progress.emit(_idx, done_f, total_f, status_text)

            try:
                ok, res_msg, out_dir = self.slate_tool.convert_clip(
                    clip_info=clip,
                    output_dir=target_dir,
                    output_stem=stem,
                    spec=self.spec,
                    project=self.project,
                    repo=self.repo,
                    write_metadata=True,
                    generate_thumb=True,
                    clean_target_dir=True,
                    cancel_check=self._cancel_event.is_set,
                    progress_callback=_on_prog,
                )
            except Exception as e:
                ok, res_msg, out_dir = False, str(e), target_dir

            if self._cancel_event.is_set() and not ok:
                self.clip_finished.emit(idx, False, "Cancelled", out_dir)
                break

            if ok:
                success_count += 1
                if out_dir and out_dir not in exported_dirs:
                    exported_dirs.append(out_dir)
                sid = str(clip.get("shot_id") or "").strip()
                if sid and sid not in affected_shots:
                    affected_shots.append(sid)
                self.clip_finished.emit(idx, True, res_msg, out_dir)
            else:
                errors.append(f"{stem}: {res_msg}")
                self.clip_finished.emit(idx, False, res_msg, out_dir)

        self.batch_finished.emit(
            success_count,
            total,
            errors,
            exported_dirs,
            affected_shots,
            self._cancel_event.is_set(),
        )


class _SlatePreviewWorker(QThread):
    """Background worker for rendering the color-managed Frame 1000 VFX Slate preview PNG."""

    preview_ready = Signal(str)
    preview_failed = Signal(str)

    def __init__(
        self,
        slate_tool,
        clip: Dict[str, Any],
        out_png: str,
        color_spec: ColorTransformSpec,
        res_spec: ResolutionSpec,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.slate_tool = slate_tool
        self.clip = copy.deepcopy(clip)
        self.out_png = out_png
        self.color_spec = ColorTransformSpec.from_dict(color_spec.to_dict())
        self.res_spec = ResolutionSpec.from_dict(res_spec.to_dict())

    def run(self) -> None:
        try:
            self.slate_tool.generate_slate_preview_png(
                self.clip,
                self.out_png,
                color_spec=self.color_spec,
                res_spec=self.res_spec,
            )
            self.preview_ready.emit(self.out_png)
        except Exception as e:
            self.preview_failed.emit(str(e))


class _ExternalClipInspectWorker(QThread):
    """Background worker for inspecting dropped/browsed external clips via ffprobe."""

    inspection_finished = Signal(list, list)  # clips, errors

    def __init__(self, slate_tool, paths: Sequence[str], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.slate_tool = slate_tool
        self.paths = list(paths)

    def run(self) -> None:
        infos: List[Dict[str, Any]] = []
        errors: List[str] = []
        for path in self.paths:
            try:
                infos.append(self.slate_tool.inspect_clip_source(path))
            except Exception as e:
                errors.append(f"{os.path.basename(path)}: {e}")
        self.inspection_finished.emit(infos, errors)


class MediaConverterDialog(QDialog):
    """
    Complete VFX Media Converter dialog:
      1. Optional Frame 1000 VFX Slate (with live color-managed preview)
      2. OCIO v2.4 Color Space Transform (Display/View, ColorSpace->ColorSpace, Look, .cube/.3dl LUT, FFmpeg fallback)
      3. Full Video & Image Sequence Codec selection (H.264, H.265, ProRes Proxy->4444 XQ, DNxHR, EXR, DPX, PNG, TIFF)
      4. Resolution & Aspect Scaling (Keep Source, %, Project Presets, Custom WxH; Fit/Pad, Fill/Crop, Fit Width, Stretch)
      5. Saves outputs directly as nested Media Variations (<shot>/<cat>/<ident>/<ver>/<variation>/) with Dropbox-safe media.meta.json
    """

    conversion_completed = Signal(list)  # List[str] affected shot_ids

    def __init__(
        self,
        parent,
        slate_tool,
        clips: List[Dict[str, Any]],
        project_root: str = "",
        initial_mode: str = "qt_review",
        export_folder: str = DEFAULT_EXPORT_FOLDER,
        project=None,
        repo=None,
    ):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.slate_tool = slate_tool
        self.project = project
        self.repo = repo
        self.project_root = project.vfx_root if (project and not project_root) else project_root
        self.export_folder = (
            (project.export_folder if project else export_folder) or DEFAULT_EXPORT_FOLDER
        ).strip() or DEFAULT_EXPORT_FOLDER
        self._ocio_config_path = project.effective_ocio_config if project else ""
        self._ocio_info = inspect_ocio_config(self._ocio_config_path)
        self._builtin_presets = build_builtin_converter_presets(self._ocio_config_path)

        # Normalize incoming clips so every clip carries source_version, client_version, category, notes
        self.clips: List[Dict[str, Any]] = [self._normalize_clip_dict(c) for c in (clips or [])]
        self._updating_ui = False
        self._updating_row = False
        self._preview_png_path = ""
        self._convert_worker: Optional[_BatchMediaConvertWorker] = None
        self._preview_worker: Optional[_SlatePreviewWorker] = None
        self._inspect_worker: Optional[_ExternalClipInspectWorker] = None
        self._close_after_cancel = False

        proj_suffix = f" — {project.name}" if (project and project.name) else ""
        self.setWindowTitle(f"Media Converter{proj_suffix}")
        self.setMinimumSize(1020, 620)
        self.resize(1300, 780)
        self.setStyleSheet(get_active_stylesheet())

        self._build_ui()
        self._drop_overlay = DropOverlayWidget(self)

        # Pick starting preset matching initial_mode
        start_preset = (
            "Client Delivery (ProRes 4444)"
            if initial_mode == "qt_delivery"
            else "QC Review (Slate + H.264)"
        )
        p_idx = self.preset_combo.findText(start_preset)
        if p_idx >= 0:
            self.preset_combo.setCurrentIndex(p_idx)
        self._apply_preset_by_name(self.preset_combo.currentText())
        self._populate_table()

    @staticmethod
    def _normalize_clip_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
        c = dict(raw or {})
        src_ver = normalize_version_str(
            str(c.get("source_version") or c.get("stem_version") or c.get("version") or "v0001")
        )
        c["source_version"] = src_ver
        c["stem_version"] = src_ver
        if not c.get("client_version"):
            c["client_version"] = src_ver
        else:
            c["client_version"] = normalize_version_str(str(c["client_version"]))
        c["version"] = _format_slate_version(c["client_version"])
        c["category"] = "assets" if str(c.get("category") or "media").lower() == "assets" else "media"
        c.setdefault("notes", "")
        c.setdefault("custom_output_name", False)
        return c

    # ------------------------------------------------------------------
    # UI CONSTRUCTION
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        # 1. TOP PRESET, VARIATION & SLATE BAR
        self.preset_bar = QFrame(self)
        self.preset_bar.setObjectName("card_frame")
        pb_l = QHBoxLayout(self.preset_bar)
        pb_l.setContentsMargins(10, 7, 10, 7)
        pb_l.setSpacing(8)

        pb_l.addWidget(QLabel("Preset:"))
        self.preset_combo = QComboBox()
        self.preset_combo.setMinimumWidth(210)
        self._reload_preset_combo()
        self.preset_combo.currentTextChanged.connect(self._on_preset_selected)
        pb_l.addWidget(self.preset_combo)

        self.save_preset_btn = QPushButton("Save...")
        self.save_preset_btn.setToolTip("Save current Slate, Color, Codec, and Resolution settings as a reusable preset")
        self.save_preset_btn.clicked.connect(self._on_save_preset)
        pb_l.addWidget(self.save_preset_btn)

        self.del_preset_btn = QPushButton("Delete")
        self.del_preset_btn.setToolTip("Delete selected custom preset")
        self.del_preset_btn.clicked.connect(self._on_delete_preset)
        pb_l.addWidget(self.del_preset_btn)

        pb_l.addSpacing(10)
        pb_l.addWidget(QLabel("Variation:"))
        self.variation_combo = QComboBox()
        self.variation_combo.setEditable(True)
        self.variation_combo.setMinimumWidth(115)
        for v in COMMON_CONVERTER_VARIATIONS:
            self.variation_combo.addItem(v)
        self.variation_combo.currentTextChanged.connect(self._on_variation_or_spec_changed)
        pb_l.addWidget(self.variation_combo)

        pb_l.addSpacing(8)
        self.include_slate_chk = QCheckBox("Add Frame 1000 VFX Slate")
        self.include_slate_chk.setChecked(True)
        self.include_slate_chk.toggled.connect(self._on_slate_toggled)
        pb_l.addWidget(self.include_slate_chk)

        pb_l.addStretch(1)
        self.dest_hint_lbl = QLabel("Saves into <shot>/<cat>/<ident>/<ver>/<variation>/")
        self.dest_hint_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        pb_l.addWidget(self.dest_hint_lbl)

        root.addWidget(self.preset_bar)

        # 2. THREE MODULAR CONVERSION CARDS: COLOR SPACE | CODEC | RESOLUTION
        self.settings_row = QWidget(self)
        s_row = QHBoxLayout(self.settings_row)
        s_row.setContentsMargins(0, 0, 0, 0)
        s_row.setSpacing(8)

        # --- Card A: Color Space Transform ---
        self.color_grp = QGroupBox("Color Space Transform")
        cg = QGridLayout(self.color_grp)
        cg.setHorizontalSpacing(8)
        cg.setVerticalSpacing(6)

        cg.addWidget(QLabel("Mode:"), 0, 0)
        self.color_mode_combo = QComboBox()
        for m_key, m_lbl in COLOR_TRANSFORM_MODES:
            if m_key in ("ocio_display", "ocio_colorspace") and not self._ocio_info.get("available"):
                continue
            self.color_mode_combo.addItem(m_lbl, m_key)
        self.color_mode_combo.currentIndexChanged.connect(self._on_color_mode_changed)
        cg.addWidget(self.color_mode_combo, 0, 1, 1, 2)

        self.in_cs_lbl = QLabel("Input:")
        cg.addWidget(self.in_cs_lbl, 1, 0)
        self.in_cs_combo = QComboBox()
        self.in_cs_combo.addItem("Auto (EXR → ACEScg / Video → Rec.709)", "Auto")
        for sp in self._ocio_info.get("colorspaces") or []:
            self.in_cs_combo.addItem(sp, sp)
        self.in_cs_combo.currentIndexChanged.connect(self._on_variation_or_spec_changed)
        cg.addWidget(self.in_cs_combo, 1, 1, 1, 2)

        self.disp_or_out_lbl = QLabel("Display:")
        cg.addWidget(self.disp_or_out_lbl, 2, 0)
        self.display_combo = QComboBox()
        for d in self._ocio_info.get("displays") or []:
            self.display_combo.addItem(d, d)
        self.display_combo.currentIndexChanged.connect(self._on_display_changed)
        cg.addWidget(self.display_combo, 2, 1)

        self.view_combo = QComboBox()
        self.view_combo.currentIndexChanged.connect(self._on_variation_or_spec_changed)
        cg.addWidget(self.view_combo, 2, 2)

        self.out_cs_combo = QComboBox()
        for sp in self._ocio_info.get("colorspaces") or []:
            self.out_cs_combo.addItem(sp, sp)
        self.out_cs_combo.currentIndexChanged.connect(self._on_variation_or_spec_changed)
        cg.addWidget(self.out_cs_combo, 2, 1, 1, 2)

        self.ff_preset_combo = QComboBox()
        for fpk, fpl in FFMPEG_COLOR_PRESETS:
            self.ff_preset_combo.addItem(fpl, fpk)
        self.ff_preset_combo.currentIndexChanged.connect(self._on_variation_or_spec_changed)
        cg.addWidget(self.ff_preset_combo, 2, 1, 1, 2)

        self.look_lbl = QLabel("Look / LUT:")
        cg.addWidget(self.look_lbl, 3, 0)
        self.look_combo = QComboBox()
        self.look_combo.addItem("No Look", "")
        for lk in self._ocio_info.get("looks") or []:
            self.look_combo.addItem(lk, lk)
        self.look_combo.currentIndexChanged.connect(self._on_variation_or_spec_changed)
        cg.addWidget(self.look_combo, 3, 1)

        lut_box = QHBoxLayout()
        lut_box.setSpacing(4)
        self.lut_edit = QLineEdit()
        self.lut_edit.setPlaceholderText("Optional .cube / .3dl LUT...")
        self.lut_edit.textChanged.connect(self._on_variation_or_spec_changed)
        lut_box.addWidget(self.lut_edit, 1)
        self.lut_browse_btn = QPushButton("…")
        self.lut_browse_btn.setToolTip("Browse for .cube or .3dl LUT file")
        self.lut_browse_btn.clicked.connect(self._on_browse_lut)
        lut_box.addWidget(self.lut_browse_btn)
        cg.addLayout(lut_box, 3, 2)

        if self._ocio_info.get("available"):
            ocio_badge = f"OCIO {self._ocio_info.get('ocio_version', '')} · {self._ocio_info.get('config_name', '')}"
        else:
            ocio_badge = "FFmpeg fallback (PyOpenColorIO not installed)"
        self.ocio_info_lbl = QLabel(ocio_badge)
        self.ocio_info_lbl.setStyleSheet("color: #9B9A97; font-size: 10px;")
        cg.addWidget(self.ocio_info_lbl, 4, 0, 1, 3)

        s_row.addWidget(self.color_grp, 5)

        # --- Card B: Codec & Container ---
        self.codec_grp = QGroupBox("Codec & Format")
        cdg = QGridLayout(self.codec_grp)
        cdg.setHorizontalSpacing(8)
        cdg.setVerticalSpacing(6)

        cdg.addWidget(QLabel("Codec:"), 0, 0)
        self.codec_combo = QComboBox()
        for prof in CODEC_PROFILES:
            self.codec_combo.addItem(f"[{prof['group']}] {prof['label']}", prof["id"])
        self.codec_combo.currentIndexChanged.connect(self._on_codec_changed)
        cdg.addWidget(self.codec_combo, 0, 1, 1, 2)

        cdg.addWidget(QLabel("Container:"), 1, 0)
        self.ext_combo = QComboBox()
        self.ext_combo.currentIndexChanged.connect(self._on_variation_or_spec_changed)
        cdg.addWidget(self.ext_combo, 1, 1, 1, 2)

        self.crf_lbl = QLabel("Quality (CRF):")
        cdg.addWidget(self.crf_lbl, 2, 0)
        self.crf_spin = QSpinBox()
        self.crf_spin.setRange(0, 51)
        self.crf_spin.setValue(16)
        self.crf_spin.setToolTip("Constant Rate Factor: 14 = visually lossless, 16 = high review, 20 = compact")
        self.crf_spin.valueChanged.connect(self._on_variation_or_spec_changed)
        cdg.addWidget(self.crf_spin, 2, 1)
        self.crf_hint_lbl = QLabel("Lower = higher quality")
        self.crf_hint_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        cdg.addWidget(self.crf_hint_lbl, 2, 2)

        self.exr_comp_lbl = QLabel("Compression:")
        cdg.addWidget(self.exr_comp_lbl, 2, 0)
        self.exr_comp_combo = QComboBox()
        for ck, cl in EXR_COMPRESSIONS:
            self.exr_comp_combo.addItem(cl, ck)
        cdg.addWidget(self.exr_comp_combo, 2, 1, 1, 2)

        self.alpha_chk = QCheckBox("Preserve Alpha Channel (RGBA)")
        self.alpha_chk.setChecked(False)
        cdg.addWidget(self.alpha_chk, 3, 0, 1, 3)

        cdg.setRowStretch(4, 1)
        s_row.addWidget(self.codec_grp, 4)

        # --- Card C: Resolution & Scaling ---
        self.res_grp = QGroupBox("Resolution & Scaling")
        rg = QGridLayout(self.res_grp)
        rg.setHorizontalSpacing(8)
        rg.setVerticalSpacing(6)

        rg.addWidget(QLabel("Resolution:"), 0, 0)
        self.res_combo = QComboBox()
        self.res_combo.addItem("Keep Source Resolution", ("source", 0, 0))
        self.res_combo.addItem("75% Scale", ("percent", 75, 75))
        self.res_combo.addItem("50% Scale (Half-Res)", ("percent", 50, 50))
        self.res_combo.addItem("25% Scale (Proxy)", ("percent", 25, 25))
        if self.project and getattr(self.project, "resolution_presets", None):
            for pr in self.project.resolution_presets:
                pw, ph = int(round(pr.width)), int(round(pr.height))
                self.res_combo.addItem(f"{pr.name} ({pw}×{ph})", ("custom", pw, ph))
        else:
            for name, pw, ph in (
                ("HD 1080p", 1920, 1080),
                ("2K DCI", 2048, 1080),
                ("UHD 4K", 3840, 2160),
                ("HD 720p", 1280, 720),
            ):
                self.res_combo.addItem(f"{name} ({pw}×{ph})", ("custom", pw, ph))
        self.res_combo.addItem("Custom W × H…", ("custom_manual", 1920, 1080))
        self.res_combo.currentIndexChanged.connect(self._on_res_preset_changed)
        rg.addWidget(self.res_combo, 0, 1, 1, 3)

        rg.addWidget(QLabel("Dimensions:"), 1, 0)
        self.res_w_spin = QSpinBox()
        self.res_w_spin.setRange(16, 16384)
        self.res_w_spin.setSingleStep(2)
        self.res_w_spin.setValue(1920)
        self.res_w_spin.valueChanged.connect(self._on_variation_or_spec_changed)
        rg.addWidget(self.res_w_spin, 1, 1)

        x_lbl = QLabel("×")
        x_lbl.setAlignment(Qt.AlignCenter)
        rg.addWidget(x_lbl, 1, 2)

        self.res_h_spin = QSpinBox()
        self.res_h_spin.setRange(16, 16384)
        self.res_h_spin.setSingleStep(2)
        self.res_h_spin.setValue(1080)
        self.res_h_spin.valueChanged.connect(self._on_variation_or_spec_changed)
        rg.addWidget(self.res_h_spin, 1, 3)

        rg.addWidget(QLabel("Fit Mode:"), 2, 0)
        self.scale_fit_combo = QComboBox()
        for fk, fl in SCALE_FIT_MODES:
            self.scale_fit_combo.addItem(fl, fk)
        self.scale_fit_combo.currentIndexChanged.connect(self._on_variation_or_spec_changed)
        rg.addWidget(self.scale_fit_combo, 2, 1, 1, 3)

        rg.setRowStretch(3, 1)
        s_row.addWidget(self.res_grp, 4)

        root.addWidget(self.settings_row)

        # 3. BATCH NAMING & CLIENT VERSION BAR
        self.rename_bar = QFrame(self)
        self.rename_bar.setObjectName("card_frame")
        rl = QHBoxLayout(self.rename_bar)
        rl.setContentsMargins(10, 6, 10, 6)
        rl.setSpacing(6)

        rl.addWidget(QLabel("Pattern:"))
        self.pattern_combo = QComboBox()
        self.pattern_combo.setEditable(True)
        self.pattern_combo.setMinimumWidth(220)
        for pat in (
            "{shot_id}_{ident}_{var}_{client_ver}",
            "{shot_id}_{ident}_{var}_{version}",
            "{shot_id}_{client_ver}",
            "{shot_id}_{ident}_{client_ver}",
            "{shot_id}_{date}_{client_ver}",
        ):
            self.pattern_combo.addItem(pat)
        rl.addWidget(self.pattern_combo)

        apply_pat_btn = QPushButton("Apply Pattern")
        apply_pat_btn.clicked.connect(self._on_apply_batch_pattern)
        rl.addWidget(apply_pat_btn)

        rl.addSpacing(8)
        rl.addWidget(QLabel("Client Ver:"))
        self.batch_cver_edit = QLineEdit()
        self.batch_cver_edit.setPlaceholderText("e.g. v0001")
        self.batch_cver_edit.setMinimumWidth(72)
        rl.addWidget(self.batch_cver_edit)

        apply_cver_btn = QPushButton("Set Client Ver")
        apply_cver_btn.setToolTip("Set Client Version & Slate Version on all queued clips (preserves internal source version)")
        apply_cver_btn.clicked.connect(self._on_apply_batch_client_ver)
        rl.addWidget(apply_cver_btn)

        rl.addSpacing(8)
        self.find_edit = QLineEdit()
        self.find_edit.setPlaceholderText("Find…")
        self.find_edit.setMinimumWidth(72)
        rl.addWidget(self.find_edit)

        self.replace_edit = QLineEdit()
        self.replace_edit.setPlaceholderText("Replace…")
        self.replace_edit.setMinimumWidth(72)
        rl.addWidget(self.replace_edit)

        replace_btn = QPushButton("Replace")
        replace_btn.clicked.connect(self._on_apply_find_replace)
        rl.addWidget(replace_btn)

        rl.addStretch(1)
        self.add_file_btn = QPushButton("+ Add Clip...")
        self.add_file_btn.clicked.connect(self._on_add_external_clip)
        rl.addWidget(self.add_file_btn)

        self.rm_clip_btn = QPushButton("Remove")
        self.rm_clip_btn.clicked.connect(self._on_remove_selected_clip)
        rl.addWidget(self.rm_clip_btn)

        root.addWidget(self.rename_bar)

        # 4. MAIN SPLITTER: CLIP TABLE (LEFT) + INSPECTOR & LIVE COLOR-MANAGED SLATE PREVIEW (RIGHT)
        mid_splitter = QSplitter(Qt.Horizontal)

        left_w = QWidget()
        left_l = QVBoxLayout(left_w)
        left_l.setContentsMargins(0, 0, 0, 0)
        left_l.setSpacing(4)

        self.clip_table = QTableWidget(0, 7)
        self.clip_table.setAcceptDrops(False)
        self.clip_table.setHorizontalHeaderLabels([
            "Output Filename (Editable)",
            "Shot ID",
            "Source",
            "Client Ver",
            "Frames",
            "Target Res / FPS",
            "Status",
        ])
        self.clip_table.verticalHeader().setVisible(False)
        self.clip_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.clip_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.clip_table.setAlternatingRowColors(True)
        ch = self.clip_table.horizontalHeader()
        ch.setSectionResizeMode(0, QHeaderView.Stretch)
        ch.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        self.clip_table.itemSelectionChanged.connect(self._on_clip_row_selected)
        self.clip_table.itemChanged.connect(self._on_table_item_edited)
        left_l.addWidget(self.clip_table, 1)

        self.target_path_lbl = QLabel("Target: —")
        self.target_path_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.target_path_lbl.setStyleSheet(
            "color: #9B9A97; font-family: Consolas, Menlo, monospace; font-size: 11px; padding: 2px 4px;"
        )
        left_l.addWidget(self.target_path_lbl)

        mid_splitter.addWidget(left_w)

        right_w = QWidget()
        right_l = QVBoxLayout(right_w)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(6)

        self.meta_grp = QGroupBox("Selected Clip — Metadata & Slate")
        mg = QGridLayout(self.meta_grp)
        mg.setHorizontalSpacing(8)
        mg.setVerticalSpacing(6)

        mg.addWidget(QLabel("Output Name:"), 0, 0)
        self.ed_output_name = QLineEdit()
        self.ed_output_name.textEdited.connect(lambda val: self._update_selected_clip_field("output_name", val))
        mg.addWidget(self.ed_output_name, 0, 1, 1, 3)

        mg.addWidget(QLabel("Shot ID:"), 1, 0)
        self.ed_shot_id = QLineEdit()
        self.ed_shot_id.textEdited.connect(lambda val: self._update_selected_clip_field("shot_id", val))
        mg.addWidget(self.ed_shot_id, 1, 1)

        mg.addWidget(QLabel("Client Ver:"), 1, 2)
        self.ed_client_ver = QLineEdit()
        self.ed_client_ver.textEdited.connect(lambda val: self._update_selected_clip_field("client_version", val))
        mg.addWidget(self.ed_client_ver, 1, 3)

        mg.addWidget(QLabel("Date:"), 2, 0)
        self.ed_date = QLineEdit()
        self.ed_date.textEdited.connect(lambda val: self._update_selected_clip_field("date", val))
        mg.addWidget(self.ed_date, 2, 1)

        mg.addWidget(QLabel("Slate Ver:"), 2, 2)
        self.ed_version = QLineEdit()
        self.ed_version.textEdited.connect(lambda val: self._update_selected_clip_field("version", val))
        mg.addWidget(self.ed_version, 2, 3)

        mg.addWidget(QLabel("Frames Text:"), 3, 0)
        self.ed_frames = QLineEdit()
        self.ed_frames.textEdited.connect(lambda val: self._update_selected_clip_field("frames_display", val))
        mg.addWidget(self.ed_frames, 3, 1)

        mg.addWidget(QLabel("Slate Color:"), 3, 2)
        self.ed_colorspace = QLineEdit()
        self.ed_colorspace.textEdited.connect(lambda val: self._update_selected_clip_field("color_space", val))
        mg.addWidget(self.ed_colorspace, 3, 3)

        mg.addWidget(QLabel("Notes:"), 4, 0)
        self.ed_notes = QLineEdit()
        self.ed_notes.setPlaceholderText("Saved to variation media.meta.json…")
        self.ed_notes.textEdited.connect(lambda val: self._update_selected_clip_field("notes", val))
        mg.addWidget(self.ed_notes, 4, 1, 1, 3)

        right_l.addWidget(self.meta_grp)

        self.prev_grp = QGroupBox("Frame 1000 VFX Slate Preview (Color-Managed)")
        prev_l = QVBoxLayout(self.prev_grp)
        prev_l.setSpacing(6)

        self.preview_lbl = QLabel("Click 'Render Slate Preview' to preview Frame 1000")
        self.preview_lbl.setAlignment(Qt.AlignCenter)
        self.preview_lbl.setMinimumSize(380, 214)
        self.preview_lbl.setStyleSheet(
            "background-color: #141414; border: 1px solid #2F2F2F; border-radius: 5px; color: #9B9A97;"
        )
        prev_l.addWidget(self.preview_lbl, 1)

        self.prev_btn = QPushButton("Render Slate Preview")
        self.prev_btn.clicked.connect(self._on_render_slate_preview)
        prev_l.addWidget(self.prev_btn)

        right_l.addWidget(self.prev_grp, 1)
        mid_splitter.addWidget(right_w)
        mid_splitter.setStretchFactor(0, 6)
        mid_splitter.setStretchFactor(1, 5)
        root.addWidget(mid_splitter, 1)

        # 5. PROGRESS & FOOTER
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        root.addWidget(self.progress_bar)

        btn_row = QHBoxLayout()
        self.summary_lbl = QLabel("")
        self.summary_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        btn_row.addWidget(self.summary_lbl, 1)

        self.open_dir_btn = QPushButton("Open Variation Folder")
        self.open_dir_btn.clicked.connect(self._on_open_selected_variation_dir)
        btn_row.addWidget(self.open_dir_btn)

        self.cancel_btn = QPushButton("Cancel Conversion")
        self.cancel_btn.setObjectName("warn_btn")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.clicked.connect(self._on_cancel_conversion)
        btn_row.addWidget(self.cancel_btn)

        self.convert_btn = QPushButton("Convert Media")
        self.convert_btn.setObjectName("primary_btn")
        self.convert_btn.clicked.connect(self._on_run_conversion)
        btn_row.addWidget(self.convert_btn)

        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)

        root.addLayout(btn_row)

        self._on_display_changed()
        self._on_color_mode_changed()
        self._on_codec_changed()
        self._on_res_preset_changed()

    # ------------------------------------------------------------------
    # SPEC BUILDING & PRESET MANAGEMENT
    # ------------------------------------------------------------------

    def _reload_preset_combo(self, select_name: str = "") -> None:
        self._updating_ui = True
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        for name in self._builtin_presets.keys():
            self.preset_combo.addItem(name)
        custom = get_converter_presets()
        if custom:
            for name in sorted(custom.keys()):
                if name not in self._builtin_presets:
                    self.preset_combo.addItem(name)
        if select_name:
            idx = self.preset_combo.findText(select_name)
            if idx >= 0:
                self.preset_combo.setCurrentIndex(idx)
        self.preset_combo.blockSignals(False)
        self._updating_ui = False

    def _get_all_presets(self) -> Dict[str, Dict[str, Any]]:
        merged = dict(self._builtin_presets)
        merged.update(get_converter_presets())
        return merged

    def current_conversion_spec(self) -> ConversionSpec:
        codec_id = str(self.codec_combo.currentData() or "h264")
        profile = get_codec_profile(codec_id)
        ext = str(self.ext_combo.currentData() or profile["default_ext"])

        res_data = self.res_combo.currentData() or ("source", 0, 0)
        r_kind = res_data[0]
        if r_kind == "source":
            res_spec = ResolutionSpec(mode="source", scale_fit=str(self.scale_fit_combo.currentData() or "fit_pad"))
        elif r_kind == "percent":
            res_spec = ResolutionSpec(
                mode="percent",
                percent=int(res_data[1]),
                scale_fit=str(self.scale_fit_combo.currentData() or "fit_pad"),
            )
        else:
            res_spec = ResolutionSpec(
                mode="custom",
                width=self.res_w_spin.value(),
                height=self.res_h_spin.value(),
                scale_fit=str(self.scale_fit_combo.currentData() or "fit_pad"),
            )

        color_spec = ColorTransformSpec(
            mode=str(self.color_mode_combo.currentData() or "none"),
            ocio_config_path=self._ocio_config_path,
            input_colorspace=str(self.in_cs_combo.currentData() or "Auto"),
            display=str(self.display_combo.currentData() or ""),
            view=str(self.view_combo.currentData() or ""),
            output_colorspace=str(self.out_cs_combo.currentData() or ""),
            look=str(self.look_combo.currentData() or ""),
            lut_path=self.lut_edit.text().strip(),
            ffmpeg_preset=str(self.ff_preset_combo.currentData() or "linear_to_rec709"),
        )

        var_clean = sanitize_path_token(self.variation_combo.currentText()) or "converted"
        return ConversionSpec(
            variation=var_clean,
            include_slate=self.include_slate_chk.isChecked(),
            codec_id=codec_id,
            container=ext,
            crf=self.crf_spin.value(),
            exr_compression=str(self.exr_comp_combo.currentData() or "zip16"),
            preserve_alpha=self.alpha_chk.isChecked(),
            color=color_spec,
            resolution=res_spec,
        )

    def _apply_spec_to_ui(self, spec: ConversionSpec) -> None:
        self._updating_ui = True
        try:
            self.variation_combo.setCurrentText(spec.variation or "slated")
            self.include_slate_chk.setChecked(bool(spec.include_slate))

            # Color
            cm_idx = self.color_mode_combo.findData(spec.color.mode)
            if cm_idx >= 0:
                self.color_mode_combo.setCurrentIndex(cm_idx)
            in_idx = self.in_cs_combo.findData(spec.color.input_colorspace or "Auto")
            if in_idx >= 0:
                self.in_cs_combo.setCurrentIndex(in_idx)
            if spec.color.display:
                d_idx = self.display_combo.findData(spec.color.display)
                if d_idx >= 0:
                    self.display_combo.setCurrentIndex(d_idx)
            self._populate_views_for_current_display()
            if spec.color.view:
                v_idx = self.view_combo.findData(spec.color.view)
                if v_idx >= 0:
                    self.view_combo.setCurrentIndex(v_idx)
            if spec.color.output_colorspace:
                o_idx = self.out_cs_combo.findData(spec.color.output_colorspace)
                if o_idx >= 0:
                    self.out_cs_combo.setCurrentIndex(o_idx)
            lk_idx = self.look_combo.findData(spec.color.look or "")
            if lk_idx >= 0:
                self.look_combo.setCurrentIndex(lk_idx)
            self.lut_edit.setText(spec.color.lut_path or "")
            fp_idx = self.ff_preset_combo.findData(spec.color.ffmpeg_preset or "linear_to_rec709")
            if fp_idx >= 0:
                self.ff_preset_combo.setCurrentIndex(fp_idx)

            # Codec
            c_idx = self.codec_combo.findData(spec.codec_id)
            if c_idx >= 0:
                self.codec_combo.setCurrentIndex(c_idx)
            self._sync_codec_controls(preferred_ext=spec.container)
            self.crf_spin.setValue(int(spec.crf))
            ec_idx = self.exr_comp_combo.findData(spec.exr_compression or "zip16")
            if ec_idx >= 0:
                self.exr_comp_combo.setCurrentIndex(ec_idx)
            self.alpha_chk.setChecked(bool(spec.preserve_alpha))

            # Resolution
            if spec.resolution.mode == "source":
                self.res_combo.setCurrentIndex(0)
            elif spec.resolution.mode == "percent":
                matched = False
                for i in range(self.res_combo.count()):
                    d = self.res_combo.itemData(i)
                    if d and d[0] == "percent" and int(d[1]) == int(spec.resolution.percent):
                        self.res_combo.setCurrentIndex(i)
                        matched = True
                        break
                if not matched:
                    self.res_combo.setCurrentIndex(0)
            else:
                self.res_w_spin.setValue(int(spec.resolution.width))
                self.res_h_spin.setValue(int(spec.resolution.height))
                self.res_combo.setCurrentIndex(self.res_combo.count() - 1)
            sf_idx = self.scale_fit_combo.findData(spec.resolution.scale_fit or "fit_pad")
            if sf_idx >= 0:
                self.scale_fit_combo.setCurrentIndex(sf_idx)
        finally:
            self._updating_ui = False

        self._on_color_mode_changed()
        self._on_res_preset_changed()
        self._on_slate_toggled(self.include_slate_chk.isChecked())
        self._refresh_auto_output_names()
        self._update_summary_and_table_preview()

    def _apply_preset_by_name(self, preset_name: str) -> None:
        all_p = self._get_all_presets()
        data = all_p.get(preset_name)
        is_custom = preset_name in get_converter_presets() and preset_name not in self._builtin_presets
        self.del_preset_btn.setEnabled(is_custom)
        if data:
            self._apply_spec_to_ui(ConversionSpec.from_dict(data))

    def _on_preset_selected(self, preset_name: str) -> None:
        if self._updating_ui:
            return
        self._apply_preset_by_name(preset_name)

    def _on_save_preset(self) -> None:
        name, ok = QInputDialog.getText(self, "Save Converter Preset", "Preset Name:")
        if not ok or not name.strip():
            return
        clean = name.strip()
        if clean in self._builtin_presets:
            QMessageBox.information(self, "Reserved Name", "Please choose a different name from built-in presets.")
            return
        save_converter_preset(clean, self.current_conversion_spec().to_dict())
        self._reload_preset_combo(select_name=clean)
        self.del_preset_btn.setEnabled(True)

    def _on_delete_preset(self) -> None:
        name = self.preset_combo.currentText()
        if name in self._builtin_presets:
            return
        if delete_converter_preset(name):
            self._reload_preset_combo()
            self._apply_preset_by_name(self.preset_combo.currentText())

    # ------------------------------------------------------------------
    # DYNAMIC CONVERSION CARD UPDATES
    # ------------------------------------------------------------------

    def _populate_views_for_current_display(self) -> None:
        disp = str(self.display_combo.currentData() or "")
        views = (self._ocio_info.get("views_by_display") or {}).get(disp, [])
        cur_v = str(self.view_combo.currentData() or "")
        self.view_combo.blockSignals(True)
        self.view_combo.clear()
        for v in views:
            self.view_combo.addItem(v, v)
        idx = self.view_combo.findData(cur_v)
        if idx >= 0:
            self.view_combo.setCurrentIndex(idx)
        elif disp == self._ocio_info.get("default_display"):
            def_v_idx = self.view_combo.findData(self._ocio_info.get("default_view", ""))
            if def_v_idx >= 0:
                self.view_combo.setCurrentIndex(def_v_idx)
        self.view_combo.blockSignals(False)

    def _on_display_changed(self) -> None:
        self._populate_views_for_current_display()
        if not self._updating_ui:
            self._on_variation_or_spec_changed()

    def _on_color_mode_changed(self) -> None:
        mode = str(self.color_mode_combo.currentData() or "none")
        is_ocio_disp = mode == "ocio_display"
        is_ocio_cs = mode == "ocio_colorspace"
        is_ff = mode == "ffmpeg_preset"
        is_lut = mode == "lut"

        self.in_cs_lbl.setVisible(is_ocio_disp or is_ocio_cs)
        self.in_cs_combo.setVisible(is_ocio_disp or is_ocio_cs)

        self.disp_or_out_lbl.setVisible(is_ocio_disp or is_ocio_cs or is_ff)
        if is_ocio_disp:
            self.disp_or_out_lbl.setText("Display / View:")
        elif is_ocio_cs:
            self.disp_or_out_lbl.setText("Output Space:")
        elif is_ff:
            self.disp_or_out_lbl.setText("Preset:")

        self.display_combo.setVisible(is_ocio_disp)
        self.view_combo.setVisible(is_ocio_disp)
        self.out_cs_combo.setVisible(is_ocio_cs)
        self.ff_preset_combo.setVisible(is_ff)

        self.look_lbl.setVisible(mode != "none")
        self.look_lbl.setText("LUT File:" if is_lut else "Look / LUT:")
        self.look_combo.setVisible(is_ocio_disp or is_ocio_cs)
        self.lut_edit.setVisible(mode != "none")
        self.lut_browse_btn.setVisible(mode != "none")

        if not self._updating_ui:
            self._on_variation_or_spec_changed()

    def _on_browse_lut(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select 3D LUT File",
            "",
            "LUT Files (*.cube *.3dl *.csp);;All Files (*.*)",
        )
        if chosen:
            self.lut_edit.setText(os.path.normpath(chosen))

    def _sync_codec_controls(self, preferred_ext: str = "") -> None:
        codec_id = str(self.codec_combo.currentData() or "h264")
        prof = get_codec_profile(codec_id)
        cur_ext = preferred_ext or str(self.ext_combo.currentData() or prof["default_ext"])

        self.ext_combo.blockSignals(True)
        self.ext_combo.clear()
        for ext in prof["containers"]:
            self.ext_combo.addItem(ext, ext)
        e_idx = self.ext_combo.findData(cur_ext)
        self.ext_combo.setCurrentIndex(e_idx if e_idx >= 0 else 0)
        self.ext_combo.setEnabled(len(prof["containers"]) > 1)
        self.ext_combo.blockSignals(False)

        sup_crf = bool(prof.get("supports_crf"))
        sup_exr = bool(prof.get("supports_exr_comp"))
        sup_alpha = bool(prof.get("supports_alpha"))

        self.crf_lbl.setVisible(sup_crf)
        self.crf_spin.setVisible(sup_crf)
        self.crf_hint_lbl.setVisible(sup_crf)
        if sup_crf and not self._updating_ui:
            self.crf_spin.setValue(int(prof.get("default_crf", 16)))

        self.exr_comp_lbl.setVisible(sup_exr)
        self.exr_comp_combo.setVisible(sup_exr)
        self.alpha_chk.setVisible(sup_alpha)

    def _on_codec_changed(self) -> None:
        self._sync_codec_controls()
        if not self._updating_ui:
            self._on_variation_or_spec_changed()

    def _on_res_preset_changed(self) -> None:
        data = self.res_combo.currentData() or ("source", 0, 0)
        kind = data[0]
        is_manual = kind == "custom_manual"
        is_fixed_preset = kind == "custom"

        if is_fixed_preset:
            self.res_w_spin.blockSignals(True)
            self.res_h_spin.blockSignals(True)
            self.res_w_spin.setValue(int(data[1]))
            self.res_h_spin.setValue(int(data[2]))
            self.res_w_spin.blockSignals(False)
            self.res_h_spin.blockSignals(False)

        self.res_w_spin.setEnabled(is_manual or is_fixed_preset)
        self.res_h_spin.setEnabled((is_manual or is_fixed_preset) and self.scale_fit_combo.currentData() != "fit_width")
        self.scale_fit_combo.setEnabled(kind != "source")

        if not self._updating_ui:
            self._on_variation_or_spec_changed()

    def _on_slate_toggled(self, checked: bool) -> None:
        self.prev_grp.setEnabled(bool(checked))
        if not self._updating_ui:
            self._on_variation_or_spec_changed()

    def _on_variation_or_spec_changed(self, *_args) -> None:
        if self._updating_ui:
            return
        # Update Fit Width disabling of height spinbox
        data = self.res_combo.currentData() or ("source", 0, 0)
        if data[0] in ("custom", "custom_manual"):
            self.res_h_spin.setEnabled(self.scale_fit_combo.currentData() != "fit_width")
        self._refresh_auto_output_names()
        self._update_summary_and_table_preview()

    # ------------------------------------------------------------------
    # CLIP TABLE, RENAMING & TARGET PREVIEW
    # ------------------------------------------------------------------

    def _compute_auto_output_name(self, clip: Dict[str, Any]) -> str:
        pat = self.pattern_combo.currentText().strip() or "{shot_id}_{ident}_{var}_{client_ver}"
        var_clean = sanitize_path_token(self.variation_combo.currentText()) or "converted"
        rendered = (
            pat.replace("{shot_id}", clip.get("shot_id", "SHOT"))
            .replace("{ident}", clip.get("identifier", "comp"))
            .replace("{var}", var_clean)
            .replace("{client_ver}", clip.get("client_version") or clip.get("source_version") or "v0001")
            .replace("{version}", clip.get("source_version") or clip.get("stem_version") or "v0001")
            .replace("{date}", clip.get("date", ""))
        )
        return sanitize_filename_stem(rendered) or "output_clip"

    def _refresh_auto_output_names(self) -> None:
        for c in self.clips:
            if not c.get("custom_output_name"):
                c["output_name"] = self._compute_auto_output_name(c)

    def _populate_table(self) -> None:
        self._updating_row = True
        self.clip_table.setRowCount(0)
        spec = self.current_conversion_spec()
        prof = get_codec_profile(spec.codec_id)
        for r_idx, c in enumerate(self.clips):
            if not c.get("output_name"):
                c["output_name"] = self._compute_auto_output_name(c)
            self.clip_table.insertRow(r_idx)

            out_item = QTableWidgetItem(c.get("output_name", "output_clip"))
            out_item.setFont(QFont("Segoe UI", 9, QFont.DemiBold))
            out_item.setForeground(QColor("#98c379"))
            self.clip_table.setItem(r_idx, 0, out_item)

            sid_item = QTableWidgetItem(c.get("shot_id", ""))
            sid_item.setFlags(sid_item.flags() & ~Qt.ItemIsEditable)
            self.clip_table.setItem(r_idx, 1, sid_item)

            src_tag = f"{c.get('identifier', 'comp')} {c.get('source_version', 'v0001')}"
            if c.get("source_variation"):
                src_tag += f"/{c['source_variation']}"
            src_item = QTableWidgetItem(src_tag)
            src_item.setFlags(src_item.flags() & ~Qt.ItemIsEditable)
            self.clip_table.setItem(r_idx, 2, src_item)

            cver_item = QTableWidgetItem(c.get("client_version", "v0001"))
            cver_item.setForeground(QColor("#61afef"))
            self.clip_table.setItem(r_idx, 3, cver_item)

            f_item = QTableWidgetItem(c.get("frames_display", ""))
            f_item.setFlags(f_item.flags() & ~Qt.ItemIsEditable)
            self.clip_table.setItem(r_idx, 4, f_item)

            ow, oh = resolve_output_resolution(
                int(c.get("width", 1920)),
                int(c.get("height", 1080)),
                spec.resolution,
                require_even=bool(prof.get("requires_even", True)),
            )
            rf_item = QTableWidgetItem(f"{ow}×{oh} @ {c.get('fps_display', '')}")
            rf_item.setFlags(rf_item.flags() & ~Qt.ItemIsEditable)
            self.clip_table.setItem(r_idx, 5, rf_item)

            st_item = QTableWidgetItem("Queued")
            st_item.setFlags(st_item.flags() & ~Qt.ItemIsEditable)
            st_item.setForeground(QColor("#9B9A97"))
            self.clip_table.setItem(r_idx, 6, st_item)

        self._updating_row = False
        if self.clips:
            self.clip_table.selectRow(0)
        self._update_summary_and_table_preview()

    def _update_summary_and_table_preview(self) -> None:
        spec = self.current_conversion_spec()
        prof = get_codec_profile(spec.codec_id)
        ext = spec.container if spec.container in prof["containers"] else prof["default_ext"]

        self._updating_row = True
        for r_idx, c in enumerate(self.clips):
            if r_idx < self.clip_table.rowCount():
                if not c.get("custom_output_name") and self.clip_table.item(r_idx, 0):
                    self.clip_table.item(r_idx, 0).setText(c.get("output_name", ""))
                ow, oh = resolve_output_resolution(
                    int(c.get("width", 1920)),
                    int(c.get("height", 1080)),
                    spec.resolution,
                    require_even=bool(prof.get("requires_even", True)),
                )
                if self.clip_table.item(r_idx, 5):
                    self.clip_table.item(r_idx, 5).setText(f"{ow}×{oh} @ {c.get('fps_display', '')}")
        self._updating_row = False

        color_lbl = spec.color.resolve_display_label("Passthrough")
        slate_txt = "Slate ON" if spec.include_slate else "No Slate"
        count = len(self.clips)
        self.dest_hint_lbl.setText(f"Saves to: <shot>/<cat>/<ident>/<ver>/{spec.variation}/")
        self.convert_btn.setText(f"Convert {count} Clip(s)" if count else "Convert Media")
        self.convert_btn.setEnabled(count > 0 and not (self._convert_worker and self._convert_worker.isRunning()))
        self.summary_lbl.setText(
            f"{prof['label']} ({ext})  ·  {slate_txt}  ·  Color: {color_lbl}  ·  Variation: {spec.variation}"
        )
        self._on_clip_row_selected()

    def _on_clip_row_selected(self) -> None:
        row = self.clip_table.currentRow()
        if row < 0 or row >= len(self.clips):
            self.target_path_lbl.setText("Target: —")
            return
        c = self.clips[row]
        spec = self.current_conversion_spec()
        prof = get_codec_profile(spec.codec_id)
        ext = spec.container if spec.container in prof["containers"] else prof["default_ext"]
        target_dir = self.slate_tool.resolve_variation_output_dir(self.project, c, spec.variation)
        stem = c.get("output_name", "output_clip")
        fname = f"{stem}.####{ext}" if prof["kind"] == "sequence" else f"{stem}{ext}"
        self.target_path_lbl.setText(f"Target: {os.path.join(target_dir, fname)}")

        self._updating_row = True
        self.ed_output_name.setText(c.get("output_name", ""))
        self.ed_shot_id.setText(c.get("shot_id", ""))
        self.ed_client_ver.setText(c.get("client_version", "v0001"))
        self.ed_version.setText(c.get("version", "V001"))
        self.ed_date.setText(c.get("date", ""))
        self.ed_frames.setText(c.get("frames_display", ""))
        disp_cs = (
            spec.color.resolve_display_label(c.get("color_space", "Rec.709 / 2.4"))
            if spec.color.mode != "none"
            else c.get("color_space", "Rec.709 / 2.4")
        )
        self.ed_colorspace.setText(disp_cs)
        self.ed_notes.setText(c.get("notes", ""))
        self._updating_row = False

    def _on_table_item_edited(self, item: QTableWidgetItem) -> None:
        if self._updating_row:
            return
        row = item.row()
        if row < 0 or row >= len(self.clips):
            return
        c = self.clips[row]
        col = item.column()
        if col == 0:
            new_name = sanitize_filename_stem(item.text().strip()) or "output_clip"
            c["output_name"] = new_name
            c["custom_output_name"] = True
            self._updating_row = True
            item.setText(new_name)
            self._updating_row = False
            if row == self.clip_table.currentRow():
                self._on_clip_row_selected()
        elif col == 3:
            norm_cv = normalize_version_str(item.text().strip(), default="v0001")
            c["client_version"] = norm_cv
            c["version"] = _format_slate_version(norm_cv)
            if not c.get("custom_output_name"):
                c["output_name"] = self._compute_auto_output_name(c)
            self._updating_row = True
            item.setText(norm_cv)
            if self.clip_table.item(row, 0):
                self.clip_table.item(row, 0).setText(c["output_name"])
            self._updating_row = False
            if row == self.clip_table.currentRow():
                self._on_clip_row_selected()

    def _update_selected_clip_field(self, key: str, value: str) -> None:
        if self._updating_row:
            return
        row = self.clip_table.currentRow()
        if row < 0 or row >= len(self.clips):
            return
        c = self.clips[row]
        val = value.strip()

        if key == "output_name":
            val = sanitize_filename_stem(val)
            c["output_name"] = val
            c["custom_output_name"] = bool(val)
        elif key == "client_version":
            norm_cv = normalize_version_str(val, default="v0001") if val else "v0001"
            c["client_version"] = norm_cv
            c["version"] = _format_slate_version(norm_cv)
            if not c.get("custom_output_name"):
                c["output_name"] = self._compute_auto_output_name(c)
        else:
            c[key] = val

        self._updating_row = True
        if key == "output_name" and self.clip_table.item(row, 0):
            self.clip_table.item(row, 0).setText(c["output_name"])
        elif key == "shot_id" and self.clip_table.item(row, 1):
            self.clip_table.item(row, 1).setText(val)
        elif key == "client_version":
            if self.clip_table.item(row, 3):
                self.clip_table.item(row, 3).setText(c["client_version"])
            if self.clip_table.item(row, 0):
                self.clip_table.item(row, 0).setText(c["output_name"])
            self.ed_version.setText(c["version"])
            self.ed_output_name.setText(c["output_name"])
        elif key == "frames_display" and self.clip_table.item(row, 4):
            self.clip_table.item(row, 4).setText(val)
        self._updating_row = False

        spec = self.current_conversion_spec()
        prof = get_codec_profile(spec.codec_id)
        ext = spec.container if spec.container in prof["containers"] else prof["default_ext"]
        target_dir = self.slate_tool.resolve_variation_output_dir(self.project, c, spec.variation)
        fname = f"{c.get('output_name', 'clip')}.####{ext}" if prof["kind"] == "sequence" else f"{c.get('output_name', 'clip')}{ext}"
        self.target_path_lbl.setText(f"Target: {os.path.join(target_dir, fname)}")

    def _on_apply_batch_pattern(self) -> None:
        self._updating_row = True
        for r_idx, c in enumerate(self.clips):
            c["custom_output_name"] = False
            c["output_name"] = self._compute_auto_output_name(c)
            if self.clip_table.item(r_idx, 0):
                self.clip_table.item(r_idx, 0).setText(c["output_name"])
        self._updating_row = False
        self._on_clip_row_selected()

    def _on_apply_batch_client_ver(self) -> None:
        raw = self.batch_cver_edit.text().strip()
        if not raw:
            return
        norm_cv = normalize_version_str(raw, default="v0001")
        slate_v = _format_slate_version(norm_cv)
        self._updating_row = True
        for r_idx, c in enumerate(self.clips):
            c["client_version"] = norm_cv
            c["version"] = slate_v
            if not c.get("custom_output_name"):
                c["output_name"] = self._compute_auto_output_name(c)
            if self.clip_table.item(r_idx, 3):
                self.clip_table.item(r_idx, 3).setText(norm_cv)
            if self.clip_table.item(r_idx, 0):
                self.clip_table.item(r_idx, 0).setText(c["output_name"])
        self._updating_row = False
        self._on_clip_row_selected()

    def _on_apply_find_replace(self) -> None:
        f_txt = self.find_edit.text()
        r_txt = self.replace_edit.text()
        if not f_txt:
            return
        self._updating_row = True
        for r_idx, c in enumerate(self.clips):
            new_n = sanitize_filename_stem(c.get("output_name", "").replace(f_txt, r_txt)) or "output_clip"
            c["output_name"] = new_n
            c["custom_output_name"] = True
            if self.clip_table.item(r_idx, 0):
                self.clip_table.item(r_idx, 0).setText(new_n)
        self._updating_row = False
        self._on_clip_row_selected()

    def _on_remove_selected_clip(self) -> None:
        row = self.clip_table.currentRow()
        if 0 <= row < len(self.clips):
            self.clips.pop(row)
            self._populate_table()

    def _on_open_selected_variation_dir(self) -> None:
        row = self.clip_table.currentRow()
        if row < 0 or row >= len(self.clips):
            return
        spec = self.current_conversion_spec()
        tdir = self.slate_tool.resolve_variation_output_dir(self.project, self.clips[row], spec.variation)
        if os.path.isdir(tdir):
            open_path_in_os(tdir)
        elif os.path.isdir(os.path.dirname(tdir)):
            open_path_in_os(os.path.dirname(tdir))
        else:
            QMessageBox.information(
                self,
                "Folder Not Created Yet",
                f"Variation folder will be created when converted:\n{tdir}",
            )

    # ------------------------------------------------------------------
    # EXTERNAL CLIPS & DRAG-AND-DROP
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event) -> None:
        if not (self._convert_worker and self._convert_worker.isRunning()) and has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
            self._drop_overlay.show_overlay(
                "Drop Clips to Add to Converter",
                "Video files or image sequences will be added to the batch queue",
            )
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if not (self._convert_worker and self._convert_worker.isRunning()) and has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._drop_overlay.hide_overlay()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        self._drop_overlay.hide_overlay()
        if self._convert_worker and self._convert_worker.isRunning():
            event.ignore()
            return
        paths = extract_local_drop_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self._inspect_external_paths(paths)
        else:
            event.ignore()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_drop_overlay") and self._drop_overlay.isVisible():
            self._drop_overlay.setGeometry(self.rect())

    def _on_add_external_clip(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Video File(s) or Image Sequence Frame(s)",
            "",
            "Media Files (*.mov *.mp4 *.mxf *.exr *.dpx *.png *.tif *.tiff *.jpg);;All Files (*.*)",
        )
        if chosen:
            self._inspect_external_paths(chosen)

    def _inspect_external_paths(self, paths: Sequence[str]) -> None:
        if self._inspect_worker and self._inspect_worker.isRunning():
            return
        self.add_file_btn.setEnabled(False)
        self.summary_lbl.setText(f"Inspecting {len(paths)} clip(s)…")
        worker = _ExternalClipInspectWorker(self.slate_tool, paths, self)
        worker.inspection_finished.connect(self._on_external_clips_inspected)
        worker.finished.connect(self._cleanup_inspect_worker)
        self._inspect_worker = worker
        worker.start()

    def _on_external_clips_inspected(self, infos: List[Dict[str, Any]], errors: List[str]) -> None:
        if infos:
            self.clips.extend(self._normalize_clip_dict(i) for i in infos)
            self._refresh_auto_output_names()
            self._populate_table()
        else:
            self._update_summary_and_table_preview()
        if errors:
            QMessageBox.warning(
                self,
                "Clip Inspection Error",
                "Some clips could not be inspected:\n\n" + "\n".join(errors[:5]),
            )

    def _cleanup_inspect_worker(self) -> None:
        self.add_file_btn.setEnabled(True)
        self._inspect_worker = None

    # ------------------------------------------------------------------
    # LIVE COLOR-MANAGED SLATE PREVIEW
    # ------------------------------------------------------------------

    def _on_render_slate_preview(self) -> None:
        if self._preview_worker and self._preview_worker.isRunning():
            return
        row = self.clip_table.currentRow()
        if row < 0 or row >= len(self.clips):
            return
        clip = self.clips[row]
        spec = self.current_conversion_spec()
        self.preview_lbl.setText("Rendering color-managed Frame 1000 Slate preview…")
        self.prev_btn.setEnabled(False)
        out_png = os.path.join(tempfile.gettempdir(), f"vfx_converter_slate_prev_{row}.png")
        worker = _SlatePreviewWorker(
            self.slate_tool,
            clip,
            out_png,
            color_spec=spec.color,
            res_spec=spec.resolution,
            parent=self,
        )
        worker.preview_ready.connect(self._on_slate_preview_ready)
        worker.preview_failed.connect(self._on_slate_preview_failed)
        worker.finished.connect(self._cleanup_preview_worker)
        self._preview_worker = worker
        worker.start()

    def _on_slate_preview_ready(self, out_png: str) -> None:
        self._preview_png_path = out_png
        pix = QPixmap(out_png)
        if not pix.isNull():
            scaled = pix.scaled(
                self.preview_lbl.size(),
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            self.preview_lbl.setPixmap(scaled)

    def _on_slate_preview_failed(self, err_msg: str) -> None:
        self.preview_lbl.setText(f"Preview Error:\n{err_msg}")

    def _cleanup_preview_worker(self) -> None:
        if not (self._convert_worker and self._convert_worker.isRunning()):
            self.prev_btn.setEnabled(True)
        self._preview_worker = None

    # ------------------------------------------------------------------
    # BATCH CONVERSION EXECUTION
    # ------------------------------------------------------------------

    def _set_busy(self, busy: bool) -> None:
        self.preset_bar.setEnabled(not busy)
        self.settings_row.setEnabled(not busy)
        self.rename_bar.setEnabled(not busy)
        self.meta_grp.setEnabled(not busy)
        self.prev_btn.setEnabled(not busy)
        self.convert_btn.setEnabled(not busy and len(self.clips) > 0)
        self.cancel_btn.setVisible(busy)
        self.cancel_btn.setEnabled(busy)
        self.cancel_btn.setText("Cancel Conversion")
        self.clip_table.setEditTriggers(
            QAbstractItemView.NoEditTriggers
            if busy
            else (QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        )

    def _on_run_conversion(self) -> None:
        if not self.clips or (self._convert_worker and self._convert_worker.isRunning()):
            return
        spec = self.current_conversion_spec()
        if not sanitize_path_token(spec.variation):
            QMessageBox.warning(self, "Variation Name", "Enter a valid Variation folder name (e.g. slated, qc, delivery).")
            return
        if spec.color.mode == "lut" and (not spec.color.lut_path or not os.path.isfile(spec.color.lut_path)):
            QMessageBox.warning(self, "LUT File Missing", "Please choose a valid .cube or .3dl LUT file.")
            return

        self._close_after_cancel = False
        for r_idx in range(self.clip_table.rowCount()):
            st_item = self.clip_table.item(r_idx, 6)
            if st_item:
                st_item.setText("Queued")
                st_item.setForeground(QColor("#61afef"))

        self.progress_bar.setVisible(True)
        self.progress_bar.setMaximum(max(1, len(self.clips) * 100))
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        self._set_busy(True)
        self.summary_lbl.setText(f"Converting {len(self.clips)} clip(s) into variation '{spec.variation}'…")

        worker = _BatchMediaConvertWorker(
            slate_tool=self.slate_tool,
            project=self.project,
            repo=self.repo,
            clips=self.clips,
            spec=spec,
            parent=self,
        )
        worker.clip_started.connect(self._on_clip_started)
        worker.clip_progress.connect(self._on_clip_progress)
        worker.clip_finished.connect(self._on_clip_finished)
        worker.batch_finished.connect(self._on_batch_finished)
        self._convert_worker = worker
        worker.start()

    def _on_cancel_conversion(self) -> None:
        if self._convert_worker and self._convert_worker.isRunning():
            self._convert_worker.request_cancel()
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("Cancelling…")
            self.summary_lbl.setText("Cancelling active conversion…")

    def _on_clip_started(self, idx: int, stem: str) -> None:
        st_item = self.clip_table.item(idx, 6)
        if st_item:
            st_item.setText("Converting…")
            st_item.setForeground(QColor("#e5c07b"))
        self.clip_table.selectRow(idx)
        self.summary_lbl.setText(f"Converting {idx + 1}/{len(self.clips)}: {stem}")

    def _on_clip_progress(self, idx: int, done_f: int, total_f: int, status_text: str) -> None:
        st_item = self.clip_table.item(idx, 6)
        if st_item:
            st_item.setText(status_text)
            st_item.setForeground(QColor("#e5c07b"))
        if total_f > 0:
            clip_pct = min(99, int(round((done_f / total_f) * 100)))
            self.progress_bar.setValue(idx * 100 + clip_pct)

    def _on_clip_finished(self, idx: int, ok: bool, msg: str, _target_dir: str) -> None:
        st_item = self.clip_table.item(idx, 6)
        if st_item:
            if ok:
                st_item.setText("✔ Done")
                st_item.setForeground(QColor("#4DAB9A"))
            elif msg == "Cancelled":
                st_item.setText("Cancelled")
                st_item.setForeground(QColor("#9B9A97"))
            else:
                st_item.setText("✖ Failed")
                st_item.setForeground(QColor("#e06c75"))
                st_item.setToolTip(msg)
        self.progress_bar.setValue((idx + 1) * 100)

    def _on_batch_finished(
        self,
        success_count: int,
        total_count: int,
        errors: List[str],
        exported_dirs: List[str],
        affected_shots: List[str],
        was_cancelled: bool,
    ) -> None:
        self._convert_worker = None
        self._set_busy(False)

        if success_count > 0 and affected_shots:
            self.conversion_completed.emit(list(affected_shots))

        if self._close_after_cancel:
            self._close_after_cancel = False
            self.close()
            return

        if was_cancelled:
            self.summary_lbl.setText(f"Conversion cancelled ({success_count}/{total_count} completed).")
            return

        if errors:
            self.summary_lbl.setText(f"Completed {success_count}/{total_count} clip(s) with {len(errors)} error(s).")
            QMessageBox.warning(
                self,
                "Media Conversion Completed with Errors",
                f"Converted {success_count}/{total_count} clip(s).\n\nErrors:\n" + "\n\n".join(errors[:4]),
            )
            return

        self.summary_lbl.setText(
            f"✔ Converted {success_count} clip(s) into nested variation '{self.current_conversion_spec().variation}'."
        )

    def closeEvent(self, event) -> None:
        if self._convert_worker and self._convert_worker.isRunning():
            reply = QMessageBox.question(
                self,
                "Conversion In Progress",
                "Media conversion is currently running.\n\nCancel conversion and close this window?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return
            self._close_after_cancel = True
            self._on_cancel_conversion()
            event.ignore()
            return
        for w in (self._preview_worker, self._inspect_worker):
            if w and w.isRunning():
                w.wait(2000)
        super().closeEvent(event)
