"""Pure processing: never edit the source array, never enhance document content."""

import warnings
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

from .export import (
    OriginalGuard,
    SourceFingerprint,
    fingerprint_file,
    get_default_original_guard,
)
from .geometry import Quad, quad_size, validate_quad
from .pdf_worker import (
    DEFAULT_THUMBNAIL_BATCH_SIZE,
    MAX_PIXELS,
    PDF_DPI,
    PdfWorkerClient,
    get_default_pdf_worker,
)


@dataclass(frozen=True)
class Source:
    path: Path
    page: int | None
    thumbnail: Image.Image
    fingerprint: SourceFingerprint | None = None

    @property
    def label(self):
        prefix = f"Стр. {self.page + 1} · " if self.page is not None else ""
        return prefix + self.path.name


def _photo(path) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if image.width * image.height > MAX_PIXELS:
                    raise ValueError("Изображение слишком большое (более 80 мегапикселей).")
                image = ImageOps.exif_transpose(image)
                if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    white = Image.new("RGBA", rgba.size, "white")
                    return Image.alpha_composite(white, rgba).convert("RGB")
                return image.convert("RGB")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "Не удалось прочитать фотографию: файл повреждён или слишком велик."
        ) from exc


def discover_pdf_batches(
    path: str | Path,
    *,
    batch_size: int = DEFAULT_THUMBNAIL_BATCH_SIZE,
    worker: PdfWorkerClient | None = None,
    original_guard: OriginalGuard | None = None,
):
    """Yield ``(batch_sources, total_pages)`` tuples via the isolated PDF worker."""
    resolved = Path(path).resolve()
    if resolved.suffix.lower() != ".pdf":
        raise ValueError("Ожидался PDF-файл.")
    guard = original_guard if original_guard is not None else get_default_original_guard()
    guard.register(path)
    fp = fingerprint_file(resolved)
    guard.record_fingerprint(fp)
    client = worker or get_default_pdf_worker()
    info = client.inspect_pdf(resolved)
    for start in range(0, info.page_count, batch_size):
        batch = client.render_thumbnail_batch(resolved, start, count=batch_size)
        sources = [
            Source(resolved, page_idx, img.to_pil(), fingerprint=fp)
            for page_idx, img in batch.items
        ]
        yield sources, info.page_count


def discover(
    path: str | Path,
    *,
    worker: PdfWorkerClient | None = None,
    original_guard: OriginalGuard | None = None,
) -> list[Source]:
    resolved = Path(path).resolve()
    guard = original_guard if original_guard is not None else get_default_original_guard()
    if resolved.suffix.lower() == ".pdf":
        sources: list[Source] = []
        for batch_sources, _total in discover_pdf_batches(
            resolved, worker=worker, original_guard=guard
        ):
            sources.extend(batch_sources)
        return sources
    if resolved.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        raise ValueError("Поддерживаются только PDF, JPG, JPEG и PNG.")
    guard.register(path)
    fp = fingerprint_file(resolved)
    guard.record_fingerprint(fp)
    thumb = _photo(resolved)
    thumb.thumbnail((180, 140))
    return [Source(resolved, None, thumb, fingerprint=fp)]


def load_source(
    source: Source,
    *,
    worker: PdfWorkerClient | None = None,
    original_guard: OriginalGuard | None = None,
    allow_changed: bool = False,
) -> np.ndarray:
    guard = original_guard if original_guard is not None else get_default_original_guard()
    guard.register(source.path, fingerprint=source.fingerprint)
    if not allow_changed and source.fingerprint is not None:
        guard.validate_source(source.path, expected=source.fingerprint)
    if source.page is None:
        image = _photo(source.path)
        if min(image.size) < 4:
            raise ValueError("Изображение слишком маленькое для выделения карточки.")
        array = np.array(image, dtype=np.uint8)
        array.flags.writeable = False
        return array
    client = worker or get_default_pdf_worker()
    rendered = client.render_page(source.path, source.page, dpi=PDF_DPI)
    array = rendered.to_array()
    if min(array.shape[1], array.shape[0]) < 4:
        raise ValueError("Изображение слишком маленькое для выделения карточки.")
    return array


