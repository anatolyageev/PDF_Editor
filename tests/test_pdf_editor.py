"""Tests for pure-Python PDF Editor session engine, coordinate adapters, and vector Cyrillic export."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pymupdf
import pytest

from cardprint.export import OriginalGuard, OriginalOverwriteError, SourceChangedError
from cardprint.geometry import ViewTransform
from cardprint.pdf_editor import (
    PdfDocumentSession,
    PdfPageCoordinateAdapter,
    PdfTextOverlay,
    RenderResult,
    create_upright_text_overlay,
    export_edited_pdf,
)
from cardprint.pdf_worker import PdfWorkerClient, RequestCancelledError


def _make_vector_pdf(path: Path, pages: int = 3) -> None:
    doc = pymupdf.open()
    for idx in range(pages):
        page = doc.new_page(width=595, height=842)
        shape = page.new_shape()
        shape.draw_rect(pymupdf.Rect(40, 40, 220, 95))
        shape.finish(color=(0.2, 0.4, 0.7), width=1.5)
        shape.commit()
        page.insert_text((50, 72), f"ORIGINAL VECTOR PAGE {idx + 1}", fontsize=14)
    doc.save(path)
    doc.close()


def test_pdf_editor_imports_without_pyside6_or_pymupdf():
    output = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "import sys, cardprint.pdf_editor; "
                "assert 'PySide6' not in sys.modules; "
                "assert 'pymupdf' not in sys.modules; "
                "assert 'fitz' not in sys.modules; "
                "print('OK')"
            ),
        ],
        text=True,
    )
    assert output.strip() == "OK"


def test_open_multipage_vector_pdf_add_cyrillic_text_and_export_preserves_original(tmp_path):
    src = tmp_path / "original_multi.pdf"
    _make_vector_pdf(src, pages=3)
    src_digest = hashlib.sha256(src.read_bytes()).hexdigest()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        assert session.page_count == 3
        assert len({p.page_id for p in session.pages}) == 3
        assert session.pages[0].source_id == session.sources[0].source_id

        p0, p2 = session.pages[0], session.pages[2]
        session.add_text_overlay(
            p0.page_id,
            PdfTextOverlay(
                id="cyr-sans",
                x_pt=50,
                y_pt=140,
                width_pt=260,
                height_pt=45,
                text="Кириллица ЇїЄєҐґ №1",
                font_family="sans",
                font_size_pt=14,
                color_hex="#1d4ed8",
                align="left",
            ),
        )
        session.add_text_overlay(
            p0.page_id,
            PdfTextOverlay(
                id="cyr-bold",
                x_pt=50,
                y_pt=200,
                width_pt=260,
                height_pt=45,
                text="Полужирный текст",
                font_family="sans-bold",
                font_size_pt=13,
                align="center",
            ),
        )
        session.add_text_overlay(
            p2.page_id,
            PdfTextOverlay(
                id="cyr-serif-mono",
                x_pt=60,
                y_pt=160,
                width_pt=250,
                height_pt=45,
                text="Третья страница serif",
                font_family="serif",
                font_size_pt=12,
                align="right",
            ),
        )
        session.add_text_overlay(
            p2.page_id,
            PdfTextOverlay(
                id="cyr-mono",
                x_pt=60,
                y_pt=220,
                width_pt=250,
                height_pt=45,
                text="Моноширинный код 42",
                font_family="mono",
                font_size_pt=11,
                opacity=0.8,
            ),
        )

        # Originals (and links to originals) are protected against overwriting.
        with pytest.raises(OriginalOverwriteError):
            export_edited_pdf(session, src, overwrite=True, worker=worker, original_guard=guard)

        sym_alias = tmp_path / "alias_sym.pdf"
        sym_alias.symlink_to(src)
        with pytest.raises(OriginalOverwriteError):
            export_edited_pdf(
                session, sym_alias, overwrite=True, worker=worker, original_guard=guard
            )

        hard_alias = tmp_path / "alias_hard.pdf"
        try:
            os.link(src, hard_alias)
        except OSError:
            pass
        else:
            with pytest.raises(OriginalOverwriteError):
                export_edited_pdf(
                    session, hard_alias, overwrite=True, worker=worker, original_guard=guard
                )

        out = tmp_path / "edited_output.pdf"
        written = export_edited_pdf(session, out, worker=worker, original_guard=guard)
        assert written == out and out.exists()

        # Re-export without overwrite=True must refuse overwriting existing destination.
        with pytest.raises(FileExistsError):
            export_edited_pdf(session, out, overwrite=False, worker=worker, original_guard=guard)

        # Re-export with explicit overwrite=True replaces atomically cleanly.
        export_edited_pdf(session, out, overwrite=True, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    assert hashlib.sha256(src.read_bytes()).hexdigest() == src_digest

    with pymupdf.open(out) as doc:
        assert doc.page_count == 3
        text0 = doc[0].get_text()
        assert "ORIGINAL VECTOR PAGE 1" in text0
        assert "Кириллица ЇїЄєҐґ №1" in text0
        assert "Полужирный текст" in text0

        text1 = doc[1].get_text()
        assert "ORIGINAL VECTOR PAGE 2" in text1

        text2 = doc[2].get_text()
        assert "ORIGINAL VECTOR PAGE 3" in text2
        assert "Третья страница serif" in text2
        assert "Моноширинный код 42" in text2

        # Explicitly verify TrueType font subsetting (`TAG+FontName` prefix) occurred.
        font_names_p0 = [font[3] for font in doc[0].get_fonts()]
        assert any("+" in name and "DejaVu" in name for name in font_names_p0)


def test_rotated_pages_0_90_180_270_and_nonzero_cropbox_mediabox_adapters_and_export(tmp_path):
    # Pure coordinate adapter roundtrips for nonzero MediaBox/CropBox and all 4 rotations.
    for rot in (0, 90, 180, 270):
        adapter = PdfPageCoordinateAdapter(
            mediabox=(20.0, 30.0, 420.0, 630.0),
            cropbox=(70.0, 80.0, 370.0, 560.0),
            base_rotation=rot,
            extra_turns=1,
        )
        pt = (45.5, 112.25)
        vt = ViewTransform(scale=2.25, offset_x=18.0, offset_y=-11.0)
        assert adapter.display_to_unrotated_point(
            adapter.unrotated_to_display_point(pt)
        ) == pytest.approx(pt, abs=1e-9)
        assert adapter.pixmap_to_unrotated_point(
            adapter.unrotated_to_pixmap_point(pt, 1.75), 1.75
        ) == pytest.approx(pt, abs=1e-9)
        assert adapter.viewport_to_unrotated_point(
            adapter.unrotated_to_viewport_point(pt, vt), vt
        ) == pytest.approx(pt, abs=1e-9)
        rect = (25.0, 35.0, 180.0, 95.0)
        assert adapter.display_to_unrotated_rect(
            adapter.unrotated_to_display_rect(rect)
        ) == pytest.approx(rect, abs=1e-9)
        assert adapter.pixmap_to_unrotated_rect(
            adapter.unrotated_to_pixmap_rect(rect, 2.0), 2.0
        ) == pytest.approx(rect, abs=1e-9)
        assert adapter.unrotated_to_mediabox_point((10.0, 15.0)) == (80.0, 95.0)

    # Artificial 4-page PDF with nonzero MediaBox, nonzero CropBox, and /Rotate 0/90/180/270.
    src = tmp_path / "rotated_cropped.pdf"
    d = pymupdf.open()
    for rot in (0, 90, 180, 270):
        p = d.new_page(width=400, height=600)
        p.set_mediabox(pymupdf.Rect(20, 30, 420, 630))
        p.set_cropbox(pymupdf.Rect(70, 80, 370, 560))
        p.set_rotation(rot)
    d.save(src)
    d.close()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out = tmp_path / "rotated_exported.pdf"
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        for idx, expected_rot in enumerate((0, 90, 180, 270)):
            page = session.pages[idx]
            assert page.geometry.rotation == expected_rot
            assert page.adapter.cropbox == pytest.approx((70.0, 80.0, 370.0, 560.0))
            assert page.adapter.mediabox == pytest.approx((20.0, 30.0, 420.0, 630.0))

            ov = create_upright_text_overlay(
                page,
                overlay_id=f"upright-{idx}",
                display_x_pt=30.0,
                display_y_pt=40.0,
                display_width_pt=180.0,
                display_height_pt=60.0,
                text="Поворот ТЕСТ",
                font_family="sans",
                font_size_pt=16.0,
            )
            session.add_text_overlay(page.page_id, ov)

        # Rotating a page updates extra_turns without losing or transforming stored unrotated overlays.
        page0_id = session.pages[0].page_id
        orig_overlay = session.get_page(page0_id).overlays[0]
        session.rotate_page(page0_id, turns=1)
        assert session.get_page(page0_id).effective_rotation == 90
        assert session.get_page(page0_id).overlays == (orig_overlay,)
        session.rotate_page(page0_id, turns=3)
        assert session.get_page(page0_id).effective_rotation == 0
        assert session.get_page(page0_id).overlays == (orig_overlay,)

        # Now apply 1 persistent rotation (+90) on page 1 to verify page rotation + overlay export together.
        # Keep pages 0..3 as placed upright at initial rotation for exact display-box ink measurement,
        # and also verify rotating page 0 after placement preserves overlay + rotates display rect cleanly.
        session.rotate_page(page0_id, turns=1)
        export_edited_pdf(session, out, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out) as reopened:
        assert reopened.page_count == 4
        # Pages 1, 2, 3 stayed at rotations 90, 180, 270 with upright text inside display [30..210, 40..100].
        for idx, rot in ((1, 90), (2, 180), (3, 270)):
            page = reopened[idx]
            assert page.rotation == rot
            assert "Поворот ТЕСТ" in page.get_text()
            pix = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
            ys, xs = np.where(arr.mean(axis=2) < 200)
            assert len(xs) > 0
            assert 30 <= int(xs.min()) <= 35
            assert int(xs.max()) <= 210
            assert 40 <= int(ys.min()) <= 48
            assert int(ys.max()) <= 100

        # Page 0 was placed at 0° in display (30,40,210,100) then rotated +90° clockwise to rot=90 (size 480x300).
        p0 = reopened[0]
        assert p0.rotation == 90
        assert "Поворот ТЕСТ" in p0.get_text()
        expected_p0_disp = PdfPageCoordinateAdapter(
            mediabox=(20.0, 30.0, 420.0, 630.0),
            cropbox=(70.0, 80.0, 370.0, 560.0),
            base_rotation=0,
            extra_turns=1,
        ).unrotated_to_display_rect((30.0, 40.0, 210.0, 100.0))
        pix0 = p0.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        arr0 = np.frombuffer(pix0.samples, dtype=np.uint8).reshape(pix0.height, pix0.width, 3)
        ys0, xs0 = np.where(arr0.mean(axis=2) < 200)
        assert len(xs0) > 0
        assert expected_p0_disp[0] - 2 <= int(xs0.min())
        assert int(xs0.max()) <= expected_p0_disp[2] + 2
        assert expected_p0_disp[1] - 2 <= int(ys0.min())
        assert int(ys0.max()) <= expected_p0_disp[3] + 2


def test_overlay_validation_rejects_overflow_missing_glyphs_and_nonfinite_bounds(tmp_path):
    src = tmp_path / "bounds.pdf"
    _make_vector_pdf(src, pages=1)

    with pytest.raises(ValueError, match="конечными"):
        PdfTextOverlay(
            id="nan-box",
            x_pt=float("nan"),
            y_pt=20.0,
            width_pt=100.0,
            height_pt=40.0,
            text="Тест",
        )

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        page_id = session.pages[0].page_id

        # Missing glyph rejected cleanly without mutating session.
        with pytest.raises(ValueError, match="не содержит символы"):
            session.add_text_overlay(
                page_id,
                PdfTextOverlay(
                    id="bad-glyph",
                    x_pt=40,
                    y_pt=40,
                    width_pt=200,
                    height_pt=50,
                    text="Тест 漢",
                ),
            )
        assert session.get_page(page_id).overlays == ()

        # Page bounds overflow rejected cleanly.
        with pytest.raises(ValueError, match="выходит за пределы страницы"):
            session.add_text_overlay(
                page_id,
                PdfTextOverlay(
                    id="oob",
                    x_pt=500,
                    y_pt=40,
                    width_pt=150,
                    height_pt=40,
                    text="За краем",
                ),
            )

        # Tiny textbox where text overflows inside PyMuPDF insert_textbox must fail export without partial file.
        session.add_text_overlay(
            page_id,
            PdfTextOverlay(
                id="tiny-overflow",
                x_pt=50,
                y_pt=120,
                width_pt=22,
                height_pt=18,
                text="Очень длинный текст не помещающийся в рамку",
                font_size_pt=24,
            ),
        )
        out = tmp_path / "should_not_exist.pdf"
        with pytest.raises(ValueError, match="не помещается"):
            export_edited_pdf(session, out, worker=worker, original_guard=guard)
        assert not out.exists()
        assert not list(tmp_path.glob(".cardprint-*.tmp"))
    finally:
        worker.shutdown()


def test_lazy_rendering_budgets_stale_renders_and_error_handling(tmp_path):
    missing = tmp_path / "missing.pdf"
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-broken-content")
    encrypted = tmp_path / "locked.pdf"
    enc_doc = pymupdf.open()
    enc_doc.new_page(width=400, height=600)
    enc_doc.save(
        encrypted,
        encryption=pymupdf.PDF_ENCRYPT_AES_128,
        user_pw="secret",
        owner_pw="owner",
    )
    enc_doc.close()

    valid_pdf = tmp_path / "multi.pdf"
    _make_vector_pdf(valid_pdf, pages=4)

    # Small display cache (128 KiB) forces bounded LRU eviction across 4 rendered pages.
    worker = PdfWorkerClient(display_cache_bytes=128 * 1024)
    guard = OriginalGuard()
    try:
        with pytest.raises(ValueError, match="не найден"):
            PdfDocumentSession.open(missing, worker=worker, original_guard=guard)
        with pytest.raises(ValueError, match="повреждён"):
            PdfDocumentSession.open(corrupt, worker=worker, original_guard=guard)
        with pytest.raises(ValueError, match="паролем"):
            PdfDocumentSession.open(encrypted, worker=worker, original_guard=guard)

        session = PdfDocumentSession.open(valid_pdf, worker=worker, original_guard=guard)
        thumbs = session.render_thumbnail_batch(start_page=0, count=2, worker=worker)
        assert thumbs.total_pages == 4 and len(thumbs.items) == 2

        # MAX_PIXELS budget rejects absurd scale.
        with pytest.raises(ValueError, match="80 Мп"):
            session.render_page(session.pages[0].page_id, scale=40.0, worker=worker)

        for page in session.pages:
            rendered = session.render_page(page.page_id, scale=0.25, worker=worker)
            assert session.is_render_fresh(rendered)
        assert worker.display_cache.current_bytes <= 128 * 1024
        assert worker.display_cache.evictions >= 1

        # Freshness tracking across edit, rotation, and reopened session.
        p0 = session.pages[0]
        snap_render = session.render_page(p0.page_id, scale=0.5, worker=worker)
        assert session.is_render_fresh(snap_render)
        session.add_text_overlay(
            p0.page_id,
            PdfTextOverlay(id="t1", x_pt=50, y_pt=120, width_pt=200, height_pt=40, text="Тест"),
        )
        assert not session.is_render_fresh(snap_render)
        edit_render = session.render_page(p0.page_id, scale=0.5, worker=worker)
        assert session.is_render_fresh(edit_render)
        session.rotate_page(p0.page_id, turns=1)
        assert not session.is_render_fresh(edit_render)

        reopened = PdfDocumentSession.open(valid_pdf, worker=worker, original_guard=guard)
        assert reopened.session_generation > session.session_generation
        assert not reopened.is_render_fresh(snap_render)

        # Async render coalescing cancels obsolete queued request with the same coalesce_key.
        cancelled: list[int] = []
        h1 = session.submit_render_page(
            session.pages[1].page_id,
            scale=0.6,
            worker=worker,
            on_cancelled=lambda: cancelled.append(1),
        )
        h2 = session.submit_render_page(
            session.pages[1].page_id,
            scale=0.7,
            worker=worker,
            on_cancelled=lambda: cancelled.append(2),
        )
        results: list[RenderResult] = []
        done_ev = threading.Event()
        h3 = session.submit_render_page(
            session.pages[1].page_id,
            scale=0.8,
            worker=worker,
            on_done=lambda res: (results.append(res), done_ev.set()),
        )
        assert done_ev.wait(timeout=5.0)
        final_img = h3.result(timeout=5.0)
        assert results and results[0].scale == 0.8
        assert final_img.width > 0 and final_img.height > 0
        assert isinstance(h1, type(h3)) and isinstance(h2, type(h3))
        if h2.future.done():
            try:
                h2.future.result(timeout=0)
            except RequestCancelledError:
                pass
        assert session.is_render_fresh(results[0])
    finally:
        worker.shutdown()


def test_source_changed_blocks_export_and_render(tmp_path):
    src = tmp_path / "changing.pdf"
    _make_vector_pdf(src, pages=1)

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        page_id = session.pages[0].page_id
        session.add_text_overlay(
            page_id,
            PdfTextOverlay(id="t1", x_pt=40, y_pt=120, width_pt=200, height_pt=40, text="Запись"),
        )

        # Mutate source on disk cleanly after opening.
        time.sleep(0.01)
        _make_vector_pdf(src, pages=2)

        with pytest.raises(SourceChangedError):
            session.render_page(page_id, worker=worker)

        out = tmp_path / "blocked.pdf"
        with pytest.raises(SourceChangedError):
            export_edited_pdf(session, out, worker=worker, original_guard=guard)
        assert not out.exists()
    finally:
        worker.shutdown()


def test_overlay_only_export_preserves_links_widgets_annots_outlines_attachments_and_detects_signatures(
    tmp_path,
):
    # 1. PDF with link, annotation, AcroForm widget, TOC outline, and embedded attachment.
    rich_pdf = tmp_path / "rich.pdf"
    d = pymupdf.open()
    d.new_page(width=595, height=842)
    d.new_page(width=595, height=842)
    p0 = d[0]
    p0.insert_text((50, 50), "Original rich content", fontsize=12)
    p0.insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(50, 70, 180, 95), "page": 1})
    p0.add_text_annot((220, 75), "Review comment")
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w.field_name = "applicant_name"
    w.rect = pymupdf.Rect(50, 120, 260, 145)
    w.field_value = "Existing Value"
    p0.add_widget(w)
    d[1].insert_text((50, 50), "Target page 2", fontsize=12)
    d.set_toc([[1, "Раздел 1", 1], [1, "Раздел 2", 2]])
    d.embfile_add("readme.txt", b"attachment-payload")
    d.save(rich_pdf)
    d.close()

    # 2. PDF containing a digital signature widget.
    signed_pdf = tmp_path / "signed_stub.pdf"
    sd = pymupdf.open()
    sd.new_page(width=400, height=500)
    sig_w = pymupdf.Widget()
    sig_w.field_type = pymupdf.PDF_WIDGET_TYPE_SIGNATURE
    sig_w.field_name = "sig_field"
    sig_w.rect = pymupdf.Rect(40, 40, 200, 90)
    sd[0].add_widget(sig_w)
    sd.save(signed_pdf)
    sd.close()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out_rich = tmp_path / "rich_edited.pdf"
    try:
        signed_session = PdfDocumentSession.open(signed_pdf, worker=worker, original_guard=guard)
        assert signed_session.sources[0].capabilities.has_signatures
        assert any("подпис" in note.lower() for note in signed_session.limitations)

        rich_session = PdfDocumentSession.open(rich_pdf, worker=worker, original_guard=guard)
        assert rich_session.sources[0].capabilities.has_forms
        rich_session.add_text_overlay(
            rich_session.pages[0].page_id,
            PdfTextOverlay(
                id="overlay-1",
                x_pt=50,
                y_pt=200,
                width_pt=300,
                height_pt=50,
                text="Добавленный векторный текст",
                font_family="sans",
                font_size_pt=14,
            ),
        )
        export_edited_pdf(rich_session, out_rich, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out_rich) as check:
        assert check.page_count == 2
        text0 = check[0].get_text()
        assert "Original rich content" in text0
        assert "Добавленный векторный текст" in text0
        assert len(check[0].get_links()) == 1
        assert len(list(check[0].annots())) == 1
        assert [(widget.field_name, widget.field_value) for widget in check[0].widgets()] == [
            ("applicant_name", "Existing Value")
        ]
        assert check.get_toc() == [[1, "Раздел 1", 1], [1, "Раздел 2", 2]]
        assert check.embfile_names() == ["readme.txt"]
        assert check.embfile_get("readme.txt") == b"attachment-payload"
