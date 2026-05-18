"""
ocr/vision_client.py
--------------------
Wraps the Google Cloud Vision API to extract raw text from a receipt image.

WHY THIS MODULE EXISTS:
    The single-responsibility principle says each module should do one thing.
    This module's only job is: "given an image path, return its text."
    Nothing about parsing, storing, or validating happens here.
    If we ever switch from Google Vision to AWS Textract or a local model,
    only this file needs to change; the rest of the pipeline is unaffected.

HOW GOOGLE CLOUD VISION AUTHENTICATION WORKS:
    The Vision client library automatically reads the environment variable GOOGLE_APPLICATION_CREDENTIALS,
    which points to our service account JSON key file (set in .env and loaded at startup via config/settings.py).
    We never pass credentials manually, the SDK handles it.
    This is the standard "Application Default Credentials" (ADC) pattern used across all Google Cloud client libraries.

WHICH VISION FEATURE WE USE AND WHY:
    Google Cloud Vision offers two relevant features:
      - TEXT_DETECTION:          optimised for sparse text (signs, labels, photos)
      - DOCUMENT_TEXT_DETECTION: optimised for dense, structured text (documents)

    Receipts are dense and structured, so DOCUMENT_TEXT_DETECTION is the correct choice.
    It produces a `full_text_annotation` object with much better layout awareness
    (it understands columns, rows, and reading order, which matters enormously for receipt parsing).

RAW TEXT FORMAT:
    The `full_text_annotation.text` field returns the entire page as a single string, with newlines (\n) inserted where Google detected line breaks.
    This is the most faithful representation of the receipt's physical layout.
    The downstream parsers will split this string on \n to process line by line.
    We do not use the word/block/paragraph breakdown (that granularity adds complexity with no benefit for our parsing strategy).

FAILURE STRATEGY:
    If the image produces no text, we raise OCRError (fail loudly).
    Silently returning an empty string would let corrupt data flow downstream and produce confusing database entries.
    Loud failure forces the issue to be noticed and fixed at the source.
    API errors are caught, logged, and re-raised as OCRError so that callers only need to handle one exception type, not Google's internal SDK exceptions.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from google.cloud import vision
from google.api_core.exceptions import GoogleAPIError

from config.deskew_settings import deskew_settings
from ocr.deskew import deskew_image
from ocr.layout import reconstruct_lines_from_annotation

# ---------------------------------------------------------------------------
# Module-level logger.
# WHY: Using __name__ as the logger name means log output will show the full module path (e.g. "ocr.vision_client"),
# making it easy to trace which part of the app produced a log line when multiple modules are running together.
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom exception.
# WHY: Defining our own exception type (rather than raising ValueError or RuntimeError) gives callers the ability to catch OCR failures specifically:
#
#     except OCRError:
#         # handle OCR failure
#
# This is part of building a clean public API for each module
# callers should not need to know which third-party SDK we use internally.
# ---------------------------------------------------------------------------
class OCRError(Exception):
    """
    Raised when the OCR step fails for any reason:
      - Image file not found
      - Google Cloud Vision API error
      - No text detected in the image
    """
    pass


# ---------------------------------------------------------------------------
# OcrResult — returned by extract_text_from_image.
#
# WHY A DATACLASS AND NOT A PLAIN STRING:
#     A dataclass is easier to extend (e.g. add confidence metadata, language
#     hints, or page-count later) without breaking callers, and provides a
#     named, self-documenting return type at call sites.
#
# WHAT IS THE TEXT FIELD:
#     OcrResult.text is the final, fully-processed string ready for parser
#     consumption. It goes through the following transformations from raw
#     image pixels to structured text:
#
#       1. Image bytes read from disk.
#       2. Deskew (ocr/deskew.py)         — corrects tilt/rotation so that
#                                           Vision receives a straight image.
#       3. Google Cloud Vision API         — DOCUMENT_TEXT_DETECTION returns
#          (DOCUMENT_TEXT_DETECTION)         full_text_annotation with per-word
#                                           bounding boxes.
#       4. Coordinate reconstruction       — ocr/layout.py re-groups words by
#          (ocr/layout.py)                   bounding-box Y proximity so that
#                                           two-column receipt layouts
#                                           (item name left, price right) are
#                                           merged onto the same line, which is
#                                           what parser regexes expect.
#
#     If no word geometry is available (step 4 cannot run), text falls back
#     to full_text_annotation.text unchanged — the interface is consistent
#     either way.
# ---------------------------------------------------------------------------
@dataclass
class OcrResult:
    """
    The result of OCR processing for a single receipt image.

    Attributes:
        text: Coordinate-reconstructed text, ready for parser consumption.
              Words are re-grouped by bounding-box Y proximity so that
              two-column receipt layouts (item name left, price right)
              are correctly merged onto the same line.

              Transformation pipeline applied before this string is produced:
                1. Image bytes → deskewed JPEG bytes  (ocr/deskew.py)
                2. Deskewed bytes → Vision word bounding boxes
                   (Google Cloud Vision DOCUMENT_TEXT_DETECTION)
                3. Word boxes → merged lines  (ocr/layout.py)

              Falls back to the raw Vision string if geometry data is absent.
    """
    text: str


def extract_text_from_image(image_path: str | Path) -> OcrResult:
    """
    Send a receipt image to Google Cloud Vision and return the extracted text
    as an OcrResult containing both a coordinate-reconstructed string (for
    parsers) and the original Vision output (for storage and debugging).

    Uses DOCUMENT_TEXT_DETECTION, which is optimised for dense structured text
    such as receipts, invoices, and printed documents.  The word-level bounding
    boxes that this feature returns are used by ocr/layout.py to re-group words
    into lines that respect the receipt's two-column physical layout.

    Args:
        image_path: Path to the image file (JPG or PNG).
                    Accepts both a plain string and a pathlib.Path object.

    Returns:
        OcrResult with:
            text — coordinate-reconstructed text for parser consumption.
                   Pipeline: deskew → Vision API → coordinate reconstruction.
                   Falls back to the raw Vision string if geometry is absent.

    Raises:
        OCRError: If the file does not exist, the API call fails, or the
                  image contains no detectable text.

    Example:
        >>> result = extract_text_from_image("data/receipts/continente_001.jpg")
        >>> print(result.text[:200])
        CONTINENTE
        NIF: 500 762 515
        LEITE MIMOSA 1L
        2 x 0,89          1,78
        ...
    """

    # ------------------------------------------------------------------
    # Step 1: Validate that the file exists before touching the API.
    # WHY: Failing early with a clear "file not found" message is much easier to debug than receiving a cryptic API error or empty response.
    # pathlib.Path gives us a clean cross-platform way to check existence.
    # ------------------------------------------------------------------
    image_path = Path(image_path)  # normalise: accept str or Path transparently

    if not image_path.exists():
        raise OCRError(f"Image file not found: {image_path}")

    if not image_path.is_file():
        raise OCRError(f"Path exists but is not a file: {image_path}")

    logger.info("Starting OCR for image: %s", image_path)

    # ------------------------------------------------------------------
    # Step 2: Read the image bytes from disk.
    # WHY: The Vision API accepts image content as raw bytes (not a file path or URL in this flow).
    # We read the whole file into memory here.
    # Receipt images are typically 200KB–2MB, so this is safe.
    # ------------------------------------------------------------------
    try:
        image_bytes = image_path.read_bytes()
    except OSError as exc:
        # OSError covers PermissionError, IOError, etc.
        raise OCRError(f"Could not read image file '{image_path}': {exc}") from exc

    # ------------------------------------------------------------------
    # Step 3: Deskew the image before sending it to the Vision API.
    #
    # WHY HERE (AFTER READING BYTES, BEFORE BUILDING THE API REQUEST):
    #     Deskewing is a pre-processing step whose output replaces the raw
    #     bytes for every subsequent operation.  Performing it here keeps
    #     vision_client.py as the single place that decides what bytes the
    #     Vision API receives, and keeps ocr/deskew.py unaware of the API.
    #
    # FAILURE HANDLING:
    #     deskew_image() never raises — it always returns a DeskewResult.
    #     If corner detection fails or any internal error occurs, it logs a
    #     WARNING and returns the original image_bytes unchanged, so the
    #     Vision API call proceeds on the un-deskewed original.  This
    #     graceful degradation is intentional: a blurry or edge-case image
    #     should still attempt OCR rather than failing the whole pipeline.
    #
    # WHY OcrResult DOES NOT CARRY DeskewResult METADATA:
    #     OcrResult's contract is text-only: it represents what Vision
    #     extracted, not how the image was preprocessed.  Embedding deskew
    #     metadata in OcrResult would propagate a preprocessing detail through
    #     every downstream layer (processor.py, parsers, database) even though
    #     none of them need it.  The DEBUG log line emitted by deskew_image()
    #     already captures the tilt measurements for debugging.  If deskewing
    #     statistics are ever needed at the application level (e.g. for a
    #     quality-control dashboard), the correct mechanism is a dedicated
    #     database column — not piggybacking on the text-extraction result.
    # ------------------------------------------------------------------
    deskew_result = deskew_image(
        image_bytes, deskew_settings, source_label=image_path.name
    )
    image_bytes = deskew_result.image_bytes

    # ------------------------------------------------------------------
    # Step 4: Initialise the Vision client and build the request.
    # WHY: The client is created inside the function, not at module level.
    # This means credentials are only loaded when OCR is actually needed useful during testing when we want to import the module without triggering a credentials check.
    #
    # vision.Image wraps the raw bytes into the format the SDK expects.
    # ------------------------------------------------------------------
    try:
        client = vision.ImageAnnotatorClient()
        image = vision.Image(content=image_bytes)
    except Exception as exc:
        # This can fail if GOOGLE_APPLICATION_CREDENTIALS is missing or invalid.
        raise OCRError(f"Failed to initialise Google Vision client: {exc}") from exc

    # ------------------------------------------------------------------
    # Step 5: Call the API using DOCUMENT_TEXT_DETECTION.
    # WHY: See module docstring for the reasoning behind this feature choice.
    # We log at INFO level before and after so the terminal output clearly shows that the API call happened and how long it took
    # (indirectly, by seeing the two log lines appear in sequence).
    # ------------------------------------------------------------------
    logger.info("Calling Google Cloud Vision API (DOCUMENT_TEXT_DETECTION)...")

    try:
        response = client.document_text_detection(image=image)
    except GoogleAPIError as exc:
        # GoogleAPIError is the base exception for all Google API errors:
        # network failures, quota exceeded, invalid credentials, etc.
        raise OCRError(f"Google Cloud Vision API call failed: {exc}") from exc

    # ------------------------------------------------------------------
    # Step 6: Check for API-level errors returned inside the response.
    # WHY: The Vision API can return HTTP 200 with an error embedded in the response body (e.g. billing not enabled, feature not available).
    # We must check response.error explicitly (a non-empty error.message means something went wrong even if no exception was raised).
    # ------------------------------------------------------------------
    if response.error.message:
        raise OCRError(
            f"Google Cloud Vision returned an error: {response.error.message}"
        )

    # ------------------------------------------------------------------
    # Step 7: Extract the full text annotation.
    # WHY: full_text_annotation.text is the single string we want (the entire page's text with newlines).
    # If it's missing or empty, there was nothing to read in the image (blank image, wrong file, etc.).
    # We fail loudly here rather than returning empty so the caller knows immediately that this image produced no usable data.
    # ------------------------------------------------------------------
    full_text = response.full_text_annotation.text

    if not full_text or not full_text.strip():
        raise OCRError(
            f"No text detected in image: {image_path}. "
            "Check that the image is a clear, well-lit receipt photograph."
        )

    # ------------------------------------------------------------------
    # Step 8: Coordinate-aware line reconstruction.
    # WHY: full_text_annotation.text is Vision's auto-merged string.  For
    # two-column receipt layouts (item name left, price right), Vision
    # occasionally places a right-column total on the next text line instead
    # of the current one, creating an orphan price the parsers cannot match.
    # reconstruct_lines_from_annotation re-groups words by their physical
    # Y-midpoint coordinates, restoring the correct column alignment.
    # See ocr/layout.py for the full rationale and algorithm.
    #
    # FALLBACK: if no geometry data is available (very low-quality image),
    # reconstruct_lines_from_annotation returns None and we fall back to
    # full_text_annotation.text with a WARNING.  The parsers still run on
    # the original text; they may miss the orphan price, but the pipeline
    # does not crash and the failure is surfaced in the logs.
    # ------------------------------------------------------------------
    reconstructed = reconstruct_lines_from_annotation(
        response.full_text_annotation
    )

    if reconstructed is None:
        logger.warning(
            "Line reconstruction failed for '%s' (no word geometry). "
            "Falling back to full_text_annotation.text — column-split prices "
            "may not be correctly associated with their items.",
            image_path.name,
        )
        reconstructed = full_text

    logger.info(
        "OCR complete. Extracted %d characters, %d lines from '%s'.",
        len(reconstructed),
        reconstructed.count("\n") + 1,
        image_path.name,
    )

    return OcrResult(text=reconstructed)