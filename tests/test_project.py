import json
import shutil
from dataclasses import replace

import numpy as np
import pymupdf
import pytest
from PIL import Image

from cardprint.export import OriginalGuard, OriginalOverwriteError, atomic_write_file
from cardprint.geometry import CardSize, Layout, TextAnnotation
from cardprint.imaging import discover, full_quad, load_source
from cardprint.model import CardSnapshot, WorkspaceSnapshot
from cardprint.project import (
    MAX_PROJECT_BYTES,
    ProjectSourceIssue,
    load_project,
    read_project,
    save_project,
)


@pytest.fixture
def project_setup(tmp_path):
    source_path = tmp_path / "исходник.png"
    image = Image.new("RGB", (100, 60), "#a0c0e0")
    image.putpixel((10, 20), (11, 22, 33))
    image.save(source_path)
    source = discover(source_path)[0]
    card = CardSnapshot(
        source, load_source(source), full_quad(60, 100), 1, 2.5, CardSize("custom", 45, 75)
    )
    snapshot = WorkspaceSnapshot(
        (("front", card), ("back", replace(card, radius=0))),
        Layout(gap_mm=12, offset_x_mm=3, crop_marks=True),
        (
            TextAnnotation(
                "ann-1", "Копия верна · 30.11.2026", 20, 20, opacity=0.5, is_watermark=True
            ),
        ),
    )
    path = tmp_path / "сеанс.cardprint"
    identity = save_project(snapshot, path, sources=(source,))
    return path, snapshot, identity


def test_round_trip_parameters_ids_pixels_and_source_invariance(project_setup):
    path, snapshot, identity = project_setup
    original = snapshot.cards[0][1].source.path.read_bytes()
    loaded = load_project(path)
    assert loaded.snapshot.layout == snapshot.layout
    assert loaded.snapshot.annotations == snapshot.annotations
    assert loaded.original_paths == {snapshot.cards[0][1].source.path}
    assert len(loaded.sources) == 1
    for (_, actual), (_, expected) in zip(loaded.snapshot.cards, snapshot.cards, strict=True):
        assert (actual.points, actual.turns, actual.radius, actual.size) == (
            expected.points,
            expected.turns,
            expected.radius,
            expected.size,
        )
        np.testing.assert_array_equal(actual.original, expected.original)
        assert not actual.original.flags.writeable
    assert snapshot.cards[0][1].source.path.read_bytes() == original
    saved = save_project(
        loaded.snapshot, path, sources=loaded.sources, identity=loaded.identity, overwrite=True
    )
    assert saved.data == identity.data
    assert "password" not in path.read_text()
    assert "original" not in path.read_text()
    assert "thumbnail" not in path.read_text()


def test_relative_paths_moved_directory_different_cwd_and_save_as(
    project_setup, tmp_path, monkeypatch
):
    path, _, identity = project_setup
    moved = tmp_path / "moved"
    moved.mkdir()
    shutil.copy(path, moved / path.name)
    shutil.copy(tmp_path / "исходник.png", moved / "исходник.png")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    loaded = load_project(moved / path.name)
    assert loaded.sources[0].path == moved / "исходник.png"
    assert not loaded.modified
    saved = save_project(
        loaded.snapshot,
        elsewhere / "копия.cardprint",
        sources=loaded.sources,
        identity=loaded.identity,
    )
    assert saved.data["sources"][0]["path"] == "../moved/исходник.png"
    assert saved.data["sources"][0]["id"] == identity.data["sources"][0]["id"]
    assert saved.data["pages"] == identity.data["pages"]
    assert load_project(saved.path).snapshot.annotations == loaded.snapshot.annotations


