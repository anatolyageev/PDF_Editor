import os
import signal
import threading
from dataclasses import dataclass

import numpy as np
import pymupdf
import pytest
from PIL import Image
from PySide6.QtCore import QByteArray, QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QImage
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QMessageBox,
    QPushButton,
    QStackedWidget,
)

from cardprint.export import OriginalGuard, atomic_write_file
from cardprint.imaging import full_quad
from cardprint.pdf_worker import PdfWorkerClient
from cardprint.ui.editor import ImageView
from cardprint.ui.icons import ICONS, render_svg_icon
from cardprint.ui.theme import (
    DARK_PALETTE,
    LIGHT_PALETTE,
    THEME_DARK,
    THEME_LIGHT,
    build_stylesheet,
)
from cardprint.ui.window import (
    BASE_WINDOW_TITLE,
    MODE_CARDS,
    MODE_PDF,
    SOURCE_BADGES_ROLE,
    SOURCE_DRAG_MIME,
    SOURCE_ID_ROLE,
    InspectorDialog,
    MainWindow,
    PdfPlaceholderWorkspace,
    PdfWorkspaceBase,
)

REAL_PROMPT_UNSAVED = MainWindow._prompt_unsaved_changes


@dataclass
class PendingTask:
    key: int
    function: object
    success: object
    error: object


class ManualTaskController:
    """Deterministic task queue with controlled completion order (no sleep races)."""

    def __init__(self, window: MainWindow):
        self.window = window
        self.pending: list[PendingTask] = []
        self._next_key = 1
        window.submit = self.submit

    def submit(self, function, success, error=None):
        if self.window._closing or self.window._closed:
            return
        key = self._next_key
        self._next_key += 1
        task = PendingTask(key, function, success, error or self.window.show_error)
        self.pending.append(task)
        self.window.tasks[key] = task
        self.window.progress.show()

    def complete_at(self, index: int = 0):
        task = self.pending.pop(index)
        try:
            result = task.function()
        except Exception as exc:
            task.error(str(exc) or "Не удалось выполнить операцию.")
        else:
            task.success(result)
        finally:
            self.window.task_finished(task.key)

    def fail_at(self, index: int, message: str):
        task = self.pending.pop(index)
        try:
            task.error(message)
        finally:
            self.window.task_finished(task.key)

    def succeed_at(self, index: int, result):
        task = self.pending.pop(index)
        try:
            task.success(result)
        finally:
            self.window.task_finished(task.key)

    def drain(self):
        while self.pending or self.window.layout_timer.isActive():
            while self.pending:
                self.complete_at(0)
            if self.window.layout_timer.isActive():
                self.window.layout_timer.stop()
                self.window.refresh_sheet()


def wait_ready(qtbot, window):
    qtbot.waitUntil(
        lambda: (
            window.sheet is not None and not window.tasks and not window.layout_timer.isActive()
        ),
        timeout=20000,
    )


def test_actual_editor_coordinates_survive_resize_zoom_pan_and_drag(qtbot):
    view = ImageView(editable=True)
    qtbot.addWidget(view)
    view.resize(700, 500)
    # Downsampled display: scene coordinates must still refer to original pixels.
    view.set_image(Image.new("RGB", (600, 400), "white"), (3000, 2000), full_quad(3000, 2000))
    view.show()
    qtbot.waitExposed(view)
    original = view.points()
    for zoom, size in [(2.3, (850, 520)), (0.6, (650, 460))]:
        view.zoom(zoom)
        view.resize(*size)
        view.horizontalScrollBar().setValue(view.horizontalScrollBar().value() + 35)
        view.verticalScrollBar().setValue(view.verticalScrollBar().value() + 20)
        source = (1432.3, 812.7)
        viewport = view.source_to_viewport(source)
        assert view.viewport_to_source(QPointF(*viewport)) == pytest.approx(source, abs=1e-8)
        assert view.points() == original
    view.fit_image()
    # Move a real graphics handle through Qt events, then validate source coordinates.
    start = view.mapFromScene(view.handles[0].pos())
    destination = view.mapFromScene(QPointF(180, 150))
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view.viewport(), destination, delay=30)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=destination)
    assert view.points()[0] == pytest.approx((180, 150), abs=8)
    assert view.points()[1:] == original[1:]


def test_full_gui_import_assign_edit_preview_export_and_original_guard(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    paths = [tmp_path / "front.png", tmp_path / "back.png"]
    synthetic_card.save(paths[0])
    synthetic_card.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(paths[1])
    originals = [p.read_bytes() for p in paths]
    window = MainWindow()
    qtbot.addWidget(window)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    window.show()
    window.import_paths(paths)
    qtbot.waitUntil(lambda: window.sources.count() == 2 and not window.tasks, timeout=20000)
    for row, side in enumerate(("front", "back")):
        window.sources.setCurrentRow(row)
        window.assign_selected(side)
        wait_ready(qtbot, window)
    assert len(window.sheet.placements) == 2
    window.radius.setValue(3)
    window.rotate()
    window.size_mode.setCurrentIndex(1)
    wait_ready(qtbot, window)
    assert window.cards["back"].display_turns == 1
    assert window.cards["back"].rendered.size[0] < window.cards["back"].rendered.size[1]
    window.reset_card()
    wait_ready(qtbot, window)
    window.gap.setValue(21)
    wait_ready(qtbot, window)
    first, second = window.sheet.placements
    assert second.y_mm - first.y_mm - first.height_mm == pytest.approx(21)
    window.offset_x.setValue(150)
    qtbot.waitUntil(lambda: not window.layout_timer.isActive())
    assert window.sheet is None and not window.pdf_button.isEnabled()
    assert "выходят" in window.layout_message.text()
    window.offset_x.setValue(0)
    wait_ready(qtbot, window)
    window.tabs.setCurrentIndex(1)
    for kind in ("pdf", "png"):
        target = tmp_path / f"sheet.{kind}"
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName", lambda *args, p=target, **kw: (str(p), "")
        )
        window.save(kind)
        qtbot.waitUntil(lambda: target.exists() and not window.tasks, timeout=20000)
        assert window.export_path == target
    assert window.open_button.isVisible()
    assert "100%" in window.export_message.text()
    assert not errors
    window.inspect_card()
    qtbot.waitUntil(lambda: bool(window.findChildren(QDialog)) and not window.tasks)
    inspector = window.findChildren(QDialog)[0]
    inspected_view = inspector.findChild(ImageView)
    assert (inspected_view.source_width, inspected_view.source_height) == window.cards[
        "back"
    ].rendered.size
    inspector.close()
    saved = target.read_bytes()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    window.save("png")
    qtbot.waitUntil(lambda: not window.tasks, timeout=20000)
    assert not window.tasks and target.read_bytes() == saved
    # Even removed thumbnails and cleared sides cannot make originals export targets.
    window.sources.setCurrentRow(0)
    window.remove_source()
    window.select_side("front")
    front_pixels = window.cards["front"].original
    window.remove_side()
    wait_ready(qtbot, window)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(paths[0]), ""))
    window.save("png")
    qtbot.waitUntil(lambda: not window.tasks, timeout=20000)
    assert "оригинал" in errors[-1]
    assert [p.read_bytes() for p in paths] == originals
    np.testing.assert_array_equal(front_pixels, np.array(synthetic_card))
    window.close()


def test_invalid_selection_recovers_and_four_point_mode_works(qtbot, tmp_path, synthetic_card):
    path = tmp_path / "test.png"
    synthetic_card.save(path)
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.import_paths([path])
    qtbot.waitUntil(lambda: window.sources.count() == 1 and not window.tasks, timeout=20000)
    window.assign_selected("front")
    wait_ready(qtbot, window)
    window.selection_changed(((10, 10), (800, 500), (800, 10), (10, 500)))
    qtbot.waitUntil(lambda: not window.tasks)
    assert window.sheet is None
    assert "пересечений" in window.layout_message.text()
    window.gap.setValue(22)
    qtbot.waitUntil(lambda: not window.layout_timer.isActive())
    assert "пересечений" in window.layout_message.text()
    window.editor.begin_selection()
    points = ((15, 15), (830, 15), (830, 520), (15, 520))
    for point in points:
        viewport = window.editor.mapFromScene(QPointF(*point))
        qtbot.mouseClick(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=viewport)
    wait_ready(qtbot, window)
    for actual, expected in zip(window.cards["front"].points, points):
        assert actual == pytest.approx(expected, abs=3)
    window.close()


def _setup_front_with_controller(qtbot, tmp_path, synthetic_card):
    path = tmp_path / "card.png"
    synthetic_card.save(path)
    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    window.show()
    qtbot.waitExposed(window)
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=2000)
    window.import_paths([path])
    controller.drain()
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    controller.drain()
    assert window.sheet is not None
    assert window.pdf_button.isEnabled() and window.png_button.isEnabled()
    return window, controller


def test_four_point_draft_suspends_export_and_escape_restores(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    warnings = []
    dialogs_opened = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: dialogs_opened.append(True) or ("", ""),
    )

    committed = window.cards["front"].points
    window.pick_points()
    assert window.sheet is None
    assert not window.pdf_button.isEnabled()
    assert not window.png_button.isEnabled()
    assert "угол 1 из 4" in window.layout_message.text()

    # Exporting during a draft selection must be blocked before opening a file dialog.
    window.save("pdf")
    assert warnings and not dialogs_opened and not controller.pending

    partial = ((15, 15), (830, 15))
    for idx, pt in enumerate(partial, start=2):
        viewport = window.editor.mapFromScene(QPointF(*pt))
        qtbot.mouseClick(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=viewport)
        assert f"угол {idx} из 4" in window.layout_message.text()
    assert not controller.pending

    # Unrelated layout changes during a draft must keep export suspended.
    window.gap.setValue(20)
    window.refresh_sheet()
    assert window.sheet is None and not window.pdf_button.isEnabled()
    assert "угол 3 из 4" in window.layout_message.text()

    # Esc cancels partial entry and restores committed selection + export eligibility.
    qtbot.keyClick(window.editor, Qt.Key.Key_Escape)
    assert not window.is_drafting()
    assert window.cards["front"].points == committed
    controller.drain()
    assert window.sheet is not None
    assert window.pdf_button.isEnabled() and window.png_button.isEnabled()

    # Valid 4-point completion commits exactly once on the 4th click.
    window.pick_points()
    valid_points = ((20, 20), (820, 20), (820, 510), (20, 510))
    for i, pt in enumerate(valid_points):
        viewport = window.editor.mapFromScene(QPointF(*pt))
        qtbot.mouseClick(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=viewport)
        if i < 3:
            assert len(controller.pending) == 0
    assert len(controller.pending) == 1
    controller.drain()
    assert window.sheet is not None and window.pdf_button.isEnabled()
    for actual, expected in zip(window.cards["front"].points, valid_points):
        assert actual == pytest.approx(expected, abs=3)

    # Invalid 4-point completion blocks export with a persistent explanation;
    # starting and Esc-cancelling another draft restores that persistent error.
    window.pick_points()
    crossing = ((20, 20), (820, 510), (820, 20), (20, 510))
    for pt in crossing:
        viewport = window.editor.mapFromScene(QPointF(*pt))
        qtbot.mouseClick(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=viewport)
    assert len(controller.pending) == 1
    controller.drain()
    assert window.sheet is None
    assert not window.pdf_button.isEnabled()
    assert "пересечений" in window.layout_message.text()

    window.pick_points()
    qtbot.mouseClick(
        window.editor.viewport(),
        Qt.MouseButton.LeftButton,
        pos=window.editor.mapFromScene(QPointF(30, 30)),
    )
    assert (
        "угол 1 из 4" in window.layout_message.text()
        or "угол 2 из 4" in window.layout_message.text()
    )
    qtbot.keyClick(window.editor, Qt.Key.Key_Escape)
    controller.drain()
    assert window.sheet is None and not window.pdf_button.isEnabled()
    assert "пересечений" in window.layout_message.text()
    window.close()


def test_handle_drag_suspends_export_escape_cancels_and_release_commits_once(
    qtbot, tmp_path, synthetic_card
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    origin = window.cards["front"].points
    rev_before = window.cards["front"].revision

    start = window.editor.mapFromScene(window.editor.handles[0].pos())
    mid = window.editor.mapFromScene(QPointF(110, 90))
    dest = window.editor.mapFromScene(QPointF(160, 120))

    # Press begins drag transaction and immediately suspends export.
    qtbot.mousePress(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=start)
    assert window.is_drafting()
    assert window.editor.loupe.isVisible()
    assert window.sheet is None
    assert not window.pdf_button.isEnabled() and not window.png_button.isEnabled()
    assert not window.inspect_button.isEnabled()
    assert "Редактирование выделения" in window.layout_message.text()
    assert "Угол 1 из 4" in window.layout_message.text()

    # Mouse moves must not enqueue full-resolution card renders.
    qtbot.mouseMove(window.editor.viewport(), mid)
    qtbot.mouseMove(window.editor.viewport(), dest)
    assert len(controller.pending) == 0
    assert window.editor.loupe.source_point == window.editor.points()[0]

    # Esc during drag restores handles and triggers sheet preview restore only;
    # late mouseRelease must not enqueue any card render task.
    qtbot.keyClick(window.editor, Qt.Key.Key_Escape)
    assert not window.is_drafting()
    assert not window.editor.loupe.isVisible()
    assert window.editor.points() == origin
    pending_after_cancel = len(controller.pending)
    assert pending_after_cancel == 1
    qtbot.mouseRelease(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=dest)
    assert len(controller.pending) == pending_after_cancel
    controller.drain()
    assert window.cards["front"].revision == rev_before
    assert window.sheet is not None and window.pdf_button.isEnabled()

    # Press + release without moving is a no-op that restores export without bumping revision.
    qtbot.mousePress(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=start)
    assert window.sheet is None
    qtbot.mouseRelease(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=start)
    assert len(controller.pending) == 1
    controller.drain()
    assert window.cards["front"].revision == rev_before
    assert window.sheet is not None and window.pdf_button.isEnabled()

    # Dragging to a new valid position commits once on release.
    qtbot.mousePress(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(window.editor.viewport(), dest)
    assert len(controller.pending) == 0
    qtbot.mouseRelease(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=dest)
    assert len(controller.pending) == 1
    controller.drain()
    assert window.cards["front"].points[0] == pytest.approx((160, 120), abs=8)
    assert window.sheet is not None and window.pdf_button.isEnabled()

    # Dragging handle 0 past opposite corner commits once and blocks export with error.
    bad_start = window.editor.mapFromScene(window.editor.handles[0].pos())
    bad_dest = window.editor.mapFromScene(QPointF(850, 530))
    qtbot.mousePress(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=bad_start)
    qtbot.mouseMove(window.editor.viewport(), bad_dest)
    assert window.editor.validation_error
    assert window.editor.polygon.pen().color() == QColor("#dc2626")
    assert "✕" in window.statusBar().currentMessage()
    qtbot.mouseRelease(window.editor.viewport(), Qt.MouseButton.LeftButton, pos=bad_dest)
    assert len(controller.pending) == 1
    controller.drain()
    assert window.sheet is None and not window.pdf_button.isEnabled()
    assert window.cards["front"].error is not None
    window.close()


def test_inspector_rejects_stale_success_and_error_across_edit_replace_remove_and_close(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))

    # 1. Edit card before inspector task finishes (stale success and stale error).
    window.inspect_card()
    assert len(controller.pending) == 1
    window.radius.setValue(3)
    controller.complete_at(0)  # Stale inspector success
    assert not window.findChildren(InspectorDialog)
    controller.drain()

    window.inspect_card()
    assert len(controller.pending) == 1
    window.radius.setValue(4)
    controller.fail_at(0, "Устаревшая ошибка инспектора")
    assert not window.findChildren(InspectorDialog)
    assert not errors
    controller.drain()

    # 2. Replace side before inspector finishes.
    window.inspect_card()
    assert len(controller.pending) == 1
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    controller.complete_at(0)  # Stale inspector completes before replacement load finishes
    assert not window.findChildren(InspectorDialog)
    controller.drain()

    # 3. Remove side before inspector finishes (both success and error).
    window.inspect_card()
    window.remove_side()
    controller.complete_at(0)
    assert not window.findChildren(InspectorDialog)
    controller.drain()

    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    controller.drain()
    window.inspect_card()
    window.remove_side()
    controller.fail_at(0, "Ошибка удалённой стороны")
    assert not window.findChildren(InspectorDialog)
    assert not errors
    controller.drain()

    # 4. Close window before inspector finishes (stale success and stale error).
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    controller.drain()
    window.inspect_card()
    assert len(controller.pending) == 1
    window.close()
    assert window._closing and not window._closed
    controller.succeed_at(0, QImage(10, 10, QImage.Format.Format_RGB888))
    assert not window.findChildren(InspectorDialog)
    assert window._closed

    # Also check stale error path during window close on a fresh window.
    window2, controller2 = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    window2.inspect_card()
    window2.close()
    assert window2._closing and not window2._closed
    controller2.fail_at(0, "Ошибка после закрытия")
    assert not errors
    assert not window2.findChildren(InspectorDialog)
    assert window2._closed


def test_open_inspector_marks_itself_stale_on_edit_replace_and_remove(
    qtbot, tmp_path, synthetic_card
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)

    # Open inspector at current revision -> active & labelled with revision.
    rev1 = window.cards["front"].revision
    window.inspect_card()
    controller.drain()
    dialogs = window.findChildren(InspectorDialog)
    assert len(dialogs) == 1
    dialog1 = dialogs[0]
    assert not dialog1.stale
    assert f"#{rev1}" in dialog1.windowTitle()
    assert "Актуальный" in dialog1.status_label.text()

    # Editing side immediately marks the open snapshot stale.
    window.radius.setValue(4)
    assert dialog1.stale
    assert "устарел" in dialog1.windowTitle()
    assert "устарел" in dialog1.status_label.text().lower()
    dialog1.close()
    controller.drain()

    # Replacing side marks an open snapshot stale immediately.
    window.inspect_card()
    controller.drain()
    dialog2 = window.findChildren(InspectorDialog)[-1]
    assert not dialog2.stale
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    assert dialog2.stale
    assert "устарел" in dialog2.status_label.text().lower()
    dialog2.close()
    controller.drain()

    # Removing side marks an open snapshot stale immediately.
    window.inspect_card()
    controller.drain()
    dialog3 = window.findChildren(InspectorDialog)[-1]
    assert not dialog3.stale
    window.remove_side()
    assert dialog3.stale
    assert "убрана" in dialog3.status_label.text().lower()
    dialog3.close()
    controller.drain()
    window.close()


def _make_multipage_pdf(path, pages: int = 10):
    with pymupdf.open() as doc:
        for i in range(pages):
            page = doc.new_page(width=220, height=140)
            page.draw_rect(
                pymupdf.Rect(20, 20, 200, 120),
                color=(0.1, 0.25, 0.5),
                fill=(0.88, 0.92, 0.96),
            )
            page.insert_text((35, 65), f"CARD {i + 1}", fontsize=16, color=(0.1, 0.1, 0.1))
        doc.save(path)


def test_pdf_batched_import_and_overlapping_side_replacement(qtbot, tmp_path):
    pdf = tmp_path / "ten_pages.pdf"
    _make_multipage_pdf(pdf, pages=10)
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.import_paths([pdf])
    qtbot.waitUntil(lambda: window.sources.count() == 10 and not window.tasks, timeout=20000)

    # Rapidly trigger overlapping PDF side loads; final requested page must win.
    for row in (0, 3, 7):
        window.sources.setCurrentRow(row)
        window.assign_selected("front")
    wait_ready(qtbot, window)
    assert window.cards["front"].source.page == 7
    assert len(window.sheet.placements) == 1
    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)
    assert not window.pdf_worker.is_alive


def test_pdf_worker_crash_releases_busy_state_and_recovers_in_gui(qtbot, tmp_path, monkeypatch):
    pdf = tmp_path / "two_pages.pdf"
    _make_multipage_pdf(pdf, pages=2)
    client = PdfWorkerClient()
    window = MainWindow(pdf_worker=client)
    qtbot.addWidget(window)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    try:
        window.show()
        window.import_paths([pdf])
        qtbot.waitUntil(lambda: window.sources.count() == 2 and not window.tasks, timeout=20000)
        pid1 = client.worker_pid
        assert pid1 is not None
        os.kill(pid1, signal.SIGKILL)
        os.waitpid(pid1, 0)

        window.sources.setCurrentRow(0)
        window.assign_selected("front")
        qtbot.waitUntil(lambda: not window.tasks, timeout=20000)
        assert errors and "аварийно" in errors[-1]
        assert not window.progress.isVisible()
        assert "front" not in window.cards

        # Subsequent retry spawns a fresh PDF worker and succeeds.
        window.assign_selected("front")
        wait_ready(qtbot, window)
        assert window.cards["front"].source.page == 0
        assert client.worker_pid is not None and client.worker_pid != pid1
        window.close()
        qtbot.waitUntil(lambda: window._closed, timeout=10000)
    finally:
        client.shutdown()


