"""Versioned CardPrint projects: bounded JSON, parameter-only persistence, staged loading.

IDs are retained on relink and Save As. V1 front/back projects migrate explicitly
to v2 slot collections, stable sheet IDs, page-local annotations and size presets. No credentials
or image data are serialized. Call disk/render operations outside the GUI thread.
"""

import json
import math
import os
import re
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from PIL import Image

from .export import (
    OriginalGuard,
    SourceChangedError,
    SourceFingerprint,
    atomic_write_file,
    fingerprint_file,
    get_default_original_guard,
)
from .fonts import layout_text_annotation
from .geometry import (
    MAX_SHEETS,
    MAX_SLOTS,
    CardSize,
    Layout,
    SizePreset,
    TextAnnotation,
    arrange_pages,
    quad_size,
    validate_quad,
)
from .imaging import Source, load_source
from .model import CardSnapshot, WorkspaceSnapshot
from .pdf_worker import (
    MAX_PIXELS,
    PDF_DPI,
    PdfInvalidPasswordError,
    PdfPasswordRequiredError,
    get_default_pdf_worker,
)

SCHEMA_VERSION = 2
MAX_ORIGINAL_BYTES = 512 * 1024 * 1024
MAX_PROJECT_BYTES = 2 * 1024 * 1024
MAX_SOURCES = 128
MAX_PAGES = 512
MAX_ANNOTATIONS = 256
MAX_TEXT = 8192


def _invalid():
    return ValueError("Некорректный формат или параметры проекта .cardprint.")


def _keys(value, names):
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise _invalid()
    return value


def _string(value, limit=128):
    if not isinstance(value, str) or not value or len(value) > limit or "\x00" in value:
        raise _invalid()
    return value


def _number(value, low, high, *, integer=False):
    if type(value) not in ((int,) if integer else (int, float)):
        raise _invalid()
    if not low <= value <= high or not math.isfinite(value):
        raise _invalid()
    return value


def _control_number(value, low, high):
    _number(value, low, high)
    if abs(value - round(value, 2)) > 1e-8:
        raise ValueError("Размеры и компоновка проекта поддерживают точность до 0,01 мм.")


def _boolean(value):
    if type(value) is not bool:
        raise _invalid()


