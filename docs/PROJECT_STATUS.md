# Project Status and Handoff

Updated: **2026-12-01**. Version in `pyproject.toml`: **0.1.0**.
This is persistent context for a new chat; understanding the project does not require
access to the original conversation.

## User objective

Build a working local Python desktop application for preparing neat document copies
for printing. Main workflow: open two photos or PDF pages, assign front and back,
select each card using four corners, inspect the result on white A4, and export
with explicit physical dimensions. The application prepares copies; it is not a
general-purpose PDF content editor.

The repository was initially empty. The implementation was built from scratch,
dependencies were installed, and the application was launched. The user then asked
for Markdown handoff documentation so other agents and new chats could continue
development, and requested that agent-facing information be written in English.
The application UI and user guide remain in Russian.

## Implemented

- `src/cardprint` project, `pyproject.toml`, `uv.lock`, and `uv run cardprint` entry point.
- Russian PySide6 UI: sources on the left, editor in the center, settings on the
  right, and a separate A4 preview tab.
- PDF/JPG/JPEG/PNG, EXIF handling, thumbnails for all PDF pages with full loading
  on selection, and clear errors for damaged files and password-protected PDFs.
- Front/back assignment; four draggable manual corners; zoom/pan; preliminary
  OpenCV contour detection; 90° rotation; perspective correction; corner rounding;
  enlarged result inspection; and reset to the original.
- Two A4 templates, ID-1 size, proportional width or custom dimensions, aspect-ratio
  warnings, margins/gap/offset controls, and rejection of layouts outside the margins.
- Shared preview/export geometry; PDF with physical dimensions and no JPEG
  recompression; PNG at 300 DPI; white background; opening saved files; and a
  reminder to print at 100% / actual size.
- Background tasks with an activity indicator, stale-result rejection, protection
  against overwriting originals, and confirmation before replacing other files.
- Automated tests, artificial example generation, and a GUI smoke scenario.

Refinements fixed races between rotation, settings, and background processing;
kept invalid-selection errors visible during layout changes; made PDF page numbers
visible beneath thumbnails; rejected corner ordering that would mirror the document;
and added export support for filesystems without hard links.

### `T-22` (2026-12-01) — Contour detection improvement and artificial benchmark

- Replaced single-threshold Canny contour proposal in [imaging.py](../src/cardprint/imaging.py)
  `detect_quad` with a multi-strategy detector running strictly on a downscaled
  (`<= 640 px`) temporary copy without mutating read-only `original` arrays or
  retouching card pixels: bilateral gray Canny (standard & low threshold), CLAHE
  `L`-channel Canny, chromatic Lab `a`/`b` Canny, border-median Lab Otsu distance
  segmentation, adaptive Gaussian thresholding (both polarities), and Lab
  morphological gradient contours.
- Added geometric proportion validation (`0.13 <= area_ratio <= 0.96`, convex
  corner angles in `[48°, 132°]`, frame-hugging rejection), multi-band normal
  Lab step/sharpness/crispness boundary verification, outer-card vs internal-box
  / desk-mat nesting resolution, and clean `None` abstention on negative or
  uncertain inputs (with no uncalibrated confidence percentage exposed in the UI).
- Added [benchmark_detection.py](../scripts/benchmark_detection.py) with **30**
  deterministic artificial fixtures across `clean` (4), `low_contrast` (5),
  `shadowed` (5), `textured` (5), `distractor` (5), and `negative` (6)
  categories comparing exact pre-`T-22` `baseline_detect_quad` against
  `cardprint.imaging.detect_quad`.
- Added `self._autodetect_generation` and `_bump_autodetect_generation` in
  [window.py](../src/cardprint/ui/window.py) so in-flight off-GUI-thread
  `autodetect()` tasks honor request generations and reject superseded results
  whenever a newer detection runs or manual four-point / handle editing starts.
- Added artificial imaging regressions in [test_imaging.py](../tests/test_imaging.py)
  and UI generation/draft/abstention tests in [test_ui.py](../tests/test_ui.py),
  and updated [ARCHITECTURE.md](ARCHITECTURE.md) and [README.md](../README.md).
- All **22** roadmap tasks (`T-01`–`T-22`) in [TASKS.md](TASKS.md) are now `DONE`.

Benchmark results (`uv run python scripts/benchmark_detection.py`, 30 artificial fixtures):

| Category (N) | Baseline Acc/Det | Baseline Mean / Max Err | Candidate Acc/Det | Candidate Mean / Max Err | Candidate Mean ms |
| --- | --- | --- | --- | --- | --- |
| `clean` (4) | `4/4` | `11.11 px` / `13.15 px` | `3/4` | `11.37 px` / `16.26 px` | `31.6 ms` |
| `low_contrast` (5) | `0/4` (`20.0%` abstain) | `321.03 px` / `431.92 px` | `4/5` | `9.67 px` / `16.46 px` | `18.9 ms` |
| `shadowed` (5) | `4/5` | `87.45 px` / `401.87 px` | `4/5` | `10.09 px` / `15.02 px` | `27.0 ms` |
| `textured` (5) | `4/5` | `11.06 px` / `16.40 px` | `5/5` | `7.56 px` / `10.43 px` | `30.3 ms` |
| `distractor` (5) | `4/5` | `48.98 px` / `213.66 px` | `5/5` | `9.79 px` / `12.13 px` | `25.0 ms` |
| `negative` (6) | `6/6` (`0.00%` FP) | `—` | `6/6` (`0.00%` FP) | `—` | `17.1 ms` |
| **OVERALL (30)** | **16/24** (`4.2%` abstain) | **`89.83 px` / `431.92 px`** | **21/24** (`0.0%` abstain) | **`9.62 px` / `16.46 px`** | **`24.5 ms`** |

### `T-17` (2026-12-01) — Direct 100%-scale printing

- Added `src/cardprint/ui/printing.py` (`PrintSnapshot`, `PrintPage`, `PreparedPrint`,
  `content_bounds_mm`, `prepare_print`, `page_size`, `set_paper`, `choose_printer`,
  `validate_native_output`, `selected_indices`, `validate_print_bounds`,
  `preflight_print`, `page_device_rect`, `paint_print_job`) to support 100%-scale
  physical printing without fit-to-page scaling.
- Wired the shared Russian **«Печать → Печать…»** menu action (`Ctrl+P`) and
  `print_document` in `src/cardprint/ui/window.py`, plus `PdfEditorWidget.print_snapshot`
  in `src/cardprint/ui/pdf_view.py`. Captures immutable snapshots (`Sheet` pages
  for Mode 1 with deduplicated `OriginalGuard` fingerprints, or `PdfSessionSnapshot`
  for Mode 2) after flushing text history; draft states and invalid overlays block
  printing, cancellation or printing never advances project/export checkpoints, and
  only one print job owns `QPrinter` at a time.
- Added `can_print_high_resolution` inspection and `PDF_PERM_PRINT_HQ` enforcement
  in `src/cardprint/pdf_worker.py` (including enabling `PDF_PERM_PRINT_HQ` on newly
  password-protected exports), rejecting high-res PDF printing when user permissions
  forbid it until owner unlock.
- `prepare_print` stages temporary 300 DPI pages sequentially (via `render_sheet`
  for A4 sheets or `export_edited_pdf` + `PdfWorkerClient.render_editor_page` for
  PDFs), converts CropBox/rotated sizes with `MM_TO_PT`, revalidates source
  fingerprints before/after preparation and before spooling, and cleans temporary
  directories on completion, cancellation, error, or close during preparation.
  `preflight_print` validates selected paper sizes and exact nonwhite raster bounds
  against device printable margins prior to `QPainter.begin` (no silent shrink).
- Added 15 unit/device tests in `tests/test_printing.py` and 5 UI integration
  tests in `tests/test_ui.py`, and updated [README.md](../README.md) and
  [ARCHITECTURE.md](ARCHITECTURE.md).

### PDF Editor review fixes (2026-12-01)

- Opening another PDF captures the current session identity, revision and pending
  text overrides. Immediately before accepting the inspected replacement, the GUI
  rechecks them and checks active canvas gestures. If new edits/drafts arrived
  during loading, replacement is cancelled with a Russian status message; the
  current document, edits, history and saved checkpoint remain intact. Initial
  discard consent (including a forced open) never authorizes later edits to be lost.
- Valid PNG signature imports now register the original with `OriginalGuard` in
  the core loader and with the host's `original_paths` in the GUI. Signature paths
  and aliases stay protected across overlay deletion/Undo and workspace switching.
  The loader accepts an optional guard and otherwise uses the default shared guard.
