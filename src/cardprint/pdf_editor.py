"""Pure-Python PDF Editor session engine and coordinate adapters (no Qt or PyMuPDF imports)."""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path
from typing import Callable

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
    PdfDetailedInfo,
    PdfDocumentCapabilities,
    PdfPageGeometryInfo,
    PdfRequestHandle,
    PdfWorkerClient,
    RenderedImage,
    RenderEditorPageRequest,
    TextOverlayInstruction,
    ThumbnailBatchRequest,
    ThumbnailBatchResult,
    get_default_pdf_worker,
)

Rect4 = tuple[float, float, float, float]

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
    """Immutable page state carrying stable ID, rotation offset, and unrotated overlays."""

    page_id: str
    source_id: str
    original_page_index: int
    geometry: PdfPageGeometryInfo
    extra_turns: int = 0
    overlays: tuple[PdfTextOverlay, ...] = ()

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
class PdfSessionSnapshot:
    """Immutable revision snapshot of a ``PdfDocumentSession`` for background export/save."""

    session_generation: int
    revision: int
    sources: tuple[tuple[str, PdfSource], ...]
    pages: tuple[PdfPageState, ...]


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


def check_text_overlay_fit(overlay: PdfTextOverlay) -> str | None:
    """Estimate whether ``overlay`` text fits inside its box; return a Russian error or None."""
    try:
        validate_text_glyphs(overlay.text, overlay.font_family)
    except ValueError as exc:
        return str(exc)

    box_w = overlay.height_pt if overlay.rotation_deg in (90, 270) else overlay.width_pt
    box_h = overlay.width_pt if overlay.rotation_deg in (90, 270) else overlay.height_pt
    font = load_pil_font(overlay.font_family, overlay.font_size_pt, 72.0)

    normalized = overlay.text.replace("\r\n", "\n").replace("\r", "\n")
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
                    "Текст слишком широк для выбранной рамки. "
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

    required_h = total_lines * overlay.font_size_pt * 1.2
    if required_h > box_h + 1.5:
        return (
            "Текст не помещается по высоте выбранной рамки. "
            "Увеличьте высоту рамки или уменьшите размер шрифта."
        )
    return None


