"""
ocr/deskew.py
-------------
Receipt deskewing: detect the receipt's four corners, measure its tilt from
vertical, and rotate the image so the tilt lands at a configurable target
angle — all in memory, before the image is sent to Google Cloud Vision.

WHY THIS MODULE IS IN ocr/ (OPTION A OVER OPTION B):
    Deskewing is an OCR pre-processing concern.  Its sole purpose is to
    improve the quality of text that Google Cloud Vision extracts.  It runs
    immediately before the Vision API call (inside ocr/vision_client.py) and
    produces output that is of no interest outside the OCR pipeline.

    An alternative was a top-level preprocessing/ package (Option B), on the
    grounds that deskewing might later serve thumbnail generation or image
    quality checks.  This was rejected for two reasons:

      1. YAGNI — neither thumbnails nor quality checks exist today, and the
         project roadmap does not plan them.  Creating a new top-level package
         for a single module with a single consumer is premature abstraction.

      2. Cohesion — ocr/layout.py already provides another OCR-layer
         pre/post-processing step (coordinate-aware line reconstruction).
         Keeping both preprocessing steps alongside the Vision client they
         serve makes the ocr/ package self-contained: everything needed to
         turn an image into reliable text lives here.

    The project's own CONTEXT.md planned this file at ocr/deskew.py,
    confirming Option A as the intended design.

THIS MODULE'S SINGLE RESPONSIBILITY:
    Given image bytes, rotate the image so the receipt tilt reaches a target
    value.  This module knows nothing about the Vision API, parsers, or the
    database.  It accepts bytes in and returns a DeskewResult (bytes +
    metadata) out.

ALGORITHM OVERVIEW:
    1. Decode bytes to a BGR numpy array (cv2.imdecode — memory-only).
    2. Greyscale → Gaussian blur → Otsu threshold →
       morphological CLOSE → morphological OPEN.
       Produces a clean binary mask of the receipt silhouette.
    3. Find all external contours; take the largest by area (the receipt).
       Approximate as a quadrilateral via approxPolyDP; fall back to
       cv2.minAreaRect if the result is not exactly four vertices.
    4. Order the four corners as [TL, TR, BR, BL] using coordinate sums/diffs.
    5. Measure tilt as the average deviation-from-vertical of the left (TL→BL)
       and right (TR→BR) edges via arctan2(Δx, Δy).
    6. cv2_angle = target_tilt − measured_tilt.
    7. Skip rotation if |cv2_angle| < min_rotation_deg (no-op threshold).
    8. Apply cv2.warpAffine(INTER_CUBIC) with a white (255, 255, 255) border.
    9. Re-encode to JPEG bytes at the configured quality level.

GRACEFUL DEGRADATION:
    If corner detection fails at any point (no contours found, imdecode error,
    blurry image, receipt fills the entire frame), the module logs a WARNING
    and returns a DeskewResult with the original bytes unchanged and
    corners_found=False.  The pipeline continues without crashing.

SIGN CONVENTION — WHY cv2_angle = target_tilt − measured_tilt:
    cv2.getRotationMatrix2D uses image coordinates where the Y-axis points
    DOWN.  In this convention, a POSITIVE angle rotates the image CLOCKWISE.
    If a receipt leans 3° clockwise (measured_tilt = +3.0) and the target is
    -1.5°, we need to rotate counter-clockwise (CCW).  CCW in image
    coordinates means a NEGATIVE cv2 angle:

        cv2_angle = target_tilt − measured_tilt = -1.5 − 3.0 = -4.5°  (CCW ✓)

    The four cases the formula handles correctly:
        measured > 0              → cv2_angle very negative (large CCW)
        measured = 0              → cv2_angle = target_tilt (apply directly)
        target_tilt < measured < 0 → cv2_angle slightly negative (small CCW)
        measured < target_tilt    → cv2_angle positive (small CW back to target)

    This sign convention was identified and validated as correct during the
    sandbox-ocr-improvement.ipynb experiments; its absence was the root bug
    in the original prototype.
"""

import logging
import math
from dataclasses import dataclass

import cv2
import numpy as np

from config.deskew_settings import DeskewSettings