- Replaced the unbounded Mode 2 `_page_images` dictionary with the shared byte-LRU
  implementation, default **64 MiB**, with conservative four-byte-per-pixel Pillow
  RGB accounting. Cache hits update recency; evicted pages are rendered again and
  oversized pages display without being retained. Rotation remains part of the key.
  Replacement clears the cache; shutdown clears it and the canvas/thumbnail references.
  This bounds retained page rasters, not total process RSS or the thumbnail rail.
- `export_edited_pdf` now supplies an `atomic_write_file` validator that rechecks
  every captured source fingerprint after worker staging/validation and before
  publication. Source modification/removal rejects the output, preserves an existing
  destination, and removes ordinary-error staging files. The check covers merged
  sources as well as a single-source document, independently of the GUI.
- Regression fixtures are artificial and completions are controlled deterministically:
  edits after initial discard consent, text and invalid-text drafts, active ink,
  signature/A4 export protection, 41-page LRU eviction and rerender/rotation,
  oversized uncached display, and merged-source changes after staged PDF creation.
- Verification: full suite **210 passed**; Ruff lint and formatting passed.
  Exact checks and the pre-existing finalization warning are recorded below.

### `T-15` (2026-11-30) — Size presets and multi-card/multi-sheet A4

- Extended Mode 1 with arbitrary stable card slots alongside the original
  front/back controls, a card selector, additional-card assignment and repeated
  copies. Copies share read-only originals; editing one does not modify others.
- Added user-labelled explicit size/orientation presets stored in projects, keeping
  ID-1/aspect/custom modes. No new named passport/SNILS/licence dimensions were
  introduced. Preset creation/application and physical orientation changes are undoable.
- Added shared grid/list pagination with an explicit multi-page switch, column
  count, strict margins and no automatic scaling/rotation. The default two-side
  geometry is preserved. Sheet navigation is view state; explicit add/delete and
  automatic sheet creation participate in the same parametric history. Removing
  a sheet removes its current cards and annotations, with Undo/Redo restoring IDs.
- Annotations are local to stable sheet IDs and remain on those sheets when cards
  reflow. Extra empty sheets remain until explicitly deleted. All sheets export,
  while only the selected sheet is rasterized for the interactive preview.
- Added project schema v2 with an explicit validated v1 migration, ordered sheet
  IDs, arbitrary slots, page-local text and size presets. Old projects preserve
  geometry/source/page IDs and are saved as v2. Limits: 128 cards, 64 sheets,
  64 presets and 512 MiB of unique assigned original pixels, in addition to
  existing per-image and JSON limits. Repeated project slots share original arrays;
  concurrent identical render jobs share derived images with per-card freshness
  checks and a separate epoch when restoring history.
- Added multi-page PDF output through the existing vector/raster page writer and
  PDF-process validation of every A4 page. Multi-PNG exports enumerate every numbered
  destination, guard sources/projects and aliases, confirm replacements together,
  and stage/validate the entire set before per-file publication. Partial failure
  reports the exact written paths and keeps published/replaced files. Later filename
  collisions are not implicitly authorized; failure never advances export checkpoints.
- Added artificial geometry, preset, migration, shared-buffer, page-local annotation,
  PDF physical-size, PNG set staging/collision/partial-failure and GUI Undo/export
  snapshot regressions. Updated the Russian guide and architecture/data-flow notes.
- Remaining scope: greedy ordered pagination is not optimal packing; offsets/layout
  are shared by all pages; there is no per-card free placement or preset library
  outside the saved project. Export still requires at least one assigned card.
  No native display, Windows/macOS, printer or peak-RSS verification was performed.
- Verification: full suite **199 passed**; Ruff lint and formatting passed.
  Exact checks and the pre-existing finalization warning are recorded below.
- Next task in backlog order: `T-17`; it has not been started.

### `T-16` (2026-11-30) — Versioned `.cardprint` projects

- Added `project.py`: strict, bounded v1 JSON with stable source/page IDs, fixed
  `front`/`back` and `a4-1` identities, SHA-256/size fingerprints, relative source
  paths, rotation/corners/radius/size, layout, and text annotations. Saves contain
  no image buffers, credentials, Undo history, or PDF Editor session state.
- Loading constructs a temporary session and revalidates sources before the GUI
  swap. Invalid/newer/oversized projects, unavailable sources, failed password
  authentication, cancellation, and stale completions preserve current work.
  Explicit relink/reload preserves IDs and stays dirty until project Save.
- Added the Russian «Проект карточек» menu with Open (`Ctrl+Shift+O`), Save
  (`Ctrl+Shift+S`), Save As, and save/discard/cancel replacement/close guards.
  Independent project and source checkpoints retain edits/imports made during
  saving; PDF/PNG export does not acknowledge unsaved edits to an active project.
- Extended `OriginalGuard` with a separate project registry and a live project-write
  view. Ordinary exports protect opened/saved projects; explicit project saves
  still protect all imported originals and aliases, including removed sources.
  All writes use shared staging/publication and staged schema/source validation.
- Project references to encrypted PDFs use existing password-aware worker requests
  with retry/cancel. Credentials remain in memory outside snapshots and JSON and
  are cleared on replacement/close. Ordinary Mode 1 PDF import/reload still needs
  an unencrypted copy; A4 exports remain unencrypted raster copies. Mode 2 keeps
  its independent encryption policy and session.
- Added artificial-data round trips, moved directories/different CWD, relink and
  exact-fingerprint reload approval, malformed/oversized input, original and
  project alias protection, symlink Save As, changed-source/staged-save failures,
  encrypted PDF reauthentication, and deterministic GUI lifecycle/checkpoint tests.
- Limits: 2 MiB JSON, 128 source files, 512 referenced pages, 256 annotations,
  8192 characters per annotation, one A4 sheet/two slots; valid printable geometry
  and 0.01 mm physical control precision are required. Source documents must be
  transferred separately. PDF Editor persistence and native Windows/macOS testing
  remain outside this implementation. See ARCHITECTURE for schema/data flow.
- Verification: full suite **185 passed**; Ruff lint and formatting passed.
  Detailed commands and the pre-existing finalization warning are recorded below.
- Next task in backlog order: `T-15`; it has not been started.

### `T-18` (2026-11-27) — Draft selection export blocking & inspector freshness

- Added draft transaction tracking (`draftChanged` / `draftCancelled`, `is_drafting`)
  for four-point entry and corner-handle dragging in `src/cardprint/ui/editor.py`
  and `src/cardprint/ui/window.py`.
- Starting a draft immediately clears the ready `Sheet`, disables PDF/PNG export
  and active-side inspection, and shows progress with the current corner (`1`–`4`).
  Valid completion commits once; `Esc` (and no-op handle clicks) restores the
  previous committed corners and export eligibility without mutating card state.
- Added `InspectorDialog`, `inspector_request_id`, `is_inspector_fresh`, and
  `refresh_inspectors` so stale inspector successes and errors are rejected across
  edits, side replacement/removal, and window closing, and open snapshots mark
  themselves stale immediately when superseded.
- Added deterministic out-of-order UI tests (`ManualTaskController`) in
  `tests/test_ui.py`.
- Next ready tasks in [TASKS.md](TASKS.md): `T-19` (depends on `T-18`) and `T-01`
  (no dependencies).

### `T-19` (2026-11-27) — Isolated PyMuPDF worker process & bounded caches

- Added `src/cardprint/pdf_worker.py` (`PdfWorkerClient`, `_worker_main`,
  `ByteLRUCache`, serializable request/response dataclasses) running all PyMuPDF
  operations inside a single `spawn` child process without importing `pymupdf` in
  the parent process or `PySide6` in the worker module.
- Added byte-bounded LRU caches (`32 MiB` thumbnails, `128 MiB` display pages),
  8-page thumbnail batching (`discover_pdf_batches` + UI `_import_pdf_batched`),
  coalesced side-load rendering, clean worker cancellation/shutdown on window
  close, and crash detection/recovery (`PdfWorkerCrashError`).
- Added staged PDF export validation (`ValidatePdfRequest`) before publishing in
  `src/cardprint/export.py`, `PdfTaskBridge` / `dispatch_pdf_request` in
  `src/cardprint/ui/tasks.py`, and `multiprocessing.freeze_support()` in
  `src/cardprint/app.py` and `scripts/gui_smoke.py` (`spawn`-safe entry points).
- Kept `discover()` and `load_source()` usable without `QApplication`.
- Added deterministic worker and GUI tests in `tests/test_pdf_worker.py` and
  `tests/test_ui.py`.
- Reproducible 24-page A4 synthetic PDF peak memory measurement (3 batches of 8
  thumbnails + 2 pages rendered at 300 DPI, `3509 × 2480 × 3`): parent
  `tracemalloc` peak `101.67 MiB`, child `ru_maxrss` `146.82 MiB`, thumbnail
  cache `974.5 KiB`, display cache `49.80 MiB`.