def rotated(source: np.ndarray, turns: int) -> np.ndarray:
    return np.ascontiguousarray(np.rot90(source, -(turns % 4)))


def full_quad(width: int, height: int) -> Quad:
    return ((0.0, 0.0), (width - 1.0, 0.0), (width - 1.0, height - 1.0), (0.0, height - 1.0))


def rotate_quad(points: Quad, old_height: int) -> Quad:
    # Clockwise rotation: the former BL becomes TL.
    moved = tuple((old_height - 1 - y, x) for x, y in points)
    return moved[3], moved[0], moved[1], moved[2]


def _order_quad_points(points: np.ndarray) -> np.ndarray:
    pts = np.asarray(points, dtype=float).reshape(4, 2)
    center = pts.mean(axis=0)
    pts = pts[np.argsort(np.arctan2(pts[:, 1] - center[1], pts[:, 0] - center[0]))]
    return np.roll(pts, -int(np.argmin(pts.sum(axis=1))), axis=0)


def _extract_quad_proposals(
    binary_or_edge_map: np.ndarray,
    img_area: float,
    *,
    epsilons: tuple[float, ...] = (0.015, 0.025, 0.04, 0.055),
) -> list[tuple[np.ndarray, float]]:
    """Extract top convex 4-vertex candidates and contour fill ratios from one detection map."""
    contours, _ = cv2.findContours(binary_or_edge_map, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    proposals: list[tuple[np.ndarray, float]] = []
    min_area = 0.125 * img_area
    max_area = 0.96 * img_area
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:8]:
        c_area = float(cv2.contourArea(contour))
        if not (min_area <= c_area <= max_area):
            continue
        hull = cv2.convexHull(contour)
        h_area = float(cv2.contourArea(hull))
        for shape, base_area in ((contour, c_area), (hull, h_area)):
            peri = float(cv2.arcLength(shape, True))
            if peri <= 0:
                continue
            for eps in epsilons:
                poly = cv2.approxPolyDP(shape, eps * peri, True)
                if len(poly) != 4 or not cv2.isContourConvex(poly):
                    continue
                pts = _order_quad_points(poly.reshape(4, 2))
                poly_area = float(cv2.contourArea(pts.astype(np.float32)))
                if poly_area <= 0:
                    continue
                fill_ratio = min(1.0, base_area / poly_area)
                if fill_ratio >= 0.72:
                    proposals.append((pts, fill_ratio))
                    break

        rect = cv2.minAreaRect(contour)
        rw, rh = rect[1]
        rect_area = float(rw * rh)
        if rect_area > 0 and (c_area / rect_area) >= 0.88:
            box = _order_quad_points(cv2.boxPoints(rect))
            proposals.append((box, min(1.0, c_area / rect_area)))
    return proposals


