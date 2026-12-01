"""Pure-Python PDF Editor session engine and coordinate adapters (no Qt or PyMuPDF imports)."""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import date
from io import BytesIO
from math import ceil, isfinite
from pathlib import Path
from typing import Callable

from PIL import Image

from .export import (
    OriginalGuard,
    SourceFingerprint,
    atomic_write_file,
    fingerprint_file,
    get_default_original_guard,
)
from .fonts import load_pil_font, validate_text_glyphs
from .geometry import (
    FONT_SIZE_MAX_PT,
    FONT_SIZE_MIN_PT,
    OPACITY_MAX,
    OPACITY_MIN,
    TEXT_ALIGNS,
    VALID_FONT_FAMILIES,
    Point,
    ViewTransform,
    parse_hex_color,
)
from .pdf_worker import (
    DEFAULT_THUMBNAIL_BATCH_SIZE,
    ExportEditedPdfRequest,
    ExportEncryptionSpec,
    ExportPagePlanItem,
    ExportSourceSpec,
    FormFieldUpdateInstruction,
    ImageOverlayInstruction,
    InkOverlayInstruction,
    PdfDetailedInfo,
    PdfDocumentCapabilities,
    PdfFormFieldInfo,
    PdfOverlayInstruction,
    PdfPageGeometryInfo,
    PdfRequestHandle,
    PdfWorkerClient,
    RenderedImage,
    RenderEditorPageRequest,
    StampOverlayInstruction,
    TextOverlayInstruction,
    ThumbnailBatchRequest,
    ThumbnailBatchResult,
    WhiteoutOverlayInstruction,
    get_default_pdf_worker,
)

Rect4 = tuple[float, float, float, float]
StrokePoints = tuple[tuple[float, float], ...]

VALID_STAMP_KINDS: tuple[str, ...] = ("check", "cross", "date", "custom")
INK_WIDTH_MIN_PT = 0.5
INK_WIDTH_MAX_PT = 24.0
MAX_INK_POINTS = 20_000
MAX_SIGNATURE_IMAGE_BYTES = 16 * 1024 * 1024
MAX_SIGNATURE_IMAGE_PIXELS = 16_000_000
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"

_STAMP_DEFAULT_LABELS: dict[str, str] = {
    "check": "✓",
    "cross": "✕",
}

_ALIGN_TO_PYMUPDF: dict[str, int] = {"left": 0, "center": 1, "right": 2}
_BOUNDS_EPSILON_PT = 1e-3

_ID_LOCK = threading.Lock()
_SESSION_GEN_COUNTER = itertools.count(1)
_SOURCE_ID_COUNTER = itertools.count(1)
_PAGE_ID_COUNTER = itertools.count(1)


def _next_session_generation() -> int:
    with _ID_LOCK:
        return next(_SESSION_GEN_COUNTER)


def _next_source_id() -> str:
    with _ID_LOCK:
        return f"pdf-src-{next(_SOURCE_ID_COUNTER)}"


def _next_page_id() -> str:
    with _ID_LOCK:
        return f"pdf-page-{next(_PAGE_ID_COUNTER)}"


@dataclass(frozen=True)
class PdfPageCoordinateAdapter:
    """Explicit forward/inverse adapters between unrotated PDF points, display, pixmap, and viewport."""

    mediabox: Rect4
    cropbox: Rect4
    base_rotation: int = 0
    extra_turns: int = 0

    def __post_init__(self):
        if len(self.mediabox) != 4 or len(self.cropbox) != 4:
            raise ValueError("Границы страницы PDF должны содержать четыре координаты.")
        if any(not isfinite(v) for v in self.mediabox + self.cropbox):
            raise ValueError("Границы страницы PDF содержат некорректные значения.")
        if self.cropbox[2] <= self.cropbox[0] or self.cropbox[3] <= self.cropbox[1]:
            raise ValueError("Область обрезки страницы PDF (CropBox) должна быть положительной.")
        if self.base_rotation % 90 != 0:
            raise ValueError("Угол поворота страницы PDF должен быть кратен 90°.")
        object.__setattr__(self, "base_rotation", int(self.base_rotation) % 360)
        object.__setattr__(self, "extra_turns", int(self.extra_turns) % 4)

    @property
    def unrotated_width_pt(self) -> float:
        return float(self.cropbox[2] - self.cropbox[0])

    @property
    def unrotated_height_pt(self) -> float:
        return float(self.cropbox[3] - self.cropbox[1])

    @property
    def effective_rotation(self) -> int:
        return (self.base_rotation + self.extra_turns * 90) % 360

    @property
    def display_size_pt(self) -> tuple[float, float]:
        w = self.unrotated_width_pt
        h = self.unrotated_height_pt
        if self.effective_rotation in (90, 270):
            return (h, w)
        return (w, h)

    def unrotated_to_display_point(self, point: Point) -> Point:
        x, y = float(point[0]), float(point[1])
        w = self.unrotated_width_pt
        h = self.unrotated_height_pt
        rot = self.effective_rotation
        if rot == 0:
            return (x, y)
        if rot == 90:
            return (h - y, x)
        if rot == 180:
            return (w - x, h - y)
        return (y, w - x)

    def display_to_unrotated_point(self, point: Point) -> Point:
        dx, dy = float(point[0]), float(point[1])
        w = self.unrotated_width_pt
        h = self.unrotated_height_pt
        rot = self.effective_rotation
        if rot == 0:
            return (dx, dy)
        if rot == 90:
            return (dy, h - dx)
        if rot == 180:
            return (w - dx, h - dy)
        return (w - dy, dx)

    def unrotated_to_display_rect(self, rect: Rect4) -> Rect4:
        p0 = self.unrotated_to_display_point((rect[0], rect[1]))
        p1 = self.unrotated_to_display_point((rect[2], rect[3]))
        return (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]))

    def display_to_unrotated_rect(self, rect: Rect4) -> Rect4:
        p0 = self.display_to_unrotated_point((rect[0], rect[1]))
        p1 = self.display_to_unrotated_point((rect[2], rect[3]))
        return (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]))

    def unrotated_to_mediabox_point(self, point: Point) -> Point:
        """Translate CropBox-relative unrotated point into raw MediaBox point coordinates."""
        return (float(point[0]) + self.cropbox[0], float(point[1]) + self.cropbox[1])

    @staticmethod
    def _validate_scale(scale: float) -> float:
        s = float(scale)
        if not isfinite(s) or s <= 0:
            raise ValueError("Масштаб рендеринга должен быть положительным.")
        return s

    def display_to_pixmap_point(self, point: Point, scale: float) -> Point:
        s = self._validate_scale(scale)
        return (float(point[0]) * s, float(point[1]) * s)

    def pixmap_to_display_point(self, point: Point, scale: float) -> Point:
        s = self._validate_scale(scale)
        return (float(point[0]) / s, float(point[1]) / s)

    def unrotated_to_pixmap_point(self, point: Point, scale: float) -> Point:
        return self.display_to_pixmap_point(self.unrotated_to_display_point(point), scale)

    def pixmap_to_unrotated_point(self, point: Point, scale: float) -> Point:
        return self.display_to_unrotated_point(self.pixmap_to_display_point(point, scale))

    def unrotated_to_pixmap_rect(self, rect: Rect4, scale: float) -> Rect4:
        d_rect = self.unrotated_to_display_rect(rect)
        s = self._validate_scale(scale)
        return (d_rect[0] * s, d_rect[1] * s, d_rect[2] * s, d_rect[3] * s)

    def pixmap_to_unrotated_rect(self, rect: Rect4, scale: float) -> Rect4:
        s = self._validate_scale(scale)
        d_rect = (rect[0] / s, rect[1] / s, rect[2] / s, rect[3] / s)
        return self.display_to_unrotated_rect(d_rect)

    def unrotated_to_viewport_point(self, point: Point, view_transform: ViewTransform) -> Point:
        return view_transform.to_view(self.unrotated_to_display_point(point))

    def viewport_to_unrotated_point(self, point: Point, view_transform: ViewTransform) -> Point:
        return self.display_to_unrotated_point(view_transform.to_source(point))