- Next ready tasks in [TASKS.md](TASKS.md): `T-21` (depends on `T-19`) and
  `T-01` (no dependencies).

### `T-21` (2026-11-27) — Shared safe-save & original/source identity guards

- Added `OriginalGuard`, `SourceFingerprint`, `fingerprint_file`, `ExportSnapshot`,
  `snapshot_sheet`, and `atomic_write_file` in `src/cardprint/export.py` with
  per-destination write serialization, pre-staging and pre-publish original checks
  (including symlink, hardlink/inode, case-normalized, and removed-path protection),
  and staged output validation for both A4 PDF and 300 DPI PNG exports.
- Refactored `export_sheet` to delegate to `atomic_write_file` and added source
  fingerprinting + change detection (`SourceChangedError`) in `src/cardprint/imaging.py`
  (`discover`, `discover_pdf_batches`, `load_source`) and `src/cardprint/ui/window.py`
  (including «Перезагрузить выбранный файл» and `last_exported_revisions`).
- Kept honest documentation of fallback/crash limits: exclusive `xb` copy on
  filesystems without hard links prevents overwriting existing files but is not
  atomic while copying, and an unexpected process crash can leave `.cardprint-*.tmp`.
- Added unit and GUI tests in `tests/test_export.py`, `tests/test_imaging.py`, and
  `tests/test_ui.py`, plus `isolate_default_original_guard` in `tests/conftest.py`.
- Milestone 0 (Reliability: `T-18`, `T-19`, `T-21`) is now complete. Next ready
  task in [TASKS.md](TASKS.md): `T-01` (extract domain models into
  `src/cardprint/model.py`).

### `T-01` (2026-11-27) — Extract domain models into `src/cardprint/model.py`

- Extracted `Card` (preserving all revision, error, display-turn, and
  `Source.fingerprint` fields) and `SIDE_NAMES` from `src/cardprint/ui/window.py`
  into `src/cardprint/model.py` with zero `PySide6` or `pymupdf` imports.
- Updated `src/cardprint/ui/window.py` to import `Card` and `SIDE_NAMES` from
  `..model`.
- Added `tests/test_model.py` covering `Card.source_size` across turns, defaults,
  zero-Qt subprocess import verification, and `window.Card` identity.
- Next ready task in [TASKS.md](TASKS.md): `T-05` (parametric Undo/Redo for
  card, assignment, and layout edits).

### `T-05` (2026-11-27) — Parametric Undo/Redo (`Ctrl+Z` / `Ctrl+Y` / `Ctrl+Shift+Z`)

- Added `CardSnapshot`, `WorkspaceSnapshot`, `HistoryEntry`, `PushResult`, and
  memory-aware `UndoStack` in `src/cardprint/model.py` (capped at 50 steps and
  256 MiB of history-only retained original buffers, counting shared arrays once
  and retaining no derived `cropped`/`rendered`/`display` buffers).
- Wired «Отменить» (`Ctrl+Z`) and «Повторить» (`Ctrl+Y` / `Ctrl+Shift+Z`)
  buttons, shortcuts, descriptive tooltips, and status-bar eviction notices
  in `src/cardprint/ui/window.py` across corners, rotation, card options, resets,
  side assignment/replacement/removal, and layout changes.
- Ensured Undo/Redo issues fresh monotonic card revisions, load generations, and
  inspector request IDs without dropping any original-file protection, and ignores
  cancelled drafts / no-op edits.
- Added unit and deterministic UI tests in `tests/test_model.py` and
  `tests/test_ui.py` covering multi-step undo/redo, shortcuts, redo clearing,
  side replacement/removal, byte-budget eviction disclosure, and delayed pre-undo
  task rejection.
- Next ready task in [TASKS.md](TASKS.md): `T-20` (dirty workspace tracking and
  close/replacement loss guards).

### `T-20` (2026-11-27) — Dirty workspace checkpoints & close guard

- Added `ExportRecord` and `WorkspaceCheckpoints` in `src/cardprint/model.py`
  tracking content-based checkpoints independently for PDF exports, PNG exports,
  and future project saves (`T-16`).
- Integrated dirty window-title indicator (`* …`), close confirmation dialog
  (`_build_unsaved_dialog` / `_prompt_unsaved_changes` offering «Выйти без
  сохранения», «Сохранить PDF» when exportable, and «Отмена»), captured-revision
  acknowledgment on pending export completion, failure/cancel preservation of dirty
  state, and «Открыть ранний экспорт» labelling after subsequent edits in
  `src/cardprint/ui/window.py` (plus explicit non-interactive discard in
  `scripts/gui_smoke.py` and `tests/conftest.py`).
- Added unit and deterministic UI tests in `tests/test_model.py` and
  `tests/test_ui.py` covering cancel, discard, unavailable-export close prompt,
  save cancellation/failure, edits during in-flight export, and undo-to-checkpoint.
- Next ready task in [TASKS.md](TASKS.md): `T-02` (Light/Dark QSS theme system
  and SVG icon helper).

### Review fixes on `optimization_fiture` (2026-11-27, post-`051d9b5`)

Fixed four concurrency, snapshot-consistency, and memory/UI-responsiveness issues
reported against commit `051d9b5` before proceeding to `T-02`:

- **Stale source reload freshness (`src/cardprint/ui/window.py`):** Added per-path
  `_reload_generation` tokens and captured side identity (`card`), `page`, and
  `load_generation[side]` at reload start so stale photo or PDF reloads never overwrite
  newer side assignments or compete with in-flight `pending_loads` (while still updating
  source list thumbnails when fresh and refreshing `OriginalGuard` fingerprints via
  `record_fingerprint`).
- **Pre-dialog `Sheet` snapshot capture (`src/cardprint/ui/window.py`):** `MainWindow.save`
  now captures `ExportSnapshot` (`snapshot_sheet`), `frozen_sheet`,
  `WorkspaceSnapshot`, revisions, card paths, and source fingerprints up front before
  background validation or modal dialogs (`QFileDialog` / overwrite `QMessageBox`),
  preventing `AttributeError` or revision mismatches if background `autodetect` or
  render invalidation clears `self.sheet` while a dialog is open.
- **`UndoStack` memory budget on `undo()` / `redo()` (`src/cardprint/model.py`,
  `src/cardprint/ui/window.py`):** Extracted `_enforce_memory_limit()` and invoked it
  on `push()`, `undo()`, and `redo()` (evicting oldest undo entries first, then
  farthest redo entries if needed while keeping `current` intact) so `history_only_bytes`
  never stays above `max_bytes`; `MainWindow.undo()` and `MainWindow.redo()` disclose
  memory trimming in the status bar.
- **Background SHA-256 hashing & source validation (`src/cardprint/ui/window.py`):**
  Moved synchronous GUI-thread `fingerprint_file` and `OriginalGuard.validate_source`
  calls out of `_import_pdf_batched`, `reload_selected_source`, `assign_selected` / PDF
  `_load_source_for_side`, and pre-dialog `save()` into background `self.submit` tasks
  guarded by `_reload_generation`, `load_generation`, and `_save_generation`.
- **Regression coverage:** Added 1 unit test in `tests/test_model.py` and 4 Qt UI
  tests in `tests/test_ui.py` covering `UndoStack` `max_bytes` on `undo()`/`redo()`,
  stale reload non-overwrite, `save()` during modal-dialog sheet invalidation, and
  zero GUI-thread `fingerprint_file`/`validate_source` execution.

### `T-02` (2026-11-27) — Light/Dark QSS theme system & bundled SVG icons

- Added `src/cardprint/ui/theme.py` (`ThemePalette`, `LIGHT_PALETTE`, `DARK_PALETTE`,
  `build_qpalette`, `build_stylesheet`, `set_widget_property`, `apply_theme`, and
  `QSettings` load/save helpers using `CardPrint Local` / `Карточки на A4`).
- Added `src/cardprint/ui/icons.py` rendering bundled monochrome SVG icons via
  `PySide6.QtSvg.QSvgRenderer` at `1×` and `2×` device pixel ratios with LRU caching
  and live palette tinting (no external icon assets or network calls).
- Updated `src/cardprint/app.py`, `src/cardprint/ui/editor.py`, and
  `src/cardprint/ui/window.py` to apply the persisted theme at startup and live toggle
  via «Тёмная тема» / «Светлая тема» (without marking workspace dirty), assign explicit
  `variant` properties (`primary` «Сохранить PDF» CTA, `secondary`, `ghost`, `danger`),
  show side settings on the Editor tab and A4 layout settings on the Preview tab while
  keeping status/export visible, replace inline color styles with semantic `status`
  properties plus `⚠`/`✕`/`✓` text prefixes, preserve canvas-distinct backgrounds while
  keeping A4 output strictly RGB `(255, 255, 255)`, and preserve keyboard focus and
  accessible names across themes and compact `1280 × 720` geometry.
