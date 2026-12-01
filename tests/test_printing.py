from pathlib import Path

import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageChops
from PySide6.QtCore import QMarginsF
from PySide6.QtGui import QPageLayout, QPageRanges
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo

from cardprint.export import OriginalGuard, Sheet, SourceChangedError, render_sheet
from cardprint.geometry import MM_TO_PT, Placement, TextAnnotation
from cardprint.pdf_editor import PdfDocumentSession, PdfTextOverlay, export_edited_pdf
from cardprint.pdf_worker import ExportEncryptionSpec, PdfWorkerClient
from cardprint.ui.printing import (
    PrintPage,
    PrintSnapshot,
    content_bounds_mm,
    page_device_rect,
    paint_print_job,
    preflight_print,
    prepare_print,
    selected_indices,
    set_paper,
    validate_native_output,
    validate_print_bounds,
)


def test_print_units_and_nonwhite_content_without_threshold():
    rect = page_device_rect((25.4, 50.8), 600, 300)
    assert (rect.x(), rect.y(), rect.width(), rect.height()) == (0, 0, 600, 600)
    image = Image.new("RGB", (100, 200), "white")
    assert content_bounds_mm(image, (50, 100)) is None
    image.putpixel((10, 20), (255, 255, 254))
    assert content_bounds_mm(image, (50, 100)) == (5, 10, 5.5, 10.5)


@pytest.mark.parametrize(
    "content",
    [
        (4.99, 10, 30, 40),
        (10, 4.99, 30, 40),
        (10, 10, 205.01, 40),
        (10, 10, 30, 292.01),
    ],
)
def test_print_clipping_rejected_for_each_edge(content):
    page = PrintPage(Path("unused"), (210, 297), content, 2)
    with pytest.raises(ValueError, match="Страница 2.*печатную область"):
        validate_print_bounds(page, (210, 297), (5, 5, 205, 292))
    with pytest.raises(ValueError, match="другой размер"):
        validate_print_bounds(page, (297, 210), (0, 0, 297, 210))


def pdf_printer(tmp_path):
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(tmp_path / "printed.pdf"))
    printer.setResolution(300)
    set_paper(printer, (100, 150))
    printer.setPageMargins(QMarginsF(5, 5, 5, 5), QPageLayout.Unit.Millimeter)
    return printer


def test_print_ranges_reverse_and_file_output_guard(qapp, tmp_path):
    printer = pdf_printer(tmp_path)
    assert selected_indices(printer, 5) == (0, 1, 2, 3, 4)
    ranges = QPageRanges()
    ranges.addRange(2, 3)
    ranges.addPage(5)
    printer.setPageRanges(ranges)
    printer.setPrintRange(QPrinter.PrintRange.PageRange)
    printer.setPageOrder(QPrinter.PageOrder.LastPageFirst)
    assert selected_indices(printer, 5) == (4, 2, 1)
    with pytest.raises(ValueError, match="границы"):
        selected_indices(printer, 4)
    with pytest.raises(ValueError, match="печать в файл отключена"):
        validate_native_output(printer)


def test_print_preflight_real_qt_margins_and_unsupported_paper(qapp, tmp_path):
    printer = pdf_printer(tmp_path)
    page = PrintPage(Path("unused"), (100, 150), (6, 6, 94, 144), 1)
    # FullPage must not erase the device/user margin check.
    printer.setFullPage(True)
    layouts = preflight_print(printer, (page,), info=QPrinterInfo())
    assert layouts[0].mode() == QPageLayout.Mode.FullPageMode
    with pytest.raises(ValueError, match="печатную область"):
        preflight_print(printer, (PrintPage(page.path, page.size_mm, (0, 0, 90, 140), 1),))
    assert not (tmp_path / "printed.pdf").exists()

    class Unsupported:
        def isNull(self):
            return False

        def supportedPageSizes(self):
            return []

        def supportsCustomPageSizes(self):
            return False

    with pytest.raises(ValueError, match="не поддерживает"):
        preflight_print(printer, (page,), info=Unsupported())
    assert not (tmp_path / "printed.pdf").exists()