def _quad_geometry_metrics(
    pts: np.ndarray, small_w: int, small_h: int
) -> tuple[float, float, int] | None:
    """Validate convex quad proportions and return (area_ratio, angle_score, border_edges)."""
    img_area = float(small_w * small_h)
    poly_area = float(cv2.contourArea(pts.astype(np.float32)))
    area_ratio = poly_area / max(1.0, img_area)
    if not (0.13 <= area_ratio <= 0.96):
        return None
    if not cv2.isContourConvex(pts.astype(np.float32)):
        return None

    sides = np.array([np.linalg.norm(pts[(i + 1) % 4] - pts[i]) for i in range(4)], dtype=float)
    min_dim = float(min(small_w, small_h))
    if np.min(sides) < 0.10 * min_dim:
        return None
    w_ratio = min(sides[0], sides[2]) / max(1e-6, max(sides[0], sides[2]))
    h_ratio = min(sides[1], sides[3]) / max(1e-6, max(sides[1], sides[3]))
    if min(w_ratio, h_ratio) < 0.56:
        return None
    avg_w = 0.5 * (sides[0] + sides[2])
    avg_h = 0.5 * (sides[1] + sides[3])
    aspect = max(avg_w, avg_h) / max(1e-6, min(avg_w, avg_h))
    if aspect > 3.2:
        return None

    angles_deg: list[float] = []
    for i in range(4):
        v1 = pts[(i - 1) % 4] - pts[i]
        v2 = pts[(i + 1) % 4] - pts[i]
        denom = float(np.linalg.norm(v1) * np.linalg.norm(v2))
        if denom <= 1e-6:
            return None
        cos_a = float(np.clip(np.dot(v1, v2) / denom, -1.0, 1.0))
        deg = float(np.degrees(np.arccos(cos_a)))
        if not (48.0 <= deg <= 132.0):
            return None
        angles_deg.append(deg)

    border_edges = 0
    margin = 3.0
    for i in range(4):
        p0 = pts[i]
        p1 = pts[(i + 1) % 4]
        if (
            (p0[0] <= margin and p1[0] <= margin)
            or (p0[1] <= margin and p1[1] <= margin)
            or (p0[0] >= small_w - 1 - margin and p1[0] >= small_w - 1 - margin)
            or (p0[1] >= small_h - 1 - margin and p1[1] >= small_h - 1 - margin)
        ):
            border_edges += 1
    if border_edges >= 3:
        return None

    angle_dev = max(abs(a - 90.0) for a in angles_deg)
    angle_score = max(0.0, 1.0 - angle_dev / 45.0)
    return area_ratio, angle_score, border_edges


