r"""
Notion-Dark DaVinci Resolve Fusion Saver & Auto-Export Dialog.

Allows artists inside DaVinci Resolve's Fusion page to pick Project, Sequence, Shot,
Category (media/assets), Identifier, Version, Format, and Frame Range, then create a
wired Fusion Saver (write) node and optionally execute an isolated auto-export.
"""

import os
from typing import Any, Dict, List, Optional

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from config import (
    DEFAULT_COMP_IDENTIFIER,
    DEFAULT_HANDLES,
    DEFAULT_START_FRAME,
    load_user_settings,
    open_path_in_os,
    save_user_settings,
)
from core.io.fusion_saver import (
    COMMON_FUSION_IDENTIFIERS,
    EXR_COMPRESSION_OPTIONS,
    EXR_DEPTH_OPTIONS,
    FUSION_SAVER_FORMATS,
    FusionCompInfo,
    FusionSaverPlan,
    build_fusion_saver_plan,
    create_fusion_saver,
    detect_active_shot_context,
    get_active_fusion_comp,
    inspect_fusion_comp,
    list_existing_versions,
    list_project_sequences_and_shots,
    list_shot_identifiers,
    render_fusion_saver,
    sanitize_identifier,
)
from core.io.resolve import (
    ensure_qapp,
    get_resolve_fusion,
    load_resolve_project_binding,
)
from core.models import Project, Shot
from core.storage import ProjectRepository
from core.timecode import format_shot_id, split_shot_id
from ui.controllers import register_recent_project
from ui.dialogs.new_shot_dialog import NewShotDialog
from ui.theme import get_active_stylesheet, get_app_icon
from ui.widgets.project_selector_bar import ProjectSelectorBar


_RANGE_FULL = "full"
_RANGE_CURRENT = "current"
_RANGE_CUSTOM = "custom"