- Added `isolate_qsettings` in `tests/conftest.py` and 3 UI tests in `tests/test_ui.py`
  covering palette WCAG contrast (`>= 4.5`), SVG icon rendering, theme toggle &
  `QSettings` persistence, Dark-mode pure-white A4 export, button hierarchy, contextual
  panels, accessibility, and `1280 × 720` splitter sizing (`Qt offscreen`).
- Next ready task in [TASKS.md](TASKS.md): `T-03` (drag-and-drop import, visual
  Front/Back slot cards, and source badges).

### `T-03` (2026-11-27) — Drag-and-drop import, Front/Back slot cards & source badges

- Added `partition_dropped_urls`, `SourceListWidget`, `SideSlotCard`, and
  `render_source_item_icon` in `src/cardprint/ui/window.py`, plus matching QSS rules
  (`slot="side"`, `pill="status"`, `role="slotPreview"`, `variant="slotClear"`) in
  `src/cardprint/ui/theme.py`.
- Enabled local `.pdf` / `.jpg` / `.jpeg` / `.png` file drops on `MainWindow`,
  `SourceListWidget`, and `SideSlotCard` (rejecting non-local URLs and unsupported files
  with Russian warnings while validating mixed drops per file), and wired internal
  session-scoped source-ID drag-and-drop (`application/x-cardprint-source-id`) from
  source thumbnails onto Front/Back slots while preserving labelled keyboard buttons.
- Replaced `side_combo` with clickable/keyboard-accessible `front_slot` / `back_slot`
  (`select_side`, `remove_side(side=...)`, quick clear `×`, mini-preview, and live status
  pills: «Не назначена», «⟳ Загрузка…», «✓ Готово», «⚠ Проверьте границы»,
  «✕ Ошибка выделения»), added `Лиц.` / `Обр.` thumbnail badges, distinguished
  automatic-contour review (`_needs_contour_review`) from export readiness, and
  guarded `_side_selection_seq` so late side loads never override a user's newer
  active-side choice.
- Updated `scripts/gui_smoke.py` and `tests/test_ui.py` (`select_side`), and added
  3 new UI tests in `tests/test_ui.py` covering file/mixed/remote drops, internal-ID
  thumbnail drag-and-drop, badges, slot clear/Undo, failure preservation, auto-review
  distinction, and late-load focus preservation (`Qt offscreen`).
- Next ready task in [TASKS.md](TASKS.md): `T-04` (corner editor UX upgrades: mask,
  numbered handles, live error, loupe, shortcuts).

### `T-04` (2026-11-27) — Corner editor precision and shortcuts

- Added an even-odd outside dimming mask, numbered/focusable handles, and live
  `validate_quad` feedback (red contour plus Russian status text) during dragging.
  These are Qt overlays only and never enter source arrays or exported sheets.
- Added a floating 4× loupe with a crosshair, edge padding, and corner avoidance.
  It borrows a rotated NumPy view of immutable original pixels and copies only a
  41 × 41 region per update, independently of the reduced display image, zoom,
  pan, and Qt device scaling. Image replacement releases the previous reference;
  committing/cancelling a gesture hides the loupe.
- Focused handles support arrows (1 source pixel) and Shift+arrows (10 pixels),
  clamped to image bounds. A held key coalesces into one commit on release/focus
  loss; Escape restores the origin. Existing draft/export guards and one render
  per committed gesture remain in force.
- Added window-level `Ctrl+O` / `Ctrl+S` through existing button guards and
  canvas-only `R` / `0`, Russian tooltips/help, and regression coverage for native
  text/spinbox editing, native text Undo, cancelled/clamped nudges, all rotations,
  bounded original sampling, live invalidity, and save-shortcut draft blocking.
- Reconciled the master table's stale `T-02` / `T-03` statuses with their existing
  completed task sections. Next ready task: `T-06` (A4 preview upgrades); not started.

### `T-06` (2026-11-27) — A4 rulers, guides, crop marks and group positioning

- Added `Layout.crop_marks` (default off), shared 3 mm / 1 mm gap / 0.15 mm
  `CropMark` geometry, and whole-segment omission if a stroke would leave A4 or
  overlap either card. Omission produces a non-blocking Russian explanation.
  Preview/PNG and vector PDF use the same segments; export snapshots retain the flag.
- Added `SheetView` with an A4 millimetre scene, reduced card pixmaps, toggleable
  adaptive mm rulers and dashed margin guides, pure-white paper in both themes,
  and persistent zoom/pan across layout refreshes. Guides never export or dirty
  the workspace. Fit-to-view leaves space for the ruler strips.
- Added group dragging from either card, live offset controls, 0.8 mm centre-axis
  snapping with snap lines, and `position_group` clamping to the shared margin
  contract at 0.01 mm control precision. Mouse release commits one Undo step;
  Escape/focus loss or independent layout/source invalidation cancels. Motion
  only moves derived pixmaps and regenerates small mark sets, without card renders.
- Extended draft/export and generation guards to layout gestures: stale previews
  cannot replace a drag; current snapshots retain the committed layout until
  release; PDF dialogs cannot change the captured crop-mark option.
- Added 13 geometry/export/UI cases covering small gaps, asymmetric cards,
  zero/small margins, page edges, safe stroke bounds, exact PDF vector coordinates
  and widths, PNG/preview marks on/off, card pixel preservation, Undo/Redo,
  cancellation, clamping/snapping, stale results and captured exports.
- Updated the Russian guide and architecture. Next ready task: `T-07` (Cyrillic
  font resolution and shared text export); not started.

### `T-07` (2026-11-27) — Cyrillic TTF font resolver, `TextAnnotation`, and shared text export

- Bundled redistributable DejaVu TrueType fonts (`DejaVuSans.ttf`,
  `DejaVuSans-Bold.ttf`, `DejaVuSerif.ttf`, `DejaVuSansMono.ttf`) and
  `LICENSE-DejaVu.txt` under `src/cardprint/assets/fonts/` for packaged resource
  loading inside editable checkouts and built wheels.
- Added `parse_hex_color`, `TextAnnotation`, `TextLineLayout`, `TextLayout`, and
  `validate_text_bounds` in `src/cardprint/geometry.py` validating finite values,
  font families, alignments, point sizes (`6`–`96`), angles (`-180°`–`180°`), opacity
  (`0.05`–`1.0`), and A4 bounds without clipping or shrinking.
- Added `src/cardprint/fonts.py` (`FONT_SPECS`, `get_font_bytes`,
  `get_font_license_text`, `unsupported_glyphs`, `validate_text_glyphs`, thread-safe
  `register_reportlab_font`, `load_pil_font`, and `layout_text_annotation`) using the
  exact same packaged TTF bytes across ReportLab and Pillow with explicit Cyrillic,
  Ukrainian (`ІіЇїЄєҐґ`), and stamp-symbol cmap validation and zero `PySide6`/`pymupdf`
  imports.
- Integrated `annotations: tuple[TextAnnotation, ...]` across `Sheet`, `ExportSnapshot`,
  `snapshot_sheet`, `render_sheet`, and `_write_pdf` in `src/cardprint/export.py`
  (plus `frozen_sheet` preservation in `src/cardprint/ui/window.py`), painting text
  in tuple order above placed cards as selectable embedded-font vector Cyrillic PDF
  text and aligned Pillow raster compositing.
- Added 7 unit and integration tests across `tests/test_fonts.py` and
  `tests/test_export.py` covering Qt/PyMuPDF-free imports, Russian/Ukrainian/stamp
  coverage, missing-glyph/out-of-bounds rejection, wheel-outside-checkout resource
  loading, selectable PDF extraction, `<= 0.2 mm` 300 DPI PDF-vs-PNG ink parity on
  multiline/aligned/rotated/semi-transparent annotations, stacking order, and
  concurrent thread-safe exports.
- Next ready task in [TASKS.md](TASKS.md): `T-08` (interactive A4 text & watermark
  editing UI with presets and Undo/Redo).

### `T-08` (2026-11-27) — Interactive A4 text & watermark editing UI with presets and Undo/Redo

- Extended `WorkspaceSnapshot` in `src/cardprint/model.py` to track
  `annotations: tuple[TextAnnotation, ...]` across Undo/Redo and clean/dirty checkpoints.
- Added `render_text_annotation_rgba(layout, dpi=150.0)` and shared overlay rendering
  in `src/cardprint/export.py`, plus `"text"` and `"watermark"` monochrome SVG icons
  in `src/cardprint/ui/icons.py`.
- Extended `SheetView` in `src/cardprint/ui/editor.py` with click-to-place mode,
  RGBA overlay items, drag-to-reposition in millimetres, foreground selection handles,
  invalid red dashed bounds indicators, double-click inspector focus, `Delete`, and
  `Esc` placement/drag cancellation without resetting user zoom/pan.
