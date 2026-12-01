# CardPrint Architecture

This document describes version `0.1.0` as of 2026-12-01.
Entry points: [README](../README.md), [agent instructions](../AGENTS.md),
[project status](PROJECT_STATUS.md).

## Purpose and stack

Arrange card copies from photos or PDF pages on white A4 sheets with explicit
physical dimensions; the original front/back single-sheet layout remains the default. This is a desktop application with no
server or database. Current session edits live in memory; Mode 1 parameters can be saved as `.cardprint` projects.

Python 3.12+, PySide6, PyMuPDF, OpenCV (`opencv-python-headless`), NumPy, Pillow,
ReportLab. `uv` manages the environment and dependencies. The `cardprint` console
entry point calls `cardprint.app:main`. The project uses a `src/` layout and Hatchling.

## Code map

| File | Responsibility |
| --- | --- |
| [app.py](../src/cardprint/app.py) | QApplication, `multiprocessing.freeze_support()`, Russian locale, Fusion style, persisted Light/Dark theme startup, Wayland selection when its socket is available, and MainWindow startup. |
| [pdf_worker.py](../src/cardprint/pdf_worker.py) | Single spawned PyMuPDF child process, serializable IPC requests/results (discovery, page rendering, password-aware Mode 2 PDF inspection/thumbnail/page render including permission/`AcroForm` widgets/`AcroForm/CO`/TOC/attachments, overlay & native widget export with `set_rotation(0)` coordinate wrapper, single-doc `select()` and multi-source `insert_pdf()`/`select()` `page_plan` assembly, and explicit `retain`/`decrypt`/`new_password` encryption export policies), request coalescing, crash recovery, and byte-bounded `ByteLRUCache` (32 MiB thumbnails / 128 MiB display pages; passworded requests bypass disk/RAM IPC caches). No Qt dependency or top-level PyMuPDF import. |
| [pdf_editor.py](../src/cardprint/pdf_editor.py) | Pure-Python PDF Editor session model (`PdfDocumentSession`, `PdfPageState`, `PdfFormFieldState`, `PdfEncryptionStatus`, `PdfTextOverlay`, `PdfWhiteoutOverlay`, `PdfStampOverlay`, `PdfInkOverlay`, `PdfImageOverlay`), per-source in-memory credentials (excluded from `repr()` and Undo history), owner-password unlock, non-destructive reorder/rotate/delete/merge page operations with structural-loss warnings, deterministic overlay stacking (`ordered_page_overlays`), multi-widget parent-group synchronization, `PdfPageCoordinateAdapter` (unrotated CropBox points ↔ display/pixmap/viewport/MediaBox), lazy render freshness, and `export_edited_pdf` via `pdf_worker` + `atomic_write_file` (retaining `OriginalGuard` on deleted sources). No Qt or PyMuPDF dependency. |
| [imaging.py](../src/cardprint/imaging.py) | Source, import, EXIF, batched PDF discovery via `pdf_worker`, pixel loading, multi-strategy `detect_quad` (downscaled gray/CLAHE/chromatic Lab Canny, border-Lab Otsu distance, adaptive Gaussian thresholding, Lab gradient contours, boundary step/sharpness/crispness scoring, outer-card nesting resolution, and `None` abstention on temporary copies only), rotation, perspective correction, and white rounded corners. No Qt or top-level PyMuPDF dependency. |
| [geometry.py](../src/cardprint/geometry.py) | ViewTransform, Quad, corner validation, CardSize, Layout, Placement, arrange, position_group, safe millimetre crop-mark segments, and `TextAnnotation`/`TextLayout` models. Independent of the UI. |
| [fonts.py](../src/cardprint/fonts.py) | Packaged Cyrillic TrueType resolver (`assets/fonts/`), cmap glyph validation, thread-safe ReportLab TTF registration, Pillow font loader, and shared `TextLayout` engine. No Qt or PyMuPDF dependency. |
| [project.py](../src/cardprint/project.py) | Bounded Mode 1 JSON v2 validation and explicit v1 migration, stable source/page/slot/sheet identities, relative paths, presets and page-local annotations, parameter-only save, source fingerprint/relink/authentication checks and temporary session construction. No Qt or PyMuPDF dependency. |
| [model.py](../src/cardprint/model.py) | Pure-Python domain models (`Card`, `SIDE_NAMES`), memory-bounded parametric `UndoStack` (`CardSnapshot`, `WorkspaceSnapshot`), and `WorkspaceCheckpoints` (`ExportRecord`). No Qt dependency. |
| [export.py](../src/cardprint/export.py) | Sheet, ExportSnapshot, OriginalGuard, SourceFingerprint, atomic_write_file, render_sheet, PDF/PNG output (cards, crop marks, vector/raster `TextAnnotation`), and staged PDF/PNG validation. No Qt dependency. |
| [ui/theme.py](../src/cardprint/ui/theme.py) | `ThemePalette` (`light` / `dark`), `QPalette` + QSS stylesheet generation (`variant` button hierarchy, semantic `status` labels, card-style panels), and `QSettings` persistence. |
| [ui/icons.py](../src/cardprint/ui/icons.py) | Bundled inline monochrome SVG icons rendered and palette-tinted via `QSvgRenderer` at `1×` / `2×` DPI with bounded LRU caching. |
| [ui/editor.py](../src/cardprint/ui/editor.py) | QGraphicsView-based ImageView, draggable Handle objects, four-point input, draft selection/nudge transactions, outside mask, live validation, numbered handles, bounded original-pixel loupe, canvas shortcuts, theme-aware colors, zoom, and pan; `SheetView` adds an A4 mm scene, rulers/margin guides, and transactional group positioning. |
| [ui/window.py](../src/cardprint/ui/window.py) | Dual-mode `MainWindow` shell (`QStackedWidget` + segmented mode switcher, `PdfWorkspaceBase`, `PdfEditorWidget` mounted by default in Mode 2, `PdfPlaceholderWorkspace` retained as fallback), `InspectorDialog`, `SourceListWidget`, `SideSlotCard` slots with `Лиц.` / `Обр.` badges, active-workspace routing, shared save/original/dirty guards, theme toggle, and task coordination. |
| [ui/pdf_view.py](../src/cardprint/ui/pdf_view.py) | Mode 2 PDF Editor workspace: `PdfEditorWidget`, `PdfPageCanvas` (unrotated PDF points scene with separate zoom/rotation transform, move/resize handles, whiteout rubberband, raw ink capture, and interactive `AcroForm` field selection/click-to-toggle), `PdfFormFieldItem`, `PdfOverlayItem` / `_SelectionDecorItem`, `SignaturePadDialog`, `PdfPasswordDialog` & `PdfEncryptionPolicyDialog` (clearing password widgets on close), drag-and-drop & Up/Down page reorder, rotate/delete/merge page controls, conditional view-only mode with «Ввести пароль владельца…», byte-bounded `PdfUndoStack`, cached thumbnail rail by `(source_id, original_page_index)`, contextual + `AcroForm` inspector, Russian disclosures/read-only notices/capability/structural-loss warnings, and `open_seq`/`render_seq`/`save_seq` freshness tokens. |
| [ui/tasks.py](../src/cardprint/ui/tasks.py) | `QRunnable` `Task` for pure image work and `PdfTaskBridge` (`error` + `error_exception` signals) for delivering `PdfWorkerClient` results onto the GUI thread. |
| [ui/printing.py](../src/cardprint/ui/printing.py) | Immutable print capture, native print dialog, temporary 300 DPI pages, physical-size/printable-area preflight, and task-owned QPrinter/QPainter spooling. PDF preparation uses the existing export/process boundary. |
| [tests/](../tests/) | Geometry, model, worker, processing, export, and Qt integration tests using artificial data. |
| [scripts/](../scripts/) | Example generation, artificial contour detection benchmark (`benchmark_detection.py`), and a GUI smoke test that saves screenshots and exports. |

