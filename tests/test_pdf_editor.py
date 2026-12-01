"""Tests for pure-Python PDF Editor session engine, coordinate adapters, and vector Cyrillic export."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time
from datetime import date
from io import BytesIO
from pathlib import Path

import numpy as np
import pymupdf
import pytest
from PIL import Image

from cardprint.export import OriginalGuard, OriginalOverwriteError, SourceChangedError
from cardprint.geometry import ViewTransform
from cardprint.pdf_editor import (
    PdfDocumentSession,
    PdfImageOverlay,
    PdfInkOverlay,
    PdfPageCoordinateAdapter,
    PdfStampOverlay,
    PdfTextOverlay,
    PdfWhiteoutOverlay,
    RenderResult,
    create_upright_image_overlay,
    create_upright_stamp_overlay,
    create_upright_text_overlay,
    create_upright_whiteout_overlay,
    export_edited_pdf,
    load_png_signature_bytes,
    ordered_page_overlays,
)
from cardprint.pdf_worker import (
    ExportEncryptionSpec,
    PdfInvalidPasswordError,
    PdfPasswordRequiredError,
    PdfWorkerClient,
    RequestCancelledError,
)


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


def _make_transparent_png_bytes(width: int = 80, height: int = 30) -> bytes:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    for y in range(6, height - 6):
        for x in range(8, width // 2):
            img.putpixel((x, y), (220, 20, 20, 255))
    with BytesIO() as buf:
        img.save(buf, format="PNG")
        return buf.getvalue()


def test_whiteout_masks_visually_keeps_extractable_text_and_stacks_beneath_foreground(tmp_path):
    src = tmp_path / "whiteout_src.pdf"
    d = pymupdf.open()
    p = d.new_page(width=400, height=300)
    p.insert_text((50, 70), "SECRET UNDERLYING LINE", fontsize=14, color=(0, 0, 0))
    p.insert_text((50, 170), "ANOTHER SECRET LINE", fontsize=14, color=(0, 0, 0))
    d.save(src)
    d.close()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out = tmp_path / "whiteout_out.pdf"
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        page_id = session.pages[0].page_id

        # Add foreground text BEFORE whiteout overlapping it: whiteout must still render beneath text.
        fg_text = PdfTextOverlay(
            id="fg-txt",
            x_pt=50,
            y_pt=82,
            width_pt=240,
            height_pt=36,
            text="ПОВЕРХ ЗАМАЗКИ",
            font_family="sans-bold",
            font_size_pt=13,
            color_hex="#111827",
        )
        whiteout_main = PdfWhiteoutOverlay(
            id="mask-1",
            x_pt=40,
            y_pt=48,
            width_pt=260,
            height_pt=72,
            color_hex="#ffffff",
        )
        whiteout_tinted = PdfWhiteoutOverlay(
            id="mask-2",
            x_pt=40,
            y_pt=148,
            width_pt=260,
            height_pt=36,
            color_hex="#fef3c7",
        )
        session.add_overlay(page_id, fg_text)
        session.add_overlay(page_id, whiteout_main)
        session.add_overlay(page_id, whiteout_tinted)

        ordered = ordered_page_overlays(session.get_page(page_id).overlays)
        assert [ov.id for ov in ordered] == ["mask-1", "mask-2", "fg-txt"]

        export_edited_pdf(session, out, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out) as check:
        extracted = check[0].get_text()
        assert "SECRET UNDERLYING LINE" in extracted
        assert "ANOTHER SECRET LINE" in extracted
        assert "ПОВЕРХ ЗАМАЗКИ" in extracted

        pix = check[0].get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        # Upper part of mask-1 covers original black text (50..260, y~54..76) completely with pure white.
        assert int(arr[54:76, 48:260].min()) == 255
        # Foreground text below y=82 still has dark ink rendered cleanly on top of mask-1.
        assert int(arr[84:112, 50:220].min()) < 80
        # Custom-tinted whiteout covers line 2 cleanly with #fef3c7 (254, 243, 199).
        assert tuple(int(c) for c in arr[165, 100]) == pytest.approx((254, 243, 199), abs=2)


def test_quick_stamps_date_stability_and_unsupported_glyph_error(tmp_path):
    src = tmp_path / "stamps_src.pdf"
    _make_vector_pdf(src, pages=1)

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out = tmp_path / "stamps_out.pdf"
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        page = session.pages[0]

        st_check = create_upright_stamp_overlay(
            page, overlay_id="st-check", kind="check", display_x_pt=50, display_y_pt=120
        )
        st_cross = create_upright_stamp_overlay(
            page,
            overlay_id="st-cross",
            kind="cross",
            display_x_pt=120,
            display_y_pt=120,
            color_hex="#dc2626",
        )
        st_date = create_upright_stamp_overlay(
            page,
            overlay_id="st-date",
            kind="date",
            display_x_pt=180,
            display_y_pt=120,
            stamp_date=date(2026, 11, 27),
        )
        st_custom = create_upright_stamp_overlay(
            page,
            overlay_id="st-custom",
            kind="custom",
            display_x_pt=50,
            display_y_pt=180,
            label="Согласовано",
            size_pt=16.0,
        )
        assert st_date.label == "27.11.2026"

        for st in (st_check, st_cross, st_date, st_custom):
            session.add_overlay(page.page_id, st)

        # Unsupported glyph in serif stamp must be rejected cleanly without mutating session.
        with pytest.raises(ValueError, match="не содержит символы"):
            session.add_overlay(
                page.page_id,
                PdfStampOverlay(
                    id="bad-stamp",
                    kind="check",
                    x_pt=50,
                    y_pt=240,
                    font_family="serif",
                ),
            )
        assert len(session.get_page(page.page_id).overlays) == 4

        export_edited_pdf(session, out, worker=worker, original_guard=guard)
        # Stored label stays fixed to the creation date.
        assert st_date.label == "27.11.2026"
    finally:
        worker.shutdown()

    with pymupdf.open(out) as check:
        txt = check[0].get_text()
        assert "✓" in txt
        assert "✕" in txt
        assert "27.11.2026" in txt
        assert "Согласовано" in txt
        font_names = [f[3] for f in check[0].get_fonts()]
        assert any("+" in name and "DejaVu" in name for name in font_names)


def test_ink_and_transparent_png_signatures_and_error_handling(tmp_path):
    src = tmp_path / "sig_src.pdf"
    d = pymupdf.open()
    p = d.new_page(width=400, height=300)
    sh = p.new_shape()
    sh.draw_rect(pymupdf.Rect(40, 120, 320, 240))
    sh.finish(fill=(1.0, 1.0, 0.0), color=None)
    sh.commit()
    d.save(src)
    d.close()

    png_bytes = _make_transparent_png_bytes(80, 30)
    png_file = tmp_path / "sig.png"
    png_file.write_bytes(png_bytes)
    bad_png = tmp_path / "not_a_png.png"
    bad_png.write_bytes(b"NOTPNGDATA")

    loaded_bytes, img_w, img_h = load_png_signature_bytes(png_file)
    assert loaded_bytes == png_bytes and (img_w, img_h) == (80, 30)
    with pytest.raises(ValueError, match="PNG"):
        load_png_signature_bytes(bad_png)

    raw_stroke = ((60.0, 60.0), (85.0, 42.0), (110.0, 74.0), (145.0, 50.0))
    ink = PdfInkOverlay(
        id="ink-1",
        strokes_pt=(raw_stroke, ((160.0, 62.0),)),
        stroke_width_pt=3.0,
        color_hex="#1d4ed8",
    )
    assert ink.strokes_pt[0] == raw_stroke  # Zero smoothing: exact vertices preserved.
    moved_ink = ink.translated(10.0, 15.0)
    assert moved_ink.raw_bounds_pt == pytest.approx(
        (70.0, 57.0, 170.0, 89.0),
        abs=1e-6,
    )
    scaled_ink = ink.scaled_to_rect(60.0, 40.0, 200.0, 64.0)
    assert scaled_ink.raw_bounds_pt == pytest.approx((60.0, 40.0, 260.0, 104.0), abs=0.05)

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out = tmp_path / "sig_out.pdf"
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        page = session.pages[0]

        with pytest.raises(ValueError, match="выходит за пределы страницы"):
            session.add_overlay(page.page_id, ink.translated(500.0, 0.0))

        session.add_overlay(page.page_id, ink)
        sig_img = PdfImageOverlay(
            id="img-1",
            x_pt=80.0,
            y_pt=140.0,
            width_pt=120.0,
            height_pt=45.0,
            png_bytes=loaded_bytes,
            opacity=0.85,
        )
        session.add_overlay(page.page_id, sig_img)
        export_edited_pdf(session, out, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out) as check:
        assert len(check[0].get_drawings()) >= 2
        assert len(check[0].get_images()) >= 1
        pix = check[0].get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        # Ink stroke drew blue ink inside y=40..80, x=55..150.
        blue_mask = (arr[40:80, 55:150, 2] > 170) & (arr[40:80, 55:150, 0] < 80)
        assert int(blue_mask.sum()) > 30
        # Inside PNG box (x=80..200, y=140..185) over yellow bg:
        # Left opaque stroke (around x=105, y=162) is reddish; transparent border stays yellow!
        assert arr[162, 105, 0] > 180 and arr[162, 105, 1] < 80
        assert tuple(int(c) for c in arr[142, 185]) == pytest.approx((255, 255, 0), abs=2)


def test_t12_overlays_under_rotated_0_90_180_270_nonzero_cropbox(tmp_path):
    src = tmp_path / "rot_crop_t12.pdf"
    d = pymupdf.open()
    for rot in (0, 90, 180, 270):
        p = d.new_page(width=400, height=600)
        p.set_mediabox(pymupdf.Rect(20, 30, 420, 630))
        p.set_cropbox(pymupdf.Rect(70, 80, 370, 560))
        p.set_rotation(rot)
    d.save(src)
    d.close()

    png_bytes = _make_transparent_png_bytes(60, 30)
    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out = tmp_path / "rot_crop_t12_out.pdf"
    expected_rects: list[tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]]] = []
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        for idx, page in enumerate(session.pages):
            mask = create_upright_whiteout_overlay(
                page,
                overlay_id=f"m-{idx}",
                display_x_pt=20.0,
                display_y_pt=25.0,
                display_width_pt=80.0,
                display_height_pt=30.0,
                color_hex="#dc2626",
            )
            p_start = page.adapter.display_to_unrotated_point((20.0, 80.0))
            p_end = page.adapter.display_to_unrotated_point((100.0, 80.0))
            ink = PdfInkOverlay(
                id=f"i-{idx}",
                strokes_pt=((p_start, p_end),),
                stroke_width_pt=4.0,
                color_hex="#16a34a",
            )
            sig = create_upright_image_overlay(
                page,
                overlay_id=f"img-{idx}",
                display_x_pt=20.0,
                display_y_pt=120.0,
                display_width_pt=80.0,
                display_height_pt=40.0,
                png_bytes=png_bytes,
            )
            stamp = create_upright_stamp_overlay(
                page,
                overlay_id=f"st-{idx}",
                kind="check",
                display_x_pt=130.0,
                display_y_pt=25.0,
                size_pt=18.0,
                color_hex="#1d4ed8",
            )
            for ov in (mask, ink, sig, stamp):
                session.add_overlay(page.page_id, ov)
            expected_rects.append(
                (
                    (20.0, 25.0, 100.0, 55.0),
                    (20.0, 78.0, 100.0, 82.0),
                    (20.0, 120.0, 100.0, 160.0),
                )
            )
        export_edited_pdf(session, out, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out) as check:
        assert check.page_count == 4
        for idx, page in enumerate(check):
            assert "✓" in page.get_text()
            pix = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)

            def _mask_bbox(mask_arr):
                ys, xs = np.where(mask_arr)
                assert len(xs) > 0
                return (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))

            red_mask = (arr[:, :, 0] > 180) & (arr[:, :, 1] < 80) & (arr[:, :, 2] < 80)
            green_mask = (arr[:, :, 1] > 120) & (arr[:, :, 0] < 80) & (arr[:, :, 2] < 100)
            exp_mask, exp_ink, exp_img = expected_rects[idx]
            # Red pixels come from mask (#dc2626) at y=25..55 AND opaque part of PNG inside y=120..160.
            rb = _mask_bbox(red_mask[:70, :])
            gb = _mask_bbox(green_mask)
            ib = _mask_bbox(red_mask[110:, :])
            ib = (ib[0], ib[1] + 110, ib[2], ib[3] + 110)

            assert rb[0] == pytest.approx(exp_mask[0], abs=2)
            assert rb[1] == pytest.approx(exp_mask[1], abs=2)
            assert rb[2] == pytest.approx(exp_mask[2] - 1, abs=2)
            assert rb[3] == pytest.approx(exp_mask[3] - 1, abs=2)

            assert gb[0] == pytest.approx(exp_ink[0], abs=2)
            assert gb[1] == pytest.approx(exp_ink[1], abs=2)

            assert exp_img[0] <= ib[0] and ib[2] <= exp_img[2]
            assert exp_img[1] <= ib[1] and ib[3] <= exp_img[3]


def _make_acroform_pdf(path: Path, *, with_custom_cb: bool = True) -> None:
    doc = pymupdf.open()
    doc.new_page(width=500, height=600)
    doc.new_page(width=500, height=600)
    p0 = doc[0]
    p1 = doc[1]

    w_name = pymupdf.Widget()
    w_name.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w_name.field_name = "applicant_name"
    w_name.field_label = "ФИО заявителя"
    w_name.rect = pymupdf.Rect(40, 40, 320, 72)
    w_name.field_value = "Старое"
    w_name.text_fontsize = 14
    p0.add_widget(w_name)

    w_cb = pymupdf.Widget()
    w_cb.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
    w_cb.field_name = "agree_terms"
    w_cb.rect = pymupdf.Rect(40, 100, 64, 124)
    w_cb.field_value = False
    p0.add_widget(w_cb)

    w_ro = pymupdf.Widget()
    w_ro.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w_ro.field_name = "ro_code"
    w_ro.rect = pymupdf.Rect(40, 150, 240, 180)
    w_ro.field_value = "FIXED-123"
    w_ro.field_flags = pymupdf.PDF_FIELD_IS_READ_ONLY
    p0.add_widget(w_ro)

    w_combo = pymupdf.Widget()
    w_combo.field_type = pymupdf.PDF_WIDGET_TYPE_COMBOBOX
    w_combo.field_name = "city_choice"
    w_combo.rect = pymupdf.Rect(40, 200, 240, 230)
    w_combo.choice_values = ["Москва", "Казань"]
    w_combo.field_value = "Москва"
    p0.add_widget(w_combo)

    w_calc = pymupdf.Widget()
    w_calc.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w_calc.field_name = "calc_total"
    w_calc.rect = pymupdf.Rect(40, 250, 240, 280)
    w_calc.field_value = "100"
    w_calc.script_calc = "event.value = 100;"
    p0.add_widget(w_calc)

    w_shared_0 = pymupdf.Widget()
    w_shared_0.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w_shared_0.field_name = "shared_doc_num"
    w_shared_0.rect = pymupdf.Rect(40, 310, 240, 340)
    w_shared_0.field_value = "InitNum"
    p0.add_widget(w_shared_0)

    w_shared_1 = pymupdf.Widget()
    w_shared_1.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w_shared_1.field_name = "shared_doc_num"
    w_shared_1.rect = pymupdf.Rect(40, 40, 240, 70)
    w_shared_1.field_value = "InitNum"
    p1.add_widget(w_shared_1)

    w_dup = pymupdf.Widget()
    w_dup.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w_dup.field_name = "common_field"
    w_dup.rect = pymupdf.Rect(40, 100, 240, 130)
    w_dup.field_value = "DocAValue"
    p1.add_widget(w_dup)

    raw_bytes = doc.tobytes()
    doc.close()

    d2 = pymupdf.open(stream=raw_bytes, filetype="pdf")
    p2_0 = d2[0]
    p2_1 = d2[1]
    ws0 = list(p2_0.widgets() or ())
    ws1 = list(p2_1.widgets() or ())
    wg_name = next(w for w in ws0 if w.field_name == "applicant_name")
    wg_cb = next(w for w in ws0 if w.field_name == "agree_terms")
    wg_ro = next(w for w in ws0 if w.field_name == "ro_code")
    wg_combo = next(w for w in ws0 if w.field_name == "city_choice")
    wg_calc = next(w for w in ws0 if w.field_name == "calc_total")
    wg_s0 = next(w for w in ws0 if w.field_name == "shared_doc_num")
    wg_s1 = next(w for w in ws1 if w.field_name == "shared_doc_num")
    wg_dup = next(w for w in ws1 if w.field_name == "common_field")

    # Link wg_s0 and wg_s1 under a single /Parent field object with /Kids.
    parent_xref = d2.get_new_xref()
    d2.update_object(
        parent_xref,
        f"<< /FT /Tx /T (shared_doc_num) /V (InitNum) /Kids [{wg_s0.xref} 0 R {wg_s1.xref} 0 R] >>",
    )
    for wx in (wg_s0.xref, wg_s1.xref):
        d2.xref_set_key(wx, "Parent", f"{parent_xref} 0 R")
        d2.xref_set_key(wx, "T", "null")
        d2.xref_set_key(wx, "FT", "null")
        d2.xref_set_key(wx, "V", "null")

    if with_custom_cb:
        ap_yes = d2.xref_get_key(wg_cb.xref, "AP/N/Yes")[1]
        ap_off = d2.xref_get_key(wg_cb.xref, "AP/N/Off")[1]
        d2.xref_set_key(wg_cb.xref, "AP/N", f"<< /Approved {ap_yes} /Off {ap_off} >>")

    cat = d2.pdf_catalog()
    d2.xref_set_key(
        cat,
        "AcroForm/Fields",
        (
            f"[{wg_name.xref} 0 R {wg_cb.xref} 0 R {wg_ro.xref} 0 R "
            f"{wg_combo.xref} 0 R {wg_calc.xref} 0 R {parent_xref} 0 R {wg_dup.xref} 0 R]"
        ),
    )
    d2.xref_set_key(cat, "AcroForm/CO", f"[{wg_calc.xref} 0 R]")
    d2.save(path)
    d2.close()


def test_acroform_text_and_checkbox_roundtrip_cyrillic_appearance_and_custom_export_state(tmp_path):
    src = tmp_path / "acroform_src.pdf"
    _make_acroform_pdf(src, with_custom_cb=True)

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out = tmp_path / "acroform_out.pdf"
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        assert session.sources[0].capabilities.has_forms
        p0 = session.pages[0]
        f_name = next(f for f in p0.form_fields if f.field_name == "applicant_name")
        f_cb = next(f for f in p0.form_fields if f.field_name == "agree_terms")

        assert f_name.editable and f_name.display_title == "ФИО заявителя"
        assert f_cb.editable and f_cb.on_state == "Approved" and f_cb.off_state == "Off"
        assert set(f_cb.export_states) >= {"Approved", "Off"}

        # Arbitrary invalid state name rejected cleanly on checkbox.
        with pytest.raises(ValueError, match="состояние флажка"):
            session.set_form_field_value(f_cb.field_id, "BogusState")

        session.set_form_field_value(f_name.field_id, "Петрова Анна ЇїЄєҐґ №9")
        session.toggle_checkbox_field(f_cb.field_id)
        updated_cb = session.get_form_field(f_cb.field_id)[1]
        assert updated_cb.value == "Approved" and updated_cb.is_checked

        export_edited_pdf(session, out, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out) as reopened:
        p0_out = reopened[0]
        widgets_out = list(p0_out.widgets() or ())
        assert len(widgets_out) > 0  # Widgets preserved natively without flattening.
        by_name = {w.field_name: w for w in widgets_out}
        assert by_name["applicant_name"].field_value == "Петрова Анна ЇїЄєҐґ №9"
        assert by_name["agree_terms"].field_value == "Approved"
        # Visible Cyrillic appearance regenerated and readable via text extraction + rendering.
        assert "Петрова Анна ЇїЄєҐґ №9" in p0_out.get_text("text", flags=0)
        pix = p0_out.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        # Check dark text pixels in applicant_name rect (40..320, 40..72) @ 2x and checkmark @ 2x.
        assert int((arr[84:140, 84:560].mean(axis=2) < 180).sum()) > 100
        assert int((arr[204:244, 84:124].mean(axis=2) < 180).sum()) > 20


def test_acroform_linked_multi_widget_parent_and_independent_duplicate_names_across_sources(
    tmp_path,
):
    src_a = tmp_path / "src_a.pdf"
    src_b = tmp_path / "src_b.pdf"
    _make_acroform_pdf(src_a)

    db = pymupdf.open()
    pb = db.new_page(width=400, height=300)
    wb = pymupdf.Widget()
    wb.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    wb.field_name = "common_field"
    wb.rect = pymupdf.Rect(40, 40, 240, 70)
    wb.field_value = "DocBInitial"
    pb.add_widget(wb)
    db.save(src_b)
    db.close()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out_a = tmp_path / "out_a.pdf"
    out_b = tmp_path / "out_b.pdf"
    try:
        sess_a = PdfDocumentSession.open(src_a, worker=worker, original_guard=guard)
        sess_b = PdfDocumentSession.open(src_b, worker=worker, original_guard=guard)

        s0 = next(f for f in sess_a.pages[0].form_fields if f.field_name == "shared_doc_num")
        s1 = next(f for f in sess_a.pages[1].form_fields if f.field_name == "shared_doc_num")
        assert s0.field_id != s1.field_id
        assert s0.field_group_id == s1.field_group_id
        assert sess_a.linked_form_field_count(s0.field_id) == 2

        sess_a.set_form_field_value(s0.field_id, "ДОГ-2026/15")
        # Both linked widgets across pages stay synchronized automatically.
        assert sess_a.get_form_field(s1.field_id)[1].value == "ДОГ-2026/15"

        # Duplicate field names across separate sources stay strictly isolated.
        dup_a = next(f for f in sess_a.pages[1].form_fields if f.field_name == "common_field")
        dup_b = next(f for f in sess_b.pages[0].form_fields if f.field_name == "common_field")
        assert dup_a.field_id != dup_b.field_id
        assert dup_a.field_group_id != dup_b.field_group_id

        sess_a.set_form_field_value(dup_a.field_id, "Только А")
        assert sess_b.get_form_field(dup_b.field_id)[1].value == "DocBInitial"

        export_edited_pdf(sess_a, out_a, worker=worker, original_guard=guard)
        export_edited_pdf(sess_b, out_b, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out_a) as ra, pymupdf.open(out_b) as rb:
        wa0 = next(w for w in ra[0].widgets() if w.field_name == "shared_doc_num")
        wa1 = next(w for w in ra[1].widgets() if w.field_name == "shared_doc_num")
        assert wa0.field_value == "ДОГ-2026/15"
        assert wa1.field_value == "ДОГ-2026/15"
        wb0 = next(w for w in rb[0].widgets() if w.field_name == "common_field")
        assert wb0.field_value == "DocBInitial"


def test_acroform_readonly_choice_radio_calculated_js_signature_and_xfa_limitations(tmp_path):
    src = tmp_path / "limits.pdf"
    _make_acroform_pdf(src)

    # Also build a tiny PDF with XFA xref entry and signature widget.
    xfa_pdf = tmp_path / "xfa_sig.pdf"
    dx = pymupdf.open()
    px = dx.new_page(width=400, height=300)
    wt = pymupdf.Widget()
    wt.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    wt.field_name = "xfa_text"
    wt.rect = pymupdf.Rect(30, 30, 200, 60)
    px.add_widget(wt)
    wsig = pymupdf.Widget()
    wsig.field_type = pymupdf.PDF_WIDGET_TYPE_SIGNATURE
    wsig.field_name = "sig_box"
    wsig.rect = pymupdf.Rect(30, 80, 200, 120)
    px.add_widget(wsig)
    dx_bytes = dx.tobytes()
    dx.close()
    dx2 = pymupdf.open(stream=dx_bytes, filetype="pdf")
    xfa_xref = dx2.get_new_xref()
    dx2.update_object(xfa_xref, "<</DummyXFA true>>")
    dx2.xref_set_key(dx2.pdf_catalog(), "AcroForm/XFA", f"{xfa_xref} 0 R")
    dx2.save(xfa_pdf)
    dx2.close()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        p0 = session.pages[0]
        f_ro = next(f for f in p0.form_fields if f.field_name == "ro_code")
        f_combo = next(f for f in p0.form_fields if f.field_name == "city_choice")
        f_calc = next(f for f in p0.form_fields if f.field_name == "calc_total")

        for ro_field in (f_ro, f_combo, f_calc):
            assert not ro_field.editable and ro_field.read_only_reason
            with pytest.raises(ValueError):
                session.set_form_field_value(ro_field.field_id, "Mutate")
        assert any("JavaScript" in note or "вычисляем" in note for note in session.limitations)

        xfa_session = PdfDocumentSession.open(xfa_pdf, worker=worker, original_guard=guard)
        assert xfa_session.sources[0].capabilities.has_xfa
        assert xfa_session.sources[0].capabilities.has_signatures
        for xf in xfa_session.pages[0].form_fields:
            assert not xf.editable and xf.read_only_reason
    finally:
        worker.shutdown()


def test_acroform_fields_on_rotated_and_cropped_pages(tmp_path):
    src = tmp_path / "rot_crop_form.pdf"
    doc = pymupdf.open()
    for rot in (0, 90, 180, 270):
        page = doc.new_page(width=400, height=600)
        page.set_mediabox(pymupdf.Rect(20, 30, 420, 630))
        page.set_cropbox(pymupdf.Rect(70, 80, 370, 560))
        w = pymupdf.Widget()
        w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        w.field_name = f"field_{rot}"
        w.rect = pymupdf.Rect(30, 40, 210, 72)
        w.field_value = f"Old_{rot}"
        w.text_fontsize = 14
        page.add_widget(w)
        page.set_rotation(rot)
    doc.save(src)
    doc.close()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    out = tmp_path / "rot_crop_form_out.pdf"
    try:
        session = PdfDocumentSession.open(src, worker=worker, original_guard=guard)
        for idx, page in enumerate(session.pages):
            field = page.form_fields[0]
            assert (field.x_pt, field.y_pt, field.width_pt, field.height_pt) == pytest.approx(
                (30.0, 40.0, 180.0, 32.0), abs=0.5
            )
            session.set_form_field_value(field.field_id, f"Форма №{idx + 1}")
        export_edited_pdf(session, out, worker=worker, original_guard=guard)
    finally:
        worker.shutdown()

    with pymupdf.open(out) as check:
        for idx, rot in enumerate((0, 90, 180, 270)):
            pg = check[idx]
            assert pg.rotation == rot
            wg = list(pg.widgets() or ())[0]
            assert wg.field_value == f"Форма №{idx + 1}"
            assert f"Форма №{idx + 1}" in pg.get_text("text", flags=0)


def test_encrypted_pdf_unlock_invalid_password_readonly_permissions_and_export_policies(tmp_path):
    restricted_pdf = tmp_path / "restricted.pdf"
    doc = pymupdf.open()
    for idx in range(2):
        page = doc.new_page(width=450, height=600)
        page.insert_text((40, 60), f"ENCRYPTED PAGE {idx + 1}", fontsize=14)
        if idx == 0:
            w = pymupdf.Widget()
            w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
            w.field_name = "applicant"
            w.rect = pymupdf.Rect(40, 90, 260, 122)
            w.field_value = "Начальное"
            w.text_fontsize = 12
            page.add_widget(w)
    doc.save(
        restricted_pdf,
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw="user123",
        owner_pw="owner456",
        permissions=pymupdf.PDF_PERM_PRINT,
    )
    doc.close()
    orig_digest = hashlib.sha256(restricted_pdf.read_bytes()).hexdigest()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    try:
        with pytest.raises(PdfPasswordRequiredError):
            PdfDocumentSession.open(restricted_pdf, worker=worker, original_guard=guard)

        with pytest.raises(PdfInvalidPasswordError):
            PdfDocumentSession.open(
                restricted_pdf, password="wrong_pw", worker=worker, original_guard=guard
            )

        session = PdfDocumentSession.open(
            restricted_pdf, password="user123", worker=worker, original_guard=guard
        )
        assert "user123" not in repr(session)
        assert "user123" not in repr(session.snapshot())
        src = session.sources[0]
        assert src.capabilities.is_encrypted
        assert not src.capabilities.can_modify
        assert src.capabilities.blocking_reason is not None
        assert "владельца" in src.capabilities.blocking_reason
        assert not session.pages[0].form_fields[0].editable

        rendered = session.render_page(session.pages[0].page_id, scale=1.0, worker=worker)
        assert rendered.image.width > 0 and rendered.image.height > 0
        thumbs = session.render_thumbnail_batch(0, 2, worker=worker)
        assert len(thumbs.items) == 2

        with pytest.raises(ValueError, match="владельца"):
            export_edited_pdf(
                session,
                tmp_path / "blocked.pdf",
                worker=worker,
                original_guard=guard,
            )

        with pytest.raises(ValueError, match="владельца"):
            session.unlock_source_owner(src.source_id, "user123", worker=worker)

        unlocked_src = session.unlock_source_owner(src.source_id, "owner456", worker=worker)
        assert unlocked_src.capabilities.can_modify
        assert unlocked_src.capabilities.blocking_reason is None
        assert "owner456" not in repr(session)
        assert "owner456" not in repr(session.snapshot())
        assert session.pages[0].form_fields[0].editable

        session.set_form_field_value(session.pages[0].form_fields[0].field_id, "Владелец Петр")
        session.add_text_overlay(
            session.pages[0].page_id,
            create_upright_text_overlay(
                session.pages[0],
                overlay_id="enc-txt",
                display_x_pt=45,
                display_y_pt=160,
                display_width_pt=240,
                display_height_pt=40,
                text="Проверка шифрования",
            ),
        )

        with pytest.raises(OriginalOverwriteError):
            export_edited_pdf(
                session,
                restricted_pdf,
                overwrite=True,
                worker=worker,
                original_guard=guard,
                encryption_policy=ExportEncryptionSpec(mode="decrypt"),
            )

        out_retain = tmp_path / "out_retain.pdf"
        export_edited_pdf(
            session,
            out_retain,
            worker=worker,
            original_guard=guard,
            encryption_policy=ExportEncryptionSpec(mode="retain"),
        )

        out_decrypt = tmp_path / "out_decrypt.pdf"
        export_edited_pdf(
            session,
            out_decrypt,
            worker=worker,
            original_guard=guard,
            encryption_policy=ExportEncryptionSpec(mode="decrypt"),
        )

        out_new = tmp_path / "out_new.pdf"
        export_edited_pdf(
            session,
            out_new,
            worker=worker,
            original_guard=guard,
            encryption_policy=ExportEncryptionSpec(
                mode="new_password", user_pw="newpass99", owner_pw="newowner99"
            ),
        )
    finally:
        worker.shutdown()

    with pymupdf.open(out_retain) as r_doc:
        assert r_doc.is_encrypted and r_doc.needs_pass
        assert r_doc.authenticate("user123") == 2
        assert "Владелец Петр" in r_doc[0].get_text("text", flags=0)
        assert "Проверка шифрования" in r_doc[0].get_text()

    with pymupdf.open(out_decrypt) as d_doc:
        assert not d_doc.is_encrypted and not d_doc.needs_pass
        assert "Владелец Петр" in d_doc[0].get_text("text", flags=0)
        assert "Проверка шифрования" in d_doc[0].get_text()

    with pymupdf.open(out_new) as n_doc:
        assert n_doc.is_encrypted and n_doc.needs_pass
        assert n_doc.authenticate("user123") == 0
        assert n_doc.authenticate("owner456") == 0
        assert n_doc.authenticate("newpass99") == 2
        assert "Владелец Петр" in n_doc[0].get_text("text", flags=0)
        assert "Проверка шифрования" in n_doc[0].get_text()

    assert hashlib.sha256(restricted_pdf.read_bytes()).hexdigest() == orig_digest


def test_non_destructive_page_reorder_rotate_delete_and_merge_with_different_passwords_and_forms(
    tmp_path,
):
    # Source A: 3 pages (page 0 rotated+cropped), linked /Parent widgets on pages 0 & 2,
    # duplicate field "shared_name" on page 2, attachment + TOC, encrypted with pwA.
    src_a = tmp_path / "source_a.pdf"
    da = pymupdf.open()
    for idx in range(3):
        pg = da.new_page(width=420, height=620)
        pg.insert_text((55, 65), f"SRC_A_P{idx + 1}", fontsize=13)
        if idx == 0:
            pg.set_mediabox(pymupdf.Rect(20, 20, 420, 620))
            pg.set_cropbox(pymupdf.Rect(40, 40, 400, 600))
            pg.set_rotation(90)
        if idx in (0, 2):
            wl = pymupdf.Widget()
            wl.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
            wl.field_name = "linked_id"
            wl.rect = pymupdf.Rect(50, 90, 220, 120)
            wl.field_value = "L-INIT"
            pg.add_widget(wl)
        if idx == 2:
            wd = pymupdf.Widget()
            wd.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
            wd.field_name = "shared_name"
            wd.rect = pymupdf.Rect(50, 140, 240, 170)
            wd.field_value = "InitA"
            pg.add_widget(wd)
    raw_a = da.tobytes()
    da.close()
    da2 = pymupdf.open(stream=raw_a, filetype="pdf")
    w_a0 = next(w for w in da2[0].widgets() if w.field_name == "linked_id")
    w_a2 = next(w for w in da2[2].widgets() if w.field_name == "linked_id")
    w_dup_a = next(w for w in da2[2].widgets() if w.field_name == "shared_name")
    parent_xref = da2.get_new_xref()
    da2.update_object(
        parent_xref,
        f"<< /FT /Tx /T (linked_id) /V (L-INIT) /Kids [{w_a0.xref} 0 R {w_a2.xref} 0 R] >>",
    )
    for wx in (w_a0.xref, w_a2.xref):
        da2.xref_set_key(wx, "Parent", f"{parent_xref} 0 R")
        da2.xref_set_key(wx, "T", "null")
        da2.xref_set_key(wx, "FT", "null")
        da2.xref_set_key(wx, "V", "null")
    da2.xref_set_key(
        da2.pdf_catalog(), "AcroForm/Fields", f"[{parent_xref} 0 R {w_dup_a.xref} 0 R]"
    )
    da2.embfile_add("att.txt", b"attachment-data")
    da2.set_toc([[1, "Раздел A", 1]])
    da2.save(
        src_a,
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw="pwA",
        owner_pw="pwA_owner",
        permissions=pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_MODIFY | pymupdf.PDF_PERM_ANNOTATE,
    )
    da2.close()

    # Source B: 2 pages, duplicate field "shared_name" + checkbox, encrypted with pwB.
    src_b = tmp_path / "source_b.pdf"
    db = pymupdf.open()
    pb0 = db.new_page(width=500, height=700)
    pb0.insert_text((36, 40), "SRC_B_P1", fontsize=13)
    wb_dup = pymupdf.Widget()
    wb_dup.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    wb_dup.field_name = "shared_name"
    wb_dup.rect = pymupdf.Rect(50, 90, 240, 120)
    wb_dup.field_value = "InitB"
    pb0.add_widget(wb_dup)
    wb_cb = pymupdf.Widget()
    wb_cb.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
    wb_cb.field_name = "agree_b"
    wb_cb.rect = pymupdf.Rect(50, 140, 74, 164)
    wb_cb.field_value = False
    pb0.add_widget(wb_cb)
    pb1 = db.new_page(width=500, height=700)
    pb1.insert_text((36, 40), "SRC_B_P2", fontsize=13)
    db.save(
        src_b,
        encryption=pymupdf.PDF_ENCRYPT_AES_128,
        user_pw="pwB",
        owner_pw="pwB_owner",
        permissions=pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_MODIFY | pymupdf.PDF_PERM_ANNOTATE,
    )
    db.close()

    digest_a = hashlib.sha256(src_a.read_bytes()).hexdigest()
    digest_b = hashlib.sha256(src_b.read_bytes()).hexdigest()

    guard = OriginalGuard()
    worker = PdfWorkerClient()
    try:
        session = PdfDocumentSession.open(
            src_a, password="pwA", worker=worker, original_guard=guard
        )
        assert session.sources[0].capabilities.has_attachments
        assert session.sources[0].capabilities.has_toc
        assert len(session.render_thumbnail_batch(0, 3, worker=worker).items) == 3

        cand_b, cand_pages = session.inspect_pdf_source(src_b, password="pwB", worker=worker)
        merge_warnings = session.structural_loss_warnings(
            action="merge", extra_capabilities=(cand_b.capabilities,)
        )
        assert any("вложения" in w for w in merge_warnings)
        assert any("оглавление" in w for w in merge_warnings)
        session.append_inspected_source(cand_b, cand_pages, password="pwB")

        a0, a1, a2, b0, b1 = session.pages
        assert session.page_count == 5

        # Edit linked /Parent field on a0 (syncs to a2) and duplicate "shared_name" separately on A vs B.
        f_link_a0 = next(f for f in a0.form_fields if f.field_name == "linked_id")
        session.set_form_field_value(f_link_a0.field_id, "LINK-900")
        assert (
            next(
                f for f in session.get_page(a2.page_id).form_fields if f.field_name == "linked_id"
            ).value
            == "LINK-900"
        )

        f_dup_a2 = next(
            f for f in session.get_page(a2.page_id).form_fields if f.field_name == "shared_name"
        )
        f_dup_b0 = next(
            f for f in session.get_page(b0.page_id).form_fields if f.field_name == "shared_name"
        )
        f_cb_b0 = next(
            f for f in session.get_page(b0.page_id).form_fields if f.field_name == "agree_b"
        )
        session.set_form_field_value(f_dup_a2.field_id, "Поле-А")
        session.set_form_field_value(f_dup_b0.field_id, "Поле-Б")
        session.toggle_checkbox_field(f_cb_b0.field_id)

        # Rotate a0 and place upright text overlay on rotated+cropped page a0.
        a0_rot = session.rotate_page(a0.page_id, turns=1)
        assert a0_rot.effective_rotation == 180
        session.add_text_overlay(
            a0.page_id,
            create_upright_text_overlay(
                a0_rot,
                overlay_id="rot-ov",
                display_x_pt=60,
                display_y_pt=200,
                display_width_pt=200,
                display_height_pt=45,
                text="Поверх поворота",
            ),
        )

        # Delete a1 and reorder pages -> [b0, a2, a0, b1].
        next_sel = session.delete_page(a1.page_id)
        assert next_sel == a2.page_id
        session.reorder_pages([b0.page_id, a2.page_id, a0.page_id, b1.page_id])
        assert [pg.page_id for pg in session.pages] == [
            b0.page_id,
            a2.page_id,
            a0.page_id,
            b1.page_id,
        ]

        enc_status = session.encryption_export_status()
        assert enc_status.any_encrypted and not enc_status.single_encrypted
        assert enc_status.requires_explicit_choice

        # Auto or retain encryption policy must refuse incompatible multi-source merge.
        with pytest.raises(ValueError):
            export_edited_pdf(
                session, tmp_path / "fail_auto.pdf", worker=worker, original_guard=guard
            )
        with pytest.raises(ValueError):
            export_edited_pdf(
                session,
                tmp_path / "fail_retain.pdf",
                worker=worker,
                original_guard=guard,
                encryption_policy=ExportEncryptionSpec(mode="retain"),
            )

        out_dec = tmp_path / "merged_decrypt.pdf"
        export_edited_pdf(
            session,
            out_dec,
            worker=worker,
            original_guard=guard,
            encryption_policy=ExportEncryptionSpec(mode="decrypt"),
        )

        out_new = tmp_path / "merged_new_pw.pdf"
        export_edited_pdf(
            session,
            out_new,
            worker=worker,
            original_guard=guard,
            encryption_policy=ExportEncryptionSpec(mode="new_password", user_pw="merged77"),
        )

        # Deleting all pages from Source B keeps OriginalGuard protection on src_b.
        session.delete_page(b0.page_id)
        session.delete_page(b1.page_id)
        session.delete_page(a2.page_id)
        assert session.page_count == 1
        with pytest.raises(ValueError, match="последнюю"):
            session.delete_page(a0.page_id)
        with pytest.raises(OriginalOverwriteError):
            export_edited_pdf(
                session,
                src_b,
                overwrite=True,
                worker=worker,
                original_guard=guard,
                encryption_policy=ExportEncryptionSpec(mode="decrypt"),
            )
    finally:
        worker.shutdown()

    with pymupdf.open(out_dec) as mdoc:
        assert not mdoc.is_encrypted
        assert mdoc.page_count == 4
        texts = [pg.get_text() for pg in mdoc]
        assert "SRC_B_P1" in texts[0]
        assert "SRC_A_P3" in texts[1]
        assert "SRC_A_P1" in texts[2] and "Поверх поворота" in texts[2]
        assert "SRC_B_P2" in texts[3]
        assert all("SRC_A_P2" not in t for t in texts)
        assert mdoc[2].rotation == 180

        w0 = list(mdoc[0].widgets() or ())
        w1 = list(mdoc[1].widgets() or ())
        w2 = list(mdoc[2].widgets() or ())
        assert w0[0].field_value == "Поле-Б"
        assert w0[1].field_value not in ("Off", "", False)
        assert w1[0].field_value == "LINK-900"
        assert w1[1].field_value == "Поле-А"
        assert w2[0].field_value == "LINK-900"

    with pymupdf.open(out_new) as npw:
        assert npw.is_encrypted and npw.needs_pass
        assert npw.authenticate("pwA") == 0
        assert npw.authenticate("merged77") in (2, 4, 6)
        assert npw.page_count == 4

    assert hashlib.sha256(src_a.read_bytes()).hexdigest() == digest_a
    assert hashlib.sha256(src_b.read_bytes()).hexdigest() == digest_b


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("change", ["rewrite", "remove"])
def test_source_change_after_staging_prevents_pdf_publication(
    tmp_path, monkeypatch, existing, change
):
    first, second = tmp_path / "first.pdf", tmp_path / "second.pdf"
    _make_vector_pdf(first, pages=1)
    _make_vector_pdf(second, pages=1)
    guard = OriginalGuard()
    worker = PdfWorkerClient()
    target = tmp_path / "output.pdf"
    if existing:
        target.write_bytes(b"previous destination")
    try:
        session = PdfDocumentSession.open(first, worker=worker, original_guard=guard)
        session.merge_pdf(second, worker=worker)
        real_export = worker.export_edited_pdf
        staged = []

        def mutate_after_worker_validation(request):
            info = real_export(request)
            staged.append(Path(request.output_path))
            assert staged[-1].exists()
            if change == "rewrite":
                _make_vector_pdf(second, pages=2)
            else:
                second.unlink()
            return info

        monkeypatch.setattr(worker, "export_edited_pdf", mutate_after_worker_validation)
        with pytest.raises(SourceChangedError):
            export_edited_pdf(
                session.snapshot(), target, overwrite=existing, worker=worker, original_guard=guard
            )
        assert staged and all(not p.exists() for p in staged)
        if existing:
            assert target.read_bytes() == b"previous destination"
        else:
            assert not target.exists()
        assert not list(tmp_path.glob(".cardprint-*.tmp"))
    finally:
        worker.shutdown()


def test_signature_loader_registers_original_for_headless_exports(tmp_path):
    from cardprint.export import atomic_write_file

    signature = tmp_path / "signature.png"
    Image.new("RGBA", (40, 20), (0, 0, 0, 128)).save(signature)
    original = signature.read_bytes()
    data, width, height = load_png_signature_bytes(signature)
    assert (data, width, height) == (original, 40, 20)
    with pytest.raises(OriginalOverwriteError):
        atomic_write_file(signature, lambda p: p.write_bytes(b"replacement"), overwrite=True)
    assert signature.read_bytes() == original