def test_missing_relink_changed_and_explicit_reload(project_setup):
    path, _, identity = project_setup
    sid = identity.data["sources"][0]["id"]
    original = path.parent / "исходник.png"
    moved = path.parent / "moved.png"
    original.rename(moved)
    with pytest.raises(ProjectSourceIssue, match="недоступен"):
        load_project(path)
    loaded = load_project(path, relinks={sid: moved})
    assert loaded.modified
    assert loaded.original_paths == {original, moved}
    assert loaded.identity.data["sources"][0]["id"] == sid
    Image.new("RGB", (100, 60), "red").save(moved)
    with pytest.raises(ProjectSourceIssue) as caught:
        load_project(path, relinks={sid: moved})
    issue = caught.value
    assert issue.reason == "changed"
    loaded = load_project(path, relinks={sid: moved}, accepted_changes={sid: issue.fingerprint})
    assert tuple(loaded.snapshot.cards[0][1].original[0, 0]) == (255, 0, 0)
    Image.new("RGB", (100, 60), "blue").save(moved)
    with pytest.raises(ProjectSourceIssue):
        load_project(path, relinks={sid: moved}, accepted_changes={sid: issue.fingerprint})


def test_reloaded_source_must_still_fit_saved_corners(project_setup):
    path, _, identity = project_setup
    Image.new("RGB", (20, 20), "red").save(path.parent / "исходник.png")
    with pytest.raises(ProjectSourceIssue) as caught:
        load_project(path)
    sid = identity.data["sources"][0]["id"]
    with pytest.raises(ValueError, match="внутри изображения"):
        load_project(path, accepted_changes={sid: caught.value.fingerprint})


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(version=3),
        lambda d: d.update(version=True),
        lambda d: d.update(password="secret"),
        lambda d: d["layout"].update(gap_mm=float("nan")),
        lambda d: d["layout"].update(margin_mm="10"),
        lambda d: d["layout"].update(offset_x_mm=1e300),
        lambda d: d["layout"].update(crop_marks=1),
        lambda d: d["slots"][0].update(turns=True),
        lambda d: d["slots"][0].update(radius=-1),
        lambda d: d["slots"][0].update(page_id="missing"),
        lambda d: d["slots"][0].update(points=[[0, 0]] * 4),
        lambda d: d["slots"][0]["size"].update(mode="unknown"),
        lambda d: d["sources"][0].update(sha256="not-a-hash"),
        lambda d: d["sources"][0].update(path="x" * 4097),
        lambda d: d["sources"].append(d["sources"][0]),
        lambda d: d["pages"][0].update(index=1),
        lambda d: d["annotations"][0].update(text="x" * 8193),
        lambda d: d["annotations"][0].update(x_mm=True),
        lambda d: d["annotations"][0].update(x_mm=1000),
        lambda d: d["annotations"].append(d["annotations"][0]),
        lambda d: d.update(annotations=[d["annotations"][0]] * 257),
    ],
)
def test_invalid_schema_rejected_before_source_access(project_setup, mutate):
    path, _, _ = project_setup
    data = read_project(path)
    mutate(data)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        read_project(path)


@pytest.mark.parametrize(
    "content",
    [b"{", b"\xff", b'{"version":1,"version":1}', b"[" * 2000, b" " * (MAX_PROJECT_BYTES + 1)],
)
def test_invalid_or_oversized_json(tmp_path, content):
    path = tmp_path / "bad.cardprint"
    path.write_bytes(content)
    with pytest.raises(ValueError):
        read_project(path)


def test_project_and_source_guards_with_aliases_and_explicit_save(project_setup, tmp_path):
    path, _, _ = project_setup
    guard = OriginalGuard()
    loaded = load_project(path, original_guard=guard)
    with pytest.raises(OriginalOverwriteError):
        atomic_write_file(
            path, lambda p: p.write_text("overwrite"), overwrite=True, original_guard=guard
        )
    alias = tmp_path / "alias.cardprint"
    alias.symlink_to(loaded.sources[0].path)
    for target in (loaded.sources[0].path, alias):
        with pytest.raises(OriginalOverwriteError):
            save_project(loaded.snapshot, target, overwrite=True, original_guard=guard)
    save_project(
        loaded.snapshot,
        path,
        sources=loaded.sources,
        identity=loaded.identity,
        overwrite=True,
        original_guard=guard,
    )
    assert read_project(path)["version"] == 2