def test_window_close_cancels_queued_pdf_work_and_shuts_down_worker(qtbot, tmp_path):
    pdf = tmp_path / "twenty_pages.pdf"
    _make_multipage_pdf(pdf, pages=20)
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.import_paths([pdf])
    qtbot.waitUntil(lambda: window.sources.count() >= 1, timeout=10000)
    for row in range(min(5, window.sources.count())):
        window.sources.setCurrentRow(row)
        window.assign_selected("front")
    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=15000)
    assert not window.tasks
    assert not window.pdf_worker.is_alive


def test_gui_blocks_export_and_assign_when_source_changed_until_reload(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    path = tmp_path / "front.png"
    synthetic_card.save(path)
    window = MainWindow()
    qtbot.addWidget(window)
    errors = []
    dialogs_opened = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: dialogs_opened.append(True) or ("", ""),
    )
    window.show()
    window.import_paths([path])
    qtbot.waitUntil(lambda: window.sources.count() == 1 and not window.tasks, timeout=20000)
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    wait_ready(qtbot, window)

    # Mutate source on disk after assignment.
    updated = Image.new("RGB", (400, 260), (20, 130, 60))
    updated.save(path)

    # Export is blocked before opening save dialog and records no exported revision.
    window.save("pdf")
    qtbot.waitUntil(lambda: not window.tasks, timeout=20000)
    assert errors and "изменился" in errors[-1]
    assert not dialogs_opened
    assert "pdf" not in window.last_exported_revisions

    # Re-assigning using the stale thumbnail is also blocked, preserving current Card.
    prev_card = window.cards["front"]
    window.assign_selected("front")
    wait_ready(qtbot, window)
    assert "изменился" in errors[-1]
    assert window.cards["front"] is prev_card

    # Explicit reload updates source, reloads assigned side, and unblocks export.
    window.reload_selected_source()
    wait_ready(qtbot, window)
    assert window.cards["front"].original.shape[:2] == (260, 400)

    out_pdf = tmp_path / "exported.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, p=out_pdf, **kw: (str(p), ""))
    window.save("pdf")
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)
    assert window.last_exported_revisions["pdf"] == (("front", window.cards["front"].revision),)
    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_gui_protects_symlink_and_hardlink_to_original_without_overwrite_prompt(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    orig = tmp_path / "orig.png"
    synthetic_card.save(orig)
    window = MainWindow()
    qtbot.addWidget(window)
    errors = []
    prompts = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args: prompts.append(args) or QMessageBox.StandardButton.Yes,
    )
    window.show()
    window.import_paths([orig])
    qtbot.waitUntil(lambda: window.sources.count() == 1 and not window.tasks, timeout=20000)
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    wait_ready(qtbot, window)

    aliases = []
    symlink = tmp_path / "alias_sym.png"
    try:
        symlink.symlink_to(orig)
        aliases.append(symlink)
    except OSError:
        pass
    hardlink = tmp_path / "alias_hard.png"
    try:
        hardlink.hardlink_to(orig)
        aliases.append(hardlink)
    except OSError:
        pass
    if not aliases:
        pytest.skip("Neither symlinks nor hard links are supported on this filesystem.")

    for alias in aliases:
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName", lambda *args, p=alias, **kw: (str(p), "")
        )
        window.save("png")
        qtbot.waitUntil(lambda: not window.tasks, timeout=20000)
        assert errors and "оригинал" in errors[-1]
        assert not prompts
    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_undo_redo_across_corners_rotation_layout_shortcuts_and_cancel_noop(
    qtbot, tmp_path, synthetic_card
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    assert window.history.undo_depth == 1
    assert window.undo_button.isEnabled()
    assert not window.redo_button.isEnabled()

    # Cancelled 4-point draft must not push a history step.
    window.pick_points()
    qtbot.keyClick(window.editor, Qt.Key.Key_Escape)
    controller.drain()
    assert window.history.undo_depth == 1

    # Commit 1: 4-point selection
    initial_points = window.cards["front"].points
    new_points = ((25, 25), (815, 25), (815, 505), (25, 505))
    window.pick_points()
    for pt in new_points:
        qtbot.mouseClick(
            window.editor.viewport(),
            Qt.MouseButton.LeftButton,
            pos=window.editor.mapFromScene(QPointF(*pt)),
        )
    controller.drain()
    committed_points = window.cards["front"].points
    assert window.history.undo_depth == 2

    # Commit 2: rotate 90 degrees
    window.rotate()
    controller.drain()
    assert window.cards["front"].turns == 1
    assert window.history.undo_depth == 3

    # Commit 3: corner radius
    window.radius.setValue(4)
    controller.drain()
    assert window.cards["front"].radius == 4
    assert window.history.undo_depth == 4

    # Commit 4: layout gap
    window.gap.setValue(24)
    controller.drain()
    assert window.gap.value() == 24
    assert window.history.undo_depth == 5

    # Undo gap via Ctrl+Z shortcut (focus editor so spinbox doesn't intercept Ctrl+Z)
    window.editor.setFocus()
    qtbot.keyClick(window.editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    controller.drain()
    assert window.gap.value() == 15
    assert window.cards["front"].radius == 4
    assert window.redo_button.isEnabled()
    assert "Компоновка" in window.redo_button.toolTip()

    # Undo radius, rotation, and corner selection
    window.undo()
    controller.drain()
    assert window.cards["front"].radius == 0
    assert window.cards["front"].turns == 1

    window.undo()
    controller.drain()
    assert window.cards["front"].turns == 0
    assert window.cards["front"].points == committed_points

    window.undo()
    controller.drain()
    assert window.cards["front"].points == initial_points
    assert window.history.undo_depth == 1

    # Redo via Ctrl+Y and Ctrl+Shift+Z
    window.editor.setFocus()
    qtbot.keyClick(window.editor, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    controller.drain()
    assert window.cards["front"].points == committed_points

    qtbot.keyClick(
        window.editor,
        Qt.Key.Key_Z,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )
    controller.drain()
    assert window.cards["front"].turns == 1
    assert window.history.can_redo

    # New edit clears redo stack.
    window.radius.setValue(6)
    controller.drain()
    assert not window.history.can_redo
    assert not window.redo_button.isEnabled()
    window.close()


def test_undo_redo_side_replacement_removal_original_guard_eviction_and_delayed_task(
    qtbot, tmp_path, synthetic_card
):
    front_path = tmp_path / "front.png"
    back_path = tmp_path / "back.png"
    synthetic_card.save(front_path)
    synthetic_card.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(back_path)

    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    window.show()
    qtbot.waitExposed(window)
    window.import_paths([front_path, back_path])
    controller.drain()

    # Assign front, replace front with back, then remove front.
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    controller.drain()
    assert window.cards["front"].source.path == front_path.resolve()

    window.sources.setCurrentRow(1)
    window.assign_selected("front")
    controller.drain()
    assert window.cards["front"].source.path == back_path.resolve()

    window.remove_side()
    controller.drain()
    assert "front" not in window.cards

    # Undo removal -> back.png restored; undo replacement -> front.png restored.
    window.undo()
    controller.drain()
    assert window.cards["front"].source.path == back_path.resolve()

    window.undo()
    controller.drain()
    assert window.cards["front"].source.path == front_path.resolve()

    # Original protection still guards both files after undo/removal cycles.
    assert window.original_guard.is_protected(front_path)
    assert window.original_guard.is_protected(back_path)

    # Delayed old render task completing AFTER Undo must be ignored.
    window.radius.setValue(5)
    assert len(controller.pending) == 1
    window.undo()
    assert len(controller.pending) == 2
    # Complete the delayed OLD (radius=5) task first!
    controller.complete_at(0)
    assert window.cards["front"].radius == 0
    assert window.cards["front"].ready_revision != window.cards["front"].revision
    controller.drain()
    assert window.cards["front"].radius == 0
    assert window.cards["front"].ready_revision == window.cards["front"].revision

    # Memory-budget eviction discloses reduced history in status bar.
    window.history.max_bytes = 100
    window.sources.setCurrentRow(1)
    window.assign_selected("front")
    controller.drain()
    assert window.history.evicted_for_memory_count >= 1
    assert "истории" in window.statusBar().currentMessage().lower()
    window.close()


def test_close_guard_cancel_discard_export_and_unavailable_export_button(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    monkeypatch.setattr(MainWindow, "_prompt_unsaved_changes", REAL_PROMPT_UNSAVED)
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)

    # Clean/dirty state is unaffected by zoom or pan.
    assert window.windowTitle() == f"* {BASE_WINDOW_TITLE}"
    window.editor.zoom(1.5)
    assert window.windowTitle() == f"* {BASE_WINDOW_TITLE}"

    seen_buttons: list[list[str]] = []
    choices = ["Отмена", "Сохранить PDF", "Сохранить PDF"]
    chosen_btn = {}

    def fake_exec(box):
        texts = [b.text() for b in box.buttons()]
        seen_buttons.append(texts)
        pick = choices.pop(0)
        for btn in box.buttons():
            if btn.text() == pick:
                chosen_btn[id(box)] = btn
                break
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: chosen_btn.get(id(box)))

    # 1. Cancel close -> stays open, work preserved.
    window.close()
    assert not window._closed and not window._closing
    assert "front" in window.cards
    assert "Сохранить PDF" in seen_buttons[-1]

    # 2. When export is unavailable (invalid selection), Save PDF is omitted from dialog.
    window.selection_changed(((10, 10), (800, 500), (800, 10), (10, 500)))
    controller.drain()
    assert not window.can_export_now()
    box_no_export, _, export_btn, _ = window._build_unsaved_dialog(
        can_export=window.can_export_now()
    )
    assert export_btn is None
    assert "Сохранить PDF" not in [b.text() for b in box_no_export.buttons()]
    box_no_export.deleteLater()

    # Restore valid selection.
    window.undo()
    controller.drain()
    assert window.can_export_now()

    # 3. Choose Save PDF from close dialog, then cancel file dialog -> stays open and dirty.
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kw: ("", ""))
    window.close()
    controller.drain()
    assert not window._closed and not window._closing
    assert window.checkpoints.needs_close_confirmation(window.current_workspace_snapshot())

    # 4. Choose Save PDF from close dialog and save -> exports and closes cleanly.
    out_pdf = tmp_path / "saved_on_close.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, p=out_pdf, **kw: (str(p), ""))
    window.close()
    controller.drain()
    assert out_pdf.exists()
    assert window._closed

    # 5. Discard on second window closes without exporting.
    sub = tmp_path / "sub"
    sub.mkdir()
    window2, _ = _setup_front_with_controller(qtbot, sub, synthetic_card)
    choices[:] = ["Выйти без сохранения"]
    window2.close()
    assert window2._closed


def test_dirty_state_save_failure_edits_during_export_and_undo_to_checkpoint(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    monkeypatch.setattr(MainWindow, "_prompt_unsaved_changes", REAL_PROMPT_UNSAVED)
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(
        QMessageBox,
        "exec",
        lambda _box: (_ for _ in ()).throw(
            AssertionError("Close prompt must not appear when clean")
        ),
    )

    out_pdf = tmp_path / "out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, p=out_pdf, **kw: (str(p), ""))

    # 1. Failed export keeps dirty state and does not mark exported.
    assert window.save("pdf")
    assert len(controller.pending) == 1
    controller.complete_at(0)  # source fingerprint validation passes
    assert len(controller.pending) == 1
    controller.fail_at(0, "Ошибка записи")
    assert errors and "Ошибка записи" in errors[-1]
    assert window.checkpoints.needs_close_confirmation(window.current_workspace_snapshot())
    assert "pdf" not in window.last_exported_revisions

    # 2. Edits made while export is in flight: export acknowledges only captured snapshot S1.
    s1 = window.current_workspace_snapshot()
    assert window.save("pdf")
    assert len(controller.pending) == 1
    controller.complete_at(
        0
    )  # source fingerprint validation passes -> opens dialog & queues export
    assert len(controller.pending) == 1
    window.radius.setValue(5)
    controller.complete_at(0)  # Complete export of S1 while radius=5 render is still pending
    controller.drain()

    assert window.checkpoints.exports["pdf"].snapshot == s1
    assert window.checkpoints.needs_close_confirmation(window.current_workspace_snapshot())
    assert window.windowTitle() == f"* {BASE_WINDOW_TITLE}"
    assert window.open_button.isVisible()
    assert window.open_button.text() == "Открыть ранний экспорт"
    assert "ранней" in window.export_message.text().lower()
    assert "не сохраняет редактируемый проект" in window.export_message.text().lower()

    # 3. Undoing back to S1 clears dirty state and restores current-export labelling.
    window.undo()
    controller.drain()
    assert not window.checkpoints.needs_close_confirmation(window.current_workspace_snapshot())
    assert window.windowTitle() == BASE_WINDOW_TITLE
    assert window.open_button.text() == "Открыть сохранённый файл"

    # 4. Closing clean window does not invoke close prompt.
    window.close()
    assert window._closed


def test_stale_reload_does_not_overwrite_newer_side_assignment(qtbot, tmp_path, synthetic_card):
    path_a = tmp_path / "a.png"
    path_b = tmp_path / "b.png"
    synthetic_card.save(path_a)
    Image.new("RGB", (400, 260), (20, 120, 70)).save(path_b)

    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    window.show()
    window.import_paths([path_a, path_b])
    controller.drain()

    # Assign A to front.
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    controller.drain()
    assert window.cards["front"].source.path == path_a.resolve()

    # Start reloading A (pending task 0), then replace front with B before reload A completes.
    window.sources.setCurrentRow(0)
    window.reload_selected_source()
    assert len(controller.pending) == 1  # reload A

    window.sources.setCurrentRow(1)
    window.assign_selected("front")
    # Complete B's load + render while reload A is still at index 0.
    controller.complete_at(1)  # load B
    controller.complete_at(1)  # render B
    window.layout_timer.stop()
    window.refresh_sheet()
    assert window.cards["front"].source.path == path_b.resolve()
    card_b = window.cards["front"]

    # Completing stale reload A must update A's thumbnail only, never overwrite front back to A.
    controller.complete_at(0)
    controller.drain()
    assert window.cards["front"] is card_b
    assert window.cards["front"].source.path == path_b.resolve()

    # Also ignore stale reload A when B's new load is currently in flight (pending_loads).
    window.sources.setCurrentRow(0)
    window.reload_selected_source()
    controller.drain()  # finish clean state
    # Re-assign A so A is active again.
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    controller.drain()
    window.sources.setCurrentRow(0)
    window.reload_selected_source()  # pending[0] = reload A
    window.sources.setCurrentRow(1)
    window.assign_selected("front")  # pending[1] = load B (front in pending_loads)
    assert "front" in window.pending_loads
    controller.complete_at(0)  # reload A finishes while B is still loading -> must NOT queue load A
    assert len(controller.pending) == 1  # only B's load remains
    controller.drain()
    assert window.cards["front"].source.path == path_b.resolve()
    window.close()


def test_save_survives_sheet_invalidation_during_file_dialog(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    s1 = window.current_workspace_snapshot()
    rev1 = window.cards["front"].revision
    out_pdf = tmp_path / "sheet.pdf"

    # Start autodetect so a background task is ready to invalidate window.sheet during save dialog.
    window.autodetect()
    assert len(controller.pending) == 1  # pending[0] = autodetect

    def dialog_triggering_invalidation(*_args, **_kwargs):
        # Complete autodetect while modal file dialog is open; render_card sets window.sheet = None.
        controller.complete_at(0)
        assert window.sheet is None
        return (str(out_pdf), "")

    monkeypatch.setattr(QFileDialog, "getSaveFileName", dialog_triggering_invalidation)
    assert window.save("pdf")
    # pending[0] is autodetect, pending[1] is save's pre-dialog source validation.
    controller.complete_at(
        1
    )  # validates sources -> opens dialog -> invalidates sheet -> queues export
    controller.drain()

    assert out_pdf.exists()
    assert window.checkpoints.exports["pdf"].snapshot == s1
    assert window.last_exported_revisions["pdf"] == (("front", rev1),)
    window.close()


def test_source_hashing_and_validation_never_run_on_gui_thread(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    import cardprint.imaging as imaging_mod
    import cardprint.ui.window as window_mod

    gui_thread = threading.current_thread()
    fingerprint_threads: list[threading.Thread] = []
    validate_threads: list[threading.Thread] = []

    orig_window_fp = window_mod.fingerprint_file
    orig_imaging_fp = imaging_mod.fingerprint_file
    orig_validate = OriginalGuard.validate_source

    def tracked_window_fp(path):
        fingerprint_threads.append(threading.current_thread())
        return orig_window_fp(path)

    def tracked_imaging_fp(path):
        fingerprint_threads.append(threading.current_thread())
        return orig_imaging_fp(path)

    def tracked_validate(self, path, *, expected=None):
        validate_threads.append(threading.current_thread())
        return orig_validate(self, path, expected=expected)

    monkeypatch.setattr(window_mod, "fingerprint_file", tracked_window_fp)
    monkeypatch.setattr(imaging_mod, "fingerprint_file", tracked_imaging_fp)
    monkeypatch.setattr(OriginalGuard, "validate_source", tracked_validate)

    photo_path = tmp_path / "photo.png"
    pdf_path = tmp_path / "doc.pdf"
    synthetic_card.save(photo_path)
    _make_multipage_pdf(pdf_path, pages=2)

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()

    # Photo import, assign, reload
    window.import_paths([photo_path])
    qtbot.waitUntil(lambda: window.sources.count() == 1 and not window.tasks, timeout=20000)
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    wait_ready(qtbot, window)
    window.reload_selected_source()
    wait_ready(qtbot, window)

    # PDF import, assign, reload
    window.import_paths([pdf_path])
    qtbot.waitUntil(lambda: window.sources.count() == 3 and not window.tasks, timeout=20000)
    window.sources.setCurrentRow(1)
    window.assign_selected("back")
    wait_ready(qtbot, window)
    window.reload_selected_source()
    wait_ready(qtbot, window)

    # Save PDF
    out_pdf = tmp_path / "out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, p=out_pdf, **kw: (str(p), ""))
    assert window.save("pdf")
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)

    assert len(fingerprint_threads) >= 4
    assert len(validate_threads) >= 4
    assert all(thread is not gui_thread for thread in fingerprint_threads)
    assert all(thread is not gui_thread for thread in validate_threads)

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_undo_memory_budget_eviction_updates_status_and_controls(qtbot, tmp_path, synthetic_card):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.history.max_bytes = 100
    window.undo()
    controller.drain()

    assert window.history.history_only_bytes <= 100
    assert not window.history.can_redo
    assert not window.redo_button.isEnabled()
    assert window.history.evicted_for_memory_count >= 1
    assert "памяти" in window.statusBar().currentMessage().lower()
    window.close()


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    def _lum(hex_color: str) -> float:
        color = QColor(hex_color)
        channels = [
            ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4
            for ch in (color.redF(), color.greenF(), color.blueF())
        ]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    l1, l2 = _lum(fg_hex), _lum(bg_hex)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def test_theme_palettes_contrast_and_svg_icons(qtbot):
    for palette in (LIGHT_PALETTE, DARK_PALETTE):
        assert palette.canvas_bg.lower() != "#ffffff"
        assert _contrast_ratio(palette.text_primary, palette.card_bg) >= 4.5
        assert _contrast_ratio(palette.text_primary, palette.window_bg) >= 4.5
        assert _contrast_ratio(palette.text_secondary, palette.card_bg) >= 4.5
        assert _contrast_ratio(palette.text_secondary, palette.window_bg) >= 4.5
        assert _contrast_ratio(palette.accent_text, palette.accent) >= 4.5
        assert _contrast_ratio(palette.danger, palette.card_bg) >= 4.5
        assert _contrast_ratio(palette.warning, palette.card_bg) >= 4.5
        assert _contrast_ratio(palette.success, palette.card_bg) >= 4.5

        qss = build_stylesheet(palette)
        for selector in (
            'QPushButton[variant="primary"]',
            'QPushButton[variant="secondary"]',
            'QPushButton[variant="ghost"]',
            'QPushButton[variant="danger"]',
            'QLabel[status="error"]',
            'QLabel[status="warning"]',
            'QLabel[status="ok"]',
        ):
            assert selector in qss

    for icon_name in ICONS:
        for color in (LIGHT_PALETTE.text_primary, DARK_PALETTE.text_primary):
            icon = render_svg_icon(icon_name, color, size=18)
            assert not icon.isNull()
            img = icon.pixmap(18, 18).toImage()
            assert any(img.pixelColor(x, y).alpha() > 0 for x in range(18) for y in range(18)), (
                f"Icon {icon_name} rendered empty for {color}"
            )

    with pytest.raises(KeyError):
        render_svg_icon("nonexistent_icon", "#000000")


def test_theme_toggle_persists_in_qsettings_keeps_dirty_clean_and_a4_white(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()

    assert window.theme_name == THEME_LIGHT
    assert window.theme_button.text() == "Тёмная тема"
    assert window.preview.backgroundBrush().color().name().lower() == LIGHT_PALETTE.canvas_bg
    assert not window.checkpoints.needs_close_confirmation(window.current_workspace_snapshot())

    # Toggle to dark theme: UI updates immediately, QSettings saves, dirty state stays clean.
    assert window.toggle_theme() == THEME_DARK
    assert window.theme_button.text() == "Светлая тема"
    assert window.preview.backgroundBrush().color().name().lower() == DARK_PALETTE.canvas_bg
    assert window.editor.backgroundBrush().color().name().lower() == DARK_PALETTE.canvas_bg
    app = QApplication.instance()
    assert DARK_PALETTE.window_bg in app.styleSheet()
    assert not window.checkpoints.needs_close_confirmation(window.current_workspace_snapshot())

    # Newly created window restores Dark theme from QSettings.
    restored = MainWindow()
    qtbot.addWidget(restored)
    assert restored.theme_name == THEME_DARK
    assert restored.theme_button.text() == "Светлая тема"
    restored.close()
    qtbot.waitUntil(lambda: restored._closed, timeout=10000)

    # Export PNG under Dark theme: exported A4 background remains strictly white (255, 255, 255).
    path = tmp_path / "card.png"
    synthetic_card.save(path)
    window.import_paths([path])
    qtbot.waitUntil(lambda: window.sources.count() == 1 and not window.tasks, timeout=20000)
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    wait_ready(qtbot, window)

    out_png = tmp_path / "dark_mode_sheet.png"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, p=out_png, **kw: (str(p), ""))
    assert window.save("png")
    qtbot.waitUntil(lambda: out_png.exists() and not window.tasks, timeout=20000)

    with Image.open(out_png) as exported:
        assert exported.getpixel((0, 0)) == (255, 255, 255)
        assert exported.getpixel((exported.width - 1, exported.height - 1)) == (255, 255, 255)

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_button_variants_contextual_panels_accessibility_and_compact_layout(
    qtbot, tmp_path, synthetic_card
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)

    # Exactly one primary CTA; secondary, ghost, and danger variants assigned explicitly.
    primary_buttons = [
        btn for btn in window.findChildren(QPushButton) if btn.property("variant") == "primary"
    ]
    assert primary_buttons == [window.pdf_button]
    assert window.png_button.property("variant") == "secondary"
    assert window.add_button.property("variant") == "secondary"
    assert window.undo_button.property("variant") == "ghost"
    assert window.redo_button.property("variant") == "ghost"
    assert window.theme_button.property("variant") == "ghost"
    assert window.reset_button.property("variant") == "danger"

    # Contextual right panel: side settings on Editor tab, sheet layout on Preview tab.
    assert window.tabs.currentIndex() == 0
    assert window.card_group.isVisible()
    assert not window.layout_group.isVisible()
    assert window.status_group.isVisible()

    window.tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: window.layout_group.isVisible(), timeout=2000)
    assert not window.card_group.isVisible()
    assert window.layout_group.isVisible()
    assert window.status_group.isVisible()
    window.tabs.setCurrentIndex(0)

    # Accessibility and focus policy survive Light -> Dark toggle, with non-color status text.
    assert window.pdf_button.accessibleName()
    assert window.sources.accessibleName()
    assert window.editor.focusPolicy() != Qt.FocusPolicy.NoFocus
    assert window.preview.focusPolicy() != Qt.FocusPolicy.NoFocus
    assert "✓" in window.layout_message.text()

    window.toggle_theme()
    assert window.pdf_button.accessibleName()
    assert window.editor.focusPolicy() != Qt.FocusPolicy.NoFocus

    # Invalid size aspect warns with warning icon/property, not color alone.
    window.size_mode.setCurrentIndex(window.size_mode.findData("custom"))
    window.width.setValue(120.0)
    window.height.setValue(40.0)
    controller.drain()
    assert window.ratio_label.property("status") == "warning"
    assert "⚠" in window.ratio_label.text()

    # Compact 1280x720 desktop viewport keeps all three splitter panes usable.
    window.resize(1280, 720)
    QApplication.processEvents()
    assert window.size().width() <= 1280 and window.size().height() <= 720
    sizes = window.splitter.sizes()
    assert len(sizes) == 3 and all(pane > 180 for pane in sizes)
    assert sum(sizes) <= 1280

    window.close()


def _dispatch_drop(widget, mime: QMimeData) -> tuple[QDragEnterEvent, QDropEvent]:
    enter = QDragEnterEvent(
        QPointF(12, 12),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.dragEnterEvent(enter)
    drop = QDropEvent(
        QPointF(12, 12),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.dropEvent(drop)
    return enter, drop


def test_drag_drop_files_mixed_and_remote_urls_on_window_and_source_list(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    img1 = tmp_path / "one.png"
    img2 = tmp_path / "two.jpg"
    pdf = tmp_path / "doc.pdf"
    unsupported = tmp_path / "notes.txt"
    synthetic_card.save(img1)
    synthetic_card.save(img2)
    _make_multipage_pdf(pdf, pages=2)
    unsupported.write_text("not an image", encoding="utf-8")

    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    window.show()

    # 1. Valid local image drop onto MainWindow imports via import_paths.
    mime1 = QMimeData()
    mime1.setUrls([QUrl.fromLocalFile(str(img1))])
    enter, drop = _dispatch_drop(window, mime1)
    assert enter.isAccepted() and drop.isAccepted()
    controller.drain()
    assert window.sources.count() == 1
    assert not errors

    # 2. Drop PDF onto SourceListWidget imports PDF pages (using real pdf worker).
    mime_pdf = QMimeData()
    mime_pdf.setUrls([QUrl.fromLocalFile(str(pdf))])
    enter, drop = _dispatch_drop(window.sources, mime_pdf)
    assert enter.isAccepted() and drop.isAccepted()
    controller.drain()
    qtbot.waitUntil(lambda: window.sources.count() == 3 and not window.tasks, timeout=20000)

    # 3. Mixed drop (valid img2 + unsupported .txt + remote https URL) imports img2 only and warns.
    mime_mixed = QMimeData()
    mime_mixed.setUrls(
        [
            QUrl.fromLocalFile(str(img2)),
            QUrl.fromLocalFile(str(unsupported)),
            QUrl("https://example.com/remote.png"),
        ]
    )
    _dispatch_drop(window, mime_mixed)
    controller.drain()
    assert window.sources.count() == 4
    assert len(errors) == 1
    assert "notes.txt" in errors[-1]
    assert "remote.png" in errors[-1]

    # 4. Unsupported-only drop imports nothing and warns clearly.
    mime_bad = QMimeData()
    mime_bad.setUrls([QUrl.fromLocalFile(str(unsupported))])
    _dispatch_drop(window.sources, mime_bad)
    controller.drain()
    assert window.sources.count() == 4
    assert len(errors) == 2

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_thumbnail_drag_to_side_slot_badges_clear_and_undo(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    path_a = tmp_path / "a.png"
    path_b = tmp_path / "b.png"
    synthetic_card.save(path_a)
    Image.new("RGB", (400, 260), (20, 120, 70)).save(path_b)

    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    window.show()
    window.import_paths([path_a, path_b])
    controller.drain()
    assert window.sources.count() == 2

    item0 = window.sources.item(0)
    item1 = window.sources.item(1)
    id0 = item0.data(SOURCE_ID_ROLE)
    mime0 = window.sources.mimeData([item0])
    assert mime0.formats() == [SOURCE_DRAG_MIME]
    assert bytes(mime0.data(SOURCE_DRAG_MIME)).decode("utf-8") == id0
    assert str(path_a) not in bytes(mime0.data(SOURCE_DRAG_MIME)).decode("utf-8")

    # Dropping thumbnail onto SourceListWidget itself is rejected.
    enter_self, drop_self = _dispatch_drop(window.sources, mime0)
    assert not enter_self.isAccepted() and not drop_self.isAccepted()

    # Forged/unknown source ID is rejected by SideSlotCard.
    forged = QMimeData()
    forged.setData(SOURCE_DRAG_MIME, QByteArray(b"forged-external-id"))
    enter_forged, drop_forged = _dispatch_drop(window.front_slot, forged)
    assert not enter_forged.isAccepted() and not drop_forged.isAccepted()

    # Valid drops assign Front and Back and render Лиц./Обр. badges.
    _dispatch_drop(window.front_slot, mime0)
    controller.drain()
    mime1 = window.sources.mimeData([item1])
    _dispatch_drop(window.back_slot, mime1)
    controller.drain()

    assert window.cards["front"].source.path == path_a.resolve()
    assert window.cards["back"].source.path == path_b.resolve()
    assert item0.data(SOURCE_BADGES_ROLE) == ("front",)
    assert item1.data(SOURCE_BADGES_ROLE) == ("back",)
    assert not item0.icon().isNull()

    # Clicking × on back_slot removes Back, clears Обр. badge, and Undo restores it.
    qtbot.mouseClick(window.back_slot.clear_button, Qt.MouseButton.LeftButton)
    controller.drain()
    assert "back" not in window.cards
    assert window.back_slot.status_pill.text() == "Не назначена"
    assert item1.data(SOURCE_BADGES_ROLE) == ()

    window.undo()
    controller.drain()
    assert window.cards["back"].source.path == path_b.resolve()
    assert item1.data(SOURCE_BADGES_ROLE) == ("back",)

    # Failed replacement via drag-and-drop (source mutated on disk) preserves prior Front card.
    prev_front = window.cards["front"]
    Image.new("RGB", (300, 200), (180, 30, 30)).save(path_b)
    _dispatch_drop(window.front_slot, mime1)
    controller.drain()
    assert errors and "изменился" in errors[-1]
    assert window.cards["front"] is prev_front
    assert item0.data(SOURCE_BADGES_ROLE) == ("front",)

    window.close()


def test_side_slot_statuses_auto_review_distinction_and_late_load_focus_guard(
    qtbot, tmp_path, synthetic_card
):
    path_a = tmp_path / "a.png"
    path_b = tmp_path / "b.png"
    synthetic_card.save(path_a)
    synthetic_card.save(path_b)

    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    window.show()
    window.import_paths([path_a, path_b])
    controller.drain()

    assert window.front_slot.status_pill.text() == "Не назначена"
    assert window.back_slot.status_pill.text() == "Не назначена"
    assert window.front_slot.status_pill.property("status") == "muted"

    # Start loading Front -> status pill enters Загрузка…; user immediately switches to Back slot.
    window.sources.setCurrentRow(0)
    window.assign_selected("front")
    assert window.front_slot.status_pill.text() == "⟳ Загрузка…"
    assert window.front_slot.status_pill.property("status") == "info"

    qtbot.mouseClick(window.back_slot, Qt.MouseButton.LeftButton)
    assert window.active_side == "back"
    assert window.back_slot.property("active") == "true"

    # When Front finishes late, active_side must stay Back (user's newer choice preserved).
    controller.drain()
    assert "front" in window.cards
    assert window.active_side == "back"

    # Keyboard Space activates front_slot without relying on mouse/drag-drop.
    window.front_slot.setFocus()
    qtbot.keyClick(window.front_slot, Qt.Key.Key_Space)
    assert window.active_side == "front"

    # Auto-detected contour distinguishes review warning from confirmed Готово, while export is ready.
    assert window.front_slot.status_pill.text() == "⚠ Проверьте границы"
    assert window.front_slot.status_pill.property("status") == "warning"
    assert window.sheet is not None and window.pdf_button.isEnabled()
    assert "Проверьте" in window.layout_message.text()

    # Manual corner commit marks Front as Готово and removes review notice.
    window.selection_changed(((15, 15), (830, 15), (830, 520), (15, 520)))
    controller.drain()
    assert window.front_slot.status_pill.text() == "✓ Готово"
    assert window.front_slot.status_pill.property("status") == "ok"
    assert "Проверьте" not in window.layout_message.text()

    # Invalid corner selection updates slot status pill to Ошибка выделения.
    window.selection_changed(((10, 10), (800, 500), (800, 10), (10, 500)))
    controller.drain()
    assert window.front_slot.status_pill.text() == "✕ Ошибка выделения"
    assert window.front_slot.status_pill.property("status") == "error"

    window.close()


@pytest.mark.parametrize(
    "invalid",
    [
        ((20, 20), (180, 120), (180, 20), (20, 120)),  # crossing
        ((110, 90), (180, 20), (180, 120), (20, 120)),  # concave
        ((20, 20), (20, 120), (180, 120), (180, 20)),  # reversed
        ((20, 20), (22, 20), (22, 22), (20, 22)),  # tiny
    ],
)
def test_corner_mask_and_live_invalid_outline(qtbot, invalid):
    view = ImageView(editable=True)
    qtbot.addWidget(view)
    original = np.full((150, 200, 3), 255, dtype=np.uint8)
    original.flags.writeable = False
    valid = ((20, 20), (180, 20), (180, 120), (20, 120))
    view.set_image(Image.fromarray(original), points=valid, original=original)
    view.show()
    assert view.mask.path().contains(QPointF(5, 5))
    assert not view.mask.path().contains(QPointF(100, 70))
    assert 0 < view.mask.brush().color().alpha() < 255
    assert all(str(i + 1) in handle.toolTip() for i, handle in enumerate(view.handles))
    commits = []
    view.selectionChanged.connect(commits.append)
    view.begin_handle_drag(0)
    for handle, point in zip(view.handles, invalid):
        handle.setPos(QPointF(*point))
    assert view.validation_error
    assert view.polygon.pen().color() == QColor("#dc2626")
    assert not commits
    # Theme changes must not hide an invalid contour.
    view.set_accent_color(DARK_PALETTE.accent)
    assert view.polygon.pen().color() == QColor("#dc2626")
    view.cancel_draft()
    assert view.points() == valid and not view.validation_error
    assert view.polygon.pen().color() == QColor(DARK_PALETTE.accent)
    assert not view.loupe.isVisible()
    assert not commits
    assert np.all(original == 255) and not original.flags.writeable


@pytest.mark.parametrize("turns", range(4))
def test_loupe_uses_bounded_original_region_after_rotation_zoom_pan(qtbot, turns):
    y, x = np.indices((190, 280))
    original = np.stack((x % 256, y % 256, (x + y) % 256), axis=2).astype(np.uint8)
    before = original.copy()
    original.flags.writeable = False
    rotated = np.rot90(original, -turns)
    height, width = rotated.shape[:2]
    view = ImageView(editable=True)
    qtbot.addWidget(view)
    view.resize(700, 500)
    # Deliberately unrelated display pixels: a display-only loupe would be wrong.
    view.set_image(
        Image.new("RGB", (28, 19), "magenta"),
        (width, height),
        full_quad(width, height),
        original=original,
        turns=turns,
    )
    view.show()
    qtbot.waitExposed(view)
    assert np.shares_memory(view._original_pixels, original)
    point = (70.25, 50.75)
    view.begin_handle_drag(0)
    view.handles[0].setPos(QPointF(*point))
    for factor in (1.7, 0.6):
        view.zoom(factor)
        view.horizontalScrollBar().setValue(view.horizontalScrollBar().value() + 23)
        view.verticalScrollBar().setValue(view.verticalScrollBar().value() + 17)
        view.update_loupe()
        loupe = view.loupe
        assert loupe.isVisible()
        assert loupe.sample.size().width() == loupe.sample.size().height() == 41
        assert loupe.sample.pixelColor(20, 20).getRgb()[:3] == tuple(rotated[50, 70])
        assert loupe.crosshair == QPointF(2 + 20.75 * 4, 2 + 21.25 * 4)
        assert loupe.source_point == point
        assert view.viewport_to_source(QPointF(*view.source_to_viewport(point))) == pytest.approx(
            point
        )
    # Moving towards the overlay relocates it, rather than covering the handle.
    cursor = view.loupe.geometry().center()
    view.loupe.avoid(cursor)
    assert not view.loupe.geometry().contains(cursor)
    # At an image edge the fixed-size region is padded, not shifted away from the crosshair.
    view.handles[0].setPos(QPointF(0, 0))
    assert view.loupe.sample.pixelColor(20, 20).getRgb()[:3] == tuple(rotated[0, 0])
    assert view.loupe.sample.pixelColor(0, 0).getRgb()[:3] == (235, 235, 235)
    view.finish_handle_drag()
    assert not view.loupe.isVisible()
    np.testing.assert_array_equal(original, before)
    view.set_image(Image.new("RGB", (50, 40), "white"))
    assert view._original_pixels is None and not view.loupe.isVisible()


def test_canvas_nudges_coalesce_clamp_cancel_and_leave_text_input_alone(
    qtbot, tmp_path, synthetic_card
):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QLineEdit

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    view = window.editor
    window.selection_changed(((30, 30), (800, 30), (800, 500), (30, 500)))
    controller.drain()
    view.set_points(window.cards["front"].points)
    start = view.mapFromScene(view.handles[0].pos())
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    controller.drain()
    assert view.scene().focusItem() is view.handles[0]
    commits = []
    view.selectionChanged.connect(commits.append)
    qtbot.keyPress(view, Qt.Key.Key_Right)
    for _ in range(3):
        QApplication.sendEvent(
            view,
            QKeyEvent(
                QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier, "", True
            ),
        )
        QApplication.sendEvent(
            view,
            QKeyEvent(
                QEvent.Type.KeyRelease, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier, "", True
            ),
        )
    assert view.points()[0] == (34, 30)
    assert view.is_drafting and not window.pdf_button.isEnabled()
    assert not controller.pending and not commits
    qtbot.keyRelease(view, Qt.Key.Key_Right)
    assert len(controller.pending) == len(commits) == 1
    controller.drain()
    window.undo()
    controller.drain()
    assert window.cards["front"].points[0] == (30, 30)
    view.setFocus()
    view.handles[0].setFocus()
    qtbot.keyClick(view, Qt.Key.Key_Left, modifier=Qt.KeyboardModifier.ShiftModifier)
    controller.drain()
    assert window.cards["front"].points[0] == (20, 30)
    # Esc during a held arrow restores committed points and adds no selection commit.
    count = len(commits)
    qtbot.keyPress(view, Qt.Key.Key_Up)
    qtbot.keyClick(view, Qt.Key.Key_Escape)
    qtbot.keyRelease(view, Qt.Key.Key_Up)
    controller.drain()
    assert view.points()[0] == (20, 30) and len(commits) == count
    for _ in range(4):
        qtbot.keyClick(view, Qt.Key.Key_Left, modifier=Qt.KeyboardModifier.ShiftModifier)
        controller.drain()
    assert view.points()[0] == (0, 30)
    # Opposite edges clamp too, and a clamped no-op creates no selection edit.
    view.handles[2].setPos(QPointF(855, 539))
    view.selectionChanged.emit(view.points())
    controller.drain()
    view.handles[2].setFocus()
    count = len(commits)
    for key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
        qtbot.keyClick(view, key, modifier=Qt.KeyboardModifier.ShiftModifier)
        controller.drain()
    assert view.points()[2] == (855, 539) and len(commits) == count
    # Native text and numeric controls retain letters, numbers, arrows and native Undo.
    edit = QLineEdit(window)
    edit.show()
    edit.setFocus()
    turns = window.cards["front"].turns
    points = view.points()
    view.zoom(1.4)
    scale = view.transform().m11()
    qtbot.keyClicks(edit, "R0")
    qtbot.keyClick(edit, Qt.Key.Key_Left)
    assert edit.text() == "R0" and edit.cursorPosition() == 1
    assert window.cards["front"].turns == turns
    assert view.points() == points and view.transform().m11() == scale
    depth = window.history.undo_depth
    qtbot.keyClick(edit, Qt.Key.Key_Z, modifier=Qt.KeyboardModifier.ControlModifier)
    assert edit.text() == "" and window.history.undo_depth == depth
    window.radius.setFocus()
    qtbot.keyClick(window.radius, Qt.Key.Key_Up)
    controller.drain()
    assert window.cards["front"].radius > 0 and view.points() == points
    view.setFocus()
    qtbot.keyClick(view, Qt.Key.Key_0)
    assert view.auto_fit
    qtbot.keyClick(view, Qt.Key.Key_R)
    controller.drain()
    assert window.cards["front"].turns == (turns + 1) % 4
    np.testing.assert_array_equal(
        view._original_pixels, np.rot90(window.cards["front"].original, -1)
    )
    window.close()


def test_open_save_shortcuts_honor_export_draft_guard(qtbot, tmp_path, synthetic_card, monkeypatch):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    opened = []
    saved = []
    target = tmp_path / "shortcut.pdf"

    def open_dialog(*args, **kwargs):
        opened.append(True)
        return [], ""

    def save_dialog(*args, **kwargs):
        saved.append(True)
        return str(target), ""

    monkeypatch.setattr(QFileDialog, "getOpenFileNames", open_dialog)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", save_dialog)
    window.editor.setFocus()
    qtbot.keyClick(window.editor, Qt.Key.Key_O, modifier=Qt.KeyboardModifier.ControlModifier)
    assert opened == [True]
    window.pick_points()
    qtbot.keyClick(window.editor, Qt.Key.Key_S, modifier=Qt.KeyboardModifier.ControlModifier)
    assert not saved and not controller.pending
    qtbot.keyClick(window.editor, Qt.Key.Key_Escape)
    controller.drain()
    qtbot.keyClick(window.editor, Qt.Key.Key_S, modifier=Qt.KeyboardModifier.ControlModifier)
    controller.drain()
    assert saved == [True] and target.exists()
    assert not window.checkpoints.needs_close_confirmation(window.current_workspace_snapshot())
    window.close()


def test_a4_drag_updates_mm_offsets_once_with_undo_cancel_and_stale_guard(
    qtbot, tmp_path, synthetic_card
):
    from cardprint.geometry import position_group

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.tabs.setCurrentIndex(1)
    view = window.preview
    qtbot.waitUntil(view.isVisible)
    view.zoom(1.5)
    view.horizontalScrollBar().setValue(view.horizontalScrollBar().value() + 7)
    view.verticalScrollBar().setValue(view.verticalScrollBar().value() + 11)
    original = window.current_layout()
    depth = window.history.undo_depth
    card = window.cards["front"]
    revision = card.revision
    p = window.sheet.placements[0]
    point = QPointF(p.x_mm + p.width_mm / 2, p.y_mm + p.height_mm / 2)
    start = view.mapFromScene(point)
    dest = view.mapFromScene(point + QPointF(12, -8))
    delta = view.mapToScene(dest) - view.mapToScene(start)
    expected = position_group({"front": (p.width_mm, p.height_mm)}, original, delta.x(), delta.y())
    # Queue an old preview result before beginning the gesture.
    window.refresh_sheet()
    assert len(controller.pending) == 1
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    assert view.is_layout_dragging and window.is_drafting()
    assert window.sheet is None and not window.pdf_button.isEnabled()
    controller.complete_at(0)
    assert window.sheet is None  # Late result must not restore export or replace the drag.
    qtbot.mouseMove(view.viewport(), dest)
    assert window.offset_x.value() == expected.offset_x_mm
    assert window.offset_y.value() == expected.offset_y_mm
    assert window.current_layout() == original  # Live controls remain a draft.
    assert window.history.undo_depth == depth and not controller.pending
    assert view.card_items["front"].pos().x() == pytest.approx(p.x_mm + expected.offset_x_mm)
    scale = view.transform().m11()
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=dest)
    assert window.history.undo_depth == depth + 1
    controller.drain()
    assert window.current_layout() == expected and window.sheet is not None
    assert view.transform().m11() == pytest.approx(scale)  # Refresh preserves zoom.
    assert card.revision == revision  # Layout movement never reprocesses source pixels.
    window.undo()
    controller.drain()
    assert window.current_layout() == original
    window.redo()
    controller.drain()
    assert window.current_layout() == expected
    # Escape restores both controls and graphics, adding no history step.
    p = window.sheet.placements[0]
    start = view.mapFromScene(QPointF(p.x_mm + 20, p.y_mm + 20))
    dest = start + view.mapFromScene(QPointF(5, 4)) - view.mapFromScene(QPointF(0, 0))
    depth = window.history.undo_depth
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view.viewport(), dest)
    qtbot.keyClick(view, Qt.Key.Key_Escape)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=dest)
    controller.drain()
    assert window.current_layout() == expected and window.history.undo_depth == depth
    assert window.pdf_button.isEnabled() and not view.is_layout_dragging
    window.close()


def test_a4_drag_snaps_clamps_and_cancels_on_layout_change(qtbot, tmp_path, synthetic_card):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.tabs.setCurrentIndex(1)
    view = window.preview
    view.zoom(2)
    window.offset_x.setValue(3)
    window.offset_y.setValue(3)
    controller.drain()
    p = window.sheet.placements[0]
    point = QPointF(p.x_mm + 25, p.y_mm + 25)
    start = view.mapFromScene(point)
    near_centre = view.mapFromScene(point - QPointF(3, 3))
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view.viewport(), near_centre)
    assert view.sheet_layout.offset_x_mm == view.sheet_layout.offset_y_mm == 0
    # Use direct Qt events for an off-viewport drag, as under a native mouse grab.
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent

    far = QPointF(start.x() + 3000, start.y() + 3000)
    QApplication.sendEvent(
        view.viewport(),
        QMouseEvent(
            QEvent.Type.MouseMove,
            far,
            far,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    for card in view.placements:
        assert card.x_mm >= 10 and card.y_mm >= 10
        assert card.x_mm + card.width_mm <= 200 + 1e-7
        assert card.y_mm + card.height_mm <= 287 + 1e-7
    assert not controller.pending
    # An independent layout change aborts the gesture instead of keeping partial offsets.
    depth = window.history.undo_depth
    window.gap.setValue(22)
    assert not view.is_layout_dragging
    assert window.offset_x.value() == window.offset_y.value() == 3
    assert window.history.undo_depth == depth + 1
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=near_centre)
    controller.drain()
    assert window.current_layout().gap_mm == 22 and window.sheet is not None
    window.close()


def test_a4_guides_are_view_only_crop_marks_undo_and_captured_export(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    from cardprint.geometry import crop_marks

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.tabs.setCurrentIndex(1)
    snapshot = window.current_workspace_snapshot()
    depth = window.history.undo_depth
    sheet = window.sheet
    window.rulers_toggle.setChecked(False)
    window.guides_toggle.setChecked(False)
    assert not window.preview.rulers_visible and not window.preview.guides_visible
    assert window.current_workspace_snapshot() == snapshot
    assert window.history.undo_depth == depth and window.sheet is sheet
    window.crop_marks_toggle.setChecked(True)
    controller.drain()
    assert window.sheet.crop_marks and len(window.preview.mark_items) == 8
    assert window.history.undo_depth == depth + 1
    window.undo()
    controller.drain()
    assert not window.crop_marks_toggle.isChecked() and not window.sheet.crop_marks
    assert not window.preview.mark_items
    window.redo()
    controller.drain()
    target = tmp_path / "captured-marks.pdf"

    def dialog(*args, **kwargs):
        window.crop_marks_toggle.setChecked(False)
        return str(target), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", dialog)
    window.save("pdf")
    controller.drain()
    with pymupdf.open(target) as pdf:
        marks = [d for d in pdf[0].get_drawings() if d["items"][0][0] == "l"]
        assert len(marks) == 8  # Snapshot captured the enabled option before the dialog.
    assert not window.sheet.crop_marks
    assert window.checkpoints.is_last_export_stale(window.current_workspace_snapshot())
    # At zero margin on the sheet edge, unsafe marks are omitted, export stays available.
    window.margin.setValue(0)
    window.offset_x.setValue(-(210 - 85.6) / 2)
    window.crop_marks_toggle.setChecked(True)
    controller.drain()
    omitted = crop_marks(window.sheet.placements)
    assert omitted.omitted > 0 and omitted.warning in window.layout_message.text()
    assert len(window.preview.mark_items) == len(omitted.segments)
    assert window.pdf_button.isEnabled()
    window.close()


def test_a4_text_click_to_place_watermark_date_capture_and_export(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    from datetime import date

    errors: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda parent, title, msg: errors.append((title, msg))
    )
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.tabs.setCurrentIndex(1)
    QApplication.processEvents()
    assert window.text_group.isVisible()

    # Click-to-place text on A4 sheet via toolbar toggle + viewport click.
    qtbot.mouseClick(window.add_text_button, Qt.MouseButton.LeftButton)
    assert window.preview.placing_text
    assert not window.pdf_button.isEnabled()
    pos = window.preview.mapFromScene(QPointF(105.0, 35.0))
    qtbot.mouseClick(window.preview.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    controller.drain()
    assert len(window.annotations) == 1
    assert not window.preview.placing_text
    assert window.preview.selected_annotation_id == window.annotations[0].id
    assert window.annotations[0].id in window.preview.annotation_items
    assert "Копия верна" in window.text_content.toPlainText()

    # Edit text, font, align, size, angle, opacity, and color via inspector controls.
    window.text_content.setPlainText("Для предъявления\nЛист 1")
    window._flush_text_history()
    window.text_font.setCurrentIndex(window.text_font.findData("serif"))
    window.text_align.setCurrentIndex(window.text_align.findData("center"))
    window.text_size.setValue(18.0)
    window.text_angle.setValue(-12.0)
    window.text_opacity.setValue(75.0)
    window.set_annotation_color("#1d4ed8")
    controller.drain()

    edited = window.annotations[0]
    assert edited.text == "Для предъявления\nЛист 1"
    assert edited.font_family == "serif"
    assert edited.align == "center"
    assert edited.font_size_pt == 18.0
    assert edited.angle_deg == -12.0
    assert edited.opacity == pytest.approx(0.75)
    assert edited.color_hex == "#1d4ed8"

    # Watermark preset captures date once at insertion time even if date advances later.
    current_day = date(2026, 11, 27)
    window._date_provider = lambda: current_day
    qtbot.mouseClick(window.watermark_button, Qt.MouseButton.LeftButton)
    controller.drain()
    assert len(window.annotations) == 2
    wm = window.annotations[1]
    assert wm.is_watermark
    assert "27.11.2026" in wm.text
    current_day = date(2026, 11, 28)
    assert "27.11.2026" in window.annotations[1].text and "28.11.2026" not in wm.text

    # Export PDF & PNG: selectable Cyrillic text + watermark date preserved in both outputs.
    assert window.sheet is not None
    assert not errors
    out_pdf = tmp_path / "with_text.pdf"
    out_png = tmp_path / "with_text.png"
    for kind, target in (("pdf", out_pdf), ("png", out_png)):
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, p=target, **kw: (str(p), ""))
        assert window.save(kind)
        controller.drain()
    assert not errors

    with pymupdf.open(out_pdf) as doc:
        text = doc[0].get_text()
        assert "Для предъявления" in text
        assert "Лист 1" in text
        assert "27.11.2026" in text
    assert out_png.exists()
    with Image.open(out_png) as png_img:
        assert png_img.getpixel((0, 0)) == (255, 255, 255)
    window.close()


def test_a4_text_drag_double_click_delete_undo_redo_and_bounds_blocking(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.tabs.setCurrentIndex(1)
    window.preview.fit_image()
    QApplication.processEvents()

    ann = window.place_text_at(45.0, 50.0)
    assert ann is not None
    controller.drain()
    orig_x, orig_y = window.annotations[0].x_mm, window.annotations[0].y_mm
    depth_before_drag = window.history.undo_depth

    # Drag text annotation interactively by +25 mm X, +30 mm Y -> pushes 1 Undo step.
    lay = window.preview.annotation_layouts[ann.id]
    cx = (lay.bounds_mm[0] + lay.bounds_mm[2]) / 2
    cy = (lay.bounds_mm[1] + lay.bounds_mm[3]) / 2
    start_vp = window.preview.mapFromScene(QPointF(cx, cy))
    end_vp = window.preview.mapFromScene(QPointF(cx + 25.0, cy + 30.0))

    qtbot.mousePress(window.preview.viewport(), Qt.MouseButton.LeftButton, pos=start_vp)
    assert window.preview.is_text_dragging
    assert window.is_drafting() and not window.pdf_button.isEnabled()
    qtbot.mouseMove(window.preview.viewport(), end_vp)
    qtbot.mouseRelease(window.preview.viewport(), Qt.MouseButton.LeftButton, pos=end_vp)
    controller.drain()

    moved_x, moved_y = window.annotations[0].x_mm, window.annotations[0].y_mm
    assert moved_x == pytest.approx(orig_x + 25.0, abs=1.5)
    assert moved_y == pytest.approx(orig_y + 30.0, abs=1.5)
    assert window.history.undo_depth == depth_before_drag + 1
    assert window.pdf_button.isEnabled()

    # Undo/Redo restores and re-applies moved position cleanly.
    window.undo()
    controller.drain()
    assert window.annotations[0].x_mm == pytest.approx(orig_x, abs=0.05)
    window.redo()
    controller.drain()
    assert window.annotations[0].x_mm == pytest.approx(moved_x, abs=0.05)

    # Double-clicking the annotation selects it and focuses right-panel text editor.
    lay2 = window.preview.annotation_layouts[ann.id]
    cx2 = (lay2.bounds_mm[0] + lay2.bounds_mm[2]) / 2
    cy2 = (lay2.bounds_mm[1] + lay2.bounds_mm[3]) / 2
    dbl_pos = window.preview.mapFromScene(QPointF(cx2, cy2))
    qtbot.mouseDClick(window.preview.viewport(), Qt.MouseButton.LeftButton, pos=dbl_pos)
    assert window.text_content.hasFocus()

    # Making an annotation go out of A4 bounds blocks export cleanly until fixed or undone.
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    window.text_size.setValue(96.0)
    window.text_content.setPlainText("Очень длинная строка текста выходящая за лист")
    window._flush_text_history()
    controller.drain()
    assert window.sheet is None
    assert not window.pdf_button.isEnabled()
    assert "выходит за пределы" in window.layout_message.text()
    assert not window.save("pdf")
    assert warnings

    # Undo back to valid state re-enables export.
    window.undo()
    window.undo()
    controller.drain()
    assert window.sheet is not None and window.pdf_button.isEnabled()

    # Pressing Delete while SheetView has focus deletes the selected annotation; Undo restores it.
    window.preview.setFocus()
    qtbot.keyClick(window.preview, Qt.Key.Key_Delete)
    controller.drain()
    assert not window.annotations
    window.undo()
    controller.drain()
    assert len(window.annotations) == 1
    window.close()


def test_text_inspector_retains_native_typing_shortcuts(qtbot, tmp_path, synthetic_card):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.tabs.setCurrentIndex(1)
    ann = window.place_text_at(40.0, 40.0)
    assert ann is not None
    controller.drain()
    depth_after_place = window.history.undo_depth

    window.text_content.setFocus()
    qtbot.waitUntil(window.text_content.hasFocus, timeout=2000)
    # Type via Qt key events inside QPlainTextEdit and invoke Ctrl+Z / Delete natively.
    qtbot.keyClicks(window.text_content, " 123")
    window._shortcut_undo()
    qtbot.keyClick(window.text_content, Qt.Key.Key_Delete)

    # Selected annotation was NOT deleted and workspace Undo stack was NOT popped.
    assert len(window.annotations) == 1
    assert window.history.undo_depth >= depth_after_place
    window.close()


class DummyPdfWorkspace(PdfWorkspaceBase):
    """Minimal Mode 2 test double verifying shell routing, state isolation, and shared guards."""

    mode_label = "Редактор PDF"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.activated_count = 0
        self.deactivated_count = 0
        self.open_count = 0
        self.save_count = 0
        self.escape_count = 0
        self.dropped_paths: list = []
        self.selected_page = 0
        self.zoom_factor = 1.0
        self.undo_stack: list[str] = []
        self.redo_stack: list[str] = []
        self.saved_index = 0
        self.source_path = None
        self.last_saved_path = None

    def on_activated(self) -> None:
        self.activated_count += 1

    def on_deactivated(self) -> None:
        self.deactivated_count += 1

    def open_document(self) -> None:
        self.open_count += 1
        self.stateChanged.emit()

    def register_source(self, path) -> None:
        self.source_path = path
        if self.host is not None:
            self.host.register_original(path)
        self.stateChanged.emit()

    def push_edit(self, label: str) -> None:
        self.undo_stack.append(label)
        self.redo_stack.clear()
        self.stateChanged.emit()

    def can_save(self) -> bool:
        return len(self.undo_stack) > self.saved_index

    def save_document(self, *, close_on_success: bool = False) -> bool:
        if self.host is None or not self.can_save():
            return False
        extra = (self.source_path,) if self.source_path is not None else ()
        selection = self.host.select_and_guard_save_target(
            title="Сохранить новый PDF",
            default_name="Редактированный.pdf",
            file_filter="PDF (*.pdf)",
            suffix=".pdf",
            extra_protected_paths=extra,
        )
        if selection is None:
            return False
        target, overwrite = selection
        payload = ("EDIT:" + "|".join(self.undo_stack)).encode("utf-8")
        atomic_write_file(
            target,
            lambda staging: staging.write_bytes(payload),
            overwrite=overwrite,
            original_guard=self.host.original_guard,
        )
        self.saved_index = len(self.undo_stack)
        self.last_saved_path = target
        self.save_count += 1
        self.stateChanged.emit()
        if close_on_success:
            self.host._pending_close_after_export = True
            self.host.finish_workspace_export_close()
        return True

    def can_undo(self) -> bool:
        return bool(self.undo_stack)

    def undo_label(self) -> str | None:
        return self.undo_stack[-1] if self.undo_stack else None

    def undo(self) -> None:
        if not self.undo_stack:
            return
        self.redo_stack.append(self.undo_stack.pop())
        self.stateChanged.emit()

    def can_redo(self) -> bool:
        return bool(self.redo_stack)

    def redo_label(self) -> str | None:
        return self.redo_stack[-1] if self.redo_stack else None

    def redo(self) -> None:
        if not self.redo_stack:
            return
        self.undo_stack.append(self.redo_stack.pop())
        self.stateChanged.emit()

    def is_dirty(self) -> bool:
        return len(self.undo_stack) != self.saved_index

    def handle_dropped_urls(self, urls: list[QUrl]) -> None:
        self.dropped_paths.extend(u.toLocalFile() for u in urls if u.isLocalFile())
        self.stateChanged.emit()

    def handle_escape(self) -> bool:
        self.escape_count += 1
        return True


def test_dual_mode_shell_defaults_to_cards_and_keeps_pdf_placeholder_disabled(qtbot, tmp_path):
    from cardprint.ui.pdf_view import PdfEditorWidget

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()

    assert isinstance(window.workspace_stack, QStackedWidget)
    assert window.workspace_stack.count() == 2
    assert window.workspace_stack.currentIndex() == 0
    assert window.active_mode == MODE_CARDS

    # Default Mode 2 mounts PdfEditorWidget cleanly while keeping Mode 1 active and sole primary CTA.
    assert window.cards_mode_button.isEnabled()
    assert window.cards_mode_button.isChecked()
    assert window.pdf_mode_button.isCheckable()
    assert window.pdf_mode_button.isEnabled()
    assert isinstance(window.pdf_workspace, PdfEditorWidget)
    assert not window.pdf_workspace.is_placeholder

    primary_buttons = [
        btn for btn in window.findChildren(QPushButton) if btn.property("variant") == "primary"
    ]
    assert primary_buttons == [window.pdf_button]
    assert window.preview_nav_button.isVisible()
    assert window.png_button.isVisible()

    # Explicitly mounting PdfPlaceholderWorkspace keeps Mode 2 disabled as a development placeholder.
    window.set_pdf_workspace(window.pdf_placeholder)
    assert not window.pdf_mode_button.isEnabled()
    assert "в разработке" in window.pdf_mode_button.text().lower()
    assert isinstance(window.pdf_workspace, PdfPlaceholderWorkspace)
    assert window.pdf_workspace.is_placeholder
    assert not window.pdf_workspace.isEnabled()
    assert not window.set_mode(MODE_PDF)
    assert window.active_mode == MODE_CARDS
    assert window.workspace_stack.currentIndex() == 0
    assert window.cards_mode_button.isChecked()
    assert "в разработке" in window.statusBar().currentMessage().lower()

    pdf_file = tmp_path / "sample.pdf"
    _make_multipage_pdf(pdf_file, pages=1)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(pdf_file))])
    enter, drop = _dispatch_drop(window.pdf_placeholder, mime)
    assert not enter.isAccepted() and not drop.isAccepted()

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_dual_mode_switching_preserves_state_zoom_selection_undo_and_routes_actions(
    qtbot, tmp_path, synthetic_card
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    pdf_ws = DummyPdfWorkspace(window)
    window.set_pdf_workspace(pdf_ws)
    assert window.pdf_mode_button.isEnabled()

    # Build Mode 1 state: custom side radius, A4 text annotation, zoom/pan, and Undo history.
    window.radius.setValue(4.0)
    ann = window.place_text_at(60.0, 60.0)
    assert ann is not None
    controller.drain()
    window.editor.zoom(1.6)
    window.preview.zoom(1.4)
    editor_scale_before = window.editor.transform().m11()
    preview_scale_before = window.preview.transform().m11()
    cards_depth_before = window.history.undo_depth
    front_card_before = window.cards["front"]
    window.tabs.setCurrentIndex(0)

    # Switch to Mode 2 via segmented switcher click.
    qtbot.mouseClick(window.pdf_mode_button, Qt.MouseButton.LeftButton)
    assert window.active_mode == MODE_PDF
    assert window.workspace_stack.currentIndex() == 1
    assert pdf_ws.activated_count == 1
    assert window.add_button.text() == "Открыть PDF"
    assert window.add_button.isEnabled()
    assert not window.preview_nav_button.isVisible()
    assert not window.png_button.isVisible()
    assert window.pdf_button.text() == "Сохранить новый PDF"
    assert not window.pdf_button.isEnabled()
    assert not window.undo_button.isEnabled()

    # Background Mode 1 sheet invalidation/refresh must NOT clobber Mode 2 toolbar state.
    pdf_ws.push_edit("Текст PDF")
    assert window.pdf_button.isEnabled()
    window.invalidate_sheet()
    assert window.pdf_button.isEnabled()
    window.refresh_sheet()
    controller.drain()
    assert window.pdf_button.isEnabled()
    assert not window.png_button.isVisible()

    # Preserve Mode 2 zoom, selection, and Undo stack across actions & shortcuts.
    pdf_ws.selected_page = 2
    pdf_ws.zoom_factor = 1.75
    pdf_ws.setFocus()
    qtbot.keyClick(pdf_ws, Qt.Key.Key_O, modifier=Qt.KeyboardModifier.ControlModifier)
    assert pdf_ws.open_count == 1
    window._shortcut_undo()
    assert pdf_ws.undo_stack == []
    assert not window.undo_button.isEnabled() and window.redo_button.isEnabled()
    window._shortcut_redo()
    assert pdf_ws.undo_stack == ["Текст PDF"]
    qtbot.keyClick(pdf_ws, Qt.Key.Key_Escape)
    assert pdf_ws.escape_count == 1

    # Drag-and-drop while in Mode 2 routes strictly to pdf_workspace, not Mode 1 sources list.
    sources_before = window.sources.count()
    drop_pdf = tmp_path / "mode2_drop.pdf"
    _make_multipage_pdf(drop_pdf, pages=1)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(drop_pdf))])
    _dispatch_drop(window, mime)
    assert pdf_ws.dropped_paths == [str(drop_pdf)]
    assert window.sources.count() == sources_before

    # Switch back to Mode 1 and confirm Mode 1 & Mode 2 state/zoom/selection/Undo survived.
    qtbot.mouseClick(window.cards_mode_button, Qt.MouseButton.LeftButton)
    assert window.active_mode == MODE_CARDS
    assert pdf_ws.deactivated_count == 1
    assert window.workspace_stack.currentIndex() == 0
    assert window.cards["front"] is front_card_before
    assert window.cards["front"].radius == 4.0
    assert len(window.annotations) == 1
    assert window.history.undo_depth == cards_depth_before
    assert window.editor.transform().m11() == pytest.approx(editor_scale_before)
    assert window.preview.transform().m11() == pytest.approx(preview_scale_before)
    assert window.undo_button.isEnabled()
    assert window.preview_nav_button.isVisible() and window.png_button.isVisible()

    # Switch once more to Mode 2 and confirm its state stayed intact.
    assert window.set_mode(MODE_PDF)
    assert pdf_ws.selected_page == 2
    assert pdf_ws.zoom_factor == pytest.approx(1.75)
    assert pdf_ws.undo_stack == ["Текст PDF"]
    window.close()