`Card` and the geometry/layout models are separated from the UI. PDF Editor project persistence is not implemented; `.cardprint` currently covers Mode 1 only.

## Data flow

1. `discover(path)` returns `Source(path, page, thumbnail)` objects; `discover_pdf_batches(path)`
   yields 8-page PDF thumbnail batches via `PdfWorkerClient` (without creating a `QApplication`).
   In the GUI, PDFs are inspected first and loaded in batches so thumbnails appear incrementally.
2. Assigning `front` or `back` calls `load_source(source)` (or `RenderPageRequest` via `PdfWorkerClient`
   followed by pure-image `detect_quad` on `QThreadPool`). Photo loading applies EXIF orientation;
   PDF pages are rendered to RGB at 300 DPI inside the spawned PyMuPDF child process and returned
   as `bytes`, yielding a NumPy `uint8` array with `writeable=False`.
3. A `Card` holds immutable `original` pixels, a rotation count `turns`, four
   `points`, physical `size`, and corner `radius`. `detect_quad` proposes an initial
   contour; if detection fails, the entire image is selected.
4. `rectify(original, turns, points)` produces `cropped`, the perspective-corrected
   image before corner rounding. `round_corners` produces `rendered`, with white
   outside the rounded contour. `display` is a separate reduced source image for the editor.
