"""Interactive PDF Editor Mode workspace (Mode 2) wired to T-10 engine and T-19 worker."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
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
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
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
from ..model import DEFAULT_HISTORY_MAX_BYTES, DEFAULT_HISTORY_MAX_ENTRIES
from ..pdf_editor import (
    INK_WIDTH_MAX_PT,
    INK_WIDTH_MIN_PT,
    PdfDocumentSession,
    PdfEncryptionStatus,
    PdfFormFieldState,
    PdfImageOverlay,
    PdfInkOverlay,
    PdfOverlay,
    PdfPageCoordinateAdapter,
    PdfPageState,
    PdfSessionSnapshot,
    PdfSource,
    PdfStampOverlay,
    PdfTextOverlay,
    PdfWhiteoutOverlay,
    _next_page_id,
    _next_session_generation,
    _next_source_id,
    build_page_form_fields,
    check_overlay_fit,
    create_upright_image_overlay,
    create_upright_stamp_overlay,
    create_upright_text_overlay,
    create_upright_whiteout_overlay,
    export_edited_pdf,
    load_png_signature_bytes,
    ordered_page_overlays,
    validate_overlay_for_page,
)
from ..pdf_worker import (
    DEFAULT_THUMBNAIL_BATCH_SIZE,
    ByteLRUCache,
    ExportEncryptionSpec,
    InspectPdfDetailedRequest,
    PdfDetailedInfo,
    PdfInvalidPasswordError,
    PdfPasswordRequiredError,
    PdfWorkerClient,
    RenderEditorPageRequest,
    ThumbnailBatchRequest,
    ThumbnailBatchResult,
)
from .editor import pixmap
from .icons import render_svg_icon
from .theme import ThemePalette, get_palette, set_widget_property
from .window import PdfWorkspaceBase

PDF_PAGE_IMAGE_CACHE_BYTES = 64 * 1024 * 1024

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


def _qpixmap_from_png_bytes(png_bytes: bytes) -> QPixmap:
    pm = QPixmap()
    pm.loadFromData(png_bytes, "PNG")
    return pm


def _page_image_bytes(pages: tuple[PdfPageState, ...]) -> dict[int, int]:
    retained: dict[int, int] = {}
    for page in pages:
        for ov in page.overlays:
            if isinstance(ov, PdfImageOverlay):
                retained[id(ov.png_bytes)] = len(ov.png_bytes)
    return retained


@dataclass(frozen=True)
class _PdfUndoEntry:
    pages: tuple[PdfPageState, ...]
    label: str = ""


class PdfUndoStack:
    """Bounded parametric Undo/Redo stack owned independently by PDF Editor mode."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_HISTORY_MAX_ENTRIES,
        max_history_bytes: int = DEFAULT_HISTORY_MAX_BYTES,
    ):
        self.max_entries = max(1, int(max_entries))
        self.max_history_bytes = max(0, int(max_history_bytes))
        self._entries: list[_PdfUndoEntry] = [_PdfUndoEntry(())]
        self._cursor = 0
        self.evicted_by_bytes = False

    def reset(self, pages: tuple[PdfPageState, ...]) -> None:
        self._entries = [_PdfUndoEntry(tuple(pages))]
        self._cursor = 0
        self.evicted_by_bytes = False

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

    @property
    def history_bytes(self) -> int:
        active_ids = set(_page_image_bytes(self.current))
        retained: dict[int, int] = {}
        for idx, entry in enumerate(self._entries):
            if idx == self._cursor:
                continue
            for img_id, nbytes in _page_image_bytes(entry.pages).items():
                if img_id not in active_ids:
                    retained[img_id] = nbytes
        return sum(retained.values())

    def _enforce_budgets(self) -> None:
        while self._cursor > self.max_entries:
            self._entries.pop(0)
            self._cursor -= 1
        while self.history_bytes > self.max_history_bytes:
            if self._cursor > 0:
                self._entries.pop(0)
                self._cursor -= 1
                self.evicted_by_bytes = True
            elif len(self._entries) - 1 > self._cursor:
                self._entries.pop()
                self.evicted_by_bytes = True
            else:
                break

    def push(self, pages: tuple[PdfPageState, ...], label: str = "") -> bool:
        snap = tuple(pages)
        if snap == self.current:
            return False
        del self._entries[self._cursor + 1 :]
        self._entries.append(_PdfUndoEntry(snap, label))
        self._cursor = len(self._entries) - 1
        self._enforce_budgets()
        return True

    def undo(self) -> tuple[tuple[PdfPageState, ...], str] | None:
        if not self.can_undo:
            return None
        label = self._entries[self._cursor].label
        self._cursor -= 1
        self._enforce_budgets()
        return self.current, label

    def redo(self) -> tuple[tuple[PdfPageState, ...], str] | None:
        if not self.can_redo:
            return None
        self._cursor += 1
        self._enforce_budgets()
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