def test_dual_mode_shared_original_guard_and_dirty_close_guard(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    errors: list[str] = []
    questions: list[str] = []
    seen_texts: list[str] = []
    chosen_btn = {}
    choices = ["Отмена", "Сохранить PDF", "Сохранить PDF"]

    def fake_exec(box):
        seen_texts.append(box.text())
        pick = choices.pop(0) if choices else "Выйти без сохранения"
        for btn in box.buttons():
            if btn.text() == pick:
                chosen_btn[id(box)] = btn
                break
        return 0

    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *a: (questions.append(a[-2]), QMessageBox.StandardButton.Yes)[1],
    )
    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: chosen_btn.get(id(box)))
    monkeypatch.setattr(MainWindow, "_prompt_unsaved_changes", REAL_PROMPT_UNSAVED)

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    mode1_pdf = tmp_path / "mode1_import.pdf"
    _make_multipage_pdf(mode1_pdf, pages=1)
    window.import_paths([mode1_pdf])

    def _pdf_imported():
        controller.drain()
        return window.sources.count() == 2 and not window.tasks

    qtbot.waitUntil(_pdf_imported, timeout=15000)

    pdf_original = tmp_path / "source_doc.pdf"
    _make_multipage_pdf(pdf_original, pages=1)

    pdf_ws = DummyPdfWorkspace(window)
    window.set_pdf_workspace(pdf_ws)
    pdf_ws.register_source(pdf_original)
    pdf_ws.push_edit("Добавлен текст")

    # 1. Shared original guard blocks Mode 2 from overwriting Mode 1's imported PDF without overwrite prompt.
    assert window.set_mode(MODE_PDF)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(mode1_pdf), ""))
    assert not pdf_ws.save_document()
    assert errors and not questions

    # 2. Shared original guard blocks Mode 1 from overwriting Mode 2's registered original.
    errors.clear()
    assert window.set_mode(MODE_CARDS)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(pdf_original), ""))
    assert window.save("pdf")
    controller.drain()
    assert errors and not questions

    # 3. Close guard when BOTH workspaces are dirty: saving Mode 1 keeps window open while Mode 2 stays dirty.
    window.close()
    assert not window._closed
    assert "Карточки на A4" in seen_texts[-1] and "Редактор PDF" in seen_texts[-1]

    cards_out = tmp_path / "cards_out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(cards_out), ""))
    window.close()
    controller.drain()
    assert cards_out.exists()
    assert not window.is_cards_dirty()
    assert window.is_pdf_workspace_dirty()
    assert not window._closed  # Must NOT close while Mode 2 still has unsaved changes.

    # Now only Mode 2 is dirty: saving an existing non-original file confirms replacement and closes cleanly.
    pdf_out = tmp_path / "pdf_out.pdf"
    pdf_out.write_bytes(b"old-output")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(pdf_out), ""))
    window.close()
    assert questions  # Confirmed replacement of non-original existing file.
    assert (
        pdf_out.read_bytes()
        == b"EDIT:\xd0\x94\xd0\xbe\xd0\xb1\xd0\xb0\xd0\xb2\xd0\xbb\xd0\xb5\xd0\xbd \xd1\x82\xd0\xb5\xd0\xba\xd1\x81\xd1\x82"
    )
    assert window._closed