def test_failed_save_does_not_replace_target_or_leave_staging(project_setup, monkeypatch):
    path, snapshot, identity = project_setup
    old = path.read_bytes()
    from cardprint import project

    monkeypatch.setattr(
        project, "read_project", lambda _: (_ for _ in ()).throw(ValueError("invalid"))
    )
    with pytest.raises(ValueError, match="invalid"):
        save_project(snapshot, path, identity=identity, overwrite=True)
    assert path.read_bytes() == old
    assert not list(path.parent.glob(".cardprint-*.tmp"))


def test_changed_source_blocks_save_without_replacing_project(project_setup):
    path, snapshot, identity = project_setup
    old = path.read_bytes()
    Image.new("RGB", (100, 60), "red").save(path.parent / "исходник.png")
    with pytest.raises(ValueError, match="изменился"):
        save_project(snapshot, path, identity=identity, overwrite=True)
    assert path.read_bytes() == old


def test_pdf_pages_and_encrypted_source_reauthentication(tmp_path):
    pdf = tmp_path / "source.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=100, height=100).insert_text((10, 20), "Artificial page 1")
        doc.new_page(width=100, height=100).insert_text((10, 20), "Artificial page 2")
        doc.save(pdf)
    sources = discover(pdf)
    array = load_source(sources[1])
    card = CardSnapshot(
        sources[1], array, full_quad(array.shape[1], array.shape[0]), 0, 0, CardSize()
    )
    path = tmp_path / "pdf.cardprint"
    identity = save_project(WorkspaceSnapshot((("front", card),)), path, sources=sources)
    loaded = load_project(path)
    assert len(loaded.sources) == 2
    assert loaded.snapshot.cards[0][1].source.page == 1
    encrypted = tmp_path / "encrypted.pdf"
    with pymupdf.open(pdf) as doc:
        doc.save(
            encrypted,
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw="test-password",
            owner_pw="owner-password",
        )
    sid = identity.data["sources"][0]["id"]
    with pytest.raises(ProjectSourceIssue) as caught:
        load_project(path, relinks={sid: encrypted})
    accepted = {sid: caught.value.fingerprint}
    with pytest.raises(ProjectSourceIssue) as caught:
        load_project(path, relinks={sid: encrypted}, accepted_changes=accepted)
    assert caught.value.reason == "password"
    with pytest.raises(ProjectSourceIssue) as caught:
        load_project(
            path, relinks={sid: encrypted}, accepted_changes=accepted, passwords={sid: "wrong"}
        )
    assert caught.value.reason == "invalid_password"
    loaded = load_project(
        path, relinks={sid: encrypted}, accepted_changes=accepted, passwords={sid: "test-password"}
    )
    saved = save_project(
        loaded.snapshot,
        tmp_path / "encrypted.cardprint",
        sources=loaded.sources,
        identity=loaded.identity,
    )
    assert "test-password" not in saved.path.read_text()
    with pytest.raises(ProjectSourceIssue) as caught:
        load_project(saved.path)
    assert caught.value.reason == "password"


def test_conflicting_source_versions_cannot_save_stale_pixels(project_setup):
    path, snapshot, _ = project_setup
    source_path = snapshot.cards[0][1].source.path
    Image.new("RGB", (100, 60), "red").save(source_path)
    fresh = discover(source_path)[0]
    with pytest.raises(ValueError, match="разные версии"):
        save_project(snapshot, path, sources=(fresh,), overwrite=True)


def test_project_rejects_unrepresentable_control_precision_and_huge_rectification(project_setup):
    path, _, _ = project_setup
    original_data = read_project(path)
    for changes in ({"radius": 1.234}, {"points": [[0, 0], [9000, 0], [9000, 9000], [0, 9000]]}):
        data = json.loads(json.dumps(original_data))
        data["slots"][0].update(changes)
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError):
            read_project(path)