5. `CardSize.resolve(cropped.size)` determines dimensions in millimeters. `arrange`
   creates `Placement` objects and validates A4 bounds and margins. The placements
   and `rendered` images form a `Sheet`.
6. `render_sheet` creates the screen preview at 120 DPI and PNG output at 300 DPI.
   `Sheet.crop_marks` enables the shared safe segment set in both raster rendering
   and vector PDF output; `Sheet.annotations` renders `TextAnnotation` items in tuple
   order above cards using `TextLayout` and packaged DejaVu fonts (`src/cardprint/assets/fonts/`).
   `ExportSnapshot` freezes both flags/annotations with the placements.
   `SheetView` extracts reduced card pixmaps from the 120 DPI preview and positions
   them in an A4 millimetre scene, drawing crop marks from those same segments.
   `_write_pdf` uses the same images and placements, retaining the processed card's
   pixel resolution without JPEG recompression; `export_sheet` validates staged PDFs
   in `pdf_worker` (`ValidatePdfRequest`) before publishing.

Public API compatibility: `discover(path, *, worker=None)`, `load_source(source, *, worker=None)`,
and `export_sheet(..., *, pdf_worker=None)` preserve their existing positional signatures while
allowing callers to inject an explicit `PdfWorkerClient` or fall back to the lazy process-wide
worker (`get_default_pdf_worker()`).

Never export a PDF from the reduced `display` image or the rasterized sheet preview.
`Source` references a file; before side assignment, it is not a complete snapshot
of the source document. Once assigned, processing uses the loaded `Card.original`.

## Coordinates and dimensions

| Space | Units and conventions |
| --- | --- |
| Original array | `original[y, x, channel]`, top-left origin. The array is never rotated in place. |
| Selection | Source pixels **after the logical rotation** `turns`. Order: TL → TR → BR → BL, clockwise in screen coordinates. |
| Qt card editor scene | One scene unit equals one rotated source pixel, even when the displayed QPixmap is reduced. |
| Qt A4 preview scene | One scene unit equals one millimetre; top-left paper origin, independent zoom/pan and non-exported viewport rulers. |
| Qt viewport | Zoom and pan belong to the view. ViewTransform supplies forward and inverse mappings. |
| Sheet | Millimeters, top-left origin; A4 = 210 × 297 mm. |
| PDF | Points: `mm * 72 / 25.4`, bottom-left origin. Convert Y using `(297 - y_mm - height_mm) * MM_TO_PT`. |
| PNG / preview | Pixels: `mm * dpi / 25.4`; rounding occurs during rasterization. |

Valid image coordinates run from `0 … width-1` and `0 … height-1`.
`quad_size` takes the maximum lengths of opposite edges, rounds, and adds one
pixel: selecting the entire image preserves its dimensions and pixels.
`validate_quad` rejects non-convex, crossing, excessively small, out-of-image,
and reverse-ordered selections. Rejecting reverse order prevents accidental
mirroring of document content.

`rotate_quad` rotates coordinates 90° clockwise and reorders the corners.
`turns` is stored modulo 4. Corner rounding is specified in millimeters; X/Y pixel
radii are calculated separately using the final physical dimensions of the card.

Size modes: `id1` = 85.60 × 53.98 mm; `aspect` = specified width with the aspect
ratio of the perspective-corrected result; `custom` = independent width and height.
Layout templates: `vertical` / `horizontal`. Defaults: 15 mm gap, 10 mm margins,
centered group. Offsets move the entire group, not each side independently.

## Corner editor overlays and input

`ImageView.set_image(..., original=card.original, turns=card.display_turns)` borrows
an immutable original array for the loupe. `np.rot90` creates a strided view rather
than a full rotated copy. Each `original_region(x, y)` request copies at most a
41 × 41 RGB region, padding outside image bounds; this bounded work stays on the
GUI thread. No PDF read, full-resolution warp, or reduced-display sampling occurs
while moving a handle. `set_image` releases the prior array reference.

The `Loupe` viewport child paints at 4 logical pixels per source pixel, with Qt
handling device scaling. Its crosshair uses the fractional handle coordinate and
the sampled region origin (integer source coordinates denote pixel centres).
It chooses another viewport corner when approached, ignores mouse input, and
hides on commit, cancellation, or image replacement. The even-odd scene mask,
numbered constant-screen-size handles, and invalid polygon overlay are presentation
only; none enters `Card`, `Sheet`, history snapshots, or export. Live validation
uses the same `validate_quad` as rendering and emits only status feedback.