@dataclass(frozen=True)
class PdfTextOverlay:
    """Immutable vector text box stored in unrotated CropBox-relative PDF points."""

    id: str
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    text: str
    font_family: str = "sans"
    font_size_pt: float = 12.0
    color_hex: str = "#111827"
    align: str = "left"
    rotation_deg: int = 0
    opacity: float = 1.0

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Идентификатор текстового блока не задан.")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("Введите текст надписи.")
        coords = (self.x_pt, self.y_pt, self.width_pt, self.height_pt)
        if any(not isfinite(float(v)) for v in coords):
            raise ValueError("Координаты и размеры текстового блока должны быть конечными числами.")
        if float(self.width_pt) <= 0 or float(self.height_pt) <= 0:
            raise ValueError("Ширина и высота текстового блока должны быть положительными.")
        if self.font_family not in VALID_FONT_FAMILIES:
            raise ValueError(f"Неизвестное семейство шрифта: {self.font_family}.")
        if self.align not in TEXT_ALIGNS:
            raise ValueError(f"Недопустимое выравнивание текста: {self.align}.")
        if not isfinite(float(self.font_size_pt)) or not (
            FONT_SIZE_MIN_PT <= float(self.font_size_pt) <= FONT_SIZE_MAX_PT
        ):
            raise ValueError(
                f"Размер шрифта должен быть от {FONT_SIZE_MIN_PT:g} до {FONT_SIZE_MAX_PT:g} pt."
            )
        if not isfinite(float(self.opacity)) or not (
            OPACITY_MIN <= float(self.opacity) <= OPACITY_MAX
        ):
            raise ValueError(
                f"Непрозрачность текста должна быть от {int(OPACITY_MIN * 100)}% "
                f"до {int(OPACITY_MAX * 100)}%."
            )
        if int(self.rotation_deg) != float(self.rotation_deg) or int(self.rotation_deg) % 90 != 0:
            raise ValueError("Поворот текста в PDF должен быть кратен 90°.")
        parse_hex_color(self.color_hex)
        object.__setattr__(self, "x_pt", float(self.x_pt))
        object.__setattr__(self, "y_pt", float(self.y_pt))
        object.__setattr__(self, "width_pt", float(self.width_pt))
        object.__setattr__(self, "height_pt", float(self.height_pt))
        object.__setattr__(self, "font_size_pt", float(self.font_size_pt))
        object.__setattr__(self, "opacity", float(self.opacity))
        object.__setattr__(self, "rotation_deg", int(self.rotation_deg) % 360)


def validate_png_bytes(png_bytes: bytes) -> tuple[int, int]:
    """Verify raw PNG bytes are valid, non-empty, and within pixel/size budgets."""
    if not isinstance(png_bytes, bytes) or not png_bytes:
        raise ValueError("Файл PNG-подписи пуст.")
    if len(png_bytes) > MAX_SIGNATURE_IMAGE_BYTES:
        raise ValueError("Размер файла PNG-подписи превышает допустимый предел (16 МиБ).")
    if not png_bytes.startswith(_PNG_HEADER):
        raise ValueError("Файл подписи не является корректным изображением PNG.")
    try:
        with BytesIO(png_bytes) as buf, Image.open(buf) as im:
            if im.format != "PNG":
                raise ValueError("Файл подписи не является изображением PNG.")
            width, height = im.size
            if width <= 0 or height <= 0:
                raise ValueError("Размеры PNG-подписи должны быть положительными.")
            if width * height > MAX_SIGNATURE_IMAGE_PIXELS:
                raise ValueError("PNG-подпись слишком велика по числу пикселей (более 16 Мп).")
            im.load()
            return int(width), int(height)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Не удалось прочитать изображение PNG-подписи.") from exc


def load_png_signature_bytes(
    path: str | Path, *, original_guard: OriginalGuard | None = None
) -> tuple[bytes, int, int]:
    """Read and validate a local PNG signature image without writing or copying assets."""
    target = Path(path)
    if not target.is_file():
        raise ValueError(f"Файл PNG-подписи не найден: «{target.name}».")
    if target.stat().st_size > MAX_SIGNATURE_IMAGE_BYTES:
        raise ValueError("Размер файла PNG-подписи превышает допустимый предел (16 МиБ).")
    data = target.read_bytes()
    width, height = validate_png_bytes(data)
    guard = original_guard if original_guard is not None else get_default_original_guard()
    guard.register(target)
    return data, width, height


def measure_stamp_box(
    label: str,
    font_family: str = "sans-bold",
    size_pt: float = 18.0,
    rotation_deg: int = 0,
) -> tuple[float, float]:
    """Compute generous unrotated stamp dimensions in PDF points for ``label``."""
    pil_font = load_pil_font(font_family, size_pt, 72.0)
    normalized = label.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n") or [label]
    max_line_w = max(float(pil_font.getlength(line)) for line in lines)
    disp_w = max(float(ceil(max_line_w + float(size_pt) * 0.8 + 8.0)), 22.0)
    disp_h = max(float(ceil(len(lines) * float(size_pt) * 1.45 + 6.0)), 20.0)
    if int(rotation_deg) % 360 in (90, 270):
        return disp_h, disp_w
    return disp_w, disp_h


@dataclass(frozen=True)
class PdfWhiteoutOverlay:
    """Opaque masking rectangle stored in unrotated CropBox-relative PDF points."""

    id: str
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    color_hex: str = "#ffffff"

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Идентификатор области замазки не задан.")
        coords = (self.x_pt, self.y_pt, self.width_pt, self.height_pt)
        if any(not isfinite(float(v)) for v in coords):
            raise ValueError("Координаты и размеры области замазки должны быть конечными числами.")
        if float(self.width_pt) <= 0 or float(self.height_pt) <= 0:
            raise ValueError("Ширина и высота области замазки должны быть положительными.")
        parse_hex_color(self.color_hex)
        object.__setattr__(self, "x_pt", float(self.x_pt))
        object.__setattr__(self, "y_pt", float(self.y_pt))
        object.__setattr__(self, "width_pt", float(self.width_pt))
        object.__setattr__(self, "height_pt", float(self.height_pt))


@dataclass(frozen=True)
class PdfStampOverlay:
    """Immutable quick stamp (✓, ✕, DD.MM.YYYY date, or custom text) in unrotated PDF points."""

    id: str
    kind: str
    x_pt: float
    y_pt: float
    size_pt: float = 18.0
    color_hex: str = "#111827"
    label: str = ""
    width_pt: float = 0.0
    height_pt: float = 0.0
    font_family: str = "sans-bold"
    rotation_deg: int = 0
    opacity: float = 1.0

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Идентификатор штампа не задан.")
        if self.kind not in VALID_STAMP_KINDS:
            raise ValueError(f"Неизвестный тип штампа: {self.kind}.")
        if self.font_family not in VALID_FONT_FAMILIES:
            raise ValueError(f"Неизвестное семейство шрифта: {self.font_family}.")
        if not isfinite(float(self.size_pt)) or not (
            FONT_SIZE_MIN_PT <= float(self.size_pt) <= FONT_SIZE_MAX_PT
        ):
            raise ValueError(
                f"Размер штампа должен быть от {FONT_SIZE_MIN_PT:g} до {FONT_SIZE_MAX_PT:g} pt."
            )
        if not isfinite(float(self.opacity)) or not (
            OPACITY_MIN <= float(self.opacity) <= OPACITY_MAX
        ):
            raise ValueError(
                f"Непрозрачность штампа должна быть от {int(OPACITY_MIN * 100)}% "
                f"до {int(OPACITY_MAX * 100)}%."
            )
        if int(self.rotation_deg) != float(self.rotation_deg) or int(self.rotation_deg) % 90 != 0:
            raise ValueError("Поворот штампа в PDF должен быть кратен 90°.")
        parse_hex_color(self.color_hex)

        resolved_label = self.label if isinstance(self.label, str) else ""
        if not resolved_label.strip():
            if self.kind in _STAMP_DEFAULT_LABELS:
                resolved_label = _STAMP_DEFAULT_LABELS[self.kind]
            elif self.kind == "date":
                resolved_label = date.today().strftime("%d.%m.%Y")
            else:
                raise ValueError("Введите текст штампа.")

        rot = int(self.rotation_deg) % 360
        w = float(self.width_pt)
        h = float(self.height_pt)
        if w == 0.0 or h == 0.0:
            auto_w, auto_h = measure_stamp_box(
                resolved_label, self.font_family, float(self.size_pt), rot
            )
            if w == 0.0:
                w = auto_w
            if h == 0.0:
                h = auto_h

        coords = (self.x_pt, self.y_pt, w, h)
        if any(not isfinite(float(v)) for v in coords):
            raise ValueError("Координаты и размеры штампа должны быть конечными числами.")
        if w <= 0 or h <= 0:
            raise ValueError("Ширина и высота штампа должны быть положительными.")

        object.__setattr__(self, "x_pt", float(self.x_pt))
        object.__setattr__(self, "y_pt", float(self.y_pt))
        object.__setattr__(self, "size_pt", float(self.size_pt))
        object.__setattr__(self, "label", resolved_label)
        object.__setattr__(self, "width_pt", w)
        object.__setattr__(self, "height_pt", h)
        object.__setattr__(self, "rotation_deg", rot)
        object.__setattr__(self, "opacity", float(self.opacity))


