"""Reusable Notion-Dark drag-and-drop overlay widget and Qt5/Qt6 drop helpers."""

import os
from typing import List, Optional

from qtpy.QtCore import QMimeData, QPoint, Qt
from qtpy.QtGui import QColor
from qtpy.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from config import load_user_settings
from ui.theme import DEFAULT_ACCENT_COLOR


def extract_local_drop_paths(mime_data: Optional[QMimeData]) -> List[str]:
    """Extract deduplicated existing local file and directory paths from a Qt QMimeData."""
    if mime_data is None or not mime_data.hasUrls():
        return []
    paths: List[str] = []
    seen = set()
    for url in mime_data.urls():
        if not url.isLocalFile():
            continue
        local = url.toLocalFile()
        if not local:
            continue
        norm = os.path.normpath(local)
        if not os.path.exists(norm):
            continue
        key = os.path.normcase(norm)
        if key not in seen:
            seen.add(key)
            paths.append(norm)
    return paths


def has_local_drop_paths(mime_data: Optional[QMimeData]) -> bool:
    """Fast check for dragEnterEvent: returns True if mime_data has at least one local file URL."""
    if mime_data is None or not mime_data.hasUrls():
        return False
    for url in mime_data.urls():
        if url.isLocalFile():
            local = url.toLocalFile()
            if local and os.path.exists(local):
                return True
    return False


def event_pos_point(event) -> QPoint:
    """Cross-version qtpy helper returning QPoint for drag/drop events on Qt6 and Qt5."""
    if hasattr(event, "position"):
        return event.position().toPoint()
    return event.pos()


class DropOverlayWidget(QFrame):
    """
    Translucent Notion-Dark drop-target overlay with dashed active-accent border.
    Transparent to mouse events so parent dragMoveEvent/dropEvent hit-testing works uninterrupted.
    """

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setObjectName("drop_overlay_frame")
        self._applied_accent = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setAlignment(Qt.AlignCenter)

        self.card = QFrame(self)
        self.card.setObjectName("drop_overlay_card")
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(26, 18, 26, 18)
        card_layout.setSpacing(6)
        card_layout.setAlignment(Qt.AlignCenter)

        self.title_lbl = QLabel("Drop Media to Ingest", self.card)
        self.title_lbl.setAlignment(Qt.AlignCenter)
        self.title_lbl.setStyleSheet("font-size: 15px; font-weight: 700; color: #E3E2E0; background: transparent;")
        card_layout.addWidget(self.title_lbl)

        self.subtitle_lbl = QLabel("", self.card)
        self.subtitle_lbl.setAlignment(Qt.AlignCenter)
        self.subtitle_lbl.setWordWrap(True)
        self.subtitle_lbl.setStyleSheet("font-size: 12px; color: #9B9A97; background: transparent;")
        card_layout.addWidget(self.subtitle_lbl)

        layout.addWidget(self.card, 0, Qt.AlignCenter)
        self.hide()

    def _sync_accent_style(self) -> None:
        accent_raw = str(load_user_settings().get("accent_color") or DEFAULT_ACCENT_COLOR)
        c = QColor(accent_raw)
        accent = c.name() if c.isValid() else DEFAULT_ACCENT_COLOR
        if accent == self._applied_accent:
            return
        self._applied_accent = accent
        c_valid = QColor(accent)
        r, g, b = c_valid.red(), c_valid.green(), c_valid.blue()
        self.setStyleSheet(
            f"QFrame#drop_overlay_frame {{"
            f"  background-color: rgba(25, 25, 25, 0.78);"
            f"  border: 2px dashed {accent};"
            f"  border-radius: 8px;"
            f"}}"
            f"QFrame#drop_overlay_card {{"
            f"  background-color: rgba(32, 32, 32, 0.96);"
            f"  border: 1px solid rgba({r}, {g}, {b}, 0.65);"
            f"  border-radius: 8px;"
            f"}}"
        )

    def show_overlay(self, title: str = "Drop Media to Ingest", subtitle: str = "") -> None:
        self._sync_accent_style()
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())
        if self.title_lbl.text() != title:
            self.title_lbl.setText(title)
        if self.subtitle_lbl.text() != subtitle:
            self.subtitle_lbl.setText(subtitle)
            self.subtitle_lbl.setVisible(bool(subtitle))
        if not self.isVisible():
            self.raise_()
            self.show()

    def hide_overlay(self) -> None:
        if self.isVisible():
            self.hide()
