"""Compact Prism-style dialog for adding one or more tasks to a shot."""

from typing import Iterable, List, Optional

from qtpy.QtCore import Qt
from qtpy.QtGui import QColor
from qtpy.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from config import DEFAULT_SHOT_TASKS
from core.storage import sanitize_task_name
from ui.theme import get_active_stylesheet


class AddTaskDialog(QDialog):
    """Select preset tasks (single/multi-select or double-click) or type custom task name(s)."""

    def __init__(
        self,
        parent,
        shot_id: str,
        existing_tasks: Optional[Iterable[str]] = None,
        presets: Optional[Iterable[str]] = None,
    ):
        super().__init__(parent)
        self.shot_id = shot_id
        self._existing_lower = {str(t).strip().lower() for t in (existing_tasks or []) if str(t).strip()}
        self._presets = list(presets) if presets is not None else list(DEFAULT_SHOT_TASKS)
        self._chosen: List[str] = []

        self.setWindowTitle(f"Add Task — {shot_id}" if shot_id else "Add Task")
        self.resize(360, 340)
        self.setStyleSheet(get_active_stylesheet())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        hint = QLabel("Select one or more presets (double-click to add) or enter custom task(s):")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #9B9A97; font-size: 11px;")
        layout.addWidget(hint)

        self.preset_list = QListWidget()
        self.preset_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.preset_list.itemDoubleClicked.connect(self._on_preset_double_clicked)
        self.preset_list.itemSelectionChanged.connect(self._sync_add_button)

        for preset in self._presets:
            clean = sanitize_task_name(preset)
            if not clean:
                continue
            exists = clean.lower() in self._existing_lower
            label = f"{clean}  (exists)" if exists else clean
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, clean)
            if exists:
                item.setFlags(item.flags() & ~(Qt.ItemIsEnabled | Qt.ItemIsSelectable))
                item.setForeground(QColor("#5A5A58"))
            self.preset_list.addItem(item)

        layout.addWidget(self.preset_list, 1)

        custom_lbl = QLabel("Custom task (comma-separated):")
        custom_lbl.setStyleSheet("color: #9B9A97;")
        layout.addWidget(custom_lbl)

        self.custom_edit = QLineEdit()
        self.custom_edit.setPlaceholderText("e.g. paint, tracking, matte")
        self.custom_edit.textChanged.connect(self._sync_add_button)
        layout.addWidget(self.custom_edit)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self.add_btn = QPushButton("Add Task")
        self.add_btn.setObjectName("primary_btn")
        self.add_btn.setDefault(True)
        self.add_btn.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.add_btn)

        layout.addLayout(btn_row)
        self._sync_add_button()
        self.custom_edit.setFocus()

    def _collect_tasks(self) -> List[str]:
        results: List[str] = []
        seen = set()
        for item in self.preset_list.selectedItems():
            raw = item.data(Qt.UserRole) or ""
            clean = sanitize_task_name(raw)
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                results.append(clean)

        for part in self.custom_edit.text().split(","):
            clean = sanitize_task_name(part)
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                results.append(clean)
        return results

    def _sync_add_button(self) -> None:
        tasks = self._collect_tasks()
        self.add_btn.setEnabled(bool(tasks))
        self.add_btn.setText(f"Add {len(tasks)} Tasks" if len(tasks) > 1 else "Add Task")

    def _on_preset_double_clicked(self, item: QListWidgetItem) -> None:
        if not item or not (item.flags() & Qt.ItemIsEnabled):
            return
        clean = sanitize_task_name(item.data(Qt.UserRole) or "")
        if clean:
            self._chosen = [clean]
            self.accept()

    def _on_confirm(self) -> None:
        tasks = self._collect_tasks()
        if not tasks:
            return
        self._chosen = tasks
        self.accept()

    def selected_tasks(self) -> List[str]:
        return list(self._chosen)
