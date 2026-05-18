"""
tests/test_deskew.py
--------------------
Unit tests for ocr/deskew.py — receipt deskewing pre-processing.

─── TEST STRATEGY ────────────────────────────────────────────────────────────

deskew_image() takes image bytes and a DeskewSettings instance and returns a
DeskewResult.  Because we want tests that are fast, offline, and deterministic,
we never use real receipt photographs.  Instead — in the same spirit as
test_layout.py using SimpleNamespace to build Vision annotation mocks — we
build synthetic receipt images from numpy arrays:

    A synthetic image is a white filled rectangle on a dark gray background,
    created with numpy and then optionally tilted with cv2.warpAffine before
    JPEG encoding.  This approach:

      - Gives precise control over the tilt angle.
      - Uses the same OpenCV operations as the production code, so the round-
        trip error (apply tilt → measure tilt) is minimal.
      - Produces bytes that are structurally identical to real receipt JPEG
        bytes, so every code path in deskew_image() is exercised for real.

─── ANGLE ASSERTION TOLERANCES ───────────────────────────────────────────────

JPEG encoding at quality 95 introduces ~2–3 pixel artefacts at the rectangle
boundary.  The morphological 7×7 kernel adds another ~7 pixels of boundary
uncertainty.  For our test image (1500 × 1000 px, rectangle 1200 × 750 px,
left edge ~1200 px long):

    total corner positioning error ≈ 10 px
    angle error ≈ arctan(10 / 1200) ≈ 0.48°

All angle assertions therefore use abs=0.8 with pytest.approx, providing
comfortable margin above the expected ≈0.48° noise floor.

The formula assertion (cv2_angle = target − measured) is verified independently
using exact floating-point equality, because it is pure arithmetic on the floats
stored in DeskewResult — no measurement uncertainty applies there.

─── SCENARIO COVERAGE ────────────────────────────────────────────────────────

  Sign convention and formula  (cv2_angle = target_tilt − measured_tilt):
    1. Straight receipt (tilt = 0°)     → cv2_angle ≈ target_tilt; bytes differ
    2. CW-leaning receipt (+1.684°)     → cv2_angle < 0; ≈ target − 1.684
    3. CCW-leaning receipt (−0.9°)      → formula holds; measured ≈ −0.9°
    7. Custom target_tilt override      → cv2_angle = custom_target − measured

  No-op guard:
    4. Rotation below min_rotation_deg  → cv2_angle_applied = 0.0; bytes == input

  Graceful degradation:
    5a. Solid black image               → corners_found = False; bytes == input
    5b. WARNING log emitted             → caplog contains source_label
    5c. Corrupted bytes                 → corners_found = False; bytes == input

  Fallback path (approxPolyDP → minAreaRect):
    6.  poly_epsilon=0.001              → many vertices → minAreaRect triggered;
                                          no exception; corners_found = True

  DeskewResult field contracts:
    R1. target_tilt in result = settings value (always)
    R2. corners_found = False only when corner detection fails
    R3. cv2_angle_applied = 0.0 when no-op; non-zero when rotation applied
"""

import logging

import cv2
import numpy as np
import pytest

from config.deskew_settings import DeskewSettings
from ocr.deskew import DeskewResult, deskew_image


# ─────────────────────────────────────────────────────────────────────────────
# SYNTHETIC IMAGE BUILDERS
#
# These helpers produce bytes objects that structurally match what
# deskew_image() receives from vision_client.py: raw JPEG bytes read off disk.
# Using numpy + cv2 allows precise geometric control without needing real
# receipt photographs.
# ─────────────────────────────────────────────────────────────────────────────

# Default image dimensions.  Chosen to be large enough for reliable corner
# detection (left edge ≈ 1200 px gives ≈0.48° angle resolution) while
# still being fast to construct (< 50 ms per image on typical hardware).
_IMG_H: int = 1500   # pixels — portrait orientation matches a real receipt
_IMG_W: int = 1000
_RECT_H: int = 1200  # white rectangle height (the simulated receipt paper)
_RECT_W: int = 750   # white rectangle width
_BG: int = 50        # dark gray background intensity; clearly distinct from white