class FusionExporterDialog(QDialog):
    """Notion-Dark dialog to create a wired Fusion Saver node and auto-export media/assets."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        initial_project_root: str = "",
        initial_shot_id: str = "",
        resolve: Any = None,
        fu: Any = None,
        comp: Any = None,
        stay_on_top: bool = False,
    ):
        super().__init__(parent)
        if stay_on_top:
            self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)

        self.setWindowTitle("Fusion Saver & Auto-Export — VFX Pipeline Hub")
        self.setWindowIcon(get_app_icon())
        self.setStyleSheet(get_active_stylesheet())
        self.resize(640, 690)

        self.repo = ProjectRepository()
        self.project: Optional[Project] = None
        self._seq_shot_map: Dict[str, List[str]] = {}
        self._current_plan: Optional[FusionSaverPlan] = None
        self._last_output_dir: str = ""
        self._initial_shot_id = (initial_shot_id or "").strip()
        self._explicit_comp = comp

        if resolve is None and fu is None:
            self.resolve, self.fu, _, _, _ = get_resolve_fusion()
        else:
            self.resolve = resolve
            self.fu = fu

        self.comp: Any = None
        self.comp_info = FusionCompInfo()

        self._build_ui()
        self._load_saved_prefs()
        self.refresh_fusion_comp()
        self._startup_load_project(initial_project_root)

    # =========================================================================
    # UI CONSTRUCTION
    # =========================================================================

    def _build_ui(self) -> None:
        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(16, 14, 16, 14)
        root_lay.setSpacing(10)

        # 1. Active Fusion Comp Card
        comp_card = QFrame()
        comp_card.setObjectName("card_frame")
        comp_lay = QVBoxLayout(comp_card)
        comp_lay.setContentsMargins(10, 8, 10, 8)
        comp_lay.setSpacing(6)

        comp_top = QHBoxLayout()
        comp_top.setSpacing(8)
        self.comp_status_lbl = QLabel("Checking Fusion composition...")
        self.comp_status_lbl.setWordWrap(True)
        comp_top.addWidget(self.comp_status_lbl, 1)

        self.refresh_comp_btn = QPushButton("Refresh Comp")
        self.refresh_comp_btn.clicked.connect(self._on_refresh_comp_clicked)
        comp_top.addWidget(self.refresh_comp_btn)
        comp_lay.addLayout(comp_top)

        src_row = QHBoxLayout()
        src_row.setSpacing(8)
        src_row.addWidget(QLabel("Connect From:"))
        self.source_node_combo = QComboBox()
        self.source_node_combo.currentIndexChanged.connect(self._update_preview)
        src_row.addWidget(self.source_node_combo, 1)

        self.comp_range_lbl = QLabel("")
        self.comp_range_lbl.setStyleSheet("color: #9B9A97;")
        src_row.addWidget(self.comp_range_lbl)
        comp_lay.addLayout(src_row)

        root_lay.addWidget(comp_card)

        # 2. Pipeline Target Group
        target_group = QGroupBox("Pipeline Target")
        t_grid = QGridLayout(target_group)
        t_grid.setSpacing(8)
        t_grid.setColumnStretch(1, 1)
        t_grid.setColumnStretch(3, 1)

        t_grid.addWidget(QLabel("Project:"), 0, 0)
        self.project_bar = ProjectSelectorBar(self, show_open=True, show_refresh=True)
        self.project_bar.project_selected.connect(self.load_project)
        self.project_bar.refresh_requested.connect(self._on_refresh_project)
        t_grid.addWidget(self.project_bar, 0, 1, 1, 3)

        t_grid.addWidget(QLabel("Sequence:"), 1, 0)
        self.seq_combo = QComboBox()
        self.seq_combo.currentIndexChanged.connect(self._on_sequence_changed)
        t_grid.addWidget(self.seq_combo, 1, 1)

        t_grid.addWidget(QLabel("Shot:"), 1, 2)
        shot_row = QHBoxLayout()
        shot_row.setContentsMargins(0, 0, 0, 0)
        shot_row.setSpacing(6)
        self.shot_combo = QComboBox()
        self.shot_combo.currentIndexChanged.connect(self._on_shot_changed)
        shot_row.addWidget(self.shot_combo, 1)

        self.new_shot_btn = QPushButton("+ New")
        self.new_shot_btn.setToolTip("Create and register a new Sequence / Shot in this project")
        self.new_shot_btn.clicked.connect(self._on_new_shot_clicked)
        shot_row.addWidget(self.new_shot_btn)
        t_grid.addLayout(shot_row, 1, 3)

        self.match_info_lbl = QLabel("")
        self.match_info_lbl.setStyleSheet("color: #529CCA; font-size: 11px;")
        self.match_info_lbl.setVisible(False)
        t_grid.addWidget(self.match_info_lbl, 2, 1, 1, 3)

        t_grid.addWidget(QLabel("Category:"), 3, 0)
        self.category_combo = QComboBox()
        self.category_combo.addItem("Media (media/)", "media")
        self.category_combo.addItem("Assets (assets/)", "assets")
        self.category_combo.currentIndexChanged.connect(self._on_category_changed)
        t_grid.addWidget(self.category_combo, 3, 1)

        t_grid.addWidget(QLabel("Version:"), 3, 2)
        self.version_combo = QComboBox()
        self.version_combo.setEditable(True)
        self.version_combo.setInsertPolicy(QComboBox.NoInsert)
        self.version_combo.currentIndexChanged.connect(self._update_preview)
        self.version_combo.editTextChanged.connect(self._update_preview)
        t_grid.addWidget(self.version_combo, 3, 3)

        t_grid.addWidget(QLabel("Identifier:"), 4, 0)
        self.identifier_combo = QComboBox()
        self.identifier_combo.setEditable(True)
        self.identifier_combo.setInsertPolicy(QComboBox.NoInsert)
        if self.identifier_combo.lineEdit():
            self.identifier_combo.lineEdit().setPlaceholderText(
                "Type identifier (e.g. comp, cleanplate, matte, roto)..."
            )
        self.identifier_combo.currentIndexChanged.connect(self._on_identifier_changed)
        self.identifier_combo.editTextChanged.connect(self._on_identifier_changed)
        t_grid.addWidget(self.identifier_combo, 4, 1, 1, 3)

        root_lay.addWidget(target_group)

        # 3. Output Format & Frame Range Group
        fmt_group = QGroupBox("Output Format && Frame Range")
        f_grid = QGridLayout(fmt_group)
        f_grid.setSpacing(8)
        f_grid.setColumnStretch(1, 1)
        f_grid.setColumnStretch(3, 1)

        f_grid.addWidget(QLabel("Format:"), 0, 0)
        self.format_combo = QComboBox()
        for ext, _fmt_id, label in FUSION_SAVER_FORMATS:
            self.format_combo.addItem(label, ext)
        self.format_combo.currentIndexChanged.connect(self._on_format_changed)
        f_grid.addWidget(self.format_combo, 0, 1, 1, 3)

        # OpenEXR specific controls placed directly on grid for crisp column alignment
        self.exr_depth_lbl = QLabel("EXR Depth:")
        self.exr_depth_combo = QComboBox()
        for key, label in EXR_DEPTH_OPTIONS:
            self.exr_depth_combo.addItem(label, key)
        self.exr_depth_combo.currentIndexChanged.connect(self._update_preview)

        self.exr_comp_lbl = QLabel("Compression:")
        self.exr_comp_combo = QComboBox()
        for key, label in EXR_COMPRESSION_OPTIONS:
            self.exr_comp_combo.addItem(label, key)
        self.exr_comp_combo.currentIndexChanged.connect(self._update_preview)

        f_grid.addWidget(self.exr_depth_lbl, 1, 0)
        f_grid.addWidget(self.exr_depth_combo, 1, 1)
        f_grid.addWidget(self.exr_comp_lbl, 1, 2)
        f_grid.addWidget(self.exr_comp_combo, 1, 3)
        self._exr_widgets = [
            self.exr_depth_lbl,
            self.exr_depth_combo,
            self.exr_comp_lbl,
            self.exr_comp_combo,
        ]

        f_grid.addWidget(QLabel("Render Range:"), 2, 0)
        self.range_mode_combo = QComboBox()
        self.range_mode_combo.addItem("Full Comp Range", _RANGE_FULL)
        self.range_mode_combo.addItem("Current Frame Only", _RANGE_CURRENT)
        self.range_mode_combo.addItem("Custom Range", _RANGE_CUSTOM)
        self.range_mode_combo.currentIndexChanged.connect(self._on_range_mode_changed)
        f_grid.addWidget(self.range_mode_combo, 2, 1)

        range_spins = QHBoxLayout()
        range_spins.setContentsMargins(0, 0, 0, 0)
        range_spins.setSpacing(6)
        range_spins.addWidget(QLabel("Start:"))
        self.range_start_spin = QSpinBox()
        self.range_start_spin.setRange(-999999, 999999)
        self.range_start_spin.valueChanged.connect(self._on_range_spin_changed)
        range_spins.addWidget(self.range_start_spin, 1)
        range_spins.addWidget(QLabel("End:"))
        self.range_end_spin = QSpinBox()
        self.range_end_spin.setRange(-999999, 999999)
        self.range_end_spin.valueChanged.connect(self._on_range_spin_changed)
        range_spins.addWidget(self.range_end_spin, 1)
        f_grid.addLayout(range_spins, 2, 2, 1, 2)

        renum_row = QHBoxLayout()
        renum_row.setContentsMargins(0, 0, 0, 0)
        renum_row.setSpacing(8)
        self.renumber_chk = QCheckBox("Renumber output frames starting at:")
        self.renumber_chk.setChecked(True)
        self.renumber_chk.toggled.connect(self._on_renumber_toggled)
        renum_row.addWidget(self.renumber_chk)

        self.start_frame_spin = QSpinBox()
        self.start_frame_spin.setRange(0, 999999)
        self.start_frame_spin.setValue(DEFAULT_START_FRAME)
        self.start_frame_spin.valueChanged.connect(self._update_preview)
        renum_row.addWidget(self.start_frame_spin)
        renum_row.addStretch(1)
        f_grid.addLayout(renum_row, 3, 0, 1, 4)

        root_lay.addWidget(fmt_group)

        # 4. Output Preview & Options Group
        prev_group = QGroupBox("Output Preview && Export Options")
        p_lay = QVBoxLayout(prev_group)
        p_lay.setSpacing(6)

        self.path_preview_lbl = QLabel("Select a project, sequence, shot, and identifier.")
        self.path_preview_lbl.setWordWrap(True)
        self.path_preview_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.path_preview_lbl.setStyleSheet(
            "font-family: 'Cascadia Mono', 'Consolas', 'Menlo', monospace; "
            "font-size: 11px; color: #E3E2E0; background-color: #191919; "
            "border: 1px solid #2F2F2F; border-radius: 4px; padding: 8px;"
        )
        p_lay.addWidget(self.path_preview_lbl)

        self.frame_summary_lbl = QLabel("")
        self.frame_summary_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        p_lay.addWidget(self.frame_summary_lbl)

        self.overwrite_warn_lbl = QLabel("")
        self.overwrite_warn_lbl.setWordWrap(True)
        self.overwrite_warn_lbl.setStyleSheet("color: #FFA344; font-size: 11px; font-weight: 600;")
        self.overwrite_warn_lbl.setVisible(False)
        p_lay.addWidget(self.overwrite_warn_lbl)

        opts_row = QHBoxLayout()
        opts_row.setSpacing(14)
        self.auto_thumb_chk = QCheckBox("Update Project Manager thumbnail")
        self.auto_thumb_chk.setChecked(True)
        opts_row.addWidget(self.auto_thumb_chk)

        self.passthrough_chk = QCheckBox("PassThrough Saver after export")
        self.passthrough_chk.setChecked(False)
        opts_row.addWidget(self.passthrough_chk)

        self.open_after_chk = QCheckBox("Open folder after export")
        self.open_after_chk.setChecked(False)
        opts_row.addWidget(self.open_after_chk)
        opts_row.addStretch(1)
        p_lay.addLayout(opts_row)

        root_lay.addWidget(prev_group)

        # 5. Status Label & Footer Action Buttons
        self.status_lbl = QLabel("")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("color: #9B9A97;")
        root_lay.addWidget(self.status_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.open_folder_btn = QPushButton("Open Folder")
        self.open_folder_btn.clicked.connect(self._on_open_folder_clicked)
        btn_row.addWidget(self.open_folder_btn)

        btn_row.addStretch(1)

        self.create_only_btn = QPushButton("Create Saver Only")
        self.create_only_btn.clicked.connect(lambda: self._execute_export(auto_render=False))
        btn_row.addWidget(self.create_only_btn)

        self.export_btn = QPushButton("Create Saver && Export")
        self.export_btn.setObjectName("primary_btn")
        self.export_btn.setDefault(True)
        self.export_btn.clicked.connect(lambda: self._execute_export(auto_render=True))
        btn_row.addWidget(self.export_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)

        root_lay.addLayout(btn_row)

    # =========================================================================
    # PREFERENCES PERSISTENCE
    # =========================================================================

    def _load_saved_prefs(self) -> None:
        prefs = load_user_settings().get("fusion_exporter_prefs")
        if not isinstance(prefs, dict):
            return

        def _select_combo_data(combo: QComboBox, value: Any) -> None:
            if value is None:
                return
            idx = combo.findData(value)
            if idx >= 0:
                combo.setCurrentIndex(idx)

        _select_combo_data(self.category_combo, prefs.get("category"))
        _select_combo_data(self.format_combo, prefs.get("ext"))
        _select_combo_data(self.exr_depth_combo, prefs.get("exr_depth"))
        _select_combo_data(self.exr_comp_combo, prefs.get("exr_compression"))

        if "renumber_sequence" in prefs:
            self.renumber_chk.setChecked(bool(prefs["renumber_sequence"]))
        if "update_thumbnail" in prefs:
            self.auto_thumb_chk.setChecked(bool(prefs["update_thumbnail"]))
        if "passthrough_after_export" in prefs:
            self.passthrough_chk.setChecked(bool(prefs["passthrough_after_export"]))
        if "open_folder_after_export" in prefs:
            self.open_after_chk.setChecked(bool(prefs["open_folder_after_export"]))

        self._on_format_changed()
        self._on_renumber_toggled(self.renumber_chk.isChecked())

    def _save_prefs(self) -> None:
        prefs = {
            "category": self.category_combo.currentData() or "media",
            "ext": self.format_combo.currentData() or "exr",
            "exr_depth": self.exr_depth_combo.currentData() or "half",
            "exr_compression": self.exr_comp_combo.currentData() or "zips",
            "renumber_sequence": bool(self.renumber_chk.isChecked()),
            "update_thumbnail": bool(self.auto_thumb_chk.isChecked()),
            "passthrough_after_export": bool(self.passthrough_chk.isChecked()),
            "open_folder_after_export": bool(self.open_after_chk.isChecked()),
        }
        save_user_settings({"fusion_exporter_prefs": prefs})

    # =========================================================================
    # FUSION COMPOSITION REFRESH
    # =========================================================================

    def _on_refresh_comp_clicked(self) -> None:
        self._explicit_comp = None
        if self.resolve is None and self.fu is None:
            self.resolve, self.fu, _, _, _ = get_resolve_fusion()
        self.refresh_fusion_comp()
        if self.project:
            self._try_auto_match_shot()
        self._update_preview()

    def refresh_fusion_comp(self) -> None:
        self.comp, err = get_active_fusion_comp(
            fu=self.fu,
            resolve=self.resolve,
            explicit_comp=self._explicit_comp,
        )
        self.comp_info = inspect_fusion_comp(self.comp)

        self.source_node_combo.blockSignals(True)
        self.source_node_combo.clear()
        if self.comp_info.connected:
            self.comp_status_lbl.setText(f"Active Fusion Comp:  {self.comp_info.comp_name}")
            self.comp_status_lbl.setStyleSheet("font-weight: 600; color: #4DAB9A;")
            self.comp_range_lbl.setText(
                f"Comp: {self.comp_info.render_start}–{self.comp_info.render_end}  |  "
                f"Cur: {self.comp_info.current_time}"
            )
            for t_name, t_reg in self.comp_info.available_tools:
                label = f"{t_name}  ({t_reg})" if t_reg else t_name
                self.source_node_combo.addItem(label, t_name)
            self.source_node_combo.addItem("(Unconnected — create standalone Saver)", "")

            if self.comp_info.recommended_source_name:
                rec_idx = self.source_node_combo.findData(self.comp_info.recommended_source_name)
                if rec_idx >= 0:
                    self.source_node_combo.setCurrentIndex(rec_idx)
        else:
            self.comp_status_lbl.setText(err or self.comp_info.error)
            self.comp_status_lbl.setStyleSheet("font-weight: 600; color: #FFA344;")
            self.comp_range_lbl.setText("")
            self.source_node_combo.addItem("(No active Fusion comp)", "")
        self.source_node_combo.blockSignals(False)

        self._apply_range_mode_values()

    # =========================================================================
    # PROJECT / SEQUENCE / SHOT LOADING
    # =========================================================================

    def _startup_load_project(self, initial_project_root: str = "") -> None:
        preferred = (initial_project_root or "").strip()
        if not preferred:
            binding = load_resolve_project_binding(self.resolve, self.fu)
            preferred = str(binding.get("vfx_root") or binding.get("prism_root") or "").strip()
        if not preferred:
            preferred = str(load_user_settings().get("last_project_root") or "").strip()

        chosen = self.project_bar.populate(preferred)
        if chosen and os.path.isdir(chosen):
            self.load_project(chosen)
        else:
            self._populate_identifier_presets(preserve_text=True)
            self._update_preview()

    def _on_refresh_project(self) -> None:
        cur_root = self.project_bar.current_root()
        self.project_bar.reload_from_settings(preserve_current=True)
        target = cur_root or self.project_bar.current_root()
        if target and os.path.isdir(target):
            self.load_project(target)

    def load_project(self, root_dir: str) -> None:
        if not root_dir or not os.path.isdir(root_dir):
            return
        vfx_root = ProjectRepository.resolve_vfx_root(root_dir)
        self.project = self.repo.load(vfx_root)
        self.project_bar.select_or_insert(vfx_root)
        register_recent_project(vfx_root)

        self._seq_shot_map = list_project_sequences_and_shots(self.project, self.repo)

        prev_seq = self.seq_combo.currentText().strip()
        prev_shot = self.shot_combo.currentText().strip()

        self.seq_combo.blockSignals(True)
        self.seq_combo.clear()
        for seq_name in self._seq_shot_map.keys():
            self.seq_combo.addItem(seq_name)
        self.seq_combo.blockSignals(False)

        self.match_info_lbl.setVisible(False)
        self.match_info_lbl.setText("")

        # Priority selection: explicit initial_shot_id -> Resolve playhead/comp auto-match -> previous -> first
        target_seq = ""
        target_shot = ""
        if self._initial_shot_id:
            s_seq, s_shot = split_shot_id(self._initial_shot_id)
            if s_seq in self._seq_shot_map and s_shot in self._seq_shot_map[s_seq]:
                target_seq, target_shot = s_seq, s_shot
            self._initial_shot_id = ""

        if not target_seq:
            m_seq, m_shot, m_reason = detect_active_shot_context(self.resolve, self.comp, self.project)
            if m_seq in self._seq_shot_map and m_shot in self._seq_shot_map[m_seq]:
                target_seq, target_shot = m_seq, m_shot
                if m_reason:
                    self.match_info_lbl.setText(m_reason)
                    self.match_info_lbl.setVisible(True)

        if not target_seq and prev_seq in self._seq_shot_map:
            target_seq = prev_seq
            if prev_shot in self._seq_shot_map[prev_seq]:
                target_shot = prev_shot

        if target_seq:
            self._select_seq_shot(target_seq, target_shot)
        elif self.seq_combo.count() > 0:
            self.seq_combo.setCurrentIndex(0)
            self._on_sequence_changed()
        else:
            self.shot_combo.clear()
            self._populate_identifier_presets(preserve_text=True)
            self._refresh_versions()
            self._update_preview()

    def _try_auto_match_shot(self) -> None:
        if not self.project or not self._seq_shot_map:
            return
        m_seq, m_shot, m_reason = detect_active_shot_context(self.resolve, self.comp, self.project)
        if m_seq in self._seq_shot_map and m_shot in self._seq_shot_map[m_seq]:
            self._select_seq_shot(m_seq, m_shot)
            if m_reason:
                self.match_info_lbl.setText(m_reason)
                self.match_info_lbl.setVisible(True)

    def _select_seq_shot(self, seq_name: str, shot_code: str = "") -> None:
        seq_idx = self.seq_combo.findText(seq_name)
        if seq_idx >= 0:
            self.seq_combo.blockSignals(True)
            self.seq_combo.setCurrentIndex(seq_idx)
            self.seq_combo.blockSignals(False)
        self._populate_shots_for_current_seq(preferred_shot=shot_code)

    def _populate_shots_for_current_seq(self, preferred_shot: str = "") -> None:
        seq_name = self.seq_combo.currentText().strip()
        shots = self._seq_shot_map.get(seq_name, [])

        self.shot_combo.blockSignals(True)
        self.shot_combo.clear()
        for sh in shots:
            self.shot_combo.addItem(sh)
        if preferred_shot:
            s_idx = self.shot_combo.findText(preferred_shot)
            if s_idx >= 0:
                self.shot_combo.setCurrentIndex(s_idx)
        self.shot_combo.blockSignals(False)

        self._on_shot_changed()

    def _on_sequence_changed(self) -> None:
        self._populate_shots_for_current_seq()

    def _current_shot_id(self) -> str:
        seq = self.seq_combo.currentText().strip()
        shot = self.shot_combo.currentText().strip()
        return format_shot_id(seq, shot) if (seq and shot) else ""

    def _on_shot_changed(self) -> None:
        # Sync default sequence start frame from Shot metadata (or project default)
        shot_id = self._current_shot_id()
        start_f = self.project.default_start_frame if self.project else DEFAULT_START_FRAME
        if self.project and shot_id:
            shot_obj = self.project.get_shot(shot_id)
            if shot_obj is not None and shot_obj.start_frame is not None:
                start_f = int(shot_obj.start_frame)
        self.start_frame_spin.blockSignals(True)
        self.start_frame_spin.setValue(int(start_f))
        self.start_frame_spin.blockSignals(False)

        self._populate_identifier_presets(preserve_text=True)
        self._refresh_versions()
        self._update_preview()

    def _on_new_shot_clicked(self) -> None:
        if not self.project:
            QMessageBox.information(self, "No Project Selected", "Please select or open a VFX Project first.")
            return

        cur_seq = self.seq_combo.currentText().strip() or "R01"
        existing_shots = self._seq_shot_map.get(cur_seq, [])
        next_num = 10
        for sh in existing_shots:
            if sh.isdigit():
                next_num = max(next_num, int(sh) + 10)
        default_sid = format_shot_id(cur_seq, next_num)

        dlg = NewShotDialog(
            self,
            default_shot_id=default_sid,
            existing_sequences=list(self._seq_shot_map.keys()),
            default_start_frame=self.project.default_start_frame,
            default_handles=self.project.default_handles,
            project_resolution=self.project.resolution,
            resolution_presets=self.project.resolution_presets,
            project_fps=self.project.fps,
        )
        if dlg.exec_() != QDialog.Accepted:
            return

        new_sid = format_shot_id(dlg.seq, dlg.shot)
        ok, msg = self.repo.ensure_shot(
            self.project,
            new_sid,
            start_frame=dlg.start_frame,
            handles=dlg.handles,
        )
        if not ok:
            QMessageBox.warning(self, "Create Shot Failed", msg)
            return

        shot_obj: Optional[Shot] = self.project.get_shot(new_sid)
        if shot_obj is not None:
            shot_obj.end_frame = dlg.end_frame
            if dlg.resolution:
                shot_obj.resolution = dlg.resolution
            if dlg.fps > 0:
                shot_obj.fps = dlg.fps
            if dlg.notes:
                shot_obj.notes = dlg.notes
            self.repo.save(self.project)

        self._seq_shot_map = list_project_sequences_and_shots(self.project, self.repo)
        self.seq_combo.blockSignals(True)
        self.seq_combo.clear()
        for seq_name in self._seq_shot_map.keys():
            self.seq_combo.addItem(seq_name)
        self.seq_combo.blockSignals(False)

        norm_seq, norm_shot = split_shot_id(new_sid)
        self._select_seq_shot(norm_seq, norm_shot)
        self._set_status(f"Registered new shot '{new_sid}' in {self.project.name}.", color="#4DAB9A")

    # =========================================================================
    # CATEGORY / IDENTIFIER / VERSION / FORMAT / RANGE HANDLERS
    # =========================================================================

    def _on_category_changed(self) -> None:
        self._populate_identifier_presets(preserve_text=True)
        self._refresh_versions()
        self._update_preview()

    def _populate_identifier_presets(self, preserve_text: bool = True) -> None:
        cur_text = self.identifier_combo.currentText().strip() if preserve_text else ""
        cat = self.category_combo.currentData() or "media"
        shot_id = self._current_shot_id()

        disk_ids = list_shot_identifiers(self.project, self.repo, shot_id, category=cat) if (self.project and shot_id) else []
        common_ids = COMMON_FUSION_IDENTIFIERS.get(cat, COMMON_FUSION_IDENTIFIERS["media"])

        ordered: List[str] = []
        seen = set()
        for ident in list(disk_ids) + list(common_ids):
            key = ident.lower()
            if key not in seen:
                seen.add(key)
                ordered.append(ident)

        self.identifier_combo.blockSignals(True)
        self.identifier_combo.clear()
        for ident in ordered:
            self.identifier_combo.addItem(ident)
        if cur_text:
            self.identifier_combo.setEditText(cur_text)
        elif ordered:
            self.identifier_combo.setCurrentIndex(0)
        else:
            self.identifier_combo.setEditText(DEFAULT_COMP_IDENTIFIER)
        self.identifier_combo.blockSignals(False)

    def _on_identifier_changed(self) -> None:
        self._refresh_versions()
        self._update_preview()

    def _refresh_versions(self) -> None:
        cat = self.category_combo.currentData() or "media"
        shot_id = self._current_shot_id()
        clean_id = sanitize_identifier(self.identifier_combo.currentText(), default="")

        prev_text = self.version_combo.currentText().strip()
        was_auto = (not prev_text) or prev_text.lower().startswith("auto")

        self.version_combo.blockSignals(True)
        self.version_combo.clear()

        if self.project and shot_id and clean_id:
            next_v = self.repo.get_next_media_version(self.project, shot_id, cat, clean_id)
            existing = list_existing_versions(self.project, self.repo, shot_id, cat, clean_id)
            self.version_combo.addItem(f"Auto Next ({next_v})", "auto")
            for ver in existing:
                self.version_combo.addItem(ver, ver)
        else:
            self.version_combo.addItem("Auto Next (v0001)", "auto")

        if was_auto:
            self.version_combo.setCurrentIndex(0)
        else:
            idx = self.version_combo.findText(prev_text)
            if idx >= 0:
                self.version_combo.setCurrentIndex(idx)
            else:
                self.version_combo.setEditText(prev_text)
        self.version_combo.blockSignals(False)

    def _on_format_changed(self) -> None:
        ext = self.format_combo.currentData() or "exr"
        is_exr = ext == "exr"
        for w in self._exr_widgets:
            w.setVisible(is_exr)
        self._update_preview()

    def _on_range_mode_changed(self) -> None:
        self._apply_range_mode_values()
        self._update_preview()

    def _apply_range_mode_values(self) -> None:
        mode = self.range_mode_combo.currentData() or _RANGE_FULL
        is_custom = mode == _RANGE_CUSTOM
        self.range_start_spin.setEnabled(is_custom)
        self.range_end_spin.setEnabled(is_custom)

        if not is_custom:
            if mode == _RANGE_CURRENT:
                cur_f = self.comp_info.current_time if self.comp_info.connected else 0
                s_val = cur_f
                e_val = cur_f
            else:
                s_val = self.comp_info.render_start if self.comp_info.connected else 0
                e_val = self.comp_info.render_end if self.comp_info.connected else 0
            self.range_start_spin.blockSignals(True)
            self.range_end_spin.blockSignals(True)
            self.range_start_spin.setValue(int(s_val))
            self.range_end_spin.setValue(int(e_val))
            self.range_start_spin.blockSignals(False)
            self.range_end_spin.blockSignals(False)

    def _on_range_spin_changed(self) -> None:
        if self.range_end_spin.value() < self.range_start_spin.value():
            self.range_end_spin.blockSignals(True)
            self.range_end_spin.setValue(self.range_start_spin.value())
            self.range_end_spin.blockSignals(False)
        self._update_preview()

    def _on_renumber_toggled(self, checked: bool) -> None:
        self.start_frame_spin.setEnabled(bool(checked))
        self._update_preview()

    # =========================================================================
    # LIVE PREVIEW & VALIDATION
    # =========================================================================

    def _resolved_version_arg(self) -> str:
        idx = self.version_combo.currentIndex()
        txt = self.version_combo.currentText().strip()
        if idx >= 0 and self.version_combo.itemText(idx) == txt:
            data = self.version_combo.itemData(idx)
            if data == "auto":
                return "auto"
            if data:
                return str(data)
        return txt or "auto"

    def build_current_plan(self) -> Optional[FusionSaverPlan]:
        if not self.project:
            return None
        plan, _err = build_fusion_saver_plan(
            project=self.project,
            repo=self.repo,
            seq=self.seq_combo.currentText().strip(),
            shot=self.shot_combo.currentText().strip(),
            identifier=self.identifier_combo.currentText().strip(),
            category=self.category_combo.currentData() or "media",
            version=self._resolved_version_arg(),
            ext=self.format_combo.currentData() or "exr",
            exr_depth=self.exr_depth_combo.currentData() or "half",
            exr_compression=self.exr_comp_combo.currentData() or "zips",
            render_start=self.range_start_spin.value(),
            render_end=self.range_end_spin.value(),
            renumber_sequence=self.renumber_chk.isChecked(),
            sequence_start_frame=self.start_frame_spin.value(),
        )
        return plan

    def _update_preview(self) -> None:
        if not self.project:
            self._current_plan = None
            self.path_preview_lbl.setText("Select or open a VFX Project to preview output path.")
            self.frame_summary_lbl.setText("")
            self.overwrite_warn_lbl.setVisible(False)
            self._sync_action_buttons()
            return

        plan, err = build_fusion_saver_plan(
            project=self.project,
            repo=self.repo,
            seq=self.seq_combo.currentText().strip(),
            shot=self.shot_combo.currentText().strip(),
            identifier=self.identifier_combo.currentText().strip(),
            category=self.category_combo.currentData() or "media",
            version=self._resolved_version_arg(),
            ext=self.format_combo.currentData() or "exr",
            exr_depth=self.exr_depth_combo.currentData() or "half",
            exr_compression=self.exr_comp_combo.currentData() or "zips",
            render_start=self.range_start_spin.value(),
            render_end=self.range_end_spin.value(),
            renumber_sequence=self.renumber_chk.isChecked(),
            sequence_start_frame=self.start_frame_spin.value(),
        )
        self._current_plan = plan

        if not plan:
            self.path_preview_lbl.setText(err or "Incomplete export settings.")
            self.frame_summary_lbl.setText("")
            self.overwrite_warn_lbl.setVisible(False)
            self._sync_action_buttons()
            return

        self.path_preview_lbl.setText(plan.display_pattern)
        f_cnt = plan.frame_count
        f_word = "frame" if f_cnt == 1 else "frames"
        src_name = self.source_node_combo.currentData() or "(Unconnected)"
        if f_cnt == 1:
            range_txt = (
                f"Single comp frame {plan.render_start}  ->  output frame {plan.output_start_frame:04d}  "
                f"|  Node: {plan.saver_node_name}  <-  {src_name}"
            )
        else:
            range_txt = (
                f"Comp frames {plan.render_start}–{plan.render_end} ({f_cnt} {f_word})  ->  "
                f"output {plan.output_start_frame:04d}–{plan.output_end_frame:04d}  "
                f"|  Node: {plan.saver_node_name}  <-  {src_name}"
            )
        self.frame_summary_lbl.setText(range_txt)

        if plan.has_existing_files:
            self.overwrite_warn_lbl.setText(
                f"Warning: {plan.version} already contains {plan.existing_file_count} file(s) "
                f"and may be overwritten."
            )
            self.overwrite_warn_lbl.setVisible(True)
        else:
            self.overwrite_warn_lbl.setVisible(False)

        self._sync_action_buttons()

    def _sync_action_buttons(self) -> None:
        can_run = bool(self._current_plan is not None and self.comp_info.connected)
        self.create_only_btn.setEnabled(can_run)
        self.export_btn.setEnabled(can_run)
        self.open_folder_btn.setEnabled(bool(self._current_plan is not None or self._last_output_dir))

    def _set_status(self, message: str, color: str = "#9B9A97") -> None:
        self.status_lbl.setText(message)
        self.status_lbl.setStyleSheet(f"color: {color}; font-weight: 500;")
        QApplication.processEvents()

    # =========================================================================
    # EXECUTION (CREATE SAVER / AUTO-EXPORT)
    # =========================================================================

    def _execute_export(self, auto_render: bool) -> None:
        # Re-verify comp is still alive before acting
        if self.comp is None:
            self.refresh_fusion_comp()
        if not self.comp_info.connected or self.comp is None:
            QMessageBox.warning(
                self,
                "No Active Fusion Comp",
                "Open a clip on DaVinci Resolve's Fusion page and click 'Refresh Comp' first.",
            )
            return

        plan = self.build_current_plan()
        if plan is None or self.project is None:
            QMessageBox.warning(
                self,
                "Incomplete Target",
                "Please select a Project, Sequence, Shot, and enter an Identifier.",
            )
            return

        source_tool_name = str(self.source_node_combo.currentData() or "")
        if auto_render and not source_tool_name:
            reply = QMessageBox.question(
                self,
                "Unconnected Saver",
                "No upstream node is selected to connect into the Saver.\n"
                "An unconnected Saver will not render any frames.\n\n"
                "Create the Saver node without rendering instead?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if reply == QMessageBox.Yes:
                auto_render = False
            else:
                return

        if auto_render and plan.has_existing_files:
            reply = QMessageBox.question(
                self,
                "Overwrite Existing Version?",
                f"Target folder already contains {plan.existing_file_count} file(s):\n"
                f"{plan.out_dir}\n\n"
                "Continue and render into this version folder?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        self._save_prefs()

        # Ensure the shot is registered in project.json (handles disk-only shots cleanly)
        if self.project.get_shot(plan.shot_id) is None:
            self.repo.ensure_shot(
                self.project,
                plan.shot_id,
                start_frame=plan.sequence_start_frame if plan.renumber_sequence else DEFAULT_START_FRAME,
                handles=self.project.default_handles or DEFAULT_HANDLES,
            )

        self._set_busy(True)
        try:
            self._set_status(f"Creating Fusion Saver '{plan.saver_node_name}'...", color="#529CCA")
            saver, actual_name, err = create_fusion_saver(
                comp=self.comp,
                plan=plan,
                source_tool_name=source_tool_name,
            )
            if err or saver is None:
                self._set_status(err or "Failed to create Saver node.", color="#E06C75")
                QMessageBox.critical(self, "Create Saver Failed", err or "Failed to create Saver node.")
                return

            self._last_output_dir = plan.out_dir

            if not auto_render:
                self._set_status(
                    f"Created Saver '{actual_name}' -> {plan.shot_id}/{plan.category}/{plan.identifier}/{plan.version}/",
                    color="#4DAB9A",
                )
                self._refresh_versions()
                self._update_preview()
                if self.open_after_chk.isChecked() and os.path.isdir(plan.out_dir):
                    open_path_in_os(plan.out_dir)
                return

            result = render_fusion_saver(
                comp=self.comp,
                saver=saver,
                plan=plan,
                repo=self.repo,
                project=self.project,
                update_thumbnail=self.auto_thumb_chk.isChecked(),
                passthrough_after_export=self.passthrough_chk.isChecked(),
                on_status=lambda msg: self._set_status(msg, color="#529CCA"),
            )

            self._populate_identifier_presets(preserve_text=True)
            self._refresh_versions()
            self._update_preview()

            if result.ok:
                self._set_status(result.message, color="#4DAB9A")
                if self.open_after_chk.isChecked() and os.path.isdir(result.out_dir):
                    open_path_in_os(result.out_dir)
            else:
                self._set_status(result.message, color="#FFA344")
                QMessageBox.warning(self, "Fusion Export Warning", result.message)
        finally:
            self._set_busy(False)

    def _set_busy(self, busy: bool) -> None:
        self.create_only_btn.setEnabled(not busy and bool(self._current_plan and self.comp_info.connected))
        self.export_btn.setEnabled(not busy and bool(self._current_plan and self.comp_info.connected))
        self.refresh_comp_btn.setEnabled(not busy)
        if busy:
            QApplication.setOverrideCursor(Qt.WaitCursor)
        else:
            while QApplication.overrideCursor() is not None:
                QApplication.restoreOverrideCursor()
        QApplication.processEvents()

    def _on_open_folder_clicked(self) -> None:
        target = (self._current_plan.out_dir if self._current_plan else "") or self._last_output_dir
        if not target:
            return
        cur = os.path.normpath(target)
        while cur and not os.path.isdir(cur):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            cur = parent
        if cur and os.path.isdir(cur):
            open_path_in_os(cur)
        else:
            QMessageBox.information(self, "Folder Not Found", f"Directory does not exist yet:\n{target}")


def main(
    initial_project_root: str = "",
    initial_shot_id: str = "",
    resolve: Any = None,
    fu: Any = None,
    comp: Any = None,
) -> int:
    """Standalone entry point for DaVinci Resolve Fusion Comp/Utility script launchers."""
    app = ensure_qapp()
    dlg = FusionExporterDialog(
        parent=None,
        initial_project_root=initial_project_root,
        initial_shot_id=initial_shot_id,
        resolve=resolve,
        fu=fu,
        comp=comp,
        stay_on_top=True,
    )
    if app is not None:
        if not hasattr(app, "_fusion_exporter_instances"):
            app._fusion_exporter_instances = []
        app._fusion_exporter_instances.append(dlg)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    if app is not None:
        return int(app.exec_())
    return 0


if __name__ == "__main__":
    main()
