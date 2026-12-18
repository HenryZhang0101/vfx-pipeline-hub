"""Media Manager panel: collapsible Version -> Variations QTreeView + inline Notes + bottom Detail Panel."""

import os
import struct
import sys
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from qtpy.QtCore import (
    QAbstractItemModel,
    QByteArray,
    QMimeData,
    QModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from qtpy.QtGui import (
    QColor,
    QDrag,
    QFont,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from qtpy.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QShortcut,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from config import open_path_in_os
from core.models import MediaItem, PROPERTY_COLOR_PALETTE, Project, Shot
from core.storage import ProjectRepository
from tools import ToolRegistry
from ui.controllers import collect_media_clipboard_paths, copy_paths_to_clipboard
from ui.theme import (
    UI_FONT_FAMILY,
    UI_MONO_FONT_FAMILY,
    get_active_accent_color,
    get_active_stylesheet,
    get_chevron_icon,
)
from ui.widgets.drop_overlay import (
    DropOverlayWidget,
    extract_local_drop_paths,
    has_local_drop_paths,
)
from ui.widgets.property_widgets import make_color_dot_icon
from ui.widgets.thumbnail_worker import render_thumbnail_pixmap


_SORT_ROLE = Qt.UserRole + 10
_NODE_ROLE = Qt.UserRole + 11
_IS_CHILD_ROLE = Qt.UserRole + 12
_CHILD_COUNT_ROLE = Qt.UserRole + 13

_SHOT_FONT: Optional[QFont] = None
_IDENT_FONT: Optional[QFont] = None
_VAR_FONT: Optional[QFont] = None
_MONO_FONT: Optional[QFont] = None


def _shot_font() -> QFont:
    global _SHOT_FONT
    if _SHOT_FONT is None:
        _SHOT_FONT = QFont(UI_FONT_FAMILY, 9, QFont.DemiBold)
    return _SHOT_FONT


def _ident_font() -> QFont:
    global _IDENT_FONT
    if _IDENT_FONT is None:
        _IDENT_FONT = QFont(UI_FONT_FAMILY, 9, QFont.Bold)
    return _IDENT_FONT


def _var_font() -> QFont:
    global _VAR_FONT
    if _VAR_FONT is None:
        _VAR_FONT = QFont(UI_FONT_FAMILY, 9, QFont.DemiBold)
    return _VAR_FONT


def _mono_font() -> QFont:
    global _MONO_FONT
    if _MONO_FONT is None:
        _MONO_FONT = QFont(UI_MONO_FONT_FAMILY, 9)
    return _MONO_FONT

_BG_PRIMARY = QColor("#191919")
_BG_ALT = QColor("#1D1D1D")
_BG_CHILD = QColor("#151515")
_BG_HOVER = QColor("#242424")
_BG_CHILD_HOVER = QColor("#1F1F1F")
_BORDER_COLOR = QColor("#2F2F2F")
_TREE_LINE_COLOR = QColor("#3A3A3A")

_VER_COLOR = QColor("#98c379")
_CLIENT_VER_COLOR = QColor("#7cc4fa")
_MOD_COLOR = QColor("#9B9A97")
_CHILD_CAT_COLOR = QColor("#787774")
_TEXT_COLOR = QColor("#E3E2E0")
_NOTE_COLOR = QColor("#D4D3D0")
_NOTE_HINT_COLOR = QColor("#6B6A67")
_PLATE_COLOR = QColor("#e5c07b")
_RENDER_COLOR = QColor("#61afef")

_HEADERS = (
    "Preview",
    "Shot",
    "Identifier",
    "Version",
    "Category",
    "Modified",
    "Notes",
)


def _variation_badge_hex(variation_name: str) -> str:
    """Consistent accent color for nested variation pills (slated, qc, matte, proxy, etc.)."""
    low = (variation_name or "").strip().lower()
    if any(k in low for k in ("slate", "deliver", "client", "qt", "mov")):
        return "#2383E2"
    if any(k in low for k in ("qc", "review", "dail", "wip")):
        return "#4DAB9A"
    if any(k in low for k in ("matte", "alpha", "roto", "mask", "holdout", "crypto")):
        return "#9A6DD7"
    if any(k in low for k in ("proxy", "geo", "cam", "usd", "abc")):
        return "#E5C07B"
    return "#61AFEF"


def _format_file_size(num_bytes: int) -> str:
    """Human-readable file size (B, KB, MB, GB)."""
    size = float(max(0, int(num_bytes or 0)))
    if size <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return ""


class _MediaTreeNode:
    """Strongly referenced 2-level tree node holding a parent MediaItem version or child variation."""

    __slots__ = ("media", "parent", "children", "row")

    def __init__(self, media: MediaItem, parent: Optional["_MediaTreeNode"] = None, row: int = 0):
        self.media: MediaItem = media
        self.parent: Optional["_MediaTreeNode"] = parent
        self.children: List["_MediaTreeNode"] = []
        self.row: int = row

    @property
    def is_child(self) -> bool:
        return self.parent is not None


class MediaTreeModel(QAbstractItemModel):
    """
    Virtualized 2-level tree model for MediaItem lists:
      - Columns: Preview | Shot | Category | Identifier | Version | Modified | Notes (editable)
      - Parent rows: each (shot_id, category, identifier, version) primary stream
      - Child rows: nested variations (matte, matte_hair, qc, slated, delivery, AOVs)
    """

    note_edited = Signal(object, str)  # (MediaItem, new_note)

    COL_PREVIEW = 0
    COL_SHOT = 1
    COL_IDENTIFIER = 2
    COL_VERSION = 3
    COL_CATEGORY = 4
    COL_MODIFIED = 5
    COL_NOTES = 6

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._items: List[MediaItem] = []
        self._roots: List[_MediaTreeNode] = []
        self._node_by_folder: Dict[str, _MediaTreeNode] = {}
        self._node_by_key: Dict[str, _MediaTreeNode] = {}
        self._latest_version_keys: Set[Tuple[str, str, str, str]] = set()

    def set_items(self, items: List[MediaItem]) -> None:
        self.beginResetModel()
        self._items = list(items or [])
        self._roots = []
        self._node_by_folder = {}
        self._node_by_key = {}

        # Group flat scanned MediaItem list by (shot_id, category, identifier, version)
        grouped: Dict[Tuple[str, str, str, str], List[MediaItem]] = {}
        group_order: List[Tuple[str, str, str, str]] = []
        for m in self._items:
            vk = (m.shot_id.lower(), m.category.lower(), m.identifier.lower(), m.version.lower())
            if vk not in grouped:
                grouped[vk] = []
                group_order.append(vk)
            grouped[vk].append(m)

        best_by_ident: Dict[Tuple[str, str, str], Tuple[int, str, Tuple[str, str, str, str]]] = {}

        for vk in group_order:
            members = grouped[vk]
            primaries = [m for m in members if m.is_primary]
            variations = sorted([m for m in members if not m.is_primary], key=lambda x: x.variation.lower())

            if primaries:
                parent_media = primaries[0]
                child_medias = variations
            else:
                # Version folder contains ONLY variation/AOV subfolders (e.g. beauty + crypto)
                beauty_idx = next((i for i, x in enumerate(variations) if x.variation.lower() == "beauty"), 0)
                parent_media = variations[beauty_idx]
                child_medias = [x for i, x in enumerate(variations) if i != beauty_idx]

            root_node = _MediaTreeNode(media=parent_media, parent=None, row=len(self._roots))
            self._roots.append(root_node)
            self._register_node(root_node)

            for c_idx, cm in enumerate(child_medias):
                c_node = _MediaTreeNode(media=cm, parent=root_node, row=c_idx)
                root_node.children.append(c_node)
                self._register_node(c_node)

            ident_key = (parent_media.shot_id.lower(), parent_media.category.lower(), parent_media.identifier.lower())
            ver_rank = (parent_media.version_num, parent_media.version.lower())
            prev = best_by_ident.get(ident_key)
            if prev is None or ver_rank > (prev[0], prev[1]):
                best_by_ident[ident_key] = (ver_rank[0], ver_rank[1], vk)

        self._latest_version_keys = {entry[2] for entry in best_by_ident.values()}
        self.endResetModel()

    def _register_node(self, node: _MediaTreeNode) -> None:
        m = node.media
        folder_key = m.folder_path or m.version_dir
        if folder_key:
            self._node_by_folder[os.path.normcase(os.path.normpath(folder_key))] = node
        if m.version_dir and m.is_primary:
            self._node_by_folder.setdefault(os.path.normcase(os.path.normpath(m.version_dir)), node)
        self._node_by_key[m.media_key] = node

    def items(self) -> List[MediaItem]:
        return self._items

    def has_any_variations(self) -> bool:
        return any(bool(r.children) for r in self._roots)

    def node_for_index(self, index: QModelIndex) -> Optional[_MediaTreeNode]:
        if not index.isValid():
            return None
        return index.internalPointer()

    def item_for_index(self, index: QModelIndex) -> Optional[MediaItem]:
        node = self.node_for_index(index)
        return node.media if node is not None else None

    def item_at(self, row: int) -> Optional[MediaItem]:
        """Backwards-compatible top-level row accessor."""
        if 0 <= row < len(self._roots):
            return self._roots[row].media
        return None

    def is_latest_version(self, m: MediaItem) -> bool:
        vk = (m.shot_id.lower(), m.category.lower(), m.identifier.lower(), m.version.lower())
        return vk in self._latest_version_keys

    def flags(self, index: QModelIndex):
        if not index.isValid():
            return Qt.NoItemFlags
        base = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() == self.COL_NOTES:
            return base | Qt.ItemIsEditable
        return base

    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if column < 0 or column >= len(_HEADERS) or row < 0:
            return QModelIndex()
        if not parent.isValid():
            if row < len(self._roots):
                return self.createIndex(row, column, self._roots[row])
            return QModelIndex()
        p_node: Optional[_MediaTreeNode] = parent.internalPointer()
        if p_node is not None and row < len(p_node.children):
            return self.createIndex(row, column, p_node.children[row])
        return QModelIndex()

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        node: Optional[_MediaTreeNode] = index.internalPointer()
        if node is None or node.parent is None:
            return QModelIndex()
        return self.createIndex(node.parent.row, 0, node.parent)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.column() > 0:
            return 0
        if not parent.isValid():
            return len(self._roots)
        p_node: Optional[_MediaTreeNode] = parent.internalPointer()
        return len(p_node.children) if p_node is not None else 0

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(_HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < len(_HEADERS):
            return _HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        node: Optional[_MediaTreeNode] = index.internalPointer()
        if node is None:
            return None
        m = node.media
        col = index.column()

        if role == Qt.UserRole:
            return m
        if role == _NODE_ROLE:
            return node
        if role == _IS_CHILD_ROLE:
            return node.is_child
        if role == _CHILD_COUNT_ROLE:
            return len(node.children)

        if col == self.COL_PREVIEW:
            if role == Qt.ToolTipRole:
                return m.display_file or m.first_file_path
            return None

        if col == self.COL_SHOT:
            if role == Qt.DisplayRole:
                return "" if node.is_child else m.shot_id
            if role == Qt.FontRole:
                return _shot_font()
            if role == Qt.ForegroundRole:
                return _TEXT_COLOR
            if role == _SORT_ROLE:
                return m.shot_id.lower()
            return None

        if col == self.COL_CATEGORY:
            if role == Qt.DisplayRole:
                return m.category
            if role == Qt.ForegroundRole:
                return _CHILD_CAT_COLOR if node.is_child else _MOD_COLOR
            if role == _SORT_ROLE:
                return m.category.lower()
            return None

        if col == self.COL_IDENTIFIER:
            if role == Qt.DisplayRole:
                if node.is_child:
                    return m.variation or m.identifier
                return f"{m.identifier} / {m.variation}" if m.variation else m.identifier
            if role == Qt.FontRole:
                return _var_font() if node.is_child else _ident_font()
            if role == Qt.ForegroundRole:
                if m.color:
                    return _TEXT_COLOR
                if node.is_child:
                    return _TEXT_COLOR
                return _PLATE_COLOR if m.identifier.lower() == "plate" else _RENDER_COLOR
            if role == Qt.ToolTipRole:
                if not node.is_child and node.children:
                    var_names = [c.media.variation for c in node.children if c.media.variation]
                    return f"Variations ({len(node.children)}): {', '.join(var_names)}"
                if node.is_child and m.variation:
                    return f"Variation: {m.variation}\n{m.display_file}"
                return m.display_file
            if role == _SORT_ROLE:
                return (m.identifier.lower(), m.variation.lower())
            return None

        if col == self.COL_VERSION:
            if role == Qt.DisplayRole:
                if m.client_version and m.client_version.lower() != m.version.lower():
                    return f"{m.client_version}*"
                return m.version
            if role == Qt.FontRole:
                return _mono_font()
            if role == Qt.ForegroundRole:
                if m.client_version and m.client_version.lower() != m.version.lower():
                    return _CLIENT_VER_COLOR
                return _VER_COLOR
            if role == Qt.ToolTipRole:
                if m.client_version and m.client_version.lower() != m.version.lower():
                    return f"Client Version: {m.client_version} (from internal {m.version})"
                return m.version
            if role == _SORT_ROLE:
                return (m.version_num, m.version.lower())
            return None

        if col == self.COL_MODIFIED:
            if role == Qt.DisplayRole:
                return m.modified_at or "—"
            if role == Qt.ForegroundRole:
                return _MOD_COLOR
            if role == _SORT_ROLE:
                return m.mtime
            return None

        if col == self.COL_NOTES:
            if role in (Qt.DisplayRole, Qt.EditRole):
                return m.notes or ""
            if role == Qt.ForegroundRole:
                return _NOTE_COLOR
            if role == Qt.ToolTipRole:
                return m.notes if m.notes else "Double-click to add note"
            if role == _SORT_ROLE:
                return (m.notes or "").lower()
            return None

        return None

    def setData(self, index: QModelIndex, value: Any, role: int = Qt.EditRole) -> bool:
        if not index.isValid() or role != Qt.EditRole or index.column() != self.COL_NOTES:
            return False
        node: Optional[_MediaTreeNode] = index.internalPointer()
        if node is None:
            return False
        new_note = str(value or "").strip()
        if new_note == (node.media.notes or ""):
            return True
        node.media.notes = new_note
        self.dataChanged.emit(index, index, [Qt.DisplayRole, Qt.EditRole, Qt.ToolTipRole])
        self.note_edited.emit(node.media, new_note)
        return True

    def _index_for_node(self, node: _MediaTreeNode, col: int = 0) -> QModelIndex:
        return self.createIndex(node.row, col, node)

    def index_for_key(self, media_key: str, col: int = 0) -> QModelIndex:
        node = self._node_by_key.get(media_key)
        if node is None:
            return QModelIndex()
        return self._index_for_node(node, col)

    def notify_thumbnail_updated(self, folder_or_vdir: str, thumb_path: str) -> None:
        if not folder_or_vdir:
            return
        norm_p = os.path.normcase(os.path.normpath(folder_or_vdir))
        node = self._node_by_folder.get(norm_p)
        if node is None:
            return
        node.media.thumb_path = thumb_path
        node.media.has_thumb = bool(thumb_path and os.path.isfile(thumb_path))
        idx = self._index_for_node(node, self.COL_PREVIEW)
        self.dataChanged.emit(idx, idx, [Qt.DecorationRole, Qt.DisplayRole])

    def notify_keys_updated(self, media_keys: Set[str], cols: Optional[List[int]] = None) -> None:
        for mk in media_keys:
            node = self._node_by_key.get(mk)
            if node is None:
                continue
            if cols:
                for c in cols:
                    idx = self._index_for_node(node, c)
                    self.dataChanged.emit(idx, idx)
            else:
                self.dataChanged.emit(
                    self._index_for_node(node, 0),
                    self._index_for_node(node, len(_HEADERS) - 1),
                )


# Backwards-compatible alias
MediaTableModel = MediaTreeModel


class MediaFilterProxyModel(QSortFilterProxyModel):
    """Recursive in-memory filter & typed-sort proxy for MediaTreeModel."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setRecursiveFilteringEnabled(True)
        self._cat_filter: str = "all"
        self._id_filter: str = "all"
        self._color_filter: str = "all"
        self._search_text: str = ""
        self._latest_only: bool = False

    def set_filters(
        self,
        cat_filter: str,
        id_filter: str,
        color_filter: str,
        search_text: str,
        latest_only: bool,
    ) -> None:
        c = cat_filter or "all"
        i = id_filter or "all"
        col = color_filter or "all"
        s = (search_text or "").strip()
        lo = bool(latest_only)
        if (
            c == self._cat_filter
            and i == self._id_filter
            and col == self._color_filter
            and s == self._search_text
            and lo == self._latest_only
        ):
            return
        self._cat_filter = c
        self._id_filter = i
        self._color_filter = col
        self._search_text = s
        self._latest_only = lo
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model: MediaTreeModel = self.sourceModel()
        if model is None:
            return True
        src_idx = model.index(source_row, 0, source_parent)
        m = model.item_for_index(src_idx)
        if m is None:
            return False
        if self._latest_only and not model.is_latest_version(m):
            return False
        return m.matches_filter(
            category_filter=self._cat_filter,
            identifier_filter=self._id_filter,
            color_filter=self._color_filter,
            search_text=self._search_text,
        )

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        a = left.data(_SORT_ROLE)
        b = right.data(_SORT_ROLE)
        if a is not None and b is not None and type(a) is type(b):
            return a < b
        return str(left.data(Qt.DisplayRole) or "").lower() < str(right.data(Qt.DisplayRole) or "").lower()


def _selection_tint_color(active: bool = True) -> QColor:
    """Translucent Notion-Dark accent tint matching ShotExplorerPanel (theme.py sel_bg)."""
    c = QColor(get_active_accent_color() or "#2383E2")
    if not c.isValid():
        c = QColor("#2383E2")
    c.setAlpha(61 if active else 36)
    return c


class _MediaItemDelegate(QStyledItemDelegate):
    """
    Custom Notion-Dark item delegate for MediaManagerPanel QTreeView:
      - Flush-left 80x45 rounded thumbnails (indented 64x36 for child variations)
      - Identifier column with color dot + bold name + compact '+N' variation count pill
      - Child variation rows with color-coded variation pills
      - Inline-editable Notes column with subtle hover 'Add note...' hint
      - Consistent row shading & crisp hairline row separators
    """

    def __init__(self, tree_view: "_MediaTreeView"):
        super().__init__(tree_view)
        self._tree = tree_view
        self._pill_rects: Dict[Tuple[int, int], QRect] = {}  # (proxy_row, is_child) -> pill QRect

    def pill_rect_for_index(self, proxy_index: QModelIndex) -> Optional[QRect]:
        if not proxy_index.isValid() or proxy_index.parent().isValid():
            return None
        return self._pill_rects.get((proxy_index.row(), 0))

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        is_child = bool(index.parent().isValid())
        base = super().sizeHint(option, index)
        return QSize(base.width(), 42 if is_child else 54)

    def _paint_row_bg(self, painter: QPainter, rect: QRect, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        is_child = bool(index.parent().isValid())
        sel_model = self._tree.selectionModel()
        selected = bool(sel_model and sel_model.isSelected(index))
        hovered = self._tree.is_row_hovered(index)

        base_bg = _BG_CHILD if is_child else (_BG_ALT if (index.row() % 2 == 1) else _BG_PRIMARY)
        painter.fillRect(rect, base_bg)
        if selected:
            active_win = bool(option.state & QStyle.State_Active) and self._tree.hasFocus()
            painter.fillRect(rect, _selection_tint_color(active=active_win))
        elif hovered:
            painter.fillRect(rect, _BG_CHILD_HOVER if is_child else _BG_HOVER)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        rect = option.rect
        col = index.column()
        is_child = bool(index.parent().isValid())
        m: Optional[MediaItem] = index.data(Qt.UserRole)

        # 1. Row background (matches ShotExplorerPanel highlight) + crisp 1px bottom hairline
        self._paint_row_bg(painter, rect, option, index)
        painter.setPen(QPen(_BORDER_COLOR, 1))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        if m is None:
            painter.restore()
            return

        # 2. Column-specific painting
        if col == MediaTreeModel.COL_PREVIEW:
            self._paint_preview(painter, rect, m, is_child)
        elif col == MediaTreeModel.COL_IDENTIFIER:
            self._paint_identifier(painter, option, index, rect, m, is_child)
        elif col == MediaTreeModel.COL_NOTES:
            self._paint_notes(painter, option, index, rect, m)
        else:
            self._paint_text_cell(painter, option, index, rect)

        painter.restore()

    def _paint_preview(self, painter: QPainter, rect: QRect, m: MediaItem, is_child: bool) -> None:
        w, h = (64, 36) if is_child else (80, 45)
        x = rect.left() + (22 if is_child else 10)
        y = rect.top() + (rect.height() - h) // 2
        t_rect = QRect(x, y, w, h)

        placeholder = "3D" if not m.is_playable else "—"
        pix: QPixmap = render_thumbnail_pixmap(m.thumb_path, w, h, placeholder_text=placeholder, radius=4.0)
        if not pix.isNull():
            painter.drawPixmap(t_rect, pix)

    def _paint_identifier(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
        rect: QRect,
        m: MediaItem,
        is_child: bool,
    ) -> None:
        x = rect.left() + 4
        cy = rect.center().y()

        # Optional user color-tag dot
        if m.color:
            dot_col = QColor(m.color)
            if dot_col.isValid():
                painter.setPen(Qt.NoPen)
                painter.setBrush(dot_col)
                painter.drawEllipse(QRectF(x, cy - 4.0, 8.0, 8.0))
                x += 14

        if is_child:
            # Color-coded variation pill badge
            label = m.variation or m.identifier
            accent_hex = _variation_badge_hex(label)
            badge_col = QColor(accent_hex)
            fill_col = QColor(badge_col)
            fill_col.setAlpha(38)
            border_col = QColor(badge_col)
            border_col.setAlpha(115)

            vf = _var_font()
            painter.setFont(vf)
            fm = QFontMetrics(vf)
            max_text_w = max(24, rect.right() - x - 26)
            elided = fm.elidedText(label, Qt.ElideRight, max_text_w)
            text_w = fm.horizontalAdvance(elided)
            pill_w = text_w + 22
            pill_h = 20
            pill_rect = QRectF(x, cy - pill_h / 2.0, pill_w, pill_h)

            painter.setPen(QPen(border_col, 1))
            painter.setBrush(fill_col)
            painter.drawRoundedRect(pill_rect, 4.0, 4.0)

            painter.setPen(Qt.NoPen)
            painter.setBrush(badge_col)
            painter.drawEllipse(QRectF(x + 6.0, cy - 3.0, 6.0, 6.0))

            painter.setPen(_TEXT_COLOR)
            painter.drawText(
                QRectF(x + 15.0, pill_rect.top(), text_w + 4.0, pill_h),
                Qt.AlignVCenter | Qt.AlignLeft,
                elided,
            )
            return

        # Parent row: bold identifier + compact '+N' variation count pill when children exist
        child_count = int(index.data(_CHILD_COUNT_ROLE) or 0)
        label = str(index.data(Qt.DisplayRole) or m.identifier)
        idf = _ident_font()
        painter.setFont(idf)
        fm = QFontMetrics(idf)

        pill_reserve = 34 if child_count > 0 else 6
        avail_w = max(20, rect.right() - x - pill_reserve)
        elided = fm.elidedText(label, Qt.ElideRight, avail_w)
        text_w = fm.horizontalAdvance(elided)

        fg = index.data(Qt.ForegroundRole)
        painter.setPen(fg if isinstance(fg, QColor) else _TEXT_COLOR)
        painter.drawText(QRect(x, rect.top(), text_w + 2, rect.height()), Qt.AlignVCenter | Qt.AlignLeft, elided)

        if child_count > 0:
            pill_x = x + text_w + 7
            pill_text = f"+{child_count}"
            pill_font = QFont("Segoe UI", 8, QFont.DemiBold)
            painter.setFont(pill_font)
            pfm = QFontMetrics(pill_font)
            pw = max(24, pfm.horizontalAdvance(pill_text) + 12)
            ph = 18
            if pill_x + pw <= rect.right() - 2:
                pr = QRect(pill_x, int(cy - ph / 2), pw, ph)
                self._pill_rects[(index.row(), 0)] = pr
                is_open = self._tree.isExpanded(index.sibling(index.row(), 0))
                if is_open:
                    p_bg = QColor("#262626")
                    p_bd = QColor("#3A3A3A")
                    p_fg = QColor("#9B9A97")
                else:
                    p_bg = QColor("#232A33")
                    p_bd = QColor("#324358")
                    p_fg = QColor("#8AC4F8")
                painter.setPen(QPen(p_bd, 1))
                painter.setBrush(p_bg)
                painter.drawRoundedRect(QRectF(pr), 9.0, 9.0)
                painter.setPen(p_fg)
                painter.drawText(pr, Qt.AlignCenter, pill_text)
        else:
            self._pill_rects.pop((index.row(), 0), None)

    def _paint_notes(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
        rect: QRect,
        m: MediaItem,
    ) -> None:
        text_rect = rect.adjusted(8, 2, -8, -2)
        note = (m.notes or "").strip()
        if note:
            painter.setFont(option.font)
            fm = QFontMetrics(option.font)
            elided = fm.elidedText(note, Qt.ElideRight, max(10, text_rect.width()))
            painter.setPen(_NOTE_COLOR)
            painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, elided)
        elif self._tree.is_row_hovered(index):
            hint_font = QFont(option.font)
            hint_font.setItalic(True)
            painter.setFont(hint_font)
            painter.setPen(_NOTE_HINT_COLOR)
            painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, "Add note…")

    def _paint_text_cell(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
        rect: QRect,
    ) -> None:
        text = str(index.data(Qt.DisplayRole) or "")
        if not text:
            return
        font = index.data(Qt.FontRole)
        painter.setFont(font if isinstance(font, QFont) else option.font)
        fg = index.data(Qt.ForegroundRole)
        painter.setPen(fg if isinstance(fg, QColor) else _TEXT_COLOR)
        text_rect = rect.adjusted(8, 2, -8, -2)
        fm = QFontMetrics(painter.font())
        elided = fm.elidedText(text, Qt.ElideRight, max(10, text_rect.width()))
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, elided)

    def createEditor(self, parent: QWidget, option: QStyleOptionViewItem, index: QModelIndex) -> QWidget:
        editor = QLineEdit(parent)
        editor.setPlaceholderText("Add note (Enter to save)...")
        editor.setStyleSheet(
            "QLineEdit {"
            "  background-color: #141414;"
            "  color: #E3E2E0;"
            "  border: 1px solid #2383E2;"
            "  border-radius: 4px;"
            "  padding: 2px 6px;"
            "}"
        )
        return editor

    def setEditorData(self, editor: QWidget, index: QModelIndex) -> None:
        if isinstance(editor, QLineEdit):
            editor.setText(str(index.data(Qt.EditRole) or ""))
            editor.selectAll()

    def setModelData(self, editor: QWidget, model, index: QModelIndex) -> None:
        if isinstance(editor, QLineEdit):
            model.setData(index, editor.text().strip(), Qt.EditRole)

    def updateEditorGeometry(self, editor: QWidget, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        r = option.rect.adjusted(4, 6, -4, -6)
        if r.height() < 24:
            cy = option.rect.center().y()
            r = QRect(option.rect.left() + 4, cy - 12, max(40, option.rect.width() - 8), 24)
        editor.setGeometry(r)


class _MediaTreeView(QTreeView):
    """
    Custom QTreeView that completely eliminates the Windows QTreeView::branch white-bar artifact:
      - Tree disclosure lives directly inside the Identifier column via setTreePosition(COL_IDENTIFIER)
      - Custom-painted anti-aliased chevrons (▸ / ▾) and L-shaped child connectors
      - Seamless row hover, selection tint, and crisp 3px left selection accent bar
      - Clicking the '+N' variation pill also expands/collapses the parent version
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._hover_row_key: Optional[Tuple[int, int]] = None  # (parent_row_or_-1, row)
        self._hover_pos: QPoint = QPoint(-1, -1)
        self._drag_start_pos: Optional[QPoint] = None
        self._deferred_click_index: Optional[QModelIndex] = None
        self._drag_callback: Optional[Callable[[], None]] = None
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)

    def set_drag_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._drag_callback = cb

    @staticmethod
    def _row_key(index: QModelIndex) -> Optional[Tuple[int, int]]:
        if not index.isValid():
            return None
        p = index.parent()
        return (p.row() if p.isValid() else -1, index.row())

    def is_row_hovered(self, index: QModelIndex) -> bool:
        rk = self._row_key(index)
        return rk is not None and rk == self._hover_row_key

    def mouseMoveEvent(self, event) -> None:
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        self._hover_pos = pos
        if (
            self._drag_start_pos is not None
            and (event.buttons() & Qt.LeftButton)
            and self.state() != QAbstractItemView.EditingState
            and (pos - self._drag_start_pos).manhattanLength() >= QApplication.startDragDistance()
        ):
            self._drag_start_pos = None
            self._deferred_click_index = None
            if self._drag_callback is not None:
                self._drag_callback()
                return
        idx = self.indexAt(pos)
        new_key = self._row_key(idx)
        if new_key != self._hover_row_key:
            self._hover_row_key = new_key
            self.viewport().update()
        else:
            # Redraw chevron hover highlight smoothly inside Identifier branch
            if idx.isValid() and idx.column() == MediaTreeModel.COL_IDENTIFIER:
                self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_row_key is not None:
            self._hover_row_key = None
            self._hover_pos = QPoint(-1, -1)
            self.viewport().update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        self._drag_start_pos = None
        self._deferred_click_index = None
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid() and idx.column() == MediaTreeModel.COL_IDENTIFIER and not idx.parent().isValid():
                delegate = self.itemDelegate()
                if isinstance(delegate, _MediaItemDelegate):
                    pr = delegate.pill_rect_for_index(idx)
                    if pr is not None and pr.contains(pos):
                        row_root = idx.sibling(idx.row(), 0)
                        self.setExpanded(row_root, not self.isExpanded(row_root))
                        event.accept()
                        return
            if idx.isValid():
                # Only arm drag-out when pressing on an item body (not the expand chevron gutter)
                in_branch = (
                    idx.column() == MediaTreeModel.COL_IDENTIFIER
                    and pos.x() < self.visualRect(idx).left()
                )
                if not in_branch:
                    self._drag_start_pos = pos
                    # Preserve multi-selection when starting a drag from an already-selected row
                    sel_m = self.selectionModel()
                    no_mods = event.modifiers() == Qt.NoModifier
                    if (
                        no_mods
                        and idx.column() != MediaTreeModel.COL_NOTES
                        and sel_m is not None
                        and sel_m.isSelected(idx)
                        and len(sel_m.selectedRows(0)) > 1
                    ):
                        self._deferred_click_index = idx
                        event.accept()
                        return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_start_pos = None
        if self._deferred_click_index is not None and event.button() == Qt.LeftButton:
            idx = self._deferred_click_index
            self._deferred_click_index = None
            if idx.isValid():
                self.setCurrentIndex(idx)
                event.accept()
                return
        self._deferred_click_index = None
        super().mouseReleaseEvent(event)

    def drawBranches(self, painter: QPainter, rect: QRect, index: QModelIndex) -> None:
        """Custom Notion-Dark branch painting (zero native Windows branch white box)."""
        if not rect.isValid() or rect.width() <= 0:
            return

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        is_child = bool(index.parent().isValid())
        sel_model = self.selectionModel()
        selected = bool(sel_model and sel_model.isSelected(index))
        hovered = self.is_row_hovered(index)

        # Match exact row background + bottom hairline so branch blends seamlessly
        base_bg = _BG_CHILD if is_child else (_BG_ALT if (index.row() % 2 == 1) else _BG_PRIMARY)
        painter.fillRect(rect, base_bg)
        if selected:
            painter.fillRect(rect, _selection_tint_color(active=self.hasFocus()))
        elif hovered:
            painter.fillRect(rect, _BG_CHILD_HOVER if is_child else _BG_HOVER)
        painter.setPen(QPen(_BORDER_COLOR, 1))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        model = self.model()
        indent = max(16, self.indentation())

        if not is_child:
            has_kids = bool(model is not None and model.rowCount(index) > 0)
            if has_kids:
                box_x = rect.right() - indent + 2
                box_rect = QRect(box_x, rect.center().y() - 9, 18, 18)
                is_open = self.isExpanded(index)

                # Subtle hover square behind chevron
                if box_rect.contains(self._hover_pos):
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QColor("#333333"))
                    painter.drawRoundedRect(QRectF(box_rect), 4.0, 4.0)

                cx = box_rect.center().x()
                cy = box_rect.center().y()
                chev_col = QColor("#E3E2E0") if (is_open or hovered) else QColor("#8E8D8A")
                pen = QPen(chev_col, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)

                path = QPainterPath()
                if is_open:
                    # Down chevron ▾
                    path.moveTo(QPointF(cx - 3.5, cy - 1.5))
                    path.lineTo(QPointF(cx, cy + 2.2))
                    path.lineTo(QPointF(cx + 3.5, cy - 1.5))
                else:
                    # Right chevron ▸
                    path.moveTo(QPointF(cx - 1.5, cy - 3.5))
                    path.lineTo(QPointF(cx + 2.2, cy))
                    path.lineTo(QPointF(cx - 1.5, cy + 3.5))
                painter.drawPath(path)
        else:
            # Child variation row: crisp L-connector (├─ or └─)
            parent_idx = index.parent()
            sib_count = model.rowCount(parent_idx) if model is not None else 1
            is_last = index.row() >= (sib_count - 1)
            x_line = rect.right() - (indent // 2)
            y_mid = rect.center().y()

            painter.setPen(QPen(_TREE_LINE_COLOR, 1))
            painter.drawLine(x_line, rect.top(), x_line, y_mid if is_last else rect.bottom())
            painter.drawLine(x_line, y_mid, rect.right() - 1, y_mid)

        painter.restore()

    def drawRow(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        # Strip focus/selection/hover flags before QTreeView::drawRow so Windows 11 Fluent style
        # never draws a white focus outline or a vertical white selection bar beside the chevron.
        opt = QStyleOptionViewItem(option)
        opt.state &= ~(QStyle.State_HasFocus | QStyle.State_Selected | QStyle.State_MouseOver)
        super().drawRow(painter, opt, index)


class _ClickableCopyLabel(QLabel):
    """Single-line elided monospace value label that copies its full text on click."""

    clicked_copy = Signal(str, str)  # (label_kind, full_text)

    def __init__(self, kind: str, color_hex: str = "#E3E2E0", mono: bool = True, parent: Optional[QWidget] = None):
        super().__init__("—", parent)
        self._kind = kind
        self._full_text = ""
        self._base_color = color_hex
        self.setCursor(Qt.PointingHandCursor)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        font_css = f'font-family: "{UI_MONO_FONT_FAMILY}";' if mono else ""
        self.setStyleSheet(
            f"QLabel {{ color: {color_hex}; {font_css} font-size: 12px; background: transparent; }}"
            f"QLabel:hover {{ color: #7CC4FA; }}"
        )

    def set_full_text(self, text: str) -> None:
        self._full_text = (text or "").strip()
        self._update_elided()
        if self._full_text:
            self.setToolTip(f"{self._full_text}\n(Click to copy)")
        else:
            self.setToolTip("")

    def _update_elided(self) -> None:
        if not self._full_text:
            super().setText("—")
            return
        avail = max(40, self.width() - 4)
        fm = QFontMetrics(self.font())
        mode = Qt.ElideMiddle if self._kind == "folder path" else Qt.ElideRight
        super().setText(fm.elidedText(self._full_text, mode, avail))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._full_text and not self.hasSelectedText():
            QApplication.clipboard().setText(self._full_text)
            self.clicked_copy.emit(self._kind, self._full_text)
        super().mouseReleaseEvent(event)


class _MediaDetailPanel(QFrame):
    """
    Collapsible Text-Only Grid inspector docked beneath the Media Tree:
      - Zero top action buttons (clean, uncluttered)
      - Shows File, Folder Path, Original, Range, Specs, and Codec/Color
      - Multi-select aware: always displays the last selected (active) item + a compact
        'N selected · total size' pill with ‹ / › steppers to inspect other selected items
    """

    status_message = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("media_detail_panel")
        self._selected_items: List[MediaItem] = []
        self._active_index: int = 0
        self._collapsed: bool = False
        self._build_ui()

    def _build_ui(self) -> None:
        self.setStyleSheet(
            "QFrame#media_detail_panel {"
            "  background-color: #1B1B1B;"
            "  border: 1px solid #2F2F2F;"
            "  border-radius: 6px;"
            "}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 7, 10, 8)
        root.setSpacing(6)

        # Header Bar: [▾] Breadcrumb + Version Badge  |  Single size OR Multi-select pill + ‹ 2/3 ›
        hdr = QHBoxLayout()
        hdr.setSpacing(8)

        self.collapse_btn = QPushButton("")
        self.collapse_btn.setIcon(get_chevron_icon("down", "#9B9A97", 11))
        self.collapse_btn.setIconSize(QSize(11, 11))
        self.collapse_btn.setFixedSize(20, 20)
        self.collapse_btn.setCursor(Qt.PointingHandCursor)
        self.collapse_btn.setToolTip("Collapse / expand media details")
        self.collapse_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #9B9A97; padding: 0; }"
            "QPushButton:hover { color: #E3E2E0; background-color: #2A2A2A; border-radius: 4px; }"
        )
        self.collapse_btn.clicked.connect(self._toggle_collapsed)
        hdr.addWidget(self.collapse_btn)

        self.breadcrumb_lbl = QLabel("Select a media item to inspect details")
        self.breadcrumb_lbl.setStyleSheet("font-weight: 600; color: #E3E2E0; background: transparent;")
        self.breadcrumb_lbl.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        hdr.addWidget(self.breadcrumb_lbl)

        self.ver_badge_lbl = QLabel("")
        self.ver_badge_lbl.setVisible(False)
        self.ver_badge_lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.ver_badge_lbl.setFixedHeight(20)
        hdr.addWidget(self.ver_badge_lbl)

        hdr.addStretch(1)

        self.size_lbl = QLabel("")
        self.size_lbl.setStyleSheet("color: #9B9A97; font-size: 11px; background: transparent;")
        hdr.addWidget(self.size_lbl)

        # Multi-select pill + ‹ i/n › steppers (only shown when >1 items selected)
        self.multi_container = QWidget(self)
        self.multi_container.setStyleSheet("background: transparent;")
        self.multi_container.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        mc_lay = QHBoxLayout(self.multi_container)
        mc_lay.setContentsMargins(0, 0, 0, 0)
        mc_lay.setSpacing(5)

        self.multi_pill_lbl = QLabel("")
        self.multi_pill_lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.multi_pill_lbl.setFixedHeight(20)
        self.multi_pill_lbl.setStyleSheet(
            "background-color: #1E2E42; color: #7CC4FA; border: 1px solid #2C4A6B;"
            "border-radius: 10px; padding: 0px 8px; font-size: 11px; font-weight: 600;"
        )
        mc_lay.addWidget(self.multi_pill_lbl)

        step_btn_css = (
            "QPushButton { background-color: #242424; color: #C8C7C4; border: 1px solid #353535;"
            "  border-radius: 3px; padding: 0px 5px; font-size: 12px; }"
            "QPushButton:hover { background-color: #333333; color: #FFFFFF; }"
        )
        self.prev_sel_btn = QPushButton("‹")
        self.prev_sel_btn.setFixedHeight(20)
        self.prev_sel_btn.setToolTip("Inspect previous selected item")
        self.prev_sel_btn.setStyleSheet(step_btn_css)
        self.prev_sel_btn.clicked.connect(lambda: self._step_active(-1))
        mc_lay.addWidget(self.prev_sel_btn)

        self.step_count_lbl = QLabel("1/1")
        self.step_count_lbl.setStyleSheet("color: #9B9A97; font-size: 11px; background: transparent;")
        mc_lay.addWidget(self.step_count_lbl)

        self.next_sel_btn = QPushButton("›")
        self.next_sel_btn.setFixedHeight(20)
        self.next_sel_btn.setToolTip("Inspect next selected item")
        self.next_sel_btn.setStyleSheet(step_btn_css)
        self.next_sel_btn.clicked.connect(lambda: self._step_active(1))
        mc_lay.addWidget(self.next_sel_btn)

        self.multi_container.setVisible(False)
        hdr.addWidget(self.multi_container)
        root.addLayout(hdr)

        # Hairline divider
        self.divider = QFrame(self)
        self.divider.setFixedHeight(1)
        self.divider.setStyleSheet("background-color: #2F2F2F; border: none;")
        root.addWidget(self.divider)

        # Body: Text-Only 2-Zone Grid (Left: File / Folder Path / Original; Right: Range / Specs / Codec & Color)
        self.body_widget = QWidget(self)
        self.body_widget.setStyleSheet("background: transparent;")
        body_lay = QHBoxLayout(self.body_widget)
        body_lay.setContentsMargins(0, 2, 0, 0)
        body_lay.setSpacing(18)

        key_css = "color: #9B9A97; font-size: 12px; background: transparent;"
        val_css = "color: #E3E2E0; font-size: 12px; background: transparent;"

        left_grid = QGridLayout()
        left_grid.setContentsMargins(0, 0, 0, 0)
        left_grid.setHorizontalSpacing(10)
        left_grid.setVerticalSpacing(4)
        left_grid.setColumnStretch(1, 1)

        lbl_file = QLabel("File")
        lbl_file.setStyleSheet(key_css)
        self.val_file = _ClickableCopyLabel("filename", "#E3E2E0", mono=True, parent=self)
        self.val_file.clicked_copy.connect(self._on_copied)

        lbl_path = QLabel("Folder Path")
        lbl_path.setStyleSheet(key_css)
        self.val_path = _ClickableCopyLabel("folder path", "#BDBCB8", mono=True, parent=self)
        self.val_path.clicked_copy.connect(self._on_copied)

        lbl_orig = QLabel("Original")
        lbl_orig.setStyleSheet(key_css)
        self.val_orig = _ClickableCopyLabel("original name", "#8A8985", mono=True, parent=self)
        self.val_orig.clicked_copy.connect(self._on_copied)

        left_grid.addWidget(lbl_file, 0, 0)
        left_grid.addWidget(self.val_file, 0, 1)
        left_grid.addWidget(lbl_path, 1, 0)
        left_grid.addWidget(self.val_path, 1, 1)
        left_grid.addWidget(lbl_orig, 2, 0)
        left_grid.addWidget(self.val_orig, 2, 1)

        right_grid = QGridLayout()
        right_grid.setContentsMargins(0, 0, 0, 0)
        right_grid.setHorizontalSpacing(10)
        right_grid.setVerticalSpacing(4)
        right_grid.setColumnStretch(1, 1)

        lbl_range = QLabel("Range")
        lbl_range.setStyleSheet(key_css)
        self.val_range = QLabel("—")
        self.val_range.setStyleSheet(val_css)

        lbl_specs = QLabel("Specs")
        lbl_specs.setStyleSheet(key_css)
        self.val_specs = QLabel("—")
        self.val_specs.setStyleSheet(val_css)

        lbl_codec = QLabel("Codec / Color")
        lbl_codec.setStyleSheet(key_css)
        self.val_codec = QLabel("—")
        self.val_codec.setStyleSheet("color: #C8C7C4; font-size: 12px; background: transparent;")
        self.val_codec.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        right_grid.addWidget(lbl_range, 0, 0)
        right_grid.addWidget(self.val_range, 0, 1)
        right_grid.addWidget(lbl_specs, 1, 0)
        right_grid.addWidget(self.val_specs, 1, 1)
        right_grid.addWidget(lbl_codec, 2, 0)
        right_grid.addWidget(self.val_codec, 2, 1)

        body_lay.addLayout(left_grid, 2)
        body_lay.addLayout(right_grid, 1)
        root.addWidget(self.body_widget)

        self.setMinimumHeight(38)
        self._render_empty()

    def _on_copied(self, kind: str, _value: str) -> None:
        self.status_message.emit(f"Copied {kind} to clipboard")

    def _toggle_collapsed(self) -> None:
        self._collapsed = not self._collapsed
        self.collapse_btn.setIcon(get_chevron_icon("right" if self._collapsed else "down", "#9B9A97", 11))
        self.divider.setVisible(not self._collapsed)
        self.body_widget.setVisible(not self._collapsed)
        if self._collapsed:
            self.setMaximumHeight(38)
        else:
            self.setMaximumHeight(220)

    def _step_active(self, delta: int) -> None:
        if len(self._selected_items) <= 1:
            return
        self._active_index = (self._active_index + delta) % len(self._selected_items)
        self._render_current()

    def set_selection(self, items: List[MediaItem], active_item: Optional[MediaItem] = None) -> None:
        self._selected_items = list(items or [])
        if not self._selected_items:
            self._active_index = 0
            self._render_empty()
            return
        if active_item is not None:
            ak = active_item.media_key
            idx = next((i for i, m in enumerate(self._selected_items) if m.media_key == ak), len(self._selected_items) - 1)
            self._active_index = idx
        else:
            self._active_index = len(self._selected_items) - 1
        self._render_current()

    def active_item(self) -> Optional[MediaItem]:
        if 0 <= self._active_index < len(self._selected_items):
            return self._selected_items[self._active_index]
        return None

    def _render_empty(self) -> None:
        self.breadcrumb_lbl.setText("Select a media item to inspect details")
        self.breadcrumb_lbl.setStyleSheet("font-weight: 500; color: #9B9A97; background: transparent;")
        self.ver_badge_lbl.setVisible(False)
        self.size_lbl.setText("")
        self.size_lbl.setVisible(True)
        self.multi_container.setVisible(False)
        self.val_file.set_full_text("")
        self.val_path.set_full_text("")
        self.val_orig.set_full_text("")
        self.val_range.setText("—")
        self.val_specs.setText("—")
        self.val_codec.setText("—")
        self.val_codec.setToolTip("")

    def _render_current(self) -> None:
        m = self.active_item()
        if m is None:
            self._render_empty()
            return

        # Breadcrumb
        parts = [p for p in (m.shot_id, m.category, m.identifier, m.version, m.variation) if p]
        self.breadcrumb_lbl.setText("  ›  ".join(parts))
        self.breadcrumb_lbl.setStyleSheet("font-weight: 600; color: #E3E2E0; background: transparent;")

        # Version / Client Version badge
        if m.client_version and m.client_version.lower() != m.version.lower():
            src_v = m.source_version or m.version
            self.ver_badge_lbl.setText(f"Client {m.client_version} ← {src_v}")
            self.ver_badge_lbl.setStyleSheet(
                "background-color: #1E2E42; color: #7CC4FA; border: 1px solid #2C4A6B;"
                f'border-radius: 4px; padding: 0px 6px; font-family: "{UI_MONO_FONT_FAMILY}"; font-size: 11px;'
            )
            self.ver_badge_lbl.setVisible(True)
        elif m.version:
            self.ver_badge_lbl.setText(m.version)
            self.ver_badge_lbl.setStyleSheet(
                "background-color: #222B24; color: #98C379; border: 1px solid #2E4032;"
                f'border-radius: 4px; padding: 0px 6px; font-family: "{UI_MONO_FONT_FAMILY}"; font-size: 11px;'
            )
            self.ver_badge_lbl.setVisible(True)
        else:
            self.ver_badge_lbl.setVisible(False)

        # Single vs Multi-select header badge
        count = len(self._selected_items)
        if count > 1:
            total_bytes = sum(int(x.file_size or 0) for x in self._selected_items)
            size_part = f" · {_format_file_size(total_bytes)}" if total_bytes > 0 else ""
            self.multi_pill_lbl.setText(f"{count} selected{size_part}")
            self.step_count_lbl.setText(f"{self._active_index + 1}/{count}")
            self.multi_container.setVisible(True)
            self.size_lbl.setVisible(False)
        else:
            self.multi_container.setVisible(False)
            self.size_lbl.setVisible(True)
            self.size_lbl.setText(_format_file_size(m.file_size))

        # Left zone values
        self.val_file.set_full_text(m.display_file or os.path.basename(m.first_file_path or ""))
        self.val_path.set_full_text(m.folder_path or m.version_dir or "")
        self.val_orig.set_full_text(m.original_name or "")

        # Right zone values
        self.val_range.setText(m.range_display or "—")

        spec_bits: List[str] = []
        if m.resolution:
            spec_bits.append(m.resolution)
        if m.fps and m.fps > 0:
            spec_bits.append(f"{m.fps:g} fps")
        if count > 1 and m.file_size > 0:
            spec_bits.append(_format_file_size(m.file_size))
        self.val_specs.setText(" · ".join(spec_bits) if spec_bits else "—")

        cc_bits: List[str] = []
        if m.codec:
            cc_bits.append(m.codec)
        elif m.ext:
            cc_bits.append(m.ext.lstrip(".").upper())
        if m.color_space:
            cc_bits.append(m.color_space)
        cc_str = " · ".join(cc_bits) if cc_bits else "—"
        self.val_codec.setText(cc_str)
        self.val_codec.setToolTip(cc_str if cc_str != "—" else "")


class MediaManagerPanel(QWidget):
    """
    Production-first Media Manager workspace for one or more selected shots:
      - Option B Refined collapsible Version -> Variations QTreeView
        (Preview | Shot | Category | Identifier | Version | Modified | Notes)
      - Custom-painted chevrons inside Identifier column (zero Windows white-bar artifact)
      - Inline-editable Notes column persisted directly to Dropbox-safe media.meta.json
      - Collapsible bottom Text-Only Grid Media Detail Panel (last-selected + multi-select pill)
      - Drag-and-drop OS files/folders directly onto the panel to trigger batch ingest
    """

    ingest_requested = Signal(str)
    qt_export_from_media_requested = Signal(str, list)
    status_message = Signal(str)
    generate_media_thumbnails_requested = Signal(list)
    set_as_shot_thumbnail_requested = Signal(object)
    media_metadata_changed = Signal()
    files_dropped = Signal(list, str)  # (paths, fallback_shot_id)

    # Column indices
    COL_PREVIEW = MediaTreeModel.COL_PREVIEW
    COL_SHOT = MediaTreeModel.COL_SHOT
    COL_IDENTIFIER = MediaTreeModel.COL_IDENTIFIER
    COL_VERSION = MediaTreeModel.COL_VERSION
    COL_CATEGORY = MediaTreeModel.COL_CATEGORY
    COL_MODIFIED = MediaTreeModel.COL_MODIFIED
    COL_NOTES = MediaTreeModel.COL_NOTES

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._project: Optional[Project] = None
        self._repo: Optional[ProjectRepository] = None
        self._tool_registry: Optional[ToolRegistry] = None
        self._current_shots: List[Shot] = []
        self._current_shot: Optional[Shot] = None
        self._all_scanned_media: List[MediaItem] = []
        self._last_selected_key: str = ""

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(100)
        self._search_timer.timeout.connect(self._apply_media_filter)

        self._build_ui()
        self._drop_overlay = DropOverlayWidget(self)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 0, 0, 0)
        layout.setSpacing(6)

        # Row 1: Media Filter Bar (Search | Category | Type | Color | Latest Only)
        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)

        self.media_search_edit = QLineEdit()
        self.media_search_edit.setPlaceholderText("Filter media, variations, notes, files...")
        self.media_search_edit.setClearButtonEnabled(True)
        self.media_search_edit.textChanged.connect(lambda _: self._search_timer.start())
        filter_row.addWidget(self.media_search_edit, 2)

        self.media_cat_combo = QComboBox()
        self.media_cat_combo.addItem("All Categories", "all")
        self.media_cat_combo.addItem("Media", "media")
        self.media_cat_combo.addItem("Assets", "assets")
        self.media_cat_combo.currentIndexChanged.connect(self._apply_media_filter)
        filter_row.addWidget(self.media_cat_combo)

        self.media_id_combo = QComboBox()
        self.media_id_combo.addItem("All Types", "all")
        self.media_id_combo.currentIndexChanged.connect(self._apply_media_filter)
        filter_row.addWidget(self.media_id_combo)

        self.media_color_combo = QComboBox()
        self.media_color_combo.addItem("All Colors", "all")
        self.media_color_combo.addItem("No Color", "none")
        for cname, chex in PROPERTY_COLOR_PALETTE:
            self.media_color_combo.addItem(make_color_dot_icon(chex, 9), cname, chex)
        self.media_color_combo.currentIndexChanged.connect(self._apply_media_filter)
        filter_row.addWidget(self.media_color_combo)

        self.latest_only_chk = QCheckBox("Latest Only")
        self.latest_only_chk.setToolTip("Show only the latest version (and its nested variations) per shot & identifier")
        self.latest_only_chk.toggled.connect(self._apply_media_filter)
        filter_row.addWidget(self.latest_only_chk)

        layout.addLayout(filter_row)

        # Vertical Splitter: Media Tree (top) + Collapsible Text-Only Media Detail Panel (bottom)
        self.splitter = QSplitter(Qt.Vertical, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(6)

        # Collapsible Version -> Variations TreeView (attribute kept as `media_table` for compatibility)
        self._model = MediaTreeModel(self)
        self._model.note_edited.connect(self._on_inline_note_edited)
        self._proxy = MediaFilterProxyModel(self)
        self._proxy.setSourceModel(self._model)

        self.media_table = _MediaTreeView(self)
        self.media_table.setObjectName("media_tree")
        self.media_table.setModel(self._proxy)
        self.media_table.set_drag_callback(self._start_media_drag)
        self._delegate = _MediaItemDelegate(self.media_table)
        self.media_table.setItemDelegate(self._delegate)

        self.media_table.setAcceptDrops(False)  # Bubble OS file drops to MediaManagerPanel
        self.media_table.setUniformRowHeights(False)
        self.media_table.setRootIsDecorated(True)
        self.media_table.setItemsExpandable(True)
        self.media_table.setAllColumnsShowFocus(False)
        self.media_table.setIndentation(20)
        self.media_table.setTreePosition(self.COL_IDENTIFIER)
        self.media_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.media_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.media_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.media_table.customContextMenuRequested.connect(self._on_media_table_context_menu)
        self.media_table.setEditTriggers(
            QAbstractItemView.DoubleClicked
            | QAbstractItemView.SelectedClicked
            | QAbstractItemView.EditKeyPressed
        )
        self.media_table.setAlternatingRowColors(False)  # Delegate paints consistent parent/child shading
        self.media_table.setSortingEnabled(True)
        self.media_table.sortByColumn(-1, Qt.AscendingOrder)
        self.media_table.setWordWrap(False)
        self.media_table.setExpandsOnDoubleClick(False)

        m_hdr = self.media_table.header()
        m_hdr.setStretchLastSection(False)
        m_hdr.setSectionResizeMode(self.COL_PREVIEW, QHeaderView.Fixed)
        self.media_table.setColumnWidth(self.COL_PREVIEW, 100)
        m_hdr.setSectionResizeMode(self.COL_SHOT, QHeaderView.Interactive)
        self.media_table.setColumnWidth(self.COL_SHOT, 94)
        m_hdr.setSectionResizeMode(self.COL_IDENTIFIER, QHeaderView.Interactive)
        self.media_table.setColumnWidth(self.COL_IDENTIFIER, 195)
        m_hdr.setSectionResizeMode(self.COL_VERSION, QHeaderView.Interactive)
        self.media_table.setColumnWidth(self.COL_VERSION, 78)
        m_hdr.setSectionResizeMode(self.COL_CATEGORY, QHeaderView.Interactive)
        self.media_table.setColumnWidth(self.COL_CATEGORY, 72)
        m_hdr.setSectionResizeMode(self.COL_MODIFIED, QHeaderView.Interactive)
        self.media_table.setColumnWidth(self.COL_MODIFIED, 122)
        m_hdr.setSectionResizeMode(self.COL_NOTES, QHeaderView.Stretch)
        # Shot column is visible by default (even when only 1 shot is selected)
        self.media_table.setColumnHidden(self.COL_SHOT, False)

        self.media_table.doubleClicked.connect(self._on_row_double_clicked)
        sel_model = self.media_table.selectionModel()
        if sel_model is not None:
            sel_model.selectionChanged.connect(self._on_selection_changed)
            sel_model.currentChanged.connect(self._on_current_changed)

        self._copy_shortcut = QShortcut(QKeySequence.Copy, self.media_table)
        self._copy_shortcut.setContext(Qt.WidgetShortcut)
        self._copy_shortcut.activated.connect(self.copy_selected_media_to_clipboard)

        self.detail_panel = _MediaDetailPanel(self)
        self.detail_panel.status_message.connect(self.status_message.emit)
        self.detail_panel.setMaximumHeight(220)

        self.splitter.addWidget(self.media_table)
        self.splitter.addWidget(self.detail_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([420, 120])

        layout.addWidget(self.splitter, 1)

    def _on_row_double_clicked(self, proxy_index: QModelIndex) -> None:
        if not proxy_index.isValid():
            return
        # Let inline editing handle Notes column; double-clicking any other column plays in DJV
        if proxy_index.column() == self.COL_NOTES:
            return
        self.play_selected_in_djv()

    def _on_inline_note_edited(self, media_item: MediaItem, new_note: str) -> None:
        if not media_item:
            return
        target_dir = media_item.folder_path or media_item.version_dir
        if self._repo and target_dir and os.path.isdir(target_dir):
            self._repo.update_media_metadata(target_dir, notes=new_note)
        elif self._project:
            self._project.set_media_meta(media_item.media_key, notes=new_note)
        self._refresh_detail_panel()
        self.media_metadata_changed.emit()

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if current.isValid():
            src = self._proxy.mapToSource(current.sibling(current.row(), 0))
            m = self._model.item_for_index(src)
            if m is not None:
                self._last_selected_key = m.media_key
        self._refresh_detail_panel()
        self.media_table.viewport().update()

    def _on_selection_changed(self, selected, _deselected) -> None:
        # Track the last item added to selection when multi-selecting
        if selected is not None and not selected.isEmpty():
            idxs = selected.indexes()
            if idxs:
                last_idx = idxs[-1]
                src = self._proxy.mapToSource(last_idx.sibling(last_idx.row(), 0))
                m = self._model.item_for_index(src)
                if m is not None:
                    self._last_selected_key = m.media_key
        self._refresh_detail_panel()
        self.media_table.viewport().update()

    def _refresh_detail_panel(self) -> None:
        selected = self.selected_media_items()
        if not selected:
            self.detail_panel.set_selection([], None)
            return
        active: Optional[MediaItem] = None
        if self._last_selected_key:
            active = next((m for m in selected if m.media_key == self._last_selected_key), None)
        if active is None:
            cur = self.media_table.currentIndex()
            if cur.isValid():
                cur_m = self._model.item_for_index(self._proxy.mapToSource(cur.sibling(cur.row(), 0)))
                if cur_m is not None and any(x.media_key == cur_m.media_key for x in selected):
                    active = cur_m
        if active is None:
            active = selected[-1]
        self.detail_panel.set_selection(selected, active)

    def _assign_context(
        self,
        project: Optional[Project],
        repo: Optional[ProjectRepository],
        tool_registry: ToolRegistry,
        shots: Union[Optional[Shot], List[Shot]],
    ) -> None:
        self._project = project
        self._repo = repo
        self._tool_registry = tool_registry

        if isinstance(shots, list):
            self._current_shots = [s for s in shots if s is not None]
        elif shots is not None:
            self._current_shots = [shots]
        else:
            self._current_shots = []
        self._current_shot = self._current_shots[0] if self._current_shots else None

    def set_loading_state(
        self,
        project: Optional[Project],
        repo: Optional[ProjectRepository],
        tool_registry: ToolRegistry,
        shots: Union[Optional[Shot], List[Shot]],
    ) -> None:
        """Updates context immediately while an async background media scan runs."""
        self._assign_context(project, repo, tool_registry, shots)
        if not self._current_shots:
            self.apply_scanned_media([])

    def set_context(
        self,
        project: Optional[Project],
        repo: Optional[ProjectRepository],
        tool_registry: ToolRegistry,
        shots: Union[Optional[Shot], List[Shot]],
    ):
        """Synchronous context update + scan (retained for backwards compatibility)."""
        self._assign_context(project, repo, tool_registry, shots)
        self.refresh_media()

    def apply_scanned_media(self, media_items: List[MediaItem]) -> None:
        """Applies scanned MediaItem results from either sync or async scan."""
        self._all_scanned_media = list(media_items or [])

        prev_id = self.media_id_combo.currentData() or "all"
        distinct_ids = sorted({m.identifier for m in self._all_scanned_media if m.identifier}, key=str.lower)
        self.media_id_combo.blockSignals(True)
        self.media_id_combo.clear()
        self.media_id_combo.addItem("All Types", "all")
        for ident in distinct_ids:
            self.media_id_combo.addItem(ident, ident)
        idx = self.media_id_combo.findData(prev_id)
        self.media_id_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.media_id_combo.blockSignals(False)

        self._model.set_items(self._all_scanned_media)
        self._apply_media_filter(select_first=True)

    def update_module_visibility(self, tool_registry: ToolRegistry):
        self._tool_registry = tool_registry

    def refresh_media(self):
        """Rescans disk for the currently selected shot(s) and reapplies active filters."""
        scanned: List[MediaItem] = []
        if self._current_shots and self._project and self._repo:
            shot_ids = [s.shot_id for s in self._current_shots if s.shot_id]
            scanned = self._repo.scan_shots_media(self._project, shot_ids)
        self.apply_scanned_media(scanned)

    def _count_proxy_items(self) -> Tuple[int, int]:
        """Returns (shown_parent_versions, shown_total_items_including_variations)."""
        parents = self._proxy.rowCount()
        total = parents
        for pr in range(parents):
            p_idx = self._proxy.index(pr, 0)
            total += self._proxy.rowCount(p_idx)
        return parents, total

    def _apply_media_filter(self, *_args, select_first: bool = False):
        """Filters MediaTreeModel recursively via QSortFilterProxyModel without rebuilding nodes."""
        cat_filter = self.media_cat_combo.currentData() or "all"
        id_filter = self.media_id_combo.currentData() or "all"
        color_filter = self.media_color_combo.currentData() or "all"
        search_text = self.media_search_edit.text().strip()
        latest_only = self.latest_only_chk.isChecked()

        self._proxy.set_filters(cat_filter, id_filter, color_filter, search_text, latest_only)

        # Auto-expand parents that have matching child variations when search or color filter is active
        if search_text or color_filter != "all":
            for pr in range(self._proxy.rowCount()):
                p_idx = self._proxy.index(pr, 0)
                if self._proxy.rowCount(p_idx) > 0:
                    self.media_table.expand(p_idx)

        if select_first and self._proxy.rowCount() > 0:
            first_idx = self._proxy.index(0, 0)
            self.media_table.setCurrentIndex(first_idx)
        self._refresh_detail_panel()

    def all_scanned_media(self) -> List[MediaItem]:
        return list(self._all_scanned_media)

    def current_media_list(self) -> List[MediaItem]:
        out: List[MediaItem] = []
        for pr in range(self._proxy.rowCount()):
            p_idx = self._proxy.index(pr, 0)
            pm = self._model.item_for_index(self._proxy.mapToSource(p_idx))
            if pm is not None:
                out.append(pm)
            for cr in range(self._proxy.rowCount(p_idx)):
                c_idx = self._proxy.index(cr, 0, p_idx)
                cm = self._model.item_for_index(self._proxy.mapToSource(c_idx))
                if cm is not None:
                    out.append(cm)
        return out

    def visible_media_items(self) -> List[MediaItem]:
        """Returns media items (parents + expanded children) currently visible in the viewport."""
        if self._proxy.rowCount() <= 0:
            return []
        vp = self.media_table.viewport()
        h = max(1, vp.height())
        result: List[MediaItem] = []
        seen: Set[str] = set()
        idx = self.media_table.indexAt(vp.rect().topLeft())
        if not idx.isValid():
            idx = self._proxy.index(0, 0)
        steps = 0
        while idx.isValid() and steps < 80:
            rect = self.media_table.visualRect(idx)
            if rect.top() > h:
                break
            m = self._model.item_for_index(self._proxy.mapToSource(idx))
            if m is not None and m.media_key not in seen:
                seen.add(m.media_key)
                result.append(m)
            idx = self.media_table.indexBelow(idx)
            steps += 1
        return result

    def update_media_thumbnail(self, version_dir: str, thumb_path: str) -> None:
        """O(1) in-place Preview icon update without rebuilding the tree."""
        self._model.notify_thumbnail_updated(version_dir, thumb_path)

    def selected_media_items(self) -> List[MediaItem]:
        sel_model = self.media_table.selectionModel()
        if sel_model is None:
            return []
        proxy_indices = sel_model.selectedRows(0)
        if not proxy_indices:
            cur = self.media_table.currentIndex()
            if cur.isValid():
                proxy_indices = [cur.sibling(cur.row(), 0)]
        items: List[MediaItem] = []
        seen: Set[str] = set()
        for p_idx in proxy_indices:
            src = self._proxy.mapToSource(p_idx)
            m = self._model.item_for_index(src)
            if m is not None and m.media_key not in seen:
                seen.add(m.media_key)
                items.append(m)
        return items

    def selected_media_dicts(self) -> List[MediaItem]:
        """Backwards-compatible alias returning selected MediaItem objects (dict-compatible)."""
        return self.selected_media_items()

    def _get_primary_media_item(self) -> Optional[MediaItem]:
        items = self.selected_media_items()
        if not items:
            return None
        if self._last_selected_key:
            match = next((m for m in items if m.media_key == self._last_selected_key), None)
            if match is not None:
                return match
        return items[-1]

    def play_selected_in_djv(self):
        selected = self.selected_media_items()
        if not selected:
            QMessageBox.information(self, "Select Media", "Please select one or more clips to play in DJV.")
            return

        paths = [m.first_file_path for m in selected if m.is_playable and m.first_file_path]
        if not paths:
            QMessageBox.information(self, "Select Media", "Selected item(s) have no playable media.")
            return

        djv = self._tool_registry.djv if self._tool_registry else None
        if not djv:
            open_path_in_os(paths[0])
            return

        if self._project:
            primary_shot = self._project.get_shot(getattr(selected[0], "shot_id", ""))
            fps = self._project.effective_shot_fps(primary_shot)
        else:
            fps = 24.0
        ocio_cfg = self._project.effective_ocio_config if self._project else None
        ok, msg = djv.play_media_list(paths, speed=fps, ocio_config=ocio_cfg)
        if not ok:
            QMessageBox.warning(self, "DJV Playback Error", msg)
        else:
            self.status_message.emit(msg)

    def _on_open_selected_media_folder(self):
        m = self._get_primary_media_item()
        if not m:
            return
        folder = m.folder_path or m.version_dir
        if folder and os.path.isdir(folder):
            open_path_in_os(folder)

    def copy_selected_media_to_clipboard(
        self,
        media_items: Optional[List[MediaItem]] = None,
        copy_folders: bool = False,
    ) -> None:
        items = list(media_items) if media_items is not None else self.selected_media_items()
        if not items:
            return
        paths = collect_media_clipboard_paths(items, copy_folders=copy_folders)
        ok, err_msg = copy_paths_to_clipboard(paths)
        if not ok:
            self.status_message.emit(err_msg)
            return

        if copy_folders:
            if len(paths) == 1 and len(items) == 1:
                lbl = f"{items[0].identifier}/{items[0].variation}" if items[0].variation else items[0].identifier
                msg = f"Copied folder to clipboard ({items[0].shot_id} {lbl} {items[0].version})"
            else:
                msg = f"Copied {len(paths)} folder{'s' if len(paths) != 1 else ''} to clipboard"
        else:
            if len(items) == 1 and len(paths) == 1:
                msg = f"Copied media file to clipboard ({os.path.basename(paths[0])})"
            elif len(items) == 1:
                msg = (
                    f"Copied {len(paths)} sequence frames to clipboard "
                    f"({items[0].identifier} {items[0].version})"
                )
            else:
                msg = (
                    f"Copied {len(paths)} media file{'s' if len(paths) != 1 else ''} "
                    f"from {len(items)} items to clipboard"
                )
        self.status_message.emit(msg)

    def _on_open_exports_folder(self, shot_id: str = ""):
        if not self._project:
            return
        sid = shot_id or (self._current_shot.shot_id if self._current_shot else "")
        if not sid:
            return
        exp_dir = os.path.join(self._project.exports_dir, sid)
        if os.path.isdir(exp_dir):
            open_path_in_os(exp_dir)
        elif self._project.exports_dir and os.path.isdir(self._project.exports_dir):
            open_path_in_os(self._project.exports_dir)
            self.status_message.emit(
                f"No export folder for {sid} yet — opened {self._project.exports_dir}"
            )
        else:
            self.status_message.emit(f"Export folder does not exist yet: {exp_dir}")

    def _on_batch_set_color(self, color_hex: str):
        if not self._project:
            return
        selected = self.selected_media_items()
        if not selected:
            return
        selected_keys: Set[str] = set()
        for m in selected:
            m.color = color_hex
            target_dir = m.folder_path or m.version_dir
            if self._repo and target_dir and os.path.isdir(target_dir):
                self._repo.update_media_metadata(target_dir, color=color_hex)
            else:
                self._project.set_media_meta(m.media_key, color=color_hex)
            selected_keys.add(m.media_key)

        self._model.notify_keys_updated(selected_keys, cols=[self.COL_IDENTIFIER])
        if (self.media_color_combo.currentData() or "all") != "all":
            self._proxy.invalidateFilter()
            self._apply_media_filter()

        self._refresh_detail_panel()
        self.media_metadata_changed.emit()

    def _on_edit_media_note(self):
        """Triggers inline editing on the active item's Notes cell."""
        m = self._get_primary_media_item()
        if not m:
            return
        src_idx = self._model.index_for_key(m.media_key, self.COL_NOTES)
        if not src_idx.isValid():
            return
        proxy_idx = self._proxy.mapFromSource(src_idx)
        if proxy_idx.isValid():
            self.media_table.setCurrentIndex(proxy_idx)
            self.media_table.edit(proxy_idx)

    def _emit_qt_export(self, mode: str, media_items: Optional[List[MediaItem]] = None):
        items = media_items if media_items is not None else self.selected_media_items()
        playable = [m for m in items if m.is_playable]
        self.qt_export_from_media_requested.emit(mode, playable)

    def _on_media_table_context_menu(self, pos):
        clicked_idx = self.media_table.indexAt(pos)
        selected_media = self.selected_media_items() if clicked_idx.isValid() else []
        if not selected_media and not self._current_shot:
            return

        menu = QMenu(self)
        menu.setStyleSheet(get_active_stylesheet())

        if selected_media:
            count = len(selected_media)
            first_m = selected_media[0]
            first_lbl = f"{first_m.identifier}/{first_m.variation}" if first_m.variation else first_m.identifier
            label_suffix = f" ({count} selected)" if count > 1 else f" ({first_lbl} {first_m.version})"

            playable_sel = [m for m in selected_media if m.is_playable]
            if playable_sel:
                p_count = len(playable_sel)
                p0 = playable_sel[0]
                p0_lbl = f"{p0.identifier}/{p0.variation}" if p0.variation else p0.identifier
                p_suffix = f" ({p_count} selected)" if p_count > 1 else f" ({p0_lbl} {p0.version})"
                has_djv = bool(self._tool_registry and self._tool_registry.is_enabled("djv_player"))
                play_lbl = (
                    f"Play Media in DJV ({p_count} clips)" if p_count > 1 else "Play Media in DJV"
                ) if has_djv else (
                    f"Play Media ({p_count} clips)" if p_count > 1 else "Play Media"
                )
                act_play = menu.addAction(play_lbl)
                act_play.triggered.connect(self.play_selected_in_djv)

                if self._tool_registry and self._tool_registry.is_enabled("slate_delivery"):
                    act_conv = menu.addAction(f"Convert Media{p_suffix}...")
                    act_conv.triggered.connect(
                        lambda _=False, items=list(playable_sel): self._emit_qt_export("qt_review", items)
                    )
                menu.addSeparator()

            copy_lbl = f"Copy Media ({count} selected)" if count > 1 else "Copy Media"
            act_copy = menu.addAction(copy_lbl)
            act_copy.setShortcut(QKeySequence.Copy)
            act_copy.triggered.connect(
                lambda _=False, items=list(selected_media): self.copy_selected_media_to_clipboard(
                    items, copy_folders=False
                )
            )
            copy_dir_lbl = f"Copy Folders ({count})" if count > 1 else "Copy Folder"
            act_copy_dir = menu.addAction(copy_dir_lbl)
            act_copy_dir.triggered.connect(
                lambda _=False, items=list(selected_media): self.copy_selected_media_to_clipboard(
                    items, copy_folders=True
                )
            )
            menu.addSeparator()

            color_menu = menu.addMenu(f"Set Color{label_suffix}")
            color_menu.setStyleSheet(get_active_stylesheet())
            for cname, chex in PROPERTY_COLOR_PALETTE:
                act_col = color_menu.addAction(make_color_dot_icon(chex, 10), cname)
                act_col.triggered.connect(lambda _=False, hx=chex: self._on_batch_set_color(hx))
            color_menu.addSeparator()
            act_clear_col = color_menu.addAction("Clear Color")
            act_clear_col.triggered.connect(lambda: self._on_batch_set_color(""))

            if count == 1:
                act_note = menu.addAction("Edit Note")
                act_note.triggered.connect(self._on_edit_media_note)

            if playable_sel:
                if len(playable_sel) == 1:
                    act_set_shot = menu.addAction(
                        f"Set as Shot Thumbnail ({playable_sel[0].shot_id})"
                        if len(self._current_shots) > 1
                        else "Set as Shot Thumbnail"
                    )
                    act_set_shot.triggered.connect(
                        lambda _=False, item=playable_sel[0]: self.set_as_shot_thumbnail_requested.emit(item)
                    )
                gen_lbl = (
                    f"Generate / Refresh Thumbnails ({len(playable_sel)})"
                    if len(playable_sel) > 1
                    else "Generate / Refresh Thumbnail"
                )
                act_gen = menu.addAction(gen_lbl)
                act_gen.triggered.connect(
                    lambda _=False, items=list(playable_sel): self.generate_media_thumbnails_requested.emit(items)
                )

            act_dir = menu.addAction("Open Folder")
            act_dir.triggered.connect(self._on_open_selected_media_folder)
            menu.addSeparator()

        target_shot_id = (
            selected_media[0].shot_id
            if selected_media and selected_media[0].shot_id
            else (self._current_shot.shot_id if self._current_shot else "")
        )
        if target_shot_id:
            if self._tool_registry and self._tool_registry.is_enabled("media_ingester"):
                act_ing = menu.addAction(f"Ingest Media to Shot ({target_shot_id})...")
                act_ing.triggered.connect(lambda _=False, sid=target_shot_id: self.ingest_requested.emit(sid))

            exp_name = (
                os.path.basename(self._project.exports_dir)
                if (self._project and self._project.exports_dir)
                else "_export"
            )
            act_exp = menu.addAction(f"Open Shot Exports ({target_shot_id} / {exp_name})")
            act_exp.triggered.connect(lambda _=False, sid=target_shot_id: self._on_open_exports_folder(sid))

        menu.exec_(self.media_table.viewport().mapToGlobal(pos))

    def build_drag_mime_data(self, media_items: Optional[List[MediaItem]] = None) -> Tuple[Optional[QMimeData], List[str]]:
        """Build OS-compatible file-URL QMimeData (Copy-only) for dragging media to Frame.io, Explorer, or DCCs."""
        items = list(media_items) if media_items is not None else self.selected_media_items()
        if not items:
            return None, []
        raw_paths = collect_media_clipboard_paths(items, copy_folders=False)
        existing = [p for p in raw_paths if p and os.path.exists(p)]
        if not existing:
            return None, []
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in existing])
        if sys.platform == "win32":
            # DROPEFFECT_COPY = 1 so Windows Explorer never moves/deletes pipeline masters
            mime.setData(
                'application/x-qt-windows-mime;value="Preferred DropEffect"',
                QByteArray(struct.pack("<I", 1)),
            )
        return mime, existing

    def _build_drag_pixmap(self, items: List[MediaItem], file_count: int) -> QPixmap:
        first = items[0]
        thumb = render_thumbnail_pixmap(
            first.thumb_path,
            80,
            45,
            placeholder_text="3D" if not first.is_playable else "—",
            radius=4.0,
        )
        badge_count = len(items) if len(items) > 1 else (file_count if file_count > 1 else 0)
        if badge_count <= 0:
            return thumb
        canvas = QPixmap(92, 54)
        canvas.fill(Qt.transparent)
        p = QPainter(canvas)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.drawPixmap(0, 8, thumb)
        badge_txt = f"{badge_count}" if len(items) > 1 else f"{badge_count}f"
        font = QFont(UI_FONT_FAMILY, 8, QFont.Bold)
        p.setFont(font)
        fm = QFontMetrics(font)
        bw = max(20, fm.horizontalAdvance(badge_txt) + 10)
        br = QRectF(92 - bw - 1, 1, bw, 18)
        p.setPen(QPen(QColor("#2F2F2F"), 1))
        p.setBrush(QColor("#2383E2"))
        p.drawRoundedRect(br, 9.0, 9.0)
        p.setPen(QColor("#FFFFFF"))
        p.drawText(br, Qt.AlignCenter, badge_txt)
        p.end()
        return canvas

    def _start_media_drag(self) -> None:
        items = self.selected_media_items()
        mime, paths = self.build_drag_mime_data(items)
        if mime is None or not paths:
            return
        drag = QDrag(self.media_table)
        drag.setMimeData(mime)
        pix = self._build_drag_pixmap(items, len(paths))
        if not pix.isNull():
            drag.setPixmap(pix)
            drag.setHotSpot(QPoint(pix.width() // 2, pix.height() // 2))
        drag.exec(Qt.CopyAction)

    def _drop_fallback_shot_id(self) -> str:
        if len(self._current_shots) == 1 and self._current_shot:
            return self._current_shot.shot_id
        return ""

    def dragEnterEvent(self, event) -> None:
        # Ignore internal drags originating inside the app (e.g. dragging media out to Frame.io / Explorer)
        if event.source() is not None:
            event.ignore()
            return
        if has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
            fb = self._drop_fallback_shot_id()
            subtitle = (
                f"Auto-detect Sequence & Shot (fallback target: {fb})"
                if fb
                else "Auto-detect Sequence, Shot, Identifier, Variation & Version"
            )
            self._drop_overlay.show_overlay("Drop Media to Ingest", subtitle)
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if has_local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._drop_overlay.hide_overlay()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        self._drop_overlay.hide_overlay()
        paths = extract_local_drop_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.files_dropped.emit(paths, self._drop_fallback_shot_id())
        else:
            event.ignore()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._drop_overlay.isVisible():
            self._drop_overlay.setGeometry(self.rect())