@pytest.mark.parametrize("collate", [True, False])
def test_qt_print_rendering_physical_dimensions_mixed_pages_and_copies(qapp, tmp_path, collate):
    printer = pdf_printer(tmp_path)
    assert not printer.supportsMultipleCopies()
    printer.setCopyCount(2)
    printer.setCollateCopies(collate)
    sizes = ((100, 150), (150, 100), (90, 130))
    pages = []
    for i, size in enumerate(sizes):
        path = tmp_path / f"{i}.png"
        image = Image.new("RGB", (200, 300), "white")
        image.paste((50, 100, 150), (20, 30, 180, 270))
        image.save(path)
        pages.append(PrintPage(path, size, content_bounds_mm(image, size), i + 1))
    layouts = preflight_print(printer, pages, info=QPrinterInfo())
    paint_print_job(printer, pages, layouts)
    order = (0, 1, 2, 0, 1, 2) if collate else (0, 0, 1, 1, 2, 2)
    with pymupdf.open(printer.outputFileName()) as pdf:
        assert len(pdf) == len(order)
        for page, index in zip(pdf, order):
            w, h = sizes[index]
            assert page.rect.width / MM_TO_PT == pytest.approx(w, abs=0.2)
            assert page.rect.height / MM_TO_PT == pytest.approx(h, abs=0.2)
            # Raster placement uses actual millimetres, not the device printable rectangle.
            rect = page.get_image_rects(page.get_images()[0][0])[0]
            assert tuple(rect) == pytest.approx((0, 0, w * MM_TO_PT, h * MM_TO_PT), abs=0.02)


def test_prepare_a4_matches_shared_renderer_and_cleans_temp(tmp_path):
    sheet = Sheet(
        {"front": Image.new("RGB", (80, 50), "#123456")},
        [Placement("front", 50, 50, 85.6, 53.98)],
        crop_marks=True,
        annotations=(TextAnnotation(id="label", x_mm=20, y_mm=160, text="Печать"),),
    )
    job = prepare_print(
        PrintSnapshot(sheets=(sheet, sheet)), (1, 0), worker=None, guard=OriginalGuard()
    )
    directory = Path(job.directory.name)
    try:
        assert [p.number for p in job.pages] == [2, 1]
        expected = render_sheet(sheet, dpi=300)
        with Image.open(job.pages[0].path) as actual:
            assert ImageChops.difference(actual, expected).getbbox() is None
        assert job.pages[0].size_mm == (210, 297)
        assert job.pages[0].content_mm[0] < 50  # text and crop marks are included
    finally:
        job.cleanup()
    assert not directory.exists()


def test_prepare_rotated_cropped_pdf_with_edits_uses_worker_and_source_guard(tmp_path):
    path = tmp_path / "source.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=500)
        page.set_cropbox(pymupdf.Rect(20, 30, 320, 430))
        page.set_rotation(90)
        pdf.save(path)
    original = path.read_bytes()
    worker = PdfWorkerClient()
    guard = OriginalGuard()
    try:
        session = PdfDocumentSession.open(path, worker=worker, original_guard=guard)
        session.add_text_overlay(
            session.pages[0].page_id,
            PdfTextOverlay(
                id="text",
                x_pt=40,
                y_pt=50,
                width_pt=180,
                height_pt=45,
                text="Тест печати",
            ),
        )
        snapshot = PrintSnapshot(pdf=session.snapshot())
        assert snapshot.sizes_mm[0] == pytest.approx((400 / MM_TO_PT, 300 / MM_TO_PT))
        job = prepare_print(snapshot, (0,), worker=worker, guard=guard)
        try:
            page = job.pages[0]
            assert page.size_mm == snapshot.sizes_mm[0]
            assert page.content_mm is not None
            with Image.open(page.path) as image:
                assert image.width > image.height
                assert np.asarray(image).min() < 100  # editor text is present
            assert not (Path(job.directory.name) / "document.pdf").exists()
        finally:
            job.cleanup()
        assert path.read_bytes() == original
        path.write_bytes(b"changed source")
        with pytest.raises(SourceChangedError):
            prepare_print(snapshot, (0,), worker=worker, guard=guard)
    finally:
        worker.shutdown()