Canvas key events own `R`, `0`, and focused-handle arrows (1 source pixel, or 10
with Shift); these do not intercept text/spinbox input. A held arrow uses the same
draft/export guard as a mouse drag and commits once on non-repeat key release or
focus loss. Escape restores its committed origin. Window-level `Ctrl+O` / `Ctrl+S`
activate the existing import/export buttons, including their disabled-state guards.

## A4 preview and crop marks

`Layout.crop_marks` defaults to false. `geometry.crop_marks(placements)` returns
immutable `CropMark` segments in mm plus an omitted count and Russian warning.
Each candidate is 3 mm long, separated from a card corner by 1 mm, with a 0.15 mm
stroke. Its stroke bounding box must stay inside A4 and outside every card;
unsafe candidates are omitted whole, never clipped or accommodated by changing
card geometry. `render_sheet` paints marks before cards with pixel-grid rounding
(120 DPI preview / 300 DPI PNG); `_write_pdf` writes vector lines with the same
coordinates and width. Quantization and antialiasing can differ between renderers.

`SheetView` holds reduced card pixmaps and mm placements on pure-white paper.
Rulers use the viewport transform and adaptive tick labels; margin/snap guides
are painted in the foreground. Those guides never enter `Sheet` or exports, and
toggling their visibility does not change history or dirty checkpoints. A layout
refresh preserves manually chosen zoom/pan. `SheetView` also displays A4
`TextAnnotation` overlays rendered via `render_text_annotation_rgba`, supports
click-to-place insertion, drag-to-move in mm, double-click focus, `Delete`
removal, and draws selection highlights and red dashed invalid-bounds outlines
in the foreground. Both card and annotation validation block export whenever any
item has unsupported glyphs or extends outside A4 bounds.

A mouse press on a card starts a group-position transaction. Only pixmap positions
and the small crop-mark set change during motion. `position_group` clamps to the
same margin contract as `arrange`, quantizes within valid bounds to the controls'
0.01 mm precision, and snaps offsets within 0.8 mm to zero. Export is suspended;
controls show the draft offsets, while `current_layout` returns the committed
layout until release. One release records one history step and schedules one
background preview; card processing is not repeated. Escape, focus loss, source
or layout invalidation cancel the gesture. `layout_generation` rejects any preview
started before the drag, and a modal export keeps its captured crop-mark flag.

## Background tasks and result freshness

`MainWindow.submit` sends image, file and print `Task` items to a `QThreadPool` with at most two
worker threads. All PyMuPDF calls (inspection, batched thumbnails, 300 DPI page rendering,
and staged PDF validation) are routed via `submit_pdf` / `PdfTaskBridge` to one `spawn`
child process owned by `PdfWorkerClient`, never across concurrent Qt threads. `tasks`
retains active `Task` and `PdfTaskBridge` entries until `finished`. Closing the window
cancels queued non-export PDF work, waits for active tasks to drain, and shuts down
owned `PdfWorkerClient` processes. `QImage` may be prepared in a worker thread; `QPixmap`
and widgets belong to the GUI thread.

Several independent counters, caches, and state fields protect result freshness and memory:

- `ByteLRUCache` bounds PDF thumbnail storage (`32 MiB`) and rendered 300 DPI page cache
  (`128 MiB`), evicting least-recently-used entries automatically.
- `coalesce_key` (`("load_side", side)`) cancels obsolete queued PDF side renders when
  a newer page is chosen or the side is removed; `PdfWorkerCrashError` releases busy
  state cleanly with a Russian explanation and respawns on the next request.

- `Card.revision` / `ready_revision`: accept a result only for the same card and
  current edit. Changing corners or rotation invalidates `cropped`; changes to
  physical size or corner radius may reuse it.
- `display_turns`: prevent corner dragging over an image with the previous rotation
  until the updated display copy is ready.
- `load_generation[side]` and `pending_loads`: prevent a late load from replacing
  a newer assignment or restoring a removed side.
- `layout_generation`: prevent an outdated sheet preview from restoring old sizes.
  Layout changes are debounced using a 160 ms timer.
- `ImageView.is_drafting` / `MainWindow.draft_message`: treat four-point entry and
  handle dragging as draft transactions (`draftChanged` / `draftCancelled`). Starting
  a draft clears `Sheet` and suspends PDF/PNG export until valid completion commits
  once or `Esc` restores the prior committed selection.