@dataclass(frozen=True)
class PdfInkOverlay:
    """Immutable freehand vector signature polylines stored verbatim in unrotated PDF points."""

    id: str
    strokes_pt: tuple[StrokePoints, ...]
    stroke_width_pt: float = 2.0
    color_hex: str = "#111827"
    opacity: float = 1.0

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Идентификатор подписи не задан.")
        if not isfinite(float(self.stroke_width_pt)) or not (
            INK_WIDTH_MIN_PT <= float(self.stroke_width_pt) <= INK_WIDTH_MAX_PT
        ):
            raise ValueError(
                f"Толщина линии подписи должна быть от {INK_WIDTH_MIN_PT:g} "
                f"до {INK_WIDTH_MAX_PT:g} pt."
            )
        if not isfinite(float(self.opacity)) or not (
            OPACITY_MIN <= float(self.opacity) <= OPACITY_MAX
        ):
            raise ValueError(
                f"Непрозрачность подписи должна быть от {int(OPACITY_MIN * 100)}% "
                f"до {int(OPACITY_MAX * 100)}%."
            )
        parse_hex_color(self.color_hex)

        coerced_strokes: list[StrokePoints] = []
        total_points = 0
        for raw_stroke in self.strokes_pt:
            coerced_pts: list[tuple[float, float]] = []
            for pt in raw_stroke:
                if len(pt) != 2:
                    raise ValueError("Точка штриха подписи должна содержать две координаты.")
                px, py = float(pt[0]), float(pt[1])
                if not isfinite(px) or not isfinite(py):
                    raise ValueError("Координаты штриха подписи должны быть конечными числами.")
                coerced_pts.append((px, py))
                total_points += 1
                if total_points > MAX_INK_POINTS:
                    raise ValueError("Слишком много точек в рукописной подписи.")
            if not coerced_pts:
                raise ValueError("Штрих подписи не может быть пустым.")
            coerced_strokes.append(tuple(coerced_pts))
        if not coerced_strokes:
            raise ValueError("Добавьте хотя бы один штрих подписи.")

        object.__setattr__(self, "strokes_pt", tuple(coerced_strokes))
        object.__setattr__(self, "stroke_width_pt", float(self.stroke_width_pt))
        object.__setattr__(self, "opacity", float(self.opacity))

    @property
    def raw_bounds_pt(self) -> Rect4:
        xs = [pt[0] for stroke in self.strokes_pt for pt in stroke]
        ys = [pt[1] for stroke in self.strokes_pt for pt in stroke]
        return (min(xs), min(ys), max(xs), max(ys))

    @property
    def x_pt(self) -> float:
        return self.raw_bounds_pt[0]

    @property
    def y_pt(self) -> float:
        return self.raw_bounds_pt[1]

    @property
    def width_pt(self) -> float:
        b = self.raw_bounds_pt
        return max(1.0, b[2] - b[0])

    @property
    def height_pt(self) -> float:
        b = self.raw_bounds_pt
        return max(1.0, b[3] - b[1])

    def translated(self, dx_pt: float, dy_pt: float) -> "PdfInkOverlay":
        dx = float(dx_pt)
        dy = float(dy_pt)
        if not isfinite(dx) or not isfinite(dy):
            raise ValueError("Смещение подписи должно быть конечным числом.")
        moved = tuple(
            tuple((round(px + dx, 2), round(py + dy, 2)) for px, py in stroke)
            for stroke in self.strokes_pt
        )
        return replace(self, strokes_pt=moved)

    def scaled_to_rect(
        self, new_x: float, new_y: float, new_w: float, new_h: float
    ) -> "PdfInkOverlay":
        nx, ny, nw, nh = float(new_x), float(new_y), float(new_w), float(new_h)
        if any(not isfinite(v) for v in (nx, ny, nw, nh)) or nw <= 0 or nh <= 0:
            raise ValueError("Размеры рамки подписи должны быть положительными.")
        min_x, min_y, max_x, max_y = self.raw_bounds_pt
        old_w = max_x - min_x
        old_h = max_y - min_y
        scaled = []
        for stroke in self.strokes_pt:
            pts = []
            for px, py in stroke:
                sx = nx + (nw / 2.0 if old_w <= 1e-6 else (px - min_x) * (nw / old_w))
                sy = ny + (nh / 2.0 if old_h <= 1e-6 else (py - min_y) * (nh / old_h))
                pts.append((round(sx, 2), round(sy, 2)))
            scaled.append(tuple(pts))
        return replace(self, strokes_pt=tuple(scaled))


@dataclass(frozen=True)
class PdfImageOverlay:
    """Immutable transparent PNG signature overlay stored in memory (not persisted)."""

    id: str
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    png_bytes: bytes
    rotation_deg: int = 0
    opacity: float = 1.0

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Идентификатор изображения подписи не задан.")
        coords = (self.x_pt, self.y_pt, self.width_pt, self.height_pt)
        if any(not isfinite(float(v)) for v in coords):
            raise ValueError("Координаты и размеры подписи должны быть конечными числами.")
        if float(self.width_pt) <= 0 or float(self.height_pt) <= 0:
            raise ValueError("Ширина и высота PNG-подписи должны быть положительными.")
        if not isfinite(float(self.opacity)) or not (
            OPACITY_MIN <= float(self.opacity) <= OPACITY_MAX
        ):
            raise ValueError(
                f"Непрозрачность PNG-подписи должна быть от {int(OPACITY_MIN * 100)}% "
                f"до {int(OPACITY_MAX * 100)}%."
            )
        if int(self.rotation_deg) != float(self.rotation_deg) or int(self.rotation_deg) % 90 != 0:
            raise ValueError("Поворот изображения в PDF должен быть кратен 90°.")
        validate_png_bytes(self.png_bytes)
        object.__setattr__(self, "x_pt", float(self.x_pt))
        object.__setattr__(self, "y_pt", float(self.y_pt))
        object.__setattr__(self, "width_pt", float(self.width_pt))
        object.__setattr__(self, "height_pt", float(self.height_pt))
        object.__setattr__(self, "opacity", float(self.opacity))
        object.__setattr__(self, "rotation_deg", int(self.rotation_deg) % 360)


PdfOverlay = PdfTextOverlay | PdfWhiteoutOverlay | PdfStampOverlay | PdfInkOverlay | PdfImageOverlay


def ordered_page_overlays(
    overlays: tuple[PdfOverlay, ...] | list[PdfOverlay],
) -> tuple[PdfOverlay, ...]:
    """Return overlays in deterministic stacking order: whiteout beneath non-whiteout items."""
    whiteouts = [ov for ov in overlays if isinstance(ov, PdfWhiteoutOverlay)]
    foreground = [ov for ov in overlays if not isinstance(ov, PdfWhiteoutOverlay)]
    return tuple(whiteouts + foreground)


@dataclass(frozen=True)
class PdfFormFieldState:
    """Immutable AcroForm widget state keyed by source, page, widget xref, and group identity."""

    field_id: str
    field_group_id: str
    source_id: str
    original_page_index: int
    widget_xref: int
    widget_index: int
    parent_xref: int | None
    field_name: str
    field_label: str
    field_kind: str
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    value: str
    initial_value: str
    on_state: str | None = None
    off_state: str = "Off"
    export_states: tuple[str, ...] = ()
    choice_values: tuple[str, ...] = ()
    field_flags: int = 0
    is_read_only: bool = False
    is_multiline: bool = False
    has_javascript: bool = False
    is_calculated: bool = False
    text_fontsize: float = 0.0
    editable: bool = False
    read_only_reason: str | None = None

    @property
    def is_checked(self) -> bool:
        return self.field_kind == "checkbox" and self.value != self.off_state and bool(self.value)

    @property
    def is_modified(self) -> bool:
        return self.value != self.initial_value

    @property
    def display_title(self) -> str:
        return self.field_label.strip() or self.field_name


