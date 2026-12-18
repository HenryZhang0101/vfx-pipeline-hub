"""
DCC Launcher Window — Prism 2–Inspired 3-Column Artist Scene Browser & Launcher.
"""

import os
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from qtpy.QtCore import Qt, QTimer
from qtpy.QtGui import QColor, QFont, QKeySequence
from qtpy.QtWidgets import (
    QAbstractItemView,
    QAction,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QShortcut,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import load_user_settings, open_path_in_os
from core.models import Project, Shot
from core.models.project import resolve_shot_thumb_path
from core.storage import ProjectRepository, sanitize_task_name
from core.thumbnails import find_existing_shot_thumbnail
from core.timecode import format_shot_id
from dccs import DCCRegistry
from ui.controllers import (
    create_dcc_scene,
    launch_dcc_scene,
    launch_dcc_scene_path,
    register_recent_project,
    toggle_always_on_top,
    version_up_dcc_scene,
)
from ui.theme import UI_FONT_FAMILY, get_active_stylesheet, get_app_icon, get_chevron_icon
from ui.widgets import (
    ProjectSelectorBar,
    ThumbnailService,
    make_color_dot_icon,
    render_thumbnail_pixmap,
)

if TYPE_CHECKING:
    from tools import ToolRegistry


_DCC_SHORT_NAMES: Dict[str, str] = {
    "nuke": "Nuke",
    "houdini": "Houdini",
    "blender": "Blender",
    "resolve": "Resolve",
    "comfyui": "ComfyUI",
    "maya": "Maya",
}

_DCC_DEFAULT_TASKS: Dict[str, str] = {
    "nuke": "comp",
    "houdini": "fx",
    "blender": "lighting",
    "resolve": "comp",
    "comfyui": "ai",
}

_BOLD_FONT: Optional[QFont] = None
_SEQ_FONT: Optional[QFont] = None
_MUTED_COLOR = QColor("#9B9A97")
_TEXT_COLOR = QColor("#E3E2E0")


def _bold_font() -> QFont:
    global _BOLD_FONT
    if _BOLD_FONT is None:
        _BOLD_FONT = QFont(UI_FONT_FAMILY, 9, QFont.Bold)
    return _BOLD_FONT


def _seq_font() -> QFont:
    global _SEQ_FONT
    if _SEQ_FONT is None:
        _SEQ_FONT = QFont(UI_FONT_FAMILY, 9, QFont.DemiBold)
    return _SEQ_FONT


class DCCLauncherWindow(QMainWindow):
    """Prism 2–inspired Notion-Dark 3-column DCC Scene Browser & Launcher."""

    def __init__(self, initial_project_root: str = "", initial_shot_id: str = ""):
        super().__init__()
        self.dcc_registry = DCCRegistry()
        self._tool_registry: Optional["ToolRegistry"] = None
        self.repo = ProjectRepository()
        self.project: Optional[Project] = None
        self.current_shot: Optional[Shot] = None
        self.current_task: str = ""
        self._preferred_task: str = ""
        self._last_dcc_id: str = ""
        self._primary_dcc_plugin = None
        self._current_scenes: List[Dict[str, Any]] = []
        self._shot_tree_items: Dict[str, QTreeWidgetItem] = {}

        self.thumb_service = ThumbnailService(self)
        self.thumb_service.shot_thumbnail_ready.connect(self._on_shot_thumbnail_ready)

        self.setWindowTitle("DCC Launcher")
        self.setWindowIcon(get_app_icon())
        self.resize(1020, 620)
        self.setMinimumSize(760, 460)
        self.setStyleSheet(get_active_stylesheet())

        self._build_menu_bar()
        self._build_ui()
        self._rebuild_dcc_controls()

        first_root = self.project_bar.populate(initial_project_root)
        if first_root:
            self.load_project(first_root, initial_shot_id=initial_shot_id)
        else:
            self._update_shot_info_card()
            self._update_empty_scene_state()

    @property
    def tool_registry(self) -> "ToolRegistry":
        if self._tool_registry is None:
            from tools import ToolRegistry

            self._tool_registry = ToolRegistry()
        return self._tool_registry

    # =========================================================================
    # MENU BAR & UI CONSTRUCTION
    # =========================================================================

    def _build_menu_bar(self) -> None:
        mb = self.menuBar()

        m_proj = mb.addMenu("Project")
        m_proj.setMinimumWidth(240)
        self._act_open_proj = QAction("Open Project...", self)
        self._act_open_proj.setShortcut("Ctrl+O")
        m_proj.addAction(self._act_open_proj)

        act_ref = QAction("Refresh", self)
        act_ref.setShortcut("F5")
        act_ref.triggered.connect(self.refresh_all)
        m_proj.addAction(act_ref)

        m_proj.addSeparator()
        act_proj_dir = QAction("Open Project Folder", self)
        act_proj_dir.triggered.connect(self._on_open_project_folder)
        m_proj.addAction(act_proj_dir)

        m_set = mb.addMenu("Settings")
        m_set.setMinimumWidth(240)
        act_dcc_set = QAction("DCC Settings...", self)
        act_dcc_set.setShortcut("Ctrl+,")
        act_dcc_set.triggered.connect(self._on_open_dcc_settings)
        m_set.addAction(act_dcc_set)

        act_app_set = QAction("App Settings...", self)
        act_app_set.triggered.connect(self._on_open_app_settings)
        m_set.addAction(act_app_set)

        m_set.addSeparator()
        self.aot_action = QAction("Always on Top", self)
        self.aot_action.setCheckable(True)
        self.aot_action.toggled.connect(lambda c: toggle_always_on_top(self, c))
        m_set.addAction(self.aot_action)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Slim Top Header Bar
        header = QFrame()
        header.setObjectName("header_bar")
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(12, 8, 12, 8)
        h_lay.setSpacing(12)

        self.project_bar = ProjectSelectorBar(self, show_open=True, show_refresh=True)
        self.project_bar.setMaximumWidth(540)
        self.project_bar.project_selected.connect(self.load_project)
        self.project_bar.refresh_requested.connect(self.refresh_all)
        self._act_open_proj.triggered.connect(self.project_bar._on_browse)
        h_lay.addWidget(self.project_bar, 1)

        h_lay.addStretch(0)
        self.breadcrumb_lbl = QLabel("")
        self.breadcrumb_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        self.breadcrumb_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        h_lay.addWidget(self.breadcrumb_lbl)

        root.addWidget(header)

        # Main 3-Column Splitter: [Shots Tree] | [Tasks + Shot Info] | [Scene Files]
        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(10, 10, 10, 10)
        body_lay.setSpacing(0)

        self.main_splitter = QSplitter(Qt.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.setHandleWidth(6)
        self.main_splitter.splitterMoved.connect(self._on_splitter_moved)

        self.main_splitter.addWidget(self._build_shots_pane())
        self.main_splitter.addWidget(self._build_middle_pane())
        self.main_splitter.addWidget(self._build_scenes_pane())

        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 0)
        self.main_splitter.setStretchFactor(2, 1)
        self.main_splitter.setSizes([225, 235, 560])

        body_lay.addWidget(self.main_splitter, 1)
        root.addWidget(body, 1)

        self.statusBar().showMessage("Ready.")

    def _make_section_header(self, title: str) -> QLabel:
        lbl = QLabel(title.upper())
        lbl.setStyleSheet("color: #9B9A97; font-size: 11px; font-weight: 600; letter-spacing: 0.4px;")
        return lbl

    def _make_count_badge(self) -> QLabel:
        lbl = QLabel("0")
        lbl.setStyleSheet(
            "background-color: #262626; color: #9B9A97; border-radius: 4px; "
            "padding: 1px 6px; font-size: 11px;"
        )
        return lbl

    def _build_shots_pane(self) -> QWidget:
        pane = QWidget()
        pane.setMinimumWidth(170)
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(0, 0, 4, 0)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(2, 0, 2, 0)
        hdr.addWidget(self._make_section_header("Shots"))
        hdr.addStretch()
        self.shot_count_lbl = self._make_count_badge()
        hdr.addWidget(self.shot_count_lbl)
        lay.addLayout(hdr)

        self.shot_search_edit = QLineEdit()
        self.shot_search_edit.setPlaceholderText("Search seq or shot...")
        self.shot_search_edit.setClearButtonEnabled(True)
        self.shot_search_edit.textChanged.connect(self._apply_shot_filter)
        lay.addWidget(self.shot_search_edit)

        self.shot_tree = QTreeWidget()
        self.shot_tree.setHeaderHidden(True)
        self.shot_tree.setRootIsDecorated(False)
        self.shot_tree.setIndentation(14)
        self.shot_tree.setAnimated(True)
        self.shot_tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.shot_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.shot_tree.currentItemChanged.connect(self._on_shot_tree_selection_changed)
        self.shot_tree.itemClicked.connect(self._on_shot_tree_item_clicked)
        self.shot_tree.itemExpanded.connect(self._update_seq_item_label)
        self.shot_tree.itemCollapsed.connect(self._update_seq_item_label)
        self.shot_tree.customContextMenuRequested.connect(self._on_shot_context_menu)
        lay.addWidget(self.shot_tree, 1)

        return pane

    def _build_middle_pane(self) -> QWidget:
        pane = QWidget()
        pane.setMinimumWidth(195)
        self._middle_pane = pane
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(4, 0, 4, 0)
        lay.setSpacing(8)

        # Top: Tasks Header + List
        tasks_hdr = QHBoxLayout()
        tasks_hdr.setContentsMargins(2, 0, 2, 0)
        tasks_hdr.addWidget(self._make_section_header("Tasks"))
        tasks_hdr.addStretch()
        self.add_task_btn = QPushButton("+ Task")
        self.add_task_btn.setToolTip("Add a task folder to the selected shot")
        self.add_task_btn.clicked.connect(self._on_add_task)
        tasks_hdr.addWidget(self.add_task_btn)
        lay.addLayout(tasks_hdr)

        self.task_list = QListWidget()
        self.task_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.task_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.task_list.currentItemChanged.connect(self._on_task_selection_changed)
        self.task_list.customContextMenuRequested.connect(self._on_task_context_menu)
        lay.addWidget(self.task_list, 1)

        # Bottom: Compact Shot Info & 16:9 Preview Card
        info_card = QFrame()
        info_card.setObjectName("card_frame")
        card_lay = QVBoxLayout(info_card)
        card_lay.setContentsMargins(8, 8, 8, 8)
        card_lay.setSpacing(6)

        self.thumb_lbl = QLabel()
        self.thumb_lbl.setAlignment(Qt.AlignCenter)
        card_lay.addWidget(self.thumb_lbl)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        self.info_shot_id_lbl = QLabel("No Shot Selected")
        self.info_shot_id_lbl.setStyleSheet("font-weight: 600; color: #E3E2E0;")
        title_row.addWidget(self.info_shot_id_lbl, 1)

        self.info_status_lbl = QLabel("")
        self.info_status_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        title_row.addWidget(self.info_status_lbl)
        card_lay.addLayout(title_row)

        self.info_range_lbl = QLabel("")
        self.info_range_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        card_lay.addWidget(self.info_range_lbl)

        self.info_specs_lbl = QLabel("")
        self.info_specs_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        card_lay.addWidget(self.info_specs_lbl)

        self.info_clip_lbl = QLabel("")
        self.info_clip_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        card_lay.addWidget(self.info_clip_lbl)

        lay.addWidget(info_card, 0)
        return pane

    def _build_scenes_pane(self) -> QWidget:
        pane = QWidget()
        pane.setMinimumWidth(360)
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(4, 0, 0, 0)
        lay.setSpacing(6)

        # Header Toolbar
        hdr = QHBoxLayout()
        hdr.setContentsMargins(2, 0, 2, 0)
        hdr.setSpacing(8)

        self.scenes_title_lbl = self._make_section_header("Scene Files")
        hdr.addWidget(self.scenes_title_lbl)

        self.scene_count_lbl = self._make_count_badge()
        hdr.addWidget(self.scene_count_lbl)

        hdr.addStretch(1)

        self.dcc_filter_combo = QComboBox()
        self.dcc_filter_combo.currentIndexChanged.connect(self._on_dcc_filter_changed)
        hdr.addWidget(self.dcc_filter_combo)

        self.new_scene_btn = QToolButton()
        self.new_scene_btn.setObjectName("primary_split_btn")
        self.new_scene_btn.setText("+ New Scene")
        self.new_scene_btn.setPopupMode(QToolButton.MenuButtonPopup)
        self.new_scene_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.new_scene_btn.clicked.connect(self._on_quick_create_primary_scene)
        self.new_scene_menu = QMenu(self)
        self.new_scene_menu.setStyleSheet(get_active_stylesheet())
        self.new_scene_btn.setMenu(self.new_scene_menu)
        hdr.addWidget(self.new_scene_btn)

        lay.addLayout(hdr)

        # Stacked View: Table (0) vs Clean Empty State (1)
        self.scene_stack = QStackedWidget()

        self.scene_table = QTableWidget(0, 5)
        self.scene_table.setHorizontalHeaderLabels(["Ver", "DCC", "Comment", "User", "Modified"])
        self.scene_table.verticalHeader().setVisible(False)
        self.scene_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.scene_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.scene_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.scene_table.setAlternatingRowColors(True)
        self.scene_table.setShowGrid(False)
        self.scene_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.scene_table.customContextMenuRequested.connect(self._on_scene_context_menu)
        self.scene_table.itemDoubleClicked.connect(lambda _: self._on_launch_selected_scene())
        self.scene_table.itemSelectionChanged.connect(self._on_scene_selection_changed)

        thdr = self.scene_table.horizontalHeader()
        thdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(2, QHeaderView.Stretch)
        thdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        thdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)

        # Enter/Return launches selected scene when table has focus
        for key in (Qt.Key_Return, Qt.Key_Enter):
            sc = QShortcut(QKeySequence(key), self.scene_table)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(self._on_launch_selected_scene)

        self.scene_stack.addWidget(self.scene_table)

        empty_card = QFrame()
        empty_card.setObjectName("card_frame")
        empty_card.setContextMenuPolicy(Qt.CustomContextMenu)
        empty_card.customContextMenuRequested.connect(self._on_empty_scene_context_menu)
        e_lay = QVBoxLayout(empty_card)
        e_lay.setAlignment(Qt.AlignCenter)
        e_lay.setSpacing(6)

        self.empty_title_lbl = QLabel("No shot selected")
        self.empty_title_lbl.setAlignment(Qt.AlignCenter)
        self.empty_title_lbl.setStyleSheet("font-weight: 600; color: #E3E2E0; font-size: 13px;")
        e_lay.addWidget(self.empty_title_lbl)

        self.empty_sub_lbl = QLabel("Select a shot from the left tree to browse or create scene files.")
        self.empty_sub_lbl.setAlignment(Qt.AlignCenter)
        self.empty_sub_lbl.setWordWrap(True)
        self.empty_sub_lbl.setStyleSheet("color: #9B9A97; font-size: 12px;")
        e_lay.addWidget(self.empty_sub_lbl)

        self.scene_stack.addWidget(empty_card)
        lay.addWidget(self.scene_stack, 1)

        return pane

    # =========================================================================
    # DCC CONTROLS & SMART DEFAULTS
    # =========================================================================

    @staticmethod
    def _short_dcc_name(plugin, fallback_id: str = "") -> str:
        if plugin:
            return _DCC_SHORT_NAMES.get(plugin.dcc_id, plugin.display_name)
        return _DCC_SHORT_NAMES.get(fallback_id.lower(), fallback_id.upper() or "DCC")

    @staticmethod
    def _default_task_for_plugin(plugin) -> str:
        if not plugin:
            return "comp"
        return _DCC_DEFAULT_TASKS.get(
            plugin.dcc_id,
            sanitize_task_name(plugin.default_task).lower() or "comp",
        )

    def _resolve_smart_primary_plugin(self):
        enabled = self.dcc_registry.enabled_plugins()
        if not enabled:
            return None
        enabled_by_id = {p.dcc_id: p for p in enabled}

        # 1. Latest scene's DCC in current task
        if self._current_scenes:
            top_dcc = self._current_scenes[0].get("dcc_id", "")
            if top_dcc in enabled_by_id:
                return enabled_by_id[top_dcc]

        # 2. Task name heuristic
        low_task = (self.current_task or "").lower()
        if low_task:
            if any(k in low_task for k in ("ai", "comfy", "gen")) and "comfyui" in enabled_by_id:
                return enabled_by_id["comfyui"]
            if "fx" in low_task and "houdini" in enabled_by_id:
                return enabled_by_id["houdini"]
            if any(k in low_task for k in ("light", "anim", "lay", "look")) and "blender" in enabled_by_id:
                return enabled_by_id["blender"]
            if any(k in low_task for k in ("comp", "clean", "roto", "paint")) and "nuke" in enabled_by_id:
                return enabled_by_id["nuke"]

        # 3. Last-used DCC
        if self._last_dcc_id in enabled_by_id:
            return enabled_by_id[self._last_dcc_id]

        # 4. First enabled DCC
        return enabled[0]

    def _rebuild_dcc_controls(self) -> None:
        prev_filter = self.dcc_filter_combo.currentData() or "all"
        enabled = self.dcc_registry.enabled_plugins()

        self.dcc_filter_combo.blockSignals(True)
        self.dcc_filter_combo.clear()
        self.dcc_filter_combo.addItem("All DCCs", "all")
        for p in enabled:
            self.dcc_filter_combo.addItem(
                make_color_dot_icon(p.badge_color, 8),
                self._short_dcc_name(p),
                p.dcc_id,
            )
        f_idx = self.dcc_filter_combo.findData(prev_filter)
        self.dcc_filter_combo.setCurrentIndex(f_idx if f_idx >= 0 else 0)
        self.dcc_filter_combo.blockSignals(False)

        self.new_scene_menu.clear()
        self.new_scene_menu.setStyleSheet(get_active_stylesheet())
        for p in enabled:
            act = QAction(
                make_color_dot_icon(p.badge_color, 8),
                f"{p.display_name} ({p.primary_extension})",
                self,
            )
            act.triggered.connect(lambda _=False, plug=p: self._quick_create_scene(plug))
            self.new_scene_menu.addAction(act)

        if enabled:
            self.new_scene_menu.addSeparator()
            act_custom = QAction("New Scene (Custom)...", self)
            act_custom.triggered.connect(self._on_open_custom_scene_dialog)
            self.new_scene_menu.addAction(act_custom)

        self._update_primary_new_scene_button()

    def _update_primary_new_scene_button(self) -> None:
        plug = self._resolve_smart_primary_plugin()
        self._primary_dcc_plugin = plug
        has_shot = self.project is not None and self.current_shot is not None
        self.new_scene_btn.setEnabled(bool(plug and has_shot))
        self.add_task_btn.setEnabled(has_shot)

        if plug:
            short = self._short_dcc_name(plug)
            self.new_scene_btn.setText(f"+ New {short} ({plug.primary_extension})")
            self.new_scene_btn.setToolTip(
                f"1-click create next {plug.display_name} scene using your DCC Settings defaults.\n"
                "Click the dropdown arrow for other DCCs or Custom options."
            )
        else:
            self.new_scene_btn.setText("+ New Scene")
            self.new_scene_btn.setToolTip("Enable a DCC plugin in Settings -> DCC Settings...")

    # =========================================================================
    # PROJECT, SHOTS TREE & TASKS LOADING
    # =========================================================================

    def load_project(self, root_dir: str, initial_shot_id: str = "") -> None:
        if not root_dir:
            return
        vfx_root = self.repo.resolve_vfx_root(root_dir)
        self.thumb_service.clear_pending()
        self.project = self.repo.load(vfx_root)
        self.repo.initialize_structure(self.project)
        register_recent_project(self.project.vfx_root, project_name=self.project.name)
        self.project_bar.select_or_insert(self.project.vfx_root, project_name=self.project.name)
        self.setWindowTitle(f"DCC Launcher — {self.project.name} ({self.project.vfx_root})")
        self.shot_search_edit.blockSignals(True)
        self.shot_search_edit.clear()
        self.shot_search_edit.blockSignals(False)
        self.refresh_all(preserve_shot_id=initial_shot_id)

    def select_shot(self, shot_id: str) -> None:
        """Select a specific Shot ID in the Seq/Shot tree if present."""
        if not shot_id:
            return
        item = self._shot_tree_items.get(shot_id)
        if item is None:
            low = shot_id.strip().lower()
            for sid, cand in self._shot_tree_items.items():
                if sid.lower() == low:
                    item = cand
                    break
        if item is not None:
            parent = item.parent()
            if parent is not None:
                parent.setExpanded(True)
            self.shot_tree.setCurrentItem(item)
            self.shot_tree.scrollToItem(item, QAbstractItemView.PositionAtCenter)

    def refresh_all(self, preserve_shot_id: str = "") -> None:
        if not self.project:
            return

        for seq, shot in self.repo.discover_disk_shots(self.project):
            sid = format_shot_id(seq, shot)
            if not self.project.get_shot(sid):
                self.project.add_shot(
                    Shot(shot_id=sid, name=f"{sid}_plate", dur="65 (2.71s)", status="Pending")
                )

        prev_sid = preserve_shot_id or (self.current_shot.shot_id if self.current_shot else "")
        status_colors = self.project.get_status_property().color_map()

        self.shot_tree.blockSignals(True)
        self.shot_tree.clear()
        self._shot_tree_items.clear()

        first_shot_item: Optional[QTreeWidgetItem] = None
        target_item: Optional[QTreeWidgetItem] = None
        total_shots = 0

        for seq_key in sorted(self.project.sequences.keys()):
            seq_obj = self.project.sequences[seq_key]
            shots = seq_obj.list_shots()
            if not shots:
                continue

            seq_item = QTreeWidgetItem(self.shot_tree)
            seq_item.setFont(0, _seq_font())
            seq_item.setData(0, Qt.UserRole, None)
            seq_item.setData(0, Qt.UserRole + 1, seq_obj.name)
            seq_item.setData(0, Qt.UserRole + 2, len(shots))
            seq_item.setFlags(seq_item.flags() & ~Qt.ItemIsSelectable)
            seq_item.setExpanded(True)
            self._update_seq_item_label(seq_item)

            for sh in shots:
                total_shots += 1
                sh_item = QTreeWidgetItem(seq_item)
                sh_item.setText(0, sh.shot)
                st_hex = status_colors.get(sh.status, "#9B9A97")
                sh_item.setIcon(0, make_color_dot_icon(st_hex, 8))
                tip = f"{sh.shot_id}"
                if sh.name:
                    tip += f" — {sh.name}"
                tip += f"\nStatus: {sh.status}  |  {sh.start_frame}–{sh.end_frame}"
                sh_item.setToolTip(0, tip)
                sh_item.setData(0, Qt.UserRole, sh)
                self._shot_tree_items[sh.shot_id] = sh_item

                if first_shot_item is None:
                    first_shot_item = sh_item
                if prev_sid and sh.shot_id.lower() == prev_sid.lower():
                    target_item = sh_item

        self.shot_count_lbl.setText(str(total_shots))
        self._apply_shot_filter(self.shot_search_edit.text())

        chosen = target_item or first_shot_item
        if chosen is not None:
            if chosen.parent() is not None:
                chosen.parent().setExpanded(True)
            self.shot_tree.setCurrentItem(chosen)
            self.shot_tree.scrollToItem(chosen, QAbstractItemView.PositionAtCenter)
            self.shot_tree.blockSignals(False)
            self._on_shot_tree_selection_changed(chosen, None)
        else:
            self.shot_tree.blockSignals(False)
            self.current_shot = None
            self.current_task = ""
            self._current_scenes = []
            self.task_list.clear()
            self._update_shot_info_card()
            self._update_primary_new_scene_button()
            self.refresh_scenes()

    def _apply_shot_filter(self, query: str) -> None:
        q = (query or "").strip().lower()
        visible_shots = 0
        for i in range(self.shot_tree.topLevelItemCount()):
            seq_item = self.shot_tree.topLevelItem(i)
            seq_name = seq_item.data(0, Qt.UserRole + 1) or ""
            seq_visible = 0
            for j in range(seq_item.childCount()):
                sh_item = seq_item.child(j)
                sh: Optional[Shot] = sh_item.data(0, Qt.UserRole)
                if not sh:
                    continue
                if not q:
                    matched = True
                else:
                    haystack = f"{sh.shot_id} {sh.seq} {sh.shot} {sh.name} {sh.status} {sh.assign}".lower()
                    matched = q in haystack
                sh_item.setHidden(not matched)
                if matched:
                    seq_visible += 1
            seq_item.setHidden(seq_visible == 0)
            seq_item.setData(0, Qt.UserRole + 2, seq_visible)
            if q and seq_visible > 0:
                seq_item.setExpanded(True)
            self._update_seq_item_label(seq_item)
            visible_shots += seq_visible
        self.shot_count_lbl.setText(str(visible_shots))

    @staticmethod
    def _update_seq_item_label(seq_item: QTreeWidgetItem) -> None:
        if seq_item is None or seq_item.parent() is not None:
            return
        seq_name = seq_item.data(0, Qt.UserRole + 1) or ""
        count = seq_item.data(0, Qt.UserRole + 2)
        if count is None:
            count = seq_item.childCount()
        seq_item.setIcon(0, get_chevron_icon("down" if seq_item.isExpanded() else "right", "#9B9A97", 11))
        seq_item.setText(0, f"{seq_name}  ({count})")

    def _on_shot_tree_item_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if item is not None and item.parent() is None and item.data(0, Qt.UserRole) is None:
            item.setExpanded(not item.isExpanded())
            self._update_seq_item_label(item)

    def _on_shot_tree_selection_changed(
        self,
        current: Optional[QTreeWidgetItem],
        _previous: Optional[QTreeWidgetItem],
    ) -> None:
        sh: Optional[Shot] = current.data(0, Qt.UserRole) if current else None
        if sh is None:
            return
        self.current_shot = sh
        self._update_shot_info_card()
        self.refresh_tasks(preserve_task=self._preferred_task)

    def refresh_tasks(self, preserve_task: str = "") -> None:
        self.task_list.blockSignals(True)
        self.task_list.clear()

        if not self.project or not self.current_shot:
            self.current_task = ""
            self.task_list.blockSignals(False)
            self._update_primary_new_scene_button()
            self.refresh_scenes()
            return

        tasks = self.repo.scan_shot_tasks(self.project, self.current_shot.shot_id)
        desired = (preserve_task or self._preferred_task or self.current_task or "").strip().lower()

        target_row = -1
        first_non_empty_row = -1
        for idx, t in enumerate(tasks):
            name = t["name"]
            count = int(t.get("scene_count", 0))
            label = f"{name}  ({count})" if count > 0 else name
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, name)
            item.setData(Qt.UserRole + 1, t["path"])
            item.setToolTip(t["path"])
            item.setForeground(_TEXT_COLOR if count > 0 else _MUTED_COLOR)
            self.task_list.addItem(item)

            if count > 0 and first_non_empty_row < 0:
                first_non_empty_row = idx
            if desired and name.lower() == desired:
                target_row = idx

        if tasks:
            chosen_row = target_row if target_row >= 0 else (first_non_empty_row if first_non_empty_row >= 0 else 0)
            self.task_list.setCurrentRow(chosen_row)
            self.current_task = tasks[chosen_row]["name"]
        else:
            self.current_task = ""

        self.task_list.blockSignals(False)
        self.refresh_scenes()

    def _on_task_selection_changed(
        self,
        current: Optional[QListWidgetItem],
        _previous: Optional[QListWidgetItem],
    ) -> None:
        if current is None:
            return
        task_name = current.data(Qt.UserRole) or ""
        if task_name:
            self.current_task = task_name
            self._preferred_task = task_name
            self.refresh_scenes()

    # =========================================================================
    # SHOT INFO & 16:9 THUMBNAIL CARD
    # =========================================================================

    def _compute_thumb_size(self) -> tuple:
        pane_w = self._middle_pane.width() if hasattr(self, "_middle_pane") else 235
        avail_w = max(160, min(280, pane_w - 26))
        avail_w = (avail_w // 8) * 8
        avail_h = max(90, int(round(avail_w * 9.0 / 16.0)))
        return avail_w, avail_h

    def _update_shot_info_card(self) -> None:
        w, h = self._compute_thumb_size()
        if not self.project or not self.current_shot:
            self.thumb_lbl.setPixmap(render_thumbnail_pixmap("", w, h, placeholder_text="No Shot", radius=5.0))
            self.info_shot_id_lbl.setText("No Shot Selected")
            self.info_status_lbl.setText("")
            self.info_range_lbl.setText("")
            self.info_specs_lbl.setText("")
            self.info_clip_lbl.setVisible(False)
            self._update_breadcrumb()
            return

        sh = self.current_shot
        thumb_path = find_existing_shot_thumbnail(self.project, sh.shot_id)
        if not thumb_path and sh.thumb:
            cand = resolve_shot_thumb_path(self.project.vfx_root, sh.thumb)
            if cand and os.path.isfile(cand):
                thumb_path = cand

        self.thumb_lbl.setPixmap(
            render_thumbnail_pixmap(thumb_path, w, h, placeholder_text="No Preview", radius=5.0)
        )
        if not thumb_path:
            self.thumb_service.queue_shot(self.project, self.repo, sh, force=False, priority=0)

        self.info_shot_id_lbl.setText(sh.shot_id)
        st_color = self.project.get_status_property().color_map().get(sh.status, "#9B9A97")
        self.info_status_lbl.setText(f"● {sh.status}")
        self.info_status_lbl.setStyleSheet(f"color: {st_color}; font-size: 11px; font-weight: 600;")

        dur = max(1, sh.end_frame - sh.start_frame + 1)
        eff_fps = self.project.effective_shot_fps(sh)
        eff_res = sh.resolution_str or self.project.resolution_str
        self.info_range_lbl.setText(f"Frames: {sh.start_frame}–{sh.end_frame} ({dur}f)")
        self.info_specs_lbl.setText(f"{eff_fps:g} fps  •  {eff_res}")

        if sh.name:
            self.info_clip_lbl.setVisible(True)
            fm = self.info_clip_lbl.fontMetrics()
            self.info_clip_lbl.setText(fm.elidedText(sh.name, Qt.ElideMiddle, max(140, w)))
            self.info_clip_lbl.setToolTip(sh.name)
        else:
            self.info_clip_lbl.setVisible(False)
        self._update_breadcrumb()

    def _on_shot_thumbnail_ready(self, shot_id: str, _thumb_path: str) -> None:
        if self.current_shot and self.current_shot.shot_id == shot_id:
            self._update_shot_info_card()

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        QTimer.singleShot(0, self._update_shot_info_card)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "thumb_lbl"):
            self._update_shot_info_card()

    def _update_breadcrumb(self) -> None:
        if not self.project:
            self.breadcrumb_lbl.setText("")
            return
        parts = [self.project.name]
        if self.current_shot:
            parts.extend([self.current_shot.seq, self.current_shot.shot])
            if self.current_task:
                parts.append(self.current_task)
        self.breadcrumb_lbl.setText(" / ".join(parts))

    # =========================================================================
    # SCENE FILES TABLE & FILTERING
    # =========================================================================

    def _on_dcc_filter_changed(self) -> None:
        self.refresh_scenes()

    def _update_empty_scene_state(self) -> None:
        if not self.project or not self.current_shot:
            self.empty_title_lbl.setText("No shot selected")
            self.empty_sub_lbl.setText("Select a shot from the left tree to browse or create scene files.")
            return

        plug = self._primary_dcc_plugin
        short = self._short_dcc_name(plug) if plug else "DCC"
        def_task = self._default_task_for_plugin(plug) if plug else "comp"

        if not self.current_task:
            self.empty_title_lbl.setText(f"No tasks in {self.current_shot.shot_id} yet")
            self.empty_sub_lbl.setText(
                f"Click '+ New {short}' above to create '{def_task}' + v0001 in one click, "
                "or click '+ Task' in the middle pane."
            )
        elif self.dcc_filter_combo.currentData() not in (None, "all") and self._current_scenes:
            self.empty_title_lbl.setText(f"No matching scenes in '{self.current_task}'")
            self.empty_sub_lbl.setText("Switch the DCC filter back to 'All DCCs' or create a new scene above.")
        else:
            self.empty_title_lbl.setText(f"No scenes in '{self.current_task}' yet")
            self.empty_sub_lbl.setText(
                f"Click '+ New {short}' above or right-click here to create v0001."
            )

    def refresh_scenes(self, select_filepath: str = "") -> None:
        self.scene_table.setRowCount(0)
        self._current_scenes = []

        self.scenes_title_lbl.setText("SCENE FILES")
        self._update_breadcrumb()

        if not self.project or not self.current_shot or not self.current_task:
            self.scene_count_lbl.setText("0")
            self._update_primary_new_scene_button()
            self._update_empty_scene_state()
            self.scene_stack.setCurrentIndex(1)
            return

        all_task_scenes = self.repo.scan_shot_scenefiles(
            self.project,
            self.current_shot.shot_id,
            task_filter=self.current_task,
        )
        self._current_scenes = all_task_scenes
        self._update_primary_new_scene_button()

        dcc_filter = self.dcc_filter_combo.currentData() or "all"
        filtered = [
            sc for sc in all_task_scenes
            if dcc_filter == "all" or sc.get("dcc_id") == dcc_filter
        ]
        self.scene_count_lbl.setText(str(len(filtered)))

        if not filtered:
            self._update_empty_scene_state()
            self.scene_stack.setCurrentIndex(1)
            return

        self.scene_stack.setCurrentIndex(0)
        norm_target = os.path.normcase(os.path.normpath(select_filepath)) if select_filepath else ""
        select_row = 0

        for r_idx, sc in enumerate(filtered):
            self.scene_table.insertRow(r_idx)
            tip = f"{sc['filename']}\n{sc['filepath']}"

            v_item = QTableWidgetItem(sc["version"])
            v_item.setFont(_bold_font())
            v_item.setData(Qt.UserRole, sc)
            v_item.setToolTip(tip)
            self.scene_table.setItem(r_idx, 0, v_item)

            plugin = self.dcc_registry.get_plugin(sc["dcc_id"])
            dcc_item = QTableWidgetItem(self._short_dcc_name(plugin, sc["dcc_id"]))
            if plugin:
                dcc_item.setIcon(make_color_dot_icon(plugin.badge_color, 8))
            dcc_item.setToolTip(tip)
            self.scene_table.setItem(r_idx, 1, dcc_item)

            comment_txt = sc.get("comment", "").strip()
            c_item = QTableWidgetItem(comment_txt or "—")
            if not comment_txt:
                c_item.setForeground(_MUTED_COLOR)
            c_item.setToolTip(tip)
            self.scene_table.setItem(r_idx, 2, c_item)

            u_item = QTableWidgetItem(sc.get("user", ""))
            u_item.setForeground(_MUTED_COLOR)
            u_item.setToolTip(tip)
            self.scene_table.setItem(r_idx, 3, u_item)

            m_item = QTableWidgetItem(sc.get("mtime_str", ""))
            m_item.setForeground(_MUTED_COLOR)
            m_item.setToolTip(tip)
            self.scene_table.setItem(r_idx, 4, m_item)

            if norm_target and os.path.normcase(os.path.normpath(sc["filepath"])) == norm_target:
                select_row = r_idx

        self.scene_table.selectRow(select_row)

    def _get_selected_scene_dict(self) -> Optional[Dict[str, Any]]:
        if self.scene_stack.currentIndex() != 0:
            return None
        row = self.scene_table.currentRow()
        if row < 0:
            return None
        v_item = self.scene_table.item(row, 0)
        return v_item.data(Qt.UserRole) if v_item else None

    def _on_scene_selection_changed(self) -> None:
        sc = self._get_selected_scene_dict()
        if sc:
            self.statusBar().showMessage(f"{sc['filename']}  —  {sc['filepath']}")

    # =========================================================================
    # TASK & SCENE ACTIONS (ADD TASK, 1-CLICK CREATE, CUSTOM, LAUNCH, VERSION UP)
    # =========================================================================

    def _on_add_task(self) -> None:
        if not self.project or not self.current_shot:
            QMessageBox.information(self, "No Shot Selected", "Select a shot first.")
            return
        from ui.dialogs.add_task_dialog import AddTaskDialog

        existing = [t["name"] for t in self.repo.scan_shot_tasks(self.project, self.current_shot.shot_id)]
        dlg = AddTaskDialog(self, self.current_shot.shot_id, existing_tasks=existing)
        if dlg.exec_() != QDialog.Accepted:
            return

        chosen = dlg.selected_tasks()
        if not chosen:
            return

        first_created = ""
        for tname in chosen:
            ok, msg, tdir = self.repo.create_shot_task(self.project, self.current_shot.shot_id, tname)
            if ok:
                actual = os.path.basename(tdir) or tname
                if not first_created:
                    first_created = actual
            else:
                QMessageBox.warning(self, "Add Task Failed", msg)

        if first_created:
            self._preferred_task = first_created
            self.refresh_tasks(preserve_task=first_created)
            self.statusBar().showMessage(f"Added task '{first_created}' to {self.current_shot.shot_id}.")

    def _on_quick_create_primary_scene(self) -> None:
        plug = self._primary_dcc_plugin or self._resolve_smart_primary_plugin()
        if not plug:
            QMessageBox.warning(self, "No DCC Enabled", "Enable a DCC module in Settings -> DCC Settings.")
            return
        self._quick_create_scene(plug)

    def _quick_create_scene(self, plugin) -> None:
        if not self.project or not self.current_shot:
            QMessageBox.information(self, "No Shot Selected", "Select a project and shot first.")
            return
        if not plugin:
            return

        self._last_dcc_id = plugin.dcc_id
        task_name = self.current_task or self._default_task_for_plugin(plugin)
        user_cfg = load_user_settings()
        bootstrap = bool(user_cfg.get("dcc_default_bootstrap", True))
        auto_launch = bool(user_cfg.get("dcc_default_launch", True))

        ok, msg, target_path = create_dcc_scene(
            plugin=plugin,
            project=self.project,
            repo=self.repo,
            shot_obj=self.current_shot,
            task_name=task_name,
            bootstrap=bootstrap,
        )
        if not ok:
            QMessageBox.warning(self, "Creation Failed", msg)
            return

        actual_task = os.path.basename(os.path.dirname(target_path)) or task_name
        self._preferred_task = actual_task
        self.dcc_filter_combo.blockSignals(True)
        self.dcc_filter_combo.setCurrentIndex(0)
        self.dcc_filter_combo.blockSignals(False)
        self.refresh_tasks(preserve_task=actual_task)
        self.refresh_scenes(select_filepath=target_path)
        self.statusBar().showMessage(f"Created {os.path.basename(target_path)}")

        if auto_launch:
            sc = self._get_selected_scene_dict()
            ver = sc["version"] if sc else "v0001"
            l_ok, l_msg = launch_dcc_scene_path(
                plugin,
                self.project,
                self.repo,
                self.current_shot,
                target_path,
                task_name=actual_task,
                version=ver,
            )
            if not l_ok:
                QMessageBox.warning(self, "DCC Launch Warning", l_msg)
            else:
                self.statusBar().showMessage(l_msg)

    def _on_open_custom_scene_dialog(self) -> None:
        if not self.project or not self.current_shot:
            QMessageBox.information(self, "No Shot Selected", "Select a project and shot first.")
            return
        from ui.dialogs.create_dcc_scene_dialog import CreateDCCSceneDialog

        plug = self._primary_dcc_plugin or self._resolve_smart_primary_plugin()
        dlg = CreateDCCSceneDialog(
            self,
            project=self.project,
            repo=self.repo,
            shot=self.current_shot,
            dcc_registry=self.dcc_registry,
            initial_task=self.current_task,
            initial_dcc_id=plug.dcc_id if plug else "",
        )
        if dlg.exec_() != QDialog.Accepted or not dlg.created_scene_path:
            return

        if dlg.selected_plugin:
            self._last_dcc_id = dlg.selected_plugin.dcc_id
        self._preferred_task = dlg.created_task_name
        self.dcc_filter_combo.blockSignals(True)
        self.dcc_filter_combo.setCurrentIndex(0)
        self.dcc_filter_combo.blockSignals(False)
        self.refresh_tasks(preserve_task=dlg.created_task_name)
        self.refresh_scenes(select_filepath=dlg.created_scene_path)
        self.statusBar().showMessage(f"Created {os.path.basename(dlg.created_scene_path)}")

        if dlg.launch_after and dlg.selected_plugin:
            l_ok, l_msg = launch_dcc_scene_path(
                dlg.selected_plugin,
                self.project,
                self.repo,
                self.current_shot,
                dlg.created_scene_path,
                task_name=dlg.created_task_name,
                version=dlg.created_version,
            )
            if not l_ok:
                QMessageBox.warning(self, "DCC Launch Warning", l_msg)
            else:
                self.statusBar().showMessage(l_msg)

    def _on_launch_selected_scene(self) -> None:
        sc = self._get_selected_scene_dict()
        if not sc:
            return
        ok, msg = launch_dcc_scene(self.dcc_registry, self.project, self.repo, self.current_shot, sc)
        if not ok:
            QMessageBox.warning(self, "Launch Failed", msg)
        else:
            self.statusBar().showMessage(msg)

    def _on_version_up_scene(self) -> None:
        sc = self._get_selected_scene_dict()
        if not sc or not self.project:
            return
        ok, msg, new_path = version_up_dcc_scene(
            self.dcc_registry, self.project, self.repo, self.current_shot, sc
        )
        if ok:
            self.refresh_tasks(preserve_task=self.current_task)
            self.refresh_scenes(select_filepath=new_path)
            self.statusBar().showMessage(msg)
        else:
            QMessageBox.warning(self, "Version Up Failed", msg)

    def _on_edit_scene_comment(self) -> None:
        sc = self._get_selected_scene_dict()
        if not sc:
            return
        new_comment, accepted = QInputDialog.getText(
            self,
            "Edit Scene Comment",
            f"Comment for {sc['filename']}:",
            QLineEdit.Normal,
            sc.get("comment", ""),
        )
        if not accepted:
            return
        self.repo.update_scene_metadata(sc["filepath"], comment=new_comment.strip())
        self.refresh_scenes(select_filepath=sc["filepath"])
        self.statusBar().showMessage(f"Updated comment for {sc['filename']}")

    def _copy_text(self, text: str, label: str = "") -> None:
        cb = QApplication.clipboard()
        if cb is not None and text:
            cb.setText(text)
            self.statusBar().showMessage(f"Copied {label or text}")

    def _open_folder_if_exists(self, path: str, fallback: str = "") -> None:
        if path and os.path.isdir(path):
            open_path_in_os(path)
        elif fallback and os.path.isdir(fallback):
            open_path_in_os(fallback)
        else:
            QMessageBox.information(self, "Folder Not Created Yet", f"Folder does not exist on disk yet:\n{path}")

    # =========================================================================
    # CONTEXT MENUS
    # =========================================================================

    def _on_shot_context_menu(self, pos) -> None:
        item = self.shot_tree.itemAt(pos)
        sh: Optional[Shot] = item.data(0, Qt.UserRole) if item else None
        if sh is not None:
            self.shot_tree.setCurrentItem(item)

        menu = QMenu(self)
        menu.setStyleSheet(get_active_stylesheet())

        if sh is not None and self.project:
            act_add = menu.addAction("Add Task...")
            act_add.triggered.connect(self._on_add_task)
            menu.addSeparator()

            shot_dir = self.repo.get_shot_dir(self.project, sh.shot_id)
            act_dir = menu.addAction("Open Shot Folder")
            act_dir.triggered.connect(lambda: self._open_folder_if_exists(shot_dir))

            act_copy = menu.addAction(f"Copy Shot ID ({sh.shot_id})")
            act_copy.triggered.connect(lambda: self._copy_text(sh.shot_id, sh.shot_id))
            menu.addSeparator()

        act_ref = menu.addAction("Refresh")
        act_ref.triggered.connect(self.refresh_all)
        menu.exec_(self.shot_tree.viewport().mapToGlobal(pos))

    def _on_task_context_menu(self, pos) -> None:
        if not self.project or not self.current_shot:
            return
        item = self.task_list.itemAt(pos)
        if item is not None:
            self.task_list.setCurrentItem(item)

        menu = QMenu(self)
        menu.setStyleSheet(get_active_stylesheet())

        act_add = menu.addAction("Add Task...")
        act_add.triggered.connect(self._on_add_task)

        if item is not None:
            tpath = item.data(Qt.UserRole + 1) or ""
            menu.addSeparator()
            act_open = menu.addAction("Open Task Folder")
            act_open.triggered.connect(lambda: self._open_folder_if_exists(tpath))
            act_copy = menu.addAction("Copy Folder Path")
            act_copy.triggered.connect(lambda: self._copy_text(tpath, "task folder path"))
        else:
            scenes_dir = os.path.join(self.repo.get_shot_dir(self.project, self.current_shot.shot_id), "scenes")
            if os.path.isdir(scenes_dir):
                menu.addSeparator()
                act_open = menu.addAction("Open Shot Scenes Folder")
                act_open.triggered.connect(lambda: self._open_folder_if_exists(scenes_dir))

        menu.addSeparator()
        act_ref = menu.addAction("Refresh")
        act_ref.triggered.connect(lambda: self.refresh_tasks(preserve_task=self.current_task))
        menu.exec_(self.task_list.viewport().mapToGlobal(pos))

    def _append_new_scene_actions(self, target_menu: QMenu) -> None:
        enabled = self.dcc_registry.enabled_plugins()
        for p in enabled:
            act = target_menu.addAction(
                make_color_dot_icon(p.badge_color, 8),
                f"New {self._short_dcc_name(p)} ({p.primary_extension})",
            )
            act.triggered.connect(lambda _=False, plug=p: self._quick_create_scene(plug))
        if enabled:
            act_custom = target_menu.addAction("New Scene (Custom)...")
            act_custom.triggered.connect(self._on_open_custom_scene_dialog)

    def _on_scene_context_menu(self, pos) -> None:
        if not self.project or not self.current_shot:
            return
        idx = self.scene_table.indexAt(pos)
        sc: Optional[Dict[str, Any]] = None
        if idx.isValid():
            self.scene_table.selectRow(idx.row())
            sc = self._get_selected_scene_dict()

        menu = QMenu(self)
        menu.setStyleSheet(get_active_stylesheet())

        if sc:
            act_open = menu.addAction(f"Launch {sc['filename']}")
            act_open.setFont(_bold_font())
            act_open.triggered.connect(self._on_launch_selected_scene)

            act_vup = menu.addAction("Version Up (+v####)")
            act_vup.triggered.connect(self._on_version_up_scene)

            act_cmt = menu.addAction("Edit Comment...")
            act_cmt.triggered.connect(self._on_edit_scene_comment)

            menu.addSeparator()
            new_sub = menu.addMenu("New Scene")
            new_sub.setStyleSheet(get_active_stylesheet())
            self._append_new_scene_actions(new_sub)

            menu.addSeparator()
            act_copy = menu.addAction("Copy File Path")
            act_copy.triggered.connect(lambda: self._copy_text(sc["filepath"], sc["filename"]))

            act_dir = menu.addAction("Open Scene Folder")
            act_dir.triggered.connect(lambda: self._open_folder_if_exists(os.path.dirname(sc["filepath"])))
        else:
            self._append_new_scene_actions(menu)
            menu.addSeparator()
            self._append_folder_and_refresh_actions(menu)

        menu.exec_(self.scene_table.viewport().mapToGlobal(pos))

    def _on_empty_scene_context_menu(self, pos) -> None:
        if not self.project or not self.current_shot:
            return
        menu = QMenu(self)
        menu.setStyleSheet(get_active_stylesheet())
        self._append_new_scene_actions(menu)
        menu.addSeparator()
        self._append_folder_and_refresh_actions(menu)
        menu.exec_(self.scene_stack.currentWidget().mapToGlobal(pos))

    def _append_folder_and_refresh_actions(self, menu: QMenu) -> None:
        if self.project and self.current_shot:
            shot_dir = self.repo.get_shot_dir(self.project, self.current_shot.shot_id)
            target_dir = os.path.join(shot_dir, "scenes", self.current_task) if self.current_task else os.path.join(shot_dir, "scenes")
            lbl = "Open Task Folder" if self.current_task else "Open Shot Folder"
            act_dir = menu.addAction(lbl)
            act_dir.triggered.connect(lambda: self._open_folder_if_exists(target_dir, fallback=shot_dir))
        act_ref = menu.addAction("Refresh")
        act_ref.triggered.connect(lambda: self.refresh_tasks(preserve_task=self.current_task))

    # =========================================================================
    # SETTINGS & LIFECYCLE
    # =========================================================================

    def _on_open_project_folder(self) -> None:
        if self.project and self.project.vfx_root and os.path.isdir(self.project.vfx_root):
            open_path_in_os(self.project.vfx_root)

    def _on_open_dcc_settings(self) -> None:
        from ui.dialogs.dcc_settings_dialog import DCCSettingsDialog

        dlg = DCCSettingsDialog(self, self.dcc_registry)
        if dlg.exec_() == QDialog.Accepted:
            self._rebuild_dcc_controls()
            self.refresh_scenes()
            self.statusBar().showMessage("Updated DCC settings.")

    def _on_open_app_settings(self) -> None:
        from ui.dialogs.app_settings_dialog import AppSettingsDialog

        dlg = AppSettingsDialog(self, self.tool_registry)
        if dlg.exec_() == QDialog.Accepted:
            qss = get_active_stylesheet()
            self.setStyleSheet(qss)
            self.new_scene_menu.setStyleSheet(qss)
            self.project_bar.reload_from_settings()
            self.statusBar().showMessage("Updated app settings.")

    def closeEvent(self, event) -> None:
        self.thumb_service.shutdown()
        super().closeEvent(event)