- `inspector_request_id`, `is_inspector_fresh`, and `InspectorDialog.mark_stale`:
  reject stale inspector successes and errors across card edits, side replacement or
  removal, and window closing (`_closing` / `_closed`); open inspector dialogs
  immediately mark themselves stale when their card revision or assignment changes.
- `UndoStack` / `_restore_snapshot`: retains up to 50 `WorkspaceSnapshot` entries
  (including `annotations: tuple[TextAnnotation, ...]`) and at most `256 MiB` of
  history-only `original` pixel buffers (counted once per shared array, excluding
  derived `cropped`/`rendered`/`display` images), enforcing the byte budget on
  `push()`, `undo()`, and `redo()`. Restoring a state allocates fresh monotonic
  `_card_revision_seq`, `load_generation`, and `inspector_request_id` tokens and
  preserves `original_guard` entries. Window-level `eventFilter` preserves native
  typing shortcuts inside `QPlainTextEdit`/`QLineEdit`/spinboxes while coalesced
  text edits flush into history prior to export or canvas Undo/Redo.
- `_reload_generation` and `_save_generation`: ensure superseded source reloads do
  not overwrite newer side assignments or in-flight side loads, and obsolete
  pre-dialog export validations cannot open stale save dialogs.
- `_side_selection_seq`: prevents a late background side load from switching `active_side`
  after the user has explicitly selected another `SideSlotCard`.
- `_autodetect_generation`: rejects superseded background `detect_quad` completions
  or errors whenever a newer detection runs or manual four-point / handle editing starts.

`invalidate_sheet` clears the ready `Sheet` and disables export. Export becomes
available only after current processing and successful `arrange` validation.
Selection errors persist in `Card.error`; changing the gap does not clear them.
Already-running work is not forcibly interrupted; obsolete results are ignored.

### PDF Editor replacement and display-cache guards

`PdfEditorWidget.open_pdf` captures the outgoing session object/revision and pending
text overrides after the initial discard decision. Inspection completion checks
that capture and active canvas gestures before swapping. Edits made while another
PDF loads cancel the replacement with a status message; the active document, Undo
history and saved checkpoint remain. The user can explicitly retry opening after
finishing the edit. Existing request generations still reject superseded completions.

Mode 2's GUI page rasters use `ByteLRUCache` independently of the PDF worker cache.
The default budget is **64 MiB**, configurable with `page_cache_bytes` on
`PdfEditorWidget`; keys are `(page_id, effective_rotation)`. Each RGB PIL image is
charged conservatively at `width * height * 4` bytes. Cache hits refresh recency;
evicted images are requested again through the worker; an over-budget single page
is shown on the canvas without cache retention. Replacement/shutdown clear the
cache. The current QPixmap, thumbnail rail and non-pixel object overhead are separate
from this accounting; it is not an overall process memory limit.

## Save responsibilities

`OriginalGuard` maintains an append-only registry of imported, assigned, and opened
sources (resolved paths, raw paths, case-normalized paths, and `(st_dev, st_ino)` file
identities where available) plus `SourceFingerprint` metadata (size and SHA-256).
`MainWindow` uses its instance `original_guard` while headless callers (`discover`,
`load_source`, `export_sheet`) share `get_default_original_guard()` unless an explicit
guard is supplied. Removing a thumbnail or clearing a side never removes protection.

`atomic_write_file(target, writer_fn, *, overwrite=False, validator_fn=None, original_guard=None)`
serializes writes per destination, checks `original_guard` both before staging and
immediately before publication, stages a temporary file beside `target`, runs
`validator_fn` (for A4 PDFs via `pdf_worker` and 300 DPI PNGs via Pillow) before
commit, and removes the staging file in a `finally` block. Confirmed replacement of a
non-original target uses `os.replace`; publishing a new file uses atomic `os.link`.
Filesystems without hard links fall back to exclusive `xb` creation and copying,
which prevents overwriting existing files but does not make the complete file appear
atomically during copying. An unexpected OS process crash can still leave a
`.cardprint-*.tmp` staging file behind.