- Wired «Добавить текст», «Водяной знак» (capturing the insertion-time date via
  `_date_provider`), and the right-panel text inspector (`text_content`, `text_font`,
  `text_align`, `text_size`, `text_angle`, `text_opacity`, color picker, delete, and
  inline Russian validation feedback) in `src/cardprint/ui/window.py`. Preserved native
  editing shortcuts inside `QPlainTextEdit` / `QLineEdit` / spinboxes while keeping
  canvas Undo/Redo (`Ctrl+Z` / `Ctrl+Shift+Z` / `Ctrl+Y`), coalesced typing history
  flushed prior to `save()`, and A4 bounds/glyph validation before allowing export.
- Added model and Qt UI tests in `tests/test_model.py` and `tests/test_ui.py` covering
  snapshot Undo/Redo for annotations, click-to-place, watermark date capture,
  PDF/PNG Cyrillic export, dragging, double-click/Delete, bounds blocking, and native
  text-input shortcuts.
- Next ready task in [TASKS.md](TASKS.md): `T-09` (dual-mode workspace shell using
  shared save guards).

### `T-09` (2026-11-30) — Dual-mode workspace shell using shared save guards

- Added segmented switcher and placeholder card QSS styling (`segmentedSwitcher`,
  `QPushButton[variant="segment"]`, `panel="placeholder"`, `role="placeholderTitle"`)
  in `src/cardprint/ui/theme.py` using existing semantic `ThemePalette` tokens.
- Added `MODE_CARDS`, `MODE_PDF`, `PdfWorkspaceBase`, and the disabled development
  placeholder `PdfPlaceholderWorkspace` in `src/cardprint/ui/window.py`.
- Refactored `MainWindow` around a central `QStackedWidget` controlled by a top
  segmented switcher («Карточки на A4» / disabled «Редактор PDF (в разработке)»):
  - Switching modes preserves Mode 1 and Mode 2 state, selection, zoom, and Undo
    stacks independently, flushing coalesced text edits and clearing only transient
    drafts while keeping background `invalidate_sheet`/`refresh_sheet` updates from
    overwriting Mode 2 toolbar controls.
  - Top toolbar actions («Добавить файлы»/«Открыть PDF», «Отменить», «Повторить»,
    «Сохранить PDF»/«Сохранить новый PDF»), shortcuts (`Ctrl+O`, `Ctrl+S`, `Ctrl+Z`,
    `Ctrl+Y` / `Ctrl+Shift+Z`, `Esc`), theme propagation, and drag-and-drop URLs
    route strictly to the active workspace while preserving native text-input
    editing shortcuts.
  - Extracted shared `select_and_guard_save_target` and `register_original` helpers
    reusing `OriginalGuard` across modes (no duplicate save implementation) and
    extended dirty/close checks (`is_cards_dirty`, `is_pdf_workspace_dirty`,
    `has_unsaved_changes`, `finish_workspace_export_close`, `_in_close_event`) so
    closing protects unsaved work in either or both workspaces cleanly.
- Added `DummyPdfWorkspace` and 3 dual-mode Qt tests in `tests/test_ui.py` covering
  the disabled placeholder, state/zoom/selection/Undo preservation and action/drop
  routing across mode switches, bidirectional original protection, overwrite
  confirmation, and single-/dual-workspace dirty close guards.
- Next ready task in [TASKS.md](TASKS.md): `T-10` (PDF Editor core engine
  `pdf_editor.py`).

### `T-10` (2026-11-30) — PDF Editor core engine (`pdf_editor.py`) for vector Cyrillic text

- Extended `src/cardprint/pdf_worker.py` (still free of `PySide6` and top-level
  `pymupdf` imports) with `InspectPdfDetailedRequest`, `RenderEditorPageRequest`,
  `ExportEditedPdfRequest`, `PdfPageGeometryInfo`, `PdfDocumentCapabilities`,
  `PdfDetailedInfo`, and `TextOverlayInstruction`, plus worker-side display cache
  keying `(file_key, page, scale, extra_turns % 4)`, pixel-budget enforcement
  (`80 MP`), capability/limitation inspection (digital signatures, XFA, JavaScript,
  portfolios, owner permissions), TTF embedding/subsetting (`doc.subset_fonts()`),
  and post-save reopened PDF verification.
- Created pure-Python `src/cardprint/pdf_editor.py` (no `PySide6` or `pymupdf`
  imports):
  - `PdfPageCoordinateAdapter` mapping unrotated CropBox-relative PDF points to/from
    display space, scaled pixmap space, viewport `ViewTransform` coordinates, and raw
    MediaBox coordinates across `/Rotate` `0°`/`90°`/`180°`/`270°` and nonzero
    CropBox/MediaBox origins.
  - Immutable `PdfSource`, `PdfTextOverlay`, `PdfPageState`, `PdfSessionSnapshot`,
    `RenderResult`, `create_upright_text_overlay`, `validate_overlay_for_page`,
    `PdfDocumentSession`, and `export_edited_pdf` (overlay-only export preserving
    links, annotations, form widgets, TOC outlines, and embedded attachments via shared
    `OriginalGuard` and `atomic_write_file`).
- Added `tests/test_pdf_editor.py` covering Qt/PyMuPDF-free imports, multi-page
  vector Cyrillic/Ukrainian font-subsetting export, original & alias protection,
  `0°`/`90°`/`180°`/`270°` rotated + nonzero CropBox/MediaBox ink alignment,
  overflow/glyph/bounds rejection, lazy cache eviction, stale render freshness,
  coalesced async cancellation, source-changed errors, signature detection, and
  structure preservation.
### T-14 (2026-11-30)

- Extended `src/cardprint/pdf_worker.py` with `PdfPasswordRequiredError` and
  `PdfInvalidPasswordError`, password-aware Mode 2 inspection/thumbnail/render
  requests (bypassing IPC caches whenever credentials are present), PDF
  permission enforcement (`auth_level`, owner-password bypass, read-only widget
  gating), TOC/attachment capability inspection, `ExportSourceSpec` /
  `ExportPagePlanItem` / `ExportEncryptionSpec` multi-source assembly (single-doc
  direct or `select()`, multi-source batch `insert_pdf()` + `select()` preserving
  intra-source `/Parent` widget linkage and independent duplicate field names),
  and explicit `retain` / `decrypt` / `new_password` export policies verified on
  reopen. Mode 1 (`src/cardprint/imaging.py`) password behavior remains
  intentionally unchanged (Mode-2-only unlock).
- Extended `src/cardprint/pdf_editor.py` with per-source in-memory credentials
  (excluded from `repr()` and Undo history), `PdfEncryptionStatus`,
  `unlock_source_owner` / `apply_inspected_source_unlock`, non-destructive page
  operations (`move_page`, `reorder_pages`, `delete_page` preventing removal of
  the last page, `inspect_pdf_source`, `append_inspected_source`, `merge_pdf`,
  `replace_pages`), `active_sources`, `structural_loss_warnings`, and multi-source
  `export_edited_pdf` retaining `OriginalGuard` protection even after all pages
  of a source are deleted.
- Extended `src/cardprint/ui/pdf_view.py`, `src/cardprint/ui/icons.py`,
  `src/cardprint/ui/tasks.py`, and `src/cardprint/ui/window.py` with
  `PdfPasswordDialog` and `PdfEncryptionPolicyDialog` (clearing password input
  buffers on close), drag-and-drop and **«Выше» / «Ниже»** page reorder,
  90° rotation, **«Удалить стр.»**, **«Добавить PDF»**, cached thumbnails keyed
  by `(source_id, original_page_index)`, view-only gating with
  **«Ввести пароль владельца…»**, structural-loss warning confirmations, and
  explicit encryption policy selection in `save_document`.
- Milestone 3 (`T-09`–`T-14`) is now complete. Next ready tasks in
  [TASKS.md](TASKS.md): `T-16` (`.cardprint` project save/load, which unlocks
  `T-15`), `T-17`, and `T-22`; not started.

### T-13 (2026-11-30)

- Extended `src/cardprint/pdf_worker.py` (`PdfFormFieldInfo`,
  `FormFieldUpdateInstruction`, `_inspect_form_fields`, `_widget_edit_policy`,
  `AcroForm/CO` calculated detection) and `src/cardprint/pdf_editor.py`
  (`PdfFormFieldState`, `build_page_form_fields`, `PdfPageState.form_fields`,
  multi-widget parent-group sync, actual export state toggling) for native
  `AcroForm` text and checkbox editing and unflattened export.
