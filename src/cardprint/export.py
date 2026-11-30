"""Shared millimetre placements, safe atomic file writing, and original protection."""

import errno
import hashlib
import math
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .fonts import layout_text_annotation, load_pil_font, register_reportlab_font
from .geometry import (
    A4_HEIGHT_MM,
    A4_WIDTH_MM,
    MM_TO_PT,
    Placement,
    TextAnnotation,
    TextLayout,
    crop_marks,
    parse_hex_color,
)
from .pdf_worker import PdfWorkerClient, get_default_pdf_worker

PRINT_HINT = "Для сохранения размера печатайте в масштабе 100% / Фактический размер"

_DEST_LOCKS_GUARD = threading.Lock()
_DEST_LOCKS: dict[str, threading.Lock] = {}


class OriginalOverwriteError(PermissionError):
    """Raised when an export or save attempts to overwrite a protected original/source."""


class SourceChangedError(ValueError):
    """Raised when a referenced source file changed or vanished after import."""


@dataclass(frozen=True)
class SourceFingerprint:
    path: Path
    size: int
    mtime_ns: int
    sha256: str
    device: int | None = None
    inode: int | None = None

    def matches_current(self, path: str | Path | None = None) -> bool:
        target = Path(path) if path is not None else self.path
        try:
            resolved = target.resolve()
            st = resolved.stat()
        except OSError:
            return False
        if st.st_size != self.size:
            return False
        try:
            digest = _sha256_file(resolved)
        except OSError:
            return False
        return digest == self.sha256


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def fingerprint_file(path: str | Path) -> SourceFingerprint:
    try:
        resolved = Path(path).resolve()
        st = resolved.stat()
        digest = _sha256_file(resolved)
    except OSError as exc:
        raise ValueError(f"Не удалось прочитать исходный файл «{Path(path).name}».") from exc
    return SourceFingerprint(
        path=resolved,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        sha256=digest,
        device=st.st_dev if st.st_ino else None,
        inode=st.st_ino if st.st_ino else None,
    )


class OriginalGuard:
    """Thread-safe append-only registry protecting imported/opened originals and sources."""

    def __init__(self):
        self._lock = threading.RLock()
        self._paths: set[Path] = set()
        self._raw_paths: set[Path] = set()
        self._norm_paths: set[str] = set()
        self._file_ids: set[tuple[int, int]] = set()
        self._fingerprints: dict[Path, SourceFingerprint] = {}
        self._projects: OriginalGuard | None = None

    def register_project(self, path: str | Path) -> None:
        """Protect project outputs without granting permission to overwrite sources."""
        with self._lock:
            if self._projects is None:
                self._projects = OriginalGuard()
            self._projects.register(path)

    def project_write_guard(self) -> "OriginalGuard":
        return _ProjectWriteGuard(self)

    def register(self, path: str | Path, *, fingerprint: SourceFingerprint | None = None) -> Path:
        raw = Path(os.path.abspath(path))
        resolved = Path(path).resolve()
        with self._lock:
            self._raw_paths.add(raw)
            self._paths.add(resolved)
            self._norm_paths.add(os.path.normcase(str(raw)))
            self._norm_paths.add(os.path.normcase(str(resolved)))
            for candidate in (raw, resolved):
                try:
                    st = candidate.stat()
                except OSError:
                    continue
                if st.st_ino:
                    self._file_ids.add((st.st_dev, st.st_ino))
            if fingerprint is not None and resolved not in self._fingerprints:
                self._fingerprints[resolved] = fingerprint
        return resolved

    def register_many(self, paths: Iterable[str | Path]) -> None:
        for path in paths:
            self.register(path)

    def record_fingerprint(self, fingerprint: SourceFingerprint) -> None:
        resolved = self.register(fingerprint.path, fingerprint=fingerprint)
        with self._lock:
            self._fingerprints[resolved] = fingerprint

    def is_protected(self, target: str | Path, *, include_projects: bool = True) -> bool:
        raw = Path(os.path.abspath(target))
        resolved = Path(target).resolve()
        candidates = {raw, resolved}
        if raw.is_symlink():
            try:
                candidates.add(Path(os.readlink(raw)))
            except OSError:
                pass
        with self._lock:
            if (
                include_projects
                and self._projects is not None
                and self._projects.is_protected(target)
            ):
                return True
            for candidate in candidates:
                if candidate in self._raw_paths or candidate in self._paths:
                    return True
                if os.path.normcase(str(candidate)) in self._norm_paths:
                    return True
            for candidate in (raw, resolved):
                try:
                    st = candidate.stat()
                except OSError:
                    continue
                if st.st_ino and (st.st_dev, st.st_ino) in self._file_ids:
                    return True
                for known in self._paths | self._raw_paths:
                    try:
                        if known.exists() and os.path.samefile(candidate, known):
                            return True
                    except OSError:
                        continue
            return False

    def assert_not_protected(self, target: str | Path) -> None:
        if self.is_protected(target):
            raise OriginalOverwriteError(
                "Нельзя перезаписать загруженный оригинал. Выберите другое имя файла."
            )

    def validate_source(
        self, path: str | Path, *, expected: SourceFingerprint | None = None
    ) -> None:
        resolved = Path(path).resolve()
        with self._lock:
            fp = expected if expected is not None else self._fingerprints.get(resolved)
        if fp is None:
            return
        if not fp.matches_current(resolved):
            raise SourceChangedError(
                f"Исходный файл «{Path(path).name}» изменился или был перемещён. "
                "Перезагрузите файл перед продолжением."
            )

    def snapshot_paths(self) -> frozenset[Path]:
        with self._lock:
            return frozenset(self._paths)