def test_pdf_editor_ui_open_add_cyrillic_text_style_undo_redo_and_export(
    qtbot, tmp_path, monkeypatch
):
    from cardprint.ui.pdf_view import PdfEditorWidget

    errors: list[str] = []
    questions: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *a: (questions.append(a[-2]), QMessageBox.StandardButton.Yes)[1],
    )

    src_pdf = tmp_path / "vector_two.pdf"
    _make_multipage_pdf(src_pdf, pages=2)

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    assert isinstance(window.pdf_workspace, PdfEditorWidget)
    pdf_ws = window.pdf_workspace
    qtbot.mouseClick(window.pdf_mode_button, Qt.MouseButton.LeftButton)
    assert window.active_mode == MODE_PDF

    # Open PDF via drag-and-drop onto the window in Mode 2; verify lazy thumbnails + page 1 render.
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(src_pdf))])
    _dispatch_drop(window, mime)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.session is not None
            and pdf_ws.pages_list.count() == 2
            and not pdf_ws.pages_list.item(0).icon().isNull()
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )
    assert pdf_ws.page_count_label.text() == "Страниц: 2"
    assert window.sources.count() == 0

    # Switch to page 2 and place a Cyrillic text box using the «Текст» tool + canvas click.
    pdf_ws.pages_list.setCurrentRow(1)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.current_page_id == pdf_ws.session.pages[1].page_id
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )
    qtbot.mouseClick(pdf_ws.text_tool_button, Qt.MouseButton.LeftButton)
    assert pdf_ws.canvas.tool_mode == "text"
    click_pos = pdf_ws.canvas.mapFromScene(QPointF(80.0, 120.0))
    qtbot.mouseClick(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=click_pos)

    page2 = pdf_ws._current_page()
    assert page2 is not None and len(page2.overlays) == 1
    assert pdf_ws.canvas.tool_mode == "select"
    ov_id = page2.overlays[0].id
    assert pdf_ws.canvas.selected_overlay_id == ov_id
    assert window.undo_button.isEnabled()

    # Edit text inside text_edit and verify native typing Ctrl+Z / Delete do not affect Mode 2 Undo.
    depth_after_place = pdf_ws.history.undo_depth
    pdf_ws.text_edit.setFocus()
    qtbot.waitUntil(pdf_ws.text_edit.hasFocus, timeout=2000)
    qtbot.keyClicks(pdf_ws.text_edit, " ABC")
    window._shortcut_undo()
    qtbot.keyClick(pdf_ws.text_edit, Qt.Key.Key_Delete)
    assert len(pdf_ws._current_page().overlays) == 1
    assert pdf_ws.history.undo_depth >= depth_after_place

    pdf_ws.text_edit.setPlainText("Кириллица ЇїЄєҐґ №5")
    pdf_ws._flush_text_history()
    pdf_ws.font_combo.setCurrentIndex(pdf_ws.font_combo.findData("serif"))
    pdf_ws.align_combo.setCurrentIndex(pdf_ws.align_combo.findData("center"))
    pdf_ws.size_spin.setValue(15.0)
    pdf_ws.opacity_spin.setValue(80.0)
    pdf_ws.set_overlay_color("#1d4ed8")

    # Undo & Redo work cleanly through Mode 2 toolbar buttons.
    qtbot.mouseClick(window.undo_button, Qt.MouseButton.LeftButton)
    assert pdf_ws._current_page().overlays[0].color_hex == "#111827"
    qtbot.mouseClick(window.redo_button, Qt.MouseButton.LeftButton)
    edited = pdf_ws._current_page().overlays[0]
    assert edited.text == "Кириллица ЇїЄєҐґ №5"
    assert edited.font_family == "serif"
    assert edited.align == "center"
    assert edited.font_size_pt == 15.0
    assert edited.opacity == pytest.approx(0.8)
    assert edited.color_hex == "#1d4ed8"
    assert pdf_ws.is_dirty()

    # Exporting over the opened original PDF is blocked by the shared T-21 guard without prompt.
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(src_pdf), ""))
    window.pdf_button.click()
    qtbot.waitUntil(lambda: not window.tasks, timeout=20000)
    assert errors and not questions

    # Exporting to an existing non-original file confirms replacement and writes vector Cyrillic PDF.
    out_pdf = tmp_path / "edited_from_ui.pdf"
    out_pdf.write_bytes(b"old-content")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pdf), ""))
    window.pdf_button.click()
    qtbot.waitUntil(
        lambda: pdf_ws.last_exported_path == out_pdf and not window.tasks, timeout=20000
    )
    assert questions
    assert not pdf_ws.is_dirty()
    assert pdf_ws.open_exported_button.isVisible()
    assert pdf_ws.open_exported_button.text() == "Открыть сохранённый файл"

    with pymupdf.open(out_pdf) as doc:
        assert doc.page_count == 2
        text_p2 = doc[1].get_text()
        assert "CARD 2" in text_p2
        assert "Кириллица ЇїЄєҐґ №5" in text_p2

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_pdf_editor_ui_hit_test_drag_resize_rotated_cropped_zoom_and_text_fit_error(
    qtbot, tmp_path, monkeypatch
):
    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))

    # Rotated 90° page with nonzero CropBox and MediaBox.
    src_pdf = tmp_path / "rot_crop.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=600)
    page.set_mediabox(pymupdf.Rect(0, 0, 400, 600))
    page.set_cropbox(pymupdf.Rect(50, 40, 350, 520))
    page.set_rotation(90)
    doc.save(src_pdf)
    doc.close()

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    assert window.set_mode(MODE_PDF)
    pdf_ws = window.pdf_workspace
    pdf_ws.resize(1100, 700)
    QApplication.processEvents()

    assert pdf_ws.open_pdf(src_pdf, force=True)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.session is not None
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )

    # Zoom canvas and place upright text via viewport click.
    pdf_ws.canvas.zoom(1.5)
    zoom_before = pdf_ws.canvas.zoom_factor
    placed = pdf_ws.place_text_at(60.0, 260.0, text="ТЕСТ поворот")
    assert placed is not None
    assert placed.rotation_deg == 90

    # Hit-test body at viewport center of overlay, drag to move -> 1 Undo step + preserved zoom.
    page_state = pdf_ws._current_page()
    disp_rect = page_state.adapter.unrotated_to_display_rect(
        (placed.x_pt, placed.y_pt, placed.x_pt + placed.width_pt, placed.y_pt + placed.height_pt)
    )
    center_unrot = page_state.adapter.display_to_unrotated_point(
        ((disp_rect[0] + disp_rect[2]) / 2, (disp_rect[1] + disp_rect[3]) / 2)
    )
    start_vp = pdf_ws.canvas.mapFromScene(QPointF(*center_unrot))
    dest_vp = start_vp + QPoint(36, 24)
    depth_before_move = pdf_ws.history.undo_depth

    qtbot.mousePress(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=start_vp)
    qtbot.mouseMove(pdf_ws.canvas.viewport(), dest_vp)
    assert pdf_ws.canvas.is_dragging
    qtbot.mouseRelease(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=dest_vp)

    moved = pdf_ws._current_page().overlays[0]
    assert pdf_ws.history.undo_depth == depth_before_move + 1
    assert (moved.x_pt, moved.y_pt) != (placed.x_pt, placed.y_pt)
    assert pdf_ws.canvas.zoom_factor == pytest.approx(zoom_before)

    # Drag resize handle via Qt mouse events -> changes box size + undoable.
    handle_vp = pdf_ws.canvas.overlay_resize_handle_viewport_pos(moved.id)
    assert handle_vp is not None
    handle_pt = handle_vp.toPoint()
    resize_dest = handle_pt + QPoint(40, 20)
    qtbot.mousePress(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=handle_pt)
    qtbot.mouseMove(pdf_ws.canvas.viewport(), resize_dest)
    qtbot.mouseRelease(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=resize_dest)

    resized = pdf_ws._current_page().overlays[0]
    assert (resized.width_pt, resized.height_pt) != (moved.width_pt, moved.height_pt)

    # Trigger text-fit overflow at huge size: save is blocked cleanly until undone.
    pdf_ws.size_spin.setValue(72.0)
    pdf_ws.text_edit.setPlainText("Длинный не влезающий заголовок на несколько строк")
    pdf_ws._flush_text_history()
    assert not pdf_ws.can_save()
    assert not window.pdf_button.isEnabled()
    assert pdf_ws.overlay_error_label.isVisible()
    assert not pdf_ws.save_document()
    assert errors

    # Undo twice back to valid resized overlay and export rotated PDF.
    pdf_ws.undo()
    pdf_ws.undo()
    assert pdf_ws.can_save() and not pdf_ws.overlay_error_label.isVisible()
    valid_ov = pdf_ws._current_page().overlays[0]
    expected_disp = pdf_ws._current_page().adapter.unrotated_to_display_rect(
        (
            valid_ov.x_pt,
            valid_ov.y_pt,
            valid_ov.x_pt + valid_ov.width_pt,
            valid_ov.y_pt + valid_ov.height_pt,
        )
    )

    out_pdf = tmp_path / "rot_crop_edited.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pdf), ""))
    assert pdf_ws.save_document()
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)

    with pymupdf.open(out_pdf) as out_doc:
        p = out_doc[0]
        assert p.rotation == 90
        assert "ТЕСТ поворот" in p.get_text()
        pix = p.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        ys, xs = np.where(arr.mean(axis=2) < 200)
        assert len(xs) > 0
        assert expected_disp[0] - 2 <= int(xs.min())
        assert int(xs.max()) <= expected_disp[2] + 2
        assert expected_disp[1] - 2 <= int(ys.min())
        assert int(ys.max()) <= expected_disp[3] + 2

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_pdf_editor_ui_stale_results_document_replacement_mode_switch_and_save_cancel_failure(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    from cardprint.pdf_worker import (
        InspectPdfDetailedRequest,
        RenderEditorPageRequest,
        ThumbnailBatchRequest,
    )

    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)

    doc_a = tmp_path / "doc_a.pdf"
    doc_b = tmp_path / "doc_b.pdf"
    _make_multipage_pdf(doc_a, pages=2)
    _make_multipage_pdf(doc_b, pages=1)

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)

    # Intercept Mode 2's submit_pdf calls deterministically so we can deliver stale results out of order.
    queued_pdf: list[tuple[object, object, object]] = []

    def fake_submit_pdf(
        req, success, error=None, *, coalesce_key=None, cancelled=None, is_export=False
    ):
        queued_pdf.append((req, success, error or window.show_error))
        return None

    monkeypatch.setattr(window, "submit_pdf", fake_submit_pdf)

    assert window.set_mode(MODE_PDF)
    pdf_ws = window.pdf_workspace

    # 1. Start opening Doc A; complete fingerprint + inspect, leaving Doc A's render + thumbs pending.
    assert pdf_ws.open_pdf(doc_a, force=True)
    controller.drain()
    assert len(queued_pdf) == 1 and isinstance(queued_pdf[0][0], InspectPdfDetailedRequest)
    inspect_req_a, on_ok_a, _ = queued_pdf.pop(0)
    info_a = window.pdf_worker.inspect_pdf_detailed(doc_a)
    on_ok_a(info_a)
    sess_a = pdf_ws.session
    assert sess_a is not None
    pending_a = list(queued_pdf)
    queued_pdf.clear()
    assert any(isinstance(r, RenderEditorPageRequest) for r, _, _ in pending_a)
    assert any(isinstance(r, ThumbnailBatchRequest) for r, _, _ in pending_a)

    # 2. Replace with Doc B before Doc A's render completes, then complete Doc B cleanly.
    assert pdf_ws.open_pdf(doc_b, force=True)
    controller.drain()
    assert len(queued_pdf) == 1 and isinstance(queued_pdf[0][0], InspectPdfDetailedRequest)
    _, on_ok_b, _ = queued_pdf.pop(0)
    on_ok_b(window.pdf_worker.inspect_pdf_detailed(doc_b))
    sess_b = pdf_ws.session
    assert sess_b is not None and sess_b.session_generation > sess_a.session_generation
    for req, ok_cb, _ in queued_pdf:
        if isinstance(req, ThumbnailBatchRequest):
            ok_cb(
                window.pdf_worker.render_thumbnail_batch(
                    req.path, req.start_page, req.count, req.max_width, req.max_height
                )
            )
        elif isinstance(req, RenderEditorPageRequest):
            ok_cb(
                window.pdf_worker.render_editor_page(
                    req.path, req.page, scale=req.scale, extra_turns=req.extra_turns
                )
            )
    queued_pdf.clear()
    img_b = pdf_ws._page_images.get((sess_b.pages[0].page_id, 0))

    # 3. Late success AND late error from Doc A must be completely ignored without modifying Doc B or alerting.
    for req_a, ok_a, err_a in pending_a:
        if isinstance(req_a, RenderEditorPageRequest):
            stale_img = window.pdf_worker.render_editor_page(
                req_a.path, req_a.page, scale=req_a.scale
            )
            ok_a(stale_img)
            err_a("Устаревшая ошибка A")
    assert pdf_ws.session is sess_b
    assert not errors
    assert pdf_ws._page_images.get((sess_b.pages[0].page_id, 0)) is img_b

    # 4. Mode switching while both Mode 1 and Mode 2 are dirty preserves state, zoom, selection, and Undo.
    pdf_ws.canvas.zoom(1.4)
    pdf_zoom = pdf_ws.canvas.zoom_factor
    placed = pdf_ws.place_text_at(40.0, 40.0, text="Черновик B")
    assert placed is not None and pdf_ws.is_dirty()
    assert "* " in window.windowTitle()

    assert window.set_mode(MODE_CARDS)
    assert "front" in window.cards and window.is_cards_dirty()
    assert window.set_mode(MODE_PDF)
    assert pdf_ws.current_page_id == sess_b.pages[0].page_id
    assert pdf_ws.canvas.zoom_factor == pytest.approx(pdf_zoom)
    assert pdf_ws.canvas.selected_overlay_id == placed.id
    assert pdf_ws.is_dirty()

    # 5. Save cancellation and simulated export failure keep Mode 2 dirty and leave no output.
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: ("", ""))
    assert pdf_ws.save_document(close_on_success=True)
    controller.drain()
    assert pdf_ws.is_dirty() and not window._closed

    bad_target = tmp_path / "failed_save.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(bad_target), ""))
    assert pdf_ws.save_document(close_on_success=True)
    controller.complete_at(0)  # validate_sources passes -> queues do_export
    assert len(controller.pending) == 1
    controller.fail_at(0, "Сбой записи PDF")
    assert errors and "Сбой записи PDF" in errors[-1]
    assert pdf_ws.is_dirty() and not window._closed and not bad_target.exists()

    window._discard_confirmed = True
    window.close()