def _items(value, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise _invalid()
    return value


def validate_project(data):
    """Validate all JSON before source access. Reject unknown fields and versions."""
    if not isinstance(data, dict) or type(data.get("version")) is not int:
        raise _invalid()
    if data["version"] == 1:
        data = migrate_v1(data)
    if data["version"] != SCHEMA_VERSION:
        raise ValueError("Версия проекта не поддерживается. Обновите приложение.")
    _keys(data, "format version sheet_ids sources pages slots layout annotations presets")
    if data["format"] != "cardprint":
        raise _invalid()
    sheet_ids = _items(data["sheet_ids"], MAX_SHEETS)
    if not sheet_ids or len({_string(sid) for sid in sheet_ids}) != len(sheet_ids):
        raise _invalid()
    preset_ids = set()
    for preset in _items(data["presets"], 64):
        _keys(preset, "id label width_mm height_mm orientation")
        _string(preset["id"])
        _string(preset["label"])
        if preset["id"] in preset_ids:
            raise _invalid()
        preset_ids.add(preset["id"])
        _control_number(preset["width_mm"], 1, 400)
        _control_number(preset["height_mm"], 1, 400)
        SizePreset(**preset)
    source_ids, page_ids, slots, annotation_ids = set(), set(), set(), set()
    source_types = {}
    for source in _items(data["sources"], MAX_SOURCES):
        _keys(source, "id path size sha256")
        sid = _string(source["id"])
        if sid in source_ids:
            raise _invalid()
        source_ids.add(sid)
        path = _string(source["path"], 4096)
        suffix = Path(path).suffix.lower()
        if suffix not in (".pdf", ".png", ".jpg", ".jpeg"):
            raise _invalid()
        source_types[sid] = suffix
        _number(source["size"], 0, 2**63 - 1, integer=True)
        if not re.fullmatch(r"[a-f0-9]{64}", _string(source["sha256"])):
            raise _invalid()
    page_keys = set()
    for page in _items(data["pages"], MAX_PAGES):
        _keys(page, "id source_id index")
        pid = _string(page["id"])
        sid = _string(page["source_id"])
        if pid in page_ids or sid not in source_ids:
            raise _invalid()
        page_ids.add(pid)
        if source_types[sid] == ".pdf":
            _number(page["index"], 0, 100000, integer=True)
        elif page["index"] is not None:
            raise _invalid()
        key = (sid, page["index"])
        if key in page_keys:
            raise _invalid()
        page_keys.add(key)
    for slot in _items(data["slots"], MAX_SLOTS):
        _keys(slot, "id page_id turns points radius size")
        sid = _string(slot["id"])
        if sid in slots:
            raise _invalid()
        slots.add(sid)
        if _string(slot["page_id"]) not in page_ids:
            raise _invalid()
        _number(slot["turns"], 0, 3, integer=True)
        _control_number(slot["radius"], 0, 20)
        points = _items(slot["points"], 4)
        if len(points) != 4:
            raise _invalid()
        for point in points:
            if len(_items(point, 2)) != 2:
                raise _invalid()
            for coordinate in point:
                _number(coordinate, 0, 80_000_000)
        validate_quad(points, 80_000_001, 80_000_001)
        width, height = quad_size(points)
        if width * height > MAX_PIXELS:
            raise ValueError("Результат слишком велик (более 80 мегапикселей).")
        size = _keys(slot["size"], "mode width_mm height_mm")
        if size["mode"] not in ("id1", "aspect", "custom"):
            raise _invalid()
        _control_number(size["width_mm"], 1, 400)
        _control_number(size["height_mm"], 1, 400)
    layout = _keys(
        data["layout"],
        "template gap_mm margin_mm offset_x_mm offset_y_mm crop_marks multi_page columns",
    )
    if layout["template"] not in ("vertical", "horizontal", "grid", "list"):
        raise _invalid()
    for name, low, high in (
        ("gap_mm", 0, 150),
        ("margin_mm", 0, 100),
        ("offset_x_mm", -200, 200),
        ("offset_y_mm", -290, 290),
    ):
        _control_number(layout[name], low, high)
    _boolean(layout["crop_marks"])
    _boolean(layout["multi_page"])
    _number(layout["columns"], 1, 20, integer=True)
    if not layout["multi_page"] and len(sheet_ids) != 1:
        raise ValueError("Для нескольких листов включите многостраничный режим.")
    sizes = {
        slot["id"]: CardSize(**slot["size"]).resolve(quad_size(slot["points"]))
        for slot in data["slots"]
    }
    if len(arrange_pages(sizes, Layout(**layout))) > len(sheet_ids):
        raise ValueError("В проекте недостаточно листов для всех карточек.")
    for annotation in _items(data["annotations"], MAX_ANNOTATIONS):
        _keys(
            annotation,
            "id text x_mm y_mm font_family font_size_pt color_hex angle_deg opacity align is_watermark sheet_id",
        )
        if _string(annotation["sheet_id"]) not in sheet_ids:
            raise _invalid()
        aid = _string(annotation["id"])
        if aid in annotation_ids:
            raise _invalid()
        annotation_ids.add(aid)
        _string(annotation["text"], MAX_TEXT)
        for key in ("font_family", "color_hex", "align"):
            _string(annotation[key])
        for key in ("x_mm", "y_mm", "font_size_pt", "angle_deg", "opacity"):
            _number(annotation[key], -10000, 10000)
        _boolean(annotation["is_watermark"])
        layout_text_annotation(TextAnnotation(**annotation))
    return data


def migrate_v1(data: dict) -> dict:
    """Explicit lossless migration; reject unknown legacy fields before adding defaults."""
    _keys(data, "format version sheet_id sources pages slots layout annotations")
    if data["sheet_id"] != "a4-1":
        raise _invalid()
    _keys(data["layout"], "template gap_mm margin_mm offset_x_mm offset_y_mm crop_marks")
    if data["layout"]["template"] not in ("vertical", "horizontal"):
        raise _invalid()
    for slot in _items(data["slots"], 2):
        if not isinstance(slot, dict) or slot.get("id") not in ("front", "back"):
            raise _invalid()
    for annotation in _items(data["annotations"], MAX_ANNOTATIONS):
        _keys(
            annotation,
            "id text x_mm y_mm font_family font_size_pt color_hex angle_deg opacity align is_watermark",
        )
    migrated = deepcopy(data)
    migrated["version"] = SCHEMA_VERSION
    migrated["sheet_ids"] = [migrated.pop("sheet_id")]
    migrated["presets"] = []
    migrated["layout"].update(multi_page=False, columns=2)
    for annotation in migrated["annotations"]:
        annotation["sheet_id"] = "a4-1"
    return migrated


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _invalid()
        result[key] = value
    return result


def read_project(path: str | Path) -> dict:
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_PROJECT_BYTES + 1)
        if len(raw) > MAX_PROJECT_BYTES:
            raise ValueError("Проект слишком большой (лимит 2 МиБ).")
        return validate_project(json.loads(raw, object_pairs_hook=_unique_object))
    except OSError as exc:
        raise ValueError("Не удалось прочитать файл проекта .cardprint.") from exc
    except (UnicodeError, RecursionError, TypeError, OverflowError) as exc:
        raise _invalid() from exc
    except json.JSONDecodeError as exc:
        raise _invalid() from exc