- Extended `src/cardprint/ui/pdf_view.py` and `src/cardprint/ui/icons.py` with
  the **«Поля формы»** tool and `form` icon, `PdfFormFieldItem` canvas
  highlights and live previews, direct canvas click-to-toggle / click-to-edit,
  a `form_group` inspector with 300 ms coalesced Undo/Redo and native typing
  shortcut isolation, plus explicit Russian read-only notices for choice,
  radio, calculated, JavaScript, digital-signature, and XFA fields.

## Recorded implementation verification

`T-22` verification on **2026-12-01** (Linux, Python **3.14.2**, Qt `offscreen`,
OpenCV `4.14.0`):

| Check actually run | Result and scope |
| --- | --- |
| `uv run ruff format --check src tests scripts` | **32 files** already formatted (after final code/test edit). |
| `uv run ruff check src tests scripts` | All checks passed (after final code/test edit). |
| `uv run python scripts/benchmark_detection.py` | Baseline **16/24** (`89.83 px` mean / `431.92 px` max, `4.2%` pos abstain, `0.00%` neg FP, `1.2 ms`) → Candidate **21/24** (`9.62 px` mean / `16.46 px` max, `0.0%` pos abstain, `0.00%` neg FP, `24.5 ms`). |
| `uv run pytest -q tests/test_imaging.py tests/test_ui.py` | **89 passed, 1 warning** (`72.42s`), Qt `offscreen` (after final code/test edit). |
| `uv run pytest -q` | **232 passed, 1 warning** plus shutdown finalization warning (`105.77s`), Qt `offscreen` (after final code/test edit). |

The warning emissions concern the previously recorded `BytesIO` finalization
`BufferError: Existing exports of data: object cannot be re-sized`; no suppression
was added. Real camera photographs, native Windows/macOS runs, and
`scripts/gui_smoke.py` were not executed for `T-22`.

Previous `T-17` verification on **2026-12-01** (Linux, Python **3.14.2**, Qt `offscreen`,
PyMuPDF `1.28.2`, Qt PDF paint device):

| Check actually run | Result and scope |
| --- | --- |
| `uv run ruff format src tests scripts` | 31 files left unchanged. |
| `uv run ruff check src tests scripts` | All checks passed (after final edit and formatting). |
| `uv run ruff format --check src tests scripts` | **31 files** already formatted (after final edit and formatting). |
| `uv run pytest -q tests/test_printing.py tests/test_export.py tests/test_ui.py` | **111 passed** (`79.33s`) plus shutdown finalization warning (after final edit and formatting). |
| `uv run pytest -q` | **230 passed**, **1 warning** plus shutdown finalization warning (`90.61s`), Qt `offscreen` (after final edit and formatting). |

The warnings concern the previously recorded `BytesIO` finalization
`BufferError: Existing exports of data: object cannot be re-sized`; no suppression
was added. Prior to the final tiny permission/deduplication polish, targeted
checks also passed (`tests/test_printing.py` 15 passed; `tests/test_export.py tests/test_ui.py`
96 passed). Native platform dialogs, Windows/macOS, `scripts/gui_smoke.py`, and
physical printer/ruler scale calibration remain unverified.

Previous PDF Editor review fixes on **2026-12-01** (Linux, Python **3.14.2**, Qt `offscreen`):

| Check actually run | Result |
| --- | --- |
| New regression selection in `tests/test_ui.py` and `tests/test_pdf_editor.py` | Initially **10 passed, 1 failed**, 84 deselected: the cache test itself refreshed LRU recency before asserting eviction; corrected the test ordering. |
| `uv run pytest -q tests/test_ui.py -k 'page_cache_bounds'` | **1 passed**, 72 deselected after correcting the test. |
| `uv run pytest -q` | **210 passed**, **1 warning** in the summary (`72.67s`), plus a shutdown finalization warning. Repeated with captured output because the preceding full-run result was unavailable. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | **29 files** already formatted. |

The warning emissions concern the previously recorded `BytesIO` finalization
`BufferError: Existing exports of data: object cannot be re-sized`; no suppression
was added. Relative documentation links and `git diff --check` passed. No native
display/Windows/macOS, standalone GUI smoke, printer or peak-RSS checks were run.
Cache regressions verify retained-byte accounting and eviction, not total process RSS.

T-15 verification on **2026-11-30** (Linux, Python **3.14.2**, Qt `offscreen`):

| Check actually run | Result |
| --- | --- |
| `uv run pytest -q tests/test_geometry.py tests/test_model.py tests/test_project.py tests/test_export.py` | **86 passed** (initial compatibility check). |
| `uv run pytest -q tests/test_geometry.py tests/test_export.py tests/test_project.py` | **86 passed** (expanded multi-page/schema/export regressions). |
| `uv run pytest -q tests/test_ui.py` | Initially **66 passed, 1 failed**: redundant derived buffers after Undo of page removal; corrected before the final gate. |
| `uv run pytest -q tests/test_ui.py -k 'multi_card_grid or user_size_presets or empty_sheet or multi_png'` | **4 passed**, 63 deselected after the fix, including pending-text page-switch consistency. |
| `uv run pytest -q` | **199 passed**, **1 warning** in the summary (`71.64s`), plus a shutdown finalization warning. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | **29 files** already formatted. |

The warning emissions again concern the previously recorded `BytesIO` finalization
`BufferError: Existing exports of data: object cannot be re-sized`; no suppression
was added. Relative documentation links and `git diff --check` passed. The standalone
GUI smoke script, native display/Windows/macOS, printer calibration and peak-RSS
benchmarks were not run for T-15.

T-16 verification on **2026-11-30** (Linux, Python **3.14.2**, Qt `offscreen`):

| Check actually run | Result |
| --- | --- |
| `uv run pytest -q tests/test_project.py` | **34 passed** (initial engine implementation). |
| `uv run pytest -q tests/test_ui.py tests/test_model.py` | **72 passed**; pre-existing `BytesIO` shutdown warning. |
| `uv run pytest -q tests/test_project.py tests/test_ui.py -k 'project'` | **46 passed**, 53 deselected (after expanded source/password regressions). |
| `uv run pytest -q tests/test_project.py tests/test_ui.py -k 'project_save_before_replace or project_symlink'` | **2 passed**, 98 deselected (final close-mode/symlink changes). |
| `uv run pytest -q` | **185 passed**, **1 warning** in the summary (`59.04s`), plus a shutdown finalization warning. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | **29 files** already formatted. |

Both warning emissions concern the previously recorded `BytesIO` finalization
`BufferError: Existing exports of data: object cannot be re-sized`; no suppression
was added. Native display/Windows/macOS testing and the standalone GUI smoke script
were not run for T-16. All fixtures are artificial.

The following results were obtained **after completing `T-14` on 2026-11-30**
(Linux, Python **3.14.2**, `spawn` child process, Qt `offscreen`, PyMuPDF `1.28.2`;
native Windows and macOS remain unverified):

| Check | Result and scope |
| --- | --- |
| `uv run ruff check src tests scripts` | All checks passed (after final edit and formatting). |
| `uv run ruff format --check src tests scripts` | 27 files already formatted (after final edit and formatting). |
| `uv run python -u -m pytest -v --durations=10` | **138 passed**, **2 warnings** (`57.76s`), Qt `offscreen` (after final edit and formatting). |
| `uv run pytest -q tests/test_imaging.py tests/test_pdf_editor.py tests/test_ui.py` | **79 passed**, **1 warning** (`43.84s`), Qt `offscreen` (after final edit and formatting). |

The runs showed the pre-existing `PytestUnraisableExceptionWarning` on
`BytesIO` finalization (`BufferError: Existing exports of data: object cannot be
re-sized`); `scripts/gui_smoke.py` was not rerun for `T-14`.

Previous `T-13` verification (`2026-11-30`):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_pdf_editor.py tests/test_ui.py` | **66 passed** (`60.68s`), Qt `offscreen` (prior to `ruff format` pass). |
| `uv run ruff check src tests scripts` | All checks passed (after final edit and formatting). |
| `uv run ruff format --check src tests scripts` | 27 files already formatted (after final edit and formatting). |
| `uv run python -u -m pytest -v --durations=10` | **134 passed**, **1 warning** (`73.87s`), Qt `offscreen` (after final edit and formatting). |

Previous `T-12` verification (`2026-11-30`):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_pdf_editor.py tests/test_ui.py` | **61 passed** (`39.53s`), Qt `offscreen` (prior to `ruff format` pass). |
| `uv run ruff check src tests scripts` | All checks passed (after final edit and formatting). |
| `uv run ruff format --check src tests scripts` | 27 files already formatted (after final edit and formatting). |
| `uv run python -u -m pytest -v --durations=10` | **129 passed**, **1 warning** (`45.63s`), Qt `offscreen` (after final edit and formatting). |

### T-12 (2026-11-30)