def test_pdf_editor_ui_whiteout_and_stamps_selection_move_resize_undo_and_export(
    qtbot, tmp_path, monkeypatch
):
    from datetime import date

    from cardprint.pdf_editor import PdfStampOverlay, PdfWhiteoutOverlay

    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))

    src_pdf = tmp_path / "whiteout_stamps_src.pdf"
    d = pymupdf.open()
    p = d.new_page(width=595, height=842)
    p.insert_text((50, 72), "HIDDEN UNDERLYING DATA", fontsize=14, color=(0, 0, 0))
    d.save(src_pdf)
    d.close()

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    assert window.set_mode(MODE_PDF)
    pdf_ws = window.pdf_workspace
    pdf_ws.resize(1100, 760)
    QApplication.processEvents()

    # Check honest Russian disclosures for visual-only whiteout and visual signatures.
    assert "не удаляет данные" in pdf_ws.whiteout_notice_label.text()
    assert "не является цифровой" in pdf_ws.signature_notice_label.text()
    assert "не сохраняются автоматически" in pdf_ws.signature_notice_label.text()

    assert pdf_ws.open_pdf(src_pdf, force=True)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.session is not None
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )

    # 1. Place foreground text over the lower part of the target area BEFORE adding whiteout.
    fg_txt = pdf_ws.place_text_at(50.0, 92.0, text="ПОВЕРХ ЗАМАЗКИ")
    assert fg_txt is not None

    # 2. Activate «Замазка» and drag a rubber-band rectangle across (40, 48)..(280, 130).
    qtbot.mouseClick(pdf_ws.whiteout_tool_button, Qt.MouseButton.LeftButton)
    assert pdf_ws.canvas.tool_mode == "whiteout"
    start_vp = pdf_ws.canvas.mapFromScene(QPointF(40.0, 48.0))
    end_vp = pdf_ws.canvas.mapFromScene(QPointF(280.0, 130.0))
    qtbot.mousePress(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=start_vp)
    qtbot.mouseMove(pdf_ws.canvas.viewport(), end_vp)
    assert pdf_ws.canvas.is_dragging
    qtbot.mouseRelease(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=end_vp)

    assert pdf_ws.canvas.tool_mode == "select"
    overlays = pdf_ws._current_page().overlays
    whiteouts = [ov for ov in overlays if isinstance(ov, PdfWhiteoutOverlay)]
    assert len(whiteouts) == 1
    mask = whiteouts[0]
    assert pdf_ws.canvas.selected_overlay_id == mask.id
    # Whiteout scene item stays below foreground text item.
    assert (
        pdf_ws.canvas.overlay_items[mask.id].zValue()
        < pdf_ws.canvas.overlay_items[fg_txt.id].zValue()
    )

    # Move and resize whiteout cleanly via resize handle, then Undo/Redo/Delete/Undo.
    handle_vp = pdf_ws.canvas.overlay_resize_handle_viewport_pos(mask.id)
    assert handle_vp is not None
    h_pt = handle_vp.toPoint()
    qtbot.mousePress(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=h_pt)
    qtbot.mouseMove(pdf_ws.canvas.viewport(), h_pt + QPoint(24, 16))
    qtbot.mouseRelease(
        pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=h_pt + QPoint(24, 16)
    )
    resized_mask = next(
        ov for ov in pdf_ws._current_page().overlays if isinstance(ov, PdfWhiteoutOverlay)
    )
    assert resized_mask.width_pt > mask.width_pt

    qtbot.keyClick(pdf_ws.canvas, Qt.Key.Key_Delete)
    assert not any(isinstance(ov, PdfWhiteoutOverlay) for ov in pdf_ws._current_page().overlays)
    pdf_ws.undo()
    assert any(isinstance(ov, PdfWhiteoutOverlay) for ov in pdf_ws._current_page().overlays)

    # 3. Quick stamps: ✓, ✕, frozen date (27.11.2026), and custom Cyrillic stamp.
    current_day = date(2026, 11, 27)
    pdf_ws._date_provider = lambda: current_day

    for btn, click_pt in (
        (pdf_ws.stamp_check_button, QPointF(60.0, 200.0)),
        (pdf_ws.stamp_cross_button, QPointF(140.0, 200.0)),
        (pdf_ws.stamp_date_button, QPointF(220.0, 200.0)),
    ):
        qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
        assert pdf_ws.canvas.tool_mode == "stamp"
        qtbot.mouseClick(
            pdf_ws.canvas.viewport(),
            Qt.MouseButton.LeftButton,
            pos=pdf_ws.canvas.mapFromScene(click_pt),
        )

    pdf_ws.custom_stamp_edit.setText("Утверждено")
    qtbot.mouseClick(pdf_ws.stamp_custom_button, Qt.MouseButton.LeftButton)
    qtbot.mouseClick(
        pdf_ws.canvas.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pdf_ws.canvas.mapFromScene(QPointF(60.0, 260.0)),
    )

    current_day = date(2026, 11, 28)
    stamps = [ov for ov in pdf_ws._current_page().overlays if isinstance(ov, PdfStampOverlay)]
    assert [st.label for st in stamps] == ["✓", "✕", "27.11.2026", "Утверждено"]

    # Export and verify whiteout visual masking, extractable underlying text, and stamps.
    out_pdf = tmp_path / "whiteout_stamps_out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pdf), ""))
    assert pdf_ws.save_document()
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)
    assert not errors

    with pymupdf.open(out_pdf) as check:
        extracted = check[0].get_text()
        assert "HIDDEN UNDERLYING DATA" in extracted
        assert "ПОВЕРХ ЗАМАЗКИ" in extracted
        assert "✓" in extracted
        assert "✕" in extracted
        assert "27.11.2026" in extracted
        assert "Утверждено" in extracted

        pix = check[0].get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        # Underlying black text around y=56..76 is visually covered by whiteout (min RGB == 255).
        assert int(arr[56:76, 48:230].min()) == 255
        # Foreground text below y=92 renders dark ink ON TOP of the whiteout box.
        assert int(arr[94:125, 50:220].min()) < 80

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_pdf_editor_ui_ink_signature_pad_png_signature_and_history_byte_budget(
    qtbot, tmp_path, monkeypatch
):
    from io import BytesIO

    from cardprint.pdf_editor import PdfImageOverlay, PdfInkOverlay, PdfPageCoordinateAdapter
    from cardprint.pdf_worker import PdfPageGeometryInfo
    from cardprint.ui.pdf_view import PdfPageState, PdfUndoStack, SignaturePadDialog

    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))

    # 1. Artificial PDF with yellow background region at y=400..540 to prove PNG transparency.
    src_pdf = tmp_path / "sig_ui_src.pdf"
    d = pymupdf.open()
    p = d.new_page(width=595, height=842)
    sh = p.new_shape()
    sh.draw_rect(pymupdf.Rect(60, 400, 460, 560))
    sh.finish(fill=(1.0, 1.0, 0.0), color=None)
    sh.commit()
    d.save(src_pdf)
    d.close()

    # Artificial transparent RGBA PNG signature (opaque navy stroke band + transparent exterior).
    png_img = Image.new("RGBA", (120, 40), (0, 0, 0, 0))
    for y in range(12, 28):
        for x in range(15, 70):
            png_img.putpixel((x, y), (30, 58, 138, 255))
    with BytesIO() as buf:
        png_img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
    png_path = tmp_path / "user_sig.png"
    png_path.write_bytes(png_bytes)

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    assert window.set_mode(MODE_PDF)
    pdf_ws = window.pdf_workspace
    pdf_ws.resize(1100, 760)
    QApplication.processEvents()

    assert pdf_ws.open_pdf(src_pdf, force=True)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.session is not None
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )

    # 2. Draw raw ink signature directly on canvas (zero smoothing, multiple distinct vertices).
    qtbot.mouseClick(pdf_ws.ink_tool_button, Qt.MouseButton.LeftButton)
    assert pdf_ws.canvas.tool_mode == "ink"
    pts_scene = [
        QPointF(80.0, 140.0),
        QPointF(115.0, 110.0),
        QPointF(150.0, 165.0),
        QPointF(195.0, 125.0),
    ]
    vp_pts = [pdf_ws.canvas.mapFromScene(pt) for pt in pts_scene]
    qtbot.mousePress(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=vp_pts[0])
    for vp_pt in vp_pts[1:-1]:
        qtbot.mouseMove(pdf_ws.canvas.viewport(), vp_pt)
    assert pdf_ws.canvas.is_dragging
    qtbot.mouseRelease(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=vp_pts[-1])

    inks = [ov for ov in pdf_ws._current_page().overlays if isinstance(ov, PdfInkOverlay)]
    assert len(inks) == 1
    ink_id = inks[0].id
    assert len(inks[0].strokes_pt[0]) == 4
    assert pdf_ws.canvas.selected_overlay_id == ink_id

    # Move, resize, adjust stroke width & color, Delete + Undo.
    center_vp = pdf_ws.canvas.mapFromScene(QPointF(135.0, 138.0))
    qtbot.mousePress(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=center_vp)
    qtbot.mouseMove(pdf_ws.canvas.viewport(), center_vp + QPoint(18, 12))
    qtbot.mouseRelease(
        pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=center_vp + QPoint(18, 12)
    )
    pdf_ws.stroke_width_spin.setValue(3.5)
    pdf_ws.set_overlay_color("#1d4ed8")
    assert pdf_ws._current_page().overlays[0].stroke_width_pt == pytest.approx(3.5)
    assert pdf_ws._current_page().overlays[0].color_hex == "#1d4ed8"

    # 3. SignaturePadDialog multi-stroke capture.
    dlg = SignaturePadDialog(pdf_ws)
    dlg.show()
    qtbot.waitExposed(dlg)
    qtbot.mousePress(dlg.pad, Qt.MouseButton.LeftButton, pos=QPoint(25, 60))
    qtbot.mouseMove(dlg.pad, QPoint(95, 35))
    qtbot.mouseRelease(dlg.pad, Qt.MouseButton.LeftButton, pos=QPoint(160, 75))
    qtbot.mousePress(dlg.pad, Qt.MouseButton.LeftButton, pos=QPoint(185, 85))
    qtbot.mouseRelease(dlg.pad, Qt.MouseButton.LeftButton, pos=QPoint(230, 50))
    assert dlg.accept_button.isEnabled()
    assert len(dlg.strokes_tuple) == 2
    dlg.stroke_width_spin.setValue(2.5)
    pdf_ws.place_ink_strokes(
        dlg.strokes_tuple,
        pad_size=(float(dlg.pad.width()), float(dlg.pad.height())),
        color_hex=dlg.selected_color,
        stroke_width_pt=dlg.selected_width,
    )
    dlg.close()
    assert sum(isinstance(ov, PdfInkOverlay) for ov in pdf_ws._current_page().overlays) == 2

    # 4. Insert transparent PNG signature via dialog and verify in-memory handling + opacity + export.
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **kw: (str(png_path), ""))
    png_ov = pdf_ws.open_png_signature_dialog()
    assert isinstance(png_ov, PdfImageOverlay)
    pdf_ws.opacity_spin.setValue(90.0)
    # Move PNG inside the yellow band (center -> scene y~460) and verify Undo/Redo.
    img_now = next(ov for ov in pdf_ws._current_page().overlays if isinstance(ov, PdfImageOverlay))
    img_center = QPointF(img_now.x_pt + img_now.width_pt / 2, img_now.y_pt + img_now.height_pt / 2)
    src_vp = pdf_ws.canvas.mapFromScene(img_center)
    dst_vp = pdf_ws.canvas.mapFromScene(QPointF(220.0, 460.0))
    qtbot.mousePress(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=src_vp)
    qtbot.mouseMove(pdf_ws.canvas.viewport(), dst_vp)
    qtbot.mouseRelease(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=dst_vp)

    out_pdf = tmp_path / "sig_ui_out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pdf), ""))
    assert pdf_ws.save_document()
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)
    assert not errors

    with pymupdf.open(out_pdf) as check:
        assert len(check[0].get_drawings()) >= 3
        assert len(check[0].get_images()) >= 1
        pix = check[0].get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        img_final = next(
            ov for ov in pdf_ws._current_page().overlays if isinstance(ov, PdfImageOverlay)
        )
        # Yellow background stays visible in transparent top-right corner of the PNG signature.
        tx = int(img_final.x_pt + img_final.width_pt * 0.85)
        ty = int(img_final.y_pt + 2)
        assert tuple(int(c) for c in arr[ty, tx]) == pytest.approx((255, 255, 0), abs=3)
        # Opaque navy stroke pixels appear inside the left-center of the PNG signature box.
        sx = int(img_final.x_pt + img_final.width_pt * 0.35)
        sy = int(img_final.y_pt + img_final.height_pt * 0.5)
        assert arr[sy, sx, 2] > arr[sy, sx, 0] + 50

    # 5. Memory budget check on PdfUndoStack for large PNG signature history.
    geom = PdfPageGeometryInfo(
        0, (0.0, 0.0, 400.0, 400.0), (0.0, 0.0, 400.0, 400.0), 400.0, 400.0, 0
    )
    _ = PdfPageCoordinateAdapter(geom.mediabox, geom.cropbox)
    stack = PdfUndoStack(max_history_bytes=120)
    p_empty = (PdfPageState("p1", "s1", 0, geom, 0, ()),)
    p_with_sig = (
        PdfPageState(
            "p1",
            "s1",
            0,
            geom,
            0,
            (PdfImageOverlay("i1", 10, 10, 60, 20, png_bytes),),
        ),
    )
    stack.reset(p_with_sig)
    stack.push(p_empty, "remove")
    # p_with_sig is now history-only and exceeds 120 bytes -> evicted automatically.
    assert stack.history_bytes <= 120
    assert stack.evicted_by_bytes and not stack.can_undo

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_pdf_editor_ui_acroform_detect_edit_cyrillic_toggle_checkbox_undo_redo_and_export(
    qtbot, tmp_path, monkeypatch
):
    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))

    src_pdf = tmp_path / "ui_acroform_src.pdf"
    doc = pymupdf.open()
    doc.new_page(width=500, height=600)
    doc.new_page(width=500, height=600)
    p0_raw, p1_raw = doc[0], doc[1]
    for kind, name, rect, val, flags, choices in (
        (pymupdf.PDF_WIDGET_TYPE_TEXT, "applicant_name", (40, 40, 320, 72), "Старое", 0, None),
        (pymupdf.PDF_WIDGET_TYPE_CHECKBOX, "agree_terms", (40, 100, 64, 124), False, 0, None),
        (
            pymupdf.PDF_WIDGET_TYPE_TEXT,
            "ro_code",
            (40, 150, 240, 180),
            "FIXED-123",
            pymupdf.PDF_FIELD_IS_READ_ONLY,
            None,
        ),
        (
            pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
            "city_choice",
            (40, 200, 240, 230),
            "Москва",
            0,
            ["Москва", "Казань"],
        ),
        (pymupdf.PDF_WIDGET_TYPE_TEXT, "shared_doc_num", (40, 310, 240, 340), "InitNum", 0, None),
    ):
        wg = pymupdf.Widget()
        wg.field_type = kind
        wg.field_name = name
        wg.rect = pymupdf.Rect(*rect)
        wg.field_value = val
        if flags:
            wg.field_flags = flags
        if choices:
            wg.choice_values = choices
        if kind == pymupdf.PDF_WIDGET_TYPE_TEXT:
            wg.text_fontsize = 14
        p0_raw.add_widget(wg)
    wg_s1 = pymupdf.Widget()
    wg_s1.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    wg_s1.field_name = "shared_doc_num"
    wg_s1.rect = pymupdf.Rect(40, 40, 240, 70)
    wg_s1.field_value = "InitNum"
    p1_raw.add_widget(wg_s1)
    raw_bytes = doc.tobytes()
    doc.close()

    d2 = pymupdf.open(stream=raw_bytes, filetype="pdf")
    d2_p0, d2_p1 = d2[0], d2[1]
    ws_p0 = list(d2_p0.widgets() or ())
    ws_p1 = list(d2_p1.widgets() or ())
    wg_s0 = next(w for w in ws_p0 if w.field_name == "shared_doc_num")
    wg_s1_ref = next(w for w in ws_p1 if w.field_name == "shared_doc_num")
    wg_cb = next(w for w in ws_p0 if w.field_name == "agree_terms")
    parent_xref = d2.get_new_xref()
    d2.update_object(
        parent_xref,
        f"<< /FT /Tx /T (shared_doc_num) /V (InitNum) /Kids [{wg_s0.xref} 0 R {wg_s1_ref.xref} 0 R] >>",
    )
    for wx in (wg_s0.xref, wg_s1_ref.xref):
        d2.xref_set_key(wx, "Parent", f"{parent_xref} 0 R")
        d2.xref_set_key(wx, "T", "null")
        d2.xref_set_key(wx, "FT", "null")
        d2.xref_set_key(wx, "V", "null")
    ap_yes = d2.xref_get_key(wg_cb.xref, "AP/N/Yes")[1]
    ap_off = d2.xref_get_key(wg_cb.xref, "AP/N/Off")[1]
    d2.xref_set_key(wg_cb.xref, "AP/N", f"<< /Approved {ap_yes} /Off {ap_off} >>")
    others = [str(w.xref) + " 0 R" for w in ws_p0 if w.field_name != "shared_doc_num"]
    d2.xref_set_key(d2.pdf_catalog(), "AcroForm/Fields", f"[{' '.join(others)} {parent_xref} 0 R]")
    d2.save(src_pdf)
    d2.close()

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    assert window.set_mode(MODE_PDF)
    pdf_ws = window.pdf_workspace
    pdf_ws.resize(1120, 780)
    QApplication.processEvents()

    assert pdf_ws.open_pdf(src_pdf, force=True)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.session is not None
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )

    p0 = pdf_ws.session.pages[0]
    assert len(p0.form_fields) == 5
    assert len(pdf_ws.canvas.form_field_items) == 5
    f_name = next(f for f in p0.form_fields if f.field_name == "applicant_name")
    f_cb = next(f for f in p0.form_fields if f.field_name == "agree_terms")
    f_ro = next(f for f in p0.form_fields if f.field_name == "ro_code")
    f_combo = next(f for f in p0.form_fields if f.field_name == "city_choice")
    f_shared0 = next(f for f in p0.form_fields if f.field_name == "shared_doc_num")

    # 1. Click the checkbox directly on canvas in «Поля формы» mode to toggle Approved / Off.
    qtbot.mouseClick(pdf_ws.form_tool_button, Qt.MouseButton.LeftButton)
    assert pdf_ws.canvas.tool_mode == "form"
    cb_vp = pdf_ws.canvas.mapFromScene(
        QPointF(f_cb.x_pt + f_cb.width_pt / 2, f_cb.y_pt + f_cb.height_pt / 2)
    )
    qtbot.mouseClick(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=cb_vp)
    assert pdf_ws.session.get_form_field(f_cb.field_id)[1].value == "Approved"
    assert pdf_ws.form_checkbox_control.isChecked()
    assert pdf_ws.is_dirty() and window.undo_button.isEnabled()

    # 2. Click the text field directly on canvas to focus inspector & type Cyrillic text.
    name_vp = pdf_ws.canvas.mapFromScene(
        QPointF(f_name.x_pt + f_name.width_pt / 2, f_name.y_pt + f_name.height_pt / 2)
    )
    qtbot.mouseClick(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=name_vp)
    assert pdf_ws.canvas.selected_form_field_id == f_name.field_id
    assert pdf_ws.form_text_edit.isEnabled() and pdf_ws.form_text_edit.hasFocus()

    # Native Ctrl+Z inside focused form_text_edit stays local to Qt text editor.
    depth_before_typing = pdf_ws.history.undo_depth
    qtbot.keyClicks(pdf_ws.form_text_edit, " 123")
    window._shortcut_undo()
    assert pdf_ws.history.undo_depth >= depth_before_typing

    pdf_ws.form_text_edit.setPlainText("Сидоров Иван ЇїЄєҐґ №3")
    pdf_ws._flush_form_text_history()
    assert pdf_ws.session.get_form_field(f_name.field_id)[1].value == "Сидоров Иван ЇїЄєҐґ №3"

    # 3. Edit linked shared_doc_num field on page 1 -> synced onto page 2 too.
    shared_vp = pdf_ws.canvas.mapFromScene(
        QPointF(f_shared0.x_pt + f_shared0.width_pt / 2, f_shared0.y_pt + f_shared0.height_pt / 2)
    )
    qtbot.mouseClick(pdf_ws.canvas.viewport(), Qt.MouseButton.LeftButton, pos=shared_vp)
    pdf_ws.form_text_edit.setPlainText("ОБЩ-777")
    pdf_ws._flush_form_text_history()
    f_shared1 = next(
        f for f in pdf_ws.session.pages[1].form_fields if f.field_name == "shared_doc_num"
    )
    assert pdf_ws.session.get_form_field(f_shared1.field_id)[1].value == "ОБЩ-777"

    # Undo & Redo cleanly revert and restore linked form edits.
    window.undo_button.click()
    assert pdf_ws.session.get_form_field(f_shared1.field_id)[1].value == "InitNum"
    window.redo_button.click()
    assert pdf_ws.session.get_form_field(f_shared1.field_id)[1].value == "ОБЩ-777"

    # 4. Selecting read-only / choice fields disables input and explains the limitation in Russian.
    for ro in (f_ro, f_combo):
        idx = pdf_ws.form_field_combo.findData(ro.field_id)
        assert idx >= 0
        pdf_ws.form_field_combo.setCurrentIndex(idx)
        assert not pdf_ws.form_text_edit.isEnabled()
        assert pdf_ws.form_readonly_label.isVisible()

    # 5. Export and verify persisted AcroForm values & Cyrillic appearance without flattening.
    out_pdf = tmp_path / "ui_acroform_out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pdf), ""))
    assert pdf_ws.save_document()
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)
    assert not errors
    assert not pdf_ws.is_dirty()

    with pymupdf.open(out_pdf) as check:
        ws0 = {w.field_name: w for w in (check[0].widgets() or ())}
        ws1 = {w.field_name: w for w in (check[1].widgets() or ())}
        assert ws0["applicant_name"].field_value == "Сидоров Иван ЇїЄєҐґ №3"
        assert ws0["agree_terms"].field_value == "Approved"
        assert ws0["shared_doc_num"].field_value == "ОБЩ-777"
        assert ws1["shared_doc_num"].field_value == "ОБЩ-777"
        assert "Сидоров Иван ЇїЄєҐґ №3" in check[0].get_text("text", flags=0)

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_pdf_editor_ui_password_unlock_retry_cancel_readonly_and_encryption_export_policy(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    from cardprint.pdf_editor import PdfEncryptionStatus
    from cardprint.pdf_worker import ExportEncryptionSpec
    from cardprint.ui.pdf_view import PdfEncryptionPolicyDialog, PdfPasswordDialog

    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))
    monkeypatch.setattr(MainWindow, "_prompt_unsaved_changes", lambda *a, **kw: True)

    restricted = tmp_path / "ui_restricted.pdf"
    doc = pymupdf.open()
    for idx in range(2):
        pg = doc.new_page(width=460, height=620)
        pg.insert_text((36, 48), f"RESTRICTED UI PAGE {idx + 1}", fontsize=13)
    doc.save(
        restricted,
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw="u_pw",
        owner_pw="o_pw",
        permissions=pymupdf.PDF_PERM_PRINT,
    )
    doc.close()

    # Exercise PdfPasswordDialog clears input buffers after accept/reject.
    pw_dlg = PdfPasswordDialog(filename="ui_restricted.pdf", reason="Нужен пароль")
    pw_dlg.password_edit.setText("secret_probe")
    pw_dlg.accept()
    assert pw_dlg.password() == "secret_probe"
    assert pw_dlg.password_edit.text() == ""

    # Exercise PdfEncryptionPolicyDialog validation + buffer clear for multi and single modes.
    multi_dlg = PdfEncryptionPolicyDialog(
        status=PdfEncryptionStatus(
            any_encrypted=True,
            single_encrypted=False,
            requires_explicit_choice=True,
            encrypted_source_names=("a.pdf", "b.pdf"),
            encryption_descriptions=("AES-256",),
        )
    )
    assert not multi_dlg.retain_radio.isEnabled()
    multi_dlg.new_password_radio.setChecked(True)
    multi_dlg.new_pw_edit.setText("abc")
    multi_dlg.confirm_pw_edit.setText("mismatch")
    multi_dlg.accept()
    assert multi_dlg.error_label.isVisibleTo(multi_dlg) or not multi_dlg.error_label.isHidden()
    multi_dlg.confirm_pw_edit.setText("abc")
    multi_dlg.accept()
    policy = multi_dlg.selected_policy()
    assert policy == ExportEncryptionSpec(mode="new_password", user_pw="abc", owner_pw="abc")
    assert multi_dlg.new_pw_edit.text() == "" and multi_dlg.confirm_pw_edit.text() == ""

    window = MainWindow()
    qtbot.addWidget(window)
    assert window.set_mode(MODE_PDF)
    pdf_ws = window.pdf_workspace

    prompts: list[tuple[str, bool]] = []
    responses: list[str | None] = [None, "wrong_pw", "u_pw", "u_pw", "o_pw"]

    def fake_prompt_pw(
        filename: str, *, reason: str, error_text: str = "", owner_mode: bool = False
    ):
        prompts.append((error_text, owner_mode))
        return responses.pop(0) if responses else None

    monkeypatch.setattr(pdf_ws, "_prompt_password", fake_prompt_pw)

    # 1. Cancel password dialog leaves workspace empty and clean.
    assert pdf_ws.open_pdf(restricted, force=True)
    qtbot.waitUntil(lambda: len(prompts) == 1 and not window.tasks, timeout=15000)
    assert pdf_ws.session is None and not pdf_ws.is_dirty()

    # 2. Wrong password -> retry -> user password opens read-only view with owner unlock CTA.
    assert pdf_ws.open_pdf(restricted, force=True)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.session is not None
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )
    assert len(prompts) == 3 and "Неверный пароль" in prompts[2][0]
    assert pdf_ws._is_session_read_only()
    assert not pdf_ws.unlock_owner_button.isHidden()
    assert not pdf_ws.can_save()
    assert not pdf_ws.rotate_page_button.isEnabled()
    assert not pdf_ws.text_tool_button.isEnabled()

    # 3. Supply user pw -> rejected for owner unlock -> retry with owner pw unlocks editing.
    assert pdf_ws.prompt_owner_unlock()
    qtbot.waitUntil(
        lambda: not pdf_ws._is_session_read_only() and not window.tasks,
        timeout=15000,
    )
    assert len(prompts) == 5 and "владельца" in prompts[4][0]
    assert pdf_ws.unlock_owner_button.isHidden()
    assert pdf_ws.can_save()
    assert pdf_ws.rotate_page_button.isEnabled()

    # 4. Rotate page -> dirty; cancelling encryption policy dialog preserves dirty state.
    pdf_ws.rotate_current_page()
    assert pdf_ws.is_dirty()

    out_pdf = tmp_path / "ui_enc_out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pdf), ""))
    policy_choices: list[ExportEncryptionSpec | None] = [
        None,
        ExportEncryptionSpec(mode="new_password", user_pw="exp777", owner_pw="exp777"),
    ]
    monkeypatch.setattr(
        pdf_ws,
        "_prompt_encryption_policy",
        lambda _status: policy_choices.pop(0),
    )

    assert pdf_ws.save_document()
    qtbot.waitUntil(lambda: len(policy_choices) == 1 and not window.tasks, timeout=15000)
    assert pdf_ws.is_dirty() and not out_pdf.exists()

    # 5. Confirm new_password policy -> exports encrypted rotated PDF & clears dirty flag.
    assert pdf_ws.save_document()
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)
    assert not errors
    assert not pdf_ws.is_dirty()

    with pymupdf.open(out_pdf) as check:
        assert check.is_encrypted and check.needs_pass
        assert check.authenticate("u_pw") == 0
        assert check.authenticate("exp777") in (2, 4, 6)
        assert check[0].rotation == 90

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_pdf_editor_ui_page_reorder_delete_merge_undo_redo_and_deleted_source_protection(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    from cardprint.export import OriginalOverwriteError
    from cardprint.pdf_worker import ExportEncryptionSpec

    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: errors.append(a[-1]))
    monkeypatch.setattr(MainWindow, "_prompt_unsaved_changes", lambda *a, **kw: True)

    src_a = tmp_path / "ui_a.pdf"
    da = pymupdf.open()
    for idx in range(3):
        pg = da.new_page(width=460, height=620)
        pg.insert_text((36, 48), f"UI_A_{idx + 1}", fontsize=13)
    da.embfile_add("doc.txt", b"payload")
    da.save(src_a)
    da.close()

    src_b = tmp_path / "ui_b.pdf"
    db = pymupdf.open()
    for idx in range(2):
        pg = db.new_page(width=460, height=620)
        pg.insert_text((36, 48), f"UI_B_{idx + 1}", fontsize=13)
    db.save(
        src_b,
        encryption=pymupdf.PDF_ENCRYPT_AES_128,
        user_pw="pw_b",
        owner_pw="pw_b_own",
        permissions=pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_MODIFY | pymupdf.PDF_PERM_ANNOTATE,
    )
    db.close()

    window = MainWindow()
    qtbot.addWidget(window)
    assert window.set_mode(MODE_PDF)
    pdf_ws = window.pdf_workspace

    confirm_answers: list[bool] = [False, True, True, True]
    confirmed_prompts: list[tuple[str, ...]] = []

    def fake_confirm(warnings: tuple[str, ...]) -> bool:
        confirmed_prompts.append(warnings)
        return confirm_answers.pop(0) if confirm_answers else True

    monkeypatch.setattr(pdf_ws, "_confirm_structural_warnings", fake_confirm)
    monkeypatch.setattr(
        pdf_ws,
        "_prompt_password",
        lambda *_a, **_kw: "pw_b",
    )

    assert pdf_ws.open_pdf(src_a, force=True)
    qtbot.waitUntil(
        lambda: (
            pdf_ws.session is not None
            and pdf_ws.canvas._pixmap_item is not None
            and not window.tasks
        ),
        timeout=20000,
    )

    # 1. Declining structural loss warning aborts reorder cleanly.
    pdf_ws.pages_list.setCurrentRow(1)
    assert not pdf_ws.move_current_page(-1)
    assert confirmed_prompts and any("вложения" in w for w in confirmed_prompts[0])
    assert [pg.original_page_index for pg in pdf_ws.session.pages] == [0, 1, 2]

    # 2. Confirming structural warning moves page up, and UI buttons sync.
    assert pdf_ws.move_current_page(-1)
    assert [pg.original_page_index for pg in pdf_ws.session.pages] == [1, 0, 2]
    assert not pdf_ws.page_up_button.isEnabled()
    assert pdf_ws.page_down_button.isEnabled()

    # 3. Merge encrypted Source B -> 5 pages across 2 sources.
    assert pdf_ws.merge_pdf(src_b)
    qtbot.waitUntil(
        lambda: pdf_ws.session.page_count == 5 and not window.tasks,
        timeout=20000,
    )
    assert pdf_ws.pages_list.count() == 5

    # 4. Simulate drag-drop reorder via rowsMoved signal cleanly.
    assert pdf_ws.pages_list.dragEnabled()
    item_last = pdf_ws.pages_list.takeItem(4)
    pdf_ws.pages_list.insertItem(0, item_last)
    pdf_ws._on_page_rows_moved()
    assert pdf_ws.session.pages[0].original_page_index == 1  # UI_B_2 moved first

    # 5. Delete pages from Source B -> Source B stays protected in OriginalGuard;
    # delete button disables when only 1 page remains.
    src_b_ids = {
        pg.page_id
        for pg in pdf_ws.session.pages
        if pdf_ws.session.get_source(pg.source_id).path == src_b.resolve()
    }
    for pid in list(src_b_ids):
        row = next(
            i
            for i in range(pdf_ws.pages_list.count())
            if pdf_ws.pages_list.item(i).data(266) == pid  # Qt.UserRole + 10 == 266
        )
        pdf_ws.pages_list.setCurrentRow(row)
        assert pdf_ws.delete_current_page()
    assert pdf_ws.session.page_count == 3
    with pytest.raises(OriginalOverwriteError):
        window.original_guard.assert_not_protected(src_b)

    # Delete down to 1 page and verify Undo/Redo restores deleted + merged state.
    assert pdf_ws.delete_current_page()
    assert pdf_ws.delete_current_page()
    assert pdf_ws.session.page_count == 1
    assert not pdf_ws.delete_page_button.isEnabled()

    window.undo_button.click()
    window.undo_button.click()
    assert pdf_ws.session.page_count == 3
    window.redo_button.click()
    assert pdf_ws.session.page_count == 2

    # 6. Export decrypted result after structural edits.
    out_pdf = tmp_path / "ui_struct_out.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out_pdf), ""))
    monkeypatch.setattr(
        pdf_ws,
        "_prompt_encryption_policy",
        lambda _status: ExportEncryptionSpec(mode="decrypt"),
    )
    assert pdf_ws.save_document()
    qtbot.waitUntil(lambda: out_pdf.exists() and not window.tasks, timeout=20000)
    assert not errors

    with pymupdf.open(out_pdf) as check:
        assert check.page_count == 2

    window.close()
    qtbot.waitUntil(lambda: window._closed, timeout=10000)