`Source` carries a `SourceFingerprint` recorded at discovery (with SHA-256 hashing and
`OriginalGuard.validate_source` checks during PDF import, source reload, side
assignment, and export executed on background tasks rather than the GUI thread).
Reopening a source in `load_source`, PDF assignment, or `export_sheet` revalidates
the file on disk and blocks processing/export with `SourceChangedError` if it changed
or moved until the user reloads it explicitly («Перезагрузить выбранный файл»).
`MainWindow.save` freezes an immutable `ExportSnapshot`, `Sheet`, and `WorkspaceSnapshot`
before pre-dialog background source validation and modal file/overwrite dialogs so
concurrent sheet invalidations cannot raise `AttributeError` or mismatch the captured
revisions, delegating target selection, shared `OriginalGuard` enforcement, and replace
confirmation to `MainWindow.select_and_guard_save_target` / `register_original` (which
Mode 2 workspaces also share) and recording `last_exported_revisions` and
`WorkspaceCheckpoints.mark_exported` only upon successful completion. Failed or cancelled
exports leave dirty state intact, edits made while an export runs leave the workspace
dirty with the open button relabelled as an earlier export, and `MainWindow.closeEvent`
checks `has_unsaved_changes` across both workspaces before discarding unexported edits
(offering cancel, discard, or saving PDF when exportable; saving one workspace never
auto-closes via `finish_workspace_export_close` while the other remains dirty). Zoom,
pan, mode switches, and focus do not affect checkpoints, and undoing back to a matching
checkpoint clears the dirty indicator.

For PDF Editor export, the worker completes staged PDF validation before returning;
`export_edited_pdf` then revalidates every source against the immutable export
snapshot via the shared safe-save validator, before publication. This includes
merged sources. A changed/missing source leaves the destination and dirty checkpoint
unchanged and staging is cleaned up through the existing helper.

`load_png_signature_bytes(path, *, original_guard=None)` registers successfully
validated PNG originals with the supplied/default guard. The GUI also records them
in the host's append-only `original_paths`; deleting the overlay or changing modes
never authorizes overwriting the PNG or its file aliases.

## Mode 1 project persistence (T-16, extended by T-15)

`project.py` stores UTF-8 JSON (`format: "cardprint"`, `version: 2`) with stable
source/page IDs, ordered `sheet_ids`, arbitrary slot IDs (retaining `front`/`back`), source paths and
SHA-256/size fingerprints, card parameters, `Layout`, `SizePreset` and page-local `TextAnnotation` records.
Source IDs and page IDs survive relink and Save As; new sources/pages receive UUIDs.
`migrate_v1` validates legacy keys before adding `sheet_ids: ["a4-1"]`, empty
presets, `multi_page: false`, `columns: 2`, and annotation `sheet_id: "a4-1"`.
It preserves legacy source/page IDs, physical sizes and placement coordinates;
subsequent saves use v2. Unknown newer versions remain rejected.
Paths are relative to the project directory, with absolute fallback for different
Windows drives. Source pixels, thumbnails, processed images, credentials and Undo
history never enter JSON. Paths and annotation text may contain personal data.

Validation rejects unknown fields/versions, duplicate keys/IDs, invalid references,
nonfinite or incorrectly typed numbers, invalid quads, unsupported modes, physical
layout/text overflow, and parameters outside existing control ranges. Physical
size/radius/layout controls use 0.01 mm precision. Limits: 2 MiB JSON, 128 source
files, 512 referenced pages, 256 annotations, 8192 characters per annotation, and
4096 characters per path; existing 80 MP source/result limits also apply. V2 allows
128 slots, 64 sheet IDs and 64 user-labelled size presets. Assigned unique original
buffers are limited to 512 MiB on load and assignment; repeated slots share their
original and identical concurrent rendering jobs share derived PIL images. Schema
validation requires enough sheet IDs for the calculated flow and checks annotation
references, preset dimensions/orientation and printable geometry.

`load_project` reads and validates into a temporary `LoadedProject`, checks every
fingerprint, loads only referenced thumbnails and assigned full-resolution pages,
checks corners against actual rotated dimensions, and revalidates sources before
returning. `ProjectSourceIssue` carries a source ID and an explicit missing/changed/
password/invalid-password reason. The GUI offers relink, explicit reload of the
exact observed fingerprint, or password retry/cancel, then retries construction.
Changed/relinked projects stay dirty until explicitly saved. Read/render work runs
on the Qt task pool and the existing spawned PDF worker; only the accepted result
creates Qt thumbnails or replaces cards. The open action requires prior tasks to
finish, temporarily disables editing while loading, and rejects stale completions.
Failed/cancelled load preserves current cards, history, checkpoints and source list.

Encrypted PDF references can be reauthenticated during project restoration using
existing password-aware thumbnail and editor-page worker requests at 300 DPI.
Passwords live in a per-path GUI session dictionary outside snapshots/JSON, support
subsequent side assignment, and are cleared on replacement/close. Ordinary Mode 1
PDF import/reload still requires an unencrypted copy. A4 output is a raster copy
of the selected card and has no encryption policy; Mode 2 retains its own policy.