def _source_path(project_path, source):
    return (Path(project_path).absolute().parent.resolve() / source["path"]).resolve()


def _relative(path, target):
    try:
        return os.path.relpath(path, Path(target).absolute().parent.resolve())
    except ValueError:  # Different Windows drives.
        return str(Path(path).resolve())


@dataclass(frozen=True)
class ProjectIdentity:
    path: Path
    data: dict


@dataclass(frozen=True)
class LoadedProject:
    identity: ProjectIdentity
    snapshot: WorkspaceSnapshot
    sources: tuple[Source, ...]
    original_paths: frozenset[Path]
    modified: bool = False


class ProjectSourceIssue(ValueError):
    def __init__(self, source_id, path, reason, fingerprint=None):
        self.source_id = source_id
        self.path = Path(path)
        self.reason = reason
        self.fingerprint = fingerprint
        labels = {
            "missing": "Исходник недоступен. Выберите его новое расположение.",
            "changed": "Исходник изменился. Подтвердите перезагрузку или выберите другой файл.",
            "password": "Для исходного PDF требуется пароль. Пароль не хранится в проекте.",
            "invalid_password": "Неверный пароль исходного PDF. Повторите ввод.",
        }
        super().__init__(f"{self.path.name}: {labels[reason]}")


def build_project(
    snapshot: WorkspaceSnapshot,
    sources: tuple[Source, ...],
    target: str | Path,
    *,
    identity: ProjectIdentity | None = None,
) -> dict:
    """Capture only explicitly allowed parameters; reuse identities across Save As."""
    old_sources, old_pages = {}, {}
    if identity is not None:
        for entry in identity.data["sources"]:
            old_sources[_source_path(identity.path, entry)] = entry["id"]
        old_pages = {(p["source_id"], p["index"]): p["id"] for p in identity.data["pages"]}
    data = dict(
        format="cardprint",
        version=SCHEMA_VERSION,
        sheet_ids=list(snapshot.sheet_ids),
        presets=[asdict(p) for p in snapshot.presets],
        sources=[],
        pages=[],
        slots=[],
        layout=asdict(snapshot.layout),
        annotations=[asdict(a) for a in snapshot.annotations],
    )
    paths, pages, fingerprints = {}, {}, {}
    for source in (*sources, *(card.source for _, card in snapshot.cards)):
        path = source.path.resolve()
        fp = source.fingerprint
        if fp is None:
            raise ValueError("Сначала перезагрузите исходник: отсутствует отпечаток файла.")
        signature = (fp.size, fp.sha256)
        if path in fingerprints and fingerprints[path] != signature:
            raise SourceChangedError("У сторон разные версии исходника. Перезагрузите файл.")
        fingerprints[path] = signature
        if path not in paths:
            sid = old_sources.get(path, uuid4().hex)
            paths[path] = sid
            data["sources"].append(
                dict(id=sid, path=_relative(path, target), size=fp.size, sha256=fp.sha256)
            )
        key = (path, source.page)
        if key not in pages:
            sid = paths[path]
            pid = old_pages.get((sid, source.page), uuid4().hex)
            pages[key] = pid
            data["pages"].append(dict(id=pid, source_id=sid, index=source.page))
    for side, card in snapshot.cards:
        data["slots"].append(
            dict(
                id=side,
                page_id=pages[(card.source.path.resolve(), card.source.page)],
                turns=card.turns,
                points=[list(p) for p in card.points],
                radius=card.radius,
                size=asdict(card.size),
            )
        )
    return validate_project(data)


def save_project(
    snapshot: WorkspaceSnapshot,
    target: str | Path,
    *,
    sources: tuple[Source, ...] = (),
    identity: ProjectIdentity | None = None,
    overwrite: bool = False,
    original_guard: OriginalGuard | None = None,
) -> ProjectIdentity:
    guard = original_guard if original_guard is not None else get_default_original_guard()
    target = Path(target).absolute()
    data = build_project(snapshot, sources, target, identity=identity)
    for source in data["sources"]:
        path = _source_path(target, source)
        guard.register(path)
        guard.validate_source(
            path, expected=SourceFingerprint(path, source["size"], 0, source["sha256"])
        )
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    if len(raw) > MAX_PROJECT_BYTES:
        raise ValueError("Проект слишком большой (лимит 2 МиБ).")

    def validate_staged(staging):
        read_project(staging)
        for source in data["sources"]:
            path = _source_path(target, source)
            guard.validate_source(
                path, expected=SourceFingerprint(path, source["size"], 0, source["sha256"])
            )

    guard.register_project(target)
    atomic_write_file(
        target,
        lambda staging: staging.write_bytes(raw),
        overwrite=overwrite,
        validator_fn=validate_staged,
        original_guard=guard.project_write_guard(),
    )
    return ProjectIdentity(target, data)


