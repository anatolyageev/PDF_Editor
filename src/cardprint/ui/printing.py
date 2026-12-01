"""Physical-size printing; dialogs on the GUI thread, preparation/painting on tasks.

No QPixmap or widgets are used by the rendering helpers. All PDF operations stay
in the existing spawned worker. Temporary pages bound RAM to one print raster.
"""

from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageChops
from PySide6.QtCore import QRectF, QSizeF
from PySide6.QtGui import QImage, QPageLayout, QPageSize, QPainter
from PySide6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrinter, QPrinterInfo
from PySide6.QtWidgets import QDialog

from ..export import OriginalGuard, Sheet, SourceFingerprint, render_sheet
from ..geometry import A4_HEIGHT_MM, A4_WIDTH_MM, MM_TO_PT
from ..pdf_editor import PdfSessionSnapshot, export_edited_pdf
from ..pdf_worker import ExportEncryptionSpec, PdfWorkerClient

PRINT_DPI = 300
PAPER_TOLERANCE_MM = 0.5  # Qt/driver page sizes can be rounded to integral PDF points.


@dataclass(frozen=True)
class PrintSnapshot:
    sheets: tuple[Sheet, ...] = ()
    pdf: PdfSessionSnapshot | None = None
    fingerprints: tuple[SourceFingerprint, ...] = ()

    @property
    def sizes_mm(self) -> tuple[tuple[float, float], ...]:
        if self.pdf is not None:
            return tuple(
                (w / MM_TO_PT, h / MM_TO_PT)
                for w, h in (page.display_size_pt for page in self.pdf.pages)
            )
        return ((A4_WIDTH_MM, A4_HEIGHT_MM),) * len(self.sheets)

    def validate_sources(self, guard: OriginalGuard) -> None:
        fingerprints = (
            tuple(src.fingerprint for _, src in self.pdf.sources)
            if self.pdf is not None
            else self.fingerprints
        )
        for fingerprint in fingerprints:
            guard.validate_source(fingerprint.path, expected=fingerprint)


@dataclass(frozen=True)
class PrintPage:
    path: Path
    size_mm: tuple[float, float]
    content_mm: tuple[float, float, float, float] | None
    number: int


@dataclass
class PreparedPrint:
    directory: TemporaryDirectory
    pages: tuple[PrintPage, ...]

    def cleanup(self) -> None:
        self.directory.cleanup()


def content_bounds_mm(image: Image.Image, size_mm):
    """All nonwhite pixels, including pale edges; no threshold or content edits."""
    bounds = ImageChops.difference(image, Image.new("RGB", image.size, "white")).getbbox()
    if bounds is None:
        return None
    sx, sy = size_mm[0] / image.width, size_mm[1] / image.height
    return bounds[0] * sx, bounds[1] * sy, bounds[2] * sx, bounds[3] * sy


def prepare_print(snapshot, indices, *, worker: PdfWorkerClient, guard: OriginalGuard):
    """Stage every requested page and validate sources before any printer is started."""
    directory = TemporaryDirectory(prefix="cardprint-print-")
    try:
        snapshot.validate_sources(guard)
        sizes = snapshot.sizes_mm
        pdf_path = Path(directory.name) / "document.pdf"
        if snapshot.pdf is not None:
            selected = replace(snapshot.pdf, pages=tuple(snapshot.pdf.pages[i] for i in indices))
            sources = dict(selected.sources)
            if any(
                not sources[page.source_id].capabilities.can_print_high_resolution
                for page in selected.pages
            ):
                raise ValueError(
                    "Права PDF запрещают печать высокого качества. "
                    "Введите пароль владельца документа перед печатью."
                )
            export_edited_pdf(
                selected,
                pdf_path,
                worker=worker,
                original_guard=guard,
                encryption_policy=ExportEncryptionSpec(mode="decrypt"),
            )
        pages = []
        for output_index, index in enumerate(indices):
            if snapshot.pdf is not None:
                image = worker.render_editor_page(
                    pdf_path,
                    output_index,
                    scale=PRINT_DPI / 72,
                ).to_pil()
            else:
                image = render_sheet(snapshot.sheets[index], dpi=PRINT_DPI)
            path = Path(directory.name) / f"page-{output_index}.png"
            bounds = content_bounds_mm(image, sizes[index])
            image.save(path, format="PNG")
            image.close()
            pages.append(PrintPage(path, sizes[index], bounds, index + 1))
        if pdf_path.exists():
            pdf_path.unlink()
        snapshot.validate_sources(guard)
        return PreparedPrint(directory, tuple(pages))
    except BaseException:
        directory.cleanup()
        raise