`save_project` captures parameters and sources, validates fingerprints again before
publication, and uses `atomic_write_file` with staged JSON validation. `OriginalGuard`
has a separate append-only project registry, checked by ordinary exports. Its live
`project_write_guard()` permits explicit project saves while still checking every
protected document and alias, including documents added during a save. Project paths
are never mixed into the source-only `original_paths` registry. Loading registers
all referenced source paths, including original and replacement relink paths.

The «Проект карточек» menu provides Open (`Ctrl+Shift+O`), Save (`Ctrl+Shift+S`), and
Save As, disabled in Mode 2. Captured project/source checkpoints are acknowledged
only after successful writes; subsequent edits/imports remain dirty. Once a project
is active, PDF/PNG export cannot acknowledge unsaved project changes. Close and
replacement offer project saving, cancellation, or explicit discard. PDF Editor
state and its independent dirty state remain outside `.cardprint`.

## Multi-card and multi-sheet layout (T-15)

`Layout` adds `multi_page` (default false) and `columns` (default 2), plus `grid`
and `list` templates. `arrange` accepts ordered arbitrary slot IDs, preserving the
legacy front-before-back ordering and exact single-sheet geometry. Grid cells use
the largest card dimensions on that sheet, with original-size cards centred in
cells. `arrange_pages` greedily partitions the ordered slots using `arrange` itself:
no independent preview geometry, rescaling, automatic rotation or clipping. Every
page is centred with the shared gap/margins/offsets; oversized individual cards fail.
This is deterministic ordered placement, not an optimal bin-packing algorithm.

`WorkspaceSnapshot` includes ordered `sheet_ids` and `presets`; card dictionary keys
are stable slot IDs. The GUI adds necessary sheet IDs before recording the same
history transaction as the triggering card/layout change. Extra empty sheets remain
until explicitly removed. Deleting a sheet removes its current cards and annotations
in one Undo step; remaining cards reflow over surviving sheet IDs. `TextAnnotation`
includes `sheet_id`; text stays on its sheet independently of card flow. Page
navigation is view state and does not dirty the project. The original front/back
widgets coexist with a general card selector, Add Card and repeat-copy controls.
User presets record explicit labels, width, height and orientation; no unverified
passport/SNILS/licence standards are introduced. They are persisted per project.

`MainWindow.sheets` contains all validated sheets while `sheet` remains the selected
preview sheet for compatibility. Only that sheet is rasterized for preview, with
layout-generation checks rejecting stale page switches. A render-job key combines
original buffer identity, edit parameters and restore epoch; identical concurrent
copy processing shares results, while each callback retains card/revision freshness
checks. Restoring history invalidates the epoch and may reuse matching source displays.

`snapshot_sheets` freezes all pages before save dialogs and copies shared image
buffers only once. `export_sheets` draws each page through the same ReportLab page
writer as legacy `export_sheet`; staged PDF validation checks every page's A4 size
and count in the PDF process. PNG naming is unnumbered for one page and
`stem_001.png`, `stem_002.png`, etc. for a set. `check_destinations` checks the complete
set for original/project protection, duplicate paths/symlinks/hardlinks and existing
files; the GUI confirms all replacements together. Only those specific paths receive
replacement authorization, so newly appearing collisions still fail.

All PNGs are rendered/staged/validated before any destination is published. Publication
then uses the shared per-file `atomic_write_file` policy, rechecking sources and guards.
A `PartialExportError` contains the exact completed paths and failed destination;
already published files are retained, including replacements of old outputs. Failure
never acknowledges the captured export checkpoint. This is per-file atomicity where
supported, not a filesystem-wide transaction; the existing exclusive-copy fallback
and process-crash staging limitations still apply.

## Direct printing (T-17)

The shared «Печать…» action (`Ctrl+P`) captures either all ready A4 sheets through
`snapshot_sheets` or a validated `PdfSessionSnapshot` after flushing text history.
Draft geometry, pending card processing and invalid PDF overlays block printing.
One window print job owns its `QPrinter`; later edits or mode changes do not mutate
the captured revision. No print outcome advances project/export checkpoints.

The GUI creates a native `QPrintDialog` with page ranges/copies and a 100% scale
instruction. File output is disabled and rejected after acceptance, keeping file
writes behind the existing safe-save workflow. `selected_indices` handles ranges
and reverse order; unsupported range modes are rejected. Printer-supported copies
are delegated to the driver; otherwise the paint loop implements collated or
uncollated copies once.