def _visual_handle_scene_point(overlay: PdfOverlay, adapter: PdfPageCoordinateAdapter) -> QPointF:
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
    """Scene item rendering any ``PdfOverlay`` cleanly at ``1 scene unit = 1 unrotated pt``."""

    def __init__(
        self,
        overlay: PdfOverlay,
        *,
        selected: bool,
        invalid: bool,
        accent_color: QColor,
        adapter: PdfPageCoordinateAdapter,
        image_pixmap: QPixmap | None = None,
        z_value: float = 20.0,
    ):
        super().__init__()
        self.overlay = overlay
        self.selected = selected
        self.invalid = invalid
        self.accent_color = accent_color
        self.adapter = adapter
        self.image_pixmap = image_pixmap
        self.setPos(overlay.x_pt, overlay.y_pt)
        self.setZValue(z_value)

    def boundingRect(self) -> QRectF:
        return QRectF(-8.0, -8.0, self.overlay.width_pt + 16.0, self.overlay.height_pt + 16.0)

    def paint(self, painter: QPainter, option, widget=None):
        ov = self.overlay
        w, h = ov.width_pt, ov.height_pt
        box = QRectF(0.0, 0.0, w, h)

        if isinstance(ov, PdfWhiteoutOverlay):
            painter.save()
            painter.fillRect(box, QColor(ov.color_hex))
            if not self.selected and not self.invalid:
                hint_pen = QPen(QColor(148, 163, 184, 150), 1.0, Qt.PenStyle.DashLine)
                hint_pen.setCosmetic(True)
                painter.setPen(hint_pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(box)
            painter.restore()
            return

        if isinstance(ov, PdfTextOverlay):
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
        elif isinstance(ov, PdfStampOverlay):
            painter.save()
            painter.setOpacity(ov.opacity)
            painter.setPen(QColor(ov.color_hex))
            painter.setFont(_qfont_for_overlay(ov.font_family, ov.size_pt))
            flags = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap
            rot = ov.rotation_deg % 360
            if rot == 0:
                painter.drawText(QRectF(0.0, 0.0, w, h), flags, ov.label)
            elif rot == 90:
                painter.translate(0.0, h)
                painter.rotate(-90.0)
                painter.drawText(QRectF(0.0, 0.0, h, w), flags, ov.label)
            elif rot == 180:
                painter.translate(w, h)
                painter.rotate(180.0)
                painter.drawText(QRectF(0.0, 0.0, w, h), flags, ov.label)
            else:
                painter.translate(w, 0.0)
                painter.rotate(90.0)
                painter.drawText(QRectF(0.0, 0.0, h, w), flags, ov.label)
            painter.restore()
        elif isinstance(ov, PdfInkOverlay):
            painter.save()
            painter.setOpacity(ov.opacity)
            pen = QPen(
                QColor(ov.color_hex),
                ov.stroke_width_pt,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            for stroke in ov.strokes_pt:
                if len(stroke) == 1:
                    px, py = stroke[0]
                    radius = max(0.5, ov.stroke_width_pt / 2.0)
                    painter.setBrush(QColor(ov.color_hex))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawEllipse(QPointF(px - ov.x_pt, py - ov.y_pt), radius, radius)
                    painter.setPen(pen)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                else:
                    poly = QPolygonF([QPointF(px - ov.x_pt, py - ov.y_pt) for px, py in stroke])
                    painter.drawPolyline(poly)
            painter.restore()
        elif isinstance(ov, PdfImageOverlay):
            pm = (
                self.image_pixmap
                if self.image_pixmap is not None
                else _qpixmap_from_png_bytes(ov.png_bytes)
            )
            if not pm.isNull():
                painter.save()
                painter.setOpacity(ov.opacity)
                rot = ov.rotation_deg % 360
                src_rect = QRectF(pm.rect())
                if rot == 0:
                    painter.drawPixmap(QRectF(0.0, 0.0, w, h), pm, src_rect)
                elif rot == 90:
                    painter.translate(0.0, h)
                    painter.rotate(-90.0)
                    painter.drawPixmap(QRectF(0.0, 0.0, h, w), pm, src_rect)
                elif rot == 180:
                    painter.translate(w, h)
                    painter.rotate(180.0)
                    painter.drawPixmap(QRectF(0.0, 0.0, w, h), pm, src_rect)
                else:
                    painter.translate(w, 0.0)
                    painter.rotate(90.0)
                    painter.drawPixmap(QRectF(0.0, 0.0, h, w), pm, src_rect)
                painter.restore()

        if not self.selected and not self.invalid:
            pen = QPen(QColor(100, 116, 139, 90), 1.0, Qt.PenStyle.DotLine)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(box)


class _SelectionDecorItem(QGraphicsItem):
    """High-z selection/error outline and resize handle rendered above all page overlays."""

    def __init__(
        self,
        overlay: PdfOverlay,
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
        self.setZValue(110.0 if selected else 100.0)

    def boundingRect(self) -> QRectF:
        return QRectF(-8.0, -8.0, self.overlay.width_pt + 16.0, self.overlay.height_pt + 16.0)

    def paint(self, painter: QPainter, option, widget=None):
        ov = self.overlay
        box = QRectF(0.0, 0.0, ov.width_pt, ov.height_pt)
        if self.invalid:
            pen = QPen(QColor("#dc2626"), 1.5, Qt.PenStyle.DashLine)
        else:
            pen = QPen(self.accent_color, 1.5, Qt.PenStyle.SolidLine)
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


class PdfFormFieldItem(QGraphicsItem):
    """Scene highlight & live value preview for an ``AcroForm`` widget at ``1 scene unit = 1 pt``."""

    def __init__(
        self,
        field: PdfFormFieldState,
        *,
        selected: bool,
        accent_color: QColor,
        adapter: PdfPageCoordinateAdapter,
        z_value: float = 12.0,
    ):
        super().__init__()
        self.field = field
        self.selected = selected
        self.accent_color = accent_color
        self.adapter = adapter
        self.setPos(field.x_pt, field.y_pt)
        self.setZValue(z_value)

    def boundingRect(self) -> QRectF:
        return QRectF(-2.0, -2.0, self.field.width_pt + 4.0, self.field.height_pt + 4.0)

    def _draw_upright(self, painter: QPainter, draw_fn) -> None:
        w, h = self.field.width_pt, self.field.height_pt
        rot = self.adapter.effective_rotation % 360
        painter.save()
        if rot == 0:
            draw_fn(QRectF(0.0, 0.0, w, h))
        elif rot == 90:
            painter.translate(0.0, h)
            painter.rotate(-90.0)
            draw_fn(QRectF(0.0, 0.0, h, w))
        elif rot == 180:
            painter.translate(w, h)
            painter.rotate(180.0)
            draw_fn(QRectF(0.0, 0.0, w, h))
        else:
            painter.translate(w, 0.0)
            painter.rotate(90.0)
            draw_fn(QRectF(0.0, 0.0, h, w))
        painter.restore()

    def paint(self, painter: QPainter, option, widget=None):
        f = self.field
        box = QRectF(0.0, 0.0, f.width_pt, f.height_pt)
        painter.save()
        if f.editable and f.is_modified:
            painter.fillRect(box, QColor(255, 255, 255, 240))
            if f.field_kind == "checkbox":
                if f.is_checked:
                    sz = max(8.0, min(f.width_pt, f.height_pt) * 0.78)
                    painter.setPen(QColor("#111827"))
                    painter.setFont(_qfont_for_overlay("sans-bold", sz))
                    self._draw_upright(
                        painter,
                        lambda r: painter.drawText(r, Qt.AlignmentFlag.AlignCenter, "✓"),
                    )
            elif f.field_kind == "text" and f.value:
                rot = self.adapter.effective_rotation % 360
                disp_h = f.width_pt if rot in (90, 270) else f.height_pt
                sz = (
                    f.text_fontsize
                    if 5.0 <= f.text_fontsize <= 36.0
                    else max(8.0, min(14.0, disp_h * 0.55))
                )
                painter.setPen(QColor("#111827"))
                painter.setFont(_qfont_for_overlay("sans", sz))
                flags = (
                    Qt.AlignmentFlag.AlignLeft
                    | (
                        Qt.AlignmentFlag.AlignTop
                        if f.is_multiline
                        else Qt.AlignmentFlag.AlignVCenter
                    )
                    | Qt.TextFlag.TextWordWrap
                )
                self._draw_upright(
                    painter,
                    lambda r: painter.drawText(r.adjusted(2.0, 1.0, -2.0, -1.0), flags, f.value),
                )
        elif f.editable:
            painter.fillRect(box, QColor(37, 99, 235, 36))
        else:
            painter.fillRect(box, QColor(100, 116, 139, 28))

        if f.editable:
            pen = QPen(
                self.accent_color if self.selected else QColor(37, 99, 235, 195),
                1.8 if self.selected else 1.1,
                Qt.PenStyle.SolidLine,
            )
        else:
            pen = QPen(
                self.accent_color if self.selected else QColor(100, 116, 139, 175),
                1.5 if self.selected else 1.0,
                Qt.PenStyle.DashLine,
            )
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(box)
        painter.restore()


class PdfPageCanvas(QGraphicsView):
    """Interactive PDF page canvas in unrotated PDF points with separate rotation transform."""

    textPlaceRequested = Signal(float, float)
    whiteoutPlaceRequested = Signal(float, float, float, float)
    stampPlaceRequested = Signal(float, float)
    inkStrokeCompleted = Signal(object)
    overlaySelected = Signal(object)
    overlayEditRequested = Signal(str)
    overlayMovedOrResized = Signal(str, object, str)
    overlayDeleteRequested = Signal(str)
    formFieldSelected = Signal(object)
    formCheckboxToggled = Signal(str)
    formFieldEditRequested = Signal(str)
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
        self._overlays: list[PdfOverlay] = []
        self._form_fields: list[PdfFormFieldState] = []
        self._invalid_ids: set[str] = set()
        self.selected_overlay_id: str | None = None
        self.selected_form_field_id: str | None = None

        self._paper_item = None
        self._pixmap_item: QGraphicsPixmapItem | None = None
        self.overlay_items: dict[str, PdfOverlayItem] = {}
        self.form_field_items: dict[str, PdfFormFieldItem] = {}
        self._decor_items: list[_SelectionDecorItem] = []
        self._image_pixmaps: dict[tuple[str, int], QPixmap] = {}

        self._drag_kind: str | None = None
        self._drag_id: str | None = None
        self._drag_start_scene: QPointF | None = None
        self._drag_origin: PdfOverlay | None = None
        self._drag_current: PdfOverlay | None = None

        self._whiteout_start: QPointF | None = None
        self._whiteout_preview_item: QGraphicsRectItem | None = None
        self._ink_points: list[tuple[float, float]] | None = None
        self._ink_preview_item: QGraphicsPathItem | None = None
        self._ink_preview_color: str = "#111827"
        self._ink_preview_width: float = 2.0

    @property
    def is_dragging(self) -> bool:
        return (
            self._drag_id is not None
            or self._whiteout_start is not None
            or self._ink_points is not None
        )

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
        if mode not in ("select", "text", "whiteout", "stamp", "ink", "form"):
            raise ValueError(f"Unknown PDF tool mode: {mode!r}")
        if self.is_dragging:
            self.cancel_drag()
        self._tool_mode = mode
        if mode != "select":
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.viewport().setCursor(
                Qt.CursorShape.PointingHandCursor if mode == "form" else Qt.CursorShape.CrossCursor
            )
        else:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self.viewport().unsetCursor()

    def clear_page(self) -> None:
        self.cancel_drag(emit=False)
        self._adapter = None
        self._overlays = []
        self._form_fields = []
        self._invalid_ids.clear()
        self.selected_overlay_id = None
        self.selected_form_field_id = None
        self.overlay_items.clear()
        self.form_field_items.clear()
        self._decor_items.clear()
        self._image_pixmaps.clear()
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
        overlays: tuple[PdfOverlay, ...] | list[PdfOverlay],
        *,
        form_fields: tuple[PdfFormFieldState, ...] | list[PdfFormFieldState] = (),
        invalid_ids: set[str] | None = None,
        preserve_view: bool = False,
    ) -> None:
        self.cancel_drag(emit=False)
        prev_rot = self._adapter.effective_rotation if self._adapter is not None else None
        prev_h_val = self.horizontalScrollBar().value()
        prev_v_val = self.verticalScrollBar().value()
        prev_zoom = self._zoom
        prev_auto_fit = self.auto_fit

        self._adapter = adapter
        self._render_scale = float(render_scale)
        self._overlays = list(overlays)
        self._form_fields = list(form_fields)
        self._invalid_ids = set(invalid_ids or ())
        if self.selected_overlay_id is not None and all(
            ov.id != self.selected_overlay_id for ov in self._overlays
        ):
            self.selected_overlay_id = None
        if self.selected_form_field_id is not None and all(
            f.field_id != self.selected_form_field_id for f in self._form_fields
        ):
            self.selected_form_field_id = None

        w = adapter.unrotated_width_pt
        h = adapter.unrotated_height_pt
        self.overlay_items.clear()
        self.form_field_items.clear()
        self._decor_items.clear()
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
        overlays: tuple[PdfOverlay, ...] | list[PdfOverlay],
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

    def set_form_fields(
        self, form_fields: tuple[PdfFormFieldState, ...] | list[PdfFormFieldState]
    ) -> None:
        self._form_fields = list(form_fields)
        if self.selected_form_field_id is not None and all(
            f.field_id != self.selected_form_field_id for f in self._form_fields
        ):
            self.selected_form_field_id = None
        self._rebuild_overlay_items()

    def select_overlay(self, overlay_id: str | None, *, emit: bool = False) -> None:
        if overlay_id is not None and all(ov.id != overlay_id for ov in self._overlays):
            overlay_id = None
        cleared_form = False
        if overlay_id is not None and self.selected_form_field_id is not None:
            self.selected_form_field_id = None
            cleared_form = True
        if self.selected_overlay_id == overlay_id and not cleared_form:
            return
        self.selected_overlay_id = overlay_id
        self._rebuild_overlay_items()
        if emit:
            if cleared_form:
                self.formFieldSelected.emit(None)
            self.overlaySelected.emit(overlay_id)

    def select_form_field(self, field_id: str | None, *, emit: bool = False) -> None:
        if field_id is not None and all(f.field_id != field_id for f in self._form_fields):
            field_id = None
        cleared_overlay = False
        if field_id is not None and self.selected_overlay_id is not None:
            self.selected_overlay_id = None
            cleared_overlay = True
        if self.selected_form_field_id == field_id and not cleared_overlay:
            return
        self.selected_form_field_id = field_id
        self._rebuild_overlay_items()
        if emit:
            if cleared_overlay:
                self.overlaySelected.emit(None)
            self.formFieldSelected.emit(field_id)

    def _pixmap_for_overlay(self, overlay: PdfImageOverlay) -> QPixmap:
        key = (overlay.id, id(overlay.png_bytes))
        pm = self._image_pixmaps.get(key)
        if pm is None:
            pm = _qpixmap_from_png_bytes(overlay.png_bytes)
            self._image_pixmaps[key] = pm
        return pm

    def _rebuild_overlay_items(self) -> None:
        for item in self.overlay_items.values():
            if item.scene() is self.scene():
                self.scene().removeItem(item)
        self.overlay_items.clear()
        for fitem in self.form_field_items.values():
            if fitem.scene() is self.scene():
                self.scene().removeItem(fitem)
        self.form_field_items.clear()
        for decor in self._decor_items:
            if decor.scene() is self.scene():
                self.scene().removeItem(decor)
        self._decor_items.clear()

        if self._adapter is None:
            self._image_pixmaps.clear()
            return

        for fidx, field in enumerate(self._form_fields):
            fitem = PdfFormFieldItem(
                field,
                selected=(field.field_id == self.selected_form_field_id),
                accent_color=self._accent_color,
                adapter=self._adapter,
                z_value=12.0 + fidx * 0.001,
            )
            self.scene().addItem(fitem)
            self.form_field_items[field.field_id] = fitem

        active_img_keys = {
            (ov.id, id(ov.png_bytes)) for ov in self._overlays if isinstance(ov, PdfImageOverlay)
        }
        for stale_key in [k for k in self._image_pixmaps if k not in active_img_keys]:
            self._image_pixmaps.pop(stale_key, None)

        ordered = ordered_page_overlays(self._overlays)
        for idx, ov in enumerate(ordered):
            display_ov = (
                self._drag_current
                if self._drag_id == ov.id and self._drag_current is not None
                else ov
            )
            is_selected = display_ov.id == self.selected_overlay_id
            is_invalid = display_ov.id in self._invalid_ids
            base_z = 15.0 if isinstance(display_ov, PdfWhiteoutOverlay) else 20.0
            pm = (
                self._pixmap_for_overlay(display_ov)
                if isinstance(display_ov, PdfImageOverlay)
                else None
            )
            item = PdfOverlayItem(
                display_ov,
                selected=is_selected,
                invalid=is_invalid,
                accent_color=self._accent_color,
                adapter=self._adapter,
                image_pixmap=pm,
                z_value=base_z + idx * 0.001,
            )
            self.scene().addItem(item)
            self.overlay_items[display_ov.id] = item
            if is_selected or is_invalid:
                decor = _SelectionDecorItem(
                    display_ov,
                    selected=is_selected,
                    invalid=is_invalid,
                    accent_color=self._accent_color,
                    adapter=self._adapter,
                )
                self.scene().addItem(decor)
                self._decor_items.append(decor)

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

    def _hit_test_overlay(self, scene_pt: QPointF) -> PdfOverlay | None:
        pad = 3.0 / max(self._zoom, 0.25)
        for ov in reversed(ordered_page_overlays(self._overlays)):
            if (
                ov.x_pt - pad <= scene_pt.x() <= ov.x_pt + ov.width_pt + pad
                and ov.y_pt - pad <= scene_pt.y() <= ov.y_pt + ov.height_pt + pad
            ):
                return ov
        return None

    def _hit_test_form_field(self, scene_pt: QPointF) -> PdfFormFieldState | None:
        pad = 3.0 / max(self._zoom, 0.25)
        for field in reversed(self._form_fields):
            if (
                field.x_pt - pad <= scene_pt.x() <= field.x_pt + field.width_pt + pad
                and field.y_pt - pad <= scene_pt.y() <= field.y_pt + field.height_pt + pad
            ):
                return field
        return None

    def _is_on_resize_handle(self, viewport_pos: QPointF, overlay: PdfOverlay) -> bool:
        if self._adapter is None:
            return False
        handle_vp = QPointF(self.mapFromScene(_visual_handle_scene_point(overlay, self._adapter)))
        return hypot(viewport_pos.x() - handle_vp.x(), viewport_pos.y() - handle_vp.y()) <= 10.0

    def _clear_draft_previews(self) -> None:
        if self._whiteout_preview_item is not None:
            if self._whiteout_preview_item.scene() is self.scene():
                self.scene().removeItem(self._whiteout_preview_item)
            self._whiteout_preview_item = None
        if self._ink_preview_item is not None:
            if self._ink_preview_item.scene() is self.scene():
                self.scene().removeItem(self._ink_preview_item)
            self._ink_preview_item = None

    def cancel_drag(self, *, emit: bool = True) -> bool:
        was_active = self.is_dragging
        if not was_active:
            return False
        self._drag_kind = None
        self._drag_id = None
        self._drag_start_scene = None
        self._drag_origin = None
        self._drag_current = None
        self._whiteout_start = None
        self._ink_points = None
        self._clear_draft_previews()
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

    def _clamp_scene_point(self, scene_pt: QPointF) -> QPointF:
        assert self._adapter is not None
        return QPointF(
            max(0.0, min(float(scene_pt.x()), self._adapter.unrotated_width_pt)),
            max(0.0, min(float(scene_pt.y()), self._adapter.unrotated_height_pt)),
        )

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
            if self._tool_mode == "stamp":
                if 0.0 <= scene_pt.x() <= w and 0.0 <= scene_pt.y() <= h:
                    self.stampPlaceRequested.emit(float(scene_pt.x()), float(scene_pt.y()))
                event.accept()
                return
            if self._tool_mode == "whiteout":
                if 0.0 <= scene_pt.x() <= w and 0.0 <= scene_pt.y() <= h:
                    self._whiteout_start = QPointF(scene_pt.x(), scene_pt.y())
                    pen = QPen(self._accent_color, 1.25, Qt.PenStyle.DashLine)
                    pen.setCosmetic(True)
                    self._whiteout_preview_item = self.scene().addRect(
                        QRectF(self._whiteout_start, self._whiteout_start),
                        pen,
                        QColor("#ffffff"),
                    )
                    self._whiteout_preview_item.setZValue(120.0)
                    self.draftChanged.emit(True)
                event.accept()
                return
            if self._tool_mode == "ink":
                if 0.0 <= scene_pt.x() <= w and 0.0 <= scene_pt.y() <= h:
                    p = (round(float(scene_pt.x()), 2), round(float(scene_pt.y()), 2))
                    self._ink_points = [p]
                    path = QPainterPath(QPointF(*p))
                    pen = QPen(
                        QColor(self._ink_preview_color),
                        self._ink_preview_width,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin,
                    )
                    self._ink_preview_item = self.scene().addPath(path, pen)
                    self._ink_preview_item.setZValue(120.0)
                    self.draftChanged.emit(True)
                event.accept()
                return
            if self._tool_mode == "form":
                hit_field = self._hit_test_form_field(scene_pt)
                if hit_field is not None:
                    self.select_form_field(hit_field.field_id, emit=True)
                    if hit_field.field_kind == "checkbox" and hit_field.editable:
                        self.formCheckboxToggled.emit(hit_field.field_id)
                    elif hit_field.field_kind == "text" and hit_field.editable:
                        self.formFieldEditRequested.emit(hit_field.field_id)
                elif self.selected_form_field_id is not None:
                    self.select_form_field(None, emit=True)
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

            hit_field = self._hit_test_form_field(scene_pt)
            if hit_field is not None:
                self.select_form_field(hit_field.field_id, emit=True)
                if hit_field.field_kind == "checkbox" and hit_field.editable:
                    self.formCheckboxToggled.emit(hit_field.field_id)
                elif hit_field.field_kind == "text" and hit_field.editable:
                    self.formFieldEditRequested.emit(hit_field.field_id)
                event.accept()
                return

            if self.selected_overlay_id is not None:
                self.select_overlay(None, emit=True)
            if self.selected_form_field_id is not None:
                self.select_form_field(None, emit=True)

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._adapter is not None and self._whiteout_start is not None:
            clamped = self._clamp_scene_point(self.mapToScene(event.position().toPoint()))
            if self._whiteout_preview_item is not None:
                self._whiteout_preview_item.setRect(
                    QRectF(self._whiteout_start, clamped).normalized()
                )
            event.accept()
            return

        if self._adapter is not None and self._ink_points is not None:
            clamped = self._clamp_scene_point(self.mapToScene(event.position().toPoint()))
            pt = (round(float(clamped.x()), 2), round(float(clamped.y()), 2))
            if pt != self._ink_points[-1]:
                self._ink_points.append(pt)
                if self._ink_preview_item is not None:
                    path = self._ink_preview_item.path()
                    path.lineTo(QPointF(*pt))
                    self._ink_preview_item.setPath(path)
            event.accept()
            return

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
                if isinstance(orig, PdfInkOverlay):
                    min_x, min_y, max_x, max_y = orig.raw_bounds_pt
                    cdx = max(-min_x, min(dx, w - max_x))
                    cdy = max(-min_y, min(dy, h - max_y))
                    self._drag_current = orig.translated(cdx, cdy)
                else:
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
                if isinstance(orig, PdfWhiteoutOverlay):
                    min_dw, min_dh = 10.0, 8.0
                elif isinstance(orig, PdfStampOverlay):
                    min_dw, min_dh = 16.0, 16.0
                elif isinstance(orig, (PdfInkOverlay, PdfImageOverlay)):
                    min_dw, min_dh = 16.0, 12.0
                else:
                    min_dw, min_dh = 24.0, 18.0

                new_dx1 = max(disp_orig[0] + min_dw, min(cur_disp[0], disp_w))
                new_dy1 = max(disp_orig[1] + min_dh, min(cur_disp[1], disp_h))
                if isinstance(orig, PdfImageOverlay):
                    old_dw = max(disp_orig[2] - disp_orig[0], 1e-6)
                    old_dh = max(disp_orig[3] - disp_orig[1], 1e-6)
                    max_scale_x = (disp_w - disp_orig[0]) / old_dw
                    max_scale_y = (disp_h - disp_orig[1]) / old_dh
                    min_scale = max(min_dw / old_dw, min_dh / old_dh)
                    cand_scale = min(
                        (new_dx1 - disp_orig[0]) / old_dw, (new_dy1 - disp_orig[1]) / old_dh
                    )
                    scale = max(min_scale, min(cand_scale, max_scale_x, max_scale_y))
                    new_dx1 = min(disp_w, disp_orig[0] + old_dw * scale)
                    new_dy1 = min(disp_h, disp_orig[1] + old_dh * scale)

                new_unrot = self._adapter.display_to_unrotated_rect(
                    (disp_orig[0], disp_orig[1], new_dx1, new_dy1)
                )
                nw = round(max(1.0, new_unrot[2] - new_unrot[0]), 2)
                nh = round(max(1.0, new_unrot[3] - new_unrot[1]), 2)
                if isinstance(orig, PdfInkOverlay):
                    self._drag_current = orig.scaled_to_rect(
                        round(new_unrot[0], 2),
                        round(new_unrot[1], 2),
                        nw,
                        nh,
                    )
                elif isinstance(orig, PdfStampOverlay):
                    old_dh = max(disp_orig[3] - disp_orig[1], 1e-6)
                    new_dh = new_dy1 - disp_orig[1]
                    scaled_pt = round(
                        max(
                            FONT_SIZE_MIN_PT,
                            min(FONT_SIZE_MAX_PT, orig.size_pt * (new_dh / old_dh)),
                        ),
                        1,
                    )
                    self._drag_current = replace(
                        orig,
                        x_pt=round(new_unrot[0], 2),
                        y_pt=round(new_unrot[1], 2),
                        width_pt=nw,
                        height_pt=nh,
                        size_pt=scaled_pt,
                    )
                else:
                    self._drag_current = replace(
                        orig,
                        x_pt=round(new_unrot[0], 2),
                        y_pt=round(new_unrot[1], 2),
                        width_pt=nw,
                        height_pt=nh,
                    )
            self._rebuild_overlay_items()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._whiteout_start is not None:
            end_pt = self._clamp_scene_point(self.mapToScene(event.position().toPoint()))
            rect = QRectF(self._whiteout_start, end_pt).normalized()
            self._whiteout_start = None
            self._clear_draft_previews()
            self.draftChanged.emit(False)
            self.whiteoutPlaceRequested.emit(
                round(rect.left(), 2),
                round(rect.top(), 2),
                round(rect.right(), 2),
                round(rect.bottom(), 2),
            )
            event.accept()
            return

        if event.button() == Qt.MouseButton.LeftButton and self._ink_points is not None:
            clamped = self._clamp_scene_point(self.mapToScene(event.position().toPoint()))
            end_pt = (round(float(clamped.x()), 2), round(float(clamped.y()), 2))
            if end_pt != self._ink_points[-1]:
                self._ink_points.append(end_pt)
            captured = tuple(self._ink_points)
            self._ink_points = None
            self._clear_draft_previews()
            self.draftChanged.emit(False)
            self.inkStrokeCompleted.emit(captured)
            event.accept()
            return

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
                    "Перемещение элемента в PDF"
                    if drag_kind == "move"
                    else "Изменение рамки элемента в PDF"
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
            hit_field = self._hit_test_form_field(scene_pt)
            if hit_field is not None:
                self.select_form_field(hit_field.field_id, emit=True)
                if hit_field.editable and hit_field.field_kind == "text":
                    self.formFieldEditRequested.emit(hit_field.field_id)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self.cancel_drag():
                event.accept()
                return
            if self._tool_mode != "select":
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


class _SignaturePadWidget(QWidget):
    """In-memory freehand stroke capture surface (no automatic smoothing or disk storage)."""

    strokesChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(360, 150)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.strokes: list[list[tuple[float, float]]] = []
        self._active_stroke: list[tuple[float, float]] | None = None
        self.stroke_color: str = "#111827"
        self.stroke_width_pt: float = 2.0

    def clear(self) -> None:
        self.strokes.clear()
        self._active_stroke = None
        self.update()
        self.strokesChanged.emit()

    def _clamped_pos(self, pos: QPointF) -> tuple[float, float]:
        x = max(2.0, min(float(pos.x()), float(max(4, self.width() - 2))))
        y = max(2.0, min(float(pos.y()), float(max(4, self.height() - 2))))
        return (round(x, 2), round(y, 2))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._active_stroke = [self._clamped_pos(event.position())]
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._active_stroke is not None:
            pt = self._clamped_pos(event.position())
            if pt != self._active_stroke[-1]:
                self._active_stroke.append(pt)
                self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._active_stroke is not None:
            pt = self._clamped_pos(event.position())
            if pt != self._active_stroke[-1]:
                self._active_stroke.append(pt)
            self.strokes.append(self._active_stroke)
            self._active_stroke = None
            self.update()
            self.strokesChanged.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        painter.setPen(QPen(QColor("#cbd5e1"), 1.0))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))

        pen = QPen(
            QColor(self.stroke_color),
            self.stroke_width_pt,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        all_strokes = list(self.strokes)
        if self._active_stroke is not None:
            all_strokes.append(self._active_stroke)
        for stroke in all_strokes:
            if len(stroke) == 1:
                px, py = stroke[0]
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(self.stroke_color))
                r = max(1.0, self.stroke_width_pt / 2.0)
                painter.drawEllipse(QPointF(px, py), r, r)
            else:
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPolyline(QPolygonF([QPointF(px, py) for px, py in stroke]))
        painter.end()