def build_page_form_fields(
    source_id: str,
    page_index: int,
    raw_fields: tuple[PdfFormFieldInfo, ...],
) -> tuple[PdfFormFieldState, ...]:
    """Convert worker-inspected AcroForm widgets on ``page_index`` into immutable states."""
    result: list[PdfFormFieldState] = []
    for raw in raw_fields:
        if raw.page_index != page_index:
            continue
        w_suffix = f"w{raw.widget_xref}" if raw.widget_xref > 0 else f"i{raw.widget_index}"
        field_id = f"{source_id}:p{page_index}:{w_suffix}"
        if raw.parent_xref is not None:
            group_id = f"{source_id}:grp-{raw.parent_xref}"
        else:
            group_id = f"{source_id}:p{page_index}-{w_suffix}"
        x0, y0, x1, y1 = raw.rect_pt
        result.append(
            PdfFormFieldState(
                field_id=field_id,
                field_group_id=group_id,
                source_id=source_id,
                original_page_index=page_index,
                widget_xref=raw.widget_xref,
                widget_index=raw.widget_index,
                parent_xref=raw.parent_xref,
                field_name=raw.field_name,
                field_label=raw.field_label,
                field_kind=raw.field_kind,
                x_pt=float(x0),
                y_pt=float(y0),
                width_pt=float(x1 - x0),
                height_pt=float(y1 - y0),
                value=raw.initial_value,
                initial_value=raw.initial_value,
                on_state=raw.on_state,
                off_state=raw.off_state,
                export_states=raw.export_states,
                choice_values=raw.choice_values,
                field_flags=raw.field_flags,
                is_read_only=raw.is_read_only,
                is_multiline=raw.is_multiline,
                has_javascript=raw.has_javascript,
                is_calculated=raw.is_calculated,
                text_fontsize=raw.text_fontsize,
                editable=raw.editable,
                read_only_reason=raw.read_only_reason,
            )
        )
    return tuple(result)


@dataclass(frozen=True)
class PdfSource:
    """Registered local PDF source with fingerprint and inspected limitations."""

    source_id: str
    path: Path
    fingerprint: SourceFingerprint
    page_count: int
    capabilities: PdfDocumentCapabilities


@dataclass(frozen=True)
class PdfPageState:
    """Immutable page state carrying stable ID, rotation offset, overlays, and form fields."""

    page_id: str
    source_id: str
    original_page_index: int
    geometry: PdfPageGeometryInfo
    extra_turns: int = 0
    overlays: tuple[PdfOverlay, ...] = ()
    form_fields: tuple[PdfFormFieldState, ...] = ()

    @property
    def adapter(self) -> PdfPageCoordinateAdapter:
        return PdfPageCoordinateAdapter(
            mediabox=self.geometry.mediabox,
            cropbox=self.geometry.cropbox,
            base_rotation=self.geometry.rotation,
            extra_turns=self.extra_turns,
        )

    @property
    def effective_rotation(self) -> int:
        return self.adapter.effective_rotation

    @property
    def display_size_pt(self) -> tuple[float, float]:
        return self.adapter.display_size_pt


@dataclass(frozen=True)
class PdfEncryptionStatus:
    """Resolved export encryption status for the currently active session pages."""

    any_encrypted: bool
    single_encrypted: bool
    requires_explicit_choice: bool
    encrypted_source_names: tuple[str, ...] = ()
    encryption_descriptions: tuple[str, ...] = ()


@dataclass(frozen=True)
class PdfSessionSnapshot:
    """Immutable revision snapshot of a ``PdfDocumentSession`` for background export/save."""

    session_generation: int
    revision: int
    sources: tuple[tuple[str, PdfSource], ...]
    pages: tuple[PdfPageState, ...]
    credentials: tuple[tuple[str, str], ...] = dataclass_field(default=(), repr=False)


@dataclass(frozen=True)
class RenderResult:
    """Stamped page raster result checked against current session revision before display."""

    session_generation: int
    source_id: str
    page_id: str
    revision: int
    scale: float
    extra_turns: int
    image: RenderedImage


def create_upright_text_overlay(
    page: PdfPageState,
    *,
    overlay_id: str,
    display_x_pt: float,
    display_y_pt: float,
    display_width_pt: float,
    display_height_pt: float,
    text: str,
    font_family: str = "sans",
    font_size_pt: float = 12.0,
    color_hex: str = "#111827",
    align: str = "left",
    opacity: float = 1.0,
) -> PdfTextOverlay:
    """Convert a display-space upright text rectangle into an unrotated ``PdfTextOverlay``."""
    vals = (display_x_pt, display_y_pt, display_width_pt, display_height_pt)
    if any(not isfinite(float(v)) for v in vals):
        raise ValueError("Координаты и размеры текстового блока должны быть конечными числами.")
    if float(display_width_pt) <= 0 or float(display_height_pt) <= 0:
        raise ValueError("Ширина и высота текстового блока должны быть положительными.")
    unrot = page.adapter.display_to_unrotated_rect(
        (
            float(display_x_pt),
            float(display_y_pt),
            float(display_x_pt) + float(display_width_pt),
            float(display_y_pt) + float(display_height_pt),
        )
    )
    return PdfTextOverlay(
        id=overlay_id,
        x_pt=unrot[0],
        y_pt=unrot[1],
        width_pt=unrot[2] - unrot[0],
        height_pt=unrot[3] - unrot[1],
        text=text,
        font_family=font_family,
        font_size_pt=font_size_pt,
        color_hex=color_hex,
        align=align,
        rotation_deg=page.effective_rotation,
        opacity=opacity,
    )


def create_upright_whiteout_overlay(
    page: PdfPageState,
    *,
    overlay_id: str,
    display_x_pt: float,
    display_y_pt: float,
    display_width_pt: float,
    display_height_pt: float,
    color_hex: str = "#ffffff",
) -> PdfWhiteoutOverlay:
    """Convert a display-space whiteout rectangle into an unrotated ``PdfWhiteoutOverlay``."""
    vals = (display_x_pt, display_y_pt, display_width_pt, display_height_pt)
    if any(not isfinite(float(v)) for v in vals):
        raise ValueError("Координаты и размеры области замазки должны быть конечными числами.")
    if float(display_width_pt) <= 0 or float(display_height_pt) <= 0:
        raise ValueError("Ширина и высота области замазки должны быть положительными.")
    unrot = page.adapter.display_to_unrotated_rect(
        (
            float(display_x_pt),
            float(display_y_pt),
            float(display_x_pt) + float(display_width_pt),
            float(display_y_pt) + float(display_height_pt),
        )
    )
    return PdfWhiteoutOverlay(
        id=overlay_id,
        x_pt=round(unrot[0], 2),
        y_pt=round(unrot[1], 2),
        width_pt=round(unrot[2] - unrot[0], 2),
        height_pt=round(unrot[3] - unrot[1], 2),
        color_hex=color_hex,
    )


def create_upright_stamp_overlay(
    page: PdfPageState,
    *,
    overlay_id: str,
    kind: str,
    display_x_pt: float,
    display_y_pt: float,
    size_pt: float = 18.0,
    color_hex: str = "#111827",
    label: str = "",
    font_family: str = "sans-bold",
    opacity: float = 1.0,
    stamp_date: date | None = None,
) -> PdfStampOverlay:
    """Create a page-clamped upright ``PdfStampOverlay`` resolving ``date`` once on insertion."""
    if not isfinite(float(display_x_pt)) or not isfinite(float(display_y_pt)):
        raise ValueError("Координаты штампа должны быть конечными числами.")
    if kind not in VALID_STAMP_KINDS:
        raise ValueError(f"Неизвестный тип штампа: {kind}.")
    resolved_label = label if isinstance(label, str) else ""
    if not resolved_label.strip():
        if kind in _STAMP_DEFAULT_LABELS:
            resolved_label = _STAMP_DEFAULT_LABELS[kind]
        elif kind == "date":
            resolved_day = stamp_date if stamp_date is not None else date.today()
            resolved_label = resolved_day.strftime("%d.%m.%Y")
        else:
            raise ValueError("Введите текст штампа.")

    box_w, box_h = measure_stamp_box(resolved_label, font_family, size_pt, 0)
    disp_w, disp_h = page.adapter.display_size_pt
    clamped_w = min(box_w, max(8.0, disp_w))
    clamped_h = min(box_h, max(8.0, disp_h))
    bx = max(0.0, min(float(display_x_pt), disp_w - clamped_w))
    by = max(0.0, min(float(display_y_pt), disp_h - clamped_h))
    unrot = page.adapter.display_to_unrotated_rect((bx, by, bx + clamped_w, by + clamped_h))
    return PdfStampOverlay(
        id=overlay_id,
        kind=kind,
        x_pt=round(unrot[0], 2),
        y_pt=round(unrot[1], 2),
        size_pt=float(size_pt),
        color_hex=color_hex,
        label=resolved_label,
        width_pt=round(unrot[2] - unrot[0], 2),
        height_pt=round(unrot[3] - unrot[1], 2),
        font_family=font_family,
        rotation_deg=page.effective_rotation,
        opacity=opacity,
    )