# ---------------------------------------------------------------------------
# Module-level logger.
# Using __name__ ("ocr.deskew") makes log lines immediately identifiable
# when multiple modules emit logs simultaneously during a batch run.
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# DeskewResult — the single output type of deskew_image().
#
# WHY A DATACLASS AND NOT A NAMEDTUPLE:
#     A dataclass is extensible (a new field can be added later without
#     breaking any call site that currently unpacks by position) and
#     self-documenting (field names are visible at the creation site).
#     See ocr/vision_client.py for the same reasoning applied to OcrResult.
#
# WHY corners_found IS AN EXPLICIT BOOLEAN:
#     Two distinct outcomes both produce cv2_angle_applied == 0.0:
#       (a) Corner detection failed → original bytes returned unchanged.
#       (b) Corners found but rotation was below min_rotation_deg → no-op.
#     A dedicated boolean makes these two cases unambiguous to any caller
#     or log reader without inspecting the other fields.
# ---------------------------------------------------------------------------
@dataclass
class DeskewResult:
    """
    The result of one deskewing operation on a single receipt image.

    Attributes:
        image_bytes:        JPEG bytes ready for the Vision API.
                            Equals the input bytes when deskewing was skipped
                            (either corners were not found or the computed
                            rotation was below the min_rotation_deg threshold).
        measured_tilt:      Detected tilt in degrees; positive = clockwise lean.
                            0.0 when corner detection failed.
        cv2_angle_applied:  Rotation applied in degrees using cv2's sign
                            convention (positive = clockwise in image coords).
                            0.0 when skipped for any reason.
        target_tilt:        The target_tilt setting that was active for this
                            call.  Stored here so the result is self-contained
                            for logging and debugging without re-reading config.
        corners_found:      False when corner detection failed and the original
                            image was returned as-is.  True even when the
                            rotation was skipped due to the min_rotation_deg
                            threshold — corners were found; rotation was not
                            required.
    """

    image_bytes: bytes
    measured_tilt: float
    cv2_angle_applied: float
    target_tilt: float
    corners_found: bool


# ---------------------------------------------------------------------------
# Private helpers.
#
# These functions implement individual algorithm steps.  They are intentionally
# narrow: each does exactly one thing and accepts only the data it needs.
# This makes them independently testable and keeps deskew_image() readable.
# ---------------------------------------------------------------------------