def _lab_distance(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    d = a - b
    return np.sqrt(d[..., 0] ** 2 + 1.8 * (d[..., 1] ** 2 + d[..., 2] ** 2))


def _boundary_support_score(
    pts: np.ndarray,
    edge_lab: np.ndarray,
    clean_lab: np.ndarray,
) -> tuple[float, float, float, float] | None:
    """Measure step-edge support, localization sharpness, and crispness across all 4 sides."""
    h, w = edge_lab.shape[:2]
    center = pts.mean(axis=0)
    ts = np.linspace(0.14, 0.86, 16)
    shifts = (-2.0, 0.0, 2.0)

    side_supports: list[float] = []
    side_sharpness: list[float] = []
    side_crispness: list[float] = []

    for i in range(4):
        p0 = pts[i]
        p1 = pts[(i + 1) % 4]
        edge = p1 - p0
        length = float(np.linalg.norm(edge))
        if length <= 1e-6:
            return None
        nx, ny = -edge[1] / length, edge[0] / length
        mid = 0.5 * (p0 + p1)
        if (center[0] - mid[0]) * nx + (center[1] - mid[1]) * ny > 0:
            nx, ny = -nx, -ny

        bx = p0[0] + edge[0] * ts
        by = p0[1] + edge[1] * ts

        def _sample(band_img: np.ndarray, off: float) -> np.ndarray:
            sx = np.clip(np.rint(bx + nx * off).astype(int), 0, w - 1)
            sy = np.clip(np.rint(by + ny * off).astype(int), 0, h - 1)
            return band_img[sy, sx]

        best_step = np.zeros(len(ts), dtype=np.float32)
        best_narrow = np.zeros(len(ts), dtype=np.float32)
        for s in shifts:
            st_wide = _lab_distance(
                _sample(clean_lab, s - 4.5),
                _sample(clean_lab, s + 4.5),
            )
            st_narrow = _lab_distance(
                _sample(clean_lab, s - 2.0),
                _sample(clean_lab, s + 2.0),
            )
            best_step = np.maximum(best_step, st_wide)
            best_narrow = np.maximum(best_narrow, st_narrow)

        jump_in = _lab_distance(_sample(edge_lab, -14.0), _sample(edge_lab, -6.0))
        jump_out = _lab_distance(_sample(edge_lab, 6.0), _sample(edge_lab, 14.0))
        min_flank = np.minimum(jump_in, jump_out)

        side_sup = float(np.mean(best_step >= 5.5))
        side_sharp = float(np.mean(best_step > np.maximum(5.0, 1.35 * min_flank)))
        crisp_ratio = float(np.median(best_narrow / np.maximum(4.0, best_step)))
        side_supports.append(side_sup)
        side_sharpness.append(side_sharp)
        side_crispness.append(min(1.0, crisp_ratio))

    min_sup = min(side_supports)
    mean_sup = sum(side_supports) / 4.0
    min_sharp = min(side_sharpness)
    mean_sharp = sum(side_sharpness) / 4.0
    min_crisp = min(side_crispness)
    mean_crisp = sum(side_crispness) / 4.0
    if min_sup < 0.50 or mean_sup < 0.70:
        return None
    if min_sharp < 0.35 or mean_sharp < 0.55:
        return None
    if min_crisp < 0.32:
        return None
    return min_sup, mean_sup, mean_sharp, mean_crisp


def detect_quad(image: np.ndarray) -> Quad | None:
    """Propose a document card quad via multi-strategy edge/Lab passes with abstention."""
    height, width = image.shape[:2]
    if min(width, height) < 16:
        return None
    scale = min(1.0, 640.0 / max(width, height))
    sw, sh = max(1, round(width * scale)), max(1, round(height * scale))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    small = cv2.resize(image, (sw, sh), interpolation=interp)
    img_area = float(sw * sh)

    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    lab = cv2.cvtColor(small, cv2.COLOR_RGB2Lab)
    l_ch, a_ch, b_ch = cv2.split(lab)

    clahe_l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(l_ch)
    smooth_gray = cv2.bilateralFilter(gray, 7, 45, 45)
    # Median + Gaussian smoothing suppresses weave/grain texture while keeping step borders crisp.
    clean_lab = cv2.GaussianBlur(cv2.medianBlur(lab, 5), (3, 3), 0).astype(np.float32)
    edge_lab = cv2.GaussianBlur(lab, (5, 5), 0).astype(np.float32)

    k3 = np.ones((3, 3), np.uint8)
    k5 = np.ones((5, 5), np.uint8)

    maps: list[np.ndarray] = [
        cv2.morphologyEx(cv2.Canny(smooth_gray, 35, 110), cv2.MORPH_CLOSE, k3),
        cv2.morphologyEx(cv2.Canny(smooth_gray, 14, 42), cv2.MORPH_CLOSE, k5),
        cv2.morphologyEx(cv2.Canny(clahe_l, 22, 72), cv2.MORPH_CLOSE, k5),
        cv2.morphologyEx(
            cv2.bitwise_or(
                cv2.Canny(cv2.GaussianBlur(a_ch, (5, 5), 0), 12, 36),
                cv2.Canny(cv2.GaussianBlur(b_ch, (5, 5), 0), 12, 36),
            ),
            cv2.MORPH_CLOSE,
            k5,
        ),
    ]

    # Chromatic/luminance Euclidean distance from robust outer-frame background median color.
    pad = max(3, min(10, min(sw, sh) // 32))
    border_pixels = np.concatenate(
        [
            clean_lab[:pad, :, :].reshape(-1, 3),
            clean_lab[-pad:, :, :].reshape(-1, 3),
            clean_lab[:, :pad, :].reshape(-1, 3),
            clean_lab[:, -pad:, :].reshape(-1, 3),
        ],
        axis=0,
    )
    bg_median = np.median(border_pixels, axis=0)
    dist_map = _lab_distance(clean_lab, bg_median)
    if float(np.percentile(dist_map, 95)) >= 10.0:
        dist_u8 = np.clip(dist_map * (255.0 / max(1.0, float(dist_map.max()))), 0, 255).astype(
            np.uint8
        )
        _, otsu_mask = cv2.threshold(dist_u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        otsu_mask = cv2.morphologyEx(otsu_mask, cv2.MORPH_CLOSE, k5)
        otsu_mask = cv2.morphologyEx(otsu_mask, cv2.MORPH_OPEN, k3)
        maps.append(otsu_mask)

    # Multi-scale adaptive luminance thresholding recovers cards across strong gradients/shadows.
    blur_l = cv2.medianBlur(l_ch, 5)
    for thresh_type in (cv2.THRESH_BINARY, cv2.THRESH_BINARY_INV):
        adp = cv2.adaptiveThreshold(blur_l, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, thresh_type, 31, 4)
        adp = cv2.morphologyEx(adp, cv2.MORPH_CLOSE, k5)
        adp = cv2.morphologyEx(adp, cv2.MORPH_OPEN, k3)
        maps.append(adp)

    # Also detect gradient magnitude contours directly from smoothed Lab (handles isoluminant/soft edges).
    sl, sa, sb = cv2.split(clean_lab)
    grad_l = cv2.morphologyEx(sl, cv2.MORPH_GRADIENT, k3)
    grad_c = np.maximum(
        cv2.morphologyEx(sa, cv2.MORPH_GRADIENT, k3),
        cv2.morphologyEx(sb, cv2.MORPH_GRADIENT, k3),
    )
    grad_combined = np.maximum(grad_l, 1.5 * grad_c)
    if float(np.max(grad_combined)) >= 8.0:
        grad_edge = cv2.morphologyEx(
            (grad_combined >= 7.0).astype(np.uint8) * 255, cv2.MORPH_CLOSE, k3
        )
        maps.append(grad_edge)

    raw_proposals: list[tuple[np.ndarray, float]] = []
    for det_map in maps:
        raw_proposals.extend(_extract_quad_proposals(det_map, img_area))

    if not raw_proposals:
        return None

    deduped: list[tuple[np.ndarray, float]] = []
    for pts, fill_ratio in raw_proposals:
        duplicate = False
        for idx, (kept_pts, kept_fill) in enumerate(deduped):
            if float(np.max(np.linalg.norm(pts - kept_pts, axis=1))) <= 7.0:
                duplicate = True
                if fill_ratio > kept_fill:
                    deduped[idx] = (pts, fill_ratio)
                break
        if not duplicate:
            deduped.append((pts, fill_ratio))

    scored: list[dict[str, object]] = []
    for pts, fill_ratio in deduped:
        geom = _quad_geometry_metrics(pts, sw, sh)
        if geom is None:
            continue
        area_ratio, angle_score, border_edges = geom
        support = _boundary_support_score(pts, edge_lab, clean_lab)
        if support is None:
            continue
        min_sup, mean_sup, mean_sharp, mean_crisp = support
        area_bonus = min(area_ratio, 0.72) * 0.40 - max(0.0, area_ratio - 0.84) * 5.0
        score = (
            mean_sup * 2.0
            + min_sup * 1.5
            + mean_sharp * 1.4
            + mean_crisp * 2.0
            + angle_score * 0.55
            + fill_ratio * 0.45
            + area_bonus
            - border_edges * 0.85
        )
        scored.append(
            {
                "pts": pts,
                "area": area_ratio,
                "min_sup": min_sup,
                "mean_sup": mean_sup,
                "mean_sharp": mean_sharp,
                "mean_crisp": mean_crisp,
                "border_edges": border_edges,
                "score": score,
            }
        )

    if not scored:
        return None

    scored.sort(key=lambda item: float(item["score"]), reverse=True)
    best = scored[0]

    # Resolve nested contours cleanly:
    # - Prefer enclosing card (<= 0.84 area) over internal photo/border boxes when crispness holds.
    # - Prefer internal card (0.14..0.80 area) over enclosing desk-mat frame (> 0.84 area).
    for _ in range(len(scored)):
        changed = False
        for cand in scored:
            if cand is best:
                continue
            cand_area = float(cand["area"])
            best_area = float(best["area"])
            if best_area > 0.84 and 0.14 <= cand_area <= 0.80 and float(cand["min_sup"]) >= 0.60:
                poly_best = best["pts"].astype(np.float32)  # type: ignore[union-attr]
                center_cand = tuple(np.mean(cand["pts"], axis=0).astype(float))  # type: ignore[arg-type]
                if cv2.pointPolygonTest(poly_best, center_cand, False) >= 0:
                    best = cand
                    changed = True
                    break
            elif (
                0.14 <= cand_area <= 0.84
                and cand_area > best_area * 1.15
                and int(cand["border_edges"]) <= 1
                and float(cand["min_sup"]) >= 0.55
                and (
                    best_area < 0.14
                    or (
                        float(cand["mean_sharp"]) >= float(best["mean_sharp"]) - 0.15
                        and float(cand["mean_crisp"]) >= 0.60
                    )
                )
            ):
                poly_cand = cand["pts"].astype(np.float32)  # type: ignore[union-attr]
                center_best = tuple(np.mean(best["pts"], axis=0).astype(float))  # type: ignore[arg-type]
                if cv2.pointPolygonTest(poly_cand, center_best, False) >= 0:
                    best = cand
                    changed = True
                    break
        if not changed:
            break

    points = np.array(best["pts"], dtype=float)
    points[:, 0] *= width / sw
    points[:, 1] *= height / sh
    points[:, 0] = np.clip(points[:, 0], 0.0, width - 1.0)
    points[:, 1] = np.clip(points[:, 1], 0.0, height - 1.0)
    try:
        return validate_quad(points, width, height)
    except ValueError:
        return None


def rectify(source: np.ndarray, turns: int, points: Quad) -> Image.Image:
    image = rotated(source, turns)
    points = validate_quad(points, image.shape[1], image.shape[0])
    width, height = quad_size(points)
    if width * height > MAX_PIXELS:
        raise ValueError("Результат слишком велик (более 80 мегапикселей).")
    matrix = cv2.getPerspectiveTransform(np.float32(points), np.float32(full_quad(width, height)))
    output = cv2.warpPerspective(
        image,
        matrix,
        (width, height),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    return Image.fromarray(output)


def round_corners(
    image: Image.Image, radius_mm: float, size_mm: tuple[float, float]
) -> Image.Image:
    """White only outside the rounded contour; preserve interior pixels exactly."""
    if radius_mm <= 0:
        return image
    w, h = image.size
    rx = min(w / 2, radius_mm / size_mm[0] * w)
    ry = min(h / 2, radius_mm / size_mm[1] * h)
    # Analytic ellipse coverage at pixel centres; bounded memory even for large images.
    corner_w, corner_h = int(np.ceil(rx)), int(np.ceil(ry))
    yy, xx = np.ogrid[:corner_h, :corner_w]
    distance = np.sqrt(((xx + 0.5 - rx) / rx) ** 2 + ((yy + 0.5 - ry) / ry) ** 2)
    alpha = np.clip((1 - distance) * min(rx, ry) + 0.5, 0, 1)[..., None]
    result = np.array(image)
    for sy, sx, mask in (
        (slice(0, corner_h), slice(0, corner_w), alpha),
        (slice(0, corner_h), slice(w - corner_w, w), alpha[:, ::-1]),
        (slice(h - corner_h, h), slice(0, corner_w), alpha[::-1]),
        (slice(h - corner_h, h), slice(w - corner_w, w), alpha[::-1, ::-1]),
    ):
        region = result[sy, sx]
        result[sy, sx] = np.rint(region * mask + 255 * (1 - mask)).astype(np.uint8)
    return Image.fromarray(result)