class SignaturePadDialog(QDialog):
    """Modal Russian dialog for capturing multi-stroke freehand signatures in memory."""

    def __init__(self, parent=None, *, color_hex: str = "#111827", stroke_width: float = 2.0):
        super().__init__(parent)
        self.setWindowTitle("Подпись от руки")
        self.setModal(True)
        self._color_hex = color_hex

        layout = QVBoxLayout(self)
        notice = QLabel(
            "Визуальная подпись не является криптографической электронной подписью. "
            "Штрихи хранятся только в памяти документа и не сохраняются автоматически."
        )
        notice.setWordWrap(True)
        set_widget_property(notice, "status", "muted")
        layout.addWidget(notice)

        self.pad = _SignaturePadWidget(self)
        self.pad.stroke_color = color_hex
        self.pad.stroke_width_pt = float(stroke_width)
        self.pad.setAccessibleName("Поле для рисования подписи от руки")
        layout.addWidget(self.pad, 1)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Толщина"))
        self.stroke_width_spin = QDoubleSpinBox()
        self.stroke_width_spin.setRange(INK_WIDTH_MIN_PT, 12.0)
        self.stroke_width_spin.setSingleStep(0.5)
        self.stroke_width_spin.setDecimals(1)
        self.stroke_width_spin.setSuffix(" pt")
        self.stroke_width_spin.setValue(float(stroke_width))
        self.stroke_width_spin.valueChanged.connect(self._on_width_changed)
        controls.addWidget(self.stroke_width_spin)

        self.color_button = QPushButton(color_hex)
        set_widget_property(self.color_button, "variant", "secondary")
        self.color_button.clicked.connect(self._pick_color)
        controls.addWidget(self.color_button)

        self.clear_button = QPushButton("Очистить")
        set_widget_property(self.clear_button, "variant", "secondary")
        self.clear_button.clicked.connect(self.pad.clear)
        controls.addWidget(self.clear_button)
        controls.addStretch()

        self.cancel_button = QPushButton("Отмена")
        set_widget_property(self.cancel_button, "variant", "secondary")
        self.cancel_button.clicked.connect(self.reject)
        controls.addWidget(self.cancel_button)

        self.accept_button = QPushButton("Вставить подпись")
        set_widget_property(self.accept_button, "variant", "primary")
        self.accept_button.setEnabled(False)
        self.accept_button.clicked.connect(self.accept)
        controls.addWidget(self.accept_button)
        layout.addLayout(controls)

        self.pad.strokesChanged.connect(
            lambda: self.accept_button.setEnabled(bool(self.pad.strokes))
        )

    def _on_width_changed(self, value: float) -> None:
        self.pad.stroke_width_pt = float(value)
        self.pad.update()

    def _pick_color(self) -> None:
        picked = QColorDialog.getColor(QColor(self._color_hex), self, "Цвет подписи")
        if picked.isValid():
            self._color_hex = picked.name()
            self.pad.stroke_color = self._color_hex
            self.color_button.setText(self._color_hex)
            self.pad.update()

    @property
    def strokes_tuple(self) -> tuple[tuple[tuple[float, float], ...], ...]:
        return tuple(tuple(stroke) for stroke in self.pad.strokes if stroke)

    @property
    def selected_color(self) -> str:
        return self._color_hex

    @property
    def selected_width(self) -> float:
        return float(self.stroke_width_spin.value())


class PdfPasswordDialog(QDialog):
    """Modal password prompt for encrypted PDFs; clears line-edit buffers upon closing."""

    def __init__(
        self,
        parent=None,
        *,
        filename: str,
        reason: str,
        error_text: str = "",
        owner_mode: bool = False,
    ):
        super().__init__(parent)
        self._captured_password: str = ""
        title = "Пароль владельца PDF" if owner_mode else "Открытие защищённого PDF"
        self.setWindowTitle(title)
        self.setMinimumWidth(380)

        layout = QVBoxLayout(self)
        header = QLabel(f"Файл: {filename}\n{reason}")
        header.setWordWrap(True)
        layout.addWidget(header)

        self.error_label = QLabel(error_text)
        self.error_label.setWordWrap(True)
        set_widget_property(self.error_label, "status", "error")
        self.error_label.setVisible(bool(error_text))
        layout.addWidget(self.error_label)

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Введите пароль (в памяти только на время сеанса)…")
        self.password_edit.setAccessibleName("Поле ввода пароля PDF")
        layout.addWidget(self.password_edit)

        self.show_password_checkbox = QCheckBox("Показать пароль")
        self.show_password_checkbox.toggled.connect(self._on_toggle_echo)
        layout.addWidget(self.show_password_checkbox)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Разблокировать" if owner_mode else "Открыть")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.password_edit.setFocus()

    def _on_toggle_echo(self, visible: bool) -> None:
        self.password_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        )

    def accept(self) -> None:
        self._captured_password = self.password_edit.text()
        self.password_edit.clear()
        super().accept()

    def reject(self) -> None:
        self._captured_password = ""
        self.password_edit.clear()
        super().reject()

    def done(self, result: int) -> None:
        self.password_edit.clear()
        super().done(result)

    def password(self) -> str:
        return self._captured_password