class _ProjectWriteGuard(OriginalGuard):
    """Live view retaining source checks at staging and publication (no copied registry)."""

    def __init__(self, parent: OriginalGuard):
        self.parent = parent

    def is_protected(self, target, *, include_projects=True):
        return self.parent.is_protected(target, include_projects=False)


_DEFAULT_GUARD_LOCK = threading.Lock()
_DEFAULT_GUARD: OriginalGuard | None = None


def get_default_original_guard() -> OriginalGuard:
    """Return the process-wide append-only original-file guard."""
    global _DEFAULT_GUARD
    with _DEFAULT_GUARD_LOCK:
        if _DEFAULT_GUARD is None:
            _DEFAULT_GUARD = OriginalGuard()
        return _DEFAULT_GUARD


def reset_default_original_guard() -> None:
    """Reset the default guard (intended for test isolation)."""
    global _DEFAULT_GUARD
    with _DEFAULT_GUARD_LOCK:
        _DEFAULT_GUARD = OriginalGuard()


def _destination_lock(target: Path) -> threading.Lock:
    key = os.path.normcase(str(target.resolve()))
    with _DEST_LOCKS_GUARD:
        lock = _DEST_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DEST_LOCKS[key] = lock
        return lock


def atomic_write_file(
    target: str | Path,
    writer_fn: Callable[[Path], None],
    *,
    overwrite: bool = False,
    validator_fn: Callable[[Path], None] | None = None,
    original_guard: OriginalGuard | None = None,
) -> Path:
    """Stage beside destination, validate, re-check guards, and publish safely.

    Note: Atomic replacement (`os.replace`) and atomic exclusive creation (`os.link`)
    are used where supported. On filesystems without hard links (e.g. FAT/exFAT or
    certain network shares), publishing a new file falls back to exclusive `xb`
    creation plus copying, which prevents overwriting existing files but is not
    atomic while copying. An unexpected process crash can still leave a `.cardprint-*.tmp`
    staging file behind.
    """
    target = Path(target)
    guard = original_guard if original_guard is not None else get_default_original_guard()
    with _destination_lock(target):
        guard.assert_not_protected(target)
        if target.exists() and not overwrite:
            raise FileExistsError(
                "Файл уже существует. Выберите другое имя или подтвердите замену."
            )
        fd, staging_name = tempfile.mkstemp(prefix=".cardprint-", suffix=".tmp", dir=target.parent)
        os.close(fd)
        staging = Path(staging_name)
        try:
            writer_fn(staging)
            if validator_fn is not None:
                validator_fn(staging)
            guard.assert_not_protected(target)
            if overwrite:
                os.replace(staging, target)
            else:
                try:
                    os.link(staging, target)
                except OSError as exc:
                    if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}:
                        raise
                    # FAT/exFAT and some network drives cannot create hard links.
                    # Exclusive creation prevents replacement, though copying is non-atomic.
                    with target.open("xb") as destination:
                        try:
                            with staging.open("rb") as source:
                                shutil.copyfileobj(source, destination)
                        except BaseException:
                            destination.close()
                            target.unlink(missing_ok=True)
                            raise
        finally:
            staging.unlink(missing_ok=True)
        return target