def test_card_project_save_load_restore_and_export_protection(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    from cardprint.project import read_project

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    warnings = []
    monkeypatch.setattr(window, "show_error", warnings.append)
    path = tmp_path / "work.cardprint"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(path), ""))
    window.tabs.setCurrentIndex(1)
    annotation = window.add_watermark_preset()
    controller.drain()
    before = window.current_workspace_snapshot()
    assert window.save_card_project()
    controller.drain()
    assert not warnings
    assert not window.is_cards_dirty()
    assert window.checkpoints.project_checkpoint == before
    assert window.original_guard.is_protected(path)
    ids = read_project(path)["pages"]

    window.gap.setValue(22)
    controller.drain()
    assert window.is_cards_dirty()
    monkeypatch.setattr(window, "_confirm_project_replacement", lambda: "discard")
    assert window.open_card_project(path)
    controller.drain()
    assert not warnings
    assert window.current_layout() == before.layout
    assert window.annotations == list(before.annotations)
    assert window.cards["front"].points == before.cards[0][1].points
    assert not window.history.can_undo
    assert not window.is_cards_dirty()
    assert window.sources.count() == 1
    assert window._next_annotation_id() != annotation.id
    np.testing.assert_array_equal(window.cards["front"].original, before.cards[0][1].original)
    assert window.save_card_project()
    controller.drain()
    assert read_project(path)["pages"] == ids
    with pytest.raises(PermissionError):
        atomic_write_file(
            path,
            lambda p: p.write_bytes(b"PDF"),
            overwrite=True,
            original_guard=window.original_guard,
        )
    window.set_mode(MODE_PDF)
    assert not window.project_menu.isEnabled()
    assert not window.save_card_project()
    window.close()


