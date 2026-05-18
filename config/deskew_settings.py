"""
config/deskew_settings.py
-------------------------
Pydantic-settings configuration for the receipt deskewing pre-processing step.

WHY A DEDICATED SETTINGS FILE (OPTION A OVER OPTION B):
    Following the single-responsibility principle, this file owns exactly one
    concern: "what are the tuning knobs for the deskewing algorithm, and what
    are their valid ranges?"  Merging these parameters into the existing
    Settings class in config/settings.py (Option B) would couple unrelated
    concerns — database URLs and API credentials alongside image-processing
    constants — making Settings grow into a god object as the application
    gains features.

    A dedicated file also means the deskewing module can be tested or tuned in
    isolation without loading database or credential settings.  Environment-
    variable overrides are self-documenting: every DESKEW_* variable maps
    directly to a parameter name in this file.

    The CONTEXT.md project roadmap explicitly planned this file at
    config/deskew_settings.py, confirming Option A as the intended design.

OVERRIDING VALUES PER ENVIRONMENT:
    Any parameter can be overridden without code changes by setting a
    DESKEW_-prefixed environment variable in the .env file or the host
    environment.  For example:

        DESKEW_TARGET_TILT=-2.0
        DESKEW_JPEG_QUALITY=85

    The pydantic-settings library resolves the .env file automatically using
    the same PROJECT_ROOT anchor as config/settings.py.
"""