@dataclass(frozen=True)
class Sheet:
    images: dict[str, Image.Image]
    placements: list[Placement]
    crop_marks: bool = False
    annotations: tuple[TextAnnotation, ...] = ()


@dataclass(frozen=True)
class ExportSnapshot:
    images: dict[str, Image.Image]
    placements: tuple[Placement, ...]
    revisions: tuple[tuple[str, int], ...] = ()
    source_fingerprints: tuple[SourceFingerprint, ...] = ()
    crop_marks: bool = False
    annotations: tuple[TextAnnotation, ...] = ()


def snapshot_sheet(
    sheet: Sheet,
    *,
    revisions: Iterable[tuple[str, int]] = (),
    source_fingerprints: Iterable[SourceFingerprint] = (),
) -> ExportSnapshot:
    """Capture an immutable sheet snapshot so subsequent UI edits cannot mutate an export."""
    return ExportSnapshot(
        images={side: img.copy() for side, img in sheet.images.items()},
        placements=tuple(sheet.placements),
        revisions=tuple(revisions),
        source_fingerprints=tuple(source_fingerprints),
        crop_marks=sheet.crop_marks,
        annotations=tuple(sheet.annotations),
    )


def _prepare_text_layouts(sheet: Sheet) -> tuple[TextLayout, ...]:
    return tuple(layout_text_annotation(ann, validate_bounds=True) for ann in sheet.annotations)