def load_project(
    path, *, relinks=None, accepted_changes=None, passwords=None, worker=None, original_guard=None
):
    """Construct a temporary session. Caller must swap only after successful return.

    accepted_changes maps source IDs to the exact fingerprint explicitly approved
    by the user. Passwords are supplied per source ID and never enter returned state.
    """
    path = Path(path).resolve()
    data = read_project(path)
    relinks, accepted_changes, passwords = relinks or {}, accepted_changes or {}, passwords or {}
    originals = {_source_path(path, s) for s in data["sources"]}
    sources, arrays, cards, resolved = {}, {}, [], {}
    modified = False
    local_guard = OriginalGuard()
    client = worker
    for entry in data["sources"]:
        sid = entry["id"]
        target = Path(relinks.get(sid, _source_path(path, entry))).resolve()
        originals.add(target)
        try:
            fp = fingerprint_file(target)
        except ValueError as exc:
            raise ProjectSourceIssue(sid, target, "missing") from exc
        if fp.size != entry["size"] or fp.sha256 != entry["sha256"]:
            approved = accepted_changes.get(sid)
            if approved is None or approved.sha256 != fp.sha256 or approved.size != fp.size:
                raise ProjectSourceIssue(sid, target, "changed", fp)
            modified = True
        modified |= target != _source_path(path, entry)
        if target.suffix.lower() != Path(entry["path"]).suffix.lower():
            raise ValueError("Тип нового исходника должен совпадать с типом сохранённого.")
        entry.update(path=_relative(target, path), size=fp.size, sha256=fp.sha256)
        resolved[sid] = (target, fp)
        local_guard.register(target, fingerprint=fp)
    needed = {s["page_id"] for s in data["slots"]}
    original_bytes = 0
    for page in data["pages"]:
        sid, pid = page["source_id"], page["id"]
        target, fp = resolved[sid]
        if page["index"] is None:
            source = Source(target, None, Image.new("RGB", (1, 1)), fp)
            array = load_source(source, original_guard=local_guard)
            thumb = Image.fromarray(array)
            thumb.thumbnail((180, 140))
            source = Source(target, None, thumb, fp)
        else:
            client = client or get_default_pdf_worker()
            try:
                batch = client.render_thumbnail_batch(
                    target, page["index"], count=1, password=passwords.get(sid)
                )
                if not batch.items or batch.items[0][0] != page["index"]:
                    raise ValueError("Указанная страница PDF отсутствует.")
                source = Source(target, page["index"], batch.items[0][1].to_pil(), fp)
                array = (
                    client.render_editor_page(
                        target, page["index"], scale=PDF_DPI / 72, password=passwords.get(sid)
                    ).to_array()
                    if pid in needed
                    else None
                )
            except (PdfPasswordRequiredError, PdfInvalidPasswordError) as exc:
                reason = (
                    "invalid_password" if isinstance(exc, PdfInvalidPasswordError) else "password"
                )
                raise ProjectSourceIssue(sid, target, reason) from exc
        sources[pid] = source
        if pid in needed:
            original_bytes += array.nbytes
            if original_bytes > MAX_ORIGINAL_BYTES:
                raise ValueError("Исходники назначенных карточек превышают лимит памяти 512 МиБ.")
            array.flags.writeable = False
            arrays[pid] = array
    for slot in data["slots"]:
        pid = slot["page_id"]
        array = arrays[pid]
        h, w = array.shape[:2]
        if slot["turns"] % 2:
            w, h = h, w
        points = validate_quad(slot["points"], w, h)
        cards.append(
            (
                slot["id"],
                CardSnapshot(
                    sources[pid],
                    array,
                    points,
                    slot["turns"],
                    slot["radius"],
                    CardSize(**slot["size"]),
                ),
            )
        )
    cards.sort(key=lambda item: {"front": 0, "back": 1}.get(item[0], 2))
    snapshot = WorkspaceSnapshot(
        tuple(cards),
        Layout(**data["layout"]),
        tuple(TextAnnotation(**a) for a in data["annotations"]),
        tuple(data["sheet_ids"]),
        tuple(SizePreset(**p) for p in data["presets"]),
    )
    for target, fp in resolved.values():
        local_guard.validate_source(target, expected=fp)
    guard = original_guard if original_guard is not None else get_default_original_guard()
    guard.register_many(originals)
    guard.register_project(path)
    return LoadedProject(
        ProjectIdentity(path, data),
        snapshot,
        tuple(sources.values()),
        frozenset(originals),
        modified,
    )