import logging
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class DeskewSettings(BaseSettings):
    """
    Tuning parameters for the receipt deskewing algorithm.

    All parameters have sensible defaults validated against six real receipt
    images in sandbox-ocr-improvement.ipynb.  They can be overridden without
    code changes by setting DESKEW_* environment variables in .env.
    """

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        env_prefix="DESKEW_",
        case_sensitive=False,
        extra="ignore",
    )

    target_tilt: float = -1.5
    """
    Desired final tilt in degrees after deskewing.

    WHY NEGATIVE:
        A small negative value means the receipt's left column (item names)
        sits fractionally higher than its right column (prices).  This
        consistently improves coordinate-aware line reconstruction in
        ocr/layout.py: when the item name's Y midpoint is slightly above the
        price's Y midpoint, both words are still within the proximity threshold
        and are correctly merged onto one reconstructed line.  A perfectly
        vertical receipt (0°) also works, but real-world photographs rarely
        achieve true zero tilt, and -1.5° provides a small intentional bias
        that consistently outperformed 0° in the sandbox experiments across
        all six test receipts.

    VALID RANGE: approximately -5.0 to +5.0 degrees.
        Too positive: prices sit above item names, reversing the left-column
            grouping benefit and potentially causing line-reconstruction
            failures similar to the problem deskewing was designed to fix.
        Beyond ±5°: the rotation becomes visually noticeable and risks clipping
            corner content when the affine warp exposes the background fill.
    """

    morph_kernel_size: int = 25
    """
    Side length (pixels) of the square structuring element used for the
    morphological CLOSE and OPEN operations that clean the binary threshold mask.

    WHY MORPHOLOGICAL CLOSE + OPEN:
        After Otsu thresholding, the receipt area contains small dark gaps
        (printed text, fold shadows, wrinkled paper) and the background may
        contain small light blobs.  CLOSE (dilate then erode) fills the gaps
        inside the receipt silhouette into a solid white region.  OPEN (erode
        then dilate) removes small isolated noise blobs outside it.  Together
        they produce a clean, continuous white blob representing the receipt
        paper, which makes contour detection reliable across varying lighting
        conditions.

    VALID RANGE: 10 – 50 pixels (for typical smartphone photos of 2000–4000 px
    on the short side).
        Too small (< 10): text and shadow gaps inside the receipt silhouette
            survive → the contour is jagged or fragmented → corner detection
            fails or measures an inaccurate tilt.
        Too large (> 50): fine contour detail is eroded away, and objects
            near the receipt (a hand, table edge) may merge with the receipt
            silhouette → incorrect corners and a wrong tilt measurement.
        25 px was validated across all six sandbox receipts at resolutions
        around 2000–3000 px on the short side.
    """

    poly_epsilon: float = 0.02
    """
    Approximation precision for cv2.approxPolyDP, expressed as a fraction of
    the contour perimeter.  Controls how aggressively the receipt contour is
    simplified toward a polygon.

    WHY A FRACTION RATHER THAN ABSOLUTE PIXELS:
        The contour perimeter grows proportionally with image resolution.  A
        fixed-pixel epsilon would produce too many polygon vertices on high-
        resolution images and too few on low-resolution ones.  Expressing
        epsilon as a fraction of the perimeter keeps the approximation scale-
        invariant: the same value works correctly regardless of whether the
        input is a 1 MP thumbnail or a 16 MP RAW conversion.

    VALID RANGE: 0.01 – 0.05.
        Too small (< 0.01): the polygon retains many vertices; a slightly
            crumpled receipt edge produces 6–8 vertices instead of 4, forcing
            a fallback to cv2.minAreaRect on every image.
        Too large (> 0.05): vertices are collapsed aggressively; a receipt
            with a slight fold may reduce to 3 vertices and also force fallback.
        0.02 produced clean quadrilaterals across all six sandbox receipts.
    """

    min_rotation_deg: float = 0.05
    """
    Minimum absolute rotation to apply in degrees.  If the computed cv2 angle
    (target_tilt − measured_tilt) is smaller than this threshold, the original
    image bytes are returned unchanged (no-op).

    WHY A NO-OP THRESHOLD:
        cv2.warpAffine with INTER_CUBIC performs bicubic interpolation, which
        introduces sub-pixel resampling artefacts even for very small rotations.
        For a receipt that is already nearly at target_tilt, these artefacts
        (slight blur, JPEG re-encoding loss) outweigh any benefit from the
        correction.  Skipping the rotation preserves full original image quality
        for well-photographed receipts.

    VALID RANGE: 0.01 – 1.0 degrees.
        Too small (< 0.01): the guard is effectively disabled; even
            imperceptible sub-pixel rotations trigger an expensive warpAffine
            and a JPEG re-encode cycle.
        Too large (> 1.0): genuinely tilted receipts escape correction because
            the measured angle is rounded away.
        0.05° is the point below which human observers cannot detect the tilt
        difference, but above which resampling artefacts become measurable.
    """

    jpeg_quality: int = 95
    """
    JPEG quality factor (1–100) for re-encoding the deskewed image before
    passing it to the Vision API.

    WHY JPEG AND NOT PNG:
        Google Cloud Vision pricing for inline images is proportional to
        request payload size.  JPEG compresses receipt images to roughly
        10–20 % of their PNG size with negligible loss of text legibility at
        quality ≥ 85.  The Vision API performs its own internal enhancement,
        so the mild artefacts of JPEG 95 have no measurable effect on OCR
        accuracy for receipt text.

    VALID RANGE: 70 – 100.
        Below 70: block artefacts appear around text characters — particularly
            around fine details such as commas, decimal points, and small
            digits — and can degrade OCR accuracy.
        100: lossless JPEG; file sizes are 3–5× larger than quality 95 with
            no measurable OCR improvement.
        95 was chosen as the point that balances payload size and image
        fidelity for typical receipt resolutions of 2–5 MB originals.
    """


# ---------------------------------------------------------------------------
# Module-level singleton.
#
# WHY INSTANTIATE AT IMPORT TIME:
#     Following the same pattern as config/settings.py, one DeskewSettings
#     instance is created when the module is first imported.  This means:
#       1. Any .env misconfiguration (e.g. DESKEW_JPEG_QUALITY=not_a_number)
#          is surfaced immediately at startup, not silently at the first
#          deskew call deep into a batch run.
#       2. Importers receive a ready-to-use object (deskew_settings) without
#          needing to know the class name or instantiation details.
#
# Because every parameter has a safe default, this only fails when a .env
# override contains an invalid type — a misconfiguration that should be
# caught loudly rather than silently falling back to a default.
# ---------------------------------------------------------------------------
try:
    deskew_settings = DeskewSettings()
except Exception as exc:
    logger.error(
        "Failed to load deskew settings. Check your .env file. Error: %s", exc
    )
    raise