def _render_annotation_overlay(
    layout: TextLayout, dpi: float
) -> tuple[Image.Image, tuple[int, int]]:
    ann = layout.annotation
    scale = float(dpi) / 25.4
    pil_font = load_pil_font(ann.font_family, ann.font_size_pt, dpi)
    r, g, b = parse_hex_color(ann.color_hex)

    pad = 16
    ax_sheet = float(ann.x_mm) * scale
    ay_sheet = float(ann.y_mm) * scale
    lx0 = math.floor(layout.local_bounds_mm[0] * scale) - pad
    ly0 = math.floor(layout.local_bounds_mm[1] * scale) - pad
    lx1 = math.ceil(layout.local_bounds_mm[2] * scale) + pad
    ly1 = math.ceil(layout.local_bounds_mm[3] * scale) + pad

    local = Image.new("RGBA", (max(1, lx1 - lx0), max(1, ly1 - ly0)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(local)

    if ann.angle_deg == 0.0:
        sx0 = math.floor(ax_sheet) + lx0
        sy0 = math.floor(ay_sheet) + ly0
        origin_x = ax_sheet - sx0
        origin_y = ay_sheet - sy0
    else:
        origin_x = float(-lx0)
        origin_y = float(-ly0)

    for line in layout.lines:
        if line.text:
            draw.text(
                (origin_x + line.offset_x_mm * scale, origin_y + line.baseline_y_mm * scale),
                line.text,
                font=pil_font,
                fill=(r, g, b, 255),
                anchor="ls",
            )
    if ann.opacity < 1.0:
        alpha = local.getchannel("A").point(lambda v: round(v * float(ann.opacity)))
        local.putalpha(alpha)

    if ann.angle_deg == 0.0:
        return local, (sx0, sy0)

    dx0 = math.floor(layout.bounds_mm[0] * scale) - 4
    dy0 = math.floor(layout.bounds_mm[1] * scale) - 4
    dx1 = math.ceil(layout.bounds_mm[2] * scale) + 4
    dy1 = math.ceil(layout.bounds_mm[3] * scale) + 4
    theta = math.radians(float(ann.angle_deg))
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)
    coeffs = (
        cos_t,
        sin_t,
        origin_x + (dx0 - ax_sheet) * cos_t + (dy0 - ay_sheet) * sin_t,
        -sin_t,
        cos_t,
        origin_y - (dx0 - ax_sheet) * sin_t + (dy0 - ay_sheet) * cos_t,
    )
    overlay = local.transform(
        (max(1, dx1 - dx0), max(1, dy1 - dy0)),
        Image.Transform.AFFINE,
        coeffs,
        resample=Image.Resampling.BICUBIC,
    )
    return overlay, (dx0, dy0)


def render_text_annotation_rgba(
    layout: TextLayout, dpi: float = 150.0
) -> tuple[Image.Image, tuple[float, float, float, float]]:
    """Render one ``TextLayout`` to an RGBA bitmap with its A4 millimeter box ``(x, y, w, h)``."""
    scale = float(dpi) / 25.4
    overlay, (x0_px, y0_px) = _render_annotation_overlay(layout, dpi)
    return overlay, (
        x0_px / scale,
        y0_px / scale,
        overlay.width / scale,
        overlay.height / scale,
    )


def _draw_text_annotation_pil(target: Image.Image, layout: TextLayout, dpi: float) -> None:
    overlay, (sx0, sy0) = _render_annotation_overlay(layout, dpi)
    sheet_w, sheet_h = target.size
    dx0 = max(0, sx0)
    dy0 = max(0, sy0)
    dx1 = min(sheet_w, sx0 + overlay.width)
    dy1 = min(sheet_h, sy0 + overlay.height)
    if dx1 <= dx0 or dy1 <= dy0:
        return
    if (dx0, dy0, dx1, dy1) != (sx0, sy0, sx0 + overlay.width, sy0 + overlay.height):
        overlay = overlay.crop((dx0 - sx0, dy0 - sy0, dx1 - sx0, dy1 - sy0))
    tile = target.crop((dx0, dy0, dx1, dy1)).convert("RGBA")
    composed = Image.alpha_composite(tile, overlay).convert("RGB")
    target.paste(composed, (dx0, dy0))


def render_sheet(sheet: Sheet, dpi: float = 120) -> Image.Image:
    layouts = _prepare_text_layouts(sheet)
    scale = dpi / 25.4
    result = Image.new("RGB", (round(A4_WIDTH_MM * scale), round(A4_HEIGHT_MM * scale)), "white")
    if sheet.crop_marks:
        draw = ImageDraw.Draw(result)
        for mark in crop_marks(sheet.placements).segments:
            draw.line(
                [tuple(round(v * scale) for v in point) for point in (mark.start, mark.end)],
                fill=(0, 0, 0),
                width=max(1, round(mark.width_mm * scale)),
            )
    for item in sheet.placements:
        x, y = round(item.x_mm * scale), round(item.y_mm * scale)
        right, bottom = (
            round((item.x_mm + item.width_mm) * scale),
            round((item.y_mm + item.height_mm) * scale),
        )
        resized = sheet.images[item.side].resize((right - x, bottom - y), Image.Resampling.LANCZOS)
        result.paste(resized, (x, y))
    for layout in layouts:
        _draw_text_annotation_pil(result, layout, dpi)
    return result


def _draw_pdf_page(sheet: Sheet, pdf) -> None:
    layouts = _prepare_text_layouts(sheet)
    pdf.setFillColorRGB(1, 1, 1)
    pdf.rect(0, 0, A4_WIDTH_MM * MM_TO_PT, A4_HEIGHT_MM * MM_TO_PT, fill=1, stroke=0)
    if sheet.crop_marks:
        pdf.setStrokeColorRGB(0, 0, 0)
        pdf.setLineCap(0)
        for mark in crop_marks(sheet.placements).segments:
            pdf.setLineWidth(mark.width_mm * MM_TO_PT)
            pdf.line(
                mark.start[0] * MM_TO_PT,
                (A4_HEIGHT_MM - mark.start[1]) * MM_TO_PT,
                mark.end[0] * MM_TO_PT,
                (A4_HEIGHT_MM - mark.end[1]) * MM_TO_PT,
            )
    for item in sheet.placements:
        pdf.drawImage(
            ImageReader(sheet.images[item.side]),
            item.x_mm * MM_TO_PT,
            (A4_HEIGHT_MM - item.y_mm - item.height_mm) * MM_TO_PT,
            item.width_mm * MM_TO_PT,
            item.height_mm * MM_TO_PT,
        )
    for layout in layouts:
        ann = layout.annotation
        rl_font = register_reportlab_font(ann.font_family)
        r, g, b = parse_hex_color(ann.color_hex)
        pdf.saveState()
        pdf.setFillColorRGB(r / 255.0, g / 255.0, b / 255.0)
        pdf.setFillAlpha(float(ann.opacity))
        pdf.setFont(rl_font, float(ann.font_size_pt))
        pdf.translate(float(ann.x_mm) * MM_TO_PT, (A4_HEIGHT_MM - float(ann.y_mm)) * MM_TO_PT)
        if ann.angle_deg != 0.0:
            pdf.rotate(-float(ann.angle_deg))
        for line in layout.lines:
            if line.text:
                pdf.drawString(
                    line.offset_x_mm * MM_TO_PT,
                    -line.baseline_y_mm * MM_TO_PT,
                    line.text,
                )
        pdf.restoreState()
    pdf.showPage()


def _write_pdf_pages(sheets: tuple[Sheet, ...], path: Path) -> None:
    pdf = canvas.Canvas(
        str(path), pagesize=(A4_WIDTH_MM * MM_TO_PT, A4_HEIGHT_MM * MM_TO_PT), pageCompression=1
    )
    pdf.setTitle("Копии документов — A4")
    for sheet in sheets:
        _draw_pdf_page(sheet, pdf)
    pdf.save()


def _write_pdf(sheet: Sheet, path: Path):
    _write_pdf_pages((sheet,), path)


def _validate_staged_pdf(
    staging: Path, pdf_worker: PdfWorkerClient | None, expected_pages=1
) -> None:
    info = (pdf_worker or get_default_pdf_worker()).validate_pdf(
        staging, expected_pages=expected_pages
    )
    for w_pt, h_pt in info.page_sizes_pt:
        if abs(w_pt - A4_WIDTH_MM * MM_TO_PT) > 0.5 or abs(h_pt - A4_HEIGHT_MM * MM_TO_PT) > 0.5:
            raise ValueError("Сохраняемый PDF не прошёл проверку формата A4.")


def _validate_staged_png(staging: Path) -> None:
    expected_size = (round(A4_WIDTH_MM * 300 / 25.4), round(A4_HEIGHT_MM * 300 / 25.4))
    try:
        with Image.open(staging) as img:
            img.load()
            size = img.size
            dpi = img.info.get("dpi")
    except Exception as exc:
        raise ValueError("Сохраняемый PNG не прошёл проверку изображения.") from exc
    if size != expected_size:
        raise ValueError("Сохраняемый PNG не прошёл проверку размера A4 300 DPI.")
    if not dpi or len(dpi) != 2 or any(abs(float(val) - 300) > 1.0 for val in dpi):
        raise ValueError("Сохраняемый PNG не прошёл проверку метаданных 300 DPI.")


def export_sheet(
    sheet: Sheet,
    target: str | Path,
    kind: str,
    *,
    overwrite: bool = False,
    pdf_worker: PdfWorkerClient | None = None,
    original_guard: OriginalGuard | None = None,
    source_fingerprints: Iterable[SourceFingerprint] = (),
):
    """Validate sources, stage beside destination, validate output, and publish safely."""
    if kind not in ("pdf", "png"):
        raise ValueError("Неизвестный формат экспорта.")
    guard = original_guard if original_guard is not None else get_default_original_guard()
    fingerprints = tuple(dict.fromkeys(source_fingerprints))
    for fp in fingerprints:
        guard.validate_source(fp.path, expected=fp)

    def write(staging: Path) -> None:
        if kind == "pdf":
            _write_pdf(sheet, staging)
        else:
            render_sheet(sheet, dpi=300).save(staging, format="PNG", dpi=(300, 300))

    def validate(staging: Path) -> None:
        if kind == "pdf":
            _validate_staged_pdf(staging, pdf_worker)
        else:
            _validate_staged_png(staging)
        for fp in fingerprints:
            guard.validate_source(fp.path, expected=fp)

    return atomic_write_file(
        target,
        write,
        overwrite=overwrite,
        validator_fn=validate,
        original_guard=guard,
    )


def export_destinations(target: str | Path, kind: str, page_count: int) -> tuple[Path, ...]:
    target = Path(target).absolute()
    if kind not in ("png", "pdf") or not 1 <= page_count <= 64:
        raise ValueError("Некорректный формат или количество листов экспорта.")
    if kind == "pdf" or page_count == 1:
        return (target,)
    return tuple(
        target.with_name(f"{target.stem}_{index:03d}.png") for index in range(1, page_count + 1)
    )


def check_destinations(destinations, guard: OriginalGuard, overwrite_paths=()) -> None:
    allowed = {Path(path).absolute() for path in overwrite_paths}
    seen = set()
    file_ids = set()
    for target in destinations:
        target = Path(target).absolute()
        guard.assert_not_protected(target)
        key = os.path.normcase(str(target.resolve()))
        if key in seen:
            raise ValueError("Имена выходных файлов ссылаются на один и тот же файл.")
        seen.add(key)
        if target.exists():
            stat = target.stat()
            identity = (stat.st_dev, stat.st_ino)
            if stat.st_ino and identity in file_ids:
                raise ValueError("Выходные файлы связаны жёсткими ссылками. Выберите другие имена.")
            file_ids.add(identity)
            if target not in allowed:
                raise FileExistsError(
                    f"Файл «{target.name}» уже существует. Подтвердите замену всего набора."
                )


class PartialExportError(OSError):
    """Publication is per file: already published destinations are never rolled back."""

    def __init__(self, written_paths, failed_path, cause):
        self.written_paths = tuple(written_paths)
        self.failed_path = Path(failed_path)
        written = "\n".join(str(p) for p in self.written_paths) or "Ни одного файла."
        super().__init__(
            f"Не удалось сохранить «{self.failed_path}»: {cause}\n"
            f"Уже записаны файлы:\n{written}\n"
            "Сохранённые файлы оставлены на месте; весь набор не завершён."
        )


def snapshot_sheets(sheets: tuple[Sheet, ...]) -> tuple[Sheet, ...]:
    """Freeze all pages, copying shared card buffers once (including repeated grids)."""
    images = {}
    result = []
    for sheet in sheets:
        copied = {}
        for key, image in sheet.images.items():
            if id(image) not in images:
                images[id(image)] = image.copy()
            copied[key] = images[id(image)]
        result.append(
            Sheet(copied, list(sheet.placements), sheet.crop_marks, tuple(sheet.annotations))
        )
    return tuple(result)


def export_sheets(
    sheets: tuple[Sheet, ...],
    target: str | Path,
    kind: str,
    *,
    overwrite_paths=(),
    pdf_worker=None,
    original_guard=None,
    source_fingerprints=(),
) -> tuple[Path, ...]:
    """Preflight the complete destination set, stage/validate all, then publish each.

    The PNG set is NOT filesystem-wide atomic. On a partial publication failure,
    report the exact completed files and retain them (including replaced files).
    A new collision appearing after approval is never implicitly authorized.
    """
    sheets = tuple(sheets)
    destinations = export_destinations(target, kind, len(sheets))
    guard = original_guard if original_guard is not None else get_default_original_guard()
    allowed = frozenset(Path(p).absolute() for p in overwrite_paths)
    fingerprints = tuple(dict.fromkeys(source_fingerprints))

    def validate_sources():
        for fp in fingerprints:
            guard.validate_source(fp.path, expected=fp)

    check_destinations(destinations, guard, allowed)
    validate_sources()
    if kind == "pdf":

        def validate(staging):
            _validate_staged_pdf(staging, pdf_worker, len(sheets))
            validate_sources()

        atomic_write_file(
            destinations[0],
            lambda p: _write_pdf_pages(sheets, p),
            overwrite=destinations[0] in allowed,
            validator_fn=validate,
            original_guard=guard,
        )
        return destinations
    staging_paths = []
    try:
        for sheet, destination in zip(sheets, destinations, strict=True):
            fd, name = tempfile.mkstemp(
                prefix=".cardprint-set-", suffix=".tmp", dir=destination.parent
            )
            os.close(fd)
            staging = Path(name)
            staging_paths.append(staging)
            render_sheet(sheet, dpi=300).save(staging, format="PNG", dpi=(300, 300))
            _validate_staged_png(staging)
        validate_sources()
        check_destinations(destinations, guard, allowed)
        written = []
        for staging, destination in zip(staging_paths, destinations, strict=True):
            try:

                def validate_copy(path):
                    _validate_staged_png(path)
                    validate_sources()

                atomic_write_file(
                    destination,
                    lambda p: shutil.copyfile(staging, p),
                    overwrite=destination in allowed,
                    validator_fn=validate_copy,
                    original_guard=guard,
                )
            except Exception as exc:
                raise PartialExportError(written, destination, exc) from exc
            written.append(destination)
        return tuple(written)
    finally:
        for staging in staging_paths:
            staging.unlink(missing_ok=True)