def create_upright_image_overlay(
    page: PdfPageState,
    *,
    overlay_id: str,
    display_x_pt: float,
    display_y_pt: float,
    display_width_pt: float,
    display_height_pt: float,
    png_bytes: bytes,
    opacity: float = 1.0,
) -> PdfImageOverlay:
    """Convert a display-space PNG signature rectangle into an unrotated ``PdfImageOverlay``."""
    vals = (display_x_pt, display_y_pt, display_width_pt, display_height_pt)
    if any(not isfinite(float(v)) for v in vals):
        raise ValueError("Координаты и размеры PNG-подписи должны быть конечными числами.")
    if float(display_width_pt) <= 0 or float(display_height_pt) <= 0:
        raise ValueError("Ширина и высота PNG-подписи должны быть положительными.")
    unrot = page.adapter.display_to_unrotated_rect(
        (
            float(display_x_pt),
            float(display_y_pt),
            float(display_x_pt) + float(display_width_pt),
            float(display_y_pt) + float(display_height_pt),
        )
    )
    return PdfImageOverlay(
        id=overlay_id,
        x_pt=round(unrot[0], 2),
        y_pt=round(unrot[1], 2),
        width_pt=round(unrot[2] - unrot[0], 2),
        height_pt=round(unrot[3] - unrot[1], 2),
        png_bytes=png_bytes,
        rotation_deg=page.effective_rotation,
        opacity=opacity,
    )


def _check_box_text_fit(
    text: str,
    font_family: str,
    size_pt: float,
    width_pt: float,
    height_pt: float,
    rotation_deg: int,
    *,
    kind_noun: str,
) -> str | None:
    try:
        validate_text_glyphs(text, font_family)
    except ValueError as exc:
        return str(exc)

    box_w = height_pt if rotation_deg in (90, 270) else width_pt
    box_h = width_pt if rotation_deg in (90, 270) else height_pt
    font = load_pil_font(font_family, size_pt, 72.0)

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = normalized.split("\n")
    total_lines = 0
    for para in paragraphs:
        words = para.split()
        if not words:
            total_lines += 1
            continue
        current = ""
        for word in words:
            if font.getlength(word) > box_w + 1.0:
                return (
                    f"{kind_noun} слишком широк для выбранной рамки. "
                    "Увеличьте ширину рамки или уменьшите размер шрифта."
                )
            candidate = word if not current else f"{current} {word}"
            if font.getlength(candidate) <= box_w + 0.5:
                current = candidate
            else:
                total_lines += 1
                current = word
        if current:
            total_lines += 1

    required_h = total_lines * size_pt * 1.2
    if required_h > box_h + 1.5:
        return (
            f"{kind_noun} не помещается по высоте выбранной рамки. "
            "Увеличьте высоту рамки или уменьшите размер шрифта."
        )
    return None


def check_text_overlay_fit(overlay: PdfTextOverlay) -> str | None:
    """Estimate whether ``overlay`` text fits inside its box; return a Russian error or None."""
    return _check_box_text_fit(
        overlay.text,
        overlay.font_family,
        overlay.font_size_pt,
        overlay.width_pt,
        overlay.height_pt,
        overlay.rotation_deg,
        kind_noun="Текст",
    )


def check_overlay_fit(overlay: PdfOverlay) -> str | None:
    """Estimate whether any text/stamp overlay fits inside its box; return Russian error or None."""
    if isinstance(overlay, PdfTextOverlay):
        return check_text_overlay_fit(overlay)
    if isinstance(overlay, PdfStampOverlay):
        return _check_box_text_fit(
            overlay.label,
            overlay.font_family,
            overlay.size_pt,
            overlay.width_pt,
            overlay.height_pt,
            overlay.rotation_deg,
            kind_noun="Штамп",
        )
    return None


def validate_overlay_for_page(overlay: PdfOverlay, page: PdfPageState) -> None:
    """Validate glyph/PNG constraints and unrotated page bounds without clipping or shrinking."""
    adapter = page.adapter
    if isinstance(overlay, PdfTextOverlay):
        validate_text_glyphs(overlay.text, overlay.font_family)
        noun = "Текстовый блок"
    elif isinstance(overlay, PdfStampOverlay):
        validate_text_glyphs(overlay.label, overlay.font_family)
        noun = "Штамп"
    elif isinstance(overlay, PdfWhiteoutOverlay):
        noun = "Область замазки"
    elif isinstance(overlay, PdfImageOverlay):
        validate_png_bytes(overlay.png_bytes)
        noun = "PNG-подпись"
    elif isinstance(overlay, PdfInkOverlay):
        min_x, min_y, max_x, max_y = overlay.raw_bounds_pt
        if (
            min_x < -_BOUNDS_EPSILON_PT
            or min_y < -_BOUNDS_EPSILON_PT
            or max_x > adapter.unrotated_width_pt + _BOUNDS_EPSILON_PT
            or max_y > adapter.unrotated_height_pt + _BOUNDS_EPSILON_PT
        ):
            raise ValueError(
                f"Подпись «{overlay.id}» выходит за пределы страницы "
                f"{page.original_page_index + 1}. Переместите или уменьшите рамку."
            )
        return
    else:
        raise ValueError("Неизвестный тип элемента PDF.")

    x0 = overlay.x_pt
    y0 = overlay.y_pt
    x1 = overlay.x_pt + overlay.width_pt
    y1 = overlay.y_pt + overlay.height_pt
    if (
        x0 < -_BOUNDS_EPSILON_PT
        or y0 < -_BOUNDS_EPSILON_PT
        or x1 > adapter.unrotated_width_pt + _BOUNDS_EPSILON_PT
        or y1 > adapter.unrotated_height_pt + _BOUNDS_EPSILON_PT
    ):
        raise ValueError(
            f"{noun} «{overlay.id}» выходит за пределы страницы "
            f"{page.original_page_index + 1}. Переместите или уменьшите рамку."
        )