- Extended `src/cardprint/pdf_worker.py` and `src/cardprint/pdf_editor.py` with
  `PdfWhiteoutOverlay`, `PdfStampOverlay` (`✓`, `✕`, frozen `DD.MM.YYYY` date,
  custom text), `PdfInkOverlay` (exact freehand vector polylines without
  smoothing), and `PdfImageOverlay` (transparent PNG signature), using
  deterministic stacking (`ordered_page_overlays`: whiteout beneath foreground
  items) and a `set_rotation(0)` unrotated coordinate wrapper for vector shapes,
  stamps, text, and images under `/Rotate` 0/90/180/270 and nonzero CropBox.
- Extended `src/cardprint/ui/pdf_view.py` and `src/cardprint/ui/icons.py` with
  **«Замазка»**, quick stamp presets (`✓`, `✕`, «Дата», «Свой штамп»),
  **«Подпись от руки»** (direct canvas capture + multi-stroke
  `SignaturePadDialog`), **«Вставить скан подписи (PNG)»**, move/resize/delete,
  explicit Russian disclosures (visual masking is not redaction; visual
  signatures are not digital signatures and not auto-persisted), and a
  byte-bounded `PdfUndoStack`.

Previous `T-11` verification (`2026-11-30`):

| Check | Result and scope |
| --- | --- |
| `uv run ruff check src tests scripts` | All checks passed (after final edit and formatting). |
| `uv run ruff format --check src tests scripts` | 27 files already formatted (after final edit and formatting). |
| `uv run pytest -q tests/test_ui.py` | **48 passed** (`33.88s`), Qt `offscreen` (after final edit and formatting). |
| `uv run python -u -m pytest -v --durations=10` | **123 passed**, **1 warning** (`45.31s`), Qt `offscreen` (after final edit and formatting). |

### T-11 (2026-11-30)

- Implemented Mode 2 PDF Editor UI in `src/cardprint/ui/pdf_view.py`
  (`PdfEditorWidget`, `PdfPageCanvas`, `PdfOverlayItem`, `PdfUndoStack`), mounted
  it as active Mode 2 (**«Редактор PDF»**) in `MainWindow`
  (`src/cardprint/ui/window.py`), and added `check_text_overlay_fit` plus
  `PdfSessionSnapshot` export support in `src/cardprint/pdf_editor.py`.
- Supported capabilities verified in `tests/test_ui.py`: opening a PDF, lazy
  thumbnail rail and page switching, zoom/fit/rotate, adding Cyrillic text
  boxes, changing font family/alignment/size/opacity/color, moving and resizing
  via handles, fit-error red dashed outlines, undo/redo, freshness-guarded
  background open/render/save flows, unsaved-change prompts on document
  replacement or mode switch, and saving to a new PDF without overwriting
  protected originals.

Previous `T-10` verification (`2026-11-30`):

| Check | Result and scope |
| --- | --- |
| `uv run python -u -m pytest -v tests/test_pdf_editor.py tests/test_pdf_worker.py` | **13 passed**, **1 warning** (`7.58s`) (prior to `ruff check --fix` import sorting). |
| `uv run ruff check src tests scripts` | All checks passed (after final edit and formatting). |
| `uv run ruff format --check src tests scripts` | 26 files already formatted (after final edit and formatting). |
| `uv run python -u -m pytest -v --durations=10` | **120 passed**, **1 warning** (`38.76s`), Qt `offscreen` (after final edit and formatting). |

Previous `T-09` verification (2026-11-30):

| Check | Result and scope |
| --- | --- |
| `uv run python -u -m pytest -v tests/test_ui.py -k dual_mode` | **3 passed** (`1.60s`), Qt `offscreen` (prior to 1-file `ruff format` pass). |
| `uv run pytest -q tests/test_export.py tests/test_ui.py` | **59 passed** (`31.32s`), Qt `offscreen` (prior to 1-file `ruff format` pass). |
| `uv run ruff check src tests scripts` | All checks passed (after final edit and formatting). |
| `uv run ruff format --check src tests scripts` | 24 files already formatted (after final edit and formatting). |
| `uv run python -u -m pytest -v --durations=10` | **113 passed**, **1 warning** (`50.49s`), Qt `offscreen` (after final edit and formatting). |

The full run showed the same pre-existing `PytestUnraisableExceptionWarning` on
`BytesIO` finalization (`BufferError: Existing exports of data: object cannot be
re-sized`); `gui_smoke.py` was not rerun for `T-09`.

Previous `T-08` verification (2026-11-27):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_model.py tests/test_ui.py` | **52 passed** (`24.33s`), Qt `offscreen` (prior to formatting pass that reformatted 2 files). |
| `uv run pytest -q` | **110 passed**, **1 warning** (`30.94s`), Qt `offscreen` (after the final edit and formatting). |
| `uv run python -u -m pytest -v` | **110 passed**, **1 warning** (`30.44s`), Qt `offscreen` (after the final edit and formatting). |
| `uv run ruff check src tests scripts` | All checks passed (after the final edit and formatting). |
| `uv run ruff format --check src tests scripts` | 24 files already formatted (after the final edit and formatting). |

The full runs showed the same pre-existing `PytestUnraisableExceptionWarning` on
`BytesIO` finalization (`BufferError: Existing exports of data: object cannot be
re-sized`); `gui_smoke.py` was not rerun for `T-08`.

Previous `T-07` verification (2026-11-27):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_fonts.py tests/test_export.py` | **18 passed** (`4.69s`), verified on the font & export implementation prior to the 1-line `Path` annotation import fix in `tests/test_export.py`. |
| `uv run pytest -q` | **106 passed**, **1 warning** (`24.29s`), Qt `offscreen` (after the final edit). |
| `uv run ruff check src tests scripts` | All checks passed (after the final edit). |
| `uv run ruff format --check src tests scripts` | 24 files already formatted (after the final edit). |

The full run showed the same pre-existing `PytestUnraisableExceptionWarning` on
`BytesIO` finalization (`BufferError: Existing exports of data: object cannot be
re-sized`); `gui_smoke.py` was not rerun for `T-07`.

Previous `T-06` verification (2026-11-27):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_geometry.py tests/test_export.py tests/test_ui.py` | **75 passed** (`19.97s`). |
| `uv run pytest -q` | **99 passed**, **1 warning** (`23.44s`); see below. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | 22 files already formatted. |
| `QT_QPA_PLATFORM=offscreen QT_SCALE_FACTOR=1.25 uv run pytest -q tests/test_ui.py -k 'a4_drag or a4_guides'` | **3 passed** (`1.34s`). |
| Same focused scaling command with `QT_SCALE_FACTOR=1.5` | **3 passed** (`1.15s`). |
| Artificial two-card A4 preview at 1280 × 720 | Light/Dark screenshots visually inspected, including rulers, guides and crop marks. |

The full run again reported the previously observed `PytestUnraisableExceptionWarning`
from `BytesIO` finalization (`BufferError: Existing exports of data: object cannot be
re-sized`), this time during
`test_full_gui_import_assign_edit_preview_export_and_original_guard`. The focused
75-test run had no warning. Its cause remains unconfirmed; no suppression was added.
Native display/Windows/macOS scaling and physical printing remain unverified.
`gui_smoke.py` was not rerun for `T-06`; the visual check used artificial photo import
and both side assignments, not the full PDF smoke scenario.

Previous `T-04` verification (2026-11-27):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_ui.py tests/test_geometry.py` | **53 passed** (`16.46s`). |
| Final drag/nudge assertions (`-k 'handle_drag_suspends or canvas_nudges'`) | **2 passed** (`0.99s`). |
| `uv run pytest -q` | **86 passed**, **1 warning** (`20.22s`); see below. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | 22 files already formatted. |
| `QT_QPA_PLATFORM=offscreen QT_SCALE_FACTOR=1.25 uv run pytest -q tests/test_ui.py -k 'loupe or canvas_nudges or actual_editor_coordinates'` | **6 passed** (`0.49s`). |
| Same focused scaling command with `QT_SCALE_FACTOR=1.5` | **6 passed** (`0.68s`). |
| Artificial-image editor screenshot | Mask, numbered handles, crosshair and 4× loupe visually inspected using Qt `offscreen`. |

The full run reported `PytestUnraisableExceptionWarning` with `BufferError: Existing
exports of data: object cannot be re-sized` while finalizing a `BytesIO` during
`test_inspector_rejects_stale_success_and_error_across_edit_replace_remove_and_close`.
An isolated rerun of that test with
`-W error::pytest.PytestUnraisableExceptionWarning` passed (1 test), without the warning.
Its cause remains unconfirmed; no warning suppression was added. Native display,
Windows/macOS, and hardware DPI behavior are not verified by offscreen scaling.
`gui_smoke.py` was not rerun for `T-04`.