class PdfEncryptionPolicyDialog(QDialog):
    """Explicit export encryption policy dialog for encrypted or merged PDFs."""

    def __init__(self, parent=None, *, status: PdfEncryptionStatus):
        super().__init__(parent)
        self._captured_policy: ExportEncryptionSpec | None = None
        self.setWindowTitle("Параметры шифрования при сохранении")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        sources_list = ", ".join(status.encrypted_source_names) or "PDF"
        desc_text = "; ".join(status.encryption_descriptions) or "Шифрование PDF"
        summary = QLabel(
            f"Защищённые источники: {sources_list}\n"
            f"Тип защиты: {desc_text}\n"
            "Выберите политику шифрования для нового PDF-файла:"
        )
        summary.setWordWrap(True)
        layout.addWidget(summary)

        self.retain_radio = QRadioButton("Сохранить исходную защиту (пароль и шифрование)")
        self.decrypt_radio = QRadioButton("Сохранить без пароля (снять защиту)")
        self.new_password_radio = QRadioButton("Задать новый пароль (AES-256)")
        layout.addWidget(self.retain_radio)
        layout.addWidget(self.decrypt_radio)
        layout.addWidget(self.new_password_radio)

        if not status.single_encrypted:
            self.retain_radio.setEnabled(False)
            note = QLabel(
                "Сохранение исходной защиты недоступно при объединении нескольких PDF — "
                "выберите снятие защиты или задайте новый пароль."
            )
            note.setWordWrap(True)
            set_widget_property(note, "status", "muted")
            layout.addWidget(note)
            self.decrypt_radio.setChecked(True)
        else:
            self.retain_radio.setChecked(True)

        pw_box = QWidget()
        pw_form = QFormLayout(pw_box)
        pw_form.setContentsMargins(18, 2, 0, 2)
        self.new_pw_edit = QLineEdit()
        self.new_pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.new_pw_edit.setPlaceholderText("Новый пароль пользователя")
        self.new_pw_edit.setAccessibleName("Новый пароль PDF")
        self.confirm_pw_edit = QLineEdit()
        self.confirm_pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_pw_edit.setPlaceholderText("Повторите пароль")
        self.confirm_pw_edit.setAccessibleName("Подтверждение нового пароля PDF")
        self.show_pw_checkbox = QCheckBox("Показать пароли")
        self.show_pw_checkbox.toggled.connect(self._on_toggle_echo)
        pw_form.addRow("Пароль:", self.new_pw_edit)
        pw_form.addRow("Повтор:", self.confirm_pw_edit)
        pw_form.addRow("", self.show_pw_checkbox)
        layout.addWidget(pw_box)

        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        set_widget_property(self.error_label, "status", "error")
        self.error_label.hide()
        layout.addWidget(self.error_label)

        for radio in (self.retain_radio, self.decrypt_radio, self.new_password_radio):
            radio.toggled.connect(self._sync_inputs)
        self._sync_inputs()

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Продолжить")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_toggle_echo(self, visible: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        self.new_pw_edit.setEchoMode(mode)
        self.confirm_pw_edit.setEchoMode(mode)

    def _sync_inputs(self) -> None:
        enabled = self.new_password_radio.isChecked()
        self.new_pw_edit.setEnabled(enabled)
        self.confirm_pw_edit.setEnabled(enabled)
        self.show_pw_checkbox.setEnabled(enabled)
        if not enabled:
            self.error_label.hide()

    def _clear_inputs(self) -> None:
        self.new_pw_edit.clear()
        self.confirm_pw_edit.clear()

    def accept(self) -> None:
        if self.retain_radio.isChecked():
            self._captured_policy = ExportEncryptionSpec(mode="retain")
        elif self.decrypt_radio.isChecked():
            self._captured_policy = ExportEncryptionSpec(mode="decrypt")
        else:
            pw1 = self.new_pw_edit.text()
            pw2 = self.confirm_pw_edit.text()
            if not pw1:
                self.error_label.setText("Введите непустой пароль для защиты PDF.")
                self.error_label.show()
                return
            if pw1 != pw2:
                self.error_label.setText("Пароли не совпадают.")
                self.error_label.show()
                return
            self._captured_policy = ExportEncryptionSpec(
                mode="new_password",
                user_pw=pw1,
                owner_pw=pw1,
                algorithm="aes256",
            )
        self._clear_inputs()
        super().accept()

    def reject(self) -> None:
        self._captured_policy = None
        self._clear_inputs()
        super().reject()

    def done(self, result: int) -> None:
        self._clear_inputs()
        super().done(result)

    def selected_policy(self) -> ExportEncryptionSpec | None:
        return self._captured_policy