def test_print_dialog_cancel_disables_file_and_selection_options(qapp, monkeypatch):
    from PySide6.QtPrintSupport import QAbstractPrintDialog
    from PySide6.QtWidgets import QDialog

    import cardprint.ui.printing as printing

    options = {}
    deleted = []

    class CancelDialog:
        def __init__(self, printer, parent):
            pass

        def setWindowTitle(self, title):
            assert "100%" in title

        def setMinMax(self, low, high):
            assert (low, high) == (1, 2)

        def setOption(self, option, enabled):
            options[option] = enabled

        def exec(self):
            return QDialog.DialogCode.Rejected

        def deleteLater(self):
            deleted.append(True)

    monkeypatch.setattr(printing.QPrinterInfo, "availablePrinters", lambda: [object()])
    monkeypatch.setattr(printing, "QPrintDialog", CancelDialog)
    assert printing.choose_printer(None, ((210, 297), (210, 297))) is None
    assert deleted
    assert not options[QAbstractPrintDialog.PrintDialogOption.PrintToFile]
    assert not options[QAbstractPrintDialog.PrintDialogOption.PrintSelection]
    assert options[QAbstractPrintDialog.PrintDialogOption.PrintPageRange]
    monkeypatch.setattr(printing.QPrinterInfo, "availablePrinters", lambda: [])
    with pytest.raises(ValueError, match="не найдены"):
        printing.choose_printer(None, ((210, 297),))


def test_print_custom_size_is_not_snapped_to_nearby_standard(qapp, tmp_path):
    printer = pdf_printer(tmp_path)
    set_paper(printer, (100, 149))  # Close to the 100 x 148 mm Japanese postcard.
    rect = printer.paperRect(QPrinter.Unit.Millimeter)
    assert (rect.width(), rect.height()) == pytest.approx((100, 149), abs=0.01)


def test_print_painter_failure_aborts_job(qapp, tmp_path):
    printer = pdf_printer(tmp_path)
    path = tmp_path / "page.png"
    Image.new("RGB", (20, 30), "white").save(path)
    page = PrintPage(path, (100, 150), None, 1)
    layouts = preflight_print(printer, (page,))

    class FailedPainter:
        def begin(self, device):
            return False

        def isActive(self):
            return False

    with pytest.raises(RuntimeError, match="начать задание"):
        paint_print_job(printer, (page,), layouts, painter_factory=FailedPainter)
    assert not (tmp_path / "printed.pdf").exists()


def test_print_encrypted_pdf_requires_print_permission_or_owner(tmp_path):
    path = tmp_path / "restricted.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=200, height=300)
        pdf.save(
            path,
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="owner",
            user_pw="user",
            permissions=pymupdf.PDF_PERM_MODIFY,
        )
    worker = PdfWorkerClient()
    guard = OriginalGuard()
    try:
        session = PdfDocumentSession.open(
            path, password="user", worker=worker, original_guard=guard
        )
        assert session.active_sources[0].capabilities.can_modify
        assert not session.active_sources[0].capabilities.can_print_high_resolution
        with pytest.raises(ValueError, match="печать высокого качества"):
            prepare_print(PrintSnapshot(pdf=session.snapshot()), (0,), worker=worker, guard=guard)
        owner = PdfDocumentSession.open(path, password="owner", worker=worker, original_guard=guard)
        assert owner.active_sources[0].capabilities.can_print_high_resolution
        job = prepare_print(PrintSnapshot(pdf=owner.snapshot()), (0,), worker=worker, guard=guard)
        job.cleanup()

        reencrypted = tmp_path / "reencrypted.pdf"
        export_edited_pdf(
            owner,
            reencrypted,
            worker=worker,
            original_guard=guard,
            encryption_policy=ExportEncryptionSpec(
                mode="new_password", user_pw="u2", owner_pw="o2"
            ),
        )
        reopened_user = PdfDocumentSession.open(
            reencrypted, password="u2", worker=worker, original_guard=guard
        )
        assert reopened_user.active_sources[0].capabilities.can_print_high_resolution
        re_job = prepare_print(
            PrintSnapshot(pdf=reopened_user.snapshot()), (0,), worker=worker, guard=guard
        )
        re_job.cleanup()
    finally:
        worker.shutdown()