Previous `T-03` verification (2026-11-27):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_ui.py` | **26 passed** (`17.39s`), Qt `offscreen`. |
| `uv run pytest -q` | **76 passed** (`22.15s`), Qt `offscreen` (includes the 3 new `T-03` tests in `tests/test_ui.py`). |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | 22 files already formatted. |

`gui_smoke.py` was not rerun for `T-03`; its latest recorded run remains from `T-19` on 2026-11-27.

Previous `T-02` verification checks (2026-11-27, commit `d536c85`):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_ui.py` | **23 passed** (`14.19s`), Qt `offscreen`. |
| `uv run pytest -q` | **73 passed** (`19.57s`), Qt `offscreen`. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | 22 files already formatted. |

Previous post-`051d9b5` review-fix checks (2026-11-27, commit `9f2fd30`):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q` | **70 passed** (`18.01s`), Qt `offscreen` (includes the 5 new regression tests in `tests/test_model.py` and `tests/test_ui.py`). |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | 20 files already formatted. |

Previous `T-20` baseline checks (2026-11-27, commit `051d9b5`):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q tests/test_model.py tests/test_ui.py` | **24 passed** (`10.67s`), Qt `offscreen`. |
| `uv run pytest -q` | **65 passed** (`15.39s`), including 16 Qt `offscreen` UI tests and 8 `model.py` tests. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | 20 files already formatted. |

Historical **2026-11-26** `0.1.0` baseline checks (not rerun for `T-20`):

| Check | Result and scope |
| --- | --- |
| `uv run pytest -q` | **32 passed**, final full run after fixes. Includes Qt offscreen UI tests. |
| `uv run ruff check src tests scripts` | All checks passed. |
| `uv run ruff format --check src tests scripts` | 16 files already formatted. |
| `QT_QPA_PLATFORM=wayland uv run pytest -q tests/test_ui.py` | **3 passed** during GUI verification. Later test additions were included in the full offscreen run above. |
| `QT_QPA_PLATFORM=wayland uv run python scripts/gui_smoke.py` | Passed: two-page PDF → side assignment → corner correction → A4 → PDF and PNG. Window screenshots were visually inspected. |
| `timeout 3s uv run --offline cardprint` | Application started without error output; terminated by timeout (exit code 124), not a normal application exit. |

Verification environment: Linux / WSLg, Python **3.14.2**, Wayland display backend.
Dependencies and code target Python 3.12+. That original iteration did not include
separate Python 3.12, Windows or macOS runs; subsequent review evidence is recorded
below. Native Windows/macOS support must not be described as verified.

Subsequent read-only review on 2026-11-26 also ran the unchanged baseline under
Linux / Python **3.12.14** / Qt **offscreen**: 32 tests passed, Ruff and format
checks passed, and the GUI smoke scenario exported PDF/PNG with screenshots
inspected. This does not verify native Windows/macOS, a real display on that
Python version, or physical printing. These remain historical implementation
checks, not test runs for the 2026-11-27 documentation revision.

An attempted Qt launch using X11 (`xcb`) failed in this environment because
`libxcb-*` and `libxkbcommon-x11` system libraries were missing. Wayland worked,
and normal application startup accounts for its availability. X11 dependency
installation commands are documented in the [README](../README.md).

Tests cover coordinate transforms and actual Qt corner dragging, quadrilateral
validity, perspective, rotations, EXIF, transparency, import errors, A4 and both
card dimensions in a single-page PDF, preservation of embedded image pixels, white
background, PNG at 300 DPI, original preservation, overwrite cancellation, and
staging-file cleanup. Printing on a physical printer has not been tested.

Smoke screenshots and exports live in ignored `artifacts/`; the last visually
inspected set from this session is `artifacts/gui-7xslp90r/`. These files may be
absent in another checkout. The code and reproducible commands are authoritative;
local artifacts are supplementary evidence.

## Limitations and potential follow-up work

These describe the first version's boundaries, **not an approved implementation plan**:

- Automatic detection may include a shadow or surrounding background. Review and
  manual correction are required; shadows inside the selected card are intentionally retained.
- PDFs are rasterized at 300 DPI; vector text is not preserved as vectors.
  Ordinary Mode 1 import requires an unencrypted PDF; project restoration can
  reauthenticate an encrypted reference. Mode 2 has separate password/encryption
  support. Images, rendered pages, and results are limited to 80 megapixels.
- An arbitrary quadrilateral's aspect ratio is estimated from its edge lengths;
  the true aspect ratio is not automatically recovered from a perspective photo.
- Parametric Undo/Redo is implemented for CardPrint Mode (50 steps / 256 MiB
  history-only budget); Mode 1 session save/restore is implemented in `.cardprint`.
  Direct 100%-scale printing (`Ctrl+P`) is implemented using software Qt tests and
  the Qt PDF paint device, while physical ruler/printer calibration and native
  platform print dialogs remain unverified. PDF Editor project persistence remains
  unimplemented. Multiple card/source placement and multi-page output are implemented by T-15. Reset to original and opening exports are available.
- No specialized ICC/CMYK color management. The working representation is RGB.
- Geometry supports front/back plus additional stable slots on one or more A4
  sheets. Single-card export remains available; page/card counts are shown explicitly.
- All PDF thumbnails and active cards remain in memory. There is no streaming
  processing of huge PDFs, cancellation of running tasks, or measured peak-memory profile.
- On filesystems without hard links, the export fallback protects existing files
  but does not publish a new file atomically. A process crash can leave a staging
  file; ordinary errors trigger cleanup.
- No verified installers or standalone executables for end users. The supported
  launch method is currently Python + uv.

At handoff, no required implementation step or mandatory background job remains
unfinished. The next functional task should come from a new user request. Do not
automatically start implementing the limitations listed above.

## Resuming work

1. Read [AGENTS.md](../AGENTS.md) and the [architecture](ARCHITECTURE.md).
2. Run `uv sync --dev`, then `uv run cardprint` if manual inspection is needed.
3. Generate artificial inputs with `uv run python scripts/make_demo.py`.
   Reusing the same output directory does not overwrite files; use a new directory.
4. Find the relevant layer in the architecture table. Change the model/processing
   first, then connect the UI, preserving shared geometry and task freshness checks.
5. Run appropriate targeted tests, then the full suite when changing code.
6. Update this document with the outcome, checks actually performed, and remaining work.

## Design Review — 2026-11-27

Reviewed the newly added roadmap against baseline `38c8969`, the current source,
official PyMuPDF documentation, and the installed/locked PyMuPDF `1.28.2` API.
Only documentation changed; no roadmap feature or baseline fix was implemented.

- Added reliability tasks for draft-selection export/inspector freshness (`T-18`),
  a supported PDF worker process with bounded queues/caches (`T-19`), and shared
  safe-save/original/source guards (`T-21`). The current two-thread pool still
  permits PyMuPDF work in threads; the process boundary is **planned**, and no
  concurrency crash is claimed to have been reproduced.
- Added dirty-workspace/loss guards (`T-20`), memory-aware Undo requirements,
  contextual controls and keyboard/high-DPI criteria. Separated contour detection
  (`T-22`) from direct printing. Existing task IDs remain stable; all 22 are `TODO`.
- Corrected unrotated PDF coordinate contracts, text anchors/fit/font resources,
  rotated-page fixtures, visual masking/signature limitations, forms/page-copy
  preservation and encryption policies. Removed unsupported fixed document sizes
  and claims that printer configuration guarantees physical output scale.
- Clarified staged-save fallback limits, source changes, project-file personal
  data/schema validation, and that a design review must not start implementation.

Review verification: inspected current source/lockfile, queried installed API
signatures/version, and checked Markdown links plus task IDs, statuses and
dependency consistency. Application tests and GUI smoke were **not rerun** for
this documentation-only change. Native Windows and physical printing remain
unverified. See [DESIGN.md](DESIGN.md) §10 for official references and
[TASKS.md](TASKS.md) for the revised order; `T-18` is the first ready
implementation task when implementation is requested.

## Latest documentation changes

2026-11-26: added root `AGENTS.md`, the architecture document, this status document,
and developer navigation in the README. Subsequently translated the agent/developer
documents into English at the user's request and recorded the language convention
in `AGENTS.md`. The user guide remains in Russian. Application code was unchanged;
implementation tests were not rerun for these documentation-only changes.

2026-11-26: added [DESIGN.md](DESIGN.md) (planned `v0.2+` design specification
covering UI/UX upgrades, dual-mode workspace, A4 text/watermarks, and full PDF
Editor mode) and [TASKS.md](TASKS.md) (17 atomic tasks `T-01`–`T-17` with an
execution protocol for one-task-per-run delivery), and cross-linked them from
[AGENTS.md](../AGENTS.md). All planned features remain `TODO`; application code
was unchanged and implementation tests were not rerun for these documentation-only
changes.
