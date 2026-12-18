"""Dialog wrapper around the embeddable Multi-Media MediaIngestWidget (supports continuous drag-and-add)."""

from typing import List, Optional, Sequence

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout

from core.models import Project
from core.storage import ProjectRepository
from ui.theme import get_active_stylesheet
from ui.widgets.drop_overlay import extract_local_drop_paths, has_local_drop_paths
from ui.widgets.media_ingest_widget import MediaIngestWidget


class MediaIngestDialog(QDialog):
    """Non-modal batch Media Ingest dialog supporting continuous drag-and-add and live inline editing."""

    def __init__(
        self,
        parent,
        project: Project,
        repo: ProjectRepository,
        ingester_tool,
        shot_ids: List[str],
        default_shot_id: str = "",
        new_shot_mode: bool = False,
        initial_paths: Optional[Sequence[str]] = None,
        tool_registry=None,
    ):
        super().__init__(parent)
        self._close_after_cancel = False
        self.setAcceptDrops(True)
        proj_title = f"Ingest Media — {project.name}" if (project and project.name) else "Ingest Media"
        self.setWindowTitle(proj_title)
        self.setMinimumSize(940, 540)
        self.resize(1260, 700)
        self.setStyleSheet(get_active_stylesheet())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self.widget = MediaIngestWidget(self)
        self.widget.set_project(
            project=project,
            repo=repo,
            ingester_tool=ingester_tool,
            shot_ids=shot_ids,
            default_shot_id=default_shot_id,
            new_shot_mode=new_shot_mode,
            tool_registry=tool_registry,
        )
        self.widget.ingest_started.connect(self._on_ingest_started)
        self.widget.ingest_finished.connect(self._on_ingest_finished)
        self.widget.queue_summary_changed.connect(self._on_queue_summary_changed)
        layout.addWidget(self.widget, 1)

        btn_row = QHBoxLayout()
        self.footer_tip_lbl = QLabel("Tip: Drag & drop more files or folders anytime to append · Double-click cells to edit or rename")
        self.footer_tip_lbl.setStyleSheet("color: #9B9A97; font-size: 11px;")
        btn_row.addWidget(self.footer_tip_lbl, 1)

        self.ingest_btn = QPushButton("Start Ingestion")
        self.ingest_btn.setObjectName("primary_btn")
        self.ingest_btn.setEnabled(False)
        self.ingest_btn.clicked.connect(self._on_run)
        self.cancel_btn = QPushButton("Close")
        self.cancel_btn.clicked.connect(self._on_cancel_or_close)
        btn_row.addWidget(self.ingest_btn)
        btn_row.addWidget(self.cancel_btn)
        layout.addLayout(btn_row)

        if initial_paths:
            self.add_source_paths(initial_paths, fallback_shot_id="" if new_shot_mode else default_shot_id)

    @property
    def ingested_shot_id(self) -> str:
        return self.widget.ingested_shot_id

    def add_source_paths(self, paths: Sequence[str], fallback_shot_id: str = "") -> None:
        """Append files or folders to the open ingest list without losing existing rows or edits."""
        self.widget.add_source_paths(paths, fallback_shot_id=fallback_shot_id)

    def dragEnterEvent(self, event) -> None:
        if not self.widget.is_ingesting() and has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
            self.widget._drop_overlay.show_overlay(
                "Drop to Add Media to Queue",
                "Files, image sequences, 3D caches, or folders will be appended to the list",
            )
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if not self.widget.is_ingesting() and has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.widget._drop_overlay.hide_overlay()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        self.widget._drop_overlay.hide_overlay()
        if self.widget.is_ingesting():
            event.ignore()
            return
        paths = extract_local_drop_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.add_source_paths(paths)
        else:
            event.ignore()

    def _on_queue_summary_changed(self, ready_checked: int, _total: int, is_scanning: bool) -> None:
        if self.widget.is_ingesting():
            return
        if ready_checked > 0:
            self.ingest_btn.setText(f"Start Ingestion ({ready_checked})")
            self.ingest_btn.setEnabled(not is_scanning)
        else:
            self.ingest_btn.setText("Start Ingestion")
            self.ingest_btn.setEnabled(False)

    def _on_run(self) -> None:
        self._close_after_cancel = False
        self.widget.start_ingest()

    def _on_ingest_started(self) -> None:
        self.ingest_btn.setEnabled(False)
        self.cancel_btn.setText("Cancel Ingestion")
        self.cancel_btn.setObjectName("warn_btn")
        self.cancel_btn.style().unpolish(self.cancel_btn)
        self.cancel_btn.style().polish(self.cancel_btn)

    def _on_ingest_finished(self, _ok: bool, _shot_id: str, _target_dir: str, _msg: str) -> None:
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("Close")
        self.cancel_btn.setObjectName("")
        self.cancel_btn.style().unpolish(self.cancel_btn)
        self.cancel_btn.style().polish(self.cancel_btn)
        if self._close_after_cancel:
            self._close_after_cancel = False
            self.widget.shutdown_workers()
            self.reject()
            return
        # Stay open so user can inspect results, fix failed items, or drag in another batch!
        self.widget._update_summary()

    def _on_cancel_or_close(self) -> None:
        if self.widget.is_ingesting():
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("Cancelling...")
            self.widget.cancel_ingest()
        else:
            self.close()

    def closeEvent(self, event) -> None:
        if self.widget.is_ingesting():
            reply = QMessageBox.question(
                self,
                "Ingestion In Progress",
                "Media ingestion is currently running.\n\nCancel ingestion and close this window?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return
            self._close_after_cancel = True
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("Cancelling...")
            self.widget.cancel_ingest()
            event.ignore()
            return
        self.widget.shutdown_workers()
        super().closeEvent(event)