def _preprocess(image: np.ndarray, kernel_size: int) -> np.ndarray:
    """
    Convert a BGR receipt image to a clean binary mask of the receipt
    silhouette.

    Pipeline:
        greyscale → GaussianBlur(5×5) → Otsu threshold
        → morphological CLOSE → morphological OPEN

    WHY OTSU THRESHOLDING:
        Otsu's method automatically selects the optimal global threshold by
        maximising inter-class variance on the pixel intensity histogram.  The
        same code therefore works correctly on well-lit receipts (high contrast)
        and darker or over-exposed photographs without any per-image tuning.

    WHY CLOSE THEN OPEN (NOT OPEN THEN CLOSE):
        CLOSE (dilate then erode) fills small dark gaps within the receipt
        area — caused by printed text, fold shadows, and wrinkled paper — into
        a solid white region.  OPEN (erode then dilate) then removes small
        isolated noise blobs in the background.  Applying CLOSE first ensures
        the receipt silhouette is solid before OPEN can accidentally erode its
        edges.  Reversing the order would cause OPEN to first fragment the
        receipt boundary before CLOSE tries (and may fail) to repair it.

    Args:
        image:       BGR numpy array produced by cv2.imdecode.
        kernel_size: Side length (pixels) of the square structuring element.
                     Sourced from DeskewSettings.morph_kernel_size.

    Returns:
        Binary numpy array (dtype=uint8, values 0 or 255) where 255 represents
        the receipt silhouette and 0 represents background.
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    _, thresh = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    kernel = np.ones((kernel_size, kernel_size), np.uint8)
    closed = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel)
    opened = cv2.morphologyEx(closed, cv2.MORPH_OPEN, kernel)
    return opened


def _find_receipt_corners(
    binary_mask: np.ndarray,
    poly_epsilon: float,
) -> np.ndarray | None:
    """
    Locate the four corners of the receipt in the binary silhouette mask and
    return them ordered as [TL, TR, BR, BL].

    Strategy:
        1. Find all external contours in the binary mask.
        2. Select the largest by area — the receipt dominates the frame.
        3. Approximate the contour as a polygon via approxPolyDP, using
           epsilon = poly_epsilon × contour perimeter.
        4. If approxPolyDP yields exactly 4 vertices, use them directly.
           Otherwise fall back to cv2.minAreaRect + cv2.boxPoints, which
           always produces exactly 4 points for the minimum bounding rectangle.
        5. Order the four points as [TL, TR, BR, BL] by coordinate sums and
           differences.

    WHY PREFER approxPolyDP OVER minAreaRect:
        approxPolyDP follows the actual receipt boundary, so its four vertices
        correspond to the physical paper corners.  cv2.minAreaRect fits the
        smallest rotated rectangle around any contour shape, which may not
        align with the true corners if the receipt is slightly bent or if
        minor noise survived the morphological cleaning.  Preferring
        approxPolyDP when it yields a quad gives the most accurate tilt
        measurement; the minAreaRect fallback handles deeply folded receipts
        and cases where the receipt fills the entire frame with no clearly
        separated corners.

    CORNER ORDERING — WHY SUMS AND DIFFERENCES:
        For a receipt photographed approximately upright:
          TL has the smallest (x + y): closest to the image origin.
          BR has the largest  (x + y): farthest from the image origin.
          TR has the smallest (y − x): large x and small y makes y−x negative.
          BL has the largest  (y − x): small x and large y makes y−x positive.
        This ordering is robust to receipt rotation up to ±45° from vertical,
        which encompasses all realistic hand-held photographs.

    Args:
        binary_mask: Output of _preprocess(); uint8 array with receipt as 255.
        poly_epsilon: Fraction of contour perimeter for approxPolyDP epsilon.
                      Sourced from DeskewSettings.poly_epsilon.

    Returns:
        Float32 numpy array of shape (4, 2) in [TL, TR, BR, BL] order,
        or None if no contours were found in the mask.
    """
    contours, _ = cv2.findContours(
        binary_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
    )
    if not contours:
        return None

    largest = max(contours, key=cv2.contourArea)
    perimeter = cv2.arcLength(largest, True)
    approx = cv2.approxPolyDP(largest, poly_epsilon * perimeter, True)

    if len(approx) == 4:
        # approxPolyDP produced a clean quadrilateral — the four points
        # correspond to actual receipt paper corners.
        pts = approx.reshape(4, 2).astype(np.float32)
    else:
        # Fallback: minimum-area bounding rectangle.  This always produces
        # exactly 4 points even for complex or near-rectangular contours that
        # approxPolyDP cannot simplify to a quad.
        pts = cv2.boxPoints(cv2.minAreaRect(largest)).astype(np.float32)

    # ------------------------------------------------------------------
    # Order the four points as [TL, TR, BR, BL].
    #
    # coord_sums[i]  = pts[i, 0] + pts[i, 1]  (x + y)
    # coord_diffs[i] = pts[i, 1] - pts[i, 0]  (y − x, from np.diff axis=1)
    # ------------------------------------------------------------------
    coord_sums = pts.sum(axis=1)
    coord_diffs = np.diff(pts, axis=1).flatten()  # y − x for each point

    corners = np.zeros((4, 2), dtype=np.float32)
    corners[0] = pts[np.argmin(coord_sums)]   # TL: smallest x + y
    corners[1] = pts[np.argmin(coord_diffs)]  # TR: smallest y − x
    corners[2] = pts[np.argmax(coord_sums)]   # BR: largest  x + y
    corners[3] = pts[np.argmax(coord_diffs)]  # BL: largest  y − x

    return corners


def _measure_tilt(corners: np.ndarray) -> float:
    """
    Compute the receipt's tilt angle from the left (TL→BL) and right (TR→BR)
    vertical edges.

    WHY AVERAGE TWO EDGES:
        Using only the left or only the right edge would give a noisier
        estimate if one corner is detected with slightly less precision (e.g.
        due to a shadow or fold on one side of the receipt).  Averaging the
        two vertical edges cancels out independent per-corner measurement
        errors, producing a more stable tilt estimate — as validated across
        all six receipts in sandbox-ocr-improvement.ipynb.

    WHY arctan2(Δx, Δy) AND NOT arctan2(Δy, Δx):
        arctan2(Δx, Δy) measures the angle of a vector from the VERTICAL axis.
        A perfectly upright receipt edge has Δx = 0, Δy > 0, yielding 0°,
        which is the correct zero point for "deviation from vertical".
        The standard arctan2(Δy, Δx) measures from the horizontal axis and
        would require a 90° offset, introducing unnecessary complexity.

    SIGN CONVENTION:
        Positive = receipt leans clockwise in the image.
        Negative = receipt leans counter-clockwise.

    Args:
        corners: Float32 array of shape (4, 2) in [TL, TR, BR, BL] order,
                 as returned by _find_receipt_corners().

    Returns:
        Measured tilt in degrees.  Positive = clockwise lean.
    """
    tl, tr, br, bl = corners

    # arctan2(dx, dy): angle from the vertical for each edge.
    # Δx > 0 means the bottom of the edge is to the right of the top → CW tilt.
    left_angle = math.degrees(math.atan2(
        float(bl[0] - tl[0]),  # dx along TL→BL
        float(bl[1] - tl[1]),  # dy along TL→BL (always positive: BL is below TL)
    ))
    right_angle = math.degrees(math.atan2(
        float(br[0] - tr[0]),  # dx along TR→BR
        float(br[1] - tr[1]),  # dy along TR→BR (always positive: BR is below TR)
    ))

    return (left_angle + right_angle) / 2.0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def deskew_image(
    image_bytes: bytes,
    settings: DeskewSettings,
    *,
    source_label: str = "",
) -> DeskewResult:
    """
    Rotate a receipt image so its tilt reaches settings.target_tilt degrees.

    This is the module's single public entry point.  All inputs and outputs
    are in-memory bytes; nothing is read from or written to disk.

    Algorithm (nine steps, see module docstring for the full rationale):
        1. Decode image_bytes to a BGR numpy array via cv2.imdecode.
        2. Preprocess to a binary receipt silhouette mask.
        3. Detect the four receipt corners in the mask.
        4. Measure the current tilt from the left and right vertical edges.
        5. Compute cv2_angle = target_tilt − measured_tilt.
        6. Skip rotation if |cv2_angle| < settings.min_rotation_deg.
        7. Apply cv2.warpAffine with INTER_CUBIC and white-fill border.
        8. Re-encode to JPEG bytes at settings.jpeg_quality.

    Graceful degradation:
        If any step in corner detection fails (imdecode error, no contours,
        uniform background, receipt filling the entire frame), a WARNING is
        logged and the function returns a DeskewResult with the original
        image_bytes unchanged and corners_found=False.  The pipeline never
        crashes due to a deskewing failure.

    Args:
        image_bytes:   Raw bytes of the receipt image (JPEG or PNG).
                       These are the same bytes that vision_client.py reads
                       from disk in its Step 2 — the module never touches disk.
        settings:      DeskewSettings instance with algorithm parameters.
                       Pass the module-level singleton from
                       config.deskew_settings (deskew_settings) for normal use.
        source_label:  Optional string (e.g. the image filename) that is
                       included in log messages for traceability.  It has no
                       effect on behaviour and carries no path semantics —
                       it exists solely so that "[deskew] image_path=receipt.jpg"
                       style log lines can identify which image was being
                       processed without giving this module file-system access.

    Returns:
        DeskewResult with deskewed JPEG bytes and metadata.
        DeskewResult.image_bytes equals the input when rotation is skipped
        (corners not found or rotation below threshold).

    Example:
        >>> from config.deskew_settings import deskew_settings
        >>> raw_bytes = Path("data/receipts/receipt.jpg").read_bytes()
        >>> result = deskew_image(raw_bytes, deskew_settings, source_label="receipt.jpg")
        >>> print(f"Tilt: {result.measured_tilt:+.3f}°  Applied: {result.cv2_angle_applied:+.3f}°")
        Tilt: +2.137°  Applied: -3.637°
    """
    label = source_label or "<unknown>"

    # ------------------------------------------------------------------
    # Step 1: Decode the raw bytes into a BGR numpy array.
    #
    # WHY cv2.imdecode INSTEAD OF cv2.imread:
    #     This module operates memory-only.  The image bytes were already read
    #     from disk by vision_client.py (its Step 2).  Accepting bytes here
    #     means the module never has a file path, enforcing its "knows nothing
    #     about the file system" contract and making it straightforwardly
    #     testable: pass any bytes array, receive a DeskewResult.
    # ------------------------------------------------------------------
    buffer = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)

    if image is None:
        # imdecode returns None for corrupted or unrecognised image data.
        # Log a warning and fall back to the original bytes so the OCR
        # pipeline can still attempt to process the image as-is.
        logger.warning(
            "[deskew] Could not decode image bytes for '%s' — using original image",
            label,
        )
        return DeskewResult(
            image_bytes=image_bytes,
            measured_tilt=0.0,
            cv2_angle_applied=0.0,
            target_tilt=settings.target_tilt,
            corners_found=False,
        )

    # ------------------------------------------------------------------
    # Step 2: Pre-process to a binary receipt silhouette.
    # ------------------------------------------------------------------
    binary_mask = _preprocess(image, settings.morph_kernel_size)

    # ------------------------------------------------------------------
    # Step 3: Find the receipt corners in the binary mask.
    # ------------------------------------------------------------------
    corners = _find_receipt_corners(binary_mask, settings.poly_epsilon)

    if corners is None:
        logger.warning(
            "[deskew] Corner detection failed for '%s' — using original image",
            label,
        )
        return DeskewResult(
            image_bytes=image_bytes,
            measured_tilt=0.0,
            cv2_angle_applied=0.0,
            target_tilt=settings.target_tilt,
            corners_found=False,
        )

    # ------------------------------------------------------------------
    # Step 4: Measure the tilt from the two detected vertical edges.
    # ------------------------------------------------------------------
    measured_tilt = _measure_tilt(corners)

    # ------------------------------------------------------------------
    # Step 5: Compute the cv2 rotation angle.
    #
    # cv2_angle = target_tilt − measured_tilt.
    # See module docstring for the full sign-convention explanation.
    # ------------------------------------------------------------------
    cv2_angle = settings.target_tilt - measured_tilt

    logger.debug(
        "[deskew] image_path=%s measured_tilt=%+.3f° cv2_angle=%+.3f° target=%+.3f°",
        label,
        measured_tilt,
        cv2_angle,
        settings.target_tilt,
    )

    # ------------------------------------------------------------------
    # Step 6: No-op guard.
    #
    # If the required rotation is smaller than the threshold, return the
    # original bytes.  This avoids bicubic resampling artefacts and a JPEG
    # re-encode cycle on images that are already sufficiently straight.
    # corners_found=True because we did successfully detect the corners;
    # the rotation was simply not needed.
    # ------------------------------------------------------------------
    if abs(cv2_angle) < settings.min_rotation_deg:
        return DeskewResult(
            image_bytes=image_bytes,
            measured_tilt=measured_tilt,
            cv2_angle_applied=0.0,
            target_tilt=settings.target_tilt,
            corners_found=True,
        )

    # ------------------------------------------------------------------
    # Step 7: Apply the rotation.
    #
    # Center: geometric centre of the image so content near the edges
    #     does not shift out of frame.
    # Scale: 1.0 — we are correcting tilt, not zooming.
    # INTER_CUBIC: higher quality than INTER_LINEAR for printed text at
    #     the cost of slightly more computation.  For receipt-sized images
    #     (2–5 MP) this is imperceptible in wall-clock time.
    # BORDER_CONSTANT + white fill: the thin triangular strips exposed at
    #     the corners after rotation are filled with (255, 255, 255),
    #     matching the receipt paper colour and preventing dark edge
    #     artefacts that could confuse the Vision API's layout analysis.
    # ------------------------------------------------------------------
    h, w = image.shape[:2]
    rotation_matrix = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), cv2_angle, 1.0)
    corrected = cv2.warpAffine(
        image,
        rotation_matrix,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )

    # ------------------------------------------------------------------
    # Step 8: Re-encode the corrected image to JPEG bytes.
    #
    # cv2.imencode returns (success_flag, encoded_buffer).  The buffer is
    # a 1-D uint8 numpy array; .tobytes() converts it to a plain bytes
    # object that the Vision API's content= parameter accepts directly.
    #
    # Failure of imencode is extremely rare (out-of-memory or an invalid
    # array shape).  We fall back to the original bytes rather than raising
    # so that a single bad image cannot abort an entire batch run.
    # ------------------------------------------------------------------
    ok, encoded_buffer = cv2.imencode(
        ".jpg", corrected, [cv2.IMWRITE_JPEG_QUALITY, settings.jpeg_quality]
    )

    if not ok:
        logger.warning(
            "[deskew] cv2.imencode failed for '%s' — using original image", label
        )
        return DeskewResult(
            image_bytes=image_bytes,
            measured_tilt=measured_tilt,
            cv2_angle_applied=0.0,
            target_tilt=settings.target_tilt,
            corners_found=True,
        )

    return DeskewResult(
        image_bytes=encoded_buffer.tobytes(),
        measured_tilt=measured_tilt,
        cv2_angle_applied=cv2_angle,
        target_tilt=settings.target_tilt,
        corners_found=True,
    )