def test_save_as_replaces_project_symlink_with_paths_relative_to_output_directory(
    project_setup, tmp_path
):
    path, snapshot, identity = project_setup
    directory = tmp_path / "copies"
    directory.mkdir()
    target = directory / "alias.cardprint"
    target.symlink_to(path)
    old = path.read_bytes()
    saved = save_project(snapshot, target, identity=identity, overwrite=True)
    assert not target.is_symlink()
    assert path.read_bytes() == old
    assert saved.data["sources"][0]["path"] == "../исходник.png"
    loaded = load_project(target)
    np.testing.assert_array_equal(
        loaded.snapshot.cards[0][1].original, snapshot.cards[0][1].original
    )


def test_v1_migration_preserves_legacy_geometry_and_ids(project_setup):
    from cardprint.geometry import arrange

    path, snapshot, identity = project_setup
    legacy = json.loads(path.read_text())
    legacy["version"] = 1
    legacy["sheet_id"] = legacy.pop("sheet_ids")[0]
    legacy.pop("presets")
    legacy["layout"].pop("multi_page")
    legacy["layout"].pop("columns")
    for annotation in legacy["annotations"]:
        annotation.pop("sheet_id")
    path.write_text(json.dumps(legacy), encoding="utf-8")
    loaded = load_project(path)
    assert loaded.snapshot.sheet_ids == ("a4-1",)
    assert loaded.snapshot.annotations == snapshot.annotations
    assert loaded.snapshot.layout == snapshot.layout
    sizes = {side: card.size.resolve((60, 100)) for side, card in snapshot.cards}
    assert arrange(sizes, loaded.snapshot.layout) == arrange(sizes, snapshot.layout)
    assert loaded.identity.data["pages"] == identity.data["pages"]
    saved = save_project(loaded.snapshot, path, identity=loaded.identity, overwrite=True)
    assert saved.data["version"] == 2
    assert saved.data["sources"] == identity.data["sources"]


def test_v2_multiple_slots_pages_annotations_presets_and_shared_originals(project_setup):
    from cardprint.geometry import SizePreset

    path, snapshot, identity = project_setup
    card = snapshot.cards[0][1]
    slots = tuple((f"slot-{index}", card) for index in range(10))
    annotation = replace(snapshot.annotations[0], sheet_id="a4-second")
    preset = SizePreset("my-size", "Моё фото", 45, 75, "portrait")
    state = WorkspaceSnapshot(
        slots,
        Layout("grid", gap_mm=5, multi_page=True, columns=3),
        (annotation,),
        ("a4-1", "a4-second"),
        (preset,),
    )
    save_project(state, path, identity=identity, overwrite=True)
    loaded = load_project(path)
    assert [side for side, _ in loaded.snapshot.cards] == [side for side, _ in slots]
    assert len({id(card.original) for _, card in loaded.snapshot.cards}) == 1
    assert loaded.snapshot.sheet_ids == state.sheet_ids
    assert loaded.snapshot.annotations == state.annotations
    assert loaded.snapshot.presets == state.presets
    assert loaded.snapshot.layout == state.layout
    data = read_project(path)
    data["annotations"][0]["sheet_id"] = "missing"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        read_project(path)


def test_v2_rejects_insufficient_pages_and_original_memory_budget(project_setup, monkeypatch):
    import cardprint.project as module

    path, snapshot, _ = project_setup
    data = read_project(path)
    data["layout"].update(template="list", multi_page=True)
    data["slots"] = [dict(data["slots"][0], id=f"slot-{i}") for i in range(10)]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="недостаточно листов"):
        read_project(path)
    save_project(snapshot, path, overwrite=True)
    monkeypatch.setattr(module, "MAX_ORIGINAL_BYTES", 1)
    with pytest.raises(ValueError, match="лимит памяти"):
        load_project(path)