class PdfDocumentSession:
    """Stateful pure-Python model coordinating lazy page rendering and overlay edits via T-19."""

    def __init__(
        self,
        *,
        session_generation: int,
        sources: dict[str, PdfSource],
        pages: list[PdfPageState],
        credentials: dict[str, str] | None = None,
        original_guard: OriginalGuard | None = None,
    ):
        self.session_generation = int(session_generation)
        self.revision = 1
        self._sources: dict[str, PdfSource] = dict(sources)
        self._pages: list[PdfPageState] = list(pages)
        self._credentials: dict[str, str] = dict(credentials or {})
        self._original_guard = (
            original_guard if original_guard is not None else get_default_original_guard()
        )
        self._overlay_seq = 0

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
        password: str | None = None,
        worker: PdfWorkerClient | None = None,
        original_guard: OriginalGuard | None = None,
    ) -> "PdfDocumentSession":
        target = Path(path)
        if not target.is_file():
            raise ValueError(f"Файл PDF не найден: «{target.name}».")
        resolved = target.resolve()
        guard = original_guard if original_guard is not None else get_default_original_guard()
        fp = fingerprint_file(resolved)
        guard.record_fingerprint(fp)

        session_gen = _next_session_generation()
        client = worker if worker is not None else get_default_pdf_worker()
        info: PdfDetailedInfo = client.inspect_pdf_detailed(
            resolved, password=password, session_id=session_gen, revision=1
        )
        source_id = _next_source_id()
        source = PdfSource(
            source_id=source_id,
            path=resolved,
            fingerprint=fp,
            page_count=info.page_count,
            capabilities=info.capabilities,
        )
        pages = [
            PdfPageState(
                page_id=_next_page_id(),
                source_id=source_id,
                original_page_index=page_info.page_index,
                geometry=page_info,
                extra_turns=0,
                overlays=(),
                form_fields=build_page_form_fields(
                    source_id, page_info.page_index, info.form_fields
                ),
            )
            for page_info in info.pages
        ]
        creds = {source_id: password} if password is not None else {}
        return cls(
            session_generation=session_gen,
            sources={source_id: source},
            pages=pages,
            credentials=creds,
            original_guard=guard,
        )

    @property
    def sources(self) -> tuple[PdfSource, ...]:
        return tuple(self._sources.values())

    @property
    def active_sources(self) -> tuple[PdfSource, ...]:
        seen: set[str] = set()
        active: list[PdfSource] = []
        for page in self._pages:
            if page.source_id not in seen:
                seen.add(page.source_id)
                active.append(self._sources[page.source_id])
        return tuple(active)

    @property
    def pages(self) -> tuple[PdfPageState, ...]:
        return tuple(self._pages)

    @property
    def page_count(self) -> int:
        return len(self._pages)

    @property
    def limitations(self) -> tuple[str, ...]:
        seen: set[str] = set()
        notes: list[str] = []
        for source in self.active_sources:
            if (
                source.capabilities.blocking_reason
                and source.capabilities.blocking_reason not in seen
            ):
                seen.add(source.capabilities.blocking_reason)
                notes.append(source.capabilities.blocking_reason)
            for warning in source.capabilities.warnings:
                if warning not in seen:
                    seen.add(warning)
                    notes.append(warning)
        return tuple(notes)

    def get_source_password(self, source_id: str) -> str | None:
        if source_id not in self._sources:
            raise KeyError(f"Источник PDF {source_id!r} не найден в сессии.")
        return self._credentials.get(source_id)

    def apply_inspected_source_unlock(
        self,
        source_id: str,
        info: PdfDetailedInfo,
        password: str,
    ) -> PdfSource:
        """Apply owner-unlocked inspection capabilities and credentials to an open source."""
        source = self.get_source(source_id)
        if source.capabilities.is_encrypted and info.capabilities.auth_level not in (4, 6):
            raise ValueError(
                "Введённый пароль не предоставляет прав владельца для изменения этого PDF."
            )
        updated_source = replace(source, capabilities=info.capabilities)
        self._sources[source_id] = updated_source
        self._credentials[source_id] = password
        new_pages: list[PdfPageState] = []
        for page in self._pages:
            if page.source_id != source_id:
                new_pages.append(page)
                continue
            rebuilt_fields = build_page_form_fields(
                source_id, page.original_page_index, info.form_fields
            )
            new_pages.append(replace(page, form_fields=rebuilt_fields))
        self._pages = new_pages
        self.revision += 1
        return updated_source

    def unlock_source_owner(
        self,
        source_id: str,
        password: str,
        *,
        worker: PdfWorkerClient | None = None,
    ) -> PdfSource:
        """Re-inspect an already opened encrypted source with an owner password."""
        source = self.get_source(source_id)
        self._original_guard.validate_source(source.path, expected=source.fingerprint)
        client = worker if worker is not None else get_default_pdf_worker()
        info: PdfDetailedInfo = client.inspect_pdf_detailed(
            source.path,
            password=password,
            session_id=self.session_generation,
            revision=self.revision,
        )
        return self.apply_inspected_source_unlock(source_id, info, password)

    @property
    def is_structurally_modified(self) -> bool:
        active = self.active_sources
        if len(active) != 1 or not self._pages:
            return True
        primary = active[0]
        return [p.original_page_index for p in self._pages] != list(range(primary.page_count))

    def structural_loss_warnings(
        self,
        *,
        action: str = "edit",
        extra_capabilities: tuple[PdfDocumentCapabilities, ...] = (),
    ) -> tuple[str, ...]:
        """Return Russian warnings if structural edits may strip or alter document features."""
        all_caps = [src.capabilities for src in self.active_sources] + list(extra_capabilities)
        warnings: list[str] = []
        is_merge = action == "merge" or len(self.active_sources) > 1 or bool(extra_capabilities)
        if any(caps.has_signatures for caps in all_caps):
            warnings.append(
                "При изменении порядка, удалении или объединении страниц цифровые подписи "
                "не сохранят юридическую действительность."
            )
        if any(caps.has_attachments for caps in all_caps):
            warnings.append(
                "При изменении порядка, удалении или объединении страниц встроенные вложения "
                "исходного PDF не переносятся в сохранённый документ."
            )
        if is_merge and any(caps.has_toc for caps in all_caps):
            warnings.append(
                "При объединении нескольких PDF оглавление (закладки) не объединяется автоматически."
            )
        return tuple(warnings)

    def encryption_export_status(self) -> PdfEncryptionStatus:
        active = self.active_sources
        encrypted = [src for src in active if src.capabilities.is_encrypted]
        any_encrypted = bool(encrypted)
        single_encrypted = len(active) == 1 and len(encrypted) == 1
        requires_explicit_choice = len(active) > 1 and any_encrypted
        descs: list[str] = []
        for src in encrypted:
            desc = src.capabilities.encryption_desc or "Шифрование PDF"
            if desc not in descs:
                descs.append(desc)
        return PdfEncryptionStatus(
            any_encrypted=any_encrypted,
            single_encrypted=single_encrypted,
            requires_explicit_choice=requires_explicit_choice,
            encrypted_source_names=tuple(src.path.name for src in encrypted),
            encryption_descriptions=tuple(descs),
        )

    def replace_pages(self, pages: tuple[PdfPageState, ...] | list[PdfPageState]) -> None:
        if not pages:
            raise ValueError("Документ должен содержать хотя бы одну страницу.")
        seen_ids: set[str] = set()
        for page in pages:
            if page.source_id not in self._sources:
                raise KeyError(f"Источник PDF {page.source_id!r} не найден в сессии.")
            if page.page_id in seen_ids:
                raise ValueError(f"Повторяющийся идентификатор страницы: {page.page_id!r}.")
            seen_ids.add(page.page_id)
        self._pages = list(pages)
        self.revision += 1

    def next_overlay_id(self, prefix: str = "txt") -> str:
        self._overlay_seq += 1
        return f"{prefix}-{self._overlay_seq}"

    def _find_page_index(self, page_id: str) -> int:
        for idx, page in enumerate(self._pages):
            if page.page_id == page_id:
                return idx
        raise KeyError(f"Страница с идентификатором {page_id!r} не найдена в сессии.")

    def get_page(self, page_id: str) -> PdfPageState:
        return self._pages[self._find_page_index(page_id)]

    def get_source(self, source_id: str) -> PdfSource:
        if source_id not in self._sources:
            raise KeyError(f"Источник PDF {source_id!r} не найден в сессии.")
        return self._sources[source_id]

    def validate_sources(self, *, guard: OriginalGuard | None = None) -> None:
        active_guard = guard if guard is not None else self._original_guard
        for source in self._sources.values():
            active_guard.validate_source(source.path, expected=source.fingerprint)

    def add_overlay(self, page_id: str, overlay: PdfOverlay) -> PdfPageState:
        idx = self._find_page_index(page_id)
        page = self._pages[idx]
        if any(existing.id == overlay.id for existing in page.overlays):
            raise ValueError(f"Элемент с идентификатором «{overlay.id}» уже существует.")
        validate_overlay_for_page(overlay, page)
        updated = replace(page, overlays=page.overlays + (overlay,))
        self._pages[idx] = updated
        self.revision += 1
        return updated

    def update_overlay(self, page_id: str, overlay: PdfOverlay) -> PdfPageState:
        idx = self._find_page_index(page_id)
        page = self._pages[idx]
        validate_overlay_for_page(overlay, page)
        found = False
        new_overlays: list[PdfOverlay] = []
        for existing in page.overlays:
            if existing.id == overlay.id:
                new_overlays.append(overlay)
                found = True
            else:
                new_overlays.append(existing)
        if not found:
            raise KeyError(f"Элемент {overlay.id!r} не найден на странице {page_id!r}.")
        updated = replace(page, overlays=tuple(new_overlays))
        self._pages[idx] = updated
        self.revision += 1
        return updated

    def remove_overlay(self, page_id: str, overlay_id: str) -> PdfPageState:
        idx = self._find_page_index(page_id)
        page = self._pages[idx]
        remaining = tuple(ov for ov in page.overlays if ov.id != overlay_id)
        if len(remaining) == len(page.overlays):
            raise KeyError(f"Элемент {overlay_id!r} не найден на странице {page_id!r}.")
        updated = replace(page, overlays=remaining)
        self._pages[idx] = updated
        self.revision += 1
        return updated

    def add_text_overlay(self, page_id: str, overlay: PdfTextOverlay) -> PdfPageState:
        return self.add_overlay(page_id, overlay)

    def update_text_overlay(self, page_id: str, overlay: PdfTextOverlay) -> PdfPageState:
        return self.update_overlay(page_id, overlay)

    def remove_text_overlay(self, page_id: str, overlay_id: str) -> PdfPageState:
        return self.remove_overlay(page_id, overlay_id)

    def get_form_field(self, field_id: str) -> tuple[PdfPageState, PdfFormFieldState]:
        for page in self._pages:
            for field in page.form_fields:
                if field.field_id == field_id:
                    return page, field
        raise KeyError(f"Поле формы {field_id!r} не найдено в документе.")

    def linked_form_field_count(self, field_id: str) -> int:
        _, target = self.get_form_field(field_id)
        return sum(
            1
            for page in self._pages
            for field in page.form_fields
            if field.source_id == target.source_id and field.field_group_id == target.field_group_id
        )

    def set_form_field_value(self, field_id: str, value: str) -> PdfPageState:
        target_page, target = self.get_form_field(field_id)
        if not target.editable:
            raise ValueError(
                target.read_only_reason
                or f"Поле «{target.display_title}» открыто только для чтения."
            )
        if not isinstance(value, str):
            raise ValueError(f"Значение поля «{target.display_title}» должно быть строкой.")
        if target.field_kind == "checkbox":
            allowed = {target.off_state}
            if target.on_state:
                allowed.add(target.on_state)
            if value not in allowed:
                raise ValueError(
                    f"Недопустимое состояние флажка «{target.display_title}»: {value!r}."
                )
        elif target.field_kind != "text":
            raise ValueError(f"Редактирование поля «{target.display_title}» не поддерживается.")

        changed = False
        target_idx = self._find_page_index(target_page.page_id)
        for idx, page in enumerate(self._pages):
            new_fields: list[PdfFormFieldState] = []
            page_changed = False
            for field in page.form_fields:
                if (
                    field.source_id == target.source_id
                    and field.field_group_id == target.field_group_id
                ):
                    if field.value != value:
                        page_changed = True
                        changed = True
                    new_fields.append(replace(field, value=value))
                else:
                    new_fields.append(field)
            if page_changed:
                self._pages[idx] = replace(page, form_fields=tuple(new_fields))
        if changed:
            self.revision += 1
        return self._pages[target_idx]

    def toggle_checkbox_field(self, field_id: str) -> PdfPageState:
        _, target = self.get_form_field(field_id)
        if target.field_kind != "checkbox":
            raise ValueError(f"Поле «{target.display_title}» не является флажком.")
        if not target.editable or not target.on_state:
            raise ValueError(
                target.read_only_reason
                or f"Флажок «{target.display_title}» открыт только для чтения."
            )
        next_val = target.off_state if target.is_checked else target.on_state
        return self.set_form_field_value(field_id, next_val)

    def rotate_page(self, page_id: str, turns: int = 1) -> PdfPageState:
        idx = self._find_page_index(page_id)
        page = self._pages[idx]
        delta = int(turns) % 4
        if delta == 0:
            return page
        # Overlays stay stored in unrotated PDF points; only display turns change.
        updated = replace(page, extra_turns=(page.extra_turns + delta) % 4)
        self._pages[idx] = updated
        self.revision += 1
        return updated

    def move_page(self, page_id: str, new_index: int) -> int:
        old_idx = self._find_page_index(page_id)
        if not (0 <= new_index < len(self._pages)):
            raise ValueError("Целевая позиция страницы находится за пределами документа.")
        if old_idx == new_index:
            return new_index
        page = self._pages.pop(old_idx)
        self._pages.insert(new_index, page)
        self.revision += 1
        return new_index

    def reorder_pages(self, page_ids: list[str] | tuple[str, ...]) -> None:
        ordered_ids = list(page_ids)
        if len(ordered_ids) != len(self._pages) or len(set(ordered_ids)) != len(self._pages):
            raise ValueError(
                "Новый порядок страниц должен содержать каждую текущую страницу ровно один раз."
            )
        by_id = {page.page_id: page for page in self._pages}
        try:
            reordered = [by_id[pid] for pid in ordered_ids]
        except KeyError as exc:
            raise ValueError("Новый порядок ссылается на неизвестную страницу.") from exc
        if [p.page_id for p in reordered] == [p.page_id for p in self._pages]:
            return
        self._pages = reordered
        self.revision += 1

    def delete_page(self, page_id: str) -> str:
        if len(self._pages) <= 1:
            raise ValueError("Нельзя удалить последнюю оставшуюся страницу документа.")
        idx = self._find_page_index(page_id)
        self._pages.pop(idx)
        # Keep the deleted page's source and OriginalGuard protection registered for Undo and safety.
        self.revision += 1
        next_idx = min(idx, len(self._pages) - 1)
        return self._pages[next_idx].page_id

    def inspect_pdf_source(
        self,
        path: str | Path,
        *,
        password: str | None = None,
        worker: PdfWorkerClient | None = None,
    ) -> tuple[PdfSource, tuple[PdfPageState, ...]]:
        target = Path(path)
        if not target.is_file():
            raise ValueError(f"Файл PDF не найден: «{target.name}».")
        resolved = target.resolve()
        fp = fingerprint_file(resolved)
        self._original_guard.record_fingerprint(fp)
        client = worker if worker is not None else get_default_pdf_worker()
        info: PdfDetailedInfo = client.inspect_pdf_detailed(
            resolved,
            password=password,
            session_id=self.session_generation,
            revision=self.revision,
        )
        source_id = _next_source_id()
        source = PdfSource(
            source_id=source_id,
            path=resolved,
            fingerprint=fp,
            page_count=info.page_count,
            capabilities=info.capabilities,
        )
        new_pages = tuple(
            PdfPageState(
                page_id=_next_page_id(),
                source_id=source_id,
                original_page_index=page_info.page_index,
                geometry=page_info,
                extra_turns=0,
                overlays=(),
                form_fields=build_page_form_fields(
                    source_id, page_info.page_index, info.form_fields
                ),
            )
            for page_info in info.pages
        )
        return source, new_pages

    def append_inspected_source(
        self,
        source: PdfSource,
        new_pages: tuple[PdfPageState, ...],
        *,
        password: str | None = None,
        insert_at: int | None = None,
    ) -> tuple[PdfPageState, ...]:
        if source.source_id in self._sources:
            raise ValueError(f"Источник PDF {source.source_id!r} уже зарегистрирован в сессии.")
        self._original_guard.record_fingerprint(source.fingerprint)
        self._sources[source.source_id] = source
        if password is not None:
            self._credentials[source.source_id] = password
        pos = (
            len(self._pages) if insert_at is None else max(0, min(int(insert_at), len(self._pages)))
        )
        self._pages[pos:pos] = list(new_pages)
        self.revision += 1
        return new_pages

    def merge_pdf(
        self,
        path: str | Path,
        *,
        password: str | None = None,
        worker: PdfWorkerClient | None = None,
        insert_at: int | None = None,
    ) -> tuple[PdfSource, tuple[PdfPageState, ...]]:
        source, new_pages = self.inspect_pdf_source(path, password=password, worker=worker)
        self.append_inspected_source(source, new_pages, password=password, insert_at=insert_at)
        return source, new_pages

    def snapshot(self) -> PdfSessionSnapshot:
        return PdfSessionSnapshot(
            session_generation=self.session_generation,
            revision=self.revision,
            sources=tuple(self._sources.items()),
            pages=tuple(self._pages),
            credentials=tuple(self._credentials.items()),
        )

    def is_render_fresh(self, result: RenderResult) -> bool:
        if result.session_generation != self.session_generation:
            return False
        if result.revision != self.revision:
            return False
        try:
            page = self.get_page(result.page_id)
        except KeyError:
            return False
        return page.source_id == result.source_id and page.extra_turns == result.extra_turns

    def render_page(
        self,
        page_id: str,
        *,
        scale: float = 1.5,
        worker: PdfWorkerClient | None = None,
    ) -> RenderResult:
        page = self.get_page(page_id)
        source = self.get_source(page.source_id)
        self._original_guard.validate_source(source.path, expected=source.fingerprint)
        client = worker if worker is not None else get_default_pdf_worker()
        req_revision = self.revision
        image = client.render_editor_page(
            source.path,
            page.original_page_index,
            scale=scale,
            extra_turns=page.extra_turns,
            password=self._credentials.get(source.source_id),
            session_id=self.session_generation,
            revision=req_revision,
        )
        return RenderResult(
            session_generation=self.session_generation,
            source_id=source.source_id,
            page_id=page.page_id,
            revision=req_revision,
            scale=float(scale),
            extra_turns=page.extra_turns,
            image=image,
        )

    def submit_render_page(
        self,
        page_id: str,
        *,
        scale: float = 1.5,
        worker: PdfWorkerClient | None = None,
        on_done: Callable[[RenderResult], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_cancelled: Callable[[], None] | None = None,
    ) -> PdfRequestHandle:
        page = self.get_page(page_id)
        source = self.get_source(page.source_id)
        self._original_guard.validate_source(source.path, expected=source.fingerprint)
        client = worker if worker is not None else get_default_pdf_worker()
        req_revision = self.revision
        req_session_gen = self.session_generation
        req_extra_turns = page.extra_turns
        req_scale = float(scale)
        req_password = self._credentials.get(source.source_id)

        def _wrapped_done(image: RenderedImage) -> None:
            if on_done is not None:
                on_done(
                    RenderResult(
                        session_generation=req_session_gen,
                        source_id=source.source_id,
                        page_id=page.page_id,
                        revision=req_revision,
                        scale=req_scale,
                        extra_turns=req_extra_turns,
                        image=image,
                    )
                )

        return client.submit(
            RenderEditorPageRequest(
                str(source.path),
                page.original_page_index,
                scale=req_scale,
                extra_turns=req_extra_turns,
                password=req_password,
                session_id=req_session_gen,
                revision=req_revision,
            ),
            coalesce_key=("pdf_editor_page", req_session_gen, page.page_id),
            on_done=_wrapped_done,
            on_error=on_error,
            on_cancelled=on_cancelled,
        )

    def render_thumbnail_batch(
        self,
        start_page: int = 0,
        count: int = DEFAULT_THUMBNAIL_BATCH_SIZE,
        *,
        max_width: int = 180,
        max_height: int = 140,
        source_id: str | None = None,
        worker: PdfWorkerClient | None = None,
    ) -> ThumbnailBatchResult:
        if not self._sources:
            raise ValueError("В сессии отсутствуют загруженные PDF-источники.")
        source = (
            self.get_source(source_id)
            if source_id is not None
            else next(iter(self._sources.values()))
        )
        self._original_guard.validate_source(source.path, expected=source.fingerprint)
        client = worker if worker is not None else get_default_pdf_worker()
        return client.submit(
            ThumbnailBatchRequest(
                str(source.path),
                start_page=start_page,
                count=count,
                max_width=max_width,
                max_height=max_height,
                password=self._credentials.get(source.source_id),
                session_id=self.session_generation,
                revision=self.revision,
            )
        ).result()


def export_edited_pdf(
    session: PdfDocumentSession | PdfSessionSnapshot,
    target: str | Path,
    *,
    overwrite: bool = False,
    worker: PdfWorkerClient | None = None,
    original_guard: OriginalGuard | None = None,
    subset_fonts: bool = True,
    encryption_policy: ExportEncryptionSpec | None = None,
) -> Path:
    """Validate snapshot, sources, and overlays, then safely export edited vector PDF via T-19."""
    snap = session if isinstance(session, PdfSessionSnapshot) else session.snapshot()
    if not snap.sources or not snap.pages:
        raise ValueError("Нет открытого PDF для сохранения.")

    if original_guard is not None:
        guard = original_guard
    elif isinstance(session, PdfDocumentSession):
        guard = session._original_guard
    else:
        guard = get_default_original_guard()

    sources_by_id = dict(snap.sources)
    for _, src in snap.sources:
        guard.record_fingerprint(src.fingerprint)
        guard.validate_source(src.path, expected=src.fingerprint)

    active_sources_map: dict[str, PdfSource] = {}
    for page in snap.pages:
        if page.source_id not in sources_by_id:
            raise KeyError(f"Источник PDF {page.source_id!r} не найден в снимке сессии.")
        if page.source_id not in active_sources_map:
            src = sources_by_id[page.source_id]
            if src.capabilities.blocking_reason is not None:
                raise ValueError(src.capabilities.blocking_reason)
            active_sources_map[page.source_id] = src

    cred_map = dict(snap.credentials)
    export_sources = tuple(
        ExportSourceSpec(
            source_id=src_id,
            path=str(src.path),
            password=cred_map.get(src_id),
        )
        for src_id, src in active_sources_map.items()
    )
    first_active = next(iter(active_sources_map.values()))

    page_plan: list[ExportPagePlanItem] = []
    overlay_instructions: list[PdfOverlayInstruction] = []
    form_updates: list[FormFieldUpdateInstruction] = []
    for out_idx, page in enumerate(snap.pages):
        page_plan.append(
            ExportPagePlanItem(
                source_id=page.source_id,
                original_page_index=page.original_page_index,
                extra_turns=page.extra_turns % 4,
            )
        )
        for field_state in page.form_fields:
            if not field_state.editable or not field_state.is_modified:
                continue
            form_updates.append(
                FormFieldUpdateInstruction(
                    page_index=out_idx,
                    widget_xref=field_state.widget_xref,
                    widget_index=field_state.widget_index,
                    field_name=field_state.field_name,
                    field_kind=field_state.field_kind,
                    value=field_state.value,
                    on_state=field_state.on_state,
                    off_state=field_state.off_state,
                )
            )
        for ov in ordered_page_overlays(page.overlays):
            validate_overlay_for_page(ov, page)
            if isinstance(ov, PdfImageOverlay):
                overlay_instructions.append(
                    ImageOverlayInstruction(
                        page_index=out_idx,
                        x_pt=ov.x_pt,
                        y_pt=ov.y_pt,
                        width_pt=ov.width_pt,
                        height_pt=ov.height_pt,
                        png_bytes=ov.png_bytes,
                        rotation_deg=ov.rotation_deg,
                        opacity=ov.opacity,
                    )
                )
                continue
            r, g, b = parse_hex_color(ov.color_hex)
            color_rgb = (r / 255.0, g / 255.0, b / 255.0)
            if isinstance(ov, PdfWhiteoutOverlay):
                overlay_instructions.append(
                    WhiteoutOverlayInstruction(
                        page_index=out_idx,
                        x_pt=ov.x_pt,
                        y_pt=ov.y_pt,
                        width_pt=ov.width_pt,
                        height_pt=ov.height_pt,
                        color_rgb=color_rgb,
                    )
                )
            elif isinstance(ov, PdfTextOverlay):
                overlay_instructions.append(
                    TextOverlayInstruction(
                        page_index=out_idx,
                        x_pt=ov.x_pt,
                        y_pt=ov.y_pt,
                        width_pt=ov.width_pt,
                        height_pt=ov.height_pt,
                        text=ov.text,
                        font_family=ov.font_family,
                        font_size_pt=ov.font_size_pt,
                        color_rgb=color_rgb,
                        align=_ALIGN_TO_PYMUPDF[ov.align],
                        rotation_deg=ov.rotation_deg,
                        opacity=ov.opacity,
                    )
                )
            elif isinstance(ov, PdfStampOverlay):
                overlay_instructions.append(
                    StampOverlayInstruction(
                        page_index=out_idx,
                        x_pt=ov.x_pt,
                        y_pt=ov.y_pt,
                        width_pt=ov.width_pt,
                        height_pt=ov.height_pt,
                        label=ov.label,
                        font_family=ov.font_family,
                        size_pt=ov.size_pt,
                        color_rgb=color_rgb,
                        rotation_deg=ov.rotation_deg,
                        opacity=ov.opacity,
                    )
                )
            elif isinstance(ov, PdfInkOverlay):
                overlay_instructions.append(
                    InkOverlayInstruction(
                        page_index=out_idx,
                        strokes_pt=ov.strokes_pt,
                        stroke_width_pt=ov.stroke_width_pt,
                        color_rgb=color_rgb,
                        opacity=ov.opacity,
                    )
                )
            else:
                raise ValueError("Неизвестный тип элемента редактирования PDF.")

    client = worker if worker is not None else get_default_pdf_worker()

    def writer_fn(staging_path: Path) -> None:
        info = client.export_edited_pdf(
            ExportEditedPdfRequest(
                source_path=str(first_active.path),
                output_path=str(staging_path),
                source_password=cred_map.get(first_active.source_id),
                sources=export_sources,
                page_plan=tuple(page_plan),
                overlays=tuple(overlay_instructions),
                form_updates=tuple(form_updates),
                encryption=(
                    encryption_policy if encryption_policy is not None else ExportEncryptionSpec()
                ),
                subset_fonts=bool(subset_fonts),
                session_id=snap.session_generation,
                revision=snap.revision,
            )
        )
        if info.page_count != len(snap.pages):
            raise ValueError("Сохраняемый PDF не прошёл проверку количества страниц.")

    def validate_sources_before_publication(_staging_path: Path) -> None:
        # The worker has validated the staged PDF, but source files may have
        # changed while it was rendering/writing. Use the captured fingerprints.
        for _, src in snap.sources:
            guard.validate_source(src.path, expected=src.fingerprint)

    return atomic_write_file(
        target,
        writer_fn,
        overwrite=overwrite,
        validator_fn=validate_sources_before_publication,
        original_guard=guard,
    )