class PdfEditorWidget(PdfWorkspaceBase):
    """Mode 2 («Редактор PDF») interactive workspace backed by T-10 engine and T-19 worker."""

    is_placeholder: bool = False
    mode_label: str = "Редактор PDF"

    def __init__(
        self,
        parent=None,
        *,
        render_scale: float = 1.5,
        page_cache_bytes: int = PDF_PAGE_IMAGE_CACHE_BYTES,
    ):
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
        self._form_text_dirty_for_history = False
        self._active_stamp_kind = "check"
        self._date_provider = date.today
        self._page_images = ByteLRUCache(page_cache_bytes)
        self._page_thumbnails: dict[tuple[str, int], QPixmap] = {}
        self._confirmed_warning_keys: set[tuple[str, ...]] = set()
        self._overlay_errors: dict[str, str] = {}
        self._draft_text_overrides: dict[str, str] = {}
        self._themed_buttons: list[tuple[QPushButton, str, str]] = []

        self._text_commit_timer = QTimer(self)
        self._text_commit_timer.setSingleShot(True)
        self._text_commit_timer.setInterval(300)
        self._text_commit_timer.timeout.connect(self._flush_text_history)

        self._form_text_commit_timer = QTimer(self)
        self._form_text_commit_timer.setSingleShot(True)
        self._form_text_commit_timer.setInterval(300)
        self._form_text_commit_timer.timeout.connect(self._flush_form_text_history)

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
        self.pages_list.setMovement(QListView.Movement.Snap)
        self.pages_list.setDragEnabled(True)
        self.pages_list.setAcceptDrops(True)
        self.pages_list.setDropIndicatorShown(True)
        self.pages_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.pages_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.pages_list.setWordWrap(True)
        self.pages_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.pages_list.currentRowChanged.connect(self._on_page_row_changed)
        self.pages_list.model().rowsMoved.connect(self._on_page_rows_moved)
        left_layout.addWidget(self.pages_list, 1)
        self.open_pdf_button = self._make_button(
            "Открыть PDF",
            self.open_document,
            variant="secondary",
            icon_name="add_files",
            tooltip="Открыть локальный PDF-файл (Ctrl+O)",
        )
        left_layout.addWidget(self.open_pdf_button)
        self.merge_pdf_button = self._make_button(
            "Добавить PDF",
            self.merge_document,
            variant="secondary",
            icon_name="add_files",
            tooltip="Добавить страницы из другого локального PDF в конец документа",
        )
        left_layout.addWidget(self.merge_pdf_button)
        order_row = QHBoxLayout()
        order_row.setSpacing(4)
        self.page_up_button = self._make_button(
            "Выше",
            lambda: self.move_current_page(-1),
            variant="secondary",
            icon_name="move_up",
            tooltip="Переместить выбранную страницу ближе к началу документа",
        )
        self.page_down_button = self._make_button(
            "Ниже",
            lambda: self.move_current_page(1),
            variant="secondary",
            icon_name="move_down",
            tooltip="Переместить выбранную страницу ближе к концу документа",
        )
        order_row.addWidget(self.page_up_button, 1)
        order_row.addWidget(self.page_down_button, 1)
        left_layout.addLayout(order_row)
        self.rotate_page_button = self._make_button(
            "Повернуть страницу на 90°",
            self.rotate_current_page,
            variant="secondary",
            icon_name="rotate",
            tooltip="Повернуть текущую страницу на 90° по часовой стрелке",
        )
        left_layout.addWidget(self.rotate_page_button)
        self.delete_page_button = self._make_button(
            "Удалить стр.",
            self.delete_current_page,
            variant="danger",
            icon_name="remove",
            tooltip="Удалить выбранную страницу (исходный файл не изменяется)",
        )
        left_layout.addWidget(self.delete_page_button)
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
            tooltip="Выделение и перемещение элементов (Esc)",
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
        self.whiteout_tool_button = self._make_button(
            "Замазка",
            lambda: self.set_tool("whiteout"),
            variant="secondary",
            icon_name="whiteout",
            tooltip="Выделите область на странице, чтобы визуально перекрыть её замазкой",
        )
        self.whiteout_tool_button.setCheckable(True)
        tools.addWidget(self.whiteout_tool_button)
        self.stamp_tool_button = self._make_button(
            "Штамп",
            lambda: self.set_tool("stamp"),
            variant="secondary",
            icon_name="stamp",
            tooltip="Щёлкните по странице, чтобы поставить выбранный штамп (✓, ✕, дата)",
        )
        self.stamp_tool_button.setCheckable(True)
        tools.addWidget(self.stamp_tool_button)
        self.ink_tool_button = self._make_button(
            "Подпись от руки",
            lambda: self.set_tool("ink"),
            variant="secondary",
            icon_name="signature",
            tooltip="Проведите подпись прямо на странице (сохраняются точные штрихи)",
        )
        self.ink_tool_button.setCheckable(True)
        tools.addWidget(self.ink_tool_button)
        self.form_tool_button = self._make_button(
            "Поля формы",
            lambda: self.set_tool("form"),
            variant="secondary",
            icon_name="form",
            tooltip="Выбор и заполнение обнаруженных полей формы PDF (AcroForm)",
        )
        self.form_tool_button.setCheckable(True)
        tools.addWidget(self.form_tool_button)
        tools.addStretch()
        center_layout.addLayout(tools)

        self.canvas = PdfPageCanvas(self)
        self.canvas.setAccessibleName("Страница открытого PDF-документа")
        self.canvas.textPlaceRequested.connect(self.place_text_at)
        self.canvas.whiteoutPlaceRequested.connect(self.place_whiteout_rect)
        self.canvas.stampPlaceRequested.connect(self.place_stamp_at)
        self.canvas.inkStrokeCompleted.connect(self._on_canvas_ink_completed)
        self.canvas.overlaySelected.connect(self._on_canvas_overlay_selected)
        self.canvas.overlayEditRequested.connect(self._focus_text_editor)
        self.canvas.overlayMovedOrResized.connect(self._on_overlay_moved_or_resized)
        self.canvas.overlayDeleteRequested.connect(self.delete_overlay)
        self.canvas.formFieldSelected.connect(self._on_canvas_form_field_selected)
        self.canvas.formCheckboxToggled.connect(self.toggle_form_checkbox)
        self.canvas.formFieldEditRequested.connect(self._focus_form_text_editor)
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
            "Инструменты: «Текст», «Замазка», «Штамп», «Подпись от руки» и загрузка PNG-подписи. "
            "Перетащите рамку или правый нижний маркер; Delete — удалить выбранный элемент."
        )
        hint.setWordWrap(True)
        set_widget_property(hint, "status", "muted")
        center_layout.addWidget(hint)
        splitter.addWidget(center)

        # Right pane: quick tools, contextual inspector & save status
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(4, 0, 2, 0)

        self.limitations_label = QLabel()
        self.limitations_label.setWordWrap(True)
        set_widget_property(self.limitations_label, "status", "warning")
        self.limitations_label.hide()
        controls_layout.addWidget(self.limitations_label)

        self.unlock_owner_button = self._make_button(
            "Ввести пароль владельца…",
            self.prompt_owner_unlock,
            variant="secondary",
            icon_name="lock",
            tooltip="Разблокировать изменение и сохранение защищённого PDF с помощью пароля владельца",
        )
        self.unlock_owner_button.hide()
        controls_layout.addWidget(self.unlock_owner_button)

        self.tools_group = QGroupBox("Штампы, замазка и подписи")
        tools_panel_layout = QVBoxLayout(self.tools_group)
        stamps_row = QHBoxLayout()
        self.stamp_check_button = self._make_button(
            "✓",
            lambda: self.activate_stamp_preset("check"),
            variant="secondary",
            tooltip="Выбрать штамп «✓» и кликнуть по странице",
            accessible_name="Быстрый штамп галочка",
        )
        self.stamp_cross_button = self._make_button(
            "✕",
            lambda: self.activate_stamp_preset("cross"),
            variant="secondary",
            tooltip="Выбрать штамп «✕» и кликнуть по странице",
            accessible_name="Быстрый штамп крестик",
        )
        self.stamp_date_button = self._make_button(
            "Дата",
            lambda: self.activate_stamp_preset("date"),
            variant="secondary",
            tooltip="Выбрать штамп текущей даты ДД.ММ.ГГГГ и кликнуть по странице",
            accessible_name="Быстрый штамп дата",
        )
        stamps_row.addWidget(self.stamp_check_button)
        stamps_row.addWidget(self.stamp_cross_button)
        stamps_row.addWidget(self.stamp_date_button)
        tools_panel_layout.addLayout(stamps_row)

        custom_stamp_row = QHBoxLayout()
        self.custom_stamp_edit = QLineEdit("Согласовано")
        self.custom_stamp_edit.setAccessibleName("Текст пользовательского штампа")
        self.custom_stamp_edit.setPlaceholderText("Текст штампа…")
        self.stamp_custom_button = self._make_button(
            "Свой штамп",
            lambda: self.activate_stamp_preset("custom", self.custom_stamp_edit.text()),
            variant="secondary",
            tooltip="Выбрать собственный штамп и кликнуть по странице",
        )
        custom_stamp_row.addWidget(self.custom_stamp_edit, 1)
        custom_stamp_row.addWidget(self.stamp_custom_button)
        tools_panel_layout.addLayout(custom_stamp_row)

        self.signature_pad_button = self._make_button(
            "Окно подписи…",
            self.open_signature_pad,
            variant="secondary",
            icon_name="signature",
            tooltip="Открыть окно для многоштриховой подписи от руки",
        )
        tools_panel_layout.addWidget(self.signature_pad_button)

        self.insert_png_signature_button = self._make_button(
            "Вставить скан подписи (PNG)",
            self.open_png_signature_dialog,
            variant="secondary",
            icon_name="image_signature",
            tooltip="Вставить прозрачный PNG-файл подписи только в текущий документ",
        )
        tools_panel_layout.addWidget(self.insert_png_signature_button)

        self.whiteout_notice_label = QLabel(
            "⚠ Замазка скрывает область визуально, но не удаляет данные из PDF."
        )
        self.whiteout_notice_label.setWordWrap(True)
        set_widget_property(self.whiteout_notice_label, "status", "muted")
        tools_panel_layout.addWidget(self.whiteout_notice_label)

        self.signature_notice_label = QLabel(
            "ℹ Визуальная подпись не является цифровой электронной подписью. "
            "Штрихи и PNG-файлы не сохраняются автоматически между сеансами."
        )
        self.signature_notice_label.setWordWrap(True)
        set_widget_property(self.signature_notice_label, "status", "muted")
        tools_panel_layout.addWidget(self.signature_notice_label)
        controls_layout.addWidget(self.tools_group)

        self.text_group = QGroupBox("Свойства элемента PDF")
        text_form = QFormLayout(self.text_group)
        self.text_edit = QPlainTextEdit()
        self.text_edit.setAccessibleName("Текст выбранного блока PDF")
        self.text_edit.setPlaceholderText(
            "Выберите элемент на странице или добавьте текст, штамп, замазку или подпись…"
        )
        self.text_edit.setMaximumHeight(84)
        self.text_edit.installEventFilter(self)
        text_form.addRow("Текст / штамп", self.text_edit)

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
        self.size_spin.setAccessibleName("Размер шрифта или штампа в пунктах")
        text_form.addRow("Размер", self.size_spin)

        self.stroke_width_spin = QDoubleSpinBox()
        self.stroke_width_spin.setRange(INK_WIDTH_MIN_PT, INK_WIDTH_MAX_PT)
        self.stroke_width_spin.setSingleStep(0.5)
        self.stroke_width_spin.setDecimals(1)
        self.stroke_width_spin.setSuffix(" pt")
        self.stroke_width_spin.setValue(2.0)
        self.stroke_width_spin.setKeyboardTracking(False)
        self.stroke_width_spin.setAccessibleName("Толщина линии подписи")
        text_form.addRow("Толщина линии", self.stroke_width_spin)

        self.opacity_spin = QDoubleSpinBox()
        self.opacity_spin.setRange(5.0, 100.0)
        self.opacity_spin.setDecimals(0)
        self.opacity_spin.setSuffix(" %")
        self.opacity_spin.setValue(100.0)
        self.opacity_spin.setKeyboardTracking(False)
        self.opacity_spin.setAccessibleName("Непрозрачность элемента")
        text_form.addRow("Прозрачность", self.opacity_spin)

        self.color_button = self._make_button(
            "#111827",
            self._pick_color,
            variant="secondary",
            tooltip="Выбрать цвет текста, штампа, замазки или подписи",
            accessible_name="Цвет элемента PDF",
        )
        text_form.addRow("Цвет", self.color_button)

        self.delete_button = self._make_button(
            "Удалить элемент",
            self.delete_selected_overlay,
            variant="danger",
            icon_name="remove",
            tooltip="Удалить выбранный элемент (Delete)",
        )
        text_form.addRow(self.delete_button)

        self.overlay_error_label = QLabel()
        self.overlay_error_label.setWordWrap(True)
        set_widget_property(self.overlay_error_label, "status", "error")
        self.overlay_error_label.hide()
        text_form.addRow(self.overlay_error_label)
        controls_layout.addWidget(self.text_group)

        self.form_group = QGroupBox("Поля формы (AcroForm)")
        form_layout = QVBoxLayout(self.form_group)
        self.form_summary_label = QLabel("Поля формы не обнаружены.")
        self.form_summary_label.setWordWrap(True)
        set_widget_property(self.form_summary_label, "status", "muted")
        form_layout.addWidget(self.form_summary_label)

        self.form_field_combo = QComboBox()
        self.form_field_combo.setAccessibleName("Список полей формы на странице PDF")
        form_layout.addWidget(self.form_field_combo)

        self.form_field_meta_label = QLabel("")
        self.form_field_meta_label.setWordWrap(True)
        set_widget_property(self.form_field_meta_label, "status", "muted")
        form_layout.addWidget(self.form_field_meta_label)

        self.form_text_edit = QPlainTextEdit()
        self.form_text_edit.setAccessibleName("Значение текстового поля формы PDF")
        self.form_text_edit.setPlaceholderText(
            "Введите значение поля формы (поддерживается кириллица)…"
        )
        self.form_text_edit.setMaximumHeight(72)
        self.form_text_edit.installEventFilter(self)
        form_layout.addWidget(self.form_text_edit)

        self.form_checkbox_control = QCheckBox("Отмечено")
        self.form_checkbox_control.setAccessibleName("Состояние флажка формы PDF")
        form_layout.addWidget(self.form_checkbox_control)

        self.form_readonly_label = QLabel()
        self.form_readonly_label.setWordWrap(True)
        set_widget_property(self.form_readonly_label, "status", "warning")
        self.form_readonly_label.hide()
        form_layout.addWidget(self.form_readonly_label)
        controls_layout.addWidget(self.form_group)

        self.status_group = QGroupBox("Сохранение PDF")
        status_layout = QVBoxLayout(self.status_group)
        self.status_label = QLabel(
            "Откройте локальный PDF-документ для просмотра или добавления элементов."
        )
        self.status_label.setWordWrap(True)
        status_layout.addWidget(self.status_label)
        scope_note = QLabel(
            "Исходный PDF не изменяется: при сохранении создаётся новый векторный PDF-файл."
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
        scroll.setMinimumWidth(290)
        splitter.addWidget(scroll)
        splitter.setSizes([210, 710, 330])

        self.text_edit.textChanged.connect(self._on_text_edited)
        self.font_combo.currentIndexChanged.connect(self._on_style_edited)
        self.align_combo.currentIndexChanged.connect(self._on_style_edited)
        self.size_spin.valueChanged.connect(self._on_style_edited)
        self.stroke_width_spin.valueChanged.connect(self._on_style_edited)
        self.opacity_spin.valueChanged.connect(self._on_style_edited)
        self.form_field_combo.currentIndexChanged.connect(self._on_form_combo_changed)
        self.form_text_edit.textChanged.connect(self._on_form_text_edited)
        self.form_checkbox_control.toggled.connect(self._on_form_checkbox_widget_toggled)

    def apply_theme_palette(self, palette: ThemePalette) -> None:
        self.palette = palette
        self.canvas.set_canvas_color(palette.canvas_bg)
        self.canvas.set_accent_color(palette.accent)
        for btn, icon_name, variant in self._themed_buttons:
            color = palette.danger if variant == "danger" else palette.text_primary
            btn.setIcon(render_svg_icon(icon_name, color, size=18))
            btn.setIconSize(QSize(18, 18))

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.FocusOut:
            if watched is getattr(self, "text_edit", None):
                self._flush_text_history()
            elif watched is getattr(self, "form_text_edit", None):
                self._flush_form_text_history()
        return super().eventFilter(watched, event)

    def _flush_pending_history(self) -> None:
        self._flush_text_history()
        self._flush_form_text_history()

    def on_deactivated(self) -> None:
        self._flush_pending_history()
        self.canvas.cancel_drag()
        if self.canvas.tool_mode != "select":
            self.set_tool("select")

    def handle_escape(self) -> bool:
        if self.canvas.cancel_drag():
            return True
        if self.canvas.tool_mode != "select":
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
        self._form_text_commit_timer.stop()
        self.canvas.cancel_drag(emit=False)
        if self.host is not None and self.session is not None:
            self.host.pdf_worker.cancel_session(self.session.session_generation)

    def shutdown(self) -> None:
        self._closed = True
        self.cancel_pending()
        self._page_images.clear()
        self._page_thumbnails.clear()
        self.canvas.clear_page()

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
        if any(src.capabilities.blocking_reason is not None for src in self.session.active_sources):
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
        self.whiteout_tool_button.setChecked(tool == "whiteout")
        self.stamp_tool_button.setChecked(tool == "stamp")
        self.ink_tool_button.setChecked(tool == "ink")
        self.form_tool_button.setChecked(tool == "form")

    def activate_stamp_preset(self, kind: str, custom_label: str = "") -> None:
        if kind == "custom" and custom_label.strip():
            self._active_stamp_custom = custom_label.strip()
        elif kind == "custom" and not self.custom_stamp_edit.text().strip():
            self.custom_stamp_edit.setText(self._active_stamp_custom)
        self._active_stamp_kind = kind
        if self.session is not None:
            self.set_tool("stamp")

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

    def _prompt_password(
        self,
        filename: str,
        *,
        reason: str,
        error_text: str = "",
        owner_mode: bool = False,
    ) -> str | None:
        dlg = PdfPasswordDialog(
            self,
            filename=filename,
            reason=reason,
            error_text=error_text,
            owner_mode=owner_mode,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.password()

    def _confirm_structural_warnings(self, warnings: tuple[str, ...]) -> bool:
        if not warnings:
            return True
        text = "Перед изменением структуры документа обратите внимание:\n\n• " + "\n• ".join(
            warnings
        )
        answer = QMessageBox.question(
            self,
            "Предупреждение о структуре PDF",
            f"{text}\n\nПродолжить операцию?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _prompt_encryption_policy(self, status: PdfEncryptionStatus) -> ExportEncryptionSpec | None:
        dlg = PdfEncryptionPolicyDialog(self, status=status)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.selected_policy()

    def _is_session_read_only(self) -> bool:
        return self.session is not None and any(
            src.capabilities.blocking_reason is not None for src in self.session.active_sources
        )

    def _ensure_structural_edit_confirmed(
        self,
        *,
        action: str,
        extra_capabilities: tuple = (),
    ) -> bool:
        if self.session is None:
            return False
        warnings = self.session.structural_loss_warnings(
            action=action,
            extra_capabilities=extra_capabilities,
        )
        if not warnings:
            return True
        key = tuple(warnings)
        if action != "merge" and key in self._confirmed_warning_keys:
            return True
        if not self._confirm_structural_warnings(warnings):
            return False
        if action != "merge":
            self._confirmed_warning_keys.add(key)
        return True

    def _consume_last_pdf_exception(self) -> Exception | None:
        if self.host is None:
            return None
        exc = getattr(self.host, "_last_pdf_exception", None)
        if hasattr(self.host, "_last_pdf_exception"):
            self.host._last_pdf_exception = None
        return exc

    def _is_password_error(self, exc: Exception | None, message: str) -> tuple[bool, bool]:
        if isinstance(exc, PdfInvalidPasswordError):
            return True, True
        if isinstance(exc, PdfPasswordRequiredError):
            return True, False
        if "Неверный пароль" in message:
            return True, True
        if "защищён паролем" in message:
            return True, False
        return False, False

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
        self._form_text_commit_timer.stop()
        self._text_dirty_for_history = False
        self._form_text_dirty_for_history = False
        self.canvas.cancel_drag(emit=False)
        self.set_tool("select")

        replacement_session = self.session
        replacement_revision = self.session.revision if self.session is not None else None
        replacement_drafts = dict(self._draft_text_overrides)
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

            def submit_inspect(password: str | None) -> None:
                if self._closed or open_seq != self._open_seq or self.host is None:
                    return

                def on_inspect_done(info: PdfDetailedInfo) -> None:
                    if self._closed or open_seq != self._open_seq or self.host is None:
                        return
                    if (
                        self.session is not replacement_session
                        or (
                            self.session is not None
                            and self.session.revision != replacement_revision
                        )
                        or self._draft_text_overrides != replacement_drafts
                        or self.canvas.is_dragging
                    ):
                        # Initial discard consent cannot cover edits made while B was loading.
                        self.host.statusBar().showMessage(
                            "Открытие другого PDF отменено: во время загрузки появились новые правки. "
                            "Текущий документ сохранён в редакторе; повторите открытие после завершения правок."
                        )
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
                            form_fields=build_page_form_fields(
                                src_id, pg.page_index, info.form_fields
                            ),
                        )
                        for pg in info.pages
                    ]
                    creds = {src_id: password} if password is not None else {}
                    self.session = PdfDocumentSession(
                        session_generation=sess_gen,
                        sources={src_id: source},
                        pages=pages,
                        credentials=creds,
                        original_guard=self.host.original_guard,
                    )
                    self._saved_pages = self.session.pages
                    self.history.reset(self.session.pages)
                    self._page_images.clear()
                    self._page_thumbnails.clear()
                    self._confirmed_warning_keys.clear()
                    self._overlay_errors.clear()
                    self._draft_text_overrides.clear()
                    self.last_exported_path = None
                    self.open_exported_button.hide()
                    self.current_page_id = pages[0].page_id if pages else None
                    self.canvas.select_overlay(None, emit=False)
                    self.canvas.select_form_field(
                        pages[0].form_fields[0].field_id
                        if pages and pages[0].form_fields
                        else None,
                        emit=False,
                    )
                    self._populate_page_rail()
                    self._sync_ui_state()
                    self.stateChanged.emit()
                    self._request_thumbnail_batch(
                        open_seq, src_id, resolved, sess_gen, 0, info.page_count
                    )
                    if self.current_page_id is not None:
                        self._render_current_page(preserve_view=False)
                    self.host.statusBar().showMessage(
                        f"Открыт PDF: {resolved.name} (страниц: {info.page_count})."
                    )

                def on_inspect_error(message: str) -> None:
                    exc = self._consume_last_pdf_exception()
                    if self._closed or open_seq != self._open_seq or self.host is None:
                        return
                    is_pw, is_invalid = self._is_password_error(exc, message)
                    if is_pw:
                        err_text = message if is_invalid else ""
                        reason = (
                            "Документ защищён паролем. Пароль хранится только в оперативной "
                            "памяти и никогда не записывается на диск."
                        )
                        entered = self._prompt_password(
                            resolved.name,
                            reason=reason,
                            error_text=err_text,
                            owner_mode=False,
                        )
                        if entered is None:
                            self.host.statusBar().showMessage("Открытие защищённого PDF отменено.")
                            return
                        submit_inspect(entered)
                        return
                    self.host.show_error(f"{resolved.name}: {message}")

                self.host.submit_pdf(
                    InspectPdfDetailedRequest(
                        str(resolved),
                        password=password,
                        session_id=open_seq,
                        revision=1,
                    ),
                    on_inspect_done,
                    on_inspect_error,
                )

            submit_inspect(None)

        def on_fp_error(message: str) -> None:
            if self._closed or open_seq != self._open_seq or self.host is None:
                return
            self.host.show_error(message)

        self.host.submit(lambda: fingerprint_file(resolved), on_fp_done, on_fp_error)
        return True

    def merge_document(self) -> None:
        if self.host is None or self._closed or self.session is None:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Добавить страницы из PDF",
            "",
            "PDF документы (*.pdf);;Все файлы (*)",
        )
        if path:
            self.merge_pdf(Path(path))

    def merge_pdf(self, path: str | Path) -> bool:
        if self._closed or self.host is None or self.session is None:
            return False
        if self._is_session_read_only():
            self.host.show_error(
                "Текущий PDF открыт только для просмотра. Сначала разблокируйте его паролем владельца."
            )
            return False
        target = Path(path)
        if not target.is_file():
            self.host.show_error(f"Файл PDF не найден: «{target.name}».")
            return False
        resolved = target.resolve()
        self.host.register_original(resolved)
        target_session_gen = self.session.session_generation
        self.host.statusBar().showMessage(f"Чтение PDF для добавления: {resolved.name}…")

        def on_fp_done(fp) -> None:
            if (
                self._closed
                or self.host is None
                or self.session is None
                or self.session.session_generation != target_session_gen
            ):
                return
            self.host.original_guard.record_fingerprint(fp)

            def submit_merge_inspect(password: str | None) -> None:
                if (
                    self._closed
                    or self.host is None
                    or self.session is None
                    or self.session.session_generation != target_session_gen
                ):
                    return

                def on_inspect_done(info: PdfDetailedInfo) -> None:
                    if (
                        self._closed
                        or self.host is None
                        or self.session is None
                        or self.session.session_generation != target_session_gen
                    ):
                        return
                    if not self._ensure_structural_edit_confirmed(
                        action="merge",
                        extra_capabilities=(info.capabilities,),
                    ):
                        self.host.statusBar().showMessage("Добавление PDF отменено.")
                        return
                    self._flush_pending_history()
                    self.canvas.cancel_drag(emit=False)
                    src_id = _next_source_id()
                    source = PdfSource(
                        source_id=src_id,
                        path=resolved,
                        fingerprint=fp,
                        page_count=info.page_count,
                        capabilities=info.capabilities,
                    )
                    new_pages = tuple(
                        PdfPageState(
                            page_id=_next_page_id(),
                            source_id=src_id,
                            original_page_index=pg.page_index,
                            geometry=pg,
                            extra_turns=0,
                            overlays=(),
                            form_fields=build_page_form_fields(
                                src_id, pg.page_index, info.form_fields
                            ),
                        )
                        for pg in info.pages
                    )
                    self.session.append_inspected_source(source, new_pages, password=password)
                    self.history.push(self.session.pages, f"Добавление PDF ({resolved.name})")
                    self._populate_page_rail()
                    self._sync_ui_state()
                    self.stateChanged.emit()
                    self._request_thumbnail_batch(
                        self._open_seq,
                        src_id,
                        resolved,
                        target_session_gen,
                        0,
                        info.page_count,
                    )
                    self.host.statusBar().showMessage(
                        f"Добавлено страниц из {resolved.name}: {info.page_count}."
                    )

                def on_inspect_error(message: str) -> None:
                    exc = self._consume_last_pdf_exception()
                    if (
                        self._closed
                        or self.host is None
                        or self.session is None
                        or self.session.session_generation != target_session_gen
                    ):
                        return
                    is_pw, is_invalid = self._is_password_error(exc, message)
                    if is_pw:
                        err_text = message if is_invalid else ""
                        entered = self._prompt_password(
                            resolved.name,
                            reason="Добавляемый PDF защищён паролем.",
                            error_text=err_text,
                            owner_mode=False,
                        )
                        if entered is None:
                            self.host.statusBar().showMessage(
                                "Добавление защищённого PDF отменено."
                            )
                            return
                        submit_merge_inspect(entered)
                        return
                    self.host.show_error(f"{resolved.name}: {message}")

                self.host.submit_pdf(
                    InspectPdfDetailedRequest(
                        str(resolved),
                        password=password,
                        session_id=target_session_gen,
                        revision=self.session.revision,
                    ),
                    on_inspect_done,
                    on_inspect_error,
                )

            submit_merge_inspect(None)

        def on_fp_error(message: str) -> None:
            if self._closed or self.host is None:
                return
            self.host.show_error(message)

        self.host.submit(lambda: fingerprint_file(resolved), on_fp_done, on_fp_error)
        return True

    def prompt_owner_unlock(self) -> bool:
        if self._closed or self.host is None or self.session is None:
            return False
        cur_page = self._current_page()
        restricted: list[PdfSource] = [
            src
            for src in self.session.active_sources
            if src.capabilities.is_encrypted and src.capabilities.blocking_reason is not None
        ]
        if not restricted:
            return False
        target_src = next(
            (src for src in restricted if cur_page and src.source_id == cur_page.source_id),
            restricted[0],
        )
        sess_gen = self.session.session_generation

        def submit_owner_inspect(error_text: str = "") -> bool:
            entered = self._prompt_password(
                target_src.path.name,
                reason=(
                    "Права этого PDF запрещают изменение и сохранение. "
                    "Введите пароль владельца, чтобы разблокировать редактирование."
                ),
                error_text=error_text,
                owner_mode=True,
            )
            if entered is None:
                return False

            def on_owner_done(info: PdfDetailedInfo) -> None:
                if (
                    self._closed
                    or self.host is None
                    or self.session is None
                    or self.session.session_generation != sess_gen
                ):
                    return
                if info.capabilities.auth_level not in (4, 6):
                    submit_owner_inspect(
                        "Введён пароль пользователя. Для снятия ограничений нужен пароль владельца."
                    )
                    return
                self.session.apply_inspected_source_unlock(target_src.source_id, info, entered)
                self._revalidate_all_overlays()
                self._render_current_page(preserve_view=True)
                self._sync_ui_state()
                self.stateChanged.emit()
                self.host.statusBar().showMessage(
                    f"Редактирование PDF «{target_src.path.name}» разблокировано."
                )

            def on_owner_error(message: str) -> None:
                exc = self._consume_last_pdf_exception()
                if (
                    self._closed
                    or self.host is None
                    or self.session is None
                    or self.session.session_generation != sess_gen
                ):
                    return
                is_pw, _is_invalid = self._is_password_error(exc, message)
                if is_pw:
                    submit_owner_inspect(message)
                    return
                self.host.show_error(message)

            self.host.submit_pdf(
                InspectPdfDetailedRequest(
                    str(target_src.path),
                    password=entered,
                    session_id=sess_gen,
                    revision=self.session.revision,
                ),
                on_owner_done,
                on_owner_error,
            )
            return True

        return submit_owner_inspect()

    def _request_thumbnail_batch(
        self,
        open_seq: int,
        source_id: str,
        pdf_path: Path,
        session_gen: int,
        start_page: int,
        total_pages: int,
    ) -> None:
        if (
            self._closed
            or open_seq != self._open_seq
            or self.host is None
            or self.session is None
            or self.session.session_generation != session_gen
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
            for orig_page_idx, rendered in batch.items:
                pm = pixmap(rendered.to_pil())
                self._page_thumbnails[(source_id, orig_page_idx)] = pm
                for row in range(self.pages_list.count()):
                    item = self.pages_list.item(row)
                    if item is None:
                        continue
                    pid = item.data(PAGE_ID_ROLE)
                    if not isinstance(pid, str):
                        continue
                    try:
                        pg = self.session.get_page(pid)
                    except KeyError:
                        continue
                    if pg.source_id == source_id and pg.original_page_index == orig_page_idx:
                        item.setIcon(self._icon_for_page(pg, pm))
            next_start = batch.items[-1][0] + 1 if batch.items else total_pages
            if next_start < total_pages:
                self._request_thumbnail_batch(
                    open_seq, source_id, pdf_path, session_gen, next_start, total_pages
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
                password=self.session.get_source_password(source_id),
                session_id=session_gen,
                revision=self.session.revision,
            ),
            on_batch,
            on_err,
        )

    def _icon_for_page(self, page: PdfPageState, base_pm: QPixmap) -> QIcon:
        turns = page.extra_turns % 4
        if turns == 0:
            return QIcon(base_pm)
        rotated = base_pm.transformed(QTransform().rotate(turns * 90))
        return QIcon(rotated)

    def _populate_page_rail(self) -> None:
        self._syncing = True
        try:
            self.pages_list.clear()
            if self.session is None:
                self.page_count_label.setText("Страниц: 0")
                return
            self.page_count_label.setText(f"Страниц: {self.session.page_count}")
            multi_src = len(self.session.active_sources) > 1
            for idx, page in enumerate(self.session.pages):
                label = (
                    f"Стр. {idx + 1} · {self.session.get_source(page.source_id).path.stem[:12]}"
                    if multi_src
                    else f"Стр. {idx + 1}"
                )
                item = QListWidgetItem(label)
                item.setData(PAGE_ID_ROLE, page.page_id)
                item.setSizeHint(QSize(160, 128))
                cached_pm = self._page_thumbnails.get((page.source_id, page.original_page_index))
                if cached_pm is not None:
                    item.setIcon(self._icon_for_page(page, cached_pm))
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
        self._flush_pending_history()
        self.canvas.cancel_drag(emit=False)
        self.current_page_id = page_id
        self.canvas.select_overlay(None, emit=False)
        cur_page = self._current_page()
        self.canvas.select_form_field(
            cur_page.form_fields[0].field_id if cur_page and cur_page.form_fields else None,
            emit=False,
        )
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

    def _selected_overlay(self) -> PdfOverlay | None:
        page = self._current_page()
        sel_id = self.canvas.selected_overlay_id
        if page is None or sel_id is None:
            return None
        return next((ov for ov in page.overlays if ov.id == sel_id), None)

    def _selected_form_field(self) -> PdfFormFieldState | None:
        page = self._current_page()
        sel_id = self.canvas.selected_form_field_id
        if page is None or sel_id is None:
            return None
        return next((f for f in page.form_fields if f.field_id == sel_id), None)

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
            form_fields=page.form_fields,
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
            # Pillow RGB storage uses four bytes per pixel internally. The current
            # canvas/pixmap is separate; oversized pages may display without caching.
            self._page_images.put((req_page_id, req_eff_rot), img, img.width * img.height * 4)
            self.canvas.set_page(
                cur_page.adapter,
                img,
                self._render_scale,
                cur_page.overlays,
                form_fields=cur_page.form_fields,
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
                password=self.session.get_source_password(source.source_id),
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

    def _validate_single_overlay(self, overlay: PdfOverlay, page: PdfPageState) -> str | None:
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
        fit_err = check_overlay_fit(overlay)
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

    def _commit_new_overlay(
        self,
        ov: PdfOverlay,
        history_label: str,
        *,
        focus_editor: bool = False,
    ) -> PdfOverlay | None:
        page = self._current_page()
        if page is None or self.session is None:
            return None
        self._flush_pending_history()
        updated_page = self.session.add_overlay(page.page_id, ov)
        self._validate_single_overlay(ov, updated_page)
        self.history.push(self.session.pages, history_label)
        self.set_tool("select")
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self.canvas.select_overlay(ov.id, emit=False)
        self._sync_ui_state()
        self.stateChanged.emit()
        if focus_editor:
            self._focus_text_editor(ov.id)
        return ov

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
            overlay_id=self.session.next_overlay_id("txt"),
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
        return self._commit_new_overlay(ov, "Добавление текста в PDF", focus_editor=True)

    def place_whiteout_rect(
        self,
        unrot_x0: float,
        unrot_y0: float,
        unrot_x1: float,
        unrot_y1: float,
        *,
        color_hex: str = "#ffffff",
    ) -> PdfWhiteoutOverlay | None:
        page = self._current_page()
        if page is None or self.session is None:
            return None
        self._flush_text_history()
        adapter = page.adapter
        x0, x1 = min(float(unrot_x0), float(unrot_x1)), max(float(unrot_x0), float(unrot_x1))
        y0, y1 = min(float(unrot_y0), float(unrot_y1)), max(float(unrot_y0), float(unrot_y1))
        if (x1 - x0) < 4.0 and (y1 - y0) < 4.0:
            disp_x, disp_y = adapter.unrotated_to_display_point((x0, y0))
            disp_w, disp_h = adapter.display_size_pt
            box_w = min(120.0, max(20.0, disp_w - 8.0))
            box_h = min(28.0, max(14.0, disp_h - 8.0))
            bx = max(0.0, min(disp_x, disp_w - box_w))
            by = max(0.0, min(disp_y, disp_h - box_h))
            ov = create_upright_whiteout_overlay(
                page,
                overlay_id=self.session.next_overlay_id("mask"),
                display_x_pt=round(bx, 2),
                display_y_pt=round(by, 2),
                display_width_pt=round(box_w, 2),
                display_height_pt=round(box_h, 2),
                color_hex=color_hex,
            )
        else:
            pw, ph = adapter.unrotated_width_pt, adapter.unrotated_height_pt
            bw = min(pw, max(10.0, x1 - x0))
            bh = min(ph, max(8.0, y1 - y0))
            bx = max(0.0, min(x0, pw - bw))
            by = max(0.0, min(y0, ph - bh))
            ov = PdfWhiteoutOverlay(
                id=self.session.next_overlay_id("mask"),
                x_pt=round(bx, 2),
                y_pt=round(by, 2),
                width_pt=round(bw, 2),
                height_pt=round(bh, 2),
                color_hex=color_hex,
            )
        return self._commit_new_overlay(ov, "Добавление замазки в PDF")

    def place_stamp_at(
        self,
        unrot_x: float,
        unrot_y: float,
        *,
        kind: str | None = None,
        label: str = "",
        size_pt: float = 18.0,
        color_hex: str = "#111827",
    ) -> PdfStampOverlay | None:
        page = self._current_page()
        if page is None or self.session is None:
            return None
        self._flush_text_history()
        use_kind = kind if kind is not None else self._active_stamp_kind
        custom_text = label
        if use_kind == "custom" and not custom_text.strip():
            custom_text = self.custom_stamp_edit.text().strip() or "Согласовано"
        disp_x, disp_y = page.adapter.unrotated_to_display_point((unrot_x, unrot_y))
        ov = create_upright_stamp_overlay(
            page,
            overlay_id=self.session.next_overlay_id("stamp"),
            kind=use_kind,
            display_x_pt=disp_x,
            display_y_pt=disp_y,
            size_pt=size_pt,
            color_hex=color_hex,
            label=custom_text,
            font_family="sans-bold",
            stamp_date=self._date_provider(),
        )
        return self._commit_new_overlay(ov, "Добавление штампа в PDF")

    def _on_canvas_ink_completed(self, points_tuple: object) -> None:
        page = self._current_page()
        if page is None or self.session is None or not isinstance(points_tuple, tuple):
            return
        if not points_tuple:
            return
        self._flush_text_history()
        ov = PdfInkOverlay(
            id=self.session.next_overlay_id("ink"),
            strokes_pt=(points_tuple,),
            stroke_width_pt=2.0,
            color_hex="#111827",
            opacity=1.0,
        )
        self._commit_new_overlay(ov, "Добавление подписи от руки")

    def place_ink_strokes(
        self,
        strokes_px: tuple[tuple[tuple[float, float], ...], ...],
        *,
        pad_size: tuple[float, float],
        color_hex: str = "#111827",
        stroke_width_pt: float = 2.0,
        opacity: float = 1.0,
    ) -> PdfInkOverlay | None:
        page = self._current_page()
        if page is None or self.session is None or not strokes_px:
            return None
        self._flush_text_history()
        xs = [pt[0] for stroke in strokes_px for pt in stroke]
        ys = [pt[1] for stroke in strokes_px for pt in stroke]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        src_w = max(1.0, max_x - min_x)
        src_h = max(1.0, max_y - min_y)

        disp_w, disp_h = page.adapter.display_size_pt
        target_w = min(180.0, max(24.0, disp_w - 20.0))
        scale = target_w / max(src_w, pad_size[0] * 0.4)
        target_h = src_h * scale
        if target_h > disp_h - 20.0:
            factor = (disp_h - 20.0) / target_h
            scale *= factor
            target_h *= factor
        used_w = max(8.0, src_w * scale)
        origin_dx = max(0.0, (disp_w - used_w) / 2.0)
        origin_dy = max(0.0, min(disp_h - max(8.0, target_h) - 10.0, disp_h * 0.62))

        mapped_strokes = []
        for stroke in strokes_px:
            pts = []
            for px, py in stroke:
                dx = origin_dx + (px - min_x) * scale
                dy = origin_dy + (py - min_y) * scale
                ux, uy = page.adapter.display_to_unrotated_point((dx, dy))
                ux = max(0.0, min(ux, page.adapter.unrotated_width_pt))
                uy = max(0.0, min(uy, page.adapter.unrotated_height_pt))
                pts.append((round(ux, 2), round(uy, 2)))
            mapped_strokes.append(tuple(pts))

        ov = PdfInkOverlay(
            id=self.session.next_overlay_id("ink"),
            strokes_pt=tuple(mapped_strokes),
            stroke_width_pt=float(stroke_width_pt),
            color_hex=color_hex,
            opacity=opacity,
        )
        return self._commit_new_overlay(ov, "Добавление подписи от руки")

    def open_signature_pad(self) -> PdfInkOverlay | None:
        if self.session is None or self._current_page() is None:
            return None
        dlg = SignaturePadDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.strokes_tuple:
            return None
        return self.place_ink_strokes(
            dlg.strokes_tuple,
            pad_size=(float(dlg.pad.width()), float(dlg.pad.height())),
            color_hex=dlg.selected_color,
            stroke_width_pt=dlg.selected_width,
        )

    def place_png_signature(
        self,
        png_bytes: bytes,
        img_width: int,
        img_height: int,
        *,
        display_x: float | None = None,
        display_y: float | None = None,
        opacity: float = 1.0,
    ) -> PdfImageOverlay | None:
        page = self._current_page()
        if page is None or self.session is None:
            return None
        self._flush_text_history()
        disp_w, disp_h = page.adapter.display_size_pt
        aspect = float(img_width) / max(1.0, float(img_height))
        box_w = min(160.0, max(24.0, disp_w - 16.0))
        box_h = box_w / aspect
        if box_h > disp_h - 16.0:
            box_h = max(16.0, disp_h - 16.0)
            box_w = box_h * aspect
        bx = (disp_w - box_w) / 2.0 if display_x is None else float(display_x)
        by = (
            max(0.0, min(disp_h - box_h - 12.0, disp_h * 0.65))
            if display_y is None
            else float(display_y)
        )
        bx = max(0.0, min(bx, disp_w - box_w))
        by = max(0.0, min(by, disp_h - box_h))
        ov = create_upright_image_overlay(
            page,
            overlay_id=self.session.next_overlay_id("sigimg"),
            display_x_pt=round(bx, 2),
            display_y_pt=round(by, 2),
            display_width_pt=round(box_w, 2),
            display_height_pt=round(box_h, 2),
            png_bytes=png_bytes,
            opacity=opacity,
        )
        return self._commit_new_overlay(ov, "Вставка PNG-подписи в PDF")

    def open_png_signature_dialog(self) -> PdfImageOverlay | None:
        if self.host is None or self.session is None or self._current_page() is None:
            return None
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Выбрать скан подписи (PNG)",
            "",
            "Изображения PNG (*.png);;Все файлы (*)",
        )
        if not path:
            return None
        try:
            png_bytes, img_w, img_h = load_png_signature_bytes(
                path, original_guard=self.host.original_guard
            )
        except ValueError as exc:
            self.host.show_error(str(exc))
            return None
        self.host.register_original(Path(path))
        return self.place_png_signature(png_bytes, img_w, img_h)

    def rotate_current_page(self) -> None:
        page = self._current_page()
        if page is None or self.session is None or self._is_session_read_only():
            return
        self._flush_pending_history()
        self.canvas.cancel_drag(emit=False)
        self.session.rotate_page(page.page_id, turns=1)
        self.history.push(self.session.pages, "Поворот страницы PDF")
        self._populate_page_rail()
        self._render_current_page(preserve_view=False)
        self._sync_ui_state()
        self.stateChanged.emit()

    def move_current_page(self, delta: int) -> bool:
        page = self._current_page()
        if page is None or self.session is None or self._is_session_read_only():
            return False
        cur_idx = next(
            (i for i, pg in enumerate(self.session.pages) if pg.page_id == page.page_id), -1
        )
        target_idx = cur_idx + int(delta)
        if cur_idx < 0 or not (0 <= target_idx < self.session.page_count) or cur_idx == target_idx:
            return False
        if not self._ensure_structural_edit_confirmed(action="reorder"):
            return False
        self._flush_pending_history()
        self.canvas.cancel_drag(emit=False)
        self.session.move_page(page.page_id, target_idx)
        self.history.push(self.session.pages, "Изменение порядка страниц")
        self._populate_page_rail()
        self._sync_ui_state()
        self.stateChanged.emit()
        if self.host is not None:
            self.host.statusBar().showMessage(f"Страница перемещена на позицию {target_idx + 1}.")
        return True

    def _on_page_rows_moved(self, *_args) -> None:
        if self._syncing or self.session is None:
            return
        if self._is_session_read_only():
            self._populate_page_rail()
            return
        new_order: list[str] = []
        for row in range(self.pages_list.count()):
            item = self.pages_list.item(row)
            pid = item.data(PAGE_ID_ROLE) if item is not None else None
            if isinstance(pid, str):
                new_order.append(pid)
        cur_order = [pg.page_id for pg in self.session.pages]
        if new_order == cur_order or len(new_order) != len(cur_order):
            self._populate_page_rail()
            return
        if not self._ensure_structural_edit_confirmed(action="reorder"):
            self._populate_page_rail()
            return
        self._flush_pending_history()
        self.canvas.cancel_drag(emit=False)
        self.session.reorder_pages(new_order)
        self.history.push(self.session.pages, "Перемещение страниц в списке")
        self._populate_page_rail()
        self._sync_ui_state()
        self.stateChanged.emit()

    def delete_current_page(self) -> bool:
        page = self._current_page()
        if page is None or self.session is None or self._is_session_read_only():
            return False
        if self.session.page_count <= 1:
            return False
        if not self._ensure_structural_edit_confirmed(action="delete"):
            return False
        self._flush_pending_history()
        self.canvas.cancel_drag(emit=False)
        self._draft_text_overrides.clear()
        next_page_id = self.session.delete_page(page.page_id)
        self.current_page_id = next_page_id
        self.canvas.select_overlay(None, emit=False)
        new_cur = self._current_page()
        self.canvas.select_form_field(
            new_cur.form_fields[0].field_id if new_cur and new_cur.form_fields else None,
            emit=False,
        )
        self._revalidate_all_overlays()
        self.history.push(self.session.pages, "Удаление страницы PDF")
        self._populate_page_rail()
        self._render_current_page(preserve_view=False)
        self._sync_ui_state()
        self.stateChanged.emit()
        if self.host is not None:
            self.host.statusBar().showMessage(
                f"Страница удалена. Осталось страниц: {self.session.page_count}."
            )
        return True

    def _focus_text_editor(self, _overlay_id: str) -> None:
        if self.text_edit.isEnabled():
            self.text_edit.setFocus()
            self.text_edit.selectAll()

    def _on_canvas_overlay_selected(self, overlay_id: str | None) -> None:
        self._flush_pending_history()
        self._sync_text_inspector()
        self._sync_form_inspector()

    def _focus_form_text_editor(self, field_id: str) -> None:
        self.canvas.select_form_field(field_id, emit=False)
        self._sync_ui_state()
        if self.form_text_edit.isEnabled():
            self.form_text_edit.setFocus()
            self.form_text_edit.selectAll()

    def _on_canvas_form_field_selected(self, field_id: str | None) -> None:
        self._flush_pending_history()
        self._sync_text_inspector()
        self._sync_form_inspector()

    def _on_form_combo_changed(self, idx: int) -> None:
        if self._syncing or idx < 0:
            return
        field_id = self.form_field_combo.itemData(idx)
        if not isinstance(field_id, str) or field_id == self.canvas.selected_form_field_id:
            return
        self._flush_pending_history()
        self.canvas.select_form_field(field_id, emit=False)
        self._sync_text_inspector()
        self._sync_form_inspector()

    def toggle_form_checkbox(self, field_id: str) -> None:
        if self.session is None or self._closed:
            return
        self._flush_pending_history()
        try:
            updated_page = self.session.toggle_checkbox_field(field_id)
        except (KeyError, ValueError) as exc:
            if self.host is not None:
                self.host.show_error(str(exc))
            return
        self.history.push(self.session.pages, "Переключение флажка формы")
        self.canvas.set_form_fields(updated_page.form_fields)
        self.canvas.select_form_field(field_id, emit=False)
        self._sync_ui_state()
        self.stateChanged.emit()

    def _on_form_checkbox_widget_toggled(self, checked: bool) -> None:
        if self._syncing or self.session is None:
            return
        field = self._selected_form_field()
        if (
            field is None
            or field.field_kind != "checkbox"
            or not field.editable
            or not field.on_state
        ):
            return
        target_val = field.on_state if checked else field.off_state
        if target_val == field.value:
            return
        self._flush_pending_history()
        try:
            updated_page = self.session.set_form_field_value(field.field_id, target_val)
        except (KeyError, ValueError) as exc:
            if self.host is not None:
                self.host.show_error(str(exc))
            self._sync_form_inspector()
            return
        self.history.push(self.session.pages, "Изменение флажка формы")
        self.canvas.set_form_fields(updated_page.form_fields)
        self._sync_ui_state()
        self.stateChanged.emit()

    def _on_form_text_edited(self) -> None:
        if self._syncing or self.session is None:
            return
        field = self._selected_form_field()
        if field is None or field.field_kind != "text" or not field.editable:
            return
        new_val = self.form_text_edit.toPlainText()
        if new_val == field.value:
            return
        try:
            updated_page = self.session.set_form_field_value(field.field_id, new_val)
        except (KeyError, ValueError):
            return
        self._form_text_dirty_for_history = True
        self._form_text_commit_timer.start()
        self.canvas.set_form_fields(updated_page.form_fields)
        self._sync_status_and_errors()
        self.stateChanged.emit()

    def _flush_form_text_history(self) -> None:
        self._form_text_commit_timer.stop()
        if not self._form_text_dirty_for_history or self.session is None:
            self._form_text_dirty_for_history = False
            return
        self._form_text_dirty_for_history = False
        self.history.push(self.session.pages, "Заполнение поля формы")
        self.stateChanged.emit()

    def _on_overlay_moved_or_resized(
        self, overlay_id: str, updated_overlay: PdfOverlay, label: str
    ) -> None:
        page = self._current_page()
        if page is None or self.session is None:
            return
        self._flush_text_history()
        try:
            updated_page = self.session.update_overlay(page.page_id, updated_overlay)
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
        if not isinstance(ov, (PdfTextOverlay, PdfStampOverlay)):
            return
        new_text = self.text_edit.toPlainText()
        if not new_text.strip():
            self._draft_text_overrides[ov.id] = new_text
            self._overlay_errors[ov.id] = (
                "Введите текст штампа."
                if isinstance(ov, PdfStampOverlay)
                else "Введите текст надписи."
            )
            self.canvas.set_overlays(page.overlays, invalid_ids=set(self._overlay_errors.keys()))
            self._sync_status_and_errors()
            self.stateChanged.emit()
            return
        self._draft_text_overrides.pop(ov.id, None)
        updated: PdfOverlay = (
            replace(ov, text=new_text)
            if isinstance(ov, PdfTextOverlay)
            else replace(ov, label=new_text)
        )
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
        self.history.push(self.session.pages, "Редактирование элемента в PDF")
        self.stateChanged.emit()

    def _on_style_edited(self) -> None:
        if self._syncing:
            return
        ov = self._selected_overlay()
        page = self._current_page()
        if ov is None or page is None or self.session is None:
            return
        self._flush_text_history()
        opacity = float(self.opacity_spin.value()) / 100.0
        if isinstance(ov, PdfTextOverlay):
            updated: PdfOverlay = replace(
                ov,
                font_family=self.font_combo.currentData(),
                align=self.align_combo.currentData(),
                font_size_pt=float(self.size_spin.value()),
                opacity=opacity,
            )
            label = "Стиль текста в PDF"
        elif isinstance(ov, PdfStampOverlay):
            updated = replace(
                ov,
                font_family=self.font_combo.currentData(),
                size_pt=float(self.size_spin.value()),
                opacity=opacity,
            )
            label = "Стиль штампа в PDF"
        elif isinstance(ov, PdfInkOverlay):
            updated = replace(
                ov,
                stroke_width_pt=float(self.stroke_width_spin.value()),
                opacity=opacity,
            )
            label = "Стиль подписи в PDF"
        elif isinstance(ov, PdfImageOverlay):
            updated = replace(ov, opacity=opacity)
            label = "Прозрачность PNG-подписи в PDF"
        else:
            return
        updated_page = replace(
            page,
            overlays=tuple(updated if item.id == ov.id else item for item in page.overlays),
        )
        self._replace_page_in_session(updated_page)
        self._validate_single_overlay(updated, updated_page)
        self.history.push(self.session.pages, label)
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self._sync_ui_state()
        self.stateChanged.emit()

    def _pick_color(self) -> None:
        ov = self._selected_overlay()
        if ov is None or isinstance(ov, PdfImageOverlay):
            return
        picked = QColorDialog.getColor(QColor(ov.color_hex), self, "Цвет элемента")
        if picked.isValid():
            self.set_overlay_color(picked.name())

    def set_overlay_color(self, hex_color: str) -> None:
        ov = self._selected_overlay()
        page = self._current_page()
        if ov is None or page is None or self.session is None:
            return
        if isinstance(ov, PdfImageOverlay):
            return
        self._flush_text_history()
        updated = replace(ov, color_hex=hex_color)
        updated_page = replace(
            page,
            overlays=tuple(updated if item.id == ov.id else item for item in page.overlays),
        )
        self._replace_page_in_session(updated_page)
        self._validate_single_overlay(updated, updated_page)
        self.history.push(self.session.pages, "Цвет элемента в PDF")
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
            updated_page = self.session.remove_overlay(page.page_id, overlay_id)
        except KeyError:
            return
        self.history.push(self.session.pages, "Удаление элемента из PDF")
        self.canvas.select_overlay(None, emit=False)
        self.canvas.set_overlays(
            updated_page.overlays, invalid_ids=set(self._overlay_errors.keys())
        )
        self._sync_ui_state()
        self.stateChanged.emit()

    def undo(self) -> None:
        self._flush_pending_history()
        step = self.history.undo()
        if step is None:
            return
        pages, label = step
        self._apply_history_snapshot(pages, f"Отменено: {label}" if label else "Отменено.")

    def redo(self) -> None:
        self._flush_pending_history()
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
        self.session.replace_pages(pages)
        self._revalidate_all_overlays()
        if self.current_page_id is not None and all(
            pg.page_id != self.current_page_id for pg in pages
        ):
            self.current_page_id = pages[0].page_id if pages else None
            self.canvas.select_overlay(None, emit=False)
            cur = self._current_page()
            self.canvas.select_form_field(
                cur.form_fields[0].field_id if cur and cur.form_fields else None,
                emit=False,
            )
        self._populate_page_rail()
        self._render_current_page(preserve_view=True)
        self._sync_ui_state()
        self.stateChanged.emit()
        if self.host is not None:
            self.host.statusBar().showMessage(status_msg)

    def _sync_text_inspector(self) -> None:
        self._syncing = True
        try:
            ov = self._selected_overlay()
            is_text = isinstance(ov, PdfTextOverlay)
            is_stamp = isinstance(ov, PdfStampOverlay)
            is_whiteout = isinstance(ov, PdfWhiteoutOverlay)
            is_ink = isinstance(ov, PdfInkOverlay)
            is_image = isinstance(ov, PdfImageOverlay)

            self.text_edit.setEnabled(is_text or is_stamp)
            self.font_combo.setEnabled(is_text or is_stamp)
            self.align_combo.setEnabled(is_text)
            self.size_spin.setEnabled(is_text or is_stamp)
            self.stroke_width_spin.setEnabled(is_ink)
            self.opacity_spin.setEnabled(is_text or is_stamp or is_ink or is_image)
            self.color_button.setEnabled(is_text or is_stamp or is_whiteout or is_ink)
            self.delete_button.setEnabled(ov is not None)

            if is_text:
                shown_text = self._draft_text_overrides.get(ov.id, ov.text)
                if self.text_edit.toPlainText() != shown_text:
                    self.text_edit.setPlainText(shown_text)
                self.font_combo.setCurrentIndex(max(0, self.font_combo.findData(ov.font_family)))
                self.align_combo.setCurrentIndex(max(0, self.align_combo.findData(ov.align)))
                self.size_spin.setValue(ov.font_size_pt)
                self.opacity_spin.setValue(round(ov.opacity * 100.0))
                self.color_button.setText(ov.color_hex)
            elif is_stamp:
                shown_text = self._draft_text_overrides.get(ov.id, ov.label)
                if self.text_edit.toPlainText() != shown_text:
                    self.text_edit.setPlainText(shown_text)
                self.font_combo.setCurrentIndex(max(0, self.font_combo.findData(ov.font_family)))
                self.size_spin.setValue(ov.size_pt)
                self.opacity_spin.setValue(round(ov.opacity * 100.0))
                self.color_button.setText(ov.color_hex)
            elif is_whiteout:
                self.text_edit.clear()
                self.opacity_spin.setValue(100.0)
                self.color_button.setText(ov.color_hex)
            elif is_ink:
                self.text_edit.clear()
                self.stroke_width_spin.setValue(ov.stroke_width_pt)
                self.opacity_spin.setValue(round(ov.opacity * 100.0))
                self.color_button.setText(ov.color_hex)
            elif is_image:
                self.text_edit.clear()
                self.opacity_spin.setValue(round(ov.opacity * 100.0))
                self.color_button.setText("#111827")
            else:
                self.text_edit.clear()
                self.color_button.setText("#111827")
        finally:
            self._syncing = False

    def _sync_form_inspector(self) -> None:
        self._syncing = True
        try:
            page = self._current_page()
            fields = page.form_fields if page is not None else ()
            total_doc_fields = (
                sum(len(pg.form_fields) for pg in self.session.pages)
                if self.session is not None
                else 0
            )
            self.form_field_combo.clear()
            if self.session is None or not fields:
                if self.session is None:
                    self.form_summary_label.setText("Поля формы не обнаружены.")
                elif total_doc_fields > 0:
                    self.form_summary_label.setText(
                        f"На этой странице нет полей (в документе: {total_doc_fields})."
                    )
                else:
                    self.form_summary_label.setText("Поля формы (AcroForm) в PDF не обнаружены.")
                self.form_field_combo.setEnabled(False)
                self.form_field_meta_label.setText("")
                self.form_text_edit.clear()
                self.form_text_edit.setEnabled(False)
                self.form_checkbox_control.setChecked(False)
                self.form_checkbox_control.setEnabled(False)
                self.form_checkbox_control.hide()
                self.form_readonly_label.hide()
                return

            editable_count = sum(1 for f in fields if f.editable)
            self.form_summary_label.setText(
                f"На странице полей: {len(fields)} (доступно для редактирования: {editable_count})."
            )
            self.form_field_combo.setEnabled(True)
            _kind_ru = {
                "text": "Текст",
                "checkbox": "Флажок",
                "radio": "Переключатель",
                "combobox": "Список",
                "listbox": "Список",
                "signature": "Подпись",
                "button": "Кнопка",
                "unknown": "Поле",
            }
            for f in fields:
                tag = "" if f.editable else " [только чтение]"
                self.form_field_combo.addItem(
                    f"{f.display_title} ({_kind_ru.get(f.field_kind, f.field_kind)}){tag}",
                    f.field_id,
                )

            sel_id = self.canvas.selected_form_field_id
            idx = self.form_field_combo.findData(sel_id) if sel_id is not None else -1
            if idx < 0:
                idx = 0
                sel_id = self.form_field_combo.itemData(0)
                if isinstance(sel_id, str):
                    self.canvas.select_form_field(sel_id, emit=False)
            self.form_field_combo.setCurrentIndex(max(0, idx))

            field = next((f for f in fields if f.field_id == sel_id), None)
            if field is None:
                self.form_field_meta_label.setText("")
                self.form_text_edit.setEnabled(False)
                self.form_checkbox_control.hide()
                self.form_readonly_label.hide()
                return

            linked = self.session.linked_form_field_count(field.field_id) if self.session else 1
            meta_parts = [f"Имя: {field.field_name}"]
            if linked > 1:
                meta_parts.append(f"связанных виджетов: {linked}")
            if field.export_states:
                meta_parts.append(f"состояния: {', '.join(field.export_states)}")
            self.form_field_meta_label.setText(" · ".join(meta_parts))

            if field.field_kind == "checkbox":
                self.form_text_edit.hide()
                self.form_text_edit.setEnabled(False)
                self.form_checkbox_control.show()
                self.form_checkbox_control.setEnabled(field.editable)
                self.form_checkbox_control.setChecked(field.is_checked)
                state_desc = field.value or field.off_state
                self.form_checkbox_control.setText(f"Отмечено (состояние: {state_desc})")
            else:
                self.form_checkbox_control.hide()
                self.form_checkbox_control.setEnabled(False)
                self.form_text_edit.show()
                self.form_text_edit.setEnabled(field.editable and field.field_kind == "text")
                if self.form_text_edit.toPlainText() != field.value:
                    self.form_text_edit.setPlainText(field.value)

            if not field.editable and field.read_only_reason:
                self.form_readonly_label.setText(f"⚠ {field.read_only_reason}")
                self.form_readonly_label.show()
            else:
                self.form_readonly_label.hide()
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
                "Откройте локальный PDF-документ для просмотра или добавления элементов."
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
            modified_forms = sum(
                1
                for pg in self.session.pages
                for f in pg.form_fields
                if f.editable and f.is_modified
            )
            active_sources = self.session.active_sources
            src_name = (
                active_sources[0].path.name if active_sources else self.session.sources[0].path.name
            )
            if len(active_sources) > 1:
                src_name = f"{src_name} (+{len(active_sources) - 1} PDF)"
            enc_status = self.session.encryption_export_status()
            enc_note = " · 🔒 зашифрован" if enc_status.any_encrypted else ""
            ro_note = " · только просмотр" if self._is_session_read_only() else ""
            extra_note = (
                " (старые PNG-шаги истории освобождены по лимиту памяти)"
                if self.history.evicted_by_bytes
                else ""
            )
            form_note = f" · полей формы изменено: {modified_forms}" if modified_forms else ""
            self.status_label.setText(
                f"✓ Документ: {src_name} · страниц: {self.session.page_count} · "
                f"элементов: {total_overlays}{form_note}{enc_note}{ro_note}{extra_note}."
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
        has_session = self.session is not None and self.current_page_id is not None
        is_read_only = self._is_session_read_only()
        can_mutate = has_session and not is_read_only
        if is_read_only and self.canvas.tool_mode != "select":
            self.set_tool("select")

        cur_row = -1
        total_pages = self.session.page_count if self.session is not None else 0
        if has_session and self.session is not None:
            cur_row = next(
                (
                    i
                    for i, pg in enumerate(self.session.pages)
                    if pg.page_id == self.current_page_id
                ),
                -1,
            )

        self.merge_pdf_button.setEnabled(can_mutate)
        self.page_up_button.setEnabled(can_mutate and cur_row > 0)
        self.page_down_button.setEnabled(can_mutate and 0 <= cur_row < total_pages - 1)
        self.rotate_page_button.setEnabled(can_mutate)
        self.delete_page_button.setEnabled(can_mutate and total_pages > 1)
        self.pages_list.setDragEnabled(can_mutate and total_pages > 1)

        needs_owner = has_session and any(
            src.capabilities.is_encrypted and src.capabilities.blocking_reason is not None
            for src in (self.session.active_sources if self.session is not None else ())
        )
        self.unlock_owner_button.setVisible(needs_owner)
        self.unlock_owner_button.setEnabled(needs_owner)

        self.select_tool_button.setEnabled(has_session)
        for btn in (
            self.text_tool_button,
            self.whiteout_tool_button,
            self.stamp_tool_button,
            self.ink_tool_button,
            self.form_tool_button,
            self.stamp_check_button,
            self.stamp_cross_button,
            self.stamp_date_button,
            self.custom_stamp_edit,
            self.stamp_custom_button,
            self.signature_pad_button,
            self.insert_png_signature_button,
        ):
            btn.setEnabled(can_mutate)
        self._sync_text_inspector()
        self._sync_form_inspector()
        self._sync_status_and_errors()

    def print_snapshot(self):
        from .printing import PrintSnapshot

        self._flush_pending_history()
        self._revalidate_all_overlays()
        if not self.can_save():
            return None
        return PrintSnapshot(pdf=self.session.snapshot())

    def save_document(self, *, close_on_success: bool = False) -> bool:
        if self.host is None or self._closed:
            return False
        self._flush_pending_history()
        if self.session is None or self.session.page_count == 0:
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
        for src in self.session.active_sources:
            if src.capabilities.blocking_reason is not None:
                self.host._pending_close_after_export = False
                self.host.show_error(src.capabilities.blocking_reason)
                return False

        snap: PdfSessionSnapshot = self.session.snapshot()
        enc_status = self.session.encryption_export_status()
        saved_pages_candidate = snap.pages
        source_paths = tuple(src.path for _, src in snap.sources)
        active_first = self.session.active_sources[0].path
        default_stem = active_first.stem if active_first else "Документ"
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
            enc_policy = ExportEncryptionSpec()
            if enc_status.any_encrypted:
                chosen = self._prompt_encryption_policy(enc_status)
                if chosen is None:
                    self.host._pending_close_after_export = False
                    self.host.statusBar().showMessage("Сохранение защищённого PDF отменено.")
                    return
                enc_policy = chosen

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
                    encryption_policy=enc_policy,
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