def page_size(size_mm):
    w, h = size_mm
    return QPageSize(
        QSizeF(min(w, h), max(w, h)),
        QPageSize.Unit.Millimeter,
        "",
        QPageSize.SizeMatchPolicy.ExactMatch,
    ), (QPageLayout.Orientation.Landscape if w > h else QPageLayout.Orientation.Portrait)


def set_paper(printer, size_mm):
    size, orientation = page_size(size_mm)
    if not printer.setPageSize(size) or not printer.setPageOrientation(orientation):
        raise ValueError("Принтер не принял размер или ориентацию страницы. Печать отменена.")


def choose_printer(parent, sizes_mm):
    """Return an accepted native device only; file export uses the shared save guard."""
    if not QPrinterInfo.availablePrinters():
        raise ValueError("Принтеры не найдены. Установите принтер в настройках системы.")
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setResolution(PRINT_DPI)
    printer.setDocName("CardPrint · 100%")
    set_paper(printer, sizes_mm[0])
    dialog = QPrintDialog(printer, parent)
    dialog.setWindowTitle("Печать · 100% · без подгонки (масштаб драйвера: 100%)")
    dialog.setMinMax(1, len(sizes_mm))
    dialog.setOption(QAbstractPrintDialog.PrintDialogOption.PrintToFile, False)
    dialog.setOption(QAbstractPrintDialog.PrintDialogOption.PrintSelection, False)
    dialog.setOption(QAbstractPrintDialog.PrintDialogOption.PrintCurrentPage, False)
    dialog.setOption(QAbstractPrintDialog.PrintDialogOption.PrintPageRange, True)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        validate_native_output(printer)
        return printer
    finally:
        dialog.deleteLater()


def validate_native_output(printer):
    if printer.outputFormat() != QPrinter.OutputFormat.NativeFormat or printer.outputFileName():
        raise ValueError("Для записи файла используйте «Сохранить PDF»: печать в файл отключена.")
    if not printer.isValid():
        raise ValueError("Выбранный принтер недоступен.")


def selected_indices(printer, count):
    if printer.printRange() == QPrinter.PrintRange.AllPages:
        indices = tuple(range(count))
    elif printer.printRange() == QPrinter.PrintRange.PageRange:
        ranges = printer.pageRanges()
        indices = tuple(i for i in range(count) if ranges.contains(i + 1))
        if not indices or ranges.lastPage() > count:
            raise ValueError("Диапазон печати выходит за границы документа.")
    else:
        raise ValueError("Выберите все страницы или диапазон страниц для печати.")
    if printer.pageOrder() == QPrinter.PageOrder.LastPageFirst:
        indices = tuple(reversed(indices))
    return indices


def validate_print_bounds(page: PrintPage, paper_mm, printable_mm):
    if any(abs(a - b) > PAPER_TOLERANCE_MM for a, b in zip(page.size_mm, paper_mm)):
        w, h = page.size_mm
        raise ValueError(
            f"Страница {page.number}: нужен лист {w:.2f} × {h:.2f} мм. "
            "Выбран другой размер или ориентация бумаги; подгонка отключена."
        )
    if page.content_mm is not None:
        x0, y0, x1, y1 = page.content_mm
        px0, py0, px1, py1 = printable_mm
        # No tolerance here: even pale raster content outside hardware margins clips.
        if x0 < px0 or y0 < py0 or x1 > px1 or y1 > py1:
            raise ValueError(
                f"Страница {page.number}: содержимое выходит за печатную область принтера. "
                "Увеличьте поля документа или выберите подходящий принтер. "
                "Автоматическое уменьшение отключено."
            )