# Tolerance for all angle comparisons with pytest.approx.
# Derived from the corner positioning error analysis in the module docstring.
_ANGLE_TOL: float = 0.8  # degrees


def _make_rect_image_bytes(
    tilt_deg: float = 0.0,
    img_h: int = _IMG_H,
    img_w: int = _IMG_W,
    rect_h: int = _RECT_H,
    rect_w: int = _RECT_W,
    jpeg_quality: int = 95,
) -> bytes:
    """
    Create a synthetic receipt image: a white filled rectangle on a dark gray
    background, rotated to the requested tilt.

    tilt_deg sign convention (matches ocr/deskew.py _measure_tilt):
        positive → receipt leans clockwise (top goes left in image)
        negative → receipt leans counter-clockwise (top goes right)

    The tilt is introduced by cv2.warpAffine with the same sign convention as
    cv2.getRotationMatrix2D, which is also what the production code uses.
    Round-trip measurement error is therefore minimal: applying tilt_deg and
    then measuring it should return approximately tilt_deg.

    Returns JPEG bytes ready to pass directly to deskew_image().
    """
    # Build a straight white rectangle centred in a dark gray background.
    img = np.full((img_h, img_w, 3), _BG, dtype=np.uint8)
    top = (img_h - rect_h) // 2
    left = (img_w - rect_w) // 2
    img[top : top + rect_h, left : left + rect_w] = 255

    # Apply the tilt, matching cv2's convention (positive angle = visual CW).
    if abs(tilt_deg) > 1e-6:
        M = cv2.getRotationMatrix2D((img_w / 2.0, img_h / 2.0), tilt_deg, 1.0)
        img = cv2.warpAffine(
            img,
            M,
            (img_w, img_h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(_BG, _BG, _BG),
        )

    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
    assert ok, "_make_rect_image_bytes: cv2.imencode failed"
    return buf.tobytes()


def _make_solid_image_bytes(
    intensity: int = 0,
    img_h: int = 300,
    img_w: int = 200,
    jpeg_quality: int = 95,
) -> bytes:
    """
    Create a uniform-colour image with no detectable receipt boundary.

    WHY THIS PRODUCES CORNER DETECTION FAILURE:
        After Otsu thresholding a pure black (intensity=0) image, all pixels
        remain 0.  After morphological processing, the binary mask is still
        all-0.  cv2.findContours on an all-zero mask returns an empty list,
        so _find_receipt_corners returns None → graceful degradation path.

    WHY NOT A PURE WHITE IMAGE:
        An all-white image may produce an all-255 binary mask after Otsu
        thresholding, and findContours behaviour on all-255 inputs varies
        across OpenCV versions (some return a frame-boundary contour).
        Pure black is unambiguous in all versions.
    """
    img = np.full((img_h, img_w, 3), intensity, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
    assert ok
    return buf.tobytes()


def _test_settings(**overrides) -> DeskewSettings:
    """
    Build a DeskewSettings instance with values tuned for synthetic test images
    and apply any caller-specified keyword overrides.

    WHY morph_kernel_size=7 (not the production default of 25):
        Synthetic images are geometrically clean — no real camera noise, no
        shadows, no folds.  A 25×7 kernel would over-erode the narrow dark
        background strip around the white rectangle (≈125–150 px wide) and
        potentially cause the entire background to be consumed, producing an
        all-white mask with no detectable contour.  A 7×7 kernel removes JPEG
        compression artefacts at the rectangle boundary without eating into
        the background region.

    All other parameters default to production values unless overridden,
    so callers only need to specify what they are deliberately changing.
    """
    defaults = dict(
        target_tilt=-1.5,
        morph_kernel_size=7,
        poly_epsilon=0.02,
        min_rotation_deg=0.05,
        jpeg_quality=95,
    )
    defaults.update(overrides)
    return DeskewSettings(**defaults)


# ─────────────────────────────────────────────────────────────────────────────
# TESTS
# ─────────────────────────────────────────────────────────────────────────────


class TestDeskewSignConventionAndFormula:
    """
    Tests for the core rotation formula and sign convention.

    The formula being tested in every method here is:
        cv2_angle_applied = target_tilt − measured_tilt

    The sign convention (proved in the module docstring and validated by
    sandbox-ocr-improvement.ipynb) is:
        positive cv2 angle = visual CW rotation in image coordinates
        positive measured_tilt = receipt currently leans CW
        → a CW-leaning receipt needs negative cv2_angle (CCW correction)
    """

    def test_straight_receipt_measured_tilt_near_zero(self):
        """
        A straight synthetic receipt (constructed with tilt_deg=0°) must
        have a measured tilt close to 0°.  This is the baseline sanity check:
        if the measurement consistently returns non-zero for a straight image,
        the corner detection or angle computation has a systematic bias.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings, source_label="test_straight")

        assert result.corners_found, "Straight white rectangle should yield detectable corners"
        assert result.measured_tilt == pytest.approx(0.0, abs=_ANGLE_TOL), (
            f"Expected measured_tilt ≈ 0° for a straight receipt, "
            f"got {result.measured_tilt:+.3f}°"
        )

    def test_straight_receipt_cv2_angle_approximately_equals_target_tilt(self):
        """
        For a straight receipt (measured_tilt ≈ 0°), the applied cv2 angle
        must be approximately equal to target_tilt.

            cv2_angle = target_tilt − 0 = target_tilt = −1.5°

        This is the simplest non-trivial use of the formula.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings, source_label="test_straight_angle")

        assert result.corners_found
        assert result.cv2_angle_applied == pytest.approx(
            settings.target_tilt, abs=_ANGLE_TOL
        ), (
            f"For a straight receipt, cv2_angle_applied should equal target_tilt "
            f"({settings.target_tilt}°) but got {result.cv2_angle_applied:+.3f}°"
        )

    def test_straight_receipt_bytes_differ_from_input(self):
        """
        After applying a non-trivial rotation (target_tilt = −1.5° ≠ 0°),
        the returned JPEG bytes must differ from the input bytes.

        This confirms that warpAffine was executed and the Vision API will
        receive the corrected image rather than the unchanged original.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings, source_label="test_differ")

        assert result.corners_found
        assert result.image_bytes != image_bytes, (
            "Deskewed bytes must differ from input when a rotation was applied"
        )

    def test_cw_leaning_receipt_measured_tilt_is_positive(self):
        """
        A receipt that visually leans clockwise (top-left in image, modelled
        here by applying a CW cv2 rotation to the straight rectangle) must
        have a positive measured_tilt.

        WHY positive = CW lean:
            _measure_tilt computes arctan2(BL.x − TL.x, BL.y − TL.y).
            A CW-leaning receipt has BL shifted rightward of TL → dx > 0 →
            arctan2(positive, positive) > 0.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=1.684)
        result = deskew_image(image_bytes, settings, source_label="test_cw_tilt")

        assert result.corners_found
        assert result.measured_tilt == pytest.approx(1.684, abs=_ANGLE_TOL), (
            f"CW-leaning receipt (+1.684°) should have positive measured_tilt, "
            f"got {result.measured_tilt:+.3f}°"
        )

    def test_cw_leaning_receipt_produces_negative_cv2_angle(self):
        """
        A CW-leaning receipt needs a CCW (negative cv2) correction to reach
        the target tilt.

            measured_tilt ≈ +1.684°  →  cv2_angle ≈ −1.5 − 1.684 = −3.184°

        A positive cv2_angle would rotate the receipt further clockwise,
        worsening the lean instead of correcting it — verifying the sign
        here directly catches that class of bug.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=1.684)
        result = deskew_image(image_bytes, settings, source_label="test_cw_negative")

        assert result.corners_found
        assert result.cv2_angle_applied < 0, (
            f"CW-leaning receipt needs a negative (CCW) correction, "
            f"got cv2_angle_applied={result.cv2_angle_applied:+.3f}°"
        )

    def test_cw_leaning_receipt_cv2_angle_follows_formula(self):
        """
        The applied cv2 angle must follow the formula exactly:
            cv2_angle_applied = target_tilt − measured_tilt

        Checked as floating-point equality between the returned fields —
        this verifies that the code uses the formula and not a hardcoded
        approximation or an intermediate rounding step.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=1.684)
        result = deskew_image(image_bytes, settings, source_label="test_cw_formula")

        assert result.corners_found
        expected_cv2_angle = result.target_tilt - result.measured_tilt
        assert result.cv2_angle_applied == pytest.approx(
            expected_cv2_angle, abs=1e-9
        ), (
            f"cv2_angle_applied ({result.cv2_angle_applied:+.6f}°) does not match "
            f"target_tilt − measured_tilt = "
            f"{result.target_tilt:+.3f} − {result.measured_tilt:+.3f} = "
            f"{expected_cv2_angle:+.6f}°"
        )

    def test_ccw_leaning_receipt_measured_tilt_is_negative(self):
        """
        A receipt that leans counter-clockwise (tilt_deg=−0.9°) must have a
        negative measured_tilt.  This is the mirror of the CW scenario.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=-0.9)
        result = deskew_image(image_bytes, settings, source_label="test_ccw_tilt")

        assert result.corners_found
        assert result.measured_tilt == pytest.approx(-0.9, abs=_ANGLE_TOL), (
            f"CCW-leaning receipt (−0.9°) should have negative measured_tilt, "
            f"got {result.measured_tilt:+.3f}°"
        )

    def test_ccw_leaning_receipt_cv2_angle_follows_formula(self):
        """
        For a CCW-leaning receipt at −0.9° with target −1.5°, the receipt is
        already leaning in the right direction but not enough.  A small
        additional CCW correction is needed:

            cv2_angle = −1.5 − (−0.9) = −0.6°  (small negative, additional CCW)

        The formula test is independent of the exact measured value: it checks
        that whatever was measured was correctly fed into the formula.
        """
        settings = _test_settings()
        image_bytes = _make_rect_image_bytes(tilt_deg=-0.9)
        result = deskew_image(image_bytes, settings, source_label="test_ccw_formula")

        assert result.corners_found
        if result.cv2_angle_applied != 0.0:
            # Rotation was not suppressed by the no-op guard — verify formula.
            expected_cv2_angle = result.target_tilt - result.measured_tilt
            assert result.cv2_angle_applied == pytest.approx(
                expected_cv2_angle, abs=1e-9
            ), (
                f"Formula violated: cv2_angle_applied={result.cv2_angle_applied:+.6f}°, "
                f"but target−measured = {expected_cv2_angle:+.6f}°"
            )

    def test_custom_target_tilt_is_used_in_formula(self):
        """
        When a DeskewSettings with a non-default target_tilt is passed, the
        applied angle must use that custom value in the formula.

            custom_target = −3.0°, measured ≈ 0°  →  cv2_angle ≈ −3.0°

        This verifies that the algorithm reads target_tilt from the settings
        object at runtime, not from a hardcoded module-level constant.
        """
        custom_target = -3.0
        settings = _test_settings(target_tilt=custom_target)
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings, source_label="test_custom")

        assert result.corners_found
        assert result.target_tilt == custom_target, (
            "DeskewResult.target_tilt must reflect the settings.target_tilt value"
        )
        # Verify the formula uses custom_target, not the default −1.5.
        assert result.cv2_angle_applied == pytest.approx(
            custom_target, abs=_ANGLE_TOL
        ), (
            f"Custom target_tilt {custom_target}° not reflected in cv2_angle_applied "
            f"(got {result.cv2_angle_applied:+.3f}°)"
        )


class TestDeskewNoOp:
    """
    Tests for the no-op guard: when |cv2_angle| < min_rotation_deg, the
    function skips warpAffine entirely and returns the original bytes.

    WHY THIS GUARD EXISTS:
        cv2.warpAffine with INTER_CUBIC performs bicubic interpolation.  For
        a nearly-straight receipt (cv2_angle ≈ 0°), the resampling introduces
        sub-pixel blur and a JPEG re-encode cycle adds lossy compression
        artefacts.  These costs outweigh any benefit, so the guard preserves
        the original image quality for receipts that are already well-aligned.

    TEST DESIGN:
        We use min_rotation_deg=5.0° in these tests instead of the default
        0.05°.  This ensures the no-op fires reliably even with measurement
        noise of up to ±_ANGLE_TOL (0.8°): a straight receipt has
        |cv2_angle| ≈ 1.5° ± 0.8°, and |1.5°| << 5.0°, so the guard
        triggers deterministically without depending on sub-degree precision.
    """

    def test_rotation_below_threshold_returns_original_bytes(self):
        """
        When the no-op guard fires, the exact input bytes object must be
        returned unchanged — byte-for-byte equality, not just same content.

        The Vision API receives these bytes, so passing the original means
        it processes exactly the image that was read from disk.
        """
        settings = _test_settings(target_tilt=-1.5, min_rotation_deg=5.0)
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings, source_label="test_noop_bytes")

        assert result.image_bytes == image_bytes, (
            "No-op path must return the unmodified input bytes"
        )

    def test_rotation_below_threshold_cv2_angle_applied_is_zero(self):
        """
        DeskewResult.cv2_angle_applied must be exactly 0.0 when the no-op
        guard triggers, so callers can unambiguously detect that no warpAffine
        was executed.

        Using 0.0 (not a near-zero float) is intentional: the code assigns
        it explicitly, not by computing the actual rotation and rounding.
        """
        settings = _test_settings(target_tilt=-1.5, min_rotation_deg=5.0)
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings)

        assert result.cv2_angle_applied == 0.0

    def test_rotation_below_threshold_corners_found_is_true(self):
        """
        corners_found must remain True when the no-op guard fires.

        WHY THIS MATTERS:
            corners_found=False means corner detection failed (different code
            path).  corners_found=True with cv2_angle_applied=0.0 means
            "corners found, tilt measured, but correction below threshold."
            These two zero-angle outcomes must remain distinguishable.
        """
        settings = _test_settings(target_tilt=-1.5, min_rotation_deg=5.0)
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings)

        assert result.corners_found is True


class TestDeskewGracefulDegradation:
    """
    Tests for the graceful degradation paths.

    deskew_image() must never raise an exception.  When it cannot deskew,
    it must:
      - Return the original bytes unchanged (so the Vision API can still run).
      - Set corners_found=False.
      - Emit a WARNING-level log message naming the source_label.
    """

    def test_solid_black_image_corners_not_found(self):
        """
        A solid black image produces an all-zero binary mask after Otsu
        thresholding, which yields no contours.  _find_receipt_corners returns
        None and the graceful degradation path triggers.

        This is the canonical "corner detection failure" scenario described
        in the module docstring.
        """
        settings = _test_settings()
        image_bytes = _make_solid_image_bytes(intensity=0)
        result = deskew_image(image_bytes, settings, source_label="black.jpg")

        assert result.corners_found is False

    def test_solid_black_image_returns_original_bytes(self):
        """
        On corner detection failure the original bytes must be returned so
        the Vision API pipeline can continue with the unmodified image.
        """
        settings = _test_settings()
        image_bytes = _make_solid_image_bytes(intensity=0)
        result = deskew_image(image_bytes, settings)

        assert result.image_bytes == image_bytes

    def test_solid_black_image_logs_warning_with_source_label(self, caplog):
        """
        Corner detection failure must emit a WARNING so it is visible in
        application logs without requiring DEBUG to be enabled.

        The message must include the source_label passed by vision_client.py
        (image_path.name), so failures can be traced to a specific image in
        a batch run without inspecting byte content.
        """
        settings = _test_settings()
        image_bytes = _make_solid_image_bytes(intensity=0)

        with caplog.at_level(logging.WARNING, logger="ocr.deskew"):
            deskew_image(image_bytes, settings, source_label="my_receipt.jpg")

        warning_messages = [
            r.message for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert any("my_receipt.jpg" in msg for msg in warning_messages), (
            f"Expected a WARNING containing 'my_receipt.jpg'. "
            f"Captured log records: {warning_messages}"
        )

    def test_solid_black_image_measured_tilt_and_angle_are_zero(self):
        """
        When no tilt measurement was performed (corners not found), both
        measured_tilt and cv2_angle_applied must be 0.0.

        WHY NOT NaN OR None:
            Sentinel float values (NaN, −999) would require callers to add
            special-case handling.  0.0 is the neutral default that causes
            no harm if a caller uses the field without checking corners_found.
        """
        settings = _test_settings()
        image_bytes = _make_solid_image_bytes(intensity=0)
        result = deskew_image(image_bytes, settings)

        assert result.measured_tilt == 0.0
        assert result.cv2_angle_applied == 0.0

    def test_corrupted_bytes_corners_not_found(self):
        """
        Bytes that are not a valid image (cv2.imdecode returns None) must be
        handled gracefully: corners_found=False, original bytes returned.

        WHY THIS PATH EXISTS:
            vision_client.py reads bytes from disk before calling deskew_image.
            If the file is corrupted (truncated download, filesystem error),
            imdecode will fail.  Rather than propagating an exception that
            would abort the entire batch run, we degrade to passing the corrupt
            bytes to the Vision API, which will then raise an OCRError with a
            clear message — the correct failure point for a bad image.
        """
        settings = _test_settings()
        invalid_bytes = b"this is not a valid jpeg or png file at all"
        result = deskew_image(invalid_bytes, settings, source_label="corrupt.jpg")

        assert result.corners_found is False
        assert result.image_bytes == invalid_bytes

    def test_corrupted_bytes_does_not_raise(self):
        """deskew_image() must not raise for any byte input, including garbage."""
        settings = _test_settings()
        result = deskew_image(b"\x00\xff\xaa\xbb", settings)

        assert isinstance(result, DeskewResult)


class TestDeskewContourFallback:
    """
    Tests for the approxPolyDP → minAreaRect fallback path.

    When poly_epsilon is very small, approxPolyDP retains many vertices of the
    contour boundary instead of simplifying to a quadrilateral (4 vertices).
    JPEG compression introduces irregular micro-bumps on the rectangle edge;
    with a near-zero epsilon, all of these bumps are preserved, easily producing
    20–100 vertices.  Since len(approx) != 4, the code falls back to
    cv2.minAreaRect + cv2.boxPoints, which always returns exactly 4 points.

    WHY poly_epsilon=0.001 TRIGGERS THE FALLBACK:
        Production default is 0.02 (2% of perimeter).  At 0.02, approxPolyDP
        smooths over JPEG micro-bumps and returns exactly 4 vertices.
        At 0.001, no smoothing occurs and the full irregular contour is
        approximated, yielding many vertices.  This is a legitimate code path:
        a real receipt with a deeply creased edge might also fail the 4-vertex
        test.
    """

    def test_small_epsilon_does_not_raise(self):
        """
        Regardless of how many vertices approxPolyDP returns, deskew_image()
        must not raise.  The minAreaRect fallback must absorb the non-quad
        contour silently.
        """
        settings = _test_settings(poly_epsilon=0.001)
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)

        # Must not raise any exception.
        result = deskew_image(image_bytes, settings, source_label="test_fallback")

        assert isinstance(result, DeskewResult)

    def test_small_epsilon_corners_found_is_true(self):
        """
        minAreaRect always produces 4 corners for any non-degenerate contour.
        corners_found must therefore be True even when approxPolyDP fails to
        produce a quadrilateral.
        """
        settings = _test_settings(poly_epsilon=0.001)
        image_bytes = _make_rect_image_bytes(tilt_deg=0.0)
        result = deskew_image(image_bytes, settings)

        assert result.corners_found is True

    def test_small_epsilon_tilt_measurement_still_reasonable(self):
        """
        minAreaRect-based corner detection is slightly less accurate than
        approxPolyDP for a clean rectangle (it fits the minimum-area bounding
        box around an irregular contour, not the actual paper corners).  The
        measured tilt should still be in the right ballpark.

        WHY WIDER TOLERANCE (1.5° vs 0.8° for approxPolyDP path):
            When the contour has many irregular vertices due to JPEG
            artefacts, minAreaRect aligns its box with the dominant edge
            direction but introduces additional noise from the contour
            irregularities.  1.5° was chosen empirically to account for
            this extra noise while still confirming the measurement is
            physically meaningful.
        """
        settings = _test_settings(poly_epsilon=0.001)
        image_bytes = _make_rect_image_bytes(tilt_deg=2.0)
        result = deskew_image(image_bytes, settings)

        assert result.corners_found
        assert result.measured_tilt == pytest.approx(2.0, abs=1.5), (
            f"minAreaRect path produced measured_tilt={result.measured_tilt:+.3f}°, "
            f"expected ≈ 2.0° ± 1.5°"
        )


class TestDeskewResultMetadata:
    """
    Tests for the DeskewResult dataclass fields.  These verify that every
    field is populated correctly across all code paths — rotation applied,
    no-op, and failure — so callers can reliably interpret the result without
    branching on implicit conventions.
    """

    def test_target_tilt_in_result_always_reflects_settings(self):
        """
        DeskewResult.target_tilt must always equal settings.target_tilt,
        regardless of whether a rotation was applied.

        WHY STORE target_tilt IN THE RESULT:
            The result is passed to callers (e.g. logged by vision_client.py)
            without access to the settings object.  Storing the active
            target_tilt makes the result self-contained for debugging.
        """
        custom_target = -2.5
        settings = _test_settings(target_tilt=custom_target)
        image_bytes = _make_rect_image_bytes()
        result = deskew_image(image_bytes, settings)

        assert result.target_tilt == custom_target

    def test_target_tilt_preserved_on_corner_detection_failure(self):
        """
        Even when corner detection fails and original bytes are returned,
        target_tilt must be stored so a log reader knows which configuration
        was in effect when the failure occurred.
        """
        custom_target = -2.0
        settings = _test_settings(target_tilt=custom_target)
        image_bytes = _make_solid_image_bytes(intensity=0)
        result = deskew_image(image_bytes, settings)

        assert result.corners_found is False
        assert result.target_tilt == custom_target

    def test_cv2_angle_applied_is_nonzero_when_rotation_executed(self):
        """
        When warpAffine is actually executed, DeskewResult.cv2_angle_applied
        must be non-zero.  A zero here when rotation was applied would make
        the result indistinguishable from the no-op case.
        """
        # Use a large tilt (5°) so |cv2_angle| >> min_rotation_deg (0.05°)
        # and the rotation cannot be suppressed by the no-op guard.
        settings = _test_settings(min_rotation_deg=0.05)
        image_bytes = _make_rect_image_bytes(tilt_deg=5.0)
        result = deskew_image(image_bytes, settings)

        assert result.corners_found
        assert result.cv2_angle_applied != 0.0, (
            "cv2_angle_applied must be non-zero when warpAffine was executed"
        )

    def test_corners_found_false_only_on_detection_failure(self):
        """
        corners_found must be False exclusively when corner detection failed.
        It must be True for a normal rectangular receipt image regardless of
        whether the no-op guard fired or the minAreaRect fallback was used.
        """
        normal_settings = _test_settings()
        solid_result = deskew_image(
            _make_solid_image_bytes(intensity=0), normal_settings
        )
        rect_result = deskew_image(_make_rect_image_bytes(), normal_settings)

        assert solid_result.corners_found is False, (
            "Solid black image should fail corner detection → corners_found=False"
        )
        assert rect_result.corners_found is True, (
            "White rectangle on dark background should pass corner detection"
        )

    def test_measured_tilt_sign_matches_input_tilt_sign(self):
        """
        measured_tilt must have the same sign as the tilt introduced during
        image construction.  This is a summary assertion covering both the
        positive and negative directions in a single test.
        """
        settings = _test_settings()

        positive_result = deskew_image(_make_rect_image_bytes(tilt_deg=+3.0), settings)
        negative_result = deskew_image(_make_rect_image_bytes(tilt_deg=-3.0), settings)

        assert positive_result.corners_found and negative_result.corners_found

        assert positive_result.measured_tilt > 0, (
            f"Receipt tilted +3.0° should have positive measured_tilt, "
            f"got {positive_result.measured_tilt:+.3f}°"
        )
        assert negative_result.measured_tilt < 0, (
            f"Receipt tilted −3.0° should have negative measured_tilt, "
            f"got {negative_result.measured_tilt:+.3f}°"
        )