def test_card_project_cancel_failure_and_edits_during_save(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    warnings = []
    monkeypatch.setattr(window, "show_error", warnings.append)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: ("", ""))
    assert not window.save_card_project()
    assert window.is_cards_dirty()
    assert window.checkpoints.project_checkpoint is None
    path = tmp_path / "work.cardprint"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(path), ""))
    assert window.save_card_project()
    controller.fail_at(0, "Ошибка записи")
    assert warnings == ["Ошибка записи"]
    assert window.checkpoints.project_checkpoint is None
    assert not window._project_busy
    assert window.save_card_project()
    captured = window.current_workspace_snapshot()
    window.gap.setValue(25)
    controller.drain()
    assert window.checkpoints.project_checkpoint == captured
    assert window.is_cards_dirty()
    # Export does not acknowledge unsaved edits to an existing project.
    window.checkpoints.mark_exported("pdf", window.current_workspace_snapshot())
    assert window.is_cards_dirty()
    window.undo()
    controller.drain()
    assert not window.is_cards_dirty()
    window.close()


@pytest.mark.parametrize("failure", ["json", "missing", "cancel", "stale"])
def test_card_project_failed_load_preserves_active_session(
    qtbot, tmp_path, synthetic_card, monkeypatch, failure
):
    from cardprint.project import save_project

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    warnings = []
    monkeypatch.setattr(window, "show_error", warnings.append)
    monkeypatch.setattr(
        window,
        "_confirm_project_replacement",
        lambda: "cancel" if failure == "cancel" else "discard",
    )
    monkeypatch.setattr(window, "_resolve_project_issue", lambda *args: False)
    path = tmp_path / "other.cardprint"
    save_project(window.current_workspace_snapshot(), path)
    before = window.current_workspace_snapshot()
    history = window.history
    checkpoint = window.checkpoints
    if failure == "json":
        path.write_text("{bad}")
    if failure == "missing":
        (tmp_path / "card.png").unlink()
    started = window.open_card_project(path)
    if failure == "stale":
        window.gap.setValue(30)  # Deterministic simulation of a newer programmatic edit.
        before = window.current_workspace_snapshot()
    controller.drain()
    assert started == (failure != "cancel")
    assert window.current_workspace_snapshot() == before
    assert window.history is history
    assert window.checkpoints is checkpoint
    assert window.project_identity is None
    assert window.sources.count() == 1
    assert not window._project_busy
    assert window.centralWidget().isEnabled()
    assert bool(warnings) == (failure == "json")
    window.close()


def test_card_project_relink_reload_keeps_ids_original_guards_and_dirty(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    from cardprint.project import save_project

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    warnings = []
    monkeypatch.setattr(window, "show_error", warnings.append)
    monkeypatch.setattr(window, "_confirm_project_replacement", lambda: "discard")
    path = tmp_path / "work.cardprint"
    identity = save_project(window.current_workspace_snapshot(), path)
    original = tmp_path / "card.png"
    moved = tmp_path / "moved.png"
    original.rename(moved)
    seen = []

    def resolve(issue, relinks, accepted, passwords):
        seen.append(issue.reason)
        if issue.reason == "missing":
            relinks[issue.source_id] = moved
        else:
            accepted[issue.source_id] = issue.fingerprint
        return True

    monkeypatch.setattr(window, "_resolve_project_issue", resolve)
    assert window.open_card_project(path)
    controller.drain()
    assert not warnings
    assert seen == ["missing"]
    assert window.project_identity.data["pages"] == identity.data["pages"]
    assert window.cards["front"].source.path == moved
    assert {original, moved} <= window.original_paths
    assert window.is_cards_dirty()
    assert window.save_card_project()
    controller.drain()
    assert not window.is_cards_dirty()
    window.remove_side()
    window.remove_source()
    controller.drain()
    assert window.original_guard.is_protected(moved)
    assert window.is_cards_dirty()
    window.close()


def test_card_project_save_before_replace_and_close(qtbot, tmp_path, synthetic_card, monkeypatch):
    from cardprint.model import WorkspaceSnapshot
    from cardprint.project import save_project

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    warnings = []
    monkeypatch.setattr(window, "show_error", warnings.append)
    target = tmp_path / "saved.cardprint"
    other = tmp_path / "empty.cardprint"
    save_project(WorkspaceSnapshot(), other)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(target), ""))
    monkeypatch.setattr(window, "_confirm_project_replacement", lambda: "save")
    assert window.open_card_project(other)
    controller.drain()
    QApplication.processEvents()
    controller.drain()
    assert target.exists()
    assert window.project_identity.path == other
    assert not window.cards
    assert not warnings
    window.gap.setValue(18)
    controller.drain()
    monkeypatch.setattr(window, "_prompt_unsaved_changes", lambda **kw: "save_project")
    window.set_mode(MODE_PDF)
    window.close()
    assert not window._closed
    controller.drain()
    QApplication.processEvents()
    assert window._closed


def test_card_project_imported_source_changes_stay_dirty_after_save(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    path = tmp_path / "work.cardprint"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(path), ""))
    assert window.save_card_project()
    extra = tmp_path / "extra.png"
    synthetic_card.save(extra)
    window.import_paths([extra])
    controller.drain()
    assert window.is_cards_dirty()
    window.close()


def test_card_project_password_retry_cancel_and_reassignment(qtbot, tmp_path, monkeypatch):
    from cardprint.geometry import CardSize
    from cardprint.imaging import discover, load_source
    from cardprint.model import CardSnapshot, WorkspaceSnapshot
    from cardprint.project import save_project

    pdf = tmp_path / "plain.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=100, height=100)
        doc.save(pdf)
    source = discover(pdf)[0]
    array = load_source(source)
    snapshot = WorkspaceSnapshot(
        (
            (
                "front",
                CardSnapshot(
                    source, array, full_quad(array.shape[1], array.shape[0]), 0, 0, CardSize()
                ),
            ),
        )
    )
    project_path = tmp_path / "encrypted.cardprint"
    save_project(snapshot, project_path)
    encrypted = tmp_path / "encrypted.pdf"
    with pymupdf.open(pdf) as doc:
        doc.save(
            encrypted,
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw="test-secret",
            owner_pw="owner-secret",
        )
    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    errors, reasons = [], []
    monkeypatch.setattr(window, "show_error", errors.append)

    def resolve(issue, relinks, accepted, passwords):
        reasons.append(issue.reason)
        if issue.reason == "changed":
            accepted[issue.source_id] = issue.fingerprint
        elif issue.reason == "password":
            passwords[issue.source_id] = "incorrect"
        elif issue.reason == "invalid_password":
            passwords[issue.source_id] = "test-secret"
        return True

    # Replace the referenced file with an encrypted version; approval is explicit.
    pdf.write_bytes(encrypted.read_bytes())
    monkeypatch.setattr(window, "_resolve_project_issue", resolve)
    assert window.open_card_project(project_path)
    controller.drain()
    assert reasons == ["changed", "password", "invalid_password"]
    assert not errors
    assert window._project_credentials[pdf] == "test-secret"
    assert window.is_cards_dirty()
    assert window.save_card_project()
    controller.drain()
    assert "test-secret" not in project_path.read_text()
    assert not window.is_cards_dirty()
    # Loaded credentials also support subsequently assigning the same PDF page.
    window.assign_selected("back")
    qtbot.waitUntil(lambda: bool(controller.pending), timeout=10000)
    controller.drain()  # Validation dispatches the real worker request.
    qtbot.waitUntil(lambda: bool(controller.pending), timeout=10000)
    controller.drain()
    assert "back" in window.cards
    assert not errors
    before = window.current_workspace_snapshot()
    monkeypatch.setattr(window, "_confirm_project_replacement", lambda: "discard")
    monkeypatch.setattr(window, "_resolve_project_issue", lambda *args: False)
    qtbot.waitUntil(lambda: not window.tasks, timeout=10000)
    assert window.open_card_project(project_path)
    controller.drain()
    assert window.current_workspace_snapshot() == before
    window.close()
    assert not window._project_credentials


