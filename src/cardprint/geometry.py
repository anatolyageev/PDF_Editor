"""Image coordinates (pixels) and print geometry (millimetres) are separate types."""

from dataclasses import dataclass, replace
from math import ceil, floor, hypot, isfinite

Point = tuple[float, float]
Quad = tuple[Point, Point, Point, Point]  # TL, TR, BR, BL in rotated source pixels
A4_WIDTH_MM = 210.0
A4_HEIGHT_MM = 297.0
MM_TO_PT = 72 / 25.4
CROP_MARK_WIDTH_MM = 0.15
VALID_FONT_FAMILIES: tuple[str, ...] = ("sans", "sans-bold", "serif", "mono")
TEXT_ALIGNS: tuple[str, ...] = ("left", "center", "right")
FONT_SIZE_MIN_PT = 6.0
FONT_SIZE_MAX_PT = 96.0
OPACITY_MIN = 0.05
OPACITY_MAX = 1.0
ANGLE_MIN_DEG = -180.0
ANGLE_MAX_DEG = 180.0
TEXT_LINE_ADVANCE_FACTOR = 1.2


def parse_hex_color(color_hex: str) -> tuple[int, int, int]:
    """Validate and decode an ``#RRGGBB`` color string into 8-bit RGB channels."""
    if not isinstance(color_hex, str) or len(color_hex) != 7 or not color_hex.startswith("#"):
        raise ValueError("Цвет текста должен быть в формате #RRGGBB.")
    try:
        r = int(color_hex[1:3], 16)
        g = int(color_hex[3:5], 16)
        b = int(color_hex[5:7], 16)
    except ValueError as exc:
        raise ValueError("Цвет текста должен быть в формате #RRGGBB.") from exc
    return r, g, b


@dataclass(frozen=True)
class ViewTransform:
    """Uniform source → editor transform, including pan, with exact inverse."""

    scale: float
    offset_x: float = 0
    offset_y: float = 0

    def __post_init__(self):
        if not isfinite(self.scale) or self.scale <= 0:
            raise ValueError("Масштаб должен быть положительным.")

    def to_view(self, point: Point) -> Point:
        return (point[0] * self.scale + self.offset_x, point[1] * self.scale + self.offset_y)

    def to_source(self, point: Point) -> Point:
        return ((point[0] - self.offset_x) / self.scale, (point[1] - self.offset_y) / self.scale)


def validate_quad(points, width: int, height: int) -> Quad:
    if len(points) != 4:
        raise ValueError("Укажите четыре угла по часовой стрелке, начиная с верхнего левого.")
    p = tuple((float(x), float(y)) for x, y in points)
    if any(not isfinite(v) for point in p for v in point):
        raise ValueError("Координаты углов некорректны.")
    if any(x < 0 or y < 0 or x > width - 1 or y > height - 1 for x, y in p):
        raise ValueError("Углы должны находиться внутри изображения.")
    crosses = []
    for i in range(4):
        a, b, c = p[i], p[(i + 1) % 4], p[(i + 2) % 4]
        crosses.append((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]))
    if not (all(c > 0.01 for c in crosses) or all(c < -0.01 for c in crosses)):
        raise ValueError("Выделение должно быть выпуклым, без пересечений и совпавших углов.")
    if all(c < 0 for c in crosses):
        raise ValueError(
            "Расположите углы по часовой стрелке, начиная с верхнего левого; "
            "иначе изображение будет зеркальным."
        )
    if any(hypot(p[i][0] - p[(i + 1) % 4][0], p[i][1] - p[(i + 1) % 4][1]) < 3 for i in range(4)):
        raise ValueError("Выделение слишком маленькое: разнесите углы.")
    return p


def quad_size(points: Quad) -> tuple[int, int]:
    a, b, c, d = points
    width = max(hypot(b[0] - a[0], b[1] - a[1]), hypot(c[0] - d[0], c[1] - d[1]))
    height = max(hypot(d[0] - a[0], d[1] - a[1]), hypot(c[0] - b[0], c[1] - b[1]))
    return max(2, round(width) + 1), max(2, round(height) + 1)


@dataclass(frozen=True)
class CardSize:
    mode: str = "id1"  # id1, aspect, custom
    width_mm: float = 85.60
    height_mm: float = 53.98

    def resolve(self, pixels: tuple[int, int]) -> tuple[float, float]:
        if self.mode == "id1":
            return 85.60, 53.98
        if self.mode == "aspect":
            return self.width_mm, self.width_mm * pixels[1] / pixels[0]
        if self.mode != "custom":
            raise ValueError("Неизвестный режим размера карточки.")
        return self.width_mm, self.height_mm


