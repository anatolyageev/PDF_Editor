"""Isolated child-process PyMuPDF worker with coalesced scheduling and bounded caches.

This module intentionally avoids importing PySide6 and avoids importing pymupdf at
module top level. PyMuPDF is imported strictly inside the spawned child process
entry point (`_worker_main`) so parent threads and Qt UI code never load or share
live PyMuPDF objects.
"""

from __future__ import annotations

import atexit
import collections
import concurrent.futures
import contextlib
import multiprocessing
import os
import re
import threading
from dataclasses import dataclass, field, replace
from io import BytesIO
from math import isfinite
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image

PDF_DPI = 300
MAX_PIXELS = 80_000_000
THUMBNAIL_CACHE_MAX_BYTES = 32 * 1024 * 1024
DISPLAY_CACHE_MAX_BYTES = 128 * 1024 * 1024
DEFAULT_THUMBNAIL_BATCH_SIZE = 8


class RequestCancelledError(Exception):
    """Raised when a queued PDF worker request is cancelled or coalesced."""


class PdfWorkerCrashError(RuntimeError):
    """Raised when the isolated PDF child process terminates unexpectedly."""


class PdfPasswordRequiredError(ValueError):
    """Raised when opening a PDF requires a user password."""


class PdfInvalidPasswordError(ValueError):
    """Raised when a supplied PDF user or owner password fails authentication."""


class ByteLRUCache:
    """Thread-safe byte-bounded LRU cache."""

    def __init__(self, max_bytes: int):
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative.")
        self.max_bytes = int(max_bytes)
        self._items: collections.OrderedDict[Any, tuple[Any, int]] = collections.OrderedDict()
        self._current_bytes = 0
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    @property
    def current_bytes(self) -> int:
        with self._lock:
            return self._current_bytes

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._items)

    def get(self, key: Any) -> Any | None:
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                self.misses += 1
                return None
            self._items.move_to_end(key)
            self.hits += 1
            return entry[0]

    def put(self, key: Any, value: Any, nbytes: int) -> bool:
        if nbytes < 0:
            raise ValueError("nbytes must be non-negative.")
        with self._lock:
            existing = self._items.pop(key, None)
            if existing is not None:
                self._current_bytes -= existing[1]
            if nbytes > self.max_bytes:
                return False
            while self._items and self._current_bytes + nbytes > self.max_bytes:
                _, (_, evicted_bytes) = self._items.popitem(last=False)
                self._current_bytes -= evicted_bytes
                self.evictions += 1
            self._items[key] = (value, nbytes)
            self._current_bytes += nbytes
            return True

    def remove(self, key: Any) -> None:
        with self._lock:
            existing = self._items.pop(key, None)
            if existing is not None:
                self._current_bytes -= existing[1]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._current_bytes = 0


@dataclass(frozen=True)
class RenderedImage:
    width: int
    height: int
    rgb_bytes: bytes

    @property
    def nbytes(self) -> int:
        return len(self.rgb_bytes)

    def to_pil(self) -> Image.Image:
        return Image.frombytes("RGB", (self.width, self.height), self.rgb_bytes)

    def to_array(self) -> np.ndarray:
        array = np.frombuffer(self.rgb_bytes, dtype=np.uint8).reshape((self.height, self.width, 3))
        copy = array.copy()
        copy.flags.writeable = False
        return copy


@dataclass(frozen=True)
class PdfInfo:
    path: str
    page_count: int
    page_sizes_pt: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class ThumbnailBatchResult:
    path: str
    total_pages: int
    items: tuple[tuple[int, RenderedImage], ...]


@dataclass(frozen=True)
class InspectPdfRequest:
    path: str
    request_id: int = 0
    session_id: int = 0
    revision: int = 0


@dataclass(frozen=True)
class ThumbnailBatchRequest:
    path: str
    start_page: int
    count: int
    max_width: int = 180
    max_height: int = 140
    password: str | None = field(default=None, repr=False)
    request_id: int = 0
    session_id: int = 0
    revision: int = 0


@dataclass(frozen=True)
class RenderPageRequest:
    path: str
    page: int
    dpi: float = PDF_DPI
    request_id: int = 0
    session_id: int = 0
    revision: int = 0


@dataclass(frozen=True)
class PdfPageGeometryInfo:
    page_index: int
    mediabox: tuple[float, float, float, float]
    cropbox: tuple[float, float, float, float]
    display_width_pt: float
    display_height_pt: float
    rotation: int


@dataclass(frozen=True)
class PdfDocumentCapabilities:
    has_signatures: bool = False
    has_xfa: bool = False
    has_javascript: bool = False
    has_portfolio: bool = False
    has_forms: bool = False
    is_encrypted: bool = False
    can_modify: bool = True
    warnings: tuple[str, ...] = ()
    blocking_reason: str | None = None
    encryption_desc: str | None = None
    auth_level: int = 1
    has_toc: bool = False
    has_attachments: bool = False
    can_print_high_resolution: bool = True


@dataclass(frozen=True)
class PdfFormFieldInfo:
    page_index: int
    widget_xref: int
    widget_index: int
    parent_xref: int | None
    field_name: str
    field_label: str
    field_kind: str
    rect_pt: tuple[float, float, float, float]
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


@dataclass(frozen=True)
class PdfDetailedInfo:
    path: str
    page_count: int
    pages: tuple[PdfPageGeometryInfo, ...]
    capabilities: PdfDocumentCapabilities
    form_fields: tuple[PdfFormFieldInfo, ...] = ()


@dataclass(frozen=True)
class ValidatePdfRequest:
    path: str
    expected_pages: int | None = None
    request_id: int = 0
    session_id: int = 0
    revision: int = 0


@dataclass(frozen=True)
class InspectPdfDetailedRequest:
    path: str
    password: str | None = field(default=None, repr=False)
    request_id: int = 0
    session_id: int = 0
    revision: int = 0


@dataclass(frozen=True)
class RenderEditorPageRequest:
    path: str
    page: int
    scale: float = 1.5
    extra_turns: int = 0
    password: str | None = field(default=None, repr=False)
    request_id: int = 0
    session_id: int = 0
    revision: int = 0


@dataclass(frozen=True)
class TextOverlayInstruction:
    page_index: int
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    text: str
    font_family: str
    font_size_pt: float
    color_rgb: tuple[float, float, float]
    align: int = 0
    rotation_deg: int = 0
    opacity: float = 1.0


@dataclass(frozen=True)
class WhiteoutOverlayInstruction:
    page_index: int
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    color_rgb: tuple[float, float, float] = (1.0, 1.0, 1.0)


@dataclass(frozen=True)
class StampOverlayInstruction:
    page_index: int
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    label: str
    font_family: str
    size_pt: float
    color_rgb: tuple[float, float, float]
    rotation_deg: int = 0
    opacity: float = 1.0


@dataclass(frozen=True)
class InkOverlayInstruction:
    page_index: int
    strokes_pt: tuple[tuple[tuple[float, float], ...], ...]
    stroke_width_pt: float
    color_rgb: tuple[float, float, float]
    opacity: float = 1.0


@dataclass(frozen=True)
class ImageOverlayInstruction:
    page_index: int
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float
    png_bytes: bytes
    rotation_deg: int = 0
    opacity: float = 1.0


PdfOverlayInstruction = (
    TextOverlayInstruction
    | WhiteoutOverlayInstruction
    | StampOverlayInstruction
    | InkOverlayInstruction
    | ImageOverlayInstruction
)


@dataclass(frozen=True)
class FormFieldUpdateInstruction:
    page_index: int
    widget_xref: int
    field_name: str
    field_kind: str
    value: str
    on_state: str | None = None
    off_state: str = "Off"
    widget_index: int = -1


@dataclass(frozen=True)
class ExportSourceSpec:
    source_id: str
    path: str
    password: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ExportPagePlanItem:
    source_id: str
    original_page_index: int
    extra_turns: int = 0


@dataclass(frozen=True)
class ExportEncryptionSpec:
    mode: str = "auto"
    user_pw: str = field(default="", repr=False)
    owner_pw: str = field(default="", repr=False)
    algorithm: str = "aes256"
    permissions: int | None = None


@dataclass(frozen=True)
class ExportEditedPdfRequest:
    source_path: str
    output_path: str
    page_rotations: tuple[tuple[int, int], ...] = ()
    text_overlays: tuple[TextOverlayInstruction, ...] = ()
    overlays: tuple[PdfOverlayInstruction, ...] = ()
    form_updates: tuple[FormFieldUpdateInstruction, ...] = ()
    source_password: str | None = field(default=None, repr=False)
    sources: tuple[ExportSourceSpec, ...] = ()
    page_plan: tuple[ExportPagePlanItem, ...] = ()
    encryption: ExportEncryptionSpec = ExportEncryptionSpec()
    subset_fonts: bool = True
    request_id: int = 0
    session_id: int = 0
    revision: int = 0