def preflight_print(printer, pages, *, info=None):
    """Resolve every layout before QPainter.begin (which submits the job)."""
    if not pages:
        raise ValueError("Нет страниц для печати.")
    if info is None:
        info = QPrinterInfo(printer)
    if info.isNull() and printer.outputFormat() == QPrinter.OutputFormat.NativeFormat:
        raise ValueError("Выбранный принтер больше недоступен. Печать отменена.")
    layouts = []
    printer.setFullPage(False)
    initial = printer.paperRect(QPrinter.Unit.Millimeter)
    first_size = pages[0].size_mm
    # Respect the paper the user selected in the native dialog.
    if any(
        abs(a - b) > PAPER_TOLERANCE_MM
        for a, b in zip(first_size, (initial.width(), initial.height()))
    ):
        validate_print_bounds(pages[0], (initial.width(), initial.height()), (0, 0, 0, 0))
    previous_size = None
    for page in pages:
        size, _orientation = page_size(page.size_mm)
        if not info.isNull():
            supported = any(size.isEquivalent(candidate) for candidate in info.supportedPageSizes())
            if not supported and info.supportsCustomPageSizes():
                requested = size.size(QPageSize.Unit.Millimeter)
                minimum = info.minimumPhysicalPageSize().size(QPageSize.Unit.Millimeter)
                maximum = info.maximumPhysicalPageSize().size(QPageSize.Unit.Millimeter)
                supported = (
                    minimum.width() <= requested.width() <= maximum.width()
                    and minimum.height() <= requested.height() <= maximum.height()
                )
            if not supported:
                raise ValueError(f"Принтер не поддерживает формат страницы {page.number}.")
        if previous_size is not None and page.size_mm != previous_size:
            set_paper(printer, page.size_mm)
        printer.setFullPage(False)
        paper = printer.paperRect(QPrinter.Unit.Millimeter)
        area = printer.pageRect(QPrinter.Unit.Millimeter)
        validate_print_bounds(
            page,
            (paper.width(), paper.height()),
            (area.left(), area.top(), area.right(), area.bottom()),
        )
        layout = printer.pageLayout()
        layout.setMode(QPageLayout.Mode.FullPageMode)
        layouts.append(layout)
        previous_size = page.size_mm
    return tuple(layouts)


def page_device_rect(size_mm, dpi_x, dpi_y):
    return QRectF(0, 0, size_mm[0] * dpi_x / 25.4, size_mm[1] * dpi_y / 25.4)


def paint_print_job(printer, pages, layouts, *, painter_factory=QPainter):
    """Paint at 100%; exclusively owns the configured QPrinter on this task."""
    copies = printer.copyCount()
    schedule = tuple(range(len(pages)))
    if not printer.supportsMultipleCopies():
        schedule = (
            schedule * copies
            if printer.collateCopies()
            else tuple(i for i in schedule for _ in range(copies))
        )
        printer.setCopyCount(1)
    painter = painter_factory()
    try:
        for output_index, index in enumerate(schedule):
            page = pages[index]
            image = QImage(str(page.path))
            if image.isNull():
                raise ValueError(f"Не удалось прочитать подготовленную страницу {page.number}.")
            if not printer.setPageLayout(layouts[index]):
                raise ValueError("Принтер отклонил параметры страницы.")
            if output_index == 0:
                if not painter.begin(printer):
                    raise ValueError("Не удалось начать задание печати.")
            elif not printer.newPage():
                raise ValueError("Принтер не принял следующую страницу.")
            painter.drawImage(
                page_device_rect(page.size_mm, printer.logicalDpiX(), printer.logicalDpiY()), image
            )
            if printer.printerState() in (
                QPrinter.PrinterState.Error,
                QPrinter.PrinterState.Aborted,
            ):
                raise ValueError("Принтер сообщил об ошибке или отмене задания.")
        if not painter.end():
            raise ValueError("Не удалось завершить отправку задания печати.")
        if printer.printerState() in (QPrinter.PrinterState.Error, QPrinter.PrinterState.Aborted):
            raise ValueError("Принтер сообщил об ошибке или отмене задания.")
    except BaseException as exc:
        printer.abort()
        if painter.isActive():
            painter.end()
        raise RuntimeError(
            f"{exc} Если отправка уже началась, часть страниц могла быть напечатана."
        ) from exc