@dataclass(frozen=True)
class Layout:
    template: str = "vertical"
    gap_mm: float = 15
    margin_mm: float = 10
    offset_x_mm: float = 0
    offset_y_mm: float = 0
    crop_marks: bool = False
    multi_page: bool = False
    columns: int = 2


@dataclass(frozen=True)
class Placement:
    side: str
    x_mm: float
    y_mm: float  # measured from top of the A4 sheet
    width_mm: float
    height_mm: float


@dataclass(frozen=True)
class CropMark:
    start: Point
    end: Point
    width_mm: float = CROP_MARK_WIDTH_MM


@dataclass(frozen=True)
class CropMarks:
    segments: tuple[CropMark, ...] = ()
    omitted: int = 0

    @property
    def warning(self) -> str:
        return (
            f"⚠ Пропущено меток реза: {self.omitted}. Недостаточно места до края листа "
            "или соседней карточки. Размеры карточек сохранены."
            if self.omitted
            else ""
        )


def crop_marks(placements: list[Placement]) -> CropMarks:
    """3 mm marks, 1 mm away from corners; omit unsafe strokes in their entirety."""
    segments = []
    omitted = 0
    for card in placements:
        left, top = card.x_mm, card.y_mm
        right, bottom = left + card.width_mm, top + card.height_mm
        for x, direction_x in ((left, -1), (right, 1)):
            for y, direction_y in ((top, -1), (bottom, 1)):
                candidates = (
                    CropMark((x + direction_x, y), (x + 4 * direction_x, y)),
                    CropMark((x, y + direction_y), (x, y + 4 * direction_y)),
                )
                for segment in candidates:
                    half = segment.width_mm / 2
                    x0 = min(segment.start[0], segment.end[0]) - half
                    x1 = max(segment.start[0], segment.end[0]) + half
                    y0 = min(segment.start[1], segment.end[1]) - half
                    y1 = max(segment.start[1], segment.end[1]) + half
                    unsafe = x0 < 0 or y0 < 0 or x1 > A4_WIDTH_MM or y1 > A4_HEIGHT_MM
                    unsafe = unsafe or any(
                        x0 <= p.x_mm + p.width_mm
                        and x1 >= p.x_mm
                        and y0 <= p.y_mm + p.height_mm
                        and y1 >= p.y_mm
                        for p in placements
                    )
                    if unsafe:
                        omitted += 1
                    elif segment not in segments:
                        segments.append(segment)
    return CropMarks(tuple(segments), omitted)


def position_group(
    sizes: dict[str, tuple[float, float]],
    layout: Layout,
    x: float,
    y: float,
    *,
    snap_mm: float = 0.8,
) -> Layout:
    """Clamp a gesture to arrange's margins, in the controls' 0.01 mm precision."""
    if not all(isfinite(value) for value in (x, y, snap_mm)) or snap_mm < 0:
        raise ValueError("Некорректное смещение группы карточек.")
    centred = arrange(sizes, replace(layout, offset_x_mm=0, offset_y_mm=0))
    left = min(p.x_mm for p in centred)
    top = min(p.y_mm for p in centred)
    right = max(p.x_mm + p.width_mm for p in centred)
    bottom = max(p.y_mm + p.height_mm for p in centred)

    def clamp(value, low, high):
        if abs(value) <= snap_mm:
            value = 0.0
        low, high = ceil((low - 1e-7) * 100) / 100, floor((high + 1e-7) * 100) / 100
        return max(low, min(high, round(value, 2)))

    result = replace(
        layout,
        offset_x_mm=clamp(x, layout.margin_mm - left, A4_WIDTH_MM - layout.margin_mm - right),
        offset_y_mm=clamp(y, layout.margin_mm - top, A4_HEIGHT_MM - layout.margin_mm - bottom),
    )
    arrange(sizes, result)
    return result