@dataclass(frozen=True)
class ShutdownRequest:
    request_id: int = 0


@dataclass(frozen=True)
class WorkerResponse:
    request_id: int
    ok: bool
    payload: Any = None
    error: str | None = None
    error_type: str = "ValueError"
    worker_pid: int = 0


@contextlib.contextmanager
def _open_pdf_in_worker(pymupdf_mod: Any, path: str, *, password: str | None = None):
    try:
        doc = pymupdf_mod.open(path)
    except Exception as exc:
        raise ValueError(
            "Не удалось прочитать PDF: файл повреждён или имеет неверный формат."
        ) from exc
    try:
        enc_desc = (doc.metadata or {}).get("encryption") or None
        was_encrypted = bool(doc.is_encrypted) or bool(doc.needs_pass) or bool(enc_desc)
        if doc.needs_pass:
            if password is None:
                raise PdfPasswordRequiredError("PDF защищён паролем. Введите пароль для открытия.")
            auth_level = int(doc.authenticate(password))
            if auth_level == 0:
                raise PdfInvalidPasswordError(
                    "Неверный пароль PDF. Проверьте пароль и повторите попытку."
                )
        elif password:
            auth_level = int(doc.authenticate(password))
            if auth_level == 0:
                raise PdfInvalidPasswordError(
                    "Неверный пароль владельца PDF. Проверьте пароль и повторите попытку."
                )
        else:
            auth_level = 1

        if doc.page_count == 0:
            raise ValueError("PDF не содержит страниц.")
        yield doc, auth_level, was_encrypted
    finally:
        doc.close()


def _validate_page_rect(rect: Any) -> None:
    if not isfinite(rect.width) or not isfinite(rect.height) or rect.width <= 0 or rect.height <= 0:
        raise ValueError("PDF содержит страницу с некорректным размером.")


def _xref_present(doc: Any, key_path: str) -> bool:
    try:
        kind, value = doc.xref_get_key(doc.pdf_catalog(), key_path)
        return kind != "null" and value != "null"
    except Exception:
        return False


def _acroform_co_xrefs(doc: Any) -> set[int]:
    try:
        kind, value = doc.xref_get_key(doc.pdf_catalog(), "AcroForm/CO")
        if kind == "null" or not value or value == "null":
            return set()
        return {int(match) for match in re.findall(r"(\d+)\s+0\s+R", str(value))}
    except Exception:
        return set()


def _widget_parent_xref(doc: Any, widget_xref: int) -> int | None:
    try:
        kind, val = doc.xref_get_key(widget_xref, "Parent")
        if kind == "xref" and val:
            return int(str(val).split()[0])
    except Exception:
        pass
    return None


def _widget_kind_name(pymupdf_mod: Any, field_type: int) -> str:
    if field_type == pymupdf_mod.PDF_WIDGET_TYPE_TEXT:
        return "text"
    if field_type == pymupdf_mod.PDF_WIDGET_TYPE_CHECKBOX:
        return "checkbox"
    if field_type == pymupdf_mod.PDF_WIDGET_TYPE_RADIOBUTTON:
        return "radio"
    if field_type == pymupdf_mod.PDF_WIDGET_TYPE_COMBOBOX:
        return "combobox"
    if field_type == pymupdf_mod.PDF_WIDGET_TYPE_LISTBOX:
        return "listbox"
    if field_type == pymupdf_mod.PDF_WIDGET_TYPE_SIGNATURE:
        return "signature"
    if field_type == pymupdf_mod.PDF_WIDGET_TYPE_BUTTON:
        return "button"
    return "unknown"


def _normalize_widget_value(raw_val: Any, kind: str, on_state: str | None) -> str:
    if kind == "checkbox":
        if raw_val is True:
            return on_state or "Yes"
        if raw_val is False or raw_val is None or raw_val == "":
            return "Off"
        return str(raw_val)
    if raw_val is None:
        return ""
    return str(raw_val)


def _inspect_capabilities(
    pymupdf_mod: Any,
    doc: Any,
    *,
    auth_level: int = 1,
    was_encrypted: bool = False,
) -> PdfDocumentCapabilities:
    has_signatures = False
    try:
        if int(doc.get_sigflags()) > 0:
            has_signatures = True
    except Exception:
        pass

    co_xrefs = _acroform_co_xrefs(doc)
    has_widget_js = False
    has_calc = bool(co_xrefs)
    for page_idx in range(doc.page_count):
        page = doc[page_idx]
        try:
            widgets = list(page.widgets() or ())
        except Exception:
            widgets = []
        for widget in widgets:
            if getattr(widget, "field_type", None) == pymupdf_mod.PDF_WIDGET_TYPE_SIGNATURE:
                has_signatures = True
            if getattr(widget, "script_calc", None):
                has_calc = True
            for attr in (
                "script",
                "script_stroke",
                "script_format",
                "script_calc",
                "script_change",
            ):
                if getattr(widget, attr, None):
                    has_widget_js = True

    has_xfa = _xref_present(doc, "AcroForm/XFA")
    has_portfolio = _xref_present(doc, "Collection")
    has_javascript = (
        has_widget_js
        or _xref_present(doc, "Names/JavaScript")
        or _xref_present(doc, "OpenAction/JS")
    )
    has_forms = bool(getattr(doc, "is_form_pdf", False))
    encryption_desc = (doc.metadata or {}).get("encryption") or None
    is_encrypted = bool(was_encrypted or encryption_desc or getattr(doc, "is_encrypted", False))
    is_owner = auth_level in (4, 6)
    can_modify = True
    can_print_high_resolution = True
    if is_encrypted and not is_owner:
        perms = int(getattr(doc, "permissions", 0))
        can_modify = bool(perms & (pymupdf_mod.PDF_PERM_MODIFY | pymupdf_mod.PDF_PERM_ANNOTATE))
        can_print_high_resolution = bool(
            perms & pymupdf_mod.PDF_PERM_PRINT and perms & pymupdf_mod.PDF_PERM_PRINT_HQ
        )
    has_toc = False
    try:
        has_toc = bool(doc.get_toc())
    except Exception:
        pass
    has_attachments = False
    try:
        has_attachments = int(doc.embfile_count()) > 0
    except Exception:
        pass

    warnings: list[str] = []
    if has_signatures:
        warnings.append(
            "Документ содержит поля или данные цифровой подписи: сохранение изменённой "
            "копии может сделать существующую подпись недействительной (исходный файл "
            "остаётся без изменений)."
        )
    if has_xfa:
        warnings.append("Документ содержит XFA-формы; интерактивная логика XFA не поддерживается.")
    if has_portfolio:
        warnings.append(
            "Документ является PDF-портфолио; вложенная коллекция может отображаться частично."
        )
    if has_javascript or has_calc:
        warnings.append(
            "Скрипты JavaScript и вычисляемые поля внутри PDF не выполняются и не запускаются при просмотре и сохранении."
        )

    blocking_reason = (
        None
        if can_modify
        else (
            "Права доступа этого защищённого PDF запрещают внесение изменений "
            "(требуется пароль владельца)."
        )
    )
    return PdfDocumentCapabilities(
        has_signatures=has_signatures,
        has_xfa=has_xfa,
        has_javascript=has_javascript,
        has_portfolio=has_portfolio,
        has_forms=has_forms,
        is_encrypted=is_encrypted,
        can_modify=can_modify,
        warnings=tuple(warnings),
        blocking_reason=blocking_reason,
        encryption_desc=str(encryption_desc) if encryption_desc else None,
        auth_level=int(auth_level),
        has_toc=has_toc,
        has_attachments=has_attachments,
        can_print_high_resolution=can_print_high_resolution,
    )


def _widget_edit_policy(
    *,
    caps: PdfDocumentCapabilities,
    field_kind: str,
    is_read_only: bool,
    is_calculated: bool,
    has_javascript: bool,
    on_state: str | None,
) -> tuple[bool, str | None]:
    if not caps.can_modify:
        return (
            False,
            caps.blocking_reason
            or "Права доступа PDF запрещают изменение полей формы (требуется пароль владельца).",
        )
    if caps.has_xfa:
        return False, "Поля XFA-форм открыты только для чтения и не изменяются."
    if field_kind == "signature":
        return False, "Поле цифровой подписи открыто только для чтения."
    if is_read_only:
        return False, "Поле формы помечено в PDF флагом «только для чтения»."
    if is_calculated:
        return False, "Вычисляемое поле формы открыто только для чтения (скрипты не выполняются)."
    if has_javascript:
        return (
            False,
            "Поле с JavaScript-логикой открыто только для чтения (скрипты не выполняются).",
        )
    if field_kind in ("radio", "combobox", "listbox"):
        return (
            False,
            "Выпадающие списки, списки выбора и радиогруппы пока открыты только для чтения.",
        )
    if field_kind == "button":
        return False, "Кнопки формы открыты только для чтения."
    if field_kind == "text":
        return True, None
    if field_kind == "checkbox":
        if on_state:
            return True, None
        return False, "У флажка не определено состояние включения в PDF."
    return False, "Неподдерживаемый тип поля формы."


