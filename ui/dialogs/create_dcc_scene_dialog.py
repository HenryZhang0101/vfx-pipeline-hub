"""Dialog for creating a new DCC scene (Nuke, Houdini, Blender, etc.) with custom options."""

import os
import re
from typing import Optional

from qtpy.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from config import DEFAULT_SHOT_TASKS, load_user_settings
from core.models import Project, Shot
from core.storage import ProjectRepository, sanitize_task_name
from dccs import DCCRegistry
from ui.controllers import create_dcc_scene
from ui.theme import get_active_stylesheet


class CreateDCCSceneDialog(QDialog):
    """Task-first modal dialog for creating a new DCC scene with custom version, comment, and bootstrap options."""

    def __init__(
        self,
        parent,
        project: Project,
        repo: ProjectRepository,
        shot: Shot,
        dcc_registry: DCCRegistry,
        initial_task: str = "",
        initial_dcc_id: str = "",
    ):
        super().__init__(parent)
        self.project = project
        self.repo = repo
        self.shot = shot
        self.shot_id = shot.shot_id
        self.dcc_registry = dcc_registry

        self.created_scene_path: str = ""
        self.created_task_name: str = ""
        self.created_version: str = ""
        self.selected_plugin = None
        self.launch_after: bool = True

        self.setWindowTitle(f"New Scene (Custom) — {self.shot_id}")
        self.resize(450, 320)
        self.setStyleSheet(get_active_stylesheet())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        grid = QGridLayout()
        grid.setSpacing(8)
        grid.setColumnStretch(1, 1)

        grid.addWidget(QLabel("Shot:"), 0, 0)
        lbl_shot = QLabel(self.shot_id)
        lbl_shot.setStyleSheet("font-weight: 600;")
        grid.addWidget(lbl_shot, 0, 1)

        grid.addWidget(QLabel("DCC:"), 1, 0)
        self.dcc_combo = QComboBox()
        enabled_plugins = self.dcc_registry.enabled_plugins() or self.dcc_registry.all_plugins()
        sel_dcc_idx = 0
        for idx, plug in enumerate(enabled_plugins):
            self.dcc_combo.addItem(f"{plug.display_name} ({plug.primary_extension})", plug.dcc_id)
            if initial_dcc_id and plug.dcc_id == initial_dcc_id:
                sel_dcc_idx = idx
        if enabled_plugins:
            self.dcc_combo.setCurrentIndex(sel_dcc_idx)
        self.dcc_combo.currentIndexChanged.connect(self._on_dcc_changed)
        grid.addWidget(self.dcc_combo, 1, 1)

        grid.addWidget(QLabel("Task:"), 2, 0)
        self.task_combo = QComboBox()
        self.task_combo.setEditable(True)
        existing_tasks = [t["name"] for t in self.repo.scan_shot_tasks(self.project, self.shot_id)]
        seen_low = set()
        for tname in existing_tasks + list(DEFAULT_SHOT_TASKS):
            if tname and tname.lower() not in seen_low:
                seen_low.add(tname.lower())
                self.task_combo.addItem(tname)

        default_task = (initial_task or "").strip()
        if not default_task:
            plug = self._current_plugin()
            default_task = self._default_task_for_plugin(plug)
        t_idx = self.task_combo.findText(default_task)
        if t_idx >= 0:
            self.task_combo.setCurrentIndex(t_idx)
        else:
            self.task_combo.setEditText(default_task)
        self.task_combo.currentTextChanged.connect(self._on_task_changed)
        grid.addWidget(self.task_combo, 2, 1)

        grid.addWidget(QLabel("Version:"), 3, 0)
        self.ver_edit = QLineEdit("v0001")
        self.ver_edit.textChanged.connect(self._update_filename_preview)
        grid.addWidget(self.ver_edit, 3, 1)

        grid.addWidget(QLabel("Comment:"), 4, 0)
        self.comment_edit = QLineEdit()
        self.comment_edit.setPlaceholderText("Initial setup / plate slapcomp...")
        grid.addWidget(self.comment_edit, 4, 1)

        layout.addLayout(grid)

        preview_frame = QFrame()
        preview_frame.setObjectName("card_frame")
        p_lay = QHBoxLayout(preview_frame)
        p_lay.setContentsMargins(8, 6, 8, 6)
        self.preview_lbl = QLabel("")
        self.preview_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        p_lay.addWidget(self.preview_lbl)
        layout.addWidget(preview_frame)

        user_cfg = load_user_settings()
        self.bootstrap_chk = QCheckBox("Auto-Bootstrap Scene (Frame range, FPS, plates & Write node)")
        self.bootstrap_chk.setChecked(bool(user_cfg.get("dcc_default_bootstrap", True)))
        layout.addWidget(self.bootstrap_chk)

        self.launch_chk = QCheckBox("Launch immediately after creating scene")
        self.launch_chk.setChecked(bool(user_cfg.get("dcc_default_launch", True)))
        layout.addWidget(self.launch_chk)

        layout.addStretch()

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self.create_btn = QPushButton("Create Scene")
        self.create_btn.setObjectName("primary_btn")
        self.create_btn.setDefault(True)
        self.create_btn.clicked.connect(self._on_create)
        btn_row.addWidget(self.create_btn)
        layout.addLayout(btn_row)

        self._update_version_preview()
        self._update_create_button()
        self.comment_edit.setFocus()

    @staticmethod
    def _default_task_for_plugin(plugin) -> str:
        if not plugin:
            return "comp"
        mapping = {
            "nuke": "comp",
            "houdini": "fx",
            "blender": "lighting",
            "resolve": "comp",
            "comfyui": "ai",
        }
        return mapping.get(plugin.dcc_id, sanitize_task_name(plugin.default_task).lower() or "comp")

    def _current_plugin(self):
        dcc_id = self.dcc_combo.currentData()
        return self.dcc_registry.get_plugin(dcc_id) if dcc_id else None

    def _on_dcc_changed(self) -> None:
        self._update_create_button()
        self._update_filename_preview()

    def _on_task_changed(self) -> None:
        self._update_version_preview()

    def _update_create_button(self) -> None:
        plug = self._current_plugin()
        if plug:
            self.create_btn.setEnabled(True)
            self.create_btn.setText(f"Create {plug.display_name} Scene ({plug.primary_extension})")
        else:
            self.create_btn.setEnabled(False)
            self.create_btn.setText("Create Scene")

    def _update_version_preview(self) -> None:
        task = sanitize_task_name(self.task_combo.currentText()) or "comp"
        next_v = self.repo.get_next_scene_version(self.project, self.shot_id, task)
        self.ver_edit.setText(next_v)
        self._update_filename_preview()

    def _update_filename_preview(self) -> None:
        plug = self._current_plugin()
        ext = plug.primary_extension if plug else ".scene"
        task = sanitize_task_name(self.task_combo.currentText()) or self._default_task_for_plugin(plug)
        ver = self.ver_edit.text().strip() or "v0001"
        path = self.repo.build_scene_filepath(
            self.project,
            self.shot_id,
            task,
            ver,
            ext,
            task_label=task.lower(),
        )
        folder = os.path.basename(os.path.dirname(path))
        fname = os.path.basename(path)
        self.preview_lbl.setText(f"scenes/{folder}/{fname}")
        self.preview_lbl.setToolTip(path)

    def _on_create(self) -> None:
        plug = self._current_plugin()
        if not plug:
            QMessageBox.warning(self, "No DCC Selected", "Enable a DCC module in Settings first.")
            return

        task = sanitize_task_name(self.task_combo.currentText()) or self._default_task_for_plugin(plug)
        ver = self.ver_edit.text().strip() or self.repo.get_next_scene_version(self.project, self.shot_id, task)
        comment = self.comment_edit.text().strip()

        ok, msg, target_path = create_dcc_scene(
            plugin=plug,
            project=self.project,
            repo=self.repo,
            shot_obj=self.shot,
            task_name=task,
            version=ver,
            comment=comment,
            bootstrap=self.bootstrap_chk.isChecked(),
        )
        if not ok:
            QMessageBox.warning(self, "Scene Creation Error", msg)
            return

        m_v = re.search(r"(\d+)", ver)
        self.created_scene_path = target_path
        self.created_task_name = os.path.basename(os.path.dirname(target_path)) or task
        self.created_version = f"v{max(1, int(m_v.group(1))):04d}" if m_v else "v0001"
        self.selected_plugin = plug
        self.launch_after = self.launch_chk.isChecked()
        self.accept()