def arrange(sizes: dict[str, tuple[float, float]], layout: Layout) -> list[Placement]:
    if not sizes:
        raise ValueError("Назначьте хотя бы одну сторону документа.")
    values = [layout.gap_mm, layout.margin_mm, layout.offset_x_mm, layout.offset_y_mm]
    if any(not isfinite(v) for v in values) or layout.gap_mm < 0 or layout.margin_mm < 0:
        raise ValueError("Промежуток и отступ должны быть неотрицательными.")
    keys = [side for side in ("front", "back") if side in sizes]
    keys.extend(side for side in sizes if side not in ("front", "back"))
    if any(not isinstance(side, str) or not side or len(side) > 128 for side in keys):
        raise ValueError("Некорректный идентификатор карточки.")
    ordered = [(side, sizes[side]) for side in keys]
    if any(not isfinite(v) or v <= 0 for _, size in ordered for v in size):
        raise ValueError("Размеры карточек должны быть положительными.")
    if type(layout.columns) is not int or not 1 <= layout.columns <= 20:
        raise ValueError("Количество столбцов должно быть от 1 до 20.")
    if type(layout.multi_page) is not bool:
        raise ValueError("Некорректный многостраничный режим.")
    if layout.template == "grid":
        columns = min(layout.columns, len(ordered))
        rows = ceil(len(ordered) / columns)
        cell_w = max(w for _, (w, h) in ordered)
        cell_h = max(h for _, (w, h) in ordered)
        group_w = columns * cell_w + (columns - 1) * layout.gap_mm
        group_h = rows * cell_h + (rows - 1) * layout.gap_mm
        left = (A4_WIDTH_MM - group_w) / 2 + layout.offset_x_mm
        top = (A4_HEIGHT_MM - group_h) / 2 + layout.offset_y_mm
        result = [
            Placement(
                side,
                left + (i % columns) * (cell_w + layout.gap_mm) + (cell_w - w) / 2,
                top + (i // columns) * (cell_h + layout.gap_mm) + (cell_h - h) / 2,
                w,
                h,
            )
            for i, (side, (w, h)) in enumerate(ordered)
        ]
        validate_placements(result, layout.margin_mm)
        return result
    vertical = layout.template in ("vertical", "list")
    if layout.template not in ("vertical", "horizontal", "list"):
        raise ValueError("Неизвестный шаблон компоновки.")
    group_w = max(w for _, (w, h) in ordered) if vertical else sum(w for _, (w, h) in ordered)
    group_h = sum(h for _, (w, h) in ordered) if vertical else max(h for _, (w, h) in ordered)
    if vertical:
        group_h += layout.gap_mm * (len(ordered) - 1)
    else:
        group_w += layout.gap_mm * (len(ordered) - 1)
    left = (A4_WIDTH_MM - group_w) / 2 + layout.offset_x_mm
    top = (A4_HEIGHT_MM - group_h) / 2 + layout.offset_y_mm
    result = []
    cursor = 0.0
    for side, (w, h) in ordered:
        x = left + (group_w - w) / 2 if vertical else left + cursor
        y = top + cursor if vertical else top + (group_h - h) / 2
        margin = layout.margin_mm
        if (
            x < margin - 1e-7
            or y < margin - 1e-7
            or x + w > A4_WIDTH_MM - margin + 1e-7
            or y + h > A4_HEIGHT_MM - margin + 1e-7
        ):
            raise ValueError(
                "Карточки выходят за поля A4. Уменьшите размер, промежуток, смещение или отступ."
            )
        result.append(Placement(side, x, y, w, h))
        cursor += (h if vertical else w) + layout.gap_mm
    return result


MAX_SLOTS = 128
MAX_SHEETS = 64


def validate_placements(placements: list[Placement], margin_mm: float) -> None:
    for p in placements:
        if (
            p.x_mm < margin_mm - 1e-7
            or p.y_mm < margin_mm - 1e-7
            or p.x_mm + p.width_mm > A4_WIDTH_MM - margin_mm + 1e-7
            or p.y_mm + p.height_mm > A4_HEIGHT_MM - margin_mm + 1e-7
        ):
            raise ValueError(
                "Карточки выходят за поля A4. Измените размер, столбцы, промежуток или поля."
            )


def arrange_pages(
    sizes: dict[str, tuple[float, float]], layout: Layout
) -> tuple[list[Placement], ...]:
    """Greedy ordered page flow; never resize or rotate items to make them fit.

    Each page uses exactly arrange's geometry, including incomplete grid rows.
    Sheet IDs and annotations belong to the workspace, not this pure paginator.
    """
    if len(sizes) > MAX_SLOTS:
        raise ValueError(f"Допускается не более {MAX_SLOTS} карточек.")
    if not sizes:
        return ([],)
    if not layout.multi_page:
        return (arrange(sizes, layout),)
    ordered = [key for key in ("front", "back") if key in sizes]
    ordered.extend(key for key in sizes if key not in ("front", "back"))
    pages, current = [], {}
    for key in ordered:
        candidate = {**current, key: sizes[key]}
        try:
            arrange(candidate, layout)
        except ValueError:
            if not current:
                raise
            # An oversized item must fail instead of creating an empty page or looping.
            arrange({key: sizes[key]}, layout)
            pages.append(arrange(current, layout))
            current = {key: sizes[key]}
        else:
            current = candidate
    if current:
        pages.append(arrange(current, layout))
    if len(pages) > MAX_SHEETS:
        raise ValueError(f"Допускается не более {MAX_SHEETS} листов A4.")
    return tuple(pages)


@dataclass(frozen=True)
class SizePreset:
    id: str
    label: str
    width_mm: float
    height_mm: float
    orientation: str

    def __post_init__(self):
        if any(
            not isinstance(v, str) or not v.strip() or len(v) > 128 for v in (self.id, self.label)
        ):
            raise ValueError("Название размера должно содержать от 1 до 128 символов.")
        if any(
            type(v) not in (int, float) or not isfinite(v) or not 1 <= v <= 400
            for v in (self.width_mm, self.height_mm)
        ):
            raise ValueError("Размеры должны быть от 1 до 400 мм.")
        if self.orientation not in ("portrait", "landscape"):
            raise ValueError("Укажите книжную или альбомную ориентацию.")
        if (self.orientation == "portrait" and self.width_mm > self.height_mm) or (
            self.orientation == "landscape" and self.width_mm < self.height_mm
        ):
            raise ValueError("Ориентация не соответствует указанным ширине и высоте.")

    def card_size(self) -> CardSize:
        return CardSize("custom", self.width_mm, self.height_mm)


@dataclass(frozen=True)
class TextAnnotation:
    """Immutable A4 text block or watermark anchored on its first-line baseline in mm."""

    id: str
    text: str
    x_mm: float
    y_mm: float
    font_family: str = "sans"
    font_size_pt: float = 14.0
    color_hex: str = "#111827"
    angle_deg: float = 0.0
    opacity: float = 1.0
    align: str = "left"
    is_watermark: bool = False
    sheet_id: str = "a4-1"

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Идентификатор текстовой надписи не должен быть пустым.")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("Текст надписи не должен быть пустым.")
        numeric = (self.x_mm, self.y_mm, self.font_size_pt, self.angle_deg, self.opacity)
        if any(isinstance(v, bool) or not isfinite(float(v)) for v in numeric):
            raise ValueError("Числовые параметры текста должны быть конечными числами.")
        if self.font_family not in VALID_FONT_FAMILIES:
            raise ValueError(f"Неизвестное семейство шрифта: {self.font_family}.")
        if self.align not in TEXT_ALIGNS:
            raise ValueError(f"Неизвестное выравнивание текста: {self.align}.")
        if not (FONT_SIZE_MIN_PT <= float(self.font_size_pt) <= FONT_SIZE_MAX_PT):
            raise ValueError(
                f"Размер шрифта должен быть от {FONT_SIZE_MIN_PT:.0f} до {FONT_SIZE_MAX_PT:.0f} pt."
            )
        if not (ANGLE_MIN_DEG <= float(self.angle_deg) <= ANGLE_MAX_DEG):
            raise ValueError(
                f"Угол поворота текста должен быть от {ANGLE_MIN_DEG:.0f}° до {ANGLE_MAX_DEG:.0f}°."
            )
        if not (OPACITY_MIN <= float(self.opacity) <= OPACITY_MAX):
            raise ValueError(
                f"Непрозрачность текста должна быть от {OPACITY_MIN:.2f} до {OPACITY_MAX:.2f}."
            )
        parse_hex_color(self.color_hex)


@dataclass(frozen=True)
class TextLineLayout:
    """Single-line baseline offset and ink box relative to the annotation origin (mm)."""

    text: str
    offset_x_mm: float
    baseline_y_mm: float
    advance_mm: float
    ink_left_mm: float
    ink_top_mm: float
    ink_right_mm: float
    ink_bottom_mm: float


@dataclass(frozen=True)
class TextLayout:
    """Backend-neutral measured text layout and rotated A4 sheet ink bounds (mm)."""

    annotation: TextAnnotation
    lines: tuple[TextLineLayout, ...]
    line_advance_mm: float
    ascent_mm: float
    descent_mm: float
    local_bounds_mm: tuple[float, float, float, float]
    quad_mm: Quad
    bounds_mm: tuple[float, float, float, float]


def validate_text_bounds(layout: TextLayout) -> TextLayout:
    """Ensure rotated text ink bounds lie inside the A4 sheet without clipping."""
    min_x, min_y, max_x, max_y = layout.bounds_mm
    if any(not isfinite(v) for v in (min_x, min_y, max_x, max_y)):
        raise ValueError("Границы текстовой надписи некорректны.")
    if min_x < -1e-6 or min_y < -1e-6 or max_x > A4_WIDTH_MM + 1e-6 or max_y > A4_HEIGHT_MM + 1e-6:
        raise ValueError(
            "Текст выходит за пределы листа A4. Измените положение, размер или угол поворота."
        )
    return layout
