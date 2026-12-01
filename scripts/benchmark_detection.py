"""Reproducible artificial benchmark comparing baseline vs. current contour detection."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from typing import Callable

import cv2
import numpy as np

from cardprint.geometry import Quad, validate_quad
from cardprint.imaging import detect_quad

ACCURATE_ERROR_THRESHOLD_PX = 15.0


@dataclass(frozen=True)
class DetectionFixture:
    name: str
    category: str
    image: np.ndarray
    expected_quad: Quad | None


@dataclass(frozen=True)
class CategoryMetrics:
    category: str
    total: int
    detected: int
    accurate: int
    mean_error_px: float | None
    max_error_px: float | None
    abstention_rate: float
    false_positive_rate: float | None
    mean_ms: float


def baseline_detect_quad(image: np.ndarray) -> Quad | None:
    """Exact pre-T-22 contour detector preserved for reproducible baseline comparison."""
    height, width = image.shape[:2]
    scale = min(1.0, 1200 / max(width, height))
    small = cv2.resize(image, (max(1, round(width * scale)), max(1, round(height * scale))))
    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 40, 140)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    area = small.shape[0] * small.shape[1]
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        if not 0.05 * area < cv2.contourArea(contour) < 0.995 * area:
            continue
        poly = cv2.approxPolyDP(contour, 0.025 * cv2.arcLength(contour, True), True)
        if len(poly) != 4 or not cv2.isContourConvex(poly):
            continue
        points = poly.reshape(4, 2).astype(float)
        center = points.mean(axis=0)
        points = points[np.argsort(np.arctan2(points[:, 1] - center[1], points[:, 0] - center[0]))]
        points = np.roll(points, -int(np.argmin(points.sum(axis=1))), axis=0)
        points[:, 0] *= width / small.shape[1]
        points[:, 1] *= height / small.shape[0]
        points[:, 0] = np.clip(points[:, 0], 0, width - 1)
        points[:, 1] = np.clip(points[:, 1], 0, height - 1)
        try:
            return validate_quad(points, width, height)
        except ValueError:
            continue
    return None


def _order_quad_array(quad: Quad) -> np.ndarray:
    pts = np.asarray(quad, dtype=float).reshape(4, 2)
    center = pts.mean(axis=0)
    pts = pts[np.argsort(np.arctan2(pts[:, 1] - center[1], pts[:, 0] - center[0]))]
    return np.roll(pts, -int(np.argmin(pts.sum(axis=1))), axis=0)


def max_corner_error(predicted: Quad, expected: Quad) -> float:
    p = _order_quad_array(predicted)
    e = _order_quad_array(expected)
    best = float("inf")
    for shift in range(4):
        rolled = np.roll(p, shift, axis=0)
        err = float(np.max(np.linalg.norm(rolled - e, axis=1)))
        if err < best:
            best = err
    return best


def _rounded_card_mask(
    height: int,
    width: int,
    quad: Quad,
    *,
    corner_frac: float = 0.06,
) -> np.ndarray:
    card_w, card_h = 340, 214
    card_mask = np.zeros((card_h, card_w), dtype=np.uint8)
    radius = max(1, round(min(card_w, card_h) * corner_frac))
    if corner_frac <= 0.0:
        card_mask[:, :] = 255
    else:
        cv2.rectangle(card_mask, (radius, 0), (card_w - 1 - radius, card_h - 1), 255, -1)
        cv2.rectangle(card_mask, (0, radius), (card_w - 1, card_h - 1 - radius), 255, -1)
        for cx, cy in (
            (radius, radius),
            (card_w - 1 - radius, radius),
            (card_w - 1 - radius, card_h - 1 - radius),
            (radius, card_h - 1 - radius),
        ):
            cv2.circle(card_mask, (cx, cy), radius, 255, -1)
    src = np.float32([[0, 0], [card_w - 1, 0], [card_w - 1, card_h - 1], [0, card_h - 1]])
    dst = np.float32(_order_quad_array(quad))
    mat = cv2.getPerspectiveTransform(src, dst)
    return cv2.warpPerspective(card_mask, mat, (width, height), flags=cv2.INTER_LINEAR)


def _draw_artificial_card_content(
    canvas: np.ndarray,
    quad: Quad,
    *,
    fill_rgb: tuple[int, int, int],
    photo_rgb: tuple[int, int, int] = (58, 92, 138),
    text_rgb: tuple[int, int, int] = (45, 52, 64),
    inner_border_rgb: tuple[int, int, int] | None = None,
    corner_frac: float = 0.04,
) -> np.ndarray:
    h, w = canvas.shape[:2]
    card_w, card_h = 340, 214
    card_img = np.full((card_h, card_w, 3), fill_rgb, dtype=np.uint8)
    if inner_border_rgb is not None:
        cv2.rectangle(card_img, (18, 18), (card_w - 19, card_h - 19), inner_border_rgb, 3)
    # High-contrast synthetic photo rectangle + text bars inside card.
    cv2.rectangle(card_img, (24, 48), (108, 168), photo_rgb, -1)
    for idx, bar_w in enumerate((160, 135, 175, 115)):
        y0 = 56 + idx * 28
        cv2.rectangle(card_img, (128, y0), (128 + bar_w, y0 + 12), text_rgb, -1)
    src = np.float32([[0, 0], [card_w - 1, 0], [card_w - 1, card_h - 1], [0, card_h - 1]])
    dst = np.float32(_order_quad_array(quad))
    mat = cv2.getPerspectiveTransform(src, dst)
    warped_card = cv2.warpPerspective(card_img, mat, (w, h), flags=cv2.INTER_LINEAR)
    mask = _rounded_card_mask(h, w, quad, corner_frac=corner_frac).astype(np.float32) / 255.0
    alpha = mask[..., None]
    out = canvas.astype(np.float32) * (1.0 - alpha) + warped_card.astype(np.float32) * alpha
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def _apply_cast_shadow(
    img: np.ndarray,
    quad: Quad,
    *,
    shift_xy: tuple[int, int] = (14, 16),
    strength: float = 0.45,
) -> np.ndarray:
    h, w = img.shape[:2]
    mask = _rounded_card_mask(h, w, quad, corner_frac=0.04)
    sx, sy = shift_xy
    mat = np.float32([[1, 0, sx], [0, 1, sy]])
    shifted = cv2.warpAffine(mask, mat, (w, h))
    shadow_only = cv2.bitwise_and(shifted, cv2.bitwise_not(mask))
    soft = cv2.GaussianBlur(shadow_only.astype(np.float32) / 255.0, (25, 25), 8.0)
    factor = 1.0 - strength * soft[..., None]
    return np.clip(np.rint(img.astype(np.float32) * factor), 0, 255).astype(np.uint8)


def _apply_lighting_gradient(
    img: np.ndarray,
    *,
    x_coeff: float,
    y_coeff: float,
    base: float,
) -> np.ndarray:
    h, w = img.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    gain = base + x_coeff * (xx / max(1, w - 1) - 0.5) + y_coeff * (yy / max(1, h - 1) - 0.5)
    return np.clip(np.rint(img.astype(np.float32) * gain[..., None]), 0, 255).astype(np.uint8)


def _wood_texture(
    h: int, w: int, rng: np.random.Generator, base_rgb: tuple[int, int, int]
) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    grain = (
        16.0 * np.sin(yy * 0.085 + 2.4 * np.sin(xx * 0.015))
        + 8.0 * np.sin(yy * 0.23 + xx * 0.008)
        + rng.normal(0.0, 5.0, size=(h, w))
    )
    bg = np.empty((h, w, 3), dtype=np.float32)
    for ch, val in enumerate(base_rgb):
        bg[:, :, ch] = val + grain * (0.95 - ch * 0.12)
    return np.clip(np.rint(bg), 0, 255).astype(np.uint8)


def _fabric_texture(
    h: int, w: int, rng: np.random.Generator, base_rgb: tuple[int, int, int]
) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    weave = 11.0 * np.sin(xx * 0.55) + 11.0 * np.sin(yy * 0.55) + rng.normal(0.0, 4.5, size=(h, w))
    bg = np.full((h, w, 3), base_rgb, dtype=np.float32) + weave[..., None]
    return np.clip(np.rint(bg), 0, 255).astype(np.uint8)


def _granite_texture(
    h: int, w: int, rng: np.random.Generator, base_rgb: tuple[int, int, int]
) -> np.ndarray:
    coarse = cv2.GaussianBlur(rng.normal(0.0, 24.0, size=(h // 4, w // 4)), (5, 5), 1.5)
    up = cv2.resize(coarse, (w, h), interpolation=cv2.INTER_LINEAR)
    fine = rng.normal(0.0, 9.0, size=(h, w))
    bg = np.full((h, w, 3), base_rgb, dtype=np.float32) + (up + fine)[..., None]
    return np.clip(np.rint(bg), 0, 255).astype(np.uint8)


def _freeze(img: np.ndarray) -> np.ndarray:
    out = np.ascontiguousarray(img, dtype=np.uint8)
    out.flags.writeable = False
    return out


def build_benchmark_fixtures() -> tuple[DetectionFixture, ...]:
    """Return 30 deterministic artificial fixtures across 6 categories."""
    rng = np.random.default_rng(20261201)
    fixtures: list[DetectionFixture] = []

    # 1. Clean (4 positives)
    q1: Quad = ((140.0, 120.0), (740.0, 95.0), (775.0, 490.0), (110.0, 470.0))
    bg = np.full((620, 900, 3), (38, 44, 54), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "clean_dark_desk",
            "clean",
            _freeze(_draw_artificial_card_content(bg, q1, fill_rgb=(236, 238, 242))),
            q1,
        )
    )

    q2: Quad = ((180.0, 140.0), (735.0, 160.0), (710.0, 515.0), (160.0, 495.0))
    bg = np.full((660, 920, 3), (238, 236, 230), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "clean_colored_on_light",
            "clean",
            _freeze(
                _draw_artificial_card_content(
                    bg,
                    q2,
                    fill_rgb=(70, 118, 170),
                    photo_rgb=(220, 180, 90),
                    text_rgb=(235, 240, 245),
                )
            ),
            q2,
        )
    )

    q3: Quad = ((260.0, 90.0), (610.0, 105.0), (595.0, 650.0), (240.0, 635.0))
    bg = np.full((750, 860, 3), (52, 56, 62), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "clean_portrait_rounded",
            "clean",
            _freeze(
                _draw_artificial_card_content(
                    bg,
                    q3,
                    fill_rgb=(230, 224, 212),
                    inner_border_rgb=(135, 145, 160),
                    corner_frac=0.08,
                )
            ),
            q3,
        )
    )

    q4: Quad = ((190.0, 130.0), (880.0, 185.0), (960.0, 560.0), (120.0, 520.0))
    bg = np.full((700, 1080, 3), (45, 62, 50), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "clean_perspective_tilt",
            "clean",
            _freeze(_draw_artificial_card_content(bg, q4, fill_rgb=(244, 242, 236))),
            q4,
        )
    )

    # 2. Low-contrast (5 positives)
    q_lc1: Quad = ((160.0, 130.0), (745.0, 120.0), (760.0, 495.0), (145.0, 505.0))
    bg = np.full((640, 920, 3), (235, 235, 232), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "low_contrast_pale_on_offwhite",
            "low_contrast",
            _freeze(
                _draw_artificial_card_content(
                    bg,
                    q_lc1,
                    fill_rgb=(215, 214, 212),
                    photo_rgb=(170, 178, 188),
                    text_rgb=(120, 126, 134),
                )
            ),
            q_lc1,
        )
    )

    q_lc2: Quad = ((180.0, 120.0), (760.0, 150.0), (735.0, 515.0), (155.0, 490.0))
    bg = np.full((640, 920, 3), (176, 190, 206), dtype=np.uint8)  # equal luminance ~188
    fixtures.append(
        DetectionFixture(
            "low_contrast_chromatic_isoluminant",
            "low_contrast",
            _freeze(
                _draw_artificial_card_content(
                    bg,
                    q_lc2,
                    fill_rgb=(206, 184, 154),
                    photo_rgb=(95, 118, 148),
                    text_rgb=(85, 76, 68),
                )
            ),
            q_lc2,
        )
    )

    q_lc3: Quad = ((150.0, 115.0), (740.0, 135.0), (725.0, 495.0), (135.0, 480.0))
    bg = np.full((620, 900, 3), (44, 47, 52), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "low_contrast_dark_on_charcoal",
            "low_contrast",
            _freeze(
                _draw_artificial_card_content(
                    bg,
                    q_lc3,
                    fill_rgb=(58, 66, 80),
                    photo_rgb=(120, 138, 160),
                    text_rgb=(165, 175, 185),
                )
            ),
            q_lc3,
        )
    )

    q_lc4: Quad = ((175.0, 125.0), (775.0, 115.0), (790.0, 500.0), (165.0, 510.0))
    bg = np.full((640, 940, 3), (218, 210, 192), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "low_contrast_sage_on_beige",
            "low_contrast",
            _freeze(
                _draw_artificial_card_content(
                    bg,
                    q_lc4,
                    fill_rgb=(194, 212, 198),
                    photo_rgb=(92, 115, 98),
                    text_rgb=(75, 86, 78),
                )
            ),
            q_lc4,
        )
    )

    q_lc5: Quad = ((190.0, 135.0), (750.0, 145.0), (735.0, 505.0), (175.0, 495.0))
    bg = np.full((640, 940, 3), (222, 224, 226), dtype=np.uint8)
    fixtures.append(
        DetectionFixture(
            "low_contrast_rounded_strong_interior",
            "low_contrast",
            _freeze(
                _draw_artificial_card_content(
                    bg,
                    q_lc5,
                    fill_rgb=(203, 206, 210),
                    photo_rgb=(32, 48, 86),
                    text_rgb=(25, 25, 32),
                    inner_border_rgb=(110, 118, 130),
                    corner_frac=0.075,
                )
            ),
            q_lc5,
        )
    )

    # 3. Shadowed / uneven lighting (5 positives)
    q_sh1: Quad = ((165.0, 125.0), (745.0, 110.0), (770.0, 500.0), (145.0, 485.0))
    bg = np.full((620, 920, 3), (186, 180, 170), dtype=np.uint8)
    img = _draw_artificial_card_content(bg, q_sh1, fill_rgb=(218, 214, 206))
    img = _apply_lighting_gradient(img, x_coeff=0.65, y_coeff=0.40, base=0.82)
    fixtures.append(DetectionFixture("shadow_diag_gradient", "shadowed", _freeze(img), q_sh1))

    q_sh2: Quad = ((175.0, 115.0), (735.0, 135.0), (715.0, 495.0), (160.0, 480.0))
    bg = np.full((630, 900, 3), (202, 198, 192), dtype=np.uint8)
    img = _draw_artificial_card_content(bg, q_sh2, fill_rgb=(228, 226, 222))
    img = _apply_cast_shadow(img, q_sh2, shift_xy=(18, 22), strength=0.45)
    fixtures.append(DetectionFixture("shadow_soft_drop_shadow", "shadowed", _freeze(img), q_sh2))

    q_sh3: Quad = ((150.0, 120.0), (750.0, 115.0), (765.0, 505.0), (135.0, 495.0))
    bg = np.full((620, 920, 3), (174, 176, 182), dtype=np.uint8)
    img = _draw_artificial_card_content(bg, q_sh3, fill_rgb=(208, 210, 214))
    yy, xx = np.mgrid[0:620, 0:920].astype(np.float32)
    stripe = 1.0 - 0.45 * np.clip((xx * 0.65 + yy - 460.0) / 80.0, 0.0, 1.0)
    img = np.clip(np.rint(img.astype(np.float32) * stripe[..., None]), 0, 255).astype(np.uint8)
    fixtures.append(DetectionFixture("shadow_diagonal_band", "shadowed", _freeze(img), q_sh3))

    q_sh4: Quad = ((170.0, 130.0), (745.0, 140.0), (730.0, 500.0), (155.0, 490.0))
    bg = np.full((630, 910, 3), (188, 182, 172), dtype=np.uint8)
    img = _draw_artificial_card_content(bg, q_sh4, fill_rgb=(218, 216, 210))
    yy, xx = np.mgrid[0:630, 0:910].astype(np.float32)
    dist = np.hypot((xx - 455.0) / 455.0, (yy - 315.0) / 315.0)
    vig = np.clip(1.12 - 0.60 * (dist**1.6), 0.42, 1.12)
    img = np.clip(np.rint(img.astype(np.float32) * vig[..., None]), 0, 255).astype(np.uint8)
    fixtures.append(DetectionFixture("shadow_vignette", "shadowed", _freeze(img), q_sh4))

    q_sh5: Quad = ((180.0, 125.0), (755.0, 120.0), (775.0, 505.0), (165.0, 515.0))
    bg = np.full((640, 930, 3), (192, 188, 182), dtype=np.uint8)
    img = _draw_artificial_card_content(
        bg, q_sh5, fill_rgb=(220, 218, 212), inner_border_rgb=(70, 76, 88)
    )
    img = _apply_cast_shadow(img, q_sh5, shift_xy=(16, 18), strength=0.42)
    img = _apply_lighting_gradient(img, x_coeff=-0.45, y_coeff=0.35, base=0.88)
    fixtures.append(
        DetectionFixture("shadow_cast_plus_gradient_border", "shadowed", _freeze(img), q_sh5)
    )

    # 4. Textured backgrounds (5 positives)
    q_tx1: Quad = ((165.0, 130.0), (745.0, 115.0), (765.0, 495.0), (145.0, 480.0))
    bg = _wood_texture(620, 920, rng, (192, 174, 152))
    fixtures.append(
        DetectionFixture(
            "textured_wood_grain",
            "textured",
            _freeze(_draw_artificial_card_content(bg, q_tx1, fill_rgb=(226, 224, 218))),
            q_tx1,
        )
    )

    q_tx2: Quad = ((180.0, 125.0), (745.0, 145.0), (725.0, 505.0), (160.0, 485.0))
    bg = _fabric_texture(640, 920, rng, (190, 194, 198))
    fixtures.append(
        DetectionFixture(
            "textured_fabric_weave",
            "textured",
            _freeze(_draw_artificial_card_content(bg, q_tx2, fill_rgb=(224, 222, 216))),
            q_tx2,
        )
    )

    q_tx3: Quad = ((155.0, 120.0), (760.0, 130.0), (745.0, 510.0), (145.0, 495.0))
    bg = _granite_texture(630, 910, rng, (190, 188, 184))
    fixtures.append(
        DetectionFixture(
            "textured_granite_speckle",
            "textured",
            _freeze(_draw_artificial_card_content(bg, q_tx3, fill_rgb=(225, 226, 228))),
            q_tx3,
        )
    )

    q_tx4: Quad = ((185.0, 135.0), (755.0, 125.0), (770.0, 500.0), (170.0, 510.0))
    bg = np.full((640, 940, 3), (42, 96, 72), dtype=np.uint8)
    for gx in range(40, 940, 45):
        cv2.line(bg, (gx, 0), (gx, 639), (64, 126, 98), 1)
    for gy in range(40, 640, 45):
        cv2.line(bg, (0, gy), (939, gy), (64, 126, 98), 1)
    fixtures.append(
        DetectionFixture(
            "textured_cutting_mat_grid",
            "textured",
            _freeze(_draw_artificial_card_content(bg, q_tx4, fill_rgb=(234, 232, 226))),
            q_tx4,
        )
    )

    q_tx5: Quad = ((170.0, 125.0), (735.0, 140.0), (715.0, 495.0), (155.0, 480.0))
    bg = _wood_texture(630, 900, rng, (152, 118, 86))
    img = _draw_artificial_card_content(bg, q_tx5, fill_rgb=(226, 224, 218), corner_frac=0.075)
    img = _apply_cast_shadow(img, q_tx5, shift_xy=(15, 16), strength=0.38)
    fixtures.append(
        DetectionFixture("textured_wood_shadow_rounded", "textured", _freeze(img), q_tx5)
    )

    # 5. Distractor backgrounds (5 positives)
    q_ds1: Quad = ((260.0, 130.0), (790.0, 120.0), (805.0, 475.0), (245.0, 485.0))
    bg = np.full((620, 920, 3), (118, 114, 108), dtype=np.uint8)
    cv2.circle(bg, (125, 220), 75, (28, 32, 38), -1)
    cv2.rectangle(bg, (60, 430), (195, 555), (210, 200, 165), -1)
    fixtures.append(
        DetectionFixture(
            "distractor_coaster_and_slip",
            "distractor",
            _freeze(_draw_artificial_card_content(bg, q_ds1, fill_rgb=(240, 240, 238))),
            q_ds1,
        )
    )

    q_ds2: Quad = ((150.0, 115.0), (675.0, 130.0), (660.0, 475.0), (135.0, 460.0))
    bg = np.full((640, 940, 3), (126, 120, 110), dtype=np.uint8)
    cv2.rectangle(bg, (740, 50), (885, 590), (205, 195, 175), -1)
    for ty in range(80, 560, 24):
        cv2.line(bg, (740, ty), (762, ty), (75, 75, 75), 2)
    fixtures.append(
        DetectionFixture(
            "distractor_ruler_edge",
            "distractor",
            _freeze(_draw_artificial_card_content(bg, q_ds2, fill_rgb=(238, 240, 244))),
            q_ds2,
        )
    )

    q_ds3: Quad = ((210.0, 145.0), (730.0, 135.0), (745.0, 480.0), (195.0, 490.0))
    bg = np.full((640, 940, 3), (105, 110, 116), dtype=np.uint8)
    for cx, cy, cr in ((90, 110, 36), (110, 520, 42), (835, 130, 38), (850, 500, 44)):
        cv2.circle(bg, (cx, cy), cr, (205, 185, 130), -1)
    cv2.rectangle(bg, (320, 25), (610, 62), (225, 220, 200), -1)
    fixtures.append(
        DetectionFixture(
            "distractor_coins_and_strip",
            "distractor",
            _freeze(_draw_artificial_card_content(bg, q_ds3, fill_rgb=(236, 238, 242))),
            q_ds3,
        )
    )

    q_ds4: Quad = ((180.0, 140.0), (745.0, 150.0), (730.0, 500.0), (165.0, 490.0))
    bg = np.full((640, 920, 3), (185, 175, 160), dtype=np.uint8)
    cv2.rectangle(bg, (16, 16), (904, 624), (58, 64, 72), -1)
    fixtures.append(
        DetectionFixture(
            "distractor_desk_mat_border",
            "distractor",
            _freeze(_draw_artificial_card_content(bg, q_ds4, fill_rgb=(235, 236, 240))),
            q_ds4,
        )
    )

    q_ds5: Quad = ((190.0, 125.0), (740.0, 135.0), (725.0, 490.0), (175.0, 480.0))
    bg = np.full((620, 920, 3), (78, 84, 92), dtype=np.uint8)
    bg[:, 480:] = (166, 152, 132)
    fixtures.append(
        DetectionFixture(
            "distractor_split_desk",
            "distractor",
            _freeze(_draw_artificial_card_content(bg, q_ds5, fill_rgb=(236, 236, 234))),
            q_ds5,
        )
    )

    # 6. Negative abstention cases (6 negatives, expected_quad=None)
    fixtures.append(
        DetectionFixture(
            "negative_blank_white",
            "negative",
            _freeze(np.full((600, 860, 3), 248, dtype=np.uint8)),
            None,
        )
    )

    fixtures.append(
        DetectionFixture(
            "negative_pure_wood_grain",
            "negative",
            _freeze(_wood_texture(600, 860, rng, (136, 102, 72))),
            None,
        )
    )

    noise_grad = _apply_lighting_gradient(
        _granite_texture(600, 860, rng, (140, 140, 140)),
        x_coeff=0.45,
        y_coeff=-0.30,
        base=0.95,
    )
    fixtures.append(
        DetectionFixture("negative_granite_gradient", "negative", _freeze(noise_grad), None)
    )

    shapes_only = np.full((600, 860, 3), (232, 232, 232), dtype=np.uint8)
    cv2.circle(shapes_only, (240, 290), 115, (55, 85, 130), -1)
    cv2.fillConvexPoly(shapes_only, np.array([[500, 140], [720, 260], [540, 430]]), (120, 75, 65))
    cv2.rectangle(shapes_only, (120, 505), (760, 542), (70, 75, 80), -1)
    fixtures.append(
        DetectionFixture("negative_non_card_shapes", "negative", _freeze(shapes_only), None)
    )

    yy, xx = np.mgrid[0:600, 0:860].astype(np.float32)
    spot = 185.0 * np.exp(-(((xx - 430.0) / 260.0) ** 2 + ((yy - 300.0) / 200.0) ** 2)) + 45.0
    spot_rgb = np.repeat(np.clip(np.rint(spot), 0, 255).astype(np.uint8)[..., None], 3, axis=2)
    fixtures.append(
        DetectionFixture("negative_smooth_spotlight", "negative", _freeze(spot_rgb), None)
    )

    blotches = rng.normal(195.0, 22.0, size=(30, 43, 3)).astype(np.float32)
    cloudy = cv2.GaussianBlur(
        cv2.resize(blotches, (860, 600), interpolation=cv2.INTER_CUBIC), (35, 35), 12
    )
    fixtures.append(
        DetectionFixture(
            "negative_faint_cloudy_blotches",
            "negative",
            _freeze(np.clip(np.rint(cloudy), 0, 255).astype(np.uint8)),
            None,
        )
    )

    return tuple(fixtures)


def evaluate_detector(
    name: str,
    detector: Callable[[np.ndarray], Quad | None],
    fixtures: tuple[DetectionFixture, ...],
) -> tuple[list[CategoryMetrics], CategoryMetrics]:
    by_cat: dict[str, list[DetectionFixture]] = {}
    for fx in fixtures:
        by_cat.setdefault(fx.category, []).append(fx)

    rows: list[CategoryMetrics] = []
    all_pos_errors: list[float] = []
    all_times: list[float] = []
    tot_pos = tot_pos_det = tot_acc = tot_neg = tot_neg_fp = 0

    for cat, items in by_cat.items():
        pos_errors: list[float] = []
        times: list[float] = []
        pos_count = pos_det = acc = neg_count = neg_fp = 0
        for fx in items:
            before_writeable = fx.image.flags.writeable
            t0 = time.perf_counter()
            pred = detector(fx.image)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert fx.image.flags.writeable == before_writeable
            times.append(dt_ms)
            all_times.append(dt_ms)

            if fx.expected_quad is None:
                neg_count += 1
                tot_neg += 1
                if pred is not None:
                    neg_fp += 1
                    tot_neg_fp += 1
            else:
                pos_count += 1
                tot_pos += 1
                if pred is not None:
                    pos_det += 1
                    tot_pos_det += 1
                    err = max_corner_error(pred, fx.expected_quad)
                    pos_errors.append(err)
                    all_pos_errors.append(err)
                    if err <= ACCURATE_ERROR_THRESHOLD_PX:
                        acc += 1
                        tot_acc += 1

        if pos_count > 0:
            rows.append(
                CategoryMetrics(
                    category=cat,
                    total=pos_count,
                    detected=pos_det,
                    accurate=acc,
                    mean_error_px=statistics.mean(pos_errors) if pos_errors else None,
                    max_error_px=max(pos_errors) if pos_errors else None,
                    abstention_rate=(pos_count - pos_det) / pos_count,
                    false_positive_rate=None,
                    mean_ms=statistics.mean(times),
                )
            )
        else:
            rows.append(
                CategoryMetrics(
                    category=cat,
                    total=neg_count,
                    detected=neg_fp,
                    accurate=neg_count - neg_fp,
                    mean_error_px=None,
                    max_error_px=None,
                    abstention_rate=(neg_count - neg_fp) / neg_count,
                    false_positive_rate=neg_fp / neg_count,
                    mean_ms=statistics.mean(times),
                )
            )

    overall = CategoryMetrics(
        category="OVERALL",
        total=tot_pos + tot_neg,
        detected=tot_pos_det,
        accurate=tot_acc,
        mean_error_px=statistics.mean(all_pos_errors) if all_pos_errors else None,
        max_error_px=max(all_pos_errors) if all_pos_errors else None,
        abstention_rate=(tot_pos - tot_pos_det) / tot_pos if tot_pos else 0.0,
        false_positive_rate=tot_neg_fp / tot_neg if tot_neg else 0.0,
        mean_ms=statistics.mean(all_times) if all_times else 0.0,
    )
    return rows, overall


def _fmt_num(value: float | None, suffix: str = "") -> str:
    return "—" if value is None else f"{value:.2f}{suffix}"


def _print_report(
    label: str, rows: list[CategoryMetrics], overall: CategoryMetrics, pos_total: int
) -> None:
    print(f"\n=== {label} ===")
    print(
        f"{'Category':<14} {'N':>3} {'Acc/Det':>9} {'MeanErr':>9} {'MaxErr':>9} "
        f"{'Abstain':>8} {'NegFP':>7} {'MeanMs':>8}"
    )
    for r in rows:
        ratio = (
            f"{r.accurate}/{r.total}"
            if r.false_positive_rate is not None
            else f"{r.accurate}/{r.detected}"
        )
        print(
            f"{r.category:<14} {r.total:>3} {ratio:>9} {_fmt_num(r.mean_error_px, 'px'):>9} "
            f"{_fmt_num(r.max_error_px, 'px'):>9} {r.abstention_rate * 100:>7.1f}% "
            f"{_fmt_num(r.false_positive_rate * 100 if r.false_positive_rate is not None else None, '%'):>7} "
            f"{r.mean_ms:>7.1f}ms"
        )
    print(
        f"{'OVERALL':<14} {overall.total:>3} {f'{overall.accurate}/{pos_total}':>9} "
        f"{_fmt_num(overall.mean_error_px, 'px'):>9} {_fmt_num(overall.max_error_px, 'px'):>9} "
        f"{overall.abstention_rate * 100:>7.1f}% "
        f"{_fmt_num(overall.false_positive_rate * 100 if overall.false_positive_rate is not None else None, '%'):>7} "
        f"{overall.mean_ms:>7.1f}ms"
    )


def main() -> int:
    fixtures = build_benchmark_fixtures()
    pos_total = sum(1 for fx in fixtures if fx.expected_quad is not None)
    base_rows, base_overall = evaluate_detector("baseline", baseline_detect_quad, fixtures)
    cand_rows, cand_overall = evaluate_detector("candidate", detect_quad, fixtures)
    _print_report("Baseline (pre-T-22)", base_rows, base_overall, pos_total)
    _print_report("Candidate (imaging.detect_quad)", cand_rows, cand_overall, pos_total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