def validate_overlay_for_page(overlay: PdfTextOverlay, page: PdfPageState) -> None:
    """Validate glyph support and unrotated page bounds without clipping or shrinking text."""
    validate_text_glyphs(overlay.text, overlay.font_family)
    adapter = page.adapter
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
            f"Текстовый блок «{overlay.id}» выходит за пределы страницы "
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
        original_guard: OriginalGuard | None = None,
    ):
        self.session_generation = int(session_generation)
        self.revision = 1
        self._sources: dict[str, PdfSource] = dict(sources)
        self._pages: list[PdfPageState] = list(pages)
        self._original_guard = (
            original_guard if original_guard is not None else get_default_original_guard()
        )
        self._overlay_seq = 0

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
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
            resolved, session_id=session_gen, revision=1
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
            )
            for page_info in info.pages
        ]
        return cls(
            session_generation=session_gen,
            sources={source_id: source},
            pages=pages,
            original_guard=guard,
        )

    @property
    def sources(self) -> tuple[PdfSource, ...]:
        return tuple(self._sources.values())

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
        for source in self._sources.values():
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

    def next_overlay_id(self) -> str:
        self._overlay_seq += 1
        return f"txt-{self._overlay_seq}"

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

    def add_text_overlay(self, page_id: str, overlay: PdfTextOverlay) -> PdfPageState:
        idx = self._find_page_index(page_id)
        page = self._pages[idx]
        if any(existing.id == overlay.id for existing in page.overlays):
            raise ValueError(f"Текстовый блок с идентификатором «{overlay.id}» уже существует.")
        validate_overlay_for_page(overlay, page)
        updated = replace(page, overlays=page.overlays + (overlay,))
        self._pages[idx] = updated
        self.revision += 1
        return updated

    def update_text_overlay(self, page_id: str, overlay: PdfTextOverlay) -> PdfPageState:
        idx = self._find_page_index(page_id)
        page = self._pages[idx]
        validate_overlay_for_page(overlay, page)
        found = False
        new_overlays: list[PdfTextOverlay] = []
        for existing in page.overlays:
            if existing.id == overlay.id:
                new_overlays.append(overlay)
                found = True
            else:
                new_overlays.append(existing)
        if not found:
            raise KeyError(f"Текстовый блок {overlay.id!r} не найден на странице {page_id!r}.")
        updated = replace(page, overlays=tuple(new_overlays))
        self._pages[idx] = updated
        self.revision += 1
        return updated

    def remove_text_overlay(self, page_id: str, overlay_id: str) -> PdfPageState:
        idx = self._find_page_index(page_id)
        page = self._pages[idx]
        remaining = tuple(ov for ov in page.overlays if ov.id != overlay_id)
        if len(remaining) == len(page.overlays):
            raise KeyError(f"Текстовый блок {overlay_id!r} не найден на странице {page_id!r}.")
        updated = replace(page, overlays=remaining)
        self._pages[idx] = updated
        self.revision += 1
        return updated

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

    def snapshot(self) -> PdfSessionSnapshot:
        return PdfSessionSnapshot(
            session_generation=self.session_generation,
            revision=self.revision,
            sources=tuple(self._sources.items()),
            pages=tuple(self._pages),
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
) -> Path:
    """Validate snapshot, sources, and overlays, then safely export edited vector PDF via T-19."""
    snap = session if isinstance(session, PdfSessionSnapshot) else session.snapshot()
    if not snap.sources or not snap.pages:
        raise ValueError("Нет открытого PDF для сохранения.")
    if len(snap.sources) > 1:
        raise ValueError(
            "Объединение нескольких источников в одном экспорте выполняется на следующем этапе."
        )

    if original_guard is not None:
        guard = original_guard
    elif isinstance(session, PdfDocumentSession):
        guard = session._original_guard
    else:
        guard = get_default_original_guard()
    source = snap.sources[0][1]
    for _, src in snap.sources:
        guard.record_fingerprint(src.fingerprint)
        guard.validate_source(src.path, expected=src.fingerprint)
        if src.capabilities.blocking_reason is not None:
            raise ValueError(src.capabilities.blocking_reason)

    page_rotations: list[tuple[int, int]] = []
    overlay_instructions: list[TextOverlayInstruction] = []
    for page in snap.pages:
        if page.extra_turns % 4:
            page_rotations.append((page.original_page_index, page.extra_turns % 4))
        for ov in page.overlays:
            validate_overlay_for_page(ov, page)
            r, g, b = parse_hex_color(ov.color_hex)
            overlay_instructions.append(
                TextOverlayInstruction(
                    page_index=page.original_page_index,
                    x_pt=ov.x_pt,
                    y_pt=ov.y_pt,
                    width_pt=ov.width_pt,
                    height_pt=ov.height_pt,
                    text=ov.text,
                    font_family=ov.font_family,
                    font_size_pt=ov.font_size_pt,
                    color_rgb=(r / 255.0, g / 255.0, b / 255.0),
                    align=_ALIGN_TO_PYMUPDF[ov.align],
                    rotation_deg=ov.rotation_deg,
                    opacity=ov.opacity,
                )
            )

    client = worker if worker is not None else get_default_pdf_worker()

    def writer_fn(staging_path: Path) -> None:
        info = client.export_edited_pdf(
            ExportEditedPdfRequest(
                source_path=str(source.path),
                output_path=str(staging_path),
                page_rotations=tuple(page_rotations),
                text_overlays=tuple(overlay_instructions),
                subset_fonts=bool(subset_fonts),
                session_id=snap.session_generation,
                revision=snap.revision,
            )
        )
        if info.page_count != len(snap.pages):
            raise ValueError("Сохраняемый PDF не прошёл проверку количества страниц.")

    return atomic_write_file(
        target,
        writer_fn,
        overwrite=overwrite,
        original_guard=guard,
    )