def _inspect_form_fields(
    pymupdf_mod: Any, doc: Any, caps: PdfDocumentCapabilities
) -> tuple[PdfFormFieldInfo, ...]:
    co_xrefs = _acroform_co_xrefs(doc)
    fields: list[PdfFormFieldInfo] = []
    for page_idx in range(doc.page_count):
        page = doc[page_idx]
        try:
            widgets = list(page.widgets() or ())
        except Exception:
            widgets = []
        for w_idx, widget in enumerate(widgets):
            rect = widget.rect
            rect_pt = (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
            if (
                any(not isfinite(v) for v in rect_pt)
                or rect_pt[2] <= rect_pt[0]
                or rect_pt[3] <= rect_pt[1]
            ):
                continue
            widget_xref = int(getattr(widget, "xref", 0))
            parent_xref = _widget_parent_xref(doc, widget_xref) if widget_xref > 0 else None
            kind = _widget_kind_name(pymupdf_mod, int(getattr(widget, "field_type", -1)))
            flags = int(getattr(widget, "field_flags", 0) or 0)
            is_read_only = bool(flags & pymupdf_mod.PDF_FIELD_IS_READ_ONLY)
            is_multiline = bool(flags & pymupdf_mod.PDF_TX_FIELD_IS_MULTILINE)
            has_calc = bool(getattr(widget, "script_calc", None)) or (
                widget_xref in co_xrefs or (parent_xref is not None and parent_xref in co_xrefs)
            )
            has_js = has_calc or any(
                bool(getattr(widget, attr, None))
                for attr in ("script", "script_stroke", "script_format", "script_change")
            )
            raw_on = widget.on_state() if kind in ("checkbox", "radio") else None
            on_state = str(raw_on) if raw_on else None
            export_states: list[str] = []
            if kind in ("checkbox", "radio"):
                try:
                    bstates = widget.button_states() or {}
                    for st in bstates.get("normal") or ():
                        if str(st) not in export_states:
                            export_states.append(str(st))
                except Exception:
                    pass
                if on_state and on_state not in export_states:
                    export_states.append(on_state)
                if "Off" not in export_states:
                    export_states.append("Off")
            choice_vals: tuple[str, ...] = ()
            if kind in ("combobox", "listbox"):
                try:
                    raw_choices = getattr(widget, "choice_values", None) or ()
                    choice_vals = tuple(
                        c[0] if isinstance(c, (tuple, list)) and c else str(c) for c in raw_choices
                    )
                except Exception:
                    choice_vals = ()

            editable, ro_reason = _widget_edit_policy(
                caps=caps,
                field_kind=kind,
                is_read_only=is_read_only,
                is_calculated=has_calc,
                has_javascript=has_js,
                on_state=on_state,
            )
            initial_val = _normalize_widget_value(
                getattr(widget, "field_value", ""), kind, on_state
            )
            fields.append(
                PdfFormFieldInfo(
                    page_index=page_idx,
                    widget_xref=widget_xref,
                    widget_index=w_idx,
                    parent_xref=parent_xref,
                    field_name=str(getattr(widget, "field_name", "") or f"field_{w_idx + 1}"),
                    field_label=str(getattr(widget, "field_label", "") or ""),
                    field_kind=kind,
                    rect_pt=rect_pt,
                    initial_value=initial_val,
                    on_state=on_state,
                    off_state="Off",
                    export_states=tuple(export_states),
                    choice_values=choice_vals,
                    field_flags=flags,
                    is_read_only=is_read_only,
                    is_multiline=is_multiline,
                    has_javascript=has_js,
                    is_calculated=has_calc,
                    text_fontsize=float(getattr(widget, "text_fontsize", 0.0) or 0.0),
                    editable=editable,
                    read_only_reason=ro_reason,
                )
            )
    return tuple(fields)


def _resolve_export_encryption_kwargs(
    pymupdf_mod: Any,
    enc: ExportEncryptionSpec,
    *,
    any_encrypted: bool,
    single_encrypted: bool,
    single_password: str | None,
) -> tuple[dict[str, Any], str | None, bool]:
    """Resolve PyMuPDF save encryption kwargs, reopen password, and expected encrypted state."""
    mode = enc.mode
    if mode not in ("auto", "retain", "decrypt", "new_password"):
        raise ValueError(f"Неизвестный режим шифрования при сохранении PDF: {mode!r}.")

    if mode == "auto":
        if not any_encrypted:
            return {"encryption": pymupdf_mod.PDF_ENCRYPT_NONE}, None, False
        if single_encrypted:
            return {"encryption": pymupdf_mod.PDF_ENCRYPT_KEEP}, single_password, True
        raise ValueError(
            "Объединённые PDF имеют несовместимые настройки шифрования: "
            "явно выберите снятие защиты или задайте новый пароль."
        )

    if mode == "retain":
        if not single_encrypted:
            raise ValueError(
                "Сохранить исходную защиту можно только при сохранении одного защищённого PDF; "
                "для объединённого документа выберите снятие защиты или новый пароль."
            )
        return {"encryption": pymupdf_mod.PDF_ENCRYPT_KEEP}, single_password, True

    if mode == "decrypt":
        return {"encryption": pymupdf_mod.PDF_ENCRYPT_NONE}, None, False

    user_pw = enc.user_pw
    if not isinstance(user_pw, str) or not user_pw:
        raise ValueError("Введите новый пароль пользователя для защиты сохраняемого PDF.")
    if enc.algorithm == "aes256":
        alg = pymupdf_mod.PDF_ENCRYPT_AES_256
    elif enc.algorithm == "aes128":
        alg = pymupdf_mod.PDF_ENCRYPT_AES_128
    else:
        raise ValueError(f"Неподдерживаемый алгоритм шифрования PDF: {enc.algorithm!r}.")
    owner_pw = enc.owner_pw if isinstance(enc.owner_pw, str) and enc.owner_pw else user_pw
    perms = (
        int(enc.permissions)
        if enc.permissions is not None
        else (
            pymupdf_mod.PDF_PERM_PRINT
            | pymupdf_mod.PDF_PERM_PRINT_HQ
            | pymupdf_mod.PDF_PERM_MODIFY
            | pymupdf_mod.PDF_PERM_ANNOTATE
            | pymupdf_mod.PDF_PERM_COPY
            | pymupdf_mod.PDF_PERM_ACCESSIBILITY
        )
    )
    return (
        {
            "encryption": alg,
            "user_pw": user_pw,
            "owner_pw": owner_pw,
            "permissions": perms,
        },
        user_pw,
        True,
    )


def _handle_worker_request(pymupdf_mod: Any, req: Any) -> Any:
    if isinstance(req, InspectPdfRequest):
        with _open_pdf_in_worker(pymupdf_mod, req.path) as (doc, _auth, _was_enc):
            sizes = []
            for page in doc:
                _validate_page_rect(page.rect)
                sizes.append((float(page.rect.width), float(page.rect.height)))
            return PdfInfo(req.path, doc.page_count, tuple(sizes))

    if isinstance(req, InspectPdfDetailedRequest):
        with _open_pdf_in_worker(pymupdf_mod, req.path, password=req.password) as (
            doc,
            auth_level,
            was_enc,
        ):
            pages: list[PdfPageGeometryInfo] = []
            for idx, page in enumerate(doc):
                _validate_page_rect(page.rect)
                _validate_page_rect(page.cropbox)
                pages.append(
                    PdfPageGeometryInfo(
                        page_index=idx,
                        mediabox=tuple(float(v) for v in page.mediabox),
                        cropbox=tuple(float(v) for v in page.cropbox),
                        display_width_pt=float(page.rect.width),
                        display_height_pt=float(page.rect.height),
                        rotation=int(page.rotation) % 360,
                    )
                )
            caps = _inspect_capabilities(
                pymupdf_mod, doc, auth_level=auth_level, was_encrypted=was_enc
            )
            form_fields = _inspect_form_fields(pymupdf_mod, doc, caps)
            return PdfDetailedInfo(
                req.path, doc.page_count, tuple(pages), caps, form_fields=form_fields
            )

    if isinstance(req, ThumbnailBatchRequest):
        if req.start_page < 0 or req.count <= 0:
            raise ValueError("Некорректный диапазон страниц для миниатюр PDF.")
        with _open_pdf_in_worker(pymupdf_mod, req.path, password=req.password) as (
            doc,
            _auth,
            _was_enc,
        ):
            total = doc.page_count
            end_page = min(req.start_page + req.count, total)
            items: list[tuple[int, RenderedImage]] = []
            for page_index in range(req.start_page, end_page):
                page = doc[page_index]
                _validate_page_rect(page.rect)
                scale = min(req.max_width / page.rect.width, req.max_height / page.rect.height)
                pix = page.get_pixmap(
                    matrix=pymupdf_mod.Matrix(scale, scale),
                    colorspace=pymupdf_mod.csRGB,
                    alpha=False,
                )
                items.append(
                    (
                        page_index,
                        RenderedImage(pix.width, pix.height, bytes(pix.samples)),
                    )
                )
            return ThumbnailBatchResult(req.path, total, tuple(items))

    if isinstance(req, RenderPageRequest):
        with _open_pdf_in_worker(pymupdf_mod, req.path) as (doc, _auth, _was_enc):
            if not (0 <= req.page < doc.page_count):
                raise ValueError("Указанная страница PDF отсутствует.")
            page = doc[req.page]
            _validate_page_rect(page.rect)
            if page.rect.width * page.rect.height * (req.dpi / 72) ** 2 > MAX_PIXELS:
                raise ValueError("Страница слишком велика для рендеринга в 300 DPI (более 80 Мп).")
            pix = page.get_pixmap(dpi=req.dpi, colorspace=pymupdf_mod.csRGB, alpha=False)
            if pix.width * pix.height > MAX_PIXELS:
                raise ValueError("Страница слишком велика для рендеринга в 300 DPI (более 80 Мп).")
            if min(pix.width, pix.height) < 4:
                raise ValueError("Изображение слишком маленькое для выделения карточки.")
            return RenderedImage(pix.width, pix.height, bytes(pix.samples))

    if isinstance(req, RenderEditorPageRequest):
        if not isfinite(req.scale) or req.scale <= 0:
            raise ValueError("Масштаб рендеринга страницы должен быть положительным.")
        with _open_pdf_in_worker(pymupdf_mod, req.path, password=req.password) as (
            doc,
            _auth,
            _was_enc,
        ):
            if not (0 <= req.page < doc.page_count):
                raise ValueError("Указанная страница PDF отсутствует.")
            page = doc[req.page]
            turns = int(req.extra_turns) % 4
            if turns:
                page.set_rotation((int(page.rotation) + turns * 90) % 360)
            _validate_page_rect(page.rect)
            if page.rect.width * page.rect.height * (float(req.scale) ** 2) > MAX_PIXELS:
                raise ValueError(
                    "Страница слишком велика для выбранного масштаба рендеринга (более 80 Мп)."
                )
            pix = page.get_pixmap(
                matrix=pymupdf_mod.Matrix(float(req.scale), float(req.scale)),
                colorspace=pymupdf_mod.csRGB,
                alpha=False,
            )
            if pix.width * pix.height > MAX_PIXELS:
                raise ValueError(
                    "Страница слишком велика для выбранного масштаба рендеринга (более 80 Мп)."
                )
            if min(pix.width, pix.height) < 1:
                raise ValueError("Не удалось отрендерить страницу PDF.")
            return RenderedImage(pix.width, pix.height, bytes(pix.samples))

    if isinstance(req, ExportEditedPdfRequest):
        from .fonts import get_font_bytes, validate_text_glyphs

        if not req.page_plan and req.sources:
            raise ValueError("План экспорта страниц не может быть пустым.")
        if req.page_plan and not req.sources:
            raise ValueError("Не указаны исходные PDF для плана экспорта.")

        inserted_fonts: dict[tuple[int, str], str] = {}
        expected_tokens_by_page: dict[int, list[str]] = {}
        expected_form_tokens_by_page: dict[int, list[str]] = {}
        expected_form_checks: list[tuple[int, int, str, str, str, str | None]] = []
        pages_with_drawings: set[int] = set()
        pages_with_images: set[int] = set()
        has_font_overlays = False

        instructions: tuple[PdfOverlayInstruction, ...] = req.overlays + req.text_overlays

        with contextlib.ExitStack() as stack:
            opened_sources: dict[
                str, tuple[Any, int, bool, PdfDocumentCapabilities, ExportSourceSpec]
            ] = {}
            active_source_ids: list[str] = []

            if req.page_plan:
                sources_by_id: dict[str, ExportSourceSpec] = {}
                for spec in req.sources:
                    if spec.source_id in sources_by_id:
                        raise ValueError(
                            f"Повторяющийся идентификатор исходного PDF: {spec.source_id}."
                        )
                    sources_by_id[spec.source_id] = spec

                for item in req.page_plan:
                    if item.source_id not in sources_by_id:
                        raise ValueError(
                            f"План экспорта ссылается на неизвестный исходный PDF: {item.source_id}."
                        )
                    if item.source_id not in active_source_ids:
                        active_source_ids.append(item.source_id)

                for src_id in active_source_ids:
                    spec = sources_by_id[src_id]
                    src_doc, auth_level, was_enc = stack.enter_context(
                        _open_pdf_in_worker(pymupdf_mod, spec.path, password=spec.password)
                    )
                    src_caps = _inspect_capabilities(
                        pymupdf_mod,
                        src_doc,
                        auth_level=auth_level,
                        was_encrypted=was_enc,
                    )
                    if src_caps.blocking_reason is not None:
                        raise ValueError(src_caps.blocking_reason)
                    opened_sources[src_id] = (src_doc, auth_level, was_enc, src_caps, spec)

                for item in req.page_plan:
                    src_doc = opened_sources[item.source_id][0]
                    if not (0 <= item.original_page_index < src_doc.page_count):
                        raise ValueError("Указанная страница PDF отсутствует.")

                active_encrypted = [sid for sid in active_source_ids if opened_sources[sid][2]]
                any_encrypted = bool(active_encrypted)
                single_encrypted = len(active_source_ids) == 1 and len(active_encrypted) == 1
                single_password = (
                    opened_sources[active_source_ids[0]][4].password if single_encrypted else None
                )

                caps_by_out_page: dict[int, PdfDocumentCapabilities] = {
                    out_idx: opened_sources[item.source_id][3]
                    for out_idx, item in enumerate(req.page_plan)
                }

                if len(active_source_ids) == 1:
                    used_insert_pdf = False
                    out_doc = opened_sources[active_source_ids[0]][0]
                    desired_indices = [item.original_page_index for item in req.page_plan]
                    if desired_indices != list(range(out_doc.page_count)):
                        out_doc.select(desired_indices)
                else:
                    used_insert_pdf = True
                    out_doc = pymupdf_mod.open()
                    stack.callback(out_doc.close)
                    base_offsets: dict[str, int] = {}
                    for src_id in active_source_ids:
                        src_doc = opened_sources[src_id][0]
                        base_offsets[src_id] = out_doc.page_count
                        out_doc.insert_pdf(
                            src_doc,
                            from_page=0,
                            to_page=src_doc.page_count - 1,
                            widgets=True,
                            annots=True,
                            links=True,
                        )
                    select_indices = [
                        base_offsets[item.source_id] + item.original_page_index
                        for item in req.page_plan
                    ]
                    if select_indices != list(range(out_doc.page_count)):
                        out_doc.select(select_indices)

                for out_idx, item in enumerate(req.page_plan):
                    extra = int(item.extra_turns) % 4
                    if extra:
                        page = out_doc[out_idx]
                        page.set_rotation((int(page.rotation) + extra * 90) % 360)
            else:
                used_insert_pdf = False
                out_doc, auth_level, was_enc = stack.enter_context(
                    _open_pdf_in_worker(
                        pymupdf_mod,
                        req.source_path,
                        password=req.source_password,
                    )
                )
                primary_caps = _inspect_capabilities(
                    pymupdf_mod,
                    out_doc,
                    auth_level=auth_level,
                    was_encrypted=was_enc,
                )
                if primary_caps.blocking_reason is not None:
                    raise ValueError(primary_caps.blocking_reason)
                any_encrypted = was_enc
                single_encrypted = was_enc
                single_password = req.source_password
                caps_by_out_page = {idx: primary_caps for idx in range(out_doc.page_count)}

            enc_kwargs, reopen_pw, expect_encrypted = _resolve_export_encryption_kwargs(
                pymupdf_mod,
                req.encryption,
                any_encrypted=any_encrypted,
                single_encrypted=single_encrypted,
                single_password=single_password,
            )

            for page_idx, turns in req.page_rotations:
                if not (0 <= page_idx < out_doc.page_count):
                    raise ValueError("Указанная страница PDF отсутствует.")
                extra = int(turns) % 4
                if extra:
                    page = out_doc[page_idx]
                    page.set_rotation((int(page.rotation) + extra * 90) % 360)

            if req.form_updates:
                co_xrefs = _acroform_co_xrefs(out_doc)
                updates_by_page: dict[int, list[FormFieldUpdateInstruction]] = {}
                for upd in req.form_updates:
                    if not (0 <= upd.page_index < out_doc.page_count):
                        raise ValueError("Указанная страница PDF отсутствует.")
                    updates_by_page.setdefault(upd.page_index, []).append(upd)
                for page_idx, page_updates in updates_by_page.items():
                    page_caps = caps_by_out_page[page_idx]
                    if page_caps.has_xfa:
                        raise ValueError(
                            "Поля XFA-форм открыты только для чтения и не поддерживают изменение."
                        )
                    page = out_doc[page_idx]
                    page_widgets = list(page.widgets() or ())
                    by_xref = {int(wg.xref): (idx, wg) for idx, wg in enumerate(page_widgets)}
                    for upd in page_updates:
                        found: tuple[int, Any] | None = None
                        if used_insert_pdf and upd.widget_index >= 0:
                            if 0 <= upd.widget_index < len(page_widgets):
                                found = (upd.widget_index, page_widgets[upd.widget_index])
                        else:
                            found = by_xref.get(int(upd.widget_xref))
                            if (
                                found is None
                                and upd.widget_index >= 0
                                and 0 <= upd.widget_index < len(page_widgets)
                            ):
                                found = (upd.widget_index, page_widgets[upd.widget_index])
                        if found is None:
                            raise ValueError(
                                f"Поле формы «{upd.field_name}» (xref {upd.widget_xref}) "
                                f"не найдено на странице {page_idx + 1}."
                            )
                        w_idx, wg = found
                        wg_kind = _widget_kind_name(pymupdf_mod, int(wg.field_type))
                        if wg_kind != upd.field_kind:
                            raise ValueError(
                                f"Тип поля формы «{upd.field_name}» не совпадает с ожидаемым."
                            )
                        parent_xref = _widget_parent_xref(out_doc, int(wg.xref))
                        flags = int(getattr(wg, "field_flags", 0) or 0)
                        is_ro = bool(flags & pymupdf_mod.PDF_FIELD_IS_READ_ONLY)
                        is_calc = bool(getattr(wg, "script_calc", None)) or (
                            int(wg.xref) in co_xrefs
                            or (parent_xref is not None and parent_xref in co_xrefs)
                        )
                        has_js = is_calc or any(
                            bool(getattr(wg, attr, None))
                            for attr in (
                                "script",
                                "script_stroke",
                                "script_format",
                                "script_change",
                            )
                        )
                        raw_on = wg.on_state() if wg_kind in ("checkbox", "radio") else None
                        on_state = str(raw_on) if raw_on else None
                        editable, ro_reason = _widget_edit_policy(
                            caps=page_caps,
                            field_kind=wg_kind,
                            is_read_only=is_ro,
                            is_calculated=is_calc,
                            has_javascript=has_js,
                            on_state=on_state,
                        )
                        if not editable:
                            raise ValueError(
                                ro_reason
                                or f"Поле формы «{upd.field_name}» открыто только для чтения."
                            )
                        if wg_kind == "checkbox":
                            allowed = {upd.off_state}
                            if on_state:
                                allowed.add(on_state)
                            if upd.value not in allowed:
                                raise ValueError(
                                    f"Недопустимое состояние флажка «{upd.field_name}»: {upd.value!r}."
                                )
                            wg.field_value = upd.value
                            wg.update()
                        elif wg_kind == "text":
                            wg.field_value = upd.value
                            wg.update()
                            tokens = " ".join(upd.value.split()).split()
                            if tokens:
                                expected_form_tokens_by_page.setdefault(page_idx, []).extend(tokens)
                        else:
                            raise ValueError(
                                f"Редактирование поля «{upd.field_name}» данного типа не поддерживается."
                            )
                        expected_form_checks.append(
                            (page_idx, w_idx, upd.field_name, wg_kind, upd.value, on_state)
                        )

            instructions_by_page: dict[int, list[PdfOverlayInstruction]] = {}
            for inst in instructions:
                if not (0 <= inst.page_index < out_doc.page_count):
                    raise ValueError("Указанная страница PDF отсутствует.")
                instructions_by_page.setdefault(inst.page_index, []).append(inst)

            def _ensure_font(page: Any, page_idx: int, font_family: str) -> str:
                key = (page_idx, font_family)
                font_key = inserted_fonts.get(key)
                if font_key is None:
                    font_key = f"cp_{font_family}"
                    page.insert_font(fontname=font_key, fontbuffer=get_font_bytes(font_family))
                    inserted_fonts[key] = font_key
                return font_key

            for page_idx, page_instructions in instructions_by_page.items():
                page = out_doc[page_idx]
                saved_rot = int(page.rotation) % 360
                if saved_rot:
                    page.set_rotation(0)
                try:
                    for inst in page_instructions:
                        if isinstance(inst, WhiteoutOverlayInstruction):
                            vals = (inst.x_pt, inst.y_pt, inst.width_pt, inst.height_pt)
                            if (
                                any(not isfinite(v) for v in vals)
                                or inst.width_pt <= 0
                                or inst.height_pt <= 0
                            ):
                                raise ValueError(
                                    "Область замазки содержит некорректные координаты или размеры."
                                )
                            sh = page.new_shape()
                            sh.draw_rect(
                                pymupdf_mod.Rect(
                                    float(inst.x_pt),
                                    float(inst.y_pt),
                                    float(inst.x_pt) + float(inst.width_pt),
                                    float(inst.y_pt) + float(inst.height_pt),
                                )
                            )
                            sh.finish(fill=inst.color_rgb, color=None, fill_opacity=1.0)
                            sh.commit(overlay=True)
                            pages_with_drawings.add(page_idx)
                        elif isinstance(inst, TextOverlayInstruction):
                            vals = (
                                inst.x_pt,
                                inst.y_pt,
                                inst.width_pt,
                                inst.height_pt,
                                inst.font_size_pt,
                                inst.opacity,
                            )
                            if (
                                any(not isfinite(v) for v in vals)
                                or inst.width_pt <= 0
                                or inst.height_pt <= 0
                            ):
                                raise ValueError(
                                    "Текстовый блок содержит некорректные размеры или координаты."
                                )
                            if inst.font_size_pt <= 0 or not (0.0 < inst.opacity <= 1.0):
                                raise ValueError("Некорректный размер или прозрачность шрифта.")
                            validate_text_glyphs(inst.text, inst.font_family)
                            font_key = _ensure_font(page, page_idx, inst.font_family)
                            rect = pymupdf_mod.Rect(
                                float(inst.x_pt),
                                float(inst.y_pt),
                                float(inst.x_pt) + float(inst.width_pt),
                                float(inst.y_pt) + float(inst.height_pt),
                            )
                            rc = page.insert_textbox(
                                rect,
                                inst.text,
                                fontname=font_key,
                                fontsize=float(inst.font_size_pt),
                                color=inst.color_rgb,
                                align=int(inst.align),
                                rotate=int(inst.rotation_deg) % 360,
                                fill_opacity=float(inst.opacity),
                                stroke_opacity=float(inst.opacity),
                                overlay=True,
                            )
                            if not isfinite(rc) or rc < 0:
                                raise ValueError(
                                    f"Текст не помещается в выбранную область на странице {page_idx + 1}. "
                                    "Увеличьте рамку или уменьшите размер шрифта."
                                )
                            has_font_overlays = True
                            tokens = " ".join(inst.text.split()).split()
                            if tokens:
                                expected_tokens_by_page.setdefault(page_idx, []).extend(tokens)
                        elif isinstance(inst, StampOverlayInstruction):
                            vals = (
                                inst.x_pt,
                                inst.y_pt,
                                inst.width_pt,
                                inst.height_pt,
                                inst.size_pt,
                                inst.opacity,
                            )
                            if (
                                any(not isfinite(v) for v in vals)
                                or inst.width_pt <= 0
                                or inst.height_pt <= 0
                            ):
                                raise ValueError(
                                    "Штамп содержит некорректные размеры или координаты."
                                )
                            if inst.size_pt <= 0 or not (0.0 < inst.opacity <= 1.0):
                                raise ValueError("Некорректный размер или прозрачность штампа.")
                            validate_text_glyphs(inst.label, inst.font_family)
                            font_key = _ensure_font(page, page_idx, inst.font_family)
                            rect = pymupdf_mod.Rect(
                                float(inst.x_pt),
                                float(inst.y_pt),
                                float(inst.x_pt) + float(inst.width_pt),
                                float(inst.y_pt) + float(inst.height_pt),
                            )
                            rc = page.insert_textbox(
                                rect,
                                inst.label,
                                fontname=font_key,
                                fontsize=float(inst.size_pt),
                                color=inst.color_rgb,
                                align=1,
                                rotate=int(inst.rotation_deg) % 360,
                                fill_opacity=float(inst.opacity),
                                stroke_opacity=float(inst.opacity),
                                overlay=True,
                            )
                            if not isfinite(rc) or rc < 0:
                                raise ValueError(
                                    f"Штамп «{inst.label}» не помещается в выбранную область на странице {page_idx + 1}. "
                                    "Увеличьте рамку или уменьшите размер штампа."
                                )
                            has_font_overlays = True
                            tokens = " ".join(inst.label.split()).split()
                            if tokens:
                                expected_tokens_by_page.setdefault(page_idx, []).extend(tokens)
                        elif isinstance(inst, InkOverlayInstruction):
                            if (
                                not isfinite(inst.stroke_width_pt)
                                or inst.stroke_width_pt <= 0
                                or not isfinite(inst.opacity)
                                or not (0.0 < inst.opacity <= 1.0)
                            ):
                                raise ValueError(
                                    "Некорректная толщина линии или прозрачность подписи."
                                )
                            if not inst.strokes_pt:
                                raise ValueError("Подпись не содержит штрихов.")
                            for stroke in inst.strokes_pt:
                                if not stroke:
                                    raise ValueError("Штрих подписи не может быть пустым.")
                                if any(
                                    not isfinite(float(pt[0])) or not isfinite(float(pt[1]))
                                    for pt in stroke
                                ):
                                    raise ValueError(
                                        "Штрихи подписи содержат некорректные координаты."
                                    )
                                sh = page.new_shape()
                                if len(stroke) == 1:
                                    pt = stroke[0]
                                    sh.draw_circle(
                                        pymupdf_mod.Point(float(pt[0]), float(pt[1])),
                                        max(0.5, float(inst.stroke_width_pt) / 2.0),
                                    )
                                    sh.finish(
                                        fill=inst.color_rgb,
                                        color=None,
                                        fill_opacity=float(inst.opacity),
                                    )
                                else:
                                    sh.draw_polyline(
                                        [
                                            pymupdf_mod.Point(float(px), float(py))
                                            for px, py in stroke
                                        ]
                                    )
                                    sh.finish(
                                        color=inst.color_rgb,
                                        fill=None,
                                        width=float(inst.stroke_width_pt),
                                        lineCap=1,
                                        lineJoin=1,
                                        stroke_opacity=float(inst.opacity),
                                    )
                                sh.commit(overlay=True)
                            pages_with_drawings.add(page_idx)
                        elif isinstance(inst, ImageOverlayInstruction):
                            vals = (
                                inst.x_pt,
                                inst.y_pt,
                                inst.width_pt,
                                inst.height_pt,
                                inst.opacity,
                            )
                            if (
                                any(not isfinite(v) for v in vals)
                                or inst.width_pt <= 0
                                or inst.height_pt <= 0
                            ):
                                raise ValueError(
                                    "Скан подписи содержит некорректные размеры или координаты."
                                )
                            if not (0.0 < inst.opacity <= 1.0) or not inst.png_bytes:
                                raise ValueError("Некорректные параметры PNG-подписи.")
                            stream_bytes = inst.png_bytes
                            if float(inst.opacity) < 0.999:
                                with (
                                    BytesIO(inst.png_bytes) as in_buf,
                                    Image.open(in_buf) as raw_img,
                                ):
                                    rgba = raw_img.convert("RGBA")
                                    alpha = rgba.getchannel("A").point(
                                        lambda a: max(0, min(255, round(a * float(inst.opacity))))
                                    )
                                    rgba.putalpha(alpha)
                                    with BytesIO() as out_buf:
                                        rgba.save(out_buf, format="PNG")
                                        stream_bytes = out_buf.getvalue()
                            page.insert_image(
                                pymupdf_mod.Rect(
                                    float(inst.x_pt),
                                    float(inst.y_pt),
                                    float(inst.x_pt) + float(inst.width_pt),
                                    float(inst.y_pt) + float(inst.height_pt),
                                ),
                                stream=stream_bytes,
                                keep_proportion=False,
                                overlay=True,
                                rotate=int(inst.rotation_deg) % 360,
                            )
                            pages_with_images.add(page_idx)
                        else:
                            raise ValueError("Неизвестный тип элемента редактирования PDF.")
                finally:
                    if saved_rot:
                        page.set_rotation(saved_rot)

            if req.subset_fonts and has_font_overlays:
                out_doc.subset_fonts()

            expected_pages = out_doc.page_count
            out_doc.save(req.output_path, garbage=3, deflate=True, **enc_kwargs)

        with _open_pdf_in_worker(pymupdf_mod, req.output_path, password=reopen_pw) as (
            reopened,
            _reopen_auth,
            reopen_was_enc,
        ):
            if reopen_was_enc != expect_encrypted:
                raise ValueError(
                    "Проверка экспорта выявила несоответствие параметров шифрования сохраняемого PDF."
                )
            if reopened.page_count != expected_pages:
                raise ValueError("Сохраняемый PDF не прошёл проверку количества страниц.")
            sizes = []
            reopened_widgets_by_page: dict[int, list[Any]] = {}
            for idx in range(reopened.page_count):
                page = reopened[idx]
                _validate_page_rect(page.rect)
                sizes.append((float(page.rect.width), float(page.rect.height)))
                tokens = expected_tokens_by_page.get(idx)
                if tokens:
                    normalized = " ".join(page.get_text().split())
                    if any(tok not in normalized for tok in tokens):
                        raise ValueError(
                            f"Проверка экспорта не подтвердила наличие добавленного текста на странице {idx + 1}."
                        )
                form_tokens = expected_form_tokens_by_page.get(idx)
                if form_tokens:
                    normalized_form = " ".join(page.get_text("text", flags=0).split())
                    if any(tok not in normalized_form for tok in form_tokens):
                        raise ValueError(
                            f"Проверка экспорта не подтвердила видимый текст поля формы на странице {idx + 1}."
                        )
                if idx in pages_with_drawings and len(page.get_drawings()) == 0:
                    raise ValueError(
                        f"Проверка экспорта не подтвердила векторные элементы на странице {idx + 1}."
                    )
                if idx in pages_with_images and len(page.get_images()) == 0:
                    raise ValueError(
                        f"Проверка экспорта не подтвердила добавленную PNG-подпись на странице {idx + 1}."
                    )
                if any(item[0] == idx for item in expected_form_checks):
                    reopened_widgets_by_page[idx] = list(page.widgets() or ())
            for (
                page_idx,
                w_idx,
                field_name,
                wg_kind,
                expected_val,
                on_state,
            ) in expected_form_checks:
                page_widgets = reopened_widgets_by_page.get(page_idx, [])
                if not (0 <= w_idx < len(page_widgets)):
                    raise ValueError(
                        f"Проверка экспорта не нашла сохранённое поле формы «{field_name}»."
                    )
                reopened_wg = page_widgets[w_idx]
                actual_val = _normalize_widget_value(
                    getattr(reopened_wg, "field_value", ""), wg_kind, on_state
                )
                if actual_val != expected_val:
                    raise ValueError(
                        f"Проверка экспорта выявила несоответствие значения поля «{field_name}»."
                    )
            return PdfInfo(req.output_path, reopened.page_count, tuple(sizes))

    if isinstance(req, ValidatePdfRequest):
        with _open_pdf_in_worker(pymupdf_mod, req.path) as (doc, _auth, _was_enc):
            if req.expected_pages is not None and doc.page_count != req.expected_pages:
                raise ValueError("Сохраняемый PDF не прошёл проверку количества страниц.")
            sizes = []
            for page in doc:
                _validate_page_rect(page.rect)
                sizes.append((float(page.rect.width), float(page.rect.height)))
            return PdfInfo(req.path, doc.page_count, tuple(sizes))

    raise ValueError("Неизвестный тип запроса к процессу PDF.")


def _worker_main(recv_conn: Any, send_conn: Any) -> None:
    """Spawned child-process entry point owning all PyMuPDF calls."""
    import pymupdf

    pid = os.getpid()
    try:
        while True:
            try:
                req = recv_conn.recv()
            except EOFError:
                break
            if isinstance(req, ShutdownRequest):
                try:
                    send_conn.send(WorkerResponse(req.request_id, True, None, worker_pid=pid))
                except (BrokenPipeError, EOFError, OSError):
                    pass
                break
            try:
                payload = _handle_worker_request(pymupdf, req)
            except Exception as exc:
                response = WorkerResponse(
                    req.request_id,
                    False,
                    error=str(exc) or "Не удалось выполнить операцию с PDF.",
                    error_type=type(exc).__name__,
                    worker_pid=pid,
                )
            else:
                response = WorkerResponse(req.request_id, True, payload, worker_pid=pid)
            try:
                send_conn.send(response)
            except (BrokenPipeError, EOFError, OSError):
                break
    finally:
        for conn in (recv_conn, send_conn):
            try:
                conn.close()
            except OSError:
                pass


@dataclass
class _QueuedItem:
    request: Any
    coalesce_key: Any
    is_export: bool
    future: concurrent.futures.Future
    on_done: Callable[[Any], None] | None = None
    on_error: Callable[[Exception], None] | None = None
    on_cancelled: Callable[[], None] | None = None
    cancelled: bool = False


class PdfRequestHandle:
    """Handle for tracking and cancelling a queued PDF request."""

    def __init__(self, client: "PdfWorkerClient", item: _QueuedItem):
        self._client = client
        self._item = item

    @property
    def request_id(self) -> int:
        return self._item.request.request_id

    @property
    def session_id(self) -> int:
        return getattr(self._item.request, "session_id", 0)

    @property
    def revision(self) -> int:
        return getattr(self._item.request, "revision", 0)

    @property
    def future(self) -> concurrent.futures.Future:
        return self._item.future

    def cancel(self) -> bool:
        return self._client._cancel_item(self._item)

    def result(self, timeout: float | None = None) -> Any:
        return self._item.future.result(timeout=timeout)


class PdfWorkerClient:
    """Client managing one spawned PyMuPDF worker process, coalescing, and byte-bounded caches."""

    def __init__(
        self,
        *,
        thumbnail_cache_bytes: int = THUMBNAIL_CACHE_MAX_BYTES,
        display_cache_bytes: int = DISPLAY_CACHE_MAX_BYTES,
        start_method: str = "spawn",
    ):
        self._ctx = multiprocessing.get_context(start_method)
        self.thumbnail_cache = ByteLRUCache(thumbnail_cache_bytes)
        self.display_cache = ByteLRUCache(display_cache_bytes)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: collections.deque[_QueuedItem] = collections.deque()
        self._active_item: _QueuedItem | None = None
        self._dispatcher: threading.Thread | None = None
        self._process: Any = None
        self._parent_send: Any = None
        self._parent_recv: Any = None
        self._worker_pid: int | None = None
        self._next_request_id = 1
        self._closing = False
        self._closed = False
        self.coalesced_count = 0
        self._pdf_page_counts: dict[tuple[str, int, int], int] = {}

    @property
    def worker_pid(self) -> int | None:
        with self._lock:
            if self._process is not None and self._process.is_alive():
                return self._worker_pid
            return None

    @property
    def is_alive(self) -> bool:
        with self._lock:
            return bool(self._process is not None and self._process.is_alive())

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending) + (1 if self._active_item is not None else 0)

    @staticmethod
    def _file_key(path_str: str) -> tuple[str, int, int] | None:
        try:
            resolved = Path(path_str).resolve()
            st = resolved.stat()
            return (str(resolved), st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _ensure_dispatcher_locked(self) -> None:
        if self._dispatcher is None or not self._dispatcher.is_alive():
            self._dispatcher = threading.Thread(
                target=self._dispatch_loop,
                name="cardprint-pdf-dispatcher",
                daemon=True,
            )
            self._dispatcher.start()

    def _spawn_process_locked(self) -> None:
        parent_recv, child_send = self._ctx.Pipe(duplex=False)
        child_recv, parent_send = self._ctx.Pipe(duplex=False)
        proc = self._ctx.Process(
            target=_worker_main,
            args=(child_recv, child_send),
            name="cardprint-pymupdf-worker",
            daemon=True,
        )
        proc.start()
        # Close child ends in parent so child death immediately raises EOFError on parent_recv.
        child_recv.close()
        child_send.close()
        self._process = proc
        self._parent_send = parent_send
        self._parent_recv = parent_recv
        self._worker_pid = proc.pid

    def _cleanup_process_locked(self) -> None:
        for conn in (self._parent_send, self._parent_recv):
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
        proc = self._process
        self._parent_send = None
        self._parent_recv = None
        self._process = None
        self._worker_pid = None
        if proc is not None:
            try:
                proc.join(timeout=0.2)
            except Exception:
                pass

    def _cancel_item_locked(self, item: _QueuedItem) -> bool:
        if item.cancelled or self._active_item is item:
            return False
        try:
            self._pending.remove(item)
        except ValueError:
            return False
        item.cancelled = True
        return True

    def _finish_cancelled(self, item: _QueuedItem) -> None:
        if not item.future.done():
            item.future.set_exception(RequestCancelledError("Операция отменена."))
        if item.on_cancelled is not None:
            item.on_cancelled()

    def _cancel_item(self, item: _QueuedItem) -> bool:
        with self._lock:
            removed = self._cancel_item_locked(item)
        if removed:
            self._finish_cancelled(item)
        return removed

    def cancel_key(self, coalesce_key: Any) -> int:
        if coalesce_key is None:
            return 0
        cancelled_items: list[_QueuedItem] = []
        with self._lock:
            kept: collections.deque[_QueuedItem] = collections.deque()
            while self._pending:
                item = self._pending.popleft()
                if item.coalesce_key == coalesce_key:
                    item.cancelled = True
                    cancelled_items.append(item)
                else:
                    kept.append(item)
            self._pending = kept
        for item in cancelled_items:
            self._finish_cancelled(item)
        return len(cancelled_items)

    def cancel_session(self, session_id: int) -> int:
        cancelled_items: list[_QueuedItem] = []
        with self._lock:
            kept: collections.deque[_QueuedItem] = collections.deque()
            while self._pending:
                item = self._pending.popleft()
                if getattr(item.request, "session_id", 0) == session_id:
                    item.cancelled = True
                    cancelled_items.append(item)
                else:
                    kept.append(item)
            self._pending = kept
        for item in cancelled_items:
            self._finish_cancelled(item)
        return len(cancelled_items)

    def cancel_pending(self, *, keep_exports: bool = True) -> int:
        cancelled_items: list[_QueuedItem] = []
        with self._lock:
            kept: collections.deque[_QueuedItem] = collections.deque()
            while self._pending:
                item = self._pending.popleft()
                if keep_exports and item.is_export:
                    kept.append(item)
                else:
                    item.cancelled = True
                    cancelled_items.append(item)
            self._pending = kept
        for item in cancelled_items:
            self._finish_cancelled(item)
        return len(cancelled_items)

    def submit(
        self,
        request: Any,
        *,
        coalesce_key: Any = None,
        is_export: bool = False,
        on_done: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_cancelled: Callable[[], None] | None = None,
    ) -> PdfRequestHandle:
        coalesced_items: list[_QueuedItem] = []
        with self._lock:
            if self._closing or self._closed:
                req = replace(request, request_id=self._next_request_id)
                self._next_request_id += 1
                item = _QueuedItem(
                    req,
                    coalesce_key,
                    is_export,
                    concurrent.futures.Future(),
                    on_done,
                    on_error,
                    on_cancelled,
                    cancelled=True,
                )
                self._finish_cancelled(item)
                return PdfRequestHandle(self, item)

            req_id = self._next_request_id
            self._next_request_id += 1
            req = replace(request, request_id=req_id)

            if coalesce_key is not None:
                kept: collections.deque[_QueuedItem] = collections.deque()
                while self._pending:
                    queued = self._pending.popleft()
                    if queued.coalesce_key == coalesce_key:
                        queued.cancelled = True
                        coalesced_items.append(queued)
                        self.coalesced_count += 1
                    else:
                        kept.append(queued)
                self._pending = kept

            item = _QueuedItem(
                request=req,
                coalesce_key=coalesce_key,
                is_export=is_export,
                future=concurrent.futures.Future(),
                on_done=on_done,
                on_error=on_error,
                on_cancelled=on_cancelled,
            )
            self._pending.append(item)
            self._ensure_dispatcher_locked()
            self._cond.notify_all()

        for old in coalesced_items:
            self._finish_cancelled(old)
        return PdfRequestHandle(self, item)

    def _try_cache_hit(self, req: Any) -> Any | None:
        if getattr(req, "password", None) is not None:
            return None
        if isinstance(req, RenderPageRequest):
            file_key = self._file_key(req.path)
            if file_key is None:
                return None
            return self.display_cache.get((file_key, req.page, float(req.dpi)))

        if isinstance(req, RenderEditorPageRequest):
            file_key = self._file_key(req.path)
            if file_key is None:
                return None
            return self.display_cache.get(
                ("editor", file_key, req.page, round(float(req.scale), 6), int(req.extra_turns) % 4)
            )

        if isinstance(req, ThumbnailBatchRequest):
            file_key = self._file_key(req.path)
            if file_key is None or req.start_page < 0 or req.count <= 0:
                return None
            with self._lock:
                total = self._pdf_page_counts.get(file_key)
            if total is None:
                return None
            end_page = min(req.start_page + req.count, total)
            if end_page <= req.start_page:
                return ThumbnailBatchResult(req.path, total, ())
            items: list[tuple[int, RenderedImage]] = []
            for page_index in range(req.start_page, end_page):
                cached = self.thumbnail_cache.get(
                    (file_key, page_index, req.max_width, req.max_height)
                )
                if cached is None:
                    return None
                items.append((page_index, cached))
            return ThumbnailBatchResult(req.path, total, tuple(items))

        return None

    def _store_cache(self, req: Any, payload: Any) -> None:
        if getattr(req, "password", None) is not None:
            return
        path = getattr(req, "path", None)
        if not path:
            return
        file_key = self._file_key(path)
        if file_key is None:
            return
        if isinstance(req, InspectPdfRequest) and isinstance(payload, PdfInfo):
            with self._lock:
                self._pdf_page_counts[file_key] = payload.page_count
        elif isinstance(req, InspectPdfDetailedRequest) and isinstance(payload, PdfDetailedInfo):
            with self._lock:
                self._pdf_page_counts[file_key] = payload.page_count
        elif isinstance(req, RenderPageRequest) and isinstance(payload, RenderedImage):
            self.display_cache.put((file_key, req.page, float(req.dpi)), payload, payload.nbytes)
        elif isinstance(req, RenderEditorPageRequest) and isinstance(payload, RenderedImage):
            self.display_cache.put(
                (
                    "editor",
                    file_key,
                    req.page,
                    round(float(req.scale), 6),
                    int(req.extra_turns) % 4,
                ),
                payload,
                payload.nbytes,
            )
        elif isinstance(req, ThumbnailBatchRequest) and isinstance(payload, ThumbnailBatchResult):
            with self._lock:
                self._pdf_page_counts[file_key] = payload.total_pages
            for page_index, img in payload.items:
                self.thumbnail_cache.put(
                    (file_key, page_index, req.max_width, req.max_height),
                    img,
                    img.nbytes,
                )

    def _execute_in_worker(self, req: Any) -> Any:
        with self._lock:
            if self._process is not None and not self._process.is_alive():
                self._cleanup_process_locked()
                raise PdfWorkerCrashError(
                    "Фоновый процесс обработки PDF аварийно завершился. Повторите операцию."
                )
            if self._process is None:
                self._spawn_process_locked()
            send_conn = self._parent_send
            recv_conn = self._parent_recv

        try:
            send_conn.send(req)
            resp: WorkerResponse = recv_conn.recv()
        except (EOFError, BrokenPipeError, OSError) as exc:
            with self._lock:
                self._cleanup_process_locked()
            raise PdfWorkerCrashError(
                "Фоновый процесс обработки PDF аварийно завершился. Повторите операцию."
            ) from exc

        if not resp.ok:
            msg = resp.error or "Не удалось выполнить операцию с PDF."
            if resp.error_type == "RuntimeError":
                raise RuntimeError(msg)
            if resp.error_type == "PdfPasswordRequiredError":
                raise PdfPasswordRequiredError(msg)
            if resp.error_type == "PdfInvalidPasswordError":
                raise PdfInvalidPasswordError(msg)
            raise ValueError(msg)
        return resp.payload

    def _dispatch_loop(self) -> None:
        while True:
            with self._lock:
                while not self._pending and not self._closing:
                    self._cond.wait()
                if not self._pending and self._closing:
                    self._active_item = None
                    self._cond.notify_all()
                    return
                item = self._pending.popleft()
                if item.cancelled:
                    continue
                self._active_item = item

            req = item.request
            try:
                cached = self._try_cache_hit(req)
                if cached is not None:
                    result = cached
                else:
                    result = self._execute_in_worker(req)
                    self._store_cache(req, result)
            except Exception as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
                if item.on_error is not None:
                    item.on_error(exc)
            else:
                if not item.future.done():
                    item.future.set_result(result)
                if item.on_done is not None:
                    item.on_done(result)
            finally:
                with self._lock:
                    self._active_item = None
                    self._cond.notify_all()

    def inspect_pdf(self, path: str | Path) -> PdfInfo:
        resolved = str(Path(path).resolve())
        return self.submit(InspectPdfRequest(resolved)).result()

    def render_thumbnail_batch(
        self,
        path: str | Path,
        start_page: int,
        count: int = DEFAULT_THUMBNAIL_BATCH_SIZE,
        max_width: int = 180,
        max_height: int = 140,
        *,
        password: str | None = None,
    ) -> ThumbnailBatchResult:
        resolved = str(Path(path).resolve())
        return self.submit(
            ThumbnailBatchRequest(
                resolved, start_page, count, max_width, max_height, password=password
            )
        ).result()

    def render_page(self, path: str | Path, page: int, dpi: float = PDF_DPI) -> RenderedImage:
        resolved = str(Path(path).resolve())
        return self.submit(RenderPageRequest(resolved, page, dpi=dpi)).result()

    def validate_pdf(self, path: str | Path, expected_pages: int | None = None) -> PdfInfo:
        resolved = str(Path(path).resolve())
        return self.submit(
            ValidatePdfRequest(resolved, expected_pages=expected_pages),
            is_export=True,
        ).result()

    def inspect_pdf_detailed(
        self,
        path: str | Path,
        *,
        password: str | None = None,
        session_id: int = 0,
        revision: int = 0,
    ) -> PdfDetailedInfo:
        resolved = str(Path(path).resolve())
        return self.submit(
            InspectPdfDetailedRequest(
                resolved, password=password, session_id=session_id, revision=revision
            )
        ).result()

    def render_editor_page(
        self,
        path: str | Path,
        page: int,
        *,
        scale: float = 1.5,
        extra_turns: int = 0,
        password: str | None = None,
        session_id: int = 0,
        revision: int = 0,
        coalesce_key: Any = None,
    ) -> RenderedImage:
        resolved = str(Path(path).resolve())
        return self.submit(
            RenderEditorPageRequest(
                resolved,
                page,
                scale=scale,
                extra_turns=extra_turns,
                password=password,
                session_id=session_id,
                revision=revision,
            ),
            coalesce_key=coalesce_key,
        ).result()

    def export_edited_pdf(self, request: ExportEditedPdfRequest) -> PdfInfo:
        return self.submit(request, is_export=True).result()

    def shutdown(self, *, timeout: float = 5.0) -> None:
        cancelled_items: list[_QueuedItem] = []
        with self._lock:
            if self._closed:
                return
            self._closing = True
            kept: collections.deque[_QueuedItem] = collections.deque()
            while self._pending:
                item = self._pending.popleft()
                if item.is_export:
                    kept.append(item)
                else:
                    item.cancelled = True
                    cancelled_items.append(item)
            self._pending = kept
            self._cond.notify_all()
            dispatcher = self._dispatcher

        for item in cancelled_items:
            self._finish_cancelled(item)

        if dispatcher is not None and dispatcher.is_alive():
            dispatcher.join(timeout=timeout)

        with self._lock:
            proc = self._process
            send_conn = self._parent_send
            recv_conn = self._parent_recv
            self._process = None
            self._parent_send = None
            self._parent_recv = None
            self._worker_pid = None
            self._dispatcher = None
            self._closed = True

        if proc is not None and proc.is_alive():
            try:
                if send_conn is not None:
                    send_conn.send(ShutdownRequest())
                if recv_conn is not None and recv_conn.poll(timeout):
                    recv_conn.recv()
            except (EOFError, BrokenPipeError, OSError):
                pass
            proc.join(timeout=min(timeout, 2.0))
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=1.0)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=0.5)
        elif proc is not None:
            try:
                proc.join(timeout=0.2)
            except Exception:
                pass

        for conn in (send_conn, recv_conn):
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass


_default_lock = threading.Lock()
_default_worker: PdfWorkerClient | None = None


def get_default_pdf_worker() -> PdfWorkerClient:
    """Return the lazily initialized process-wide PDF worker client."""
    global _default_worker
    with _default_lock:
        if _default_worker is None or _default_worker._closed:
            _default_worker = PdfWorkerClient()
        return _default_worker


def shutdown_default_pdf_worker() -> None:
    """Shut down the default PDF worker process if it was started."""
    global _default_worker
    with _default_lock:
        worker = _default_worker
        _default_worker = None
    if worker is not None:
        worker.shutdown()


atexit.register(shutdown_default_pdf_worker)