def test_multi_card_grid_pages_annotations_undo_project_and_pdf(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    errors = []
    monkeypatch.setattr(window, "show_error", errors.append)
    window.template.setCurrentIndex(window.template.findData("grid"))
    window.multi_page.setChecked(True)
    controller.drain()
    window.duplicate_active_card(8)
    controller.drain()
    assert len(window.cards) == 9
    assert len(window.sheet_ids) == len(window.sheets) == 2
    assert [len(sheet.placements) for sheet in window.sheets] == [8, 1]
    assert len({id(card.original) for card in window.cards.values()}) == 1
    assert len({id(card.rendered) for card in window.cards.values()}) == 1
    ids = tuple(window.sheet_ids)
    slot_ids = tuple(window.cards)
    window.place_text_at(20, 20)
    controller.drain()
    window.text_content.setPlainText("Копия верна!")
    first_annotation = window.annotations[0]
    before_switch = window.current_workspace_snapshot()
    window.sheet_selector.setCurrentIndex(1)
    controller.drain()
    assert window.current_workspace_snapshot() == before_switch
    assert window.sheet_selector.currentData() == ids[1]
    assert not window.sheet.annotations
    second_annotation = window.add_watermark_preset()
    controller.drain()
    assert second_annotation.sheet_id == ids[1]
    assert window.sheet.annotations == (second_annotation,)
    window.remove_sheet_page()
    controller.drain()
    assert len(window.cards) == 8
    assert window.sheet_ids == [ids[0]]
    assert window.annotations == [first_annotation]
    window.undo()
    controller.drain()
    assert tuple(window.sheet_ids) == ids
    assert tuple(window.cards) == slot_ids
    assert second_annotation in window.annotations
    assert len({id(c.rendered) for c in window.cards.values()}) == 1
    window.redo()
    controller.drain()
    assert len(window.sheet_ids) == 1
    window.undo()
    controller.drain()
    project = tmp_path / "grid.cardprint"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(project), ""))
    assert window.save_card_project()
    controller.drain()
    assert not window.is_cards_dirty()
    assert window.open_card_project(project)
    controller.drain()
    assert tuple(window.sheet_ids) == ids
    assert tuple(window.cards) == slot_ids
    assert len({id(c.rendered) for c in window.cards.values()}) == 1
    assert not window.is_cards_dirty()
    target = tmp_path / "grid.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(target), ""))
    window.save("pdf")
    controller.drain()
    assert not errors
    with pymupdf.open(target) as doc:
        assert len(doc) == 2
        assert "Копия верна" in doc[0].get_text()
        assert "КОПИЯ ВЕРНА" not in doc[0].get_text()
        assert "КОПИЯ ВЕРНА" in doc[1].get_text()
        assert "Копия верна" not in doc[1].get_text()
    window.close()


def test_user_size_presets_orientation_and_new_slot_history(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    errors = []
    monkeypatch.setattr(window, "show_error", errors.append)
    window.size_mode.setCurrentIndex(window.size_mode.findData("custom"))
    window.width.setValue(35)
    window.height.setValue(45)
    controller.drain()
    window.save_size_preset("Моё фото")
    preset = window.presets[0]
    assert (preset.width_mm, preset.height_mm, preset.orientation) == (35, 45, "portrait")
    window.swap_size_orientation()
    controller.drain()
    assert window.cards["front"].size.resolve((100, 100)) == (45, 35)
    window.preset_selector.setCurrentIndex(1)
    controller.drain()
    assert window.cards["front"].size.resolve((100, 100)) == (35, 45)
    window.add_card_slot()
    controller.drain()
    extra = next(side for side in window.cards if side != "front")
    assert window.card_selector.findData(extra) >= 0
    window.select_side(extra)
    window.remove_side()
    controller.drain()
    assert extra not in window.cards
    window.undo()
    controller.drain()
    assert extra in window.cards
    assert window.original_guard.is_protected(tmp_path / "card.png")
    assert not errors
    window.close()


def test_empty_sheet_add_remove_and_undo_preserves_ids(qtbot):
    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    window.add_sheet_page()
    controller.drain()
    sheet_ids = tuple(window.sheet_ids)
    assert len(sheet_ids) == 2
    window.remove_sheet_page()
    controller.drain()
    assert window.sheet_ids == [sheet_ids[0]]
    window.undo()
    controller.drain()
    assert tuple(window.sheet_ids) == sheet_ids
    window.close()


def test_multi_png_whole_set_confirmation_original_protection_and_snapshot(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    errors, prompts = [], []
    monkeypatch.setattr(window, "show_error", errors.append)
    window.multi_page.setChecked(True)
    window.duplicate_active_card(4)
    controller.drain()
    assert len(window.sheets) == 2  # Four ID-1 rows fit on the first sheet.
    base = tmp_path / "set.png"
    first, second = tmp_path / "set_001.png", tmp_path / "set_002.png"
    first.write_bytes(b"old first")
    second.write_bytes(b"old second")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(base), ""))
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a: prompts.append(a[2]) or QMessageBox.StandardButton.No
    )
    window.save("png")
    controller.drain()
    assert len(prompts) == 1
    assert str(first) in prompts[0] and str(second) in prompts[0]
    assert first.read_bytes() == b"old first" and second.read_bytes() == b"old second"
    assert window.checkpoints.last_export_record() is None
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    window.save("png")
    controller.complete_at(0)  # Validate and capture the entire approved destination set.
    window.duplicate_active_card(4)
    controller.drain()
    assert first.read_bytes().startswith(b"\x89PNG")
    assert second.read_bytes().startswith(b"\x89PNG")
    assert not (tmp_path / "set_003.png").exists()
    assert window.export_path == first
    assert window.is_cards_dirty()
    assert len(window.sheets) == 3
    window.register_original(second)
    window.save("png")
    controller.drain()
    assert errors and "оригинал" in errors[-1]
    assert not (tmp_path / "set_003.png").exists()
    window.close()


def _setup_pdf_with_controlled_requests(qtbot, tmp_path, monkeypatch, *, pages=2):
    from cardprint.pdf_worker import InspectPdfDetailedRequest

    source = tmp_path / "controlled.pdf"
    _make_multipage_pdf(source, pages=pages)
    window = MainWindow()
    qtbot.addWidget(window)
    controller = ManualTaskController(window)
    queued = []
    errors = []
    monkeypatch.setattr(window, "show_error", errors.append)

    def submit_pdf(request, success, error=None, **kwargs):
        queued.append((request, success, error or window.show_error))

    monkeypatch.setattr(window, "submit_pdf", submit_pdf)
    window.set_mode(MODE_PDF)
    workspace = window.pdf_workspace
    assert workspace.open_pdf(source)
    controller.drain()
    request, success, _ = queued.pop(0)
    assert isinstance(request, InspectPdfDetailedRequest)
    success(window.pdf_worker.inspect_pdf_detailed(source))
    queued.clear()  # Thumbnail/display completion is controlled explicitly by each test.
    return window, controller, workspace, queued, errors


@pytest.mark.parametrize("edit", ["text", "invalid_text", "ink", "after_discard_consent"])
def test_pdf_replacement_preserves_edits_made_during_loading(qtbot, tmp_path, monkeypatch, edit):
    window, controller, workspace, queued, errors = _setup_pdf_with_controlled_requests(
        qtbot, tmp_path, monkeypatch
    )
    old_session = workspace.session
    baseline = workspace.place_text_at(20, 20, text="До загрузки")
    assert baseline is not None
    if edit != "after_discard_consent":
        workspace._saved_pages = old_session.pages
    prompts = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a: prompts.append(a[2]) or QMessageBox.StandardButton.Yes
    )
    replacement = tmp_path / "replacement.pdf"
    _make_multipage_pdf(replacement, pages=1)
    queued.clear()
    assert workspace.open_pdf(replacement)
    controller.drain()
    request, complete, _ = queued.pop(0)
    assert len(prompts) == (1 if edit == "after_discard_consent" else 0)
    if edit in ("text", "after_discard_consent"):
        added = workspace.place_text_at(20, 65, text="Во время загрузки")
        assert added is not None
    elif edit == "invalid_text":
        workspace.text_edit.setPlainText("")
        assert workspace._draft_text_overrides
    else:
        workspace.canvas._ink_points = [(12, 12), (20, 20)]
    pages = old_session.pages
    history = workspace.history.current
    saved = workspace._saved_pages
    drafts = dict(workspace._draft_text_overrides)
    complete(window.pdf_worker.inspect_pdf_detailed(request.path))
    assert workspace.session is old_session
    assert workspace.session.pages == pages
    assert workspace.history.current == history
    assert workspace._saved_pages == saved
    assert workspace._draft_text_overrides == drafts
    assert "отменено" in window.statusBar().currentMessage()
    if edit == "ink":
        assert workspace.canvas._ink_points == [(12, 12), (20, 20)]
    assert not errors
    # A fresh explicit open still succeeds when no further edits arrive.
    queued.clear()
    assert workspace.open_pdf(replacement, force=True)
    controller.drain()
    request, complete, _ = queued.pop(0)
    complete(window.pdf_worker.inspect_pdf_detailed(request.path))
    assert workspace.session is not old_session
    assert workspace.session.page_count == 1
    window.close()


def test_png_signature_original_stays_protected_across_workspaces_and_removal(
    qtbot, tmp_path, monkeypatch, synthetic_card
):
    window, controller, workspace, queued, errors = _setup_pdf_with_controlled_requests(
        qtbot, tmp_path, monkeypatch
    )
    signature = tmp_path / "signature.png"
    Image.new("RGBA", (80, 40), (10, 20, 30, 150)).save(signature)
    original = signature.read_bytes()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **kw: (str(signature), ""))
    overlay = workspace.open_png_signature_dialog()
    assert overlay is not None
    assert signature in window.original_paths
    assert window.original_guard.is_protected(signature)
    workspace.delete_overlay(overlay.id)
    workspace.undo()
    workspace.redo()
    assert window.original_guard.is_protected(signature)
    alias = tmp_path / "signature-alias.png"
    alias.symlink_to(signature)
    assert window.original_guard.is_protected(alias)
    card = tmp_path / "card.png"
    synthetic_card.save(card)
    window.set_mode(MODE_CARDS)
    window.import_paths([card])
    controller.drain()
    window.assign_selected("front")
    controller.drain()
    prompts = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a: prompts.append(True) or QMessageBox.StandardButton.Yes
    )
    for path in (signature, alias):
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(path), ""))
        window.save("png")
        controller.drain()
        assert signature.read_bytes() == original
    assert len(errors) == 2 and all("оригинал" in error for error in errors)
    assert not prompts
    assert window.checkpoints.last_export_record() is None
    window.close()


def test_pdf_ui_page_cache_bounds_lru_rotation_and_uncached_large_page(
    qtbot, tmp_path, monkeypatch
):
    from cardprint.pdf_worker import RenderedImage, RenderEditorPageRequest
    from cardprint.ui.pdf_view import PDF_PAGE_IMAGE_CACHE_BYTES

    window, controller, workspace, queued, errors = _setup_pdf_with_controlled_requests(
        qtbot, tmp_path, monkeypatch, pages=41
    )
    cache = workspace._page_images
    assert cache.max_bytes == PDF_PAGE_IMAGE_CACHE_BYTES == 64 * 1024 * 1024
    width, height = 330, 210
    raster = RenderedImage(width, height, bytes([255]) * (width * height * 3))
    page_bytes = width * height * 4  # Conservative accounting for Pillow RGB storage.
    cache.max_bytes = page_bytes * 2
    page_ids = [p.page_id for p in workspace.session.pages]

    def visit(index):
        queued.clear()
        if workspace.pages_list.currentRow() == index:
            workspace._render_current_page(preserve_view=False)
        else:
            workspace.pages_list.setCurrentRow(index)
        requests = [
            (r, success) for r, success, _ in queued if isinstance(r, RenderEditorPageRequest)
        ]
        for _, success in requests:
            success(raster)
        assert cache.current_bytes <= cache.max_bytes
        assert workspace.canvas._pixmap_item is not None
        return requests

    for index in range(41):
        assert visit(index)
    assert cache.entry_count == 2
    assert cache.current_bytes == 2 * page_bytes
    assert cache.evictions == 39
    assert not visit(39)  # Touch the older entry: it must now be most recently used.
    assert visit(0)  # Evicted pages render again, without losing the session.
    assert cache.get((page_ids[40], 0)) is None
    assert cache.get((page_ids[39], 0)) is not None
    assert cache.get((page_ids[0], 0)) is not None  # Keep the current rotation most recent.
    queued.clear()
    workspace.rotate_current_page()
    render_request, callback, _ = next(
        item for item in queued if isinstance(item[0], RenderEditorPageRequest)
    )
    assert render_request.extra_turns == 1
    callback(RenderedImage(height, width, raster.rgb_bytes))
    assert cache.get((page_ids[0], 90)) is not None
    assert cache.get((page_ids[0], 0)) is not None
    assert workspace.session.page_count == 41
    cache.clear()
    cache.max_bytes = 1
    assert visit(2)
    assert cache.entry_count == cache.current_bytes == 0
    assert workspace.canvas._pixmap_item is not None  # Display without retaining an oversized page.
    assert not errors
    window.close()
    assert cache.current_bytes == 0


@pytest.mark.parametrize("mode", [MODE_CARDS, MODE_PDF])
def test_print_cancel_and_draft_guards_leave_checkpoints_untouched(
    qtbot, tmp_path, synthetic_card, monkeypatch, mode
):
    import cardprint.ui.window as window_module

    if mode == MODE_CARDS:
        window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    else:
        window, controller, workspace, _, _ = _setup_pdf_with_controlled_requests(
            qtbot, tmp_path, monkeypatch
        )
        workspace.place_text_at(20, 20, text="На печать")
    prompts = []
    errors = []
    monkeypatch.setattr(window, "show_error", errors.append)
    monkeypatch.setattr(window_module, "choose_printer", lambda *args: prompts.append(args) or None)
    saved_cards = window.checkpoints.last_export_record()
    saved_pdf = getattr(window.pdf_workspace, "_saved_pages", None)
    window._sync_toolbar_for_active_mode()
    assert window.print_action.isEnabled()
    assert window.print_action.shortcut().toString() == "Ctrl+P"
    window.print_action.trigger()
    assert len(prompts) == 1 and not controller.pending and not window._print_busy
    assert window.has_unsaved_changes()
    assert window.checkpoints.last_export_record() == saved_cards
    assert getattr(window.pdf_workspace, "_saved_pages", None) == saved_pdf
    if mode == MODE_CARDS:
        window.pick_points()
    else:
        workspace.text_edit.setPlainText("")  # Invalid pending text must not print old text.
    assert not window.print_document()
    assert len(prompts) == 1 and errors
    window.close()


def _test_print_device(monkeypatch, tmp_path):
    from PySide6.QtPrintSupport import QPrinter

    import cardprint.ui.window as window_module
    from cardprint.ui.printing import set_paper

    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(tmp_path / "printer-test.pdf"))
    printer.setResolution(300)

    def choose(_parent, sizes):
        set_paper(printer, sizes[0])
        return printer

    # Only the test can use a file device; production choose_printer rejects it.
    monkeypatch.setattr(window_module, "choose_printer", choose)
    return printer


def test_a4_print_snapshot_all_sheets_and_source_change_before_spooling(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    import cardprint.ui.window as window_module

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    window.template.setCurrentIndex(window.template.findData("grid"))
    window.multi_page.setChecked(True)
    controller.drain()
    window.duplicate_active_card(8)
    controller.drain()
    assert len(window.sheets) > 1
    printer = _test_print_device(monkeypatch, tmp_path)
    errors = []
    captured = []
    jobs = []
    real_prepare = window_module.prepare_print
    monkeypatch.setattr(window, "show_error", errors.append)

    def prepare(snapshot, *args, **kwargs):
        captured.append(snapshot)
        job = real_prepare(snapshot, *args, **kwargs)
        jobs.append(job)
        return job

    monkeypatch.setattr(window_module, "prepare_print", prepare)
    sheet_count = len(window.sheets)
    assert window.print_document()
    assert not window.print_document()  # One job owns its printer exclusively.
    window.gap.setValue(20)  # Later edits cannot mutate the print snapshot.
    controller.drain()
    assert not errors
    with pymupdf.open(printer.outputFileName()) as printed:
        assert len(printed) == sheet_count
    assert len(captured[0].sheets) == sheet_count
    assert window.has_unsaved_changes() and window.checkpoints.last_export_record() is None
    assert all(not os.path.exists(job.directory.name) for job in jobs)
    # The final source check runs after page preparation and before QPainter.begin.
    os.unlink(printer.outputFileName())
    assert window.print_document()
    controller.complete_at()  # prepare + preflight; spool is still pending
    window.cards["front"].source.path.write_bytes(b"changed after preparation")
    controller.drain()
    assert errors and not os.path.exists(printer.outputFileName())
    assert all(not os.path.exists(job.directory.name) for job in jobs)
    assert not window._print_busy
    window.close()


def test_pdf_print_snapshot_survives_edits_and_mode_switch_without_marking_saved(
    qtbot, tmp_path, monkeypatch
):
    import cardprint.ui.window as window_module

    window, controller, workspace, _, errors = _setup_pdf_with_controlled_requests(
        qtbot, tmp_path, monkeypatch
    )
    workspace.place_text_at(20, 20, text="На печать")
    saved = workspace._saved_pages
    printer = _test_print_device(monkeypatch, tmp_path)
    snapshots = []
    real_prepare = window_module.prepare_print

    def prepare(snapshot, *args, **kwargs):
        snapshots.append(snapshot)
        return real_prepare(snapshot, *args, **kwargs)

    monkeypatch.setattr(window_module, "prepare_print", prepare)
    assert window.print_document()
    workspace.place_text_at(20, 65, text="После начала печати")
    window.set_mode(MODE_CARDS)
    controller.drain()
    assert not errors
    assert len(snapshots[0].pdf.pages[0].overlays) == 1
    assert len(workspace.session.pages[0].overlays) == 2
    assert workspace._saved_pages == saved and workspace.is_dirty()
    assert workspace.last_exported_path is None
    assert window.checkpoints.last_export_record() is None
    with pymupdf.open(printer.outputFileName()) as printed:
        assert len(printed) == 2
    window.close()


def test_close_during_print_preparation_cleans_pages_without_submitting(
    qtbot, tmp_path, synthetic_card, monkeypatch
):
    import cardprint.ui.window as window_module

    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    printer = _test_print_device(monkeypatch, tmp_path)
    jobs = []
    real_prepare = window_module.prepare_print

    def prepare(*args, **kwargs):
        job = real_prepare(*args, **kwargs)
        jobs.append(job)
        return job

    monkeypatch.setattr(window_module, "prepare_print", prepare)
    assert window.print_document()
    window.close()
    assert window._closing
    controller.drain()
    QApplication.processEvents()
    assert window._closed
    assert jobs and all(not os.path.exists(job.directory.name) for job in jobs)
    assert not os.path.exists(printer.outputFileName())


def test_autodetect_honors_generation_and_manual_draft_without_overwriting(
    qtbot, tmp_path, synthetic_card
):
    window, controller = _setup_front_with_controller(qtbot, tmp_path, synthetic_card)
    card = window.cards["front"]
    manual_pts = ((20.0, 20.0), (800.0, 25.0), (795.0, 510.0), (25.0, 505.0))
    window.selection_changed(manual_pts)
    controller.drain()
    assert card.points == manual_pts

    stale_pts = ((100.0, 100.0), (500.0, 100.0), (500.0, 400.0), (100.0, 400.0))
    fresh_pts = ((30.0, 35.0), (780.0, 40.0), (775.0, 495.0), (35.0, 490.0))

    # 1. Newer autodetect request supersedes an earlier in-flight autodetect result.
    window.autodetect()
    assert len(controller.pending) == 1
    first_task = controller.pending[-1]
    window.autodetect()
    assert len(controller.pending) == 2
    second_task = controller.pending[-1]

    first_task.success(stale_pts)
    assert card.points == manual_pts
    second_task.success(fresh_pts)
    controller.drain()
    assert card.points == fresh_pts

    # 2. Starting manual 4-point entry supersedes an in-flight autodetect without overwriting draft.
    window.selection_changed(manual_pts)
    controller.drain()
    window.autodetect()
    superseded_task = controller.pending[-1]
    window.pick_points()
    assert window.is_drafting() and window.draft_side == "front"

    superseded_task.success(stale_pts)
    assert card.points == manual_pts
    assert window.is_drafting() and window.draft_side == "front"
    qtbot.keyClick(window.editor, Qt.Key.Key_Escape)
    controller.drain()
    assert not window.is_drafting()
    assert card.points == manual_pts

    # 3. Abstention (None) preserves manual selection, allows immediate 4-point pick,
    #    and never claims an uncalibrated percentage confidence score.
    window.autodetect()
    abstain_task = controller.pending[-1]
    abstain_task.success(None)
    assert card.points == manual_pts
    assert "%" not in window.statusBar().currentMessage()
    window.pick_points()
    assert window.is_drafting()
    window.close()