`prepare_print` runs on a task. A4 uses shared `render_sheet` at 300 DPI, including
crop marks and text. PDF uses the existing edited-PDF exporter for the selected
page snapshot (including forms/overlays), then renders through the T-19 process.
Actual CropBox dimensions and effective rotations are converted from points via
the shared `MM_TO_PT` constant. User-authenticated encrypted sources must permit
high-quality printing; the existing edit/export permission restrictions also apply.
Pages are prepared sequentially into a private `TemporaryDirectory`; this avoids
retaining all print rasters in RAM (worker caches remain separately bounded).
The temporary edited PDF and PNGs contain plaintext document content. Cleanup runs
on success, cancellation before spooling and ordinary failures; an OS crash may
leave `cardprint-print-*` in the user's temporary directory. Nothing is uploaded.

On the GUI thread, `preflight_print` checks every selected page before
`QPainter.begin`, including the first sheet's user-selected paper, supported/custom
sizes and the standard-mode `pageRect` (hardware/user margins). Every nonwhite
pixel of the final 300 DPI raster participates in content bounds; no threshold or
retouching is applied. A 0.5 mm paper-size tolerance accommodates device/Qt rounding
to PDF points, but the drawn content retains its exact requested physical dimensions.
Clipping is rejected without a margin tolerance. Subsequent mixed page formats are
configured individually; unsupported formats fail the whole preflight. If a range
or reversed order starts with another size, the user must select that first format
in the print dialog. Custom sizes use exact, rather than fuzzy, standard-size matching.

The prepared layouts then use FullPage coordinates, anchored at the physical paper
origin. The task exclusively owns QPrinter/QPainter and draws QImages into
`width_mm * logicalDpiX / 25.4` by `height_mm * logicalDpiY / 25.4`, never into a fitted
printable rectangle. Sources are revalidated before/after preparation and immediately
before spooling. A close during preparation discards the result; an already accepted
spool task finishes before close. Errors attempt `abort` and explain possible partial
printing. FullPage changes coordinates, not hardware borderless capability.

Qt documents [printer coordinate systems](https://doc.qt.io/qt-6/qprinter.html),
[device minimum margins](https://doc.qt.io/qt-6/qpagelayout.html), and
[QPrinter painting in worker threads](https://doc.qt.io/qt-6/threads-modules.html).
Tests exercise the installed Qt PDF paint device and artificial documents, not a
physical printer. Driver scaling, native platform dialogs and physical ruler
calibration remain unverified; README describes the manual calibration workflow.

## Extension points

| Change | Main locations and checks |
| --- | --- |
| Sheet template, margins, positioning | geometry.py → UI → geometry tests and exported physical dimensions. Do not introduce separate layout calculations in the UI. |
| Selection tool or zoom | ui/editor.py, geometry.py → real Qt event tests and source-pixel correspondence after zoom/pan/resize. |
| New import format | imaging.py and the UI file-dialog filter → read errors, orientation, original preservation. |
| Image processing | imaging.py → content preservation and recomputation from original; then integrate revision/cache handling. |
| New export format | export.py → physical dimensions, resolution, white background, existing-file preservation; protect originals in the calling interface. |
| Session persistence or Undo/Redo | model.py holds memory-bounded snapshots/history; project.py persists Mode 1 parameters and source references. Migrate the versioned project schema explicitly for future slot/sheet extensions. |

Tests by area: `tests/test_geometry.py`, `tests/test_model.py`, `tests/test_fonts.py`,
`tests/test_pdf_worker.py`, `tests/test_pdf_editor.py`, `tests/test_imaging.py`,
`tests/test_export.py`, `tests/test_project.py`, `tests/test_ui.py`. Fixtures in `tests/conftest.py` are artificial.

## Environment details

`app.main` prefers Wayland on Linux when `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`,
and the socket are available. An explicit `QT_QPA_PLATFORM` always takes precedence.
This supports WSLg environments that advertise X11 but lack required Qt X11 libraries.

`tests/conftest.py` sets `offscreen` only when no backend is explicitly configured.
`scripts/gui_smoke.py` creates QApplication directly and does not run the setup in
`app.main`; set its backend in the command when necessary.

The smoke script creates a temporary two-page PDF, assigns both sides, corrects
the contour using known artificial-card coordinates, captures the editor and
preview, and exports PDF/PNG. It verifies the complete workflow; it does not prove
that automatic contour detection is always accurate.
