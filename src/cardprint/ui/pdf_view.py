"""Interactive PDF Editor Mode workspace (Mode 2) wired to T-10 engine and T-19 worker."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import hypot
from pathlib import Path

from PIL import Image
from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPen,
    QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QColorDialog,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGraphicsItem,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..export import fingerprint_file
from ..fonts import FONT_FAMILIES, FONT_SPECS, get_font_bytes
from ..geometry import (
    FONT_SIZE_MAX_PT,
    FONT_SIZE_MIN_PT,
    ViewTransform,
)
from ..model import DEFAULT_HISTORY_MAX_ENTRIES
from ..pdf_editor import (
    PdfDocumentSession,
    PdfPageCoordinateAdapter,
    PdfPageState,
    PdfSessionSnapshot,
    PdfSource,
    PdfTextOverlay,
    _next_page_id,
    _next_session_generation,
    _next_source_id,
    check_text_overlay_fit,
    create_upright_text_overlay,
    export_edited_pdf,
    validate_overlay_for_page,
)
from ..pdf_worker import (
    DEFAULT_THUMBNAIL_BATCH_SIZE,
    InspectPdfDetailedRequest,
    PdfDetailedInfo,
    PdfWorkerClient,
    RenderEditorPageRequest,
    ThumbnailBatchRequest,
    ThumbnailBatchResult,
)
from .editor import pixmap
from .icons import render_svg_icon
from .theme import ThemePalette, get_palette, set_widget_property
from .window import PdfWorkspaceBase

PAGE_ID_ROLE = Qt.ItemDataRole.UserRole + 10
_QT_FONT_FAMILIES: dict[str, str] = {}
_TEXT_ALIGN_FLAGS: dict[str, Qt.AlignmentFlag] = {
    "left": Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
    "center": Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
    "right": Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop,
}


def _ensure_qt_fonts_loaded() -> dict[str, str]:
    if not _QT_FONT_FAMILIES:
        for family in FONT_FAMILIES:
            fid = QFontDatabase.addApplicationFontFromData(get_font_bytes(family))
            names = QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else []
            _QT_FONT_FAMILIES[family] = names[0] if names else "Sans Serif"
    return _QT_FONT_FAMILIES


def _qfont_for_overlay(family: str, size_pt: float) -> QFont:
    families = _ensure_qt_fonts_loaded()
    font = QFont(families.get(family, "Sans Serif"))
    font.setPointSizeF(float(size_pt))
    if family == "sans-bold":
        font.setBold(True)
    return font


@dataclass(frozen=True)
class _PdfUndoEntry:
    pages: tuple[PdfPageState, ...]
    label: str = ""


class PdfUndoStack:
    """Bounded parametric Undo/Redo stack owned independently by PDF Editor mode."""

    def __init__(self, *, max_entries: int = DEFAULT_HISTORY_MAX_ENTRIES):
        self.max_entries = max(1, int(max_entries))
        self._entries: list[_PdfUndoEntry] = [_PdfUndoEntry(())]
        self._cursor = 0

    def reset(self, pages: tuple[PdfPageState, ...]) -> None:
        self._entries = [_PdfUndoEntry(tuple(pages))]
        self._cursor = 0

    @property
    def current(self) -> tuple[PdfPageState, ...]:
        return self._entries[self._cursor].pages

    @property
    def can_undo(self) -> bool:
        return self._cursor > 0

    @property
    def can_redo(self) -> bool:
        return self._cursor < len(self._entries) - 1

    @property
    def undo_depth(self) -> int:
        return self._cursor

    @property
    def redo_depth(self) -> int:
        return len(self._entries) - 1 - self._cursor

    @property
    def undo_label(self) -> str | None:
        return self._entries[self._cursor].label if self.can_undo else None

    @property
    def redo_label(self) -> str | None:
        return self._entries[self._cursor + 1].label if self.can_redo else None

    def push(self, pages: tuple[PdfPageState, ...], label: str = "") -> bool:
        snap = tuple(pages)
        if snap == self.current:
            return False
        del self._entries[self._cursor + 1 :]
        self._entries.append(_PdfUndoEntry(snap, label))
        self._cursor = len(self._entries) - 1
        while self._cursor > self.max_entries:
            self._entries.pop(0)
            self._cursor -= 1
        return True

    def undo(self) -> tuple[tuple[PdfPageState, ...], str] | None:
        if not self.can_undo:
            return None
        label = self._entries[self._cursor].label
        self._cursor -= 1
        return self.current, label

    def redo(self) -> tuple[tuple[PdfPageState, ...], str] | None:
        if not self.can_redo:
            return None
        self._cursor += 1
        return self.current, self._entries[self._cursor].label


def _page_pixmap_transform(
    scale: float,
    unrot_w: float,
    unrot_h: float,
    effective_rotation: int,
) -> QTransform:
    """Map rotated rendered pixmap pixels back into unrotated CropBox-relative scene points."""
    inv = 1.0 / float(scale)
    rot = effective_rotation % 360
    if rot == 0:
        return QTransform(inv, 0.0, 0.0, inv, 0.0, 0.0)
    if rot == 90:
        return QTransform(0.0, -inv, inv, 0.0, 0.0, unrot_h)
    if rot == 180:
        return QTransform(-inv, 0.0, 0.0, -inv, unrot_w, unrot_h)
    return QTransform(0.0, inv, -inv, 0.0, unrot_w, 0.0)


def _visual_handle_scene_point(
    overlay: PdfTextOverlay, adapter: PdfPageCoordinateAdapter
) -> QPointF:
    disp = adapter.unrotated_to_display_rect(
        (
            overlay.x_pt,
            overlay.y_pt,
            overlay.x_pt + overlay.width_pt,
            overlay.y_pt + overlay.height_pt,
        )
    )
    pt = adapter.display_to_unrotated_point((disp[2], disp[3]))
    return QPointF(pt[0], pt[1])


class PdfOverlayItem(QGraphicsItem):
    """Scene item rendering a ``PdfTextOverlay`` cleanly at ``1 scene unit = 1 unrotated pt``."""

    def __init__(
        self,
        overlay: PdfTextOverlay,
        *,
        selected: bool,
        invalid: bool,
        accent_color: QColor,
        adapter: PdfPageCoordinateAdapter,
    ):
        super().__init__()
        self.overlay = overlay
        self.selected = selected
        self.invalid = invalid
        self.accent_color = accent_color
        self.adapter = adapter
        self.setPos(overlay.x_pt, overlay.y_pt)
        self.setZValue(30 if selected else 20)

    def boundingRect(self) -> QRectF:
        return QRectF(-6.0, -6.0, self.overlay.width_pt + 12.0, self.overlay.height_pt + 12.0)

    def paint(self, painter: QPainter, option, widget=None):
        ov = self.overlay
        w, h = ov.width_pt, ov.height_pt

        painter.save()
        painter.setOpacity(ov.opacity)
        painter.setPen(QColor(ov.color_hex))
        painter.setFont(_qfont_for_overlay(ov.font_family, ov.font_size_pt))
        flags = _TEXT_ALIGN_FLAGS[ov.align] | Qt.TextFlag.TextWordWrap
        rot = ov.rotation_deg % 360
        if rot == 0:
            painter.drawText(QRectF(0.0, 0.0, w, h), flags, ov.text)
        elif rot == 90:
            painter.translate(0.0, h)
            painter.rotate(-90.0)
            painter.drawText(QRectF(0.0, 0.0, h, w), flags, ov.text)
        elif rot == 180:
            painter.translate(w, h)
            painter.rotate(180.0)
            painter.drawText(QRectF(0.0, 0.0, w, h), flags, ov.text)
        else:
            painter.translate(w, 0.0)
            painter.rotate(90.0)
            painter.drawText(QRectF(0.0, 0.0, h, w), flags, ov.text)
        painter.restore()

        box = QRectF(0.0, 0.0, w, h)
        if self.invalid:
            pen = QPen(QColor("#dc2626"), 1.5, Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(box)
        elif self.selected:
            pen = QPen(self.accent_color, 1.5, Qt.PenStyle.SolidLine)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(box)
        else:
            pen = QPen(QColor(100, 116, 139, 90), 1.0, Qt.PenStyle.DotLine)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(box)

        if self.selected:
            handle_scene = _visual_handle_scene_point(ov, self.adapter)
            hx = handle_scene.x() - ov.x_pt
            hy = handle_scene.y() - ov.y_pt
            painter.save()
            painter.setBrush(QColor("#ffffff"))
            h_pen = QPen(QColor("#dc2626") if self.invalid else self.accent_color, 1.5)
            h_pen.setCosmetic(True)
            painter.setPen(h_pen)
            painter.drawRect(QRectF(hx - 4.0, hy - 4.0, 8.0, 8.0))
            painter.restore()


class PdfPageCanvas(QGraphicsView):
    """Interactive PDF page canvas in unrotated PDF points with separate rotation transform."""

    textPlaceRequested = Signal(float, float)
    overlaySelected = Signal(object)
    overlayEditRequested = Signal(str)
    overlayMovedOrResized = Signal(str, object, str)
    overlayDeleteRequested = Signal(str)
    toolCancelled = Signal()
    draftChanged = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setMinimumSize(280, 240)
        self._canvas_bg = QColor("#dbe1e8")
        self._accent_color = QColor("#1d4ed8")
        self.setBackgroundBrush(self._canvas_bg)

        self._adapter: PdfPageCoordinateAdapter | None = None
        self._render_scale: float = 1.5
        self._zoom: float = 1.0
        self.auto_fit: bool = True
        self._tool_mode: str = "select"
        self._overlays: list[PdfTextOverlay] = []
        self._invalid_ids: set[str] = set()
        self.selected_overlay_id: str | None = None

        self._paper_item = None
        self._pixmap_item: QGraphicsPixmapItem | None = None
        self.overlay_items: dict[str, PdfOverlayItem] = {}

        self._drag_kind: str | None = None
        self._drag_id: str | None = None
        self._drag_start_scene: QPointF | None = None
        self._drag_origin: PdfTextOverlay | None = None
        self._drag_current: PdfTextOverlay | None = None

    @property
    def is_dragging(self) -> bool:
        return self._drag_id is not None

    @property
    def zoom_factor(self) -> float:
        return self._zoom

    @property
    def tool_mode(self) -> str:
        return self._tool_mode

    def set_canvas_color(self, color: str | QColor) -> None:
        self._canvas_bg = QColor(color)
        self.setBackgroundBrush(self._canvas_bg)

    def set_accent_color(self, color: str | QColor) -> None:
        self._accent_color = QColor(color)
        self._rebuild_overlay_items()

    def set_tool_mode(self, mode: str) -> None:
        if mode not in ("select", "text"):
            raise ValueError(f"Unknown PDF tool mode: {mode!r}")
        if self._drag_id is not None:
            self.cancel_drag()
        self._tool_mode = mode
        if mode == "text":
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self.viewport().unsetCursor()

    def clear_page(self) -> None:
        self.cancel_drag(emit=False)
        self._adapter = None
        self._overlays = []
        self._invalid_ids.clear()
        self.selected_overlay_id = None
        self.overlay_items.clear()
        self._paper_item = None
        self._pixmap_item = None
        self.scene().clear()
        self.setSceneRect(QRectF(0, 0, 1, 1))
        self.resetTransform()

    def set_page(
        self,
        adapter: PdfPageCoordinateAdapter,
        image: Image.Image | None,
        render_scale: float,
        overlays: tuple[PdfTextOverlay, ...] | list[PdfTextOverlay],
        *,
        invalid_ids: set[str] | None = None,
        preserve_view: bool = False,
    ) -> None:
        prev_rot = self._adapter.effective_rotation if self._adapter is not None else None
        prev_h_val = self.horizontalScrollBar().value()
        prev_v_val = self.verticalScrollBar().value()
        prev_zoom = self._zoom
        prev_auto_fit = self.auto_fit

        self._adapter = adapter
        self._render_scale = float(render_scale)
        self._overlays = list(overlays)
        self._invalid_ids = set(invalid_ids or ())
        if self.selected_overlay_id is not None and all(
            ov.id != self.selected_overlay_id for ov in self._overlays
        ):
            self.selected_overlay_id = None

        w = adapter.unrotated_width_pt
        h = adapter.unrotated_height_pt
        self.overlay_items.clear()
        self.scene().clear()
        self._paper_item = self.scene().addRect(
            QRectF(0.0, 0.0, w, h),
            QPen(QColor("#cbd5e1"), 0.5),
            QColor("#ffffff"),
        )
        self._paper_item.setZValue(0)
        if image is not None:
            pm = pixmap(image)
            self._pixmap_item = self.scene().addPixmap(pm)
            self._pixmap_item.setZValue(10)
            self._pixmap_item.setTransform(
                _page_pixmap_transform(self._render_scale, w, h, adapter.effective_rotation)
            )
        else:
            self._pixmap_item = None
        self.setSceneRect(QRectF(0.0, 0.0, w, h))
        self._rebuild_overlay_items()

        if preserve_view and not prev_auto_fit and prev_rot == adapter.effective_rotation:
            self._zoom = prev_zoom
            self.auto_fit = False
            self._apply_view_transform()
            self.horizontalScrollBar().setValue(prev_h_val)
            self.verticalScrollBar().setValue(prev_v_val)
        elif preserve_view and not prev_auto_fit:
            self._zoom = prev_zoom
            self.auto_fit = False
            self._apply_view_transform()
        else:
            self.fit_page()

    def set_overlays(
        self,
        overlays: tuple[PdfTextOverlay, ...] | list[PdfTextOverlay],
        *,
        invalid_ids: set[str] | None = None,
    ) -> None:
        self._overlays = list(overlays)
        self._invalid_ids = set(invalid_ids or ())
        if self.selected_overlay_id is not None and all(
            ov.id != self.selected_overlay_id for ov in self._overlays
        ):
            self.selected_overlay_id = None
        self._rebuild_overlay_items()

    def select_overlay(self, overlay_id: str | None, *, emit: bool = False) -> None:
        if overlay_id is not None and all(ov.id != overlay_id for ov in self._overlays):
            overlay_id = None
        if self.selected_overlay_id == overlay_id:
            return
        self.selected_overlay_id = overlay_id
        self._rebuild_overlay_items()
        if emit:
            self.overlaySelected.emit(overlay_id)

    def _rebuild_overlay_items(self) -> None:
        for item in self.overlay_items.values():
            if item.scene() is self.scene():
                self.scene().removeItem(item)
        self.overlay_items.clear()
        if self._adapter is None:
            return
        for ov in self._overlays:
            display_ov = (
                self._drag_current
                if self._drag_id == ov.id and self._drag_current is not None
                else ov
            )
            item = PdfOverlayItem(
                display_ov,
                selected=(display_ov.id == self.selected_overlay_id),
                invalid=(display_ov.id in self._invalid_ids),
                accent_color=self._accent_color,
                adapter=self._adapter,
            )
            self.scene().addItem(item)
            self.overlay_items[display_ov.id] = item

    def _apply_view_transform(self) -> None:
        rot = self._adapter.effective_rotation if self._adapter is not None else 0
        self.setTransform(QTransform().scale(self._zoom, self._zoom).rotate(rot))

    def fit_page(self) -> None:
        if self._adapter is None:
            return
        disp_w, disp_h = self._adapter.display_size_pt
        vw = max(1, self.viewport().width() - 24)
        vh = max(1, self.viewport().height() - 24)
        self._zoom = max(0.1, min(8.0, min(vw / disp_w, vh / disp_h)))
        self.auto_fit = True
        self._apply_view_transform()
        self.centerOn(
            self._adapter.unrotated_width_pt / 2.0, self._adapter.unrotated_height_pt / 2.0
        )

    def zoom(self, factor: float) -> None:
        if self._adapter is None:
            return
        self._zoom = max(0.1, min(8.0, self._zoom * float(factor)))
        self.auto_fit = False
        self._apply_view_transform()

    def coordinate_transform(self) -> ViewTransform:
        t = self.viewportTransform()
        return ViewTransform(hypot(t.m11(), t.m12()), t.dx(), t.dy())

    def overlay_resize_handle_viewport_pos(self, overlay_id: str) -> QPointF | None:
        if self._adapter is None:
            return None
        for ov in self._overlays:
            if ov.id == overlay_id:
                scene_pt = _visual_handle_scene_point(ov, self._adapter)
                return QPointF(self.mapFromScene(scene_pt))
        return None

    def _hit_test_overlay(self, scene_pt: QPointF) -> PdfTextOverlay | None:
        pad = 3.0 / max(self._zoom, 0.25)
        for ov in reversed(self._overlays):
            if (
                ov.x_pt - pad <= scene_pt.x() <= ov.x_pt + ov.width_pt + pad
                and ov.y_pt - pad <= scene_pt.y() <= ov.y_pt + ov.height_pt + pad
            ):
                return ov
        return None

    def _is_on_resize_handle(self, viewport_pos: QPointF, overlay: PdfTextOverlay) -> bool:
        if self._adapter is None:
            return False
        handle_vp = QPointF(self.mapFromScene(_visual_handle_scene_point(overlay, self._adapter)))
        return hypot(viewport_pos.x() - handle_vp.x(), viewport_pos.y() - handle_vp.y()) <= 10.0

    def cancel_drag(self, *, emit: bool = True) -> bool:
        if self._drag_id is None:
            return False
        self._drag_kind = None
        self._drag_id = None
        self._drag_start_scene = None
        self._drag_origin = None
        self._drag_current = None
        self._rebuild_overlay_items()
        if emit:
            self.draftChanged.emit(False)
        return True

    def wheelEvent(self, event):
        self.zoom(1.2 if event.angleDelta().y() > 0 else 1 / 1.2)
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.auto_fit and self._adapter is not None:
            self.fit_page()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._adapter is not None:
            scene_pt = self.mapToScene(event.position().toPoint())
            w = self._adapter.unrotated_width_pt
            h = self._adapter.unrotated_height_pt
            if self._tool_mode == "text":
                if 0.0 <= scene_pt.x() <= w and 0.0 <= scene_pt.y() <= h:
                    self.textPlaceRequested.emit(float(scene_pt.x()), float(scene_pt.y()))
                event.accept()
                return

            if self.selected_overlay_id is not None:
                sel = next((ov for ov in self._overlays if ov.id == self.selected_overlay_id), None)
                if sel is not None and self._is_on_resize_handle(event.position(), sel):
                    self._drag_kind = "resize"
                    self._drag_id = sel.id
                    self._drag_start_scene = scene_pt
                    self._drag_origin = sel
                    self._drag_current = sel
                    self.draftChanged.emit(True)
                    event.accept()
                    return

            hit = self._hit_test_overlay(scene_pt)
            if hit is not None:
                self.select_overlay(hit.id, emit=True)
                self._drag_kind = "move"
                self._drag_id = hit.id
                self._drag_start_scene = scene_pt
                self._drag_origin = hit
                self._drag_current = hit
                self.draftChanged.emit(True)
                event.accept()
                return

            if self.selected_overlay_id is not None:
                self.select_overlay(None, emit=True)

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (
            self._drag_id is not None
            and self._adapter is not None
            and self._drag_origin is not None
            and self._drag_start_scene is not None
        ):
            scene_pt = self.mapToScene(event.position().toPoint())
            orig = self._drag_origin
            w = self._adapter.unrotated_width_pt
            h = self._adapter.unrotated_height_pt
            if self._drag_kind == "move":
                dx = scene_pt.x() - self._drag_start_scene.x()
                dy = scene_pt.y() - self._drag_start_scene.y()
                nx = max(0.0, min(orig.x_pt + dx, w - orig.width_pt))
                ny = max(0.0, min(orig.y_pt + dy, h - orig.height_pt))
                self._drag_current = replace(orig, x_pt=round(nx, 2), y_pt=round(ny, 2))
            else:
                disp_w, disp_h = self._adapter.display_size_pt
                disp_orig = self._adapter.unrotated_to_display_rect(
                    (
                        orig.x_pt,
                        orig.y_pt,
                        orig.x_pt + orig.width_pt,
                        orig.y_pt + orig.height_pt,
                    )
                )
                cur_disp = self._adapter.unrotated_to_display_point((scene_pt.x(), scene_pt.y()))
                new_dx1 = max(disp_orig[0] + 24.0, min(cur_disp[0], disp_w))
                new_dy1 = max(disp_orig[1] + 18.0, min(cur_disp[1], disp_h))
                new_unrot = self._adapter.display_to_unrotated_rect(
                    (disp_orig[0], disp_orig[1], new_dx1, new_dy1)
                )
                self._drag_current = replace(
                    orig,
                    x_pt=round(new_unrot[0], 2),
                    y_pt=round(new_unrot[1], 2),
                    width_pt=round(max(16.0, new_unrot[2] - new_unrot[0]), 2),
                    height_pt=round(max(16.0, new_unrot[3] - new_unrot[1]), 2),
                )
            self._rebuild_overlay_items()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag_id is not None:
            drag_kind = self._drag_kind
            drag_id = self._drag_id
            orig = self._drag_origin
            updated = self._drag_current
            self._drag_kind = None
            self._drag_id = None
            self._drag_start_scene = None
            self._drag_origin = None
            self._drag_current = None
            self.draftChanged.emit(False)
            if updated is not None and orig is not None and updated != orig:
                label = (
                    "Перемещение текста в PDF"
                    if drag_kind == "move"
                    else "Изменение рамки текста в PDF"
                )
                self.overlayMovedOrResized.emit(drag_id, updated, label)
            else:
                self._rebuild_overlay_items()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._adapter is not None:
            scene_pt = self.mapToScene(event.position().toPoint())
            hit = self._hit_test_overlay(scene_pt)
            if hit is not None:
                self.select_overlay(hit.id, emit=True)
                self.overlayEditRequested.emit(hit.id)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self.cancel_drag():
                event.accept()
                return
            if self._tool_mode == "text":
                self.set_tool_mode("select")
                self.toolCancelled.emit()
                event.accept()
                return
        elif event.key() == Qt.Key.Key_Delete and self.selected_overlay_id is not None:
            self.overlayDeleteRequested.emit(self.selected_overlay_id)
            event.accept()
            return
        elif event.key() == Qt.Key.Key_0 and not event.modifiers():
            self.fit_page()
            event.accept()
            return
        super().keyPressEvent(event)


class PdfEditorWidget(PdfWorkspaceBase):
    """Mode 2 («Редактор PDF») interactive workspace backed by T-10 engine and T-19 worker."""

    is_placeholder: bool = False
    mode_label: str = "Редактор PDF"

    def __init__(self, parent=None, *, render_scale: float = 1.5):
        super().__init__(parent)
        self.setObjectName("pdf_editor_workspace")
        self.setAccessibleName("Рабочая область редактирования PDF")
        self._render_scale = float(render_scale)
        self.palette: ThemePalette = get_palette("light")
        self.session: PdfDocumentSession | None = None
        self.history = PdfUndoStack()
        self._saved_pages: tuple[PdfPageState, ...] = ()
        self.current_page_id: str | None = None
        self.last_exported_path: Path | None = None

        self._open_seq = 0
        self._render_seq = 0
        self._save_seq = 0
        self._closed = False
        self._syncing = False
        self._text_dirty_for_history = False
        self._page_images: dict[tuple[str, int], Image.Image] = {}
        self._overlay_errors: dict[str, str] = {}
        self._draft_text_overrides: dict[str, str] = {}
        self._themed_buttons: list[tuple[QPushButton, str, str]] = []

        self._text_commit_timer = QTimer(self)
        self._text_commit_timer.setSingleShot(True)
        self._text_commit_timer.setInterval(300)
        self._text_commit_timer.timeout.connect(self._flush_text_history)

        self._build_ui()
        self.apply_theme_palette(self.palette)
        self._sync_ui_state()

    def _make_button(
        self,
        title: str,
        callback,
        *,
        variant: str = "secondary",
        icon_name: str | None = None,
        tooltip: str | None = None,
        accessible_name: str | None = None,
    ) -> QPushButton:
        btn = QPushButton(title)
        set_widget_property(btn, "variant", variant)
        btn.setAccessibleName(accessible_name or title)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.clicked.connect(callback)
        if icon_name is not None:
            self._themed_buttons.append((btn, icon_name, variant))
        return btn

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        splitter = QSplitter()
        self.splitter = splitter
        root.addWidget(splitter, 1)

        # Left pane: page thumbnails rail + page actions
        left = QWidget()
        left.setMinimumWidth(190)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 4, 0)
        left_title = QLabel("Страницы PDF")
        set_widget_property(left_title, "role", "sectionTitle")
        left_layout.addWidget(left_title)
        self.page_count_label = QLabel("Страниц: 0")
        set_widget_property(self.page_count_label, "status", "muted")
        left_layout.addWidget(self.page_count_label)
        self.pages_list = QListWidget()
        self.pages_list.setAccessibleName("Список миниатюр страниц PDF")
        self.pages_list.setIconSize(QSize(136, 102))
        self.pages_list.setViewMode(QListView.ViewMode.IconMode)
        self.pages_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.pages_list.setMovement(QListView.Movement.Static)
        self.pages_list.setWordWrap(True)
        self.pages_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.pages_list.currentRowChanged.connect(self._on_page_row_changed)
        left_layout.addWidget(self.pages_list, 1)
        self.open_pdf_button = self._make_button(
            "Открыть PDF",
            self.open_document,
            variant="secondary",
            icon_name="add_files",
            tooltip="Открыть локальный PDF-файл (Ctrl+O)",
        )
        left_layout.addWidget(self.open_pdf_button)
        self.rotate_page_button = self._make_button(
            "Повернуть страницу на 90°",
            self.rotate_current_page,
            variant="secondary",
            icon_name="rotate",
            tooltip="Повернуть текущую страницу на 90° по часовой стрелке",
        )
        left_layout.addWidget(self.rotate_page_button)
        splitter.addWidget(left)

        # Center pane: tool bar + page canvas + zoom bar
        center = QWidget()
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(2, 0, 2, 0)
        center_layout.setSpacing(6)

        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.select_tool_button = self._make_button(
            "Выбор",
            lambda: self.set_tool("select"),
            variant="secondary",
            tooltip="Выделение и перемещение надписей (Esc)",
        )
        self.select_tool_button.setCheckable(True)
        self.select_tool_button.setChecked(True)
        tools.addWidget(self.select_tool_button)
        self.text_tool_button = self._make_button(
            "Текст",
            lambda: self.set_tool("text"),
            variant="secondary",
            icon_name="text",
            tooltip="Щёлкните по странице PDF, чтобы добавить текстовый блок",
        )
        self.text_tool_button.setCheckable(True)
        tools.addWidget(self.text_tool_button)
        tools.addStretch()
        center_layout.addLayout(tools)

        self.canvas = PdfPageCanvas(self)
        self.canvas.setAccessibleName("Страница открытого PDF-документа")
        self.canvas.textPlaceRequested.connect(self.place_text_at)
        self.canvas.overlaySelected.connect(self._on_canvas_overlay_selected)
        self.canvas.overlayEditRequested.connect(self._focus_text_editor)
        self.canvas.overlayMovedOrResized.connect(self._on_overlay_moved_or_resized)
        self.canvas.overlayDeleteRequested.connect(self.delete_overlay)
        self.canvas.toolCancelled.connect(lambda: self.set_tool("select"))
        self.canvas.draftChanged.connect(lambda _d: self.stateChanged.emit())
        center_layout.addWidget(self.canvas, 1)

        zoom_row = QHBoxLayout()
        zoom_row.addWidget(
            self._make_button(
                "−",
                lambda: self.canvas.zoom(1 / 1.25),
                variant="ghost",
                icon_name="zoom_out",
                tooltip="Уменьшить масштаб страницы",
                accessible_name="Уменьшить масштаб PDF",
            )
        )
        zoom_row.addWidget(
            self._make_button(
                "Вписать",
                self.canvas.fit_page,
                variant="ghost",
                icon_name="fit",
                tooltip="Вписать страницу целиком (0)",
            )
        )
        zoom_row.addWidget(
            self._make_button(
                "+",
                lambda: self.canvas.zoom(1.25),
                variant="ghost",
                icon_name="zoom_in",
                tooltip="Увеличить масштаб страницы",
                accessible_name="Увеличить масштаб PDF",
            )
        )
        zoom_row.addStretch()
        center_layout.addLayout(zoom_row)

        hint = QLabel(
            "Инструмент «Текст» → щёлкните на страницу для вставки кириллической надписи. "
            "Перетащите рамку или правый нижний маркер; Delete — удалить."
        )
        hint.setWordWrap(True)
        set_widget_property(hint, "status", "muted")
        center_layout.addWidget(hint)
        splitter.addWidget(center)

        # Right pane: contextual typography inspector & save status
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(4, 0, 2, 0)

        self.limitations_label = QLabel()
        self.limitations_label.setWordWrap(True)
        set_widget_property(self.limitations_label, "status", "warning")
        self.limitations_label.hide()
        controls_layout.addWidget(self.limitations_label)

        self.text_group = QGroupBox("Текст в PDF")
        text_form = QFormLayout(self.text_group)
        self.text_edit = QPlainTextEdit()
        self.text_edit.setAccessibleName("Текст выбранного блока PDF")
        self.text_edit.setPlaceholderText(
            "Выберите надпись на странице или добавьте инструментом «Текст»…"
        )
        self.text_edit.setMaximumHeight(84)
        self.text_edit.installEventFilter(self)
        text_form.addRow("Текст", self.text_edit)

        self.font_combo = QComboBox()
        self.font_combo.setAccessibleName("Шрифт текста в PDF")
        for fam in FONT_FAMILIES:
            self.font_combo.addItem(FONT_SPECS[fam].display_name, fam)
        text_form.addRow("Шрифт", self.font_combo)

        self.align_combo = QComboBox()
        self.align_combo.setAccessibleName("Выравнивание текста в PDF")
        self.align_combo.addItem("По левому краю", "left")
        self.align_combo.addItem("По центру", "center")
        self.align_combo.addItem("По правому краю", "right")
        text_form.addRow("Выравнивание", self.align_combo)

        self.size_spin = QDoubleSpinBox()
        self.size_spin.setRange(FONT_SIZE_MIN_PT, FONT_SIZE_MAX_PT)
        self.size_spin.setDecimals(1)
        self.size_spin.setSuffix(" pt")
        self.size_spin.setValue(12.0)
        self.size_spin.setKeyboardTracking(False)
        self.size_spin.setAccessibleName("Размер шрифта в пунктах")
        text_form.addRow("Размер", self.size_spin)

        self.opacity_spin = QDoubleSpinBox()
        self.opacity_spin.setRange(5.0, 100.0)
        self.opacity_spin.setDecimals(0)
        self.opacity_spin.setSuffix(" %")
        self.opacity_spin.setValue(100.0)
        self.opacity_spin.setKeyboardTracking(False)
        self.opacity_spin.setAccessibleName("Непрозрачность текста")
        text_form.addRow("Прозрачность", self.opacity_spin)

        self.color_button = self._make_button(
            "#111827",
            self._pick_color,
            variant="secondary",
            tooltip="Выбрать цвет текста",
            accessible_name="Цвет текста в PDF",
        )
        text_form.addRow("Цвет", self.color_button)

        self.delete_button = self._make_button(
            "Удалить блок",
            self.delete_selected_overlay,
            variant="danger",
            icon_name="remove",
            tooltip="Удалить выбранный текстовый блок (Delete)",
        )
        text_form.addRow(self.delete_button)

        self.overlay_error_label = QLabel()
        self.overlay_error_label.setWordWrap(True)
        set_widget_property(self.overlay_error_label, "status", "error")
        self.overlay_error_label.hide()
        text_form.addRow(self.overlay_error_label)
        controls_layout.addWidget(self.text_group)

        self.status_group = QGroupBox("Сохранение PDF")
        status_layout = QVBoxLayout(self.status_group)
        self.status_label = QLabel(
            "Откройте локальный PDF-документ для просмотра или добавления текста."
        )
        self.status_label.setWordWrap(True)
        status_layout.addWidget(self.status_label)
        scope_note = QLabel(
            "Исходный PDF не изменяется: при сохранении создаётся новый файл с векторным кириллическим текстом."
        )
        scope_note.setWordWrap(True)
        set_widget_property(scope_note, "status", "muted")
        status_layout.addWidget(scope_note)
        self.open_exported_button = self._make_button(
            "Открыть сохранённый файл",
            self.open_last_export,
            variant="secondary",
            icon_name="open_external",
            tooltip="Открыть последний сохранённый PDF",
        )
        self.open_exported_button.hide()
        status_layout.addWidget(self.open_exported_button)
        controls_layout.addWidget(self.status_group)
        controls_layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(controls)
        scroll.setMinimumWidth(270)
        splitter.addWidget(scroll)
        splitter.setSizes([210, 730, 310])

        self.text_edit.textChanged.connect(self._on_text_edited)
        self.font_combo.currentIndexChanged.connect(self._on_style_edited)
        self.align_combo.currentIndexChanged.connect(self._on_style_edited)
        self.size_spin.valueChanged.connect(self._on_style_edited)
        self.opacity_spin.valueChanged.connect(self._on_style_edited)

    def apply_theme_palette(self, palette: ThemePalette) -> None:
        self.palette = palette
        self.canvas.set_canvas_color(palette.canvas_bg)
        self.canvas.set_accent_color(palette.accent)
        for btn, icon_name, variant in self._themed_buttons:
            color = palette.danger if variant == "danger" else palette.text_primary
            btn.setIcon(render_svg_icon(icon_name, color, size=18))
            btn.setIconSize(QSize(18, 18))

    def eventFilter(self, watched, event):
        if watched is getattr(self, "text_edit", None) and event.type() == QEvent.Type.FocusOut:
            self._flush_text_history()
        return super().eventFilter(watched, event)

    def on_deactivated(self) -> None:
        self._flush_text_history()
        self.canvas.cancel_drag()
        if self.canvas.tool_mode == "text":
            self.set_tool("select")

    def handle_escape(self) -> bool:
        if self.canvas.cancel_drag():
            return True
        if self.canvas.tool_mode == "text":
            self.set_tool("select")
            return True
        return False

    def has_active_tasks(self) -> bool:
        return False

    def cancel_pending(self) -> None:
        self._open_seq += 1
        self._render_seq += 1
        self._save_seq += 1
        self._text_commit_timer.stop()
        self.canvas.cancel_drag(emit=False)
        if self.host is not None and self.session is not None:
            self.host.pdf_worker.cancel_session(self.session.session_generation)

    def shutdown(self) -> None:
        self._closed = True
        self.cancel_pending()

    def open_action_label(self) -> str:
        return "Открыть PDF"

    def open_action_tooltip(self) -> str:
        return "Открыть локальный PDF для редактирования (Ctrl+O)"

    def can_open(self) -> bool:
        return not self._closed

    def save_action_label(self) -> str:
        return "Сохранить новый PDF"

    def save_action_tooltip(self) -> str:
        return "Сохранить отредактированный PDF в новый файл (Ctrl+S)"

    def can_save(self) -> bool:
        if self._closed or self.session is None or self.session.page_count == 0:
            return False
        if self.canvas.is_dragging or self._overlay_errors:
            return False
        if any(src.capabilities.blocking_reason is not None for src in self.session.sources):
            return False
        return True

    def can_undo(self) -> bool:
        return self.history.can_undo

    def undo_label(self) -> str | None:
        return self.history.undo_label

    def can_redo(self) -> bool:
        return self.history.can_redo

    def redo_label(self) -> str | None:
        return self.history.redo_label

    def is_dirty(self) -> bool:
        if self.session is None:
            return False
        return self.session.pages != self._saved_pages

    def set_tool(self, tool: str) -> None:
        self.canvas.set_tool_mode(tool)
        self.select_tool_button.setChecked(tool == "select")
        self.text_tool_button.setChecked(tool == "text")

    def open_document(self) -> None:
        if self.host is None or self._closed:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Открыть PDF",
            "",
            "PDF документы (*.pdf);;Все файлы (*)",
        )
        if path:
            self.open_pdf(Path(path))

    def handle_dropped_urls(self, urls: list[QUrl]) -> None:
        if self._closed or self.host is None:
            return
        pdf_paths: list[Path] = []
        rejected: list[str] = []
        for url in urls:
            if not url.isLocalFile():
                rejected.append(url.toString() or "внешняя ссылка")
                continue
            path = Path(url.toLocalFile())
            if path.is_file() and path.suffix.lower() == ".pdf":
                pdf_paths.append(path)
            else:
                rejected.append(path.name or str(path))
        if pdf_paths:
            self.open_pdf(pdf_paths[0])
        if rejected and not pdf_paths:
            msg = (
                f"Не удалось открыть перетащенный элемент ({', '.join(rejected[:3])}): "
                "в режиме «Редактор PDF» поддерживаются только локальные PDF-файлы."
            )
            self.host.statusBar().showMessage(msg)
            self.host.show_error(msg)

    def _confirm_discard_unsaved(self) -> bool:
        if not self.is_dirty():
            return True
        answer = QMessageBox.question(
            self,
            "Открыть другой PDF?",
            "Текущие изменения в открытом PDF не сохранены. Закрыть его без сохранения?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _host_worker(self) -> PdfWorkerClient | None:
        if self.host is None:
            return None
        return self.host.pdf_worker

    def open_pdf(self, path: str | Path, *, force: bool = False) -> bool:
        if self._closed or self.host is None:
            return False
        target = Path(path)
        if not target.is_file():
            self.host.show_error(f"Файл PDF не найден: «{target.name}».")
            return False
        if not force and not self._confirm_discard_unsaved():
            return False

        self._text_commit_timer.stop()
        self._text_dirty_for_history = False
        self.canvas.cancel_drag(emit=False)
        self.set_tool("select")

        resolved = target.resolve()
        self.host.register_original(resolved)
        if self.session is not None:
            self.host.pdf_worker.cancel_session(self.session.session_generation)

        self._open_seq += 1
        open_seq = self._open_seq
        self._render_seq += 1
        self.host.statusBar().showMessage(f"Открытие PDF: {resolved.name}…")

        def on_fp_done(fp) -> None:
            if self._closed or open_seq != self._open_seq or self.host is None:
                return
            self.host.original_guard.record_fingerprint(fp)

            def on_inspect_done(info: PdfDetailedInfo) -> None:
                if self._closed or open_seq != self._open_seq or self.host is None:
                    return
                sess_gen = _next_session_generation()
                src_id = _next_source_id()
                source = PdfSource(
                    source_id=src_id,
                    path=resolved,
                    fingerprint=fp,
                    page_count=info.page_count,
                    capabilities=info.capabilities,
                )
                pages = [
                    PdfPageState(
                        page_id=_next_page_id(),
                        source_id=src_id,
                        original_page_index=pg.page_index,
                        geometry=pg,
                        extra_turns=0,
                        overlays=(),
                    )
                    for pg in info.pages
                ]
                self.session = PdfDocumentSession(
                    session_generation=sess_gen,
                    sources={src_id: source},
                    pages=pages,
                    original_guard=self.host.original_guard,
                )
                self._saved_pages = self.session.pages
                self.history.reset(self.session.pages)
                self._page_images.clear()
                self._overlay_errors.clear()
                self._draft_text_overrides.clear()
                self.last_exported_path = None
                self.open_exported_button.hide()
                self.current_page_id = pages[0].page_id if pages else None
                self.canvas.select_overlay(None, emit=False)
                self._populate_page_rail()
                self._sync_ui_state()
                self.stateChanged.emit()
                self._request_thumbnail_batch(open_seq, resolved, sess_gen, 0, info.page_count)
                if self.current_page_id is not None:
                    self._render_current_page(preserve_view=False)
                self.host.statusBar().showMessage(
                    f"Открыт PDF: {resolved.name} (страниц: {info.page_count})."
                )

            def on_inspect_error(message: str) -> None:
                if self._closed or open_seq != self._open_seq or self.host is None:
                    return
                self.host.show_error(f"{resolved.name}: {message}")

            self.host.submit_pdf(
                InspectPdfDetailedRequest(str(resolved), session_id=open_seq, revision=1),
                on_inspect_done,
                on_inspect_error,
            )

        def on_fp_error(message: str) -> None:
            if self._closed or open_seq != self._open_seq or self.host is None:
                return
            self.host.show_error(message)

        self.host.submit(lambda: fingerprint_file(resolved), on_fp_done, on_fp_error)
        return True

    def _request_thumbnail_batch(
        self, open_seq: int, pdf_path: Path, session_gen: int, start_page: int, total_pages: int
    ) -> None:
        if (
            self._closed
            or open_seq != self._open_seq
            or self.host is None
            or start_page >= total_pages
        ):
            return

        def on_batch(batch: ThumbnailBatchResult) -> None:
            if (
                self._closed
                or open_seq != self._open_seq
                or self.session is None
                or self.session.session_generation != session_gen
            ):
                return
            for page_idx, rendered in batch.items:
                if 0 <= page_idx < self.pages_list.count():
                    item = self.pages_list.item(page_idx)
                    if item is not None:
                        item.setIcon(QIcon(pixmap(rendered.to_pil())))
            next_start = batch.items[-1][0] + 1 if batch.items else total_pages
            if next_start < total_pages:
                self._request_thumbnail_batch(
                    open_seq, pdf_path, session_gen, next_start, total_pages
                )

        def on_err(_msg: str) -> None:
            return

        self.host.submit_pdf(
            ThumbnailBatchRequest(
                str(pdf_path),
                start_page=start_page,
                count=DEFAULT_THUMBNAIL_BATCH_SIZE,
                max_width=136,
                max_height=102,
                session_id=session_gen,
                revision=self.session.revision if self.session else 1,
            ),
            on_batch,
            on_err,
        )

    def _populate_page_rail(self) -> None:
        self._syncing = True
        try:
            self.pages_list.clear()
            if self.session is None:
                self.page_count_label.setText("Страниц: 0")
                return
            self.page_count_label.setText(f"Страниц: {self.session.page_count}")
            for idx, page in enumerate(self.session.pages):
                item = QListWidgetItem(f"Стр. {idx + 1}")
                item.setData(PAGE_ID_ROLE, page.page_id)
                item.setSizeHint(QSize(160, 128))
                self.pages_list.addItem(item)
            if self.current_page_id is not None:
                for row in range(self.pages_list.count()):
                    item = self.pages_list.item(row)
                    if item is not None and item.data(PAGE_ID_ROLE) == self.current_page_id:
                        self.pages_list.setCurrentRow(row)
                        break
        finally:
            self._syncing = False

    def _on_page_row_changed(self, row: int) -> None:
        if self._syncing or self.session is None or row < 0:
            return
        item = self.pages_list.item(row)
        if item is None:
            return
        page_id = item.data(PAGE_ID_ROLE)
        if not isinstance(page_id, str) or page_id == self.current_page_id:
            return
        self._flush_text_history()
        self.canvas.cancel_drag(emit=False)
        self.current_page_id = page_id
        self.canvas.select_overlay(None, emit=False)
        self._render_current_page(preserve_view=False)
        self._sync_ui_state()
        self.stateChanged.emit()

    def _current_page(self) -> PdfPageState | None:
        if self.session is None or self.current_page_id is None:
            return None
        try:
            return self.session.get_page(self.current_page_id)
        except KeyError:
            return None

    def _selected_overlay(self) -> PdfTextOverlay | None:
        page = self._current_page()
        sel_id = self.canvas.selected_overlay_id
        if page is None or sel_id is None:
            return None
        return next((ov for ov in page.overlays if ov.id == sel_id), None)

    def _render_current_page(self, *, preserve_view: bool) -> None:
        page = self._current_page()
        if page is None or self.session is None or self.host is None:
            self.canvas.clear_page()
            return

        cache_key = (page.page_id, page.effective_rotation)
        cached_img = self._page_images.get(cache_key)
        self.canvas.set_page(
            page.adapter,
            cached_img,
            self._render_scale,
            page.overlays,
            invalid_ids=set(self._overlay_errors.keys()),
            preserve_view=preserve_view,
        )
        if cached_img is not None:
            return

        source = self.session.get_source(page.source_id)
        sess_gen = self.session.session_generation
        req_page_id = page.page_id
        req_extra_turns = page.extra_turns
        req_eff_rot = page.effective_rotation
        req_rev = self.session.revision
        self._render_seq += 1
        render_seq = self._render_seq

        def on_rendered(rendered) -> None:
            if (
                self._closed
                or render_seq != self._render_seq
                or self.session is None
                or self.session.session_generation != sess_gen
                or self.current_page_id != req_page_id
            ):
                return
            cur_page = self._current_page()
            if cur_page is None or cur_page.extra_turns != req_extra_turns:
                return
            img = rendered.to_pil()
            self._page_images[(req_page_id, req_eff_rot)] = img
            self.canvas.set_page(
                cur_page.adapter,
                img,
                self._render_scale,
                cur_page.overlays,
                invalid_ids=set(self._overlay_errors.keys()),
                preserve_view=True,
            )

        def on_render_error(message: str) -> None:
            if (
                self._closed
                or render_seq != self._render_seq
                or self.session is None
                or self.session.session_generation != sess_gen
                or self.current_page_id != req_page_id
                or self.host is None
            ):
                return
            self.host.show_error(message)

        self.host.submit_pdf(
            RenderEditorPageRequest(
                str(source.path),
                page.original_page_index,
                scale=self._render_scale,
                extra_turns=req_extra_turns,
                session_id=sess_gen,
                revision=req_rev,
            ),
            on_rendered,
            on_render_error,
            coalesce_key=("pdf_editor_render", sess_gen, req_page_id),
        )

    def _validate_page_overlays(self, page: PdfPageState) -> None:
        for ov in page.overlays:
            self._validate_single_overlay(ov, page)

    def _validate_single_overlay(self, overlay: PdfTextOverlay, page: PdfPageState) -> str | None:
        if overlay.id in self._draft_text_overrides:
            err = "Введите текст надписи."
            self._overlay_errors[overlay.id] = err
            return err
        try:
            validate_overlay_for_page(overlay, page)
        except ValueError as exc:
            err = str(exc)
            self._overlay_errors[overlay.id] = err
            return err
        fit_err = check_text_overlay_fit(overlay)
        if fit_err is not None:
            self._overlay_errors[overlay.id] = fit_err
            return fit_err
        self._overlay_errors.pop(overlay.id, None)
        return None

    def _revalidate_all_overlays(self) -> None:
        self._overlay_errors.clear()
        if self.session is None:
            return
        for page in self.session.pages:
            self._validate_page_overlays(page)

    def place_text_at(
        self, unrot_x: float, unrot_y: float, *, text: str = "Новый текст"
    ) -> PdfTextOverlay | None:
        page = self._current_page()
        if page is None or self.session is None:
            return None
        self._flush_text_history()
        adapter = page.adapter
        disp_x, disp_y = adapter.unrotated_to_display_point((unrot_x, unrot_y))
        disp_w, disp_h = adapter.display_size_pt
        box_w = min(180.0, max(40.0, disp_w - 8.0))
        box_h = min(38.0, max(24.0, disp_h - 8.0))
        bx = max(0.0, min(disp_x, disp_w - box_w))
        by = max(0.0, min(disp_y, disp_h - box_h))

        ov = create_upright_text_overlay(
            page,
            overlay_id=self.session.next_overlay_id(),
            display_x_pt=round(bx, 2),
            display_y_pt=round(by, 2),
            display_width_pt=round(box_w, 2),
            display_height_pt=round(box_h, 2),
            text=text,
            font_family="sans",
            font_size_pt=12.0,
            color_hex="#111827",
            align="left",
            opacity=1.0,
        )
        updated_page = self.session.add_text_overlay(page.page_id, ov)
        self._validate_single_overlay(ov, updated_page)
        self.history.push(self.session.pages, "Добавление текста в PDF")
        self.set_tool("select")
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self.canvas.select_overlay(ov.id, emit=False)
        self._sync_ui_state()
        self.stateChanged.emit()
        self._focus_text_editor(ov.id)
        return ov

    def rotate_current_page(self) -> None:
        page = self._current_page()
        if page is None or self.session is None:
            return
        self._flush_text_history()
        self.canvas.cancel_drag(emit=False)
        self.session.rotate_page(page.page_id, turns=1)
        self.history.push(self.session.pages, "Поворот страницы PDF")
        self._render_current_page(preserve_view=False)
        self._sync_ui_state()
        self.stateChanged.emit()

    def _focus_text_editor(self, _overlay_id: str) -> None:
        if self.text_edit.isEnabled():
            self.text_edit.setFocus()
            self.text_edit.selectAll()

    def _on_canvas_overlay_selected(self, overlay_id: str | None) -> None:
        self._flush_text_history()
        self._sync_text_inspector()

    def _on_overlay_moved_or_resized(
        self, overlay_id: str, updated_overlay: PdfTextOverlay, label: str
    ) -> None:
        page = self._current_page()
        if page is None or self.session is None:
            return
        self._flush_text_history()
        try:
            updated_page = self.session.update_text_overlay(page.page_id, updated_overlay)
        except (KeyError, ValueError) as exc:
            self._overlay_errors[overlay_id] = str(exc)
            self._sync_ui_state()
            self.stateChanged.emit()
            return
        self._validate_single_overlay(updated_overlay, updated_page)
        self.history.push(self.session.pages, label)
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self._sync_ui_state()
        self.stateChanged.emit()

    def _on_text_edited(self) -> None:
        if self._syncing:
            return
        ov = self._selected_overlay()
        page = self._current_page()
        if ov is None or page is None or self.session is None:
            return
        new_text = self.text_edit.toPlainText()
        if not new_text.strip():
            self._draft_text_overrides[ov.id] = new_text
            self._overlay_errors[ov.id] = "Введите текст надписи."
            self.canvas.set_overlays(page.overlays, invalid_ids=set(self._overlay_errors.keys()))
            self._sync_status_and_errors()
            self.stateChanged.emit()
            return
        self._draft_text_overrides.pop(ov.id, None)
        updated = replace(ov, text=new_text)
        updated_page = replace(
            page,
            overlays=tuple(updated if item.id == ov.id else item for item in page.overlays),
        )
        self._replace_page_in_session(updated_page)
        self._validate_single_overlay(updated, updated_page)
        self._text_dirty_for_history = True
        self._text_commit_timer.start()
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self._sync_status_and_errors()
        self.stateChanged.emit()

    def _replace_page_in_session(self, updated_page: PdfPageState) -> None:
        if self.session is None:
            return
        for idx, item in enumerate(self.session._pages):
            if item.page_id == updated_page.page_id:
                self.session._pages[idx] = updated_page
                self.session.revision += 1
                break

    def _flush_text_history(self) -> None:
        self._text_commit_timer.stop()
        if not self._text_dirty_for_history or self.session is None:
            self._text_dirty_for_history = False
            return
        self._text_dirty_for_history = False
        self.history.push(self.session.pages, "Редактирование текста в PDF")
        self.stateChanged.emit()

    def _on_style_edited(self) -> None:
        if self._syncing:
            return
        ov = self._selected_overlay()
        page = self._current_page()
        if ov is None or page is None or self.session is None:
            return
        self._flush_text_history()
        updated = replace(
            ov,
            font_family=self.font_combo.currentData(),
            align=self.align_combo.currentData(),
            font_size_pt=float(self.size_spin.value()),
            opacity=float(self.opacity_spin.value()) / 100.0,
        )
        updated_page = replace(
            page,
            overlays=tuple(updated if item.id == ov.id else item for item in page.overlays),
        )
        self._replace_page_in_session(updated_page)
        self._validate_single_overlay(updated, updated_page)
        self.history.push(self.session.pages, "Стиль текста в PDF")
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self._sync_ui_state()
        self.stateChanged.emit()

    def _pick_color(self) -> None:
        ov = self._selected_overlay()
        if ov is None:
            return
        picked = QColorDialog.getColor(QColor(ov.color_hex), self, "Цвет текста")
        if picked.isValid():
            self.set_overlay_color(picked.name())

    def set_overlay_color(self, hex_color: str) -> None:
        ov = self._selected_overlay()
        page = self._current_page()
        if ov is None or page is None or self.session is None:
            return
        self._flush_text_history()
        updated = replace(ov, color_hex=hex_color)
        updated_page = replace(
            page,
            overlays=tuple(updated if item.id == ov.id else item for item in page.overlays),
        )
        self._replace_page_in_session(updated_page)
        self._validate_single_overlay(updated, updated_page)
        self.history.push(self.session.pages, "Цвет текста в PDF")
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self._sync_ui_state()
        self.stateChanged.emit()

    def delete_selected_overlay(self) -> None:
        if self.canvas.selected_overlay_id is not None:
            self.delete_overlay(self.canvas.selected_overlay_id)

    def delete_overlay(self, overlay_id: str) -> None:
        page = self._current_page()
        if page is None or self.session is None:
            return
        self._flush_text_history()
        self._draft_text_overrides.pop(overlay_id, None)
        self._overlay_errors.pop(overlay_id, None)
        try:
            updated_page = self.session.remove_text_overlay(page.page_id, overlay_id)
        except KeyError:
            return
        self.history.push(self.session.pages, "Удаление текста из PDF")
        self.canvas.select_overlay(None, emit=False)
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self._sync_ui_state()
        self.stateChanged.emit()

    def undo(self) -> None:
        self._flush_text_history()
        step = self.history.undo()
        if step is None:
            return
        pages, label = step
        self._apply_history_snapshot(pages, f"Отменено: {label}" if label else "Отменено.")

    def redo(self) -> None:
        self._flush_text_history()
        step = self.history.redo()
        if step is None:
            return
        pages, label = step
        self._apply_history_snapshot(pages, f"Повторено: {label}" if label else "Повторено.")

    def _apply_history_snapshot(self, pages: tuple[PdfPageState, ...], status_msg: str) -> None:
        if self.session is None:
            return
        self.canvas.cancel_drag(emit=False)
        self._draft_text_overrides.clear()
        self.session._pages = list(pages)
        self.session.revision += 1
        self._revalidate_all_overlays()
        if self.current_page_id is not None and all(
            pg.page_id != self.current_page_id for pg in pages
        ):
            self.current_page_id = pages[0].page_id if pages else None
        self._render_current_page(preserve_view=True)
        self._sync_ui_state()
        self.stateChanged.emit()
        if self.host is not None:
            self.host.statusBar().showMessage(status_msg)

    def _sync_text_inspector(self) -> None:
        self._syncing = True
        try:
            ov = self._selected_overlay()
            enabled = ov is not None
            for widget in (
                self.text_edit,
                self.font_combo,
                self.align_combo,
                self.size_spin,
                self.opacity_spin,
                self.color_button,
                self.delete_button,
            ):
                widget.setEnabled(enabled)
            if ov is not None:
                shown_text = self._draft_text_overrides.get(ov.id, ov.text)
                if self.text_edit.toPlainText() != shown_text:
                    self.text_edit.setPlainText(shown_text)
                self.font_combo.setCurrentIndex(max(0, self.font_combo.findData(ov.font_family)))
                self.align_combo.setCurrentIndex(max(0, self.align_combo.findData(ov.align)))
                self.size_spin.setValue(ov.font_size_pt)
                self.opacity_spin.setValue(round(ov.opacity * 100.0))
                self.color_button.setText(ov.color_hex)
            else:
                self.text_edit.clear()
                self.color_button.setText("#111827")
        finally:
            self._syncing = False

    def _sync_status_and_errors(self) -> None:
        sel = self._selected_overlay()
        if sel is not None and sel.id in self._overlay_errors:
            self.overlay_error_label.setText(f"✕ {self._overlay_errors[sel.id]}")
            self.overlay_error_label.show()
        elif self._overlay_errors:
            first_err = next(iter(self._overlay_errors.values()))
            self.overlay_error_label.setText(f"✕ {first_err}")
            self.overlay_error_label.show()
        else:
            self.overlay_error_label.hide()

        if self.session is None:
            self.limitations_label.hide()
            self.status_label.setText(
                "Откройте локальный PDF-документ для просмотра или добавления текста."
            )
            set_widget_property(self.status_label, "status", "muted")
            return

        if self.session.limitations:
            self.limitations_label.setText("⚠ " + "\n⚠ ".join(self.session.limitations))
            self.limitations_label.show()
        else:
            self.limitations_label.hide()

        if self._overlay_errors:
            first_err = next(iter(self._overlay_errors.values()))
            self.status_label.setText(f"✕ {first_err}")
            set_widget_property(self.status_label, "status", "error")
        else:
            total_overlays = sum(len(pg.overlays) for pg in self.session.pages)
            src_name = self.session.sources[0].path.name
            self.status_label.setText(
                f"✓ Документ: {src_name} · страниц: {self.session.page_count} · текстовых блоков: {total_overlays}."
            )
            set_widget_property(self.status_label, "status", "ok")

        if self.last_exported_path is not None:
            self.open_exported_button.show()
            if self.is_dirty():
                self.open_exported_button.setText("Открыть ранний экспорт")
                self.open_exported_button.setToolTip(
                    f"Открыть более ранний файл ({self.last_exported_path.name})"
                )
            else:
                self.open_exported_button.setText("Открыть сохранённый файл")
                self.open_exported_button.setToolTip(f"Открыть {self.last_exported_path.name}")

    def _sync_ui_state(self) -> None:
        has_session = self.session is not None
        self.rotate_page_button.setEnabled(has_session and self.current_page_id is not None)
        self.select_tool_button.setEnabled(has_session)
        self.text_tool_button.setEnabled(has_session)
        self._sync_text_inspector()
        self._sync_status_and_errors()

    def save_document(self, *, close_on_success: bool = False) -> bool:
        if self.host is None or self._closed:
            return False
        self._flush_text_history()
        if self.session is None:
            self.host._pending_close_after_export = False
            self.host.show_error("Сначала откройте локальный PDF-документ.")
            return False
        if self.canvas.is_dragging:
            self.host._pending_close_after_export = False
            self.host.show_error(
                "Завершите перемещение или изменение рамки текста перед сохранением."
            )
            return False
        self._revalidate_all_overlays()
        if self._overlay_errors:
            self.host._pending_close_after_export = False
            self._sync_ui_state()
            self.stateChanged.emit()
            self.host.show_error(next(iter(self._overlay_errors.values())))
            return False
        for src in self.session.sources:
            if src.capabilities.blocking_reason is not None:
                self.host._pending_close_after_export = False
                self.host.show_error(src.capabilities.blocking_reason)
                return False

        snap: PdfSessionSnapshot = self.session.snapshot()
        saved_pages_candidate = snap.pages
        source_paths = tuple(src.path for _, src in snap.sources)
        default_stem = source_paths[0].stem if source_paths else "Документ"
        self._save_seq += 1
        save_seq = self._save_seq
        self.host._pending_close_after_export = close_on_success

        def validate_sources() -> None:
            if self.host is None:
                return
            for _, src in snap.sources:
                self.host.original_guard.validate_source(src.path, expected=src.fingerprint)

        def on_validated(_res) -> None:
            if self._closed or save_seq != self._save_seq or self.host is None:
                return
            selection = self.host.select_and_guard_save_target(
                title="Сохранить новый PDF",
                default_name=f"{default_stem}_edited.pdf",
                file_filter="PDF (*.pdf)",
                suffix=".pdf",
                extra_protected_paths=source_paths,
            )
            if selection is None:
                self.host._pending_close_after_export = False
                return
            target, overwrite = selection
            self.host._pending_close_after_export = close_on_success

            def do_export() -> Path:
                assert self.host is not None
                return export_edited_pdf(
                    snap,
                    target,
                    overwrite=overwrite,
                    worker=self.host.pdf_worker,
                    original_guard=self.host.original_guard,
                )

            def on_exported(saved_path: Path) -> None:
                if self._closed or self.host is None:
                    return
                if (
                    self.session is not None
                    and self.session.session_generation == snap.session_generation
                ):
                    self._saved_pages = saved_pages_candidate
                self.last_exported_path = saved_path
                self._sync_status_and_errors()
                self.stateChanged.emit()
                self.host.statusBar().showMessage(f"Сохранён новый PDF: {saved_path}")
                self.host.finish_workspace_export_close()

            def on_export_failed(message: str) -> None:
                if self.host is None:
                    return
                self.host._pending_close_after_export = False
                if not self._closed:
                    self.host.show_error(message)

            self.host.submit(do_export, on_exported, on_export_failed)

        def on_validate_failed(message: str) -> None:
            if self._closed or save_seq != self._save_seq or self.host is None:
                return
            self.host._pending_close_after_export = False
            self.host.show_error(message)

        self.host.statusBar().showMessage("Проверка исходного PDF перед сохранением…")
        self.host.submit(validate_sources, on_validated, on_validate_failed)
        return True

    def open_last_export(self) -> None:
        if self.last_exported_path is None or self.host is None:
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_exported_path.resolve()))):
            self.host.show_error("Не удалось открыть файл в системной программе.")
